package main

import (
	"bytes"
	"context"
	"encoding/binary"
	"encoding/hex"
	"math"
	"sync"
	"testing"
	"time"

	api "wow-research/bridge/api"
	mod "github.com/agent-wow/agent-wow/pkg/modules/v1"
	"google.golang.org/grpc"
	"google.golang.org/protobuf/types/known/emptypb"
)

type scriptedSessionClient struct {
	mod.SessionClient
	mu     sync.Mutex
	clocks []uint32
	idx    int
	sent   []*mod.SendPacketRequest
	onSend func(req *mod.SendPacketRequest, count int)
}

func (s *scriptedSessionClient) GetClock(_ context.Context, _ *emptypb.Empty, _ ...grpc.CallOption) (*mod.ClockResponse, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	var ms uint32
	if len(s.clocks) == 0 {
		ms = 1000
	} else if s.idx < len(s.clocks) {
		ms = s.clocks[s.idx]
		s.idx++
	} else {
		ms = s.clocks[len(s.clocks)-1] + uint32(50*(s.idx-len(s.clocks)+1))
		s.idx++
	}
	return &mod.ClockResponse{ClientTimeMs: ms}, nil
}

func (s *scriptedSessionClient) SendPacket(_ context.Context, req *mod.SendPacketRequest, _ ...grpc.CallOption) (*emptypb.Empty, error) {
	s.mu.Lock()
	s.sent = append(s.sent, req)
	cnt := len(s.sent)
	hook := s.onSend
	s.mu.Unlock()
	if hook != nil {
		hook(req, cnt)
	}
	return &emptypb.Empty{}, nil
}

func (s *scriptedSessionClient) snapshot() []*mod.SendPacketRequest {
	s.mu.Lock()
	defer s.mu.Unlock()
	out := make([]*mod.SendPacketRequest, len(s.sent))
	copy(out, s.sent)
	return out
}

func buildKnockBackOrder(guid uint64, counter uint32, dirX, dirY, xySpeed, wireZ float32) []byte {
	out := appendPackedGUID(nil, guid)
	out = binary.LittleEndian.AppendUint32(out, counter)
	out = binary.LittleEndian.AppendUint32(out, math.Float32bits(dirX))
	out = binary.LittleEndian.AppendUint32(out, math.Float32bits(dirY))
	out = binary.LittleEndian.AppendUint32(out, math.Float32bits(xySpeed))
	out = binary.LittleEndian.AppendUint32(out, math.Float32bits(wireZ))
	return out
}

func waitAckTail(t *testing.T, b *bridge) {
	t.Helper()
	b.mu.Lock()
	tail := b.ackTail
	b.mu.Unlock()
	if tail == nil {
		t.Fatal("expected ackTail goroutine")
	}
	select {
	case <-tail:
	case <-time.After(2 * time.Second):
		t.Fatal("timed out waiting for ackTail")
	}
}

func TestKnockBackAckStructure(t *testing.T) {
	u32 := binary.LittleEndian.Uint32
	f32 := func(b []byte, off int) float32 { return math.Float32frombits(u32(b[off:])) }
	pos := [4]float32{-9083.849609, -182.028, 74.340909, 0}

	// 1. Horizontal knockback (west, 10 yd/s XY, -10 wireZ) -> exact 52B 0x0F0.
	req := buildKnockBackOrder(10, 3, -1, 0, 10.0, -10.0)
	ack, imp, flags, ok := knockBackAck(req, 10, 0, 1789168706, pos)
	if !ok {
		t.Fatal("knockBackAck returned ok=false")
	}
	if len(ack) != 52 || flags != knockFlags || imp.counter != 3 || imp.xy != 10.0 || imp.wireZ != -10.0 {
		t.Fatalf("unexpected ack: len=%d flags=%#x imp=%+v", len(ack), flags, imp)
	}
	if u32(ack[2:6]) != 3 || u32(ack[6:10]) != knockFlags || binary.LittleEndian.Uint16(ack[10:12]) != 0 ||
		u32(ack[12:16]) != 1789168706 || u32(ack[32:36]) != 0 ||
		f32(ack, 36) != -10.0 || f32(ack, 40) != -1.0 || f32(ack, 44) != 0 || f32(ack, 48) != 10.0 {
		t.Fatalf("unexpected 0x0F0 wire layout: %x", ack)
	}

	// 2. Vertical knock-up (xySpeed=0, wireZ=-7.7) still uses knockFlags (0x5001).
	vertReq := buildKnockBackOrder(10, 4, -1, 0, 0, -7.7)
	vertAck, vertImp, vertFlags, ok := knockBackAck(vertReq, 10, 0, 50000, pos)
	if !ok || len(vertAck) != 52 || vertFlags != knockFlags || vertImp.xy != 0 || vertImp.wireZ != -7.7 {
		t.Fatalf("unexpected vertical knock ACK: ok=%v len=%d flags=%#x imp=%+v", ok, len(vertAck), vertFlags, vertImp)
	}
	if u32(vertAck[6:10]) != knockFlags || f32(vertAck, 36) != -7.7 || f32(vertAck, 48) != 0 {
		t.Fatalf("unexpected vertical 0x0F0 fields: %x", vertAck)
	}

	// 3. Multi-byte packed GUID (5-byte packed GUID -> 55B 0x0F0).
	multiReq := buildKnockBackOrder(0x01020304, 9, 0, -1, 12.5, -8.0)
	multiAck, _, _, ok := knockBackAck(multiReq, 0x01020304, moveForward, 12345, pos)
	if !ok || len(multiAck) != 55 {
		t.Fatalf("multi-byte GUID ACK: ok=%v len=%d want 55", ok, len(multiAck))
	}

	// 4. Flag transition rules (preserve walk/flightPermit, clear swim/flying/backward,
	// convert moveRoot/pendingRoot -> knockFlags|pendingRoot per knock_combo_ref01 #710/#711).
	for _, tc := range []struct {
		in   uint32
		want uint32
	}{
		{0, knockFlags},
		{moveForward, knockFlags},
		{0x00000101, 0x00000100 | knockFlags},
		{0x00200001, knockFlags},
		{flightPermit, flightPermit | knockFlags},
		{flightPermit | moveFlying | moveForward, flightPermit | knockFlags},
		{moveRoot, knockFlags | pendingRoot},
		{moveRoot | moveForward, knockFlags | pendingRoot},
		{moveRoot | 0x00200000, knockFlags | pendingRoot},
		{moveRoot | flightPermit, flightPermit | knockFlags | pendingRoot},
		{knockFlags | pendingRoot, knockFlags | pendingRoot},
	} {
		got, _, gotFlags, ok := knockBackAck(req, 10, tc.in, 1000, pos)
		if !ok || gotFlags != tc.want || len(got) != 52 || u32(got[6:10]) != tc.want {
			t.Fatalf("inFlags=%#x -> ok=%v flags=%#x len=%d want %#x/52", tc.in, ok, gotFlags, len(got), tc.want)
		}
	}

	// 5. Negative guards: wrong mover, self=0, truncated/extra bytes, bad flags, bad impulse, NaN pos.
	if _, _, _, ok := knockBackAck(req, 11, 0, 1000, pos); ok {
		t.Fatal("accepted another mover")
	}
	if _, _, _, ok := knockBackAck(req, 0, 0, 1000, pos); ok {
		t.Fatal("accepted zero self GUID")
	}
	if _, _, _, ok := knockBackAck(req[:len(req)-1], 10, 0, 1000, pos); ok {
		t.Fatal("accepted truncated 0x0EF")
	}
	if _, _, _, ok := knockBackAck(append(append([]byte(nil), req...), 0), 10, 0, 1000, pos); ok {
		t.Fatal("accepted overlong 0x0EF")
	}
	for _, badFlags := range []uint32{0x00000200, 0x04000000, 0x00000200 | moveRoot} {
		if _, _, _, ok := knockBackAck(req, 10, badFlags, 1000, pos); ok {
			t.Fatalf("accepted forbidden flags %#x", badFlags)
		}
	}
	nan := float32(math.NaN())
	inf := float32(math.Inf(1))
	for _, bad := range [][4]float32{
		{0, 0, 10, -10},
		{2, 0, 10, -10},
		{nan, 0, 10, -10},
		{-1, 0, -1, -10},
		{-1, 0, 61, -10},
		{-1, 0, inf, -10},
		{-1, 0, 10, 1},
		{-1, 0, 10, -61},
		{-1, 0, 0, 0},
	} {
		badReq := buildKnockBackOrder(10, 5, bad[0], bad[1], bad[2], bad[3])
		if _, _, _, ok := knockBackAck(badReq, 10, 0, 1000, pos); ok {
			t.Fatalf("accepted invalid impulse %v", bad)
		}
	}
	badPos := pos
	badPos[2] = nan
	if _, _, _, ok := knockBackAck(req, 10, 0, 1000, badPos); ok {
		t.Fatal("accepted NaN position")
	}
}

