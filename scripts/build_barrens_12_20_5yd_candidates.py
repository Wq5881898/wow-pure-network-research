"""Offline generator & verifier for ~5yd sparse, spawn-hugging Barrens Lv12-20 candidate routes.

Strictly offline: never opens a game session, never modifies game DB, never overwrites
existing data/stages/*.json files (only writes *_5yd.json offline candidates).
Run inside WSL WoWLab where ResidentNav(1) is available.
"""
import argparse
import json
import math
import statistics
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
from build_relay_auto import ResidentNav, audit_corridor, max_5yd_slope
from leveling_ops import gray_level, query_map_spawns


def resample_path_5yd(dense_pts, target_step=5.0, max_step=6.2, max_z_dev=0.45, max_xy_dev=1.0):
    """Subsample a Detour-verified dense surface polyline to ~5yd steps while preserving corners/Z."""
    if len(dense_pts) <= 2:
        return [list(p[:3]) for p in dense_pts]

    # Cumulative 3D arc length
    cum = [0.0]
    for a, b in zip(dense_pts, dense_pts[1:]):
        cum.append(cum[-1] + math.dist(a[:3], b[:3]))
    total = cum[-1]
    if total <= max_step:
        return [list(dense_pts[0][:3]), list(dense_pts[-1][:3])]

    # Choose uniform target step near 5.0yd so no tiny tail stub occurs
    n_segs = max(1, int(round(total / float(target_step))))
    while total / n_segs > max_step:
        n_segs += 1
    eff_step = total / n_segs

    kept_idx = [0]
    last_i = 0
    for seg_k in range(1, n_segs):
        want_s = seg_k * eff_step
        # Find nearest dense vertex to want_s
        best_i = last_i + 1
        while best_i < len(dense_pts) - 1 and cum[best_i] < want_s:
            best_i += 1
        if best_i > last_i + 1 and abs(cum[best_i - 1] - want_s) < abs(cum[best_i] - want_s):
            best_i -= 1
        if best_i > last_i and best_i < len(dense_pts) - 1:
            kept_idx.append(best_i)
            last_i = best_i
    if kept_idx[-1] != len(dense_pts) - 1:
        kept_idx.append(len(dense_pts) - 1)

    # Refine any span with large XY/Z deviation or exceeding max_step/max_dz
    changed = True
    while changed:
        changed = False
        new_idx = [kept_idx[0]]
        for i0, i1 in zip(kept_idx, kept_idx[1:]):
            a, b = dense_pts[i0], dense_pts[i1]
            span_d = math.hypot(b[0] - a[0], b[1] - a[1])
            span_dz = abs(b[2] - a[2])
            need_split = span_d > max_step or span_dz > 2.2
            worst_i = None
            worst_score = 0.0
            if i1 - i0 > 1:
                for k in range(i0 + 1, i1):
                    p = dense_pts[k]
                    t = (cum[k] - cum[i0]) / max(1e-6, cum[i1] - cum[i0])
                    ix = a[0] + (b[0] - a[0]) * t
                    iy = a[1] + (b[1] - a[1]) * t
                    iz = a[2] + (b[2] - a[2]) * t
                    xy_err = math.hypot(p[0] - ix, p[1] - iy)
                    z_err = abs(p[2] - iz)
                    if xy_err > max_xy_dev or z_err > max_z_dev:
                        need_split = True
                    score = xy_err / max_xy_dev + z_err / max_z_dev
                    if score > worst_score:
                        worst_score = score
                        worst_i = k
            if need_split and i1 - i0 > 1:
                mid = worst_i if (worst_i is not None and worst_score > 1.0) else (i0 + i1) // 2
                if mid <= i0:
                    mid = i0 + 1
                if mid >= i1:
                    mid = i1 - 1
                new_idx.append(mid)
                changed = True
            new_idx.append(i1)
        kept_idx = new_idx

    return [[round(float(dense_pts[i][0]), 5), round(float(dense_pts[i][1]), 5), round(float(dense_pts[i][2]), 5)] for i in kept_idx]


def flatten_legs(legs):
    pts = []
    for lg in legs:
        for p in lg:
            if not pts or math.dist(p[:3], pts[-1][:3]) > 1e-6:
                pts.append(p)
    return pts


