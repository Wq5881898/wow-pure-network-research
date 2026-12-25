package main

import (
 "context"
 "encoding/binary"
 "encoding/json"
 "fmt"
 "math"
 "strconv"
 "time"
 api "wow-research/bridge/api"
 mod "github.com/agent-wow/agent-wow/pkg/modules/v1"
 "google.golang.org/grpc/codes"
 "google.golang.org/grpc/status"
 "google.golang.org/protobuf/types/known/emptypb"
)

const (
	wowGravity     = 19.29110527038574
	wowTerminalVel = 60.148003
)

var (
	fallContinueTimeout  = 2 * time.Second
	fallHeartbeatCadence = 50 * time.Millisecond
)

func (b *bridge) resetFallState() {
	b.pathFalling = false
	b.pathKnock = false
	b.knockFlags = 0
	b.fallClientStart = 0
	b.fallClientElapsed = 0
	b.fallStart = time.Time{}
	b.fallLastStep = time.Time{}
	b.fallDeadline = time.Time{}
	b.fallNextSend = time.Time{}
	b.fallLastSend = time.Time{}
	b.fallLastSeq = 0
	b.fallEpoch = 0
	b.fallStepCount = 0
	b.fallZSpeed0 = 0
	b.fallZSpeed = 0
	b.fallSin = 0
	b.fallCos = 0
	b.fallXY = 0
}

func (b *bridge) updateFallZSpeed(ft uint32, stepStartZ, stepTargetZ float32, stepMs uint32) {
	tSec := float64(ft) / 1000.0
	curZSpeed := float64(b.fallZSpeed0) + wowGravity*tSec
	if curZSpeed > wowTerminalVel {
		curZSpeed = wowTerminalVel
	}
	dtSec := float64(stepMs) / 1000.0
	if dtSec < 0.01 {
		dtSec = 0.05
	}
	// Clamp for steep-slope SLIDING where actual downward rate is slower than free-fall.
	if curZSpeed > 0 {
		actualVzDown := float64(stepStartZ-stepTargetZ) / dtSec
		if actualVzDown < curZSpeed-2.0 {
			if actualVzDown < 0 {
				actualVzDown = 0
			}
			curZSpeed = actualVzDown
		}
	}
	b.fallZSpeed = float32(curZSpeed)
}

func validatePathWithVertical(start [4]float32, points []*api.Waypoint, allowVertical bool) (float64, error) {
	maxPoints := 128
	maxTotal2D := 50.0
	maxTotal3D := 60.0
	if allowVertical {
		maxPoints = 256
		maxTotal2D = 80.0
		maxTotal3D = 200.0
	}
	if len(points) == 0 || len(points) > maxPoints {
		return 0, fmt.Errorf("path requires 1..%d points", maxPoints)
	}
	total := 0.
	total3D := 0.
	prev := start
	for _, p := range points {
		if p == nil {
			return 0, fmt.Errorf("nil waypoint")
		}
		for _, v := range []float32{p.X, p.Y, p.Z} {
			if math.IsNaN(float64(v)) || math.IsInf(float64(v), 0) {
				return 0, fmt.Errorf("nonfinite waypoint")
			}
		}
		dx, dy, dz := float64(p.X-prev[0]), float64(p.Y-prev[1]), float64(p.Z-prev[2])
		d := math.Hypot(dx, dy)
		if d > 15 || math.Abs(dz) > 3 {
			return 0, fmt.Errorf("segment exceeds 15 yards or 3-yard height change")
		}
		total += d
		total3D += math.Sqrt(dx*dx + dy*dy + dz*dz)
		prev = [4]float32{p.X, p.Y, p.Z, 0}
	}
	check := total
	if allowVertical {
		check = total3D
	}
	if check < .05 || total > maxTotal2D || total3D > maxTotal3D {
		return 0, fmt.Errorf("path length must be .05..%.0f yards", maxTotal2D)
	}
	return total, nil
}

func validatePath(start [4]float32,points []*api.Waypoint)(float64,error){
 return validatePathWithVertical(start,points,false)
}

// Local evidence only. Successful session submission is not server confirmation.
type motionCapture struct {
 started time.Time
 mapID uint32
 samples []map[string]any
}

func (m *motionCapture) record(op, flags uint32, p [4]float32, zspeed, xySpeed float32) {
 sample := map[string]any{"t":time.Since(m.started).Milliseconds(), "map_id":m.mapID,
  "xyz":p[:3], "o":p[3], "origin":"bridge_sent", "state":"unknown"}
 switch {
 case flags&0x00001000 != 0:
  sample["state"]="falling"
  if op==0xbb || zspeed<0 {sample["state"]="jump"}
  sample["vxy"],sample["vz"]=xySpeed,-zspeed
 case flags&0x00200000 != 0:
  sample["state"]="swim"
 case op==0xc9:
  sample["state"]="ground"
 }
 m.samples=append(m.samples,sample)
}

const swimVerticalEpsilon = 0.001

