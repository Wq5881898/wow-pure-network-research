"""Offline candidate: immutable, encounter-scoped terminal evidence.

No I/O, dispatch, retry or policy mutation. A runner may call ``from_callback``
with a caught-up state supplier; this module is deliberately not wired in.
The encounter baseline must be captured before this target's attack, not at
selection in an earlier encounter with the same respawned GUID.
"""
from copy import deepcopy
from dataclasses import dataclass
from bisect import bisect_right
from agent_wow_attackers import indexed_attackers


@dataclass(frozen=True)
class Outcome:
    session_id: str
    target_guid: str
    cursor: int
    terminal: str
    evidence_sequence: int | None
    evidence_kind: str | None
    recovery_required: bool
    reasons: tuple
    new_kill: bool


class CombatOutcome:
    def __init__(self, session_id, target_guid, baseline, *, encounter_check=None):
        self.session_id = session_id
        self.target_guid = str(target_guid)
        self.baseline = baseline
        self.cursor = baseline
        self._dead = None
        self._counted = False
        self._encounter_check = encounter_check

    def from_callback(self, current_state, *, request_exit=False):
        """One supplier call; never combine an old target with a new self/cursor."""
        return self.observe(current_state(), request_exit=request_exit)

    def observe(self, state, *, request_exit=False):
        cursor = state['packets']
        if state['session_id'] != self.session_id:
            raise ValueError('combat outcome session mismatch')
        if cursor < self.cursor:
            raise ValueError('combat outcome cursor regression')
        self.cursor = cursor
        fresh = (state.get('transport_poll') or {}).get('caught_up') is True
        fresh = fresh and not state.get('errors')
        me = state.get('self') or {}
        reasons = []
        target = next((o for o in state.get('visible_objects', [])
                       if o['guid'] == self.target_guid), None)
        indexed = indexed_attackers(state, me.get('guid', '9'))
        log = state.get('event_log', [])
        if fresh:
            # Raw transmitted fields, not summary creation-default health=0.
            suffix = bisect_right(log, self.baseline, key=lambda e: e['sequence']) if indexed is not None else 0
            for event in (log[suffix:] if indexed is not None else log):
                seq = event['sequence']
                if not self.baseline < seq <= cursor:
                    continue
                proof = None
                if (event.get('guid') == self.target_guid
                        and event.get('fields', {}).get('24') == 0):
                    proof = 'transmitted_health_zero'
                attack = event.get('attack') or {}
                if (event.get('kind') == 'attack_stop'
                        and attack.get('target_guid') == self.target_guid
                        and attack.get('target_dead') is True):
                    proof = 'authoritative_target_dead'
                if proof and (self._dead is None or seq < self._dead[0]):
                    self._dead = (seq, proof)
        # Kill accounting and recovery are independent: a dead selected target
        # never suppresses the extra-attacker or actual100 protection.
        # Do not lose a directed second attacker just because its object has
        # dropped out of visibility. Only an explicit stop/death clears it.
        attackers = set(indexed[0]) if indexed is not None else set()
        for event in (() if indexed is not None else sorted(log, key=lambda e: e['sequence'])):
            if event['sequence'] > cursor:
                continue
            attack = event.get('attack') or {}
            attacker = attack.get('attacker_guid')
            if event.get('fields', {}).get('24') == 0:
                attackers.discard(event.get('guid'))
            if not attacker or attacker == me.get('guid', '9'):
                continue
            if event.get('kind') == 'attack_stop':
                attackers.discard(attacker)
            elif event.get('kind') in ('attack_start', 'attacker_state'):
                if attack.get('target_guid') == me.get('guid', '9'):
                    attackers.add(attacker)
                elif event.get('kind') == 'attack_start':
                    attackers.discard(attacker)
        if attackers - {self.target_guid} and not (
                self._encounter_check and self._encounter_check(state, None if self._dead else self.target_guid)):
            reasons.append('extra_attacker')
        if me.get('ghost') or me.get('health') == 0:
            reasons.append('self_dead')
        elif me.get('health') is not None and me['health'] <= 100:
            reasons.append('actual100')
        if not fresh:
            reasons.append('transport_unknown')
        if self._dead:
            terminal = 'dead'
        elif fresh and target and target.get('health_transmitted') and target.get('health', 0) > 0:
            terminal = 'alive'
        else:
            terminal = 'unknown'
            reasons.append('target_unknown')
        if request_exit and terminal != 'dead':
            reasons.append('requested_exit')
        new_kill = terminal == 'dead' and not self._counted
        self._counted |= new_kill
        return Outcome(self.session_id, self.target_guid, cursor, terminal,
                       self._dead[0] if self._dead else None,
                       self._dead[1] if self._dead else None,
                       bool(reasons), tuple(reasons), new_kill)


def preparation_evidence(events, *, caster, target, baseline, cursor,
                         cast_count=1, spell=1715):
    """Classify decoded evidence, not a controller action or retry permission.

    GO outcome and aura observation are separate axes. A miss does not rule
    out a later aura; a hit does not establish an aura. Missing is unknown.
    ``events`` must belong to the caller's same-session snapshot.
    """
    outcome = 'unknown'
    aura_sequence = None
    for e in sorted(events, key=lambda x: x['sequence']):
        if not baseline < e['sequence'] <= cursor:
            continue
        if e.get('target') == str(target):
            if any(a.get('spell') == spell and a.get('caster') == str(caster)
                   for a in e.get('auras', [])):
                aura_sequence = e['sequence']
        if (e.get('spell') != spell or e.get('caster', str(caster)) != str(caster)
                or e.get('cast_count', cast_count) != cast_count):
            continue
        if str(target) in e.get('hits', []):
            outcome = 'hit'
        for miss in e.get('misses', []):
            if miss['target'] == str(target):
                outcome = miss.get('outcome', 'unknown')
        if e.get('outcome') == 'fail':
            outcome = 'fail'
    return {'outcome': outcome, 'aura_observed': aura_sequence is not None,
            'aura_sequence': aura_sequence,
            'explicit_failure': outcome not in ('unknown', 'hit')}
