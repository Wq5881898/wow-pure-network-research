"""Isolated Thunder Bluff 4170: use the session's own object creation clock."""
import base64
import math
from pathlib import Path
import struct
import time

from agent_wow_surface import create_default_motion_solver
from agent_wow_worldstate import updates, decompress


def require(ok,why):
    if not ok:
        raise RuntimeError(why)


def animation(dbc):
    def read(name,fmt):
        raw=(dbc/f'Transport{name}.dbc').read_bytes()
        magic,n,fields,size,strings=struct.unpack_from('<4s4I',raw)
        require(magic==b'WDBC' and size==struct.calcsize(fmt) and len(raw)==20+n*size+strings,'DBC format')
        return [r for r in struct.iter_unpack(fmt,raw[20:20+n*size]) if r[1]==4170]
    require(not read('Rotation','<IIIffff'),'rotating lift')
    nodes=read('Animation','<IIIfffI')
    require(all(max(abs(r[3]),abs(r[4]))<.001 for r in nodes),'lateral travel')
    path=sorted((r[2],r[5]) for r in nodes)
    require(path[:2]==[(0,0.),(5000,0.)] and path[-1]==(30033,0.) and
            all(b[0]>a[0] for a,b in zip(path,path[1:])),'unknown stop schedule')
    return path


def height(path,ms):
    phase=ms%path[-1][0]
    for (t,z),(end,target) in zip(path,path[1:]):
        if t<=phase<end:
            return z+(target-z)*(phase-t)/(end-t)
    raise ValueError('unknown lift phase')


def platforms(op,data):
    if op not in (0xa9,0x1f6):
        return
    for obj in updates(decompress(data) if op==0x1f6 else data):
        fields=obj.get('fields',{})
        if obj.get('type_id')!=5 or fields.get('3')!=4170 or fields.get('8')!=360:
            continue
        mv=obj['movement']
        base=mv['position_xyzo']
        if math.dist(base,[-1286.24,189.72,130.08,-1.07338])>.0001:
            continue
        require(0<=mv['transport_progress_ms']<30033 and int(obj['guid'])>0,'invalid platform')
        yield obj['guid'],base,mv['transport_progress_ms']


def walk_support(surface,origin,exit_side=False,up=False):
    # The gap between these two static floors is supported only by 4170.
    # #134/#135 and #330/#333 bracket the actual changes of support.
    x,y,_=origin
    yaw=math.radians((300 if exit_side else 210) if up else (30 if exit_side else 120))
    z=68.55182 if exit_side!=up else 129.993912
    distances=range(50,84) if exit_side else range(37)
    points=[(x+.1*d*math.cos(yaw),y+.1*d*math.sin(yaw),z) for d in distances]
    hits=surface.vmap.query_heights(1,points,z_offset=.6,max_dist=1.2)
    require(len(hits)==len(points) and all(h.get('model')=='Lowermesac.wmo' and
            abs(h['z']-z)<.002 and h['slope_deg']<1 for h in hits),'missing station support')
    require(surface.line_of_sight(points[0],points[-1],eye_height=1,target_height=1,use_cache=False) is True,'station blocked')
    return hits[0]['z']