func TestKnockBackLiveFlow(t *testing.T) {
	u32 := binary.LittleEndian.Uint32

	t.Run("horizontal_knock_ground_landing", func(t *testing.T) {
		origCadence := fallHeartbeatCadence
		fallHeartbeatCadence = 10 * time.Millisecond
		defer func() { fallHeartbeatCadence = origCadence }()

		origin := [4]float32{-9083.849609, -182.028, 74.340909, 0}
		req := buildKnockBackOrder(10, 3, -1, 0, 10.0, -10.0)
		fs := &scriptedSessionClient{clocks: []uint32{100000, 100500, 101189, 101200}}
		b := &bridge{
			guid:       "10",
			session:    fs,
			position:   origin,
			positioned: true,
			runSpeed:   7.0,
			started:    time.Now(),
		}
		if _, err := b.OnPacket(context.Background(), &mod.WorldPacket{Opcode: knockBackOpcode, Payload: req}); err != nil {
			t.Fatal(err)
		}
		waitAckTail(t, b)
		b.mu.Lock()
		postFlags := b.moveFlags
		postFall := b.ackFall
		b.mu.Unlock()
		if postFlags != knockFlags || !postFall.valid || postFall.ms != 0 || postFall.z != -10.0 || postFall.x != -1 || postFall.y != 0 || postFall.xy != 10.0 {
			t.Fatalf("unexpected post-0x0EF state: flags=%#x fall=%+v", postFlags, postFall)
		}
		sent0 := fs.snapshot()
		if len(sent0) != 1 || sent0[0].Opcode != knockBackAckOpcode || countOpcode(sent0, 0xc9) != 0 {
			t.Fatalf("expected single 0x0F0 ACK with zero fake 0x0C9, got %d pkts", len(sent0))
		}
		wantAck, _, _, _ := knockBackAck(req, 10, 0, 100000, origin)
		if !bytes.Equal(sent0[0].Payload, wantAck) {
			t.Fatalf("0x0F0 ACK mismatch:\ngot =%x\nwant=%x", sent0[0].Payload, wantAck)
		}

		mid := [4]float32{-9088.849609, -182.028, 76.9295, 0}
		land := [4]float32{-9095.739609, -182.028, 74.2000, 0}
		_, err := b.FollowPath(context.Background(), &api.PathRequest{
			Run: true,
			Points: []*api.Waypoint{
				{X: mid[0], Y: mid[1], Z: mid[2]},
				{X: land[0], Y: land[1], Z: land[2]},
			},
			FallSegments: []bool{true, false},
			FallStepMs:   []uint32{15, 5},
		})
		if err != nil {
			t.Fatalf("FollowPath after knockback failed: %v", err)
		}
		sent := fs.snapshot()
		if len(sent) < 3 {
			t.Fatalf("expected >=3 packets (0x0F0, 0x0EE, 0x0C9), got %d", len(sent))
		}
		wantHB := movementPayloadWithFall(10, knockFlags, 100500, mid, 500, -10.0, -1, 0, 10.0)
		if sent[1].Opcode != 0xee || !bytes.Equal(sent[1].Payload, wantHB) {
			t.Fatalf("0x0EE mismatch: op=%#x\ngot =%x\nwant=%x", sent[1].Opcode, sent[1].Payload, wantHB)
		}
		wantLand := movementPayloadWithFall(10, 0, 101189, land, 1189, 0, 0, 0, 0)
		if sent[2].Opcode != 0xc9 || !bytes.Equal(sent[2].Payload, wantLand) {
			t.Fatalf("0x0C9 mismatch: op=%#x\ngot =%x\nwant=%x", sent[2].Opcode, sent[2].Payload, wantLand)
		}
	})

	t.Run("vertical_knock_up_keeps_knock_flags", func(t *testing.T) {
		origCadence := fallHeartbeatCadence
		fallHeartbeatCadence = 10 * time.Millisecond
		defer func() { fallHeartbeatCadence = origCadence }()

		origin := [4]float32{-9083.849609, -182.028, 74.340909, 0}
		req := buildKnockBackOrder(10, 4, -1, 0, 0, -7.7)
		fs := &scriptedSessionClient{clocks: []uint32{200000, 200500, 200798, 200810}}
		b := &bridge{
			guid:       "10",
			session:    fs,
			position:   origin,
			positioned: true,
			runSpeed:   7.0,
			started:    time.Now(),
		}
		if _, err := b.OnPacket(context.Background(), &mod.WorldPacket{Opcode: knockBackOpcode, Payload: req}); err != nil {
			t.Fatal(err)
		}
		waitAckTail(t, b)

		air := [4]float32{origin[0], origin[1], origin[2] + 1.4386, 0}
		_, err := b.FollowPath(context.Background(), &api.PathRequest{
			Run: true,
			Points: []*api.Waypoint{
				{X: air[0], Y: air[1], Z: air[2]},
				{X: origin[0], Y: origin[1], Z: origin[2]},
			},
			FallSegments: []bool{true, false},
			FallStepMs:   []uint32{15, 5},
		})
		if err != nil {
			t.Fatalf("FollowPath after vertical knock-up failed: %v", err)
		}
		sent := fs.snapshot()
		if len(sent) < 3 {
			t.Fatalf("expected >=3 packets, got %d", len(sent))
		}
		wantHB := movementPayloadWithFall(10, knockFlags, 200500, air, 500, -7.7, -1, 0, 0)
		if sent[1].Opcode != 0xee || !bytes.Equal(sent[1].Payload, wantHB) {
			t.Fatalf("vertical 0x0EE mismatch: op=%#x\ngot =%x\nwant=%x", sent[1].Opcode, sent[1].Payload, wantHB)
		}
		wantLand := movementPayloadWithFall(10, 0, 200798, origin, 798, 0, 0, 0, 0)
		if sent[2].Opcode != 0xc9 || !bytes.Equal(sent[2].Payload, wantLand) {
			t.Fatalf("vertical 0x0C9 mismatch: op=%#x\ngot =%x\nwant=%x", sent[2].Opcode, sent[2].Payload, wantLand)
		}
	})

	t.Run("knock_into_deep_water_emits_36B_0x0CA_never_0x0C9", func(t *testing.T) {
		origCadence := fallHeartbeatCadence
		fallHeartbeatCadence = 10 * time.Millisecond
		defer func() { fallHeartbeatCadence = origCadence }()

		// Exact verified Crystal Lake #834 36-byte MSG_MOVE_START_SWIM (docs/277).
		wantSwim, err := hex.DecodeString("010a0000200000004591a46ae95114c64a55b6c31c426042a60a063f0000000003050000")
		if err != nil {
			t.Fatal(err)
		}
		f32 := func(b []byte, off int) float32 { return math.Float32frombits(u32(b[off:])) }
		swimPos := [4]float32{f32(wantSwim, 12), f32(wantSwim, 16), f32(wantSwim, 20), f32(wantSwim, 24)}
		const (
			swimClock uint32 = 1789169989
			swimDt    uint32 = 1283
			startClk  uint32 = swimClock - swimDt
		)
		origin := [4]float32{-9489.44434, -352.20001, 59.11200, swimPos[3]}
		dx, dy := float32(-0.23641), float32(-0.97165)
		req := buildKnockBackOrder(10, 1, dx, dy, 10.0, -10.0)
		fs := &scriptedSessionClient{clocks: []uint32{startClk, startClk + 500, startClk + 1000, swimClock, swimClock + 50, swimClock + 100}}
		b := &bridge{
			guid:       "10",
			session:    fs,
			position:   origin,
			positioned: true,
			runSpeed:   7.0,
			swimSpeed:  4.722222,
			started:    time.Now(),
		}
		if _, err := b.OnPacket(context.Background(), &mod.WorldPacket{Opcode: knockBackOpcode, Payload: req}); err != nil {
			t.Fatal(err)
		}
		waitAckTail(t, b)

		hb1 := [4]float32{-9490.62598, -357.05829, 61.70061, origin[3]}
		hb2 := [4]float32{-9491.80859, -361.91656, 59.46645, origin[3]}
		// Intermediate descending point keeps every segment |dz| <= 3.0 yd.
		midWater := [4]float32{-9492.14, -363.28, 57.85, origin[3]}
		nextSwim := [3]float32{swimPos[0] - 0.1, swimPos[1] - 0.1, swimPos[2]}
		_, err = b.FollowPath(context.Background(), &api.PathRequest{
			Run: true,
			Points: []*api.Waypoint{
				{X: hb1[0], Y: hb1[1], Z: hb1[2]},
				{X: hb2[0], Y: hb2[1], Z: hb2[2]},
				{X: midWater[0], Y: midWater[1], Z: midWater[2]},
				{X: swimPos[0], Y: swimPos[1], Z: swimPos[2]},
				{X: nextSwim[0], Y: nextSwim[1], Z: nextSwim[2]},
			},
			FallSegments: []bool{true, true, true, false, false},
			SwimSegments: []bool{false, false, false, true, true},
			FallStepMs:   []uint32{15, 15, 5, 5, 5},
		})
		if err != nil {
			t.Fatalf("FollowPath knock-to-water failed: %v", err)
		}
		sent := fs.snapshot()
		if c9 := countOpcode(sent, 0xc9); c9 != 0 {
			t.Fatalf("deep-water knockback must never emit 0x0C9, got %d", c9)
		}
		if len(sent) < 5 {
			t.Fatalf("expected >=5 packets (0x0F0, 0x0EE, 0x0EE, 0x0CA, 0x0B5), got %d", len(sent))
		}
		if sent[0].Opcode != knockBackAckOpcode || sent[1].Opcode != 0xee || sent[2].Opcode != 0xee {
			t.Fatalf("unexpected prefix opcodes: %#x %#x %#x", sent[0].Opcode, sent[1].Opcode, sent[2].Opcode)
		}
		if sent[3].Opcode != 0xca || len(sent[3].Payload) != 36 || !bytes.Equal(sent[3].Payload, wantSwim) {
			t.Fatalf("0x0CA mismatch: op=%#x len=%d\ngot =%x\nwant=%x", sent[3].Opcode, len(sent[3].Payload), sent[3].Payload, wantSwim)
		}
		if sent[4].Opcode != 0xb5 || u32(sent[4].Payload[2:6]) != 0x00200001 || u32(sent[4].Payload[32:36]) != swimDt {
			t.Fatalf("post-entry swim 0x0B5 mismatch: op=%#x flags=%#x fallTime=%d",
				sent[4].Opcode, u32(sent[4].Payload[2:6]), u32(sent[4].Payload[32:36]))
		}
	})

	t.Run("new_world_clears_knock_state_and_suppresses_stale_ack", func(t *testing.T) {
		block := make(chan struct{})
		origin := [4]float32{10, 20, 30, 0}
		req := buildKnockBackOrder(10, 7, -1, 0, 10.0, -10.0)
		fs := &scriptedSessionClient{clocks: []uint32{5000}}
		b := &bridge{
			guid:       "10",
			session:    fs,
			position:   origin,
			positioned: true,
			ackTail:    block,
			started:    time.Now(),
		}
		if _, err := b.OnPacket(context.Background(), &mod.WorldPacket{Opcode: knockBackOpcode, Payload: req}); err != nil {
			t.Fatal(err)
		}
		b.mu.Lock()
		kbBefore := b.knockBack
		b.mu.Unlock()
		if kbBefore == nil {
			t.Fatal("expected knockBack state before SMSG_NEW_WORLD")
		}
		// SMSG_NEW_WORLD (0x03E): 20 bytes (mapID + x,y,z,o).
		nw := make([]byte, 20)
		binary.LittleEndian.PutUint32(nw[0:4], 1)
		if _, err := b.OnPacket(context.Background(), &mod.WorldPacket{Opcode: 0x03e, Payload: nw}); err != nil {
			t.Fatal(err)
		}
		close(block)
		waitAckTail(t, b)
		b.mu.Lock()
		kbAfter := b.knockBack
		flagsAfter := b.moveFlags
		b.mu.Unlock()
		if kbAfter != nil || flagsAfter != 0 {
			t.Fatalf("SMSG_NEW_WORLD must clear knock state: kb=%v flags=%#x", kbAfter, flagsAfter)
		}
		if countOpcode(fs.snapshot(), knockBackAckOpcode) != 0 {
			t.Fatal("stale 0x0F0 ACK sent after SMSG_NEW_WORLD")
		}
	})

	t.Run("fifo_ack_tail_with_speed_change_and_second_knock", func(t *testing.T) {
		gate := make(chan struct{})
		origin := [4]float32{-9083.85, -182.03, 74.34, 0}
		kb1 := buildKnockBackOrder(10, 10, -1, 0, 10.0, -10.0)
		// SMSG_FORCE_RUN_SPEED_CHANGE (0x0E2): packedGUID + counter + extraByte(0) + float32(7.0).
		spd := appendPackedGUID(nil, 10)
		spd = binary.LittleEndian.AppendUint32(spd, 11)
		spd = append(spd, 0)
		spd = binary.LittleEndian.AppendUint32(spd, math.Float32bits(7.0))
		kb2 := buildKnockBackOrder(10, 12, 0, -1, 8.0, -9.0)

		fs := &scriptedSessionClient{clocks: []uint32{30000, 30010, 30020}}
		b := &bridge{
			guid:       "10",
			session:    fs,
			position:   origin,
			positioned: true,
			ackTail:    gate,
			started:    time.Now(),
		}
		for _, pkt := range []*mod.WorldPacket{
			{Opcode: knockBackOpcode, Payload: kb1},
			{Opcode: 0x0e2, Payload: spd},
			{Opcode: knockBackOpcode, Payload: kb2},
		} {
			if _, err := b.OnPacket(context.Background(), pkt); err != nil {
				t.Fatal(err)
			}
		}
		close(gate)
		waitAckTail(t, b)
		sent := fs.snapshot()
		if len(sent) != 3 {
			t.Fatalf("expected 3 FIFO ACKs (0x0F0, 0x0E3, 0x0F0), got %d", len(sent))
		}
		if sent[0].Opcode != knockBackAckOpcode || u32(sent[0].Payload[2:6]) != 10 {
			t.Fatalf("sent[0] want 0x0F0 cnt=10, got op=%#x cnt=%d", sent[0].Opcode, u32(sent[0].Payload[2:6]))
		}
		if sent[1].Opcode != 0x0e3 || u32(sent[1].Payload[2:6]) != 11 || u32(sent[1].Payload[6:10]) != knockFlags {
			t.Fatalf("sent[1] want 0x0E3 cnt=11 flags=%#x, got op=%#x cnt=%d flags=%#x",
				knockFlags, sent[1].Opcode, u32(sent[1].Payload[2:6]), u32(sent[1].Payload[6:10]))
		}
		if sent[2].Opcode != knockBackAckOpcode || u32(sent[2].Payload[2:6]) != 12 {
			t.Fatalf("sent[2] want 0x0F0 cnt=12, got op=%#x cnt=%d", sent[2].Opcode, u32(sent[2].Payload[2:6]))
		}
		b.action.Lock()
		err := b.adoptKnockFall(context.Background())
		b.action.Unlock()
		if err != nil {
			t.Fatal(err)
		}
		if !b.pathFalling || !b.pathKnock || b.fallXY != 8.0 || b.fallZSpeed0 != -9.0 || b.fallCos != 0 || b.fallSin != -1 || b.fallClientStart != 30020 {
			t.Fatalf("adoptKnockFall did not adopt latest impulse: falling=%v knock=%v xy=%v z0=%v dir=(%v,%v) clk=%d",
				b.pathFalling, b.pathKnock, b.fallXY, b.fallZSpeed0, b.fallCos, b.fallSin, b.fallClientStart)
		}
	})

	t.Run("mid_followpath_knockback_interrupts_without_stop_and_hands_off", func(t *testing.T) {
		origin := [4]float32{0, 0, 10, 0}
		req := buildKnockBackOrder(10, 21, -1, 0, 10.0, -10.0)
		var b *bridge
		triggered := false
		fs := &scriptedSessionClient{
			clocks: []uint32{40000, 40010, 40500, 40520},
			onSend: func(pkt *mod.SendPacketRequest, _ int) {
				if pkt.Opcode == 0xb5 && !triggered {
					triggered = true
					_, _ = b.OnPacket(context.Background(), &mod.WorldPacket{Opcode: knockBackOpcode, Payload: req})
				}
			},
		}
		b = &bridge{
			guid:       "10",
			session:    fs,
			position:   origin,
			positioned: true,
			runSpeed:   7.0,
			started:    time.Now(),
		}
		// Run a 4-yard segment (~570ms) so 0x0EF fires right after 0x0B5.
		_, err := b.FollowPath(context.Background(), &api.PathRequest{
			Run:    true,
			Points: []*api.Waypoint{{X: 4, Y: 0, Z: 10}},
		})
		if err != nil {
			t.Fatalf("interrupted FollowPath returned error: %v", err)
		}
		waitAckTail(t, b)
		sent1 := fs.snapshot()
		if countOpcode(sent1, 0xb7) != 0 {
			t.Fatalf("interrupted FollowPath must not emit 0x0B7 stop over incoming knockback, got %d", countOpcode(sent1, 0xb7))
		}
		if countOpcode(sent1, knockBackAckOpcode) != 1 {
			t.Fatalf("expected 1 0x0F0 ACK during FollowPath interruption, got %d", countOpcode(sent1, knockBackAckOpcode))
		}
		// Next FollowPath adopts the pending knockback and lands cleanly.
		b.mu.Lock()
		cur := b.position
		b.mu.Unlock()
		_, err = b.FollowPath(context.Background(), &api.PathRequest{
			Run:          true,
			Points:       []*api.Waypoint{{X: cur[0] - 2, Y: cur[1], Z: cur[2]}},
			FallSegments: []bool{false},
			FallStepMs:   []uint32{5},
		})
		if err != nil {
			t.Fatalf("post-interruption FollowPath failed: %v", err)
		}
		if countOpcode(fs.snapshot(), 0xc9) != 1 {
			t.Fatalf("expected 1 real 0x0C9 landing after adopted knockback, got %d", countOpcode(fs.snapshot(), 0xc9))
		}
	})
}