// swimSegmentMotion computes WoW 3.3.5a MovementFlags and pitch (radians) for a
// swimming segment matching verified client captures (water_ref01 / Asq P2 and
// asq_20261226_swim_pitch_ref01.pkt):
//   - Surface horizontal (|dz| <= 0.001): flags=0x00200001, pitch=+0.0.
//   - Angled dive/ascend (dxy > 0.001 && |dz| > 0.001): flags=0x00200001
//     (SWIMMING|FORWARD, no ASCENDING/DESCENDING; #433..#549),
//     pitch=clamp(atan2(dz, dxy), [-1.553343, +1.553343]).
//   - Pure vertical swim (dxy <= 0.001 && |dz| > 0.001): flags=0x00600000
//     (ASCENDING) or 0x00A00000 (DESCENDING), pitch=+0.0 (#597..#674).
func swimSegmentMotion(dxy, dz float64) (uint32, float32) {
 if math.Abs(dz) <= swimVerticalEpsilon {
  return moveSwimming | moveForward, 0
 }
 if dxy > swimVerticalEpsilon {
  return moveSwimming | moveForward, clampSwimPitch(float32(math.Atan2(dz, dxy)))
 }
 if dz > 0 {
  return moveSwimming | moveAscending, 0
 }
 return moveSwimming | moveDescending, 0
}

func(b *bridge) movePacketWithFallPitch(ctx context.Context,op,flags uint32,p [4]float32,pitch float32,fallTimeMs uint32,zspeed,dirX,dirY,xySpeed float32)error{
 guid,err:=strconv.ParseUint(b.guid,10,64);if err!=nil{return err}
 clock,err:=b.session.GetClock(ctx,&emptypb.Empty{});if err!=nil{return err}
 // Asq P2 #4102-4139 and #4468-4496: the fall clock freezes at water
 // contact, including subsequent swim starts and heartbeats. Never use a
 // previous land contact or a wall-clock duration as this client timestamp.
 if b.pathFalling && (flags&moveFalling!=0 || op==0xca || (b.pathKnock && op==0xc9)) {
  if b.fallStepCount==0 {b.fallClientStart=clock.ClientTimeMs}
  elapsed:=clock.ClientTimeMs-b.fallClientStart
  if elapsed<b.fallClientElapsed || elapsed>math.MaxInt32 {
   return status.Error(codes.Aborted,"fall clock regressed")
  }
  b.fallClientElapsed=elapsed
  if b.pathKnock {
   fallTimeMs=elapsed
  }
 }
 if flags&moveSwimming!=0 {
  b.mu.Lock()
  if op==0xca && b.pathFalling {
   fallTimeMs=b.fallClientElapsed
  }else if b.moveFlags&moveSwimming!=0 {fallTimeMs=b.ackFall.ms}
  b.mu.Unlock()
 }
 pitch=clampSwimPitch(pitch)
 var payload []byte
 if op==0xca && flags==moveSwimming && pitch==0 {
  payload=swimStartPayload(guid,clock.ClientTimeMs,fallTimeMs,p)
 }else{
  payload=movementPayloadWithPitch(guid,flags,clock.ClientTimeMs,p,pitch,fallTimeMs,zspeed,dirX,dirY,xySpeed)
 }
 _,err=b.session.SendPacket(ctx,&mod.SendPacketRequest{Opcode:op,Payload:payload})
 if err==nil && op==0xca {
  b.mu.Lock()
  if !b.transferPending && (!b.serverPositionValid || b.serverPositionSeq<=b.startSeq) && !b.rooted && !b.clientControlDisabled {
   b.position=p;b.moveFlags=flags;b.movePitch=pitch;b.ackFall=fallSnapshot{ms:fallTimeMs}
   if flags&moveRoot!=0 {
    b.rooted=true
    b.movePitch=0
    if b.rootSeq==0 {b.rootSeq=b.sequence}
    b.rootSupport=nil
   }
  }
  b.mu.Unlock()
 }
 if err==nil && b.motion!=nil {b.motion.record(op,flags,p,zspeed,xySpeed)}
 return err
}

func(b *bridge) movePacketWithFall(ctx context.Context,op,flags uint32,p [4]float32,fallTimeMs uint32,zspeed,dirX,dirY,xySpeed float32)error{
 return b.movePacketWithFallPitch(ctx,op,flags,p,0,fallTimeMs,zspeed,dirX,dirY,xySpeed)
}

func(b *bridge) movePacketWithPitch(ctx context.Context,op,flags uint32,p [4]float32,pitch float32)error{
 return b.movePacketWithFallPitch(ctx,op,flags,p,pitch,0,0,0,0,0)
}

// swimStartPayload builds the canonical MSG_MOVE_START_SWIM (0x0CA) payload
// (36 bytes for a 1-byte packed GUID) matching WoW 3.3.5a client captures
// (Asq P2 #4104/#4477 and Crystal Lake knock-water #834):
// flags=0x00200000 (MOVEMENTFLAG_SWIMMING only), pitch=0.0, fallTime preserved.
func swimStartPayload(guid uint64, clock, fallMs uint32, p [4]float32) []byte {
 return movementPayloadWithFall(guid,0x00200000,clock,p,fallMs,0,0,0,0)
}

