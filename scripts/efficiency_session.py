"""Thirty-minute same-session baseline; no fixed respawn sleeps or per-kill login."""
import argparse
import json
import math
import signal
import time
from contextlib import nullcontext
from functools import wraps
from agent_wow_activity import ActivityRecorder
from pathlib import Path

from agent_wow_session import PureNetworkBackend
from agent_wow_exit_recovery import finish_session, resolve_combat_before_exit
from agent_wow_combat_control import estimated_position
from agent_wow_travel import prepare_return, travel
from agent_wow_attackers import active_attackers, planned_attacker

ROOT = Path(__file__).resolve().parents[1]


def record_recovery(function):
    @wraps(function)
    def wrapped(backend, *args, **kwargs):
        activity = getattr(backend, 'activity', None)
        with (activity.phase('mission_recovery') if isinstance(activity, ActivityRecorder) else nullcontext()):
            return function(backend, *args, **kwargs)
    return wrapped


@record_recovery
def resume_ready(backend, report, save, reason, *, sleep=time.sleep):
    """Recover in the owned session; this function never logs out or closes it."""
    record = {'reason': reason, 'started_at': time.time(), 'attempts': []}
    report.setdefault('recoveries', []).append(record)
    while True:
        state = backend.drain()
        me = state['self']
        if me.get('ghost') or (me.get('health') is not None and me['health'] <= 0):
            raise RuntimeError('dead/ghost requires separate game recovery')
        if me.get('in_combat') is False and me.get('health') == me.get('max_health') and me.get('health', 0) > 0:
            # Use the shared multi-sample confirmation, including transport freshness.
            recovery = resolve_combat_before_exit(backend, finish_budget_seconds=0)
            record['attempts'].append(recovery_evidence(recovery))
            if recovery['combat_cleared']:
                record.update(resumed=True, finished_at=time.time())
                backend.target = None
                save()
                return backend.drain()
        elif me.get('in_combat') is not False:
            recovery = resolve_combat_before_exit(backend, budget_seconds=120,
                                                   passive_seconds=0, finish_budget_seconds=0)
            record['attempts'].append(recovery_evidence(recovery))
        save()
        sleep(.5)


def recovery_evidence(recovery):
    """Retain movement acceptance and landing, without Observation objects."""
    evidence = {k:v for k,v in recovery.items() if k not in ('final','retreat','fallback')}
    for key in ('retreat','fallback'):
        value = recovery.get(key)
        if isinstance(value, dict):
            evidence[key] = {k:v for k,v in value.items() if k != 'final'}
    return evidence


def goal_reached(state, stop_level):
    return stop_level is not None and state['self'].get('level', 0) >= stop_level


def save_report(path, report, *, sleep=time.sleep):
    """Retry transient Windows sharing conflicts without interrupting recovery."""
    temporary = path.with_suffix('.json.tmp')
    payload = json.dumps(report, indent=2)
    for attempt in range(6):
        try:
            temporary.write_text(payload, encoding='utf-8')
            temporary.replace(path)
            return True
        except PermissionError as exc:
            report['report_save_error'] = {'type':'PermissionError','attempt':attempt+1,
                                           'at':time.time()}
            sleep(.05*(attempt+1))
    return False


def isolated_candidate(state, candidate, now_ms, radius=0, center=None, area_radius=0):
    """Conservative live creature separation; never grants defensive authority."""
    position = estimated_position(candidate, now_ms)[0][:3]
    if center is not None and area_radius > 0 and math.dist(position, center) > area_radius:
        return False
    if radius <= 0:
        return True
    return not any(o.get('guid') != candidate['guid'] and o.get('type_id') == 3
                   and o.get('health',0)>0 and o.get('level',0)>=7
                   and o.get('movement')
                   and math.dist(position,estimated_position(o,now_ms)[0][:3])<radius
                   for o in state.get('visible_objects',[]))


