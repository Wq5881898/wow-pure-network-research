"""Explicit, one-shot Hamstring interface; never installed in the combat loop.

The owner supplies fresh learned-spell, shapeshift-form and range evidence.
Missing evidence fails closed. A new instance is a new explicit attempt, not a
retry mechanism. RPC completion is dispatch evidence only.
"""
import base64
import math
import threading
import time
from dataclasses import dataclass

from agent_wow_worldstate import Reader
from warrior_shout import aura_records


def valid_guid(value):
    return (isinstance(value, str) and value.isascii() and value.isdecimal()
            and str(int(value)) == value and 0 < int(value) < 2**64)


@dataclass(frozen=True)
class HamstringEvidence:
    target_guid: str
    learned_spells: frozenset
    stance_form: int  # UnitDefines.h: battle=17, berserker=19; not spell IDs
    distance_yards: float
    observed_at: float  # local monotonic time, shared by all evidence
    range_verified: bool = False
    spellbook_verified: bool = False


class Hamstring:
    def __init__(self, backend, clock=time.monotonic):
        self.backend, self.clock = backend, clock
        self.attempted = False
        self.target_guid = None
        self.baseline = 0
        self.dispatched_at = None
        self.aura = None
        self.lock = threading.Lock()

    def dispatch(self, state, evidence):
        """At most one RPC, including ambiguous transport failure; never retry."""
        with self.lock:
            now = self.clock()
            me = state.get('self') or {}
            powers = me.get('powers') or []
            reasons = []
            if self.attempted:
                reasons.append('already_dispatched')
            if not valid_guid(evidence.target_guid) or evidence.target_guid == self.backend.self_guid:
                reasons.append('invalid_target')
            if not evidence.spellbook_verified or 1715 not in evidence.learned_spells:
                reasons.append('not_verified_learned')
            if evidence.stance_form not in (17, 19):
                reasons.append('stance_not_allowed')
            if not math.isfinite(evidence.observed_at) or not 0 <= now-evidence.observed_at <= 1:
                reasons.append('stale_evidence')
            if (not evidence.range_verified or not math.isfinite(evidence.distance_yards)
                    or not 0 <= evidence.distance_yards <= 5):
                reasons.append('range_not_verified')
            health = me.get('health', 0)
            if (not isinstance(health, (int, float)) or not math.isfinite(health) or health <= 0
                    or me.get('ghost') is not False or me.get('in_combat') is not True):
                reasons.append('player_not_alive_in_combat')
            if (len(powers) < 2 or not isinstance(powers[1], (int, float))
                    or not math.isfinite(powers[1]) or powers[1] < 100):
                reasons.append('insufficient_rage')
            # Retain unknown/invisible attackers in the set: proximity and a
            # filtered visible-object list must not hide a second attacker.
            active = set()
            events = sorted(state.get('event_log', []), key=lambda e: e['sequence'])
            for event in events:
                attack = event.get('attack') or {}
                guid = attack.get('attacker_guid')
                if not guid or guid == self.backend.self_guid:
                    continue
                if event.get('kind') == 'attack_stop':
                    active.discard(guid)
                elif event.get('kind') in ('attack_start', 'attacker_state'):
                    if attack.get('target_guid') == self.backend.self_guid:
                        active.add(guid)
                    else:
                        active.discard(guid)
            target = next((o for o in state.get('visible_objects', [])
                           if o.get('guid') == evidence.target_guid), {})
            if active != {evidence.target_guid} or target.get('health', 0) <= 0 or target.get('type_id') != 3:
                reasons.append('not_unique_live_attacker')
            if reasons:
                return {'dispatched': False, 'confirmed': False, 'reasons': reasons}
            self.attempted = True  # latch before RPC; timeout cannot permit a duplicate
            self.target_guid = evidence.target_guid
            self.baseline = max((e['sequence'] for e in events), default=0)
            self.dispatched_at = now
            reply = self.backend.rpc('bridge.hamstring', {'guid': self.target_guid, 'castCount': 1})
            return {'dispatched': True, 'confirmed': False, 'reply': reply}

    def confirm(self, state):
        """Require post-dispatch same-target, own-caster 1715 with duration.

        Subtract ALL time since dispatch, including unknown packet residence
        time; replaying a retained event can never renew its lifetime.
        """
        if not self.attempted:
            return {'confirmed': False, 'remaining_ms': 0}
        for event in sorted(state.get('event_log', []), key=lambda e: e['sequence']):
            if event['sequence'] <= self.baseline:
                continue
            self.baseline = event['sequence']
            if event.get('opcode') not in (0x495, 0x496):
                continue
            try:
                rows = aura_records(base64.b64decode(event['payload_base64'], validate=True))
            except (ValueError, KeyError):
                self.aura = None
                continue
            # UPDATE_ALL is a full snapshot, including the empty snapshot.
            if event['opcode'] == 0x496 and Reader(base64.b64decode(event['payload_base64'])).guid() == self.target_guid:
                self.aura = None
            for aura in rows:
                if aura['guid'] != self.target_guid:
                    continue
                if self.aura and aura['slot'] == self.aura['slot']:
                    self.aura = None
                if (aura['spell'] == 1715 and aura.get('caster') == self.backend.self_guid
                        and 0 < aura.get('duration', 0) <= aura.get('max_duration', 0)):
                    self.aura = aura
        remaining = max(0, self.aura['duration'] - 1000 * (self.clock()-self.dispatched_at)) if self.aura else 0
        return {'confirmed': remaining > 0, 'remaining_ms': remaining,
                'target_guid': self.target_guid}
