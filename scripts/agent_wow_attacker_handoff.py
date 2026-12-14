"""Rebind only one evidenced actual attacker; no combat-time navigation."""
import math,time
from agent_wow_attackers import active_attackers
from agent_wow_combat_control import estimated_position
from agent_wow_cycle_boundary import FAILED_TARGETS


def handoff(backend, selected_guid, route, shape, neighbors, clock=time.monotonic, sleep=time.sleep):
    state=backend.drain();me=state.get('self') or {};aa=active_attackers(state,'9')
    # Server attack_start can precede self combat-flag update. Consume that
    # short transition without chasing or treating it as a new clean search.
    until=clock()+.5
    while (len(aa)==1 and me.get('in_combat') is False and me.get('health',0)>150
           and state.get('transport_poll',{}).get('caught_up') and clock()<until):
        sleep(.05);state=backend.drain();me=state.get('self') or {};aa=active_attackers(state,'9')
    evidence={'previous_selected':selected_guid,'health':me.get('health'),'combat':me.get('in_combat'),'caught_up':state.get('transport_poll',{}).get('caught_up'),'attackers':[{k:o.get(k) for k in ('guid','entry','level','health')} for o in aa]}
    if (len(aa)!=1 or me.get('ghost') or me.get('in_combat') is not True
            or me.get('health',0)<=max(150,me.get('max_health',394)*.7)
            or not state.get('transport_poll',{}).get('caught_up') or state.get('errors')):
        return None,None,{},dict(evidence,reason='identity/health/transport not qualified')
    target=aa[0];here=list(backend.submitted_position[:3])
    if (target['guid'] in FAILED_TARGETS or target.get('entry') not in (3248,4127)
            or not 14<=target.get('level',99)<=min(17,me.get('level',0))
            or target.get('rank',0)!=0 or not route or not route.get('points')
            or math.dist(route.get('origin',[999,999,999]),here)>.15):
        return None,None,{},dict(evidence,reason='target forbidden or actualorigin route unavailable')
    pos,source=estimated_position(target,backend.stream_now());enemy=pos[:3]
    ok,why=shape(route['points'],here,enemy,route['safe_anchor'])
    evidence.update(shape=why,new_enemy_reference=enemy,position_source=source)
    if not ok:return None,None,{},dict(evidence,reason='existing route unsafe for current attacker')
    # Same route geometry, explicitly requalified and rebound to NEW identity.
    rebound=dict(route,origin=here,enemy_reference=enemy,hostile_guid=target['guid'],
                 shape_check=why,direct_shape_verified=True)
    previous=backend.target;backend.target=target
    gate=backend._contact_gate(seconds=0);state=backend.drain()
    actual=active_attackers(state,'9')
    if {o['guid'] for o in actual}!={target['guid']}:
        backend.target=previous
        return None,None,gate,dict(evidence,reason='attacker set changed during gate')
    c=gate.get('contact') or {}
    ready=(gate.get('ready') and c.get('fresh') and c.get('target_guid')==target['guid']
           and c.get('distance',999)<=5 and 0<=backend.stream_now()-c.get('monotonic_ms',-9999)<=500)
    if not ready:
        backend.target=previous
        return None,None,gate,dict(evidence,reason='fresh first5/500 contact not qualified')
    objects=[]
    for o in state.get('visible_objects',[]):
        if o.get('movement') and o.get('health',0)>0:
            objects.append({'guid':o['guid'],'entry':o.get('entry'),'level':o.get('level',99),
                            'position':estimated_position(o,backend.stream_now())[0][:3]})
    view=next(o for o in objects if o['guid']==target['guid'])
    isolation=neighbors(state,objects,view,here)
    if isolation:
        backend.target=previous
        return None,None,gate,dict(evidence,reason='current attacker has fresh isolation risk',isolation=isolation)
    backend._escape_route=rebound;backend.travel_return_route=rebound
    return target,rebound,gate,dict(evidence,reason='current unique live attacker rebound; no chase')
