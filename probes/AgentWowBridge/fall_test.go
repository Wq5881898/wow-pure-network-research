package main

import (
	"context"
	"encoding/binary"
	"encoding/json"
	"math"
	"sync"
	"testing"
	"time"
	api "wow-research/bridge/api"
	mod "github.com/agent-wow/agent-wow/pkg/modules/v1"
	"google.golang.org/grpc"
	"google.golang.org/protobuf/types/known/emptypb"
)

type recordingSessionClient struct {
	mod.SessionClient
	mu      sync.Mutex
	clockMs uint32
	sent    []*mod.SendPacketRequest
	onSend  func(req *mod.SendPacketRequest, count int)
}

func (f *recordingSessionClient) GetClock(_ context.Context, _ *emptypb.Empty, _ ...grpc.CallOption) (*mod.ClockResponse, error) {
	f.mu.Lock()
	f.clockMs += 50
	ms := f.clockMs
	f.mu.Unlock()
	return &mod.ClockResponse{ClientTimeMs: ms}, nil
}

func (f *recordingSessionClient) SendPacket(_ context.Context, req *mod.SendPacketRequest, _ ...grpc.CallOption) (*emptypb.Empty, error) {
	f.mu.Lock()
	f.sent = append(f.sent, req)
	cnt := len(f.sent)
	hook := f.onSend
	f.mu.Unlock()
	if hook != nil {
		hook(req, cnt)
	}
	return &emptypb.Empty{}, nil
}

func (f *recordingSessionClient) snapshot() []*mod.SendPacketRequest {
	f.mu.Lock()
	defer f.mu.Unlock()
	out := make([]*mod.SendPacketRequest, len(f.sent))
	copy(out, f.sent)
	return out
}

func countOpcode(reqs []*mod.SendPacketRequest, op uint32) int {
	n := 0
	for _, r := range reqs {
		if r.Opcode == op {
			n++
		}
	}
	return n
}

func decodeFallFields(payload []byte) (flags uint32, fallTimeMs uint32, xyspeed float32, hasFall bool) {
	// Packed GUID for guid=11 is 2 bytes (mask + 0x0b).
	off := 2
	flags = binary.LittleEndian.Uint32(payload[off : off+4])
	off += 4 + 2 + 4 + 16 // flags + flags2 + clock + xyzo
	if flags&(0x00200000|0x02000000) != 0 {
		off += 4
	}
	fallTimeMs = binary.LittleEndian.Uint32(payload[off : off+4])
	off += 4
	if flags&0x00001000 != 0 && off+16 <= len(payload) {
		hasFall = true
		xyspeed = math.Float32frombits(binary.LittleEndian.Uint32(payload[off+12 : off+16]))
	}
	return
}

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

