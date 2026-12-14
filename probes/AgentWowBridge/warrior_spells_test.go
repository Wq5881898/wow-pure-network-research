package main

import (
	"bytes"
	"encoding/binary"
	"testing"
)

func TestWarriorSpellPayload(t *testing.T) {
	// Self-cast Battle Shout Rank 2 (5242 = 0x147a)
	p, err := warriorSpellPayload(5242, 0, 7)
	wantSelf := []byte{7, 0x7a, 0x14, 0, 0, 0, 0, 0, 0, 0}
	if err != nil || !bytes.Equal(p, wantSelf) {
		t.Fatalf("self wire %x want %x: %v", p, wantSelf, err)
	}
	// Self-cast Blood Fury (20572 = 0x505c)
	p, err = warriorSpellPayload(20572, 0, 1)
	if err != nil || len(p) != 10 {
		t.Fatalf("blood fury wire %x: %v", p, err)
	}
	// Unit-targeted Victory Rush (34428 = 0x867c)
	p, err = warriorSpellPayload(34428, 0xf130000000001234, 3)
	wantUnit := []byte{3, 0x7c, 0x86, 0, 0, 0, 2, 0, 0, 0, 0xc3, 0x34, 0x12, 0x30, 0xf1}
	if err != nil || !bytes.Equal(p, wantUnit) {
		t.Fatalf("unit wire %x want %x: %v", p, wantUnit, err)
	}
	// Self-cast high-rank Battle Shout R3-R4 (6192/11549), Bloodrage (2687), Shield Wall (871), Orc wolf mounts
	for _, sid := range []uint32{6673, 5242, 6192, 11549, 2687, 18499, 6190, 11554, 871, 20230, 12328, 2565, 1161, 1680, 580, 6653, 6654, 64658, 23250} {
		if _, err := warriorSpellPayload(sid, 0, 1); err != nil {
			t.Fatalf("expected self spell %d valid: %v", sid, err)
		}
	}
	// Unit-targeted Heroic Strike R1-R6, Rend R1-R5, Overpower, Execute R1-R3, Mortal Strike, Cleave R1-R3, Hamstring
	for _, sid := range []uint32{78, 284, 285, 1608, 11564, 11565, 772, 6546, 6547, 6548, 11572, 7384, 5308, 20658, 20660, 12294, 1464, 8820, 845, 7369, 11608, 1715} {
		if _, err := warriorSpellPayload(sid, 9, 1); err != nil {
			t.Fatalf("expected spell %d valid: %v", sid, err)
		}
	}
	// Rejections
	for _, tc := range []struct {
		spell uint32
		guid  uint64
		count uint32
	}{
		{99999, 0, 1},   // non-allowlisted spell
		{5242, 9, 1},    // self-cast with nonzero target
		{12328, 9, 1},   // Sweeping Strikes is a self-cast
		{34428, 0, 1},   // unit-targeted with zero target
		{284, 9, 256},   // count overflow
	} {
		if _, err := warriorSpellPayload(tc.spell, tc.guid, tc.count); err == nil {
			t.Fatalf("invalid warrior spell accepted: %+v", tc)
		}
	}
}

func TestLearnTalentPayload(t *testing.T) {
	p, err := learnTalentPayload(157, 4)
	if err != nil || len(p) != 8 {
		t.Fatalf("talent wire %x: %v", p, err)
	}
	if binary.LittleEndian.Uint32(p[0:4]) != 157 || binary.LittleEndian.Uint32(p[4:8]) != 4 {
		t.Fatalf("unexpected talent bytes: %x", p)
	}
	for _, tc := range []struct{ id, rank uint32 }{{0, 0}, {157, 5}, {157, 99}} {
		if _, err := learnTalentPayload(tc.id, tc.rank); err == nil {
			t.Fatalf("invalid talent request accepted: %+v", tc)
		}
	}
}
