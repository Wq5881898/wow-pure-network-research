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

// Explicit allowlist of ordinary warrior combat spells and targeting modes.
// targetUnit=false sends TARGET_FLAG_NONE (0); targetUnit=true sends TARGET_FLAG_UNIT (2) + packed GUID.
var allowedWarriorSpells = map[uint32]bool{
	// Self / caster-centered abilities
	6673:  false, // Battle Shout (Rank 1)
	5242:  false, // Battle Shout (Rank 2)
	6192:  false, // Battle Shout (Rank 3)
	11549: false, // Battle Shout (Rank 4, lv32)
	11550: false, // Battle Shout (Rank 5, lv42)
	20572: false, // Blood Fury (Orc Racial)
	2687:  false, // Bloodrage
	18499: false, // Berserker Rage (lv32)
	6343:  false, // Thunder Clap (Rank 1)
	8198:  false, // Thunder Clap (Rank 2)
	8204:  false, // Thunder Clap (Rank 3, lv28)
	8205:  false, // Thunder Clap (Rank 4, lv38)
	11580: false, // Thunder Clap (Rank 5, lv48)
	1160:  false, // Demoralizing Shout (Rank 1)
	6190:  false, // Demoralizing Shout (Rank 2)
	11554: false, // Demoralizing Shout (Rank 3, lv34)
	11555: false, // Demoralizing Shout (Rank 4, lv44)
	11556: false, // Demoralizing Shout (Rank 5, lv54)
	2565:  false, // Shield Block
	871:   false, // Shield Wall (lv28)
	20230: false, // Retaliation
	12328: false, // Sweeping Strikes (Arms talent)
	1161:  false, // Challenging Shout
	1680:  false, // Whirlwind (lv36)
	2457:  false, // Battle Stance
	// Orc Wolf Ground Mounts (Spell.dbc verified: lv20 60% & lv40 100%)
	580:   false, // Timber Wolf
	6653:  false, // Dire Wolf
	6654:  false, // Brown Wolf
	64658: false, // Black Wolf
	23250: false, // Swift Brown Wolf
	23251: false, // Swift Timber Wolf
	23252: false, // Swift Gray Wolf
	// Unit-targeted melee abilities
	78:    true, // Heroic Strike (Rank 1)
	284:   true, // Heroic Strike (Rank 2)
	285:   true, // Heroic Strike (Rank 3)
	1608:  true, // Heroic Strike (Rank 4)
	11564: true, // Heroic Strike (Rank 5, lv32)
	11565: true, // Heroic Strike (Rank 6, lv40)
	11566: true, // Heroic Strike (Rank 7, lv48)
	772:   true, // Rend (Rank 1)
	6546:  true, // Rend (Rank 2)
	6547:  true, // Rend (Rank 3)
	6548:  true, // Rend (Rank 4, lv30)
	11572: true, // Rend (Rank 5, lv40)
	34428: true, // Victory Rush
	7384:  true, // Overpower
	5308:  true, // Execute (Rank 1)
	20658: true, // Execute (Rank 2, lv32)
	20660: true, // Execute (Rank 3, lv40)
	20661: true, // Execute (Rank 4, lv48)
	12294: true, // Mortal Strike (Rank 1, lv40)
	21551: true, // Mortal Strike (Rank 2, lv48)
	21552: true, // Mortal Strike (Rank 3, lv54)
	1464:  true, // Slam (Rank 1, lv30)
	8820:  true, // Slam (Rank 2, lv38)
	11604: true, // Slam (Rank 3, lv46)
	11605: true, // Slam (Rank 4, lv54)
	845:   true, // Cleave (Rank 1)
	7369:  true, // Cleave (Rank 2, lv30)
	11608: true, // Cleave (Rank 3, lv40)
	6572:  true, // Revenge (Rank 1)
	6574:  true, // Revenge (Rank 2)
	7379:  true, // Revenge (Rank 3, lv34)
	11600: true, // Revenge (Rank 4, lv44)
	11601: true, // Revenge (Rank 5, lv54)
	23922: true, // Shield Slam (Rank 1, lv40)
	23923: true, // Shield Slam (Rank 2, lv48)
	23924: true, // Shield Slam (Rank 3, lv54)
	72:    true, // Shield Bash
	6552:  true, // Pummel (lv38)
	694:   true, // Mocking Blow
	676:   true, // Disarm
	5246:  true, // Intimidating Shout
	1715:  true, // Hamstring
	100:   true, // Charge (Rank 1)
	6178:  true, // Charge (Rank 2)
	11578: true, // Charge (Rank 3, lv46)
	20252: true, // Intercept (lv30)
	3018:  true, // Shoot (bows)
}

