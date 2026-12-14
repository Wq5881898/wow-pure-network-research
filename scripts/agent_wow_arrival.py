"""Uniform arrival result. Geometry never silently implies combat clearance."""
from dataclasses import dataclass
import math
from agent_wow_field_action import FieldAction


@dataclass(frozen=True)
class ArrivalResult:
    distance: float
    action: FieldAction
    requested: tuple
    actual: tuple
    reason: str


def arrival_distance(route, actual):
    if len(actual) < 3 or not all(math.isfinite(x) for x in actual[:3]):
        raise ValueError('arrival actual position unknown')
    return math.dist(route['goal'], actual[:3])


def postarrival_dispatch(route, actual, state, tolerance=3):
    distance=arrival_distance(route,actual)
    from agent_wow_attackers import active_attackers
    me=state.get('self') or {}
    if not state.get('transport_poll',{}).get('caught_up') or state.get('errors'):
        action,reason=FieldAction.RECOVER,'arrival transport unknown'
    elif active_attackers(state,'9') or me.get('in_combat') is not False:
        # SELECT means inspect current actual attacker through the common
        # qualified handoff, not unconditional permission to attack.
        action,reason=FieldAction.SELECT,'arrival actual combat: qualified handoff or recovery'
    elif distance<=tolerance:
        action,reason=FieldAction.NEXTNODE,'requested surface point reached'
    else:
        action,reason=FieldAction.SELECT,'partial accepted landing: inspect live candidates here'
    return ArrivalResult(distance,action,tuple(route['goal']),tuple(actual[:3]),reason)


def checked_distance(result, transition):
    """Legacy numeric callers get ONLY a float, or an explicit local transition.

    The callback must raise into the field action loop for partial/combat.
    No dict/float unions, and no false arrival mark on a partial landing.
    """
    if result.reason!='requested surface point reached':
        transition(result)
        raise RuntimeError('arrival transition callback returned without dispatch')
    return result.distance
