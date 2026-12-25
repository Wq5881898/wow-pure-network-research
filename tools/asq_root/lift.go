// Only the stationary upper stop of Thunder Bluff 4170, display 360.
package main

import (
    "context"
    "encoding/binary"
    "math"
    "time"

    mod "github.com/agent-wow/agent-wow/pkg/modules/v1"
    "google.golang.org/grpc/codes"
    "google.golang.org/grpc/status"
    "google.golang.org/protobuf/types/known/emptypb"
    api "wow-research/bridge/api"
)

// WorldSession::ReadMovementInfo and Asq #1035: stationary, no pitch,
// no interpolated time2. Never send this on a moving or unverified deck.
func liftContact(p,base [4]float32, guid uint64, clock,phase,fall uint32) []byte {
    return liftMovement(p,base,guid,clock,phase,fall,0x200)
}

func liftMovement(p,base [4]float32, guid uint64, clock,phase,fall,flags uint32) []byte {
    dx,dy:=float64(p[0]-base[0]),float64(p[1]-base[1])
    sn,cs:=math.Sincos(float64(base[3]))
    local:=[4]float32{float32(dx*cs+dy*sn),float32(dy*cs-dx*sn),p[2]-base[2],float32(math.Mod(float64(p[3]-base[3])+2*math.Pi,2*math.Pi))}
    if guid==0 {local=p} // Asq walk #333: detach carries absolute XYZO.
    body:=movementPayloadWithFall(10,flags,clock,p,fall,0,0,0,0)
    out:=appendPackedGUID(body[:len(body)-4],guid)
    for _,v:=range local {out=binary.LittleEndian.AppendUint32(out,math.Float32bits(v))}
    out=binary.LittleEndian.AppendUint32(out,phase)
    out=append(out,0xff)
    return binary.LittleEndian.AppendUint32(out,fall)
}

// A single test module owns one character and one ride, serialized by action.
var walkAnchor time.Time
var walkGuid, walkEpoch uint64
var walkBase [4]float32
var walkUp bool

