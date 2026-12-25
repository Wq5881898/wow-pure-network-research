package main

import (
	"context"
	"math"
	"time"

	api "wow-research/bridge/api"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/types/known/emptypb"
)

// Verified against local AzerothCore:
// - Server/Protocol/Opcodes.h:211-220, Opcodes.cpp:312-321
// - Entities/Unit/UnitDefines.h:355-415
// - Entities/Unit/Unit.cpp:79-103 (playerBaseMoveSpeed[MOVE_RUN_BACK]=4.5f, MOVE_SWIM_BACK=2.5f, MOVE_TURN_RATE=3.141594f)
// - Entities/Object/Object.cpp:998-1020 (MovementInfo::GetSpeedType)
// - Movement/MovementGenerators/TargetedMovementGenerator.cpp:470-500 (PredictPosition directions)
const (
	opMoveStartForward     uint32 = 0x0b5 // MSG_MOVE_START_FORWARD
	opMoveStartBackward    uint32 = 0x0b6 // MSG_MOVE_START_BACKWARD
	opMoveStop             uint32 = 0x0b7 // MSG_MOVE_STOP
	opMoveStartStrafeLeft  uint32 = 0x0b8 // MSG_MOVE_START_STRAFE_LEFT
	opMoveStartStrafeRight uint32 = 0x0b9 // MSG_MOVE_START_STRAFE_RIGHT
	opMoveStopStrafe       uint32 = 0x0ba // MSG_MOVE_STOP_STRAFE
	opMoveStartTurnLeft    uint32 = 0x0bc // MSG_MOVE_START_TURN_LEFT
	opMoveStartTurnRight   uint32 = 0x0bd // MSG_MOVE_START_TURN_RIGHT
	opMoveStopTurn         uint32 = 0x0be // MSG_MOVE_STOP_TURN
	opMoveHeartbeat        uint32 = 0x0ee // MSG_MOVE_HEARTBEAT

	moveBackward    uint32 = 0x00000002 // MOVEMENTFLAG_BACKWARD
	moveStrafeLeft  uint32 = 0x00000004 // MOVEMENTFLAG_STRAFE_LEFT
	moveStrafeRight uint32 = 0x00000008 // MOVEMENTFLAG_STRAFE_RIGHT
	moveTurnLeft    uint32 = 0x00000010 // MOVEMENTFLAG_LEFT (CCW, +yaw)
	moveTurnRight   uint32 = 0x00000020 // MOVEMENTFLAG_RIGHT (CW, -yaw)
	moveWalking     uint32 = 0x00000100 // MOVEMENTFLAG_WALKING

	moveMaskTurning uint32 = moveTurnLeft | moveTurnRight
	moveMaskStrafe  uint32 = moveStrafeLeft | moveStrafeRight
	moveMaskFwdBack uint32 = moveForward | moveBackward

	defaultTurnRate      = 3.141594
	defaultRunBackSpeed  = 4.5
	defaultSwimBackSpeed = 2.5
	turnAngleEpsilon     = 1e-4
)

var (
	smoothMoveTick          = 25 * time.Millisecond
	smoothHeartbeatInterval = 250 * time.Millisecond
)

func normalizeOrientation(angle float64) float64 {
	const twoPi = 2 * math.Pi
	out := math.Mod(angle, twoPi)
	if out < 0 {
		out += twoPi
	}
	if out >= twoPi {
		out -= twoPi
	}
	return out
}

// shortestSignedAngleDelta returns the shortest signed turn delta in (-pi, +pi]
// from currentYaw to targetYaw. Positive means CCW (turn left, +yaw); negative
// means CW (turn right, -yaw).
func shortestSignedAngleDelta(currentYaw, targetYaw float64) float64 {
	diff := normalizeOrientation(targetYaw) - normalizeOrientation(currentYaw)
	if diff > math.Pi {
		diff -= 2 * math.Pi
	} else if diff <= -math.Pi {
		diff += 2 * math.Pi
	}
	return diff
}