func TestFollowPathPersistsFallAcrossMidAirChunksAndLandsOnce(t *testing.T) {
	fs := &recordingSessionClient{clockMs: 1000}
	b := &bridge{
		guid:       "11",
		session:    fs,
		position:   [4]float32{0, 0, 20, 0},
		positioned: true,
		runSpeed:   11.2,
	}

	// Chunk 1 ends mid-air (all fall=true): must NOT emit 0x0C9 or 0xB7, must persist b.pathFalling.
	req1 := &api.PathRequest{
		RecordMotion: true,
		Run: true,
		Points: []*api.Waypoint{
			{X: 0.5, Y: 0, Z: 19.9},
			{X: 1.0, Y: 0, Z: 19.6},
			{X: 1.5, Y: 0, Z: 19.1},
		},
		FallSegments: []bool{true, true, true},
	}
	resp1, err := b.FollowPath(context.Background(), req1)
	if err != nil {
		t.Fatalf("chunk 1 FollowPath failed: %v", err)
	}
	if !b.pathFalling {
		t.Fatalf("expected b.pathFalling=true after mid-air chunk 1")
	}
	if math.Abs(float64(resp1.SubmittedPosition[0]-1.5)) > 1e-3 || math.Abs(float64(resp1.SubmittedPosition[2]-19.1)) > 1e-3 {
		t.Fatalf("unexpected chunk 1 submitted position: %v", resp1.SubmittedPosition)
	}
	sent1 := fs.snapshot()
	if resp1.MotionJson == "" || b.motion != nil {
		t.Fatal("missing motion evidence or capture leaked past RPC")
	}
	var samples []struct {
		T int64
		XYZ [3]float32
		Origin string
		Vz, Vxy float32
	}
	if err := json.Unmarshal([]byte(resp1.MotionJson), &samples); err != nil || len(samples) != len(sent1) {
		t.Fatalf("invalid motion capture: %v (%d vs %d)", err, len(samples), len(sent1))
	}
	for i, sample := range samples {
		pos, _, down, _, _, xy, _ := decodeFallFull(sent1[i].Payload)
		if sample.Origin != "bridge_sent" || sample.XYZ != [3]float32{pos[0],pos[1],pos[2]} || sample.Vz != -down || sample.Vxy != xy || (i > 0 && sample.T < samples[i-1].T) {
			t.Fatalf("motion evidence diverged from submission %d", i)
		}
	}
	if c := countOpcode(sent1, 0xc9); c != 0 {
		t.Fatalf("mid-air chunk 1 must not send 0x0C9, sent %d", c)
	}
	if c := countOpcode(sent1, 0xb7); c != 0 {
		t.Fatalf("mid-air chunk 1 must not send 0xB7 stop, sent %d", c)
	}
	// Verify live runSpeed (11.2) was encoded in falling heartbeat xyspeed and monotonic fallTimeMs.
	var lastFallTime1 uint32
	for _, pkt := range sent1 {
		if pkt.Opcode == 0xee {
			_, ft, xy, hasFall := decodeFallFields(pkt.Payload)
			if !hasFall {
				t.Fatalf("expected MOVEMENTFLAG_FALLING on chunk 1 0xEE")
			}
			if math.Abs(float64(xy-11.2)) > 1e-3 {
				t.Fatalf("expected live xyspeed=11.2, got %v", xy)
			}
			lastFallTime1 = ft
		}
	}

	// Chunk 2 inherits airborne state, takes one more airborne step, then lands (fall=false).
	beforeChunk2 := len(sent1)
	req2 := &api.PathRequest{
		Run: true,
		Points: []*api.Waypoint{
			{X: 2.0, Y: 0, Z: 18.4},
			{X: 2.5, Y: 0, Z: 17.5},
		},
		FallSegments: []bool{true, false},
	}
	resp2, err := b.FollowPath(context.Background(), req2)
	if err != nil {
		t.Fatalf("chunk 2 FollowPath failed: %v", err)
	}
	if b.pathFalling {
		t.Fatalf("expected b.pathFalling=false after landing in chunk 2")
	}
	if math.Abs(float64(resp2.SubmittedPosition[0]-2.5)) > 1e-3 || math.Abs(float64(resp2.SubmittedPosition[2]-17.5)) > 1e-3 {
		t.Fatalf("unexpected chunk 2 submitted position: %v", resp2.SubmittedPosition)
	}

	allSent := fs.snapshot()
	if resp2.MotionJson != "" {
		t.Fatal("recording must be opt-in per call")
	}
	sent2 := allSent[beforeChunk2:]
	if c := countOpcode(sent2, 0xb5); c != 0 {
		t.Fatalf("chunk 2 inheriting mid-air fall must not emit duplicate 0xB5, got %d", c)
	}
	if c := countOpcode(allSent, 0xc9); c != 1 {
		t.Fatalf("expected exactly ONE 0x0C9 across both chunks, got %d", c)
	}
	if c := countOpcode(allSent, 0xb7); c != 1 {
		t.Fatalf("expected exactly ONE 0xB7 after landing, got %d", c)
	}
	for _, pkt := range sent2 {
		if pkt.Opcode == 0xee {
			_, ft, _, hasFall := decodeFallFields(pkt.Payload)
			if !hasFall || ft < lastFallTime1 {
				t.Fatalf("chunk 2 fallTimeMs=%d must continue monotonically from chunk 1 (%d)", ft, lastFallTime1)
			}
		}
	}
}