func(b *bridge) movePacket(ctx context.Context,op,flags uint32,p [4]float32)error{
 return b.movePacketWithFall(ctx,op,flags,p,0,0,0,0,0)
}

// Asq P2 #4139/4140 and #4496/4497: continuous forward motion through
// verified shallow contact. Both frames have the same client time and XYZO.
func (b *bridge) leaveWaterOnFoot(ctx context.Context,p [4]float32,flags uint32,seq uint64) error {
 guid,err:=strconv.ParseUint(b.guid,10,64);if err!=nil{return err}
 clock,err:=b.session.GetClock(ctx,&emptypb.Empty{});if err!=nil{return err}
 speed:=float32(b.currentMoveSpeed(true,true))
 for _,op:=range []uint32{0xcb,0xc9} {
  b.mu.Lock()
  valid:=b.position==p && b.moveFlags==0x00200001 && !b.rooted && !b.transferPending && !b.clientControlDisabled && (!b.serverPositionValid || b.serverPositionSeq<=seq)
  b.mu.Unlock()
  if !valid || b.isCharging(){return status.Error(codes.Aborted,"shore support superseded")}
  f:=flags;if op==0xcb{f|=moveFalling}
  payload:=movementPayloadWithFall(guid,f,clock.ClientTimeMs,p,0,0,float32(math.Cos(float64(p[3]))),float32(math.Sin(float64(p[3]))),speed)
  if _,err=b.session.SendPacket(ctx,&mod.SendPacketRequest{Opcode:op,Payload:payload});err!=nil{return err}
  if b.motion!=nil {b.motion.record(op,f,p,0,speed)}
 }
 return nil
}

