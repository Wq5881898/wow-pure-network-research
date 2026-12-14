"""Caller-independent disposition of ordinary blocked field movement."""
from agent_wow_field_action import FieldAction

CALLERS=('scan','contact','nextleg','arrival','recover')
TABLE={caller:{a:a for a in FieldAction} for caller in CALLERS}


def route_action(caller,action):
    return TABLE[caller][FieldAction(action)]


def blocked_action(state, blockers, forbidden, origin_route_ok):
    from agent_wow_attackers import active_attackers
    me=state.get('self') or {}
    if not (state.get('transport_poll') or {}).get('caught_up') or state.get('errors'):
        return FieldAction.RECOVER,None,'unknown connection'
    attackers=active_attackers(state,'9')
    if attackers:
        return FieldAction.RECOVER,None,'actual combat requires fresh contact/route handoff'
    if not origin_route_ok:
        return FieldAction.STOP,None,'actualorigin complete route unavailable'
    if me.get('in_combat') is not False or me.get('health')!=me.get('max_health'):
        return FieldAction.RECOVER,None,'not full health/known disengaged'
    if len(blockers)!=1:
        return FieldAction.NEXTNODE,None,'multiple acquisition envelopes: choose other leg'
    r=blockers[0]
    target=next((o for o in state.get('visible_objects',[]) if o.get('guid')==r['guid']),None)
    if (target and target['guid'] not in forbidden and target.get('entry') in (3248,4127)
            and 14<=target.get('level',99)<=min(17,me.get('level',0))
            and target.get('health',0)>0 and target.get('rank',0)==0):
        return FieldAction.SELECT,target,'single live ordinary blocker; not evidence of attack'
    return FieldAction.NEXTNODE,None,'unqualified/forbidden blocker; choose other leg'
