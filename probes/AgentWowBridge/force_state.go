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

// CMSG_FORCE_*_SPEED_CHANGE_ACK: MovementHandler.cpp:676-680
// PackedGUID + uint32 counter + MovementInfo (preserving live moveFlags!) + float32 newspeed.
func forceSpeedAckPayload(guid uint64, counter, flags, clock uint32, p [4]float32, speed float32) []byte {
	out := appendPackedGUID(nil, guid)
	out = binary.LittleEndian.AppendUint32(out, counter)
	out = binary.LittleEndian.AppendUint32(out, flags)
	out = binary.LittleEndian.AppendUint16(out, 0) // flags2
	out = binary.LittleEndian.AppendUint32(out, clock)
	for _, v := range p {
		out = binary.LittleEndian.AppendUint32(out, math.Float32bits(v))
	}
	if flags&(0x00200000|0x02000000) != 0 {
		out = binary.LittleEndian.AppendUint32(out, 0) // pitch required when swimming/flying
	}
	out = binary.LittleEndian.AppendUint32(out, 0) // fallTime
	out = binary.LittleEndian.AppendUint32(out, math.Float32bits(speed))
	return out
}

// SMSG_FORCE_MOVE_ROOT (0x0E8) / SMSG_FORCE_MOVE_UNROOT (0x0EA): Unit.cpp:14532
// PackedGUID + uint32 counter.
func parseForceRoot(payload []byte) (uint64, uint32, bool) {
	guid, off, ok := readPackedGUID(payload)
	if !ok || off+4 > len(payload) {
		return 0, 0, false
	}
	counter := binary.LittleEndian.Uint32(payload[off : off+4])
	return guid, counter, true
}

