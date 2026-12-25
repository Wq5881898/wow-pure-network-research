package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/binary"
	"encoding/hex"
	"fmt"
	"math"
	"os"
	"testing"
	"time"

	api "wow-research/bridge/api"
	mod "github.com/agent-wow/agent-wow/pkg/modules/v1"
)

// Read the real server PKT locally. Do not embed chat, session data or generated
// replacement packets in a fixture. Pin the capture because records are numbered.
func asqRecords(t *testing.T, variable, hash string) [][]byte {
	t.Helper()
	path := os.Getenv(variable)
	if path == "" {
		t.Skipf("provide %s for offline reference-client parity", variable)
	}
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if fmt.Sprintf("%x", sha256.Sum256(data)) != hash {
		t.Fatal("wrong Asq reference capture")
	}
	// PacketLog.cpp:25-59, 114-148 (packed PKT 3.1).
	u32 := binary.LittleEndian.Uint32
	var records [][]byte
	for off := 66; off < len(data); {
		h := data[off:]
		size := 20 + int(u32(h[12:])) + int(u32(h[16:]))
		records = append(records, h[:size])
		off += size
	}
	return records
}

func TestAsqFlightCapture(t *testing.T) {
	records := asqRecords(t, "ASQ_REFERENCE_PKT", "53f7670be0ce06330c0b99df9efd4f9dab67a7097fa93188d168deb95ae1e445")
	u32 := binary.LittleEndian.Uint32
	var request []byte
	var opcode, lastFlags, lastFall uint32
	var lastPos [4]float32
	moves, pairs := 0, 0
	for i, h := range records {
		seq := i + 1
		op := u32(h[40:])
		body := h[44:]
		switch seq {
		case 232, 1191:
			if string(h[:4]) != "SMSG" || (seq == 232 && op != flightEnable) || (seq == 1191 && op != flightDisable) {
				t.Fatal("unexpected flight change")
			}
			request, opcode = body, op
		case 234, 1193:
			if string(h[:4]) != "CMSG" || op != flightAck {
				t.Fatal("expected permission ACK")
			}
			// Position at enable is independently available in the first
			// takeoff packet; position at disable is the prior landing.
			if seq == 234 {
				lastPos, _, _, _, _, _, _ = decodeFallFull(records[585-1][44:])
			}
			got, ok := groundedFlightAck(opcode, request, 10, lastFlags, u32(body[12:]), lastPos, lastFall)
			if !ok || !bytes.Equal(got, body) {
				t.Fatalf("permission ACK differs at #%d", seq)
			}
			if _, ok := groundedFlightAck(opcode, request, 11, lastFlags, 0, lastPos, lastFall); ok {
				t.Fatal("accepted another mover")
			}
			pairs++
		case 585, 586, 588, 805, 807, 810, 812, 815, 816, 875, 880, 882:
			pos, ft, z, x, y, xy, _ := decodeFallFull(body)
			lastFlags, lastFall, lastPos = u32(body[2:]), ft, pos
			got := movementPayloadWithFall(10, lastFlags, u32(body[8:]), pos, ft, z, x, y, xy)
			if string(h[:4]) != "CMSG" || !bytes.Equal(got, body) {
				t.Fatalf("motion encoding differs at #%d", seq)
			}
			moves++
		}
	}
	if moves != 12 || pairs != 2 {
		t.Fatalf("incomplete reference sample: %d moves, %d ACKs", moves, pairs)
	}
}