func TestAsqKnockRefParity(t *testing.T) {
	records := asqRecords(t, "ASQ_KNOCK_PKT", "b1625c54c788802a3055898c1f44e5928f64615804e7afa673df2d08d9a1c026")
	u32 := binary.LittleEndian.Uint32

	// 1. Direct knockBackAck + live OnPacket parity for all 4 real 0x0EF -> 0x0F0 pairs.
	for _, pair := range [][2]int{
		{6382, 6384}, // vertical 7.1
		{7276, 7277}, // east 10+10
		{8779, 8783}, // west 10+10
		{9741, 9743}, // vertical 7.7
	} {
		reqRec := records[pair[0]-1]
		ackRec := records[pair[1]-1]
		if string(reqRec[:4]) != "SMSG" || u32(reqRec[40:]) != knockBackOpcode {
			t.Fatalf("unexpected #%d order", pair[0])
		}
		if string(ackRec[:4]) != "CMSG" || u32(ackRec[40:]) != knockBackAckOpcode {
			t.Fatalf("unexpected #%d ACK", pair[1])
		}
		reqBody := reqRec[44:]
		ackBody := ackRec[44:]
		withoutCounter := append(append([]byte{}, ackBody[:2]...), ackBody[6:]...)
		origin, _, _, _, _, _, _ := decodeFallFull(withoutCounter)
		startClock := u32(ackBody[12:])

		got, _, flags, ok := knockBackAck(reqBody, 10, 0, startClock, origin)
		if !ok || flags != knockFlags || len(got) != 52 || !bytes.Equal(got, ackBody) {
			t.Fatalf("#%d->#%d knockBackAck mismatch: ok=%v flags=%#x len=%d\ngot =%x\nwant=%x",
				pair[0], pair[1], ok, flags, len(got), got, ackBody)
		}

		fs := &fakeSessionClient{clockMs: startClock, sentCh: make(chan *mod.SendPacketRequest, 2)}
		b := &bridge{guid: "10", session: fs, position: origin, positioned: true, started: time.Now()}
		if _, err := b.OnPacket(context.Background(), &mod.WorldPacket{Opcode: knockBackOpcode, Payload: reqBody}); err != nil {
			t.Fatal(err)
		}
		select {
		case sent := <-fs.sentCh:
			if sent.Opcode != knockBackAckOpcode || !bytes.Equal(sent.Payload, ackBody) {
				t.Fatalf("#%d->#%d OnPacket ACK mismatch:\nop=%#x\ngot =%x\nwant=%x", pair[0], pair[1], sent.Opcode, sent.Payload, ackBody)
			}
		case <-time.After(time.Second):
			t.Fatalf("missing 0x0F0 ACK for #%d", pair[0])
		}
		select {
		case extra := <-fs.sentCh:
			t.Fatalf("unexpected extra packet op=%#x after #%d 0x0F0", extra.Opcode, pair[1])
		default:
		}
	}

	// 2. Full OnPacket -> FollowPath byte-exact replay for west (#8779..#8792) and vertical (#9741..#9753).
	origCadence := fallHeartbeatCadence
	fallHeartbeatCadence = 10 * time.Millisecond
	defer func() { fallHeartbeatCadence = origCadence }()

	for _, seqs := range [][]int{
		{8779, 8783, 8786, 8789, 8792}, // west 10+10
		{9741, 9743, 9749, 9753},       // vertical 7.7
	} {
		reqBody := records[seqs[0]-1][44:]
		ackBody := records[seqs[1]-1][44:]
		withoutCounter := append(append([]byte{}, ackBody[:2]...), ackBody[6:]...)
		origin, _, _, _, _, _, _ := decodeFallFull(withoutCounter)
		startClock := u32(ackBody[12:])

		clocks := []uint32{startClock}
		var pts []*api.Waypoint
		var fallSegs []bool
		var stepMs []uint32
		for idx, id := range seqs[2:] {
			raw := records[id-1][44:]
			pos, _, _, _, _, _, _ := decodeFallFull(raw)
			clocks = append(clocks, u32(raw[8:]))
			pts = append(pts, &api.Waypoint{X: pos[0], Y: pos[1], Z: pos[2]})
			isLand := idx == len(seqs[2:])-1
			fallSegs = append(fallSegs, !isLand)
			if isLand {
				stepMs = append(stepMs, 5)
			} else {
				stepMs = append(stepMs, 15)
			}
		}
		clocks = append(clocks, clocks[len(clocks)-1]+10)

		fs := &scriptedSessionClient{clocks: clocks}
		b := &bridge{guid: "10", session: fs, position: origin, positioned: true, runSpeed: 7.0, started: time.Now()}
		if _, err := b.OnPacket(context.Background(), &mod.WorldPacket{Opcode: knockBackOpcode, Payload: reqBody}); err != nil {
			t.Fatal(err)
		}
		waitAckTail(t, b)
		if _, err := b.FollowPath(context.Background(), &api.PathRequest{
			Run:          true,
			Points:       pts,
			FallSegments: fallSegs,
			FallStepMs:   stepMs,
		}); err != nil {
			t.Fatalf("FollowPath replay %v failed: %v", seqs, err)
		}
		sent := fs.snapshot()
		if len(sent) < len(seqs)-1 {
			t.Fatalf("replay %v sent only %d packets", seqs, len(sent))
		}
		for i, id := range seqs[1:] {
			wantOp := u32(records[id-1][40:])
			wantBody := records[id-1][44:]
			if sent[i].Opcode != wantOp || !bytes.Equal(sent[i].Payload, wantBody) {
				t.Fatalf("replay #%d mismatch: op=%#x want=%#x\ngot =%x\nwant=%x",
					id, sent[i].Opcode, wantOp, sent[i].Payload, wantBody)
			}
		}
	}
}

