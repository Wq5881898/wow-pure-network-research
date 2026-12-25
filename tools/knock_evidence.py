"""Verify Asq knockback orders against actual ACKs, heartbeats and server GPS."""
import argparse
import json
import math
from pathlib import Path
import re

from tools.flight_evidence import constants, Reader, movement
from tools.motion_replay import document
from tools.ship_evidence import records, require
from agent_wow_surface import WOW_GRAVITY


CASES = {
    'ref01': ('b1625c54c788802a3055898c1f44e5928f64615804e7afa673df2d08d9a1c026',[
        ('up_east',6382,6390,6433),('deflected',7276,7288,7333),
        ('push',8779,8792,8827),('up',9741,9753,9788)]),
    'up_net01': ('4c71c5c5711a3565cddbad8c6987c9e71de9f45ee562d6917fa05ecee24631de',[('up',72,82,100)]),
    'push_net01': ('8d43d21eb57e64c83093fc6d160b9b3e78d44c6b9403835a84efcaacadd90db3',[('push',69,84,104)]),
    'abc_ref01': ('aa27f93049303530d676e3ada1f72c7e228a0660173462a6574f8f3448adbff5',[
        ('se_330',331,348,404),('s_270',837,854,901),('n_090',1227,1234,1278)])}


def audit(folder,root):
    game=root/'src/server/game'
    ops=constants(game/'Server/Protocol/Opcodes.h')
    flags=constants(game/'Entities/Unit/UnitDefines.h')
    mask=sum(flags['MOVEMENTFLAG_'+k] for k in ('FORWARD','FALLING','PENDING_STOP'))
    output={}
    for suffix,(digest,cases) in CASES.items():
        pkt_name=f'asq_20261225_knock_{suffix}.pkt' if suffix=='abc_ref01' else f'asq_20261224_knock_{suffix}.pkt'
        rows=records(folder/pkt_name,digest)
        origin='client_sent' if suffix in ('ref01','abc_ref01') else 'bridge_sent'
        require([i for i,r in rows.items() if r[3]==ops['SMSG_MOVE_KNOCK_BACK']]==[c[1] for c in cases],'orders')
        for name,order,land,gps in cases:
            d,t,_,_,b=rows[order];r=Reader(b)
            require(d==b'SMSG' and r.guid()=='10',order)
            counter=r.u32();dx,dy,xy,wire=r.floats(4);r.end()
            samples=[];max_error=0
            for i in range(order+1,land+1):
                d,stamp,_,op,b=rows[i]
                if d!=b'CMSG' or op not in (ops['CMSG_MOVE_KNOCK_BACK_ACK'],ops['MSG_MOVE_HEARTBEAT'],ops['MSG_MOVE_FALL_LAND']):continue
                r=Reader(b);require(r.guid()=='10',i)
                if not samples:
                    require(op==ops['CMSG_MOVE_KNOCK_BACK_ACK'] and r.u32()==counter,i)
                    delay=stamp-t
                else:require(op==ops['MSG_MOVE_FALL_LAND' if i==land else 'MSG_MOVE_HEARTBEAT'],i)
                m=movement(r,flags);r.end()
                if not samples:start=m['clock'];pos=m['xyz']
                dt=m['clock']-start;sec=dt/1000
                require(m['fall_ms']==dt and int(m['flags'],16)==(0 if i==land else mask),i)
                if i!=land:
                    require(m['jump']==[wire,dx,dy,xy],i)
                    prediction=[pos[0]+dx*xy*sec,pos[1]+dy*xy*sec,pos[2]-wire*sec-.5*WOW_GRAVITY*sec**2]
                    max_error=max(max_error,math.dist(m['xyz'],prediction))
                samples.append(dict(seq=i,t=dt,xyz=m['xyz'],o=m['o'],origin=origin,state='ground' if i==land else 'knockback'))
            require(samples[-1]['seq']==land and len(samples)>=3 and (max_error>.5 if name=='deflected' else max_error<.002),name)
            def system(seq):
                d,_,_,op,b=rows[seq]
                require(d==b'SMSG' and op==ops['SMSG_MESSAGECHAT'] and b[:25]==bytes(25),seq)
                return b[29:-2].decode('ascii')
            hit=re.fullmatch(r'X: (\S+) Y: (\S+) Z: (\S+) Orientation: (\S+)',system(gps))
            require(hit,gps)
            end=list(map(float,hit.groups()))[:3]
            floor=float(system(gps+3).split('FloorZ: ')[1].split()[0])
            require(math.dist(end,samples[-1]['xyz'])<.001 and abs(end[2]-floor)<.003,'support')
            key=suffix+'_'+name
            output[key]=document(samples,0,'elwynn','Asq '+key)
            print(key,'ACK delay ms',delay,'flight ms',dt,'vxy/vz',xy,round(-wire,3),'XY',math.dist(pos[:2],end[:2]),'air error',max_error)
    print('push landing difference',math.dist(output['ref01_push']['samples'][-1]['xyz'],output['push_net01_push']['samples'][-1]['xyz']))
    return output


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,default=Path('C:/Azerothcore/azerothcore-wotlk'))
    parser.add_argument('--export',type=Path)
    args=parser.parse_args()
    for key,doc in audit(Path('results/pure_network'),args.root).items():
        if args.export:
            with (args.export/f'motion_knock_{key}.json').open('x') as f:
                json.dump(doc,f,allow_nan=False,indent=2)
