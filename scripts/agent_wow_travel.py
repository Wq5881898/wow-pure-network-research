"""Staged travel towards a goal, one walkable leg at a time.

The direct navmesh route to a distant goal is often refused: the session's
densifier rejects a route that drops more than 5 yards in one step ("route
drops more than 5 yards; refusing cliff path"). docs/73 says a rejection does
not mean the map is unreachable - it may be a corridor choice - and that the
check must not be bypassed.

So the journey is staged: repeatedly find the FARTHEST point that a real
navmesh route can reach AND that survives the same densifier and the
bridge's own limits, walk that leg, then replan from where the character
actually is.

The travel is bounded and observed: after every leg the character is checked
for damage and for combat. A hit or an engaged fight stops the travel - it is
reported, not fought. That is the discipline in docs/73: do not attack along
the way, and pause on the first sign of trouble.
"""
import math
from functools import wraps
import time
from contextlib import nullcontext


def _length(points):
    total = 0.0
    previous = None
    for point in points:
        xyz = [point['x'], point['y'], point['z']]
        if previous is not None:
            total += math.dist(previous[:2], xyz[:2])
        previous = xyz
    return total


def movement_batches(points, start, distance=7.0):
    """Preserve terrain samples; poll about once per second of running."""
    batch = []
    previous = list(start)[:3]
    length = 0.0
    for point in points:
        xyz = [point[k] for k in ('x','y','z')]
        edge = math.dist(previous[:2],xyz[:2])
        if batch and (length+edge > distance or len(batch) >= 100):
            yield batch
            batch = []
            length = 0.0
        batch.append(point)
        length += edge
        previous = xyz
    if batch:
        yield batch


def movement_batches_with_modes(points, start, distance=7.0, fall_segments=None, swim_segments=None):
    '''Batch solved points without cutting inside an airborne fall=True run.'''
    from agent_wow_surface import chunk_solved_path
    chunks = chunk_solved_path(points, origin=list(start)[:3], swim_flags=swim_segments, fall_flags=fall_segments, target_length=float(distance), max_points=100)
    for batch_pts, batch_swim, batch_fall, _l2, _l3 in chunks:
        yield batch_pts, batch_swim, batch_fall


def _bridge_limits_ok(points, start):
    """The bridge rejects a segment over 15 yards or a 3-yard height change."""
    previous = list(start)[:3]
    for point in points:
        xyz = [point['x'], point['y'], point['z']]
        if math.dist(previous[:2], xyz[:2]) > 15.0:
            return False, 'segment over 15 yards'
        if abs(xyz[2] - previous[2]) > 3.0:
            return False, 'height change over 3 yards'
        previous = xyz
    return True, None


def _legal_prefix(points, start, min_length=4.0):
    """The longest prefix of a path the bridge will accept, and its length.

    A path can be walkable on the navmesh and still be refused by the bridge
    part way along, because the bridge caps a segment at 15 yards and a
    height change at 3 yards. Cutting the path at the first illegal step
    turns a long route into a legal leg instead of throwing it away.
    """
    legal = []
    previous = list(start)[:3]
    total = 0.0
    for point in points:
        xyz = [point['x'], point['y'], point['z']]
        if math.dist(previous[:2], xyz[:2]) > 15.0:
            break
        if abs(xyz[2] - previous[2]) > 3.0:
            break
        total += math.dist(previous[:2], xyz[:2])
        legal.append(point)
        previous = xyz
    if total < min_length:
        return None, total
    return legal, total


def _already_visited(reached, visited, tolerance=8.0):
    """True when the character has already stood on this ground."""
    if not visited:
        return False
    return any(math.dist(list(reached)[:3], list(point)[:3]) <= tolerance
                for point in visited)


def _bounded_leg(points, start, max_length):
    """Clip a navmesh polyline, including origin-to-first-point distance."""
    if not math.isfinite(max_length) or max_length <= 0:
        raise ValueError('positive finite leg length required')
    result = []
    previous = list(start)[:3]
    remaining = max_length
    for point in points:
        end = [point['x'], point['y'], point['z']]
        distance = math.dist(previous, end)
        if distance > remaining:
            fraction = remaining / distance
            result.append(dict(zip(('x', 'y', 'z'),
                                   [a + (b - a) * fraction for a, b in zip(previous, end)])))
            break
        result.append(dict(point))
        remaining -= distance
        previous = end
        if remaining <= 1e-8:
            break
    return result


