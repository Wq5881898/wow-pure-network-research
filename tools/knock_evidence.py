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

WATER_REF01 = (
    'asq_20261225_knock_water_ref01.pkt',
    '2704d1c4d21b2ac03d18e7a0137cfeecc1d21775264e1d15fbba86f26351b23b',
    803, 834, 915, 918, 919,
)

HFLY_REVOKE_REF01 = (
    'asq_20261225_hfly_revoke_ref01.pkt',
    '545dcd5020a3126fbfdb5c953cf396b1855b0d0997c5913687ceb767fad64a85',
    180, 182, 186, 191, 192,
)

KNOCK_COMBO_REF01 = (
    'asq_20261225_knock_combo_ref01.pkt',
    '81af491c6dc6072395d7a0454800467d02a40f64a3f1926f790c420589d2e7d0',
)


def _system_chat(rows, ops, seq):
    d,_,_,op,b=rows[seq]
    require(d==b'SMSG' and op==ops['SMSG_MESSAGECHAT'] and b[:25]==bytes(25),seq)
    return b[29:-2].decode('ascii')


def _audit_water_ref01(folder, ops, flags, mask):
    pkt_name,digest,order,swim_seq,gps_pos,gps_floor,gps_liquid=WATER_REF01
    rows=records(folder/pkt_name,digest)
    require([i for i,r in rows.items() if r[3]==ops['SMSG_MOVE_KNOCK_BACK']]==[order],'water_orders')
    require(not [i for i,r in rows.items() if i>order and r[0]==b'CMSG' and r[3]==ops['MSG_MOVE_FALL_LAND']],'water_zero_fall_land')
    d,t,_,_,b=rows[order];r=Reader(b)
    require(d==b'SMSG' and r.guid()=='10',order)
    counter=r.u32();dx,dy,xy,wire=r.floats(4);r.end()
    samples=[];max_error=0;swim_flag=flags['MOVEMENTFLAG_SWIMMING']
    watched=(ops['CMSG_MOVE_KNOCK_BACK_ACK'],ops['MSG_MOVE_HEARTBEAT'],ops['MSG_MOVE_FALL_LAND'],ops['MSG_MOVE_START_SWIM'])
    for i in range(order+1,swim_seq+1):
        d,stamp,_,op,b=rows[i]
        if d!=b'CMSG' or op not in watched:continue
        if i==swim_seq:
            require(op==ops['MSG_MOVE_START_SWIM'] and len(b)==36,i)
            r=Reader(b);require(r.guid()=='10',i)
            sw_flags,sw_extra,sw_clock=r.u32(),r.u16(),r.u32()
            sw_xyzo=r.floats(4);sw_pitch=r.floats(1)[0];sw_fall=r.u32();r.end()
            dt=sw_clock-start;sec=dt/1000
            require(sw_flags==swim_flag and sw_extra==0 and sw_pitch==0.0 and sw_fall==dt,i)
            prediction=[pos[0]+dx*xy*sec,pos[1]+dy*xy*sec,pos[2]-wire*sec-.5*WOW_GRAVITY*sec**2]
            max_error=max(max_error,math.dist(sw_xyzo[:3],prediction))
            samples.append(dict(seq=i,t=dt,xyz=sw_xyzo[:3],o=sw_xyzo[3],origin='client_sent',state='swim'))
            continue
        r=Reader(b);require(r.guid()=='10',i)
        if not samples:
            require(op==ops['CMSG_MOVE_KNOCK_BACK_ACK'] and r.u32()==counter,i)
            delay=stamp-t
        else:
            require(op==ops['MSG_MOVE_HEARTBEAT'],i)
        m=movement(r,flags);r.end()
        if not samples:start=m['clock'];pos=m['xyz']
        dt=m['clock']-start;sec=dt/1000
        require(m['fall_ms']==dt and int(m['flags'],16)==mask and m['jump']==[wire,dx,dy,xy],i)
        prediction=[pos[0]+dx*xy*sec,pos[1]+dy*xy*sec,pos[2]-wire*sec-.5*WOW_GRAVITY*sec**2]
        max_error=max(max_error,math.dist(m['xyz'],prediction))
        samples.append(dict(seq=i,t=dt,xyz=m['xyz'],o=m['o'],origin='client_sent',state='knockback'))
    require(samples[-1]['seq']==swim_seq and len(samples)==4 and max_error<.002,'water_ref01')
    hit=re.fullmatch(r'X: (\S+) Y: (\S+) Z: (\S+) Orientation: (\S+)',_system_chat(rows,ops,gps_pos))
    require(hit,gps_pos)
    end=list(map(float,hit.groups()))[:3]
    floor=float(_system_chat(rows,ops,gps_floor).split('FloorZ: ')[1].split()[0])
    liq_match=re.search(r'Liquid level: (\S+),',_system_chat(rows,ops,gps_liquid))
    require(liq_match,gps_liquid)
    liquid_z=float(liq_match.group(1))
    immersion=liquid_z-end[2]
    require(math.dist(end,samples[-1]['xyz'])<.001 and floor<end[2]<liquid_z and 1.4<immersion<1.7,'water_support')
    print('water_ref01_swim ACK delay ms',delay,'flight ms',dt,'vxy/vz',xy,round(-wire,3),
          'XY',math.dist(pos[:2],end[:2]),'immersion',round(immersion,4),'air error',max_error)
    return 'water_ref01_swim',document(samples,0,'elwynn','Asq water_ref01_swim')


