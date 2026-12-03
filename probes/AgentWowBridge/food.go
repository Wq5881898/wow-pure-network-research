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

// Local item_template + Spell.dbc reviewed ordinary health food only.
// No caller-selected opcode, spell, glyph, cast flags, target or payload.
func foodPayload(r *api.FoodRequest) ([]byte, error) {
    if r == nil { return nil, status.Error(codes.InvalidArgument, "food request required") }
    spells := map[uint32]uint32{
        // Ordinary reviewed health foods
        117: 433, 2681: 433, 4540: 433,
        2287: 434, 4541: 434, 4592: 434, 3770: 435, 4542: 435,
        // Reviewed Orc Wolf mount items (item_template spellid_1 = 55884 Learning)
        1132: 55884, 5665: 55884, 5668: 55884, 46099: 55884,
        18796: 55884, 18797: 55884, 18798: 55884,
    }
    spell, ok := spells[r.Entry]
    position := (r.Bag == 255 && r.Slot >= 23 && r.Slot < 39) ||
        (r.Bag >= 19 && r.Bag <= 22 && r.Slot < 36)
    if !ok || !position || r.ItemGuid == 0 || r.CastCount > 255 {
        return nil, status.Error(codes.InvalidArgument, "reviewed food, carried position, GUID and byte cast count required")
    }
    // SpellHandler.cpp HandleUseItemOpcode; SpellCastTargets::Read.
    data := []byte{byte(r.Bag), byte(r.Slot), byte(r.CastCount)}
    data = binary.LittleEndian.AppendUint32(data, spell)
    data = binary.LittleEndian.AppendUint64(data, r.ItemGuid)
    data = binary.LittleEndian.AppendUint32(data, 0) // glyphIndex
    data = append(data, 0) // castFlags
    return binary.LittleEndian.AppendUint32(data, 0), nil // implicit self
}

func (b *bridge) UseFood(ctx context.Context, r *api.FoodRequest) (*emptypb.Empty, error) {
    data, err := foodPayload(r)
    if err != nil { return nil, err }
    return b.session.SendPacket(ctx, &mod.SendPacketRequest{Opcode:0x0ab, Payload:data})
}

func (b *bridge) StopFood(ctx context.Context, _ *emptypb.Empty) (*emptypb.Empty, error) {
    // CMSG_STANDSTATECHANGE(STAND): removes NOT_SEATED auras server-side.
    return b.session.SendPacket(ctx, &mod.SendPacketRequest{Opcode:0x101, Payload:[]byte{0,0,0,0}})
}
