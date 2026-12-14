"""Single opt-in fight at the recorded Jadefire South three-mob camp."""
import math
import time

from agent_wow_attackers import active_attackers, directed_attacker_ids
from agent_wow_bow_pull import SHOOT, shot_evidence
from agent_wow_combat_control import estimated_position, fight
from agent_wow_combat_outcome import CombatOutcome
from agent_wow_field_guard import assess
from agent_wow_town_service import ARROW_ENTRY, arrow_count
from efficiency_session import player_progress


STAGE = '54_56_felwood_jadefire_run'
FIRING_POINT = [6543.0, -807.0, 474.45496]
CAMP = (({7107, 7108}, [6569.07, -806.169, 475.794], 8),
        ({7107, 7108}, [6581.09, -804.007, 474.841], 4),
        ({7111}, [6577.28, -798.177, 475.037], 5))


def full_idle(state, guid):
    me = state['self']
    return (bool(me.get('max_health')) and me.get('health') == me['max_health']
            and me.get('in_combat') is False and not me.get('ghost')
            and not directed_attacker_ids(state, guid) and caught_up(state))


def caught_up(state):
    return state.get('transport_poll', {}).get('caught_up') is True and not state.get('errors')


def camp_units(state, here, now, rows):
    if math.dist(here, FIRING_POINT) > 2:
        return None
    chosen = []
    for entries, center, radius in CAMP:
        matched = []
        for unit in state['visible_objects']:
            if (unit.get('entry') not in entries or unit.get('type_id') != 3
                    or not unit.get('movement') or unit.get('in_combat')
                    or unit.get('health', 0) <= 0 or not unit.get('max_health')
                    or unit['health'] != unit['max_health']
                    or unit.get('rank', rows.get(unit['entry'], {}).get('rank')) != 0
                    or not 52 <= unit.get('level', 0) <= 54):
                continue
            pos = estimated_position(unit, now)[0]
            if math.dist(pos, center) <= radius:
                matched.append((unit, pos))
        if len(matched) != 1 or any(matched[0][0]['guid'] == item[0]['guid'] for item in chosen):
            return None
        chosen.append(matched[0])
    pos = chosen[0][1]
    if not 9 <= math.dist(pos, here) <= 30 or abs(pos[2] - here[2]) > 5:
        return None
    if any(math.dist(pos, item[1]) > 13.5 for item in chosen[1:]):
        return None
    return chosen


def stop_reason(state, guid, pack, floor_ratio):
    me = state['self']
    if me.get('ghost') or me['health'] <= 0:
        return 'death'
    if not caught_up(state):
        return 'transport_unknown'
    if floor_ratio > 0 and me['health'] <= me['max_health'] * floor_ratio:
        return 'retreat_hp_floor'
    ids = directed_attacker_ids(state, guid)
    if ids - pack:
        return 'unexpected_attacker'
    if ids != {unit['guid'] for unit in active_attackers(state, guid)}:
        return 'unresolved_attacker'
    return None


class TrialStop(Exception):
    pass


def burst_melee_count(state, here, target, now, gid, pack, hostile):
    """Two close, front-facing melee adds and no extraneous hostile in splash range."""
    facing = estimated_position(target, now)[0]
    fx, fy = facing[0] - here[0], facing[1] - here[1]
    if math.hypot(fx, fy) < .1:
        return 0
    ids = directed_attacker_ids(state, gid)
    count = 0
    for unit in state['visible_objects']:
        if unit.get('health', 0) <= 0 or not unit.get('movement'):
            continue
        pos = estimated_position(unit, now)[0]
        distance = math.dist(here, pos)
        guid = unit['guid']
        if guid not in pack and unit.get('entry') in hostile and distance <= 9:
            return 0
        if (guid in ids & pack and unit.get('entry') in (7107, 7108) and distance <= 5
                and ((pos[0]-here[0])*fx + (pos[1]-here[1])*fy) > 0):
            count += 1
    return count


