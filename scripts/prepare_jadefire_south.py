"""Build the Jadefire South short-window plan from the reviewed Jadefire stage."""
import argparse
import json
import math
import os
from pathlib import Path

from agent_wow_rectangle_worker import points, validate_escape_points
from leveling_chain import _query_detour_surface_path


ANCHOR = [6547.33, -1046.21, 444.035]
RAMP = [6510.01123, -1032.63782, 431.38745]
LOWER = [[6508.0, -1012.0, 426.69489], [6499.0, -994.0, 431.23257]]
OUT_VIA = [RAMP, [6517.0, -1030.0, 428.61417], *LOWER]
BACK_VIA = [*reversed(LOWER), RAMP]


def corridor(stops):
    result = []
    for start, end in zip(stops, stops[1:]):
        part = _query_detour_surface_path(start, end, 1)
        if math.dist(part[0], start) > .5 or math.dist(part[-1], end) > .5:
            raise ValueError('unexpected Detour endpoint projection')
        # Use the confirmed anchor/connection coordinates, not the projected Z.
        part[0], part[-1] = start, end
        if any(abs(a[2] - b[2]) > min(.8, 1.25 * max(.05, math.dist(a[:2], b[:2])))
               for a, b in zip(part, part[1:])):
            raise ValueError(f'local corridor grade or step too steep: {start} → {end}')
        result.extend(part if not result else part[1:])
    if not validate_escape_points(points(result), stops[0], stops[-1]):
        raise ValueError('path failed bridge movement/return rules')
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('output', type=Path)
    args = p.parse_args()
    source = Path('data/stages/54_56_felwood_jadefire_run.json')
    spec = json.loads(source.read_text(encoding='utf-8'))
    os.environ.update(AGENT_WOW_NAV_INCLUDE_FLAGS='1', AGENT_WOW_NAV_CORRIDOR_AB='1')
    goal = spec['base']['goal']
    outbound = corridor([ANCHOR, *OUT_VIA, goal])
    inbound = corridor([goal, *BACK_VIA, ANCHOR])
    returns = []
    for entry in spec['reviewed_returns']:
        path = entry['path']
        join = next(i for i, pt in enumerate(path) if math.dist(pt, goal) <= .01)
        local = path[:join + 1]
        if not validate_escape_points(points(local + inbound[1:]), local[0], ANCHOR):
            raise ValueError(f"invalid local return: {entry.get('id')}")
        returns.append({**entry, 'path': local})
    spec.update(base={'login_anchor': ANCHOR, 'goal': goal, 'out': outbound, 'back': inbound},
                login_anchor=ANCHOR, goal=goal, refuge=ANCHOR, out_via=OUT_VIA, back_via=BACK_VIA,
                reviewed_returns=returns, corridor_mount_enabled=False, no_flee_pursuit=True,
                incoming_ranged_step_entries=[7111], corridor_pass_fightable=False,
                path_pass_fightable=False, patrol_stepping_stones=[], bow_assist_screen_yards=18.0,
                isolated_blocker_entries=[7108], anchor_defense_entries=[8958],
                area='Felwood - Jadefire Run (South anchor)',
                level_band=[52, 53],  # 7107 creature levels, not character progression levels.
                alternate_spawn_templates=[{'entry': 7108, 'name': 'Jadefire Betrayer',
                                            'type': 3, 'faction': 90, 'rank': 0}])
    spec['default_flags']['auto_town_service'] = False
    spec['jadefire_three_response'] = {
        'profiles': ['mixed_arms_burst', 'double_betrayer_retreat'], 'resume_in_field': True,
    }
    spec['jadefire_continuous'] = True
    spec['default_flags']['in_session_resume'] = True
    spec['field_leash_resume'] = True
    spec['consumables']['resupply']['enabled'] = False
    spec.pop('town_service', None)
    for key in ('offline_nav_review', 'area_inventory'):
        spec.pop(key, None)  # Remaining metadata was inherited from Bloodvenom.
    spec['legs'] = []  # Dynamic patrol consumes the reviewed Jadefire spawn asset.
    spec['patrol'] = []
    spec['local_anchor_review'] = {'source': str(source), 'return_paths': len(returns),
        'out_yards': round(sum(math.dist(a,b) for a,b in zip(outbound,outbound[1:])), 2),
        'back_yards': round(sum(math.dist(a,b) for a,b in zip(inbound,inbound[1:])), 2)}
    memory = args.output.with_name(f'{args.output.stem}_spawns.json')
    if '.cache' in memory.parts:
        p.error('output must be outside .cache so the spawn memory can pass stage preflight')
    if args.output.exists() or memory.exists():
        p.error('output plan and spawn memory must not already exist')
    seed = Path(spec['spawn_memory_file']).read_bytes()
    spec['spawn_memory_file'] = str(memory)
    with memory.open('xb') as f:
        f.write(seed)
    with args.output.open('x', encoding='utf-8') as f:
        json.dump(spec, f, indent=2, ensure_ascii=False)
        f.write('\n')
    print(json.dumps(spec['local_anchor_review']))


if __name__ == '__main__':
    main()
