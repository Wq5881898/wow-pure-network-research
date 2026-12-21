"""Compare the real 4170 creation, passenger contact and server GPS series."""
import argparse
import hashlib
import io
import json
import math
from pathlib import Path
import re

from tools.flight_evidence import Reader, constants, movement, packet_stream
from tools.asq_lift import animation, height, platforms, require
from tools.motion_replay import document
from tools.p2_evidence import SHA256


def audit(raw,root,original=False):
    digest=SHA256 if original else 'b5325add867464dbd8b71dd0a6eda027bfdceaf0c5f860feab280ce36ee39f74'
    require(hashlib.sha256(raw).hexdigest()==digest,'wrong slice')
    path=animation(root/'build/bin/Debug/data/dbc')
    game=root/'src/server/game'
    flags=constants(game/'Entities/Unit/UnitDefines.h')
    ops=constants(game/'Server/Protocol/Opcodes.h')
    rows=dict(enumerate(packet_stream(io.BytesIO(raw)),1))
    require(len({r[2] for r in rows.values()})==1,'multiple connections')
    create,order,land,end=(335,1033,1035,1137) if original else (32,78,80,277)
    def packet(i,op,client=False):
        direction,_,_,code,data=rows[i]
        require(direction==(b'CMSG' if client else b'SMSG') and code==ops[op],f'packet {i}')
        return Reader(data)
    (_,tick,_,op,data)=rows[create]
    (guid,base,progress),=platforms(op,data)
    def phase(i):
        return (progress+rows[i][1]-tick)%path[-1][0]
    req=packet(order,'MSG_MOVE_TELEPORT_ACK')
    ack=packet(order+1,'MSG_MOVE_TELEPORT_ACK',True)
    require(req.guid()==ack.guid()=='10' and req.u32()==ack.u32(),'teleport order')
    start=movement(req,flags)
    req.end()
    clock=ack.u32()
    ack.end()
    r=packet(land,'MSG_MOVE_FALL_LAND',True)
    require(r.guid()=='10','mover')
    contact=movement(r,flags,allow_transport=True)
    r.end()
    ride=contact['transport']
    require(ride['guid']==guid and ride['seat']==-1 and not contact['airborne'],'passenger')
    require(0<phase(order)<phase(land)<5000 and abs(ride['time']-phase(land))<100,'stop window')
    require(abs(contact['clock']-clock-contact['fall_ms'])<20 and
            abs(start['xyz'][2]-contact['xyz'][2]-.5*19.29110527*(contact['fall_ms']/1000)**2)<.025,'fall')
    x,y,z,o=ride['local_xyzo']
    sn,cs=math.sin(base[3]),math.cos(base[3])
    world=[base[0]+cs*x-sn*y,base[1]+sn*x+cs*y,base[2]+z]
    require(math.dist(world,contact['xyz'])<.001 and abs(z-.04007)<.001,'deck contact')
    samples=[]
    errors=[]
    point=None
    for i in range(land+1,end+1):
        direction,t,_,code,data=rows[i]
        if direction!=b'SMSG' or code!=ops['SMSG_MESSAGECHAT'] or data[:25]!=bytes(25):
            continue
        r=Reader(data);r.take(25)
        text=r.take(r.u32()).rstrip(b'\0').decode('utf-8');r.u8();r.end()
        match=re.fullmatch(r'X: (\S+) Y: (\S+) Z: (\S+) Orientation: (\S+)',text)
        if match:
            require(point is None,'missing transport offset')
            point=(i,t,list(map(float,match.groups())))
        if text.startswith('Transport offset: '):
            require(point is not None,'unpaired offset')
            seq,stamp,pos=point
            offset=list(map(float,text.split(': ')[1].split(', ')))
            require(len(offset)==4 and all(abs(a-b)<.0051 for a,b in zip(offset,ride['local_xyzo'])),'local drift')
            require(math.dist(pos[:2],world[:2])<.001 and abs(math.remainder(pos[3]-o-base[3],2*math.pi))<.001,'world drift')
            errors.append(abs(pos[2]-world[2]-height(path,phase(seq))))
            if not samples: first=stamp
            samples.append(dict(t=stamp-first,xyz=pos[:3],o=pos[3],seq=seq,state='transport',origin='server'))
            point=None
    zs=[s['xyz'][2] for s in samples]
    require(len(zs)==(7 if original else 17) and abs(zs[0]-world[2])<.001 and
            abs(min(zs)-world[2]-min(v for _,v in path))<.001 and
            abs(max(zs[zs.index(min(zs))+1:])-world[2])<.001,'incomplete cycle')
    print('reference' if original else 'network',len(zs),'phase',phase(land),ride['time'],
          'travel',max(zs)-min(zs),'max model vs GPS (yd)',max(errors))
    return document(samples,1,'thunder-bluff','Asq 4170 '+('original' if original else 'net01'))


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,default=Path('C:/Azerothcore/azerothcore-wotlk'))
    parser.add_argument('--export',type=Path)
    args=parser.parse_args()
    folder=Path('results/pure_network')
    audit((folder/'asq_20261221_p2_01.pkt').read_bytes(),args.root,True)
    doc=audit((folder/'asq_20261221_lift_net01.pkt').read_bytes(),args.root)
    if args.export:
        with args.export.open('x') as f:json.dump(doc,f,allow_nan=False,indent=2)
