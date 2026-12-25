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

// Verified against local AzerothCore 3.3.5a source:
// - Server/Protocol/Opcodes.h:287 (CMSG_STANDSTATECHANGE = 0x101)
// - Server/Protocol/Opcodes.h:510, Opcodes.cpp:611 (CMSG_SET_SHEATHED = 0x1E0)
// - Server/Protocol/Opcodes.h:699 (SMSG_STANDSTATE_UPDATE = 0x29D)
// - Server/Packets/CombatPackets.h:28-35, CombatPackets.cpp:20-23 (uint32 CurrentSheathState)
// - Handlers/CombatHandler.cpp:73-82 (HandleSetSheathedOpcode: rejects >= MAX_SHEATH_STATE)
// - Handlers/MiscHandler.cpp:560-577 (HandleStandStateChangeOpcode: uint32 animstate in {0, 1, 3, 8})
// - Entities/Unit/UnitDefines.h:24-46 (UnitBytes1Offsets, UnitStandStateType)
// - Entities/Unit/UnitDefines.h:127-134 (SheathState: 0=UNARMED, 1=MELEE, 2=RANGED, MAX_SHEATH_STATE=3)
// - Entities/Unit/Unit.h:1779-1780, Entities/Player/PlayerStorage.cpp:100-124 (UNIT_FIELD_BYTES_2 byte 0)
// - Entities/Unit/Unit.cpp:13131-13144 (UNIT_FIELD_BYTES_1 byte 0 + 1-byte SMSG_STANDSTATE_UPDATE)
const (
	opStandStateChange uint32 = 0x101 // CMSG_STANDSTATECHANGE
	opSetSheathed      uint32 = 0x1e0 // CMSG_SET_SHEATHED

	sheathStateUnarmed uint32 = 0 // SHEATH_STATE_UNARMED (sheathed)
	sheathStateMelee   uint32 = 1 // SHEATH_STATE_MELEE (prepared melee weapon)
	sheathStateRanged  uint32 = 2 // SHEATH_STATE_RANGED (prepared ranged weapon)
	maxSheathState     uint32 = 3 // MAX_SHEATH_STATE

	unitStandStateStand uint32 = 0 // UNIT_STAND_STATE_STAND
	unitStandStateSit   uint32 = 1 // UNIT_STAND_STATE_SIT
	unitStandStateSleep uint32 = 3 // UNIT_STAND_STATE_SLEEP
	unitStandStateKneel uint32 = 8 // UNIT_STAND_STATE_KNEEL
)

func setSheathedPayload(r *api.SheathRequest) ([]byte, error) {
	if r == nil {
		return nil, status.Error(codes.InvalidArgument, "sheath request required")
	}
	if r.State >= maxSheathState {
		return nil, status.Error(codes.InvalidArgument, "sheath state must be 0 (unarmed), 1 (melee), or 2 (ranged)")
	}
	return binary.LittleEndian.AppendUint32(nil, r.State), nil
}

func setStandStatePayload(r *api.StandStateRequest) ([]byte, error) {
	if r == nil {
		return nil, status.Error(codes.InvalidArgument, "stand state request required")
	}
	switch r.State {
	case unitStandStateStand, unitStandStateSit, unitStandStateSleep, unitStandStateKneel:
	default:
		return nil, status.Error(codes.InvalidArgument, "stand state must be 0 (stand), 1 (sit), 3 (sleep), or 8 (kneel)")
	}
	return binary.LittleEndian.AppendUint32(nil, r.State), nil
}

func (b *bridge) SetSheathed(ctx context.Context, r *api.SheathRequest) (*emptypb.Empty, error) {
	data, err := setSheathedPayload(r)
	if err != nil {
		return nil, err
	}
	return b.session.SendPacket(ctx, &mod.SendPacketRequest{Opcode: opSetSheathed, Payload: data})
}

func (b *bridge) SetStandState(ctx context.Context, r *api.StandStateRequest) (*emptypb.Empty, error) {
	data, err := setStandStatePayload(r)
	if err != nil {
		return nil, err
	}
	return b.session.SendPacket(ctx, &mod.SendPacketRequest{Opcode: opStandStateChange, Payload: data})
}
