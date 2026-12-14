"""Position estimation and bounded attack observation (no timeout auto-retry)."""
import math
import time

from agent_wow_combat_state_machine import (
    CombatSMConfig, CombatStateMachine, ObservationView,
    DECISION_ABORT_UNIT, DECISION_REQUEST_ESCAPE, DECISION_STOP_ATTACK,
    LOW_HEALTH_EXIT, TARGET_OUT_OF_RANGE, distance_confirmed_for)

# The decisions that mean "no further dispatch". The machine is the authority
# when enforcement is on; the fight ends and the recovery branch takes over.
VETO_DECISIONS = (DECISION_STOP_ATTACK, DECISION_REQUEST_ESCAPE,
                   DECISION_ABORT_UNIT)


def ongoing_melee_contact(state, target_guid, player_guid, now, distance, hits, attacker_check=None):
    from agent_wow_attackers import active_attackers
    return (distance <= 7 and state['self'].get('in_combat') is True
            and (attacker_check(state, target_guid) if attacker_check else
                 [o['guid'] for o in active_attackers(state, player_guid)] == [target_guid])
            and any(0 <= now-t <= 3000 for t in hits.values()))

# How an enforced veto is reported. These are the outcomes the rest of the
# project already understands, so the contract is not widened:
#   health_budget   - the character stopped fighting because it was hurt
#                     (the supervisor already holds defensively on it)
#   target_left_melee - the character stopped chasing a target that left
#   budget_exhausted - the machine gave up on the unit
ENFORCED_OUTCOME = {LOW_HEALTH_EXIT: 'health_budget',
                    TARGET_OUT_OF_RANGE: 'target_left_melee'}


def advisory_decision(me, target, distance, position_source, now,
                      machine=None, config=None,
                      escape_path_planned=False, start_sent=False):
    """Advisory consult of the recovery state machine (observation only).

    This never dispatches, rejects or reorders anything: it returns the
    machine's decision for the given observation so callers can record it in
    their evidence. Enforcement is a later, separate decision.
    """
    machine = machine or CombatStateMachine(
        config or CombatSMConfig(),
        target_guid=target.get('guid') if target else None,
        escape_path_planned=escape_path_planned, start_sent=start_sent)
    observation = ObservationView.from_mapping(
        me, now, target=target, distance=distance,
        distance_confirmed=distance_confirmed_for(position_source))
    return machine, machine.step(observation)


def estimated_position(obj, now_ms):
    motion=obj.get('server_motion')
    if not motion:
        return obj['movement']['position_xyzo'][:3], 'last object update'
    if motion.get('stopped'):
        return motion['start_xyz'], 'server stop'
    if motion.get('path_kind')!='linear' or motion.get('spline_flags',0)&(0x800|0x80000|0x200):
        return motion['start_xyz'], 'unsupported motion; start only'
    points=motion['path_xyz']
    lengths=[math.dist(a,b) for a,b in zip(points,points[1:])]
    elapsed=max(0,now_ms-motion['received_monotonic_ms'])
    fraction=min(1,elapsed/max(1,motion['duration_ms']))
    if fraction >= 1:
        return points[-1], 'linear endpoint estimate'
    remaining=sum(lengths)*fraction
    for a,b,length in zip(points,points[1:],lengths):
        if remaining<=length and length:
            return [x+(y-x)*remaining/length for x,y in zip(a,b)], 'linear receive-time estimate'
        remaining-=length
    return points[-1], 'linear endpoint estimate'


# The character's reach is 5 yards, but the position the controller compares
# against is EXTRAPOLATED and its error is the same order as that reach
# (2026-11-01 b18: the estimate said 5.11 yards and the attack never landed,
# while in b5_u1 the estimate said 8.3 yards and every hit landed). The
# threshold therefore needs a margin for the measurement error, otherwise the
# range check is unreliable exactly when it matters most.
#
# This only widens WHEN an attack may start. It does NOT make the controller
# follow a target that leaves: nothing is dispatched towards a fleeing target
# (the "a fleeing target is not chased" rule is unchanged), and the
# re-approach is off unless a caller explicitly asks for it.
MELEE_REACH_YARDS = 5.0
ATTACK_START_RANGE_YARDS = 7.0


