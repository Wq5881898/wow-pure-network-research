"""Read-only comparison of two pinned Asq upper-to-lower walks."""
import argparse
import hashlib
import io
import json
import math
from pathlib import Path
import re

from tools.flight_evidence import Reader, constants, movement, packet_stream
from tools.asq_lift import platforms, require, animation, height
from tools.motion_replay import document


def walk(folder,root,ref,up=False):
    name='ref01' if ref else 'net01'
    prefix='asq_20261222_lift_up' if up else 'asq_20261221_lift_walk'
    raw=(folder/f'{prefix}_{name}.pkt').read_bytes()
    digest=('7ed93d2a122620f6a957c2d115689f16a06e76748eee1c7beb39f5aa4e1844b2' if ref else
            'ffeb1bde3bf1eb3d0bcfa395fb36668dd7b9cb0dff9f227ed4b525537124402c')
    if up:
        digest=('44c78c52d95d817aad537d9ca37fcfb67f2a991b143e95caaecd89e023a436a0' if ref else
                '325c2efaaf1222744ecbd55c4260f8664942f842e8f00dbadfe6b01559a3daac')
    require(hashlib.sha256(raw).hexdigest()==digest,'wrong capture')
    game=root/'src/server/game'
    codes=constants(game/'Server/Protocol/Opcodes.h')
    flags=constants(game/'Entities/Unit/UnitDefines.h')
    path=animation(root/'build/bin/Debug/data/dbc')
    rows=list(packet_stream(io.BytesIO(raw)))
    require(len({p[2] for p in rows})==1,'mixed sessions')
    (anchor,guid,base),=[(t-progress,g,b) for d,t,_,op,data in rows if d==b'SMSG'
                           for g,b,progress in platforms(op,data)]
    first,last=(132,347) if ref else (76,193)
    if up:
        first,last=(637,875) if ref else (67,173)
    expected=['MSG_MOVE_START_FORWARD','MSG_MOVE_HEARTBEAT','CMSG_MOVE_CHNG_TRANSPORT',
              'MSG_MOVE_HEARTBEAT','MSG_MOVE_STOP','MSG_MOVE_START_STRAFE_RIGHT',
              'MSG_MOVE_HEARTBEAT','CMSG_MOVE_CHNG_TRANSPORT','MSG_MOVE_STOP_STRAFE']
    if up:
        expected.pop(1)
        expected[4]='MSG_MOVE_START_STRAFE_LEFT'
    attach=expected.index('CMSG_MOVE_CHNG_TRANSPORT')
    detach=len(expected)-2
    stop=expected.index('MSG_MOVE_STOP')
    samples=[]
    moves=[]
    offsets=[]
    for i in range(first,last+1):
        d,t,_,op,data=rows[i-1]
        if d==b'CMSG' and op in [codes[k] for k in expected+['MSG_MOVE_FALL_LAND','MSG_MOVE_JUMP']]:
            j=len(moves)
            require(j<len(expected) and op==codes[expected[j]],f'wrong event #{i}')
            r=Reader(data)
            require(r.guid()=='10','wrong mover')
            m=movement(r,flags,allow_transport=True);r.end()
            require(not m['airborne'] and not m['flying'] and not m['can_fly'],'not walking')
            ride=m.get('transport')
            require(bool(ride)==(attach<=j<=detach),'transport layout')
            if ride:
                require(ride['guid']==('0' if j==detach else guid) and ride['seat']==-1,'binding')
                phase=ride['time']
                lower=(j<=stop)==up
                require(abs((t-anchor)%30033-phase)<100 and (15000<=phase<20000 if lower else 0<=phase<5000),'not stopped')
                x,y,z,o=ride['local_xyzo']
                sn,cs=math.sin(base[3]),math.cos(base[3])
                pos=[base[0]+cs*x-sn*y,base[1]+sn*x+cs*y,base[2]+height(path,phase)+z]
                if j==detach:
                    require(ride['local_xyzo']==m['xyz']+[m['o']],'detachment coordinates')
                else:
                    # B #640 catches a transient rim step before reaching deck height.
                    local_z=-.24675 if up and ref and j==attach else .04
                    require(math.dist(pos,m['xyz'])<.001 and abs(z-local_z)<.001 and
                            abs(math.remainder(base[3]+o-m['o'],2*math.pi))<.001,'local projection')
            moves.append(m)
            state='transport' if attach<=j<detach else 'ground'
            origin='client_sent' if ref else 'bridge_sent'
            xyz,yaw=m['xyz'],m['o']
        elif d==b'SMSG' and op==codes['SMSG_MESSAGECHAT'] and data[:25]==bytes(25):
            r=Reader(data);r.take(25);text=r.take(r.u32()).rstrip(b'\0').decode();r.u8();r.end()
            if text.startswith('Transport offset: '):
                offsets.append(list(map(float,text.split(': ')[1].split(', '))))
            match=re.fullmatch(r'X: (\S+) Y: (\S+) Z: (\S+) Orientation: (\S+)',text)
            if not match:continue
            *xyz,yaw=map(float,match.groups())
            state='ground' if len(moves)==len(expected) else 'transport'
            origin='server'
        else:continue
        sample=dict(t=t-rows[first-1][1],seq=i,xyz=xyz,o=yaw,origin=origin,state=state)
        if samples and sample['t']-samples[-1]['t']>3000:sample['break_before']=True
        samples.append(sample)
    require(len(moves)==len(expected) and len(offsets)>=(1 if up and ref else 2) and all(v==offsets[0] for v in offsets),'ride evidence')
    require(samples[-1]['origin']=='server' and math.dist(samples[-1]['xyz'],moves[-1]['xyz'])<.001,'exit GPS')
    travel=moves[stop+1]['xyz'][2]-moves[stop]['xyz'][2]
    require(abs(travel-(61.244315 if up else -61.244315))<.001,'travel')
    require(moves[stop]['transport']['local_xyzo']==moves[stop+1]['transport']['local_xyzo'],'ride drift')
    for j in ([stop] if up and ref else [stop,stop+1]):
        require(any(s['origin']=='server' and math.dist(s['xyz'],moves[j]['xyz'])<.001 for s in samples),'missing stop GPS')
    return moves,document(samples,1,'thunder-bluff',('Asq lift up ' if up else 'Asq lift walk ')+name)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,default=Path('C:/Azerothcore/azerothcore-wotlk'))
    parser.add_argument('--export',type=Path)
    parser.add_argument('--up',action='store_true')
    args=parser.parse_args()
    folder=Path('results/pure_network')
    ref,_=walk(folder,args.root,True,args.up)
    net,doc=walk(folder,args.root,False,args.up)
    require([m['flags'] for m in ref]==[m['flags'] for m in net],'flag sequence')
    print('samples',len(doc['samples']),'endpoint difference',math.dist(ref[-1]['xyz'],net[-1]['xyz']))
    if args.export:
        with args.export.open('x') as f:json.dump(doc,f,allow_nan=False,indent=2)