def _distance_to_segment(point, a, b):
    delta = [y-x for x,y in zip(a,b)]
    length2 = sum(x*x for x in delta)
    fraction = max(0, min(1, sum((x-y)*d for x,y,d in zip(point,a,delta))/length2)) if length2 else 0
    return math.dist(point, [x+fraction*d for x,d in zip(a,delta)])


def _same_return_geometry(reference, candidate, tolerance=.25):
    """Symmetric 3D polyline check; long candidate chords cannot skip corners."""
    def covered(source, target):
        if len(target) < 2:
            return False
        for a,b in zip(source, source[1:]):
            steps = max(1, math.ceil(math.dist(a,b)/.2))
            for i in range(steps+1):
                p = [x+(y-x)*i/steps for x,y in zip(a,b)]
                if min(_distance_to_segment(p,c,d) for c,d in zip(target,target[1:])) > tolerance:
                    return False
        return True
    return covered(reference,candidate) and covered(candidate,reference)


def prepare_return(backend, corridor, planned_points):
    """Validate every reversed submitted edge before entering the next leg.

    Retain the actual outbound polyline, not a newly invented straight line.
    Reverse nav queries validate direction; their geometry must stay near that
    edge. No terrain/path limit is relaxed by this check.
    """
    combined = [list(p)[:3] for p in corridor]
    combined.extend([p['x'], p['y'], p['z']] for p in planned_points)
    # Earlier legs were checked before their own dispatch; do not repeatedly
    # spend navigation time revalidating the whole accumulated corridor.
    new_edges = [combined[len(corridor)-1], *combined[len(corridor):]]
    # Fast path only for an independently queried reverse with the SAME 3D
    # geometry. A detour or corner cut falls back to the existing edge checks.
    if len(new_edges) > 3 and math.dist(new_edges[0],new_edges[-1]) > 1:
        try:
            end, start = new_edges[-1], new_edges[0]
            raw = backend._nav(end,start)
            raw = {**raw, 'waypoints': raw.get('surface_samples') or raw['waypoints']}
            validated = backend._densify(raw,end,slope_tolerance=.7)
            from agent_wow_surface import get_surface_solver, gravity_enabled_by_env, resolve_run_speed
            solver = get_surface_solver(backend)
            if solver is not None and validated:
                validated = solver.solve_path(end, validated, allow_swim=bool(getattr(backend, 'allow_swim', False)), enable_gravity=gravity_enabled_by_env(), run_speed=resolve_run_speed(backend), on_transport=bool(getattr(backend, 'on_transport', False))).points
            reverse = [end] + [[p[k] for k in ('x','y','z')] for p in validated]
            original = list(reversed(new_edges))
            if (validated and math.dist(reverse[-1],start) <= .25
                    and _same_return_geometry(original,reverse)
                    and _bridge_limits_ok(validated,end)[0]
                    and _bridge_limits_ok([dict(zip(('x','y','z'),p)) for p in original],end)[0]):
                return combined, [dict(zip(('x','y','z'),p)) for p in reversed(combined)]
        except RuntimeError:
            pass
    for end, start in zip(reversed(new_edges[1:]), reversed(new_edges[:-1])):
        if math.dist(end, start) < .05:
            continue
        try:
            raw = backend._nav(end, start)
        except RuntimeError as exc:
            raise RuntimeError(f'reverse edge end={end} start={start}: {exc}') from exc
        points = backend._densify(raw, end, slope_tolerance=.7)
        if not points:
            # Login Z and the same local nav surface can differ by centimetres.
            # Accept only an explicitly projected, coincident XY edge with a
            # small vertical correction; an arbitrary empty route still fails.
            waypoints = raw.get('waypoints') or []
            if (waypoints and math.dist(end[:2], start[:2]) < .01
                    and abs(end[2] - start[2]) <= .2
                    and math.dist(list(waypoints[-1])[:3], start) <= .2):
                continue
            # A zero-XY surface correction may exceed the older 0.2m special
            # case. Require independent forward AND reverse queries to resolve
            # to the same single surface, within the existing 1m endpoint
            # tolerance. This is not permission to traverse a vertical edge.
            if (waypoints and len(waypoints) == 1
                    and math.dist(end[:2], start[:2]) < .01
                    and abs(end[2] - start[2]) <= 1):
                forward = backend._nav(start, end).get('waypoints') or []
                if (len(forward) == 1
                        and math.dist(list(forward[0])[:3], list(waypoints[0])[:3]) < .01
                        and math.dist(list(waypoints[0])[:3], end) < .01):
                    continue
            raise RuntimeError('reverse edge has no validated points: '
                               f'end={end} start={start} projected={waypoints}')
        if math.dist([points[-1][k] for k in ('x', 'y', 'z')], start) > 1:
            raise RuntimeError('reverse edge did not reach original corridor')
        # Avoid accepting a reverse query that silently detours to another floor.
        if any(math.dist([p[k] for k in ('x', 'y', 'z')], end)
               + math.dist([p[k] for k in ('x', 'y', 'z')], start)
               > math.dist(end, start) + 3 for p in points):
            raise RuntimeError('reverse edge leaves original corridor')
        ok, reason = _bridge_limits_ok(points, end)
        if not ok:
            raise RuntimeError(reason)
    return combined, [dict(zip(('x', 'y', 'z'), p)) for p in reversed(combined)]


