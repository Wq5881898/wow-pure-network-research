"""Offline builder, 14 yd/s physics verifier & :8817 corridor publisher for `40_43_tanaris_manual_v2`.

Fetches the expanded `塔纳利斯 40–43` / `巡逻路线` from :8817 (/api/v2/plans?tanaris),
preserves all user sparse waypoints and `edges` cycle topology, inherits r4's verified
high pre-pull HP & hard-fight config from data/stages/40_43_tanaris_manual.json (read-only),
and strictly enforces max_defend_level_delta=4 and multi_attacker_max_level_delta=4.

Writes ONLY new files:
  - data/stages/40_43_tanaris_manual_v2.json
  - data/stages/40_43_tanaris_manual_v2_spawns.json
NEVER touches data/stages/40_43_tanaris_manual.json or scripts/*.py.
"""
import argparse
import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))
if str(ROOT / 'tools') not in sys.path:
    sys.path.insert(0, str(ROOT / 'tools'))

import build_tanaris_manual_stages as bt

STAGE_ID = '40_43_tanaris_manual_v2'
SOURCE_PLAN_NAME = '塔纳利斯 40–43'
SOURCE_ROUTE_NAME = '巡逻路线'
CORRIDOR_OUT_NAME = f'{STAGE_ID}_corridor'
CORRIDOR_BACK_NAME = f'{STAGE_ID}_corridor_back'

