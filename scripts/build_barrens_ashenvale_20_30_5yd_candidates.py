"""Offline generator & verifier for ~5yd sparse, spawn-hugging Lv20-30 Barrens & Ashenvale candidate routes.

Strictly offline: never opens a game session, never modifies game DB, never overwrites
existing data/stages/*.json files (only writes *_5yd.json offline candidates).
Run inside WSL WoWLab where ResidentNav(1) is available.
"""
import argparse
import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

from agent_wow_field_guard import segment_distance
from agent_wow_liquid import OutdoorLiquidMap
from agent_wow_rectangle_return import return_chunks
from agent_wow_route_guard import validate_route_polyline
from agent_wow_surface_plan import load_faction_table
from build_barrens_12_20_5yd_candidates import (
    evaluate_loop,
    flatten_legs,
    make_patrol_draft_v1,
    resample_path_5yd,
)
from build_relay_auto import ResidentNav, audit_corridor, max_5yd_slope
from leveling_ops import gray_level, query_map_spawns


EXISTING_UPGRADES = [
    {
        'base_stage': 'data/stages/21_22_barrens_south.json',
        'out_stage': 'data/stages/21_22_barrens_south_5yd.json',
        'stage_id': '21_22_barrens_south_5yd',
        'entries': [3239, 3466],
        'level_band': [18, 24],
        'exclude_entries': [3235, 3236, 3237],
        'source': 'barrens',
        'raw_patrol': [
            [-2500.0, -1890.0, 92.00779],
            [-2484.6, -1816.2, 93.9],
            [-2486.0, -1782.4, 93.3],
            [-2474.8, -1738.5, 92.1],
            [-2460.0, -1693.0, 92.8],
            [-2518.5, -1712.6, 93.7],
            [-2505.0, -1770.0, 92.5],
            [-2550.0, -1768.0, 92.5],
            [-2587.9, -1788.5, 92.5],
            [-2594.0, -1817.4, 94.3],
            [-2523.0, -1850.1, 92.7],
            [-2548.8, -1882.2, 92.9],
            [-2595.0, -2042.0, 92.0],
            [-2538.9, -2042.1, 94.2],
            [-2531.8, -1887.5, 93.2],
        ],
    },
    {
        'base_stage': 'data/stages/24_26_barrens_south_beasts.json',
        'out_stage': 'data/stages/24_26_barrens_south_beasts_5yd.json',
        'stage_id': '24_26_barrens_south_beasts_5yd',
        'entries': [3238, 3249, 4128],
        'level_band': [22, 27],
        'exclude_entries': [3235, 3236, 3237, 3250, 3252, 3456, 5781],
        'source': 'barrens',
        'raw_patrol': [
            [-3585.0, -2275.0, 92.1394],
            [-3589.2, -2337.6, 93.0],
            [-3565.0, -2320.0, 93.0],
            [-3554.0, -2309.5, 97.0],
            [-3539.7, -2350.5, 94.8],
            [-3518.7, -2282.2, 96.8],
            [-3483.9, -2286.1, 91.9],
            [-3470.0, -2335.0, 92.0],
            [-3449.8, -2337.5, 92.0],
            [-3472.0, -2330.0, 92.0],
            [-3472.0, -2280.0, 92.0],
            [-3435.0, -2258.0, 93.0],
            [-3435.6, -2219.0, 93.3],
            [-3437.0, -2158.0, 91.8],
            [-3475.0, -2186.0, 94.0],
            [-3490.4, -2250.8, 93.0],
            [-3515.9, -2224.1, 94.5],
            [-3549.0, -2247.4, 92.8],
        ],
    },
    {
        'base_stage': 'data/stages/27_30_ashenvale_splintertree.json',
        'out_stage': 'data/stages/27_30_ashenvale_splintertree_5yd.json',
        'stage_id': '27_30_ashenvale_splintertree_5yd',
        'entries': [3782, 3810, 3818, 3825],
        'level_band': [25, 31],
        'exclude_entries': [3820, 12896, 12897, 26520],
        'source': 'ashenvale',
        'max_z_dev': 0.75,
        # Dry flat SW/S forest valley loop anchored at original goal, avoiding the river (wd=0.0)
        # and the steep central 169m mountain/river-bluff cliffs so poly_ok=True (<=35 deg).
        'raw_patrol': [
            [2037.76001, -2313.71997, 106.75481],
            [2071.4, -2290.6, 107.6],
            [2088.7, -2285.8, 102.4],
            [2115.0, -2308.0, 102.0],
            [2151.5, -2309.2, 105.3],
            [2170.0, -2290.0, 96.0],
            [2217.9, -2316.4, 105.2],
            [2213.8, -2255.4, 105.8],
            [2196.3, -2243.9, 102.8],
            [2161.3, -2248.6, 106.5],
            [2165.0, -2285.0, 97.0],
            [2115.0, -2308.0, 102.0],
            [2088.7, -2285.8, 102.4],
            [2071.4, -2290.6, 107.6],
            [2045.0, -2298.0, 108.0],
            [2021.1, -2253.1, 107.3],
            [1997.6, -2199.1, 98.7],
            [1979.5, -2139.1, 98.7],
            [1965.0, -2090.0, 99.0],
            [1979.5, -2139.1, 98.7],
            [1983.3, -2217.1, 102.2],
            [1987.5, -2286.1, 95.4],
            [2014.5, -2291.7, 105.2],
        ],
    },
]