func TestAsqKnockGeneralParity(t *testing.T) {
	records := asqRecords(t, "ASQ_KNOCK_ABC_PKT", "aa27f93049303530d676e3ada1f72c7e228a0660173462a6574f8f3448adbff5")
	u32 := binary.LittleEndian.Uint32

	origCadence := fallHeartbeatCadence
	fallHeartbeatCadence = 10 * time.Millisecond
	defer func() { fallHeartbeatCadence = origCadence }()

	for _, seqs := range [][]int{
		{331, 334, 337, 346}, // SE 330
		{837, 841, 844, 851}, // S 270
		{1227, 1228, 1231},   // N 090
	} {
		reqBody := records[seqs[0]-1][44:]
		ackBody := records[seqs[1]-1][44:]
		withoutCounter := append(append([]byte{}, ackBody[:2]...), ackBody[6:]...)
		origin, _, _, _, _, _, _ := decodeFallFull(withoutCounter)
		startClock := u32(ackBody[12:])

		clocks := []uint32{startClock}
		var pts []*api.Waypoint
		var fallSegs []bool
		var stepMs []uint32
		for _, id := range seqs[2:] {
			raw := records[id-1][44:]
			pos, _, _, _, _, _, _ := decodeFallFull(raw)
			clocks = append(clocks, u32(raw[8:]))
			pts = append(pts, &api.Waypoint{X: pos[0], Y: pos[1], Z: pos[2]})
			fallSegs = append(fallSegs, true)
			stepMs = append(stepMs, 15)
		}

		fs := &scriptedSessionClient{clocks: clocks}
		b := &bridge{guid: "10", session: fs, position: origin, positioned: true, runSpeed: 7.0, started: time.Now()}
		if _, err := b.OnPacket(context.Background(), &mod.WorldPacket{Opcode: knockBackOpcode, Payload: reqBody}); err != nil {
			t.Fatal(err)
		}
		waitAckTail(t, b)
		if _, err := b.FollowPath(context.Background(), &api.PathRequest{
			Run:          true,
			Points:       pts,
			FallSegments: fallSegs,
			FallStepMs:   stepMs,
		}); err != nil {
			t.Fatalf("general FollowPath replay %v failed: %v", seqs, err)
		}
		sent := fs.snapshot()
		if countOpcode(sent, 0xc9) != 0 {
			t.Fatalf("mid-air general replay %v must not emit fake 0x0C9", seqs)
		}
		if len(sent) != len(seqs)-1 {
			t.Fatalf("general replay %v sent %d packets, want %d", seqs, len(sent), len(seqs)-1)
		}
		for i, id := range seqs[1:] {
			wantOp := u32(records[id-1][40:])
			wantBody := records[id-1][44:]
			if sent[i].Opcode != wantOp || !bytes.Equal(sent[i].Payload, wantBody) {
				t.Fatalf("general replay #%d mismatch: op=%#x want=%#x\ngot =%x\nwant=%x",
					id, sent[i].Opcode, wantOp, sent[i].Payload, wantBody)
			}
		}
	}
}