func TestHorizontalFlightRevokeAckStructure(t *testing.T) {
	// Verified 56-byte WoW 3.3.5a CMSG_MOVE_SET_CAN_FLY_ACK (0x345) from
	// results/pure_network/asq_20261225_hfly_revoke_ref01.pkt #182 (docs/278).
	req, err := hex.DecodeString("010a01000000")
	if err != nil {
		t.Fatal(err)
	}
	want, err := hex.DecodeString("010a01000000011000000000f759d96a85a18d4421ecdcc4660884423f3ab34000000000000000000daf463ff56e21bf0000e04000000000")
	if err != nil {
		t.Fatal(err)
	}
	u32 := binary.LittleEndian.Uint32
	f32 := func(b []byte, off int) float32 { return math.Float32frombits(u32(b[off:])) }
	pos := [4]float32{f32(want, 16), f32(want, 20), f32(want, 24), f32(want, 28)}
	clock := u32(want[12:])

	got, ok := horizontalFlightRevokeAck(req, 10, flightPermit|moveFlying|moveForward, clock, pos, 7.0)
	if !ok {
		t.Fatal("horizontalFlightRevokeAck returned ok=false")
	}
	if len(got) != 56 {
		t.Fatalf("len=%d want 56", len(got))
	}
	if !bytes.Equal(got, want) {
		t.Fatalf("0x345 ACK mismatch:\ngot =%x\nwant=%x", got, want)
	}
	if gotFlags := u32(got[6:10]); gotFlags != moveForward|moveFalling {
		t.Fatalf("flags=%#08x want %#08x", gotFlags, moveForward|moveFalling)
	}
	if u32(got[32:36]) != 0 || f32(got, 36) != 0 || f32(got, 48) != 7.0 || u32(got[52:56]) != 0 {
		t.Fatalf("unexpected fall/jump/trailing fields: %x", got[32:])
	}

	// Negative guards: wrong mover, wrong flags, invalid speed, nonfinite pos, truncated request.
	if _, ok := horizontalFlightRevokeAck(req, 11, flightPermit|moveFlying|moveForward, clock, pos, 7.0); ok {
		t.Fatal("accepted another mover")
	}
	for _, badFlags := range []uint32{0, flightPermit, flightPermit | moveFlying, flightPermit | moveFlying | moveRoot, moveForward | moveFalling} {
		if _, ok := horizontalFlightRevokeAck(req, 10, badFlags, clock, pos, 7.0); ok {
			t.Fatalf("accepted invalid flags %#08x", badFlags)
		}
	}
	for _, badSpeed := range []float32{0, -1, 0.05, 61.0, float32(math.NaN()), float32(math.Inf(1))} {
		if _, ok := horizontalFlightRevokeAck(req, 10, flightPermit|moveFlying|moveForward, clock, pos, badSpeed); ok {
			t.Fatalf("accepted invalid xySpeed %v", badSpeed)
		}
	}
	if _, ok := horizontalFlightRevokeAck(req[:4], 10, flightPermit|moveFlying|moveForward, clock, pos, 7.0); ok {
		t.Fatal("accepted truncated 0x344 request")
	}
	badPos := pos
	badPos[2] = float32(math.NaN())
	if _, ok := horizontalFlightRevokeAck(req, 10, flightPermit|moveFlying|moveForward, clock, badPos, 7.0); ok {
		t.Fatal("accepted NaN position")
	}
}