def evaluate_loop(legs, spawns, bounds, start_level, entries, liquid_map=None):
    x0, x1, y0, y1 = bounds
    gray = gray_level(start_level)
    step_lens = [math.dist(a[:3], b[:3]) for lg in legs for a, b in zip(lg, lg[1:])]
    dzs = [abs(b[2] - a[2]) for lg in legs for a, b in zip(lg, lg[1:])]
    pts = flatten_legs(legs)

    in_box = [s for s in spawns if x0 <= s['x'] <= x1 and y0 <= s['y'] <= y1]
    near_box = [s for s in spawns if x0 - 45 <= s['x'] <= x1 + 45 and y0 - 45 <= s['y'] <= y1 + 45]
    appr_in = [s for s in in_box if s['rank'] == 0 and s['min'] >= gray + 1 and s['max'] <= start_level + 3]
    appr_near = [s for s in near_box if s['rank'] == 0 and s['min'] >= gray + 1 and s['max'] <= start_level + 3]
    cfg_in = [s for s in in_box if s['entry'] in set(entries) and s['rank'] == 0 and s['min'] >= gray + 1 and s['max'] <= start_level + 3]
    plus4_in = [s for s in in_box if s['rank'] > 0 or s['max'] >= start_level + 4]

    def mob_metrics(mobs):
        if not pts or not mobs:
            return {'avg_dist': None, 'max_dist': None, 'avg_dens30': 0.0, 'min_dens30': 0, 'cov30': 0, 'total': len(mobs)}
        dists = [min(math.hypot(p[0] - m['x'], p[1] - m['y']) for m in mobs) for p in pts]
        d30 = [sum(1 for m in mobs if math.hypot(p[0] - m['x'], p[1] - m['y']) <= 30.0) for p in pts]
        cov30 = sum(1 for m in mobs if min(segment_distance([m['x'], m['y'], m['z']], a, b) for lg in legs for a, b in zip(lg, lg[1:])) <= 30.0)
        return {
            'avg_dist': round(statistics.mean(dists), 2),
            'max_dist': round(max(dists), 2),
            'avg_dens30': round(statistics.mean(d30), 2),
            'min_dens30': min(d30),
            'cov30': cov30,
            'total': len(mobs),
        }

    max_water = 0.0
    if liquid_map is not None:
        for p in pts:
            ts = liquid_map.terrain_sample(p[0], p[1])
            if ts and ts.get('water_depth', 0.0) > max_water:
                max_water = float(ts['water_depth'])

    vchk = validate_route_polyline(pts, max_slope_deg=35.0, max_z_step_yd=2.5, loop=True)
    return {
        'legs': len(legs),
        'points': len(pts),
        'length_yd': round(sum(step_lens), 1),
        'avg_step': round(statistics.mean(step_lens), 2) if step_lens else 0.0,
        'min_step': round(min(step_lens), 2) if step_lens else 0.0,
        'max_step': round(max(step_lens), 2) if step_lens else 0.0,
        'max_dz': round(max(dzs), 2) if dzs else 0.0,
        'max_water_yd': round(max_water, 2),
        'poly_ok': vchk['ok'],
        'poly_max_slope_deg': round(float(vchk.get('max_slope_deg_observed') or 0.0), 1),
        'plus4_in': len(plus4_in),
        'vs_appr_in': mob_metrics(appr_in),
        'vs_appr_near': mob_metrics(appr_near),
        'vs_cfg_in': mob_metrics(cfg_in),
    }


def make_patrol_draft_v1(source, legs):
    """Build a patrol-draft/v1 compatible object (without writing to 8817)."""
    pts = flatten_legs(legs)
    if len(pts) > 1 and math.dist(pts[0][:3], pts[-1][:3]) < 0.05:
        pts = pts[:-1]
    edges = [[i, (i + 1) % len(pts)] for i in range(len(pts))]
    return {
        'schema': 'patrol-draft/v1',
        'source': source,
        'loop': True,
        'waypoints': [{'xyz': [round(p[0], 3), round(p[1], 3), round(p[2], 3)]} for p in pts],
        'edges': edges,
    }


