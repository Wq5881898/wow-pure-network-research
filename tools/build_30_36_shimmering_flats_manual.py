"""Offline builder, verifier & :8817 corridor publisher for Lv30-36 Thousand Needles - Shimmering Flats manual sparse loop.

Strictly offline: never opens a game session, never modifies game DB, never touches scripts/*.py,
and never overwrites 30_36_thousand_needles_shimmering_flats_5yd (local or on :8817).
Run inside WSL WoWLab where ResidentNav(1), OutdoorLiquidMap(1), and motion surface solver are available.
"""
import argparse
import json
import math
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

from agent_wow_field_guard import segment_distance
from agent_wow_liquid import OutdoorLiquidMap
from agent_wow_rectangle_return import return_chunks
from agent_wow_route_guard import validate_route_polyline
from agent_wow_surface import create_default_motion_solver
from agent_wow_surface_plan import load_faction_table
from build_barrens_12_20_5yd_candidates import resample_path_5yd
from build_relay_auto import ResidentNav, audit_corridor, max_5yd_slope
from leveling_ops import _run_world_tsv, query_map_spawns

STAGE_ID = '30_36_thousand_needles_shimmering_flats_manual'
SOURCE_PLAN_NAME = '30_36_thousand_needles_shimmering_flats_5yd'
SOURCE_ROUTE_NAME = '巡逻路线人工'
PLANS_V2_URL = 'http://100.116.145.92:8817/api/v2/plans?thousand-needles'
ROUTE_LIB_URL = 'http://100.116.145.92:8817/route-library?thousand-needles'
CORRIDOR_OUT_NAME = f'{STAGE_ID}_corridor'
CORRIDOR_BACK_NAME = f'{STAGE_ID}_corridor_back'

# Exact Mirage Raceway neutral anchor (0.000 yd parity with existing 5yd stage & Ora's logout pos)
ANCHOR = [-6218.44629, -3968.57983, -58.75008]
VENDOR_ENTRY = 3053
VENDOR_NAME = 'Synge'
VENDOR_POS = [-6225.51, -3970.78, -58.667]
RAW_VENDOR_STAND = [-6223.2, -3970.0, -58.667]

# Bounds enclosing all 24 sparse waypoints [-5762.0..-5478.9, -3921.3..-3568.8] with >=43yd margin
BOUNDS = [-5805, -5435, -3965, -3525]

# Only hard dangers excluded: rares, rare elites, Alliance NPC, quest chicken.
# Neutral turtles (4142/4144/4143) and ordinary Lv30-35 mobs are intentionally NOT excluded:
# near-level hunted via max_target_level_delta=1, over-level skipped actively & defended if aggroed via max_defend_level_delta=5.
EXCLUDE_ENTRIES = [
    4132,  # Silithid Ravager (Lv36 rare, rank=4)
    5935,  # Ironeye the Invincible (Lv37 rare elite, rank=2)
    5937,  # Vile Sting (Lv35 rare elite, rank=2)
    6626,  # "Plucky" Johnson (Lv1 quest chicken)
    9238,  # Quentin (Lv40 Alliance NPC, fac=80)
]

# Proven safe Mirage Raceway west-north exit highway avoiding structures, Quentin [-6158.6,-3880.6],
# Swirling Vortex [-6059.8,-3835.9], and southern hostile clusters; merges cleanly into optimal loop entry.
RAW_OUT_VIA_BASE = [
    [-6255.0, -3955.0, -58.74],
    [-6290.0, -3895.0, -62.39],
    [-6285.0, -3800.0, -58.74],
    [-6235.0, -3745.0, -58.74],
    [-6140.0, -3725.0, -58.50],
    [-6025.0, -3725.0, -59.23],
    [-5945.0, -3685.0, -59.62],
    [-5875.0, -3665.0, -59.24],
    [-5820.0, -3645.0, -58.64],
    [-5785.0, -3645.0, -58.71],
]


