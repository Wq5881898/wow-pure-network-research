package main

import (
	"context"
	"encoding/binary"
	"math"
	"time"

	mod "github.com/agent-wow/agent-wow/pkg/modules/v1"
	"google.golang.org/protobuf/types/known/emptypb"
)

// Unit.cpp:16565-16581, MiscHandler.cpp:1496-1555 (HandleMoveFlagChangeOpcode),
// Opcodes.h:865-867, UnitDefines.h:372,384,396-397 and Asq captures
// (flight01 #232/234/#1191/1193, air01 #435/#1187, hfly_revoke_ref01 #180/#182).
const (
	flightEnable  = 0x343
	flightDisable = 0x344
	flightAck     = 0x345
	moveForward   = 0x00000001
	flightPermit  = 0x01000000
	moveFlying    = 0x02000000
)

type flightRevokeState struct {
	epoch      uint64
	done       chan struct{}
	sent       bool
	startClock uint32
	started    time.Time
	xySpeed    float32
	cos, sin   float32
}

// Asq air01 #435, #1187: revoke from stationary hover starts a vertical fall,
// with zero initial velocity. The ACK is not a landing.
func hoverReleaseAck(request []byte, self uint64, flags, clock uint32, pos [4]float32) ([]byte, bool) {
	guid, counter, ok := parseForceRoot(request)
	if !ok || guid != self || self == 0 || flags != flightPermit|moveFlying {
		return nil, false
	}
	for _, v := range pos {
		if math.IsNaN(float64(v)) || math.IsInf(float64(v), 0) {
			return nil, false
		}
	}
	move := movementPayloadWithFall(self, moveFalling, clock, pos, 0, 0, float32(math.Cos(float64(pos[3]))), float32(math.Sin(float64(pos[3]))), 0)
	return binary.LittleEndian.AppendUint32(insertMovementCounter(self, counter, move), 0), true
}

// Asq hfly_revoke_ref01 #180/#182 (docs/278): revoking flight permission while
// flying horizontally forward (flags=0x03000001) clears CAN_FLY|FLYING and
// immediately enters a gravity fall with FORWARD|FALLING (0x1001), fallTime=0,
// jump=[0.0, cos(o), sin(o), xySpeed], and trailing uint32(0) (56 bytes for a
// 1-byte packed GUID). The ACK is NOT a landing; 0x0C9 waits for real contact.
func horizontalFlightRevokeAck(request []byte, self uint64, flags, clock uint32, pos [4]float32, xySpeed float32) ([]byte, bool) {
	guid, counter, ok := parseForceRoot(request)
	if !ok || guid != self || self == 0 || flags != flightPermit|moveFlying|moveForward {
		return nil, false
	}
	if math.IsNaN(float64(xySpeed)) || math.IsInf(float64(xySpeed), 0) || xySpeed < 0.1 || xySpeed > 60.0 {
		return nil, false
	}
	for _, v := range pos {
		if math.IsNaN(float64(v)) || math.IsInf(float64(v), 0) {
			return nil, false
		}
	}
	cosO := float32(math.Cos(float64(pos[3])))
	sinO := float32(math.Sin(float64(pos[3])))
	move := movementPayloadWithFall(self, moveForward|moveFalling, clock, pos, 0, 0, cosO, sinO, xySpeed)
	return binary.LittleEndian.AppendUint32(insertMovementCounter(self, counter, move), 0), true
}

// Caller holds b.mu.
func (b *bridge) horizontalFlightSpeedLocked() float32 {
	if b.flightSpeed >= 0.1 && b.flightSpeed <= 60.0 {
		return b.flightSpeed
	}
	if b.runSpeed >= 0.1 && b.runSpeed <= 30.0 {
		return b.runSpeed
	}
	return 7.0
}

