"""Production corpse recovery: walk the ghost to the corpse, reclaim once, retreat.

The default recovery is running the corpse. This script never uses a spirit
healer. The reclaim point is derived at run time from the corpse the server
reports, so a corpse that moved since the last death is still handled. The
ghost route and the living retreat reuse validated corridors.
"""
import argparse
import json
import math
import os
import sys
import time
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows unit test import
    fcntl = None

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

import agent_wow_session as session
from agent_wow_session import PureNetworkBackend
from agent_wow_exit_recovery import finish_session
from agent_wow_travel import travel

RECLAIM_RADIUS = 39.0


def configure_session_env():
    """Honor prebuilt AGENT_WOW_BRIDGE_DIR / nav binary overrides like the main worker."""
    bridge_dir = os.environ.get('AGENT_WOW_BRIDGE_DIR')
    if bridge_dir:
        session.folder = Path(bridge_dir)
        session.ensure_bridge_module = lambda: None
    nav_bin = os.environ.get('AGENT_WOW_NAV')
    if nav_bin:
        session.NAV = Path(nav_bin)


def _current_pos3(backend, state=None):
    for cand in (
        getattr(backend, 'submitted_position', None),
        getattr(backend, 'current_position', None),
        getattr(backend, 'observed_position', None),
        ((state or {}).get('self') or {}).get('position'),
    ):
        if cand and len(cand) >= 3:
            return [float(cand[0]), float(cand[1]), float(cand[2])]
    raise RuntimeError('unable to determine current character position')


def follow_detour_corridor(backend, corridor_xyz, *, phase, max_segment=12.0,
                           max_total=32.0, require_alive=False, save_fn=None):
    """Walk a pre-verified Detour corridor in bounded chunks via bridge.follow_path."""
    from agent_wow_rectangle_return import return_chunks, xyz

    moves = []
    target_end = [float(v) for v in corridor_xyz[-1][:3]]
    state = backend.drain()
    here = _current_pos3(backend, state)
    if math.dist(here, target_end) <= 0.1:
        return moves, here
    pts = [dict(zip('xyz', p[:3])) for p in corridor_xyz]
    chunks = return_chunks(pts, here, target_end, max_segment=max_segment, max_total=max_total)
    from agent_wow_surface import send_solved_follow_path
    for idx, chunk in enumerate(chunks):
        here = _current_pos3(backend, state)
        reply, solved_info = send_solved_follow_path(
            backend, chunk, run=True, origin=here, drain_between_chunks_fn=backend.drain,
        )
        land = (reply.get('result') or {}).get('submittedPosition')
        if not land:
            raise RuntimeError(f'{phase} chunk {idx} not accepted: {reply}')
        actual = [float(land[0]), float(land[1]), float(land[2])]
        backend.submitted_position = actual
        backend.current_position = actual
        if hasattr(backend, 'position_context'):
            backend.position_context.submitted(land, backend.cursor, f'{phase}_{idx}', time.monotonic())
        state = backend.drain()
        me = state['self']
        from agent_wow_surface import expected_solved_endpoint
        expected_end = expected_solved_endpoint(chunk[-1], solved_info)
        err = round(math.dist(actual, expected_end), 4)
        moves.append({
            'chunk': idx,
            'origin': here,
            'target': list(expected_end),
            'actual': actual,
            'err': err,
            'hp': me.get('health'),
            'ghost': me.get('ghost'),
            'in_combat': me.get('in_combat'),
            'cursor': backend.cursor,
            'epoch': time.time(),
        })
        if save_fn is not None:
            save_fn()
        if err > 0.15:
            raise RuntimeError(f'{phase} partial landing at chunk {idx}: err={err}')
        if require_alive and (me.get('ghost') or (me.get('health') or 0) <= 0):
            raise RuntimeError(f'{phase} died during living retreat at chunk {idx}')
    return moves, _current_pos3(backend, state)


def corpse_position(backend, timeout=20):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        backend.rpc('bridge.query_corpse', {})
        sample_until = time.monotonic() + 2
        while time.monotonic() < sample_until:
            state = backend.drain()
            for event in state.get('event_log', []):
                if event.get('kind') == 'corpse' and event.get('corpse', {}).get('found'):
                    corpse = event['corpse']
                    return {'map': corpse.get('map'),
                            'position': corpse.get('position_xyz'),
                            'corse_map': corpse.get('corpse_map')}
            time.sleep(.2)
    raise RuntimeError('corpse not confirmed by the server')