// CMSG_CAST_SPELL (0x12e): SpellHandler.cpp:384 & SpellCastTargets::Read.
func warriorSpellPayload(spell uint32, targetGUID uint64, count uint32) ([]byte, error) {
	needsTarget, ok := allowedWarriorSpells[spell]
	if !ok {
		return nil, status.Error(codes.InvalidArgument, "spell not in warrior combat allowlist")
	}
	if count > 255 {
		return nil, status.Error(codes.InvalidArgument, "cast count exceeds byte")
	}
	if needsTarget && targetGUID == 0 {
		return nil, status.Error(codes.InvalidArgument, "explicit target GUID required for unit-targeted warrior spell")
	}
	if !needsTarget && targetGUID != 0 {
		return nil, status.Error(codes.InvalidArgument, "target GUID must be zero for self-cast warrior spell")
	}
	data := binary.LittleEndian.AppendUint32([]byte{byte(count)}, spell)
	data = append(data, 0) // ordinary castFlags
	if !needsTarget {
		return binary.LittleEndian.AppendUint32(data, 0), nil
	}
	data = binary.LittleEndian.AppendUint32(data, 2) // TARGET_FLAG_UNIT
	mask := byte(0)
	packed := make([]byte, 0, 8)
	for i := uint(0); i < 8; i++ {
		if v := byte(targetGUID >> (8 * i)); v != 0 {
			mask |= 1 << i
			packed = append(packed, v)
		}
	}
	return append(append(data, mask), packed...), nil
}

func (b *bridge) CastWarriorSpell(ctx context.Context, r *api.WarriorSpellRequest) (*emptypb.Empty, error) {
	if r == nil {
		return nil, status.Error(codes.InvalidArgument, "request required")
	}
	data, err := warriorSpellPayload(r.Spell, r.TargetGuid, r.CastCount)
	if err != nil {
		return nil, err
	}
	return b.session.SendPacket(ctx, &mod.SendPacketRequest{Opcode: 0x12e, Payload: data})
}

// AzerothCore ItemHandler::HandleSetAmmoOpcode reads one uint32 item entry.
func (b *bridge) SetAmmo(ctx context.Context, r *api.AmmoRequest) (*emptypb.Empty, error) {
	if r == nil || r.Item != 11285 {
		return nil, status.Error(codes.InvalidArgument, "only reviewed Jagged Arrow ammo is supported")
	}
	return b.session.SendPacket(ctx, &mod.SendPacketRequest{Opcode: 0x268, Payload: binary.LittleEndian.AppendUint32(nil, r.Item)})
}

// CMSG_CANCEL_AUTO_REPEAT_SPELL (0x26d) has no payload.
func (b *bridge) StopShoot(ctx context.Context, _ *emptypb.Empty) (*emptypb.Empty, error) {
	return b.session.SendPacket(ctx, &mod.SendPacketRequest{Opcode: 0x26d})
}

// CMSG_LEARN_TALENT (0x251): SkillHandler.cpp:25-32 (uint32 talent_id, uint32 requested_rank 0..4).
func learnTalentPayload(talentID, rank uint32) ([]byte, error) {
	if talentID == 0 || rank > 4 {
		return nil, status.Error(codes.InvalidArgument, "nonzero talent_id and 0-based rank 0..4 required")
	}
	data := binary.LittleEndian.AppendUint32(nil, talentID)
	return binary.LittleEndian.AppendUint32(data, rank), nil
}

func (b *bridge) LearnTalent(ctx context.Context, r *api.LearnTalentRequest) (*emptypb.Empty, error) {
	if r == nil {
		return nil, status.Error(codes.InvalidArgument, "request required")
	}
	data, err := learnTalentPayload(r.TalentId, r.Rank)
	if err != nil {
		return nil, err
	}
	return b.session.SendPacket(ctx, &mod.SendPacketRequest{Opcode: 0x251, Payload: data})
}
