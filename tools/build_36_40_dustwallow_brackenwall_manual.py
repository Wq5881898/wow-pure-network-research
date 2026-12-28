"""Offline builder, verifier & :8817 corridor publisher for Lv36-40 Dustwallow Marsh - Brackenwall manual sparse loop.

Fetches user's manual unidirectional loop (`尘泥沼泽 战士优化36-38` / `巡逻路线 1`) from :8817,
preserves exact 32-waypoint sparse cyclic order (no over-densification, no backtracking),
audits Detour reachability (with allow_water_nav=True / NAV_GROUND|NAV_WATER=13), water depth,
slopes, and along-route creature distribution, generates mounted outbound & return corridors
from Brackenwall Village anchor, publishes corridors to :8817 with overwrite=False (direct
connection, no proxy) and GET-verifies match=True, and writes:
  - data/stages/36_40_dustwallow_brackenwall_manual.json
  - data/stages/36_40_dustwallow_brackenwall_manual_spawns.json

Strictly offline: never opens a game session, never modifies game DB, never touches scripts/*.py.
Run inside WSL WoWLab where ResidentNav(1), OutdoorLiquidMap(1), and motion surface solver are available.
"""
import argparse
import json
import math
import os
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

STAGE_ID = '36_40_dustwallow_brackenwall_manual'
SOURCE_PLAN_NAME = '尘泥沼泽 战士优化36-38'
SOURCE_ROUTE_NAME = '巡逻路线 1'
BASE_8817 = 'http://100.116.145.92:8817'
PLANS_V2_URL = f'{BASE_8817}/api/v2/plans?dustwallow'
ROUTE_LIB_URL = f'{BASE_8817}/route-library?dustwallow'
CORRIDOR_OUT_NAME = f'{STAGE_ID}_corridor'
CORRIDOR_BACK_NAME = f'{STAGE_ID}_corridor_back'

# Exact Brackenwall Village anchor & vendors (0.000 yd parity with 36_40_dustwallow_brackenwall_5yd)
ANCHOR = [-3140.57007, -2941.83008, 33.94416]
REPAIR_VENDOR_ENTRY = 4884
REPAIR_VENDOR_NAME = 'Zulrg'
REPAIR_VENDOR_POS = [-3146.33, -2873.78, 34.3575]
RAW_REPAIR_STAND = [-3145.6, -2876.0, 34.35]

SUPPLY_VENDOR_ENTRY = 4879
SUPPLY_VENDOR_NAME = "Ogg'marr"
SUPPLY_VENDOR_POS = [-3117.45, -2902.0, 34.0738]
RAW_SUPPLY_STAND = [-3119.5, -2903.5, 34.16]

# Bounding box enclosing all 32 sparse waypoints [-3559.9..-3368.0, -3247.1..-2973.3] with >=45yd margin
BOUNDS = [-3605, -3320, -3295, -2925]

# Hard exclusions only (friendly NPCs, guards, casters outside loop; ordinary mobs stay open-pool)
EXCLUDE_ENTRIES = [
    4503,   # Mudcrush Durtfeet (friendly quest NPC)
    4980,   # Paval Reethe (friendly NPC)
    4983,   # Ogron (friendly NPC)
    10036,  # Brackenwall Enforcer (Horde guard)
    23594,  # Grimtotem Destroyer (humanoid camp outside loop)
    23595,  # Grimtotem Earthbinder (caster outside loop)
]

# Optimal loop entry index: WP[30] [-3404.597, -3054.096] on the NE/E rim facing Brackenwall
DEFAULT_ENTRY_IDX = 30

# Short (~355yd) clean SW mounted highway from Brackenwall anchor -> WP[30]:
# 0 hostile blockers, 0 strict hostile violations, smooth <28deg slope, 0 swim steps on solver.
RAW_OUT_VIA = [
    [-3166.0, -2970.0, 34.0],
    [-3166.0, -3015.0, 34.0],
    [-3192.0, -3048.0, 34.0],
    [-3230.0, -3053.5, 34.0],
    [-3263.0, -3041.2, 34.0],
    [-3295.0, -3032.0, 34.0],
    [-3340.0, -3028.0, 34.0],
    [-3382.0, -3038.0, 34.0],
]