def fetch_manual_route():
    with urllib.request.urlopen(PLANS_V2_URL, timeout=15) as resp:
        plans = json.loads(resp.read().decode('utf-8'))
    plan = next((p for p in plans if p.get('name') == SOURCE_PLAN_NAME), None)
    if plan is None:
        raise RuntimeError(f'Plan {SOURCE_PLAN_NAME!r} not found at {PLANS_V2_URL}')
    routes = (plan.get('data') or {}).get('routes') or []
    route = next((r for r in routes if r.get('name') == SOURCE_ROUTE_NAME), None)
    if route is None:
        raise RuntimeError(f'Route {SOURCE_ROUTE_NAME!r} not found in {SOURCE_PLAN_NAME!r}')
    wps = [list(w['xyz']) for w in (route.get('waypoints') or [])]
    if len(wps) < 3:
        raise RuntimeError(f'Route {SOURCE_ROUTE_NAME!r} has too few waypoints: {len(wps)}')
    return route, wps


def snap_ground_z(pt, liquid_map, solver=None):
    """Preserve exact XY; calibrate Z against local .map/VMap ground surface."""
    x, y, z = float(pt[0]), float(pt[1]), float(pt[2])
    gz = None
    source = 'raw'
    if solver is not None:
        try:
            q = solver.surface.ground(x, y, z)
            if q is not None and math.isfinite(float(q[2])):
                gz = float(q[2])
                source = 'surface_solver'
        except Exception:
            pass
    if gz is None and liquid_map is not None:
        ts = liquid_map.terrain_sample(x, y)
        if ts and ts.get('ground_z') is not None:
            gz = float(ts['ground_z'])
            source = 'map_adt'
    if gz is None:
        gz = z
    return [round(x, 5), round(y, 5), round(gz, 5)], source


def snap_chain(nav, pts, liquid_map=None):
    dense_all = []
    snapped = []
    gpts = []
    for p in pts:
        if liquid_map is not None:
            ts = liquid_map.terrain_sample(p[0], p[1])
            gz = round(float(ts['ground_z']), 5) if ts and ts.get('ground_z') is not None else float(p[2])
            gpts.append([float(p[0]), float(p[1]), gz])
        else:
            gpts.append(list(p))
    seg0 = nav.safe_hop(gpts[0], gpts[1])
    snapped.append([round(v, 5) for v in seg0[0]])
    snapped.append([round(v, 5) for v in seg0[-1]])
    dense_all.extend(seg0)
    prev = seg0[-1]
    for i, pt in enumerate(gpts[2:], 2):
        seg = nav.safe_hop(prev, pt)
        snapped.append([round(v, 5) for v in seg[-1]])
        dense_all.extend(seg[1:])
        prev = seg[-1]
    return snapped, dense_all


def make_corridor_draft_v1(source, pts):
    wps = [{'xyz': [round(float(p[0]), 3), round(float(p[1]), 3), round(float(p[2]), 3)]} for p in pts]
    edges = [[i, i + 1] for i in range(len(wps) - 1)]
    return {
        'schema': 'patrol-draft/v1',
        'source': source,
        'loop': False,
        'waypoints': wps,
        'edges': edges,
    }