def _snapshot_state(current):
    """Lightweight isolated snapshot without deep-copying append-only event/motion history."""
    from copy import deepcopy
    snap = dict(current)
    if 'self' in current:
        snap['self'] = deepcopy(current['self'])
    if 'visible_objects' in current:
        snap['visible_objects'] = deepcopy(current['visible_objects'])
    if 'event_log' in current:
        snap['event_log'] = list(current['event_log'])
    if 'errors' in current:
        snap['errors'] = list(current['errors'])
    if isinstance(current.get('transport_poll'), dict):
        snap['transport_poll'] = dict(current['transport_poll'])
    return snap


def fight(rpc, drain, target_guid, self_position, now_ms, budget=18,
          advisory=False, config=None, escape_path_planned=False, enforce=False,
          reapproach=None, max_reapproaches=3, chase_radius=25.0,
          target_position=None, refresh_target=None,
           start_range=ATTACK_START_RANGE_YARDS, range_override=None,
            contact_evidence=None, continuation=None, forced_exit=None,
             hard_budget=90, no_progress_seconds=15, finishing_check=None, attacker_check=None,
              on_combat_tick=None, first_start_times=None):
    """One bounded attack attempt against one target.

    ``target_position`` is a snapshot of the target's position. When it is
    given, the FIRST distance check uses it instead of re-estimating: the
    position estimate is extrapolated over time and moves between two
    measurements of the same instant (2026-11-01 b7_u1: the approach
    measured 0.16 yards and the fight measured more than 5, on the same
    coordinates, so the fight refused to start). One measurement, used twice.
    """
    rows=[];start=time.monotonic();deadline=start+budget;sent=False;outcome='budget_exhausted';last_angle=None
    precondition_detail=None
    advisor=CombatStateMachine(config or CombatSMConfig(),
                               target_guid=target_guid,
                               escape_path_planned=escape_path_planned) if advisory else None
    enforced=None
    reapproaches=0
    last_target_position=None
    phase_start=time.perf_counter()
    def mark(name):
        nonlocal phase_start
        if first_start_times is not None and not sent:
            tick=time.perf_counter()
            first_start_times[name]=round((tick-phase_start)*1000,3)
            phase_start=tick
    observed=drain()
    mark('first_drain_ms')
    event_cursor = max((e.get('sequence',0) for e in observed.get('event_log',[])), default=0)
    contact_hits = {}
    progress_at = start
    lowest_target_health = None
    try:
        while True:
            tick = time.monotonic()
            if continuation is None and tick >= deadline:
                break
            targets=[o for o in observed['visible_objects'] if o['guid']==target_guid]
            me=observed['self']
            if me['ghost'] or me['health']==0:outcome='self_dead';break
            if not targets:outcome='target_missing';break
            target=targets[0]
            if target['health']==0:outcome='target_dead';break
            if lowest_target_health is None or target['health'] < lowest_target_health:
                lowest_target_health = target['health']
                progress_at = tick
            if continuation is not None and tick >= deadline:
                reason = ('hard_budget' if tick-start >= hard_budget else
                          'no_progress' if tick-progress_at >= no_progress_seconds else None)
                continue_safe = reason is None and continuation(observed, target)
                if (not continue_safe and reason is None and finishing_check is not None):
                    continue_safe = finishing_check('continuation_unsafe', observed, target)
                if continue_safe:
                    deadline = tick + 1
                else:
                    outcome = reason or 'continuation_unsafe'
                    if forced_exit is not None:
                        forced_exit(outcome, observed)
                    break
            for event in observed.get('event_log',[]):
                sequence = event.get('sequence',0)
                if sequence <= event_cursor:
                    continue
                attack = event.get('attack') or {}
                if (event.get('kind') == 'attacker_state'
                        and attack.get('attacker_guid') == target_guid
                        and attack.get('target_guid') == me.get('guid')):
                    contact_hits[sequence] = now_ms()
            event_cursor = max(event_cursor, max((e.get('sequence',0)
                for e in observed.get('event_log',[])), default=0))
            contact_hits = {s:t for s,t in contact_hits.items() if 0 <= now_ms()-t <= 3000}
            if not sent:mark('event_checks_ms')
            if target['health']==0:outcome='target_dead';break
            if contact_evidence is not None and not sent:
                from agent_wow_attackers import active_attackers
                motion = target.get('server_motion') or {}
                now = now_ms()
                fail_reason = None
                if contact_evidence['target_guid'] != target_guid:
                    fail_reason = 'contact_guid_mismatch'
                elif now - contact_evidence['monotonic_ms'] > 500:
                    fail_reason = 'contact_age_exceeds_500ms'
                elif now < contact_evidence['monotonic_ms']:
                    fail_reason = 'contact_clock_backward'
                elif motion.get('source_sequence') != contact_evidence['motion_sequence']:
                    fail_reason = 'contact_motion_sequence_changed'
                elif (me.get('in_combat') is True and
                        not (attacker_check(observed, target_guid) if attacker_check else
                             [o['guid'] for o in active_attackers(observed, me['guid'])] == [target_guid])):
                    fail_reason = 'contact_attacker_mismatch'
                if fail_reason is not None:
                    precondition_detail = {
                        'reason': fail_reason,
                        'target_guid': target_guid,
                        'contact_guid': contact_evidence.get('target_guid'),
                        'now_ms': now,
                        'contact_monotonic_ms': contact_evidence.get('monotonic_ms'),
                        'contact_age_ms': now - contact_evidence['monotonic_ms'],
                        'expected_motion_sequence': contact_evidence.get('motion_sequence'),
                        'live_motion_sequence': motion.get('source_sequence'),
                        'in_combat': me.get('in_combat'),
                        'attackers': [o['guid'] for o in active_attackers(observed, me.get('guid'))],
                    }
                    outcome='preconditions_not_met';break
            if not sent:mark('contact_checks_ms')
            if refresh_target is not None:
                # The target object is replaced on every world-state update, so
                # a stored one keeps its old motion and the position estimate
                # extrapolates from a stale path (2026-11-01 b8_u1: two
                # measurements of the same instant differed by 8.4 yards).
                refreshed = refresh_target()
                if not sent:mark('refresh_ms')
                if refreshed is not None:
                    target = refreshed
                # Runtime refresh callbacks may consume a newer complete
                # state. Rebind self AND target from one snapshot, never mix
                # fresh target with the pre-callback self/event dictionary.
                owner=getattr(drain,'__self__',None)
                current=getattr(owner,'state',None)
                if current is not None:
                    observed=_snapshot_state(current)
                    if not sent:mark('snapshot_ms')
                    me=observed['self']
                    targets=[o for o in observed['visible_objects'] if o['guid']==target_guid]
                    if me.get('ghost') or me.get('health',0)<=0:outcome='self_dead';break
                    if not targets:outcome='target_missing';break
                    target=targets[0]
                    if target['health']==0:outcome='target_dead';break

            if target_position is not None and last_target_position is None:
                # The shared snapshot: one measurement, used by the approach
                # and by this check.
                tp = list(target_position[:3])
                source = 'shared snapshot'
            else:
                tp,source=estimated_position(target,now_ms())
            distance=math.dist(self_position[:3],tp)
            if last_target_position is None:
                last_target_position = list(tp[:3])
            angle=math.atan2(tp[1]-self_position[1],tp[0]-self_position[0])
            row={'elapsed_ms':round((time.monotonic()-start)*1000),'self_health':me['health'],'in_combat':me['in_combat'],'target_health':target['health'],'target_position_estimate':tp,'position_source':source,'distance_estimate':distance}
            rows.append(row)
            if advisor is not None:
                # Advisory only: recorded, never enforced this round.
                step=advisor.step(ObservationView.from_mapping(
                    me, time.monotonic(), target=target, distance=distance,
                    distance_confirmed=distance_confirmed_for(source),
                    target_max_health=target.get('max_health')))
                row['advisory_state']=step.state
                row['advisory_decision']=step.decision
                row['advisory_reasons']=list(step.reasons)
                if enforce and step.decision in VETO_DECISIONS:
                    # The machine vetoes further dispatch. The fight ends here
                    # and the recovery branch takes over; the attack that was
                    # already sent is stopped by the finally below.
                    row['enforced']=True
                    enforced={'decision':step.decision,'state':step.state,
                              'reasons':list(step.reasons)}
                    outcome=ENFORCED_OUTCOME.get(step.state,'budget_exhausted')
                    break

            # A completed roaming spline can still extrapolate past the
            # player just after both sides have landed melee hits. Continuing
            # an existing stationary attack is distinct from authorizing a
            # new attack or chasing. Require recent directed server evidence,
            # a unique attacker and the existing seven-yard continuation cap.
            contact_continues = sent and ongoing_melee_contact(
                 observed, target_guid, me.get('guid'), now_ms(), distance, contact_hits, attacker_check)
            row['ongoing_melee_contact'] = contact_continues
            if sent and distance > start_range and not contact_continues:
                # The target left the range the attack can reach. Nothing is
                # dispatched towards it: a fleeing target is not chased.
                # The optional re-approach exists for callers that ask for it
                # explicitly; the production path does not (2026-11-01: the
                # project chose the variant that does not change the contract,
                # so chasing stays off).
                if (reapproach is not None and reapproaches < max_reapproaches
                        and distance <= chase_radius):
                    reapproaches += 1
                    result = reapproach()
                    if result and result.get('moved'):
                        # The reference moves with the character: the distance
                        # is measured from where the character is now.
                        reference = result.get('reference') or reference
                        self_position = reference
                        last_target_position = list(tp[:3])
                        row['reapproach'] = {'attempt': reapproaches,
                                             'target_distance': round(distance, 2)}
                        time.sleep(.2)
                        observed = drain()
                        continue
                outcome = 'target_left_melee'
                if forced_exit is not None and me.get('in_combat') is True:
                    forced_exit(outcome, observed)
                break
            # Face continues while the game executes the attack timer.
            if last_angle is None or abs((angle-last_angle+math.pi)%(2*math.pi)-math.pi)>.12:
                if not sent:mark('position_checks_ms')
                row['face']=rpc('bridge.face',{'angle':angle})
                if not sent:mark('face_rpc_ms')
                if 'error' in row['face']:outcome='face_rejected';break
                last_angle=angle
            if not sent:
                # The range check may use a NAV-VERIFIED distance instead of
                # the raw estimate: the estimate of a roaming target moved
                # between 9.5, 9.62 and 2.43 yards within a few seconds
                # (2026-11-01 b21_u1), so gating on it is unreliable. The
                # nav-verified distance is the target's position on the
                # walkable surface, which is what "in reach" means.
                check = distance if range_override is None else max(distance, range_override)
                if me['health']<50 and me['in_combat'] is not True:
                    precondition_detail = {
                        'reason': 'prestart_low_health_out_of_combat',
                        'health': me['health'],
                        'in_combat': me['in_combat'],
                        'distance': distance,
                        'range_override': range_override,
                        'check': check,
                        'start_range': start_range,
                    }
                    outcome='preconditions_not_met';break
                if check>start_range:
                    precondition_detail = {
                        'reason': 'prestart_range_exceeds_start_range',
                        'health': me['health'],
                        'in_combat': me['in_combat'],
                        'distance': distance,
                        'range_override': range_override,
                        'check': check,
                        'start_range': start_range,
                        'position_source': source,
                        'target_position': tp,
                        'self_position': list(self_position[:3]),
                    }
                    outcome='preconditions_not_met';break
                row['start']=rpc('bridge.start_attack',{'guid':target_guid})
                if 'error' in row['start']:outcome='start_rejected';break
                sent=True
                if me['health']<25:outcome='health_budget';break
            if sent and on_combat_tick is not None:
                on_combat_tick(observed, target, distance)
            # The pause belongs to EVERY iteration, not only the one that
            # starts the attack: leaving it inside the "not sent" branch made
            # the loop spin at full speed once the attack was away
            # (2026-11-01 b23: 3.6 million rows in one fight).
            time.sleep(.2);observed=drain()

    finally:
        stop=rpc('bridge.stop_attack',{})
    observed=drain()
    phase={'outcome':outcome,'start_sent_once':sent,'observations':rows,'stop':stop}
    if precondition_detail is not None:
        phase['precondition_detail']=precondition_detail
    if advisor is not None:
        phase['advisory_final_state']=advisor.state_name()
    if enforced is not None:
        phase['enforced']=enforced
    return phase,observed