func TestFollowPathAirborneRootInterruptsImmediatelyWithoutDuplicateFallLand(t *testing.T) {
	prevCadence := fallHeartbeatCadence
	fallHeartbeatCadence = 0
	defer func() { fallHeartbeatCadence = prevCadence }()

	fs := &recordingSessionClient{clockMs: 2000}
	b := &bridge{
		guid:       "11",
		session:    fs,
		position:   [4]float32{0, 0, 30, 0},
		positioned: true,
		runSpeed:   7.0,
	}
	eeSeen := 0
	fs.onSend = func(req *mod.SendPacketRequest, _ int) {
		if req.Opcode == 0xee {
			eeSeen++
			if eeSeen == 3 { // t=0 sync + step 0 (x=0.4) + step 1 (x=0.8)
				b.mu.Lock()
				b.rooted = true
				b.mu.Unlock()
			}
		}
	}

	req := &api.PathRequest{
		Run: true,
		Points: []*api.Waypoint{
			{X: 0.4, Y: 0, Z: 29.9},
			{X: 0.8, Y: 0, Z: 29.6},
			{X: 1.2, Y: 0, Z: 29.1},
			{X: 1.6, Y: 0, Z: 28.4},
			{X: 2.0, Y: 0, Z: 27.5},
			{X: 2.4, Y: 0, Z: 26.5},
		},
		FallSegments: []bool{true, true, true, true, true, false},
	}
	resp, err := b.FollowPath(context.Background(), req)
	if err != nil {
		t.Fatalf("FollowPath returned unexpected err: %v", err)
	}
	if b.pathFalling {
		t.Fatalf("expected b.pathFalling=false after airborne root interrupt")
	}
	sent := fs.snapshot()
	if eeCount := countOpcode(sent, 0xee); eeCount != 3 {
		t.Fatalf("expected immediate stop after t=0 + 2 airborne heartbeats on root, got %d", eeCount)
	}
	if c9 := countOpcode(sent, 0xc9); c9 != 0 {
		t.Fatalf("expected NO fake mid-air 0x0C9 on airborne root interrupt, got %d", c9)
	}
	if b7 := countOpcode(sent, 0xb7); b7 != 0 {
		t.Fatalf("unexpected ground stop on airborne root interrupt: %d", b7)
	}
	if math.Abs(float64(resp.SubmittedPosition[0]-0.8)) > 1e-3 {
		t.Fatalf("expected live b.position writeback at interrupted step (x=0.8), got %v", resp.SubmittedPosition)
	}
}