func(b *bridge) FollowPath(ctx context.Context,r *api.PathRequest)(response *api.StepResponse,err error){
 b.action.Lock();defer b.action.Unlock()
 if r==nil{return nil,status.Error(codes.InvalidArgument,"path required")}
 if len(r.SwimSegments)!=0 && (r.Swim || len(r.SwimSegments)!=len(r.Points)){
  return nil,status.Error(codes.InvalidArgument,"swim_segments requires one mode per waypoint and no global swim flag")
 }
 if len(r.FallSegments)!=0 && len(r.FallSegments)!=len(r.Points){
  return nil,status.Error(codes.InvalidArgument,"fall_segments requires one flag per waypoint")
 }
 if len(r.FallZspeeds)!=0 && len(r.FallZspeeds)!=len(r.Points){
  return nil,status.Error(codes.InvalidArgument,"fall_zspeeds requires one value per waypoint")
 }
 if len(r.FallStepMs)!=0 && len(r.FallStepMs)!=len(r.Points){
  return nil,status.Error(codes.InvalidArgument,"fall_step_ms requires one value per waypoint")
 }
 if err=b.adoptFlightRevokeFall(ctx);err!=nil{return nil,err}
 if err=b.adoptKnockFall(ctx);err!=nil{return nil,err}
 b.mu.Lock();p:=b.position;ready:=b.positioned;startSeq:=b.sequence;startEpoch:=b.motionEpoch;b.mu.Unlock()
 if !ready{return nil,status.Error(codes.FailedPrecondition,"fresh login position required")}
 landFlags:=uint32(0x101);landStop:=uint32(0x100)
 if r.Run{landFlags=1;landStop=0}
 // Only a solved fall -> support transition may report landing. A deadline,
 // control handoff or server relocation supplies no evidence of contact.
 if b.pathFalling{
  _,tpBetween:=b.teleportedSince(b.fallLastSeq)
  epochBetween:=b.fallEpoch!=0 && startEpoch!=b.fallEpoch
  timedOut:=!b.fallLastStep.IsZero() && time.Since(b.fallLastStep)>fallContinueTimeout
  if b.isMovementBlocked() || tpBetween || epochBetween{
   b.resetFallState()
   return nil,status.Error(codes.Aborted,"airborne path superseded; recheck live position")
  }
  if timedOut && len(r.FallSegments)>0 && r.FallSegments[0] && !r.JumpStart{
   // Restart pacing only for an explicit airborne continuation. Never replay
   // a backlog of overdue steps or use elapsed wall time as landing proof.
   b.fallDeadline=time.Now()
   b.fallNextSend=b.fallDeadline.Add(fallHeartbeatCadence)
  }else if timedOut || len(r.FallSegments)==0 || r.JumpStart{
   return nil,status.Error(codes.FailedPrecondition,"airborne continuation requires fresh gravity solution")
  }
 }
 if b.isMovementBlocked(){
  return &api.StepResponse{SubmittedPosition:p[:],ElapsedMs:0},nil
 }
 hasSwim:=r.Swim
 if !hasSwim{
  for _,sw:=range r.SwimSegments{
   if sw{hasSwim=true;break}
  }
 }
 allowVertical:=r.JumpStart || len(r.FallSegments)!=0 || b.pathFalling || hasSwim
 if _,e:=validatePathWithVertical(p,r.Points,allowVertical);e!=nil{return nil,status.Error(codes.InvalidArgument,e.Error())}
 b.mu.Lock()
 if b.serverPositionValid && b.serverPositionSeq>startSeq{
  b.mu.Unlock()
  return nil,status.Error(codes.Aborted,"server relocated before dispatch")
 }
 b.positioned=false;b.pathActive=true;b.startSeq=startSeq;mapID:=b.currentMapID;b.mu.Unlock()
 defer func(){b.mu.Lock();b.pathActive=false;b.mu.Unlock()}()
 begun:=time.Now()
 if r.RecordMotion {
  b.motion=&motionCapture{started:b.started,mapID:mapID}
  if b.started.IsZero(){b.motion.started=begun}
  // Registered before stop handling, so the final accepted stop is included.
  defer func(){
   capture:=b.motion
   b.motion=nil
   if response!=nil && err==nil && len(capture.samples)>0 {
    if data,e:=json.Marshal(capture.samples); e==nil {response.MotionJson=string(data)}
   }
  }()
 }
 interrupted:=false
 moving:=b.pathFalling
 lastMoveFlags:=uint32(0)
 lastVertFlags:=uint32(0)
 // Persist airborne state across bounded RPC chunks on clean mid-air completion.
 // Never synthesize a ground stop over a forced position or failed send.
 defer func(){
  b.mu.Lock()
  epochChanged:=b.motionEpoch!=startEpoch
  b.mu.Unlock()
  if _,moved:=b.teleportedSince(startSeq); moved || epochChanged || b.isTransferPending() || b.isClientControlDisabled() || b.isCharging() || b.hasPendingKnock(){
   b.resetFallState()
   return
  }
  if err!=nil && b.pathFalling{return}
  if b.pathFalling{
   if interrupted || b.isRooted(){
    b.resetFallState()
    return
   }
   b.fallLastStep=time.Now()
   b.fallLastSeq=startSeq
   return
  }
  if !moving{return}
  stop,cancel:=context.WithTimeout(context.Background(),3*time.Second);defer cancel()
  rootedNow:=b.isRooted()
  f:=landStop;if b.pathSwimming{f=moveSwimming}
  if rootedNow{f|=moveRoot}
  b.mu.Lock();b.moveFlags=f;b.movePitch=0;b.mu.Unlock()
  stopOp:=uint32(0xb7)
  if b.pathSwimming && lastVertFlags!=0 && lastMoveFlags&moveForward==0{stopOp=0x35a}
  e:=b.movePacket(stop,stopOp,f,p);if err==nil&&e!=nil{err=e}
 }()
 prevYaw:=p[3]
 prevPitch:=float32(0)
 prevVertFlags:=uint32(0)
 lastMoveSend:=time.Time{}
 const groundHeartbeatInterval=250*time.Millisecond
 for i,target:=range r.Points{
  if b.isMovementBlocked() || b.hasPendingKnock(){interrupted=true;break}
  if tpPos,teleported:=b.teleportedSince(startSeq); teleported{
   p=tpPos
   interrupted=true
   break
  }
  start:=p
  dx,dy:=float64(target.X-p[0]),float64(target.Y-p[1])
  dz:=float64(target.Z-p[2])
  distance:=math.Hypot(dx,dy)
  swim:=r.Swim
  if len(r.SwimSegments)!=0{swim=r.SwimSegments[i]}
  fall:=false
  if len(r.FallSegments)!=0{fall=r.FallSegments[i]}
  if distance<.001 && math.Abs(dz)<.001 && swim==b.pathSwimming && !(b.pathFalling && !fall){continue}
  if distance>=.001 && !b.pathKnock{p[3]=float32(math.Atan2(dy,dx));if p[3]<0{p[3]+=2*math.Pi}}
  yawDelta:=math.Abs(float64(p[3]-prevYaw))
  if yawDelta>math.Pi{yawDelta=2*math.Pi-yawDelta}
  flags:=landFlags
  pitch:=float32(0)
  if swim{flags,pitch=swimSegmentMotion(distance,dz)}
  segSpeed:=b.currentMoveSpeed(r.Run,swim)
   stepMs:=uint32(50)
   if len(r.FallStepMs)!=0 && r.FallStepMs[i]>0{stepMs=r.FallStepMs[i]}
   if swim!=b.pathSwimming{
   if swim && b.pathFalling{
    // Direct airborne -> deep water entry: advance to water entry point first, then emit 0x0CA.
    b.fallStepCount++
    if b.fallDeadline.IsZero(){b.fallDeadline=b.fallStart}
    b.fallDeadline=b.fallDeadline.Add(time.Duration(stepMs)*time.Millisecond)
    if wait:=time.Until(b.fallDeadline); wait>0{
     timer:=time.NewTimer(wait)
     select{case<-ctx.Done():timer.Stop();return nil,ctx.Err();case<-timer.C:}
    }
    if b.isMovementBlocked() || b.hasPendingKnock(){interrupted=true;break}
    if tpPos,teleported:=b.teleportedSince(startSeq); teleported{
     p=tpPos
     interrupted=true
     break
    }
    p[0],p[1],p[2]=target.X,target.Y,target.Z
    // Airborne/falling/knockback -> deep water entry (Asq P2 #4104/#4477, Crystal Lake #834):
    // clear FORWARD | FALLING | PENDING_STOP | PENDING_ROOT | ASCENDING | DESCENDING so 0x0CA emits
    // canonical 36B flags=0x00200000 via swimStartPayload with preserved fallTime (or 0x00200800 if
    // PENDING_ROOT was active), and never emits 0x0C9.
    b.mu.Lock();pendingSwimRoot:=b.moveFlags&pendingRoot!=0;b.mu.Unlock()
    flags &^= moveForward | moveFalling | movePendingStop | pendingRoot | moveAscending | moveDescending
    if pendingSwimRoot {flags |= moveRoot}
    moving=false
    if err=b.movePacket(ctx,0xca,flags,p);err!=nil{return nil,err}
    b.resetFallState()
    b.pathSwimming=true
    prevYaw=p[3]
    prevPitch=0
    prevVertFlags=0
    lastMoveFlags=flags
    lastVertFlags=0
    lastMoveSend=time.Now()
    continue
   }
   if !swim && b.shoreContact!=nil {
    proof:=*b.shoreContact;b.shoreContact=nil
    if !moving || !r.Run || fall || yawDelta>.001 || proof!=([3]float32{p[0],p[1],p[2]}) {
     return nil,status.Error(codes.Aborted,"shore contact mismatch")
    }
    if err=b.leaveWaterOnFoot(ctx,p,flags,startSeq);err!=nil{return nil,err}
   }else{
    op:=uint32(0xcb);if swim{op=0xca}
    if err=b.movePacketWithPitch(ctx,op,flags,p,pitch);err!=nil{return nil,err}
   }
   if !swim {b.mu.Lock();if !b.serverPositionValid || b.serverPositionSeq<=startSeq{b.ackFall=fallSnapshot{};b.movePitch=0};b.mu.Unlock()}
   b.pathSwimming=swim
  }
  if fall && !b.pathFalling && !swim{
   b.pathFalling=true;b.fallEpoch=startEpoch;b.fallStart=time.Now();b.fallLastStep=b.fallStart;b.fallDeadline=b.fallStart;b.fallStepCount=0
   b.fallNextSend=b.fallStart.Add(fallHeartbeatCadence)
   b.fallZSpeed0=0;b.fallZSpeed=0
   b.fallSin=float32(math.Sin(float64(p[3])));b.fallCos=float32(math.Cos(float64(p[3])));b.fallXY=float32(segSpeed)
   if distance<.001{b.fallXY=0}
   if r.JumpStart && i==0{
    b.fallZSpeed0=-7.955547 // WoW 3.3.5a upward jump velocity (downward-positive wire sign)
    b.fallZSpeed=b.fallZSpeed0
    jFlags:=flags|0x00001000
    if b.fallXY==0{jFlags=landStop|0x00001000}
    var ok bool
    if jFlags,ok=b.publishAirborneFlags(p,jFlags,0,startSeq);!ok{interrupted=true;break}
    if err=b.movePacketWithFall(ctx,0xbb,jFlags,p,0,b.fallZSpeed,b.fallCos,b.fallSin,b.fallXY);err!=nil{return nil,err}
    b.fallLastSend=b.fallStart
    moving=true
   }else{
    // Ledge run-off t=0 sync packet so observer client immediately enters falling extrapolation.
    fFlags:=flags|0x00001000
    if b.fallXY==0{fFlags=landStop|0x00001000}
    var ok bool
    if fFlags,ok=b.publishAirborneFlags(p,fFlags,0,startSeq);!ok{interrupted=true;break}
    if err=b.movePacketWithFall(ctx,0xee,fFlags,p,0,b.fallZSpeed,b.fallCos,b.fallSin,b.fallXY);err!=nil{return nil,err}
    b.fallLastSend=b.fallStart
    moving=true
   }
  }
  if !fall && b.pathFalling && !swim{
   b.fallStepCount++
   if b.fallDeadline.IsZero(){b.fallDeadline=b.fallStart}
   b.fallDeadline=b.fallDeadline.Add(time.Duration(stepMs)*time.Millisecond)
   if wait:=time.Until(b.fallDeadline); wait>0{
    timer:=time.NewTimer(wait)
    select{case<-ctx.Done():timer.Stop();return nil,ctx.Err();case<-timer.C:}
   }
   if b.isMovementBlocked() || b.hasPendingKnock(){interrupted=true;break}
   if tpPos,teleported:=b.teleportedSince(startSeq); teleported{
    p=tpPos
    interrupted=true
    break
   }
   ft:=uint32(time.Since(b.fallStart)/time.Millisecond)
   p[0],p[1],p[2]=target.X,target.Y,target.Z
   landOpFlags:=flags
   if b.pathKnock{
    landOpFlags=landStop|(b.knockFlags&flightPermit)
   }
   b.mu.Lock()
   pendingLandRoot:=b.moveFlags&pendingRoot!=0
   b.mu.Unlock()
   if pendingLandRoot{
    landOpFlags=(landOpFlags &^ (maskMoving | movePendingStop | pendingRoot)) | moveRoot
   }
   if err=b.movePacketWithFall(ctx,0xc9,landOpFlags,p,ft,0,0,0,0);err!=nil{return nil,err}
   ackFt:=ft
   if b.pathKnock{
    ackFt=b.fallClientElapsed
    moving=false
   }
   if pendingLandRoot{
    moving=false
   }
   b.mu.Lock()
   if !b.serverPositionValid || b.serverPositionSeq<=startSeq{
    b.position=p
    stillPending:=b.moveFlags&pendingRoot!=0
    if stillPending{
     landOpFlags=(landOpFlags &^ (maskMoving | movePendingStop | pendingRoot)) | moveRoot
     b.rooted=true
     if b.rootSeq==0{b.rootSeq=b.sequence}
     b.rootSupport=nil
    }else if pendingLandRoot{
     landOpFlags &^= moveRoot
    }
    b.moveFlags=landOpFlags
    b.ackFall=fallSnapshot{ms:ackFt}
    b.ackFallHasStartClock=false
   }
   b.mu.Unlock()
   b.resetFallState()
   prevYaw=p[3]
   lastMoveSend=time.Now()
   continue
  }
  if b.pathFalling{
   prevFallXY:=b.fallXY
   if b.pathKnock{
    flags=b.knockFlags
   }else{
    liveFallSpeed:=b.currentMoveSpeed(r.Run,swim)
    if distance<.001{
     b.fallXY=0
    }else{
     b.fallSin=float32(math.Sin(float64(p[3])))
     b.fallCos=float32(math.Cos(float64(p[3])))
     b.fallXY=float32(liveFallSpeed)
    }
    flags|=0x00001000
    if b.fallXY==0{flags=landStop|0x00001000}
   }
   if !moving{
    var ok bool
    if flags,ok=b.publishAirborneFlags(p,flags,0,startSeq);!ok{interrupted=true;break}
    if err=b.movePacketWithFall(ctx,0xb5,flags,p,0,b.fallZSpeed,b.fallCos,b.fallSin,b.fallXY);err!=nil{return nil,err}
    b.fallLastSend=time.Now()
    moving=true
   }
   // Absolute deadline pacing using exact per-step dt (e.g. <50ms near terminal velocity).
   b.fallStepCount++
   if b.fallDeadline.IsZero(){b.fallDeadline=b.fallStart}
   b.fallDeadline=b.fallDeadline.Add(time.Duration(stepMs)*time.Millisecond)
   wait:=time.Until(b.fallDeadline)
   catchup:=wait<=0
   if wait>0{
    timer:=time.NewTimer(wait)
    select{case<-ctx.Done():timer.Stop();return nil,ctx.Err();case<-timer.C:}
   }
   if b.isMovementBlocked() || b.hasPendingKnock(){interrupted=true;break}
   if tpPos,teleported:=b.teleportedSince(startSeq); teleported{
    p=tpPos
    interrupted=true
    break
   }
   if b.pathKnock{
    flags=b.knockFlags
   }else{
    liveFallSpeed:=b.currentMoveSpeed(r.Run,swim)
    if distance<.001{
     b.fallXY=0
     flags=landStop|0x00001000
    }else{
     stepXYSpeed:=distance/(float64(stepMs)/1000.0)
     if stepXYSpeed>liveFallSpeed+0.5 && stepXYSpeed<=30.0{
      liveFallSpeed=stepXYSpeed
     }
     b.fallXY=float32(liveFallSpeed)
    }
   }
   p[0],p[1],p[2]=target.X,target.Y,target.Z
   b.fallLastStep=time.Now()
   ft:=uint32(time.Since(b.fallStart)/time.Millisecond)
   if b.pathKnock{
    b.fallZSpeed=b.fallZSpeed0
   }else if len(r.FallZspeeds)!=0{
    b.fallZSpeed=r.FallZspeeds[i]
   }else{
    b.updateFallZSpeed(ft,start[2],target.Z,stepMs)
   }
   var ok bool
   if flags,ok=b.publishAirborneFlags(p,flags,ft,startSeq);!ok{interrupted=true;break}
   isLastStep:=i==len(r.Points)-1
   if b.fallNextSend.IsZero(){b.fallNextSend=b.fallStart.Add(fallHeartbeatCadence)}
   cadenceDue:=fallHeartbeatCadence<=0 || !b.fallDeadline.Before(b.fallNextSend)
   speedOrYawChanged:=yawDelta>0.05 || math.Abs(float64(b.fallXY-prevFallXY))>0.25
   if (!catchup && (cadenceDue || speedOrYawChanged)) || isLastStep{
    if err=b.movePacketWithFall(ctx,0xee,flags,p,ft,b.fallZSpeed,b.fallCos,b.fallSin,b.fallXY);err!=nil{return nil,err}
    b.fallLastSend=time.Now()
    for !b.fallNextSend.After(b.fallDeadline) && fallHeartbeatCadence>0{
     b.fallNextSend=b.fallNextSend.Add(fallHeartbeatCadence)
    }
   }
   prevYaw=p[3]
   continue
  }
  if b.isMovementBlocked() || b.hasPendingKnock(){interrupted=true;break}
  if tpPos,teleported:=b.teleportedSince(startSeq); teleported{
   p=tpPos
   interrupted=true
   break
  }
  vertFlags:=flags&(moveAscending|moveDescending)
  b.mu.Lock();if b.knockBack!=nil{b.mu.Unlock();interrupted=true;break};b.moveFlags=flags;b.movePitch=pitch;b.mu.Unlock()
  if !moving{
   startOp:=uint32(0xb5)
   if flags&moveForward==0{
    if vertFlags==moveAscending{startOp=0x359}else if vertFlags==moveDescending{startOp=0x3a7}
   }
   if err=b.movePacketWithFallPitch(ctx,startOp,flags,p,pitch,0,b.fallZSpeed,b.fallCos,b.fallSin,b.fallXY);err!=nil{return nil,err}
   moving=true
   lastMoveSend=time.Now()
  }else if vertFlags!=prevVertFlags{
   // AzerothCore Opcodes.h:887-888,965: MSG_MOVE_START_ASCEND (0x359),
   // MSG_MOVE_START_DESCEND (0x3A7), MSG_MOVE_STOP_ASCEND (0x35A).
   vOp:=uint32(0x35a)
   if vertFlags==moveAscending{vOp=0x359}else if vertFlags==moveDescending{vOp=0x3a7}
   if err=b.movePacketWithPitch(ctx,vOp,flags,p,pitch);err!=nil{return nil,err}
   lastMoveSend=time.Now()
  }else if swim && math.Abs(float64(pitch-prevPitch))>0.05{
   // Notify server & observers of underwater pitch change (MSG_MOVE_SET_PITCH 0x0DB).
   if err=b.movePacketWithPitch(ctx,0x0db,flags,p,pitch);err!=nil{return nil,err}
   lastMoveSend=time.Now()
  }else if yawDelta>0.05{
   // Notify server & observer clients of heading change immediately (MSG_MOVE_SET_FACING)
   // before advancing along the new segment, preventing dead-reckoning overshoot on turns.
   if err=b.movePacketWithPitch(ctx,0xda,flags,p,pitch);err!=nil{return nil,err}
   lastMoveSend=time.Now()
  }
  prevYaw=p[3]
  prevPitch=pitch
  prevVertFlags=vertFlags
  lastMoveFlags=flags
  lastVertFlags=vertFlags
  isLastPoint:=i==len(r.Points)-1
  segDist:=distance
  if swim && math.Abs(dz)>swimVerticalEpsilon{segDist=math.Sqrt(dx*dx+dy*dy+dz*dz)}
  traveled:=0.0
  lastStep:=time.Now()
  aborted:=false
  for traveled<segDist{
   if b.isMovementBlocked() || b.hasPendingKnock(){aborted=true;interrupted=true;break}
   if tpPos,teleported:=b.teleportedSince(startSeq); teleported{
    p=tpPos
    aborted=true
    interrupted=true
    break
   }
   liveSpeed:=b.currentMoveSpeed(r.Run,swim)
   if liveSpeed<0.1{liveSpeed=0.1}
   remDist:=segDist-traveled
   remTime:=time.Duration(remDist/liveSpeed*float64(time.Second))
   delay:=25*time.Millisecond
   if remTime<delay{delay=remTime}
   if delay>0{
    timer:=time.NewTimer(delay)
    select{case<-ctx.Done():timer.Stop();return nil,ctx.Err();case<-timer.C:}
   }
   // Re-check root/charging/teleport right after waking from 25ms tick before advancing p!
   if b.isMovementBlocked() || b.hasPendingKnock(){aborted=true;interrupted=true;break}
   if tpPos,teleported:=b.teleportedSince(startSeq); teleported{
    p=tpPos
    aborted=true
    interrupted=true
    break
   }
   now:=time.Now()
   dt:=now.Sub(lastStep).Seconds()
   lastStep=now
   liveSpeed=b.currentMoveSpeed(r.Run,swim)
   if liveSpeed<0.1{liveSpeed=0.1}
   traveled+=liveSpeed*dt
   if traveled>=segDist{
    p[0],p[1],p[2]=target.X,target.Y,target.Z
    b.mu.Lock();b.position=p;b.mu.Unlock()
    if isLastPoint || time.Since(lastMoveSend)>=groundHeartbeatInterval{
     if err=b.movePacketWithPitch(ctx,0xee,flags,p,pitch);err!=nil{return nil,err}
     lastMoveSend=now
    }
    break
   }
   fraction:=traveled/segDist
   p[0]=start[0]+float32(fraction)*float32(dx);p[1]=start[1]+float32(fraction)*float32(dy);p[2]=start[2]+float32(fraction)*(target.Z-start[2])
   b.mu.Lock();b.position=p;b.mu.Unlock()
   if time.Since(lastMoveSend)>=groundHeartbeatInterval{
    if err=b.movePacketWithPitch(ctx,0xee,flags,p,pitch);err!=nil{return nil,err}
    lastMoveSend=now
   }
  }
  if aborted{break}
 }
 // Where the character ended up is what the SERVER says, not where the path
 // asked it to go: the server's collision can stop the character short (a
 // wall, a building), and taking the path end as the truth forks the
 // position. Every later plan then starts from a place the character is not
 // in, which is how a retreat walks the character into a building and keeps
 // it walking forward (2026-11-01).
  b.mu.Lock()
  if b.transportUnresolved {
   b.mu.Unlock()
   return nil,status.Error(codes.Aborted,"transport world position unresolved")
  }
  confirmed:=b.serverPositionValid && b.serverPositionSeq>b.startSeq
 if confirmed{
  b.position=b.serverPosition
  if b.pathFalling{
   p=b.serverPosition
   interrupted=true
  }
 }else{
  b.position=p
 }
 b.positioned=true
 submitted:=b.position
 b.mu.Unlock()
 return &api.StepResponse{SubmittedPosition:submitted[:],ElapsedMs:uint32(time.Since(begun)/time.Millisecond)},nil
}

