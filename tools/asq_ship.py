"""Isolated Ratchet ↔ Booty Bay trials. Use server geometry, not visual bobbing."""
import base64
import io
import math
from pathlib import Path
import re
import struct
import time

from agent_wow_surface import create_default_motion_solver
from agent_wow_worldstate import updates, decompress
from asq_lift import require
from flight_evidence import packet_stream


STAGE=(-993.780195,-3828.825057,5.618671,4.194285)
RETURN_STAGE=(-14278.455259,568.342357,6.396984,1.248268)
BERTH={1:(-1005.6134,-3841.6477,0,2.6234884),0:(-14277.7451,582.86615,0,2.8190644)}
PERIOD=231110
ZEP_PERIOD=239262
ZEP_STAGE={1:(1322.600977,-4652.49601,53.82851,4.8073),0:(2065.962006,286.821436,97.03141,2.87231)}
ZEP_BERTH={1:(1318.1068,-4658.0469,71.86043,4.8073),0:(2062.376,292.99805,114.97295,2.87231)}


def deck_mesh(data,zeppelin=False):
    # GroupModel VERT/TRIM (WorldModel.cpp); retain the reviewed central lane.
    raw=(data/'vmaps'/('Transport_Zeppelin.wmo.vmo' if zeppelin else 'Transportship.wmo.vmo')).read_bytes()
    require(raw[:8]==b'VMAP_4.8','ship model version')
    triangles=[]
    for match in re.finditer(b'VERT',raw):
        i=match.start()+12
        j=i+12*struct.unpack_from('<I',raw,i-4)[0]
        require(raw[j:j+4]==b'TRIM','ship mesh layout')
        vertices=list(struct.iter_unpack('<fff',raw[i:j]))
        count=struct.unpack_from('<I',raw,j+8)[0]
        for indices in struct.iter_unpack('<III',raw[j+12:j+12+12*count]):
            tri=[vertices[k] for k in indices]
            x,y,z=zip(*tri)
            if zeppelin:
                if min(x)<=-4.7 and max(x)>=-5.5 and min(y)<.7 and max(y)>-3.5 and min(z)<-15.7 and max(z)>-18.1:
                    triangles.append(tri)
                continue
            if min(x)>-3.5 or max(x)<-4.35 or min(y)>13 or max(y)<-13:
                continue
            require(min(z)>8.1 or max(z)<6.15,'obstructed deck lane')
            if max(z)>5.5 and min(z)<6.15:
                triangles.append(tri)
    return triangles


def floor_at(mesh,x,y,zeppelin=False):
    require((-5.19<x<-5.01) if zeppelin else (-4.02<x<-3.85),'outside reviewed lane')
    heights=[]
    for (a,b,c),(d,e,f),(g,h,j) in mesh:
        det=(e-h)*(a-g)+(g-d)*(b-h)
        if abs(det)<1e-8:continue
        u=((e-h)*(x-g)+(g-d)*(y-h))/det
        v=((h-b)*(x-g)+(a-g)*(y-h))/det
        if min(u,v,1-u-v)>=-1e-6:heights.append(c*u+f*v+j*(1-u-v))
    require(heights and ((-18.05<max(heights)<-17.6) if zeppelin else (5.7<max(heights)<6.15)),'no deck support')
    return max(heights)


def profile(mesh,surface,origin,base,enter,reverse=False,zeppelin=False):
    times=[0,500,590,1090,1297] if enter else [0,500,1000,1500,2000,2500,2900,3150]
    change=2 if enter else 6
    if reverse:
        times=[0,343,843,870] if enter else [0,500,1000,1500,2000,2500,2950,3070,3250,3550]
        change=1 if enter else 7
    require(surface.map_id==int(enter!=reverse),'wrong pier map')
    x,y,z,o=origin
    if zeppelin:
        o+=(-1 if enter else 1)*math.pi/2
        times=[0,500,650,1150] if enter else [0,460,600,1100,1150]
        change=2
    cs,sn=math.cos(base[3]),math.sin(base[3])
    def point(dist):return (x+math.cos(o)*dist,y+math.sin(o)*dist,z)
    def deck(pos):
        dx,dy=pos[0]-base[0],pos[1]-base[1]
        return floor_at(mesh,dx*cs+dy*sn,dy*cs-dx*sn,zeppelin)+base[2]
    deck_range=(range(48,126) if enter else range(0,414)) if reverse else (range(82,186) if enter else range(0,406))
    if zeppelin:deck_range=range(91,165) if enter else range(0,71)
    for i in deck_range:deck(point(i*.05))
    samples=[point(ms*.007+k*.05) for ms in times for k in range(4)]
    dock=range(change*4) if enter else range(change*4,len(samples))
    pts=[samples[i] for i in dock]
    hits=surface.vmap.query_heights(surface.map_id,pts,z_offset=1.2,max_dist=2.5)
    model='Ratchet_Dock.wmo' if surface.map_id==1 else 'Bootybay.wmo'
    if zeppelin:model='Orczeppelinhouse_Durotar01.wmo' if surface.map_id==1 else 'Lorderonzeppelin.wmo'
    require(len(hits)==len(pts) and all(h.get('model')==model and h['slope_deg']<20 for h in hits),'dock support')
    require(surface.line_of_sight(point(0),point(times[-1]*.007),eye_height=1.4,target_height=1.4,use_cache=False) is True,'pier blocked')
    floors=dict(zip(dock,[h['z'] for h in hits]))
    values=[floors[i] if i in floors else deck(pt) for i,pt in enumerate(samples)]
    require(abs(values[0]-z)<.004 and all(abs(a-b)<.05 for a,b in zip(values[::4],values[3::4])),'support mismatch')
    return values


