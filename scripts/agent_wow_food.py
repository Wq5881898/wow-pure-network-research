"""Offline-ready ordinary food recovery; no login, purchase or DB operations.

Call tick with a fresh, complete same-session state and FoodObservation. Keep
one controller for the session. Results are decisions, not a combat executor:
combat_recovery must immediately enter the caller's shared combat recovery.
"""
import base64
import math
import time
from dataclasses import dataclass

from warrior_shout import aura_records
from agent_wow_worldstate import Reader


# Read-only local item_template/Spell.dbc review, 2026-11-18.
# entry: (health aura, RequiredLevel, duration seconds). Universal class/race,
# no skill/spell requirement; consumable subclass5, trigger0, charges -1.
FOODS = {117: (433, 1, 18), 2681: (433, 1, 18), 4540: (433, 1, 18),
         2287: (434, 5, 21), 4541: (434, 5, 21), 4592: (434, 5, 21),
         3770: (435, 15, 24), 4542: (435, 15, 24)}


@dataclass(frozen=True)
class FoodObservation:
    observed_at: float
    session_id: str
    complete: bool = False
    stationary: bool = False
    # Explicit evidence: parser defaults for ghost/health are not confirmation.
    alive_non_ghost_verified: bool = False
    food_aura_absent_verified: bool = False


def integer(value, low=0, high=2**32-1):
    return type(value) is int and low <= value <= high


def guid(value):
    return (isinstance(value, str) and value.isascii() and value.isdecimal()
            and str(int(value)) == value and 0 < int(value) < 2**64)


def carried_positions(state, self_guid):
    """Reconstruct actual slot GUID pairs; never invent absent high halves.

    Creation/destroy resets are important: old bag contents must not survive
    object recreation. Only currently visible, self-owned items are eligible.
    """
    fields = {}
    for event in state.get('event_log', []):
        if event.get('kind') in (4, 5):
            for key in event.get('guids', []):
                fields.pop(key, None)
        key = event.get('guid')
        if key is None:
            continue
        if event.get('kind') in (2, 3):
            fields[key] = {}
        fields.setdefault(key, {}).update(event.get('fields', {}))

    def pair(f, index):
        lo, hi = f.get(str(index)), f.get(str(index+1))
        if not integer(lo) or not integer(hi):
            return None
        value = str(lo | hi << 32)
        return value if guid(value) else None

    me = fields.get(self_guid, {})
    rows = []
    for slot in range(23, 39):
        item = pair(me, 324+2*slot)
        if item:
            rows.append((255, slot, item))
    for bag in range(19, 23):
        bag_guid = pair(me, 324+2*bag)
        f = fields.get(bag_guid, {})
        count = f.get('64')
        if pair(f, 6) != self_guid or not integer(count, 1, 36):
            continue
        for index in range(count):
            item = pair(f, 66+2*index)
            if item:
                rows.append((bag, index, item))
    # Ambiguous references are unknown, not a choice of convenient position.
    return [row for row in rows if sum(r[2] == row[2] for r in rows) == 1]


def choose_food(state, self_guid):
    level = state.get('self', {}).get('level')
    if not integer(level, 1, 80):
        return None
    objects = state.get('visible_objects', [])
    candidates = []
    for bag, slot, item_guid in carried_positions(state, self_guid):
        matches = [o for o in objects if o.get('guid') == item_guid]
        if len(matches) != 1:
            continue
        item = matches[0]
        entry = item.get('entry')
        if (entry not in FOODS or item.get('type_id') != 1
                or item.get('owner_guid') != self_guid
                or item.get('stack_transmitted') is not True
                or not integer(item.get('stack_count'), 1)
                or level < FOODS[entry][1]):
            continue
        candidates.append(dict(entry=entry, bag=bag, slot=slot,
                               itemGuid=item_guid, count=item['stack_count']))
    return max(candidates, key=lambda r: (FOODS[r['entry']][1], -r['slot']), default=None)