CANDIDATES = [
    {
        'base_stage': 'data/stages/12_13_barrens_farwatch.json',
        'out_stage': 'data/stages/12_13_barrens_farwatch_5yd.json',
        'stage_id': '12_13_barrens_farwatch_5yd',
        'entries': [3126, 3100, 3225, 3123],
        'level_band': [7, 11],
        'source': 'durotar',
        'raw_patrol': [
            [344.59009, -3849.27539, 30.58061],
            [356.25, -3882.48, 33.33],
            [392.0, -3912.0, 29.0],
            [395.0, -3968.0, 31.4],
            [371.60, -3984.99, 32.88],
            [345.0, -3985.0, 35.0],
            [322.83, -4036.32, 33.76],
            [323.82, -3985.72, 35.90],
            [311.61, -3954.06, 34.68],
            [350.82, -3925.56, 32.05],
        ],
    },
    {
        'base_stage': 'data/stages/13_15_barrens_kurall_north.json',
        'out_stage': 'data/stages/13_15_barrens_kurall_north_5yd.json',
        'stage_id': '13_15_barrens_kurall_north_5yd',
        'entries': [3244, 3415, 3243, 3254],
        'level_band': [11, 13],
        'source': 'barrens',
        'raw_patrol': [
            [135.0, -2675.0, 92.73645],
            [192.0, -2666.0, 91.8],
            [242.0, -2658.0, 93.1],
            [284.0, -2628.0, 92.9],
            [300.0, -2588.0, 93.7],
            [295.0, -2535.0, 91.8],
            [248.0, -2594.0, 94.1],
            [236.0, -2546.0, 91.8],
            [218.0, -2520.0, 91.8],
            [211.0, -2565.0, 91.8],
            [205.0, -2608.0, 91.9],
            [180.0, -2562.0, 91.8],
            [153.0, -2608.0, 91.8],
            [122.0, -2585.0, 91.8],
            [92.0, -2562.0, 92.5],
            [102.0, -2632.0, 95.5],
        ],
    },
    {
        'base_stage': 'data/stages/15_18_barrens_kurall_south.json',
        'out_stage': 'data/stages/15_18_barrens_kurall_south_5yd.json',
        'stage_id': '15_18_barrens_kurall_south_5yd',
        'entries': [3242, 3255, 3248, 4127],
        'level_band': [13, 16],
        'source': 'barrens',
        'raw_patrol': [
            [325.0, -3150.0, 91.35836],
            [412.0, -3118.0, 91.8],
            [436.0, -3122.0, 92.5],
            [498.0, -3186.0, 91.9],
            [448.0, -3206.0, 91.8],
            [432.0, -3222.0, 91.8],
            [415.0, -3295.0, 92.0],
            [419.0, -3344.0, 91.8],
            [419.0, -3402.0, 92.4],
            [435.0, -3448.0, 92.7],
            [465.0, -3495.0, 92.5],
            [406.0, -3475.0, 92.8],
            [392.0, -3380.0, 92.5],
            [398.0, -3280.0, 92.5],
            [390.0, -3247.0, 93.5],
            [376.0, -3185.0, 91.9],
        ],
    },
    {
        'base_stage': 'data/stages/18_19_barrens_ne.json',
        'out_stage': 'data/stages/18_19_barrens_ne_5yd.json',
        'stage_id': '18_19_barrens_ne_5yd',
        'entries': [3248, 4127, 3242],
        'level_band': [13, 16],
        'source': 'barrens',
        'raw_patrol': [
            [700.0, -2581.0, 91.41204],
            [714.0, -2598.0, 93.0],
            [655.0, -2650.0, 94.3],
            [676.0, -2682.0, 93.7],
            [726.0, -2673.0, 91.9],
            [730.0, -2618.0, 91.8],
            [744.0, -2618.0, 91.8],
            [762.0, -2561.0, 91.8],
            [754.0, -2518.0, 91.8],
        ],
    },
    {
        'base_stage': 'data/stages/19_20_barrens_nw.json',
        'out_stage': 'data/stages/19_20_barrens_nw_5yd.json',
        'stage_id': '19_20_barrens_nw_5yd',
        'entries': [3241, 3245, 3256, 3426],
        'level_band': [15, 18],
        'source': 'barrens',
        'raw_patrol': [
            [710.0, -1820.0, 91.89944],
            [635.0, -1808.0, 91.8],
            [616.0, -1765.0, 92.6],
            [600.0, -1784.0, 92.0],
            [537.0, -1784.0, 92.1],
            [518.0, -1820.0, 92.3],
            [492.0, -1838.0, 92.0],
            [546.0, -1878.0, 94.4],
            [575.0, -1856.0, 91.8],
            [571.0, -1918.0, 91.8],
            [542.0, -1970.0, 92.0],
            [498.0, -1985.0, 92.5],
            [572.0, -1970.0, 91.9],
            [622.0, -1998.0, 93.8],
            [620.0, -1950.0, 91.8],
            [616.0, -1899.0, 92.3],
            [640.0, -1848.0, 91.8],
            [656.0, -1895.0, 91.8],
            [685.0, -1893.0, 91.8],
            [700.0, -1950.0, 92.0],
            [722.0, -1922.0, 93.5],
        ],
    },
]


