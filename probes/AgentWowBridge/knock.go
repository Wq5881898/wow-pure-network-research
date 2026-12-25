package main

import (
	"context"
	"encoding/binary"
	"math"
	"time"

	mod "github.com/agent-wow/agent-wow/pkg/modules/v1"
	"google.golang.org/protobuf/types/known/emptypb"
)

// AzerothCore Opcodes.h:269-270, Unit.cpp:15381-15415, MovementHandler.cpp:811-849,
// UnitDefines.h:372-392, and Asq captures:
// - asq_20261224_knock_ref01.pkt (#6382/#6384, #7276/#7277, #8779/#8783, #9741/#9743)
// - asq_20261225_knock_abc_ref01.pkt (#331/#334, #837/#841, #1227/#1228)
// - asq_20261225_knock_water_ref01.pkt (#803/#804/#818/#828/#834)
// - asq_20261225_knock_combo_ref01.pkt (#384/#386/#389/#391/#397/#401/#412/#415/#416,
//   #695/#701/#710/#711/#712/#718/#720/#723/#725/#728)
const (
	knockBackOpcode    = 0x0ef
	knockBackAckOpcode = 0x0f0
	movePendingStop    = 0x00004000
	knockFlags         = moveForward | moveFalling | movePendingStop // 0x00005001, even at zero XY speed.
)

type impulse struct {
	counter         uint32
	x, y, xy, wireZ float32
}

type knockState struct {
	epoch      uint64
	done       chan struct{}
	sent       bool
	startClock uint32
	started    time.Time
	impulse    impulse
	flags      uint32
}

// parseKnockImpulseRaw decodes packedGUID + counter + (dirX, dirY, xySpeed, wireZ)
// from SMSG_MOVE_KNOCK_BACK (0x0EF) without imposing a direction gate.
func parseKnockImpulseRaw(data []byte) (uint64, impulse, bool) {
	id, off, ok := readPackedGUID(data)
	if !ok || len(data) != off+20 {
		return 0, impulse{}, false
	}
	f := func(k int) float32 {
		return math.Float32frombits(binary.LittleEndian.Uint32(data[off+k:]))
	}
	v := impulse{binary.LittleEndian.Uint32(data[off:]), f(4), f(8), f(12), f(16)}
	return id, v, true
}

func validateKnockImpulse(v impulse) bool {
	for _, f := range []float32{v.x, v.y, v.xy, v.wireZ} {
		if math.IsNaN(float64(f)) || math.IsInf(float64(f), 0) {
			return false
		}
	}
	mag := math.Hypot(float64(v.x), float64(v.y))
	if math.IsNaN(mag) || math.IsInf(mag, 0) || math.Abs(mag-1.0) > 0.005 {
		return false
	}
	if v.xy < 0 || v.xy > 60.0 || v.wireZ < -60.0 || v.wireZ > 0 {
		return false
	}
	if v.xy == 0 && v.wireZ == 0 {
		return false
	}
	return true
}

func knockBackAckFlags(flags uint32) (uint32, bool) {
	// Reject transport or spline states (no transport/spline writer in
	// movementPayloadWithFall). Rooted/stunned states (Asq knock_combo_ref01
	// #710/#711) clear MOVEMENTFLAG_ROOT (0x800) and set MOVEMENTFLAG_PENDING_ROOT
	// (0x100000) alongside knockFlags (0x5001 -> 0x105001), completing the arc and
	// re-applying ROOT on landing (#720 0x0C9 flags=0x800).
	if flags&(0x00000200|0x04000000) != 0 {
		return 0, false
	}
	out := (flags &^ (maskMoving | 0x00200000 | moveFlying | moveRoot)) | knockFlags
	if flags&(moveRoot|pendingRoot) != 0 {
		out |= pendingRoot
	}
	return out, true
}

// knockBackAck validates SMSG_MOVE_KNOCK_BACK (0x0EF) for self and builds the
// exact CMSG_MOVE_KNOCK_BACK_ACK (0x0F0) payload (52 bytes for a 1-byte packed
// GUID: packedGUID + uint32 counter + MovementInfo with fallTime=0 and jump
// fields [wireZ, dirX, dirY, xySpeed]). The ACK is NOT a landing; 0x0C9/0x0CA
// waits for real ground or deep-water contact.
func knockBackAck(request []byte, self uint64, flags, clock uint32, pos [4]float32) ([]byte, impulse, uint32, bool) {
	guid, v, ok := parseKnockImpulseRaw(request)
	if !ok || guid != self || self == 0 || !validateKnockImpulse(v) {
		return nil, impulse{}, 0, false
	}
	ackFlags, ok := knockBackAckFlags(flags)
	if !ok {
		return nil, impulse{}, 0, false
	}
	for _, coord := range pos {
		if math.IsNaN(float64(coord)) || math.IsInf(float64(coord), 0) {
			return nil, impulse{}, 0, false
		}
	}
	move := movementPayloadWithFall(self, ackFlags, clock, pos, 0, v.wireZ, v.x, v.y, v.xy)
	return insertMovementCounter(self, v.counter, move), v, ackFlags, true
}

