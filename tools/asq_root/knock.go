// Only built into the Asq harness. The command source and flight corridor
// are restricted to the stationary Northshire wolf and westward dry slope.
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

const knockFlags = 1 | moveFalling | 0x4000 // FORWARD | FALLING | PENDING_STOP, even at zero XY speed.

// swimStartPayload builds MSG_MOVE_START_SWIM (0x0CA) matching the verified
// 36-byte WoW 3.3.5a client packet (asq_20261225_knock_water_ref01.pkt #834):
// flags=0x00200000 (SWIMMING only), pitch=0.0, fallTime preserved.
func swimStartPayload(guid uint64, clock, fallMs uint32, p [4]float32) []byte {
    const swimFlag = uint32(0x00200000)
    out := appendPackedGUID(nil, guid)
    out = binary.LittleEndian.AppendUint32(out, swimFlag)
    out = binary.LittleEndian.AppendUint16(out, 0)
    out = binary.LittleEndian.AppendUint32(out, clock)
    for _, v := range p {
        out = binary.LittleEndian.AppendUint32(out, math.Float32bits(v))
    }
    out = binary.LittleEndian.AppendUint32(out, 0)      // pitch = 0.0
    out = binary.LittleEndian.AppendUint32(out, fallMs) // preserved fallTime
    return out
}

// waterContact returns the first descending time (s) and XYZ where the knockback
// arc drops to or below (liquidZ - swimDepth), matching Asq Crystal Lake #834.
func (v impulse) waterContact(origin [4]float32, liquidZ, swimDepth float64) (float64, [4]float32, bool) {
    targetZ := liquidZ - swimDepth
    lo := -float64(v.wireZ) / wowGravity
    if lo < 0 {
        lo = 0
    }
    zAt := func(sec float64) float64 {
        return float64(origin[2]) - float64(v.wireZ)*sec - .5*wowGravity*sec*sec
    }
    for hi := lo + .001; hi <= 2.5; hi += .001 {
        if zAt(hi) > targetZ {
            lo = hi
            continue
        }
        for j := 0; j < 24; j++ {
            mid := .5 * (lo + hi)
            if zAt(mid) > targetZ {
                lo = mid
            } else {
                hi = mid
            }
        }
        d := float64(v.xy) * hi
        p := origin
        p[0] += float32(float64(v.x) * d)
        p[1] += float32(float64(v.y) * d)
        p[2] = float32(zAt(hi))
        return hi, p, true
    }
    return 0, origin, false
}

type impulse struct {
    counter uint32
    x,y,xy,wireZ float32
}

func readImpulse(data []byte,vertical bool) (impulse,bool) {
    id,off,ok:=readPackedGUID(data)
    if !ok || id!=10 || len(data)!=off+20 {return impulse{},false}
    f:=func(k int)float32{return math.Float32frombits(binary.LittleEndian.Uint32(data[off+k:]))}
    v:=impulse{binary.LittleEndian.Uint32(data[off:]),f(4),f(8),f(12),f(16)}
    ok=v.x == -1 && v.y==0 && ((vertical && v.xy==0 && v.wireZ>=-8 && v.wireZ<=-7) ||
        (!vertical && v.xy==10 && v.wireZ == -10))
    return v,ok
}

// readGeneralImpulse parses SMSG_MOVE_KNOCK_BACK for any unit-length horizontal
// direction (dx, dy). Callers MUST separately prove the corridor along (dx, dy)
// is clear of terrain walls and static M2/WMO geometry before using it live.
func readGeneralImpulse(data []byte,vertical bool) (impulse,bool) {
    id,off,ok:=readPackedGUID(data)
    if !ok || id!=10 || len(data)!=off+20 {return impulse{},false}
    f:=func(k int)float32{return math.Float32frombits(binary.LittleEndian.Uint32(data[off+k:]))}
    v:=impulse{binary.LittleEndian.Uint32(data[off:]),f(4),f(8),f(12),f(16)}
    mag:=math.Hypot(float64(v.x),float64(v.y))
    if math.IsNaN(mag) || math.Abs(mag-1.0)>.005 {return impulse{},false}
    ok=(vertical && v.xy==0 && v.wireZ>=-8 && v.wireZ<=-7) ||
        (!vertical && v.xy>0 && v.xy<=20 && v.wireZ>=-20 && v.wireZ<=-1)
    return v,ok
}

