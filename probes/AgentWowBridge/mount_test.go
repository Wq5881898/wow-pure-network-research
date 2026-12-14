package main

import (
	"encoding/binary"
	"math"
	"testing"
)

func TestParseForceRunSpeedChangeAndAck(t *testing.T) {
	// Packed GUID 9: mask=0x01, byte=0x09; counter=7; move_run_byte=0; speed=14.0
	payload := []byte{0x01, 0x09}
	payload = binary.LittleEndian.AppendUint32(payload, 7)
	payload = append(payload, 0)
	payload = binary.LittleEndian.AppendUint32(payload, math.Float32bits(14.0))

	guid, counter, speed, ok := parseForceRunSpeedChange(payload)
	if !ok || guid != 9 || counter != 7 || speed != 14.0 {
		t.Fatalf("unexpected parse: guid=%d counter=%d speed=%v ok=%v", guid, counter, speed, ok)
	}

	ack := forceRunSpeedAckPayload(9, 7, 12345, [4]float32{5100, -357, 357.38, 1.5}, 14.0)
	if len(ack) != 40 {
		t.Fatalf("expected 40-byte ack payload, got %d", len(ack))
	}
	if ack[0] != 0x01 || ack[1] != 0x09 {
		t.Fatalf("bad packed guid in ack: %x", ack[:2])
	}
	if gotCnt := binary.LittleEndian.Uint32(ack[2:6]); gotCnt != 7 {
		t.Fatalf("bad counter %d", gotCnt)
	}
	if gotSpd := math.Float32frombits(binary.LittleEndian.Uint32(ack[36:40])); gotSpd != 14.0 {
		t.Fatalf("bad ack speed %v", gotSpd)
	}

	b := &bridge{}
	if b.currentRunSpeed() != 7.0 {
		t.Fatalf("default runSpeed should be 7.0, got %v", b.currentRunSpeed())
	}
	b.runSpeed = 14.0
	if b.currentRunSpeed() != 14.0 {
		t.Fatalf("mounted runSpeed should be 14.0, got %v", b.currentRunSpeed())
	}
}
