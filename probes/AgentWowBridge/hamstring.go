package main

import (
	"context"
	"encoding/binary"

	mod "github.com/agent-wow/agent-wow/pkg/modules/v1"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/types/known/emptypb"
	api "wow-research/bridge/api"
)

// Ordinary CMSG_CAST_SPELL only: no caller-selected spell, flags or opcode.
// SpellHandler.cpp:384, SpellCastTargets::Read and TARGET_FLAG_UNIT (0x2).
func hamstringPayload(guid uint64, count uint32) ([]byte, error) {
	if guid == 0 || count > 255 {
		return nil, status.Error(codes.InvalidArgument, "explicit target GUID and byte cast count required")
	}
	data := binary.LittleEndian.AppendUint32([]byte{byte(count)}, 1715)
	data = append(data, 0) // ordinary castFlags
	data = binary.LittleEndian.AppendUint32(data, 2) // TARGET_FLAG_UNIT
	mask := byte(0)
	packed := make([]byte, 0, 8)
	for i := uint(0); i < 8; i++ {
		if v := byte(guid >> (8 * i)); v != 0 {
			mask |= 1 << i
			packed = append(packed, v)
		}
	}
	return append(append(data, mask), packed...), nil
}

func (b *bridge) Hamstring(ctx context.Context, r *api.HamstringRequest) (*emptypb.Empty, error) {
	if r == nil {
		return nil, status.Error(codes.InvalidArgument, "request required")
	}
	data, err := hamstringPayload(r.Guid, r.CastCount)
	if err != nil {
		return nil, err
	}
	return b.session.SendPacket(ctx, &mod.SendPacketRequest{Opcode: 0x12e, Payload: data})
}