func (b *bridge) walkLift(ctx context.Context,r *api.AsqTestRequest,p [4]float32,flags uint32,epoch uint64) (*api.StepResponse,error) {
    bad:=status.Error(codes.Aborted,"walk lift gate")
    if b.isRooted() || b.isCharging() || b.pathFalling || b.pathSwimming {return nil,bad}
    if r.Phase=="lift-gps" {
        _,err:=b.session.SendPacket(ctx,&mod.SendPacketRequest{Opcode:0x95,Payload:probePayload(r.Phase)})
        return &api.StepResponse{},err
    }
    if r.FloorZ==nil || math.Abs(b.currentMoveSpeed(true,false)-7)>.001 {return nil,bad}
    entering:=r.Phase=="walk-in" && (probePhase=="walk-stage" || probePhase=="up-stage")
    if entering {
        walkUp=probePhase=="up-stage"
        stage:=[4]float32{-1282.24,182.791797,129.993912,2.094395}
        if walkUp {stage=[4]float32{-1279.234,193.6852,68.55182,3.665191}}
        if flags!=0 || len(r.Base)!=4 || r.LiftGuid==0 || r.ProgressMs>=30033 ||
            !(math.Abs(float64(p[0]-stage[0]))<.001 && math.Abs(float64(p[1]-stage[1]))<.001 &&
            math.Abs(float64(p[2]-*r.FloorZ))<.001 && math.Abs(float64(p[2]-stage[2]))<.001 && math.Abs(float64(p[3]-stage[3]))<.00001) {return nil,bad}
        for i,v:=range []float32{-1286.24,189.72,130.08,-1.07338} {if !(math.Abs(float64(r.Base[i]-v))<.0001){return nil,bad}}
        b.mu.Lock()
        walkAnchor=time.Time{}
        for _,pkt:=range b.packets {
            if pkt.Sequence==r.LiftSeq && (pkt.Opcode==0xa9 || pkt.Opcode==0x1f6) {
                walkAnchor=b.started.Add((time.Duration(pkt.MonotonicMs)-time.Duration(r.ProgressMs))*time.Millisecond)
            }
        }
        b.mu.Unlock()
        walkBase,walkGuid,walkEpoch=[4]float32(r.Base),r.LiftGuid,epoch
    } else {
        floor,radius:=68.55182,.16
        if walkUp {floor,radius=129.993912,.3}
        if r.Phase!="walk-out" || probePhase!="walk-in" || flags!=0x200 || walkEpoch!=epoch ||
            !(math.Abs(float64(*r.FloorZ)-floor)<.001 && math.Hypot(float64(p[0]-walkBase[0]),float64(p[1]-walkBase[1]))<radius) {return nil,bad}
    }
    if walkAnchor.IsZero() || time.Since(walkAnchor)>90*time.Second {return nil,bad}
    phase:=func()uint32{return uint32(time.Since(walkAnchor).Milliseconds())%30033}
    lower:=uint32(0)
    base:=walkBase
    if entering==walkUp {lower=15000;base[2]-=61.244316}
    if phase()<lower+550 || phase()>lower+2400 {return nil,bad}
    probePhase=r.Phase
    origin:=p
    sn,cs:=math.Sincos(float64(p[3]))
    if !entering {cs,sn=sn,-cs}
    if !entering && walkUp {cs,sn=-cs,-sn}
    type frame struct{ms,op,mask uint32}
    plan:=[]frame{{0,0xb5,1},{500,0xee,1},{533,0x38d,0x201},{1033,0xee,0x201},{1133,0xb7,0x200}}
    if !entering {plan=[]frame{{0,0xb9,0x208},{500,0xee,0x208},{735,0x38d,0x208},{1150,0xba,0}}}
    if walkUp {
        // B #640 is still stepping over the rim at 500ms. Delay attachment
        // until the center ray reaches the flat Elevatorcar deck at 550ms.
        plan=[]frame{{0,0xb5,1},{550,0x38d,0x201},{1050,0xee,0x201},{1171,0xb7,0x200}}
        if !entering {plan=[]frame{{0,0xb8,0x204},{500,0xee,0x204},{719,0x38d,0x204},{1156,0xba,0}}}
    }
    var start,dt uint32
    for _,f:=range plan {
        var clock uint32
        for {
            c,e:=b.session.GetClock(ctx,&emptypb.Empty{});if e!=nil{return nil,e}
            clock=c.ClientTimeMs
            if f.ms==0 {start=clock}
            dt=clock-start
            if dt>=f.ms {break}
            select{case <-ctx.Done():return nil,ctx.Err();case <-time.After(time.Duration(f.ms-dt)*time.Millisecond):}
        }
        at:=phase()
        if at<lower+500 || at>lower+4000 || dt>f.ms+15 {return nil,bad}
        b.mu.Lock()
        valid:=b.position==p && b.moveFlags==flags && b.motionEpoch==epoch && !b.rooted && b.positioned && !b.transferPending && !b.clientControlDisabled
        ft:=b.ackFall.ms
        b.mu.Unlock()
        if !valid || b.currentMoveSpeed(true,false)!=7 {return nil,bad}
        d:=float64(dt)*.007
        p[0]=origin[0]+float32(cs*d);p[1]=origin[1]+float32(sn*d)
        guid:=walkGuid
        if !entering && f.op==0x38d {guid=0}
        p[2]=*r.FloorZ
        var raw []byte
        if f.mask&0x200!=0 {
            if guid!=0 {
                p[2]=base[2]+.0400390625
                if walkUp {p[2]=base[2]+.0399782658}
            }
            raw=liftMovement(p,base,guid,clock,at,ft,f.mask)
        } else {raw=movementPayloadWithFall(10,f.mask,clock,p,ft,0,0,0,0)}
        if _,err:=b.session.SendPacket(ctx,&mod.SendPacketRequest{Opcode:f.op,Payload:raw});err!=nil{return nil,err}
        b.mu.Lock()
        if b.motionEpoch!=epoch || b.rooted || b.moveFlags!=flags {b.mu.Unlock();return nil,bad}
        flags=f.mask
        if guid==0 {flags &^= 0x200}
        b.position,b.moveFlags=p,flags
        b.mu.Unlock()
    }
    return &api.StepResponse{SubmittedPosition:p[:],ElapsedMs:dt},nil
}

