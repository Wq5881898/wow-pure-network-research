// Compiled only into the isolated Asq test module. No arbitrary command input.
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

// One module instance per test login. Protected by b.action.
var probePhase string

func probePayload(phase string) []byte {
    var line string
    switch phase {
    case "start": line = ".packetlog Asq on"
    case "knock-stage": line = ".go xyz -9083.849609 -182.028 74.340909 0 0"
    case "knock-stage-se": line = ".go xyz -9076.3855 -184.028 74.732 0 2.618"
    case "knock-stage-s": line = ".go xyz -9079.8496 -186.028 74.272 0 1.571"
    case "knock-stage-n": line = ".go xyz -9079.8496 -178.028 74.526 0 4.712"
    case "knock-show": line = ".gm visible on"
    case "knock-off": line = ".gm off"
    case "knock-push": line = ".cast back 10689"
    case "knock-up": line = ".cast back 23699"
    case "knock-on": line = ".gm on"
    case "knock-hide": line = ".gm visible off"
    case "ship-stage": line = ".go xyz -993.780195 -3828.825057 5.618671 1 4.194285"
    case "zep-stage": line = ".go xyz 1322.600977 -4652.49601 53.82851 1 4.8073"
    case "zep-return-stage": line = ".go xyz 2065.962006 286.821436 97.03141 0 2.87231"
    case "return-stage": line = ".go xyz -14278.455259 568.342357 6.396984 0 1.248268"
    case "beach": line = ".go xyz -860 -5045 2.646288 1 4.712389"
    case "lift-stage": line = ".go xyz -1310 190 59.227744 1 0"
    case "walk-stage": line = ".go xyz -1282.24 182.791797 129.993912 1 2.094395"
    case "up-stage": line = ".go xyz -1279.234 193.6852 68.55182 1 3.665191"
    case "lift-board": line = ".go xyz -1286.24 189.72 130.48 1 0"
    case "lift-gps": line = ".gps"
    case "home": line = ".go xyz 1125.436157 -1761.194702 62.1594 0 5.60086"
    case "root", "air-root": line = ".aura 122"
    case "enable": line = ".gm fly on"
    case "disable", "revoke", "fall-root", "root-off", "splash": line = ".gm fly off"
    case "end": line = ".packetlog Asq off"
    default: return nil
    }
    // ChatHandler.cpp:60,243,255; Asq #1751 and #3693, SAY / Common.
    data := binary.LittleEndian.AppendUint32(nil,1)
    data = binary.LittleEndian.AppendUint32(data,7)
    return append(append(data,line...),0)
}

