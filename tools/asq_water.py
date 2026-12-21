"""Single reviewed Asq corridor, dry launch -> hover -> swim -> shallow support."""
import math
import time
from agent_wow_surface import create_default_motion_solver, movement_control_block_reason


def check(ok, message):
    if not ok:
        raise RuntimeError(message)


def corridor(solver, x, y, z):
    solver.bind_character_profile(race=1, gender=1)
    surface = solver.surface
    check(solver.map_id == 1 and surface.terrain and surface.vmap and abs(x+860)<.02
          and -5076<y<-5074.9 and 4.7<z<5.3, 'unreviewed water column')
    depth = solver.swim_depth
    check(abs(depth-1.4347)<.0001, 'unexpected swim profile')
    def clear(a,b):
        check(surface.line_of_sight(a,b,eye_height=.01,target_height=0,use_cache=False) is True,
              'occluded water corridor')
    clear([x,-5045,2.646288],[x,-5045,z])
    clear([x,-5045,z],[x,y,z])
    clear([x,y,z],[x,y,-depth-1.3])
    ys = [y] + [-5074+i*.25 for i in range(33)] + [-5065.7] + [-5065.5+i*.25 for i in range(83)]
    refs = [(x,v,surface.terrain.terrain_sample(x,v)['ground_z']) for v in ys]
    samples = surface.sample_batch(refs)
    check(len(samples)==len(ys) and samples[0].water_depth>3.7, 'sea bed')
    for s in samples:
        check(s.source=='map' and 0<=s.slope_deg<40 and abs(s.z-s.ground_z)<.005 and
              (s.liquid_z is None or (s.liquid_kind==2 and s.liquid_z==0)), 'support '+str(s))
    contact = ys.index(-5065.7)
    check(all(s.water_depth>depth for s in samples[:contact]) and
          all(s.water_depth<=depth for s in samples[contact:]) and samples[-1].water_depth==0,
          'unexpected shoreline')
    clear([x,y,-depth],[x,ys[contact],samples[contact].z])
    return samples,contact,depth


def water_test(backend,phase):
    import agent_wow_session as session
    pre = create_default_motion_solver(1,mmaps_dir=session.MMAPS)
    try:
        corridor(pre,-860,-5075,4.9)
    finally:
        pre.surface.close()

    def live(region):
        st=backend.drain()
        me=st['self']
        check(st['login']['map']==region==backend.current_map_id and not backend.transfer_pending
              and str(me['guid'])=='10' and me['health']==1793 and me['player_flags']==8
              and not me['ghost'] and me['in_combat'] is False and not movement_control_block_reason(backend)
              and not getattr(backend,'on_transport',False), 'coast live gate')
        return me

    def transfer(name,region,expected):
        phase(name)
        deadline=time.monotonic()+12
        while time.monotonic()<deadline:
            time.sleep(.3)
            backend.drain()
            if backend.current_map_id==region and not backend.transfer_pending:
                time.sleep(3)
                me=live(region)
                check(math.dist(backend.submitted_position[:3],expected)<.005 and
                      math.dist(me['movement']['position_xyzo'][:3],expected)<.01, 'transfer position')
                return me
        raise RuntimeError('transfer timeout')

    me=transfer('beach',1,[-860,-5045,2.646288])
    speeds=me['movement']['speeds']
    check(speeds[1]==speeds[5]==7 and abs(speeds[3]-4.722222)<.0001, 'coast speed')
    solver=backend.surface_solver
    samples,_,_=corridor(solver,-860,-5075,4.9)
    def run(name,floor):
        phase(name,floorZ=floor,supportXy=backend.submitted_position[:2])
    run('enable',samples[-1].z)
    run('offshore',samples[-1].z)
    time.sleep(.7)
    live(1)
    x,y,z=backend.submitted_position[:3]
    samples,index,depth=corridor(solver,x,y,z)
    run('splash',-depth)
    live(1)
    start=backend.submitted_position[:3]
    check(start[:2]==[x,y] and -2.8<start[2]<=-depth+.0001, 'swim entry')
    # Keep the actual immersion until rising terrain supports the character.
    # End the last swimming segment exactly at the checked contact point.
    route=[]
    for i,s in enumerate(samples[1:],1):
        height=max(start[2],s.z) if i<index else s.z
        route.append(dict(x=x,y=s.y,z=height))
    run('ashore',samples[index].z)
    result=backend.rpc('bridge.follow_path',dict(run=True,points=route,
                       swimSegments=[i<index for i in range(len(route))],recordMotion=True))
    if 'error' in result:
        raise RuntimeError('coast movement: '+str(result['error'].get('message',''))[:140])
    end=result['result']['submittedPosition'][:3]
    backend.submitted_position=end
    print('coast',end,flush=True)
    check(math.dist(end,[x,-5045,samples[-1].z])<.005,'shore not reached')
    live(1)
    run('home',samples[-1].z)
    deadline=time.monotonic()+12
    while time.monotonic()<deadline:
        time.sleep(.3)
        backend.drain()
        if backend.current_map_id==0 and not backend.transfer_pending:
            time.sleep(3)
            live(0)
            check(math.dist(backend.submitted_position[:3],[1125.436157,-1761.194702,62.1594])<.005,'home position')
            return
    raise RuntimeError('return timeout')