func TestAsqKnockWaterParity(t *testing.T) {
	records := asqRecords(t, "ASQ_KNOCK_WATER_PKT", "2704d1c4d21b2ac03d18e7a0137cfeecc1d21775264e1d15fbba86f26351b23b")
	u32 := binary.LittleEndian.Uint32
	f32 := func(b []byte, off int) float32 { return math.Float32frombits(u32(b[off:])) }

	origCadence := fallHeartbeatCadence
	fallHeartbeatCadence = 10 * time.Millisecond
	defer func() { fallHeartbeatCadence = origCadence }()

	reqBody := records[803-1][44:]
	ackBody := records[804-1][44:]
	hb1Body := records[818-1][44:]
	hb2Body := records[828-1][44:]
	swimBody := records[834-1][44:]

	withoutCounter := append(append([]byte{}, ackBody[:2]...), ackBody[6:]...)
	origin, _, _, _, _, _, _ := decodeFallFull(withoutCounter)
	startClock := u32(ackBody[12:])
	hb1Pos, _, _, _, _, _, _ := decodeFallFull(hb1Body)
	hb2Pos, _, _, _, _, _, _ := decodeFallFull(hb2Body)
	swimPos := [4]float32{f32(swimBody, 12), f32(swimBody, 16), f32(swimBody, 20), f32(swimBody, 24)}
	midWater := [3]float32{0.5 * (hb2Pos[0] + swimPos[0]), 0.5 * (hb2Pos[1] + swimPos[1]), 0.5 * (hb2Pos[2] + swimPos[2])}

	fs := &scriptedSessionClient{
		clocks: []uint32{
			startClock,
			u32(hb1Body[8:]),
			u32(hb2Body[8:]),
			u32(swimBody[8:]),
			u32(swimBody[8:]) + 50,
		},
	}
	b := &bridge{
		guid:       "10",
		session:    fs,
		position:   origin,
		positioned: true,
		runSpeed:   7.0,
		swimSpeed:  4.722222,
		started:    time.Now(),
	}
	if _, err := b.OnPacket(context.Background(), &mod.WorldPacket{Opcode: knockBackOpcode, Payload: reqBody}); err != nil {
		t.Fatal(err)
	}
	waitAckTail(t, b)
	if _, err := b.FollowPath(context.Background(), &api.PathRequest{
		Run: true,
		Points: []*api.Waypoint{
			{X: hb1Pos[0], Y: hb1Pos[1], Z: hb1Pos[2]},
			{X: hb2Pos[0], Y: hb2Pos[1], Z: hb2Pos[2]},
			{X: midWater[0], Y: midWater[1], Z: midWater[2]},
			{X: swimPos[0], Y: swimPos[1], Z: swimPos[2]},
		},
		FallSegments: []bool{true, true, true, false},
		SwimSegments: []bool{false, false, false, true},
		FallStepMs:   []uint32{15, 15, 5, 5},
	}); err != nil {
		t.Fatalf("FollowPath water replay failed: %v", err)
	}
	sent := fs.snapshot()
	if countOpcode(sent, 0xc9) != 0 {
		t.Fatalf("Crystal Lake knock-water must never emit 0x0C9, got %d", countOpcode(sent, 0xc9))
	}
	if len(sent) < 4 {
		t.Fatalf("expected >=4 packets (0x0F0, 0x0EE, 0x0EE, 0x0CA), got %d", len(sent))
	}
	for i, want := range []struct {
		id   int
		op   uint32
		body []byte
	}{
		{804, knockBackAckOpcode, ackBody},
		{818, 0xee, hb1Body},
		{828, 0xee, hb2Body},
		{834, 0xca, swimBody},
	} {
		if sent[i].Opcode != want.op || !bytes.Equal(sent[i].Payload, want.body) {
			t.Fatalf("water replay #%d mismatch: op=%#x want=%#x\ngot =%x\nwant=%x",
				want.id, sent[i].Opcode, want.op, sent[i].Payload, want.body)
		}
	}
}

func buildForceRootOrder(guid uint64, counter uint32) []byte {
	out := appendPackedGUID(nil, guid)
	return binary.LittleEndian.AppendUint32(out, counter)
}