func (b *bridge) AsqRootTest(ctx context.Context, r *api.AsqTestRequest) (*api.StepResponse,error) {
    b.action.Lock()
    defer b.action.Unlock()
    b.mu.Lock()
    p := b.position
    coast:=b.currentMapID==1 && math.Abs(float64(p[0]+860))<.02 && p[1]>=-5076 && p[1]<=-5044
    walk:=b.currentMapID==1 && (probePhase=="walk-stage" || probePhase=="up-stage" || probePhase=="walk-in" || probePhase=="walk-out")
    lift:=b.currentMapID==1 && (probePhase=="lift-stage" || probePhase=="lift-board" || walk)
    ready := b.guid=="10" && (b.currentMapID==0 || coast || lift || (r!=nil && r.Phase=="end")) && b.positioned && !b.transferPending && !b.clientControlDisabled
    stationary := b.moveFlags &^ flightPermit==0 && !b.rooted && !b.pathFalling && !b.pathSwimming
    seq, epoch, flags := b.sequence, b.motionEpoch, b.moveFlags
    ship:=b.guid=="10" && r!=nil && !b.transferPending && (probePhase=="ship-stage" || probePhase=="return-stage" || probePhase=="zep-stage" || probePhase=="zep-return-stage" || probePhase=="ship-aboard" || probePhase=="ship-exited")
    b.mu.Unlock()
    if ship {return b.shipTest(ctx,r,p,flags,epoch)}
    if !ready || r==nil { return nil,status.Error(codes.FailedPrecondition,"wrong test context") }
    if probePhase=="knock-stage" || probePhase=="knock-stage-se" || probePhase=="knock-stage-s" || probePhase=="knock-stage-n" || probePhase=="knock-selected" || probePhase=="knock-done" {
        return b.knockTest(ctx,r,p,flags,epoch)
    }
    if (r.Phase=="knock-stage" || r.Phase=="knock-stage-se" || r.Phase=="knock-stage-s" || r.Phase=="knock-stage-n") && probePhase=="start" && stationary && flags==0 && !b.isCharging() &&
        shipNear(p,[4]float32{1125.436157,-1761.194702,62.1594,5.60086},.005) {
        probePhase=r.Phase
        _,err:=b.session.SendPacket(ctx,&mod.SendPacketRequest{Opcode:0x95,Payload:probePayload(r.Phase)})
        return &api.StepResponse{},err
    }
    if walk && r.Phase!="end" && r.Phase!="home" {return b.walkLift(ctx,r,p,flags,epoch)}
    if lift && r.Phase!="end" {return b.liftTest(ctx,r,p,flags,seq,epoch)}
    if coast && r.Phase!="end" {
        return b.coastTest(ctx,r,p,flags,seq,epoch)
    }
    if (r.Phase=="zep-stage" || r.Phase=="ship-stage" || r.Phase=="beach" || r.Phase=="lift-stage" || r.Phase=="walk-stage" || r.Phase=="up-stage") && probePhase=="start" && stationary && flags==0 && !b.isCharging() &&
        math.Abs(float64(p[0])-1125.436)<.05 && math.Abs(float64(p[1])+1761.195)<.05 && math.Abs(float64(p[2])-62.1594)<.005 {
        probePhase=r.Phase
        _,err:=b.session.SendPacket(ctx,&mod.SendPacketRequest{Opcode:0x95,Payload:probePayload(r.Phase)})
        return &api.StepResponse{},err
    }
    allowed := (r.Phase=="start" && probePhase=="") || (r.Phase=="root" && probePhase=="start") ||
        (r.Phase=="enable" && probePhase=="start" && flags==0) ||
        ((r.Phase=="vertical" || r.Phase=="horizontal" || r.Phase=="hover") && probePhase=="enable" && flags==flightPermit) ||
        (r.Phase=="air-root" && probePhase=="hover" && flags==flightPermit|moveFlying) ||
        (r.Phase=="fall-root" && probePhase=="hover" && flags==flightPermit|moveFlying) ||
        (r.Phase=="root-off" && probePhase=="air-root" && flags==flightPermit|moveFlying|moveRoot) ||
        (r.Phase=="revoke" && (probePhase=="hover" || probePhase=="air-root") && flags==flightPermit|moveFlying) ||
        (r.Phase=="descend" && probePhase=="hover" && flags==flightPermit|0x02000000) ||
        (r.Phase=="disable" && (probePhase=="enable" || probePhase=="landed") && flags==flightPermit) ||
        (r.Phase=="end" && probePhase!="" && probePhase!="end")
    if !allowed { return nil,status.Error(codes.FailedPrecondition,"out-of-order test phase") }
    oldSite:=math.Abs(float64(p[0])-1123.44)<.1 && math.Abs(float64(p[1])+1759.74)<.1 && math.Abs(float64(p[2])-61.8718)<.01
    airSite:=math.Abs(float64(p[0])-1125.436)<.05 && math.Abs(float64(p[1])+1761.195)<.05 && math.Abs(float64(p[2])-62.1594)<.005
    if r.Phase=="horizontal" && !oldSite || r.Phase=="hover" && !airSite {return nil,status.Error(codes.FailedPrecondition,"unreviewed flight origin")}
    combo:=r.Phase=="fall-root" || r.Phase=="root-off"
    if !combo && r.Phase!="end" && r.Phase!="descend" && r.Phase!="disable" && r.Phase!="air-root" && r.Phase!="revoke" && (!stationary || b.isCharging() || !(oldSite || airSite)) {
        return nil,status.Error(codes.FailedPrecondition,"not at verified ground point")
    }
    permission := r.Phase=="enable" || r.Phase=="disable" || r.Phase=="revoke" || combo
    if (r.Phase=="enable" || r.Phase=="disable" || r.Phase=="vertical" || r.Phase=="horizontal" || r.Phase=="hover") && (!stationary || b.isCharging() || r.FloorZ==nil || !(math.Abs(float64(*r.FloorZ-p[2]))<=.005)) {
        return nil,status.Error(codes.FailedPrecondition,"not grounded")
    }
    if (combo || r.Phase=="descend" || r.Phase=="revoke" || r.Phase=="air-root") && ((b.isMovementBlocked() && r.Phase!="root-off") || r.FloorZ==nil || len(r.SupportXy)!=2 || r.SupportXy[0]!=p[0] || r.SupportXy[1]!=p[1] ||
        !(p[2]-*r.FloorZ>0.6 && p[2]-*r.FloorZ<3.5)) {
        return nil,status.Error(codes.FailedPrecondition,"landing column mismatch")
    }
    probePhase=r.Phase // never re-dispatch an uncertain mutation
    if r.Phase=="vertical" || r.Phase=="horizontal" || r.Phase=="descend" || r.Phase=="hover" {
        if err:=b.flightProbe(ctx,p,*r.FloorZ,epoch,r.Phase);err!=nil{return nil,err}
        probePhase="landed"
        if r.Phase=="horizontal" || r.Phase=="hover" {probePhase="hover"}
        b.mu.Lock();defer b.mu.Unlock()
        if b.motionEpoch!=epoch {return nil,status.Error(codes.Aborted,"motion superseded")}
        return &api.StepResponse{SubmittedPosition:append([]float32(nil),b.position[:]...)},nil
    }
    if r.Phase=="fall-root" || r.Phase=="revoke" {
        b.mu.Lock()
        if b.motionEpoch!=epoch || b.rooted || b.position!=p || b.moveFlags!=flags || math.Abs(float64(*r.FloorZ)-62.159)>.005 {
            b.mu.Unlock();return nil,status.Error(codes.Aborted,"invalid combo origin")
        }
        b.verticalOrders=make(chan rootOrder,2)
        b.mu.Unlock()
        defer b.finishVerticalOrders(10,epoch)
    }
    _,err:=b.session.SendPacket(ctx,&mod.SendPacketRequest{Opcode:0x095,Payload:probePayload(r.Phase)})
    if err!=nil || !permission {return &api.StepResponse{},err}
    expected := uint32(flightEnable)
    if r.Phase!="enable" {expected=flightDisable}
    wait,cancel:=context.WithTimeout(ctx,3*time.Second)
    defer cancel()
    for {
        b.mu.Lock()
        var request []byte
        invalid:=false
        for _,pkt:=range b.packets {
            if pkt.Sequence<=seq || (pkt.Opcode!=flightEnable && pkt.Opcode!=flightDisable){continue}
            if pkt.Opcode!=expected || request!=nil {invalid=true;break}
            request=pkt.Payload
        }
        b.mu.Unlock()
        if invalid {return nil,status.Error(codes.Aborted,"conflicting flight orders")}
        if request!=nil {
            clock,e:=b.session.GetClock(wait,&emptypb.Empty{});if e!=nil{return nil,e}
            b.mu.Lock()
            valid:=b.positioned && b.position==p && b.motionEpoch==epoch && b.moveFlags==flags && b.rooted==(r.Phase=="root-off") && !b.transferPending && !b.clientControlDisabled
            ft:=b.ackFall.ms
            b.mu.Unlock()
            if r.Phase=="revoke" && valid {
                return b.releaseHover(wait,request,p,*r.FloorZ,epoch,flags,clock.ClientTimeMs)
            }
            if combo && valid {
                bounded,stop:=context.WithTimeout(ctx,12*time.Second);defer stop()
                return b.releaseHover(bounded,request,p,*r.FloorZ,epoch,flags,clock.ClientTimeMs)
            }
            ack,ok:=groundedFlightAck(expected,request,10,flags,clock.ClientTimeMs,p,ft)
            if !valid || !ok {return nil,status.Error(codes.Aborted,"stale flight order")}
            _,err=b.session.SendPacket(wait,&mod.SendPacketRequest{Opcode:0x345,Payload:ack})
            if err!=nil{return nil,err}
            b.mu.Lock()
            defer b.mu.Unlock()
            if b.motionEpoch!=epoch || b.position!=p || b.moveFlags!=flags {return nil,status.Error(codes.Aborted,"position changed during ACK")}
            if expected==flightEnable {b.moveFlags|=flightPermit} else {b.moveFlags &^=flightPermit}
            return &api.StepResponse{},nil
        }
        select {case <-wait.Done():return nil,wait.Err();case <-time.After(5*time.Millisecond):}
    }
}