// Caller holds b.mu. Handles SMSG_MOVE_UNSET_CAN_FLY (0x344) only when flying
// horizontally forward (flags=0x03000001), matching Asq hfly_revoke_ref01 #180/#182.
// Stationary hover/grounded cases remain untouched for explicit release paths.
func (b *bridge) handleHorizontalFlightRevoke(payload []byte, self uint64) {
	guid, _, ok := parseForceRoot(payload)
	if !ok || guid != self || self == 0 || !b.positioned || b.rooted ||
		b.transferPending || b.transportUnresolved || b.clientControlDisabled ||
		time.Now().Before(b.chargingUntil) || b.moveFlags != flightPermit|moveFlying|moveForward {
		return
	}
	for _, v := range b.position {
		if math.IsNaN(float64(v)) || math.IsInf(float64(v), 0) {
			return
		}
	}
	xySpeed := b.horizontalFlightSpeedLocked()
	cosO := float32(math.Cos(float64(b.position[3])))
	sinO := float32(math.Sin(float64(b.position[3])))
	b.moveFlags = moveForward | moveFalling
	b.ackFall = fallSnapshot{ms: 0, z: 0, x: cosO, y: sinO, xy: xySpeed, valid: true}
	if b.session == nil {
		return
	}
	prev, done, epoch := b.ackTail, make(chan struct{}), b.motionEpoch
	b.ackTail = done
	rev := &flightRevokeState{
		epoch:   epoch,
		done:    done,
		xySpeed: xySpeed,
		cos:     cosO,
		sin:     sinO,
	}
	b.flightRevoke = rev
	reqCopy := append([]byte(nil), payload...)
	deadline := time.Now().Add(3 * time.Second)
	go func() {
		defer close(done)
		if prev != nil {
			<-prev
		}
		ctx, cancel := context.WithDeadline(context.Background(), deadline)
		defer cancel()
		if ctx.Err() != nil {
			return
		}
		clock, err := b.session.GetClock(ctx, &emptypb.Empty{})
		if err != nil {
			return
		}
		b.mu.Lock()
		p := b.position
		stale := epoch != b.motionEpoch || !b.positioned || b.rooted ||
			b.transferPending || b.transportUnresolved || b.clientControlDisabled ||
			time.Now().Before(b.chargingUntil) || (b.moveFlags&^pendingRoot) != moveForward|moveFalling
		b.mu.Unlock()
		if stale {
			return
		}
		ack, ok := horizontalFlightRevokeAck(reqCopy, guid, flightPermit|moveFlying|moveForward, clock.ClientTimeMs, p, xySpeed)
		if !ok {
			return
		}
		if _, err = b.session.SendPacket(ctx, &mod.SendPacketRequest{Opcode: flightAck, Payload: ack}); err != nil {
			return
		}
		b.mu.Lock()
		if b.flightRevoke == rev && epoch == b.motionEpoch {
			rev.sent = true
			rev.startClock = clock.ClientTimeMs
			rev.started = time.Now()
			if b.ackFall.valid {
				b.ackFallStartClock = clock.ClientTimeMs
				b.ackFallHasStartClock = true
			}
		}
		b.mu.Unlock()
	}()
}

// Caller holds b.action and must NOT hold b.mu.
// Waits for any in-flight horizontal revoke 0x345 ACK and transfers the active
// airborne fall state cleanly into FollowPath's action-owned gravity integrator.
func (b *bridge) adoptFlightRevokeFall(ctx context.Context) error {
	b.mu.Lock()
	rev := b.flightRevoke
	b.mu.Unlock()
	if rev == nil {
		return nil
	}
	if rev.done != nil {
		select {
		case <-rev.done:
		case <-ctx.Done():
			return ctx.Err()
		}
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.flightRevoke != rev {
		return nil
	}
	b.flightRevoke = nil
	if !rev.sent || rev.epoch != b.motionEpoch || b.rooted ||
		b.transferPending || b.transportUnresolved || b.clientControlDisabled ||
		(b.moveFlags&^pendingRoot) != moveForward|moveFalling || b.pathFalling {
		return nil
	}
	b.pathFalling = true
	b.fallEpoch = b.motionEpoch
	b.fallStart = rev.started
	b.fallLastStep = rev.started
	b.fallDeadline = rev.started
	b.fallNextSend = rev.started.Add(fallHeartbeatCadence)
	b.fallClientStart = rev.startClock
	b.fallClientElapsed = 0
	b.fallStepCount = 1
	b.fallLastSeq = b.sequence
	b.fallZSpeed0 = 0
	b.fallZSpeed = 0
	b.fallCos = rev.cos
	b.fallSin = rev.sin
	b.fallXY = rev.xySpeed
	return nil
}

// Only the stationary, on-foot permission change has a reference capture.
// Never infer that revoking permission can stop an airborne character.
func groundedFlightAck(op uint32, request []byte, self uint64, flags, clock uint32, pos [4]float32, fallMS uint32) ([]byte, bool) {
	guid, counter, ok := parseForceRoot(request) // Same packed GUID + order counter.
	if !ok || guid != self || self == 0 || flags&^flightPermit != 0 {
		return nil, false
	}
	for _, v := range pos {
		if math.IsNaN(float64(v)) || math.IsInf(float64(v), 0) {
			return nil, false
		}
	}
	var applied float32
	switch {
	case op == flightEnable && flags&flightPermit == 0:
		flags |= flightPermit
		applied = 1
	case op == flightDisable && flags&flightPermit != 0:
		flags &^= flightPermit
	default:
		return nil, false
	}
	move := movementPayloadWithFall(self, flags, clock, pos, fallMS, 0, 0, 0, 0)
	buf := insertMovementCounter(self, counter, move)
	return binary.LittleEndian.AppendUint32(buf, math.Float32bits(applied)), true
}
