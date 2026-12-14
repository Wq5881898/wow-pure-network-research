"""Launch the reusable bounded rectangle worker against versioned stage/regional data."""
import argparse
import json
import math
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))
CLI = os.environ.get('AGENT_WOW_CLI', '/home/wowlab/wow-research/agent-wow-cli-local18')


def record_coverage(spec, legs):
    if not spec.get('database_targets'):
        return
    from plan_rectangle_area import measure_coverage

    area = spec['area_inventory']
    coverage = measure_coverage(legs, area['spawns'], min(30, spec.get('preferred_scan_radius', 30)))
    area['surface_coverage'] = coverage
    covered_rows = [row for row in coverage if row['within_scan_range']]
    covered = len(covered_rows)
    minimum = spec.get('minimum_covered_spawns', 2 if spec.get('cycle_patrol') else 1)
    if covered < minimum:
        raise ValueError(f'only {covered} of {len(coverage)} static spawn centers within patrol scan range; need {minimum}')
    missing = set(spec.get('required_covered_entries', [])) - {row['entry'] for row in covered_rows}
    if missing:
        raise ValueError(f'patrol scan does not cover required creature entries: {sorted(missing)}')


def prepare(spec, output):
    from agent_wow_surface_plan import blockers as raw_blockers, path as raw_path
    from plan_rectangle_area import bounds_for, patrol_points, plan

    map_id = int(spec.get('map', 1))
    player_level = int(spec.get('start_level', 18))
    world_rows_file = spec.get('world_rows_file')
    path = lambda a, b: raw_path(a, b, map_id=map_id)
    blockers = lambda ps: raw_blockers(ps, player_level=player_level, world_rows_file=world_rows_file)

    spec['bounds'] = bounds_for(spec)
    patrol = patrol_points(spec)
    if spec.get('cycle_patrol') and not patrol:
        raise ValueError('cycle_patrol requires explicit ordered patrol coordinates')
    if spec.get('cycle_patrol'):
        if int(spec.get('map', 1)) not in (0, 1):
            raise ValueError('this surface planner supports map 0 or 1')
        if spec.get('continuous_grind'):
            raise ValueError('cycle_patrol cannot bypass contact and exit checks')
        if not spec.get('reviewed_surface'):
            spec.setdefault('goal', patrol[0])
        spec.setdefault('short_step_approach', True)
        spec['reviewed_contact'] = True
        spec['check_approach_chunk_exit'] = True
        spec.setdefault('reapproaches', 3)

    if spec.get('database_targets'):
        map_id = int(spec.get('map', 1))
        if map_id not in (0, 1):
            raise ValueError('this surface planner supports map 0 or 1')
        area = plan(spec, map_id, spec['start_level'])
        if not area['suggested_entries']:
            raise ValueError('no eligible spawn entries in the selected area')
        spec['entries'] = area['suggested_entries']
        spec['level_band'] = area['level_band']
        spec['area_inventory'] = area
        if spec.get('patrol_order') == 'nearest_first':
            patrol = [patrol[i] for i in area['nearest_first_patrol_indices']]
            spec['patrol'] = patrol

    inherited_base = None
    if source := spec.get('reviewed_surface'):
        inherited = json.loads(Path(source).read_text(encoding='utf-8'))
        base = inherited['base']
        legs = inherited['legs']
        x0,x1,y0,y1 = inherited['bounds']
        if (math.dist(base['out'][0], spec['login_anchor']) > .1
            or math.dist(base['out'][-1], base['back'][0]) > .15
            or math.dist(base['back'][-1], spec['login_anchor']) > .15
            or any(blockers(leg) for leg in [base['out'], base['back']])):
            raise ValueError('inherited surface does not satisfy route and safety checks')
        if spec.get('cycle_patrol'):
            if math.dist(base['goal'], spec['goal']) > .15:
                raise ValueError('patrol goal must match the inherited corridor')
            inherited_base = base
        else:
            if (spec['bounds'] != inherited['bounds'] or any(blockers(leg) for leg in legs)
                or not all(x0<=p[0]<=x1 and y0<=p[1]<=y1 for leg in legs for p in leg)):
                raise ValueError('inherited patrol does not satisfy route and safety checks')
            spec.update(base=dict(base, login_anchor=spec['login_anchor'], route_id=output.stem), legs=legs)
            record_coverage(spec, legs)
            with output.open('x') as f:
                json.dump(spec,f)
            return

    def corridor(start, destinations):
        result = [start]
        for dest in destinations:
            leg = path(result[-1], dest)
            if spec.get('require_static_corridor_clear') or spec.get('cycle_patrol'):
                risks = blockers(leg)
                if risks:
                    raise ValueError(f'corridor segment {dest} failed static review: {risks}')
            result.extend(leg[1:])
        return result

    if inherited_base:
        out, back = inherited_base['out'], inherited_base['back']
    else:
        out = corridor(spec['login_anchor'], [*spec.get('out_via', []), spec['goal']])
        back = corridor(out[-1], [*spec.get('back_via', []), spec['refuge']])
        if spec.get('return_to_login'):
            back += corridor(back[-1], [spec['login_anchor']])[1:]
    if spec.get('cycle_patrol') and math.dist(back[-1], spec['login_anchor']) > .15:
        raise ValueError('cyclic patrol requires a return to its login anchor')
    if not spec.get('survey_only') and sum(math.dist(a, b) for a,b in zip(back, back[1:])) < 50:
        raise ValueError('local exit shorter than 50 yards')
    start = out[-1]
    legs = []
    destinations = patrol + ([out[-1]] if spec.get('cycle_patrol') else [])
    for dest in destinations:
        if math.dist(start, dest) <= .15:
            continue
        leg = path(start, dest)
        if spec.get('cycle_patrol') and (math.dist(leg[0], start) > .15 or math.dist(leg[-1], dest) > .15):
            raise ValueError('patrol waypoint or surface endpoint mismatch')
        if spec.get('cycle_patrol') and blockers(leg):
            raise ValueError(f'patrol leg to {dest} failed static threat review')
        legs.append(leg)
        start = leg[-1]
    if spec.get('cycle_patrol') and (len(legs) < 2 or math.dist(start, out[-1]) > .15):
        raise ValueError('patrol surface does not form a closed loop')
    for start, dest in spec.get('patrol_branches', []):
        nodes = [leg[0] for leg in legs] + [leg[-1] for leg in legs]
        node = min(nodes, key=lambda p: math.dist(p, start))
        if math.dist(node, start) > .15:
            raise ValueError('unconnected patrol branch')
        leg = path(node, dest)
        if spec.get('cycle_patrol') and blockers(leg):
            raise ValueError(f'patrol branch to {dest} failed static threat review')
        legs.append(leg)
    if alternate := spec.get('empty_lap_route'):
        if not spec.get('cycle_patrol') or spec.get('patrol_branches'):
            raise ValueError('empty_lap_route requires a simple cyclic patrol')
        split = legs[-1][0]
        alternate_legs = []
        for dest in [*alternate, out[-1]]:
            leg = path(split, dest)
            if (math.dist(leg[0], split) > .15 or math.dist(leg[-1], dest) > .15
                or blockers(leg)):
                raise ValueError(f'alternate patrol leg to {dest} failed review')
            alternate_legs.append(leg)
            split = leg[-1]
        spec['primary_loop_size'] = len(legs)
        legs.extend(alternate_legs)
    x0,x1,y0,y1 = spec['bounds']
    checked_legs = legs if spec.get('cycle_patrol') else [out, back, *legs]
    if not all(x0<=p[0]<=x1 and y0<=p[1]<=y1 for leg in checked_legs for p in leg):
        raise ValueError('surface path outside rectangle')
    spec.update(base=dict(route_id=output.stem, login_anchor=spec['login_anchor'], goal=out[-1], out=out, back=back), legs=legs)
    record_coverage(spec, legs)
    if spec.get('empty_lap_route') and spec.get('database_targets'):
        from plan_rectangle_area import measure_coverage
        split = spec['primary_loop_size']
        spawns = spec['area_inventory']['spawns']
        radius = min(30, spec.get('preferred_scan_radius', 30))
        old = {r['spawn'] for r in measure_coverage(legs[:split], spawns, radius) if r['within_scan_range']}
        new = {r['spawn'] for r in measure_coverage(legs[split:], spawns, radius) if r['within_scan_range']} - old
        if not new:
            raise ValueError('alternate patrol adds no static spawn coverage')
        spec['alternate_new_spawns'] = sorted(new)
    if spec.get('approach_exit_nodes'):
        exits = []
        for origin in spec['approach_exit_nodes']:
            for join in spec['approach_exit_joins']:
                idx = min(range(len(back)), key=lambda i: math.dist(back[i], join))
                if math.dist(back[idx], join) > .6:
                    raise ValueError(f'escape junction not on return corridor: {join}')
                connector = path(origin, back[idx])
                if math.dist(connector[-1], back[idx]) > .1:
                    raise ValueError('escape connector misses return corridor')
                exits.append(connector + back[idx+1:])
        spec['approach_exits'] = exits
    with output.open('x') as f:
        json.dump(spec,f)


