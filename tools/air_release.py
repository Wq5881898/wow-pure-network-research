"""Validate Asq's isolated stationary hover/revoke cycles and export sparse observations."""
import argparse
import json
import math
from pathlib import Path

from flight_evidence import Reader, constants, movement, packet_stream
from force_evidence import audit as audit_force


def check(ok, detail):
    if not ok:
        raise ValueError(detail)


def cycles(path, game, require_root):
    codes = constants(game/'Server/Protocol/Opcodes.h')
    flags = constants(game/'Entities/Unit/UnitDefines.h')
    kinds = {codes[name]:name for name in ('CMSG_MOVE_SET_CAN_FLY_ACK','CMSG_MOVE_SET_FLY',
        'MSG_MOVE_START_ASCEND','MSG_MOVE_STOP_ASCEND','CMSG_FORCE_MOVE_ROOT_ACK',
        'CMSG_FORCE_MOVE_UNROOT_ACK','MSG_MOVE_FALL_LAND')}
    requests = {codes['SMSG_MOVE_SET_CAN_FLY']:True,codes['SMSG_MOVE_UNSET_CAN_FLY']:False}
    full = flags['MOVEMENTFLAG_CAN_FLY'] | flags['MOVEMENTFLAG_FLYING']
    permit = flags['MOVEMENTFLAG_CAN_FLY']
    stages = {codes['CMSG_MOVE_SET_FLY']:('takeoff',full),codes['MSG_MOVE_START_ASCEND']:('ascending',full|flags['MOVEMENTFLAG_ASCENDING']),
              codes['MSG_MOVE_STOP_ASCEND']:('hover',full),codes['CMSG_FORCE_MOVE_ROOT_ACK']:('rooted_hover',full|flags['MOVEMENTFLAG_ROOT']),
              codes['CMSG_FORCE_MOVE_UNROOT_ACK']:('hover_restored',full),codes['MSG_MOVE_FALL_LAND']:('ground',0)}
    rows, results = [], []
    pending = peer = None
    with path.open('rb') as stream:
        for seq,(direction,_,socket,op,raw) in enumerate(packet_stream(stream),1):
            server = direction == b'SMSG'
            if op not in (requests if server else kinds):
                continue
            r = Reader(raw)
            if r.guid()!='10':
                continue
            if peer is None:
                peer = socket
            check(socket==peer,'mixed sessions')
            if server:
                check(pending is None,'overlapping permissions')
                pending = (r.u32(),requests[op])
                r.end()
                continue
            counter = r.u32() if kinds[op].endswith('_ACK') else None
            m = movement(r,flags)
            if op==codes['CMSG_MOVE_SET_CAN_FLY_ACK']:
                check(pending and counter==pending[0],'unmatched permission')
                enabled = pending[1]
                check(r.take(4).hex()==('0000803f' if enabled else '00000000'),'unexpected permission tail')
                state,expected = ('permitted',permit) if enabled else ('falling',flags['MOVEMENTFLAG_FALLING'])
                pending = None
            else:
                state,expected = stages[op]
            r.end()
            check(int(m['flags'],16)==expected,f'{seq}: {state} flags')
            rows.append(dict(seq=seq,state=state,**m))
            if state!='ground':
                continue
            states=[s['state'] for s in rows]
            rooted='rooted_hover' in states
            check(states==['permitted','takeoff','ascending','hover']+(['rooted_hover','hover_restored'] if rooted else [])+['falling','ground'],states)
            top, release, land = rows[3],rows[-2],rows[-1]
            check(all(m['xyz']==top['xyz'] for m in rows[3:-1]),'hover displaced')
            check(all(m['xyz'][:2]==land['xyz'][:2] for m in rows),'horizontal drift')
            check(release['fall_ms']==0 and release['jump'][0]==release['jump'][3]==0,'not released from rest')
            dz=release['xyz'][2]-land['xyz'][2]
            dt=land['clock']-release['clock']
            check(0<dz<3.5 and dt==land['fall_ms'] and abs(dt-1000*math.sqrt(2*dz/19.29110527038574))<=5,'inconsistent fall')
            results.append((rows,dict(rooted=rooted,drop=dz,ms=dt,land=land['xyz'])))
            rows=[]
    check(not rows and not pending and results,'incomplete capture')
    roots=sum(stats['rooted'] for _,stats in results)
    check(not require_root or roots,'missing hover root')
    if roots:
        with path.open('rb') as stream:
            force=audit_force(stream,game,10)
        check(not force['issues'] and force['coverage']['root_cycle']==roots,'invalid root ACK pairs')
    return results


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('capture',type=Path)
    parser.add_argument('--game',type=Path,default=Path('C:/Azerothcore/azerothcore-wotlk/src/server/game'))
    parser.add_argument('--require-root',action='store_true')
    parser.add_argument('--bridge',action='store_true')
    parser.add_argument('--replay',type=Path)
    args=parser.parse_args()
    results=cycles(args.capture,args.game,args.require_root)
    for _,stats in results:
        print(stats)
    if args.replay:
        samples=[]
        for m in results[-1][0]:
            t=m['clock']-results[-1][0][0]['clock']
            row=dict(t=t,xyz=m['xyz'],o=m['o'],seq=m['seq'],state=m['state'],origin='bridge_sent' if args.bridge else 'client_sent')
            if samples and t-samples[-1]['t']>500:
                row['break_before']=True
            samples.append(row)
        with args.replay.open('x',encoding='utf-8') as f:
            json.dump(dict(schema='motion-replay/v1',name='Asq hover release',map_id=0,source='western-plaguelands',duration_ms=samples[-1]['t'],samples=samples),f,indent=2)
