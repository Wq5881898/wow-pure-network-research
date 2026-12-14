"""Fresh short-leg threat classification; ordinary single aggro is not a wall."""
import math
from agent_wow_attackers import active_attackers
from agent_wow_combat_control import estimated_position


def segment_distance(point, a, b):
    v = [b[i]-a[i] for i in range(3)]
    den = sum(x*x for x in v)
    t = max(0, min(1, sum((point[i]-a[i])*v[i] for i in range(3))/den)) if den else 0
    return math.dist(point, [a[i]+t*v[i] for i in range(3)])


def assess(state, here, chunk, now_ms, templates, forbidden):
    if not (state.get('transport_poll') or {}).get('caught_up') or state.get('errors'):
        return {'reason': 'unknown transport', 'records': []}
    attackers = active_attackers(state, '9')
    if len(attackers) > 1:
        return {'reason': 'actual multiple attackers', 'records': []}
    path = [here] + [[p[k] for k in ('x', 'y', 'z')] for p in chunk]
    records, ordinary = [], []
    for obj in state.get('visible_objects', []):
        if obj.get('type_id') != 3 or not obj.get('movement') or obj.get('health', 0) <= 0:
            continue
        template = templates.get(obj.get('entry'), {})
        if not template.get('hostile'):
            continue
        pos = estimated_position(obj, now_ms)[0][:3]
        future = estimated_position(obj, now_ms+2000)[0][:3] if obj.get('server_motion') else pos
        gap = min(segment_distance(p, a, b) for p in (pos, future)
                  for a, b in zip(path, path[1:]))
        level = obj.get('level', 99)
        aggro = max(5, min(45, template.get('detection_range', 18)
                           + level-state['self'].get('level', 0)))
        if gap >= aggro+3:
            continue
        record = {'guid': obj['guid'], 'entry': obj.get('entry'), 'level': level,
                  'gap': gap, 'aggro': aggro, 'motion_margin': 3}
        records.append(record)
        legal = (template.get('reviewed') and template.get('rank') == 0
                 and 15 <= level <= min(17, state['self'].get('level', 0))
                 and obj['guid'] not in forbidden)
        if not legal:
            return {'reason': 'near unqualified/high/forbidden threat', 'records': records}
        ordinary.append(record)
    # Two nearby acquisition envelopes are a reason to choose another leg,
    # not proof that a single ordinary same-level mob makes the area unusable.
    if len({r['guid'] for r in ordinary}) > 1:
        return {'reason': 'multiple fresh acquisition envelopes on short leg', 'records': records}
    return None
