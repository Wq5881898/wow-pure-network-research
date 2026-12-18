package main

import (
	"context"
	"encoding/binary"
	"math"
	"testing"
	"time"

	mod "github.com/agent-wow/agent-wow/pkg/modules/v1"
	"google.golang.org/grpc"
	"google.golang.org/protobuf/types/known/emptypb"
)

type fakeSessionClient struct {
	mod.SessionClient
	clockMs uint32
	sentCh  chan *mod.SendPacketRequest
}

func (f *fakeSessionClient) GetClock(_ context.Context, _ *emptypb.Empty, _ ...grpc.CallOption) (*mod.ClockResponse, error) {
	return &mod.ClockResponse{ClientTimeMs: f.clockMs}, nil
}

func (f *fakeSessionClient) SendPacket(_ context.Context, req *mod.SendPacketRequest, _ ...grpc.CallOption) (*emptypb.Empty, error) {
	f.sentCh <- req
	return &emptypb.Empty{}, nil
}

func TestAllForceSpeedChangeParsingAndAck(t *testing.T) {
	cases := []struct {
		name     string
		op       uint32
		wantAck  uint32
		extra    bool
		newSpeed float32
		check    func(*bridge) float32
	}{
		{"run_slow", 0x0e2, 0x0e3, true, 3.5, func(b *bridge) float32 { return b.runSpeed }},
		{"run_mount", 0x0e2, 0x0e3, true, 11.2, func(b *bridge) float32 { return b.runSpeed }},
		{"swim_buff", 0x0e6, 0x0e7, false, 6.5, func(b *bridge) float32 { return b.swimSpeed }},
		{"walk_change", 0x2da, 0x2db, false, 1.8, func(b *bridge) float32 { return b.walkSpeed }},
		{"run_back", 0x0e4, 0x0e5, false, 2.25, func(b *bridge) float32 { return b.runBackSpeed }},
		{"swim_back", 0x2dc, 0x2dd, false, 2.0, func(b *bridge) float32 { return b.swimBackSpeed }},
		{"flight", 0x381, 0x382, false, 28.0, func(b *bridge) float32 { return b.flightSpeed }},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			fs := &fakeSessionClient{clockMs: 12345, sentCh: make(chan *mod.SendPacketRequest, 4)}
			b := &bridge{guid: "11", session: fs, position: [4]float32{1, 2, 3, 0.5}, positioned: true, moveFlags: 0x00000001}
			payload := appendPackedGUID(nil, 11)
			payload = binary.LittleEndian.AppendUint32(payload, 7) // counter
			if tc.extra {
				payload = append(payload, 0) // WotLK 2.1.0 byte for MOVE_RUN
			}
			payload = binary.LittleEndian.AppendUint32(payload, math.Float32bits(tc.newSpeed))

			b.mu.Lock()
			b.handleForcedMovementPacket(tc.op, payload, 11)
			b.mu.Unlock()

			if got := tc.check(b); math.Abs(float64(got-tc.newSpeed)) > 1e-4 {
				t.Fatalf("speed state=%v want %v", got, tc.newSpeed)
			}
			select {
			case req := <-fs.sentCh:
				if req.Opcode != tc.wantAck {
					t.Fatalf("ack opcode=0x%x want 0x%x", req.Opcode, tc.wantAck)
				}
			case <-time.After(time.Second):
				t.Fatalf("timed out waiting for speed ack 0x%x", tc.wantAck)
			}
		})
	}
}