def steep_segments(legs, max_deg=34.5):
    bad = []
    for li, lg in enumerate(legs):
        for p, q in zip(lg, lg[1:]):
            dxy = math.hypot(q[0] - p[0], q[1] - p[1])
            dz = abs(q[2] - p[2])
            ang = math.degrees(math.atan2(dz, max(1e-6, dxy)))
            if ang > max_deg:
                bad.append({
                    'leg': li,
                    'deg': round(ang, 1),
                    'leg_from': [round(v, 1) for v in lg[0][:2]],
                    'leg_to': [round(v, 1) for v in lg[-1][:2]],
                    'p': [round(v, 1) for v in p],
                    'q': [round(v, 1) for v in q],
                })
    return bad


def nearest_unapproved_hostile(legs, spawns, factions, bounds, entries, start_level):
    x0, x1, y0, y1 = bounds
    near_h = []
    for s in spawns:
        if not (x0 - 80 <= s['x'] <= x1 + 80 and y0 - 80 <= s['y'] <= y1 + 80):
            continue
        if s['entry'] in set(entries) and s['rank'] == 0:
            continue
        frec = factions.get(s['faction'])
        ish = bool(frec and s.get('type') != 8 and (frec[5] & 5 or 2 in frec[6:10]))
        if ish or s['rank'] > 0 or s['max'] >= start_level + 4:
            gap = min(segment_distance([s['x'], s['y'], s['z']], a, b) for lg in legs for a, b in zip(lg, lg[1:]))
            near_h.append((round(gap, 1), s['entry'], s['name'], f"{s['min']}-{s['max']}", f"r{s['rank']}"))
    near_h.sort()
    return near_h[0] if near_h else None