func(b *bridge) AttackOnce(ctx context.Context,r *api.AttackRequest)(*emptypb.Empty,error){
 if r.Guid==0{return nil,status.Error(codes.InvalidArgument,"nonzero target required")}
 b.action.Lock();defer b.action.Unlock()
 payload:=binary.LittleEndian.AppendUint64(nil,r.Guid)
 // Discard previously observed outgoing hits; they cannot confirm this action.
 for {select{case <-b.hit:continue;default:goto drained}}
 drained:
 if _,err:=b.session.SendPacket(ctx,&mod.SendPacketRequest{Opcode:0x13d,Payload:payload});err!=nil{return nil,err}
 defer func(){stop,cancel:=context.WithTimeout(context.Background(),3*time.Second);defer cancel();_,_=b.session.SendPacket(stop,&mod.SendPacketRequest{Opcode:0x142})}()
 if _,err:=b.session.SendPacket(ctx,&mod.SendPacketRequest{Opcode:0x141,Payload:payload});err!=nil{return nil,err}
 // Wait for one actual outgoing hit, not a blind duration assumed successful.
 deadline:=time.NewTimer(4*time.Second);defer deadline.Stop()
  for {select{case target:=<-b.hit:if target==r.Guid{return &emptypb.Empty{},nil};case<-ctx.Done():return nil,ctx.Err();case<-deadline.C:return nil,status.Error(codes.DeadlineExceeded,"no matching outgoing attack result observed within 4 seconds")}}
}