func TestForceRootUnrootAckAndState(t *testing.T) {
	fs := &fakeSessionClient{clockMs: 9999, sentCh: make(chan *mod.SendPacketRequest, 4)}
	b := &bridge{guid: "11", session: fs, position: [4]float32{10, 20, 30, 1.0}, positioned: true}

	// Root (0x0E8 -> 0x0E9)
	pRoot := appendPackedGUID(nil, 11)
	pRoot = binary.LittleEndian.AppendUint32(pRoot, 42)
	b.mu.Lock()
	b.handleForcedMovementPacket(0x0e8, pRoot, 11)
	b.mu.Unlock()
	if !b.isRooted() {
		t.Fatalf("expected rooted=true after 0x0E8")
	}
	req := <-fs.sentCh
	if req.Opcode != 0x0e9 {
		t.Fatalf("root ack=0x%x want 0x0e9", req.Opcode)
	}

	// Unroot (0x0EA -> 0x0EB)
	pUnroot := appendPackedGUID(nil, 11)
	pUnroot = binary.LittleEndian.AppendUint32(pUnroot, 43)
	b.mu.Lock()
	b.handleForcedMovementPacket(0x0ea, pUnroot, 11)
	b.mu.Unlock()
	if b.isRooted() {
		t.Fatalf("expected rooted=false after 0x0EA")
	}
	req = <-fs.sentCh
	if req.Opcode != 0x0eb {
		t.Fatalf("unroot ack=0x%x want 0x0eb", req.Opcode)
	}
}

func TestTimeSyncReqResp(t *testing.T) {
	fs := &fakeSessionClient{clockMs: 555666, sentCh: make(chan *mod.SendPacketRequest, 2)}
	b := &bridge{guid: "11", session: fs}
	reqPayload := binary.LittleEndian.AppendUint32(nil, 19)
	b.mu.Lock()
	b.handleForcedMovementPacket(0x390, reqPayload, 11)
	b.mu.Unlock()

	req := <-fs.sentCh
	if req.Opcode != 0x391 || len(req.Payload) != 8 {
		t.Fatalf("time sync resp op=0x%x len=%d", req.Opcode, len(req.Payload))
	}
	if cnt := binary.LittleEndian.Uint32(req.Payload[0:4]); cnt != 19 {
		t.Fatalf("counter=%d want 19", cnt)
	}
	if ts := binary.LittleEndian.Uint32(req.Payload[4:8]); ts != 555666 {
		t.Fatalf("timestamp=%d want 555666", ts)
	}
}

func TestTeleportPacketUpdatesPositionAndAcks(t *testing.T) {
	fs := &fakeSessionClient{clockMs: 77777, sentCh: make(chan *mod.SendPacketRequest, 2)}
	b := &bridge{guid: "11", session: fs, position: [4]float32{0, 0, 0, 0}, positioned: true, sequence: 5}
	// Build server MSG_MOVE_TELEPORT_ACK (0x0C7): PackedGUID + counter + MovementInfo
	p := appendPackedGUID(nil, 11)
	p = binary.LittleEndian.AppendUint32(p, 3)         // counter
	p = binary.LittleEndian.AppendUint32(p, 0)         // flags
	p = binary.LittleEndian.AppendUint16(p, 0)         // flags2
	p = binary.LittleEndian.AppendUint32(p, 1234)      // time
	for _, v := range []float32{-815.0, -5090.0, 0.64, 1.57} {
		p = binary.LittleEndian.AppendUint32(p, math.Float32bits(v))
	}
	p = binary.LittleEndian.AppendUint32(p, 0) // fallTime

	b.mu.Lock()
	b.handleForcedMovementPacket(0x0c7, p, 11)
	b.mu.Unlock()

	tp, ok := b.teleportedSince(5)
	if !ok {
		t.Fatalf("expected teleportedSince(5)=true")
	}
	if math.Abs(float64(tp[0]+815.0)) > 1e-3 || math.Abs(float64(tp[1]+5090.0)) > 1e-3 {
		t.Fatalf("unexpected teleport pos=%v", tp)
	}
	req := <-fs.sentCh
	if req.Opcode != 0x0c7 {
		t.Fatalf("teleport ack op=0x%x want 0x0c7", req.Opcode)
	}
}

