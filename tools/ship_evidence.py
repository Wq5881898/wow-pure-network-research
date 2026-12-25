"""Read-only Ratchet -> Booty Bay walk and transport handoff regression."""
import argparse
import base64
import hashlib
import io
import json
import math
from pathlib import Path
import re

from tools.flight_evidence import Reader, constants, movement, packet_stream
from tools.motion_replay import document
from tools.p2_evidence import SHA256, require
from agent_wow_worldstate import IncrementalWorld
from agent_wow_surface import movement_control_block_reason


def records(path, digest):
    raw=path.read_bytes()
    require(hashlib.sha256(raw).hexdigest()==digest,'wrong capture')
    result=dict(enumerate(packet_stream(io.BytesIO(raw)),1))
    require(len({p[2] for p in result.values()})==1,'mixed sockets')
    return result


def handoff(rows,ids,codes):
    pending,world,ack,create=ids
    state=IncrementalWorld('transport','10')
    for n,i in enumerate((pending,world,create),1):
        d,t,_,op,b=rows[i]
        require(d==b'SMSG',i)
        decoded=state.apply([dict(sequence=n,opcode=op,monotonic_ms=t,
                                  payload_base64=base64.b64encode(b).decode())])
        require(not decoded['errors'],i)
        if i==world:
            local=decoded['transport_passenger']
            require(decoded['transfer_pending'] and decoded['login'] is None and
                    'position_xyzo' not in decoded['event_log'][-1],i)
    d,_,_,op,b=rows[ack]
    require(d==b'CMSG' and op==codes['MSG_MOVE_WORLDPORT_ACK'] and not b,ack)
    require(not decoded['transfer_pending'] and movement_control_block_reason(decoded)=='transport_passenger',create)
    mv=decoded['self']['movement']
    require(decoded['login']['position_xyzo']==mv['position_xyzo']!=local['local_xyzo'],create)
    require(decoded['event_log'][-1]['kind']=='transport_arrival',create)
    return local,mv


def audit(folder,root):
    game=root/'src/server/game'
    codes=constants(game/'Server/Protocol/Opcodes.h')
    flags=constants(game/'Entities/Unit/UnitDefines.h')
    baseline=records(folder/'asq_20261221_p2_01.pkt',SHA256)
    for ids in [(1267,1269,1275,1289),(1511,1513,1518,1534),(1826,1828,1832,1846),
                (2665,2667,2672,2686),(3397,3399,3403,3419)]:
        handoff(baseline,ids,codes)
    rows=records(folder/'asq_20261222_ship_ref01.pkt','302a32a736d4a71cdd792245ca3d01a88967b7c68c3134711a1da16ad2e11ad3')
    local,mv=handoff(rows,(675,677,681,695),codes)
    require((local['orig_map'],local['map'],local['transport_entry'])==(1,0,20808),'wrong ship')
    moves={}
    samples={0:[],1:[]}
    names={codes[k]:k for k in ('MSG_MOVE_START_FORWARD','MSG_MOVE_HEARTBEAT',
        'CMSG_MOVE_CHNG_TRANSPORT','MSG_MOVE_STOP','MSG_MOVE_FALL_LAND')}
    for i in range(537,898):
        d,t,_,op,b=rows[i]
        region=int(i<675)
        if d==b'CMSG' and op in names:
            r=Reader(b)
            require(r.guid()=='10',i)
            m=movement(r,flags,allow_transport=True);r.end()
            moves[i]=m
            ride=m.get('transport')
            if 543<=i<889:
                require(ride and ride['guid']==mv['transport']['guid'],i)
            else:
                require(not ride or ride['guid']=='0',i)
            pos=m['xyz']+[m['o']];origin='client_sent'
        elif i==695:
            pos=mv['position_xyzo'];origin='server'
        elif i in (559,897):
            require(d==b'SMSG' and op==codes['SMSG_MESSAGECHAT'] and b[:25]==bytes(25),i)
            r=Reader(b);r.take(25);text=r.take(r.u32()).rstrip(b'\0').decode();r.u8();r.end()
            match=re.fullmatch(r'X: (\S+) Y: (\S+) Z: (\S+) Orientation: (\S+)',text)
            require(match,i)
            pos=list(map(float,match.groups()));origin='server'
            require(math.dist(pos[:3],moves[551 if i==559 else 892]['xyz'])<.001,i)
        else:
            continue
        stamp=t-rows[537 if region else 695][1]
        sample=dict(seq=i,t=stamp,xyz=pos[:3],o=pos[3],origin=origin,
                    state='transport' if 543<=i<889 else 'ground')
        if samples[region] and stamp-samples[region][-1]['t']>700:
            sample['break_before']=True
        samples[region].append(sample)
    require([i for i in moves if names[rows[i][3]]=='CMSG_MOVE_CHNG_TRANSPORT']==[543,889],'transitions')
    require(moves[551]['transport']['local_xyzo']==local['local_xyzo']==moves[868]['transport']['local_xyzo'],'local drift')
    require(moves[889]['transport']['local_xyzo']==moves[889]['xyz']+[moves[889]['o']],'detach')
    return [document(samples[k],k,view,'Asq ship reference '+str(k)) for k,view in [(1,'barrens'),(0,'stranglethorn')]]