func TestFollowPathAirborneTeleportAndChargeInterruptWithoutDuplicateFallLand(t *testing.T) {
	t.Run("teleport_mid_fall", func(t *testing.T) {
		prevCadence := fallHeartbeatCadence
		fallHeartbeatCadence = 0
		defer func() { fallHeartbeatCadence = prevCadence }()

		fs := &recordingSessionClient{clockMs: 3000}
		b := &bridge{
			guid:       "11",
			session:    fs,
			position:   [4]float32{0, 0, 30, 0},
			positioned: true,
			sequence:   10,
		}
		eeSeen := 0
		fs.onSend = func(req *mod.SendPacketRequest, _ int) {
			if req.Opcode == 0xee {
				eeSeen++
				if eeSeen == 3 {
					p := appendPackedGUID(nil, 11)
					p = binary.LittleEndian.AppendUint32(p, 1)
					p = binary.LittleEndian.AppendUint32(p, 0)
					p = binary.LittleEndian.AppendUint16(p, 0)
					p = binary.LittleEndian.AppendUint32(p, 3500)
					for _, v := range []float32{100.0, 200.0, 50.0, 1.0} {
						p = binary.LittleEndian.AppendUint32(p, math.Float32bits(v))
					}
					p = binary.LittleEndian.AppendUint32(p, 0)
					b.mu.Lock()
					b.handleForcedMovementPacket(0x0c7, p, 11)
					b.mu.Unlock()
				}
			}
		}
		req := &api.PathRequest{
			Run: true,
			Points: []*api.Waypoint{
				{X: 0.4, Y: 0, Z: 29.9},
				{X: 0.8, Y: 0, Z: 29.6},
				{X: 1.2, Y: 0, Z: 29.1},
				{X: 1.6, Y: 0, Z: 28.4},
				{X: 2.0, Y: 0, Z: 27.5},
			},
			FallSegments: []bool{true, true, true, true, false},
		}
		resp, err := b.FollowPath(context.Background(), req)
		if err != nil {
			t.Fatalf("FollowPath failed: %v", err)
		}
		if b.pathFalling {
			t.Fatalf("expected b.pathFalling=false after teleport interrupt")
		}
		if math.Abs(float64(resp.SubmittedPosition[0]-100.0)) > 1e-3 || math.Abs(float64(resp.SubmittedPosition[2]-50.0)) > 1e-3 {
			t.Fatalf("expected teleported position [100,200,50], got %v", resp.SubmittedPosition)
		}
		sent := fs.snapshot()
		if ee := countOpcode(sent, 0xee); ee != 3 {
			t.Fatalf("expected immediate stop after t=0 + 2 heartbeats on teleport, got %d", ee)
		}
		if countOpcode(sent, 0xc9)+countOpcode(sent, 0xb7) != 0 {
			t.Fatal("teleport is not proof of landing or stopping")
		}
	})

	t.Run("charging_until_mid_fall", func(t *testing.T) {
		fs := &recordingSessionClient{clockMs: 4000}
		b := &bridge{
			guid:       "11",
			session:    fs,
			position:   [4]float32{0, 0, 30, 0},
			positioned: true,
		}
		eeSeen := 0
		fs.onSend = func(req *mod.SendPacketRequest, _ int) {
			if req.Opcode == 0xee {
				eeSeen++
				if eeSeen == 1 {
					b.mu.Lock()
					b.chargingUntil = time.Now().Add(2 * time.Second)
					b.mu.Unlock()
				}
			}
		}
		req := &api.PathRequest{
			Run: true,
			Points: []*api.Waypoint{
				{X: 0.4, Y: 0, Z: 29.9},
				{X: 0.8, Y: 0, Z: 29.6},
				{X: 1.2, Y: 0, Z: 29.1},
				{X: 1.6, Y: 0, Z: 28.4},
			},
			FallSegments: []bool{true, true, true, false},
		}
		if _, err := b.FollowPath(context.Background(), req); err != nil {
			t.Fatalf("FollowPath failed: %v", err)
		}
		if b.pathFalling {
			t.Fatalf("expected b.pathFalling=false after chargingUntil interrupt")
		}
		sent := fs.snapshot()
		if ee := countOpcode(sent, 0xee); ee != 1 {
			t.Fatalf("expected immediate stop after 1 heartbeat on chargingUntil, got %d", ee)
		}
		if countOpcode(sent, 0xc9)+countOpcode(sent, 0xb7) != 0 {
			t.Fatal("charge is not proof of landing or stopping")
		}
	})
}

func TestFollowPathCancellationCannotReportTouchdown(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	fs := &recordingSessionClient{}
	fs.onSend = func(_ *mod.SendPacketRequest, _ int) { cancel() }
	b := &bridge{guid: "11", session: fs, position: [4]float32{0, 0, 20, 0}, positioned: true}
	_, err := b.FollowPath(ctx, &api.PathRequest{
		Run: true, Points: []*api.Waypoint{{Z: 19.9}, {Z: 19.6}}, FallSegments: []bool{true, false},
	})
	if err == nil || len(fs.snapshot()) != 1 || !b.pathFalling || b.positioned {
		t.Fatal("cancelled mid-air path must not submit a stop or landing or authorize another step")
	}
}

