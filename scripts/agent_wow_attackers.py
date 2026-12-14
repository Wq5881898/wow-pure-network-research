"""Identify current attackers from this session's directed attack events."""


def directed_attacker_ids(state, player_guid):
    cached = indexed_attackers(state, player_guid)
    if cached is not None:
        active, removed = cached
        return set(active - removed if (state.get('self') or {}).get('in_combat') is False else active)
    active = set()
    removed = set()
    for event in state.get('event_log', []):
        if event.get('kind') == 4:
            removed.update(active.intersection(event.get('guids') or ()))
        if event.get('fields', {}).get('24') == 0:
            active.discard(event.get('guid'))
        attack = event.get('attack') or {}
        attacker = attack.get('attacker_guid')
        if not attacker or attacker == player_guid:
            continue
        if event.get('kind') == 'attack_stop':
            active.discard(attacker)
        elif (event.get('kind') in ('attack_start', 'attacker_state')
              and attack.get('target_guid') == player_guid):
            active.add(attacker)
            removed.discard(attacker)
        elif event.get('kind') == 'attack_start':
            active.discard(attacker)
    # Loss of visibility alone does not prove disengagement. Retire the old
    # attack only once the player is explicitly out of combat as well.
    if (state.get('self') or {}).get('in_combat') is False:
        active.difference_update(removed)
    return active


class IndexedView(dict):
    """Decoder-owned append-only history. Metadata is not part of the wire/report schema."""


def indexed_attackers(state, player_guid):
    stamp = getattr(state, '_attacker_stamp', None)
    if stamp is not None:
        session, cursor, guid, log_id, length, active, removed = stamp
        log = state.get('event_log')
        if (state.get('session_id') == session and state.get('packets') == cursor and guid == player_guid
                and id(log) == log_id and len(log) == length and not state.get('errors')):
            return active, removed
    return None


class AttackerIndex:
    def __init__(self, session, player):
        self.session, self.player = session, player
        self.active, self.removed = set(), set()
        self.offset = 0

    def publish(self, state):
        assert state['session_id'] == self.session
        log = state['event_log']
        for event in log[self.offset:]:
            kind = event.get('kind')
            if kind == 4:
                self.removed.update(self.active.intersection(event.get('guids') or ()))
            if event.get('fields', {}).get('24') == 0:
                self.active.discard(event.get('guid'))
            attack = event.get('attack') or {}
            who = attack.get('attacker_guid')
            if not who or who == self.player:
                continue
            if kind == 'attack_stop' or (kind == 'attack_start' and attack.get('target_guid') != self.player):
                self.active.discard(who)
            elif kind in ('attack_start', 'attacker_state') and attack.get('target_guid') == self.player:
                self.active.add(who)
                self.removed.discard(who)
        self.removed.intersection_update(self.active)
        self.offset = len(log)
        view = IndexedView(state)
        view._attacker_stamp = (self.session, state['packets'], self.player, id(log), len(log),
                                frozenset(self.active), frozenset(self.removed))
        return view


def active_attackers(state, player_guid):
    active = directed_attacker_ids(state, player_guid)
    return [o for o in state.get('visible_objects', [])
            if o.get('guid') in active and o.get('type_id') == 3
            and o.get('health', 0) > 0]


def bounded_encounter(state, player_guid, target_guid, *, max_level_delta=2, max_attackers=2, multi_max_level_delta=None):
    """Accept up to `max_attackers` ordinary fightable creatures (level <= self+delta, rank 0)."""
    ids = directed_attacker_ids(state, player_guid) | ({target_guid} if target_guid else set())
    if len(ids) <= 1:
        return True
    limit = max(1, int(max_attackers))
    if len(ids) > limit:
        return False
    delta = int(max_level_delta) if multi_max_level_delta is None else int(multi_max_level_delta)
    level = (state.get('self') or {}).get('level', 0)
    units = {o['guid']: o for o in state.get('visible_objects', [])}
    return all(
        guid in units and units[guid].get('type_id') == 3
        and units[guid].get('health', 0) > 0 and units[guid].get('rank', 0) == 0
        and 1 <= units[guid].get('level', 0) <= level + delta for guid in ids)


def bind_single_attacker(backend):
    """Bind only a uniquely evidenced attacker; never guess from proximity."""
    state = backend.drain()
    if (state.get('self') or {}).get('in_combat') is not True:
        return False
    attackers = active_attackers(state, backend.self_guid)
    if len(attackers) != 1:
        return False
    previous_guid = (getattr(backend, 'target', None) or {}).get('guid')
    backend.target = attackers[0]
    # Rebinding the same live attacker is not a target change. Keep its
    # preflight route; escape_route checks displacement before reuse.
    if previous_guid != backend.target['guid']:
        backend._escape_route = None
        backend._escape_route_target = None
    return True


def planned_attacker(state, player_guid, entry, minimum, maximum, health_ratio=.7):
    me = state.get('self') or {}
    if (me.get('in_combat') is not True or me.get('ghost')
            or not me.get('max_health')
            or me.get('health', 0) < me['max_health'] * health_ratio):
        return None
    attackers = active_attackers(state, player_guid)
    if len(attackers) != 1:
        return None
    target = attackers[0]
    return target if (target.get('entry') == entry
                      and minimum <= target.get('level', 0) <= maximum) else None