// planSmoothTurn chooses the shortest turn direction and exact opcode/flag/duration
// matching AzerothCore Unit::GetSpeed(MOVE_TURN_RATE).
func planSmoothTurn(currentYaw, targetYaw, turnRate float64) (startOp, turnFlag uint32, signedDelta float64, duration time.Duration) {
	if turnRate < 0.1 || math.IsNaN(turnRate) || math.IsInf(turnRate, 0) {
		turnRate = defaultTurnRate
	}
	signedDelta = shortestSignedAngleDelta(currentYaw, targetYaw)
	if math.Abs(signedDelta) <= turnAngleEpsilon {
		return 0, 0, 0, 0
	}
	if signedDelta > 0 {
		startOp = opMoveStartTurnLeft
		turnFlag = moveTurnLeft
	} else {
		startOp = opMoveStartTurnRight
		turnFlag = moveTurnRight
	}
	duration = time.Duration(math.Abs(signedDelta) / turnRate * float64(time.Second))
	return startOp, turnFlag, signedDelta, duration
}

// Mutually exclusive flag builders for turning, strafing, and backpedaling.
func applyTurnFlag(baseFlags, turnFlag uint32) uint32 {
	return (baseFlags &^ moveMaskTurning) | (turnFlag & moveMaskTurning)
}

func clearTurnFlags(flags uint32) uint32 {
	return flags &^ moveMaskTurning
}

func applyStrafeFlag(baseFlags, strafeFlag uint32) uint32 {
	return (baseFlags &^ moveMaskStrafe) | (strafeFlag & moveMaskStrafe)
}

func clearStrafeFlags(flags uint32) uint32 {
	return flags &^ moveMaskStrafe
}

func applyBackwardFlag(baseFlags uint32) uint32 {
	return (baseFlags &^ moveMaskFwdBack) | moveBackward
}

func clearBackwardFlag(flags uint32) uint32 {
	return flags &^ moveBackward
}

// Face preserves the existing instant-facing RPC behavior unchanged by default.
func (b *bridge) Face(ctx context.Context, r *api.FaceRequest) (*emptypb.Empty, error) {
	if math.IsNaN(float64(r.Angle)) || math.IsInf(float64(r.Angle), 0) {
		return nil, status.Error(codes.InvalidArgument, "angle must be finite")
	}
	b.action.Lock()
	defer b.action.Unlock()
	if b.pathFalling || b.isMovementBlocked() {
		return nil, status.Error(codes.FailedPrecondition, "face requires resolved movement")
	}
	b.mu.Lock()
	p := b.position
	ready := b.positioned
	b.mu.Unlock()
	if !ready {
		return nil, status.Error(codes.FailedPrecondition, "fresh login position required")
	}
	p[3] = float32(math.Mod(float64(r.Angle)+2*math.Pi, 2*math.Pi))
	flags := uint32(0x100)
	if b.pathSwimming {
		flags = 0x00200000
	}
	if err := b.movePacket(ctx, 0xee, flags, p); err != nil {
		return nil, err
	}
	b.mu.Lock()
	b.position = p
	b.mu.Unlock()
	return &emptypb.Empty{}, nil
}

// SmoothFace is an opt-in RPC exposing smoothFace (0x0BC/0x0BD -> 0x0BE) while keeping legacy Face untouched.
func (b *bridge) SmoothFace(ctx context.Context, r *api.FaceRequest) (*emptypb.Empty, error) {
	if r == nil {
		return nil, status.Error(codes.InvalidArgument, "face request required")
	}
	if err := b.smoothFace(ctx, r.Angle); err != nil {
		return nil, err
	}
	return &emptypb.Empty{}, nil
}

// StrafeStep is an opt-in RPC exposing strafeStep (0x0B8/0x0B9 -> 0x0BA).
func (b *bridge) StrafeStep(ctx context.Context, r *api.StrafeRequest) (*api.StepResponse, error) {
	if r == nil {
		return nil, status.Error(codes.InvalidArgument, "strafe request required")
	}
	return b.strafeStep(ctx, r.Left, r.Distance, r.Run)
}

// BackpedalStep is an opt-in RPC exposing backpedalStep (0x0B6 -> 0x0B7).
func (b *bridge) BackpedalStep(ctx context.Context, r *api.BackpedalRequest) (*api.StepResponse, error) {
	if r == nil {
		return nil, status.Error(codes.InvalidArgument, "backpedal request required")
	}
	return b.backpedalStep(ctx, r.Distance, r.Run)
}