func (b *bridge) liftTest(ctx context.Context,r *api.AsqTestRequest,p [4]float32,flags uint32,seq,epoch uint64) (*api.StepResponse,error) {
    bad:=status.Error(codes.Aborted,"lift proof rejected")
    if b.isRooted() || b.isCharging() || b.pathFalling || b.pathSwimming {return nil,bad}
    send:=func(phase string)error{
        _,e:=b.session.SendPacket(ctx,&mod.SendPacketRequest{Opcode:0x95,Payload:probePayload(phase)})
        return e
    }
    if r.Phase=="home" {
        probePhase="home"
        return &api.StepResponse{},send("home")
    }
    if r.Phase=="lift-gps" && flags==0x200 && probePhase=="lift-board" {return &api.StepResponse{},send(r.Phase)}
    if r.Phase!="lift-board" || probePhase!="lift-stage" || flags!=0 || len(r.Base)!=4 || r.LiftGuid==0 || r.ProgressMs>=30033 ||
        !(math.Abs(float64(p[0]+1310))<.01 && math.Abs(float64(p[1]-190))<.01 && math.Abs(float64(p[2])-59.227744)<.005) {return nil,bad}
    base:=[4]float32(r.Base)
    for i,v:=range []float32{-1286.24,189.72,130.08,-1.07338} {if !(math.Abs(float64(base[i]-v))<.0001){return nil,bad}}
    b.mu.Lock()
    var anchor time.Time
    for _,pkt:=range b.packets {
        if pkt.Sequence==r.LiftSeq && (pkt.Opcode==0xa9 || pkt.Opcode==0x1f6) {anchor=b.started.Add(time.Duration(pkt.MonotonicMs)*time.Millisecond)}
    }
    b.mu.Unlock()
    phase:=func()uint32{return (r.ProgressMs+uint32(time.Since(anchor).Milliseconds()))%30033}
    if anchor.IsZero() || time.Since(anchor)>40*time.Second || phase()<800 || phase()>2500 {return nil,bad}
    probePhase=r.Phase
    if e:=send(r.Phase);e!=nil{return nil,e}
    wait,cancel:=context.WithTimeout(ctx,2*time.Second);defer cancel()
    for {
        b.mu.Lock()
        changed:=b.serverPositionSeq>seq && b.serverPositionValid
        p=b.position
        valid:=b.motionEpoch==epoch+1 && b.positioned && b.currentMapID==1 && !b.rooted && !b.transferPending && !b.clientControlDisabled && b.moveFlags==0
        b.mu.Unlock()
        if changed {
            if !valid || math.Abs(float64(p[0]-base[0]))>.0001 || math.Abs(float64(p[1]-base[1]))>.0001 || math.Abs(float64(p[2])-130.48)>.001 || p[3]!=0 {return nil,bad}
            break
        }
        select{case <-wait.Done():return nil,wait.Err();case <-time.After(4*time.Millisecond):}
    }
    // Measured center contact #1035 (not the canopy #496). At this phase
    // the DBC nodes have zero displacement throughout the entire short fall.
    floor:=base[2]+.04006958
    ms:=uint32(math.Ceil(1000*math.Sqrt(2*float64(p[2]-floor)/wowGravity)))
    start,e:=b.session.GetClock(wait,&emptypb.Empty{});if e!=nil{return nil,e}
    for {
        now,e:=b.session.GetClock(wait,&emptypb.Empty{});if e!=nil{return nil,e}
        dt:=now.ClientTimeMs-start.ClientTimeMs
        if dt<ms {select{case <-wait.Done():return nil,wait.Err();case <-time.After(time.Duration(ms-dt)*time.Millisecond):};continue}
        at:=phase()
        b.mu.Lock()
        valid:=b.motionEpoch==epoch+1 && b.position==p && b.moveFlags==0 && !b.rooted && b.positioned && !b.transferPending && !b.clientControlDisabled
        b.mu.Unlock()
        if !valid || at<800 || at>3700 || dt>ms+80 {return nil,bad}
        p[2]=floor
        raw:=liftContact(p,base,r.LiftGuid,now.ClientTimeMs,at,dt)
        if _,e=b.session.SendPacket(wait,&mod.SendPacketRequest{Opcode:0xc9,Payload:raw});e!=nil{return nil,e}
        b.mu.Lock();defer b.mu.Unlock()
        if b.motionEpoch!=epoch+1 || b.rooted || b.moveFlags!=0 {return nil,bad}
        b.moveFlags=0x200;b.position=p;b.ackFall=fallSnapshot{ms:dt}
        return &api.StepResponse{SubmittedPosition:p[:],ElapsedMs:dt},nil
    }
}
