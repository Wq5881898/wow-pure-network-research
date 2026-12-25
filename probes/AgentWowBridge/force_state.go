package main

import (
	"context"
	"encoding/binary"
	"math"
	"time"

	mod "github.com/agent-wow/agent-wow/pkg/modules/v1"
	"google.golang.org/protobuf/types/known/emptypb"
)

// Server -> Client forced speed change opcodes (AzerothCore Opcodes.h & Unit.cpp:11336-11342).
type speedOpcodeSpec struct {
	ackOp        uint32
	hasExtraByte bool // Only SMSG_FORCE_RUN_SPEED_CHANGE (0x0E2) has the WotLK 2.1.0 uint8(0) byte.
	field        string
	minSpeed     float32
	maxSpeed     float32
}

var forceSpeedSpecs = map[uint32]speedOpcodeSpec{
	0x0e2: {ackOp: 0x0e3, hasExtraByte: true, field: "run", minSpeed: 0.1, maxSpeed: 30.0},
	0x0e4: {ackOp: 0x0e5, hasExtraByte: false, field: "run_back", minSpeed: 0.1, maxSpeed: 30.0},
	0x0e6: {ackOp: 0x0e7, hasExtraByte: false, field: "swim", minSpeed: 0.1, maxSpeed: 30.0},
	0x2da: {ackOp: 0x2db, hasExtraByte: false, field: "walk", minSpeed: 0.1, maxSpeed: 30.0},
	0x2dc: {ackOp: 0x2dd, hasExtraByte: false, field: "swim_back", minSpeed: 0.1, maxSpeed: 30.0},
	0x2de: {ackOp: 0x2df, hasExtraByte: false, field: "turn_rate", minSpeed: 0.1, maxSpeed: 30.0},
	0x381: {ackOp: 0x382, hasExtraByte: false, field: "flight", minSpeed: 0.1, maxSpeed: 60.0},
	0x383: {ackOp: 0x384, hasExtraByte: false, field: "flight_back", minSpeed: 0.1, maxSpeed: 60.0},
	0x45c: {ackOp: 0x45d, hasExtraByte: false, field: "pitch_rate", minSpeed: 0.1, maxSpeed: 30.0},
}

func readPackedGUID(payload []byte) (uint64, int, bool) {
	if len(payload) < 1 {
		return 0, 0, false
	}
	mask := payload[0]
	offset := 1
	var guid uint64
	for i := 0; i < 8; i++ {
		if mask&(1<<i) != 0 {
			if offset >= len(payload) {
				return 0, 0, false
			}
			guid |= uint64(payload[offset]) << (8 * i)
			offset++
		}
	}
	return guid, offset, true
}

func appendPackedGUID(out []byte, guid uint64) []byte {
	mask := byte(0)
	raw := make([]byte, 0, 8)
	for i := 0; i < 8; i++ {
		if v := byte(guid >> (8 * i)); v != 0 {
			mask |= 1 << i
			raw = append(raw, v)
		}
	}
	out = append(out, mask)
	return append(out, raw...)
}

func parseForceSpeedChange(payload []byte, hasExtraByte bool) (uint64, uint32, float32, bool) {
	guid, off, ok := readPackedGUID(payload)
	if !ok {
		return 0, 0, 0, false
	}
	extra := 0
	if hasExtraByte {
		extra = 1
	}
	if off+4+extra+4 > len(payload) {
		return 0, 0, 0, false
	}
	counter := binary.LittleEndian.Uint32(payload[off : off+4])
	speed := math.Float32frombits(binary.LittleEndian.Uint32(payload[off+4+extra : off+8+extra]))
	if math.IsNaN(float64(speed)) || math.IsInf(float64(speed), 0) || speed <= 0 {
		return 0, 0, 0, false
	}
	return guid, counter, speed, true
}

// UnitDefines.h:383-408. Root excludes movement, not walking mode or swimming.
const (
	moveRoot = 0x00000800
	moveFalling = 0x00001000
	maskMoving = 0x0f | 0xc0 | 0x3000 | 0x00c00000 | 0x04000000
)

type fallSnapshot struct {
	ms uint32
	z, x, y, xy float32
	valid bool
}

type rootOrder struct {
	apply bool
	counter uint32
}