// smoothFace is an opt-in helper that turns smoothly using MSG_MOVE_START_TURN_LEFT/RIGHT
// (0x0BC/0x0BD) paced by live MOVE_TURN_RATE and cleans up with MSG_MOVE_STOP_TURN (0x0BE).
func (b *bridge) smoothFace(ctx context.Context, targetAngle float32) (err error) {
	if math.IsNaN(float64(targetAngle)) || math.IsInf(float64(targetAngle), 0) {
		return status.Error(codes.InvalidArgument, "angle must be finite")
	}
	b.action.Lock()
	defer b.action.Unlock()
	if b.pathFalling || b.isMovementBlocked() {
		return status.Error(codes.FailedPrecondition, "smooth face requires resolved movement")
	}
	b.mu.Lock()
	p := b.position
	ready := b.positioned
	startSeq := b.sequence
	startEpoch := b.motionEpoch
	curFlags := b.moveFlags
	b.mu.Unlock()
	if !ready {
		return status.Error(codes.FailedPrecondition, "fresh login position required")
	}
	baseFlags := clearTurnFlags(curFlags & (moveWalking | moveSwimming))
	if b.pathSwimming {
		baseFlags = moveSwimming
	}
	startOp, turnFlag, signedDelta, _ := planSmoothTurn(float64(p[3]), float64(targetAngle), b.currentTurnRate())
	if startOp == 0 {
		return nil
	}
	targetYaw := normalizeOrientation(float64(targetAngle))
	activeFlags := applyTurnFlag(baseFlags, turnFlag)
	stopFlags := clearTurnFlags(baseFlags)
	if err = b.movePacket(ctx, startOp, activeFlags, p); err != nil {
		return err
	}
	b.mu.Lock()
	b.moveFlags = activeFlags
	b.mu.Unlock()

	stopped := false
	defer func() {
		if stopped {
			return
		}
		b.mu.Lock()
		epochChanged := b.motionEpoch != startEpoch
		b.mu.Unlock()
		if _, moved := b.teleportedSince(startSeq); moved || epochChanged || b.isMovementBlocked() || b.hasPendingKnock() {
			return
		}
		stopCtx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		b.mu.Lock()
		b.moveFlags = stopFlags
		b.position = p
		b.mu.Unlock()
		if e := b.movePacket(stopCtx, opMoveStopTurn, stopFlags, p); err == nil && e != nil {
			err = e
		}
	}()

	totalAbs := math.Abs(signedDelta)
	dir := 1.0
	if signedDelta < 0 {
		dir = -1.0
	}
	startYaw := normalizeOrientation(float64(p[3]))
	turned := 0.0
	lastStep := time.Now()
	lastSend := lastStep
	for {
		if b.isMovementBlocked() || b.hasPendingKnock() {
			return status.Error(codes.Aborted, "smooth turn interrupted")
		}
		if tpPos, teleported := b.teleportedSince(startSeq); teleported {
			b.mu.Lock()
			b.position = tpPos
			b.mu.Unlock()
			return status.Error(codes.Aborted, "smooth turn superseded by teleport")
		}
		rate := b.currentTurnRate()
		remaining := totalAbs - turned
		delay := time.Duration(remaining / rate * float64(time.Second))
		if delay > smoothMoveTick {
			delay = smoothMoveTick
		}
		if delay > 0 {
			timer := time.NewTimer(delay)
			select {
			case <-ctx.Done():
				timer.Stop()
				return ctx.Err()
			case <-timer.C:
			}
		}
		if b.isMovementBlocked() || b.hasPendingKnock() {
			return status.Error(codes.Aborted, "smooth turn interrupted")
		}
		if tpPos, teleported := b.teleportedSince(startSeq); teleported {
			b.mu.Lock()
			b.position = tpPos
			b.mu.Unlock()
			return status.Error(codes.Aborted, "smooth turn superseded by teleport")
		}
		now := time.Now()
		dt := now.Sub(lastStep).Seconds()
		lastStep = now
		rate = b.currentTurnRate()
		turned += rate * dt
		if turned >= totalAbs {
			p[3] = float32(targetYaw)
			stopped = true
			if err = b.movePacket(ctx, opMoveStopTurn, stopFlags, p); err != nil {
				return err
			}
			b.mu.Lock()
			b.position = p
			b.moveFlags = stopFlags
			b.mu.Unlock()
			return nil
		}
		p[3] = float32(normalizeOrientation(startYaw + dir*turned))
		b.mu.Lock()
		b.position = p
		b.mu.Unlock()
		if now.Sub(lastSend) >= smoothHeartbeatInterval {
			if err = b.movePacket(ctx, opMoveHeartbeat, activeFlags, p); err != nil {
				return err
			}
			lastSend = now
		}
	}
}

