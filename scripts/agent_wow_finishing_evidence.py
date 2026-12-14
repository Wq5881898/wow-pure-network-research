"""Current-fight packet evidence; unknown swing timing disables the exception."""
from agent_wow_finishing import FinishingEvidence
from agent_wow_attackers import active_attackers
from agent_wow_combat_control import estimated_position
import math


def from_backend(backend, state, target, selected, fight_cursor, escape):
    packet_times = {p['sequence']: p['monotonic_ms'] for p in backend.packets}
    outgoing = []
    incoming = []
    for event in state.get('event_log', []):
        if event.get('sequence', 0) <= fight_cursor or event.get('kind') != 'attacker_state':
            continue
        attack = event.get('attack') or {}
        if attack.get('attacker_guid') == '9' and attack.get('target_guid') == selected:
            outgoing.append((packet_times.get(event['sequence']), attack))
        elif attack.get('attacker_guid') == selected and attack.get('target_guid') == '9':
            incoming.append((packet_times.get(event['sequence']), attack))
    now = backend.stream_now()
    known = outgoing and incoming and outgoing[-1][0] is not None and incoming[-1][0] is not None
    normal = tuple(a['full_damage'] for _, a in outgoing if not a.get('hit_info', 0) & 512 and a.get('full_damage', 0) > 0)
    enemy = tuple(a['full_damage'] for _, a in incoming if a.get('full_damage', 0) > 0)
    # Only observed directed intervals, never infer first swing from elapsed fight time.
    enemy_intervals = [b[0]-a[0] for a,b in zip(incoming,incoming[1:]) if a[0] is not None and b[0] is not None and b[0]>a[0]]
    enemy_ms = min(enemy_intervals) if enemy_intervals else float('nan')
    next_ms = max(0, 3200-(now-outgoing[-1][0])) if known else float('nan')
    position = estimated_position(target, now)[0] if target else [float('nan')]*3
    contact_age = max(0, now-incoming[-1][0]) if known else float('nan')
    last_positive = max((ms for ms,a in outgoing if ms is not None and a.get('full_damage',0)>0),default=0)
    return FinishingEvidence(selected, target.get('guid','') if target else '', state['self']['health'],target.get('health',-1) if target else -1,
        frozenset(o['guid'] for o in active_attackers(state,'9')),math.dist(backend.submitted_position[:3],position[:3]),contact_age,
        state.get('transport_poll',{}).get('caught_up') is True,
        bool(escape and escape.get('points') and math.dist(escape['origin'],backend.submitted_position[:3])<.1),
        bool(outgoing),normal,enemy,3200,enemy_ms,next_ms,7000,now-last_positive)