def post_and_verify_8817_no_overwrite(name, draft):
    """Submit a NEW route to :8817 with overwrite=False and GET-verify exact match."""
    if name == SOURCE_PLAN_NAME:
        raise RuntimeError(f'REFUSING to touch protected plan {SOURCE_PLAN_NAME!r}')
    payload = json.dumps({'action': 'save', 'name': name, 'data': draft, 'overwrite': False}).encode('utf-8')
    req = urllib.request.Request(
        ROUTE_LIB_URL,
        data=payload,
        headers={'Content-Type': 'application/json'},
        method='POST',
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        save_res = json.loads(resp.read().decode('utf-8'))

    with urllib.request.urlopen(ROUTE_LIB_URL, timeout=15) as resp:
        items = json.loads(resp.read().decode('utf-8'))
    found = next((x for x in items if x.get('name') == name), None)
    match = (found is not None and found.get('data') == draft)
    return {
        'name': name,
        'overwrite': False,
        'save_res': save_res,
        'found': found is not None,
        'match': match,
        'waypoints': len(draft['waypoints']),
        'edges': len(draft['edges']),
    }


def query_all_sf_creatures():
    sql = (
        "SELECT c.guid, c.id1, ct.name, ct.faction, ct.type, ct.rank, "
        "ct.minlevel, ct.maxlevel, ct.npcflag, ct.unit_flags, "
        "c.position_x, c.position_y, c.position_z, c.spawntimesecs, c.wander_distance "
        "FROM creature c JOIN creature_template ct ON c.id1=ct.entry "
        "WHERE c.map=1 AND c.position_x BETWEEN -6450 AND -5300 "
        "AND c.position_y BETWEEN -4200 AND -3450 "
        "ORDER BY c.guid"
    )
    out = []
    for r in _run_world_tsv(sql):
        if len(r) < 15:
            continue
        out.append({
            'spawn': int(r[0]),
            'entry': int(r[1]),
            'name': r[2],
            'faction': int(r[3]),
            'type': int(r[4]),
            'rank': int(r[5]),
            'min': int(r[6]),
            'max': int(r[7]),
            'npcflag': int(r[8]),
            'unit_flags': int(r[9]),
            'x': float(r[10]),
            'y': float(r[11]),
            'z': float(r[12]),
            'respawn': int(r[13]),
            'wander': float(r[14]),
            'position': [float(r[10]), float(r[11]), float(r[12])],
        })
    return out


def choose_optimal_entry(nav, snapped_wps, spawns, factions, liquid_map):
    """Evaluate western entry candidates on 巡逻路线人工 and pick cleanest corridor."""
    # Candidate loop indices nearest the west approach highway (idx 5, 6, 7, 8)
    candidates = []
    for idx in (7, 8, 5, 6):
        goal = snapped_wps[idx]
        if idx == 8:
            via = RAW_OUT_VIA_BASE[:-2] + [[-5845.0, -3685.0, -58.71], [-5795.0, -3725.0, -58.71]]
        elif idx == 7:
            via = RAW_OUT_VIA_BASE[:-1] + [[-5775.0, -3645.0, -58.71]]
        elif idx == 5:
            via = RAW_OUT_VIA_BASE + [[-5745.0, -3620.0, -58.71]]
        else:
            via = RAW_OUT_VIA_BASE[:-1] + [[-5780.0, -3655.0, -58.71], [-5735.0, -3665.0, -58.71]]
        out_snapped, out_dense = snap_chain(nav, [ANCHOR, *via, goal], liquid_map)
        aud = audit_corridor(out_dense, spawns, factions, player_level=31)
        # Also check strict violations excluding the final 15yd inside the field arrival at goal
        trim_dense = [p for p in out_dense if math.hypot(p[0] - goal[0], p[1] - goal[1]) > 15.0]
        aud_transit = audit_corridor(trim_dense, spawns, factions, player_level=31) if len(trim_dense) >= 2 else aud
        candidates.append({
            'idx': idx,
            'goal': goal,
            'via': via,
            'length_yd': round(aud['length_yd'], 1),
            'full_strict_v': len(aud['strict_hostile_violations']),
            'full_blockers': aud['hostile_blockers'],
            'full_margin_yd': round(aud['min_hostile_margin_yd'], 1),
            'transit_strict_v': len(aud_transit['strict_hostile_violations']),
            'transit_blockers': aud_transit['hostile_blockers'],
            'transit_margin_yd': round(aud_transit['min_hostile_margin_yd'], 1),
            'transit_violations': aud_transit['strict_hostile_violations'][:3],
        })
    candidates.sort(key=lambda c: (c['transit_strict_v'], c['transit_blockers'], c['full_strict_v'], c['length_yd']))
    return candidates[0], candidates


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--publish', action='store_true', help='Submit new corridors to :8817 with overwrite=False and verify match=True')
    parser.add_argument('--entry-idx', type=int, default=None, help='Optional manual override for loop entry waypoint index (0..23)')
    args = parser.parse_args()

    route_meta, raw_wps = fetch_manual_route()
    spawns = query_map_spawns(1)
    sf_all = query_all_sf_creatures()
    factions = load_faction_table()

    maps_dir = Path('/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/maps')
    mmaps_dir = '/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/mmaps'
    liquid_map = OutdoorLiquidMap(maps_dir, 1) if maps_dir.is_dir() else None
    solver = create_default_motion_solver(1, mmaps_dir=mmaps_dir)

    try:
        # 1. Ground-calibrate all 24 sparse waypoints (preserving exact XY & order)
        snapped_wps = []
        z_sources = {}
        max_z_adj = 0.0
        max_wp_water = 0.0
        for raw in raw_wps:
            pt, src = snap_ground_z(raw, liquid_map, solver)
            snapped_wps.append(pt)
            z_sources[src] = z_sources.get(src, 0) + 1
            max_z_adj = max(max_z_adj, abs(pt[2] - float(raw[2])))
            if liquid_map is not None:
                ts = liquid_map.terrain_sample(pt[0], pt[1])
                if ts:
                    max_wp_water = max(max_wp_water, float(ts.get('water_depth', 0.0)))

        # Verify all 24 sparse waypoints are strictly inside BOUNDS
        x0, x1, y0, y1 = BOUNDS
        for i, p in enumerate(snapped_wps):
            if not (x0 <= p[0] <= x1 and y0 <= p[1] <= y1):
                raise ValueError(f'Waypoint {i} {p} outside BOUNDS {BOUNDS}')

        with ResidentNav(1) as nav:
            # 2. Choose optimal loop entry point & build outbound/return corridors
            best_entry, entry_candidates = choose_optimal_entry(nav, snapped_wps, spawns, factions, liquid_map)
            if args.entry_idx is not None:
                best_entry = next(c for c in entry_candidates if c['idx'] == args.entry_idx)
            entry_idx = best_entry['idx']
            goal = snapped_wps[entry_idx]

            # Rotate sparse loop to start at optimal entry point (EXACT unidirectional cyclic order preserved!)
            rot_wps = snapped_wps[entry_idx:] + snapped_wps[:entry_idx]

            # Town service vendor path (exact parity with Mirage Raceway anchor -> 3053 Synge)
            to_v_dense = nav.safe_hop(ANCHOR, RAW_VENDOR_STAND)
            vendor_stand = [round(v, 5) for v in to_v_dense[-1]]
            from_v_dense = nav.safe_hop(vendor_stand, ANCHOR)
            to_vendor = [[round(v, 5) for v in p] for p in to_v_dense]
            from_vendor = [[round(v, 5) for v in p] for p in from_v_dense]
            to_vendor[0] = list(ANCHOR)
            from_vendor[-1] = list(ANCHOR)

            # Outbound & return corridor (Detour -> ~5yd resample)
            out_snapped, out_dense = snap_chain(nav, [ANCHOR, *best_entry['via'], goal], liquid_map)
            out_via = out_snapped[1:-1]
            back_via = list(reversed(out_via))
            _, back_dense = snap_chain(nav, [goal, *back_via, ANCHOR], liquid_map)

            out_5 = resample_path_5yd(out_dense)
            back_5 = resample_path_5yd(back_dense)
            out_5[0] = list(ANCHOR)
            out_5[-1] = list(goal)
            back_5[0] = list(goal)
            back_5[-1] = list(ANCHOR)

            # Re-snap corridor interior Z against solver/map for surface parity
            for path in (out_5, back_5):
                for idx_p in range(1, len(path) - 1):
                    path[idx_p], _ = snap_ground_z(path[idx_p], liquid_map, solver)

            # Validate return_chunks & polyline geometry on corridors
            return_chunks([dict(zip('xyz', p)) for p in out_5], ANCHOR, goal)
            return_chunks([dict(zip('xyz', p)) for p in back_5], goal, ANCHOR)

            out_audit = audit_corridor(out_dense, spawns, factions, player_level=31)
            back_audit = audit_corridor(back_dense, spawns, factions, player_level=31)
            out_poly = validate_route_polyline(out_5, max_slope_deg=35.0, max_z_step_yd=2.5, loop=False)
            back_poly = validate_route_polyline(back_5, max_slope_deg=35.0, max_z_step_yd=2.5, loop=False)

            # 3. Verify Detour walkability & slope/water along EVERY sparse loop edge (WITHOUT resampling loop!)
            sparse_legs = [[rot_wps[i], rot_wps[(i + 1) % len(rot_wps)]] for i in range(len(rot_wps))]
            straight_len = 0.0
            detour_len = 0.0
            min_leg_yd = math.inf
            max_leg_yd = 0.0
            max_straight_deg = 0.0
            max_detour_deg = 0.0
            max_detour_5yd_slope = 0.0
            max_loop_water = max_wp_water
            for a, b in sparse_legs:
                dxy = math.hypot(b[0] - a[0], b[1] - a[1])
                dz = abs(b[2] - a[2])
                straight_len += dxy
                min_leg_yd = min(min_leg_yd, dxy)
                max_leg_yd = max(max_leg_yd, dxy)
                max_straight_deg = max(max_straight_deg, math.degrees(math.atan2(dz, max(1e-6, dxy))))

                dense = nav.safe_hop(a, b)
                detour_len += sum(math.hypot(q[0] - p[0], q[1] - p[1]) for p, q in zip(dense, dense[1:]))
                max_detour_5yd_slope = max(max_detour_5yd_slope, max_5yd_slope(dense))
                for p, q in zip(dense, dense[1:]):
                    sdxy = math.hypot(q[0] - p[0], q[1] - p[1])
                    sdz = abs(q[2] - p[2])
                    if sdxy >= 0.5:
                        max_detour_deg = max(max_detour_deg, math.degrees(math.atan2(sdz, sdxy)))
                    if liquid_map is not None:
                        ts = liquid_map.terrain_sample(q[0], q[1])
                        if ts:
                            max_loop_water = max(max_loop_water, float(ts.get('water_depth', 0.0)))
                # Verify sparse leg validates with return_chunks (bridge chunking safety)
                return_chunks([dict(zip('xyz', p)) for p in [a, b]], a, b)

        # Surface solver verification on corridors & vendor paths (same check as validate_stages --surface)
        surface_checks = {}
        for label, path in (('out', out_5), ('back', back_5), ('to_vendor', to_vendor), ('from_vendor', from_vendor)):
            pts_d = [{'x': p[0], 'y': p[1], 'z': p[2]} for p in path[1:]]
            solved = solver.solve_path(path[0], pts_d, allow_swim=False)
            surface_checks[label] = dict(solved.summary)

        # Corridor water depth check
        corridor_water = 0.0
        if liquid_map is not None:
            for p in out_5 + back_5:
                ts = liquid_map.terrain_sample(p[0], p[1])
                if ts:
                    corridor_water = max(corridor_water, float(ts.get('water_depth', 0.0)))

        # 4. Creature audit within 40yd of sparse loop + dangerous creatures audit
        loop_mobs_40 = {}
        danger_audit = []
        for c in sf_all:
            if c['type'] == 8:
                continue
            pos = c['position']
            pd = min(segment_distance(pos, a, b) for a, b in sparse_legs)
            cd = min(segment_distance(pos, a, b) for a, b in zip(out_5, out_5[1:]))
            if pd <= 40.0:
                rec = loop_mobs_40.setdefault(c['entry'], {
                    'entry': c['entry'],
                    'name': c['name'],
                    'level': f"{c['min']}-{c['max']}",
                    'rank': c['rank'],
                    'faction': c['faction'],
                    'count_40yd': 0,
                    'min_dist_yd': 999.0,
                })
                rec['count_40yd'] += 1
                rec['min_dist_yd'] = min(rec['min_dist_yd'], round(pd, 1))
            if c['entry'] in set(EXCLUDE_ENTRIES) or c['rank'] > 0:
                danger_audit.append({
                    'entry': c['entry'],
                    'name': c['name'],
                    'level': f"{c['min']}-{c['max']}",
                    'rank': c['rank'],
                    'min_loop_yd': round(pd, 1),
                    'min_corridor_yd': round(cd, 1),
                })
        danger_audit.sort(key=lambda x: min(x['min_loop_yd'], x['min_corridor_yd']))

        # Area inventory targets (all non-excluded, non-friendly, non-NPC, rank==0 creatures inside BOUNDS)
        friendly_factions = {29, 35, 83, 85}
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
            for c in sf_all
            if x0 <= c['x'] <= x1 and y0 <= c['y'] <= y1
            and c['entry'] not in set(EXCLUDE_ENTRIES)
            and c['rank'] == 0
            and c['type'] != 8
            and c['npcflag'] == 0
            and c['faction'] not in friendly_factions
        ]

        # 5. Write spawn memory JSON with sweep_ids = [1..24] for strict unidirectional sparse-waypoint loop!
        n_wps = len(rot_wps)
        sweep_order = list(range(1, n_wps + 1))
        spawn_seed = {
            'bounds': [float(v) for v in BOUNDS],
            'active_rects': [[float(v) for v in BOUNDS]],
            'mode': 'patrol',
            'min_patrol_spots': 8,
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
                    'levels': [30, 35],
                }
                for idx, pt in enumerate(rot_wps, 1)
            ],
        }
        sp_path = ROOT / f'data/stages/{STAGE_ID}_spawns.json'
        sp_path.write_text(json.dumps(spawn_seed, indent=2) + '\n', encoding='utf-8')

        # 6. Write stage JSON
        spec = {
            'stage_id': STAGE_ID,
            'profile': 'AzerothCore 3.3.5a / Horde Orc Warrior',
            'area': 'Thousand Needles - Shimmering Flats Manual Unidirectional Sparse Loop (24 waypoints, lv 30-35 open-pool near-level hunt & hard-defend)',
            'map': 1,
            'bounds': BOUNDS,
            'login_anchor': list(ANCHOR),
            'out_via': out_via,
            'goal': list(goal),
            'back_via': back_via,
            'refuge': list(ANCHOR),
            'patrol': rot_wps,
            'database_targets': True,
            'efficiency_first': True,
            'minimum_covered_spawns': 12,
            'cycle_patrol': True,
            'visible_patrol_hint': False,
            'start_level': 30,
            'stop_level': 36,
            'field_seconds': 3600,
            'max_kills': 200,
            'combat_floor': 320,
            'patrol_no_progress_seconds': 210,
            'progression': True,
            'short_step_approach': True,
            'reviewed_contact': True,
            'check_approach_chunk_exit': True,
            'reapproaches': 3,
            'world_rows_file': 'data/world_creatures_map1.json',
            'min_start_health': 600,
            'min_durability_ratio': 0.3,
            'spawn_memory_file': f'data/stages/{STAGE_ID}_spawns.json',
            'max_session_resumes': 5,
            'default_flags': {
                'engage_on_contact_trial': True,
                'bounded_add_trial': True,
                'skip_gray_mobs': True,
                'dynamic_patrol': True,
                'warrior_combat': True,
                'auto_loot': True,
                'auto_town_service': True,
                'in_session_resume': True,
            },
            'entries': sorted({c['entry'] for c in area_spawns}),
            'level_band': [30, 36],
            'use_entry_allowlist': False,
            'prefer_near_level': True,
            'max_target_level_delta': 1,
            'max_defend_level_delta': 5,
            'max_simultaneous_attackers': 2,
            'multi_attacker_floor_ratio': 0.35,
            'multi_attacker_engage_min_ratio': 0.65,
            'multi_attacker_max_level_delta': 5,
            'single_attacker_engage_ratios': {
                '<=-2': 0.45,
                '-1': 0.5,
                '0': 0.55,
                '1': 0.6,
                '2': 0.65,
                '3': 0.7,
                '4': 0.72,
                '5': 0.75,
            },
            'field_leash_resume': True,
            'exclude_entries': EXCLUDE_ENTRIES,
            'corridor_mount_enabled': True,
            'mount_spell_id': 580,
            'area_inventory': {'spawns': area_spawns},
            'base': {
                'route_id': STAGE_ID,
                'login_anchor': list(ANCHOR),
                'goal': list(goal),
                'out': out_5,
                'back': back_5,
            },
            'legs': sparse_legs,
            'town_service': {
                'vendor_entry': VENDOR_ENTRY,
                'vendor_name': VENDOR_NAME,
                'vendor_position': VENDOR_POS,
                'stand_point': vendor_stand,
                'can_repair': True,
                'repair_below_ratio': 0.85,
                'sell_min_stacks': 1,
                'respect_quests': True,
                'extra_sell_prices': {},
                'to_vendor': to_vendor,
                'from_vendor': from_vendor,
            },
            'manual_route_meta': {
                'source_plan': SOURCE_PLAN_NAME,
                'source_route_id': route_meta.get('id'),
                'source_route_name': SOURCE_ROUTE_NAME,
                'source': 'thousand-needles',
                'loop': True,
                'sparse_waypoints': n_wps,
                'entry_raw_index': entry_idx,
                'corridor_out_8817': CORRIDOR_OUT_NAME,
                'corridor_back_8817': CORRIDOR_BACK_NAME,
            },
            'consumables': {
                'enabled': True,
                'eat_below_hp_ratio': 0.72,
                'stop_hp_ratio': 0.9,
                'min_missing_hp_for_food': 50,
                'resupply': {'enabled': False},
            },
        }
        stage_path = ROOT / f'data/stages/{STAGE_ID}.json'
        stage_path.write_text(json.dumps(spec, separators=(',', ':')) + '\n', encoding='utf-8')

        report = {
            'stage_id': STAGE_ID,
            'stage_file': str(stage_path.relative_to(ROOT)),
            'spawn_file': str(sp_path.relative_to(ROOT)),
            'loop_geometry': {
                'waypoints': n_wps,
                'entry_raw_index': entry_idx,
                'goal': goal,
                'straight_length_yd': round(straight_len, 1),
                'detour_length_yd': round(detour_len, 1),
                'min_leg_yd': round(min_leg_yd, 1),
                'max_leg_yd': round(max_leg_yd, 1),
                'max_straight_slope_deg': round(max_straight_deg, 2),
                'max_detour_slope_deg': round(max_detour_deg, 2),
                'max_detour_5yd_slope': round(max_detour_5yd_slope, 4),
                'max_water_depth_yd': round(max_loop_water, 3),
                'max_z_calibration_yd': round(max_z_adj, 4),
                'z_sources': z_sources,
            },
            'entry_candidates': entry_candidates,
            'corridor': {
                'out_points': len(out_5),
                'back_points': len(back_5),
                'out_length_yd': round(out_audit['length_yd'], 1),
                'back_length_yd': round(back_audit['length_yd'], 1),
                'out_poly_ok': out_poly['ok'],
                'back_poly_ok': back_poly['ok'],
                'out_max_slope_deg': round(float(out_poly.get('max_slope_deg_observed') or 0.0), 1),
                'back_max_slope_deg': round(float(back_poly.get('max_slope_deg_observed') or 0.0), 1),
                'max_water_yd': round(corridor_water, 3),
                'out_hostile_blockers': out_audit['hostile_blockers'],
                'out_strict_violations': len(out_audit['strict_hostile_violations']),
                'out_min_margin_yd': round(out_audit['min_hostile_margin_yd'], 1),
                'back_hostile_blockers': back_audit['hostile_blockers'],
                'back_strict_violations': len(back_audit['strict_hostile_violations']),
                'back_min_margin_yd': round(back_audit['min_hostile_margin_yd'], 1),
                'out_strict_v_list': out_audit['strict_hostile_violations'][:5],
                'back_strict_v_list': back_audit['strict_hostile_violations'][:5],
                'surface_checks': surface_checks,
            },
            'loop_mobs_40yd': sorted(loop_mobs_40.values(), key=lambda x: (-x['count_40yd'], x['entry'])),
            'area_inventory_count': len(area_spawns),
            'danger_audit': danger_audit[:10],
        }

        if args.publish:
            out_draft = make_corridor_draft_v1('thousand-needles', out_5)
            back_draft = make_corridor_draft_v1('thousand-needles', back_5)
            report['route_library_8817'] = {
                'corridor_out': post_and_verify_8817_no_overwrite(CORRIDOR_OUT_NAME, out_draft),
                'corridor_back': post_and_verify_8817_no_overwrite(CORRIDOR_BACK_NAME, back_draft),
            }

        print(json.dumps(report, ensure_ascii=False, indent=2))
    finally:
        if solver is not None:
            try:
                solver.surface.close()
            except Exception:
                pass


if __name__ == '__main__':
    main()