func TestKnockComboStructural(t *testing.T) {
	u32 := binary.LittleEndian.Uint32

	t.Run("mid_flight_root_sets_pending_root_lands_rooted_and_unroots_cleanly", func(t *testing.T) {
		origCadence := fallHeartbeatCadence
		fallHeartbeatCadence = 10 * time.Millisecond
		defer func() { fallHeartbeatCadence = origCadence }()

		origin := [4]float32{-9083.849609, -182.028, 74.340909, 0}
		midRoot := [4]float32{-9086.1895, -182.028, 76.1528, 0}
		hbPos := [4]float32{-9091.1895, -182.028, 76.4843, 0}
		landPos := [4]float32{-9095.7354, -182.028, 72.5994, 0}

		var b *bridge
		fs := &scriptedSessionClient{
			clocks: []uint32{1810019072, 1810019306, 1810019806, 1810020261, 1810021555},
		}
		b = &bridge{guid: "10", session: fs, position: origin, positioned: true, runSpeed: 7.0, started: time.Now()}

		// 1. 0x0EF -> 52B 0x0F0 (0x00005001)
		if _, err := b.OnPacket(context.Background(), &mod.WorldPacket{
			Opcode:  knockBackOpcode,
			Payload: buildKnockBackOrder(10, 1, -1, 0, 10.0, -10.0),
		}); err != nil {
			t.Fatal(err)
		}
		waitAckTail(t, b)

		// 2. Chunk 1 reaches mid-air point; then mid-flight 0x0E8 arrives!
		if _, err := b.FollowPath(context.Background(), &api.PathRequest{
			Run:          true,
			Points:       []*api.Waypoint{{X: midRoot[0], Y: midRoot[1], Z: midRoot[2]}},
			FallSegments: []bool{true},
			FallStepMs:   []uint32{5},
		}); err != nil {
			t.Fatalf("chunk 1 failed: %v", err)
		}
		// Reset scripted clock index so 0x0E9 gets 1810019306 (dt=234ms), 0x0EE gets 1810019806, 0x0C9 gets 1810020261.
		fs.mu.Lock()
		fs.clocks = []uint32{1810019306, 1810019806, 1810020261, 1810021555}
		fs.idx = 0
		fs.sent = fs.sent[:1] // keep only 0x0F0 for clean index assertions below
		fs.mu.Unlock()

		if _, err := b.OnPacket(context.Background(), &mod.WorldPacket{
			Opcode:  0x0e8,
			Payload: buildForceRootOrder(10, 2),
		}); err != nil {
			t.Fatal(err)
		}
		waitAckTail(t, b)

		// Must NOT be rooted/frozen mid-air; must hold pendingRoot (0x105001).
		b.mu.Lock()
		rootedMid := b.rooted
		flagsMid := b.moveFlags
		b.mu.Unlock()
		if rootedMid || flagsMid != knockFlags|pendingRoot {
			t.Fatalf("mid-air 0x0E8 state wrong: rooted=%v flags=%#x want false/%#x", rootedMid, flagsMid, knockFlags|pendingRoot)
		}

		// 3. Chunk 2 continues knockback arc to ground (0x0EE fl=0x105001 -> 0x0C9 fl=0x800, ZERO 0x0B7).
		// Intermediate descending point keeps every segment |dz| <= 3.0 yd.
		midDesc := [3]float32{0.5 * (hbPos[0] + landPos[0]), 0.5 * (hbPos[1] + landPos[1]), 0.5 * (hbPos[2] + landPos[2])}
		if _, err := b.FollowPath(context.Background(), &api.PathRequest{
			Run: true,
			Points: []*api.Waypoint{
				{X: hbPos[0], Y: hbPos[1], Z: hbPos[2]},
				{X: midDesc[0], Y: midDesc[1], Z: midDesc[2]},
				{X: landPos[0], Y: landPos[1], Z: landPos[2]},
			},
			FallSegments: []bool{true, true, false},
			FallStepMs:   []uint32{15, 5, 5},
		}); err != nil {
			t.Fatalf("chunk 2 failed: %v", err)
		}

		b.mu.Lock()
		rootedLand := b.rooted
		flagsLand := b.moveFlags
		b.mu.Unlock()
		if !rootedLand || flagsLand != moveRoot {
			t.Fatalf("post-landing root state wrong: rooted=%v flags=%#x want true/%#x", rootedLand, flagsLand, moveRoot)
		}

		// 4. Poll exposes RootedAt at landPos -> confirm ground contact -> 0x0EA emits 52B 0x0EB (0x1000) + 32B 0x0C9 (0x0).
		page, err := b.Poll(context.Background(), &api.PollRequest{After: 0})
		if err != nil || page.RootedAt == nil {
			t.Fatalf("expected RootedAt after pendingRoot landing, got page=%+v err=%v", page, err)
		}
		floorZ := landPos[2]
		page.RootedAt.FloorZ = &floorZ
		if _, err := b.Poll(context.Background(), &api.PollRequest{After: page.LastSequence, Support: page.RootedAt}); err != nil {
			t.Fatal(err)
		}
		if _, err := b.OnPacket(context.Background(), &mod.WorldPacket{
			Opcode:  0x0ea,
			Payload: buildForceRootOrder(10, 3),
		}); err != nil {
			t.Fatal(err)
		}
		waitAckTail(t, b)

		sent := fs.snapshot()
		if countOpcode(sent, 0xb7) != 0 {
			t.Fatalf("expected zero 0x0B7 stop packets during knock+root, got %d", countOpcode(sent, 0xb7))
		}
		if len(sent) != 6 {
			t.Fatalf("expected 6 packets (0x0F0, 0x0E9, 0x0EE, 0x0C9, 0x0EB, 0x0C9), got %d", len(sent))
		}
		if sent[0].Opcode != 0x0f0 || u32(sent[0].Payload[6:10]) != knockFlags {
			t.Fatalf("sent[0] want 0x0F0 fl=%#x, got op=%#x fl=%#x", knockFlags, sent[0].Opcode, u32(sent[0].Payload[6:10]))
		}
		if sent[1].Opcode != 0x0e9 || len(sent[1].Payload) != 52 || u32(sent[1].Payload[6:10]) != knockFlags|pendingRoot || u32(sent[1].Payload[32:36]) != 234 {
			t.Fatalf("sent[1] want 52B 0x0E9 fl=%#x fall=234, got op=%#x len=%d fl=%#x fall=%d",
				knockFlags|pendingRoot, sent[1].Opcode, len(sent[1].Payload), u32(sent[1].Payload[6:10]), u32(sent[1].Payload[32:36]))
		}
		if sent[2].Opcode != 0x0ee || len(sent[2].Payload) != 48 || u32(sent[2].Payload[2:6]) != knockFlags|pendingRoot || u32(sent[2].Payload[28:32]) != 734 {
			t.Fatalf("sent[2] want 48B 0x0EE fl=%#x fall=734, got op=%#x len=%d fl=%#x fall=%d",
				knockFlags|pendingRoot, sent[2].Opcode, len(sent[2].Payload), u32(sent[2].Payload[2:6]), u32(sent[2].Payload[28:32]))
		}
		if sent[3].Opcode != 0x0c9 || len(sent[3].Payload) != 32 || u32(sent[3].Payload[2:6]) != moveRoot || u32(sent[3].Payload[28:32]) != 1189 {
			t.Fatalf("sent[3] want 32B 0x0C9 fl=%#x fall=1189, got op=%#x len=%d fl=%#x fall=%d",
				moveRoot, sent[3].Opcode, len(sent[3].Payload), u32(sent[3].Payload[2:6]), u32(sent[3].Payload[28:32]))
		}
		if sent[4].Opcode != 0x0eb || len(sent[4].Payload) != 52 || u32(sent[4].Payload[6:10]) != moveFalling {
			t.Fatalf("sent[4] want 52B 0x0EB fl=%#x, got op=%#x len=%d fl=%#x",
				moveFalling, sent[4].Opcode, len(sent[4].Payload), u32(sent[4].Payload[6:10]))
		}
		if sent[5].Opcode != 0x0c9 || len(sent[5].Payload) != 32 || u32(sent[5].Payload[2:6]) != 0 || u32(sent[5].Payload[8:12]) != u32(sent[4].Payload[12:16]) {
			t.Fatalf("sent[5] want 32B 0x0C9 fl=0 same clock as 0x0EB, got op=%#x len=%d fl=%#x",
				sent[5].Opcode, len(sent[5].Payload), u32(sent[5].Payload[2:6]))
		}
	})

	t.Run("stunned_knockback_converts_root_to_pending_root_and_lands_rooted", func(t *testing.T) {
		origCadence := fallHeartbeatCadence
		fallHeartbeatCadence = 10 * time.Millisecond
		defer func() { fallHeartbeatCadence = origCadence }()

		origin := [4]float32{-9083.849609, -182.028, 74.340909, 0}
		hb1 := [4]float32{-9088.8496, -182.028, 76.9295, 0}
		hb2 := [4]float32{-9093.8496, -182.028, 74.6954, 0}
		land := [4]float32{-9095.7363, -182.028, 72.5988, 0}

		fs := &scriptedSessionClient{
			clocks: []uint32{1810089706, 1810090988, 1810091488, 1810091988, 1810092177, 1810092555},
		}
		b := &bridge{guid: "10", session: fs, position: origin, positioned: true, runSpeed: 7.0, started: time.Now()}

		// 1. Stun (.aura 853) sends 0x0E8 -> 36B 0x0E9 fl=0x800
		if _, err := b.OnPacket(context.Background(), &mod.WorldPacket{
			Opcode:  0x0e8,
			Payload: buildForceRootOrder(10, 5),
		}); err != nil {
			t.Fatal(err)
		}
		waitAckTail(t, b)

		// 2. 0x0EF arrives while rooted -> 52B 0x0F0 fl=0x105001 (NOT dropped!)
		if _, err := b.OnPacket(context.Background(), &mod.WorldPacket{
			Opcode:  knockBackOpcode,
			Payload: buildKnockBackOrder(10, 6, -1, 0, 10.0, -10.0),
		}); err != nil {
			t.Fatal(err)
		}
		waitAckTail(t, b)

		// 3. FollowPath executes full parabolic arc and lands rooted (0x0C9 fl=0x800).
		if _, err := b.FollowPath(context.Background(), &api.PathRequest{
			Run: true,
			Points: []*api.Waypoint{
				{X: hb1[0], Y: hb1[1], Z: hb1[2]},
				{X: hb2[0], Y: hb2[1], Z: hb2[2]},
				{X: land[0], Y: land[1], Z: land[2]},
			},
			FallSegments: []bool{true, true, false},
			FallStepMs:   []uint32{15, 15, 5},
		}); err != nil {
			t.Fatalf("stunned knock FollowPath failed: %v", err)
		}

		// 4. Confirm ground support -> 0x0EA unroots cleanly (0x0EB fl=0x1000 + 0x0C9 fl=0x0).
		page, err := b.Poll(context.Background(), &api.PollRequest{After: 0})
		if err != nil || page.RootedAt == nil {
			t.Fatalf("expected RootedAt after stunned knock landing, got page=%+v err=%v", page, err)
		}
		floorZ := land[2]
		page.RootedAt.FloorZ = &floorZ
		if _, err := b.Poll(context.Background(), &api.PollRequest{After: page.LastSequence, Support: page.RootedAt}); err != nil {
			t.Fatal(err)
		}
		if _, err := b.OnPacket(context.Background(), &mod.WorldPacket{
			Opcode:  0x0ea,
			Payload: buildForceRootOrder(10, 7),
		}); err != nil {
			t.Fatal(err)
		}
		waitAckTail(t, b)

		sent := fs.snapshot()
		if countOpcode(sent, 0xb7) != 0 {
			t.Fatalf("expected zero 0x0B7 stop packets during stun+knock, got %d", countOpcode(sent, 0xb7))
		}
		if len(sent) != 7 {
			t.Fatalf("expected 7 packets (0x0E9, 0x0F0, 0x0EE, 0x0EE, 0x0C9, 0x0EB, 0x0C9), got %d", len(sent))
		}
		if sent[0].Opcode != 0x0e9 || u32(sent[0].Payload[6:10]) != moveRoot {
			t.Fatalf("sent[0] want 0x0E9 fl=0x800, got op=%#x fl=%#x", sent[0].Opcode, u32(sent[0].Payload[6:10]))
		}
		if sent[1].Opcode != 0x0f0 || len(sent[1].Payload) != 52 || u32(sent[1].Payload[6:10]) != knockFlags|pendingRoot {
			t.Fatalf("sent[1] want 52B 0x0F0 fl=%#x, got op=%#x len=%d fl=%#x",
				knockFlags|pendingRoot, sent[1].Opcode, len(sent[1].Payload), u32(sent[1].Payload[6:10]))
		}
		if sent[2].Opcode != 0x0ee || u32(sent[2].Payload[2:6]) != knockFlags|pendingRoot || u32(sent[2].Payload[28:32]) != 500 {
			t.Fatalf("sent[2] want 0x0EE fl=%#x fall=500, got op=%#x fl=%#x fall=%d",
				knockFlags|pendingRoot, sent[2].Opcode, u32(sent[2].Payload[2:6]), u32(sent[2].Payload[28:32]))
		}
		if sent[3].Opcode != 0x0ee || u32(sent[3].Payload[2:6]) != knockFlags|pendingRoot || u32(sent[3].Payload[28:32]) != 1000 {
			t.Fatalf("sent[3] want 0x0EE fl=%#x fall=1000, got op=%#x fl=%#x fall=%d",
				knockFlags|pendingRoot, sent[3].Opcode, u32(sent[3].Payload[2:6]), u32(sent[3].Payload[28:32]))
		}
		if sent[4].Opcode != 0x0c9 || u32(sent[4].Payload[2:6]) != moveRoot || u32(sent[4].Payload[28:32]) != 1189 {
			t.Fatalf("sent[4] want 0x0C9 fl=0x800 fall=1189, got op=%#x fl=%#x fall=%d",
				sent[4].Opcode, u32(sent[4].Payload[2:6]), u32(sent[4].Payload[28:32]))
		}
		if sent[5].Opcode != 0x0eb || u32(sent[5].Payload[6:10]) != moveFalling {
			t.Fatalf("sent[5] want 0x0EB fl=0x1000, got op=%#x fl=%#x", sent[5].Opcode, u32(sent[5].Payload[6:10]))
		}
		if sent[6].Opcode != 0x0c9 || u32(sent[6].Payload[2:6]) != 0 {
			t.Fatalf("sent[6] want 0x0C9 fl=0, got op=%#x fl=%#x", sent[6].Opcode, u32(sent[6].Payload[2:6]))
		}
	})

	t.Run("mid_flight_unroot_clears_pending_root_and_lands_unrooted", func(t *testing.T) {
		origCadence := fallHeartbeatCadence
		fallHeartbeatCadence = 10 * time.Millisecond
		defer func() { fallHeartbeatCadence = origCadence }()

		origin := [4]float32{0, 0, 10, 0}
		hb := [4]float32{-5, 0, 12, 0}
		land := [4]float32{-10, 0, 10, 0}
		fs := &scriptedSessionClient{clocks: []uint32{50000, 50100, 50250, 50500, 51000}}
		b := &bridge{guid: "10", session: fs, position: origin, positioned: true, runSpeed: 7.0, started: time.Now()}

		if _, err := b.OnPacket(context.Background(), &mod.WorldPacket{
			Opcode:  knockBackOpcode,
			Payload: buildKnockBackOrder(10, 1, -1, 0, 10.0, -10.0),
		}); err != nil {
			t.Fatal(err)
		}
		waitAckTail(t, b)
		if _, err := b.OnPacket(context.Background(), &mod.WorldPacket{
			Opcode:  0x0e8,
			Payload: buildForceRootOrder(10, 2),
		}); err != nil {
			t.Fatal(err)
		}
		waitAckTail(t, b)
		if _, err := b.OnPacket(context.Background(), &mod.WorldPacket{
			Opcode:  0x0ea,
			Payload: buildForceRootOrder(10, 3),
		}); err != nil {
			t.Fatal(err)
		}
		waitAckTail(t, b)

		if _, err := b.FollowPath(context.Background(), &api.PathRequest{
			Run: true,
			Points: []*api.Waypoint{
				{X: hb[0], Y: hb[1], Z: hb[2]},
				{X: land[0], Y: land[1], Z: land[2]},
			},
			FallSegments: []bool{true, false},
			FallStepMs:   []uint32{15, 5},
		}); err != nil {
			t.Fatalf("mid-air unroot FollowPath failed: %v", err)
		}

		sent := fs.snapshot()
		if len(sent) != 5 {
			t.Fatalf("expected 5 packets (0x0F0, 0x0E9, 0x0EB, 0x0EE, 0x0C9), got %d", len(sent))
		}
		if sent[1].Opcode != 0x0e9 || u32(sent[1].Payload[6:10]) != knockFlags|pendingRoot || u32(sent[1].Payload[32:36]) != 100 {
			t.Fatalf("sent[1] want 0x0E9 fl=%#x fall=100, got op=%#x fl=%#x fall=%d",
				knockFlags|pendingRoot, sent[1].Opcode, u32(sent[1].Payload[6:10]), u32(sent[1].Payload[32:36]))
		}
		if sent[2].Opcode != 0x0eb || u32(sent[2].Payload[6:10]) != knockFlags || u32(sent[2].Payload[32:36]) != 250 {
			t.Fatalf("sent[2] want 0x0EB fl=%#x fall=250, got op=%#x fl=%#x fall=%d",
				knockFlags, sent[2].Opcode, u32(sent[2].Payload[6:10]), u32(sent[2].Payload[32:36]))
		}
		if sent[3].Opcode != 0x0ee || u32(sent[3].Payload[2:6]) != knockFlags {
			t.Fatalf("sent[3] want 0x0EE fl=%#x, got op=%#x fl=%#x", knockFlags, sent[3].Opcode, u32(sent[3].Payload[2:6]))
		}
		if sent[4].Opcode != 0x0c9 || u32(sent[4].Payload[2:6]) != 0 || b.isRooted() {
			t.Fatalf("sent[4] want 0x0C9 fl=0 rooted=false, got op=%#x fl=%#x rooted=%v",
				sent[4].Opcode, u32(sent[4].Payload[2:6]), b.isRooted())
		}
	})

	t.Run("grounded_root_clears_stale_pending_stop", func(t *testing.T) {
		fs := &scriptedSessionClient{clocks: []uint32{9000, 9100}}
		b := &bridge{guid: "10", session: fs, position: [4]float32{1, 2, 3, 0}, positioned: true, moveFlags: movePendingStop, started: time.Now()}
		if _, err := b.OnPacket(context.Background(), &mod.WorldPacket{Opcode: 0x0e8, Payload: buildForceRootOrder(10, 1)}); err != nil {
			t.Fatal(err)
		}
		waitAckTail(t, b)
		if _, err := b.OnPacket(context.Background(), &mod.WorldPacket{Opcode: 0x0ea, Payload: buildForceRootOrder(10, 2)}); err != nil {
			t.Fatal(err)
		}
		waitAckTail(t, b)
		sent := fs.snapshot()
		if len(sent) != 2 || u32(sent[0].Payload[6:10]) != moveRoot || u32(sent[1].Payload[6:10]) != 0 {
			t.Fatalf("stale 0x4000 leaked into root/unroot ACKs: len=%d fl0=%#x fl1=%#x",
				len(sent), u32(sent[0].Payload[6:10]), u32(sent[1].Payload[6:10]))
		}
	})
}