func TestHorizontalFlightRevokeLiveFlow(t *testing.T) {
	u32 := binary.LittleEndian.Uint32
	req, err := hex.DecodeString("010a01000000")
	if err != nil {
		t.Fatal(err)
	}
	wantAck, err := hex.DecodeString("010a01000000011000000000f759d96a85a18d4421ecdcc4660884423f3ab34000000000000000000daf463ff56e21bf0000e04000000000")
	if err != nil {
		t.Fatal(err)
	}
	f32 := func(b []byte, off int) float32 { return math.Float32frombits(u32(b[off:])) }
	p0 := [4]float32{f32(wantAck, 16), f32(wantAck, 20), f32(wantAck, 24), f32(wantAck, 28)}
	ackClock := u32(wantAck[12:])

	t.Run("horizontal_revoke_stump_landing_and_secondary_fall", func(t *testing.T) {
		fs := &recordingSessionClient{clockMs: ackClock - 50}
		b := &bridge{
			guid:       "10",
			session:    fs,
			position:   p0,
			positioned: true,
			runSpeed:   7.0,
			moveFlags:  flightPermit | moveFlying | moveForward,
			started:    time.Now(),
		}
		if _, err := b.OnPacket(context.Background(), &mod.WorldPacket{Opcode: flightDisable, Payload: req}); err != nil {
			t.Fatal(err)
		}
		// Wait for the async 0x345 ACK goroutine on b.ackTail.
		b.mu.Lock()
		tail := b.ackTail
		flagsAfter := b.moveFlags
		fallSnap := b.ackFall
		b.mu.Unlock()
		if tail == nil {
			t.Fatal("expected ackTail goroutine")
		}
		select {
		case <-tail:
		case <-time.After(time.Second):
			t.Fatal("timed out waiting for 0x345 ACK")
		}
		if flagsAfter != moveForward|moveFalling || !fallSnap.valid || fallSnap.xy != 7.0 || fallSnap.z != 0 || fallSnap.ms != 0 {
			t.Fatalf("unexpected post-revoke state: flags=%#08x fall=%+v", flagsAfter, fallSnap)
		}
		sent0 := fs.snapshot()
		if len(sent0) != 1 || sent0[0].Opcode != flightAck || !bytes.Equal(sent0[0].Payload, wantAck) {
			t.Fatalf("expected single 56B 0x345 ACK with no fake 0x0C9, got %d pkts", len(sent0))
		}
		if countOpcode(sent0, 0xc9) != 0 {
			t.Fatal("must not emit fake 0x0C9 on revoke")
		}

		// Continue with real gravity drop onto elevated M2 stump (#186), short
		// forward run across stump, run-off secondary fall (#191 0x0EE), and
		// ground landing (#192 0x0C9).
		stumpLand := &api.Waypoint{X: 1134.7603, Y: -1768.7708, Z: 65.0575}
		stumpEdge := &api.Waypoint{X: 1135.3140, Y: -1769.2210, Z: 65.0575}
		secondAir := &api.Waypoint{X: 1137.4767, Y: -1770.9778, Z: 62.8536}
		groundLand := &api.Waypoint{X: 1137.9941, Y: -1771.3982, Z: 62.0342}
		_, err := b.FollowPath(context.Background(), &api.PathRequest{
			Run:          true,
			Points:       []*api.Waypoint{stumpLand, stumpEdge, secondAir, groundLand},
			FallSegments: []bool{false, false, true, false},
			FallStepMs:   []uint32{5, 5, 5, 5},
		})
		if err != nil {
			t.Fatalf("FollowPath after horizontal revoke failed: %v", err)
		}
		sent := fs.snapshot()
		if len(sent) < 4 {
			t.Fatalf("expected >=4 packets (0x345, 0x0C9, 0x0EE, 0x0C9), got %d", len(sent))
		}
		if sent[0].Opcode != flightAck || !bytes.Equal(sent[0].Payload, wantAck) {
			t.Fatalf("sent[0] was not exact 0x345 ACK")
		}
		if sent[1].Opcode != 0xc9 || len(sent[1].Payload) != 32 || u32(sent[1].Payload[2:6]) != moveForward {
			t.Fatalf("expected stump landing 32B 0x0C9 (flags=0x1) after 0x345, got op=%#x len=%d flags=%#x",
				sent[1].Opcode, len(sent[1].Payload), u32(sent[1].Payload[2:6]))
		}
		// Must have a secondary falling 0x0EE heartbeat (48B, flags=0x1001, xySpeed=7.0)
		// followed by the second 0x0C9 ground landing (32B, flags=0x1).
		seenSecondFall := false
		c9Count := 0
		for _, pkt := range sent[1:] {
			if pkt.Opcode == 0xee && len(pkt.Payload) == 48 && u32(pkt.Payload[2:6]) == moveForward|moveFalling {
				_, _, z, _, _, xy, hasFall := decodeFallFull(pkt.Payload)
				if hasFall && z == 0 && math.Abs(float64(xy-7.0)) < 0.01 {
					seenSecondFall = true
				}
			}
			if pkt.Opcode == 0xc9 {
				c9Count++
				if len(pkt.Payload) != 32 || u32(pkt.Payload[2:6]) != moveForward {
					t.Fatalf("unexpected 0x0C9 layout len=%d flags=%#x", len(pkt.Payload), u32(pkt.Payload[2:6]))
				}
			}
		}
		if !seenSecondFall || c9Count != 2 {
			t.Fatalf("expected secondary falling 0x0EE and 2 real 0x0C9 landings, got seenSecondFall=%v c9Count=%d", seenSecondFall, c9Count)
		}
	})

	t.Run("stationary_hover_and_grounded_not_auto_acked", func(t *testing.T) {
		for _, flags := range []uint32{flightPermit, flightPermit | moveFlying, flightPermit | moveFlying | moveRoot} {
			fs := &recordingSessionClient{clockMs: ackClock - 50}
			b := &bridge{
				guid:       "10",
				session:    fs,
				position:   p0,
				positioned: true,
				moveFlags:  flags,
				started:    time.Now(),
			}
			if _, err := b.OnPacket(context.Background(), &mod.WorldPacket{Opcode: flightDisable, Payload: req}); err != nil {
				t.Fatal(err)
			}
			if len(fs.snapshot()) != 0 || b.moveFlags != flags {
				t.Fatalf("flags=%#08x should not be auto-handled by horizontal revoke", flags)
			}
		}
	})
}

