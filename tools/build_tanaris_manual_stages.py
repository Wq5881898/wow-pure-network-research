"""Offline builder, 14 yd/s physics verifier & :8817 corridor publisher for the 3 user Tanaris manual loops.

Fetches user's 3 manual Tanaris patrol routes from :8817 (/api/v2/plans?tanaris):
  1. `塔纳利斯 40–43` -> data/stages/40_43_tanaris_manual.json (+ _spawns.json, start=40, stop=43)
  2. `塔纳利斯 43-46` -> data/stages/43_46_tanaris_manual.json (+ _spawns.json, start=43, stop=47)
  3. `塔纳利斯 47-49` -> data/stages/47_49_tanaris_manual.json (+ _spawns.json, start=47, stop=50)

Preserves exact user sparse waypoints and `edges` cycle topology (no over-densification,
no backtracking), reuses Gadgetzan anchor [-7168.0, -3778.0, 8.46135], repair vendor 8129
(Wrinkle Goodsteel), supply vendor 7733 (Innkeeper Fizzgrimble), 100% mount (mount_spell_id=23252),
use_entry_allowlist=false, prefer_near_level=true, max_defend_level_delta=5.

Audits every sparse loop edge, along-route spawns (levels, elites, casters), and verifies all 6
outbound/return mounted corridors at 14.0 yd/s (enable_gravity=True, reject_steep_climb=True:
fall_events=0, steep_count=0). With --publish, submits all 6 corridors to :8817 with overwrite=False
(ProxyHandler({}) direct connection) and GET-verifies match=True.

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

BASE_8817 = 'http://100.116.145.92:8817'
PLANS_V2_URL = f'{BASE_8817}/api/v2/plans?tanaris'
ROUTE_LIB_URL = f'{BASE_8817}/route-library?tanaris'

ANCHOR = [-7168.0, -3778.0, 8.46135]
MOUNT_SPELL_ID = 23252
MOUNT_SPEED_YPS = 14.0

# Protected existing user/legacy plans on :8817 that must NEVER be overwritten
PROTECTED_PLANS = {
    '塔纳利斯 40–43',
    '塔纳利斯 43-46',
    '塔纳利斯 47-49',
    '40_44_tanaris_gadgetzan',
    '40_44_tanaris_gadgetzan_corridor',
    '40_44_tanaris_gadgetzan_corridor_back',
    '40_44_tanaris_gadgetzan_corridor_flat_v2',
    '40_44_tanaris_gadgetzan_corridor_back_flat_v2',
    '40_thousand_needles_shimmering_flats_to_gadgetzan_relay',
    'tanaris_40_43_loop_v1',
    'tanaris_43_46_loop_v1',
    'tanaris_46_50_loop_v1',
}

# Hard exclusions: friendly/event triggers, Alliance NPCs, Gadgetzan guards, Caverns of Time NPCs, Spirit Healer
EXCLUDE_ENTRIES = [
    6491,   # Spirit Healer
    7823,   # Bera Stonehammer (Lv65 Alliance Flight Master)
    7824,   # Bulkrek Ragefist (Lv65 Horde Flight Master)
    9460,   # Gadgetzan Bruiser
    16356,  # Scourge Invasion Minion, finder (Lv1 invisible trigger)
    16386,  # Necropolis Relay (Lv1 trigger)
    16398,  # Necropolis Proxy (Lv1 trigger)
    16592,  # Midsummer Bonfire (Lv1 trigger)
    19859,  # Max Luna (Lv70 friendly NPC)
    19918,  # Time Watcher (Caverns of Time)
    19932,  # Andormu (Caverns of Time)
    19933,  # Nozari (Caverns of Time)
    19934,  # Zaladormu (Caverns of Time)
    19935,  # Soridormi (Caverns of Time)
    19936,  # Arazmodu (Caverns of Time)
    19950,  # Custodian of Time (Caverns of Time)
    19951,  # Warden of Time (Caverns of Time)
    20053,  # Lodaeron Sentry Specimen (underground CoT)
    20054,  # Lordaeron Watchman Specimen (underground CoT)
    20069,  # Night Elf Wisp Specimen (underground CoT)
    20130,  # Andormu (CoT entrance)
    20131,  # Nozari (CoT entrance)
    25916,  # Tanaris Flame Warden (Lv67 Alliance)
    25921,  # Tanaris Flame Keeper (Lv67 Horde)
    25994,  # Flame Eater (friendly event NPC)
    26355,  # [DND] Midsummer Bonfire Faction Bunny - H
    26520,  # Festival Scorchling
]

# Stage specifications for the 3 user Tanaris manual routes
STAGE_DEFS = [
    {
        'stage_id': '40_43_tanaris_manual',
        'source_plan_name': '塔纳利斯 40–43',
        'source_route_name': '巡逻路线',
        'area': (
            'Tanaris - Gadgetzan North-West Manual Unidirectional Sparse Loop '
            '(17 waypoints from 塔纳利斯 40–43 / 巡逻路线; Lv40-43 pure melee desert beasts '
            'open-pool: Starving Blisterpaw, Scorpid Hunter, Glasshide Basilisk, Roc; '
            '0 elites, 0 casters, 0 water; 14 yd/s mounted east-gate corridor clear of 7823 & 25916)'
        ),
        'start_level': 40,
        'stop_level': 43,
        'level_band': [39, 44],
        'min_start_health': 1100,
        'combat_floor': 680,
        'entry_cycle_idx': 0,  # WP[0] [-7120.794, -3614.003, 8.482]
        'out_via': [
            [-7080.0, -3755.0, 9.01602],
            [-7064.0, -3735.0, 9.77],
            [-7045.0, -3670.0, 15.1],
            [-7042.0, -3645.0, 13.5],
            [-7048.0, -3620.0, 11.2],
            [-7075.0, -3614.0, 9.5],
        ],
    },
    {
        'stage_id': '43_46_tanaris_manual',
        'source_plan_name': '塔纳利斯 43-46',
        'source_route_name': '巡逻路线',
        'area': (
            'Tanaris - South-East Sand Flats Manual Unidirectional Sparse Loop '
            '(57 waypoints from 塔纳利斯 43-46 / 巡逻路线; Lv43-47 desert beasts & Land Rager '
            'open-pool: Blisterpaw Hyena, Glasshide Gazer, Scorpid Tail Lasher, Fire Roc, '
            'Scorpid Dunestalker; 0 elites, 0 water; 14 yd/s mounted east-gate south corridor clear of 7823 & 25916)'
        ),
        'start_level': 43,
        'stop_level': 47,
        'level_band': [42, 47],
        'min_start_health': 1250,
        'combat_floor': 760,
        'entry_cycle_idx': 8,  # WP[8] [-8061.5, -4056.374, 9.505] (closest WP to Gadgetzan)
        'out_via': [
            [-7080.0, -3755.0, 9.01602],
            [-7065.0, -3790.0, 9.5],
            [-7120.0, -3890.0, 9.5],
            [-7215.0, -3955.0, 9.5],
            [-7330.0, -4000.0, 10.5],
            [-7420.0, -4025.0, 9.5],
            [-7500.0, -4040.0, 10.8],
            [-7565.0, -4055.0, 10.2],
            [-7630.0, -4035.0, 10.2],
            [-7700.0, -4000.0, 8.9],
            [-7800.0, -4050.0, 9.3],
            [-7900.0, -4050.0, 11.3],
            [-8000.0, -4050.0, 11.5],
        ],
    },
    {
        'stage_id': '47_49_tanaris_manual',
        'source_plan_name': '塔纳利斯 47-49',
        'source_route_name': '巡逻路线',
        'area': (
            'Tanaris - South-West Watchers Rim Manual Unidirectional Sparse Loop '
            '(41 waypoints from 塔纳利斯 47-49 / 巡逻路线; Lv45-49 pure melee beasts '
            'open-pool: Rabid Blisterpaw, Searing Roc, Glasshide Gazer, Scorpid Dunestalker; '
            '0 elites, 0 casters, 0 water; 14 yd/s mounted east-gate desert corridor clear of 7823 & 25916)'
        ),
        'start_level': 47,
        'stop_level': 50,
        'level_band': [45, 50],
        'min_start_health': 1400,
        'combat_floor': 860,
        'entry_cycle_idx': 0,  # WP[0] [-8784.791, -3147.424, 26.835]
        'out_via': [
            [-7080.0, -3755.0, 9.01602],
            [-7065.0, -3790.0, 9.5],
            [-7120.0, -3890.0, 9.5],
            [-7215.0, -3955.0, 9.5],
            [-7330.0, -4000.0, 10.5],
            [-7420.0, -4025.0, 9.5],
            [-7500.0, -4040.0, 10.8],
            [-7565.0, -4055.0, 10.2],
            [-7630.0, -4035.0, 10.2],
            [-7700.0, -4000.0, 8.9],
            [-7775.0, -3925.0, 9.8],
            [-7875.0, -3950.0, 11.1],
            [-7975.0, -3925.0, 13.9],
            [-8075.0, -3925.0, 9.4],
            [-8175.0, -3925.0, 10.8],
            [-8250.0, -3850.0, 11.0],
            [-8325.0, -3775.0, 10.8],
            [-8400.0, -3675.0, 15.7],
            [-8500.0, -3650.0, 16.1],
            [-8600.0, -3600.0, 13.8],
            [-8650.0, -3500.0, 12.4],
            [-8725.0, -3400.0, 9.5],
            [-8775.0, -3300.0, 9.7],
            [-8775.0, -3200.0, 20.8],
        ],
    },
]


def _direct_opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _norm_name(s):
    return str(s or '').replace('\u2013', '-').replace('\u2014', '-').strip()


def fetch_plans_v2():
    op = _direct_opener()
    with op.open(PLANS_V2_URL, timeout=15) as resp:
        return json.loads(resp.read().decode('utf-8'))


def extract_ordered_cycle(route):
    """Extract ordered sparse cycle strictly following the user's `edges` topology."""
    wps = [list(w['xyz']) for w in (route.get('waypoints') or [])]
    edges = [list(e) for e in (route.get('edges') or [])]
    n = len(wps)
    if n < 3 or len(edges) != n:
        raise RuntimeError(f'Expected closed cycle with n>=3 and len(edges)==n, got wps={n}, edges={len(edges)}')
    adj = {i: [] for i in range(n)}
    for u, v in edges:
        adj[int(u)].append(int(v))
        adj[int(v)].append(int(u))
    for i, nbrs in adj.items():
        if len(nbrs) != 2:
            raise RuntimeError(f'Vertex {i} degree {len(nbrs)} != 2 in route edges')
    # Start at 0 and walk in the direction of edge[0] (preferring 0 -> 1)
    first_nbr = 1 if 1 in adj[0] else adj[0][0]
    order = [0, first_nbr]
    while len(order) < n:
        cur = order[-1]
        prev = order[-2]
        nxt = adj[cur][0] if adj[cur][1] == prev else adj[cur][1]
        order.append(nxt)
    if order[0] not in adj[order[-1]]:
        raise RuntimeError('Edges do not form a single Hamiltonian cycle')
    return wps, edges, order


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
        return 0.0, False
    mw = 0.0
    any_swim = False
    for p in pts:
        wd, sw = water_depth_at(p, liquid_map)
        if sw:
            any_swim = True
        if wd > mw:
            mw = wd
    return round(mw, 3), any_swim


