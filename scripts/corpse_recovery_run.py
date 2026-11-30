"""Production corpse recovery: walk the ghost to the corpse, reclaim once, retreat.

The default recovery is running the corpse. This script never uses a spirit
healer. The reclaim point is derived at run time from the corpse the server
reports, so a corpse that moved since the last death is still handled. The
ghost route and the living retreat reuse validated corridors.
"""
import argparse
import json
import math
import time
from pathlib import Path
from agent_wow_session import PureNetworkBackend
from agent_wow_exit_recovery import finish_session
from agent_wow_travel import travel

ROOT = Path(__file__).resolve().parents[1]
RECLAIM_RADIUS = 39.0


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
    args = parser.parse_args()
    path = ROOT / f'results/pure_network/corpse_recovery_{args.run_id}.json'
    if path.exists():
        raise SystemExit('report exists; reconcile instead of repeating')
    backend = PureNetworkBackend(args.run_id)
    report = {'run_id': args.run_id, 'method': 'corpse reclaim; no spirit healer',
              'status': 'unknown'}
    def save(_=None):
        temp = path.with_suffix('.json.tmp')
        temp.write_text(json.dumps(report, indent=2), encoding='utf-8')
        temp.replace(path)
    try:
        backend.open()
        state = backend.drain()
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
        state = backend.drain()
        report['after'] = {'health': state['self'].get('health'),
                           'max_health': state['self'].get('max_health'),
                           'ghost': state['self'].get('ghost'),
                           'in_combat': state['self'].get('in_combat'),
                           'position': list((backend.submitted_position or [])[:3])}
        if report['after']['ghost'] or report['after']['health'] <= 0:
            raise RuntimeError('the character did not survive the retreat')
        report['status'] = 'recovered_and_safe'
    except Exception as exc:
        report['error'] = f'{type(exc).__name__}: {exc}'
    finally:
        finish_session(backend, report=report, hold_ownership=True, finish_budget_seconds=0,
                       checkpoint=save)
        save()
    print(json.dumps({k: report.get(k) for k in
                      ('status', 'error', 'corpse', 'reclaim_point', 'reclaim_distance',
                       'revived', 'after')}, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
