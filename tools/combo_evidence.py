"""Verify the two low-altitude control orderings against server-recorded motion."""
import argparse
import json
import math
from pathlib import Path

from flight_evidence import Reader, constants, movement, packet_stream
from force_evidence import audit


def check(ok, reason):
    if not ok:
        raise ValueError(reason)


def analyze(path, game):
    with path.open('rb') as f:
        force = audit(f, game, 10)
    check(not force['issues'], force['issues'])
    op = constants(game/'Server/Protocol/Opcodes.h')
    flags = constants(game/'Entities/Unit/UnitDefines.h')
    names = {op[n]:k for k,n in [('fly','CMSG_MOVE_SET_CAN_FLY_ACK'),('top','MSG_MOVE_STOP_ASCEND'),
             ('root','CMSG_FORCE_MOVE_ROOT_ACK'),('unroot','CMSG_FORCE_MOVE_UNROOT_ACK'),('land','MSG_MOVE_FALL_LAND')]}
    permit = flags['MOVEMENTFLAG_CAN_FLY']
    flying = permit | flags['MOVEMENTFLAG_FLYING']
    fall,root = flags['MOVEMENTFLAG_FALLING'],flags['MOVEMENTFLAG_ROOT']
    pending = flags['MOVEMENTFLAG_PENDING_ROOT']
    patterns = {
        'fall_root':[('top',flying),('off',fall),('root',pending|fall),('land',root),('unroot',fall),('land',0)],
        'root_off':[('top',flying),('root',flying|root),('off',root),('unroot',fall),('land',0)],
    }
    groups=[]
    peer=order=None
    with path.open('rb') as stream:
        for seq,(direction,_,socket,code,raw) in enumerate(packet_stream(stream),1):
            if direction==b'SMSG' and code in (op['SMSG_MOVE_SET_CAN_FLY'], op['SMSG_MOVE_UNSET_CAN_FLY']):
                r=Reader(raw)
                if r.guid()=='10':
                    check(order is None,'overlapping order')
                    order=(r.u32(),code==op['SMSG_MOVE_SET_CAN_FLY'],socket)
                    r.end()
                continue
            if direction!=b'CMSG' or code not in names:
                continue
            r=Reader(raw)
            if r.guid()!='10':
                continue
            peer=peer or socket
            check(peer==socket,'mixed sessions')
            name=names[code]
            counter=r.u32() if name in ('fly','root','unroot') else None
            m=movement(r,flags)
            if name=='fly':
                check(order==(counter,m['can_fly'],socket),'permission order mismatch')
                check(r.take(4).hex()==('0000803f' if m['can_fly'] else '00000000'),'invalid tail')
                order=None
                if m['can_fly']:
                    check(int(m['flags'],16)==permit,'unexpected enable flags')
                    groups.append([])
                    continue
                name='off'
            r.end()
            check(groups,'missing enable')
            groups[-1].append(dict(seq=seq,name=name,**m))
    check(order is None and groups and len(groups)==force['coverage']['root_cycle'],'incomplete control cycles')
    for rows in groups:
        signature=[(p['name'],int(p['flags'],16)) for p in rows]
        mode=next((k for k,v in patterns.items() if v==signature),None)
        check(mode,signature)
        top,off_or_root,mid,first,final=rows[:5]
        check(all(s['xyz'][:2]==top['xyz'][:2] for s in rows),'horizontal drift')
        check(all(a['clock']<=b['clock'] for a,b in zip(rows,rows[1:])), 'clock regression')
        if mode=='fall_root':
            release,land=off_or_root,first
            check(top['xyz']==release['xyz'] and top['xyz'][2]>mid['xyz'][2]>land['xyz'][2],'bad pending root height')
            check(mid['fall_ms']==mid['clock']-release['clock'],'fall clock reset')
            check(land['xyz']==final['xyz']==rows[-1]['xyz'] and final['clock']==rows[-1]['clock'],'bad ground release')
        else:
            release,land=first,final
            check(all(s['xyz']==top['xyz'] for s in rows[:-1]),'drift while held')
        dt=land['clock']-release['clock']
        dz=release['xyz'][2]-land['xyz'][2]
        check(0<dz<3.5 and dt==land['fall_ms'] and abs(dt-math.sqrt(2*dz/19.29110527038574)*1000)<6,'bad fall time')
        yield mode,rows,dt,dz


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('capture',type=Path)
    parser.add_argument('--game',type=Path,default=Path('C:/Azerothcore/azerothcore-wotlk/src/server/game'))
    parser.add_argument('--bridge',action='store_true')
    parser.add_argument('--export',action='store_true')
    args=parser.parse_args()
    for i,(mode,rows,dt,dz) in enumerate(list(analyze(args.capture,args.game)),1):
        print(i,mode,dt,round(dz,5),[(p['seq'],p['flags'],p['fall_ms']) for p in rows])
        if args.export:
            states={'fall_root':['hover','falling','pending_root','rooted','unroot','ground'],
                    'root_off':['hover','rooted_hover','rooted_no_flight','falling','ground']}[mode]
            samples=[]
            for p,state in zip(rows,states):
                row=dict(t=p['clock']-rows[0]['clock'],xyz=p['xyz'],seq=p['seq'],state=state,o=p['o'],
                         origin='bridge_sent' if args.bridge else 'client_sent')
                if samples and row['t']-samples[-1]['t']>500:
                    row['break_before']=True
                samples.append(row)
            doc=dict(schema='motion-replay/v1',name=f'Asq {mode} {i}',map_id=0,source='western-plaguelands',duration_ms=samples[-1]['t'],samples=samples)
            with args.capture.with_suffix(f'.{i}.json').open('x') as f:
                json.dump(doc,f,indent=2)