def snap_chain(nav, pts, liquid_map, solver):
    gpts = [snap_ground_z(p, liquid_map, solver)[0] for p in pts]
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
    """Submit a NEW route to :8817 with overwrite=False (direct, no proxy) and GET-verify match=True."""
    if name in PROTECTED_PLANS:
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
    if not match:
        raise RuntimeError(f':8817 GET verification failed for {name!r}: found={found is not None}')
    return {
        'name': name,
        'overwrite': False,
        'save_res': save_res,
        'found': found is not None,
        'match': match,
        'waypoints': len(draft['waypoints']),
        'edges': len(draft['edges']),
    }


def query_all_tanaris_creatures():
    sql = (
        "SELECT c.guid, c.id1, ct.name, ct.faction, ct.type, ct.rank, "
        "ct.minlevel, ct.maxlevel, ct.npcflag, ct.unit_flags, ct.unit_class, "
        "c.position_x, c.position_y, c.position_z, c.spawntimesecs, c.wander_distance "
        "FROM creature c JOIN creature_template ct ON c.id1=ct.entry "
        "WHERE c.map=1 AND c.position_x BETWEEN -9400 AND -6800 "
        "AND c.position_y BETWEEN -4600 AND -2500 "
        "ORDER BY c.guid"
    )
    out = []
    for r in _run_world_tsv(sql):
        if len(r) < 16:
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
            'unit_class': int(r[10]),
            'x': float(r[11]),
            'y': float(r[12]),
            'z': float(r[13]),
            'respawn': int(r[14]),
            'wander': float(r[15]),
            'position': [float(r[11]), float(r[12]), float(r[13])],
        })
    return out