def anchor(backend,since,zeppelin=False):
    entry,display,period=(164871,3031,ZEP_PERIOD) if zeppelin else (20808,3015,PERIOD)
    for pkt in reversed(backend.packets):
        if pkt['sequence']<=since:break
        if pkt['opcode'] not in (0xa9,0x1f6):continue
        data=base64.b64decode(pkt['payload_base64'])
        for obj in updates(decompress(data) if pkt['opcode']==0x1f6 else data):
            fields=obj.get('fields',{})
            if obj.get('type_id')==5 and fields.get('3')==entry:
                require(fields.get('8')==display and fields.get('16')==period,'wrong ship model or period')
                mv=obj['movement']
                return pkt['sequence'],pkt['monotonic_ms'],obj['guid'],mv['transport_progress_ms'],mv['position_xyzo']


def ship_test(backend,phase,capture,size,reverse=False,zeppelin=False):
    import agent_wow_session as session
    data=Path(session.MMAPS).parent
    mesh=deck_mesh(data,zeppelin)
    departure=int(not reverse)
    destination=1-departure
    stages=ZEP_STAGE if zeppelin else {1:STAGE,0:RETURN_STAGE}
    berth=ZEP_BERTH if zeppelin else BERTH
    period=ZEP_PERIOD if zeppelin else PERIOD
    entry=164871 if zeppelin else 20808
    stage=stages[departure]
    if reverse:
        # Both home and Booty Bay are map 0. Stage on map 1 first so the
        # return to map 0 includes a fresh, stationary ship creation packet.
        profile(mesh,backend.surface_solver.surface,stage,berth[0],True,True,zeppelin)
    def live():
        st=backend.drain();me=st.get('self') or {}
        require(str(me.get('guid'))=='10' and me.get('health')==1793 and me.get('in_combat') is False and
                me.get('player_flags')==8 and not me.get('ghost'),'ship safety gate')
        return st
    def records():
        with capture.open('rb') as f:
            head=f.read(66);f.seek(size)
            return list(packet_stream(io.BytesIO(head+f.read())))
    def gps():
        before=len(records());phase('lift-gps')
        for _ in range(12):
            time.sleep(.15)
            recent=records()[before:]
            lines=[b[29:-2].decode('ascii',errors='ignore') for d,t,peer,op,b in recent if op==0x96 and b[:25]==bytes(25)]
            coords=[re.fullmatch(r'X: (\S+) Y: (\S+) Z: (\S+) Orientation: (\S+)',s) for s in lines]
            if any(coords) and any(s.startswith('GroundZ:') for s in lines):
                offsets=[list(map(float,s.split(': ')[1].split(', '))) for s in lines if s.startswith('Transport offset: ')]
                return list(map(float,next(m for m in coords if m).groups())),offsets
        raise RuntimeError('GPS timeout')
    # Schedule the transfer from the current server packet clock, then require
    # a fresh stationary ship create at Ratchet before taking even one step.
    # The first capture frame is the packetlog confirmation. The ship GPS
    # command is intentionally unavailable until the staging transfer.
    ref,index=('zep',319) if zeppelin else ('ship',455)
    with (capture.parent/f'asq_20261222_{ref}_ref01.pkt').open('rb') as f:
        _,tick,_,op,raw=list(packet_stream(f))[index-1]
    ship,=[e for e in updates(decompress(raw) if op==0x1f6 else raw) if e.get('fields',{}).get('3')==entry]
    estimate=(records()[-1][1]-tick+ship['movement']['transport_progress_ms'])%period
    schedule=(171000 if reverse else 51000) if zeppelin else (161000 if reverse else 46000)
    delay=((schedule-estimate)%period)/1000
    print('wait for ship',delay,flush=True)
    until=time.monotonic()+delay
    while time.monotonic()<until:
        live();time.sleep(min(1,max(0,until-time.monotonic())))
    first=backend.cursor
    phase('zep-stage' if zeppelin else 'ship-stage')
    try:
        time.sleep(4);st=live()
        require(backend.current_map_id==1 and math.dist(backend.submitted_position[:3],stages[1][:3])<.003 and
                st['self']['movement']['speeds'][1]==7,'not on dock')
        if reverse:
            first=backend.cursor
            phase('zep-return-stage' if zeppelin else 'return-stage');time.sleep(4);st=live()
            require(backend.current_map_id==0 and math.dist(backend.submitted_position[:3],stage[:3])<.003 and
                    st['self']['movement']['speeds'][1]==7,'not on Booty Bay pier')
        proof=anchor(backend,first,zeppelin)
        require(proof is not None,'no live ship create')
        seq,t,guid,pr,base=proof
        require(math.dist(base,berth[departure])<.04 and abs(base[3]-berth[departure][3])<.001,'not berthed')
        heights=profile(mesh,backend.surface_solver.surface,stage,base,True,reverse,zeppelin)
        phase('ship-in',liftGuid=guid,liftSeq=str(seq),progressMs=pr,base=base,heights=heights)
        backend.on_transport=True
        pos,offsets=gps();require(len(offsets)==1 and math.dist(pos[:3],backend.submitted_position)<.005,'boarding GPS')
        print('boarded',pos,offsets,flush=True)
        boundary=backend.cursor
        deadline=time.monotonic()+105
        while time.monotonic()<deadline:
            time.sleep(.5);st=live()
            if backend.current_map_id==destination and not backend.transfer_pending and st.get('transport_passenger'):break
        else:raise RuntimeError('passenger arrival timeout')
        arrival=st['transport_passenger']
        require(arrival['transport_entry']==entry and arrival['orig_map']==departure and
                st['self']['movement']['transport']['guid']==guid,'arrival mismatch')
        seq,t,ship,pr,_=anchor(backend,boundary,zeppelin)
        require(ship==guid,'ship changed')
        print('crossed',arrival,flush=True)
        deadline=time.monotonic()+65
        window=(50000,62000) if reverse else (166000,178000)
        if zeppelin:window=(54000,61000) if reverse else (176000,186000)
        while time.monotonic()<deadline:
            st=live()
            if window[0]<=(pr+backend.stream_now()-t)%period<=window[1]:break
            time.sleep(.35)
        else:raise RuntimeError('missed arrival berth')
        prev,_=gps();time.sleep(.6);pos,offsets=gps()
        require(len(offsets)==1 and math.dist(pos,prev)<.002 and math.dist(offsets[0],arrival['local_xyzo'])<.011,'moving ship')
        x,y,z,o=arrival['local_xyzo'];yaw=(pos[3]-o)%math.tau
        base=[pos[0]-x*math.cos(yaw)+y*math.sin(yaw),pos[1]-x*math.sin(yaw)-y*math.cos(yaw),pos[2]-z if zeppelin else 0,yaw]
        require(math.dist(base,berth[destination])<.04 and abs(pos[2]-z-berth[destination][2])<.002,'wrong berth')
        heights=profile(mesh,backend.surface_solver.surface,pos,base,False,reverse,zeppelin)
        live()
        phase('ship-out',liftGuid=guid,liftSeq=str(seq),progressMs=pr,base=base,heights=heights,passenger=pos)
        end,off=gps()
        require(not off and math.dist(end[:3],backend.submitted_position)<.005,'exit GPS')
        print('pier',end,flush=True)
    finally:
        deadline=time.monotonic()+12
        while backend.transfer_pending and time.monotonic()<deadline:
            time.sleep(.25);backend.drain()
        before=backend.cursor
        phase('home');time.sleep(4);state=live()
        # Home ends the ship RPC capability. Use the server's actual near
        # teleport or NEW_WORLD, rather than issuing a post-home ship command.
        home=[e for e in state['event_log'] if e['sequence']>before and
              (e['kind']=='new_world' or (e['kind']=='teleport_ack' and str(e.get('guid'))=='10'))]
        require(len(home)==1 and not home[0].get('movement_flags',0)&0x200 and
                backend.current_map_id==0 and not backend.on_transport and not backend.transfer_pending and
                math.dist(home[0]['position_xyzo'][:3],[1125.436157,-1761.194702,62.1594])<.005 and
                math.dist(backend.submitted_position[:3],home[0]['position_xyzo'][:3])<.005,'home transfer')
        print('home confirmed',home[0]['kind'],flush=True)