// Called under action. Publish coordinates and the corresponding velocity together,
// synchronizing live MOVEMENTFLAG_PENDING_ROOT from b.moveFlags so mid-air 0x0E8/0x0EA
// updates are never overwritten by FollowPath steps.
func (b *bridge) publishAirborneFlags(p [4]float32, flags, elapsed uint32, startSeq uint64) (uint32, bool) {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.rooted || b.transferPending || b.clientControlDisabled || b.knockBack != nil || b.serverPositionSeq > startSeq || time.Now().Before(b.chargingUntil) {
		return 0, false
	}
	if flags&moveFalling != 0 {
		flags = (flags &^ pendingRoot) | (b.moveFlags & pendingRoot)
	}
	b.position, b.moveFlags = p, flags
	// Asq #3395 / #3397 / #3402: a vertical jump retains the launch
	// coefficient in MovementInfo even on the descending half of the arc.
	z := b.fallZSpeed
	if b.fallZSpeed0 < 0 && b.fallXY == 0 {
		z = b.fallZSpeed0
	}
	if !b.ackFallHasStartClock && b.pathKnock && b.fallStepCount > 0 {
		b.ackFallStartClock = b.fallClientStart
		b.ackFallHasStartClock = true
	}
	b.ackFall = fallSnapshot{elapsed, z, b.fallCos, b.fallSin, b.fallXY, true}
	return flags, true
}

func (b *bridge) publishAirborne(p [4]float32, flags, elapsed uint32, startSeq uint64) bool {
	_, ok := b.publishAirborneFlags(p, flags, elapsed, startSeq)
	return ok
}

// SMSG_FORCE_MOVE_ROOT (0x0E8) / SMSG_FORCE_MOVE_UNROOT (0x0EA): Unit.cpp:14532
// PackedGUID + uint32 counter.
func parseForceRoot(payload []byte) (uint64, uint32, bool) {
	guid, off, ok := readPackedGUID(payload)
	if !ok || off+4 != len(payload) {
		return 0, 0, false
	}
	counter := binary.LittleEndian.Uint32(payload[off : off+4])
	return guid, counter, true
}

func insertMovementCounter(guid uint64, counter uint32, move []byte) []byte {
	prefix := appendPackedGUID(nil, guid)
	return append(binary.LittleEndian.AppendUint32(prefix, counter), move[len(prefix):]...)
}

// Rooted stationary dry ground only. The terrain reader runs in Python;
// crossing a map, spline, control or position boundary invalidates its proof.
type rootContact struct {
	sequence, epoch uint64
	mapID uint32
	pos [4]float32
	checked time.Time
	floor float32
	vertical bool
}

// Caller holds mu. No static terrain confirmation on transports, in liquids,
// during a movement action, or while another controller owns the player.
func (b *bridge) rootEligible() bool {
	return b.rooted && b.rootSeq != 0 && b.positioned && b.moveFlags == moveRoot &&
		!b.clientControlDisabled && !b.transferPending && !time.Now().Before(b.chargingUntil)
}

func (b *bridge) confirmRootContact(seq uint64, mapID uint32, xyz [3]float32, floor float32, vertical bool) {
	b.rootSupport = nil
	if !b.rootEligible() || seq != b.rootSeq || mapID != b.currentMapID {return}
	drop:=b.position[2]-floor
	if vertical {
		if !(drop>.5 && drop<3.5) {return}
	} else if !(math.Abs(float64(drop)) <= .005) {return}
	for i, v := range xyz {
		if !(math.Abs(float64(v-b.position[i])) < .001) { return }
	}
	b.rootSupport = &rootContact{seq, b.motionEpoch, mapID, b.position, time.Now(),floor,vertical}
}

func (b *bridge) validContact(c *rootContact) bool {
	return c != nil && c.epoch == b.motionEpoch && c.sequence == b.rootSeq &&
		c.mapID == b.currentMapID && c.pos == b.position && b.positioned &&
		!b.clientControlDisabled && !b.transferPending && !time.Now().Before(b.chargingUntil) &&
		time.Since(c.checked) <= 1500*time.Millisecond
}

