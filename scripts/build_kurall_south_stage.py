"""Generate the Lv15-18 Kurall south plateau hunting stage from local Detour and world spawns."""
import argparse
import json
import math
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

from agent_wow_field_guard import segment_distance
from agent_wow_rectangle_return import return_chunks
from agent_wow_surface_plan import load_faction_table
from build_relay_auto import ResidentNav, audit_corridor, max_5yd_slope
from leveling_ops import query_map_spawns


STAGE = '15_18_barrens_kurall_south'
ANCHOR = [55.2058, -2695.68994, 92.33078]
BOUNDS = [315, 525, -3525, -3098]
ENTRIES = [3242, 3255, 3248, 4127]

# Reviewed Kurall south plateau road (shared prefix with 13_15 relay) -> flat plateau entry
VIA_SOUTH = [
    [62.97298, -2709.29883, 91.86044],
    [65.1111, -2754.22192, 93.43459],
    [85.33333, -2794.6665, 96.66043],
    [99.87871, -2837.33301, 95.86044],
    [125.33334, -2874.6665, 92.027],
    [118.0, -2915.0, 92.04469],
    [112.0, -2960.0, 96.59286],
    [115.0, -3005.0, 92.50254],
    [125.0, -3050.0, 93.55823],
    [145.0, -3095.0, 98.29762],
    [161.9407, -3136.99194, 91.99256],
    [220.0, -3145.0, 92.0],
    [280.0, -3145.0, 92.0],
    [325.0, -3150.0, 90.0],
]

# Flat-valley patrol loop inside BOUNDS (z ~ 89.4..95.0, avoiding west ridge and east cliff)
RAW_PATROL = [
    [325.0, -3150.0, 90.0],
    [415.0, -3120.0, 92.0],
    [500.0, -3185.0, 92.0],
    [425.0, -3220.0, 92.0],
    [415.0, -3300.0, 92.0],
    [415.0, -3370.0, 92.0],
    [465.0, -3495.0, 95.0],
    [410.0, -3465.0, 92.5],
    [400.0, -3365.0, 92.5],
    [400.0, -3245.0, 92.5],
    [375.0, -3190.0, 92.0],
]