def build_bonus_taurajo_west(nav, spawns, factions, liquid_map, write_files=True):
    """Bonus Lv20-23 Camp Taurajo West plain (17 pure-melee Lv20-21 spawns, 0 +4, same Taurajo anchor)."""
    anchor = [-2445.0, -2060.0, 97.7301]
    bounds = [-2805, -2550, -2300, -2070]
    x0, x1, y0, y1 = bounds
    entries = [3239, 3466]
    # Stay east of Cloudscraper (-2542.1,-2108.5) & Thunderhead (-2568.5,-2083.6) along road Y~-2035, enter at neutral Zhevra pocket [-2618,-2075]
    via = [
        [-2495.0, -2030.0, 92.4],
        [-2565.0, -2012.0, 93.0],
        [-2618.0, -2075.0, 92.0],
    ]
    dense_out = nav.chain(anchor, via)
    entry = dense_out[-1]
    dense_back = nav.chain(entry, list(reversed(via[:-1])) + [anchor])
    out_audit = audit_corridor(dense_out, spawns, factions, player_level=20)
    back_audit = audit_corridor(dense_back, spawns, factions, player_level=20)

    out_5 = resample_path_5yd(dense_out)
    back_5 = resample_path_5yd(dense_back)
    return_chunks([dict(zip('xyz', p)) for p in out_5], anchor, entry)
    return_chunks([dict(zip('xyz', p)) for p in back_5], entry, anchor)

    raw_patrol = [
        entry,
        [-2621.5, -2118.5, 94.0],
        [-2681.0, -2101.7, 95.5],
        [-2683.6, -2085.0, 96.4],
        [-2753.0, -2128.8, 94.6],
        [-2789.2, -2152.5, 94.3],
        [-2782.0, -2205.5, 95.8],
        [-2762.9, -2236.2, 93.0],
        [-2715.7, -2262.3, 92.1],
        [-2719.4, -2221.4, 91.8],
        [-2715.1, -2154.1, 93.8],
        [-2646.9, -2146.5, 96.4],
        [-2656.7, -2238.8, 95.5],
        [-2632.9, -2273.0, 92.2],
        [-2604.7, -2285.7, 92.1],
        [-2560.0, -2240.0, 92.5],
        [-2578.3, -2144.5, 92.8],
        [-2568.5, -2083.6, 91.8],
        [-2579.2, -2087.5, 92.8],
    ]
    snapped = [entry]
    prev = entry
    for pt in raw_patrol[1:]:
        seg = nav.safe_hop(prev, pt)
        snapped.append(seg[-1])
        prev = seg[-1]

    legs_5 = []
    max_slope = 0.0
    for a, b in zip(snapped, snapped[1:] + snapped[:1]):
        dense = nav.safe_hop(a, b)
        max_slope = max(max_slope, max_5yd_slope(dense))
        sleg = resample_path_5yd(dense)
        assert all(x0 <= p[0] <= x1 and y0 <= p[1] <= y1 for p in sleg), f'taurajo_west OOB {a}->{b}'
        return_chunks([dict(zip('xyz', p)) for p in sleg], a, b)
        legs_5.append(sleg)

    targets = [
        dict(s, position=[s['x'], s['y'], s['z']])
        for s in spawns
        if x0 <= s['x'] <= x1 and y0 <= s['y'] <= y1 and s['entry'] in entries and s['rank'] == 0
    ]
    ev = evaluate_loop(legs_5, spawns, bounds, 20, entries, liquid_map)
    ev['corridor_out_yd'] = out_audit['length_yd']
    ev['corridor_out_blockers'] = out_audit['hostile_blockers']
    ev['corridor_out_margin_yd'] = out_audit['min_hostile_margin_yd']
    ev['corridor_back_blockers'] = back_audit['hostile_blockers']
    ev['dense_max_5yd_slope'] = round(max_slope, 3)
    ev['nearest_unapproved_hostile'] = nearest_unapproved_hostile(legs_5, spawns, factions, bounds, entries, 20)
    ev['steep'] = steep_segments(legs_5)
    ev['corridor_violations'] = out_audit.get('strict_hostile_violations', [])[:6]

    if write_files:
        base_tpl = json.loads((ROOT / 'data/stages/21_22_barrens_south.json').read_text(encoding='utf-8'))
        stage_id = '20_23_barrens_taurajo_west_5yd'
        spawn_seed = {
            'bounds': [float(v) for v in bounds],
            'mode': 'patrol',
            'min_patrol_spots': 5,
            'cluster_radius': 18.0,
            'spot_radius': 20.0,
            'attack_radius': 30.0,
            'arrival_radius': 15.0,
            'respawn_estimate_seconds': 275.0,
            'tour': list(range(1, len(targets) + 1)),
            'spots': [
                {'id': idx, 'pos': t['position'], 'nav_pos': t['position'], 'entries': [t['entry']], 'levels': [t['min'], t['max']]}
                for idx, t in enumerate(targets, 1)
            ],
        }
        (ROOT / f'data/stages/{stage_id}_spawns.json').write_text(json.dumps(spawn_seed, indent=2) + '\n', encoding='utf-8')
        spec = dict(base_tpl)
        spec.pop('bounds_expansion', None)
        spec.pop('out_via', None)
        spec.pop('back_via', None)
        spec.update({
            'stage_id': stage_id,
            'area': 'The Barrens - Camp Taurajo West plain (offline Lv20-23 5yd high-density candidate, 17 pure melee Thunderhead/Zhevra)',
            'bounds': bounds,
            'start_level': 20,
            'stop_level': 23,
            'login_anchor': anchor,
            'goal': entry,
            'refuge': anchor,
            'patrol': snapped,
            'legs': legs_5,
            'base': {'route_id': stage_id, 'login_anchor': anchor, 'goal': entry, 'out': out_5, 'back': back_5},
            'entries': entries,
            'use_entry_allowlist': False,
            'prefer_near_level': True,
            'exclude_entries': [3235, 3236, 3237],
            'level_band': [18, 24],
            'area_inventory': {'spawns': targets},
            'spawn_memory_file': f'data/stages/{stage_id}_spawns.json',
            'patrol_draft_v1_meta': {'source': 'barrens', 'map': 'barrens', 'loop': True, 'waypoints': ev['points']},
        })
        (ROOT / f'data/stages/{stage_id}.json').write_text(json.dumps(spec, separators=(',', ':')) + '\n', encoding='utf-8')
    return ev