// MovementHandler.cpp:676-680,986-989. Reuse the same MovementInfo writer as FollowPath.
func (b *bridge) enqueueMovementAck(op uint32, guid uint64, counter uint32, speed *float32) {
	if b.session == nil || b.transferPending || b.transportUnresolved || b.clientControlDisabled { return }
	prev, done, epoch := b.ackTail, make(chan struct{}), b.motionEpoch
	b.ackTail = done
	// Preserve the ordered root state, including speed changes queued between root and unroot.
	transition := b.moveFlags
	var contact *rootContact
	if op == 0xeb && transition == 0 && b.validContact(b.rootSupport) && !b.rootSupport.vertical {
		contact = b.rootSupport
	}
	deadline := time.Now().Add(3*time.Second)
	go func() {
		defer close(done)
		if prev != nil { <-prev }
		// Serialize a paired release/contact with path starts. Never wait
		// behind an active movement or take action while holding mu.
		if contact != nil {
			if b.action.TryLock() { defer b.action.Unlock() } else { contact = nil }
		}
		ctx, cancel := context.WithDeadline(context.Background(), deadline)
		defer cancel()
		if ctx.Err()!=nil { return }
		clock, err := b.session.GetClock(ctx, &emptypb.Empty{})
		if err != nil { return }
		b.mu.Lock()
		p, flags, pitch, fall := b.position, b.moveFlags, b.movePitch, b.ackFall
		fallStartClk, fallHasStart := b.ackFallStartClock, b.ackFallHasStartClock
		stale := epoch != b.motionEpoch || b.transferPending || b.clientControlDisabled || time.Now().Before(b.chargingUntil)
		grounded := b.validContact(contact) && !b.rooted && flags == transition
		b.mu.Unlock()
		if stale { return }
		if transition&pendingRoot != 0 && flags&moveFalling == 0 && flags&moveRoot != 0 {
			// Landed before 0x0E9 sent: pendingRoot already materialized into moveRoot.
		} else if flags&(moveRoot|pendingRoot) != transition&(moveRoot|pendingRoot) || transition&(moveRoot|pendingRoot) != 0 {
			flags = transition
		}
		if flags&(0x00000200|0x04000000) != 0 { return } // No transport/spline data in this writer.
		if flags&moveFalling == 0 {
			// #3414: on the ground the preceding landing time survives,
			// but no jump tail is present. Never inherit an unfinished fall.
			if fall.valid { fall = fallSnapshot{} }
		} else if !fall.valid {
			return
		} else if fallHasStart {
			if dt := clock.ClientTimeMs - fallStartClk; dt <= math.MaxInt32 {
				fall.ms = dt
			}
		}
		// Asq #1792 and #1795: release and immediate contact share a clock.
		// Without positive contact evidence do not infer a landing.
		if grounded {
			flags |= moveFalling
			fall = fallSnapshot{x:float32(math.Cos(float64(p[3]))), y:float32(math.Sin(float64(p[3]))), valid:true}
		}
		if flags&(moveSwimming|moveFlying) == 0 || flags&moveRoot != 0 {
			pitch = 0
		}
		move := movementPayloadWithPitch(guid, flags, clock.ClientTimeMs, p, pitch, fall.ms, fall.z, fall.x, fall.y, fall.xy)
		payload := insertMovementCounter(guid, counter, move)
		if speed != nil { payload = binary.LittleEndian.AppendUint32(payload, math.Float32bits(*speed)) }
		if _, err = b.session.SendPacket(ctx, &mod.SendPacketRequest{Opcode: op, Payload: payload}); err != nil || !grounded { return }
		b.mu.Lock()
		stillGrounded := b.validContact(contact) && !b.rooted && b.moveFlags == transition
		b.mu.Unlock()
		if stillGrounded {
			_, _ = b.session.SendPacket(ctx, &mod.SendPacketRequest{Opcode: 0xc9, Payload: movementPayload(guid,transition,clock.ClientTimeMs,p)})
		}
	}()
}

// SMSG_TIME_SYNC_REQ (0x390): uint32 counter -> CMSG_TIME_SYNC_RESP (0x391): uint32 counter + uint32 clientTimeMs.
func parseTimeSyncReq(payload []byte) (uint32, bool) {
	if len(payload) < 4 {
		return 0, false
	}
	return binary.LittleEndian.Uint32(payload[0:4]), true
}

func timeSyncRespPayload(counter, clientTimeMs uint32) []byte {
	out := make([]byte, 0, 8)
	out = binary.LittleEndian.AppendUint32(out, counter)
	out = binary.LittleEndian.AppendUint32(out, clientTimeMs)
	return out
}

// Server -> Client MSG_MOVE_TELEPORT_ACK (0x0C7): Player.cpp:1345-1348
// PackedGUID + uint32 counter + MovementInfo (flags:u32, flags2:u16, time:u32, x,y,z,o:4*f32, ...).
func parseTeleportPacket(payload []byte) (uint64, uint32, uint32, [4]float32, bool) {
	var pos [4]float32
	guid, off, ok := readPackedGUID(payload)
	if !ok || off+4+4+2+4+16 > len(payload) {
		return 0, 0, 0, pos, false
	}
	counter := binary.LittleEndian.Uint32(payload[off : off+4])
	off += 4
	flags := binary.LittleEndian.Uint32(payload[off : off+4])
	off += 4 + 2 + 4 // flags2(2) + time(4)
	for i := 0; i < 4; i++ {
		v := math.Float32frombits(binary.LittleEndian.Uint32(payload[off+i*4 : off+i*4+4]))
		if math.IsNaN(float64(v)) || math.IsInf(float64(v), 0) {
			return 0, 0, 0, pos, false
		}
		pos[i] = v
	}
	return guid, counter, flags, pos, true
}