def lift_test(backend,phase,walk=False,up=False):
    import agent_wow_session as session
    path=animation(Path(session.MMAPS).parent/'dbc')
    stage=(-1282.24,182.791797,129.993912) if walk else (-1310.,190.,59.227744)
    if up:
        require(walk and abs(height(path,16000)+61.244316)<.001 and height(path,16000)==height(path,19000),'lower stop schedule')
        stage=(-1279.234,193.6852,68.55182)
    departure=15000 if up else 0
    arrival=15000-departure
    pre=create_default_motion_solver(1,mmaps_dir=session.MMAPS)
    try:
        support=pre.surface.sample_batch([stage])[0]
        if walk:
            walk_support(pre.surface,stage,up=up)
            walk_support(pre.surface,(-1286.3328,189.58665,68.87566) if up else (-1286.2056,189.6602,68.8757),True,up)
        require(support.source==('vmap' if walk else 'map') and support.water_depth==0 and support.slope_deg<5 and
                abs(support.z-stage[2])<.005 and pre.surface.line_of_sight(stage,(*stage[:2],stage[2]+4),
                eye_height=.05,target_height=0,use_cache=False) is True,'stage unsupported')
    finally:
        pre.surface.close()

    def wait_map(region,point):
        deadline=time.monotonic()+12
        while time.monotonic()<deadline:
            time.sleep(.25)
            backend.drain()
            if backend.current_map_id==region and not backend.transfer_pending:
                time.sleep(3)
                me=backend.drain()['self']
                require(str(me['guid'])=='10' and me['health']==1793 and me['in_combat'] is False and
                        me['player_flags']==8 and math.dist(backend.submitted_position[:3],point)<.005 and
                        math.dist(me['movement']['position_xyzo'][:3],point)<.01,'transfer gate')
                return
        raise RuntimeError('transfer timeout')

    first=backend.cursor
    phase('up-stage' if up else 'walk-stage' if walk else 'lift-stage')
    try:
        wait_map(1,stage)
        found=[(pkt,*platform) for pkt in backend.packets if pkt['sequence']>first
               for platform in platforms(pkt['opcode'],base64.b64decode(pkt['payload_base64']))]
        require(len(found)==1,'no unique live lift')
        pkt,guid,base,progress=found[0]
        print('lift anchor',pkt['sequence'],progress,base,flush=True)
        deadline=time.monotonic()+32
        while time.monotonic()<deadline:
            me=backend.drain()['self']
            require(me['health']==1793 and me['in_combat'] is False and backend.current_map_id==1 and
                    not backend.transfer_pending and math.dist(backend.submitted_position[:3],stage)<.005,'stage changed')
            at=int(progress+backend.stream_now()-pkt['monotonic_ms'])%path[-1][0]
            if 1150<=at-departure<=2050 and height(path,at)==height(path,departure):
                break
            time.sleep(.18)
        else:
            raise RuntimeError('departure stop unavailable')
        if walk:
            floor=walk_support(backend.surface_solver.surface,stage,up=up)
            require(backend.state['self']['movement']['speeds'][1]==7,'unexpected run speed')
            phase('walk-in',liftGuid=guid,liftSeq=str(pkt['sequence']),progressMs=progress,base=base,floorZ=floor)
            backend.on_transport=True
            center=backend.submitted_position[:3]
            require(math.dist(center,[-1286.24,189.72,130.12+height(path,departure)])<(.3 if up else .16),'missed center')
            exit_floor=walk_support(backend.surface_solver.surface,center,True,up)
            deadline=time.monotonic()+19
            last=-2000
            while time.monotonic()<deadline:
                me=backend.drain()['self']
                require(me['health']==1793 and me['in_combat'] is False and backend.current_map_id==1,'ride interrupted')
                at=int(progress+backend.stream_now()-pkt['monotonic_ms'])%path[-1][0]
                if 1100<=at-arrival<=1800 and height(path,at)==height(path,arrival):
                    phase('lift-gps')
                    phase('walk-out',floorZ=exit_floor)
                    backend.on_transport=False
                    time.sleep(.4)
                    phase('lift-gps')
                    time.sleep(.5)
                    end=backend.submitted_position[:3]
                    support=backend.surface_solver.surface.sample_batch([tuple(end)])[0]
                    require(support.source=='vmap' and abs(end[2]-support.z)<.002,'exit support')
                    return
                if (at-last)%path[-1][0]>=2000:
                    phase('lift-gps')
                    last=at
                time.sleep(.16)
            raise RuntimeError('missed arrival stop')
        phase('lift-board',liftGuid=guid,liftSeq=str(pkt['sequence']),progressMs=progress,base=base)
        backend.on_transport=True
        # No path requests while aboard. Sample actual server positions;
        # the stationary spawn and the animation model are not observations.
        for _ in range(17):
            time.sleep(2)
            me=backend.drain()['self']
            require(me['health']==1793 and me['in_combat'] is False and backend.current_map_id==1,'ride interrupted')
            phase('lift-gps')
    finally:
        phase('home')
        wait_map(0,(1125.436157,-1761.194702,62.1594))
        backend.on_transport=False