def _direct_opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def fetch_manual_route():
    op = _direct_opener()
    with op.open(PLANS_V2_URL, timeout=15) as resp:
        plans = json.loads(resp.read().decode('utf-8'))
    plan = next((p for p in plans if p.get('name') == SOURCE_PLAN_NAME), None)
    if plan is None:
        names = [p.get('name') for p in plans]
        raise RuntimeError(f'Plan {SOURCE_PLAN_NAME!r} not found at {PLANS_V2_URL}. Available: {names}')
    routes = (plan.get('data') or {}).get('routes') or []
    route = next((r for r in routes if r.get('name') == SOURCE_ROUTE_NAME), None)
    if route is None:
        rnames = [r.get('name') for r in routes]
        raise RuntimeError(f'Route {SOURCE_ROUTE_NAME!r} not found in {SOURCE_PLAN_NAME!r}. Available: {rnames}')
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


def water_depth_at(pt, liquid_map):
    if liquid_map is None:
        return 0.0, False
    ts = liquid_map.terrain_sample(pt[0], pt[1])
    if not ts:
        return 0.0, False
    lz = ts.get('liquid_z')
    gz = ts.get('ground_z')
    if lz is None:
        return 0.0, False
    ref_z = float(gz) if gz is not None else float(pt[2])
    wd = max(0.0, float(lz) - ref_z)
    return wd, bool(liquid_map.swim_at([pt[0], pt[1], ref_z]))


def max_water_along(pts, liquid_map):
    if liquid_map is None:
        return 0.0, False, None
    mw = 0.0
    any_swim = False
    worst = None
    for p in pts:
        wd, sw = water_depth_at(p, liquid_map)
        if sw:
            any_swim = True
        if wd > mw:
            mw = wd
            worst = [round(p[0], 2), round(p[1], 2), round(p[2], 2), round(wd, 3), sw]
    return round(mw, 3), any_swim, worst


def snap_chain(nav, pts, liquid_map=None):
    gpts = []
    for p in pts:
        if liquid_map is not None:
            ts = liquid_map.terrain_sample(p[0], p[1])
            gz = round(float(ts['ground_z']), 5) if ts and ts.get('ground_z') is not None else float(p[2])
            gpts.append([float(p[0]), float(p[1]), gz])
        else:
            gpts.append(list(p))
    dense_all = []
    snapped = []
    seg0 = nav.safe_hop(gpts[0], gpts[1])
    snapped.append([round(v, 5) for v in seg0[0]])
    snapped.append([round(v, 5) for v in seg0[-1]])
    dense_all.extend(seg0)
    prev = seg0[-1]
    for pt in gpts[2:]:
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
    """Submit a NEW route to :8817 with overwrite=False (direct, no proxy) and GET-verify exact match."""
    if name in (SOURCE_PLAN_NAME, '36_40_dustwallow_brackenwall_5yd'):
        raise RuntimeError(f'REFUSING to touch protected plan {name!r}')
    op = _direct_opener()
    payload = json.dumps({'action': 'save', 'name': name, 'data': draft, 'overwrite': False}).encode('utf-8')
    req = urllib.request.Request(
        ROUTE_LIB_URL,
        data=payload,
        headers={'Content-Type': 'application/json'},
        method='POST',
    )
    with op.open(req, timeout=15) as resp:
        save_res = json.loads(resp.read().decode('utf-8'))
    with op.open(ROUTE_LIB_URL, timeout=15) as resp:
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


