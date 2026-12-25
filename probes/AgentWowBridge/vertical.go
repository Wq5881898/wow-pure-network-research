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

const pendingRoot = 0x00100000 // UnitDefines.h:392, Asq combo #321 and #1353

type verticalRelease struct {
    epoch, seq uint64
    done chan struct{}
    xyz [3]float32
    err error
}

// Caller acquired action without blocking OnPacket and holds mu. The goroutine
// owns action until landing; never perform a session RPC under mu.
func (b *bridge) startVerticalRelease(guid uint64,counter uint32,proof *rootContact) {
    v:=&verticalRelease{epoch:b.motionEpoch,seq:b.sequence+1,done:make(chan struct{})}
    b.release=v
    b.rootSupport=nil
    b.verticalOrders=make(chan rootOrder,2)
    previous:=b.ackTail
    go func(){
        defer b.action.Unlock()
        ctx,cancel:=context.WithTimeout(context.Background(),2*time.Second)
        defer cancel()
        var err error
        defer func(){
            b.finishVerticalOrders(guid,v.epoch)
            b.mu.Lock()
            defer b.mu.Unlock()
            v.err=err
            if err==nil {copy(v.xyz[:],b.position[:3])}
            close(v.done)
            v.done=nil
        }()
        if previous!=nil {select {case <-previous: case <-ctx.Done():err=ctx.Err();return}}
        clock,e:=b.session.GetClock(ctx,&emptypb.Empty{})
        if e!=nil {err=e;return}
        b.mu.Lock()
        if !b.validContact(proof) || !b.rootEligible() {
            b.mu.Unlock();err=status.Error(codes.Aborted,"stale vertical proof");return
        }
        p:=proof.pos
        b.rooted=false
        b.moveFlags=moveFalling
        b.ackFall=fallSnapshot{x:float32(math.Cos(float64(p[3]))),y:float32(math.Sin(float64(p[3]))),valid:true}
        b.mu.Unlock()
        _,err=b.session.SendPacket(ctx,&mod.SendPacketRequest{Opcode:0xeb,Payload:verticalRootAck(guid,counter,moveFalling,clock.ClientTimeMs,0,p)})
        if err==nil {_,err=b.settleVertical(ctx,guid,p,proof.floor,v.epoch,clock.ClientTimeMs,nil)}
    }()
}

func verticalRootAck(guid uint64, counter, flags, clock, ft uint32, pos [4]float32) []byte {
    move := movementPayloadWithFall(guid, flags, clock, pos, ft, 0,
        float32(math.Cos(float64(pos[3]))), float32(math.Sin(float64(pos[3]))), 0)
    return insertMovementCounter(guid, counter, move)
}

// Caller holds action. Stop diversion before draining: OnPacket holds mu too.
func (b *bridge) finishVerticalOrders(guid uint64, epoch uint64) {
    b.mu.Lock()
    defer b.mu.Unlock()
    orders := b.verticalOrders
    b.verticalOrders = nil
    if epoch != b.motionEpoch || !b.positioned || b.moveFlags&moveFalling != 0 { return }
    for len(orders)>0 { b.applyRootOrder(guid, <-orders) }
}

// Only a stationary release from rest, over an independently verified dry
// column. No ability to originate a fall or choose a destination from here.
// A test-only callback may request a control effect, never an ACK or position.
func (b *bridge) settleVertical(ctx context.Context, guid uint64, pos [4]float32, floor float32,
    epoch uint64, start uint32, trigger func() error) (*api.StepResponse,error) {
    height := float64(pos[2]-floor)
    if guid==0 || !(height>0 && height<3.5) {return nil,status.Error(codes.InvalidArgument,"unsupported vertical arc")}
    contactMS := uint32(math.Ceil(1000*math.Sqrt(2*height/wowGravity)))
    b.mu.Lock()
    orders := b.verticalOrders
    b.mu.Unlock()
    fallingFlags := uint32(moveFalling)
    var order *rootOrder
    for {
        clock,err:=b.session.GetClock(ctx,&emptypb.Empty{});if err!=nil{return nil,err}
        dt:=clock.ClientTimeMs-start
        if dt>2000 {return nil,status.Error(codes.Aborted,"invalid fall clock")}
        b.mu.Lock()
        if b.motionEpoch!=epoch || b.moveFlags!=fallingFlags || b.rooted || b.transferPending || b.clientControlDisabled || b.position!=pos || !b.positioned {
            b.mu.Unlock();return nil,status.Error(codes.Aborted,"fall interrupted")
        }
        t:=float64(dt)/1000
        pos[2]=floor+float32(math.Max(0,height-.5*wowGravity*t*t))
        b.position=pos;b.ackFall.ms=dt
        if order!=nil && dt<contactMS {
            if !order.apply || fallingFlags!=moveFalling {b.mu.Unlock();return nil,status.Error(codes.Aborted,"unexpected vertical control sequence")}
            fallingFlags|=pendingRoot
            b.moveFlags=fallingFlags
        }
        landedFlags:=fallingFlags &^ (pendingRoot|moveFalling)
        if fallingFlags&pendingRoot!=0 {landedFlags|=moveRoot}
        b.mu.Unlock()
        if dt>=contactMS && pos[2]==floor {
            raw:=movementPayloadWithFall(guid,landedFlags,clock.ClientTimeMs,pos,dt,0,0,0,0)
            if _,err=b.session.SendPacket(ctx,&mod.SendPacketRequest{Opcode:0xc9,Payload:raw});err!=nil{return nil,err}
            b.mu.Lock();defer b.mu.Unlock()
            if b.motionEpoch!=epoch || b.position!=pos || b.moveFlags!=fallingFlags {return nil,status.Error(codes.Aborted,"landing superseded")}
            b.rooted=landedFlags&moveRoot!=0
            b.moveFlags=landedFlags;b.ackFall=fallSnapshot{ms:dt}
            if order!=nil { b.applyRootOrder(guid,*order) }
            return &api.StepResponse{SubmittedPosition:pos[:],ElapsedMs:dt},nil
        }
        if order!=nil {
            if _,err=b.session.SendPacket(ctx,&mod.SendPacketRequest{Opcode:0xe9,Payload:verticalRootAck(guid,order.counter,fallingFlags,clock.ClientTimeMs,dt,pos)});err!=nil{return nil,err}
            order=nil
        }
        if trigger!=nil && dt>=150 {
            if err:=trigger();err!=nil{return nil,err}
            trigger=nil
        }
        delay:=contactMS-dt
        if delay>25 {delay=25}
        select{case <-ctx.Done():return nil,ctx.Err();case control:=<-orders:order=&control;case <-time.After(time.Duration(delay)*time.Millisecond):}
    }
}
