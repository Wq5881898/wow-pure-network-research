"""Short stationary wait for the already selected unique approaching attacker."""
import math,time
from agent_wow_attackers import active_attackers
from agent_wow_combat_control import estimated_position


def await_contact(b, selected, route, timeout=2.0, clock=time.monotonic, sleep=time.sleep):
    deadline=clock()+timeout; samples=[]
    while True:
        state=b.drain(); me=state['self']; here=list(b.submitted_position[:3])
        aa=active_attackers(state,'9')
        route_ok=bool(route and route.get('points') and math.dist(route['origin'],here)<.15)
        if (not route_ok or not state.get('transport_poll',{}).get('caught_up')
                or me.get('ghost') or me.get('health',0)<me.get('max_health',394)*.7
                or {a['guid'] for a in aa}!={selected}):
            return {'ready':False,'reason':'await identity/health/route/transport rejected','await_samples':samples}
        gate=b._contact_gate(seconds=0); samples.append(gate)
        if gate.get('ready'):return dict(gate,await_samples=samples)
        target=aa[0];motion=target.get('server_motion') or {};pos,_=estimated_position(target,b.stream_now())
        path=motion.get('path_xyz') or []
        closing=bool(path and math.dist(here,path[-1][:3])<math.dist(here,pos[:3]))
        if not closing or clock()>=deadline:
            return dict(gate,await_samples=samples,await_reason='not closing or bounded wait expired')
        sleep(.1)