func TestAsqHorizontalFlightRevokeCapture(t *testing.T) {
	records := asqRecords(t, "ASQ_HFLY_REVOKE_PKT", "545dcd5020a3126fbfdb5c953cf396b1855b0d0997c5913687ceb767fad64a85")
	u32 := binary.LittleEndian.Uint32

	// #175: preceding flying forward heartbeat (flags=0x03000001).
	hbPre := records[175-1]
	if string(hbPre[:4]) != "CMSG" || u32(hbPre[40:]) != 0xee {
		t.Fatal("unexpected #175 packet")
	}
	preFlags := u32(hbPre[44+2:])
	if preFlags != flightPermit|moveFlying|moveForward {
		t.Fatalf("#175 flags=%#08x want %#08x", preFlags, flightPermit|moveFlying|moveForward)
	}

	// #180: SMSG_MOVE_UNSET_CAN_FLY (0x344, 6 bytes).
	reqRec := records[180-1]
	if string(reqRec[:4]) != "SMSG" || u32(reqRec[40:]) != flightDisable || len(reqRec[44:]) != 6 {
		t.Fatalf("unexpected #180 revoke packet: dir=%s op=%#x len=%d", string(reqRec[:4]), u32(reqRec[40:]), len(reqRec[44:]))
	}
	reqBody := reqRec[44:]

	// #182: CMSG_MOVE_SET_CAN_FLY_ACK (0x345, 56 bytes).
	ackRec := records[182-1]
	if string(ackRec[:4]) != "CMSG" || u32(ackRec[40:]) != flightAck || len(ackRec[44:]) != 56 {
		t.Fatalf("unexpected #182 ACK packet: dir=%s op=%#x len=%d", string(ackRec[:4]), u32(ackRec[40:]), len(ackRec[44:]))
	}
	ackBody := ackRec[44:]
	// Strip the 4-byte order counter after packed GUID to reuse decodeFallFull.
	ackMove := append(append([]byte{}, ackBody[:2]...), ackBody[6:]...)
	p0, ft0, z0, dirX0, dirY0, xy0, hasFall0 := decodeFallFull(ackMove)
	startClock := u32(ackBody[12:])
	if !hasFall0 || ft0 != 0 || z0 != 0 || xy0 != 7.0 || u32(ackBody[6:10]) != moveForward|moveFalling || u32(ackBody[52:56]) != 0 {
		t.Fatalf("unexpected #182 decoded fields: hasFall=%v ft=%d z=%v xy=%v flags=%#x tail=%d",
			hasFall0, ft0, z0, xy0, u32(ackBody[6:10]), u32(ackBody[52:56]))
	}

	// 1. Direct horizontalFlightRevokeAck byte-exact parity against #182.
	got, ok := horizontalFlightRevokeAck(reqBody, 10, preFlags, startClock, p0, xy0)
	if !ok || !bytes.Equal(got, ackBody) {
		t.Fatalf("horizontalFlightRevokeAck differs from #182:\ngot =%x\nwant=%x", got, ackBody)
	}

	// 2. OnPacket live handler parity against #182 with zero fake 0x0C9.
	fs := &fakeSessionClient{clockMs: startClock, sentCh: make(chan *mod.SendPacketRequest, 2)}
	b := &bridge{
		guid:       "10",
		session:    fs,
		position:   p0,
		positioned: true,
		runSpeed:   xy0,
		moveFlags:  preFlags,
		started:    time.Now(),
	}
	if _, err := b.OnPacket(context.Background(), &mod.WorldPacket{Opcode: flightDisable, Payload: reqBody}); err != nil {
		t.Fatal(err)
	}
	select {
	case sent := <-fs.sentCh:
		if sent.Opcode != flightAck || !bytes.Equal(sent.Payload, ackBody) {
			t.Fatalf("OnPacket 0x345 ACK mismatch:\nop=%#x\ngot =%x\nwant=%x", sent.Opcode, sent.Payload, ackBody)
		}
	case <-time.After(time.Second):
		t.Fatal("missing 0x345 ACK from OnPacket")
	}
	select {
	case extra := <-fs.sentCh:
		t.Fatalf("unexpected extra packet op=%#x after 0x345 revoke", extra.Opcode)
	default:
	}

	// 3. Verify #186 (stump 0x0C9), #191 (secondary fall 0x0EE), #192 (ground 0x0C9)
	// wire parity and real parabolic gravity inertia.
	land1 := records[186-1]
	p1, ft1, _, _, _, _, hasFall1 := decodeFallFull(land1[44:])
	if string(land1[:4]) != "CMSG" || u32(land1[40:]) != 0xc9 || hasFall1 || u32(land1[44+2:]) != moveForward {
		t.Fatal("unexpected #186 stump landing")
	}
	if !bytes.Equal(movementPayloadWithFall(10, moveForward, u32(land1[44+8:]), p1, ft1, 0, 0, 0, 0), land1[44:]) {
		t.Fatal("#186 encoding mismatch")
	}
	sec1 := float64(ft1) / 1000.0
	pred1X := float64(p0[0]) + float64(dirX0)*float64(xy0)*sec1
	pred1Y := float64(p0[1]) + float64(dirY0)*float64(xy0)*sec1
	pred1Z := float64(p0[2]) - 0.5*wowGravity*sec1*sec1
	if math.Abs(float64(p1[0])-pred1X) > 0.005 || math.Abs(float64(p1[1])-pred1Y) > 0.005 || math.Abs(float64(p1[2])-pred1Z) > 0.005 {
		t.Fatalf("#186 stump arc mismatch: got=%v pred=[%.4f %.4f %.4f]", p1[:3], pred1X, pred1Y, pred1Z)
	}

	hb2 := records[191-1]
	p2, ft2, z2, dx2, dy2, xy2, hasFall2 := decodeFallFull(hb2[44:])
	if string(hb2[:4]) != "CMSG" || u32(hb2[40:]) != 0xee || !hasFall2 || u32(hb2[44+2:]) != moveForward|moveFalling {
		t.Fatal("unexpected #191 secondary fall heartbeat")
	}
	if z2 != 0 || dx2 != dirX0 || dy2 != dirY0 || xy2 != xy0 {
		t.Fatalf("#191 inertia mismatch: got=[%v %v %v %v] want=[0 %v %v %v]", z2, dx2, dy2, xy2, dirX0, dirY0, xy0)
	}
	if !bytes.Equal(movementPayloadWithFall(10, moveForward|moveFalling, u32(hb2[44+8:]), p2, ft2, z2, dx2, dy2, xy2), hb2[44:]) {
		t.Fatal("#191 encoding mismatch")
	}

	land2 := records[192-1]
	p3, ft3, _, _, _, _, hasFall3 := decodeFallFull(land2[44:])
	if string(land2[:4]) != "CMSG" || u32(land2[40:]) != 0xc9 || hasFall3 || u32(land2[44+2:]) != moveForward {
		t.Fatal("unexpected #192 ground landing")
	}
	if !bytes.Equal(movementPayloadWithFall(10, moveForward, u32(land2[44+8:]), p3, ft3, 0, 0, 0, 0), land2[44:]) {
		t.Fatal("#192 encoding mismatch")
	}
	t1, t2 := float64(ft2)/1000.0, float64(ft3)/1000.0
	dt2 := t2 - t1
	pred3X := float64(p2[0]) + float64(dirX0)*float64(xy0)*dt2
	pred3Y := float64(p2[1]) + float64(dirY0)*float64(xy0)*dt2
	pred3Z := float64(p2[2]) - 0.5*wowGravity*(t2*t2-t1*t1)
	if math.Abs(float64(p3[0])-pred3X) > 0.005 || math.Abs(float64(p3[1])-pred3Y) > 0.005 || math.Abs(float64(p3[2])-pred3Z) > 0.005 {
		t.Fatalf("#192 ground arc mismatch: got=%v pred=[%.4f %.4f %.4f]", p3[:3], pred3X, pred3Y, pred3Z)
	}
}
