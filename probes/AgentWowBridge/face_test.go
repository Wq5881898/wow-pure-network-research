package main

import (
	"context"
	"encoding/binary"
	"math"
	"testing"
	"time"

	api "wow-research/bridge/api"
)

func decodeMoveHeader(t *testing.T, payload []byte) (flags uint32, pos [4]float32) {
	t.Helper()
	_, off, ok := readPackedGUID(payload)
	if !ok || off+4+2+4+16 > len(payload) {
		t.Fatalf("short movement payload len=%d off=%d", len(payload), off)
	}
	flags = binary.LittleEndian.Uint32(payload[off : off+4])
	posOff := off + 4 + 2 + 4
	for i := 0; i < 4; i++ {
		pos[i] = math.Float32frombits(binary.LittleEndian.Uint32(payload[posOff+i*4 : posOff+i*4+4]))
	}
	return flags, pos
}

func TestSmoothTurnOpcodeAndDirectionSelection(t *testing.T) {
	// Verify exact AzerothCore Opcodes.h:211-220 & UnitDefines.h:372-380 constants.
	if opMoveStartBackward != 0x0b6 || opMoveStop != 0x0b7 ||
		opMoveStartStrafeLeft != 0x0b8 || opMoveStartStrafeRight != 0x0b9 || opMoveStopStrafe != 0x0ba ||
		opMoveStartTurnLeft != 0x0bc || opMoveStartTurnRight != 0x0bd || opMoveStopTurn != 0x0be {
		t.Fatalf("movement opcodes mismatch AzerothCore Opcodes.h")
	}
	if moveBackward != 0x02 || moveStrafeLeft != 0x04 || moveStrafeRight != 0x08 ||
		moveTurnLeft != 0x10 || moveTurnRight != 0x20 {
		t.Fatalf("movement flags mismatch AzerothCore UnitDefines.h")
	}

	cases := []struct {
		name      string
		from      float64
		to        float64
		wantOp    uint32
		wantFlag  uint32
		wantDelta float64
	}{
		{"ccw_quarter_turn_left", 0.0, math.Pi / 2, opMoveStartTurnLeft, moveTurnLeft, math.Pi / 2},
		{"cw_quarter_turn_right", math.Pi / 2, 0.0, opMoveStartTurnRight, moveTurnRight, -math.Pi / 2},
		{"wrap_across_zero_left", 2*math.Pi - 0.3, 0.3, opMoveStartTurnLeft, moveTurnLeft, 0.6},
		{"wrap_across_zero_right", 0.3, 2*math.Pi - 0.3, opMoveStartTurnRight, moveTurnRight, -0.6},
		{"exact_pi_prefers_left", 0.0, math.Pi, opMoveStartTurnLeft, moveTurnLeft, math.Pi},
		{"already_aligned_noop", 1.25, 1.25 + 1e-6, 0, 0, 0},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			op, flag, delta, dur := planSmoothTurn(tc.from, tc.to, defaultTurnRate)
			if op != tc.wantOp || flag != tc.wantFlag {
				t.Fatalf("got op=%#x flag=%#x want op=%#x flag=%#x", op, flag, tc.wantOp, tc.wantFlag)
			}
			if math.Abs(delta-tc.wantDelta) > 1e-5 {
				t.Fatalf("got delta=%f want %f", delta, tc.wantDelta)
			}
			if tc.wantOp != 0 {
				wantDur := math.Abs(tc.wantDelta) / defaultTurnRate
				if math.Abs(dur.Seconds()-wantDur) > 0.002 {
					t.Fatalf("got dur=%v want ~%.4fs", dur, wantDur)
				}
			}
		})
	}
}

