"""Direct surface escape geometry, monotonic separation checks, and bounded corridor exits."""
import math
from agent_wow_escape_control import _chunks, _chunk_ok
from agent_wow_field_guard import CandidateRouteUnavailable
from agent_wow_observed_nav import PlanningYield


def xyz(point):
    return [point[k] for k in ('x', 'y', 'z')] if isinstance(point, dict) else list(point[:3])


def shape(points, origin, enemy, anchor):
    if not points or math.dist(xyz(points[0]), origin) > 0.15:
        return False, 'actual origin discontinuity'
    here = origin
    walk = 0.0
    peak = math.dist(origin, enemy)
    initial = peak
    covered = False
    for chunk in _chunks(points, origin):
        if not _chunk_ok(chunk, here):
            return False, 'bridge invalid'
        here = xyz(chunk[-1])
    if math.dist(here, anchor) > 1.0:
        return False, 'safe endpoint missing'
    here = origin
    for p in points:
        pos = xyz(p)
        walk += math.dist(here, pos)
        here = pos
        dist = math.dist(pos, enemy)
        if dist < initial - 0.3:
            return False, 'first50 enters closer than start'
        if peak - dist > 1.0:
            return False, 'first50 loses separation'
        if peak >= 8.0 and dist < 6.0:
            return False, 'first50 returns to melee'
        peak = max(peak, dist)
        if walk >= 50.0:
            covered = True
            break
    if not covered or peak < initial + 20.0:
        return False, 'insufficient full first50 separation'
    return True, 'full first50 monotonic separation; complete endpoint and bridge'


def short_chunks(points, origin):
    """Split first 55 yd into <=7 yd legal synchronous RPC chunks."""
    out = []
    prefix = []
    tail = []
    walk = 0.0
    prev = origin
    for p in points:
        walk += math.dist(prev, xyz(p))
        prev = xyz(p)
        (prefix if walk <= 55.0 else tail).append(p)
    first = _chunks(prefix, origin, max_total=7)
    if first:
        out += first
        here = xyz(first[-1][-1])
    else:
        here = origin
    if tail:
        out += _chunks(tail, here)
    return out


def choices(back, enemy, limit=25):
    result = []
    walk = 0.0
    last = -1e9
    prev = back[0]
    for i, p in enumerate(back):
        walk += math.dist(prev, p)
        prev = p
        if i and walk >= 40.0 and math.dist(p, enemy) > 35.0 and walk - last >= 35.0:
            result.append((i, p, walk))
            last = walk
    if len(result) > limit:
        result = [result[round(i * (len(result) - 1) / (limit - 1))] for i in range(limit)]
    return result


def _endpoint_projection_ok(req, proj):
    dxy = math.hypot(proj[0] - req[0], proj[1] - req[1])
    dz = abs(proj[2] - req[2])
    if dxy <= 0.6:
        return dz <= 2.5
    return math.hypot(dxy, dz) <= 1.0


def surface(backend, start, destination):
    raw = backend._nav(start, destination)
    samples = raw.get('surface_samples')
    if not samples or not _endpoint_projection_ok(start, samples[0]) or not _endpoint_projection_ok(destination, samples[-1]):
        raise RuntimeError('endpoint projection >1')
    waypoints = [list(p[:3]) for p in samples]
    while len(waypoints) > 1 and math.hypot(waypoints[0][0] - start[0], waypoints[0][1] - start[1]) < 0.05:
        waypoints.pop(0)
    if waypoints and math.hypot(waypoints[-1][0] - destination[0], waypoints[-1][1] - destination[1]) < 0.05:
        waypoints[-1] = list(destination[:3])
    path = [dict(zip(('x', 'y', 'z'), start))] + backend._densify(
        dict(raw, waypoints=waypoints), start, slope_tolerance=0.7
    )
    here = start
    for chunk in _chunks(path, start):
        if not _chunk_ok(chunk, here):
            raise RuntimeError('bridge invalid')
        here = xyz(chunk[-1])
    return path


def build(backend, here, enemy, anchor, route, clear, *, clear_exit=None):
    failures = []
    for i, node, arc in choices(route['back'], enemy):
        try:
            connector = surface(backend, enemy, node)
            enemy_exit = connector + [dict(zip(('x', 'y', 'z'), p)) for p in route['back'][i + 1:]]
            enemy_ok, enemy_why = shape(enemy_exit, enemy, enemy, anchor)
            if not enemy_ok:
                raise RuntimeError(enemy_why)
            samples = [xyz(p) for p in connector if 2.0 <= math.dist(xyz(p), enemy) <= 3.0]
            if not samples:
                raise RuntimeError('no real surface contact')
            point = min(samples, key=lambda p: abs(math.dist(p, enemy) - 2.7))
            back = surface(backend, point, node) + [dict(zip(('x', 'y', 'z'), p)) for p in route['back'][i + 1:]]
            ok, why = shape(back, point, enemy, anchor)
            if not ok:
                raise RuntimeError(why)
            if not (clear_exit or clear)(point, back):
                raise RuntimeError('escape live risk')
            for kind in ('shortest', 'corridor'):
                approach = (
                    surface(backend, here, point)
                    if kind == 'shortest'
                    else surface(backend, here, node) + surface(backend, node, point)[1:]
                )
                if clear(here, approach):
                    return {
                        'point': point,
                        'approach': approach,
                        'exit_index': i,
                        'exit_arc': arc,
                        'kind': kind,
                        'escape': {
                            'origin': point,
                            'points': back,
                            'safe_anchor': anchor,
                            'near_anchor': node,
                            'enemy_reference': enemy,
                            'shape_check': why,
                            'source': 'diverse35 surface exit',
                        },
                    }
            failures.append('approach live risk')
        except PlanningYield:
            raise
        except RuntimeError as exc:
            failures.append(str(exc))
    raise CandidateRouteUnavailable('diverse exits exhausted: ' + ';'.join(failures))