// Client -> Server MSG_MOVE_TELEPORT_ACK (0x0C7): MovementHandler.cpp:278-282
// The handler calls the unused word flags, but the client echoes the order
// counter (Player.cpp:1347; Asq P2 #1985/1987 and #4289/4290).
func teleportAckPayload(guid uint64, counter, clock uint32) []byte {
	out := appendPackedGUID(nil, guid)
	out = binary.LittleEndian.AppendUint32(out, counter)
	out = binary.LittleEndian.AppendUint32(out, clock)
	return out
}

func (b *bridge) currentMoveSpeed(run, swim bool) float64 {
	b.mu.Lock()
	defer b.mu.Unlock()
	if swim {
		if b.swimSpeed >= 0.1 && b.swimSpeed <= 30.0 {
			return float64(b.swimSpeed)
		}
		return 4.722222
	}
	if run {
		if b.runSpeed >= 0.1 && b.runSpeed <= 30.0 {
			return float64(b.runSpeed)
		}
		return 7.0
	}
	if b.walkSpeed >= 0.1 && b.walkSpeed <= 30.0 {
		return float64(b.walkSpeed)
	}
	return 2.5
}

// currentTurnRate returns the active MOVE_TURN_RATE (rad/s) matching AzerothCore
// Unit::GetSpeed(MOVE_TURN_RATE) (Unit.cpp:99, default 3.141594f).
func (b *bridge) currentTurnRate() float64 {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.turnRate >= 0.1 && b.turnRate <= 30.0 {
		return float64(b.turnRate)
	}
	return defaultTurnRate
}

// currentBackwardSpeed returns the active backward movement speed matching
// AzerothCore MovementInfo::GetSpeedType (Object.cpp:998-1020) and Unit.cpp:92-103.
func (b *bridge) currentBackwardSpeed(run, swim bool) float64 {
	b.mu.Lock()
	defer b.mu.Unlock()
	if swim {
		if b.swimBackSpeed >= 0.1 && b.swimBackSpeed <= 30.0 {
			return float64(b.swimBackSpeed)
		}
		return defaultSwimBackSpeed
	}
	if !run {
		if b.walkSpeed >= 0.1 && b.walkSpeed <= 30.0 {
			return float64(b.walkSpeed)
		}
		return 2.5
	}
	if b.runBackSpeed >= 0.1 && b.runBackSpeed <= 30.0 {
		return float64(b.runBackSpeed)
	}
	return defaultRunBackSpeed
}

func (b *bridge) isRooted() bool {
	b.mu.Lock()
	r := b.rooted
	b.mu.Unlock()
	return r
}

func (b *bridge) isCharging() bool {
	b.mu.Lock()
	c := !b.chargingUntil.IsZero() && time.Now().Before(b.chargingUntil)
	b.mu.Unlock()
	return c
}

func (b *bridge) isClientControlDisabled() bool {
	b.mu.Lock()
	d := b.clientControlDisabled
	b.mu.Unlock()
	return d
}

func (b *bridge) isTransferPending() bool {
	b.mu.Lock()
	t := b.transferPending || b.transportUnresolved
	b.mu.Unlock()
	return t
}

func (b *bridge) isMovementBlocked() bool {
	b.mu.Lock()
	blocked := b.rooted || b.clientControlDisabled || b.transferPending || b.transportUnresolved || b.moveFlags&0x200!=0 || (!b.chargingUntil.IsZero() && time.Now().Before(b.chargingUntil))
	b.mu.Unlock()
	return blocked
}

// SMSG_CLIENT_CONTROL_UPDATE (0x159): Player.cpp:12943-12946
// PackedGUID + uint8 allowMove (0 = server took control, 1 = client control restored).
func parseClientControlUpdate(payload []byte) (uint64, bool, bool) {
	guid, off, ok := readPackedGUID(payload)
	if !ok || off+1 > len(payload) {
		return 0, false, false
	}
	return guid, payload[off] != 0, true
}