def return_to_goal(backend, report, destination, save, *, attempts=3):
    """A cleared retreat is not arrival: resume from its actual submitted end."""
    report['destination'] = list(destination)
    for _ in range(attempts):
        resume_ready(backend, report, save, 'return leg readiness')
        leg = {}
        report.setdefault('attempts', []).append(leg)
        travel(backend, report=leg, goal=destination, legs=80, radius=20, stop_distance=3)
        save()
        if (leg.get('travel') or {}).get('reached_goal_area') is True:
            report['reached_goal_area'] = True
            return True
        failures = [r.get('failure') or r.get('reason', '')
                    for r in (leg.get('travel') or {}).get('legs', [])]
        if any('fresh login position required' in str(reason) for reason in failures):
            break  # Transport position lost: do not repeat movement in this session.
    report.update(reached_goal_area=False, requires_route_reconciliation=True)
    return False


def player_progress(state):
    me = state['self']
    guid = me.get('guid')
    fields = {}
    for event in state['event_log']:
        if guid is not None and str(event.get('guid')) == str(guid):
            for key in ('634', '635'):
                if key in event.get('fields', {}):
                    fields[key] = event['fields'][key]
    return {'level': me['level'], 'xp': fields.get('634'),
            'next_xp': fields.get('635'), 'health': me['health'],
            'max_health': me['max_health'], 'in_combat': me['in_combat'],
             'ghost': me['ghost']}


def planned_for_rules(state, guid, rules):
    for entry,(minimum,maximum) in rules.items():
        target=planned_attacker(state,guid,entry,max(1,minimum-1),maximum)
        if target is not None:return target
    return None


