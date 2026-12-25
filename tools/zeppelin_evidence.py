"""Audit pinned Asq 164871 crossings and export one replay per endpoint."""
import argparse
import json
import math
from pathlib import Path
import re

from tools.flight_evidence import Reader, constants, movement
from tools.motion_replay import document
from tools.ship_evidence import handoff, records, require


REF = '5e1758f83bf28261eb7242404a53d316ab5ffde257b6be98da74146e4ae9cf10'
NET = ('3f57227ca191c0a1141e679f2717797cb210429eb00638089d494584b5a1f263',
       'f5a55ca6b0e38bbe1f39f8e21de2908c7f07ba61143242a346ffe2d6fdec4f3b')
# Each tuple lists the actual changes of support, GPS responses, and every
# pending/world/ack/create quartet while aboard (including missed stops).
TRIPS = {
    'ref_out': ((1247,1251,1259,3583,3590,3597),(1270,3604),
                [(1646,1648,1652,1666),(2534,2536,2541,2555),(3229,3231,3236,3250)]),
    'ref_back': ((4325,4334,4337,6083,6091,6098),(4344,6107),
                 [(4581,4583,4587,4601),(5230,5232,5236,5250),(5756,5758,5762,5776)]),
    'net_out': ((236,243,247,878,882,889),(251,859,871,894),[(584,586,588,602)]),
    'net_back': ((392,398,405,943,948,955),(410,922,932,959),[(645,647,649,663)])}


def audit(rows,name,game):
    codes=constants(game/'Server/Protocol/Opcodes.h')
    flags=constants(game/'Entities/Unit/UnitDefines.h')
    net=name.startswith('net')
    departure=int(name.endswith('out'))
    (start,attach,stop,leave,detach,end),gps,crossings=TRIPS[name]
    guid=local=None
    for n,ids in enumerate(crossings):
        transfer,arrival=handoff(rows,ids,codes)
        src=departure^(n%2)
        require((transfer['transport_entry'],transfer['orig_map'],transfer['map'])==(164871,src,1-src),ids)
        if n==0:
            guid=arrival['transport']['guid'];local=transfer['local_xyzo']
        require(guid==arrival['transport']['guid'] and local==transfer['local_xyzo'],ids)
    series={0:[],1:[]}
    moves={}
    checks={}
    region=departure
    ops={codes[k] for k in ('MSG_MOVE_START_STRAFE_RIGHT','MSG_MOVE_START_STRAFE_LEFT','MSG_MOVE_STOP_STRAFE',
                             'CMSG_MOVE_CHNG_TRANSPORT','MSG_MOVE_HEARTBEAT','MSG_MOVE_FALL_LAND','MSG_MOVE_JUMP')}
    for i in range(start,gps[-1]+1):
        direction,t,_,op,data=rows[i]
        if op==codes['SMSG_NEW_WORLD']:
            require(i in [ids[1] for ids in crossings],i)
            region=1-region
        origin='server'
        if direction==b'CMSG' and op in ops:
            r=Reader(data);require(r.guid()=='10',i)
            m=movement(r,flags,allow_transport=True);r.end()
            moves[i]=m
            pos=m['xyz']+[m['o']]
            ride=m.get('transport')
            if attach<=i<detach:
                require(ride and ride['guid']==guid and ride['seat']==-1,i)
                if stop<=i<=leave:
                    require(math.dist(ride['local_xyzo'][:3],local[:3])<.003 and
                            abs(math.remainder(ride['local_xyzo'][3]-local[3],math.tau))<.001,i)
            elif i==detach:
                require(ride and ride['guid']=='0' and ride['local_xyzo']==pos,i)
            else:require(not ride,i)
            if stop<i<leave:
                require(not net and op==codes['MSG_MOVE_FALL_LAND'],i)
                continue  # Intermediate passes are not part of the terminal walk.
            origin='bridge_sent' if net else 'client_sent'
        elif i in gps:
            require(direction==b'SMSG' and op==codes['SMSG_MESSAGECHAT'] and data[:25]==bytes(25),i)
            hit=re.fullmatch(rb'X: (\S+) Y: (\S+) Z: (\S+) Orientation: (\S+)',data[29:-2])
            require(hit,i);pos=list(map(float,hit.groups()));checks[i]=pos
            floor=float(rows[i+3][4][29:].split(b'FloorZ: ')[1].split()[0])
            require(abs(pos[2]-floor)<(.001 if net else .005),i)
        else:continue
        stamp=t-rows[start if region==departure else (gps[1] if net else leave)][1]
        sample=dict(seq=i,t=stamp,xyz=pos[:3],o=pos[3],origin=origin,state='transport' if attach<=i<detach else 'ground')
        if series[region] and stamp-series[region][-1]['t']>700:sample['break_before']=True
        series[region].append(sample)
    require([i for i in moves if rows[i][3]==codes['CMSG_MOVE_CHNG_TRANSPORT']]==[attach,detach],'bindings')
    for i,op,mask in [(start,'START_STRAFE_RIGHT',8),(stop,'STOP_STRAFE',0x200),
                     (leave,'START_STRAFE_LEFT',0x204),(end,'STOP_STRAFE',0)]:
        require(rows[i][3]==codes['MSG_MOVE_'+op] and int(moves[i]['flags'],16)==mask,i)
    for i,j in [(stop,gps[0]),(end,gps[-1])]:require(math.dist(moves[i]['xyz'],checks[j][:3])<.001,i)
    if net:require(checks[gps[1]]==checks[gps[2]] and math.dist(checks[gps[2]][:3],moves[leave]['xyz'])<.001,'arrival')
    print(name,'ms',*[moves[b]['clock']-moves[a]['clock'] for a,b in [(start,attach),(start,stop),(leave,detach),(leave,end)]],
          'elapsed',rows[end][1]-rows[start][1],'exit',checks[gps[-1]])
    return [document(series[k],k,view,'Asq 164871 '+name+' '+str(k)) for k,view in [(1,'durotar'),(0,'tirisfal-glades')]]


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,default=Path('C:/Azerothcore/azerothcore-wotlk'))
    parser.add_argument('--export',type=Path)
    args=parser.parse_args()
    folder=Path('results/pure_network')
    ref=records(folder/'asq_20261222_zep_ref01.pkt',REF)
    for name in TRIPS:
        back=name.endswith('back')
        label='return_net01' if back else 'net01'
        rows=ref if name.startswith('ref') else records(folder/f'asq_20261222_zep_{label}.pkt',NET[back])
        for doc in audit(rows,name,args.root/'src/server/game'):
            if args.export:
                with (args.export/f"motion_zep_{name}_{doc['map_id']}.json").open('x') as f:
                    json.dump(doc,f,allow_nan=False,indent=2)