def apply_runtime_options(spec, worker_P, args):
    """Merge versioned stage defaults with explicit CLI overrides."""
    defaults = {} if getattr(args, 'no_stage_defaults', False) else dict(spec.get('default_flags') or {})
    if args.stage_id is not None:
        worker_P['stage_id'] = args.stage_id
    if getattr(args, 'start_level', None) is not None:
        worker_P['start_level'] = int(args.start_level)
    if getattr(args, 'stop_level', None) is not None:
        worker_P['stop_level'] = int(args.stop_level)
    engage_from_stage = bool(defaults.get('engage_on_contact_trial'))
    engage_enabled = bool(args.engage_on_contact_trial or engage_from_stage)
    bounded_add_enabled = bool(args.bounded_add_trial or defaults.get('bounded_add_trial'))
    if engage_enabled:
        if not worker_P.get('short_step_approach') or not worker_P.get('reviewed_contact'):
            raise ValueError('trial requires grounded short approach and contact checks')
        if args.engage_on_contact_trial and not engage_from_stage:
            default_seconds = 600 if args.contact_benchmark_10m else 120
            seconds = args.field_seconds if args.field_seconds is not None else min(spec['field_seconds'], default_seconds)
            default_kills = spec['max_kills'] if (args.contact_benchmark_10m or args.field_seconds is not None) else min(spec['max_kills'], 2)
            kills_cap = args.max_kills if args.max_kills is not None else default_kills
        else:
            seconds = args.field_seconds if args.field_seconds is not None else int(spec['field_seconds'])
            kills_cap = args.max_kills if args.max_kills is not None else int(spec['max_kills'])
        worker_P.update(engage_on_contact_trial=True, field_seconds=seconds, max_kills=kills_cap)
        if bounded_add_enabled:
            worker_P['bounded_add_trial'] = True
    else:
        if args.field_seconds is not None:
            worker_P['field_seconds'] = args.field_seconds
        if args.max_kills is not None:
            worker_P['max_kills'] = args.max_kills
    if args.skip_gray_mobs or defaults.get('skip_gray_mobs'):
        worker_P['skip_gray_mobs'] = True
    if args.dynamic_patrol or defaults.get('dynamic_patrol'):
        worker_P['dynamic_patrol'] = True
    if args.patrol_min_spots is not None:
        worker_P['patrol_min_spots'] = args.patrol_min_spots
    if args.spot_radius is not None:
        worker_P['spot_radius'] = args.spot_radius
    if args.attack_radius is not None:
        worker_P['attack_radius'] = args.attack_radius
    if args.spawn_memory_file is not None:
        worker_P['spawn_memory_file'] = str(args.spawn_memory_file)
    elif getattr(args, 'no_stage_defaults', False):
        worker_P.pop('spawn_memory_file', None)
    if args.warrior_combat or defaults.get('warrior_combat'):
        worker_P['warrior_combat'] = True
    if getattr(args, 'no_auto_loot', False):
        worker_P['auto_loot'] = False
    elif getattr(args, 'auto_loot', False) or defaults.get('auto_loot'):
        worker_P['auto_loot'] = True
    if getattr(args, 'no_auto_town_service', False):
        worker_P['auto_town_service'] = False
    elif getattr(args, 'auto_town_service', False) or defaults.get('auto_town_service'):
        worker_P['auto_town_service'] = True
    cli_bag_full_policy = getattr(args, 'bag_full_policy', None)
    if cli_bag_full_policy is not None:
        raw_bag_full_policy = cli_bag_full_policy
    elif 'bag_full_policy' in defaults and defaults['bag_full_policy'] is not None:
        raw_bag_full_policy = defaults['bag_full_policy']
    else:
        raw_bag_full_policy = worker_P.get('bag_full_policy')
    if raw_bag_full_policy is None or (isinstance(raw_bag_full_policy, str) and not raw_bag_full_policy.strip()):
        worker_P['bag_full_policy'] = 'xp'
    else:
        norm_bfp = str(raw_bag_full_policy).strip().lower()
        if norm_bfp not in ('xp', 'economy'):
            raise ValueError(f"invalid bag_full_policy {raw_bag_full_policy!r}; expected 'xp' or 'economy'")
        worker_P['bag_full_policy'] = norm_bfp
    if getattr(args, 'no_in_session_resume', False):
        worker_P['in_session_resume'] = False
        worker_P['field_leash_resume'] = False
    elif 'in_session_resume' in defaults:
        worker_P['in_session_resume'] = bool(defaults['in_session_resume'])
    if 'field_leash_resume' in defaults and not getattr(args, 'no_in_session_resume', False):
        worker_P['field_leash_resume'] = bool(defaults['field_leash_resume'])
    if getattr(args, 'max_session_resumes', None) is not None:
        worker_P['max_session_resumes'] = int(args.max_session_resumes)
    elif 'max_session_resumes' in defaults:
        worker_P['max_session_resumes'] = int(defaults['max_session_resumes'])
    if getattr(args, 'no_bounds_expansion', False):
        worker_P['no_bounds_expansion'] = True
    if getattr(args, 'expand_all_bounds', False):
        worker_P['expand_all_bounds'] = True
    if getattr(args, 'bounds_expansion_dry_seconds', None) is not None:
        worker_P['bounds_expansion_dry_seconds'] = float(args.bounds_expansion_dry_seconds)
    if getattr(args, 'disable_consumables', False):
        c_cfg = dict(worker_P.get('consumables') or {})
        c_cfg['enabled'] = False
        worker_P['consumables'] = c_cfg
    elif getattr(args, 'enable_consumables', False):
        c_cfg = dict(worker_P.get('consumables') or {})
        c_cfg['enabled'] = True
        worker_P['consumables'] = c_cfg
    food_target_override = getattr(args, 'food_target_count', None)
    food_min_override = getattr(args, 'food_min_trigger_count', None)
    if food_target_override is not None or food_min_override is not None:
        from agent_wow_consumables import apply_food_resupply_overrides
        worker_P['consumables'] = apply_food_resupply_overrides(
            worker_P.get('consumables'),
            food_target_count=food_target_override,
            food_min_trigger_count=food_min_override,
        )
    return worker_P