def _audit_hfly_revoke_ref01(folder, ops, flags):
    pkt_name,digest,unset_seq,ack_seq,land1_seq,hb_seq,land2_seq=HFLY_REVOKE_REF01
    rows=records(folder/pkt_name,digest)
    require([i for i,r in rows.items() if r[3]==ops['SMSG_MOVE_UNSET_CAN_FLY']]==[unset_seq],'hfly_unset')
    d,t,_,op,b=rows[unset_seq]
    require(d==b'SMSG' and op==ops['SMSG_MOVE_UNSET_CAN_FLY'] and len(b)==6,unset_seq)
    r=Reader(b);require(r.guid()=='10',unset_seq);counter=r.u32();r.end()
    move_ops={ops['CMSG_MOVE_SET_CAN_FLY_ACK'],ops['MSG_MOVE_FALL_LAND'],ops['MSG_MOVE_HEARTBEAT'],ops['MSG_MOVE_START_SWIM']}
    seq_list=[i for i in range(unset_seq+1,land2_seq+1) if rows[i][0]==b'CMSG' and rows[i][3] in move_ops]
    require(seq_list==[ack_seq,land1_seq,hb_seq,land2_seq],'hfly_seq')
    forward_flag=flags['MOVEMENTFLAG_FORWARD']
    falling_forward=forward_flag|flags['MOVEMENTFLAG_FALLING']
    # #182: 56-byte CMSG_MOVE_SET_CAN_FLY_ACK
    d,ack_t,_,op,b=rows[ack_seq]
    require(d==b'CMSG' and op==ops['CMSG_MOVE_SET_CAN_FLY_ACK'] and len(b)==56,ack_seq)
    r=Reader(b);require(r.guid()=='10' and r.u32()==counter,ack_seq)
    m182=movement(r,flags);tail=r.u32();r.end()
    require(int(m182['flags'],16)==falling_forward and not m182['can_fly'] and not m182['flying']
            and m182['fall_ms']==0 and tail==0,ack_seq)
    wire,dx,dy,vxy=m182['jump']
    require(wire==0.0 and vxy==7.0 and abs(dx-math.cos(m182['o']))<1e-5 and abs(dy-math.sin(m182['o']))<1e-5,ack_seq)
    start=m182['clock'];p0=m182['xyz'];delay=ack_t-t
    # #186: first landing on Tirisfalltreestump02.m2
    d,_,_,op,b=rows[land1_seq]
    require(d==b'CMSG' and op==ops['MSG_MOVE_FALL_LAND'] and len(b)==32,land1_seq)
    r=Reader(b);require(r.guid()=='10',land1_seq);m186=movement(r,flags);r.end()
    dt186=m186['clock']-start
    require(int(m186['flags'],16)==forward_flag and m186['fall_ms']==dt186 and m186['jump'] is None,land1_seq)
    sec1=dt186/1000
    pred1=[p0[0]+dx*vxy*sec1,p0[1]+dy*vxy*sec1,p0[2]-.5*WOW_GRAVITY*sec1**2]
    err1=math.dist(m186['xyz'],pred1)
    require(err1<.005,'hfly_stump_arc')
    # #191: secondary fall heartbeat after running off stump
    d,_,_,op,b=rows[hb_seq]
    require(d==b'CMSG' and op==ops['MSG_MOVE_HEARTBEAT'] and len(b)==48,hb_seq)
    r=Reader(b);require(r.guid()=='10',hb_seq);m191=movement(r,flags);r.end()
    dt191=m191['clock']-start
    require(int(m191['flags'],16)==falling_forward and m191['jump']==m182['jump']
            and 0<m191['fall_ms']<dt191-dt186,hb_seq)
    # #192: second landing on .map ground
    d,_,_,op,b=rows[land2_seq]
    require(d==b'CMSG' and op==ops['MSG_MOVE_FALL_LAND'] and len(b)==32,land2_seq)
    r=Reader(b);require(r.guid()=='10',land2_seq);m192=movement(r,flags);r.end()
    dt192=m192['clock']-start
    step_ms=m192['clock']-m191['clock']
    require(int(m192['flags'],16)==forward_flag and m192['jump'] is None
            and m192['fall_ms']-m191['fall_ms']==step_ms,land2_seq)
    t1,t2=m191['fall_ms']/1000,m192['fall_ms']/1000;dt2=step_ms/1000
    pred2=[m191['xyz'][0]+dx*vxy*dt2,m191['xyz'][1]+dy*vxy*dt2,m191['xyz'][2]-.5*WOW_GRAVITY*(t2**2-t1**2)]
    err2=math.dist(m192['xyz'],pred2)
    require(err2<.005,'hfly_ground_arc')
    samples=[
        dict(seq=ack_seq,t=0,xyz=m182['xyz'],o=m182['o'],origin='client_sent',state='falling'),
        dict(seq=land1_seq,t=dt186,xyz=m186['xyz'],o=m186['o'],origin='client_sent',state='ground'),
        dict(seq=hb_seq,t=dt191,xyz=m191['xyz'],o=m191['o'],origin='client_sent',state='falling'),
        dict(seq=land2_seq,t=dt192,xyz=m192['xyz'],o=m192['o'],origin='client_sent',state='ground'),
    ]
    print('hfly_revoke_ref01_stump ACK delay ms',delay,'stump ms',dt186,'ground ms',dt192,
          'fall2 ms',m192['fall_ms'],'arc1/arc2 err',round(err1,5),round(err2,5))
    return 'hfly_revoke_ref01_stump',document(samples,0,'western_plaguelands','Asq hfly_revoke_ref01_stump')


