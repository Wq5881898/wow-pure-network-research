package main

import (
	"encoding/binary"
	"math"
	"testing"
	api "wow-research/bridge/api"
)

func TestMovementPayloadWithFallEncoding(t *testing.T) {
	// Ground packet: no FALLING flag -> no jump tail
	base := movementPayloadWithFall(11, 1, 12345, [4]float32{1, 2, 3, 0.5}, 0, 0, 0, 0, 0)
	// Packed GUID (2 bytes: mask + 0x0b) + flags(4) + flags2(2) + time(4) + xyzo(16) + fallTime(4) = 32 bytes
	if len(base) != 32 {
		t.Fatalf("expected 32 bytes for ground movement payload, got %d", len(base))
	}

	// Falling / Jump packet: MOVEMENTFLAG_FALLING (0x00001000) -> +16 bytes (zspeed, sin, cos, xyspeed)
	fall := movementPayloadWithFall(11, 1|0x00001000, 12500, [4]float32{1, 2, 18.5, 0.5}, 250, -7.955547, 0.479, 0.878, 7.0)
	if len(fall) != 48 {
		t.Fatalf("expected 48 bytes for falling movement payload, got %d", len(fall))
	}
	fallTime := binary.LittleEndian.Uint32(fall[28:32])
	if fallTime != 250 {
		t.Fatalf("expected fallTime=250, got %d", fallTime)
	}
	zspeed := math.Float32frombits(binary.LittleEndian.Uint32(fall[32:36]))
	xyspeed := math.Float32frombits(binary.LittleEndian.Uint32(fall[44:48]))
	if math.Abs(float64(zspeed+7.955547)) > 1e-4 || math.Abs(float64(xyspeed-7.0)) > 1e-4 {
		t.Fatalf("unexpected fall velocities: zspeed=%v xyspeed=%v", zspeed, xyspeed)
	}
}

func TestValidatePathAllowsVerticalJumpAndRejectsHugeStep(t *testing.T) {
	start := [4]float32{10, 20, 30, 0}
	jumpPts := []*api.Waypoint{
		{X: 10, Y: 20, Z: 30.8},
		{X: 10, Y: 20, Z: 31.6},
		{X: 10, Y: 20, Z: 30.0},
	}
	if _, err := validatePathWithVertical(start, jumpPts, false); err == nil {
		t.Fatalf("expected horizontal-only validatePath to reject in-place vertical jump")
	}
	if _, err := validatePathWithVertical(start, jumpPts, true); err != nil {
		t.Fatalf("expected vertical-enabled validatePath to accept in-place jump, got %v", err)
	}
	tooSteep := []*api.Waypoint{{X: 10, Y: 20, Z: 26.5}} // |dz| = 3.5 > 3.0
	if _, err := validatePathWithVertical(start, tooSteep, true); err == nil {
		t.Fatalf("expected validatePath to reject |dz| > 3.0")
	}
}