func (v impulse) body(clock,dt uint32,p [4]float32) []byte {
    return movementPayloadWithFall(10,knockFlags,clock,p,dt,v.wireZ,v.x,v.y,v.xy)
}

// Use the first descending intersection, not the height at launch. The
// samples are 0.05 yd apart, measured along (v.x, v.y) at the actual origin.
func (v impulse) arc(origin [4]float32,sec float64,floors []float32) ([4]float32,float64) {
    d:=float64(v.xy)*sec
    index:=int(d*20)
    if index<0 {index=0}
    if index+1>=len(floors) {index=len(floors)-2}
    part:=d*20-float64(index)
    floor:=float64(floors[index])*(1-part)+float64(floors[index+1])*part
    z:=float64(origin[2])-float64(v.wireZ)*sec-.5*wowGravity*sec*sec
    origin[0]+=float32(float64(v.x)*d)
    origin[1]+=float32(float64(v.y)*d)
    origin[2]=float32(z)
    return origin,z-floor
}

func (v impulse) contact(origin [4]float32,floors []float32) (float64,[4]float32,bool) {
    lo:= -float64(v.wireZ)/wowGravity
    for hi:=lo+.001;hi<=1.4;hi+=.001 {
        _,gap:=v.arc(origin,hi,floors)
        if gap>0 {lo=hi;continue}
        for j:=0;j<22;j++ {
            mid:=(lo+hi)*.5
            if _,g:=v.arc(origin,mid,floors);g>0 {lo=mid} else {hi=mid}
        }
        p,_:=v.arc(origin,hi,floors)
        return hi,p,true
    }
    return 0,origin,false
}