// TestAsqKnockComboParity verifies exact byte-for-byte wire parity against
// B-machine original WoW 3.3.5a (12340) capture asq_20261225_knock_combo_ref01.pkt:
// - Scenario A (Mid-flight Root during Knockback): #384->#386, #389->#391, #397, #401, #412->#415+#416
// - Scenario B (Stun + Knockback): #695->#701, #710->#711, #712, #718, #720, #723->#725+#728
func TestAsqKnockComboParity(t *testing.T) {
	records := asqRecords(t, "ASQ_KNOCK_COMBO_PKT", "81af491c6dc6072395d7a0454800467d02a40f64a3f1926f790c420589d2e7d0")
	u32 := binary.LittleEndian.Uint32

	origCadence := fallHeartbeatCadence
	fallHeartbeatCadence = 10 * time.Millisecond
	defer func() { fallHeartbeatCadence = origCadence }()

	t.Run("scenario_a_mid_flight_root", func(t *testing.T) {
		kbReq := records[384-1][44:]
		kbAck := records[386-1][44:]
		rootReq := records[389-1][44:]
		rootAck := records[391-1][44:]
		hbBody := records[397-1][44:]
		landBody := records[401-1][44:]
		unrootReq := records[412-1][44:]
		unrootAck := records[415-1][44:]
		unrootLand := records[416-1][44:]

		stripCounter := func(ack []byte) []byte { return append(append([]byte{}, ack[:2]...), ack[6:]...) }
		origin, _, _, _, _, _, _ := decodeFallFull(stripCounter(kbAck))
		rootPos, _, _, _, _, _, _ := decodeFallFull(stripCounter(rootAck))
		hbPos, _, _, _, _, _, _ := decodeFallFull(hbBody)
		landPos, _, _, _, _, _, _ := decodeFallFull(landBody)

		fs := &scriptedSessionClient{clocks: []uint32{u32(kbAck[12:]), u32(rootAck[12:])}}
		b := &bridge{guid: "10", session: fs, position: origin, positioned: true, runSpeed: 7.0, started: time.Now()}

		// 1. #384 SMSG 0x0EF -> #386 CMSG 0x0F0
		if _, err := b.OnPacket(context.Background(), &mod.WorldPacket{Opcode: knockBackOpcode, Payload: kbReq}); err != nil {
			t.Fatal(err)
		}
		waitAckTail(t, b)
		if got := fs.snapshot(); len(got) != 1 || got[0].Opcode != 0x0f0 || !bytes.Equal(got[0].Payload, kbAck) {
			t.Fatalf("#386 0x0F0 mismatch:\ngot =%x\nwant=%x", got[0].Payload, kbAck)
		}

		// 2. Advance airborne position to #391 mid-air coordinates (t=234ms) without sending an extra HB,
		// then inject #389 SMSG 0x0E8 -> verify exact 52B #391 CMSG 0x0E9!
		b.action.Lock()
		if err := b.adoptKnockFall(context.Background()); err != nil {
			b.action.Unlock()
			t.Fatal(err)
		}
		if _, ok := b.publishAirborneFlags(rootPos, knockFlags, 234, 0); !ok {
			b.action.Unlock()
			t.Fatal("publishAirborneFlags failed")
		}
		b.action.Unlock()

		if _, err := b.OnPacket(context.Background(), &mod.WorldPacket{Opcode: 0x0e8, Payload: rootReq}); err != nil {
			t.Fatal(err)
		}
		waitAckTail(t, b)
		if got := fs.snapshot(); len(got) != 2 || got[1].Opcode != 0x0e9 || !bytes.Equal(got[1].Payload, rootAck) {
			t.Fatalf("#391 0x0E9 mismatch:\ngot =%x\nwant=%x", got[1].Payload, rootAck)
		}

		// 3. Continue knockback arc -> #397 0x0EE + #401 0x0C9 (fl=0x800, ZERO 0x0B7)
		// Intermediate descending point keeps every segment |dz| <= 3.0 yd without an extra HB.
		midDesc := [3]float32{0.5 * (hbPos[0] + landPos[0]), 0.5 * (hbPos[1] + landPos[1]), 0.5 * (hbPos[2] + landPos[2])}
		fs.mu.Lock()
		fs.clocks = []uint32{u32(hbBody[8:]), u32(landBody[8:]), u32(unrootAck[12:])}
		fs.idx = 0
		fs.mu.Unlock()
		if _, err := b.FollowPath(context.Background(), &api.PathRequest{
			Run: true,
			Points: []*api.Waypoint{
				{X: hbPos[0], Y: hbPos[1], Z: hbPos[2]},
				{X: midDesc[0], Y: midDesc[1], Z: midDesc[2]},
				{X: landPos[0], Y: landPos[1], Z: landPos[2]},
			},
			FallSegments: []bool{true, true, false},
			FallStepMs:   []uint32{15, 4, 5},
		}); err != nil {
			t.Fatalf("Scenario A FollowPath failed: %v", err)
		}

		// 4. Confirm dry ground support at #401 -> #412 SMSG 0x0EA -> #415 0x0EB + #416 0x0C9
		page, err := b.Poll(context.Background(), &api.PollRequest{After: 0})
		if err != nil || page.RootedAt == nil {
			t.Fatalf("Scenario A missing RootedAt: %+v %v", page, err)
		}
		floorZ := float32(72.59972) // #449 GroundZ/FloorZ
		page.RootedAt.FloorZ = &floorZ
		if _, err := b.Poll(context.Background(), &api.PollRequest{After: page.LastSequence, Support: page.RootedAt}); err != nil {
			t.Fatal(err)
		}
		if _, err := b.OnPacket(context.Background(), &mod.WorldPacket{Opcode: 0x0ea, Payload: unrootReq}); err != nil {
			t.Fatal(err)
		}
		waitAckTail(t, b)

		sent := fs.snapshot()
		wants := []struct {
			seq  int
			op   uint32
			body []byte
		}{
			{386, 0x0f0, kbAck},
			{391, 0x0e9, rootAck},
			{397, 0x0ee, hbBody},
			{401, 0x0c9, landBody},
			{415, 0x0eb, unrootAck},
			{416, 0x0c9, unrootLand},
		}
		if len(sent) != len(wants) {
			t.Fatalf("Scenario A sent %d packets, want %d", len(sent), len(wants))
		}
		for i, w := range wants {
			if sent[i].Opcode != w.op || !bytes.Equal(sent[i].Payload, w.body) {
				t.Fatalf("Scenario A #%d mismatch: op=%#x want=%#x\ngot =%x\nwant=%x",
					w.seq, sent[i].Opcode, w.op, sent[i].Payload, w.body)
			}
		}
	})

	t.Run("scenario_b_stun_plus_knockback", func(t *testing.T) {
		rootReq := records[695-1][44:]
		rootAck := records[701-1][44:]
		kbReq := records[710-1][44:]
		kbAck := records[711-1][44:]
		hb1Body := records[712-1][44:]
		hb2Body := records[718-1][44:]
		landBody := records[720-1][44:]
		unrootReq := records[723-1][44:]
		unrootAck := records[725-1][44:]
		unrootLand := records[728-1][44:]

		stripCounter := func(ack []byte) []byte { return append(append([]byte{}, ack[:2]...), ack[6:]...) }
		origin, _, _, _, _, _, _ := decodeFallFull(stripCounter(kbAck))
		hb1Pos, _, _, _, _, _, _ := decodeFallFull(hb1Body)
		hb2Pos, _, _, _, _, _, _ := decodeFallFull(hb2Body)
		landPos, _, _, _, _, _, _ := decodeFallFull(landBody)

		fs := &scriptedSessionClient{
			clocks: []uint32{
				u32(rootAck[12:]),
				u32(kbAck[12:]),
				u32(hb1Body[8:]),
				u32(hb2Body[8:]),
				u32(landBody[8:]),
				u32(unrootAck[12:]),
			},
		}
		b := &bridge{guid: "10", session: fs, position: origin, positioned: true, runSpeed: 7.0, started: time.Now()}

		// 1. #695 SMSG 0x0E8 (from .aura 853 Stun) -> #701 CMSG 0x0E9 (36B fl=0x800)
		if _, err := b.OnPacket(context.Background(), &mod.WorldPacket{Opcode: 0x0e8, Payload: rootReq}); err != nil {
			t.Fatal(err)
		}
		waitAckTail(t, b)

		// 2. #710 SMSG 0x0EF while rooted -> #711 CMSG 0x0F0 (52B fl=0x105001)
		if _, err := b.OnPacket(context.Background(), &mod.WorldPacket{Opcode: knockBackOpcode, Payload: kbReq}); err != nil {
			t.Fatal(err)
		}
		waitAckTail(t, b)

		// 3. FollowPath executes parabolic arc -> #712 0x0EE, #718 0x0EE, #720 0x0C9 (fl=0x800)
		if _, err := b.FollowPath(context.Background(), &api.PathRequest{
			Run: true,
			Points: []*api.Waypoint{
				{X: hb1Pos[0], Y: hb1Pos[1], Z: hb1Pos[2]},
				{X: hb2Pos[0], Y: hb2Pos[1], Z: hb2Pos[2]},
				{X: landPos[0], Y: landPos[1], Z: landPos[2]},
			},
			FallSegments: []bool{true, true, false},
			FallStepMs:   []uint32{15, 15, 5},
		}); err != nil {
			t.Fatalf("Scenario B FollowPath failed: %v", err)
		}

		// 4. Confirm dry ground support at #720 -> #723 SMSG 0x0EA -> #725 0x0EB + #728 0x0C9
		page, err := b.Poll(context.Background(), &api.PollRequest{After: 0})
		if err != nil || page.RootedAt == nil {
			t.Fatalf("Scenario B missing RootedAt: %+v %v", page, err)
		}
		floorZ := float32(72.59972) // #764 GroundZ/FloorZ
		page.RootedAt.FloorZ = &floorZ
		if _, err := b.Poll(context.Background(), &api.PollRequest{After: page.LastSequence, Support: page.RootedAt}); err != nil {
			t.Fatal(err)
		}
		if _, err := b.OnPacket(context.Background(), &mod.WorldPacket{Opcode: 0x0ea, Payload: unrootReq}); err != nil {
			t.Fatal(err)
		}
		waitAckTail(t, b)

		sent := fs.snapshot()
		wants := []struct {
			seq  int
			op   uint32
			body []byte
		}{
			{701, 0x0e9, rootAck},
			{711, 0x0f0, kbAck},
			{712, 0x0ee, hb1Body},
			{718, 0x0ee, hb2Body},
			{720, 0x0c9, landBody},
			{725, 0x0eb, unrootAck},
			{728, 0x0c9, unrootLand},
		}
		if len(sent) != len(wants) {
			t.Fatalf("Scenario B sent %d packets, want %d", len(sent), len(wants))
		}
		for i, w := range wants {
			if sent[i].Opcode != w.op || !bytes.Equal(sent[i].Payload, w.body) {
				t.Fatalf("Scenario B #%d mismatch: op=%#x want=%#x\ngot =%x\nwant=%x",
					w.seq, sent[i].Opcode, w.op, sent[i].Payload, w.body)
			}
		}
	})
}