def hostiles_within(state, point, radius):
    found = []
    for obj in state.get('visible_objects', []):
        if obj.get('type_id') != 3 or obj.get('health', 0) <= 0:
            continue
        position = (obj.get('movement') or {}).get('position_xyzo') or []
        if len(position) >= 3 and math.dist(point[:3], position[:3]) <= radius:
            found.append({'guid': obj['guid'], 'entry': obj.get('entry'),
                          'level': obj.get('level')})
    return found


def load(path):
    return json.loads((ROOT / path).read_text(encoding='utf-8'))['path']


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--prefix', required=True,
                        help='Corridor JSON from the ghost start to the road corridor')
    parser.add_argument('--road', required=True,
                        help='Corridor JSON along the hunting road; the corpse is on it')
    parser.add_argument('--tail', required=True,
                        help='Corridor JSON from the road back to the safe town')
    parser.add_argument('--hostile-radius', type=float, default=25.0)
    parser.add_argument('--char-guid', default='9')
    parser.add_argument('--follow-corridor', action='store_true',
                        help='Walk pre-verified Detour corridors directly via bridge.follow_path for exact anchor landing')
    parser.add_argument('--wait-full-hp', action='store_true',
                        help='Wait at safe anchor until out of combat and full HP before logging out')
    parser.add_argument('--wait-full-hp-seconds', type=float, default=120.0)
    args = parser.parse_args()
    path = ROOT / f'results/pure_network/corpse_recovery_{args.run_id}.json'
    if path.exists():
        raise SystemExit('report exists; reconcile instead of repeating')
    lock_file = None
    if fcntl is not None:
        lock_path = ROOT / '.cache/level15_chain.lock'
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_file = lock_path.open('a+')
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    configure_session_env()
    backend = PureNetworkBackend(args.run_id, self_guid=str(args.char_guid))
    report = {'run_id': args.run_id, 'char_guid': str(args.char_guid),
              'method': 'corpse reclaim; no spirit healer',
              'status': 'unknown'}
    def save(_=None):
        temp = path.with_suffix('.json.tmp')
        temp.write_text(json.dumps(report, indent=2), encoding='utf-8')
        temp.replace(path)
    try:
        backend.open()
        state = backend.drain()
        if getattr(backend, 'surface_solver', None) is None:
            from agent_wow_surface import create_default_motion_solver
            map_id = int(((state or {}).get('login') or {}).get('map', 1))
            backend.surface_solver = create_default_motion_solver(map_id, mmaps_dir=session.MMAPS)
        me = state['self']
        report['before'] = {'health': me.get('health'), 'ghost': me.get('ghost'),
                            'in_combat': me.get('in_combat'), 'level': me.get('level')}
        if not me.get('ghost') and (me.get('health') or 0) > 0:
            raise RuntimeError('character is neither a ghost nor dead; no recovery needed')
        corpse = corpse_position(backend)
        report['corpse'] = corpse
        if not corpse.get('position'):
            raise RuntimeError('server did not report a corpse position')
        prefix = load(args.prefix)
        road = load(args.road)
        tail = load(args.tail)
        index = min(range(len(road)), key=lambda i: math.dist(road[i][:3], corpse['position']))
        reclaim = road[index]
        report['reclaim_point'] = [round(v, 3) for v in reclaim]
        report['reclaim_distance'] = round(math.dist(reclaim, corpse['position']), 3)
        if report['reclaim_distance'] > RECLAIM_RADIUS:
            raise RuntimeError('the corpse is not on the road corridor')
        inbound = prefix + road[:index + 1]
        outbound = list(reversed(road[index:])) + list(reversed(tail))[1:]
        report['plan'] = {
            'ghost_route_points': len(inbound),
            'retreat_points': len(outbound),
            'retreat_length_yards': round(sum(math.dist(a[:3], b[:3])
                                             for a, b in zip(outbound, outbound[1:])), 3)}
        state = backend.drain()
        nearby = hostiles_within(state, reclaim, args.hostile_radius)
        report['hostiles_near_reclaim'] = nearby
        report['ghost_leg'] = {}
        if args.follow_corridor:
            ghost_moves, landed = follow_detour_corridor(
                backend, inbound, phase='ghost_run', require_alive=False, save_fn=save)
            report['ghost_leg'] = {
                'mode': 'follow_corridor',
                'moves': ghost_moves,
                'landed': landed,
                'reclaim_gap': round(math.dist(landed, reclaim[:3]), 4),
            }
            if math.hypot(landed[0] - reclaim[0], landed[1] - reclaim[1]) > 0.2 or abs(landed[2] - reclaim[2]) > 1.5:
                raise RuntimeError('ghost did not reach the reclaim point')
        else:
            travel(backend, report=report['ghost_leg'], goal=reclaim, legs=120, radius=20,
                   stop_distance=3, validated_corridor=inbound)
            if not (report['ghost_leg'].get('travel') or {}).get('reached_goal_area'):
                raise RuntimeError('ghost did not reach the reclaim point')
        # Check the danger again at the moment of the reclaim: the walk takes
        # minutes and the area can change (2026-11-13 i4 died here).
        state = backend.drain()
        nearby = hostiles_within(state, reclaim, args.hostile_radius)
        report['hostiles_at_reclaim'] = nearby
        if nearby:
            raise RuntimeError('hostiles converged on the corpse; wait for a clear moment')
        report['at_reclaim'] = {'health': state['self'].get('health'),
                                'ghost': state['self'].get('ghost')}
        report['reclaim_dispatched'] = True
        save()
        report['reclaim_reply'] = backend.rpc('bridge.reclaim_corpse', {})
        deadline = time.monotonic() + 20
        alive = False
        while time.monotonic() < deadline:
            state = backend.drain()
            if not state['self'].get('ghost') and (state['self'].get('health') or 0) > 0:
                alive = True
                break
            time.sleep(.3)
        report['revived'] = alive
        if not alive:
            raise RuntimeError('reclaim did not revive the character')
        report['retreat'] = {}
        if args.follow_corridor:
            # Sprint immediately along the Detour-verified corridor onto the exact safe anchor.
            retreat_moves, landed = follow_detour_corridor(
                backend, outbound, phase='living_retreat', require_alive=True, save_fn=save)
            report['retreat'] = {
                'mode': 'follow_corridor',
                'moves': retreat_moves,
                'landed': landed,
                'anchor_dist': round(math.dist(landed, outbound[-1][:3]), 4),
            }
        else:
            # A corpse in a camp is re-claimed into a fight. The travel planner
            # refuses to move while in combat, so use the escape branch, which is
            # built for exactly this case.
            state = backend.drain()
            if state['self'].get('in_combat') is not False:
                from agent_wow_escape_control import retreat
                current = list((backend.submitted_position or backend.current_position
                                or backend.observed_position)[:3])
                evidence, _ = retreat(backend.rpc, backend.drain, outbound, current,
                                      route=outbound, wait_seconds=25)
                report['retreat']['escape'] = evidence
                landed = (evidence.get('movement') or [{}])[-1].get('result', {}).get('submittedPosition')
                if landed:
                    backend.submitted_position = list(landed)
            travel(backend, report=report['retreat'], goal=outbound[-1][:3], legs=140, radius=20,
                   stop_distance=6, validated_corridor=outbound)
        if args.wait_full_hp:
            hp_wait_start = time.monotonic()
            hp_deadline = hp_wait_start + float(args.wait_full_hp_seconds)
            while time.monotonic() < hp_deadline:
                state = backend.drain()
                me = state['self']
                if me.get('ghost') or (me.get('health') or 0) <= 0:
                    raise RuntimeError('character died while recovering HP at safe anchor')
                if me.get('in_combat') is False and (me.get('health') or 0) >= (me.get('max_health') or 1):
                    break
                time.sleep(0.5)
            report['full_hp_wait_seconds'] = round(time.monotonic() - hp_wait_start, 2)
        state = backend.drain()
        pos_after = list((backend.submitted_position or [])[:3])
        report['after'] = {'health': state['self'].get('health'),
                           'max_health': state['self'].get('max_health'),
                           'ghost': state['self'].get('ghost'),
                           'in_combat': state['self'].get('in_combat'),
                           'position': pos_after,
                           'anchor_dist': round(math.dist(pos_after, outbound[-1][:3]), 4) if len(pos_after) == 3 else None}
        if report['after']['ghost'] or report['after']['health'] <= 0:
            raise RuntimeError('the character did not survive the retreat')
        report['status'] = 'recovered_and_safe'
    except Exception as exc:
        report['error'] = f'{type(exc).__name__}: {exc}'
    finally:
        finish_session(backend, report=report, hold_ownership=True, finish_budget_seconds=0,
                       checkpoint=save)
        save()
        if lock_file is not None:
            lock_file.close()
    print(json.dumps({k: report.get(k) for k in
                      ('status', 'error', 'corpse', 'reclaim_point', 'reclaim_distance',
                       'revived', 'after')}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
