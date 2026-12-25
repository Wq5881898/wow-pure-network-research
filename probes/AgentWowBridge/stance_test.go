package main

import (
	"bytes"
	"context"
	"testing"

	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/types/known/emptypb"
	api "wow-research/bridge/api"
)

func TestSetSheathedWireAndBounds(t *testing.T) {
	// Verify exact AzerothCore Opcodes.h:510 & UnitDefines.h:127-134 constants.
	if opSetSheathed != 0x1e0 || maxSheathState != 3 {
		t.Fatalf("sheath constants mismatch AzerothCore: op=%#x max=%d", opSetSheathed, maxSheathState)
	}
	cases := []struct {
		state uint32
		want  []byte
	}{
		{sheathStateUnarmed, []byte{0, 0, 0, 0}},
		{sheathStateMelee, []byte{1, 0, 0, 0}},
		{sheathStateRanged, []byte{2, 0, 0, 0}},
	}
	for _, tc := range cases {
		got, err := setSheathedPayload(&api.SheathRequest{State: tc.state})
		if err != nil || len(got) != 4 || !bytes.Equal(got, tc.want) {
			t.Fatalf("state=%d got=%x err=%v want=%x", tc.state, got, err, tc.want)
		}
	}
	if _, err := setSheathedPayload(nil); status.Code(err) != codes.InvalidArgument {
		t.Fatalf("nil sheath request expected InvalidArgument, got %v", err)
	}
	for _, bad := range []uint32{3, 4, 255, 0xffffffff} {
		if _, err := setSheathedPayload(&api.SheathRequest{State: bad}); status.Code(err) != codes.InvalidArgument {
			t.Fatalf("invalid sheath state=%d expected InvalidArgument, got %v", bad, err)
		}
	}
}

func TestSetStandStateWireAndBounds(t *testing.T) {
	// Verify exact AzerothCore Opcodes.h:287 & MiscHandler.cpp:560-577 whitelist.
	if opStandStateChange != 0x101 {
		t.Fatalf("stand state opcode mismatch AzerothCore: %#x", opStandStateChange)
	}
	cases := []struct {
		state uint32
		want  []byte
	}{
		{unitStandStateStand, []byte{0, 0, 0, 0}},
		{unitStandStateSit, []byte{1, 0, 0, 0}},
		{unitStandStateSleep, []byte{3, 0, 0, 0}},
		{unitStandStateKneel, []byte{8, 0, 0, 0}},
	}
	for _, tc := range cases {
		got, err := setStandStatePayload(&api.StandStateRequest{State: tc.state})
		if err != nil || len(got) != 4 || !bytes.Equal(got, tc.want) {
			t.Fatalf("state=%d got=%x err=%v want=%x", tc.state, got, err, tc.want)
		}
	}
	if _, err := setStandStatePayload(nil); status.Code(err) != codes.InvalidArgument {
		t.Fatalf("nil stand state request expected InvalidArgument, got %v", err)
	}
	// Chair/Dead/Submerged/out-of-range states are rejected by MiscHandler.cpp:565-574.
	for _, bad := range []uint32{2, 4, 5, 6, 7, 9, 10, 255} {
		if _, err := setStandStatePayload(&api.StandStateRequest{State: bad}); status.Code(err) != codes.InvalidArgument {
			t.Fatalf("invalid stand state=%d expected InvalidArgument, got %v", bad, err)
		}
	}
}

func TestSetSheathedAndStandStateRPCRouting(t *testing.T) {
	fs := &recordingSessionClient{clockMs: 1000}
	b := &bridge{guid: "10", session: fs}

	if _, err := b.SetSheathed(context.Background(), &api.SheathRequest{State: sheathStateMelee}); err != nil {
		t.Fatalf("SetSheathed(melee) failed: %v", err)
	}
	if _, err := b.SetSheathed(context.Background(), &api.SheathRequest{State: sheathStateUnarmed}); err != nil {
		t.Fatalf("SetSheathed(unarmed) failed: %v", err)
	}
	if _, err := b.SetStandState(context.Background(), &api.StandStateRequest{State: unitStandStateSit}); err != nil {
		t.Fatalf("SetStandState(sit) failed: %v", err)
	}
	if _, err := b.SetStandState(context.Background(), &api.StandStateRequest{State: unitStandStateStand}); err != nil {
		t.Fatalf("SetStandState(stand) failed: %v", err)
	}
	if _, err := b.StopFood(context.Background(), &emptypb.Empty{}); err != nil {
		t.Fatalf("legacy StopFood failed: %v", err)
	}

	// Invalid RPC arguments must not emit any packet.
	if _, err := b.SetSheathed(context.Background(), &api.SheathRequest{State: 3}); status.Code(err) != codes.InvalidArgument {
		t.Fatalf("expected InvalidArgument on invalid sheath RPC, got %v", err)
	}
	if _, err := b.SetStandState(context.Background(), &api.StandStateRequest{State: 7}); status.Code(err) != codes.InvalidArgument {
		t.Fatalf("expected InvalidArgument on invalid stand RPC, got %v", err)
	}

	sent := fs.snapshot()
	if len(sent) != 5 {
		t.Fatalf("expected 5 sent packets, got %d", len(sent))
	}
	want := []struct {
		op      uint32
		payload []byte
	}{
		{0x1e0, []byte{1, 0, 0, 0}},
		{0x1e0, []byte{0, 0, 0, 0}},
		{0x101, []byte{1, 0, 0, 0}},
		{0x101, []byte{0, 0, 0, 0}},
		{0x101, []byte{0, 0, 0, 0}},
	}
	for i, w := range want {
		if sent[i].Opcode != w.op || !bytes.Equal(sent[i].Payload, w.payload) {
			t.Fatalf("packet[%d] got op=%#x payload=%x want op=%#x payload=%x",
				i, sent[i].Opcode, sent[i].Payload, w.op, w.payload)
		}
	}
}
