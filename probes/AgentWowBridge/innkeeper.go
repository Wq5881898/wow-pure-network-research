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

// CMSG_BINDER_ACTIVATE = 0x1B5 (AzerothCore Opcodes.h:467, Opcodes.cpp:568, NPCHandler.cpp:294-335):
// Payload is uint64 npcGUID (8 bytes LE). Server verifies UNIT_NPC_FLAG_INNKEEPER and casts
// bind spell 3286 (EffectBind -> SMSG_BINDPOINTUPDATE 0x155 + SMSG_PLAYERBOUND 0x158 + SMSG_TRAINER_BUY_SUCCEEDED 0x1B3).
func bindInnkeeperPayload(r *api.LootRequest) ([]byte, error) {
	if r == nil || r.Guid == 0 {
		return nil, status.Error(codes.InvalidArgument, "innkeeper GUID required")
	}
	return binary.LittleEndian.AppendUint64(nil, r.Guid), nil
}

func (b *bridge) BindInnkeeper(ctx context.Context, r *api.LootRequest) (*emptypb.Empty, error) {
	data, err := bindInnkeeperPayload(r)
	if err != nil {
		return nil, err
	}
	return b.session.SendPacket(ctx, &mod.SendPacketRequest{Opcode: 0x1b5, Payload: data})
}