def reconcile_selection(backend, selected, entry, minimum, maximum, rules=None):
    """Navigation is not an atomic selection: rebind only from attack events."""
    state = backend.drain()
    if state['self'].get('in_combat') is True:
        selected = (planned_for_rules(state,backend.self_guid,rules) if rules else
                    planned_attacker(state, backend.self_guid, entry, minimum, maximum))
        if selected is None:
            raise RuntimeError('contact changed during planning; recovery required')
    else:
        selected = next((o for o in state['visible_objects']
                         if o['guid'] == selected['guid'] and o.get('health', 0) > 0), None)
        if selected is None:
            raise RuntimeError('selected target disappeared during planning')
    backend.target = selected
    return selected, state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--seconds', type=float, default=1800)
    parser.add_argument('--entry', type=int, default=3102)
    parser.add_argument('--min-level', type=int, default=1)
    parser.add_argument('--max-level', type=int, default=4)
    parser.add_argument('--stop-level', type=int)
    parser.add_argument('--hunt-goal', type=float, nargs=3)
    parser.add_argument('--return-goal', type=float, nargs=3)
    parser.add_argument('--hunt-stop-distance', type=float, default=30)
    parser.add_argument('--max-target-wait', type=float, default=60)
    parser.add_argument('--patrol-plan', type=Path)
    parser.add_argument('--escape-anchor', type=float, nargs=3, action='append', default=[])
    parser.add_argument('--return-relative', action='store_true')
    parser.add_argument('--battle-shout', action='store_true')
    parser.add_argument('--outbound-corridor', type=Path)
    parser.add_argument('--loot', action='store_true', help='Loot confirmed kills for normal funds and upgrades')
    parser.add_argument('--enforce-state-machine', action='store_true',
                        help='Use shared combat health/recovery vetoes; observations remain available')
    parser.add_argument('--isolation-radius', type=float, default=0)
    parser.add_argument('--hunt-area-radius', type=float, default=0)
    parser.add_argument('--extra-target', action='append', default=[], metavar='ENTRY:MIN:MAX')
    parser.add_argument('--patrol-idle-seconds', type=float, default=8.0,
                        help='Wait this long without an eligible target before moving')
    parser.add_argument('--no-return', action='store_true',
                        help='End the session where the character stands instead of walking home')
    parser.add_argument('--selection-nav-limit', type=int, default=3,
                        help='Bound expensive candidate planning per loop; never relax range or escape gates')
    args = parser.parse_args()
    if args.selection_nav_limit < 1 or args.patrol_idle_seconds < 0:
        parser.error('invalid selection budget or idle seconds')
    rules={args.entry:(args.min_level,args.max_level)}
    for spec in args.extra_target:
        entry,minimum,maximum=map(int,spec.split(':'))
        if not 1<=minimum<=maximum:parser.error('invalid target level range')
        rules[entry]=(minimum,maximum)
    if (not args.run_id.replace('_', '').isalnum() or args.seconds <= 0
            or not 1 <= args.min_level <= args.max_level):
        parser.error('invalid run or duration')
    folder = ROOT / 'results/pure_network'
    path = folder / f'efficiency_{args.run_id}.json'
    if list(folder.glob(f'*{args.run_id}*')):
        raise SystemExit('run artifacts exist')
    backend = PureNetworkBackend(args.run_id, enforce=args.enforce_state_machine,
                                 advisory=args.enforce_state_machine)
    backend.escape_safe_anchors = args.escape_anchor
    report = {'run_id': args.run_id, 'scope': 'single session timed leveling',
              'entry': args.entry, 'min_target_level': args.min_level,
              'max_target_level': args.max_level, 'stop_level': args.stop_level,
              'preparation_started_at': time.time(),
              'requested_seconds': args.seconds, 'status': 'preparing', 'actions': [],
              'timings': {'setup': 0, 'selection': 0, 'fight_and_approach': 0,
                          'recovery_wait': 0, 'target_wait': 0, 'teardown': 0},
              'kills': 0, 'minimum_health': None, 'skip_loot': not args.loot}
    stop_requested = []
    previous_interrupt = signal.getsignal(signal.SIGINT)
    def request_safe_stop(signum, frame):
        stop_requested.append(time.time())
    signal.signal(signal.SIGINT, request_safe_stop)
    began = time.monotonic()
    patrol_plan = json.loads(args.patrol_plan.read_text()) if args.patrol_plan else {}
    patrol = (patrol_plan.get('legs') or patrol_plan.get('points', [])[1:]) if isinstance(patrol_plan, dict) else patrol_plan
    patrol = patrol or []
    patrol_index = 0
    empty_patrol_stops = 0
    def save(data=None):
        activity = getattr(backend, 'activity', None)
        if activity is not None:
            report['exclusive_activity_seconds'] = activity.snapshot()
            wall = time.monotonic()-began
            covered = sum(report['exclusive_activity_seconds'].values())
            report['time_accounting'] = {'wall_seconds':wall, 'classified_seconds':covered,
                                         'unclassified_or_inflight_seconds':max(0.0,wall-covered),
                                         'boundary':'Current in-flight parent phases finalize on return; '
                                                    'exclusive counters never add child time twice.'}
        heartbeat = {'run_id':args.run_id, 'sampled_at':time.time(),
                     'status':report.get('status'), 'current':report.get('current'),
                     'kills':report.get('kills'), 'selection_work':report.get('selection_work'),
                     'time_accounting':report.get('time_accounting'),
                     'exclusive_activity_seconds':report.get('exclusive_activity_seconds'),
                     'loot_blocked':report.get('loot_blocked',False)}
        save_report(path.with_name(path.stem+'_heartbeat.json'), heartbeat)
        with (activity.phase('report_write') if activity is not None else nullcontext()):
            written = save_report(path,report)
        if not written:
            stop_requested.append(time.time())
    # Every drain, including recovery/travel samples, contributes to the minimum.
    original_drain = backend.drain
    if args.battle_shout:
        from warrior_shout import BattleShout
        backend.battle_shout = BattleShout(backend)
        report['battle_shout'] = backend.battle_shout.records
    def tracked_drain(*a, **kw):
        state = original_drain(*a, **kw)
        hp = state.get('self', {}).get('health')
        if hp is not None:
            old = report['minimum_health']
            report['minimum_health'] = hp if old is None else min(old, hp)
        if args.battle_shout:
            backend.battle_shout.update(state)
            if state.get('self', {}).get('in_combat') is True and not goal_reached(state, args.stop_level):
                backend.battle_shout.tick(state)
        return state
    backend.drain = tracked_drain
    try:
        backend.open()
        # Explicit bounded budget for this 30-minute experiment. Existing
        # short-unit default remains unchanged; never discard packet history.
        backend.incremental.max_packets = 100000
        state = backend.drain()
        report['initial'] = player_progress(state)
        outbound_corridor = None
        if args.hunt_goal:
            me = state['self']
            if me['in_combat'] is not False or me['ghost'] or me['health'] < me['max_health']:
                state = resume_ready(backend, report, save, 'login unsafe departure')
            report['outbound'] = {}
            def handoff(state):
                # On the road any single bound aggressor is a defensive fight:
                # the hunt level rules do not apply to a travel interruption.
                attackers = active_attackers(state, backend.self_guid)
                if len(attackers) != 1 or not getattr(backend, 'travel_return_route', None):
                    return False
                backend.target = attackers[0]
                return True
            outbound_corridor = (json.loads(args.outbound_corridor.read_text())['path']
                        if args.outbound_corridor else None)
            reached = False
            for attempt in range(6):
                report.setdefault('outbound_attempts',[]).append({'attempt':attempt})
                result = travel(backend, report=report['outbound'], goal=args.hunt_goal,
                                legs=260, radius=20, stop_distance=args.hunt_stop_distance,
                                combat_handoff=handoff, validated_corridor=outbound_corridor,
                                progress=save)
                if result['reached_goal_area']:
                    reached = True
                    break
                if report['outbound'].get('combat_handoff'):
                    # Fight the road aggressor where it stands. Escaping here
                    # retreats along the outbound corridor, and the character
                    # then walks the same stretch again (2026-11-13 j1).
                    target = dict(backend.target or {})
                    result = backend._do_fight({'budget': 45, 'engage_timeout': 1,
                                               'attack_attempts': 1}, 75)
                    report.setdefault('outbound_fights', []).append(
                        {'guid': target.get('guid'), 'entry': target.get('entry'),
                         'level': target.get('level'), 'outcome': result.get('outcome')})
                    save()
                    if result.get('outcome') == 'target_dead':
                        continue
                    resume_ready(backend, report, save, 'outbound fight unresolved')
                    continue
                # The road is not empty: contact on the way is a recovery
                # event, not the end of the mission (2026-11-12 h4/h5).
                legs = (report['outbound'].get('travel') or {}).get('legs') or []
                stopped = (legs[-1].get('stopped') if legs else '') or ''
                if stopped.startswith('combat engaged'):
                    resume_ready(backend, report, save, 'outbound interrupted by contact')
                    continue
                break
            if not reached and not report['outbound'].get('combat_handoff'):
                raise RuntimeError('hunt area not reached; no timed combat started')
            state = backend.drain()
        report['timed_initial'] = player_progress(state)
        report['timings']['setup'] = time.monotonic() - began
        started = time.monotonic()
        deadline = started + args.seconds
        report.update(status='running', started_at=time.time(), session_id=backend.session_id)
        rejected = set()
        rejection_expires = {}
        idle_since = None
        while time.monotonic() < deadline:
            state = backend.drain()
            me = state['self']
            report['current'] = player_progress(state)
            report['experiment_elapsed'] = time.monotonic() - started
            if stop_requested:
                report.update(status='operator_requested_safe_stop', stop_requested_at=stop_requested[0])
                break
            if goal_reached(state, args.stop_level):
                report['status'] = 'target_level_reached'
                break
            if args.battle_shout:
                backend.battle_shout.tick(state)
            hp = me.get('health')
            if hp is not None:
                report['minimum_health'] = min(report['minimum_health'] or hp, hp)
            engaged = planned_for_rules(state,backend.self_guid,rules)
            if (hp is None or hp <= 0 or me['ghost']
                    or (me['in_combat'] is not False and engaged is None)):
                resume_ready(backend, report, save, 'life/combat state requires recovery')
                continue
            if engaged is not None and hp < me['max_health'] * .75:
                resume_ready(backend, report, save, 'low health before defensive contact')
                continue
            if hp < me['max_health'] and engaged is None:
                tick = time.monotonic()
                with backend.activity.phase('rest_sleep'):
                    time.sleep(.5)
                report['timings']['recovery_wait'] += time.monotonic() - tick
                report['current'] = player_progress(state)
                save()
                continue
            if (engaged is None and args.hunt_goal and args.hunt_area_radius>0
                    and math.dist((backend.submitted_position or backend.observed_position)[:3],
                                  args.hunt_goal)>args.hunt_area_radius):
                move_report={}
                report.setdefault('hunt_reentries',[]).append(move_report)
                def reentry_handoff(snapshot):
                    target = planned_for_rules(snapshot,backend.self_guid,rules)
                    if target is None or not getattr(backend,'travel_return_route',None):
                        return False
                    backend.target=target
                    return True
                travel(backend,report=move_report,goal=args.hunt_goal,legs=160,radius=20,
                       stop_distance=min(12,args.hunt_area_radius/2),combat_handoff=reentry_handoff,
                       validated_corridor=outbound_corridor)
                if (not move_report.get('travel',{}).get('reached_goal_area')
                        and not move_report.get('combat_handoff')):
                    # The patrol legs walk back into the area by themselves, so a
                    # failed re-entry is an event, not the end of the mission
                    # (2026-11-13 j2).
                    report['hunt_reentry_incomplete']=report.get('hunt_reentry_incomplete',0)+1
                    save()
                    idle_since=None
                    continue
                idle_since=None
                save()
                continue
            tick = time.monotonic()
            for guid, expiry in list(rejection_expires.items()):
                if tick >= expiry:
                    rejected.discard(guid)
                    del rejection_expires[guid]
            here = list((backend.submitted_position or backend.observed_position)[:3])
            candidates = [o for o in state['visible_objects'] if o.get('entry') in rules
                           and o.get('health', 0) > 0
                            and rules[o['entry']][0] <= o.get('level', 0) <= rules[o['entry']][1]
                           and o['guid'] not in rejected
                           and isolated_candidate(state,o,backend.stream_now(),args.isolation_radius,
                                                   args.hunt_goal,args.hunt_area_radius)]
            candidates.sort(key=lambda o: math.dist(
                here, estimated_position(o, backend.stream_now())[0][:3]))
            selected = None
            selection_stats = {'visible':len(state['visible_objects']), 'eligible':len(candidates),
                               'too_far':0, 'nav_rejected':0, 'nav_queries':0, 'budget_exhausted':False}
            if engaged is not None:
                candidates = [engaged]
            for candidate in candidates:
                if engaged is not None:
                    selected = candidate
                    break
                position = estimated_position(candidate, backend.stream_now())[0][:3]
                if math.dist(here, position) > 45:
                    selection_stats['too_far'] += 1
                    continue
                if selection_stats['nav_queries'] >= args.selection_nav_limit:
                    selection_stats['budget_exhausted'] = True
                    break
                selection_stats['nav_queries'] += 1
                try:
                    with backend.activity.phase('selection_route_precheck'):
                        raw = backend._nav(here, position)
                        points = backend._densify(raw, here, slope_tolerance=.7)
                        _, reverse = prepare_return(backend, [here], points)
                except RuntimeError:
                    selection_stats['nav_rejected'] += 1
                    rejected.add(candidate['guid'])
                    rejection_expires[candidate['guid']] = time.monotonic() + 15
                    continue
                selected = candidate
                break
            report['timings']['selection'] += time.monotonic() - tick
            report['selection_work'] = selection_stats
            if selected is None:
                if idle_since is None:
                    idle_since = time.monotonic()
                report['selection_diagnostics'] = {
                    'eligible_visible': len(candidates), 'temporarily_rejected': len(rejected),
                    'continuous_wait_seconds': time.monotonic()-idle_since,
                    'visible_scorp_levels': [o.get('level') for o in state['visible_objects']
                                            if o.get('entry') == args.entry and o.get('health',0)>0]}
                # Invalid or distant candidates are not "waiting for respawn".
                # Move after one observation interval instead of sleeping a full
                # configured dwell when visible supply cannot be used here.
                idle_limit = min(args.patrol_idle_seconds, 2.0) if (
                    selection_stats['nav_rejected'] or selection_stats['too_far']) else min(args.patrol_idle_seconds, 8.0)
                if patrol and time.monotonic()-idle_since >= idle_limit:
                    if empty_patrol_stops >= len(patrol):
                        report['patrol_empty_circuits'] = report.get('patrol_empty_circuits', 0) + 1
                        empty_patrol_stops = 0
                    step = patrol[patrol_index % len(patrol)]
                    patrol_index += 1
                    empty_patrol_stops += 1
                    destination = step['destination'] if isinstance(step, dict) else step
                    corridor = None
                    if isinstance(step, dict) and step.get('corridor'):
                        corridor = json.loads((ROOT / step['corridor']).read_text(encoding='utf-8'))['path']
                    elif isinstance(step, dict) and step.get('path'):
                        corridor = step['path']
                    move_report = {'destination':destination}
                    report.setdefault('patrol_moves',[]).append(move_report)
                    def patrol_handoff(snapshot):
                        return planned_for_rules(snapshot,backend.self_guid,rules) is not None
                    travel(backend,report=move_report,goal=destination,legs=120,radius=20,
                           stop_distance=18,combat_handoff=patrol_handoff,
                           validated_corridor=corridor,progress=save)
                    idle_since = None
                    save()
                    if (not move_report.get('combat_handoff')
                            and not move_report['travel']['reached_goal_area']):
                        resume_ready(backend, report, save, 'patrol leg incomplete')
                    continue
                if time.monotonic() - idle_since >= args.max_target_wait:
                    resume_ready(backend, report, save, 'target wait expired; reassess same mission')
                    idle_since = None
                    continue
                tick = time.monotonic()
                with backend.activity.phase('target_wait_sleep'):
                    time.sleep(1)
                report['timings']['target_wait'] += time.monotonic() - tick
                report['current'] = player_progress(state)
                save()
                continue
            idle_since = None
            empty_patrol_stops = 0
            try:
                selected, state = reconcile_selection(backend, selected, args.entry,
                                                      max(1, args.min_level-1), args.max_level,rules=rules)
            except RuntimeError as exc:
                resume_ready(backend, report, save, str(exc))
                continue
            engaged = selected if state['self'].get('in_combat') is True else None
            backend.target = selected
            if engaged is None:
                # A short approach is not a retreat. Ask the shared escape
                # planner for a fresh full-length route for this target.
                # Retain the actually walked reverse corridor until a fresh
                # full escape route has replaced it. Clearing it destroys the
                # recovery fallback precisely when navigation fails.
                backend._escape_route = None
                backend._escape_route_target = None
                escape = backend.escape_route(refresh=True)
                if not escape or not escape.get('points'):
                    # The shared planner has a fallback chain (fresh route,
                    # then the prevalidated reversed corridor). Use it instead
                    # of abandoning the target: giving up here is what left a
                    # fight unresolved and killed the character on 2026-11-14.
                    from agent_wow_exit_recovery import _plan_escape_route
                    escape = _plan_escape_route(backend)
                if not escape or not escape.get('points'):
                    rejected.add(selected['guid'])
                    rejection_expires[selected['guid']] = time.monotonic() + 30
                    resume_ready(backend, report, save, 'no full escape route')
                    continue
                backend.travel_return_route = escape
            backend.start_position = here
            # Selection/nav may have taken seconds. Drain before using its
            # target: a different creature can have engaged during planning.
            try:
                selected, state = reconcile_selection(backend, selected, args.entry,
                                                      max(1, args.min_level-1), args.max_level,rules=rules)
            except RuntimeError as exc:
                resume_ready(backend, report, save, str(exc))
                continue
            if goal_reached(state, args.stop_level):
                report['status'] = 'target_level_reached'
                break
            if state['self'].get('in_combat') is False and not isolated_candidate(
                    state,selected,backend.stream_now(),args.isolation_radius,
                    args.hunt_goal,args.hunt_area_radius):
                rejected.add(selected['guid'])
                rejection_expires[selected['guid']] = time.monotonic()+30
                continue
            before = player_progress(state)
            tick = time.monotonic()
            result = backend._do_fight({'budget': min(45, max(1, deadline-time.monotonic())),
                                         'engage_timeout': 1, 'attack_attempts': 1}, 75)
            elapsed = time.monotonic() - tick
            report['timings']['fight_and_approach'] += elapsed
            rows = (result.get('phase') or {}).get('observations') or []
            for row in rows:
                if row.get('self_health') is not None:
                    report['minimum_health'] = min(report['minimum_health'] or row['self_health'],
                                                   row['self_health'])
            state = backend.drain()
            after = player_progress(state)
            report['actions'].append({'guid': selected['guid'], 'entry': selected['entry'],
                'level': selected['level'], 'outcome': result.get('outcome'),
                'before': before, 'after': after, 'seconds': elapsed,
                 'start_sent': (result.get('phase') or {}).get('start_sent_once')})
            report['actions'][-1].update({k: result.get(k) for k in (
                'approach', 'attempts', 'reference_position', 'precondition_recovery')})
            report['actions'][-1]['fight_observations'] = rows
            report['current'] = after
            report['experiment_elapsed'] = time.monotonic() - started
            if result.get('outcome') != 'target_dead':
                save()
                if (result.get('outcome') == 'target_left_melee'
                        and after['in_combat'] is False and not after['ghost']
                        and after['health'] > 0):
                    rejected.add(selected['guid'])
                    continue  # Never chase; select a different independent target.
                rejected.add(selected['guid'])
                rejection_expires[selected['guid']] = time.monotonic() + 30
                if after['in_combat'] is not False or after['health'] < after['max_health']:
                    resume_ready(backend, report, save, 'combat outcome unresolved')
                continue
            report['kills'] += 1
            category = 'self_defense' if engaged is not None else 'active'
            counter = f'{category}_entry_{selected.get("entry")}_level_{selected["level"]}'
            counts = report.setdefault('kill_counts', {})
            counts[counter] = counts.get(counter, 0) + 1
            if args.loot and after['in_combat'] is False and not after['ghost'] and after['health'] > 0:
                if not report.get('loot_blocked'):
                    report['actions'][-1]['loot'] = backend._do_loot({}, 30)
                    inventory_full = any(e.get('kind')=='inventory_failure'
                                         and e.get('inventory_error_code')==50
                                         for e in backend.state.get('event_log',[]))
                    if inventory_full:
                        # A full bag costs loot, not experience: keep hunting and
                        # stop picking up (2026-11-13).
                        report['loot_blocked']=True
                        report['loot_blocked_at']=time.time()
                save()
            save()
        if report['status'] == 'running':
            report['status'] = 'duration_completed'
        report['experiment_elapsed'] = time.monotonic() - started
        report['final_before_logout'] = player_progress(backend.drain())
    except KeyboardInterrupt:
        report.update(status='operator_requested_safe_stop')
    except Exception as exc:
        report.update(status='stopped_for_reconciliation', error=f'{type(exc).__name__}: {exc}')
    finally:
        tick = time.monotonic()
        if (args.return_goal or args.return_relative) and backend.session_id and not args.no_return:
            try:
                resume_ready(backend, report, save, 'final departure readiness')
                me = backend.drain()['self']
                if me['in_combat'] is False and not me['ghost'] and me['health'] > 0:
                    destination = args.return_goal
                    if args.return_relative:
                        here = list((backend.submitted_position or backend.observed_position)[:3])
                        history = getattr(backend, 'relative_safe_history', [])
                        destination = next((r['position'] for r in reversed(history)
                                            if time.time()-r['sampled_at'] <= 900
                                            and 20 <= math.dist(here,r['position']) <= 80), None)
                        if destination is None:
                            raise RuntimeError('no recent relative return point; explicit reconciliation required')
                    report['return'] = {}
                    report['return']['destination_semantics'] = 'recent observed clear endpoint' if args.return_relative else 'explicit goal'
                    if not return_to_goal(backend, report['return'], destination, save):
                        report['return_error'] = 'return endpoint not reached; route reconciliation required'
                    save()
            except Exception as exc:
                report['return_error'] = f'{type(exc).__name__}: {exc}'
        finish_session(backend, report=report, hold_ownership=True, checkpoint=save,
                       finish_budget_seconds=0 if report.get('status') == 'target_level_reached' else 20)
        report['timings']['teardown'] = time.monotonic() - tick
        report['total_seconds'] = time.monotonic() - began
        report['finished_at'] = time.time()
        save()
        signal.signal(signal.SIGINT, previous_interrupt)


if __name__ == '__main__':
    main()