def run(backend, report, *, rows, hostile, escape, anchor, rotation, checkpoint,
        movement, emergency_potion, stopped, floor_ratio=.08, burst=False, double_betrayer=False,
        on_observation=None):
    """One arrow from full HP, then work only the observed camp GUIDs."""
    b = backend
    gid = b.self_guid
    here = list(b.submitted_position[:3])
    trial = report['jadefire_three_trial']
    trial.update(status='awaiting_full_health_and_pack', position=here, floor_ratio=floor_ratio,
                 burst=burst, double_betrayer=double_betrayer)
    checkpoint()
    if (not escape or math.dist(escape['origin'], here) > .15
            or math.dist(escape['safe_anchor'], anchor) > .15):
        return 'missing_bound_retreat'

    def ready():
        st = b.drain()
        me = st['self']
        if (not full_idle(st, gid) or me.get('mounted') or me.get('stand_state') != 0
                or me.get('ammo_id') != ARROW_ENTRY or arrow_count(st, gid) <= 0):
            return st, None
        now = b.stream_now()
        pack = camp_units(st, here, now, rows)
        if not pack:
            return st, None
        if double_betrayer and any(unit['entry'] != 7108 for unit, _ in pack[:2]):
            trial['last_other_pack'] = [unit['entry'] for unit, _ in pack]
            return st, None
        if any(r['blocked'] for r in assess(st, here, [dict(zip('xyz', here))],
                                          pack[0][0], hostile, now, set(), selected_min=52, selected_max=54)):
            return st, None
        return st, pack

    until = time.monotonic() + 75
    while not stopped() and time.monotonic() < until:
        s, pack = ready()
        if not full_idle(s, gid):
            return 'lost_full_health_before_pull'
        if pack:
            target, pos = pack[0]
            face = b.rpc('bridge.face', {'angle': math.atan2(pos[1]-here[1], pos[0]-here[0]) % math.tau})
            if 'error' in face:
                return 'face_rejected'
            s, fresh = ready()
            if fresh and [u['guid'] for u, _ in fresh] == [u['guid'] for u, _ in pack]:
                if on_observation:
                    on_observation(s)
                pack = fresh
                break
        time.sleep(.2)
    else:
        return 'camp_not_ready'

    guids = {u['guid'] for u, _ in pack}
    target_guid = pack[0][0]['guid']
    start_cursor = b.cursor
    shot = {'guid': target_guid, 'entry': pack[0][0]['entry'], 'started_at': time.time(),
            'cursor': start_cursor, 'arrows_before': arrow_count(s, gid)}
    report.setdefault('bow_pulls', []).append(shot)
    trial.update(status='pulling', pull_cursor=start_cursor, pre_pull=player_progress(s),
                 pack=[{'guid': u['guid'], 'entry': u['entry'], 'health': u['health'],
                        'level': u['level'], 'position': pos} for u, pos in pack], peak_attackers=0)
    cancelled = False
    try:
        if 'error' in b.rpc('bridge.cast_warrior_spell', {'spell': SHOOT, 'targetGuid': target_guid, 'castCount': 1}):
            return 'shoot_rejected'
        until = time.monotonic() + 6
        while time.monotonic() < until and not stopped():
            s = b.drain()
            if on_observation and on_observation(s):
                return 'three_response_pending'
            reason = stop_reason(s, gid, guids, floor_ratio)
            if reason:
                return reason
            evidence = shot_evidence(s, self_guid=gid, target_guid=target_guid, after=start_cursor)
            if evidence:
                shot['shot'] = evidence
                if evidence['status'] != 'hit':
                    return 'shot_' + evidence['status']
                cancelled = 'error' not in b.rpc('bridge.stop_shoot', {})
                if not cancelled:
                    return 'stop_shoot_rejected'
                break
            time.sleep(.07)
        else:
            return 'shot_unconfirmed'
    finally:
        if not cancelled:
            cancelled = 'error' not in b.rpc('bridge.stop_shoot', {})
        shot.update(finished_at=time.time(), cancel_confirmed_by_bridge=cancelled)
        checkpoint()

    if on_observation is not None:
        # Qualification window: exercise the same reactive selector as normal
        # movement/melee. Do not silently fall back to the older trial loop.
        until = time.monotonic() + 8
        while time.monotonic() < until and not stopped():
            s = b.drain()
            if on_observation(s):
                return 'three_response_pending'
            if (reason := stop_reason(s, gid, guids, floor_ratio)):
                return reason
            time.sleep(.08)
        return 'three_response_not_selected'

    return fight_pack(b, report, trial, guids, hostile=hostile, rotation=rotation,
                      checkpoint=checkpoint, movement=movement, emergency_potion=emergency_potion,
                      stopped=stopped, floor_ratio=floor_ratio, burst=burst)


