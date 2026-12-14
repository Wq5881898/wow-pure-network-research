"""Generate the Lv1-12 Durotar bootstrap hunting and relay stages from local Detour and world spawns."""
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


VOT_ANCHOR = [-618.518, -4251.67, 38.718]
RH_ANCHOR = [285.0, -4835.0, 10.79351]
FW_ANCHOR = [305.92584, -3701.81812, 26.84814]
FW_ENTRY = [344.59009, -3849.27539, 30.58061]


def _build_hunting_stage(
    nav, all_spawns, factions, profile, *,
    stage_id, area, anchor, bounds, entries, level_band,
    start_level, stop_level, audit_level, out_via, raw_patrol,
    min_start_health, combat_floor, min_targets=12, min_coverage=0.65,
    max_patrol_slope=0.65, use_entry_allowlist=True, exclude_entries=(),
    prefer_near_level=True, explicit_targets=None,
):
    x0, x1, y0, y1 = bounds
    local = [
        s for s in all_spawns
        if min(x0, anchor[0]) - 120 <= s['x'] <= max(x1, anchor[0]) + 120
        and min(y0, anchor[1]) - 120 <= s['y'] <= max(y1, anchor[1]) + 120
    ]
    lo_lv, hi_lv = level_band
    targets = (
        list(explicit_targets) if explicit_targets is not None else [
            dict(s, position=[s['x'], s['y'], s['z']])
            for s in local
            if s['entry'] in entries and s['rank'] == 0 and lo_lv <= s['min'] and s['max'] <= hi_lv
            and x0 <= s['x'] <= x1 and y0 <= s['y'] <= y1
        ]
    )
    if len(targets) < min_targets:
        raise ValueError(f'{stage_id}: expected >= {min_targets} targets, found {len(targets)}')

    out = nav.chain(anchor, out_via)
    entry = out[-1]
    back = nav.chain(entry, list(reversed(out_via[:-1])) + [anchor])
    if math.hypot(out[0][0] - anchor[0], out[0][1] - anchor[1]) > 0.01 or abs(out[0][2] - anchor[2]) > 0.3:
        raise ValueError(f'{stage_id}: out corridor start mismatch')
    if math.dist(out[-1], entry) > 0.01:
        raise ValueError(f'{stage_id}: out corridor end mismatch')
    if math.dist(back[0], entry) > 0.01:
        raise ValueError(f'{stage_id}: back corridor start mismatch')
    if math.hypot(back[-1][0] - anchor[0], back[-1][1] - anchor[1]) > 0.01 or abs(back[-1][2] - anchor[2]) > 0.3:
        raise ValueError(f'{stage_id}: back corridor end mismatch')
    out[0] = list(anchor)
    back[-1] = list(anchor)

    return_chunks([dict(zip('xyz', pt)) for pt in out], anchor, entry)
    return_chunks([dict(zip('xyz', pt)) for pt in back], entry, anchor)

    corridor_metrics = {}
    for label, path in (('out', out), ('back', back)):
        m = audit_corridor(path, local, factions, player_level=audit_level)
        if m['hostile_blockers'] or m['strict_hostile_violations']:
            raise ValueError(f'{stage_id} {label} corridor failed Lv{audit_level} hostile audit: {m}')
        corridor_metrics[label] = m

    snapped = [entry]
    prev = entry
    for pt in raw_patrol[1:]:
        seg = nav.safe_hop(prev, pt)
        snapped.append(seg[-1])
        prev = seg[-1]

    legs = []
    for a, b in zip(snapped, snapped[1:] + snapped[:1]):
        leg = nav.safe_hop(a, b)
        if math.dist(leg[0], a) > 0.01 or math.dist(leg[-1], b) > 0.01:
            raise ValueError(f'{stage_id}: patrol leg endpoint mismatch {a} -> {b}')
        if not all(x0 <= p[0] <= x1 and y0 <= p[1] <= y1 for p in leg):
            raise ValueError(f'{stage_id}: patrol leg leaves bounds {a} -> {b}')
        slp = max_5yd_slope(leg)
        if slp > max_patrol_slope:
            raise ValueError(f'{stage_id}: patrol leg too steep ({slp:.3f} > {max_patrol_slope}): {a} -> {b}')
        return_chunks([dict(zip('xyz', pt)) for pt in leg], a, b)
        legs.append(leg)

    covered = sum(
        1 for t in targets
        if min(segment_distance(t['position'], p, q) for leg in legs for p, q in zip(leg, leg[1:])) <= 35.0
    )
    if covered < math.ceil(len(targets) * min_coverage):
        raise ValueError(f'{stage_id}: only {covered}/{len(targets)} targets within 35yd of patrol loop')

    spawn_seed = {
        'bounds': [float(v) for v in bounds],
        'mode': 'patrol',
        'min_patrol_spots': 5,
        'cluster_radius': 18.0,
        'spot_radius': 20.0,
        'attack_radius': 30.0,
        'arrival_radius': 15.0,
        'respawn_estimate_seconds': 240.0,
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
        stage_id=stage_id,
        area=area,
        character_profile=profile,
        map=1,
        bounds=bounds,
        start_level=start_level,
        stop_level=stop_level,
        field_seconds=600,
        max_kills=15,
        login_anchor=anchor,
        goal=entry,
        patrol=snapped,
        legs=legs,
        base=dict(route_id=stage_id, login_anchor=anchor, goal=entry, out=out, back=back),
        world_rows_file='data/world_creatures_map1.json',
        spawn_memory_file=f'data/stages/{stage_id}_spawns.json',
        entries=list(entries),
        use_entry_allowlist=bool(use_entry_allowlist),
        exclude_entries=list(exclude_entries),
        prefer_near_level=bool(prefer_near_level),
        area_inventory={'spawns': targets},
        level_band=list(level_band),
        cycle_patrol=True,
        database_targets=True,
        progression=True,
        efficiency_first=True,
        short_step_approach=True,
        reviewed_contact=True,
        check_approach_chunk_exit=True,
        reapproaches=2,
        min_start_health=min_start_health,
        min_durability_ratio=0.8,
        combat_floor=combat_floor,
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
    margins = [
        m for m in (
            corridor_metrics['out']['min_hostile_margin_yd'],
            corridor_metrics['back']['min_hostile_margin_yd'],
        )
        if m is not None
    ]
    metrics = {
        'out_yd': round(sum(math.dist(p, q) for p, q in zip(out, out[1:])), 2),
        'loop_yd': round(sum(math.dist(p, q) for leg in legs for p, q in zip(leg, leg[1:])), 2),
        'patrol_legs': len(legs),
        'targets': len(targets),
        'covered_within_35yd': covered,
        'min_corridor_hostile_margin_yd': min(margins) if margins else None,
        'max_patrol_5yd_slope': round(max(max_5yd_slope(leg) for leg in legs), 3),
    }
    return stage_spec, spawn_seed, metrics


def _build_relay_stage(
    nav, all_spawns, factions, profile, *,
    stage_id, area, start, goal, via, start_level, stop_level, audit_level,
    min_start_health, combat_floor, entries, level_band,
):
    out = nav.chain(start, [*via, goal])
    back = nav.chain(goal, [*reversed(via), start])
    if math.hypot(out[0][0] - start[0], out[0][1] - start[1]) > 0.01 or abs(out[0][2] - start[2]) > 0.3:
        raise ValueError(f'{stage_id}: outbound start mismatch')
    if math.hypot(out[-1][0] - goal[0], out[-1][1] - goal[1]) > 0.01 or abs(out[-1][2] - goal[2]) > 0.3:
        raise ValueError(f'{stage_id}: outbound end mismatch')
    if math.hypot(back[0][0] - goal[0], back[0][1] - goal[1]) > 0.01 or abs(back[0][2] - goal[2]) > 0.3:
        raise ValueError(f'{stage_id}: return start mismatch')
    if math.hypot(back[-1][0] - start[0], back[-1][1] - start[1]) > 0.01 or abs(back[-1][2] - start[2]) > 0.3:
        raise ValueError(f'{stage_id}: return end mismatch')
    out[0], out[-1] = list(start), list(goal)
    back[0], back[-1] = list(goal), list(start)

    metrics = {}
    for label, path, a, b in (('out', out, start, goal), ('back', back, goal, start)):
        return_chunks([dict(zip('xyz', pt)) for pt in path], a, b)
        m = audit_corridor(path, all_spawns, factions, player_level=audit_level)
        if m['hostile_blockers'] or m['strict_hostile_violations']:
            raise ValueError(f'{stage_id} {label} failed Lv{audit_level} hostile audit: {m}')
        metrics[label] = {
            'length_yd': m['length_yd'],
            'max_5yd_slope': m['max_5yd_slope'],
            'min_hostile_margin_yd': m['min_hostile_margin_yd'],
            'neutral_overlaps': m['neutral_overlaps'],
        }

    xs = [p[0] for p in out + back]
    ys = [p[1] for p in out + back]
    bounds = [math.floor(min(xs)) - 5, math.ceil(max(xs)) + 5,
              math.floor(min(ys)) - 5, math.ceil(max(ys)) + 5]
    spec = {
        'stage_id': stage_id,
        'profile': 'AzerothCore 3.3.5a / Horde Orc Warrior',
        'character_profile': profile,
        'area': area,
        'map': 1,
        'bounds': bounds,
        'login_anchor': start,
        'goal': goal,
        'refuge': start,
        'out_via': via,
        'back_via': list(reversed(via)),
        'patrol': [],
        'entries': list(entries),
        'level_band': list(level_band),
        'start_level': start_level,
        'stop_level': stop_level,
        'entry_wait_seconds': 12,
        'require_static_corridor_clear': True,
        'survey_only': True,
        'settle_at_survey_goal': True,
        'world_rows_file': 'data/world_creatures_map1.json',
        'min_start_health': min_start_health,
        'combat_floor': combat_floor,
        'min_durability_ratio': 0.5,
        'base': {
            'route_id': stage_id,
            'login_anchor': start,
            'goal': goal,
            'out': out,
            'back': back,
        },
        'legs': [],
    }
    return spec, metrics


def build_all():
    bootstrap = json.loads((ROOT / 'data/quest_routes/orc_warrior_bootstrap.json').read_text(encoding='utf-8'))
    profile = bootstrap['profile']
    all_spawns = query_map_spawns(1)
    if not all_spawns:
        raise ValueError('world spawn review unavailable')
    factions = load_faction_table()

    outputs = {}
    with ResidentNav(1) as nav:
        # 1. 01_05_durotar_valley_of_trials (Lv1-5 neutral Mottled Boar grind)
        spec, seed, metrics = _build_hunting_stage(
            nav, all_spawns, factions, profile,
            stage_id='01_05_durotar_valley_of_trials',
            area='Durotar - Valley of Trials Mottled Boar plain (offline Lv1-5 candidate)',
            anchor=VOT_ANCHOR,
            bounds=[-540, -370, -4390, -4200],
            entries=[3098],
            level_band=[1, 4],
            start_level=1,
            stop_level=5,
            audit_level=1,
            out_via=[[-565.0, -4248.0, 40.0], [-515.0, -4255.0, 42.0]],
            raw_patrol=[
                [-515.0, -4255.0, 42.0],
                [-455.0, -4230.0, 46.0],
                [-400.0, -4255.0, 50.0],
                [-395.0, -4315.0, 48.0],
                [-425.0, -4355.0, 46.0],
                [-510.0, -4335.0, 42.0],
            ],
            min_start_health=70,
            combat_floor=35,
            min_targets=18,
            min_coverage=0.80,
            max_patrol_slope=0.65,
            use_entry_allowlist=False,
            exclude_entries=[3281, 3101],
        )
        outputs['01_05_durotar_valley_of_trials'] = (spec, seed, metrics)

        # 1b. 03_05_durotar_valley_scorpids (Lv3-5 south Valley of Trials Scorpid Workers 3124)
        scorpid_rows = [
            {'spawn': sp, 'entry': 3124, 'faction': 7, 'type': 1, 'rank': 0, 'min': 3, 'max': 3,
             'x': x, 'y': y, 'z': z, 'respawn': 240, 'wander': 10.0, 'name': 'Scorpid Worker',
             'position': [x, y, z]}
            for sp, x, y, z in [
                (4698, -448.1, -4486.2, 55.3),
                (7497, -448.3, -4459.5, 50.3),
                (6641, -414.2, -4455.1, 50.3),
                (8661, -353.2, -4452.9, 53.7),
                (6636, -380.8, -4449.7, 52.5),
                (4695, -304.9, -4437.5, 59.2),
                (7983, -354.1, -4421.3, 50.6),
                (7493, -282.8, -4416.6, 56.7),
                (7495, -310.4, -4414.6, 57.1),
                (13078, -284.1, -4386.1, 57.6),
                (13081, -311.7, -4383.5, 55.6),
                (12199, -261.1, -4373.7, 61.6),
                (13079, -283.7, -4353.1, 54.3),
            ]
        ]
        spec, seed, metrics = _build_hunting_stage(
            nav, all_spawns, factions, profile,
            stage_id='03_05_durotar_valley_scorpids',
            area='Durotar - Valley of Trials south Scorpid Worker basin (offline Lv3-5 candidate)',
            anchor=VOT_ANCHOR,
            bounds=[-465, -250, -4495, -4345],
            entries=[3124, 3098],
            level_band=[2, 4],
            start_level=3,
            stop_level=5,
            audit_level=3,
            out_via=[[-565.0, -4248.0, 40.0], [-510.0, -4335.0, 42.0], [-425.0, -4355.0, 46.0], [-365.0, -4410.0, 50.0]],
            raw_patrol=[
                [-365.0, -4410.0, 50.0],
                [-415.0, -4455.0, 50.3],
                [-445.0, -4465.0, 50.5],
                [-380.0, -4450.0, 52.5],
                [-310.0, -4420.0, 57.0],
                [-285.0, -4380.0, 57.0],
                [-325.0, -4415.0, 54.0],
            ],
            min_start_health=95,
            combat_floor=45,
            min_targets=12,
            min_coverage=0.90,
            max_patrol_slope=0.55,
            use_entry_allowlist=False,
            exclude_entries=[3281, 3101],
            prefer_near_level=True,
            explicit_targets=scorpid_rows,
        )
        outputs['03_05_durotar_valley_scorpids'] = (spec, seed, metrics)

        # 2. 05_09_durotar_valley_to_razorhill_relay (Lv5 Valley -> Razor Hill road relay)
        vr_via = [
            [-608.2, -4311.3, 37.9],
            [-618.9, -4416.4, 46.7],
            [-641.1, -4513.3, 48.0],
            [-608.0, -4603.7, 41.6],
            [-615.7, -4700.0, 37.4],
            [-508.0, -4690.0, 36.9],
            [-400.0, -4665.0, 41.1],
            [-312.0, -4685.0, 40.7],
            [-223.5, -4690.0, 33.8],
            [-125.0, -4758.0, 26.0],
            [-47.2, -4735.0, 25.8],
            [41.7, -4710.6, 31.2],
            [131.0, -4700.0, 23.3],
            [185.0, -4730.0, 17.0],
            [215.0, -4820.0, 14.0],
        ]
        spec, metrics = _build_relay_stage(
            nav, all_spawns, factions, profile,
            stage_id='05_09_durotar_valley_to_razorhill_relay',
            area='Durotar - Valley of Trials to Razor Hill Lv5 safe relay (offline candidate)',
            start=VOT_ANCHOR,
            goal=RH_ANCHOR,
            via=vr_via,
            start_level=5,
            stop_level=9,
            audit_level=5,
            min_start_health=110,
            combat_floor=55,
            entries=[3099, 3125],
            level_band=[5, 7],
        )
        outputs['05_09_durotar_valley_to_razorhill_relay'] = (spec, None, metrics)

        # 3. 05_09_durotar_razorhill_south (Lv5-9 Razor Hill south scorpid/boar basin)
        spec, seed, metrics = _build_hunting_stage(
            nav, all_spawns, factions, profile,
            stage_id='05_09_durotar_razorhill_south',
            area='Durotar - Razor Hill south Clattering Scorpid & Dire Boar basin (offline Lv5-9 candidate)',
            anchor=RH_ANCHOR,
            bounds=[160, 440, -5110, -4850],
            entries=[3125, 3099, 3122, 3126],
            level_band=[5, 8],
            start_level=5,
            stop_level=9,
            audit_level=5,
            out_via=[[285.0, -4890.0, 12.0]],
            raw_patrol=[
                [285.0, -4890.0, 12.0],
                [385.0, -4895.0, 17.0],
                [352.0, -4935.0, 23.7],
                [270.0, -4985.0, 19.0],
                [330.0, -5045.0, 15.0],
                [275.0, -5075.0, 10.0],
                [200.0, -5020.0, 13.0],
                [215.0, -4905.0, 16.0],
            ],
            min_start_health=110,
            combat_floor=55,
            min_targets=18,
            min_coverage=0.80,
            max_patrol_slope=0.65,
            use_entry_allowlist=False,
            exclude_entries=[3281],
            prefer_near_level=True,
        )
        outputs['05_09_durotar_razorhill_south'] = (spec, seed, metrics)

        # 4. 09_12_durotar_razorhill_to_farwatch_relay (Lv9 Razor Hill -> Far Watch road relay)
        rf_via = [
            [200.0, -4820.0, 14.0],
            [185.0, -4680.0, 16.0],
            [210.0, -4520.0, 20.0],
            [285.0, -4340.0, 24.0],
            [290.0, -4240.0, 26.0],
            [265.0, -4120.0, 30.0],
            [270.0, -3960.0, 35.0],
            [295.0, -3800.0, 30.0],
        ]
        spec, metrics = _build_relay_stage(
            nav, all_spawns, factions, profile,
            stage_id='09_12_durotar_razorhill_to_farwatch_relay',
            area='Durotar - Razor Hill to Far Watch Lv9 safe relay (offline candidate)',
            start=RH_ANCHOR,
            goal=FW_ANCHOR,
            via=rf_via,
            start_level=9,
            stop_level=12,
            audit_level=9,
            min_start_health=180,
            combat_floor=95,
            entries=[3100, 3126],
            level_band=[7, 9],
        )
        outputs['09_12_durotar_razorhill_to_farwatch_relay'] = (spec, None, metrics)

        # 5. 09_12_durotar_farwatch_east (Lv9-12 Far Watch east scorpid/boar/raptor plain)
        spec, seed, metrics = _build_hunting_stage(
            nav, all_spawns, factions, profile,
            stage_id='09_12_durotar_farwatch_east',
            area='Durotar - Far Watch east scorpid, boar & raptor plain (offline Lv9-12 candidate)',
            anchor=FW_ANCHOR,
            bounds=[418, 605, -4095, -3855],
            entries=[3126, 3100, 3123, 3127],
            level_band=[7, 10],
            start_level=9,
            stop_level=12,
            audit_level=9,
            out_via=[FW_ENTRY, [385.0, -3855.0, 27.0], [420.0, -3862.0, 24.0]],
            raw_patrol=[
                [420.0, -3862.0, 24.0],
                [505.0, -3875.0, 20.0],
                [575.0, -3885.0, 20.0],
                [565.0, -3965.0, 19.0],
                [525.0, -4030.0, 19.0],
                [465.0, -4065.0, 26.0],
                [445.0, -3965.0, 25.0],
            ],
            min_start_health=180,
            combat_floor=95,
            min_targets=12,
            min_coverage=0.85,
            max_patrol_slope=0.65,
        )
        outputs['09_12_durotar_farwatch_east'] = (spec, seed, metrics)

    return outputs


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--overwrite', action='store_true')
    args = parser.parse_args()
    results = build_all()
    mode = 'w' if args.overwrite else 'x'
    summary = {}
    for stage_id, (spec, seed, metrics) in results.items():
        stage_path = ROOT / f'data/stages/{stage_id}.json'
        with stage_path.open(mode, encoding='utf-8') as handle:
            json.dump(spec, handle, separators=(',', ':'))
            handle.write('\n')
        if seed is not None:
            spawns_path = ROOT / f'data/stages/{stage_id}_spawns.json'
            with spawns_path.open(mode, encoding='utf-8') as handle:
                json.dump(seed, handle, indent=2)
                handle.write('\n')
        summary[stage_id] = metrics
    print(json.dumps(summary, ensure_ascii=False, indent=2))