def network(folder,root):
    game=root/'src/server/game'
    codes=constants(game/'Server/Protocol/Opcodes.h')
    flags=constants(game/'Entities/Unit/UnitDefines.h')
    rows=records(folder/'asq_20261222_ship_net02.pkt','6cc1511cd1b3ff57c6e1674c0925fd61f3eff323d2727925503f5df34079b8ef')
    local,arrival=handoff(rows,(803,805,807,821),codes)
    require((local['orig_map'],local['map'],local['transport_entry'])==(1,0,20808),'wrong handoff')
    series={1:[],0:[]}
    moves={}
    for i in range(678,945):
        d,t,_,op,b=rows[i]
        region=int(i<803)
        origin='server'
        if d==b'CMSG' and op in {codes[n] for n in ('MSG_MOVE_START_FORWARD','MSG_MOVE_STOP','MSG_MOVE_HEARTBEAT',
                                                   'CMSG_MOVE_CHNG_TRANSPORT','MSG_MOVE_FALL_LAND','MSG_MOVE_JUMP')}:
            require(i<=689 or i>=924,'movement in transit')
            require(op not in (codes['MSG_MOVE_JUMP'],codes['MSG_MOVE_FALL_LAND']),'unsupported fall')
            r=Reader(b);require(r.guid()=='10',i)
            m=movement(r,flags,allow_transport=True);r.end()
            moves[i]=m
            pos=m['xyz']+[m['o']];origin='bridge_sent'
            if 683<=i<936:
                require(m['transport']['guid']==arrival['transport']['guid'],i)
            elif i==936:
                require(m['transport']['guid']=='0' and m['transport']['local_xyzo']==pos,i)
            else:require('transport' not in m,i)
        elif i==821:
            pos=arrival['position_xyzo']
        elif i in (693,909,918,941):
            require(d==b'SMSG' and op==codes['SMSG_MESSAGECHAT'] and b[:25]==bytes(25),i)
            match=re.fullmatch(rb'X: (\S+) Y: (\S+) Z: (\S+) Orientation: (\S+)',b[29:-2])
            require(match,i);pos=list(map(float,match.groups()))
            floor=float(rows[i+3][-1][29:].split(b'FloorZ: ')[1].split()[0])
            require(abs(pos[2]-floor)<.001,'server support')
        else:continue
        stamp=t-rows[678 if region else 821][1]
        sample=dict(t=stamp,xyz=pos[:3],o=pos[3],seq=i,origin=origin,state='transport' if 683<=i<936 else 'ground')
        if series[region] and stamp-series[region][-1]['t']>700:sample['break_before']=True
        series[region].append(sample)
    require([i for i in moves if rows[i][3]==codes['CMSG_MOVE_CHNG_TRANSPORT']]==[683,936],'binding')
    require(moves[689]['transport']['local_xyzo']==local['local_xyzo'],'departure local')
    require(math.dist(moves[924]['transport']['local_xyzo'],local['local_xyzo'])<.003,'arrival local')
    for region,stop in [(1,689),(0,937)]:
        require(math.dist(moves[stop]['xyz'],series[region][-1]['xyz'])<.001,'server endpoint')
    require(series[0][1]['xyz']==series[0][2]['xyz'],'berth drift')
    require(rows[949][3]==rows[950][3]==codes['MSG_MOVE_TELEPORT_ACK'] and rows[949][-1][:6]==rows[950][-1][:6],'home')
    return [document(series[k],k,view,'Asq ship net02 '+str(k)) for k,view in [(1,'barrens'),(0,'stranglethorn')]]