// SMSG_TRANSFER_PENDING (0x03F): Player.cpp:1561-1565
// uint32 mapid (+ optional uint32 transportEntry + uint32 origMapId when on transport).
func parseTransferPending(payload []byte) (uint32, bool) {
	if len(payload) != 4 && len(payload) != 12 {
		return 0, false
	}
	return binary.LittleEndian.Uint32(payload[0:4]), true
}

// SMSG_NEW_WORLD (0x03E): Player.cpp:1581-1589
// uint32 mapid + float x, y, z, orientation (20 bytes total).
func parseNewWorld(payload []byte) (uint32, [4]float32, bool) {
	var pos [4]float32
	if len(payload) != 20 {
		return 0, pos, false
	}
	mapID := binary.LittleEndian.Uint32(payload[0:4])
	for i := 0; i < 4; i++ {
		v := math.Float32frombits(binary.LittleEndian.Uint32(payload[4+i*4 : 8+i*4]))
		if math.IsNaN(float64(v)) || math.IsInf(float64(v), 0) {
			return 0, pos, false
		}
		pos[i] = v
	}
	return mapID, pos, true
}

// parseSelfMonsterMove decodes SMSG_MONSTER_MOVE (0x0DD) per MovementPacketBuilder.cpp:44-157
// and MoveSplineFlag.h:40-71. Returns (guid, destXYZ, facingAngle, hasFacing, durationMs, ok).
func parseSelfMonsterMove(payload []byte) (uint64, [3]float32, float32, bool, uint32, bool) {
	var dest [3]float32
	guid, off, ok := readPackedGUID(payload)
	if !ok || off+1+12+4+1 > len(payload) {
		return 0, dest, 0, false, 0, false
	}
	off++ // unk toggle byte
	var start [3]float32
	for i := 0; i < 3; i++ {
		start[i] = math.Float32frombits(binary.LittleEndian.Uint32(payload[off+i*4 : off+i*4+4]))
	}
	off += 12
	off += 4 // splineId
	moveType := payload[off]
	off++
	if moveType == 1 { // MonsterMoveStop: start itself is the stop position
		for _, v := range start {
			if math.IsNaN(float64(v)) || math.IsInf(float64(v), 0) {
				return 0, dest, 0, false, 0, false
			}
		}
		return guid, start, 0, false, 0, true
	}
	var faceAngle float32
	hasFace := false
	switch moveType {
	case 0: // MonsterMoveNormal
	case 2: // MonsterMoveFacingSpot (3 floats)
		if off+12 > len(payload) {
			return 0, dest, 0, false, 0, false
		}
		fx := math.Float32frombits(binary.LittleEndian.Uint32(payload[off : off+4]))
		fy := math.Float32frombits(binary.LittleEndian.Uint32(payload[off+4 : off+8]))
		off += 12
		faceAngle = float32(math.Atan2(float64(fy-start[1]), float64(fx-start[0])))
		if faceAngle < 0 {
			faceAngle += 2 * math.Pi
		}
		hasFace = true
	case 3: // MonsterMoveFacingTarget (uint64 guid)
		if off+8 > len(payload) {
			return 0, dest, 0, false, 0, false
		}
		off += 8
	case 4: // MonsterMoveFacingAngle (float32)
		if off+4 > len(payload) {
			return 0, dest, 0, false, 0, false
		}
		faceAngle = math.Float32frombits(binary.LittleEndian.Uint32(payload[off : off+4]))
		off += 4
		hasFace = true
	default:
		return 0, dest, 0, false, 0, false
	}

	if off+4 > len(payload) {
		return 0, dest, 0, false, 0, false
	}
	splineFlags := binary.LittleEndian.Uint32(payload[off : off+4])
	off += 4

	// Exact MoveSplineFlag.h:42-71 bitmasks
	const (
		splineFlagParabolic  = 0x00000800
		splineFlagFlying     = 0x00002000
		splineFlagCatmullrom = 0x00040000
		splineFlagCyclic     = 0x00080000
		splineFlagAnimation  = 0x00200000
	)
	if splineFlags&splineFlagAnimation != 0 {
		if off+5 > len(payload) {
			return 0, dest, 0, false, 0, false
		}
		off += 5 // uint8 animId + int32 effect_start_time
	}
	if off+4 > len(payload) {
		return 0, dest, 0, false, 0, false
	}
	durationMs := binary.LittleEndian.Uint32(payload[off : off+4])
	off += 4
	if splineFlags&splineFlagParabolic != 0 {
		if off+8 > len(payload) {
			return 0, dest, 0, false, 0, false
		}
		off += 8 // float vertical_acceleration + int32 effect_start_time
	}
	if off+4 > len(payload) {
		return 0, dest, 0, false, 0, false
	}
	count := binary.LittleEndian.Uint32(payload[off : off+4])
	off += 4
	if count == 0 || count > 256 {
		return 0, dest, 0, false, 0, false
	}
	if splineFlags&(splineFlagFlying|splineFlagCatmullrom) != 0 {
		// WriteCatmullRomPath: count full Vector3s, LAST point is destination.
		// MovementPacketBuilder.cpp:118-131: non-flying cyclic appends a trailing Vector3::zero().
		need := int(count) * 12
		if off+need > len(payload) {
			return 0, dest, 0, false, 0, false
		}
		lastIdx := int(count) - 1
		if splineFlags&splineFlagCyclic != 0 && splineFlags&splineFlagFlying == 0 && count >= 2 {
			lastIdx = int(count) - 2
		}
		lastOff := off + lastIdx*12
		for i := 0; i < 3; i++ {
			dest[i] = math.Float32frombits(binary.LittleEndian.Uint32(payload[lastOff+i*4 : lastOff+i*4+4]))
		}
	} else {
		// WriteLinearPath: FIRST Vector3 immediately after count is destination!
		if off+12 > len(payload) {
			return 0, dest, 0, false, 0, false
		}
		for i := 0; i < 3; i++ {
			dest[i] = math.Float32frombits(binary.LittleEndian.Uint32(payload[off+i*4 : off+i*4+4]))
		}
	}
	for _, v := range dest {
		if math.IsNaN(float64(v)) || math.IsInf(float64(v), 0) {
			return 0, dest, 0, false, 0, false
		}
	}
	if !hasFace {
		dx, dy := float64(dest[0]-start[0]), float64(dest[1]-start[1])
		if math.Hypot(dx, dy) > 0.01 {
			faceAngle = float32(math.Atan2(dy, dx))
			if faceAngle < 0 {
				faceAngle += 2 * math.Pi
			}
			hasFace = true
		}
	}
	return guid, dest, faceAngle, hasFace, durationMs, true
}

