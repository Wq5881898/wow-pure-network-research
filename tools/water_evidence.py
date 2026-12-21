"""Audit the isolated Asq water run against the original client and Map 1."""
import argparse
import hashlib
import io
import json
import math
from pathlib import Path

from tools.flight_evidence import Reader, constants, movement, packet_stream
from tools.motion_replay import document
from tools.p2_evidence import require, audit as reference
from agent_wow_surface import WOW_GRAVITY, create_default_motion_solver


def audit(raw, source, solver):
    require(hashlib.sha256(raw).hexdigest()=='ba73be3553ad098e1af10d3d8be22a815de317b32a17f6d5166d6612622c223a','wrong network slice')
    codes=constants(source/'game/Server/Protocol/Opcodes.h')
    flags=constants(source/'game/Entities/Unit/UnitDefines.h')
    names={v:k for k,v in codes.items()}
    rows=list(packet_stream(io.BytesIO(raw)))
    require(len(rows)==214 and len({v[2] for v in rows})==1,'network session')
    solver.bind_character_profile(race=1,gender=1)
    samples=[]
    pending=None
    moves={}
    orders=[]
    for seq,(direction,_,_,op,data) in enumerate(rows,1):
        name=names.get(op,'')
        if name in ('SMSG_MOVE_SET_CAN_FLY','SMSG_MOVE_UNSET_CAN_FLY'):
            r=Reader(data)
            require(direction==b'SMSG' and pending is None and r.guid()=='10',seq)
            pending=r.u32()
            r.end()
            orders.append(seq)
            continue
        if direction!=b'CMSG' or 'MOVE' not in name or name=='MSG_MOVE_WORLDPORT_ACK':
            continue
        r=Reader(data)
        require(r.guid()=='10' and 55<=seq<=149,seq)
        ack=name=='CMSG_MOVE_SET_CAN_FLY_ACK'
        if ack:
            require(r.u32()==pending,seq)
            pending=None
        m=movement(r,flags)
        if ack:
            require(r.floats(1)==[1. if seq==55 else 0.] and m['can_fly']==(seq==55),seq)
        r.end()
        moves[seq]=m
        swimming=bool(int(m['flags'],16)&flags['MOVEMENTFLAG_SWIMMING'])
        require(swimming==(94<=seq<112),seq)
        if swimming:
            require(m['fall_ms']==moves[94]['clock']-moves[90]['clock'] and not m['airborne'],seq)
        state='swim' if swimming else 'falling' if m['airborne'] else 'flying' if m['flying'] else 'ground'
        s=dict(seq=seq,t=m['clock']-moves[55]['clock'],xyz=m['xyz'],o=m['o'],origin='bridge_sent',state=state)
        if samples and s['t']-samples[-1]['t']>550:
            s['break_before']=True
        samples.append(s)
    require(orders==[53,88] and pending is None,'permission orders')
    for name,ids in [('MSG_MOVE_START_SWIM',[94]),('MSG_MOVE_STOP_SWIM',[112]),('MSG_MOVE_FALL_LAND',[114])]:
        require([i for i in moves if rows[i-1][3]==codes[name]]==ids,name)
    top=moves[90]
    require(top['xyz']==moves[86]['xyz'] and top['airborne'] and not top['can_fly'],'stationary release')
    for i in (92,94):
        m=moves[i]
        dt=m['clock']-top['clock']
        require(dt==m['fall_ms'] and m['xyz'][:2]==top['xyz'][:2] and
                abs(top['xyz'][2]-.5*WOW_GRAVITY*(dt/1000)**2-m['xyz'][2])<.00001,i)
    require(moves[112]['airborne'] and not moves[114]['airborne'] and
            all(moves[112][k]==moves[114][k] for k in ('xyz','clock','o')), 'shore pair')
    for i in (94,112,149):
        m=moves[i]
        hit=solver.surface.sample_batch([tuple(m['xyz'])])[0]
        if i==94:
            require(hit.liquid_z==0 and hit.water_depth>solver.swim_depth and
                    hit.ground_z<m['xyz'][2]<=-solver.swim_depth,'deep water')
        else:
            require(hit.source=='map' and abs(hit.z-m['xyz'][2])<.005 and
                    hit.water_depth<=solver.swim_depth and (hit.water_depth>0)==(i==112),'support')
    return document(samples,1,'durotar','Asq water net01')


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,default=Path('/mnt/c/Azerothcore/azerothcore-wotlk'))
    parser.add_argument('--export',type=Path)
    args=parser.parse_args()
    folder=Path('results/pure_network')
    source=args.root/'src/server'
    reference((folder/'asq_20261221_p2_01.pkt').read_bytes(),source)
    solver=create_default_motion_solver(1,mmaps_dir=args.root/'build/bin/Debug/data/mmaps')
    try:
        doc=audit((folder/'asq_20261221_water_net01.pkt').read_bytes(),source,solver)
    finally:
        solver.surface.close()
    print(len(doc['samples']),doc['duration_ms'])
    if args.export:
        with args.export.open('x') as f:
            json.dump(doc,f,allow_nan=False,indent=2)
