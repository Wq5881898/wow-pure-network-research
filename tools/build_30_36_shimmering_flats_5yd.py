"""Offline generator, verifier & :8817 publisher for Lv30-36 Thousand Needles - Shimmering Flats 5yd stage.

Strictly offline: never opens a game session, never modifies game DB, never touches scripts/*.py.
Run inside WSL WoWLab where ResidentNav(1) and OutdoorLiquidMap(1) are available.
"""
import argparse
import json
import math
import statistics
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
from build_barrens_12_20_5yd_candidates import evaluate_loop, flatten_legs, make_patrol_draft_v1, resample_path_5yd
from build_relay_auto import ResidentNav, audit_corridor, max_5yd_slope
from leveling_ops import gray_level, query_map_spawns

STAGE_ID = '30_36_thousand_needles_shimmering_flats_5yd'
ROUTE_LIB_URL = 'http://100.116.145.92:8817/route-library?thousand-needles'
ROUTE_NAME = STAGE_ID

# Primary NE Shimmering Flats box: 100% flat salt pan EAST of the western sinkhole, zero Lv34+/rare/patrol inside.
BOUNDS = [-5785, -5555, -3995, -3610]
ENTRIES = [4147, 4142, 4154, 4140, 4151]
LEVEL_BAND = [30, 33]

# Full DB-audited exclusions in Shimmering Flats (Lv34+, rares, elementals, silithids, casters, special NPCs)
EXCLUDE_ENTRIES = [
    4116,  # Gravelsnout Surveyor (caster)
    4120,  # Thundering Boulderkin (elemental)
    4124,  # Needles Cougar (Lv27-28)
    4130,  # Silithid Searcher (hive)
    4131,  # Silithid Invader (Lv34-35 patrol)
    4132,  # Silithid Ravager (Lv36 rare)
    4133,  # Silithid Hive Drone (Lv33-34 patrol)
    4139,  # Scorpid Terror (Lv33-34)
    4143,  # Sparkleshell Snapper (Lv34-35)
    4150,  # Saltstone Gazer (Lv34-35 patrol)
    4158,  # Salt Flats Vulture (Lv32-34)
    4249,  # Pesterhide Snarler (Lv28-29)
    5935,  # Ironeye the Invincible (Lv37 rare)
    5937,  # Vile Sting (Lv35 rare)
    6626,  # "Plucky" Johnson (Lv1 quest chicken)
    9377,  # Swirling Vortex (Lv33-34 elemental)
]

# Mirage Raceway neutral safe anchor & repair/sell vendor 3053 Synge (fac=35)
RAW_ANCHOR = [-6218.0, -3968.0, -58.667]
VENDOR_ENTRY = 3053
VENDOR_NAME = 'Synge'
VENDOR_POS = [-6225.51, -3970.78, -58.667]
RAW_VENDOR_STAND = [-6223.2, -3970.0, -58.667]

# Outbound corridor avoiding all hostile/Lv34+/9377 mobs with >=45yd clearance
# Checked against corridor mobs:
#   4151 [-6034.5,-3953.8], 4140 [-5993.4,-4071.2], 4140 [-5981.6,-3949.5],
#   4140 [-5913.5,-4079.0], 4143 [-5910.3,-3949.2], 9377 [-5806.1,-4050.3],
#   4147 [-5849.2,-3979.2]
# Outbound highway: exit Mirage Raceway west-north around structures & Alliance NPC Quentin [-6158.6,-3880.6],
# then straight east along dead-flat empty Y=-3655..-3685 highway into NW flat entry of BOUNDS.
RAW_OUT_VIA = [
    [-6255.0, -3955.0, -58.65],
    [-6290.0, -3895.0, -58.65],
    [-6285.0, -3800.0, -58.65],
    [-6235.0, -3745.0, -58.65],
    [-6140.0, -3725.0, -58.65],
    [-6025.0, -3725.0, -58.65],
    [-5945.0, -3685.0, -58.65],
    [-5875.0, -3665.0, -58.65],
    [-5820.0, -3645.0, -58.65],
]
RAW_GOAL = [-5775.0, -3635.0, -58.65]

