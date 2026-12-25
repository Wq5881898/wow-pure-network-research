// Isolated Asq 20808 / 164871. No movement submissions in transit.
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

// One isolated module per character session. Protected by action.
var boardedShip uint64
var boardedLocal [4]float32
var returning, zeppelin bool

func shipOffset(pos,base [4]float32) [4]float32 {
    sn,cs:=math.Sincos(float64(base[3]))
    dx,dy:=float64(pos[0]-base[0]),float64(pos[1]-base[1])
    yaw:=math.Mod(float64(pos[3]-base[3])+2*math.Pi,2*math.Pi)
    return [4]float32{float32(dx*cs+dy*sn),float32(dy*cs-dx*sn),pos[2]-base[2],float32(yaw)}
}

func shipNear(a,b [4]float32,eps float64) bool {
    for i,v:=range a {
        delta:=float64(v-b[i]);if i==3 {delta=math.Remainder(delta,2*math.Pi)}
        if !(math.Abs(delta)<=eps){return false}
    }
    return true
}

func (b *bridge) shipTest(ctx context.Context,r *api.AsqTestRequest,p [4]float32,flags uint32,epoch uint64) (*api.StepResponse,error) {
    bad:=status.Error(codes.FailedPrecondition,"transport proof rejected")
    if r.Phase=="home" || r.Phase=="lift-gps" || r.Phase=="end" {
        _,err:=b.session.SendPacket(ctx,&mod.SendPacketRequest{Opcode:0x95,Payload:probePayload(r.Phase)})
        if err==nil && r.Phase!="lift-gps" {probePhase=r.Phase}
        return &api.StepResponse{},err
    }
    stage:=[4]float32{-993.780195,-3828.825057,5.618671,4.194285}
    if probePhase=="zep-stage" {stage=[4]float32{1322.600977,-4652.49601,53.82851,4.8073}}
    if (r.Phase=="return-stage" && probePhase=="ship-stage") || (r.Phase=="zep-return-stage" && probePhase=="zep-stage") {
        b.mu.Lock()
        ok:=b.currentMapID==1 && b.positioned && flags==0 && !b.rooted && !b.clientControlDisabled && b.motionEpoch==epoch && shipNear(p,stage,.002)
        b.mu.Unlock()
        if !ok {return nil,bad}
        probePhase=r.Phase
        _,err:=b.session.SendPacket(ctx,&mod.SendPacketRequest{Opcode:0x95,Payload:probePayload(r.Phase)})
        return &api.StepResponse{},err
    }
    entering:=r.Phase=="ship-in" && (probePhase=="ship-stage" || probePhase=="return-stage" || probePhase=="zep-stage" || probePhase=="zep-return-stage")
    if entering {
        returning=probePhase=="return-stage" || probePhase=="zep-return-stage"
        zeppelin=probePhase=="zep-stage" || probePhase=="zep-return-stage"
    }
    if !entering && !(r.Phase=="ship-out" && probePhase=="ship-aboard") {return nil,bad}
    if r.LiftGuid==0 || len(r.Base)!=4 || b.currentMoveSpeed(true,false)!=7 || b.isCharging() {return nil,bad}
    base:=[4]float32(r.Base)
    berth:=[4]float32{-1005.6134,-3841.6477,0,2.6234884}
    region,first,last:=uint32(1),uint32(42000),uint32(73000)
    // Milliseconds from the real start clock. Support table: 0.05 yd spacing.
    ticks:=[]uint32{0,500,590,1090,1297}
    change:=2
    if entering==returning {
        region,first,last=0,161000,188000
        berth=[4]float32{-14277.7451,582.86615,0,2.8190644}
    }
    if !entering {
        ticks=[]uint32{0,500,1000,1500,2000,2500,2900,3150}
        change=6
    }
    if returning {
        stage=[4]float32{-14278.455259,568.342357,6.396984,1.248268}
        ticks=[]uint32{0,343,843,870};change=1
        if !entering {ticks=[]uint32{0,500,1000,1500,2000,2500,2950,3070,3250,3550};change=7}
    }
    period:=uint32(231110)
    minZ,maxZ:=float32(5.5),float32(6.8)
    if zeppelin {
        period=239262
        if returning {stage=[4]float32{2065.962006,286.821436,97.03141,2.87231}}
        if region==1 {
            berth=[4]float32{1318.1068,-4658.0469,71.86043,4.8073};first,last=50000,65000
        } else {
            berth=[4]float32{2062.376,292.99805,114.97295,2.87231};first,last=170000,190000
        }
        minZ,maxZ=berth[2]-18.2,berth[2]-17.6
        ticks=[]uint32{0,500,650,1150};change=2
        // Keep the pre-detach heartbeat on the deck even with 20 ms jitter.
        if !entering {ticks=[]uint32{0,460,600,1100,1150}}
    }
    if !shipNear(base,berth,.04) || math.Abs(float64(base[3]-berth[3]))>.001 || math.Abs(float64(base[2]-berth[2]))>.002 || len(r.Heights)!=len(ticks)*4 {return nil,bad}
    for _,z:=range r.Heights {if !(z>minZ && z<maxZ){return nil,bad}}
    b.mu.Lock()
    var anchor time.Time
    for _,pkt:=range b.packets {
        if pkt.Sequence==r.LiftSeq && (pkt.Opcode==0xa9 || pkt.Opcode==0x1f6) {anchor=b.started.Add(time.Duration(pkt.MonotonicMs)*time.Millisecond)}
    }
    valid:=b.currentMapID==region && !b.rooted && !b.clientControlDisabled && !b.transferPending && b.motionEpoch==epoch && !anchor.IsZero()
    if entering {
        valid=valid && b.positioned && flags==0 && !b.transportUnresolved && shipNear(p,stage,.002)
    } else {
        // Only accept the matched arrival create and the independently
        // observed *stationary* server GPS, never the old embarkation XYZ.
        valid=valid && b.transportUnresolved && r.LiftGuid==boardedShip && len(r.Passenger)==4 && shipNear(b.transportLocal,boardedLocal,.002)
        if valid {
            p=[4]float32(r.Passenger)
            valid=shipNear(shipOffset(p,base),boardedLocal,.003)
        }
    }
    b.mu.Unlock()
    phase:=func()uint32{return (r.ProgressMs+uint32(time.Since(anchor).Milliseconds()))%period}
    if !valid || phase()<first || phase()>last || time.Since(anchor)>80*time.Second {return nil,bad}
    origin:=p
    sn,cs:=math.Sincos(float64(origin[3]))
    if zeppelin {
        if entering {cs,sn=sn,-cs} else {cs,sn=-sn,cs}
    }
    var start,dt uint32
    for i,target:=range ticks {
        var clock uint32
        for {
            c,e:=b.session.GetClock(ctx,&emptypb.Empty{});if e!=nil{return nil,e}
            clock=c.ClientTimeMs
            if i==0 {start=clock}
            dt=clock-start
            if dt>=target {break}
            delay:=target-dt;if delay>25 {delay=25}
            select{case <-ctx.Done():return nil,ctx.Err();case <-time.After(time.Duration(delay)*time.Millisecond):}
        }
        at:=phase()
        if at<first || at>last+4000 || dt-target>20 || b.currentMoveSpeed(true,false)!=7 {return nil,bad}
        b.mu.Lock()
        valid=b.motionEpoch==epoch && !b.transferPending && !b.rooted && !b.clientControlDisabled && b.moveFlags==flags && !time.Now().Before(b.chargingUntil)
        b.mu.Unlock()
        if !valid {return nil,bad}
        f:=float32(dt-target)*.14
        k:=int(f);f-=float32(k)
        z:=r.Heights[4*i+k]*(1-f)+r.Heights[4*i+k+1]*f
        distance:=float64(dt)*.007
        p=[4]float32{origin[0]+float32(cs*distance),origin[1]+float32(sn*distance),z,origin[3]}
        op,mask:=uint32(0xee),uint32(1)
        if i==0 {op=0xb5} else if i==change {op=0x38d} else if i==len(ticks)-1 {op=0xb7;mask=0}
        if zeppelin {
            mask=4;if entering {mask=8}
            if i==0 {op=0xb8;if entering {op=0xb9}}
            if i==len(ticks)-1 {op=0xba;mask=0}
        }
        onDeck:=(i>=change)==entering
        var body []byte
        if onDeck || i==change {
            guid:=r.LiftGuid
            if !onDeck {guid=0}
            mask|=0x200
            body=liftMovement(p,base,guid,clock,at,0,mask)
        } else {body=movementPayload(10,mask,clock,p)}
        if _,e:=b.session.SendPacket(ctx,&mod.SendPacketRequest{Opcode:op,Payload:body});e!=nil{return nil,e}
        b.mu.Lock()
        if b.motionEpoch!=epoch || b.rooted || b.moveFlags!=flags {b.mu.Unlock();return nil,bad}
        if !onDeck {mask &^=0x200}
        b.position,b.positioned,b.moveFlags=p,true,mask
        b.transportUnresolved=false
        b.ackFall=fallSnapshot{}
        flags=mask
        b.mu.Unlock()
    }
    if entering {
        boardedShip,boardedLocal=r.LiftGuid,shipOffset(p,base)
        probePhase="ship-aboard"
    } else {probePhase="ship-exited"}
    return &api.StepResponse{SubmittedPosition:p[:],ElapsedMs:dt},nil
}