// Isolated reproduction of Asq #585/586/588/805-816/875/880/882. Dry ground,
// launch from rest, level pitch. No flight permission change in the air.
func (b *bridge) flightProbe(ctx context.Context, pos [4]float32, floor float32, epoch uint64, phase string) error {
    const flying = flightPermit | 0x02000000
    const speed = 7.0 // verified character speed and captured 2.219 yd / 317 ms
    previous := pos
    priorFlags := uint32(flightPermit)
    if phase=="descend" {priorFlags=flying}
    emit := func(op, flags, clock, ft uint32) error {
        b.mu.Lock()
        valid:=b.motionEpoch==epoch && b.position==previous && b.positioned && b.moveFlags==priorFlags &&
            !b.transferPending && !b.clientControlDisabled && !b.rooted && !time.Now().Before(b.chargingUntil) &&
            (b.flightSpeed==0 || b.flightSpeed==speed)
        b.mu.Unlock()
        if !valid {return status.Error(codes.Aborted,"motion superseded")}
        if op==0xc9 && (pos[2]!=floor || priorFlags&moveFalling==0) {return status.Error(codes.Aborted,"no contact")}
        raw:=movementPayloadWithFall(10,flags,clock,pos,ft,0,float32(math.Cos(float64(pos[3]))),float32(math.Sin(float64(pos[3]))),speed)
        if _,err:=b.session.SendPacket(ctx,&mod.SendPacketRequest{Opcode:op,Payload:raw});err!=nil{return err}
        b.mu.Lock()
        defer b.mu.Unlock()
        if b.motionEpoch!=epoch || b.position!=previous || b.moveFlags!=priorFlags {return status.Error(codes.Aborted,"motion changed while sending")}
        b.position,b.moveFlags=pos,flags
        previous,priorFlags=pos,flags
        b.ackFall=fallSnapshot{ms:ft}
        if flags&moveFalling!=0 {b.ackFall=fallSnapshot{ft,0,float32(math.Cos(float64(pos[3]))),float32(math.Sin(float64(pos[3]))),speed,true}}
        return nil
    }
    tick:=func()(uint32,error){
        c,err:=b.session.GetClock(ctx,&emptypb.Empty{});if err!=nil{return 0,err};return c.ClientTimeMs,nil
    }
    waitUntil:=func(start,duration uint32)(uint32,error){
        for {
            now,err:=tick();if err!=nil{return 0,err}
            if now-start>=duration {return now,nil}
            select{case <-ctx.Done(): return 0,ctx.Err();case <-time.After(time.Duration(duration-(now-start))*time.Millisecond):}
        }
    }
    down,err:=tick();if err!=nil{return err}
    if phase!="descend" {
    start:=down
    if err=emit(0x346,flying,start,0);err!=nil{return err}
    if err=emit(0x359,flying|0x00400000,start,0);err!=nil{return err}
    top,err:=waitUntil(start,317);if err!=nil{return err}
    pos[2]+=float32(top-start)*speed/1000
    if err=emit(0x35a,flying,top,0);err!=nil{return err}
    if phase=="offshore" {
        begin,e:=waitUntil(top,600);if e!=nil{return e}
        if e=emit(0xb5,flying|1,begin,0);e!=nil{return e}
        origin:=pos
        for ms:=uint32(500);;ms+=500 {
            if ms>4286 {ms=4286}
            now,e:=waitUntil(begin,ms);if e!=nil{return e}
            d:=float64(now-begin)*speed/1000
            pos[0]=origin[0]+float32(math.Cos(float64(pos[3]))*d)
            pos[1]=origin[1]+float32(math.Sin(float64(pos[3]))*d)
            if now-begin>=4286 {return emit(0xb7,flying,now,0)}
            if e=emit(0xee,flying|1,now,0);e!=nil{return e}
        }
    }
    if phase=="hover" {return nil}
    down,err=waitUntil(top,600);if err!=nil{return err}
    if phase=="horizontal" {
        // Resolve XY from the actual client clock. Do not snap the return to its origin.
        yaw:=float64(pos[3]); x,y:=math.Cos(yaw),math.Sin(yaw)
        legs:=[]struct{begin,end,flag,ms uint32; dx,dy float64}{
            {0xb5,0xb7,1,350,x,y}, {0xb8,0xba,4,183,-y,x}, {0xb9,0xba,8,167,y,-x},
        }
        for i,leg:=range legs {
            if i>0 {down,err=waitUntil(down,180);if err!=nil{return err}}
            if err=emit(leg.begin,flying|leg.flag,down,0);err!=nil{return err}
            stop,e:=waitUntil(down,leg.ms);if e!=nil{return e}
            distance:=float64(stop-down)*speed/1000
            pos[0]+=float32(distance*leg.dx);pos[1]+=float32(distance*leg.dy)
            if err=emit(leg.end,flying,stop,0);err!=nil{return err}
            down=stop
        }
        return nil
    }
    }
    if err=emit(0x3a7,flying|0x00800000,down,0);err!=nil{return err}
    descent:=uint32(math.Round((float64(pos[2]-floor)-.39133)*1000/speed))
    release,err:=waitUntil(down,descent);if err!=nil{return err}
    pos[2]-=float32(release-down)*speed/1000
    if pos[2]<=floor {return status.Error(codes.Aborted,"missed near-ground transition; reconcile")}
    if err=emit(0x346,flightPermit|moveFalling,release,0);err!=nil{return err}
    fallMS:=uint32(math.Ceil(math.Sqrt(2*float64(pos[2]-floor)/wowGravity)*1000))
    landed,err:=waitUntil(release,fallMS);if err!=nil{return err}
    pos[2]=floor
    return emit(0xc9,flightPermit,landed,landed-release)
}

