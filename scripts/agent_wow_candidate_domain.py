"""Live investigation domain, separate from final contact/exit authority."""
import math
from agent_wow_level18_policy import eligible


def candidate_domain(obj, route, accepted_origin, max_approach=150):
    from agent_wow_scene_hold import held
    if held(obj,route):return False
    if route.get('entry_allowlist') is not None and obj.get('entry') not in route['entry_allowlist']:
        return False
    if route.get('active_levels') is not None and obj.get('level') not in route['active_levels']:
        return False
    if not obj.get('guid') or not eligible(17,obj.get('entry'),obj.get('level',99),
                                         obj.get('rank',0),guid=obj['guid']):
        return False
    position=obj.get('position')
    if not position or math.dist(position,accepted_origin)>max_approach:
        return False
    if not route.get('back') or not route.get('out'):
        return False
    # Corridor proximity defines the reviewed region. This only authorizes
    # dynamic surface/exit assessment; nav, aggro and contact still may reject.
    return min(math.dist(position,p[:3]) for p in route['out'])<=150