func TestMutuallyExclusiveTurnStrafeBackwardFlags(t *testing.T) {
	// Setting turn left clears turn right, and vice versa.
	f := applyTurnFlag(moveWalking|moveTurnRight, moveTurnLeft)
	if f&(moveTurnLeft|moveTurnRight) != moveTurnLeft || f&moveWalking == 0 {
		t.Fatalf("expected exclusive moveTurnLeft with walking preserved, got %#x", f)
	}
	f = applyTurnFlag(f, moveTurnRight)
	if f&(moveTurnLeft|moveTurnRight) != moveTurnRight {
		t.Fatalf("expected exclusive moveTurnRight, got %#x", f)
	}
	if cleared := clearTurnFlags(f); cleared&moveMaskTurning != 0 || cleared&moveWalking == 0 {
		t.Fatalf("clearTurnFlags failed: %#x", cleared)
	}

	// Setting strafe left clears strafe right, and vice versa.
	s := applyStrafeFlag(moveStrafeRight, moveStrafeLeft)
	if s&moveMaskStrafe != moveStrafeLeft {
		t.Fatalf("expected exclusive moveStrafeLeft, got %#x", s)
	}
	s = applyStrafeFlag(s, moveStrafeRight)
	if s&moveMaskStrafe != moveStrafeRight {
		t.Fatalf("expected exclusive moveStrafeRight, got %#x", s)
	}
	if cleared := clearStrafeFlags(s); cleared&moveMaskStrafe != 0 {
		t.Fatalf("clearStrafeFlags failed: %#x", cleared)
	}

	// Setting backward clears forward.
	bk := applyBackwardFlag(moveForward | moveWalking)
	if bk&moveForward != 0 || bk&moveBackward == 0 || bk&moveWalking == 0 {
		t.Fatalf("expected exclusive moveBackward, got %#x", bk)
	}
	if cleared := clearBackwardFlag(bk); cleared&moveBackward != 0 || cleared&moveWalking == 0 {
		t.Fatalf("clearBackwardFlag failed: %#x", cleared)
	}
}

func TestSmoothFaceLeftRightAndStopTurnCleanup(t *testing.T) {
	oldTick, oldHB := smoothMoveTick, smoothHeartbeatInterval
	smoothMoveTick = 5 * time.Millisecond
	smoothHeartbeatInterval = 15 * time.Millisecond
	defer func() {
		smoothMoveTick = oldTick
		smoothHeartbeatInterval = oldHB
	}()

	t.Run("turn_left_with_live_turn_rate_and_stop_turn", func(t *testing.T) {
		fs := &recordingSessionClient{clockMs: 1000}
		b := &bridge{
			guid:       "10",
			session:    fs,
			position:   [4]float32{10, 20, 5, 0.2},
			positioned: true,
			turnRate:   20.0, // fast live turnRate for deterministic short test
		}
		if err := b.smoothFace(context.Background(), 1.2); err != nil {
			t.Fatalf("smoothFace left failed: %v", err)
		}
		sent := fs.snapshot()
		if len(sent) < 2 {
			t.Fatalf("expected at least start+stop packets, got %d", len(sent))
		}
		if sent[0].Opcode != opMoveStartTurnLeft {
			t.Fatalf("first op=%#x want %#x (MSG_MOVE_START_TURN_LEFT)", sent[0].Opcode, opMoveStartTurnLeft)
		}
		startFlags, _ := decodeMoveHeader(t, sent[0].Payload)
		if startFlags&moveTurnLeft == 0 || startFlags&moveTurnRight != 0 {
			t.Fatalf("start flags=%#x want exclusive moveTurnLeft", startFlags)
		}
		last := sent[len(sent)-1]
		if last.Opcode != opMoveStopTurn {
			t.Fatalf("last op=%#x want %#x (MSG_MOVE_STOP_TURN)", last.Opcode, opMoveStopTurn)
		}
		stopFlags, stopPos := decodeMoveHeader(t, last.Payload)
		if stopFlags&moveMaskTurning != 0 {
			t.Fatalf("stop flags=%#x still have turning bits", stopFlags)
		}
		if math.Abs(float64(stopPos[3])-1.2) > 1e-4 {
			t.Fatalf("final yaw=%f want 1.2", stopPos[3])
		}
		if b.moveFlags&moveMaskTurning != 0 {
			t.Fatalf("bridge moveFlags still have turning bits: %#x", b.moveFlags)
		}
	})

	t.Run("turn_right_across_wrap_and_cancel_emits_stop_turn", func(t *testing.T) {
		fs := &recordingSessionClient{clockMs: 2000}
		b := &bridge{
			guid:       "10",
			session:    fs,
			position:   [4]float32{0, 0, 0, 0.2},
			positioned: true,
			turnRate:   1.0, // slow enough so cancellation hits mid-turn
		}
		ctx, cancel := context.WithTimeout(context.Background(), 20*time.Millisecond)
		defer cancel()
		err := b.smoothFace(ctx, float32(2*math.Pi-0.8))
		if err == nil {
			t.Fatalf("expected context deadline error")
		}
		sent := fs.snapshot()
		if len(sent) < 2 {
			t.Fatalf("expected start + cleanup stop_turn, got %d packets", len(sent))
		}
		if sent[0].Opcode != opMoveStartTurnRight {
			t.Fatalf("first op=%#x want %#x (MSG_MOVE_START_TURN_RIGHT)", sent[0].Opcode, opMoveStartTurnRight)
		}
		startFlags, _ := decodeMoveHeader(t, sent[0].Payload)
		if startFlags&moveTurnRight == 0 || startFlags&moveTurnLeft != 0 {
			t.Fatalf("start flags=%#x want exclusive moveTurnRight", startFlags)
		}
		last := sent[len(sent)-1]
		if last.Opcode != opMoveStopTurn {
			t.Fatalf("cleanup op=%#x want %#x (MSG_MOVE_STOP_TURN)", last.Opcode, opMoveStopTurn)
		}
		stopFlags, _ := decodeMoveHeader(t, last.Payload)
		if stopFlags&moveMaskTurning != 0 {
			t.Fatalf("cleanup flags=%#x still have turning bits", stopFlags)
		}
	})

	t.Run("legacy_Face_RPC_unchanged", func(t *testing.T) {
		fs := &recordingSessionClient{clockMs: 3000}
		b := &bridge{
			guid:       "10",
			session:    fs,
			position:   [4]float32{1, 2, 3, 0},
			positioned: true,
		}
		if _, err := b.Face(context.Background(), &api.FaceRequest{Angle: 1.5}); err != nil {
			t.Fatalf("Face failed: %v", err)
		}
		sent := fs.snapshot()
		if len(sent) != 1 || sent[0].Opcode != opMoveHeartbeat {
			t.Fatalf("legacy Face must emit single 0xEE heartbeat, got %d packets", len(sent))
		}
		fl, pos := decodeMoveHeader(t, sent[0].Payload)
		if fl != moveWalking || math.Abs(float64(pos[3])-1.5) > 1e-4 {
			t.Fatalf("legacy Face mismatch flags=%#x yaw=%f", fl, pos[3])
		}
	})
}