func (b *bridge) hasPendingKnock() bool {
	b.mu.Lock()
	pending := b.knockBack != nil
	b.mu.Unlock()
	return pending
}

// Caller holds b.mu. Handles generic SMSG_MOVE_KNOCK_BACK (0x0EF) for self,
// queuing CMSG_MOVE_KNOCK_BACK_ACK (0x0F0) FIFO on b.ackTail and recording
// the impulse for FollowPath adoption via adoptKnockFall.
func (b *bridge) handleKnockBack(payload []byte, self uint64) {
	if b.knockTestOwned {
		return
	}
	guid, v, ok := parseKnockImpulseRaw(payload)
	if !ok || guid != self || self == 0 || !validateKnockImpulse(v) ||
		(!b.positioned && !b.pathActive) || b.transferPending ||
		b.transportUnresolved || b.clientControlDisabled ||
		time.Now().Before(b.chargingUntil) {
		return
	}
	for _, coord := range b.position {
		if math.IsNaN(float64(coord)) || math.IsInf(float64(coord), 0) {
			return
		}
	}
	inFlags := b.moveFlags
	if b.rooted {
		inFlags |= moveRoot
	}
	ackFlags, ok := knockBackAckFlags(inFlags)
	if !ok {
		return
	}
	b.rooted = false
	b.rootSupport = nil
	b.moveFlags = ackFlags
	b.ackFall = fallSnapshot{ms: 0, z: v.wireZ, x: v.x, y: v.y, xy: v.xy, valid: true}
	b.ackFallHasStartClock = false
	b.flightRevoke = nil
	if b.session == nil {
		return
	}
	prev, done, epoch := b.ackTail, make(chan struct{}), b.motionEpoch
	b.ackTail = done
	kb := &knockState{
		epoch:   epoch,
		done:    done,
		impulse: v,
		flags:   ackFlags,
	}
	b.knockBack = kb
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
		stale := epoch != b.motionEpoch || (!b.positioned && !b.pathActive) || b.rooted ||
			b.transferPending || b.transportUnresolved || b.clientControlDisabled ||
			time.Now().Before(b.chargingUntil) || (b.moveFlags&^pendingRoot) != (ackFlags&^pendingRoot)
		b.mu.Unlock()
		if stale {
			return
		}
		ack, _, _, ok := knockBackAck(reqCopy, guid, ackFlags, clock.ClientTimeMs, p)
		if !ok {
			return
		}
		if _, err = b.session.SendPacket(ctx, &mod.SendPacketRequest{Opcode: knockBackAckOpcode, Payload: ack}); err != nil {
			return
		}
		b.mu.Lock()
		if b.knockBack == kb && epoch == b.motionEpoch {
			kb.sent = true
			kb.startClock = clock.ClientTimeMs
			kb.started = time.Now()
			if b.ackFall.valid {
				b.ackFallStartClock = clock.ClientTimeMs
				b.ackFallHasStartClock = true
			}
		}
		b.mu.Unlock()
	}()
}

// Caller holds b.action and must NOT hold b.mu.
// Waits for any in-flight 0x0F0 ACK and transfers the real parabolic knockback
// impulse cleanly into FollowPath's action-owned fall state.
func (b *bridge) adoptKnockFall(ctx context.Context) error {
	b.mu.Lock()
	kb := b.knockBack
	b.mu.Unlock()
	if kb == nil {
		return nil
	}
	if kb.done != nil {
		select {
		case <-kb.done:
		case <-ctx.Done():
			return ctx.Err()
		}
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.knockBack != kb {
		return nil
	}
	b.knockBack = nil
	if !kb.sent || kb.epoch != b.motionEpoch || b.rooted ||
		b.transferPending || b.transportUnresolved || b.clientControlDisabled ||
		b.moveFlags&moveFalling == 0 {
		return nil
	}
	b.pathSwimming = false
	b.pathFalling = true
	b.fallEpoch = b.motionEpoch
	b.pathKnock = true
	b.knockFlags = (kb.flags &^ pendingRoot) | (b.moveFlags & pendingRoot)
	b.fallStart = kb.started
	b.fallLastStep = kb.started
	b.fallDeadline = kb.started
	b.fallNextSend = kb.started.Add(fallHeartbeatCadence)
	b.fallClientStart = kb.startClock
	b.fallClientElapsed = 0
	b.fallStepCount = 1
	b.fallLastSeq = b.sequence
	b.fallZSpeed0 = kb.impulse.wireZ
	b.fallZSpeed = kb.impulse.wireZ
	b.fallCos = kb.impulse.x
	b.fallSin = kb.impulse.y
	b.fallXY = kb.impulse.xy
	return nil
}