func TestSelfMonsterMoveChargeSplineSyncAndLock(t *testing.T) {
	b := &bridge{guid: "9", position: [4]float32{6700, -4600, 720, 0}, positioned: true, sequence: 10}
	// Build Linear Charge SMSG_MONSTER_MOVE (0x0DD) targeting self (GUID 9):
	// PackedGUID + toggle(0) + startXYZ + splineId + moveType(3=FacingTarget) + targetGUID(8)
	// + splineFlags(0=Linear) + durationMs(550) + count(2) + destXYZ + 1 packed mid
	p := appendPackedGUID(nil, 9)
	p = append(p, 0) // toggle
	for _, v := range []float32{6700.0, -4600.0, 720.0} {
		p = binary.LittleEndian.AppendUint32(p, math.Float32bits(v))
	}
	p = binary.LittleEndian.AppendUint32(p, 101)               // splineId
	p = append(p, 3)                                           // MonsterMoveFacingTarget
	p = binary.LittleEndian.AppendUint64(p, 0xF130001D0000001) // mob guid
	p = binary.LittleEndian.AppendUint32(p, 0)                 // Linear splineFlags
	p = binary.LittleEndian.AppendUint32(p, 550)               // durationMs (550ms)
	p = binary.LittleEndian.AppendUint32(p, 2)                 // count=2 (1 dest + 1 packed offset)
	for _, v := range []float32{6718.5, -4592.0, 721.25} {
		p = binary.LittleEndian.AppendUint32(p, math.Float32bits(v))
	}
	p = binary.LittleEndian.AppendUint32(p, 0) // packed offset

	b.mu.Lock()
	b.handleForcedMovementPacket(0x0dd, p, 9)
	b.mu.Unlock()

	if !b.isCharging() {
		t.Fatalf("expected isCharging()=true during 550ms charge spline")
	}
	tp, ok := b.teleportedSince(10)
	if !ok {
		t.Fatalf("expected serverPosition updated after self 0x0DD")
	}
	if math.Abs(float64(tp[0]-6718.5)) > 1e-3 || math.Abs(float64(tp[1]+4592.0)) > 1e-3 || math.Abs(float64(tp[2]-721.25)) > 1e-3 {
		t.Fatalf("charge dest=%v want [6718.5 -4592.0 721.25]", tp)
	}

	// CatmullRom spline (0x00040000): LAST point in array is destination!
	p2 := appendPackedGUID(nil, 9)
	p2 = append(p2, 0)
	for _, v := range []float32{1, 2, 3} {
		p2 = binary.LittleEndian.AppendUint32(p2, math.Float32bits(v))
	}
	p2 = binary.LittleEndian.AppendUint32(p2, 102)
	p2 = append(p2, 0)          // MonsterMoveNormal
	p2 = binary.LittleEndian.AppendUint32(p2, 0x00040000) // Catmullrom
	p2 = binary.LittleEndian.AppendUint32(p2, 400)        // durationMs
	p2 = binary.LittleEndian.AppendUint32(p2, 2)          // 2 full Vector3 points
	for _, v := range []float32{5, 6, 7, 10, 20, 30} {
		p2 = binary.LittleEndian.AppendUint32(p2, math.Float32bits(v))
	}
	_, dest2, _, _, dur2, ok2 := parseSelfMonsterMove(p2)
	if !ok2 || dur2 != 400 || dest2 != [3]float32{10, 20, 30} {
		t.Fatalf("catmullrom parse got ok=%v dur=%d dest=%v", ok2, dur2, dest2)
	}
}