// strafeStep is an opt-in helper that strafes left (0x0B8, MOVEMENTFLAG_STRAFE_LEFT)
// or right (0x0B9, MOVEMENTFLAG_STRAFE_RIGHT) while preserving facing orientation,
// and cleans up with MSG_MOVE_STOP_STRAFE (0x0BA).
func (b *bridge) strafeStep(ctx context.Context, left bool, distance float32, run bool) (resp *api.StepResponse, err error) {
	if math.IsNaN(float64(distance)) || math.IsInf(float64(distance), 0) || distance <= 0 || distance > 15 {
		return nil, status.Error(codes.InvalidArgument, "strafe distance must be finite and in (0, 15] yards")
	}
	b.action.Lock()
	defer b.action.Unlock()
	if b.pathFalling || b.isMovementBlocked() {
		return nil, status.Error(codes.FailedPrecondition, "strafe requires resolved movement")
	}
	b.mu.Lock()
	p := b.position
	ready := b.positioned
	startSeq := b.sequence
	startEpoch := b.motionEpoch
	b.mu.Unlock()
	if !ready {
		return nil, status.Error(codes.FailedPrecondition, "fresh login position required")
	}
	swim := b.pathSwimming
	baseFlags := uint32(0)
	if swim {
		baseFlags = moveSwimming
	} else if !run {
		baseFlags = moveWalking
	}
	startOp := opMoveStartStrafeRight
	strafeFlag := moveStrafeRight
	dirAngle := float64(p[3]) - math.Pi/2
	if left {
		startOp = opMoveStartStrafeLeft
		strafeFlag = moveStrafeLeft
		dirAngle = float64(p[3]) + math.Pi/2
	}
	activeFlags := applyStrafeFlag(baseFlags, strafeFlag)
	stopFlags := clearStrafeFlags(baseFlags)
	return b.linearMoveStep(ctx, p, startSeq, startEpoch, startOp, opMoveStopStrafe, activeFlags, stopFlags,
		math.Cos(dirAngle), math.Sin(dirAngle), float64(distance),
		func() float64 { return b.currentMoveSpeed(run, swim) })
}

// backpedalStep is an opt-in helper that moves backward (0x0B6, MOVEMENTFLAG_BACKWARD)
// at live MOVE_RUN_BACK / MOVE_WALK / MOVE_SWIM_BACK speed while preserving facing
// orientation, and cleans up with MSG_MOVE_STOP (0x0B7).
func (b *bridge) backpedalStep(ctx context.Context, distance float32, run bool) (resp *api.StepResponse, err error) {
	if math.IsNaN(float64(distance)) || math.IsInf(float64(distance), 0) || distance <= 0 || distance > 15 {
		return nil, status.Error(codes.InvalidArgument, "backpedal distance must be finite and in (0, 15] yards")
	}
	b.action.Lock()
	defer b.action.Unlock()
	if b.pathFalling || b.isMovementBlocked() {
		return nil, status.Error(codes.FailedPrecondition, "backpedal requires resolved movement")
	}
	b.mu.Lock()
	p := b.position
	ready := b.positioned
	startSeq := b.sequence
	startEpoch := b.motionEpoch
	b.mu.Unlock()
	if !ready {
		return nil, status.Error(codes.FailedPrecondition, "fresh login position required")
	}
	swim := b.pathSwimming
	baseFlags := uint32(0)
	if swim {
		baseFlags = moveSwimming
	} else if !run {
		baseFlags = moveWalking
	}
	activeFlags := applyBackwardFlag(baseFlags)
	stopFlags := clearBackwardFlag(baseFlags)
	return b.linearMoveStep(ctx, p, startSeq, startEpoch, opMoveStartBackward, opMoveStop, activeFlags, stopFlags,
		-math.Cos(float64(p[3])), -math.Sin(float64(p[3])), float64(distance),
		func() float64 { return b.currentBackwardSpeed(run, swim) })
}