def build_bonus_south_eastplain(nav, spawns, factions, liquid_map, write_files=True):
    """Bonus Lv24-27 Southern Barrens East Plain (34 pure-melee Lv22-24 spawns, ~2x core density, same anchor)."""
    anchor = [-3640.0, -2260.0, 92.22746]
    bounds = [-3755, -3355, -2035, -1790]
    x0, x1, y0, y1 = bounds
    entries = [3238, 3249, 4128]
    # Walk NE from anchor threading cleanly (>=41yd) between 13518 (-3615,-2151), 19728 (-3535,-2126), and 13508 (-3568,-1990)
    via = [
        [-3595.0, -2265.0, 92.1],
        [-3585.0, -2200.0, 92.0],
        [-3574.0, -2155.0, 92.0],
        [-3578.0, -2120.0, 92.0],
        [-3580.0, -2030.0, 92.0],
    ]
    dense_out = nav.chain(anchor, via)
    entry = dense_out[-1]
    dense_back = nav.chain(entry, list(reversed(via[:-1])) + [anchor])
    out_audit = audit_corridor(dense_out, spawns, factions, player_level=24)
    back_audit = audit_corridor(dense_back, spawns, factions, player_level=24)

    out_5 = resample_path_5yd(dense_out)
    back_5 = resample_path_5yd(dense_back)
    return_chunks([dict(zip('xyz', p)) for p in out_5], anchor, entry)
    return_chunks([dict(zip('xyz', p)) for p in back_5], entry, anchor)

    raw_patrol = [
        entry,
        [-3605.5, -1981.6, 91.8],
        [-3619.6, -1945.4, 94.3],
        [-3655.8, -1952.2, 92.2],
        [-3722.8, -1965.4, 95.2],
        [-3741.4, -1896.3, 92.7],
        [-3750.0, -1848.0, 94.5],
        [-3710.8, -1816.7, 91.8],
        [-3694.7, -1812.5, 92.0],
        [-3694.4, -1884.0, 92.5],
        [-3668.2, -1911.4, 92.2],
        [-3585.2, -1910.8, 94.6],
        [-3585.5, -1819.3, 92.2],
        [-3555.1, -1852.9, 91.8],
        [-3511.5, -1841.9, 91.8],
        [-3506.6, -1797.8, 94.4],
        [-3475.0, -1835.0, 92.0],
        [-3458.2, -1818.0, 93.5],
        [-3449.6, -1834.0, 92.0],
        [-3420.1, -1862.6, 92.1],
        [-3378.8, -1815.9, 92.0],
        [-3384.7, -1919.8, 92.3],
        [-3400.2, -1885.1, 92.0],
        [-3454.8, -1896.8, 95.9],
        [-3432.5, -1987.8, 93.0],
        [-3447.5, -1984.1, 92.7],
        [-3450.2, -1930.5, 94.3],
        [-3498.2, -1906.3, 95.6],
        [-3520.7, -1979.5, 94.6],
        [-3568.3, -1989.8, 91.8],
        [-3573.4, -1952.8, 91.8],
    ]
    snapped = [entry]
    prev = entry
    for pt in raw_patrol[1:]:
        seg = nav.safe_hop(prev, pt)
        snapped.append(seg[-1])
        prev = seg[-1]

    legs_5 = []
    max_slope = 0.0
    for a, b in zip(snapped, snapped[1:] + snapped[:1]):
        dense = nav.safe_hop(a, b)
        max_slope = max(max_slope, max_5yd_slope(dense))
        sleg = resample_path_5yd(dense)
        assert all(x0 <= p[0] <= x1 and y0 <= p[1] <= y1 for p in sleg), f'sb_east OOB {a}->{b}'
        return_chunks([dict(zip('xyz', p)) for p in sleg], a, b)
        legs_5.append(sleg)

    targets = [
        dict(s, position=[s['x'], s['y'], s['z']])
        for s in spawns
        if x0 <= s['x'] <= x1 and y0 <= s['y'] <= y1 and s['entry'] in entries and s['rank'] == 0
    ]
    ev = evaluate_loop(legs_5, spawns, bounds, 24, entries, liquid_map)
    ev['corridor_out_yd'] = out_audit['length_yd']
    ev['corridor_out_blockers'] = out_audit['hostile_blockers']
    ev['corridor_out_margin_yd'] = out_audit['min_hostile_margin_yd']
    ev['corridor_back_blockers'] = back_audit['hostile_blockers']
    ev['dense_max_5yd_slope'] = round(max_slope, 3)
    ev['nearest_unapproved_hostile'] = nearest_unapproved_hostile(legs_5, spawns, factions, bounds, entries, 24)
    ev['steep'] = steep_segments(legs_5)
    ev['corridor_violations'] = out_audit.get('strict_hostile_violations', [])[:6]

    if write_files:
        base_tpl = json.loads((ROOT / 'data/stages/24_26_barrens_south_beasts.json').read_text(encoding='utf-8'))
        stage_id = '24_27_barrens_south_eastplain_5yd'
        spawn_seed = {
            'bounds': [float(v) for v in bounds],
            'mode': 'patrol',
            'min_patrol_spots': 5,
            'cluster_radius': 18.0,
            'spot_radius': 20.0,
            'attack_radius': 30.0,
            'arrival_radius': 15.0,
            'respawn_estimate_seconds': 275.0,
            'tour': list(range(1, len(targets) + 1)),
            'spots': [
                {'id': idx, 'pos': t['position'], 'nav_pos': t['position'], 'entries': [t['entry']], 'levels': [t['min'], t['max']]}
                for idx, t in enumerate(targets, 1)
            ],
        }
        (ROOT / f'data/stages/{stage_id}_spawns.json').write_text(json.dumps(spawn_seed, indent=2) + '\n', encoding='utf-8')
        spec = dict(base_tpl)
        spec.pop('bounds_expansion', None)
        spec.pop('out_via', None)
        spec.pop('back_via', None)
        spec.update({
            'stage_id': stage_id,
            'area': 'The Barrens - Southern Barrens Far-East Plain (offline Lv24-27 5yd high-density candidate, 34 pure melee Stormhide/Stalker/Thunderhawk)',
            'bounds': bounds,
            'start_level': 24,
            'stop_level': 27,
            'login_anchor': anchor,
            'goal': entry,
            'refuge': anchor,
            'patrol': snapped,
            'legs': legs_5,
            'base': {'route_id': stage_id, 'login_anchor': anchor, 'goal': entry, 'out': out_5, 'back': back_5},
            'entries': entries,
            'use_entry_allowlist': False,
            'prefer_near_level': True,
            'exclude_entries': [3235, 3236, 3237, 3250, 3252, 3456, 5781],
            'level_band': [22, 28],
            'area_inventory': {'spawns': targets},
            'spawn_memory_file': f'data/stages/{stage_id}_spawns.json',
            'patrol_draft_v1_meta': {'source': 'barrens', 'map': 'barrens', 'loop': True, 'waypoints': ev['points']},
        })
        (ROOT / f'data/stages/{stage_id}.json').write_text(json.dumps(spec, separators=(',', ':')) + '\n', encoding='utf-8')
    return ev


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()

    spawns = query_map_spawns(1)
    factions = load_faction_table()
    maps_dir = Path('/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/maps')
    if not maps_dir.is_dir():
        maps_dir = Path('C:/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/maps')
    liquid_map = OutdoorLiquidMap(maps_dir, 1) if maps_dir.is_dir() else None

    results = []
    with ResidentNav(1) as nav:
        for cfg in EXISTING_UPGRADES:
            orig = json.loads((ROOT / cfg['base_stage']).read_text(encoding='utf-8'))
            sid = cfg['stage_id']
            bounds = orig['bounds']
            x0, x1, y0, y1 = bounds
            slv = int(orig['start_level'])
            orig_entries = orig.get('entries') or []
            new_entries = cfg['entries']

            before = evaluate_loop(orig['legs'], spawns, bounds, slv, orig_entries, liquid_map)

            goal = orig['goal']
            snapped = [list(goal)]
            prev = list(goal)
            for pt in cfg['raw_patrol'][1:]:
                seg = nav.safe_hop(prev, pt)
                snapped.append(seg[-1])
                prev = seg[-1]

            legs_5 = []
            max_slope = 0.0
            for a, b in zip(snapped, snapped[1:] + snapped[:1]):
                dense = nav.safe_hop(a, b)
                max_slope = max(max_slope, max_5yd_slope(dense))
                sleg = resample_path_5yd(dense, max_z_dev=cfg.get('max_z_dev', 0.45))
                if not all(x0 <= p[0] <= x1 and y0 <= p[1] <= y1 for p in sleg):
                    raise ValueError(f'{sid}: resampled leg leaves bounds {a} -> {b}')
                return_chunks([dict(zip('xyz', p)) for p in sleg], a, b)
                legs_5.append(sleg)

            base = dict(orig['base'])
            anchor = base.get('login_anchor') or orig['login_anchor']
            out_5 = resample_path_5yd(base['out'])
            back_5 = resample_path_5yd(base['back'])
            return_chunks([dict(zip('xyz', p)) for p in out_5], anchor, goal)
            return_chunks([dict(zip('xyz', p)) for p in back_5], goal, anchor)
            base['out'] = out_5
            base['back'] = back_5
            base['route_id'] = sid

            after = evaluate_loop(legs_5, spawns, bounds, slv, new_entries, liquid_map)
            after['dense_max_5yd_slope'] = round(max_slope, 3)
            after['nearest_unapproved_hostile'] = nearest_unapproved_hostile(legs_5, spawns, factions, bounds, new_entries, slv)
            after['steep'] = steep_segments(legs_5)

            if not args.dry_run:
                gray = gray_level(slv)
                targets = [
                    dict(s, position=[s['x'], s['y'], s['z']])
                    for s in spawns
                    if x0 <= s['x'] <= x1 and y0 <= s['y'] <= y1
                    and s['entry'] in set(new_entries) and s['rank'] == 0
                    and s['min'] >= gray + 1 and s['max'] <= slv + 3
                ]
                spec = dict(orig)
                spec.update({
                    'stage_id': sid,
                    'patrol': snapped,
                    'legs': legs_5,
                    'base': base,
                    'entries': new_entries,
                    'use_entry_allowlist': False,
                    'prefer_near_level': True,
                    'exclude_entries': list(cfg.get('exclude_entries') or []),
                    'level_band': cfg['level_band'],
                    'area_inventory': {'spawns': targets},
                    'patrol_draft_v1_meta': {'source': cfg['source'], 'map': cfg['source'], 'loop': True, 'waypoints': after['points']},
                })
                spec.setdefault('default_flags', {})['skip_gray_mobs'] = True
                if orig.get('spawn_memory_file'):
                    sp_path = ROOT / f'data/stages/{sid}_spawns.json'
                    spawn_seed = {
                        'bounds': [float(v) for v in bounds],
                        'mode': 'patrol',
                        'min_patrol_spots': 5,
                        'cluster_radius': 18.0,
                        'spot_radius': 20.0,
                        'attack_radius': 30.0,
                        'arrival_radius': 15.0,
                        'respawn_estimate_seconds': 275.0,
                        'tour': list(range(1, len(targets) + 1)),
                        'spots': [
                            {'id': idx, 'pos': t['position'], 'nav_pos': t['position'], 'entries': [t['entry']], 'levels': [t['min'], t['max']]}
                            for idx, t in enumerate(targets, 1)
                        ],
                    }
                    sp_path.write_text(json.dumps(spawn_seed, indent=2) + '\n', encoding='utf-8')
                    spec['spawn_memory_file'] = f'data/stages/{sid}_spawns.json'
                (ROOT / cfg['out_stage']).write_text(json.dumps(spec, separators=(',', ':')) + '\n', encoding='utf-8')

            results.append({'stage_id': sid, 'source': cfg['source'], 'before': before, 'after': after})

        tw = build_bonus_taurajo_west(nav, spawns, factions, liquid_map, write_files=not args.dry_run)
        results.append({'stage_id': '20_23_barrens_taurajo_west_5yd', 'source': 'barrens', 'before': None, 'after': tw})

        sbe = build_bonus_south_eastplain(nav, spawns, factions, liquid_map, write_files=not args.dry_run)
        results.append({'stage_id': '24_27_barrens_south_eastplain_5yd', 'source': 'barrens', 'before': None, 'after': sbe})

    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