func (b *bridge) teleportedSince(seq uint64) ([4]float32, bool) {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.serverPositionValid && b.serverPositionSeq > seq {
		return b.serverPosition, true
	}
	return [4]float32{}, false
}

// handleForcedMovementPacket processes server-initiated P0 movement control packets
// inside OnPacket (caller MUST hold b.mu).
func (b *bridge) handleForcedMovementPacket(opcode uint32, payload []byte, self uint64) {
	// 1. SMSG_TIME_SYNC_REQ (0x390) -> CMSG_TIME_SYNC_RESP (0x391)
	if opcode == 0x390 {
		if counter, ok := parseTimeSyncReq(payload); ok && b.session != nil {
			go func(cnt uint32) {
				ackCtx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
				defer cancel()
				clock, err := b.session.GetClock(ackCtx, &emptypb.Empty{})
				if err != nil {
					return
				}
				_, _ = b.session.SendPacket(ackCtx, &mod.SendPacketRequest{
					Opcode:  0x391,
					Payload: timeSyncRespPayload(cnt, clock.ClientTimeMs),
				})
			}(counter)
		}
		return
	}

	// 2. All 9 SMSG_FORCE_*_SPEED_CHANGE -> CMSG_FORCE_*_SPEED_CHANGE_ACK
	if spec, exists := forceSpeedSpecs[opcode]; exists {
		if guid, counter, speed, ok := parseForceSpeedChange(payload, spec.hasExtraByte); ok && guid == self {
			if speed >= spec.minSpeed && speed <= spec.maxSpeed {
				switch spec.field {
				case "run":
					b.runSpeed = speed
				case "walk":
					b.walkSpeed = speed
				case "swim":
					b.swimSpeed = speed
				case "run_back":
					b.runBackSpeed = speed
				case "swim_back":
					b.swimBackSpeed = speed
				case "turn_rate":
					b.turnRate = speed
				case "flight":
					b.flightSpeed = speed
				}
				b.enqueueMovementAck(spec.ackOp, guid, counter, &speed)
			}
		}
		return
	}

	// 3. SMSG_FORCE_MOVE_ROOT (0x0E8) / SMSG_FORCE_MOVE_UNROOT (0x0EA)
	if opcode == 0x0e8 || opcode == 0x0ea {
		if guid, counter, ok := parseForceRoot(payload); ok && guid == self {
			applyRoot := opcode == 0x0e8
			if !applyRoot && b.session!=nil && b.rootEligible() && b.validContact(b.rootSupport) && b.rootSupport.vertical && b.action.TryLock() {
				b.startVerticalRelease(guid,counter,b.rootSupport)
				return
			}
			if b.verticalOrders != nil {
				// The active vertical integrator must bind the ACK to the actual
				// intermediate height, not the last 25ms sample or destination.
				select {
				case b.verticalOrders <- rootOrder{applyRoot, counter}:
					if applyRoot { b.rootSeq = b.sequence+1; b.rootSupport = nil }
					return
				default:
					b.motionEpoch++ // unexpected overflow: invalidate the arc
				}
			}
			if applyRoot { b.rootSeq = b.sequence+1 }
			b.applyRootOrder(guid, rootOrder{applyRoot, counter})
		}
		return
	}

	// 4. MSG_MOVE_TELEPORT_ACK (0x0C7): near teleport / Blink / GM summon
	if opcode == 0x0c7 {
		if guid, counter, flags, pos, ok := parseTeleportPacket(payload); ok && guid == self {
			b.motionEpoch++
			b.transportUnresolved = false
			b.ackFall = fallSnapshot{}
			b.ackFallHasStartClock = false
			b.flightRevoke = nil
			b.knockBack = nil
			b.moveFlags = flags
			b.movePitch = 0
			if b.rooted { b.moveFlags = (flags &^ (maskMoving | movePendingStop | pendingRoot)) | moveRoot }
			b.position = pos
			b.positioned = true
			b.serverPosition = pos
			b.serverPositionSeq = b.sequence + 1
			b.serverPositionValid = true
			if b.session != nil {
				go func(g uint64, order uint32) {
					ackCtx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
					defer cancel()
					clock, err := b.session.GetClock(ackCtx, &emptypb.Empty{})
					if err != nil {
						return
					}
					_, _ = b.session.SendPacket(ackCtx, &mod.SendPacketRequest{
						Opcode:  0x0c7,
						Payload: teleportAckPayload(g, order, clock.ClientTimeMs),
					})
				}(guid, counter)
			}
		}
		return
	}

	// 5. SMSG_MONSTER_MOVE (0x0DD) targeting self: Warrior Charge / Intercept / Fear / Confuse / Blind server-driven spline.
	// Sync b.position & b.serverPosition to spline destination (or MonsterMoveStop exact pos) and lock FollowPath for durationMs.
	if opcode == 0x0dd {
		if guid, dest, faceAngle, hasFace, durationMs, ok := parseSelfMonsterMove(payload); ok && guid == self {
			b.motionEpoch++
			b.ackFall = fallSnapshot{}
			b.ackFallHasStartClock = false
			b.flightRevoke = nil
			b.knockBack = nil
			b.rootSupport = nil
			b.moveFlags &^= maskMoving | movePendingStop | pendingRoot
			b.movePitch = 0
			pos := b.position
			pos[0], pos[1], pos[2] = dest[0], dest[1], dest[2]
			if hasFace {
				pos[3] = faceAngle
			}
			b.position = pos
			b.positioned = true
			b.serverPosition = pos
			b.serverPositionSeq = b.sequence + 1
			b.serverPositionValid = true
			if durationMs > 0 {
				if durationMs > 10000 {
					durationMs = 10000
				}
				b.chargingUntil = time.Now().Add(time.Duration(durationMs) * time.Millisecond)
			} else {
				b.chargingUntil = time.Time{}
			}
		}
		return
	}

	// 6. SMSG_CLIENT_CONTROL_UPDATE (0x159): Player.cpp:12943-12946, Unit.cpp:14551-14612, MoveSplineInit.cpp:133-165
	// Server disables/restores client movement authority during Fear/Confuse/Blind/Charm/BG lock.
	if opcode == 0x159 {
		if guid, allowMove, ok := parseClientControlUpdate(payload); ok && guid == self {
			b.motionEpoch++
			wasDisabled := b.clientControlDisabled
			b.clientControlDisabled = !allowMove
			// Server stops active spline/movement on control transitions (Unit::StopMoving ->
			// MoveSplineInit::Stop clears FORWARD|BACKWARD|SPLINE_ENABLED). Never retain stale
			// moving/falling/knock/flight flags or a pre-restore Fear/Confuse spline timer,
			// and never overwrite b.position/b.serverPosition synced from 0x0DD.
			b.moveFlags &^= maskMoving | movePendingStop | pendingRoot
			b.movePitch = 0
			b.ackFall = fallSnapshot{}
			b.ackFallHasStartClock = false
			b.flightRevoke = nil
			b.knockBack = nil
			b.rootSupport = nil
			if allowMove && wasDisabled {
				b.chargingUntil = time.Time{}
			}
		}
		return
	}

	// 7. SMSG_TRANSFER_PENDING (0x03F) / SMSG_TRANSFER_ABORTED (0x040) / SMSG_NEW_WORLD (0x03E) -> MSG_MOVE_WORLDPORT_ACK (0x0DC)
	// AzerothCore Player.cpp:1561-1595, MovementHandler.cpp:45-126.
	if opcode == 0x03f {
		if _, ok := parseTransferPending(payload); ok {
			b.motionEpoch++
			b.transferPending = true
			b.pendingTransport = len(payload)==12
		}
		return
	}
	if opcode == 0x040 {
		b.transferPending = false
		b.pendingTransport = false
		return
	}
	if opcode == 0x03e {
		if mapID, pos, ok := parseNewWorld(payload); ok {
			b.motionEpoch++
			b.ackFall = fallSnapshot{}
			b.ackFallHasStartClock = false
			b.currentMapID = mapID
			// Player.cpp:1583-1586. The worldport ACK is empty even when
			// the four floats are local offsets. Never publish them as XYZ.
			b.transportUnresolved = b.pendingTransport
			b.pendingTransport = false
			if b.transportUnresolved {
				b.transportLocal = pos
			} else {
				b.position = pos
				b.serverPosition = pos
				b.transportLocal = [4]float32{}
			}
			b.positioned = !b.transportUnresolved
			b.serverPositionSeq = b.sequence + 1
			b.serverPositionValid = b.positioned
			b.transferPending = false
			b.clientControlDisabled = false
			b.rooted = false
			b.chargingUntil = time.Time{}
			b.moveFlags = 0
			b.movePitch = 0
			b.flightRevoke = nil
			b.knockBack = nil
			b.pathSwimming = false
			b.resetFallState()
			if b.session != nil {
				go func() {
					ackCtx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
					defer cancel()
					// MovementHandler.cpp:45 HandleMoveWorldportAckOpcode takes empty payload.
					_, _ = b.session.SendPacket(ackCtx, &mod.SendPacketRequest{
						Opcode:  0x0dc,
						Payload: []byte{},
					})
				}()
			}
		}
		return
	}

	// 8. SMSG_MOVE_UNSET_CAN_FLY (0x344) while flying horizontally forward -> 56B 0x345 ACK + real gravity fall.
	if opcode == flightDisable {
		b.handleHorizontalFlightRevoke(payload, self)
		return
	}

	// 9. SMSG_MOVE_KNOCK_BACK (0x0EF) -> 52B 0x0F0 ACK + real parabolic fall handoff.
	if opcode == knockBackOpcode {
		b.handleKnockBack(payload, self)
		return
	}
}

