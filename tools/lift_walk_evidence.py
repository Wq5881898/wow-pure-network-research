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


def walk(folder,root,ref):
    name='ref01' if ref else 'net01'
    raw=(folder/f'asq_20261221_lift_walk_{name}.pkt').read_bytes()
    digest=('7ed93d2a122620f6a957c2d115689f16a06e76748eee1c7beb39f5aa4e1844b2' if ref else
            'ffeb1bde3bf1eb3d0bcfa395fb36668dd7b9cb0dff9f227ed4b525537124402c')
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
    expected=['MSG_MOVE_START_FORWARD','MSG_MOVE_HEARTBEAT','CMSG_MOVE_CHNG_TRANSPORT',
              'MSG_MOVE_HEARTBEAT','MSG_MOVE_STOP','MSG_MOVE_START_STRAFE_RIGHT',
              'MSG_MOVE_HEARTBEAT','CMSG_MOVE_CHNG_TRANSPORT','MSG_MOVE_STOP_STRAFE']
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
            require(bool(ride)==(2<=j<=7),'transport layout')
            if ride:
                require(ride['guid']==('0' if j==7 else guid) and ride['seat']==-1,'binding')
                phase=ride['time']
                require(abs((t-anchor)%30033-phase)<100 and (0<=phase<5000 if j<5 else 15000<=phase<20000),'not stopped')
                x,y,z,o=ride['local_xyzo']
                sn,cs=math.sin(base[3]),math.cos(base[3])
                pos=[base[0]+cs*x-sn*y,base[1]+sn*x+cs*y,base[2]+height(path,phase)+z]
                if j==7:
                    require(ride['local_xyzo']==m['xyz']+[m['o']],'detachment coordinates')
                else:
                    require(math.dist(pos,m['xyz'])<.001 and abs(z-.04)<.001 and
                            abs(math.remainder(base[3]+o-m['o'],2*math.pi))<.001,'local projection')
            moves.append(m)
            state='transport' if 2<=j<7 else 'ground'
            origin='client_sent' if ref else 'bridge_sent'
            xyz,yaw=m['xyz'],m['o']
        elif d==b'SMSG' and op==codes['SMSG_MESSAGECHAT'] and data[:25]==bytes(25):
            r=Reader(data);r.take(25);text=r.take(r.u32()).rstrip(b'\0').decode();r.u8();r.end()
            if text.startswith('Transport offset: '):
                offsets.append(list(map(float,text.split(': ')[1].split(', '))))
            match=re.fullmatch(r'X: (\S+) Y: (\S+) Z: (\S+) Orientation: (\S+)',text)
            if not match:continue
            *xyz,yaw=map(float,match.groups())
            state='ground' if len(moves)==9 else 'transport'
            origin='server'
        else:continue
        sample=dict(t=t-rows[first-1][1],seq=i,xyz=xyz,o=yaw,origin=origin,state=state)
        if samples and sample['t']-samples[-1]['t']>3000:sample['break_before']=True
        samples.append(sample)
    require(len(moves)==9 and len(offsets)>=2 and all(v==offsets[0] for v in offsets),'ride evidence')
    require(samples[-1]['origin']=='server' and math.dist(samples[-1]['xyz'],moves[-1]['xyz'])<.001,'exit GPS')
    require(abs(moves[4]['xyz'][2]-moves[5]['xyz'][2]-61.244315)<.001,'travel')
    for j in (4,5):
        require(any(s['origin']=='server' and math.dist(s['xyz'],moves[j]['xyz'])<.001 for s in samples),'missing stop GPS')
    return moves,document(samples,1,'thunder-bluff','Asq lift walk '+name)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,default=Path('C:/Azerothcore/azerothcore-wotlk'))
    parser.add_argument('--export',type=Path)
    args=parser.parse_args()
    folder=Path('results/pure_network')
    ref,_=walk(folder,args.root,True)
    net,doc=walk(folder,args.root,False)
    require([m['flags'] for m in ref]==[m['flags'] for m in net],'flag sequence')
    print('samples',len(doc['samples']),'endpoint difference',math.dist(ref[-1]['xyz'],net[-1]['xyz']))
    if args.export:
        with args.export.open('x') as f:json.dump(doc,f,allow_nan=False,indent=2)
