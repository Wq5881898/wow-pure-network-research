"""Replay a reviewed rectangle contact from saved packets, without login."""
import argparse
import json
import math
from pathlib import Path
import sys

sys.path.insert(0, '.cache')
from agent_wow_attackers import active_attackers
from agent_wow_worldstate import IncrementalWorld
from diverse18_direct import build, xyz
from rectangle18_east_plan import fs, nav, rows
from rectangle18_worker import allowed, configure, estimated_position, field_path, reviewed_exit_risks
from field_movement_guard import assess


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('plan', type=Path)
    parser.add_argument('run')
    parser.add_argument('sequence', type=int)
    parser.add_argument('guid')
    parser.add_argument('origin', nargs=3, type=float)
    args = parser.parse_args()
    configure('offline_contact', args.plan)
    route = json.loads(args.plan.read_text())['base']
    capture = json.loads(Path(f'results/pure_network/agent_wow_bridge_{args.run}.packets.json').read_text())
    packets = [p for p in capture['packets'] if p['sequence'] <= args.sequence]
    state = IncrementalWorld(capture['session_id'], '9').apply(packets)
    state['transport_poll'] = {'caught_up': True}
    now = packets[-1]['monotonic_ms']
    target = next(o for o in state['visible_objects'] if o['guid'] == args.guid)
    ref, _ = estimated_position(target, now)
    hostile = {r['entry'] for r in rows if r['type'] != 8 and (fs[r['faction']][5] & 5 or 2 in fs[r['faction']][6:10])}
    attackers = {o['guid'] for o in active_attackers(state, '9')}
    anchor = route['back'][-1]
    print({'sequence': args.sequence, 'guid': args.guid, 'distance': math.dist(args.origin, ref), 'eligible': allowed(target, ref, args.origin)})
    if not allowed(target, ref, args.origin) or attackers:
        return 1

    def approach(origin, path):
        return field_path(origin, path) and not any(r['blocked'] for r in assess(state, origin, path, target, hostile, now, attackers, selected_min=16))

    def escape(origin, path):
        risks = reviewed_exit_risks(state, origin, path, target, hostile, now, attackers, anchor)
        if risks:
            print({'exit_blockers': risks})
        return not risks

    plan = build(nav, args.origin, ref, anchor, route, approach, clear_exit=escape)
    print({'contact': plan['point'], 'approach_samples': len(plan['approach']), 'exit_samples': len(plan['escape']['points']), 'endpoint': xyz(plan['escape']['points'][-1])})
    return 0


if __name__ == '__main__':
    sys.exit(main())