class FoodRecovery:
    """One consume per recovery course; rearm only after observed full health.

    A failed/ambiguous request stays latched even on transport exceptions.
    No-food falls back to normal rest. Keep ticking until completion/stop;
    do not reconstruct the controller to retry an unconfirmed consumption.
    """
    def __init__(self, backend, clock=time.monotonic):
        self.backend, self.clock = backend, clock
        self.session = None
        self.course = None
        self.last_attempt = -math.inf
        self.counter = 0
        self.records = []

    def _result(self, status, **extra):
        c = self.course or {}
        return dict(status=status, aura_confirmed=c.get('aura_seen', False),
                    hp_increased=c.get('hp_increased', False),
                    quantity_decreased=c.get('quantity_decreased', False),
                    eating_confirmed=c.get('aura_seen', False), **extra)

    def _stop(self, reason, status='normal_rest'):
        c = self.course
        # Mark terminal before RPC: even an unknown send result never repeats.
        if c and not c['terminal']:
            c['terminal'] = True
            try:
                self.backend.rpc('bridge.stop_food', {})
                c['stop_dispatched'] = True
            except Exception as exc:
                c['stop_error'] = type(exc).__name__
        return self._result(status, reason=reason,
                            stop_confirmed=False)  # standing/aura removal needs observation

    def stop(self):
        return self._stop('requested_stop')

    def _auras(self, state, now):
        c = self.course
        for event in sorted(state.get('event_log', []), key=lambda e: e.get('sequence', 0)):
            seq = event.get('sequence', 0)
            if seq <= c['cursor']:
                continue
            if event.get('opcode') not in (0x495, 0x496):
                continue
            rows = aura_records(base64.b64decode(event['payload_base64'], validate=True))
            c['cursor'] = seq
            # ALL contains a GUID even for an empty snapshot.
            target = Reader(base64.b64decode(event['payload_base64'])).guid()
            if target != self.backend.self_guid:
                continue
            if event['opcode'] == 0x496:
                c['slots'].clear()
            for row in rows:
                c['slots'].pop(row['slot'], None)
                duration = row.get('duration')
                if (row['spell'] == FOODS[c['item']['entry']][0]
                        and integer(duration, 1, c['duration']*1000)):
                    # Never extend expiry by replaying a historical packet.
                    c['slots'][row['slot']] = min(c['started']+duration/1000,
                                                   c['started']+c['duration'])
                    c['aura_seen'] = True
        return any(expiry > now for expiry in c['slots'].values())

    def tick(self, state, observation):
        now = self.clock()
        me = state.get('self') or {}
        if self.session is not None and state.get('session_id') != self.session:
            return self._result('normal_rest', reason='session_changed')
        # Combat preempts even an incomplete/stale snapshot; never consume here.
        if me.get('in_combat') is True:
            return self._stop('entered_combat', 'combat_recovery')
        fresh = (isinstance(observation, FoodObservation)
                 and type(observation.observed_at) in (int, float)
                 and math.isfinite(observation.observed_at)
                 and 0 <= now-observation.observed_at <= 1
                 and observation.complete is True
                 and observation.alive_non_ghost_verified is True
                 and bool(observation.session_id)
                 and state.get('session_id') == observation.session_id)
        safe = (fresh and me.get('in_combat') is False and me.get('ghost') is False
                and integer(me.get('health'), 1) and integer(me.get('max_health'), 1)
                and me['health'] <= me['max_health'])
        if not safe:
            return self._stop('unknown_state') if self.course else self._result('normal_rest', reason='unknown_state')
        if self.session is None:
            self.session = observation.session_id
        if self.session != observation.session_id:
            # Never issue old-course RPCs into a new session.
            return self._result('normal_rest', reason='session_changed')
        c = self.course
        if c:
            if c['terminal']:
                if me['health'] == me['max_health'] and now-self.last_attempt >= 60:
                    self.course = None
                return self._result('normal_rest', reason='course_latched')
            c['hp_increased'] |= me['health'] > c['hp_before']
            matches = [o for o in state.get('visible_objects', [])
                       if o.get('guid') == c['item']['itemGuid']]
            if len(matches) == 1 and matches[0].get('stack_transmitted') is True:
                count = matches[0].get('stack_count')
                if integer(count) and count < c['item']['count']:
                    c['quantity_decreased'] = True
            # Deletion alone is not proof of consumption (could be moved/sold).
            try:
                active = self._auras(state, now)
            except (ValueError, KeyError, RuntimeError, IndexError) as exc:
                c['decode_error'] = type(exc).__name__
                return self._stop('unknown_aura')
            if me['health'] == me['max_health']:
                return self._stop('full_health', 'complete')
            if observation.stationary is not True:
                return self._stop('moving_or_unknown')
            if now-c['started'] >= c['duration']+3:
                return self._stop('timeout')
            if c['aura_seen'] and not active:
                return self._stop('aura_removed_or_expired')
            if not c['aura_seen'] and now-c['started'] >= 5:
                return self._stop('food_unconfirmed')
            return self._result('eating' if active else 'awaiting_food_evidence')
        if me['health']*2 >= me['max_health']:
            return self._result('normal_rest', reason='not_below_half')
        if (observation.stationary is not True
                or observation.food_aura_absent_verified is not True
                or now-self.last_attempt < 60):
            return self._result('normal_rest', reason='movement_or_cooldown')
        item = choose_food(state, self.backend.self_guid)
        if item is None:
            return self._result('normal_rest', reason='no_usable_food')
        self.counter = (self.counter+1) % 256
        self.last_attempt = now
        self.course = dict(item=item, started=now, duration=FOODS[item['entry']][2],
                           cursor=max((e.get('sequence', 0) for e in state.get('event_log', [])), default=0),
                           hp_before=me['health'], slots={}, terminal=False,
                           aura_seen=False, hp_increased=False, quantity_decreased=False)
        self.records.append(self.course)
        try:
            reply = self.backend.rpc('bridge.use_food',
                                     {k: v for k, v in item.items() if k != 'count'} | {'castCount': self.counter})
            self.course['rpc_reply'] = reply
        except Exception as exc:
            self.course['rpc_error'] = type(exc).__name__
        return self._result('awaiting_food_evidence', dispatched=True)