def fight_pack(b, report, trial, guids, *, hostile, rotation, checkpoint, movement,
               emergency_potion, stopped, floor_ratio, burst):
    """Take ownership of an already bound group; never fire another pull."""
    gid = b.self_guid
    trial['status'] = 'fighting'
    dead = set()
    pack = {u['guid']: u for u in trial['pack']}
    baseline = trial.get('trigger_cursor', trial.get('pull_cursor', b.cursor))
    proofs = {guid: CombatOutcome(b.session_id, guid, baseline) for guid in guids}
    moved_caster = False
    until = time.monotonic() + 85

    def tally_other_kills(st, current_guid=None):
        # Retaliation and Sweeping Strikes can kill a unit we never targeted.
        # Require a death packet after this engagement, just as for the main target.
        for guid in sorted(guids - dead - {current_guid}):
            if proofs[guid].observe(st).terminal != 'dead':
                continue
            dead.add(guid)
            now = time.time()
            progress = player_progress(st)
            report['units'].append({'guid': guid, 'entry': pack[guid]['entry'], 'level': pack[guid]['level'],
                                    'before': progress, 'after': progress, 'terminal': 'dead',
                                    'started_at': now, 'finished_at': now, 'duration': 0,
                                    'result': 'pack_damage_kill'})
        report['kills'] = sum(u.get('terminal') == 'dead' for u in report['units'])
        trial['killed_guids'] = sorted(dead)

    def sample(st):
        ids = directed_attacker_ids(st, gid)
        if len(ids) > trial['peak_attackers']:
            trial.update(peak_attackers=len(ids), peak_attacker_guids=sorted(ids),
                         peak_attacker_cursor=b.cursor, peak_attacker_health=st['self']['health'])
        trial['min_hp'] = min(trial.get('min_hp', st['self']['health']), st['self']['health'])
        return stop_reason(st, gid, guids - dead, floor_ratio)

    free_since = None
    while time.monotonic() < until and not stopped():
        s = b.drain()
        tally_other_kills(s)
        reason = sample(s)
        if reason:
            return reason
        actors = active_attackers(s, gid)
        here = list(b.submitted_position[:3])
        now = b.stream_now()
        if not actors and s['self'].get('in_combat') is False:
            free_since = free_since or time.monotonic()
            if len(dead) == 3 or time.monotonic() - free_since >= 4:
                return 'three_killed' if len(dead) == 3 and trial['peak_attackers'] == 3 else 'never_confirmed_full_pack'
        else:
            free_since = None
        close = []
        for u in actors:
            if not u.get('movement'):
                return 'missing_attacker_position'
            dist = math.dist(here, estimated_position(u, now)[0])
            if dist <= 5:
                close.append((u['health'], dist, u['guid'], u))
        if not close:
            # Only a stationary, healthy lone caster is approached. Do not chase runners.
            if (len(dead) >= 1 and len(actors) == 1 and actors[0]['entry'] == 7111
                    and not moved_caster and directed_attacker_ids(s, gid) == {actors[0]['guid']}):
                moved_caster = True
                trial['caster_step'] = movement(actors[0], floor_ratio)
                checkpoint()
            time.sleep(.08)
            continue
        _, _, target_guid, target = min(close)
        b.target = target

        def attacker_check(st, guid):
            return guid in directed_attacker_ids(st, gid) and not stop_reason(st, gid, guids - dead, floor_ratio)

        gate = b._contact_gate(seconds=0, attacker_check=attacker_check, min_health_ratio=0)
        if not gate.get('ready'):
            time.sleep(.08)
            continue
        proof = proofs[target_guid]
        before = player_progress(b.state)
        began = time.time()

        def refresh():
            st = b.state
            if (reason := sample(st)) or stopped():
                raise TrialStop(reason or 'stop_requested')
            if emergency_potion:
                emergency_potion(st, 'jadefire_three_trial')

        def dispatch(method, params):
            if method == 'bridge.start_attack' and not attacker_check(b.state, target_guid):
                raise TrialStop('contact_changed')
            return b.rpc(method, params)

        def combat_tick(st, tgt, distance):
            if burst:
                count = burst_melee_count(st, here, tgt, b.stream_now(), gid, guids - dead, hostile)
                return rotation.tick_combat(st, tgt, distance, jadefire_melees=count)
            return rotation.tick_combat(st, tgt, distance)

        try:
            result, _ = fight(dispatch, b.drain, target_guid, here, b.stream_now,
                              budget=30, start_range=5, contact_evidence=gate['contact'],
                              refresh_target=refresh, attacker_check=attacker_check,
                              on_combat_tick=combat_tick if rotation else None)
            result = result['outcome']
        except TrialStop as exc:
            result = str(exc)
        after = b.drain()
        terminal = proof.observe(after).terminal
        if terminal == 'dead':
            dead.add(target_guid)
        report['units'].append({'guid': target_guid, 'entry': target['entry'], 'level': target['level'],
                                'before': before, 'after': player_progress(after), 'terminal': terminal,
                                'started_at': began, 'finished_at': time.time(),
                                'duration': time.time() - began, 'result': result})
        tally_other_kills(after, target_guid)
        checkpoint()
        reason = sample(after)
        if reason:
            return reason
        if terminal != 'dead' and result not in ('target_dead', 'target_left_melee', 'preconditions_not_met', 'contact_changed'):
            return result
    return 'stop_requested' if stopped() else 'fight_time_budget'
