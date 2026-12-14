"""Offline-reviewed local routing/state policy; never logs in or attacks.

Position is an accepted submitted endpoint, not a server echo. A geometric
corridor requires an owner-supplied fresh threat check before actual movement.
"""
import math
from dataclasses import dataclass
from agent_wow_escape_control import _chunks, _chunk_ok


ORDINARY_UNAVAILABLE = frozenset(('target_left_melee', 'target_missing',
                                 'preconditions_not_met', 'candidate_unavailable'))


def xyz(point):
    return [point[k] for k in ('x', 'y', 'z')] if isinstance(point, dict) else list(point[:3])


def validate_fallback(route, actual, anchor, tolerance=.1):
    if not actual or not route or not route.get('points'):
        return False, 'unknown actual position or missing full fallback'
    if math.dist(route.get('origin', [float('inf')]*3), actual[:3]) > tolerance:
        return False, 'fallback origin is not actual accepted endpoint'
    points = route['points']
    if math.dist(xyz(points[0]), actual[:3]) > tolerance:
        return False, 'fallback first point discontinuous'
    previous = list(actual[:3])
    chunks = _chunks(points, previous)
    for chunk in chunks:
        if not _chunk_ok(chunk, previous):
            return False, 'fallback bridge invalid'
        previous = xyz(chunk[-1])
    if not chunks or math.dist(previous, anchor[:3]) > tolerance:
        return False, 'fallback does not reach anchor'
    return True, 'accepted continuous complete fallback'


def next_action(outcome, state, actual, fallback, anchor, *, transport_healthy,
                attacker_guids=(), cast_unknown=False):
    """Ordinary noncombat loss stays local; threat recovery remains independent."""
    me = state.get('self') or {}
    valid, reason = validate_fallback(fallback, actual, anchor)
    if (not transport_healthy or not valid or cast_unknown or me.get('ghost')
            or not isinstance(me.get('health'), (int, float)) or me['health'] <= 0):
        return {'action': 'dedicated_recovery', 'reason': reason if not valid else 'unsafe state/transport/cast'}
    if me.get('in_combat') is True or attacker_guids or me['health'] <= 100:
        return {'action': 'unified_exit', 'reason': 'combat/actual attacker/low health'}
    if me.get('in_combat') is not False:
        return {'action': 'dedicated_recovery', 'reason': 'combat state unknown'}
    if outcome in ORDINARY_UNAVAILABLE:
        return {'action': 'reselect_here', 'reason': 'ordinary noncombat candidate loss',
                'position': list(actual[:3]), 'fallback_retained': True}
    if outcome == 'target_dead':
        return {'action': 'rest_here_then_reselect', 'reason': 'reward; shared fresh readiness still required',
                'position': list(actual[:3]), 'fallback_retained': True}
    return {'action': 'dedicated_recovery', 'reason': 'unclassified outcome'}


def validate_local_connection(corridor, actual, fallback, anchor, *, position_known,
                              transport_healthy, fresh_threats_clear):
    valid, reason = validate_fallback(fallback, actual, anchor)
    if not position_known or not transport_healthy or not valid:
        return False, reason if not valid else 'unknown position/transport'
    if not fresh_threats_clear:
        return False, 'fresh path threat assessment required'
    if corridor.get('status') != 'OFFLINE_GEOMETRY_PASS' or not corridor.get('path'):
        return False, 'local geometry not approved'
    points = corridor['path']
    if math.dist(xyz(points[0]), actual[:3]) > .1:
        return False, 'local corridor not joined at actual endpoint'
    previous = list(actual[:3])
    chunks = _chunks([dict(zip(('x','y','z'), xyz(p))) for p in points], previous)
    for chunk in chunks:
        if not _chunk_ok(chunk, previous):
            return False, 'local bridge invalid'
        previous = xyz(chunk[-1])
    if not chunks or math.dist(previous, corridor['goal']) > .1:
        return False, 'local endpoint not covered'
    return True, 'geometry and fresh threat contract satisfied; submitted movement still unverified'