def build_bonus_prowler_east(nav, spawns, factions, liquid_map, write_files=True):
    """Build & verify bonus Lv15-17/18 Kurall East Prowler plain candidate (27 pure melee spawns)."""
    anchor = [55.2058, -2695.68994, 92.33078]
    bounds = [475, 715, -2985, -2740]
    x0, x1, y0, y1 = bounds
    entries = [3425, 3255, 3242]
    # Corridor from Kurall anchor east along flat 18_19 road, then SE avoiding Screechers [304,-2756] & [461,-2773]
    via = [
        [150.0, -2706.0, 91.9],
        [240.0, -2724.0, 94.4],
        [330.0, -2700.0, 94.7],
        [385.0, -2755.0, 93.0],
        [425.0, -2815.0, 92.5],
        [483.0, -2830.0, 92.2],
    ]
    dense_out = nav.chain(anchor, via)
    entry = dense_out[-1]
    dense_back = nav.chain(entry, list(reversed(via[:-1])) + [anchor])
    out_audit = audit_corridor(dense_out, spawns, factions, player_level=15)
    back_audit = audit_corridor(dense_back, spawns, factions, player_level=15)

    out_5 = resample_path_5yd(dense_out)
    back_5 = resample_path_5yd(dense_back)
    return_chunks([dict(zip('xyz', p)) for p in out_5], anchor, entry)
    return_chunks([dict(zip('xyz', p)) for p in back_5], entry, anchor)

    raw_patrol = [
        entry,
        [526.0, -2778.0, 91.8],
        [564.0, -2765.0, 91.8],
        [589.0, -2776.0, 92.0],
        [616.0, -2783.0, 94.3],
        [668.0, -2822.0, 92.7],
        [698.0, -2824.0, 91.8],
        [700.0, -2852.0, 93.5],
        [673.0, -2950.0, 94.6],
        [628.0, -2909.0, 91.8],
        [611.0, -2945.0, 91.8],
        [590.0, -2938.0, 92.0],
        [563.0, -2939.0, 93.7],
        [518.0, -2918.0, 93.7],
        [515.0, -2876.0, 91.9],
        [563.0, -2849.0, 91.8],
        [594.0, -2868.0, 91.8],
        [598.0, -2832.0, 91.8],
        [576.0, -2810.0, 91.8],
        [540.0, -2808.0, 91.8],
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
        assert all(x0 <= p[0] <= x1 and y0 <= p[1] <= y1 for p in sleg), f'prowler OOB {a}->{b}'
        return_chunks([dict(zip('xyz', p)) for p in sleg], a, b)
        legs_5.append(sleg)

    targets = [
        dict(s, position=[s['x'], s['y'], s['z']])
        for s in spawns
        if x0 <= s['x'] <= x1 and y0 <= s['y'] <= y1 and s['entry'] in entries and s['rank'] == 0
    ]
    ev = evaluate_loop(legs_5, spawns, bounds, 15, entries, liquid_map)
    ev['corridor_out_yd'] = out_audit['length_yd']
    ev['corridor_out_blockers'] = out_audit['hostile_blockers']
    ev['corridor_out_strict_v'] = len(out_audit['strict_hostile_violations'])
    ev['corridor_out_margin_yd'] = out_audit['min_hostile_margin_yd']
    ev['corridor_back_blockers'] = back_audit['hostile_blockers']
    ev['dense_max_5yd_slope'] = round(max_slope, 3)

    if write_files:
        base_tpl = json.loads((ROOT / 'data/stages/15_18_barrens_kurall_south.json').read_text(encoding='utf-8'))
        stage_id = '15_18_barrens_kurall_prowler_east_5yd'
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
        sp_path = ROOT / f'data/stages/{stage_id}_spawns.json'
        sp_path.write_text(json.dumps(spawn_seed, indent=2) + '\n', encoding='utf-8')
        spec = dict(base_tpl)
        spec.update({
            'stage_id': stage_id,
            'area': 'The Barrens - Guard Kurall ESE Savannah Prowler plain (offline Lv15-18 5yd high-density candidate, 27 pure melee beasts)',
            'bounds': bounds,
            'start_level': 15,
            'stop_level': 18,
            'login_anchor': anchor,
            'goal': entry,
            'patrol': snapped,
            'legs': legs_5,
            'base': {'route_id': stage_id, 'login_anchor': anchor, 'goal': entry, 'out': out_5, 'back': back_5},
            'entries': entries,
            'level_band': [13, 15],
            'area_inventory': {'spawns': targets},
            'spawn_memory_file': f'data/stages/{stage_id}_spawns.json',
            'patrol_draft_v1_meta': {'source': 'barrens', 'map': 'barrens', 'loop': True, 'waypoints': ev['points']},
        })
        out_p = ROOT / f'data/stages/{stage_id}.json'
        out_p.write_text(json.dumps(spec, separators=(',', ':')) + '\n', encoding='utf-8')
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
        for cfg in CANDIDATES:
            orig = json.loads((ROOT / cfg['base_stage']).read_text(encoding='utf-8'))
            sid = cfg['stage_id']
            bounds = orig['bounds']
            x0, x1, y0, y1 = bounds
            slv = int(orig['start_level'])
            orig_entries = orig.get('entries') or []
            new_entries = cfg['entries']

            before = evaluate_loop(orig['legs'], spawns, bounds, slv, orig_entries, liquid_map)

            # Snap patrol points onto exact Detour surface, anchored at original goal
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
                sleg = resample_path_5yd(dense)
                if not all(x0 <= p[0] <= x1 and y0 <= p[1] <= y1 for p in sleg):
                    raise ValueError(f'{sid}: resampled leg leaves bounds {a} -> {b}')
                return_chunks([dict(zip('xyz', p)) for p in sleg], a, b)
                legs_5.append(sleg)

            # Also resample base.out and base.back to ~5yd while keeping exact endpoints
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

            # Check closest hostile outside entries along new loop
            near_h = []
            for s in spawns:
                if not (x0 - 60 <= s['x'] <= x1 + 60 and y0 - 60 <= s['y'] <= y1 + 60):
                    continue
                if s['entry'] in set(new_entries) and s['rank'] == 0:
                    continue
                frec = factions.get(s['faction'])
                ish = bool(frec and s.get('type') != 8 and (frec[5] & 5 or 2 in frec[6:10]))
                if ish or s['rank'] > 0 or s['max'] >= slv + 4:
                    gap = min(segment_distance([s['x'], s['y'], s['z']], a, b) for lg in legs_5 for a, b in zip(lg, lg[1:]))
                    near_h.append((round(gap, 1), s['entry'], s['name'], f"{s['min']}-{s['max']}", f"r{s['rank']}"))
            near_h.sort()
            after['nearest_unapproved_hostile'] = near_h[0] if near_h else None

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
                spec.pop('empty_lap_route', None)
                spec.pop('primary_loop_size', None)
                spec.update({
                    'stage_id': sid,
                    'patrol': snapped,
                    'legs': legs_5,
                    'base': base,
                    'entries': new_entries,
                    'level_band': cfg['level_band'],
                    'area_inventory': {'spawns': targets},
                    'patrol_draft_v1_meta': {'source': cfg['source'], 'map': cfg['source'], 'loop': True, 'waypoints': after['points']},
                })
                # Keep dedicated spawn seed file if original had one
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

            results.append({'stage_id': sid, 'before': before, 'after': after})

        prowler = build_bonus_prowler_east(nav, spawns, factions, liquid_map, write_files=not args.dry_run)
        results.append({'stage_id': '15_18_barrens_kurall_prowler_east_5yd', 'before': None, 'after': prowler})

    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