func TestFollowPathCrossRPCTimeoutRejectsGroundAndUsesLiveSpeed(t *testing.T) {
	prevTimeout := fallContinueTimeout
	fallContinueTimeout = 30 * time.Millisecond
	defer func() { fallContinueTimeout = prevTimeout }()

	fs := &recordingSessionClient{clockMs: 5000}
	b := &bridge{
		guid:       "11",
		session:    fs,
		position:   [4]float32{0, 0, 20, 0},
		positioned: true,
		runSpeed:   7.0,
	}
	// Mid-fall speed bump from 7.0 -> 14.0 on 1st 0xEE
	eeSeen := 0
	fs.onSend = func(req *mod.SendPacketRequest, _ int) {
		if req.Opcode == 0xee {
			eeSeen++
			if eeSeen == 1 {
				b.mu.Lock()
				b.runSpeed = 14.0
				b.mu.Unlock()
			}
		}
	}
	_, err := b.FollowPath(context.Background(), &api.PathRequest{
		Run: true,
		Points: []*api.Waypoint{
			{X: 0.4, Y: 0, Z: 19.9},
			{X: 0.9, Y: 0, Z: 19.6},
		},
		FallSegments: []bool{true, true},
	})
	if err != nil {
		t.Fatalf("mid-air chunk 1 failed: %v", err)
	}
	if !b.pathFalling {
		t.Fatalf("expected b.pathFalling=true after chunk 1")
	}
	sent1 := fs.snapshot()
	var xySpeeds []float32
	for _, pkt := range sent1 {
		if pkt.Opcode == 0xee {
			_, _, xy, hasFall := decodeFallFields(pkt.Payload)
			if hasFall {
				xySpeeds = append(xySpeeds, xy)
			}
		}
	}
	if len(xySpeeds) < 2 || math.Abs(float64(xySpeeds[0]-7.0)) > 1e-3 || math.Abs(float64(xySpeeds[len(xySpeeds)-1]-14.0)) > 1e-3 {
		t.Fatalf("expected live runSpeed transition 7.0 -> 14.0, got %v", xySpeeds)
	}

	// A late ground step must not silently turn an unfinished fall into a landing.
	time.Sleep(50 * time.Millisecond)
	_, err = b.FollowPath(context.Background(), &api.PathRequest{
		Run:    true,
		Points: []*api.Waypoint{{X: 1.5, Y: 0, Z: 19.6}},
	})
	if err == nil || !b.pathFalling || len(fs.snapshot()) != len(sent1) {
		t.Fatal("unresolved fall must reject the stale path without sending movement")
	}
}

func decodeFallFull(payload []byte) (pos [4]float32, fallTimeMs uint32, zspeed, dirX, dirY, xyspeed float32, hasFall bool) {
	off := 2
	flags := binary.LittleEndian.Uint32(payload[off : off+4])
	off += 4 + 2 + 4
	for i := 0; i < 4; i++ {
		pos[i] = math.Float32frombits(binary.LittleEndian.Uint32(payload[off+i*4 : off+i*4+4]))
	}
	off += 16
	if flags&(0x00200000|0x02000000) != 0 {
		off += 4
	}
	fallTimeMs = binary.LittleEndian.Uint32(payload[off : off+4])
	off += 4
	if flags&0x00001000 != 0 && off+16 <= len(payload) {
		hasFall = true
		zspeed = math.Float32frombits(binary.LittleEndian.Uint32(payload[off : off+4]))
		dirX = math.Float32frombits(binary.LittleEndian.Uint32(payload[off+4 : off+8]))
		dirY = math.Float32frombits(binary.LittleEndian.Uint32(payload[off+8 : off+12]))
		xyspeed = math.Float32frombits(binary.LittleEndian.Uint32(payload[off+12 : off+16]))
	}
	return
}

func TestFollowPathZSpeedGravityAndWireDirection(t *testing.T) {
	// Move along -X (yaw = pi): wire dirX must be cos(pi)=-1, dirY must be sin(pi)=0.
	fs := &recordingSessionClient{clockMs: 6000}
	b := &bridge{guid: "11", session: fs, position: [4]float32{0, 0, 50, math.Pi}, positioned: true, runSpeed: 7.0}
	pts := []*api.Waypoint{}
	fl := []bool{}
	for i := 1; i <= 10; i++ {
		ts := float64(i) * 0.05
		pts = append(pts, &api.Waypoint{X: float32(-7.0 * ts), Y: 0, Z: float32(50 - 0.5*wowGravity*ts*ts)})
		fl = append(fl, true)
	}
	if _, err := b.FollowPath(context.Background(), &api.PathRequest{Run: true, Points: pts, FallSegments: fl}); err != nil {
		t.Fatalf("FollowPath failed: %v", err)
	}
	var zs []float32
	for _, pkt := range fs.snapshot() {
		if pkt.Opcode == 0xee {
			_, _, zsp, dx, dy, _, ok := decodeFallFull(pkt.Payload)
			if !ok {
				t.Fatalf("expected FALLING fields")
			}
			if math.Abs(float64(dx+1.0)) > 1e-3 || math.Abs(float64(dy)) > 1e-3 {
				t.Fatalf("expected wire dirX=cos(pi)=-1, dirY=sin(pi)=0, got (%v, %v)", dx, dy)
			}
			zs = append(zs, zsp)
		}
	}
	if len(zs) < 3 || zs[0] != 0 || zs[len(zs)-1] <= 8.0 {
		t.Fatalf("expected zspeed to grow from 0 to >8 yd/s over 0.5s, got %v", zs)
	}
}

