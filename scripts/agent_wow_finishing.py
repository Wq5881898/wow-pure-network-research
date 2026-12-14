"""Evidence-bounded finishing advice; never sends attacks, movement or spells.

An admissible envelope is not a guarantee: subsequent misses, crits and adds
remain possible. The owner must re-evaluate at every ordinary combat poll.
"""
import math
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class FinishingEvidence:
    selected_guid: str
    target_guid: str
    player_health: float
    target_health: float
    attacker_guids: frozenset
    contact_distance: float
    contact_age_ms: float
    transport_healthy: bool
    escape_ready: bool
    attack_already_started: bool
    # Positive, noncritical directed hits from this fight only.
    normal_player_hits: tuple
    # Include observed critical hits; do not hide the largest hit.
    enemy_hits: tuple
    player_swing_ms: float
    enemy_swing_ms: float
    next_player_swing_ms: float
    remaining_finishing_ms: float
    no_damage_progress_ms: float


def finishing_decision(evidence):
    e = evidence
    result = {'continue': False, 'scope': 'bounded empirical envelope, not guaranteed kill',
              'prediction_veto': False}
    if e.target_health == 0:
        return {**result, 'action': 'target_dead', 'reason': 'authoritative target health zero'}
    numeric = (e.player_health, e.target_health, e.contact_distance,
               e.contact_age_ms, e.player_swing_ms, e.enemy_swing_ms,
               e.next_player_swing_ms, e.remaining_finishing_ms,
               e.no_damage_progress_ms)
    if not all(isinstance(v, (float, int)) and math.isfinite(v) for v in numeric):
        return {**result, 'action': 'original_policy', 'reason': 'unknown numeric evidence'}
    if (not e.transport_healthy or not e.escape_ready or not e.attack_already_started
            or e.selected_guid != e.target_guid
            or e.attacker_guids != frozenset((e.selected_guid,))):
        return {**result, 'action': 'recover', 'reason': 'identity/transport/escape unsafe'}
    if e.contact_distance > 5 or not 0 <= e.contact_age_ms <= 500:
        return {**result, 'action': 'recover', 'reason': 'no fresh legal stationary contact'}
    if e.player_health <= 0 or e.target_health <= 0 or e.player_health <= e.target_health:
        return {**result, 'action': 'original_policy', 'reason': 'no health advantage'}
    hits = [x for x in e.normal_player_hits if isinstance(x, (int, float)) and x > 0]
    enemy = [x for x in e.enemy_hits if isinstance(x, (int, float)) and x > 0]
    if len(hits) < 2 or not enemy or e.enemy_swing_ms <= 0 or e.player_swing_ms <= 0:
        return {**result, 'action': 'original_policy', 'reason': 'insufficient current-fight exchange evidence'}
    conservative_hit = min(hits)
    needed = math.ceil(e.target_health / conservative_hit)
    if needed > 2:
        return {**result, 'action': 'original_policy', 'reason': 'target outside one/two-hit envelope'}
    # Allow one additional missed swing, but never renew this horizon on a miss.
    horizon = e.next_player_swing_ms + needed * e.player_swing_ms
    max_hit = max(enemy)
    incoming_swings = math.ceil(horizon / e.enemy_swing_ms) + 1
    incoming = incoming_swings * max_hit
    # Retain a measured-hit-sized exit reserve; it is not an exit-loss upper bound.
    reserve = 2 * max_hit
    result.update(needed_hits=needed, allowed_miss_swings=1, horizon_ms=horizon,
                  conservative_hit=conservative_hit, maximum_observed_enemy_hit=max_hit,
                  incoming_envelope=incoming, empirical_exit_reserve=reserve)
    if (e.remaining_finishing_ms <= 0 or horizon > e.remaining_finishing_ms
            or e.no_damage_progress_ms >= 2 * e.player_swing_ms):
        return {**result, 'action': 'original_policy', 'reason': 'fixed finishing/no-progress horizon exhausted'}
    if e.player_health - incoming <= reserve:
        return {**result, 'action': 'original_policy', 'reason': 'enemy hit envelope consumes exit reserve'}
    return {**result, 'continue': True, 'action': 'continue_existing_attack',
            'reason': 'one/two-hit envelope with bounded miss allowance; poll again without chase'}


class FinishingWindow:
    """One non-renewable window shared by refresh and timer exit checks."""
    def __init__(self, clock, seconds=7):
        self.clock = clock
        self.seconds = seconds
        self.deadline = None
        self.last_decision = None

    def evaluate(self, evidence):
        now = self.clock()
        if self.deadline is None:
            # Do not consume the finishing window before a target is near death.
            candidate = finishing_decision(evidence)
            if not candidate['continue']:
                self.last_decision = candidate
                return candidate
            self.deadline = now + min(self.seconds, evidence.remaining_finishing_ms / 1000)
        bounded = replace(evidence, remaining_finishing_ms=max(0, self.deadline-now)*1000)
        self.last_decision = finishing_decision(bounded)
        return self.last_decision


def coordinate_exit(reason, evidence, window, checkpoint=None):
    """Central opt-in exception. Never overrides identity/transport/path exits."""
    permitted = reason in ('actual_hp_floor', 'soft_budget', 'continuation_unsafe')
    decision = window.evaluate(evidence) if permitted else {
        'continue': False, 'action': 'recover', 'reason': 'independent safety exit'}
    record = {'forced_reason': reason, 'decision': decision,
              'inputs': {**evidence.__dict__, 'attacker_guids': sorted(evidence.attacker_guids)}}
    if checkpoint is not None:
        checkpoint(record)
    return decision['continue']