def plan_leg(backend, goal, radius=40.0, bearings=16, allow_detour=True,
             visited=None):
    """Plan one leg towards the goal; return the densified points or None.

    The goal is approached by trying a fan of bearings around the direct
    direction, so a cliff in the straight line does not stop the journey.

    The fan only tries short straight steps, so a place where the ground
    refuses every straight step stopped the journey even though the navmesh
    had a path (2026-11-01 travel3101a: leg 2 failed with "no walkable leg
    towards the goal" while the navmesh path from the same point to the goal
    existed). The goal itself is therefore a candidate too, and its path is
    followed for as long as the bridge accepts it.
    """
    start = list((backend.submitted_position or backend.current_position
                  or backend.observed_position)[:3])
    if not start:
        return None
    goal = list(goal)[:3]
    bearing = math.atan2(goal[1] - start[1], goal[0] - start[0])
    distance_to_goal = math.dist(start[:3], goal)
    best = None
    fallback = None
    # The goal itself is the best candidate when it works, because its path
    # follows the real navmesh around obstacles; it is tried first so a
    # working route does not pay for the whole fan.
    # The fan covers the whole circle, not just the cone around the goal.
    # A character that is stranded on a plateau can only walk sideways
    # (2026-11-01 travel3125a: from the plateau at z=93 the walkable
    # directions were 60..135 degrees while the goal lay at 280, and the
    # goal-centred fan never looked there).
    candidates = [(bearing, distance_to_goal, goal)]
    for index in range(bearings):
        angle = bearing + (0.0 if index == 0 else
                           math.copysign(((index + 1) // 2) * 2 * math.pi / bearings,
                                         index))
        for distance in (radius, radius * 0.6, radius * 0.35):
            candidates.append((angle, distance, [
                start[0] + math.cos(angle) * distance,
                start[1] + math.sin(angle) * distance,
                start[2]]))
    for angle, distance, end in candidates:
        try:
            raw = backend._nav(start, end)
            # Validate only the leg we will actually submit. A cliff hundreds
            # of yards later must not veto the safe prefix of a distant route.
            # The probe's connected detail-surface samples carry the actual
            # terrain height. Interpolating only portal vertices can cut through
            # a slope, producing points rejected by the reverse endpoint gate.
            vertices = raw.get('surface_samples') or raw['waypoints']
            prefix = _bounded_leg([dict(zip(('x', 'y', 'z'), p[:3]))
                                    for p in vertices], start, radius)
            raw = {**raw, 'waypoints': [[p['x'], p['y'], p['z']] for p in prefix]}
            # The travel judges a drop by its slope, so a ramp is walkable and
            # only a real cliff is refused. The combat approach keeps the
            # stricter 5 yard rule.
            points = backend._densify(raw, start, slope_tolerance=0.7)
            # The distant goal candidate must not turn one leg into a whole
            # journey. Return to the travel observer at least every radius.
            points = _bounded_leg(points, start, radius)
            from agent_wow_surface import get_surface_solver, gravity_enabled_by_env, resolve_run_speed
            solver = get_surface_solver(backend)
            solved_meta = None
            if solver is not None and points:
                try:
                    solved_meta = solver.solve_path(start, points, allow_swim=bool(getattr(backend, 'allow_swim', False)), enable_gravity=gravity_enabled_by_env(), run_speed=resolve_run_speed(backend), fall_state=getattr(backend, 'fall_state', None), on_transport=bool(getattr(backend, 'on_transport', False)), reject_steep_climb=True)
                    points = solved_meta.points
                except ValueError:
                    continue
        except RuntimeError:
            continue
        if not points:
            continue
        trimmed = False
        ok, _reason = _bridge_limits_ok(points, start)
        if not ok:
            points, travelled = _legal_prefix(points, start)
            if not points:
                continue
            trimmed = True
            if solved_meta is not None:
                while points and solved_meta.fall_segments[len(points) - 1]:
                    points.pop()
                if not points:
                    continue
                travelled = _length(points)
        else:
            travelled = _length(points)
        if travelled < 4.0:
            continue
        reached = [points[-1]['x'], points[-1]['y'], points[-1]['z']]
        remaining = math.dist(reached, goal)
        progress = distance_to_goal - remaining
        if progress <= 0:
            # A leg that does not get closer is wasted walking -- unless
            # nothing gets closer at all. A character that is stranded has to
            # be able to walk sideways first: the ground that leads towards
            # the goal may be a cliff the densifier refuses, while the ground
            # beside the character is walkable. A detour that lands on ground
            # the character has already stood on is a loop, not a detour
            # (2026-11-01 travel3125a: legs 4..17 alternated between two
            # positions 42.8 yards apart).
            if (allow_detour and (fallback is None or travelled > fallback['length'])
                    and not _already_visited(reached, visited)):
                fallback = {'points': points, 'length': round(travelled, 2),
                            'end': [round(v, 2) for v in reached],
                            'progress': round(progress, 2),
                            'goal_distance': round(remaining, 2),
                            'detour': True,
                            'bearing_degrees': round(math.degrees(angle) % 360, 1)}
                if solved_meta is not None:
                    from agent_wow_surface import FallState
                    fallback.update({'solved': True, 'swim_segments': list(solved_meta.swim_segments[:len(points)]), 'fall_segments': list(solved_meta.fall_segments[:len(points)]), 'end_fall_state': FallState(active=False) if trimmed else solved_meta.end_fall_state})
            continue
        if best is None or progress > best['progress']:
            best = {'points': points, 'length': round(travelled, 2),
                    'end': [round(v, 2) for v in reached],
                    'progress': round(progress, 2),
                    'goal_distance': round(remaining, 2),
                    'bearing_degrees': round(math.degrees(angle) % 360, 1)}
            if solved_meta is not None:
                from agent_wow_surface import FallState
                best.update({'solved': True, 'swim_segments': list(solved_meta.swim_segments[:len(points)]), 'fall_segments': list(solved_meta.fall_segments[:len(points)]), 'end_fall_state': FallState(active=False) if trimmed else solved_meta.end_fall_state})
        if angle == bearing and end is goal:
            break
    return best if best is not None else fallback


def record_travel(function):
    @wraps(function)
    def wrapped(backend, *args, **kwargs):
        activity = getattr(backend, 'activity', None)
        with (activity.phase('travel_total') if activity else nullcontext()):
            return function(backend, *args, **kwargs)
    return wrapped


@record_travel
def travel(backend, *, report, goal, legs=6, radius=40.0, stop_distance=60.0,
           sleep=time.sleep, clock=time.monotonic, combat_handoff=None, validated_corridor=None,
           progress=None, on_landing=None, recover_combat=None, batch_distance=7.0):
    """Walk towards the goal, one leg at a time, observing after each leg.

    Stops early and reports when the character is hurt or engaged: the travel
    never attacks back (docs/73).
    """
    legs_taken = []
    reached = False
    detours = 0
    visited = []
    corridor = None
    corridor_cursor = None
    for index in range(legs):
        start = list((backend.submitted_position or backend.current_position
                      or backend.observed_position or [])[:3])
        if not start:
            break
        if corridor is None:
            corridor = [list(start)]
        distance_to_goal = math.dist(start[:3], list(goal)[:3])
        if distance_to_goal <= stop_distance:
            reached = True
            break
        activity = getattr(backend, 'activity', None)
        with (activity.phase('travel_leg_planning', leg=index) if activity else nullcontext()):
            if validated_corridor:
                # Walk the validated path in order. A nearest-point lookup can
                # jump to a later part of a self-approaching path and hand the
                # bridge a segment it refuses (2026-11-12 l12_kolkar_h1).
                if corridor_cursor is None:
                    nearest = min(
                        range(len(validated_corridor)),
                        key=lambda i: math.dist(start, validated_corridor[i]))
                    if math.dist(start, validated_corridor[nearest]) <= 12:
                        corridor_cursor = nearest
                    else:
                        # A recovery can leave the character off the saved
                        # path. Re-plan that leg instead of refusing to move.
                        validated_corridor = None
                if validated_corridor is not None:
                    picked = []
                    walked = 0.0
                    previous = list(start)
                    cursor = corridor_cursor
                    while cursor < len(validated_corridor):
                        point = validated_corridor[cursor]
                        distance = math.dist(previous[:3], point[:3])
                        if walked + distance > radius:
                            break
                        picked.append(dict(zip(('x', 'y', 'z'), point)))
                        walked += distance
                        previous = list(point)
                        cursor += 1
                    if not picked:
                        break
                    corridor_cursor = cursor
                    points = picked
                    end = [points[-1]['x'], points[-1]['y'], points[-1]['z']]
                    leg = {'points': points, 'length': walked, 'end': end,
                           'progress': distance_to_goal-math.dist(end, goal),
                           'goal_distance': math.dist(end, goal),
                           'source': 'validated corridor'}
                else:
                    leg = plan_leg(backend, goal, radius=radius,
                                   allow_detour=detours < 3, visited=visited)
            else:
                leg = plan_leg(backend, goal, radius=radius,
                               allow_detour=detours < 3, visited=visited)
        if leg is None:
            legs_taken.append({'index': index, 'planned': False,
                                'reason': 'no walkable leg towards the goal'})
            break
        from agent_wow_surface import get_surface_solver, gravity_enabled_by_env, resolve_run_speed
        solver = get_surface_solver(backend)
        if solver is not None and leg.get('points') and not leg.get('solved'):
            solved_leg = solver.solve_path(start, leg['points'], allow_swim=bool(getattr(backend, 'allow_swim', False)), enable_gravity=gravity_enabled_by_env(), run_speed=resolve_run_speed(backend), fall_state=getattr(backend, 'fall_state', None), on_transport=bool(getattr(backend, 'on_transport', False)))
            leg = {**leg, 'points': solved_leg.points, 'swim_segments': list(solved_leg.swim_segments), 'fall_segments': list(solved_leg.fall_segments), 'end_fall_state': solved_leg.end_fall_state, 'solved': True, 'end': [solved_leg.points[-1]['x'], solved_leg.points[-1]['y'], solved_leg.points[-1]['z']]}
        visited.append(list(leg['end']))
        try:
            with (activity.phase('return_route_precheck', leg=index) if activity else nullcontext()):
                if validated_corridor is not None:
                    # The corridor was validated offline in both directions. A
                    # runtime reverse query here costs two nav subprocesses per
                    # leg and fails outright where the surface guard refuses
                    # (2026-11-13 near Huklah), which blocks the whole walk.
                    combined = [list(p)[:3] for p in corridor]
                    combined.extend([p['x'], p['y'], p['z']] for p in leg['points'])
                    next_corridor = combined
                    return_points = [dict(zip(('x', 'y', 'z'), p))
                                    for p in reversed(combined)]
                else:
                    next_corridor, return_points = prepare_return(backend, corridor, leg['points'])
        except RuntimeError as exc:
            failures = [str(exc)]
            recovered = False
            for shorter in (radius / 2, radius / 4):
                if shorter < 4:
                    continue
                candidate = plan_leg(backend, goal, radius=shorter,
                                     allow_detour=False, visited=visited)
                if candidate is None:
                    continue
                try:
                    next_corridor, return_points = prepare_return(backend, corridor, candidate['points'])
                except RuntimeError as retry_exc:
                    failures.append(str(retry_exc))
                    continue
                leg = candidate
                recovered = True
                break
            report.setdefault('return_precheck_retries', []).append(
                {'leg': index, 'errors': failures, 'shorter_leg_checked': recovered})
            if not recovered:
                legs_taken.append({'index': index, 'planned': False,
                                    'reason': 'return route precheck failed: ' + str(exc)})
                break
        # Persist the fallback before any new movement. It does not need a
        # hostile GUID and remains available to the exit path.
        backend.travel_return_route = {'points': [dict(zip(('x','y','z'), p)) for p in reversed(corridor)], 'origin': list(start),
                                       'safe_anchor': list(corridor[0]),
                                       'source': 'prevalidated reversed outbound corridor'}
        report['travel_return_plan'] = backend.travel_return_route
        before = list((backend.submitted_position or backend.current_position
                       or backend.observed_position or [])[:3])
        replies, failure = [], None
        # Consume state after each short edge, not only after the entire leg.
        # The prevalidated full return is authorization; the active return
        # contains ONLY edges actually submitted, never the unvisited suffix.
        previous = list(start)
        leg_is_solved = bool(leg.get('solved'))
        if leg_is_solved:
            batch_items = list(movement_batches_with_modes(leg['points'], previous, distance=batch_distance, fall_segments=leg.get('fall_segments'), swim_segments=leg.get('swim_segments')))
        else:
            batch_items = [(b, None, None) for b in movement_batches(leg['points'], previous, distance=batch_distance)]
        for b_idx, (batch, batch_swim, batch_fall) in enumerate(batch_items):
            point = batch[-1]
            destination = [point[k] for k in ('x','y','z')]
            batch_has_fall = bool(batch_fall and any(batch_fall))
            if (math.dist(previous, destination) if batch_has_fall else math.dist(previous[:2], destination[:2])) < .05:
                continue
            if leg_is_solved:
                try:
                    sent, failure = backend._send_path(batch, run=True, pre_solved=True, swim_segments=batch_swim, fall_segments=batch_fall, end_fall_state=(leg.get('end_fall_state') if b_idx == len(batch_items) - 1 else None))
                except TypeError:
                    sent, failure = backend._send_path([dict(zip(('x','y','z'), previous)), *batch], run=True)
            else:
                sent, failure = backend._send_path([dict(zip(('x','y','z'), previous)), *batch], run=True)
            replies.extend(sent)
            landed = list((backend.submitted_position or previous)[:3])
            if on_landing is not None:
                on_landing(previous, landed, sent)
            if failure:
                break
            solved_ep = getattr(backend, 'last_solved_endpoint', None)
            solved_fall = getattr(backend, 'last_solved_had_fall', False) is True
            valid_ep = isinstance(solved_ep, (list, tuple)) and len(solved_ep) >= 3
            expected_dest = list(solved_ep[:3]) if (valid_ep and (leg_is_solved or solved_fall)) else destination
            if math.dist(landed, expected_dest) > 1:
                failure = 'submitted endpoint differs from validated edge; reconcile return'
                break
            raw_used = getattr(backend, 'last_solved_points', None) if solved_fall else None
            used_pts = raw_used if isinstance(raw_used, list) and raw_used else None
            corridor.extend([[p[k] for k in ('x','y','z')] for p in (used_pts or batch)])
            corridor[-1] = list(landed)
            previous = landed
            return_points = [dict(zip(('x','y','z'), p)) for p in reversed(corridor)]
            backend.travel_return_route = {**backend.travel_return_route,
                                           'points': return_points, 'origin': landed}
            if on_landing is not None:
                # The caller can restore its complete far suffix after the
                # legacy local travel journal has been updated.
                on_landing(previous,landed,sent)
            report['travel_return_plan'] = backend.travel_return_route
            state = backend.drain()
            me = state['self']
            # A ghost must be able to walk to its corpse: the ghost state is not
            # death, it is the recovery route (2026-11-13 i3).
            if me.get('health') is None or (me['health'] <= 0 and not me.get('ghost')):
                failure = 'life state unavailable or dead during travel'
                break
            if me.get('in_combat') is not False:
                break
            history = getattr(backend, 'relative_safe_history', None)
            if history is None:
                history = []
                backend.relative_safe_history = history
            history.append({'position': list(landed), 'sampled_at': time.time(),
                            'health': me['health'], 'in_combat': False,
                            'semantics': 'submitted endpoint; no combat observed at sample',
                            'corridor_points': len(corridor)})
            report['relative_safe_history'] = history
        after = list((backend.submitted_position or backend.current_position
                      or backend.observed_position or [])[:3])
        advanced = math.dist(before[:2], after[:2]) if (before and after) else 0.0
        blocked = bool(leg['points']) and advanced < 1.0 and not failure
        legs_taken.append({'index': index, 'planned': True, 'length': leg['length'],
                           'end': leg['end'],
                           'progress': leg['progress'],
                           'detour': bool(leg.get('detour')),
                           'goal_distance_after': leg['goal_distance'],
                           'chunks': len(replies), 'failure': failure,
                           'moved_yards': round(advanced, 2),
                           'blocked': blocked})
        if blocked:
            # The character did not advance: the route is blocked where it is.
            # Walking it again only walks deeper into whatever it is stuck
            # against (2026-11-01: the character was seen walking forward
            # inside a building, forever).
            legs_taken[-1]['stopped'] = ('the character did not advance; '
                                         'the route is blocked here')
            break
        if leg.get('detour'):
            # A detour is a sideways move to get around ground that refuses
            # the direct line. Several may be needed, but the character must
            # not walk back over ground it has already stood on: that was an
            # endless two-position loop (2026-11-01 travel3125a: legs 4..17
            # alternated +42.8 and -42.8 yards of progress).
            detours += 1
        state = backend.drain()
        me = state['self']
        health = me.get('health')
        legs_taken[-1]['health_after'] = health
        legs_taken[-1]['in_combat_after'] = me.get('in_combat')
        if progress is not None:
            # Long legs are otherwise invisible: the caller cannot tell a
            # stalled walk from a slow one (2026-11-13).
            progress()
        if me.get('in_combat') is not False:
            if combat_handoff is not None and combat_handoff(state):
                legs_taken[-1]['stopped'] = 'planned attacker handed to combat controller'
                report['combat_handoff'] = True
                break
            if recover_combat is not None:
                # Caller owns the complete far route, already rebound by the
                # accepted movement callback. Never substitute this travel's
                # local starting point and wait20s while the hostile attacks.
                evidence = recover_combat(state)
                legs_taken[-1]['escape'] = evidence
                legs_taken[-1]['stopped'] = 'shared complete combat recovery'
                break
            # Stopping is not enough: a character that stands in combat is
            # killed, because the server keeps hitting it and closing the
            # session does not stop that (2026-11-01 travelfarm2 leg 4: the
            # travel stopped at 109 health and the character was dead).
            # The verified way out is the escape branch: run out of the
            # hostile's reach, which the server answers by dropping the
            # target (docs/kb/mechanisms/机制-怪何时真正放弃-NO_PATH).
            #
            # An UNKNOWN combat state counts as "may be in combat": walking on
            # while the state is unresolved risks leaving the character in the
            # middle of a fight. The recovery branch reports an unresolved
            # state as unresolved instead of pretending it is clear.
            legs_taken[-1]['stopped'] = 'combat engaged or unresolved; leaving reach'
            try:
                from agent_wow_escape_control import retreat
                # Retreat immediately. No target selection, offensive fallback
                # or passive wait while the hostile continues attacking.
                current = list((backend.submitted_position or backend.current_position
                                or backend.observed_position)[:3])
                evidence, _ = retreat(backend.rpc, backend.drain, return_points,
                                      current, route=return_points, wait_seconds=20,
                                       sleep=sleep, clock=clock)
                from agent_wow_exit_recovery import _actual_landing
                landing = _actual_landing(evidence.get('movement'))
                if landing:
                    backend.submitted_position = list(landing)
                    backend.current_position = list(landing)
                    context=getattr(backend,'position_context',None)
                    if context is not None:
                        context.submitted(landing,getattr(backend,'cursor',0),
                                          'travel:legacy-retreat',time.monotonic())
                    if on_landing is not None:on_landing(current,list(landing),evidence.get('movement',[]))
            except Exception as exc:  # noqa: BLE001 - the travel must still finish
                evidence = {'error': f'{type(exc).__name__}: {exc}'}
            legs_taken[-1]['escape'] = evidence
            break
        if health is not None and health <= 0 and not me.get('ghost'):
            legs_taken[-1]['stopped'] = 'the character died'
            break
        if failure:
            break
    # The last permitted leg can reach the goal without another loop iteration.
    # This remains submitted/model position evidence; independent relog confirms
    # actual arrival, as in resume_step/resume_verify_20261106_a.
    end = list((backend.submitted_position or backend.current_position
                or backend.observed_position or [])[:3])
    if end and (not legs_taken or not legs_taken[-1].get('stopped')):
        reached = math.dist(end, list(goal)[:3]) <= stop_distance
    report['travel'] = {'goal': [round(v, 2) for v in goal], 'legs': legs_taken,
                        'reached_goal_area': reached}
    return report['travel']