func TestFollowPathAirborneToSwimUsesWaterEntryPosition(t *testing.T) {
	fs := &recordingSessionClient{clockMs: 7000}
	b := &bridge{guid: "11", session: fs, position: [4]float32{0, 0, 20, 0}, positioned: true, runSpeed: 7.0}
	req := &api.PathRequest{
		Run: true,
		Points: []*api.Waypoint{
			{X: 0.35, Y: 0, Z: 19.8},
			{X: 0.70, Y: 0, Z: 18.0},
			{X: 1.05, Y: 0, Z: 16.33},
		},
		FallSegments: []bool{true, true, false},
		SwimSegments: []bool{false, false, true},
	}
	if _, err := b.FollowPath(context.Background(), req); err != nil {
		t.Fatalf("FollowPath failed: %v", err)
	}
	if b.pathFalling || !b.pathSwimming {
		t.Fatalf("expected pathFalling=false, pathSwimming=true after water entry")
	}
	sent := fs.snapshot()
	if c9 := countOpcode(sent, 0xc9); c9 != 0 {
		t.Fatalf("water entry must not send 0x0C9, got %d", c9)
	}
	for _, pkt := range sent {
		if pkt.Opcode == 0xca {
			pos, _, _, _, _, _, _ := decodeFallFull(pkt.Payload)
			if math.Abs(float64(pos[0]-1.05)) > 1e-3 || math.Abs(float64(pos[2]-16.33)) > 1e-3 {
				t.Fatalf("0x0CA must carry water entry position (1.05,0,16.33), got %v", pos)
			}
			return
		}
	}
	t.Fatalf("expected 0x0CA packet on water entry")
}

func TestFollowPathSeamCadenceAndNoBurst(t *testing.T) {
	fs := &recordingSessionClient{clockMs: 8000}
	b := &bridge{guid: "11", session: fs, position: [4]float32{0, 0, 700, 0}, positioned: true, runSpeed: 7.0}
	var eeStamps []time.Time
	fs.onSend = func(req *mod.SendPacketRequest, _ int) {
		if req.Opcode == 0xee {
			eeStamps = append(eeStamps, time.Now())
		}
		time.Sleep(8 * time.Millisecond)
	}
	zAt := func(i int) float32 {
		z, v := 700.0, 0.0
		for k := 0; k < i; k++ {
			v += wowGravity * 0.05
			if v > 40 {
				v = 40
			}
			z -= v * 0.05
		}
		return float32(z)
	}
	mk := func(from, to int) *api.PathRequest {
		pts := []*api.Waypoint{}
		fl := []bool{}
		for i := from; i <= to; i++ {
			ts := float64(i) * 0.05
			pts = append(pts, &api.Waypoint{X: float32(7.0 * ts), Y: 0, Z: zAt(i)})
			fl = append(fl, true)
		}
		return &api.PathRequest{Run: true, Points: pts, FallSegments: fl}
	}
	if _, err := b.FollowPath(context.Background(), mk(1, 20)); err != nil {
		t.Fatalf("chunk1: %v", err)
	}
	time.Sleep(70 * time.Millisecond)
	if _, err := b.FollowPath(context.Background(), mk(21, 40)); err != nil {
		t.Fatalf("chunk2: %v", err)
	}
	for i := 1; i < len(eeStamps); i++ {
		gap := eeStamps[i].Sub(eeStamps[i-1])
		if gap < 45*time.Millisecond {
			t.Fatalf("detected burst 0xEE packet at index %d: gap=%v", i, gap)
		}
	}
}