# Smooth spawn-hugging clockwise patrol loop on 100% dead-flat salt pan (avoiding SW crater & keeping >=50yd from all hazards):
RAW_PATROL = [
    RAW_GOAL,
    [-5715.0, -3622.0, -58.65],  # covers 4140 [-5717,-3615]
    [-5698.0, -3675.0, -58.65],  # covers 4147 [-5710,-3673] & 4154 [-5693,-3677]
    [-5655.0, -3624.0, -58.65],  # covers 4140 [-5652,-3617] & 4142 [-5678,-3632]
    [-5595.0, -3628.0, -58.65],  # covers 4147 [-5594,-3624] & 4142 [-5603,-3648]
    [-5585.0, -3685.0, -58.65],  # covers 4140 [-5587,-3684] & 4147 [-5550,-3704]
    [-5620.0, -3720.0, -58.65],  # covers 4142 [-5620,-3720] & 4147 [-5651,-3680]
    [-5582.0, -3785.0, -58.65],  # covers 4140 [-5582,-3783] & 4142 [-5560,-3809]
    [-5598.0, -3882.0, -58.65],  # covers 4140 [-5582,-3885] (57yd W of 4143 [-5545,-3905])
    [-5598.0, -3962.0, -58.65],  # covers 4151 [-5588,-3978] & 4151 [-5608,-3925]
    [-5632.0, -3868.0, -58.65],  # covers 4140 [-5631,-3868]
    [-5648.0, -3765.0, -58.65],  # covers 4147 [-5650,-3755], [-5621,-3780], [-5656,-3818]
    [-5682.0, -3755.0, -58.65],  # covers 4140 [-5680,-3752] & 4142 [-5686,-3786]
    [-5712.0, -3835.0, -58.65],  # covers 4147 [-5714,-3838] & 4140 [-5712,-3741]
    [-5700.0, -3890.0, -58.65],  # covers 4147 [-5697,-3887]
    [-5712.0, -3975.0, -58.65],  # covers 4154 [-5711,-3985]
    [-5695.0, -3885.0, -58.65],  # flat return staying east of crater
    [-5708.0, -3760.0, -58.65],  # flat return north around crater
    [-5768.0, -3748.0, -58.65],  # covers 4147 [-5770,-3749] on flat rim north of crater
    [-5755.0, -3685.0, -58.65],  # covers 4140 [-5757,-3686] & 4142 [-5752,-3719]
]

# Known neutral 4142 Sparkleshell Tortoise spawns inside BOUNDS (from acore_world DB audit)
NEUTRAL_4142_IN_BOX = [
    {'spawn': 21350, 'entry': 4142, 'faction': 7, 'type': 1, 'rank': 0, 'min': 30, 'max': 31, 'x': -5817.8, 'y': -3750.0, 'z': -58.67, 'respawn': 300, 'wander': 5.0, 'name': 'Sparkleshell Tortoise'},
    {'spawn': 21351, 'entry': 4142, 'faction': 7, 'type': 1, 'rank': 0, 'min': 30, 'max': 31, 'x': -5817.1, 'y': -3711.4, 'z': -58.62, 'respawn': 300, 'wander': 5.0, 'name': 'Sparkleshell Tortoise'},
    {'spawn': 21352, 'entry': 4142, 'faction': 7, 'type': 1, 'rank': 0, 'min': 30, 'max': 31, 'x': -5752.2, 'y': -3719.0, 'z': -58.73, 'respawn': 300, 'wander': 5.0, 'name': 'Sparkleshell Tortoise'},
    {'spawn': 21353, 'entry': 4142, 'faction': 7, 'type': 1, 'rank': 0, 'min': 30, 'max': 31, 'x': -5685.8, 'y': -3786.3, 'z': -58.71, 'respawn': 300, 'wander': 5.0, 'name': 'Sparkleshell Tortoise'},
    {'spawn': 21354, 'entry': 4142, 'faction': 7, 'type': 1, 'rank': 0, 'min': 30, 'max': 31, 'x': -5678.3, 'y': -3632.2, 'z': -58.73, 'respawn': 300, 'wander': 5.0, 'name': 'Sparkleshell Tortoise'},
    {'spawn': 21355, 'entry': 4142, 'faction': 7, 'type': 1, 'rank': 0, 'min': 30, 'max': 31, 'x': -5619.9, 'y': -3719.8, 'z': -58.62, 'respawn': 300, 'wander': 5.0, 'name': 'Sparkleshell Tortoise'},
    {'spawn': 21356, 'entry': 4142, 'faction': 7, 'type': 1, 'rank': 0, 'min': 30, 'max': 31, 'x': -5603.2, 'y': -3647.5, 'z': -58.62, 'respawn': 300, 'wander': 5.0, 'name': 'Sparkleshell Tortoise'},
    {'spawn': 21357, 'entry': 4142, 'faction': 7, 'type': 1, 'rank': 0, 'min': 30, 'max': 31, 'x': -5560.4, 'y': -3809.1, 'z': -58.62, 'respawn': 300, 'wander': 5.0, 'name': 'Sparkleshell Tortoise'},
]

