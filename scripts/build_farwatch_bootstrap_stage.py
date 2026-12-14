"""Generate the Far Watch smoke-test stage from local Detour and read-only world data."""
import argparse
import json
import math
from pathlib import Path

from agent_wow_field_guard import segment_distance
from agent_wow_rectangle_return import return_chunks
from leveling_chain import _query_detour_surface_path
from leveling_ops import query_map_spawns


ROOT = Path(__file__).resolve().parents[1]
STAGE = '12_13_barrens_farwatch'


def build():
    bootstrap = json.loads((ROOT / 'data/quest_routes/orc_warrior_bootstrap.json').read_text(encoding='utf-8'))
    anchor, entry, patrol, bounds, entries = (bootstrap['farwatch'][k] for k in
                                               ('anchor', 'entry', 'patrol', 'bounds', 'entries'))
    x0, x1, y0, y1 = bounds
    local = [s for s in query_map_spawns(1) if min(x0, anchor[0])-100 <= s['x'] <= x1+100
             and y0-100 <= s['y'] <= max(y1, anchor[1])+100]
    if not local:
        raise ValueError('world spawn review unavailable')

    def inside(s):
        return x0 <= s[0] <= x1 and y0 <= s[1] <= y1

    def leg(a, b, field):
        path = _query_detour_surface_path(a, b, 1)
        if math.dist(a, path[0]) > .01 or math.dist(b, path[-1]) > .01:
            raise ValueError('Detour projected endpoint does not match reviewed waypoint')
        if field and not all(inside(p) for p in path):
            raise ValueError('patrol leg leaves field')
        return_chunks([dict(zip('xyz', pt)) for pt in path], a, b)
        for spawn in local:
            pos = [spawn[k] for k in 'xyz']
            if field and spawn['entry'] in entries and spawn['rank'] == 0 and spawn['max'] <= 9:
                continue
            gate = max(5, min(45, 18 + spawn['max'] - 12)) + 3 + spawn['wander']
            if spawn['rank'] or spawn['max'] > 12:
                gate = max(35, gate)
            if min(segment_distance(pos, p, q) for p, q in zip(path, path[1:])) < gate:
                raise ValueError(f'unreviewed spawn {spawn["spawn"]} near path')
        return path

    out, back = leg(anchor, entry, False), leg(entry, anchor, False)
    nodes = [entry, *patrol]
    legs = [leg(a, b, True) for a, b in zip(nodes, nodes[1:]+nodes[:1])]
    spawns = [dict(s, position=[s[k] for k in 'xyz']) for s in local if s['entry'] in entries
              and s['rank'] == 0 and 7 <= s['min'] <= s['max'] <= 9 and inside([s[k] for k in 'xyz'])]
    coverage = {s['entry']: sum(1 for t in spawns if t['entry'] == s['entry'] and
                min(segment_distance(t['position'], p, q) for l in legs for p, q in zip(l, l[1:])) <= 30)
                for s in spawns}
    if coverage != {3126: 4, 3100: 2}:
        raise ValueError(f'static supply differs from reviewed six spawns: {coverage}')
    return dict(stage_id=STAGE, area='Far Watch south - six boar/scorpid clusters (offline smoke candidate)',
                character_profile=bootstrap['profile'], map=1, bounds=bounds,
                start_level=12, stop_level=13, field_seconds=600, max_kills=15,
                login_anchor=anchor, goal=entry, patrol=nodes, legs=legs,
                base=dict(route_id=STAGE, login_anchor=anchor, goal=entry, out=out, back=back),
                world_rows_file='data/world_creatures_map1.json',
                entries=entries, area_inventory={'spawns': spawns}, level_band=[7, 9],
                cycle_patrol=True, database_targets=True, progression=True, efficiency_first=True,
                short_step_approach=True, reviewed_contact=True, check_approach_chunk_exit=True, reapproaches=2,
                min_start_health=280, min_durability_ratio=.8, combat_floor=145,
                search_hp_ratio=.95, strict_field_recovery=True, max_simultaneous_attackers=1,
                max_target_level_delta=0, max_defend_level_delta=0, corridor_pass_fightable=False,
                path_pass_fightable=False, patrol_no_progress_seconds=120, entry_wait_seconds=0,
                bag_full_policy='xp', default_flags={'skip_gray_mobs': True, 'auto_loot': True,
                'warrior_combat': True})


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if not args.output.parent.is_dir():
        parser.error('output parent does not exist')
    result = build()
    with args.output.open('x', encoding='utf-8') as handle:
        json.dump(result, handle, separators=(',', ':'))
        handle.write('\n')
    print(f"{args.output}: {len(result['legs'])} patrol legs, {len(result['area_inventory']['spawns'])} static targets")
