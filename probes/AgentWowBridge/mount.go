package main

import (
	"context"
	"encoding/binary"
	"math"

	mod "github.com/agent-wow/agent-wow/pkg/modules/v1"
	"google.golang.org/protobuf/types/known/emptypb"
)

// SMSG_FORCE_RUN_SPEED_CHANGE (0x0E2): Unit.cpp:11336-11342
// PackedGUID + uint32 counter + uint8(0) [MOVE_RUN WotLK 2.1.0 byte] + float32 newspeed.
func parseForceRunSpeedChange(payload []byte) (uint64, uint32, float32, bool) {
	if len(payload) < 10 {
		return 0, 0, 0, false
	}
	mask := payload[0]
	offset := 1
	var guid uint64
	for i := 0; i < 8; i++ {
		if mask&(1<<i) != 0 {
			if offset >= len(payload) {
				return 0, 0, 0, false
			}
			guid |= uint64(payload[offset]) << (8 * i)
			offset++
		}
	}
	if offset+9 > len(payload) {
		return 0, 0, 0, false
	}
	counter := binary.LittleEndian.Uint32(payload[offset : offset+4])
	speed := math.Float32frombits(binary.LittleEndian.Uint32(payload[offset+5 : offset+9]))
	if math.IsNaN(float64(speed)) || math.IsInf(float64(speed), 0) || speed <= 0 {
		return 0, 0, 0, false
	}
	return guid, counter, speed, true
}

// CMSG_FORCE_RUN_SPEED_CHANGE_ACK (0x0E3): MovementHandler.cpp:676-680
// PackedGUID + uint32 counter + MovementInfo + float32 newspeed.
func forceRunSpeedAckPayload(guid uint64, counter, clock uint32, p [4]float32, speed float32) []byte {
	mask := byte(0)
	raw := make([]byte, 0, 8)
	for i := 0; i < 8; i++ {
		if v := byte(guid >> (8 * i)); v != 0 {
			mask |= 1 << i
			raw = append(raw, v)
		}
	}
	out := append([]byte{mask}, raw...)
	out = binary.LittleEndian.AppendUint32(out, counter)
	out = binary.LittleEndian.AppendUint32(out, 0) // movementFlags
	out = binary.LittleEndian.AppendUint16(out, 0) // movementFlags2
	out = binary.LittleEndian.AppendUint32(out, clock)
	for _, v := range p {
		out = binary.LittleEndian.AppendUint32(out, math.Float32bits(v))
	}
	out = binary.LittleEndian.AppendUint32(out, 0) // fallTime
	out = binary.LittleEndian.AppendUint32(out, math.Float32bits(speed))
	return out
}

func (b *bridge) currentRunSpeed() float64 {
	b.mu.Lock()
	s := b.runSpeed
	b.mu.Unlock()
	if s >= 0.5 && s <= 21.0 {
		return float64(s)
	}
	return 7.0
}

// CMSG_CANCEL_MOUNT_AURA (0x375): MiscHandler.cpp:1475 HandleCancelMountAuraOpcode (empty payload).
func (b *bridge) Dismount(ctx context.Context, _ *emptypb.Empty) (*emptypb.Empty, error) {
	return b.session.SendPacket(ctx, &mod.SendPacketRequest{Opcode: 0x375})
}