// Dry, stationary vertical release only. Clock and support must agree before contact.
func (b *bridge) releaseHover(ctx context.Context, request []byte, pos [4]float32, floor float32, epoch uint64, flags, start uint32) (*api.StepResponse,error) {
    ack,ok:=hoverReleaseAck(request,10,flags,start,pos)
    held:=flags==flightPermit|moveFlying|moveRoot
    b.mu.Lock();orders:=b.verticalOrders;b.mu.Unlock()
    if held && orders==nil {
        guid,counter,parsed:=parseForceRoot(request)
        ok=parsed && guid==10
        // #792: revoke permission only. Still rooted at the same airborne XYZ.
        ack=binary.LittleEndian.AppendUint32(verticalRootAck(10,counter,moveRoot,start,0,pos),0)
    }
    height:=float64(pos[2]-floor)
    if !ok || !(height>.6 && height<3.5) || math.Abs(float64(floor)-62.159)>.005 {
        return nil,status.Error(codes.FailedPrecondition,"invalid release")
    }
    if _,err:=b.session.SendPacket(ctx,&mod.SendPacketRequest{Opcode:0x345,Payload:ack});err!=nil{return nil,err}
    if held {
        b.mu.Lock()
        if b.motionEpoch!=epoch || b.position!=pos || !b.rooted || b.moveFlags!=flags {b.mu.Unlock();return nil,status.Error(codes.Aborted,"hold changed")}
        b.moveFlags=moveRoot;b.mu.Unlock()
        // Remain suspended. The normal Poll / root proof / unroot path now
        // owns release and gravity. Never wait on the test RPC for unroot.
        return &api.StepResponse{SubmittedPosition:pos[:]},nil
    }
    b.mu.Lock()
    if b.motionEpoch!=epoch || b.position!=pos || b.moveFlags!=flags || b.rooted {
        b.mu.Unlock();return nil,status.Error(codes.Aborted,"release interrupted")
    }
    b.moveFlags=moveFalling
    b.ackFall=fallSnapshot{0,0,float32(math.Cos(float64(pos[3]))),float32(math.Sin(float64(pos[3]))),0,true}
    b.mu.Unlock()
    var trigger func() error
    if probePhase=="fall-root" && orders!=nil && !held {
        trigger=func() error {
            _,err:=b.session.SendPacket(ctx,&mod.SendPacketRequest{Opcode:0x95,Payload:probePayload("root")})
            return err
        }
    }
    return b.settleVertical(ctx,10,pos,floor,epoch,start,trigger)
}