// Decode only the GUID prefix; full damage semantics are independently decoded
// from archived payloads. A result may be a miss or zero damage.
func hitGUIDs(data []byte)(uint64,uint64,bool){
 offset:=4
 read:=func()(uint64,bool){
  if offset>=len(data){return 0,false};mask:=data[offset];offset++
  var guid uint64
  for i:=0;i<8;i++{if mask&(1<<i)!=0{if offset>=len(data){return 0,false};guid|=uint64(data[offset])<<(8*i);offset++}}
  return guid,true
 }
 a,ok:=read();if !ok{return 0,0,false};t,ok:=read();return a,t,ok
}

func(b *bridge) StopAttack(ctx context.Context,_ *emptypb.Empty)(*emptypb.Empty,error){
 b.action.Lock();defer b.action.Unlock()
 stop,cancel:=context.WithTimeout(ctx,3*time.Second);defer cancel()
 if _,err:=b.session.SendPacket(stop,&mod.SendPacketRequest{Opcode:0x142});err!=nil{return nil,err}
 return &emptypb.Empty{},nil
}

// Start is submission-only. External controller must observe HP/combat and stop.
func(b *bridge) StartAttack(ctx context.Context,r *api.AttackRequest)(*emptypb.Empty,error){
 if r.Guid==0{return nil,status.Error(codes.InvalidArgument,"nonzero target required")}
 b.action.Lock();defer b.action.Unlock()
 payload:=binary.LittleEndian.AppendUint64(nil,r.Guid)
 if _,err:=b.session.SendPacket(ctx,&mod.SendPacketRequest{Opcode:0x13d,Payload:payload});err!=nil{return nil,err}
 return b.session.SendPacket(ctx,&mod.SendPacketRequest{Opcode:0x141,Payload:payload})
}