func (b *bridge) linearMoveStep(
	ctx context.Context,
	start [4]float32,
	startSeq, startEpoch uint64,
	startOp, stopOp, activeFlags, stopFlags uint32,
	dirX, dirY, distance float64,
	speedFn func() float64,
) (resp *api.StepResponse, err error) {
	begun := time.Now()
	p := start
	if err = b.movePacket(ctx, startOp, activeFlags, p); err != nil {
		return nil, err
	}
	b.mu.Lock()
	b.moveFlags = activeFlags
	b.mu.Unlock()

	stopped := false
	defer func() {
		if stopped {
			return
		}
		b.mu.Lock()
		epochChanged := b.motionEpoch != startEpoch
		b.mu.Unlock()
		if _, moved := b.teleportedSince(startSeq); moved || epochChanged || b.isMovementBlocked() || b.hasPendingKnock() {
			return
		}
		stopCtx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		b.mu.Lock()
		b.moveFlags = stopFlags
		b.position = p
		b.mu.Unlock()
		if e := b.movePacket(stopCtx, stopOp, stopFlags, p); err == nil && e != nil {
			err = e
		}
	}()

	traveled := 0.0
	lastStep := begun
	lastSend := begun
	for {
		if b.isMovementBlocked() || b.hasPendingKnock() {
			return nil, status.Error(codes.Aborted, "movement interrupted")
		}
		if tpPos, teleported := b.teleportedSince(startSeq); teleported {
			b.mu.Lock()
			b.position = tpPos
			b.mu.Unlock()
			return nil, status.Error(codes.Aborted, "movement superseded by teleport")
		}
		speed := speedFn()
		if speed < 0.1 {
			speed = 0.1
		}
		delay := time.Duration((distance - traveled) / speed * float64(time.Second))
		if delay > smoothMoveTick {
			delay = smoothMoveTick
		}
		if delay > 0 {
			timer := time.NewTimer(delay)
			select {
			case <-ctx.Done():
				timer.Stop()
				return nil, ctx.Err()
			case <-timer.C:
			}
		}
		if b.isMovementBlocked() || b.hasPendingKnock() {
			return nil, status.Error(codes.Aborted, "movement interrupted")
		}
		if tpPos, teleported := b.teleportedSince(startSeq); teleported {
			b.mu.Lock()
			b.position = tpPos
			b.mu.Unlock()
			return nil, status.Error(codes.Aborted, "movement superseded by teleport")
		}
		now := time.Now()
		dt := now.Sub(lastStep).Seconds()
		lastStep = now
		speed = speedFn()
		if speed < 0.1 {
			speed = 0.1
		}
		traveled += speed * dt
		if traveled >= distance {
			p[0] = start[0] + float32(distance*dirX)
			p[1] = start[1] + float32(distance*dirY)
			stopped = true
			if err = b.movePacket(ctx, stopOp, stopFlags, p); err != nil {
				return nil, err
			}
			b.mu.Lock()
			b.position = p
			b.moveFlags = stopFlags
			b.mu.Unlock()
			return &api.StepResponse{
				SubmittedPosition: p[:],
				ElapsedMs:         uint32(time.Since(begun) / time.Millisecond),
			}, nil
		}
		p[0] = start[0] + float32(traveled*dirX)
		p[1] = start[1] + float32(traveled*dirY)
		b.mu.Lock()
		b.position = p
		b.mu.Unlock()
		if now.Sub(lastSend) >= smoothHeartbeatInterval {
			if err = b.movePacket(ctx, opMoveHeartbeat, activeFlags, p); err != nil {
				return nil, err
			}
			lastSend = now
		}
	}
}
