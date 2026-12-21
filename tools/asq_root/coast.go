// Isolated Asq test only. The Python controller checks the real map/VMap
// before departure and again at the actual hover and shore positions.
package main

import (
    "context"
    "math"
    "time"

    mod "github.com/agent-wow/agent-wow/pkg/modules/v1"
    "google.golang.org/grpc/codes"
    "google.golang.org/grpc/status"
    "google.golang.org/protobuf/types/known/emptypb"
    api "wow-research/bridge/api"
)

func (b *bridge) coastTest(ctx context.Context, r *api.AsqTestRequest, p [4]float32, flags uint32, seq, epoch uint64) (*api.StepResponse,error) {
    invalid:=status.Error(codes.Aborted,"Asq coast state mismatch")
    if b.isMovementBlocked() || b.pathFalling || r.FloorZ==nil || len(r.SupportXy)!=2 ||
        r.SupportXy[0]!=p[0] || r.SupportXy[1]!=p[1] {return nil,invalid}
    floor:=*r.FloorZ
    dry:=!b.pathSwimming && math.Abs(float64(p[1]+5045))<.02 && math.Abs(float64(p[2]-floor))<.005 && math.Abs(float64(floor)-2.646)<.005
    launch:=dry && math.Abs(float64(p[3])-4.712389)<.00001
    switch r.Phase {
    case "home":
        if !dry || flags!=0 || (probePhase!="ashore" && probePhase!="beach") {return nil,invalid}
    case "enable":
        if !launch || flags!=0 || probePhase!="beach" {return nil,invalid}
    case "offshore":
        if !launch || flags!=flightPermit || probePhase!="enable" {return nil,invalid}
        probePhase=r.Phase
        if err:=b.flightProbe(ctx,p,floor,epoch,r.Phase);err!=nil{return nil,err}
        b.mu.Lock();defer b.mu.Unlock()
        return &api.StepResponse{SubmittedPosition:append([]float32(nil),b.position[:]...)},nil
    case "splash":
        if probePhase!="offshore" || flags!=flightPermit|moveFlying || !(p[2]>4.7 && p[2]<5.3 &&
            p[1] < -5074.9 && p[1]>-5076 && math.Abs(float64(floor)+1.4347)<.001) {return nil,invalid}
    case "ashore":
        if probePhase!="splash" || !b.pathSwimming || flags!=0x00200000 || !(p[1] < -5074.9 &&
            floor > -1.435 && floor < -1.32) {return nil,invalid}
        probePhase=r.Phase
        b.shoreContact=&[3]float32{p[0],-5065.7,floor}
        return &api.StepResponse{SubmittedPosition:p[:]},nil
    default:return nil,invalid
    }
    probePhase=r.Phase
    _,err:=b.session.SendPacket(ctx,&mod.SendPacketRequest{Opcode:0x95,Payload:probePayload(r.Phase)})
    if err!=nil || r.Phase=="home" {return &api.StepResponse{},err}
    want:=uint32(flightEnable);if r.Phase=="splash" {want=flightDisable}
    wait,cancel:=context.WithTimeout(ctx,3*time.Second);defer cancel()
    for {
        b.mu.Lock()
        var request []byte
        for _,pkt:=range b.packets {
            if pkt.Sequence<=seq || (pkt.Opcode!=flightEnable && pkt.Opcode!=flightDisable) {continue}
            if pkt.Opcode!=want || request!=nil {b.mu.Unlock();return nil,invalid}
            request=pkt.Payload
        }
        valid:=b.motionEpoch==epoch && b.position==p && b.moveFlags==flags && b.positioned && !b.rooted
        ft:=b.ackFall.ms
        b.mu.Unlock()
        if !valid {return nil,invalid}
        if request==nil {select{case <-wait.Done():return nil,wait.Err();case <-time.After(5*time.Millisecond):};continue}
        clock,e:=b.session.GetClock(wait,&emptypb.Empty{});if e!=nil{return nil,e}
        start:=clock.ClientTimeMs
        ack,ok:=groundedFlightAck(want,request,10,flags,start,p,ft)
        if want==flightDisable {ack,ok=hoverReleaseAck(request,10,flags,start,p)}
        if !ok {return nil,invalid}
        if _,e=b.session.SendPacket(wait,&mod.SendPacketRequest{Opcode:0x345,Payload:ack});e!=nil{return nil,e}
        b.mu.Lock()
        if b.motionEpoch!=epoch || b.position!=p || b.moveFlags!=flags || b.rooted {b.mu.Unlock();return nil,invalid}
        if want==flightEnable {b.moveFlags|=flightPermit;b.mu.Unlock();return &api.StepResponse{},nil}
        b.moveFlags=moveFalling
        b.ackFall=fallSnapshot{x:float32(math.Cos(float64(p[3]))),y:float32(math.Sin(float64(p[3]))),valid:true}
        b.mu.Unlock()
        return b.coastDrop(wait,p,floor,start,epoch)
    }
}

// From rest, fixed XY. Water contact is a depth threshold, not a solid
// floor: evaluate gravity at the actual frame, including sub-frame overshoot.
func (b *bridge) coastDrop(ctx context.Context, p [4]float32, threshold float32, start uint32, epoch uint64) (*api.StepResponse,error) {
    origin:=p
    contact:=uint32(math.Ceil(1000*math.Sqrt(2*float64(p[2]-threshold)/wowGravity)))
    next:=uint32(500)
    flags:=uint32(moveFalling)
    for {
        c,err:=b.session.GetClock(ctx,&emptypb.Empty{});if err!=nil{return nil,err}
        dt:=c.ClientTimeMs-start
        if dt>contact+100 {return nil,status.Error(codes.Aborted,"missed safe water column")}
        b.mu.Lock()
        if b.motionEpoch!=epoch || b.rooted || b.position!=p || b.moveFlags!=flags || !b.positioned {b.mu.Unlock();return nil,status.Error(codes.Aborted,"coast interrupted")}
        t:=float64(dt)/1000
        p[2]=origin[2]-float32(.5*wowGravity*t*t)
        b.position=p;b.ackFall.ms=dt
        op:=uint32(0)
        if dt>=contact {op=0xca;flags=0x00200000} else if dt>=next {op=0xee;flags|=0x2000;next+=500}
        fall:=b.ackFall
        if op==0xee {b.moveFlags=flags}
        b.mu.Unlock()
        if op!=0 {
            payload:=movementPayloadWithFall(10,flags,c.ClientTimeMs,p,dt,0,fall.x,fall.y,0)
            if _,err=b.session.SendPacket(ctx,&mod.SendPacketRequest{Opcode:op,Payload:payload});err!=nil{return nil,err}
            if op==0xca {
                b.mu.Lock();defer b.mu.Unlock()
                if b.motionEpoch!=epoch || b.rooted || b.position!=p || b.moveFlags&moveFalling==0 {return nil,status.Error(codes.Aborted,"swim superseded")}
                b.pathSwimming=true;b.moveFlags=flags;b.ackFall=fallSnapshot{ms:dt}
                return &api.StepResponse{SubmittedPosition:p[:],ElapsedMs:dt},nil
            }
        }
        delay:=contact-dt;if next>dt && next-dt<delay {delay=next-dt};if delay>25 {delay=25}
        select {case <-ctx.Done():return nil,ctx.Err();case <-time.After(time.Duration(delay)*time.Millisecond):}
    }
}