func (b *bridge) knockTest(ctx context.Context,r *api.AsqTestRequest,p [4]float32,flags uint32,epoch uint64) (*api.StepResponse,error) {
    bad:=status.Error(codes.Aborted,"knockback proof rejected")
    send:=func(c context.Context,op uint32,raw []byte) error {
        _,err:=b.session.SendPacket(c,&mod.SendPacketRequest{Opcode:op,Payload:raw});return err
    }
    if r.Phase=="knock-stage" || r.Phase=="knock-stage-se" || r.Phase=="knock-stage-s" || r.Phase=="knock-stage-n" {
        if flags!=0 || b.isMovementBlocked() {return nil,bad}
        probePhase=r.Phase
        return &api.StepResponse{},send(ctx,0x95,probePayload(r.Phase))
    }
    if r.Phase=="home" || r.Phase=="end" || r.Phase=="lift-gps" {
        if r.Phase=="home" && (flags!=0 || b.isMovementBlocked()) {return nil,bad}
        if r.Phase=="home" {if err:=send(ctx,0x13d,binary.LittleEndian.AppendUint64(nil,0));err!=nil{return nil,err}}
        if r.Phase!="lift-gps" {probePhase=r.Phase}
        return &api.StepResponse{},send(ctx,0x95,probePayload(r.Phase))
    }
    allowed:=shipNear(p,[4]float32{-9083.849609,-182.028,74.340909,0},.005) ||
        shipNear(p,[4]float32{-9076.3855,-184.028,74.732,2.618},.005) ||
        shipNear(p,[4]float32{-9079.8496,-186.028,74.272,1.571},.005) ||
        shipNear(p,[4]float32{-9079.8496,-178.028,74.526,4.712},.005)
    if flags!=0 || b.isMovementBlocked() || !allowed {return nil,bad}
    if r.Phase=="knock-select" && (probePhase=="knock-stage" || probePhase=="knock-stage-se" || probePhase=="knock-stage-s" || probePhase=="knock-stage-n") && r.LiftGuid!=0 {
        probePhase="knock-selected"
        return &api.StepResponse{},send(ctx,0x13d,binary.LittleEndian.AppendUint64(nil,r.LiftGuid))
    }
    vertical:=r.Phase=="knock-up"
    general:=r.Phase=="knock-push-gen"
    if probePhase!="knock-selected" || (!vertical && !general && r.Phase!="knock-push") || len(r.Heights)!=282 ||
        math.Abs(float64(r.Heights[0]-p[2]))>.005 {return nil,bad}
    for i,h:=range r.Heights {if !(h>68 && h<82) || (i>0 && math.Abs(float64(h-r.Heights[i-1]))>.09) {return nil,bad}}
    probePhase="knock-done"
    defer func(){
        cleanup,cancel:=context.WithTimeout(context.Background(),4*time.Second);defer cancel()
        _=send(cleanup,0x95,probePayload("knock-on"));time.Sleep(200*time.Millisecond)
        _=send(cleanup,0x95,probePayload("knock-hide"));time.Sleep(200*time.Millisecond)
        _=send(cleanup,0x13d,binary.LittleEndian.AppendUint64(nil,0))
    }()
    for _,phase:=range []string{"knock-show","knock-off"} {
        if err:=send(ctx,0x95,probePayload(phase));err!=nil{return nil,err}
        time.Sleep(400*time.Millisecond)
    }
    b.mu.Lock();seq:=b.sequence;valid:=b.position==p && b.motionEpoch==epoch && b.moveFlags==0;b.mu.Unlock()
    if !valid || b.isMovementBlocked(){return nil,bad}
    sendCmd:=r.Phase;if general {sendCmd="knock-push"}
    if err:=send(ctx,0x95,probePayload(sendCmd));err!=nil{return nil,err}
    wait,cancel:=context.WithTimeout(ctx,5*time.Second);defer cancel()
    var request []byte
    for request==nil {
        b.mu.Lock()
        for _,pkt:=range b.packets {if pkt.Sequence>seq && pkt.Opcode==0xef {request=pkt.Payload;break}}
        b.mu.Unlock()
        if request==nil {select{case <-wait.Done():return nil,status.Error(codes.Aborted,"no knockback order");case <-time.After(4*time.Millisecond):}}
    }
    var v impulse;var ok bool
    if general {v,ok=readGeneralImpulse(request,false)} else {v,ok=readImpulse(request,vertical)}
    if !ok{return nil,bad}
    seconds,landing,ok:=v.contact(p,r.Heights);if !ok || seconds>1.45{return nil,bad}
    deadline:=uint32(math.Ceil(1000*seconds))
    origin:=p
    var start uint32
    initial:=true
    next:=uint32(500)
    for {
        clock,err:=b.session.GetClock(wait,&emptypb.Empty{});if err!=nil{return nil,err}
        if initial {start=clock.ClientTimeMs}
        dt:=clock.ClientTimeMs-start
        if dt>deadline+100{return nil,bad}
        b.mu.Lock()
        if b.motionEpoch!=epoch || b.position!=p || !b.positioned || b.rooted || b.moveFlags!=flags || b.transferPending || b.clientControlDisabled {b.mu.Unlock();return nil,bad}
        landed:=dt>=deadline
        if landed {p=landing;flags=0;b.ackFall=fallSnapshot{ms:dt}} else {
            p,_=v.arc(origin,float64(dt)/1000,r.Heights);flags=knockFlags
            b.ackFall=fallSnapshot{dt,v.wireZ,v.x,v.y,v.xy,true}
        }
        b.position,b.moveFlags=p,flags;b.mu.Unlock()
        switch {
        case landed:
            err=send(wait,0xc9,movementPayloadWithFall(10,flags,clock.ClientTimeMs,p,dt,0,0,0,0))
            return &api.StepResponse{SubmittedPosition:p[:],ElapsedMs:dt},err
        case initial:
            initial=false
            err=send(wait,0xf0,insertMovementCounter(10,v.counter,v.body(start,0,p)))
        case dt>=next:
            err=send(wait,0xee,v.body(clock.ClientTimeMs,dt,p));next+=500
        }
        if err!=nil{return nil,err}
        delay:=deadline-dt;if next-dt<delay {delay=next-dt};if delay>20 {delay=20}
        select{case <-wait.Done():return nil,wait.Err();case <-time.After(time.Duration(delay)*time.Millisecond):}
    }
}