def return_trip(folder,root,net):
    game=root/'src/server/game'
    codes=constants(game/'Server/Protocol/Opcodes.h')
    flags=constants(game/'Entities/Unit/UnitDefines.h')
    if net:
        label='return_net01'
        digest='8a92dc80deb6cee5960d871bc7c4ef3bef6db3c34651bfc9ffb25b0409145c09'
        ids=(227,229,231,245)
        first,attach,stop,start,detach,last=126,128,135,366,386,391
        gps=(139,350,359,395)
    else:
        label='return_ref01'
        digest='0277be70fd19c9b002db3911a2456d7e8ad53e31d30cab8d9527a0981a76d772'
        ids=(815,817,821,836)
        first,attach,stop,start,detach,last=691,695,700,961,985,991
        gps=(709,996)
    rows=records(folder/f'asq_20261222_ship_{label}.pkt',digest)
    local,arrival=handoff(rows,ids,codes)
    require((local['orig_map'],local['map'],local['transport_entry'])==(0,1,20808),'return handoff')
    moves={}
    series={0:[],1:[]}
    events={codes[n] for n in ('MSG_MOVE_START_FORWARD','MSG_MOVE_STOP','MSG_MOVE_HEARTBEAT',
                                'CMSG_MOVE_CHNG_TRANSPORT','MSG_MOVE_FALL_LAND','MSG_MOVE_JUMP')}
    for i in range(first,gps[-1]+1):
        d,t,_,op,b=rows[i]
        region=int(i>=ids[2])
        origin='server'
        if d==b'CMSG' and op in events:
            require(not stop<i<start or (not net and i==885 and op==codes['MSG_MOVE_FALL_LAND']),'unexpected transit move')
            r=Reader(b);require(r.guid()=='10',i)
            m=movement(r,flags,allow_transport=True);r.end()
            moves[i]=m
            pos=m['xyz']+[m['o']];origin='bridge_sent' if net else 'client_sent'
            ride=m.get('transport')
            if attach<=i<detach:
                require(ride and ride['guid']==arrival['transport']['guid'] and ride['seat']==-1,i)
                require(abs(ride['local_xyzo'][3]-1.5*math.pi)<.001,'local heading')
            elif i==detach:
                require(ride and ride['guid']=='0' and ride['local_xyzo']==pos,'detach')
            else:require(not ride,'remaining binding')
        elif i==ids[3]:pos=arrival['position_xyzo']
        elif i in gps:
            require(d==b'SMSG' and op==codes['SMSG_MESSAGECHAT'] and b[:25]==bytes(25),i)
            match=re.fullmatch(rb'X: (\S+) Y: (\S+) Z: (\S+) Orientation: (\S+)',b[29:-2])
            require(match,i);pos=list(map(float,match.groups()))
            if net or i==gps[-1]:
                floor=float(rows[i+3][-1][29:].split(b'FloorZ: ')[1].split()[0])
                require(abs(pos[2]-floor)<.001,'pier/deck support')
        else:continue
        stamp=t-rows[ids[3] if region else first][1]
        sample=dict(seq=i,t=stamp,xyz=pos[:3],o=pos[3],origin=origin,state='transport' if attach<=i<detach else 'ground')
        if series[region] and stamp-series[region][-1]['t']>700:sample['break_before']=True
        series[region].append(sample)
    require([i for i in moves if rows[i][3]==codes['CMSG_MOVE_CHNG_TRANSPORT']]==[attach,detach],'transitions')
    require(moves[stop]['transport']['local_xyzo']==local['local_xyzo'],'boarded local')
    require(math.dist(moves[start]['transport']['local_xyzo'],local['local_xyzo'])<.003,'arrival offset')
    for region,end in [(0,stop),(1,last)]:
        require(math.dist(moves[end]['xyz'],series[region][-1]['xyz'])<.001,'stop GPS')
    if net:
        require(series[1][1]['xyz']==series[1][2]['xyz'],'moving berth')
        require(rows[403][3]==codes['SMSG_NEW_WORLD'] and rows[405][3]==codes['MSG_MOVE_WORLDPORT_ACK'] and not rows[405][-1],'return home')
    print(label,'board/exit ms',moves[stop]['clock']-moves[first]['clock'],moves[last]['clock']-moves[start]['clock'])
    return [document(series[k],k,view,'Asq ship '+label+' '+str(k)) for k,view in [(0,'stranglethorn'),(1,'barrens')]]


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,default=Path('C:/Azerothcore/azerothcore-wotlk'))
    parser.add_argument('--export',type=Path)
    parser.add_argument('--network',action='store_true')
    parser.add_argument('--reverse',action='store_true')
    args=parser.parse_args()
    folder=Path('results/pure_network')
    docs=audit(folder,args.root)
    if args.network:docs=network(folder,args.root)
    label='net02' if args.network else 'ref01'
    if args.reverse:
        docs=return_trip(folder,args.root,False)
        if args.network:docs=return_trip(folder,args.root,True)
        label='return_net01' if args.network else 'return_ref01'
    for doc in docs:
        print(doc['source'],len(doc['samples']),doc['duration_ms'])
        if args.export:
            with (args.export/f"motion_asq_ship_{label}_{doc['map_id']}.json").open('x') as f:
                json.dump(doc,f,allow_nan=False,indent=2)