// CMSG_FORCE_MOVE_ROOT_ACK (0x0E9) / CMSG_FORCE_MOVE_UNROOT_ACK (0x0EB): MovementHandler.cpp:986-989
// PackedGUID + uint32 counter + MovementInfo.
func forceRootAckPayload(guid uint64, counter, flags, clock uint32, p [4]float32) []byte {
	out := appendPackedGUID(nil, guid)
	out = binary.LittleEndian.AppendUint32(out, counter)
	out = binary.LittleEndian.AppendUint32(out, flags)
	out = binary.LittleEndian.AppendUint16(out, 0) // flags2
	out = binary.LittleEndian.AppendUint32(out, clock)
	for _, v := range p {
		out = binary.LittleEndian.AppendUint32(out, math.Float32bits(v))
	}
	if flags&(0x00200000|0x02000000) != 0 {
		out = binary.LittleEndian.AppendUint32(out, 0) // pitch
	}
	out = binary.LittleEndian.AppendUint32(out, 0) // fallTime
	return out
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
// PackedGUID + uint32 flags + uint32 time.
func teleportAckPayload(guid uint64, flags, clock uint32) []byte {
	out := appendPackedGUID(nil, guid)
	out = binary.LittleEndian.AppendUint32(out, flags)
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
	t := b.transferPending
	b.mu.Unlock()
	return t
}

func (b *bridge) isMovementBlocked() bool {
	b.mu.Lock()
	blocked := b.rooted || b.clientControlDisabled || b.transferPending || (!b.chargingUntil.IsZero() && time.Now().Before(b.chargingUntil))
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
	if len(payload) < 4 {
		return 0, false
	}
	return binary.LittleEndian.Uint32(payload[0:4]), true
}

// SMSG_NEW_WORLD (0x03E): Player.cpp:1581-1589
// uint32 mapid + float x, y, z, orientation (20 bytes total).
func parseNewWorld(payload []byte) (uint32, [4]float32, bool) {
	var pos [4]float32
	if len(payload) < 20 {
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
		need := int(count) * 12
		if off+need > len(payload) {
			return 0, dest, 0, false, 0, false
		}
		lastOff := off + (int(count)-1)*12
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
				case "flight":
					b.flightSpeed = speed
				}
				// b.position & b.moveFlags are kept live by FollowPath; preserving active flags
				// (e.g. MOVEMENTFLAG_FORWARD) prevents sliding-feet animation glitches on speed change.
				pos := b.position
				liveFlags := b.moveFlags &^ 0x00001000 // never include FALLING without jump struct
				if b.session != nil {
					go func(ackOp uint32, g uint64, cnt, fl uint32, sp float32, pt [4]float32) {
						ackCtx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
						defer cancel()
						clock, err := b.session.GetClock(ackCtx, &emptypb.Empty{})
						if err != nil {
							return
						}
						_, _ = b.session.SendPacket(ackCtx, &mod.SendPacketRequest{
							Opcode:  ackOp,
							Payload: forceSpeedAckPayload(g, cnt, fl, clock.ClientTimeMs, pt, sp),
						})
					}(spec.ackOp, guid, counter, liveFlags, speed, pos)
				}
			}
		}
		return
	}

	// 3. SMSG_FORCE_MOVE_ROOT (0x0E8) / SMSG_FORCE_MOVE_UNROOT (0x0EA)
	if opcode == 0x0e8 || opcode == 0x0ea {
		if guid, counter, ok := parseForceRoot(payload); ok && guid == self {
			applyRoot := opcode == 0x0e8
			b.rooted = applyRoot
			ackOp := uint32(0x0eb)
			ackFlags := uint32(0)
			if applyRoot {
				ackOp = 0x0e9
				ackFlags = 0x00000800 // MOVEMENTFLAG_ROOT
			}
			// b.position is kept live every 25ms by FollowPath; never fall back to stale login serverPosition!
			pos := b.position
			if b.session != nil {
				go func(op uint32, g uint64, cnt, fl uint32, pt [4]float32) {
					ackCtx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
					defer cancel()
					clock, err := b.session.GetClock(ackCtx, &emptypb.Empty{})
					if err != nil {
						return
					}
					_, _ = b.session.SendPacket(ackCtx, &mod.SendPacketRequest{
						Opcode:  op,
						Payload: forceRootAckPayload(g, cnt, fl, clock.ClientTimeMs, pt),
					})
				}(ackOp, guid, counter, ackFlags, pos)
			}
		}
		return
	}

	// 4. MSG_MOVE_TELEPORT_ACK (0x0C7): near teleport / Blink / GM summon
	if opcode == 0x0c7 {
		if guid, _, flags, pos, ok := parseTeleportPacket(payload); ok && guid == self {
			b.position = pos
			b.positioned = true
			b.serverPosition = pos
			b.serverPositionSeq = b.sequence + 1
			b.serverPositionValid = true
			if b.session != nil {
				go func(g uint64, fl uint32) {
					ackCtx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
					defer cancel()
					clock, err := b.session.GetClock(ackCtx, &emptypb.Empty{})
					if err != nil {
						return
					}
					_, _ = b.session.SendPacket(ackCtx, &mod.SendPacketRequest{
						Opcode:  0x0c7,
						Payload: teleportAckPayload(g, fl, clock.ClientTimeMs),
					})
				}(guid, flags)
			}
		}
		return
	}

	// 5. SMSG_MONSTER_MOVE (0x0DD) targeting self: Warrior Charge / Intercept / server-driven spline.
	// Sync b.position & b.serverPosition to spline destination and lock FollowPath for durationMs.
	if opcode == 0x0dd {
		if guid, dest, faceAngle, hasFace, durationMs, ok := parseSelfMonsterMove(payload); ok && guid == self {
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

	// 6. SMSG_CLIENT_CONTROL_UPDATE (0x159): Player.cpp:12943-12946, Unit.cpp:14577,14609
	// Server disables/restores client movement authority during Fear/Confuse/Charm/BG lock.
	if opcode == 0x159 {
		if guid, allowMove, ok := parseClientControlUpdate(payload); ok && guid == self {
			b.clientControlDisabled = !allowMove
		}
		return
	}

	// 7. SMSG_TRANSFER_PENDING (0x03F) / SMSG_TRANSFER_ABORTED (0x040) / SMSG_NEW_WORLD (0x03E) -> MSG_MOVE_WORLDPORT_ACK (0x0DC)
	// AzerothCore Player.cpp:1561-1595, MovementHandler.cpp:45-126.
	if opcode == 0x03f {
		if _, ok := parseTransferPending(payload); ok {
			b.transferPending = true
		}
		return
	}
	if opcode == 0x040 {
		b.transferPending = false
		return
	}
	if opcode == 0x03e {
		if mapID, pos, ok := parseNewWorld(payload); ok {
			b.currentMapID = mapID
			b.position = pos
			b.positioned = true
			b.serverPosition = pos
			b.serverPositionSeq = b.sequence + 1
			b.serverPositionValid = true
			b.transferPending = false
			b.clientControlDisabled = false
			b.rooted = false
			b.chargingUntil = time.Time{}
			b.moveFlags = 0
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
}