func TestStrafeAndBackpedalOpcodesFlagsAndCleanup(t *testing.T) {
	oldTick, oldHB := smoothMoveTick, smoothHeartbeatInterval
	smoothMoveTick = 5 * time.Millisecond
	smoothHeartbeatInterval = 50 * time.Millisecond
	defer func() {
		smoothMoveTick = oldTick
		smoothHeartbeatInterval = oldHB
	}()

	t.Run("strafe_left_preserves_yaw_and_stops_with_0x0BA", func(t *testing.T) {
		fs := &recordingSessionClient{clockMs: 4000}
		b := &bridge{
			guid:       "10",
			session:    fs,
			position:   [4]float32{10, 20, 5, 0}, // facing +X; strafe left moves +Y
			positioned: true,
			runSpeed:   25.0,
		}
		resp, err := b.strafeStep(context.Background(), true, 1.0, true)
		if err != nil {
			t.Fatalf("strafeStep left failed: %v", err)
		}
		sent := fs.snapshot()
		if len(sent) < 2 || sent[0].Opcode != opMoveStartStrafeLeft || sent[len(sent)-1].Opcode != opMoveStopStrafe {
			t.Fatalf("unexpected strafe left opcodes: count=%d first=%#x last=%#x", len(sent), sent[0].Opcode, sent[len(sent)-1].Opcode)
		}
		startFlags, _ := decodeMoveHeader(t, sent[0].Payload)
		stopFlags, stopPos := decodeMoveHeader(t, sent[len(sent)-1].Payload)
		if startFlags&moveStrafeLeft == 0 || startFlags&moveStrafeRight != 0 {
			t.Fatalf("startFlags=%#x want exclusive moveStrafeLeft", startFlags)
		}
		if stopFlags&moveMaskStrafe != 0 {
			t.Fatalf("stopFlags=%#x still have strafe bits", stopFlags)
		}
		if math.Abs(float64(stopPos[0])-10.0) > 1e-3 || math.Abs(float64(stopPos[1])-21.0) > 1e-3 || math.Abs(float64(stopPos[3])) > 1e-4 {
			t.Fatalf("strafe left end pos=%v want [10,21,5,0]", stopPos)
		}
		if resp == nil || len(resp.SubmittedPosition) != 4 {
			t.Fatalf("unexpected resp: %+v", resp)
		}
	})

	t.Run("strafe_right_moves_minus_Y_and_stops_with_0x0BA", func(t *testing.T) {
		fs := &recordingSessionClient{clockMs: 5000}
		b := &bridge{
			guid:       "10",
			session:    fs,
			position:   [4]float32{10, 20, 5, 0}, // facing +X; strafe right moves -Y
			positioned: true,
			runSpeed:   25.0,
		}
		if _, err := b.strafeStep(context.Background(), false, 1.0, true); err != nil {
			t.Fatalf("strafeStep right failed: %v", err)
		}
		sent := fs.snapshot()
		if len(sent) < 2 || sent[0].Opcode != opMoveStartStrafeRight || sent[len(sent)-1].Opcode != opMoveStopStrafe {
			t.Fatalf("unexpected strafe right opcodes")
		}
		startFlags, _ := decodeMoveHeader(t, sent[0].Payload)
		stopFlags, stopPos := decodeMoveHeader(t, sent[len(sent)-1].Payload)
		if startFlags&moveStrafeRight == 0 || startFlags&moveStrafeLeft != 0 {
			t.Fatalf("startFlags=%#x want exclusive moveStrafeRight", startFlags)
		}
		if stopFlags&moveMaskStrafe != 0 {
			t.Fatalf("stopFlags=%#x still have strafe bits", stopFlags)
		}
		if math.Abs(float64(stopPos[0])-10.0) > 1e-3 || math.Abs(float64(stopPos[1])-19.0) > 1e-3 {
			t.Fatalf("strafe right end pos=%v want [10,19,5,0]", stopPos)
		}
	})

	t.Run("backpedal_uses_0x0B6_MOVEMENTFLAG_BACKWARD_and_stops_with_0x0B7", func(t *testing.T) {
		fs := &recordingSessionClient{clockMs: 6000}
		b := &bridge{
			guid:         "10",
			session:      fs,
			position:     [4]float32{10, 20, 5, 0}, // facing +X; backpedal moves -X
			positioned:   true,
			runBackSpeed: 20.0,
		}
		if _, err := b.backpedalStep(context.Background(), 1.0, true); err != nil {
			t.Fatalf("backpedalStep failed: %v", err)
		}
		sent := fs.snapshot()
		if len(sent) < 2 || sent[0].Opcode != opMoveStartBackward || sent[len(sent)-1].Opcode != opMoveStop {
			t.Fatalf("unexpected backpedal opcodes: count=%d first=%#x last=%#x", len(sent), sent[0].Opcode, sent[len(sent)-1].Opcode)
		}
		startFlags, _ := decodeMoveHeader(t, sent[0].Payload)
		stopFlags, stopPos := decodeMoveHeader(t, sent[len(sent)-1].Payload)
		if startFlags&moveBackward == 0 || startFlags&moveForward != 0 {
			t.Fatalf("startFlags=%#x want exclusive moveBackward", startFlags)
		}
		if stopFlags&moveBackward != 0 {
			t.Fatalf("stopFlags=%#x still have moveBackward", stopFlags)
		}
		if math.Abs(float64(stopPos[0])-9.0) > 1e-3 || math.Abs(float64(stopPos[1])-20.0) > 1e-3 || math.Abs(float64(stopPos[3])) > 1e-4 {
			t.Fatalf("backpedal end pos=%v want [9,20,5,0]", stopPos)
		}
	})

	t.Run("force_turn_rate_change_updates_bridge_turnRate", func(t *testing.T) {
		fs := &recordingSessionClient{clockMs: 7000}
		b := &bridge{guid: "10", session: fs, positioned: true}
		if math.Abs(b.currentTurnRate()-defaultTurnRate) > 1e-5 {
			t.Fatalf("default turnRate=%f want %f", b.currentTurnRate(), defaultTurnRate)
		}
		// SMSG_FORCE_TURN_RATE_CHANGE (0x2DE): PackedGUID(10) + counter(1) + float32(6.283185)
		payload := appendPackedGUID(nil, 10)
		payload = binary.LittleEndian.AppendUint32(payload, 1)
		payload = binary.LittleEndian.AppendUint32(payload, math.Float32bits(6.283185))
		b.mu.Lock()
		b.handleForcedMovementPacket(0x2de, payload, 10)
		b.mu.Unlock()
		if math.Abs(b.currentTurnRate()-6.283185) > 1e-4 {
			t.Fatalf("updated turnRate=%f want 6.283185", b.currentTurnRate())
		}
		// Verify currentBackwardSpeed defaults match Unit.cpp:96-98 & Object.cpp:998-1020.
		if b.currentBackwardSpeed(true, false) != defaultRunBackSpeed {
			t.Fatalf("default run_back=%f want %f", b.currentBackwardSpeed(true, false), defaultRunBackSpeed)
		}
		if b.currentBackwardSpeed(false, false) != 2.5 {
			t.Fatalf("default walk_back=%f want 2.5", b.currentBackwardSpeed(false, false))
		}
		if b.currentBackwardSpeed(true, true) != defaultSwimBackSpeed {
			t.Fatalf("default swim_back=%f want %f", b.currentBackwardSpeed(true, true), defaultSwimBackSpeed)
		}
	})
}