def _audit_knock_combo_ref01(folder, ops, flags, mask):
    pkt_name,digest=KNOCK_COMBO_REF01
    rows=records(folder/pkt_name,digest)
    root_flag=flags['MOVEMENTFLAG_ROOT']
    pending_root_flag=flags['MOVEMENTFLAG_PENDING_ROOT']
    fall_flag=flags['MOVEMENTFLAG_FALLING']
    pending_mask=mask|pending_root_flag
    out={}
    # Scenario A: Mid-flight Root during Knockback (#384->#386, #389->#391, #397, #401, #412->#415+#416, GPS #446/#449)
    # Scenario B: Stun + Knockback (#695->#701, #710->#711, #712, #718, #720, #723->#725+#728, GPS #761/#764)
    specs=[
        ('combo_ref01_mid_flight_root',384,386,[391,397],401,412,415,416,446,449,mask,pending_mask,389,None),
        ('combo_ref01_stun_knockback',710,711,[712,718],720,723,725,728,761,764,pending_mask,pending_mask,None,(695,701)),
    ]
    for name,order_seq,ack_seq,air_seqs,land_seq,unroot_seq,unroot_ack_seq,unroot_land_seq,gps_pos,gps_floor,ack_flags,air_flags,mid_root_seq,pre_root in specs:
        if pre_root is not None:
            r_in,r_out=pre_root
            d,_,_,op,b=rows[r_in];r=Reader(b);require(d==b'SMSG' and op==ops['SMSG_FORCE_MOVE_ROOT'] and r.guid()=='10',r_in);rcnt=r.u32();r.end()
            d,_,_,op,b=rows[r_out];r=Reader(b);require(d==b'CMSG' and op==ops['CMSG_FORCE_MOVE_ROOT_ACK'] and r.guid()=='10' and r.u32()==rcnt,r_out)
            m=movement(r,flags);r.end();require(int(m['flags'],16)==root_flag and m['jump'] is None,r_out)
        d,t,_,_,b=rows[order_seq];r=Reader(b);require(d==b'SMSG' and op_ok(rows[order_seq][3],ops['SMSG_MOVE_KNOCK_BACK']) and r.guid()=='10',order_seq)
        counter=r.u32();dx,dy,xy,wire=r.floats(4);r.end()
        # 0x0F0 ACK
        d,stamp,_,op,b=rows[ack_seq];r=Reader(b)
        require(d==b'CMSG' and op==ops['CMSG_MOVE_KNOCK_BACK_ACK'] and len(b)==52 and r.guid()=='10' and r.u32()==counter,ack_seq)
        m0=movement(r,flags);r.end()
        require(int(m0['flags'],16)==ack_flags and m0['fall_ms']==0 and m0['jump']==[wire,dx,dy,xy],ack_seq)
        start=m0['clock'];pos=m0['xyz'];delay=stamp-t
        samples=[dict(seq=ack_seq,t=0,xyz=pos,o=m0['o'],origin='client_sent',state='knockback')]
        max_error=0.0
        if mid_root_seq is not None:
            d,_,_,op,b=rows[mid_root_seq];r=Reader(b);require(d==b'SMSG' and op==ops['SMSG_FORCE_MOVE_ROOT'] and r.guid()=='10',mid_root_seq)
            mid_rcnt=r.u32();r.end()
        for seq in air_seqs:
            d,_,_,op,b=rows[seq];r=Reader(b);require(d==b'CMSG' and r.guid()=='10',seq)
            if mid_root_seq is not None and seq==air_seqs[0]:
                require(op==ops['CMSG_FORCE_MOVE_ROOT_ACK'] and len(b)==52 and r.u32()==mid_rcnt,seq)
            else:
                require(op==ops['MSG_MOVE_HEARTBEAT'] and len(b)==48,seq)
            m=movement(r,flags);r.end()
            dt=m['clock']-start;sec=dt/1000
            require(int(m['flags'],16)==air_flags and m['fall_ms']==dt and m['jump']==[wire,dx,dy,xy],seq)
            pred=[pos[0]+dx*xy*sec,pos[1]+dy*xy*sec,pos[2]-wire*sec-.5*WOW_GRAVITY*sec**2]
            max_error=max(max_error,math.dist(m['xyz'],pred))
            samples.append(dict(seq=seq,t=dt,xyz=m['xyz'],o=m['o'],origin='client_sent',state='knockback'))
        # 0x0C9 landing with ROOT (0x800)
        d,_,_,op,b=rows[land_seq];r=Reader(b);require(d==b'CMSG' and op==ops['MSG_MOVE_FALL_LAND'] and len(b)==32 and r.guid()=='10',land_seq)
        ml=movement(r,flags);r.end()
        dt_land=ml['clock']-start
        require(int(ml['flags'],16)==root_flag and ml['fall_ms']==dt_land and ml['jump'] is None,land_seq)
        samples.append(dict(seq=land_seq,t=dt_land,xyz=ml['xyz'],o=ml['o'],origin='client_sent',state='ground'))
        # Grounded unroot pair (0x0EA -> 52B 0x0EB fl=0x1000 + 32B 0x0C9 fl=0 same clock/xyz)
        d,_,_,op,b=rows[unroot_seq];r=Reader(b);require(d==b'SMSG' and op==ops['SMSG_FORCE_MOVE_UNROOT'] and r.guid()=='10',unroot_seq);ucnt=r.u32();r.end()
        d,_,_,op,b=rows[unroot_ack_seq];r=Reader(b);require(d==b'CMSG' and op==ops['CMSG_FORCE_MOVE_UNROOT_ACK'] and len(b)==52 and r.guid()=='10' and r.u32()==ucnt,unroot_ack_seq)
        mu=movement(r,flags);r.end()
        require(int(mu['flags'],16)==fall_flag and mu['fall_ms']==0 and mu['xyz']==ml['xyz'],unroot_ack_seq)
        d,_,_,op,b=rows[unroot_land_seq];r=Reader(b);require(d==b'CMSG' and op==ops['MSG_MOVE_FALL_LAND'] and len(b)==32 and r.guid()=='10',unroot_land_seq)
        mul=movement(r,flags);r.end()
        require(int(mul['flags'],16)==0 and mul['fall_ms']==0 and mul['clock']==mu['clock'] and mul['xyz']==ml['xyz'],unroot_land_seq)
        hit=re.fullmatch(r'X: (\S+) Y: (\S+) Z: (\S+) Orientation: (\S+)',_system_chat(rows,ops,gps_pos))
        require(hit,gps_pos)
        end=list(map(float,hit.groups()))[:3]
        floor=float(_system_chat(rows,ops,gps_floor).split('FloorZ: ')[1].split()[0])
        require(math.dist(end,ml['xyz'])<.001 and abs(end[2]-floor)<.003 and max_error<.002,name)
        print(name,'ACK delay ms',delay,'flight ms',dt_land,'ack_fl',hex(ack_flags),'land_fl',hex(root_flag),'air error',round(max_error,5))
        out[name]=document(samples,0,'elwynn','Asq '+name)
    return out


def op_ok(actual, expected):
    return actual == expected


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
            hit=re.fullmatch(r'X: (\S+) Y: (\S+) Z: (\S+) Orientation: (\S+)',_system_chat(rows,ops,gps))
            require(hit,gps)
            end=list(map(float,hit.groups()))[:3]
            floor=float(_system_chat(rows,ops,gps+3).split('FloorZ: ')[1].split()[0])
            require(math.dist(end,samples[-1]['xyz'])<.001 and abs(end[2]-floor)<.003,'support')
            key=suffix+'_'+name
            output[key]=document(samples,0,'elwynn','Asq '+key)
            print(key,'ACK delay ms',delay,'flight ms',dt,'vxy/vz',xy,round(-wire,3),'XY',math.dist(pos[:2],end[:2]),'air error',max_error)
    print('push landing difference',math.dist(output['ref01_push']['samples'][-1]['xyz'],output['push_net01_push']['samples'][-1]['xyz']))
    w_key,w_doc=_audit_water_ref01(folder,ops,flags,mask)
    output[w_key]=w_doc
    h_key,h_doc=_audit_hfly_revoke_ref01(folder,ops,flags)
    output[h_key]=h_doc
    output.update(_audit_knock_combo_ref01(folder,ops,flags,mask))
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