OUT_VIA = [
    [-7080.0, -3755.0, 9.01602],
    [-7064.0, -3735.0, 9.77],
    [-7045.0, -3670.0, 15.1],
    [-7042.0, -3645.0, 13.5],
    [-7048.0, -3620.0, 11.2],
    [-7075.0, -3614.0, 9.5],
]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dry-run', action='store_true', help='Audit only; do not write files or publish')
    parser.add_argument('--publish', action='store_true', help='Submit v2 corridors to :8817 with overwrite=False and GET-verify match=True')
    args = parser.parse_args()

    # Load r4 stage read-only to inherit proven high pre-pull HP, consumables, town_service & hard-fight settings
    r4_path = ROOT / 'data/stages/40_43_tanaris_manual.json'
    r4 = json.loads(r4_path.read_text(encoding='utf-8'))

    plans = bt.fetch_plans_v2()
    plan = next((p for p in plans if p.get('name') == SOURCE_PLAN_NAME), None)
    if plan is None:
        plan = next((p for p in plans if bt._norm_name(p.get('name')) == bt._norm_name(SOURCE_PLAN_NAME)), None)
    if plan is None:
        raise RuntimeError(f'Plan {SOURCE_PLAN_NAME!r} not found in {bt.PLANS_V2_URL}')
    routes = (plan.get('data') or {}).get('routes') or []
    route = next((r for r in routes if r.get('name') == SOURCE_ROUTE_NAME), None)
    if route is None:
        raise RuntimeError(f'Route {SOURCE_ROUTE_NAME!r} not found in {SOURCE_PLAN_NAME!r}')

    raw_wps, raw_edges, cycle_order = bt.extract_ordered_cycle(route)
    ordered_raw = [raw_wps[i] for i in cycle_order]

    tanaris_all = bt.query_all_tanaris_creatures()
    spawns = bt.query_map_spawns(1)
    factions = bt.load_faction_table()
    ap_rows = bt._run_world_tsv(
        "SELECT c.id1, ct.name, c.position_x, c.position_y "
        "FROM creature c JOIN creature_template ct ON c.id1=ct.entry "
        "WHERE c.map=1 AND c.id1 IN (7823, 25916)"
    )
    alliance_pts = [(float(r[2]), float(r[3]), f'{r[0]}_{r[1]}') for r in ap_rows]

    maps_dir = Path('/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/maps')
    mmaps_dir = '/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/mmaps'
    liquid_map = bt.OutdoorLiquidMap(maps_dir, 1)
    solver = bt.create_default_motion_solver(1, mmaps_dir=mmaps_dir)

    try:
        # 1. Ground-calibrate all sparse waypoints (exact XY & edges cycle preserved)
        snapped_wps = []
        max_z_adj = 0.0
        for raw in ordered_raw:
            pt, _ = bt.snap_ground_z(raw, liquid_map, solver)
            snapped_wps.append(pt)
            max_z_adj = max(max_z_adj, abs(pt[2] - float(raw[2])))

        n_wps = len(snapped_wps)
        entry_idx = 0
        goal = snapped_wps[entry_idx]
        rot_wps = snapped_wps[entry_idx:] + snapped_wps[:entry_idx]
        sparse_legs = [[rot_wps[i], rot_wps[(i + 1) % n_wps]] for i in range(n_wps)]

        straight_len = sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in sparse_legs)
        if n_wps <= 17 or straight_len <= 622.0:
            raise RuntimeError(
                f'Expanded plan check failed: got {n_wps} waypoints / {straight_len:.1f} yd '
                f'(expected > 17 waypoints and > 622 yd)'
            )

        xs = [p[0] for p in rot_wps]
        ys = [p[1] for p in rot_wps]
        zs = [p[2] for p in rot_wps]
        mean_z = sum(zs) / len(zs)
        bounds = [
            int(math.floor((min(xs) - 50.0) / 5.0) * 5),
            int(math.ceil((max(xs) + 50.0) / 5.0) * 5),
            int(math.floor((min(ys) - 50.0) / 5.0) * 5),
            int(math.ceil((max(ys) + 50.0) / 5.0) * 5),
        ]
        x0, x1, y0, y1 = bounds

        anchor = list(r4['login_anchor'])
        old_goal = list(r4['goal'])
        entry_shift_yd = round(math.hypot(goal[0] - old_goal[0], goal[1] - old_goal[1]), 2)

        with bt.ResidentNav(1) as nav:
            # 2. Build & verify 14.0 yd/s mounted corridors
            out_snapped, out_dense = bt.snap_chain(nav, [anchor, *OUT_VIA, goal], liquid_map, solver)
            out_via = out_snapped[1:-1]
            back_via = list(reversed(out_via))

            out_5 = bt.resample_path_5yd(out_dense)
            out_5[0] = list(anchor)
            out_5[-1] = list(goal)
            for i in range(1, len(out_5) - 1):
                out_5[i], _ = bt.snap_ground_z(out_5[i], liquid_map, solver)
            back_5 = list(reversed(out_5))

            bt.return_chunks([dict(zip('xyz', p)) for p in out_5], anchor, goal)
            bt.return_chunks([dict(zip('xyz', p)) for p in back_5], goal, anchor)

            out_poly = bt.validate_route_polyline(out_5, max_slope_deg=35.0, max_z_step_yd=2.5, loop=False)
            back_poly = bt.validate_route_polyline(back_5, max_slope_deg=35.0, max_z_step_yd=2.5, loop=False)
            if not (out_poly['ok'] and back_poly['ok']):
                raise RuntimeError(f'{STAGE_ID}: corridor polyline check failed: out={out_poly}, back={back_poly}')

            out_solve = solver.solve_path(
                out_5[0], [{'x': p[0], 'y': p[1], 'z': p[2]} for p in out_5[1:]],
                allow_swim=False, run_speed=bt.MOUNT_SPEED_YPS, enable_gravity=True, reject_steep_climb=True,
            )
            back_solve = solver.solve_path(
                back_5[0], [{'x': p[0], 'y': p[1], 'z': p[2]} for p in back_5[1:]],
                allow_swim=False, run_speed=bt.MOUNT_SPEED_YPS, enable_gravity=True, reject_steep_climb=True,
            )
            for tag, sol in (('out', out_solve), ('back', back_solve)):
                s = sol.summary
                if s['fall_events'] != 0 or s['steep_count'] != 0 or s['swim_legs'] != 0:
                    raise RuntimeError(f'{STAGE_ID} {tag} 14yd/s solver gate failed: {s}')

            out_trim = [p for p in out_5 if math.hypot(p[0] - goal[0], p[1] - goal[1]) > 22.0]
            out_aud = bt.audit_corridor(out_5, spawns, factions, player_level=40)
            trim_aud = bt.audit_corridor(out_trim, spawns, factions, player_level=40) if len(out_trim) >= 2 else out_aud
            corr_mw, corr_sw = bt.max_water_along(out_5, liquid_map)
            min_alliance = {
                nm: round(min(math.hypot(p[0] - ax, p[1] - ay) for p in out_5), 1)
                for ax, ay, nm in alliance_pts
            }
            for nm, dist in min_alliance.items():
                if dist < 60.0:
                    raise RuntimeError(f'{STAGE_ID}: corridor too close to Alliance NPC {nm}: {dist}yd < 60yd')

            # 3. Verify Detour reachability, water depth, and slopes on EVERY sparse loop edge
            detour_len = 0.0
            min_leg_yd = math.inf
            max_leg_yd = 0.0
            max_detour_deg = 0.0
            max_detour_5s = 0.0
            max_loop_water = 0.0
            for a, b in sparse_legs:
                dxy = math.hypot(b[0] - a[0], b[1] - a[1])
                min_leg_yd = min(min_leg_yd, dxy)
                max_leg_yd = max(max_leg_yd, dxy)
                dense = nav.safe_hop(a, b)
                detour_len += sum(math.hypot(q[0] - p[0], q[1] - p[1]) for p, q in zip(dense, dense[1:]))
                max_detour_5s = max(max_detour_5s, bt.max_5yd_slope(dense))
                ewd, esw = bt.max_water_along(dense, liquid_map)
                max_loop_water = max(max_loop_water, ewd)
                if esw:
                    raise RuntimeError(f'{STAGE_ID}: unexpected swim edge along Tanaris desert loop')
                for p, q in zip(dense, dense[1:]):
                    sdxy = math.hypot(q[0] - p[0], q[1] - p[1])
                    if sdxy >= 0.5:
                        max_detour_deg = max(max_detour_deg, math.degrees(math.atan2(abs(q[2] - p[2]), sdxy)))
                bt.return_chunks([dict(zip('xyz', p)) for p in [a, b]], a, b)

        # 4. Along-route creature audit (30yd & 40yd) + loop alliance clearance
        loop_alliance = {
            nm: round(min(bt.segment_distance([ax, ay, mean_z], a, b) for a, b in sparse_legs), 1)
            for ax, ay, nm in alliance_pts
        }
        excl_set = set(bt.EXCLUDE_ENTRIES)
        friendly_factions = {29, 35, 83, 85, 188, 775, 1719, 1749, 1779}
        loop_mobs_40 = {}
        spawns_30 = 0
        spawns_40 = 0
        elites_near = []
        friendly_near = []
        for c in tanaris_all:
            if c['type'] == 8 or abs(c['z'] - mean_z) > 45.0:
                continue
            pos = c['position']
            pd = min(bt.segment_distance(pos, a, b) for a, b in sparse_legs)
            if c['rank'] > 0 and pd <= 120.0:
                elites_near.append({
                    'entry': c['entry'], 'name': c['name'], 'level': f"{c['min']}-{c['max']}",
                    'rank': c['rank'], 'dist_yd': round(pd, 1),
                })
            if pd <= 45.0 and (c['npcflag'] != 0 or c['faction'] in friendly_factions or c['entry'] in excl_set):
                friendly_near.append({
                    'entry': c['entry'], 'name': c['name'], 'level': f"{c['min']}-{c['max']}",
                    'faction': c['faction'], 'npcflag': c['npcflag'], 'dist_yd': round(pd, 1),
                })
            if pd <= 40.0 and c['npcflag'] == 0 and c['entry'] not in excl_set and c['faction'] not in friendly_factions:
                spawns_40 += 1
                if pd <= 30.0:
                    spawns_30 += 1
                rec = loop_mobs_40.setdefault(c['entry'], {
                    'entry': c['entry'],
                    'name': c['name'],
                    'level': f"{c['min']}-{c['max']}",
                    'rank': c['rank'],
                    'unit_class': c['unit_class'],
                    'faction': c['faction'],
                    'count_30yd': 0,
                    'count_40yd': 0,
                    'min_dist_yd': 999.0,
                })
                rec['count_40yd'] += 1
                if pd <= 30.0:
                    rec['count_30yd'] += 1
                rec['min_dist_yd'] = min(rec['min_dist_yd'], round(pd, 1))

        area_spawns = [
            {
                'spawn': c['spawn'],
                'entry': c['entry'],
                'faction': c['faction'],
                'type': c['type'],
                'rank': c['rank'],
                'min': c['min'],
                'max': c['max'],
                'x': c['x'],
                'y': c['y'],
                'z': c['z'],
                'respawn': c['respawn'],
                'wander': c['wander'],
                'name': c['name'],
                'position': c['position'],
            }
            for c in tanaris_all
            if x0 <= c['x'] <= x1 and y0 <= c['y'] <= y1
            and abs(c['z'] - mean_z) <= 45.0
            and c['entry'] not in excl_set
            and c['rank'] == 0
            and c['type'] != 8
            and c['npcflag'] == 0
            and c['faction'] not in friendly_factions
        ]

        # 5. Prepare spawn memory & stage JSON inheriting r4 tuning + hard <=+4 rule
        sweep_order = list(range(1, n_wps + 1))
        spawn_seed = {
            'bounds': [float(v) for v in bounds],
            'active_rects': [[float(v) for v in bounds]],
            'mode': 'patrol',
            'min_patrol_spots': min(10, max(5, n_wps // 2)),
            'cluster_radius': 15.0,
            'spot_radius': 20.0,
            'attack_radius': 30.0,
            'arrival_radius': 12.0,
            'respawn_estimate_seconds': 300.0,
            'tour': sweep_order,
            'sweep_ids': sweep_order,
            'tour_yards': round(straight_len, 1),
            'spots': [
                {
                    'id': idx,
                    'pos': pt,
                    'nav_pos': pt,
                    'entries': [],
                    'levels': list(r4['level_band']),
                }
                for idx, pt in enumerate(rot_wps, 1)
            ],
        }

        r4_single_ratios = {k: v for k, v in r4['single_attacker_engage_ratios'].items() if k != '5'}
        spec = {
            'stage_id': STAGE_ID,
            'profile': r4['profile'],
            'area': (
                f'Tanaris - Gadgetzan North-West Expanded Manual Unidirectional Sparse Loop '
                f'({n_wps} waypoints / {straight_len:.0f}yd from {SOURCE_PLAN_NAME} / {SOURCE_ROUTE_NAME}; '
                f'Lv40-43 pure melee desert beasts open-pool; max_defend_level_delta=4; '
                f'14 yd/s mounted east-gate corridor clear of 7823 & 25916)'
            ),
            'map': 1,
            'bounds': bounds,
            'login_anchor': anchor,
            'out_via': out_via,
            'goal': list(goal),
            'back_via': back_via,
            'refuge': anchor,
            'patrol': rot_wps,
            'allow_water_nav': False,
            'database_targets': True,
            'efficiency_first': True,
            'minimum_covered_spawns': 8,
            'cycle_patrol': True,
            'visible_patrol_hint': False,
            'start_level': r4['start_level'],
            'stop_level': r4['stop_level'],
            'field_seconds': r4['field_seconds'],
            'max_kills': r4['max_kills'],
            'combat_floor': r4['combat_floor'],
            'patrol_no_progress_seconds': r4['patrol_no_progress_seconds'],
            'progression': True,
            'short_step_approach': True,
            'reviewed_contact': True,
            'check_approach_chunk_exit': True,
            'reapproaches': r4['reapproaches'],
            'world_rows_file': r4['world_rows_file'],
            'min_start_health': r4['min_start_health'],
            'min_durability_ratio': r4['min_durability_ratio'],
            'spawn_memory_file': f'data/stages/{STAGE_ID}_spawns.json',
            'max_session_resumes': r4['max_session_resumes'],
            'default_flags': dict(r4['default_flags']),
            'entries': sorted({c['entry'] for c in area_spawns}),
            'level_band': list(r4['level_band']),
            'use_entry_allowlist': False,
            'prefer_near_level': True,
            'early_attack_on_approach': True,
            'max_target_level_delta': r4['max_target_level_delta'],
            'max_defend_level_delta': 4,
            'max_simultaneous_attackers': r4['max_simultaneous_attackers'],
            'multi_attacker_floor_ratio': r4['multi_attacker_floor_ratio'],
            'multi_attacker_engage_min_ratio': r4['multi_attacker_engage_min_ratio'],
            'multi_attacker_max_level_delta': 4,
            'single_attacker_engage_ratios': r4_single_ratios,
            'field_leash_resume': r4['field_leash_resume'],
            'field_leash_origin_block_seconds': r4['field_leash_origin_block_seconds'],
            'field_leash_origin_block_radius': r4['field_leash_origin_block_radius'],
            'exclude_entries': list(r4['exclude_entries']),
            'corridor_mount_enabled': True,
            'mount_spell_id': r4['mount_spell_id'],
            'white_vendor_trash_file': r4['white_vendor_trash_file'],
            'area_inventory': {'spawns': area_spawns},
            'base': {
                'route_id': STAGE_ID,
                'login_anchor': anchor,
                'goal': list(goal),
                'out': out_5,
                'back': back_5,
            },
            'legs': sparse_legs,
            'town_service': r4['town_service'],
            'consumables': r4['consumables'],
            'manual_route_meta': {
                'source_plan': plan.get('name'),
                'source_plan_revision': plan.get('revision'),
                'source_route_id': route.get('id'),
                'source_route_name': route.get('name'),
                'source': (plan.get('data') or {}).get('source', 'gadgetzan'),
                'loop': True,
                'sparse_waypoints': n_wps,
                'source_edges': raw_edges,
                'cycle_order': cycle_order,
                'entry_cycle_index': entry_idx,
                'entry_raw_index': cycle_order[entry_idx],
                'corridor_out_8817': CORRIDOR_OUT_NAME,
                'corridor_back_8817': CORRIDOR_BACK_NAME,
            },
            'pre_pull_hp_ratio': r4['pre_pull_hp_ratio'],
            'search_hp_ratio': r4['search_hp_ratio'],
            'search_move_hp_ratio': r4['search_move_hp_ratio'],
        }

        sp_path = ROOT / f'data/stages/{STAGE_ID}_spawns.json'
        stage_path = ROOT / f'data/stages/{STAGE_ID}.json'
        assert stage_path.name == '40_43_tanaris_manual_v2.json'
        assert sp_path.name == '40_43_tanaris_manual_v2_spawns.json'

        if not args.dry_run:
            sp_path.write_text(json.dumps(spawn_seed, indent=2) + '\n', encoding='utf-8')
            stage_path.write_text(json.dumps(spec, separators=(',', ':')) + '\n', encoding='utf-8')

        rep = {
            'dry_run': args.dry_run,
            'stage_id': STAGE_ID,
            'source_plan': plan.get('name'),
            'source_plan_revision': plan.get('revision'),
            'entry_shift_from_v1_yd': entry_shift_yd,
            'loop': {
                'waypoints': n_wps,
                'edges': len(raw_edges),
                'cycle_order': cycle_order,
                'goal': goal,
                'old_goal': old_goal,
                'straight_len_yd': round(straight_len, 1),
                'detour_len_yd': round(detour_len, 1),
                'min_leg_yd': round(min_leg_yd, 1),
                'max_leg_yd': round(max_leg_yd, 1),
                'max_detour_deg': round(max_detour_deg, 1),
                'max_detour_5yd_slope': round(max_detour_5s, 3),
                'max_water_yd': max_loop_water,
                'max_z_adj_yd': round(max_z_adj, 4),
                'loop_alliance_yd': loop_alliance,
            },
            'corridor_14yps': {
                'out_name': CORRIDOR_OUT_NAME,
                'back_name': CORRIDOR_BACK_NAME,
                'points': len(out_5),
                'length_yd': round(out_aud['length_yd'], 1),
                'poly_ok': out_poly['ok'] and back_poly['ok'],
                'max_slope_deg': round(max(float(out_poly.get('max_slope_deg_observed') or 0.0),
                                           float(back_poly.get('max_slope_deg_observed') or 0.0)), 1),
                'max_water_yd': corr_mw,
                'any_swim': corr_sw,
                'out_solve': {k: out_solve.summary[k] for k in ('fall_events', 'steep_count', 'swim_legs', 'fallback_nav', 'max_z_delta')},
                'back_solve': {k: back_solve.summary[k] for k in ('fall_events', 'steep_count', 'swim_legs', 'fallback_nav', 'max_z_delta')},
                'min_alliance_yd': min_alliance,
                'trim_hostile_blockers': trim_aud['hostile_blockers'],
            },
            'combat_policy': {
                'max_target_level_delta': spec['max_target_level_delta'],
                'max_defend_level_delta': spec['max_defend_level_delta'],
                'multi_attacker_max_level_delta': spec['multi_attacker_max_level_delta'],
                'multi_attacker_floor_ratio': spec['multi_attacker_floor_ratio'],
                'multi_attacker_engage_min_ratio': spec['multi_attacker_engage_min_ratio'],
                'pre_pull_hp_ratio': spec['pre_pull_hp_ratio'],
                'search_hp_ratio': spec['search_hp_ratio'],
                'search_move_hp_ratio': spec['search_move_hp_ratio'],
                'eat_below_hp_ratio': spec['consumables']['eat_below_hp_ratio'],
                'stop_hp_ratio': spec['consumables']['stop_hp_ratio'],
            },
            'spawns_30yd': spawns_30,
            'spawns_40yd': spawns_40,
            'area_inventory_count': len(area_spawns),
            'loop_mobs_40yd': sorted(loop_mobs_40.values(), key=lambda x: (-x['count_40yd'], x['entry'])),
            'elites_within_120yd': sorted(elites_near, key=lambda x: x['dist_yd'])[:8],
            'friendly_or_npc_within_45yd': sorted(friendly_near, key=lambda x: x['dist_yd'])[:8],
        }

        if args.publish and not args.dry_run:
            out_draft = bt.make_corridor_draft_v1('tanaris', out_5)
            back_draft = bt.make_corridor_draft_v1('tanaris', back_5)
            rep['route_library_8817'] = {
                'out': bt.post_and_verify_8817_no_overwrite(CORRIDOR_OUT_NAME, out_draft),
                'back': bt.post_and_verify_8817_no_overwrite(CORRIDOR_BACK_NAME, back_draft),
            }

        print(json.dumps(rep, ensure_ascii=False, indent=2))
    finally:
        solver.surface.close()


if __name__ == '__main__':
    main()