// Caller holds mu. The vertical integrator also hands back orders arriving
// during the landing send, so they cannot disappear at the RPC boundary.
// Asq combo #321/#1353 and knock_combo_ref01 #389/#391/#401: rooting while
// FALLING (0x1000) sets MOVEMENTFLAG_PENDING_ROOT (0x100000) instead of
// freezing mid-air, lets the arc complete, and materializes ROOT (0x800) on
// ground/water contact. Grounded root/unroot also clears stale 0x4000 PENDING_STOP.
func (b *bridge) applyRootOrder(guid uint64, order rootOrder) {
	ackOp := uint32(0x0eb)
	if order.apply {
		ackOp = 0x0e9
		if b.moveFlags&moveFalling != 0 && b.ackFall.valid {
			b.rooted = false
			b.moveFlags |= pendingRoot
			if b.knockBack != nil {
				b.knockBack.flags |= pendingRoot
			}
		} else {
			b.rooted = true
			b.moveFlags = (b.moveFlags &^ (maskMoving | movePendingStop | pendingRoot)) | moveRoot
			b.movePitch = 0
			b.ackFall = fallSnapshot{}
			b.ackFallHasStartClock = false
			b.flightRevoke = nil
			b.knockBack = nil
		}
	} else {
		b.rooted = false
		if b.moveFlags&moveFalling != 0 {
			b.moveFlags &^= moveRoot | pendingRoot
			if b.knockBack != nil {
				b.knockBack.flags &^= pendingRoot
			}
		} else {
			b.moveFlags &^= moveRoot | pendingRoot | movePendingStop
		}
	}
	b.enqueueMovementAck(ackOp, guid, order.counter, nil)
	b.rootSupport = nil
}
