"""Conditional near stop with an already bound far suffix; no combat nav."""
import math,time,json,hashlib
from agent_wow_escape_control import _chunks,_chunk_ok
from agent_wow_combat_state_machine import OutOfCombatConfirmator


def choose_near(state, risk_clear):
    me=state.get('self') or {}
    return (me.get('in_combat') is False and not me.get('ghost')
            and me.get('health',0)>0 and state.get('transport_poll',{}).get('caught_up') is True
            and risk_clear)


def execute(b,route,risk,record,far_retreat,clock=time.time,monotonic=time.monotonic):
    here=list(b.submitted_position[:3])
    if not route or math.dist(route['origin'],here)>.15:
        raise RuntimeError('near recovery actualorigin mismatch')
    near=route.get('near_anchor');points=route['points'];far=route['safe_anchor']
    if near is None:
        # A complete accepted-prefix far route remains usable even when it
        # has no reviewed stopping point. Never invent a near anchor/nav here.
        if not points or math.dist([points[-1][k] for k in ('x','y','z')],far)>1:
            raise RuntimeError('near recovery missing complete far destination')
        record({'chosenBeforeMove':clock(),'actualorigin':here,'near':None,'far':far,
                'selected':'far','reason':'complete fallback has no prebound near; no stay or nav'})
        return far_retreat(b,b.observe(),route)
    j=min(range(len(points)),key=lambda j:math.dist([points[j][k] for k in ('x','y','z')],near))
    if math.dist([points[j][k] for k in ('x','y','z')],near)>1:
        raise RuntimeError('near recovery missing prebound split')
    route_hash=hashlib.sha256(json.dumps(points,sort_keys=True).encode()).hexdigest()
    record({'chosenBeforeMove':clock(),'actualorigin':here,'near':near,'far':far,
            'selected':'near_then_far_if_combat_or_risk','reason':'prebound two-stage route',
            'points_sha256':route_hash,'route_points':len(points)})
    b.rpc('bridge.stop_attack',{})
    sent=[]
    for chunk in _chunks(points[:j+1],here,max_segment=7,max_total=7):
        if not _chunk_ok(chunk,here):raise RuntimeError('near prefix bridge rejected')
        reply=b.rpc('bridge.follow_path',{'points':chunk,'run':True});sent.append(reply)
        if 'error' in reply:raise RuntimeError('near prefix movement rejected')
        landing=reply.get('result',{}).get('submittedPosition')
        if not landing:raise RuntimeError('near prefix accepted landing missing')
        b.submitted_position=list(landing[:3]);here=list(landing[:3]);state=b.drain()
        if state['self'].get('ghost') or state['self'].get('health',0)<=0:
            raise RuntimeError('near prefix death requires corpse recovery')
    # No dwell while still in combat: continue far suffix immediately.
    state=b.drain()
    # A still-engaged selected attacker is not an "extra" attacker. Do not
    # invoke the stationary-clearance assessor until combat is actually false;
    # the already-bound far suffix must remain executable on this path.
    clear=False
    if state['self'].get('in_combat') is False:
        try:
            clear=risk(state,here)
        except RuntimeError:
            clear=False
    if choose_near(state,clear):
        from agent_wow_escape_control import _SampleView
        confirm=OutOfCombatConfirmator(confirmations=3,min_seconds=0)
        for _ in range(3):
            state=b.drain();me=state['self']
            if state['self'].get('in_combat') is not False:break
            try: safe=risk(state,here)
            except Exception: safe=False
            if not choose_near(state,safe):break
            sample={'hp':me['health'],'ghost':me['ghost'],'in_combat':me['in_combat'],'transport_poll':state['transport_poll']}
            confirm.observe(_SampleView(sample),monotonic())
        if confirm.confirmed:
            record({'epoch':clock(),'actual':here,'selected':'near_arrived_clear',
                    'scope':'conditional clear, target may return; fresh risk required before rest'})
            return {'combat_cleared':True,'outcome':'near_clear','movement':sent,'route':route}
    record({'chosenBeforeMove':clock(),'actualorigin':here,'near':near,'far':far,
            'selected':'far','reason':'near stillcombat/unknown/risk; no wait or nav'})
    suffix=dict(route,origin=here,points=[dict(zip(('x','y','z'),here))]+points[j+1:])
    return far_retreat(b,b.observe(),suffix)