def query_all_dw_creatures():
    sql = (
        "SELECT c.guid, c.id1, ct.name, ct.faction, ct.type, ct.rank, "
        "ct.minlevel, ct.maxlevel, ct.npcflag, ct.unit_flags, "
        "c.position_x, c.position_y, c.position_z, c.spawntimesecs, c.wander_distance "
        "FROM creature c JOIN creature_template ct ON c.id1=ct.entry "
        "WHERE c.map=1 AND c.position_x BETWEEN -3700 AND -3050 "
        "AND c.position_y BETWEEN -3360 AND -2680 "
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--publish', action='store_true', help='Submit new corridors to :8817 with overwrite=False and verify match=True')
    parser.add_argument('--check-dz', action='store_true', help='Check max |z_detour - z_ground| along every edge and find <=1.35yd shallow crossings')
    parser.add_argument('--entry-idx', type=int, default=DEFAULT_ENTRY_IDX, help='Loop entry waypoint index (0..31)')
    args = parser.parse_args()

    # Enable NAV_GROUND | NAV_WATER (13) to match runtime allow_water_nav=True
    os.environ['AGENT_WOW_NAV_INCLUDE_FLAGS'] = '13'

    route_meta, raw_wps = fetch_manual_route()
    spawns = query_map_spawns(1)
    dw_all = query_all_dw_creatures()
    factions = load_faction_table()

    maps_dir = Path('/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/maps')
    mmaps_dir = '/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/mmaps'
    liquid_map = OutdoorLiquidMap(maps_dir, 1) if maps_dir.is_dir() else None
    solver = create_default_motion_solver(1, mmaps_dir=mmaps_dir)

    if args.check_dz:
        snapped = [snap_ground_z(p, liquid_map, solver)[0] for p in raw_wps]
        # Test minimal dry/shallow (<1.35yd) bank nudges for the 5 water-dip spots:
        # WP[3]: (-3500.9,-2973.3) -> (-3497.4,-2975.3) (4.0yd)
        # Edge 11->12: test shallow ford S-curve around (-3485,-3091) -> (-3492,-3095)
        # WP[24]: (-3408.2,-3204.6) -> (-3395,-3205) + (-3398,-3170) (dry east bank, 0 swim)
        # WP[27]: (-3386.5,-3135.8) -> (-3386.5,-3140.5) (4.7yd south dry bank)
        # WP[29]: (-3375.1,-3083.8) -> (-3371.3,-3077.8) (7.1yd NE dry bank) + shallow bridge at (-3373,-3095)
        with ResidentNav(1) as nav:
            def check_chain_dz(label, pts_xy):
                pts = [snap_ground_z([p[0], p[1], 33.0], liquid_map, solver)[0] for p in pts_xy]
                mx = 0.0; mwd = 0.0; tot = 0.0; worst = None
                for a, b in zip(pts, pts[1:]):
                    d = nav.safe_hop(a, b)
                    tot += sum(math.hypot(q[0]-p[0], q[1]-p[1]) for p,q in zip(d, d[1:]))
                    for p in d:
                        sp, _ = snap_ground_z(p, liquid_map, solver)
                        dz = abs(sp[2] - p[2])
                        wd, sw = water_depth_at(p, liquid_map)
                        if dz > mx:
                            mx = dz; worst = [round(p[0],1), round(p[1],1), round(p[2],2), round(sp[2],2), round(dz,3), round(wd,2), sw]
                        if wd > mwd: mwd = wd
                print(f'  {label:18s}: len={tot:5.1f}yd max_dz={mx:.3f} max_wd={mwd:.2f} worst={worst}')

            print('=== TESTING MINIMAL <=1.35yd BANK NUDGES ===')
            check_chain_dz('WP2->3dry->4', [snapped[2], [-3497.4, -2975.3], snapped[4]])
            for lbl, mid in [
                ('11->12_a', [[-3485, -3092], [-3493, -3096]]),
                ('11->12_b', [[-3483, -3091], [-3489, -3094], [-3495, -3096]]),
                ('11->12_c', [[-3483, -3090], [-3488, -3093], [-3494, -3096]]),
                ('11->12_d', [[-3481, -3090], [-3487, -3093], [-3493, -3096]]),
            ]:
                check_chain_dz(lbl, [snapped[11], *mid, snapped[12]])
            for lbl, mid in [
                ('23->25_e1', [[-3395, -3218], [-3395, -3195], [-3398, -3170]]),
                ('23->25_e2', [[-3402, -3222], [-3394, -3205], [-3395, -3172]]),
                ('23->25_e3', [[-3415, -3225], [-3393, -3212], [-3393, -3188], [-3398, -3170]]),
                ('23->25_w1', [[-3424, -3208], [-3420, -3192], [-3416, -3175]]),
            ]:
                check_chain_dz(lbl, [snapped[22], snapped[23], *mid, snapped[25]])
            check_chain_dz('26->27s->28', [snapped[26], [-3386.5, -3140.5], snapped[28]])
            check_chain_dz('26->27s2->28', [snapped[26], [-3391.0, -3141.5], [-3386.5, -3140.0], snapped[28]])
            for lbl, mid in [
                ('28->30_a', [[-3372, -3110], [-3373, -3094], [-3371.3, -3077.8]]),
                ('28->30_b', [[-3370, -3110], [-3372, -3094], [-3373, -3084], [-3371.3, -3077.8]]),
                ('28->30_c', [[-3370, -3110], [-3378, -3094], [-3375, -3077], [-3388, -3068]]),
                ('28->30_w', [[-3405, -3120], [-3404.8, -3089.8], [-3395, -3065], [-3371.3, -3077.8]]),
            ]:
                check_chain_dz(lbl, [snapped[28], *mid, snapped[30]])
        solver.surface.close()
        return

    # Reuse exact verified Brackenwall town_service from 36_40_dustwallow_brackenwall_5yd.json
    ref_stage = json.loads((ROOT / 'data/stages/36_40_dustwallow_brackenwall_5yd.json').read_text(encoding='utf-8'))
    anchor = list(ref_stage['login_anchor'])
    town_service = ref_stage['town_service']
    consumables = ref_stage['consumables']

    try:
        # 1. Ground-calibrate all 32 sparse waypoints (preserving exact XY & cyclic order)
        snapped_wps = []
        z_sources = {}
        max_z_adj = 0.0
        for raw in raw_wps:
            pt, src = snap_ground_z(raw, liquid_map, solver)
            snapped_wps.append(pt)
            z_sources[src] = z_sources.get(src, 0) + 1
            max_z_adj = max(max_z_adj, abs(pt[2] - float(raw[2])))

        # Verify all 32 sparse waypoints are strictly inside BOUNDS
        x0, x1, y0, y1 = BOUNDS
        for i, p in enumerate(snapped_wps):
            if not (x0 <= p[0] <= x1 and y0 <= p[1] <= y1):
                raise ValueError(f'Waypoint {i} {p} outside BOUNDS {BOUNDS}')

        entry_idx = int(args.entry_idx)
        goal = snapped_wps[entry_idx]
        # Rotate sparse loop to start at optimal entry point (EXACT unidirectional cyclic order preserved!)
        rot_wps = snapped_wps[entry_idx:] + snapped_wps[:entry_idx]

        with ResidentNav(1) as nav:
            # 2. Build outbound & symmetric return mounted corridors (Detour -> ~5yd resample)
            out_snapped, out_dense = snap_chain(nav, [anchor, *RAW_OUT_VIA, goal], liquid_map)
            out_via = out_snapped[1:-1]
            back_via = list(reversed(out_via))
            back_dense = list(reversed(out_dense))

            out_5 = resample_path_5yd(out_dense)
            out_5[0] = list(anchor)
            out_5[-1] = list(goal)
            for idx_p in range(1, len(out_5) - 1):
                out_5[idx_p], _ = snap_ground_z(out_5[idx_p], liquid_map, solver)
            back_5 = list(reversed(out_5))

            return_chunks([dict(zip('xyz', p)) for p in out_5], anchor, goal)
            return_chunks([dict(zip('xyz', p)) for p in back_5], goal, anchor)

            out_audit = audit_corridor(out_dense, spawns, factions, player_level=36)
            back_audit = audit_corridor(back_dense, spawns, factions, player_level=36)
            out_trim = [p for p in out_dense if math.hypot(p[0] - goal[0], p[1] - goal[1]) > 22.0]
            out_transit_audit = audit_corridor(out_trim, spawns, factions, player_level=36) if len(out_trim) >= 2 else out_audit
            out_poly = validate_route_polyline(out_5, max_slope_deg=35.0, max_z_step_yd=2.5, loop=False)
            back_poly = validate_route_polyline(back_5, max_slope_deg=35.0, max_z_step_yd=2.5, loop=False)
            corr_max_water, corr_any_swim, corr_worst_water = max_water_along(out_5, liquid_map)

            # 3. Verify Detour walkability, water depth, and slopes on EVERY sparse loop edge (WITHOUT resampling!)
            sparse_legs = [[rot_wps[i], rot_wps[(i + 1) % len(rot_wps)]] for i in range(len(rot_wps))]
            straight_len = 0.0
            detour_len = 0.0
            min_leg_yd = math.inf
            max_leg_yd = 0.0
            max_straight_deg = 0.0
            max_detour_deg = 0.0
            max_detour_5yd_slope = 0.0
            max_loop_water = 0.0
            loop_swim_edges = []
            for li, (a, b) in enumerate(sparse_legs):
                dxy = math.hypot(b[0] - a[0], b[1] - a[1])
                dz = abs(b[2] - a[2])
                straight_len += dxy
                min_leg_yd = min(min_leg_yd, dxy)
                max_leg_yd = max(max_leg_yd, dxy)
                max_straight_deg = max(max_straight_deg, math.degrees(math.atan2(dz, max(1e-6, dxy))))

                dense = nav.safe_hop(a, b)
                detour_len += sum(math.hypot(q[0] - p[0], q[1] - p[1]) for p, q in zip(dense, dense[1:]))
                max_detour_5yd_slope = max(max_detour_5yd_slope, max_5yd_slope(dense))
                ewd, esw, eww = max_water_along(dense, liquid_map)
                max_loop_water = max(max_loop_water, ewd)
                if esw:
                    loop_swim_edges.append({'leg': li, 'max_wd': ewd, 'worst': eww})
                for p, q in zip(dense, dense[1:]):
                    sdxy = math.hypot(q[0] - p[0], q[1] - p[1])
                    sdz = abs(q[2] - p[2])
                    if sdxy >= 0.5:
                        max_detour_deg = max(max_detour_deg, math.degrees(math.atan2(sdz, sdxy)))
                return_chunks([dict(zip('xyz', p)) for p in [a, b]], a, b)

        # Surface solver verification on corridors & vendor paths
        surface_checks = {}
        for label, path, allow_sw in (
            ('out', out_5, True),
            ('back', back_5, True),
            ('out_noswim', out_5, False),
            ('to_vendor', town_service['to_vendor'], False),
            ('from_vendor', town_service['from_vendor'], False),
            ('to_supply', town_service['supply_vendor']['to_supply_vendor'], False),
            ('from_supply', town_service['supply_vendor']['from_supply_vendor'], False),
        ):
            pts_d = [{'x': p[0], 'y': p[1], 'z': p[2]} for p in path[1:]]
            solved = solver.solve_path(path[0], pts_d, allow_swim=allow_sw)
            surface_checks[label] = dict(solved.summary)

        # 4. Creature audit within 30yd / 40yd of sparse loop + dangerous creatures audit
        loop_mobs_40 = {}
        danger_audit = []
        spawns_30 = 0
        spawns_40 = 0
        for c in dw_all:
            if c['type'] == 8:
                continue
            pos = c['position']
            pd = min(segment_distance(pos, a, b) for a, b in sparse_legs)
            cd = min(segment_distance(pos, a, b) for a, b in zip(out_5, out_5[1:]))
            if pd <= 40.0 and c['npcflag'] == 0 and c['entry'] not in set(EXCLUDE_ENTRIES):
                spawns_40 += 1
                if pd <= 30.0:
                    spawns_30 += 1
                rec = loop_mobs_40.setdefault(c['entry'], {
                    'entry': c['entry'],
                    'name': c['name'],
                    'level': f"{c['min']}-{c['max']}",
                    'rank': c['rank'],
                    'faction': c['faction'],
                    'count_30yd': 0,
                    'count_40yd': 0,
                    'min_dist_yd': 999.0,
                })
                rec['count_40yd'] += 1
                if pd <= 30.0:
                    rec['count_30yd'] += 1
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
            for c in dw_all
            if x0 <= c['x'] <= x1 and y0 <= c['y'] <= y1
            and c['entry'] not in set(EXCLUDE_ENTRIES)
            and c['rank'] == 0
            and c['type'] != 8
            and c['npcflag'] == 0
            and c['faction'] not in friendly_factions
        ]

        # 5. Write spawn memory JSON with sweep_ids = [1..32] for strict unidirectional sparse-waypoint loop!
        n_wps = len(rot_wps)
        sweep_order = list(range(1, n_wps + 1))
        spawn_seed = {
            'bounds': [float(v) for v in BOUNDS],
            'active_rects': [[float(v) for v in BOUNDS]],
            'mode': 'patrol',
            'min_patrol_spots': 10,
            'cluster_radius': 15.0,
            'spot_radius': 20.0,
            'attack_radius': 30.0,
            'arrival_radius': 12.0,
            'respawn_estimate_seconds': 360.0,
            'tour': sweep_order,
            'sweep_ids': sweep_order,
            'tour_yards': round(straight_len, 1),
            'spots': [
                {
                    'id': idx,
                    'pos': pt,
                    'nav_pos': pt,
                    'entries': [],
                    'levels': [37, 38],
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
            'area': 'Dustwallow Marsh - Brackenwall Manual Unidirectional Sparse Loop (32 waypoints from 尘泥沼泽 战士优化36-38 / 巡逻路线 1; lv37-38 pure melee beasts open-pool, allow_water_nav=True)',
            'map': 1,
            'bounds': BOUNDS,
            'login_anchor': anchor,
            'out_via': out_via,
            'goal': list(goal),
            'back_via': back_via,
            'refuge': anchor,
            'patrol': rot_wps,
            'allow_water_nav': True,
            'database_targets': True,
            'efficiency_first': True,
            'minimum_covered_spawns': 12,
            'cycle_patrol': True,
            'visible_patrol_hint': False,
            'start_level': 36,
            'stop_level': 40,
            'field_seconds': 3600,
            'max_kills': 200,
            'combat_floor': 420,
            'patrol_no_progress_seconds': 210,
            'progression': True,
            'short_step_approach': True,
            'reviewed_contact': True,
            'check_approach_chunk_exit': True,
            'reapproaches': 3,
            'world_rows_file': 'data/world_creatures_map1.json',
            'min_start_health': 800,
            'min_durability_ratio': 0.3,
            'spawn_memory_file': f'data/stages/{STAGE_ID}_spawns.json',
            'max_session_resumes': 8,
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
            'level_band': [35, 39],
            'use_entry_allowlist': False,
            'prefer_near_level': True,
            'early_attack_on_approach': True,
            'max_target_level_delta': 2,
            'max_defend_level_delta': 5,
            'max_simultaneous_attackers': 2,
            'multi_attacker_floor_ratio': 0.35,
            'multi_attacker_engage_min_ratio': 0.65,
            'multi_attacker_max_level_delta': 5,
            'single_attacker_engage_ratios': {
                '<=-2': 0.45,
                '-1': 0.50,
                '0': 0.55,
                '1': 0.60,
                '2': 0.65,
                '3': 0.70,
                '4': 0.72,
                '5': 0.75,
            },
            'field_leash_resume': True,
            'field_leash_origin_block_seconds': 180.0,
            'field_leash_origin_block_radius': 24.0,
            'exclude_entries': EXCLUDE_ENTRIES,
            'corridor_mount_enabled': True,
            'mount_spell_id': 580,
            'white_vendor_trash_file': 'data/white_vendor_trash_prices.json',
            'area_inventory': {'spawns': area_spawns},
            'base': {
                'route_id': STAGE_ID,
                'login_anchor': anchor,
                'goal': list(goal),
                'out': out_5,
                'back': back_5,
            },
            'legs': sparse_legs,
            'town_service': town_service,
            'consumables': consumables,
            'manual_route_meta': {
                'source_plan': SOURCE_PLAN_NAME,
                'source_route_id': route_meta.get('id'),
                'source_route_name': SOURCE_ROUTE_NAME,
                'source': 'dustwallow',
                'loop': True,
                'sparse_waypoints': n_wps,
                'entry_raw_index': entry_idx,
                'corridor_out_8817': CORRIDOR_OUT_NAME,
                'corridor_back_8817': CORRIDOR_BACK_NAME,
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
                'swim_edges_count': len(loop_swim_edges),
                'swim_edges': loop_swim_edges,
                'max_z_calibration_yd': round(max_z_adj, 4),
                'z_sources': z_sources,
            },
            'corridor': {
                'out_points': len(out_5),
                'back_points': len(back_5),
                'out_length_yd': round(out_audit['length_yd'], 1),
                'back_length_yd': round(back_audit['length_yd'], 1),
                'out_poly_ok': out_poly['ok'],
                'back_poly_ok': back_poly['ok'],
                'out_max_slope_deg': round(float(out_poly.get('max_slope_deg_observed') or 0.0), 1),
                'back_max_slope_deg': round(float(back_poly.get('max_slope_deg_observed') or 0.0), 1),
                'max_water_yd': round(corr_max_water, 3),
                'any_swim': corr_any_swim,
                'worst_water': corr_worst_water,
                'transit_hostile_blockers': out_transit_audit['hostile_blockers'],
                'transit_strict_violations': len(out_transit_audit['strict_hostile_violations']),
                'transit_min_margin_yd': round(out_transit_audit['min_hostile_margin_yd'], 2),
                'transit_sv_list': out_transit_audit['strict_hostile_violations'][:5],
                'surface_checks': surface_checks,
            },
            'loop_spawns_30yd': spawns_30,
            'loop_spawns_40yd': spawns_40,
            'loop_mobs_40yd': sorted(loop_mobs_40.values(), key=lambda x: (-x['count_40yd'], x['entry'])),
            'area_inventory_count': len(area_spawns),
            'danger_audit': danger_audit[:8],
        }

        if args.publish:
            out_draft = make_corridor_draft_v1('dustwallow', out_5)
            back_draft = make_corridor_draft_v1('dustwallow', back_5)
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