def build_stage(cfg, plans, tanaris_all, spawns, factions, alliance_pts, ref_stage, nav, liquid_map, solver, publish):
    stage_id = cfg['stage_id']
    plan_name = cfg['source_plan_name']
    route_name = cfg['source_route_name']
    plan = next((p for p in plans if p.get('name') == plan_name), None)
    if plan is None:
        plan = next((p for p in plans if _norm_name(p.get('name')) == _norm_name(plan_name)), None)
    if plan is None:
        raise RuntimeError(f'Plan {plan_name!r} not found in {PLANS_V2_URL}')
    routes = (plan.get('data') or {}).get('routes') or []
    route = next((r for r in routes if r.get('name') == route_name), None)
    if route is None:
        raise RuntimeError(f'Route {route_name!r} not found in {plan_name!r}')

    raw_wps, raw_edges, cycle_order = extract_ordered_cycle(route)
    ordered_raw = [raw_wps[i] for i in cycle_order]

    # 1. Ground-calibrate all sparse waypoints (exact XY & cycle topology preserved)
    snapped_wps = []
    z_sources = {}
    max_z_adj = 0.0
    for raw in ordered_raw:
        pt, src = snap_ground_z(raw, liquid_map, solver)
        snapped_wps.append(pt)
        z_sources[src] = z_sources.get(src, 0) + 1
        max_z_adj = max(max_z_adj, abs(pt[2] - float(raw[2])))

    xs = [p[0] for p in snapped_wps]
    ys = [p[1] for p in snapped_wps]
    zs = [p[2] for p in snapped_wps]
    mean_z = sum(zs) / len(zs)
    # Bounding box with >=45yd margin rounded outward to 5yd
    bounds = [
        int(math.floor((min(xs) - 50.0) / 5.0) * 5),
        int(math.ceil((max(xs) + 50.0) / 5.0) * 5),
        int(math.floor((min(ys) - 50.0) / 5.0) * 5),
        int(math.ceil((max(ys) + 50.0) / 5.0) * 5),
    ]
    x0, x1, y0, y1 = bounds

    entry_idx = int(cfg['entry_cycle_idx'])
    goal = snapped_wps[entry_idx]
    rot_wps = snapped_wps[entry_idx:] + snapped_wps[:entry_idx]
    n_wps = len(rot_wps)

    anchor = list(ref_stage['login_anchor'])
    town_service = ref_stage['town_service']
    consumables = ref_stage['consumables']

    # 2. Build mounted outbound & return corridors (Detour -> ~5yd resample -> ground snap)
    out_snapped, out_dense = snap_chain(nav, [anchor, *cfg['out_via'], goal], liquid_map, solver)
    out_via = out_snapped[1:-1]
    back_via = list(reversed(out_via))

    out_5 = resample_path_5yd(out_dense)
    out_5[0] = list(anchor)
    out_5[-1] = list(goal)
    for i in range(1, len(out_5) - 1):
        out_5[i], _ = snap_ground_z(out_5[i], liquid_map, solver)
    back_5 = list(reversed(out_5))

    return_chunks([dict(zip('xyz', p)) for p in out_5], anchor, goal)
    return_chunks([dict(zip('xyz', p)) for p in back_5], goal, anchor)

    out_poly = validate_route_polyline(out_5, max_slope_deg=35.0, max_z_step_yd=2.5, loop=False)
    back_poly = validate_route_polyline(back_5, max_slope_deg=35.0, max_z_step_yd=2.5, loop=False)
    if not (out_poly['ok'] and back_poly['ok']):
        raise RuntimeError(f'{stage_id}: corridor polyline check failed: out={out_poly}, back={back_poly}')

    # 14.0 yd/s physics solver verification (HARD GATE: fall_events=0, steep_count=0, swim_legs=0)
    out_solve = solver.solve_path(
        out_5[0], [{'x': p[0], 'y': p[1], 'z': p[2]} for p in out_5[1:]],
        allow_swim=False, run_speed=MOUNT_SPEED_YPS, enable_gravity=True, reject_steep_climb=True,
    )
    back_solve = solver.solve_path(
        back_5[0], [{'x': p[0], 'y': p[1], 'z': p[2]} for p in back_5[1:]],
        allow_swim=False, run_speed=MOUNT_SPEED_YPS, enable_gravity=True, reject_steep_climb=True,
    )
    for tag, sol in (('out', out_solve), ('back', back_solve)):
        s = sol.summary
        if s['fall_events'] != 0 or s['steep_count'] != 0 or s['swim_legs'] != 0:
            raise RuntimeError(f'{stage_id} {tag} 14yd/s solver gate failed: {s}')

    out_trim = [p for p in out_5 if math.hypot(p[0] - goal[0], p[1] - goal[1]) > 22.0]
    out_aud = audit_corridor(out_5, spawns, factions, player_level=cfg['start_level'])
    trim_aud = audit_corridor(out_trim, spawns, factions, player_level=cfg['start_level']) if len(out_trim) >= 2 else out_aud
    corr_mw, corr_sw = max_water_along(out_5, liquid_map)
    min_alliance = {
        nm: round(min(math.hypot(p[0] - ax, p[1] - ay) for p in out_5), 1)
        for ax, ay, nm in alliance_pts
    }
    for nm, dist in min_alliance.items():
        if dist < 60.0:
            raise RuntimeError(f'{stage_id}: corridor too close to Alliance NPC {nm}: {dist}yd < 60yd')

    # 3. Verify Detour reachability, water depth, and slopes on EVERY sparse loop edge
    sparse_legs = [[rot_wps[i], rot_wps[(i + 1) % n_wps]] for i in range(n_wps)]
    straight_len = 0.0
    detour_len = 0.0
    min_leg_yd = math.inf
    max_leg_yd = 0.0
    max_detour_deg = 0.0
    max_detour_5s = 0.0
    max_loop_water = 0.0
    for a, b in sparse_legs:
        dxy = math.hypot(b[0] - a[0], b[1] - a[1])
        straight_len += dxy
        min_leg_yd = min(min_leg_yd, dxy)
        max_leg_yd = max(max_leg_yd, dxy)
        dense = nav.safe_hop(a, b)
        detour_len += sum(math.hypot(q[0] - p[0], q[1] - p[1]) for p, q in zip(dense, dense[1:]))
        max_detour_5s = max(max_detour_5s, max_5yd_slope(dense))
        ewd, esw = max_water_along(dense, liquid_map)
        max_loop_water = max(max_loop_water, ewd)
        if esw:
            raise RuntimeError(f'{stage_id}: unexpected swim edge along Tanaris desert loop')
        for p, q in zip(dense, dense[1:]):
            sdxy = math.hypot(q[0] - p[0], q[1] - p[1])
            if sdxy >= 0.5:
                max_detour_deg = max(max_detour_deg, math.degrees(math.atan2(abs(q[2] - p[2]), sdxy)))
        return_chunks([dict(zip('xyz', p)) for p in [a, b]], a, b)

    # 4. Along-route creature audit (within 30yd & 40yd, filtering underground Z)
    excl_set = set(EXCLUDE_ENTRIES)
    friendly_factions = {29, 35, 83, 85, 188, 775, 1719, 1749, 1779}
    loop_mobs_40 = {}
    spawns_30 = 0
    spawns_40 = 0
    elites_near = []
    for c in tanaris_all:
        if c['type'] == 8 or abs(c['z'] - mean_z) > 45.0:
            continue
        pos = c['position']
        pd = min(segment_distance(pos, a, b) for a, b in sparse_legs)
        if c['rank'] > 0 and pd <= 120.0:
            elites_near.append({
                'entry': c['entry'], 'name': c['name'], 'level': f"{c['min']}-{c['max']}",
                'rank': c['rank'], 'dist_yd': round(pd, 1),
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

    # 5. Write spawn memory JSON (strict unidirectional sparse-waypoint loop)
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
                'levels': list(cfg['level_band']),
            }
            for idx, pt in enumerate(rot_wps, 1)
        ],
    }
    sp_path = ROOT / f'data/stages/{stage_id}_spawns.json'
    sp_path.write_text(json.dumps(spawn_seed, indent=2) + '\n', encoding='utf-8')

    # 6. Write stage JSON
    corr_out_name = f'{stage_id}_corridor'
    corr_back_name = f'{stage_id}_corridor_back'
    spec = {
        'stage_id': stage_id,
        'profile': 'AzerothCore 3.3.5a / Horde Orc Warrior',
        'area': cfg['area'],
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
        'start_level': cfg['start_level'],
        'stop_level': cfg['stop_level'],
        'field_seconds': 3600,
        'max_kills': 200,
        'combat_floor': cfg['combat_floor'],
        'patrol_no_progress_seconds': 210,
        'progression': True,
        'short_step_approach': True,
        'reviewed_contact': True,
        'check_approach_chunk_exit': True,
        'reapproaches': 3,
        'world_rows_file': 'data/world_creatures_map1.json',
        'min_start_health': cfg['min_start_health'],
        'min_durability_ratio': 0.3,
        'spawn_memory_file': f'data/stages/{stage_id}_spawns.json',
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
        'level_band': cfg['level_band'],
        'use_entry_allowlist': False,
        'prefer_near_level': True,
        'early_attack_on_approach': True,
        'max_target_level_delta': 2,
        'max_defend_level_delta': 5,
        'max_simultaneous_attackers': 2,
        'multi_attacker_floor_ratio': 0.35,
        'multi_attacker_engage_min_ratio': 0.65,
        'multi_attacker_max_level_delta': 3,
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
        'mount_spell_id': MOUNT_SPELL_ID,
        'white_vendor_trash_file': 'data/white_vendor_trash_prices.json',
        'area_inventory': {'spawns': area_spawns},
        'base': {
            'route_id': stage_id,
            'login_anchor': anchor,
            'goal': list(goal),
            'out': out_5,
            'back': back_5,
        },
        'legs': sparse_legs,
        'town_service': town_service,
        'consumables': consumables,
        'manual_route_meta': {
            'source_plan': plan.get('name'),
            'source_route_id': route.get('id'),
            'source_route_name': route.get('name'),
            'source': (plan.get('data') or {}).get('source', 'tanaris'),
            'loop': True,
            'sparse_waypoints': n_wps,
            'source_edges': raw_edges,
            'entry_cycle_index': entry_idx,
            'entry_raw_index': cycle_order[entry_idx],
            'corridor_out_8817': corr_out_name,
            'corridor_back_8817': corr_back_name,
        },
    }
    stage_path = ROOT / f'data/stages/{stage_id}.json'
    stage_path.write_text(json.dumps(spec, separators=(',', ':')) + '\n', encoding='utf-8')

    rep = {
        'stage_id': stage_id,
        'source_plan': plan.get('name'),
        'start_level': cfg['start_level'],
        'stop_level': cfg['stop_level'],
        'stage_file': str(stage_path.relative_to(ROOT)),
        'spawn_file': str(sp_path.relative_to(ROOT)),
        'loop': {
            'waypoints': n_wps,
            'edges': len(raw_edges),
            'entry_cycle_idx': entry_idx,
            'entry_raw_idx': cycle_order[entry_idx],
            'goal': goal,
            'straight_len_yd': round(straight_len, 1),
            'detour_len_yd': round(detour_len, 1),
            'min_leg_yd': round(min_leg_yd, 1),
            'max_leg_yd': round(max_leg_yd, 1),
            'max_detour_deg': round(max_detour_deg, 1),
            'max_detour_5yd_slope': round(max_detour_5s, 3),
            'max_water_yd': max_loop_water,
            'max_z_adj_yd': round(max_z_adj, 4),
        },
        'corridor_14yps': {
            'out_name': corr_out_name,
            'back_name': corr_back_name,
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
        'spawns_30yd': spawns_30,
        'spawns_40yd': spawns_40,
        'area_inventory_count': len(area_spawns),
        'loop_mobs_40yd': sorted(loop_mobs_40.values(), key=lambda x: (-x['count_40yd'], x['entry'])),
        'elites_within_120yd': sorted(elites_near, key=lambda x: x['dist_yd'])[:5],
    }

    if publish:
        out_draft = make_corridor_draft_v1('tanaris', out_5)
        back_draft = make_corridor_draft_v1('tanaris', back_5)
        rep['route_library_8817'] = {
            'out': post_and_verify_8817_no_overwrite(corr_out_name, out_draft),
            'back': post_and_verify_8817_no_overwrite(corr_back_name, back_draft),
        }

    return rep


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--publish', action='store_true',
                        help='Submit all 6 corridors to :8817 with overwrite=False (no proxy) and GET-verify match=True')
    args = parser.parse_args()

    plans = fetch_plans_v2()
    tanaris_all = query_all_tanaris_creatures()
    spawns = query_map_spawns(1)
    factions = load_faction_table()
    ap_rows = _run_world_tsv(
        "SELECT c.id1, ct.name, c.position_x, c.position_y "
        "FROM creature c JOIN creature_template ct ON c.id1=ct.entry "
        "WHERE c.map=1 AND c.id1 IN (7823, 25916)"
    )
    alliance_pts = [(float(r[2]), float(r[3]), f'{r[0]}_{r[1]}') for r in ap_rows]

    ref_stage = json.loads((ROOT / 'data/stages/40_44_tanaris_gadgetzan.json').read_text(encoding='utf-8'))
    maps_dir = Path('/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/maps')
    mmaps_dir = '/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/mmaps'
    liquid_map = OutdoorLiquidMap(maps_dir, 1)
    solver = create_default_motion_solver(1, mmaps_dir=mmaps_dir)

    try:
        # Verify shared Gadgetzan vendor paths once
        ts = ref_stage['town_service']
        vendor_checks = {}
        for lbl, path in (
            ('to_vendor', ts['to_vendor']),
            ('from_vendor', ts['from_vendor']),
            ('to_supply', ts['supply_vendor']['to_supply_vendor']),
            ('from_supply', ts['supply_vendor']['from_supply_vendor']),
        ):
            sol = solver.solve_path(path[0], [{'x': p[0], 'y': p[1], 'z': p[2]} for p in path[1:]],
                                    allow_swim=False)
            vendor_checks[lbl] = {k: sol.summary[k] for k in ('fall_events', 'steep_count', 'swim_legs', 'max_z_delta')}

        reports = []
        with ResidentNav(1) as nav:
            for cfg in STAGE_DEFS:
                reports.append(build_stage(
                    cfg, plans, tanaris_all, spawns, factions, alliance_pts,
                    ref_stage, nav, liquid_map, solver, publish=args.publish,
                ))

        print(json.dumps({'vendor_checks': vendor_checks, 'stages': reports}, ensure_ascii=False, indent=2))
    finally:
        solver.surface.close()


if __name__ == '__main__':
    main()
