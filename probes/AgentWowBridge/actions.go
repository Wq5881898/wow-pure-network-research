package main

import (
 "context"
 "encoding/binary"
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

func validatePathWithVertical(start [4]float32,points []*api.Waypoint,allowVertical bool)(float64,error){
 if len(points)==0||len(points)>128{return 0,fmt.Errorf("path requires 1..128 points")}
 total:=0.;total3D:=0.;prev:=start
 for _,p:=range points{
  if p==nil{return 0,fmt.Errorf("nil waypoint")}
  for _,v:=range []float32{p.X,p.Y,p.Z}{if math.IsNaN(float64(v))||math.IsInf(float64(v),0){return 0,fmt.Errorf("nonfinite waypoint")}}
  dx,dy,dz:=float64(p.X-prev[0]),float64(p.Y-prev[1]),float64(p.Z-prev[2])
  d:=math.Hypot(dx,dy)
  if d>15||math.Abs(dz)>3{return 0,fmt.Errorf("segment exceeds 15 yards or 3-yard height change")}
  total+=d;total3D+=math.Sqrt(dx*dx+dy*dy+dz*dz);prev=[4]float32{p.X,p.Y,p.Z,0}
 }
 check:=total
 if allowVertical{check=total3D}
 if check<.05||total>50||total3D>60{return 0,fmt.Errorf("path length must be .05..50 yards")}
 return total,nil
}

func validatePath(start [4]float32,points []*api.Waypoint)(float64,error){
 return validatePathWithVertical(start,points,false)
}

func(b *bridge) movePacketWithFall(ctx context.Context,op,flags uint32,p [4]float32,fallTimeMs uint32,zspeed,sinA,cosA,xySpeed float32)error{
 guid,err:=strconv.ParseUint(b.guid,10,64);if err!=nil{return err}
 clock,err:=b.session.GetClock(ctx,&emptypb.Empty{});if err!=nil{return err}
 _,err=b.session.SendPacket(ctx,&mod.SendPacketRequest{Opcode:op,Payload:movementPayloadWithFall(guid,flags,clock.ClientTimeMs,p,fallTimeMs,zspeed,sinA,cosA,xySpeed)})
 return err
}

func(b *bridge) movePacket(ctx context.Context,op,flags uint32,p [4]float32)error{
 return b.movePacketWithFall(ctx,op,flags,p,0,0,0,0,0)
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
 b.mu.Lock();p:=b.position;ready:=b.positioned;b.mu.Unlock()
 if !ready{return nil,status.Error(codes.FailedPrecondition,"fresh login position required")}
 if b.isRooted() || b.isCharging(){
  return &api.StepResponse{SubmittedPosition:p[:],ElapsedMs:0},nil
 }
 if _,e:=validatePathWithVertical(p,r.Points,r.JumpStart || len(r.FallSegments)!=0);e!=nil{return nil,status.Error(codes.InvalidArgument,e.Error())}
 b.mu.Lock();b.positioned=false;b.startSeq=b.sequence;startSeq:=b.startSeq;b.mu.Unlock()
 begun:=time.Now()
 landFlags:=uint32(0x101);landStop:=uint32(0x100)
 if r.Run{landFlags=1;landStop=0}
 // A bounded best-effort STOP (and FALL_LAND if still airborne) is attempted even on caller cancellation/errors.
 pathFalling:=false
 var fallStart time.Time
 var fallStepCount int
 var fallZSpeed,fallSin,fallCos,fallXY float32
 defer func(){
  stop,cancel:=context.WithTimeout(context.Background(),3*time.Second);defer cancel()
  if pathFalling && !b.pathSwimming{
   ft:=uint32(time.Since(fallStart)/time.Millisecond)
   _ = b.movePacketWithFall(stop,0xc9,landStop,p,ft,0,0,0,0)
   pathFalling=false
  }
  f:=landStop;if b.pathSwimming{f=0x00200000}
  b.mu.Lock();b.moveFlags=f;b.mu.Unlock()
  e:=b.movePacket(stop,0xb7,f,p);if err==nil&&e!=nil{err=e}
 }()
 moving:=false
 prevYaw:=p[3]
 lastMoveSend:=time.Time{}
 const groundHeartbeatInterval=250*time.Millisecond
 for i,target:=range r.Points{
  start:=p
  dx,dy:=float64(target.X-p[0]),float64(target.Y-p[1])
  dz:=float64(target.Z-p[2])
  distance:=math.Hypot(dx,dy)
  if distance<.001 && math.Abs(dz)<.001{continue}
  if distance>=.001{p[3]=float32(math.Atan2(dy,dx));if p[3]<0{p[3]+=2*math.Pi}}
  yawDelta:=math.Abs(float64(p[3]-prevYaw))
  if yawDelta>math.Pi{yawDelta=2*math.Pi-yawDelta}
  swim:=r.Swim
  if len(r.SwimSegments)!=0{swim=r.SwimSegments[i]}
  fall:=false
  if len(r.FallSegments)!=0{fall=r.FallSegments[i]}
  flags:=landFlags
  if swim{flags=0x00200001}
  segSpeed:=b.currentMoveSpeed(r.Run,swim)
  if swim!=b.pathSwimming{
   if swim && pathFalling{pathFalling=false}
   op:=uint32(0xcb);if swim{op=0xca}
   if err=b.movePacket(ctx,op,flags,p);err!=nil{return nil,err}
   b.pathSwimming=swim
  }
  if fall && !pathFalling && !swim{
   pathFalling=true;fallStart=time.Now();fallStepCount=0
   fallZSpeed=0
   fallSin=float32(math.Sin(float64(p[3])));fallCos=float32(math.Cos(float64(p[3])));fallXY=float32(segSpeed)
   if distance<.001{fallXY=0}
   if r.JumpStart && i==0{
    fallZSpeed=-7.955547 // WoW 3.3.5a upward jump velocity (downward-positive wire sign)
    jFlags:=flags|0x00001000
    if fallXY==0{jFlags=landStop|0x00001000}
    if err=b.movePacketWithFall(ctx,0xbb,jFlags,p,0,fallZSpeed,fallSin,fallCos,fallXY);err!=nil{return nil,err}
    moving=true
   }
  }
  if !fall && pathFalling && !swim{
   fallStepCount++
   if wait:=time.Until(fallStart.Add(time.Duration(fallStepCount)*50*time.Millisecond)); wait>0{
    timer:=time.NewTimer(wait)
    select{case<-ctx.Done():timer.Stop();return nil,ctx.Err();case<-timer.C:}
   }
   ft:=uint32(time.Since(fallStart)/time.Millisecond)
   p[0],p[1],p[2]=target.X,target.Y,target.Z
   if err=b.movePacketWithFall(ctx,0xc9,flags,p,ft,0,0,0,0);err!=nil{return nil,err}
   pathFalling=false
   continue
  }
  if pathFalling{
   flags|=0x00001000
   if fallXY==0{flags=landStop|0x00001000}
   if !moving{if err=b.movePacketWithFall(ctx,0xb5,flags,p,0,fallZSpeed,fallSin,fallCos,fallXY);err!=nil{return nil,err};moving=true}
   // Absolute deadline pacing: absorbs gRPC/timer jitter so real speed matches 7.0 yd/s physics.
   fallStepCount++
   if wait:=time.Until(fallStart.Add(time.Duration(fallStepCount)*50*time.Millisecond)); wait>0{
    timer:=time.NewTimer(wait)
    select{case<-ctx.Done():timer.Stop();return nil,ctx.Err();case<-timer.C:}
   }
   p[0],p[1],p[2]=target.X,target.Y,target.Z
   ft:=uint32(time.Since(fallStart)/time.Millisecond)
   if err=b.movePacketWithFall(ctx,0xee,flags,p,ft,fallZSpeed,fallSin,fallCos,fallXY);err!=nil{return nil,err}
   continue
  }
  if b.isRooted(){break}
  if tpPos,teleported:=b.teleportedSince(startSeq); teleported{
   p=tpPos
   break
  }
  if !moving{
   b.mu.Lock();b.moveFlags=flags;b.mu.Unlock()
   if err=b.movePacketWithFall(ctx,0xb5,flags,p,0,fallZSpeed,fallSin,fallCos,fallXY);err!=nil{return nil,err}
   moving=true
   lastMoveSend=time.Now()
  }else if yawDelta>0.05{
   // Notify server & observer clients of heading change immediately (MSG_MOVE_SET_FACING)
   // before advancing along the new segment, preventing dead-reckoning overshoot on turns.
   b.mu.Lock();b.moveFlags=flags;b.mu.Unlock()
   if err=b.movePacket(ctx,0xda,flags,p);err!=nil{return nil,err}
   lastMoveSend=time.Now()
  }else{
   b.mu.Lock();b.moveFlags=flags;b.mu.Unlock()
  }
  prevYaw=p[3]
  isLastPoint:=i==len(r.Points)-1
  traveled:=0.0
  lastStep:=time.Now()
  aborted:=false
  for traveled<distance{
   if b.isRooted(){aborted=true;break}
   if tpPos,teleported:=b.teleportedSince(startSeq); teleported{
    p=tpPos
    aborted=true
    break
   }
   liveSpeed:=b.currentMoveSpeed(r.Run,swim)
   if liveSpeed<0.1{liveSpeed=0.1}
   remDist:=distance-traveled
   remTime:=time.Duration(remDist/liveSpeed*float64(time.Second))
   delay:=25*time.Millisecond
   if remTime<delay{delay=remTime}
   if delay>0{
    timer:=time.NewTimer(delay)
    select{case<-ctx.Done():timer.Stop();return nil,ctx.Err();case<-timer.C:}
   }
   // Re-check root/charging/teleport right after waking from 25ms tick before advancing p!
   if b.isRooted(){aborted=true;break}
   if tpPos,teleported:=b.teleportedSince(startSeq); teleported{
    p=tpPos
    aborted=true
    break
   }
   now:=time.Now()
   dt:=now.Sub(lastStep).Seconds()
   lastStep=now
   liveSpeed=b.currentMoveSpeed(r.Run,swim)
   if liveSpeed<0.1{liveSpeed=0.1}
   traveled+=liveSpeed*dt
   if traveled>=distance{
    p[0],p[1],p[2]=target.X,target.Y,target.Z
    b.mu.Lock();b.position=p;b.mu.Unlock()
    if isLastPoint || time.Since(lastMoveSend)>=groundHeartbeatInterval{
     if err=b.movePacket(ctx,0xee,flags,p);err!=nil{return nil,err}
     lastMoveSend=now
    }
    break
   }
   fraction:=traveled/distance
   p[0]=start[0]+float32(fraction)*float32(dx);p[1]=start[1]+float32(fraction)*float32(dy);p[2]=start[2]+float32(fraction)*(target.Z-start[2])
   b.mu.Lock();b.position=p;b.mu.Unlock()
   if time.Since(lastMoveSend)>=groundHeartbeatInterval{
    if err=b.movePacket(ctx,0xee,flags,p);err!=nil{return nil,err}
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
 confirmed:=b.serverPositionValid && b.serverPositionSeq>b.startSeq
 if confirmed{b.position=b.serverPosition}else{b.position=p}
 b.positioned=true
 b.mu.Unlock()
 return &api.StepResponse{SubmittedPosition:b.position[:],ElapsedMs:uint32(time.Since(begun)/time.Millisecond)},nil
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