# Known nearby hazards (9377 Swirling Vortexes + nearby 4143/4139/4158/5937/patrols) for explicit >=45yd audit
EXPLICIT_HAZARDS = [
    ('9377 Swirling Vortex S', [-5806.1, -4050.3, -58.62]),
    ('9377 Swirling Vortex E', [-5516.4, -3748.1, -58.62]),
    ('9377 Swirling Vortex N', [-5647.4, -3565.7, -58.61]),
    ('9377 Swirling Vortex NW', [-5904.6, -3598.7, -58.64]),
    ('9377 Swirling Vortex W', [-6059.8, -3835.9, -58.66]),
    ('5937 Vile Sting rare', [-6105.8, -3537.6, -58.65]),
    ('4139 Scorpid Terror SW1', [-6115.9, -4088.8, -58.62]),
    ('4139 Scorpid Terror SW2', [-6084.7, -4118.4, -58.62]),
    ('4158 Salt Flats Vulture SW', [-6040.3, -4084.7, -58.62]),
    ('4143 Snapper E', [-5545.4, -3905.4, -58.62]),
    ('4143 Snapper W', [-5910.3, -3949.2, -58.55]),
    ('4133 Silithid patrol', [-6488.8, -3510.1, -70.01]),
    ('4150 Gazer patrol', [-6552.1, -3908.0, -58.64]),
]


def snap_ground(pt, liquid_map):
    if liquid_map is None:
        return list(pt)
    ts = liquid_map.terrain_sample(pt[0], pt[1])
    if ts and ts.get('ground_z') is not None:
        return [float(pt[0]), float(pt[1]), round(float(ts['ground_z']), 4)]
    return list(pt)


def snap_chain(nav, pts, liquid_map=None):
    """Snap a list of rough points onto exact Detour surface via safe_hop."""
    gpts = [snap_ground(p, liquid_map) for p in pts]
    dense_all = []
    snapped = []
    seg0 = nav.safe_hop(gpts[0], gpts[1])
    snapped.append([round(v, 5) for v in seg0[0]])
    snapped.append([round(v, 5) for v in seg0[-1]])
    dense_all.extend(seg0)
    prev = seg0[-1]
    for i, pt in enumerate(gpts[2:], 2):
        try:
            seg = nav.safe_hop(prev, pt)
        except Exception as exc:
            raise RuntimeError(f'snap_chain failed at idx={i} {prev} -> {pt}: {exc}') from exc
        snapped.append([round(v, 5) for v in seg[-1]])
        dense_all.extend(seg[1:])
        prev = seg[-1]
    return snapped, dense_all


