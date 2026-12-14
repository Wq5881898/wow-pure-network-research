"""Create a local, one-pull overlay using the route from the r4 live capture."""
import argparse
import json
import math
from pathlib import Path

from agent_wow_jadefire_profiles import PROFILES, load_profiles
from agent_wow_jadefire_three_trial import FIRING_POINT
from agent_wow_rectangle_worker import points, validate_escape_points
from leveling_chain import _query_detour_surface_path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('output', type=Path)
    parser.add_argument('--stand-or-fall', action='store_true', help='Do not retreat on low HP during this one camp fight')
    parser.add_argument('--burst', action='store_true', help='Use the Arms multi-target rotation during the camp fight')
    parser.add_argument('--double-betrayer', action='store_true', help='Only pull when both camp melee slots rolled 7108')
    parser.add_argument('--response', action='append', choices=sorted(PROFILES),
                        help='Qualify the reactive handoff using this profile; repeat to enable multiple compositions')
    args = parser.parse_args()
    spec = json.loads(Path('data/stages/54_56_felwood_jadefire_south.json').read_bytes())
    spec.pop('jadefire_three_response', None)  # Qualification explicitly chooses its responses below.
    report = json.loads(Path('results/pure_network/trial_jadefire_south_smoke_r4_20261210_s1.json').read_bytes())
    leg = [spec['base']['goal']]
    for move in report['moves']:
        if move['phase'] in ('search', 'approach'):
            leg.extend([p[k] for k in 'xyz'] for p in move['points'])
    connector = _query_detour_surface_path(leg[-1], FIRING_POINT)
    if math.dist(connector[0], leg[-1]) > .15 or math.dist(connector[-1], FIRING_POINT) > .15:
        raise ValueError('firing point connector endpoint mismatch')
    leg.extend(connector[1:])
    leg[-1] = FIRING_POINT
    if not validate_escape_points(points(leg), leg[0], leg[-1]):
        raise ValueError('invalid r4 camp route')
    spec['jadefire_three_trial'] = {'route': leg, 'floor_ratio': 0.0 if args.stand_or_fall else .08}
    if args.burst:
        spec['jadefire_three_trial']['burst'] = True
    if args.double_betrayer:
        spec['jadefire_three_trial']['double_betrayer'] = True
    if args.response:
        spec['jadefire_three_response'] = {'profiles': args.response}
        load_profiles(spec)
    # The access corridor and the trial camp can both roll the id2 variant.
    spec.update(entries=[7107, 7108], field_seconds=600, max_kills=16,
                patrol_no_progress_seconds=240)
    with args.output.open('x', encoding='utf-8') as f:
        json.dump(spec, f, ensure_ascii=False)


if __name__ == '__main__':
    main()