def build():
    bootstrap = json.loads((ROOT / 'data/quest_routes/orc_warrior_bootstrap.json').read_text(encoding='utf-8'))
    x0, x1, y0, y1 = BOUNDS
    all_spawns = query_map_spawns(1)
    if not all_spawns:
        raise ValueError('world spawn review unavailable')
    factions = load_faction_table()

    local = [
        s for s in all_spawns
        if min(x0, ANCHOR[0]) - 120 <= s['x'] <= x1 + 120
        and min(y0, ANCHOR[1]) - 120 <= s['y'] <= max(y1, ANCHOR[1]) + 120
    ]

    # Collect approved Lv13-16 pure-melee beast targets inside BOUNDS
    targets = [
        dict(s, position=[s['x'], s['y'], s['z']])
        for s in local
        if s['entry'] in ENTRIES and s['rank'] == 0 and 13 <= s['min'] and s['max'] <= 16
        and x0 <= s['x'] <= x1 and y0 <= s['y'] <= y1
    ]
    if len(targets) < 12:
        raise ValueError(f'expected >= 12 targets in Kurall south plateau, found {len(targets)}')

    # Verify zero non-approved hostile, rare/elite, or Lv17+ hazards inside or within 45yd of BOUNDS
    for s in local:
        f = factions.get(s['faction'])
        is_hostile = bool(f and s.get('type') != 8 and (f[5] & 5 or 2 in f[6:10]))
        approved = s['entry'] in ENTRIES and s['rank'] == 0 and s['max'] <= 16
        if approved:
            continue
        if is_hostile or s['rank'] > 0 or s['max'] >= 17:
            dx = max(x0 - s['x'], 0.0, s['x'] - x1)
            dy = max(y0 - s['y'], 0.0, s['y'] - y1)
            dist_box = math.hypot(dx, dy)
            if dist_box < 45.0:
                raise ValueError(f'unapproved hazard {s["spawn"]} ({s["name"]}) too close to box: {dist_box:.1f}yd')

    with ResidentNav(1) as nav:
        out = nav.chain(ANCHOR, VIA_SOUTH)
        entry = out[-1]
        back = nav.chain(entry, list(reversed(VIA_SOUTH[:-1])) + [ANCHOR])
        if math.dist(out[0], ANCHOR) > 0.01 or math.dist(out[-1], entry) > 0.01:
            raise ValueError('out corridor endpoint mismatch')
        if math.dist(back[0], entry) > 0.01 or math.dist(back[-1], ANCHOR) > 0.01:
            raise ValueError('back corridor endpoint mismatch')

        return_chunks([dict(zip('xyz', pt)) for pt in out], ANCHOR, entry)
        return_chunks([dict(zip('xyz', pt)) for pt in back], entry, ANCHOR)

        # Audit out/back corridor against ALL hostile spawns at Lv15
        corridor_metrics = {}
        for label, path in (('out', out), ('back', back)):
            m = audit_corridor(path, local, factions, player_level=15)
            if m['hostile_blockers'] or m['strict_hostile_violations']:
                raise ValueError(f'{label} corridor failed Lv15 hostile audit: {m}')
            corridor_metrics[label] = m

        snapped = [entry]
        prev = entry
        for pt in RAW_PATROL[1:]:
            seg = nav.safe_hop(prev, pt)
            snapped.append(seg[-1])
            prev = seg[-1]

        legs = []
        for a, b in zip(snapped, snapped[1:] + snapped[:1]):
            leg = nav.safe_hop(a, b)
            if math.dist(leg[0], a) > 0.01 or math.dist(leg[-1], b) > 0.01:
                raise ValueError(f'patrol leg endpoint mismatch {a} -> {b}')
            if not all(x0 <= p[0] <= x1 and y0 <= p[1] <= y1 for p in leg):
                raise ValueError(f'patrol leg leaves bounds {a} -> {b}')
            if max_5yd_slope(leg) > 0.45:
                raise ValueError(f'patrol leg too steep ({max_5yd_slope(leg):.3f}): {a} -> {b}')
            return_chunks([dict(zip('xyz', pt)) for pt in leg], a, b)
            legs.append(leg)

    covered = sum(
        1 for t in targets
        if min(segment_distance(t['position'], p, q) for leg in legs for p, q in zip(leg, leg[1:])) <= 35.0
    )
    if covered < len(targets):
        raise ValueError(f'only {covered}/{len(targets)} targets within 35yd of patrol loop')

    spawn_seed = {
        'bounds': [float(v) for v in BOUNDS],
        'mode': 'patrol',
        'min_patrol_spots': 5,
        'cluster_radius': 18.0,
        'spot_radius': 20.0,
        'attack_radius': 30.0,
        'arrival_radius': 15.0,
        'respawn_estimate_seconds': 275.0,
        'tour': list(range(1, len(targets) + 1)),
        'spots': [
            {
                'id': idx,
                'pos': t['position'],
                'nav_pos': t['position'],
                'entries': [t['entry']],
                'levels': [t['min'], t['max']],
            }
            for idx, t in enumerate(targets, 1)
        ],
    }

    stage_spec = dict(
        stage_id=STAGE,
        area='The Barrens - Guard Kurall south plateau beasts (offline Lv15-18 candidate)',
        character_profile=bootstrap['profile'],
        map=1,
        bounds=BOUNDS,
        start_level=15,
        stop_level=18,
        field_seconds=600,
        max_kills=15,
        login_anchor=ANCHOR,
        goal=entry,
        patrol=snapped,
        legs=legs,
        base=dict(route_id=STAGE, login_anchor=ANCHOR, goal=entry, out=out, back=back),
        world_rows_file='data/world_creatures_map1.json',
        spawn_memory_file=f'data/stages/{STAGE}_spawns.json',
        entries=ENTRIES,
        area_inventory={'spawns': targets},
        level_band=[13, 16],
        cycle_patrol=True,
        database_targets=True,
        progression=True,
        efficiency_first=True,
        short_step_approach=True,
        reviewed_contact=True,
        check_approach_chunk_exit=True,
        reapproaches=2,
        min_start_health=320,
        min_durability_ratio=0.8,
        combat_floor=180,
        search_hp_ratio=0.95,
        strict_field_recovery=True,
        max_simultaneous_attackers=1,
        max_target_level_delta=1,
        max_defend_level_delta=1,
        corridor_pass_fightable=False,
        path_pass_fightable=False,
        patrol_no_progress_seconds=120,
        entry_wait_seconds=0,
        bag_full_policy='xp',
        default_flags={
            'engage_on_contact_trial': True,
            'bounded_add_trial': True,
            'skip_gray_mobs': True,
            'dynamic_patrol': True,
            'auto_loot': True,
            'warrior_combat': True,
        },
    )

    loop_len = sum(math.dist(p, q) for leg in legs for p, q in zip(leg, leg[1:]))
    out_len = sum(math.dist(p, q) for p, q in zip(out, out[1:]))
    metrics = {
        'out_yd': round(out_len, 2),
        'loop_yd': round(loop_len, 2),
        'patrol_legs': len(legs),
        'targets': len(targets),
        'covered_within_35yd': covered,
        'min_corridor_hostile_margin_yd': min(
            corridor_metrics['out']['min_hostile_margin_yd'],
            corridor_metrics['back']['min_hostile_margin_yd'],
        ),
        'max_patrol_5yd_slope': round(max(max_5yd_slope(leg) for leg in legs), 3),
        'max_corridor_5yd_slope': round(max(max_5yd_slope(p) for p in (out, back)), 3),
    }
    return stage_spec, spawn_seed, metrics


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=ROOT / f'data/stages/{STAGE}.json')
    parser.add_argument('--spawns-output', type=Path, default=ROOT / f'data/stages/{STAGE}_spawns.json')
    parser.add_argument('--overwrite', action='store_true')
    args = parser.parse_args()
    spec, seed, metrics = build()
    mode = 'w' if args.overwrite else 'x'
    with args.output.open(mode, encoding='utf-8') as handle:
        json.dump(spec, handle, separators=(',', ':'))
        handle.write('\n')
    with args.spawns_output.open(mode, encoding='utf-8') as handle:
        json.dump(seed, handle, indent=2)
        handle.write('\n')
    print(json.dumps({'stage': str(args.output), 'spawns': str(args.spawns_output), 'metrics': metrics}, ensure_ascii=False))