def post_and_verify_8817(draft):
    payload = json.dumps({'action': 'save', 'name': ROUTE_NAME, 'data': draft, 'overwrite': True}).encode('utf-8')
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

    found = next((x for x in items if x.get('name') == ROUTE_NAME), None)
    match = (found is not None and found.get('data') == draft)
    return {
        'save_res': save_res,
        'stored_count': len(items),
        'found': found is not None,
        'match': match,
        'waypoints': len(draft['waypoints']),
        'edges': len(draft['edges']),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--publish', action='store_true', help='Submit to :8817 route library and verify match=True')
    args = parser.parse_args()

    spawns = query_map_spawns(1)
    factions = load_faction_table()
    maps_dir = Path('/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/maps')
    liquid_map = OutdoorLiquidMap(maps_dir, 1) if maps_dir.is_dir() else None

    x0, x1, y0, y1 = BOUNDS

    with ResidentNav(1) as nav:
        # 1. Snap anchor & build vendor path (align anchor Z to exact ADT ground_z for bridge-151077 ground-snap parity)
        to_v_dense = nav.safe_hop(RAW_ANCHOR, RAW_VENDOR_STAND)
        anchor = [round(v, 5) for v in to_v_dense[0]]
        if liquid_map is not None:
            ts_a = liquid_map.terrain_sample(anchor[0], anchor[1])
            if ts_a and ts_a.get('ground_z') is not None:
                anchor[2] = round(float(ts_a['ground_z']), 5)
        vendor_stand = [round(v, 5) for v in to_v_dense[-1]]
        from_v_dense = nav.safe_hop(vendor_stand, anchor)
        to_vendor = [[round(v, 5) for v in p] for p in to_v_dense]
        from_vendor = [[round(v, 5) for v in p] for p in from_v_dense]
        to_vendor[0] = anchor
        from_vendor[-1] = anchor

        # 2. Outbound & return corridor (Detour -> 5yd)
        out_snapped, out_dense = snap_chain(nav, [anchor, *RAW_OUT_VIA, RAW_GOAL], liquid_map)
        goal = out_snapped[-1]
        out_via = out_snapped[1:-1]
        back_via = list(reversed(out_via))
        _, back_dense = snap_chain(nav, [goal, *back_via, anchor], liquid_map)

        out_5 = resample_path_5yd(out_dense)
        back_5 = resample_path_5yd(back_dense)
        out_5[0] = anchor
        out_5[-1] = goal
        back_5[0] = goal
        back_5[-1] = anchor
        return_chunks([dict(zip('xyz', p)) for p in out_5], anchor, goal)
        return_chunks([dict(zip('xyz', p)) for p in back_5], goal, anchor)

        out_audit = audit_corridor(out_dense, spawns, factions, player_level=30)
        back_audit = audit_corridor(back_dense, spawns, factions, player_level=30)

        # 3. Patrol loop (Detour -> 5yd)
        snapped_patrol = [goal]
        prev = goal
        for pt in RAW_PATROL[1:]:
            seg = nav.safe_hop(prev, snap_ground(pt, liquid_map))
            snapped_patrol.append([round(v, 5) for v in seg[-1]])
            prev = seg[-1]

        legs_5 = []
        dense_max_slope = 0.0
        for a, b in zip(snapped_patrol, snapped_patrol[1:] + snapped_patrol[:1]):
            dense = nav.safe_hop(a, b)
            dense_max_slope = max(dense_max_slope, max_5yd_slope(dense))
            sleg = resample_path_5yd(dense)
            sleg[0] = a
            sleg[-1] = b
            for p in sleg:
                if not (x0 <= p[0] <= x1 and y0 <= p[1] <= y1):
                    raise ValueError(f'Patrol point OOB {p} on leg {a} -> {b}')
            return_chunks([dict(zip('xyz', p)) for p in sleg], a, b)
            legs_5.append(sleg)

    # Combine hostile spawns in box + neutral 4142 in box
    all_spawns_with_4142 = list(spawns) + list(NEUTRAL_4142_IN_BOX)
    ev = evaluate_loop(legs_5, all_spawns_with_4142, BOUNDS, 30, ENTRIES, liquid_map)
    ev['dense_max_5yd_slope'] = round(dense_max_slope, 4)
    ev['corridor_out_yd'] = out_audit['length_yd']
    ev['corridor_out_blockers'] = out_audit['hostile_blockers']
    ev['corridor_out_strict_v'] = len(out_audit['strict_hostile_violations'])
    ev['corridor_out_margin_yd'] = out_audit['min_hostile_margin_yd']
    ev['corridor_back_yd'] = back_audit['length_yd']
    ev['corridor_back_blockers'] = back_audit['hostile_blockers']
    ev['corridor_back_strict_v'] = len(back_audit['strict_hostile_violations'])
    ev['corridor_back_margin_yd'] = back_audit['min_hostile_margin_yd']

    # Check corridor water depth & slope
    corridor_water = 0.0
    if liquid_map is not None:
        for p in out_5 + back_5:
            ts = liquid_map.terrain_sample(p[0], p[1])
            if ts and ts.get('water_depth', 0.0) > corridor_water:
                corridor_water = float(ts['water_depth'])
    ev['corridor_out_strict_v_list'] = out_audit['strict_hostile_violations'][:5]
    ev['corridor_back_strict_v_list'] = back_audit['strict_hostile_violations'][:5]
    steep = []
    for li, lg in enumerate(legs_5):
        for si, (a, b) in enumerate(zip(lg, lg[1:])):
            dxy = math.hypot(b[0] - a[0], b[1] - a[1])
            dz = abs(b[2] - a[2])
            deg = math.degrees(math.atan2(dz, max(1e-6, dxy)))
            if deg > 25.0:
                steep.append({'leg': li, 'step': si, 'a': a, 'b': b, 'dxy': round(dxy, 2), 'dz': round(dz, 2), 'deg': round(deg, 1)})
    ev['steep_steps_gt25'] = steep[:10]
    ev['corridor_max_water_yd'] = round(corridor_water, 3)
    c_chk = validate_route_polyline(out_5, max_slope_deg=35.0, max_z_step_yd=2.5, loop=False)
    ev['corridor_poly_ok'] = c_chk['ok']
    ev['corridor_max_slope_deg'] = round(float(c_chk.get('max_slope_deg_observed') or 0.0), 1)

    # Explicit >=45yd clearance check against every hazard along BOTH patrol & corridor
    hazard_audit = []
    for label, pos in EXPLICIT_HAZARDS:
        p_dist = min(segment_distance(pos, a, b) for lg in legs_5 for a, b in zip(lg, lg[1:]))
        c_dist = min(segment_distance(pos, a, b) for a, b in zip(out_5, out_5[1:]))
        hazard_audit.append({
            'hazard': label,
            'min_patrol_yd': round(p_dist, 1),
            'min_corridor_yd': round(c_dist, 1),
            'min_any_yd': round(min(p_dist, c_dist), 1),
        })
    hazard_audit.sort(key=lambda x: x['min_any_yd'])
    ev['min_hazard_clearance_yd'] = hazard_audit[0]['min_any_yd']
    ev['nearest_hazards'] = hazard_audit[:6]

    # Also check ALL hostile spawns outside ENTRIES within 120yd of patrol or corridor
    other_hostiles = []
    for s in spawns:
        if s['entry'] in set(ENTRIES) and s['rank'] == 0 and s['max'] <= 33:
            continue
        frec = factions.get(s['faction'])
        ish = bool(frec and s.get('type') != 8 and (frec[5] & 5 or 2 in frec[6:10]))
        if not (ish or s['rank'] > 0 or s['max'] >= 34):
            continue
        pos = [s['x'], s['y'], s['z']]
        pd = min(segment_distance(pos, a, b) for lg in legs_5 for a, b in zip(lg, lg[1:]))
        cd = min(segment_distance(pos, a, b) for a, b in zip(out_5, out_5[1:]))
        md = min(pd, cd)
        if md < 120.0:
            other_hostiles.append((round(md, 1), s['entry'], s['name'], f"{s['min']}-{s['max']}", f"r{s['rank']}", round(pd, 1), round(cd, 1)))
    other_hostiles.sort()
    ev['nearest_other_hostiles'] = other_hostiles[:8]

    # Build area_inventory targets (pure melee Lv30-33 inside BOUNDS)
    targets = [
        dict(s, position=[s['x'], s['y'], s['z']])
        for s in all_spawns_with_4142
        if x0 <= s['x'] <= x1 and y0 <= s['y'] <= y1
        and s['entry'] in set(ENTRIES) and s['rank'] == 0
        and s['min'] >= gray_level(30) + 1 and s['max'] <= 33
    ]
    ev['targets_in_box'] = len(targets)

    # Write spawn seed JSON
    spawn_seed = {
        'bounds': [float(v) for v in BOUNDS],
        'mode': 'patrol',
        'min_patrol_spots': 8,
        'cluster_radius': 18.0,
        'spot_radius': 20.0,
        'attack_radius': 30.0,
        'arrival_radius': 15.0,
        'respawn_estimate_seconds': 300.0,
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

    # Write stage JSON matching latest standard (27_30_ashenvale_splintertree_5yd.json)
    spec = {
        'stage_id': STAGE_ID,
        'profile': 'AzerothCore 3.3.5a / Horde Orc Warrior',
        'area': 'Thousand Needles - Shimmering Flats NE Basin (lv 30-33 pure melee Saltstone Basilisk, Sparkleshell Tortoise, Salt Flats Scavenger, Scorpid Reaver & Saltstone Crystalhide)',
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
        'start_level': 30,
        'stop_level': 36,
        'field_seconds': 3600,
        'max_kills': 220,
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
        'entries': ENTRIES,
        'level_band': LEVEL_BAND,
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
        'patrol_draft_v1_meta': {
            'source': 'thousand-needles',
            'map': 'thousand-needles',
            'loop': True,
            'waypoints': ev['points'],
        },
        'use_entry_allowlist': False,
        'prefer_near_level': True,
        'corridor_mount_enabled': True,
        'mount_spell_id': 580,
        'exclude_entries': EXCLUDE_ENTRIES,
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

    out = {'stage_id': STAGE_ID, 'metrics': ev}
    if args.publish:
        draft = make_patrol_draft_v1('thousand-needles', legs_5)
        out['route_library_8817'] = post_and_verify_8817(draft)

    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