func TestClientControlUpdateBlocksAndRestoresMovement(t *testing.T) {
	b := &bridge{guid: "9", position: [4]float32{10, 20, 30, 0}, positioned: true}
	// SMSG_CLIENT_CONTROL_UPDATE (0x159): PackedGUID(9) + uint8(0) disables client movement.
	pDisable := append(appendPackedGUID(nil, 9), 0)
	b.mu.Lock()
	b.handleForcedMovementPacket(0x159, pDisable, 9)
	b.mu.Unlock()
	if !b.isClientControlDisabled() || !b.isMovementBlocked() {
		t.Fatalf("expected clientControlDisabled=true and isMovementBlocked()=true")
	}
	// Another unit's control update must not affect self.
	pOther := append(appendPackedGUID(nil, 42), 1)
	b.mu.Lock()
	b.handleForcedMovementPacket(0x159, pOther, 9)
	b.mu.Unlock()
	if !b.isClientControlDisabled() {
		t.Fatalf("other unit 0x159 must not restore self control")
	}
	// Restore self control: uint8(1).
	pEnable := append(appendPackedGUID(nil, 9), 1)
	b.mu.Lock()
	b.handleForcedMovementPacket(0x159, pEnable, 9)
	b.mu.Unlock()
	if b.isClientControlDisabled() || b.isMovementBlocked() {
		t.Fatalf("expected clientControlDisabled=false after allowMove=1")
	}
}

func TestTransferPendingNewWorldAndWorldportAck(t *testing.T) {
	fs := &fakeSessionClient{clockMs: 5555, sentCh: make(chan *mod.SendPacketRequest, 4)}
	b := &bridge{
		guid:         "9",
		session:      fs,
		position:     [4]float32{100, 200, 30, 0},
		positioned:   true,
		currentMapID: 1,
		pathFalling:  true,
		pathSwimming: true,
		sequence:     20,
	}

	// 1. SMSG_TRANSFER_PENDING (0x03F) sets transferPending and blocks movement.
	pPending := binary.LittleEndian.AppendUint32(nil, 0) // Eastern Kingdoms (map 0)
	b.mu.Lock()
	b.handleForcedMovementPacket(0x03f, pPending, 9)
	b.mu.Unlock()
	if !b.isTransferPending() || !b.isMovementBlocked() {
		t.Fatalf("expected transferPending=true on 0x03F")
	}

	// 2. SMSG_TRANSFER_ABORTED (0x040) clears transferPending.
	pAbort := append(binary.LittleEndian.AppendUint32(nil, 0), 1)
	b.mu.Lock()
	b.handleForcedMovementPacket(0x040, pAbort, 9)
	b.mu.Unlock()
	if b.isTransferPending() {
		t.Fatalf("expected transferPending=false after 0x040")
	}

	// 3. Re-enter transfer pending (with stale root & charge lock) then receive SMSG_NEW_WORLD (0x03E) -> must clear all & emit MSG_MOVE_WORLDPORT_ACK (0x0DC).
	b.mu.Lock()
	b.rooted = true
	b.chargingUntil = time.Now().Add(2 * time.Second)
	b.handleForcedMovementPacket(0x03f, pPending, 9)
	pNewWorld := binary.LittleEndian.AppendUint32(nil, 0) // map 0
	for _, v := range []float32{-8949.95, -132.493, 83.5312, 0.0} {
		pNewWorld = binary.LittleEndian.AppendUint32(pNewWorld, math.Float32bits(v))
	}
	b.handleForcedMovementPacket(0x03e, pNewWorld, 9)
	b.mu.Unlock()

	if b.isTransferPending() || b.isRooted() || b.isCharging() || b.isMovementBlocked() {
		t.Fatalf("expected transferPending/rooted/charging cleared after 0x03E")
	}
	if b.currentMapID != 0 {
		t.Fatalf("currentMapID=%d want 0", b.currentMapID)
	}
	if b.pathFalling || b.pathSwimming {
		t.Fatalf("expected pathFalling/pathSwimming reset after 0x03E")
	}
	tp, ok := b.teleportedSince(20)
	if !ok || math.Abs(float64(tp[0]+8949.95)) > 1e-2 || math.Abs(float64(tp[2]-83.5312)) > 1e-2 {
		t.Fatalf("unexpected new world pos=%v ok=%v", tp, ok)
	}
	req := <-fs.sentCh
	if req.Opcode != 0x0dc {
		t.Fatalf("worldport ack op=0x%x want 0x0dc", req.Opcode)
	}
	if len(req.Payload) != 0 {
		t.Fatalf("worldport ack payload len=%d want 0", len(req.Payload))
	}
}

