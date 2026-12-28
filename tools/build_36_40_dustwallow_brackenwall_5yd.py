"""Offline generator, verifier & :8817 publisher for:
  1. Lv 36-40 Dustwallow Marsh - Brackenwall Village 5yd stage
     (data/stages/36_40_dustwallow_brackenwall_5yd.json + _spawns.json)
  2. Camp Taurajo -> Brackenwall Village transit relay
     (data/stages/36_barrens_taurajo_to_brackenwall_relay.json)

Strictly offline: never opens a game session, never modifies game DB.
Run inside WSL WoWLab where ResidentNav(1) and OutdoorLiquidMap(1) are available.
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
from agent_wow_surface_plan import load_faction_table
from build_barrens_12_20_5yd_candidates import evaluate_loop, make_patrol_draft_v1, resample_path_5yd
from build_relay_auto import ResidentNav, audit_corridor, max_5yd_slope
from leveling_ops import query_map_spawns

STAGE_ID = '36_40_dustwallow_brackenwall_5yd'
CORRIDOR_OUT_NAME = f'{STAGE_ID}_corridor'
CORRIDOR_BACK_NAME = f'{STAGE_ID}_corridor_back'
RELAY_STAGE_ID = '36_barrens_taurajo_to_brackenwall_relay'

BASE_8817 = 'http://100.116.145.92:8817'

# Unified bounding box covering all 22 verified dry/shallow Lv37-38 spawns
# (100% pure melee 4343/4412/4347 + critters + friendly NPC 4503; 0 elites/casters/guards)
BOUNDS = [-3630, -3358, -3152, -2787]
ENTRIES = [4343, 4347, 4412]
LEVEL_BAND = [35, 39]
EXCLUDE_ENTRIES = [
    4503,   # Mudcrush Durtfeet (friendly quest NPC)
    4980,   # Paval Reethe (friendly NPC)
    4983,   # Ogron (friendly NPC)
    10036,  # Brackenwall Enforcer (Horde guard)
    23594,  # Grimtotem Destroyer (south-west outside box)
    23595,  # Grimtotem Earthbinder (caster, south-west outside box)
]

# Brackenwall Village safe anchor & vendors (verified from 37_40_dustwallow_brackenwall.json)
RAW_ANCHOR = [-3140.57, -2941.83, 33.944]
REPAIR_VENDOR_ENTRY = 4884
REPAIR_VENDOR_NAME = 'Zulrg'
REPAIR_VENDOR_POS = [-3146.33, -2873.78, 34.3575]
RAW_REPAIR_STAND = [-3145.6, -2876.0, 34.35]

SUPPLY_VENDOR_ENTRY = 4879
SUPPLY_VENDOR_NAME = "Ogg'marr"
SUPPLY_VENDOR_POS = [-3117.45, -2902.0, 34.0738]
RAW_SUPPLY_STAND = [-3119.5, -2903.5, 34.16]

# Proven dry-land outbound corridor from Brackenwall anchor to hunt entrance
RAW_OUT_VIA = [
    [-3165.0, -2745.0, 32.96],
    [-3285.0, -2745.0, 47.0],
]
RAW_GOAL = [-3405.0, -2850.0, 34.39544]

# Clean unidirectional clockwise dry-land patrol loop covering all 22 verified spawns
# Guided directly by ADT liquid depth map (zero deep swim, zero OOB)
RAW_PATROL = [
    RAW_GOAL,
    [-3425.0, -2810.0, 34.0],   # dry pass north of Pool A
    [-3465.3, -2835.9, 38.2],   # 4412 core
    [-3472.6, -2798.8, 34.4],   # 4343 core
    [-3495.0, -2795.4, 37.9],   # 4347 core
    [-3535.0, -2825.0, 33.2],   # dry stepping stone into west_marsh_flat
    [-3577.0, -2823.2, 32.4],   # 4343 west_marsh_flat
    [-3535.0, -2825.0, 33.2],   # dry return east of NW tree
    [-3528.9, -2896.5, 30.9],   # 4343 west_marsh_flat
    [-3500.0, -2925.0, 32.0],   # dry ridge north of Pool C (covers 4343 [-3489.4,-2920.0])
    [-3525.0, -2940.0, 33.0],   # dry ridge west of Pool C
    [-3551.1, -2975.8, 34.7],   # 4412 west_marsh_flat
    [-3575.0, -2975.0, 35.0],   # dry pass west
    [-3611.5, -2970.2, 33.2],   # 4343 west_marsh_flat
    [-3581.8, -2946.1, 38.2],   # 4412 west_marsh_flat
    [-3616.8, -2906.5, 39.4],   # 4347 west_marsh_flat
    [-3595.0, -2900.0, 36.2],   # certified stepping stone W
    [-3580.4, -2870.2, 34.3],   # 4343 west_marsh_flat (covers 31693 at 24yd)
    [-3615.3, -2834.5, 35.6],   # 4412 west_marsh_flat
    [-3580.4, -2870.2, 34.3],   # dry return south
    [-3595.0, -2900.0, 36.2],   # certified stepping stone W
    [-3581.8, -2946.1, 38.2],   # dry return SE
    [-3551.1, -2975.8, 34.7],   # dry ridge SW
    [-3555.0, -3045.0, 35.0],   # dry bank west of Pool D
    [-3505.0, -3055.0, 34.0],   # dry bank south of Pool D (covers 4343 [-3505.1,-3019.3] at 35yd)
    [-3476.2, -3037.8, 31.9],   # 4343 core
    [-3466.7, -2983.3, 37.1],   # 4347 core
    [-3443.4, -3082.0, 37.8],   # 4347 core
    [-3429.4, -3140.3, 44.5],   # 4347 south_east_shelf
    [-3385.1, -3136.2, 31.6],   # 4343 south_east_shelf
    [-3363.6, -3129.4, 33.6],   # 4343 south_east_shelf
    [-3385.1, -3136.2, 31.6],   # dry return along south shelf
    [-3415.0, -3095.0, 36.0],   # dry shelf west of Pool E
    [-3395.0, -3060.0, 35.0],   # dry approach north of Pool E
    [-3371.3, -3077.8, 31.1],   # 4343 south_east_shelf
    [-3422.1, -3029.7, 41.9],   # 4412 core
    [-3476.2, -3037.8, 31.9],   # dry return along south bank (avoids 60-deg root bridge)
    [-3505.0, -3055.0, 34.0],   # dry bank south of Pool D
    [-3555.0, -3045.0, 35.0],   # dry bank west of Pool D
    [-3551.1, -2975.8, 34.7],   # dry ridge SW
    [-3525.0, -2940.0, 33.0],   # dry ridge west of Pool C
    [-3528.9, -2896.5, 30.9],   # dry ridge north
    [-3535.0, -2825.0, 33.2],   # dry stepping stone north
    [-3495.0, -2795.4, 37.9],   # dry return east along north rim
    [-3472.6, -2798.8, 34.4],   # 4343 core
    [-3465.3, -2835.9, 38.2],   # 4412 core
    [-3425.0, -2810.0, 34.0],   # dry pass north of Pool A back to goal
]

# Southern Barrens [-3640,-2260] -> Dustwallow Marsh pass -> Brackenwall Village
# (Prefixed by proven 24_26_barrens_taurajo_to_south_beasts_relay from Camp Taurajo [-2445,-2060])
TAURAJO_ANCHOR = [-2445.0, -2060.0, 97.73]
RAW_SOUTH_BARRENS_TO_BRACKENWALL = [
    [-3640.0, -2260.0, 92.23],
    [-3600.0, -2420.0, 92.0],
    [-3585.0, -2540.0, 66.0],
    [-3560.0, -2650.0, 36.0],
    [-3500.0, -2730.0, 33.0],
    [-3380.0, -2745.0, 36.0],
    [-3285.0, -2745.0, 47.0],
    [-3165.0, -2745.0, 33.0],
    RAW_ANCHOR,
]


def snap_ground(pt, liquid_map):
    if liquid_map is None:
        return list(pt)
    ts = liquid_map.terrain_sample(pt[0], pt[1])
    if ts and ts.get('ground_z') is not None:
        return [float(pt[0]), float(pt[1]), round(float(ts['ground_z']), 5)]
    return list(pt)


def safe_hop_sym(nav, a, b):
    try:
        return nav.safe_hop(a, b)
    except Exception:
        return list(reversed(nav.safe_hop(b, a)))


def snap_chain(nav, pts, liquid_map=None):
    gpts = [snap_ground(p, liquid_map) for p in pts]
    dense_all = []
    snapped = []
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


def make_open_draft_v1(source, pts):
    wps = [{'xyz': [round(float(c), 3) for c in p[:3]]} for p in pts]
    edges = [[i, i + 1] for i in range(len(wps) - 1)]
    return {
        'schema': 'patrol-draft/v1',
        'source': source,
        'loop': False,
        'waypoints': wps,
        'edges': edges,
    }


def post_and_verify_8817(map_key, name, draft, *, overwrite=False):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    url = f'{BASE_8817}/route-library?{map_key}'
    payload = json.dumps({'action': 'save', 'name': name, 'data': draft, 'overwrite': bool(overwrite)}).encode('utf-8')
    req = urllib.request.Request(
        url,
        data=payload,
        headers={'Content-Type': 'application/json'},
        method='POST',
    )
    with opener.open(req, timeout=15) as resp:
        save_res = json.loads(resp.read().decode('utf-8'))
    with opener.open(url, timeout=15) as resp:
        items = json.loads(resp.read().decode('utf-8'))
    found = next((x for x in items if x.get('name') == name), None)
    match = (found is not None and found.get('data') == draft)
    return {
        'map': map_key,
        'name': name,
        'overwrite': bool(overwrite),
        'save_res': save_res,
        'found': found is not None,
        'match': match,
        'waypoints': len(draft['waypoints']),
        'edges': len(draft['edges']),
    }


def steep_steps(pts, thresh_deg=35.0):
    out = []
    for i, (a, b) in enumerate(zip(pts, pts[1:])):
        dxy = math.hypot(b[0] - a[0], b[1] - a[1])
        dz = abs(b[2] - a[2])
        deg = math.degrees(math.atan2(dz, max(1e-6, dxy)))
        if deg >= thresh_deg:
            out.append({'i': i, 'deg': round(deg, 1), 'dxy': round(dxy, 2), 'dz': round(dz, 2), 'a': [round(v, 1) for v in a], 'b': [round(v, 1) for v in b]})
    return out


def max_water_along(pts, liquid_map):
    if liquid_map is None:
        return 0.0, None
    mw = 0.0
    worst = None
    for p in pts:
        ts = liquid_map.terrain_sample(p[0], p[1])
        lz = (ts or {}).get('liquid_z')
        wd = max(0.0, float(lz) - float(p[2])) if lz is not None else 0.0
        if wd > mw:
            mw = wd
            worst = [round(p[0], 2), round(p[1], 2), round(p[2], 2), round(wd, 3), bool(liquid_map.swim_at(p))]
    return round(mw, 3), worst


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--publish', action='store_true', help='Submit routes to :8817 with overwrite=False and verify match=True')
    parser.add_argument('--diagnose', action='store_true', help='Check every patrol & relay hop individually')
    args = parser.parse_args()

    spawns = query_map_spawns(1)
    factions = load_faction_table()
    maps_dir = Path('/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/maps')
    liquid_map = OutdoorLiquidMap(maps_dir, 1) if maps_dir.is_dir() else None

    old_stage = json.loads((ROOT / 'data/stages/37_40_dustwallow_brackenwall.json').read_text(encoding='utf-8'))

    if args.diagnose:
        with ResidentNav(1) as nav:
            for name, raw, loop in [('PATROL', RAW_PATROL, True), ('RELAY', RAW_SOUTH_BARRENS_TO_BRACKENWALL, False)]:
                pts = [snap_ground(p, liquid_map) for p in raw]
                n = len(pts) if loop else len(pts) - 1
                fails = 0
                for i in range(n):
                    a, c = pts[i], pts[(i + 1) % len(pts)]
                    try:
                        seg = nav.safe_hop(a, c)
                        mw, worst = max_water_along(seg, liquid_map)
                        oob = [p for p in seg if name == 'PATROL' and not (BOUNDS[0] <= p[0] <= BOUNDS[1] and BOUNDS[2] <= p[1] <= BOUNDS[3])]
                        if mw > 0.5 or oob:
                            print(f'{name}[{i}] WARN mw={mw} worst={worst} oob={len(oob)} {a[:2]} -> {c[:2]}')
                    except Exception as exc:
                        fails += 1
                        print(f'{name}[{i}] FAIL {a[:2]} -> {c[:2]}: {exc}')
                print(f'{name} total={n} fails={fails}')
        return

    old_stage = json.loads((ROOT / 'data/stages/37_40_dustwallow_brackenwall.json').read_text(encoding='utf-8'))
    x0, x1, y0, y1 = BOUNDS

    with ResidentNav(1) as nav:
        # 1. Anchor & Brackenwall vendor paths (repair 4884 Zulrg + supply 4879 Ogg'marr)
        anchor = snap_ground(RAW_ANCHOR, liquid_map)
        to_rep_dense = nav.safe_hop(anchor, snap_ground(RAW_REPAIR_STAND, liquid_map))
        anchor = [round(v, 5) for v in to_rep_dense[0]]
        if liquid_map is not None:
            ts_a = liquid_map.terrain_sample(anchor[0], anchor[1])
            if ts_a and ts_a.get('ground_z') is not None:
                anchor[2] = round(float(ts_a['ground_z']), 5)
        rep_stand = [round(v, 5) for v in to_rep_dense[-1]]
        from_rep_dense = nav.safe_hop(rep_stand, anchor)
        to_vendor = [[round(v, 5) for v in p] for p in resample_path_5yd(to_rep_dense)]
        from_vendor = [[round(v, 5) for v in p] for p in resample_path_5yd(from_rep_dense)]
        to_vendor[0] = anchor
        to_vendor[-1] = rep_stand
        from_vendor[0] = rep_stand
        from_vendor[-1] = anchor

        to_sup_dense = nav.safe_hop(rep_stand, snap_ground(RAW_SUPPLY_STAND, liquid_map))
        sup_stand = [round(v, 5) for v in to_sup_dense[-1]]
        from_sup_dense = nav.safe_hop(sup_stand, anchor)
        to_supply = [[round(v, 5) for v in p] for p in resample_path_5yd(to_sup_dense)]
        from_supply = [[round(v, 5) for v in p] for p in resample_path_5yd(from_sup_dense)]
        to_supply[0] = rep_stand
        to_supply[-1] = sup_stand
        from_supply[0] = sup_stand
        from_supply[-1] = anchor

        # 2. Outbound & symmetric return corridors (Detour -> 5yd)
        out_snapped, out_dense = snap_chain(nav, [anchor, *RAW_OUT_VIA, RAW_GOAL], liquid_map)
        goal = out_snapped[-1]
        out_via = out_snapped[1:-1]
        back_via = list(reversed(out_via))
        back_dense = list(reversed(out_dense))

        out_5 = resample_path_5yd(out_dense)
        out_5[0] = anchor
        out_5[-1] = goal
        back_5 = list(reversed(out_5))
        return_chunks([dict(zip('xyz', p)) for p in out_5], anchor, goal)
        return_chunks([dict(zip('xyz', p)) for p in back_5], goal, anchor)

        out_audit = audit_corridor(out_dense, spawns, factions, player_level=36)
        back_audit = audit_corridor(back_dense, spawns, factions, player_level=36)

        # 3. Patrol loop (Detour -> 5yd)
        snapped_patrol = [goal]
        prev = goal
        for pt in RAW_PATROL[1:]:
            seg = safe_hop_sym(nav, prev, snap_ground(pt, liquid_map))
            snapped_patrol.append([round(v, 5) for v in seg[-1]])
            prev = seg[-1]

        legs_5 = []
        dense_max_slope = 0.0
        for li, (a, b) in enumerate(zip(snapped_patrol, snapped_patrol[1:] + snapped_patrol[:1])):
            dense = safe_hop_sym(nav, a, b)
            dense_max_slope = max(dense_max_slope, max_5yd_slope(dense))
            sleg = resample_path_5yd(dense)
            sleg[0] = a
            sleg[-1] = b
            for p in sleg:
                if not (x0 <= p[0] <= x1 and y0 <= p[1] <= y1):
                    raise ValueError(f'Patrol point OOB {p} on leg {li}: {a} -> {b}')
            return_chunks([dict(zip('xyz', p)) for p in sleg], a, b)
            legs_5.append(sleg)

        # 4. Camp Taurajo -> Brackenwall Village relay (splice proven 24_26 Taurajo->SouthBeasts + Detour pass -> Brackenwall)
        sb_relay = json.loads((ROOT / 'data/stages/24_26_barrens_taurajo_to_south_beasts_relay.json').read_text(encoding='utf-8'))
        sb_pts = list(sb_relay['base']['out'])
        relay_pts_in = list(RAW_SOUTH_BARRENS_TO_BRACKENWALL)
        relay_pts_in[0] = sb_pts[-1]
        relay_pts_in[-1] = anchor
        _, pass_dense = snap_chain(nav, relay_pts_in, liquid_map)
        relay_dense = sb_pts + pass_dense[1:]
        relay_5 = resample_path_5yd(relay_dense)
        relay_5[0] = [round(v, 5) for v in sb_pts[0]]
        relay_5[-1] = anchor
        return_chunks([dict(zip('xyz', p)) for p in relay_5], relay_5[0], relay_5[-1])
        relay_audit = audit_corridor(relay_dense, spawns, factions, player_level=36)
        relay_slope = round(max_5yd_slope(relay_dense), 4)
        relay_water, relay_worst_water = max_water_along(relay_5, liquid_map)

    # Evaluate patrol loop & water/slope/guards
    ev = evaluate_loop(legs_5, spawns, BOUNDS, 36, ENTRIES, liquid_map)
    ev['dense_max_5yd_slope'] = round(dense_max_slope, 4)
    ev['patrol_max_water_yd'], ev['patrol_worst_water'] = max_water_along([p for lg in legs_5 for p in lg], liquid_map)
    ev['corridor_out_yd'] = out_audit['length_yd']
    ev['corridor_out_blockers'] = out_audit['hostile_blockers']
    ev['corridor_out_strict_v'] = len(out_audit['strict_hostile_violations'])
    ev['corridor_out_margin_yd'] = out_audit['min_hostile_margin_yd']
    ev['corridor_back_yd'] = back_audit['length_yd']
    ev['corridor_back_blockers'] = back_audit['hostile_blockers']
    ev['corridor_back_strict_v'] = len(back_audit['strict_hostile_violations'])
    ev['corridor_back_margin_yd'] = back_audit['min_hostile_margin_yd']
    ev['corridor_max_water_yd'], ev['corridor_worst_water'] = max_water_along(out_5 + back_5, liquid_map)
    c_chk = validate_route_polyline(out_5, max_slope_deg=38.0, max_z_step_yd=2.5, loop=False)
    ev['corridor_poly_ok'] = c_chk['ok']
    ev['corridor_max_slope_deg'] = round(float(c_chk.get('max_slope_deg_observed') or 0.0), 1)
    p_flat = [p for lg in legs_5 for p in lg[:-1]]
    p_chk = validate_route_polyline(p_flat, max_slope_deg=38.0, max_z_step_yd=2.5, loop=True)
    ev['patrol_poly_ok'] = p_chk['ok']
    ev['patrol_max_slope_deg'] = round(float(p_chk.get('max_slope_deg_observed') or 0.0), 1)

    # Check ALL non-target hostile / high-level / guard spawns within 100yd of patrol or corridor
    other_hostiles = []
    for s in spawns:
        if s['entry'] in set(ENTRIES) and s['rank'] == 0 and s['max'] <= 38:
            continue
        frec = factions.get(s['faction'])
        ish = bool(frec and s.get('type') != 8 and (frec[5] & 5 or 2 in frec[6:10]))
        if not (ish or s['rank'] > 0):
            continue
        pos = [s['x'], s['y'], s['z']]
        pd = min(segment_distance(pos, a, b) for lg in legs_5 for a, b in zip(lg, lg[1:]))
        cd = min(segment_distance(pos, a, b) for a, b in zip(out_5, out_5[1:]))
        md = min(pd, cd)
        if md < 100.0:
            other_hostiles.append((round(md, 1), s['entry'], s['name'], f"{s['min']}-{s['max']}", f"r{s['rank']}", round(pd, 1), round(cd, 1)))
    other_hostiles.sort()
    ev['nearest_other_hostiles'] = other_hostiles[:10]

    # Verified dry/shallow 22 spawns from 37_40_dustwallow_brackenwall.json
    verified_spawns = list(old_stage['area_inventory']['spawns']) + list(old_stage['bounds_expansion']['spawns'])
    # Ensure every target entry has full fields
    targets = []
    for sp in verified_spawns:
        pos = list(sp['position'])
        targets.append({
            'spawn': int(sp['spawn']),
            'entry': int(sp['entry']),
            'faction': int(sp.get('faction') or (16 if sp['entry'] == 4343 else 14 if sp['entry'] == 4347 else 22)),
            'type': 1,
            'rank': 0,
            'min': int(sp['min']),
            'max': int(sp['max']),
            'x': float(pos[0]),
            'y': float(pos[1]),
            'z': float(pos[2]),
            'respawn': int(sp.get('respawn') or 360),
            'wander': float(sp.get('wander') or 10.0),
            'name': sp['name'],
            'position': pos,
        })
    ev['verified_spawns_count'] = len(targets)
    cov_55 = sum(
        1 for t in targets
        if min(segment_distance(t['position'], a, b) for lg in legs_5 for a, b in zip(lg, lg[1:])) <= 55.0
    )
    ev['verified_spawns_covered_55yd'] = cov_55

    # Write spawn seed JSON
    spawn_seed = {
        'bounds': [float(v) for v in BOUNDS],
        'mode': 'patrol',
        'min_patrol_spots': 10,
        'cluster_radius': 18.0,
        'spot_radius': 20.0,
        'attack_radius': 30.0,
        'arrival_radius': 15.0,
        'respawn_estimate_seconds': 360.0,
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
    sp_path = ROOT / f'data/stages/{STAGE_ID}_spawns.json'
    sp_path.write_text(json.dumps(spawn_seed, indent=2) + '\n', encoding='utf-8')

    # Write stage JSON
    spec = {
        'stage_id': STAGE_ID,
        'profile': 'AzerothCore 3.3.5a / Horde Orc Warrior',
        'area': 'Dustwallow Marsh - Brackenwall South Dry/Shallow 5yd Unidirectional Loop (22 verified lv37-38 pure melee beasts: Drywallow Snapper 4343, Noxious Reaver 4347, Darkfang Creeper 4412; 0 deep swim, 0 casters/elites/guards)',
        'map': 1,
        'bounds': BOUNDS,
        'login_anchor': anchor,
        'out_via': out_via,
        'goal': goal,
        'back_via': back_via,
        'refuge': anchor,
        'patrol': snapped_patrol,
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
        'entries': ENTRIES,
        'level_band': LEVEL_BAND,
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
            '<=-2': 0.45, '-1': 0.50, '0': 0.55, '1': 0.60, '2': 0.65, '3': 0.70, '4': 0.72, '5': 0.75,
        },
        'field_leash_resume': True,
        'field_leash_origin_block_seconds': 180.0,
        'field_leash_origin_block_radius': 24.0,
        'exclude_entries': EXCLUDE_ENTRIES,
        'corridor_mount_enabled': True,
        'mount_spell_id': 580,
        'white_vendor_trash_file': 'data/white_vendor_trash_prices.json',
        'area_inventory': {'spawns': targets},
        'base': {
            'route_id': STAGE_ID,
            'login_anchor': anchor,
            'goal': goal,
            'out': out_5,
            'back': back_5,
        },
        'legs': legs_5,
        'town_service': {
            'vendor_entry': REPAIR_VENDOR_ENTRY,
            'vendor_name': REPAIR_VENDOR_NAME,
            'vendor_position': REPAIR_VENDOR_POS,
            'stand_point': rep_stand,
            'can_repair': True,
            'repair_below_ratio': 0.85,
            'sell_min_stacks': 1,
            'respect_quests': True,
            'extra_sell_prices': {},
            'to_vendor': to_vendor,
            'from_vendor': from_vendor,
            'supply_vendor': {
                'vendor_entry': SUPPLY_VENDOR_ENTRY,
                'vendor_name': SUPPLY_VENDOR_NAME,
                'vendor_position': SUPPLY_VENDOR_POS,
                'stand_point': sup_stand,
                'to_supply_vendor': to_supply,
                'from_supply_vendor': from_supply,
            },
        },
        'consumables': {
            'enabled': True,
            'eat_below_hp_ratio': 0.72,
            'drink_below_mana_ratio': 0.65,
            'stop_hp_ratio': 0.90,
            'stop_mana_ratio': 0.85,
            'min_missing_hp_for_food': 100,
            'min_missing_mana_for_drink': 180,
            'threat_stand_radius_yards': 14.0,
            'aura_confirm_timeout_seconds': 3.0,
            'reconsume_cooldown_seconds': 2.5,
            'dual_cast_gap_seconds': 0.25,
            'max_consumes_per_recovery': 2,
            'stand_confirm_timeout_seconds': 0.25,
            'allow_dual_consumable': True,
            'resupply': {
                'enabled': True,
                'food_target_count': 120,
                'food_min_trigger_count': 40,
                'drink_target_count': 0,
                'drink_min_trigger_count': 0,
                'reserve_bag_slots': 4,
                'min_copper_reserve': 50000,
            },
        },
        'patrol_draft_v1_meta': {
            'source': 'dustwallow',
            'map': 'dustwallow',
            'loop': True,
            'waypoints': ev['points'],
            'corridor_out_8817': CORRIDOR_OUT_NAME,
            'corridor_back_8817': CORRIDOR_BACK_NAME,
            'relay_8817': RELAY_STAGE_ID,
        },
    }
    stage_path = ROOT / f'data/stages/{STAGE_ID}.json'
    stage_path.write_text(json.dumps(spec, separators=(',', ':')) + '\n', encoding='utf-8')

    # Write Camp Taurajo -> Brackenwall relay JSON
    relay_spec = {
        'stage_id': RELAY_STAGE_ID,
        'profile': 'AzerothCore 3.3.5a / Horde Orc Warrior',
        'area': 'Barrens Camp Taurajo -> Dustwallow Marsh Brackenwall Village Safe 5yd Mounted Relay',
        'map': 1,
        'login_anchor': relay_5[0],
        'goal': relay_5[-1],
        'refuge': relay_5[-1],
        'corridor_mount_enabled': True,
        'mount_spell_id': 580,
        'base': {
            'route_id': RELAY_STAGE_ID,
            'login_anchor': relay_5[0],
            'goal': relay_5[-1],
            'out': relay_5,
            'back': list(reversed(relay_5)),
        },
        'audit': {
            'player_level': 36,
            'length_yd': relay_audit['length_yd'],
            'points_5yd': len(relay_5),
            'max_5yd_slope': relay_slope,
            'max_water_yd': relay_water,
            'worst_water': relay_worst_water,
            'hostile_blockers': relay_audit['hostile_blockers'],
            'strict_hostile_violations': relay_audit['strict_hostile_violations'][:10],
            'min_hostile_margin_yd': relay_audit['min_hostile_margin_yd'],
        },
    }
    relay_path = ROOT / f'data/stages/{RELAY_STAGE_ID}.json'
    relay_path.write_text(json.dumps(relay_spec, separators=(',', ':')) + '\n', encoding='utf-8')

    out = {
        'stage_id': STAGE_ID,
        'anchor': anchor,
        'metrics': ev,
        'steep': {
            'out': steep_steps(out_5)[:5],
            'patrol': steep_steps(p_flat)[:5],
            'relay': steep_steps(relay_5)[:5],
        },
        'relay': relay_spec['audit'],
    }
    if args.publish:
        patrol_draft = make_patrol_draft_v1('dustwallow', legs_5)
        out_draft = make_open_draft_v1('dustwallow', out_5)
        back_draft = make_open_draft_v1('dustwallow', back_5)
        relay_draft = make_open_draft_v1('barrens', relay_5)
        out['route_library_8817'] = {
            'patrol': post_and_verify_8817('dustwallow', STAGE_ID, patrol_draft, overwrite=False),
            'corridor_out': post_and_verify_8817('dustwallow', CORRIDOR_OUT_NAME, out_draft, overwrite=False),
            'corridor_back': post_and_verify_8817('dustwallow', CORRIDOR_BACK_NAME, back_draft, overwrite=False),
            'relay': post_and_verify_8817('barrens', RELAY_STAGE_ID, relay_draft, overwrite=False),
        }

    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