def main():
    a=argparse.ArgumentParser(description=__doc__)
    a.add_argument('action', choices=['prepare','start','_worker'])
    a.add_argument('--char-guid', default=None, help='Character GUID to play (default: plan char_guid or 9)')
    a.add_argument('--stage-id', default=None, help='Optional stage identifier recorded in report and run_ledger.jsonl')
    a.add_argument('--start-level', type=int, default=None, help='Override stage start_level to reuse a verified zone asset across level bands')
    a.add_argument('--stop-level', type=int, default=None, help='Override stage stop_level to reuse a verified zone asset across level bands')
    a.add_argument('--field-seconds', type=int, default=None, help='Override field window duration in seconds (enables long-stay runs)')
    a.add_argument('--max-kills', type=int, default=None, help='Override max kills cap for this run')
    a.add_argument('--engage-on-contact-trial', action='store_true', help='bounded field run without target-separation preflight')
    a.add_argument('--contact-benchmark-10m', action='store_true', help='measure the contact run for up to 600 field seconds')
    a.add_argument('--bounded-add-trial', action='store_true')
    a.add_argument('--skip-gray-mobs', action='store_true', help='skip gray-level creatures during voluntary target selection')
    a.add_argument('--dynamic-patrol', action='store_true', help='enable self-learning spawn-coordinate exploration and dynamic TSP patrol')
    a.add_argument('--patrol-min-spots', type=int, default=None, help='minimum recorded spawn spots before switching explore -> patrol (default 5)')
    a.add_argument('--spot-radius', type=float, default=None, help='patrol spot neighborhood radius in yards (default 20)')
    a.add_argument('--attack-radius', type=float, default=None, help='voluntary target scan/engagement radius in yards (default 30)')
    a.add_argument('--spawn-memory-file', type=Path, default=None, help='optional JSON path to load/save memorized spawn coordinates')
    a.add_argument('--warrior-combat', action='store_true', help='enable active warrior combat rotation (Victory Rush/Battle Shout/Rend/Heroic Strike/Blood Fury/retreat Hamstring)')
    a.add_argument('--auto-loot', action='store_true', help='enable safe combat-interruptible post-kill corpse looting')
    a.add_argument('--no-auto-loot', action='store_true', help='disable post-kill corpse looting even if enabled in stage defaults')
    a.add_argument('--auto-town-service', action='store_true', help='enable end-of-segment anchor->vendor gray sell & gear repair')
    a.add_argument('--no-auto-town-service', action='store_true', help='disable end-of-segment vendor sell & gear repair even if enabled in stage defaults')
    a.add_argument('--bag-full-policy', choices=['xp', 'economy'], default=None, help="bag-full strategy: 'xp' stops looting and keeps hunting until food/segment end; 'economy' returns to town after combat to sell and resume")
    a.add_argument('--no-in-session-resume', action='store_true', help='disable bounded in-session anchor retreat & resume (end segment on retreat)')
    a.add_argument('--max-session-resumes', type=int, default=None, help='max in-session anchor retreat & resume cycles per segment (default 3)')
    a.add_argument('--no-bounds-expansion', action='store_true', help='disable automatic bounds expansion even if configured in stage JSON')
    a.add_argument('--expand-all-bounds', action='store_true', help='activate all configured expansion zones immediately at field start')
    a.add_argument('--bounds-expansion-dry-seconds', type=float, default=None, help='override dry seconds before triggering configured bounds expansion')
    a.add_argument('--enable-consumables', action='store_true', help='force-enable food/drink recovery controller')
    a.add_argument('--disable-consumables', action='store_true', help='force-disable food/drink recovery controller (rollback to standing regen)')
    a.add_argument('--food-target-count', type=int, default=None, help='override consumables.resupply.food_target_count (target carried food count leaving town)')
    a.add_argument('--food-min-trigger-count', type=int, default=None, help='override consumables.resupply.food_min_trigger_count (resupply trigger threshold; must be <= food_target_count)')
    a.add_argument('--no-stage-defaults', action='store_true', help='ignore default_flags and spawn_memory_file declared inside the stage JSON')
    a.add_argument('plan', type=Path)
    a.add_argument('value')
    args=a.parse_args()
    if args.contact_benchmark_10m and not args.engage_on_contact_trial:
        a.error('benchmark requires --engage-on-contact-trial')
    if args.bounded_add_trial and not args.engage_on_contact_trial:
        a.error('add trial requires --engage-on-contact-trial')
    spec=json.loads(args.plan.read_text(encoding='utf-8'))
    if args.action=='prepare':
        prepare(spec,Path(args.value)); return
    if args.food_target_count is not None or args.food_min_trigger_count is not None:
        from agent_wow_consumables import apply_food_resupply_overrides
        try:
            apply_food_resupply_overrides(
                spec.get('consumables'),
                food_target_count=args.food_target_count,
                food_min_trigger_count=args.food_min_trigger_count,
            )
        except ValueError as exc:
            a.error(str(exc))
    start_lv=int(args.start_level if args.start_level is not None else spec.get('start_level',0))
    stop_lv=int(args.stop_level if args.stop_level is not None else spec.get('stop_level',0))
    if start_lv < 1 or stop_lv <= start_lv:
        a.error(f'invalid stage level band: {start_lv}→{stop_lv}')
    char_guid=str(args.char_guid or spec.get('char_guid') or '9')
    if args.action=='_worker':
        import agent_wow_rectangle_worker as worker
        worker.configure(args.value,args.plan,char_guid=char_guid)
        try:
            apply_runtime_options(spec, worker.P, args)
        except ValueError as exc:
            a.error(str(exc))
        worker.main()
        return
    win_py=os.environ.get('AGENT_WOW_WIN_PYTHON','/mnt/c/APP/Python/python.exe')
    db_gate=r'C:\APP\opencode\project\wow pure network\scripts\agent_wow_db_gate.py'
    db=json.loads(subprocess.check_output([win_py,'-B',db_gate,'--char-guid',char_guid],text=True,timeout=15))
    from agent_wow_stage_identity import stage_identity_blockers
    if str(db.get('char_guid')) != char_guid:
        a.error('DB snapshot belongs to a different character')
    if identity_errors := stage_identity_blockers(spec, db):
        a.error('; '.join(identity_errors))
    ps=subprocess.check_output(['ps','-eo','args'],text=True)
    min_hp=int(spec.get('min_start_health',1))
    min_dur=float(spec.get('min_durability_ratio',0.3))
    if (db['online'] or (int(db.get('flags') or 0) & ~0x20) or not (start_lv <= db['level'] < stop_lv)
        or db['health'] < min_hp or db['durability_ratio'] < min_dur
        or math.dist(db['position'], spec['base']['login_anchor']) > .1
        or 'agent-wow-cli' in ps or 'netprobe_idle.py _hold' in ps
        or 'leveling_rectangle.py _worker' in ps):
        a.error('role not safely offline at reviewed login anchor, or an owner is present')
    env=dict(os.environ,PYTHONPATH='scripts', AGENT_WOW_NAV_CORRIDOR_AB='1', AGENT_WOW_CLI=CLI,
             AGENT_WOW_LOCAL_REALM_ID='1', AGENT_WOW_LOCAL_REALM_ADDRESS='127.0.0.1:8085',
             AGENT_WOW_MMAPS=os.environ.get('AGENT_WOW_MMAPS','/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/mmaps'))
    trial=['--char-guid', char_guid]
    if args.stage_id is not None:
        trial.extend(['--stage-id', args.stage_id])
    if args.start_level is not None:
        trial.extend(['--start-level', str(args.start_level)])
    if args.stop_level is not None:
        trial.extend(['--stop-level', str(args.stop_level)])
    if args.field_seconds is not None:
        trial.extend(['--field-seconds', str(args.field_seconds)])
    if args.max_kills is not None:
        trial.extend(['--max-kills', str(args.max_kills)])
    if args.engage_on_contact_trial:
        trial.append('--engage-on-contact-trial')
    if args.contact_benchmark_10m:
        trial.append('--contact-benchmark-10m')
    if args.bounded_add_trial:
        trial.append('--bounded-add-trial')
    if args.skip_gray_mobs:
        trial.append('--skip-gray-mobs')
    if args.dynamic_patrol:
        trial.append('--dynamic-patrol')
    if args.patrol_min_spots is not None:
        trial.extend(['--patrol-min-spots', str(args.patrol_min_spots)])
    if args.spot_radius is not None:
        trial.extend(['--spot-radius', str(args.spot_radius)])
    if args.attack_radius is not None:
        trial.extend(['--attack-radius', str(args.attack_radius)])
    if args.spawn_memory_file is not None:
        trial.extend(['--spawn-memory-file', str(args.spawn_memory_file)])
    if args.warrior_combat:
        trial.append('--warrior-combat')
    if args.auto_loot:
        trial.append('--auto-loot')
    if args.no_auto_loot:
        trial.append('--no-auto-loot')
    if args.auto_town_service:
        trial.append('--auto-town-service')
    if args.no_auto_town_service:
        trial.append('--no-auto-town-service')
    if args.bag_full_policy is not None:
        trial.extend(['--bag-full-policy', str(args.bag_full_policy)])
    if args.no_in_session_resume:
        trial.append('--no-in-session-resume')
    if args.max_session_resumes is not None:
        trial.extend(['--max-session-resumes', str(args.max_session_resumes)])
    if args.no_bounds_expansion:
        trial.append('--no-bounds-expansion')
    if args.expand_all_bounds:
        trial.append('--expand-all-bounds')
    if args.bounds_expansion_dry_seconds is not None:
        trial.extend(['--bounds-expansion-dry-seconds', str(args.bounds_expansion_dry_seconds)])
    if args.enable_consumables:
        trial.append('--enable-consumables')
    if args.disable_consumables:
        trial.append('--disable-consumables')
    if args.food_target_count is not None:
        trial.extend(['--food-target-count', str(args.food_target_count)])
    if args.food_min_trigger_count is not None:
        trial.extend(['--food-min-trigger-count', str(args.food_min_trigger_count)])
    if args.no_stage_defaults:
        trial.append('--no-stage-defaults')
    p=subprocess.Popen([sys.executable,'-B',__file__,'_worker',str(args.plan),args.value,*trial], env=env,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    print(json.dumps(dict(run=args.value,pid=p.pid,char_guid=char_guid,db=db)))


if __name__=='__main__':
    main()
