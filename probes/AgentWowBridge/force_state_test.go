package main

import (
	"bytes"
	"context"
	"encoding/binary"
	"encoding/hex"
	"math"
	"testing"
	"time"
	api "wow-research/bridge/api"

	mod "github.com/agent-wow/agent-wow/pkg/modules/v1"
	"google.golang.org/grpc"
	"google.golang.org/protobuf/types/known/emptypb"
)

type fakeSessionClient struct {
	mod.SessionClient
	clockMs uint32
	sentCh  chan *mod.SendPacketRequest
}

// These are incoming records from agent_wow_bridge_tc06_standby_1797490472.packets.json.
// They exercise local state invariants, not reference client ACK parity.
func replayTC06(t *testing.T, b *bridge, seq int) {
	t.Helper()
	records := map[int]struct{ op uint32; body string }{
		1538: {0xe8,"010b03000000"},
		1637: {0xe2,"010b040000000000002841"},
		1640: {0xea,"010b07000000"},
		1642: {0xc7,"010b08000000000000000000904c000ba4a81ec43d4086c5021a2242d6dead4000000000"},
	}
	in, ok := records[seq]
	if !ok { t.Fatal(seq) }
	data, err := hex.DecodeString(in.body)
	if err != nil { t.Fatal(err) }
	b.mu.Lock()
	b.handleForcedMovementPacket(in.op, data, 11)
	b.mu.Unlock()
}

func TestTC06PreservesSwimmingThroughRootSpeedUnroot(t *testing.T) {
	fs := &fakeSessionClient{clockMs: 9999, sentCh: make(chan *mod.SendPacketRequest, 3)}
	b := &bridge{session:fs, guid:"11", positioned:true, moveFlags:0x00200001}
	for _, seq := range []int{1538,1637,1640} { replayTC06(t,b,seq) }
	for _, op := range []uint32{0xe9,0xe3,0xeb} {
		select {
		case ack := <-fs.sentCh:
			flags := binary.LittleEndian.Uint32(ack.Payload[6:])
			if ack.Opcode != op || flags&0x00200000==0 || flags&maskMoving!=0 || (op!=0xeb && flags&moveRoot==0) || (op==0xeb && flags&moveRoot!=0) {
				t.Fatalf("wrong transition op=%x flags=%x", ack.Opcode, flags)
			}
		case <-time.After(time.Second): t.Fatal("missing ack")
		}
	}
}

// Use observed coordinates/clocks as inputs; independently reconstruct the
// order counter, flags, jump fields, fall time and speed from preceding events.
func TestAsqCapturedRootAndSpeed(t *testing.T) {
	records := asqRecords(t, "ASQ_FORCE_PKT", "42c04cd12650034e778d1cba5469d9c6a05f537843751c1add1452703088cd9b")
	u32 := binary.LittleEndian.Uint32
	for _, seq := range []int{1752, 3224, 3240, 3400, 3413} {
		ack := map[int]int{1752:1754, 3224:3226, 3240:3241, 3400:3402, 3413:3414}[seq]
		req, reply := records[seq-1], records[ack-1]
		if string(req[:4]) != "SMSG" || string(reply[:4]) != "CMSG" { t.Fatal("direction mismatch") }
		body := reply[44:]
		clock := u32(body[12:])
		fs := &fakeSessionClient{clockMs: clock, sentCh: make(chan *mod.SendPacketRequest, 1)}
		b := &bridge{guid:"10", session:fs, positioned:true}
		for i := range b.position { b.position[i] = math.Float32frombits(u32(body[16+i*4:])) }
		switch seq {
		case 3224:
			b.moveFlags = u32(records[3220-1][46:])
		case 3400:
			jump := records[3395-1][44:]
			_, _, b.fallZSpeed0, b.fallCos, b.fallSin, b.fallXY, _ = decodeFallFull(jump)
			ms := clock-u32(jump[8:])
			b.fallZSpeed = b.fallZSpeed0 + float32(wowGravity*float64(ms)/1000)
			if b.fallZSpeed <= 0 || !b.publishAirborne(b.position, u32(jump[2:]), ms, 0) { t.Fatal("expected descent") }
		case 3413:
			_, b.ackFall.ms, _, _, _, _, _ = decodeFallFull(records[3404-1][44:])
		}
		b.mu.Lock()
		b.handleForcedMovementPacket(u32(req[40:]), req[44:], 10)
		b.mu.Unlock()
		select {
		case got := <-fs.sentCh:
			if got.Opcode != u32(reply[40:]) || !bytes.Equal(got.Payload,body) { t.Fatalf("ACK mismatch #%d",ack) }
		case <-time.After(time.Second): t.Fatalf("missing ACK #%d",ack)
		}
	}
}

func TestAsqGroundRelease(t *testing.T) {
	records := asqRecords(t, "ASQ_FORCE_PKT", "42c04cd12650034e778d1cba5469d9c6a05f537843751c1add1452703088cd9b")
	u32 := binary.LittleEndian.Uint32
	for _, mode := range []string{"contact", "no-proof", "wrong-map", "old-root", "expired", "air", "moved"} {
		t.Run(mode, func(t *testing.T) {
			fs := &fakeSessionClient{clockMs:u32(records[1792-1][56:]), sentCh:make(chan *mod.SendPacketRequest, 3)}
			b := &bridge{guid:"10", positioned:true, sequence:1751, started:time.Now()}
			for i := range b.position { b.position[i]=math.Float32frombits(u32(records[1754-1][60+4*i:])) }
			apply := func(seq int) {
				rec := records[seq-1]
				_, err := b.OnPacket(context.Background(), &mod.WorldPacket{Opcode:u32(rec[40:]), Payload:rec[44:]})
				if err != nil { t.Fatal(err) }
			}
			apply(1752)
			page, err := b.Poll(context.Background(), &api.PollRequest{After:1751})
			if err!=nil || page.RootedAt==nil { t.Fatal("missing root snapshot") }
			support:=page.RootedAt
			floor:=float32(61.21555933163185) // Map 0 terrain at #1754, independently checked in Python
			support.FloorZ=&floor
			switch mode {
			case "wrong-map": support.MapId++
			case "old-root": support.Sequence--
			case "air": floor-=1
			case "no-proof": support=nil
			}
			if _, err=b.Poll(context.Background(),&api.PollRequest{After:1752,Support:support});err!=nil { t.Fatal(err) }
			if mode=="expired" { b.rootSupport.checked=time.Now().Add(-time.Minute) }
			if mode=="moved" { b.position[2]++ }
			b.session=fs
			apply(1791)
			select {case <-b.ackTail: case <-time.After(time.Second): t.Fatal("release blocked")}
			if mode!="contact" {
				if len(fs.sentCh)!=1 || (<-fs.sentCh).Opcode!=0xeb { t.Fatal("unverified landing") }
				return
			}
			if len(fs.sentCh)!=2 { t.Fatal("expected release and contact") }
			for _,seq:=range []int{1792,1795} {
				got, want:=<-fs.sentCh, records[seq-1]
				if got.Opcode!=u32(want[40:]) || !bytes.Equal(got.Payload,want[44:]) { t.Fatalf("reference differs #%d",seq) }
			}
		})
	}
}

func TestTC06AirborneSpeedUsesCompleteSample(t *testing.T) {
	fs := &fakeSessionClient{clockMs: 9999, sentCh: make(chan *mod.SendPacketRequest, 1)}
	b := &bridge{session:fs, guid:"11", positioned:true, fallZSpeed:5.631, fallCos:1, fallXY:7}
	pos := [4]float32{-420.43,-4263.34,42.96,0}
	if !b.publishAirborne(pos,moveFalling|1,1301,0) { t.Fatal("sample rejected") }
	replayTC06(t,b,1637)
	select {
	case ack := <-fs.sentCh:
		move := movementPayloadWithFall(11,moveFalling|1,9999,pos,1301,b.fallZSpeed,1,0,7)
		if len(ack.Payload)!=len(move)+8 || !bytes.Equal(ack.Payload[6:len(ack.Payload)-4],move[2:]) { t.Fatal("lost airborne movement info") }
	case <-time.After(time.Second): t.Fatal("missing speed ack")
	}
}

func TestTC06QueuedAckInvalidatedByTeleport(t *testing.T) {
	fs := &fakeSessionClient{clockMs: 9999, sentCh: make(chan *mod.SendPacketRequest, 3)}
	gate := make(chan struct{})
	b := &bridge{session:fs, guid:"11", positioned:true, ackTail:gate}
	replayTC06(t,b,1637)
	replayTC06(t,b,1642)
	close(gate)
	select { case <-b.ackTail: case <-time.After(time.Second): t.Fatal("blocked queue") }
	select {
	case ack := <-fs.sentCh:
		if ack.Opcode!=0xc7 || len(fs.sentCh)!=0 { t.Fatal("stale speed ack after teleport") }
	case <-time.After(time.Second): t.Fatal("missing teleport ack")
	}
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

func TestAsqTeleportOrderEcho(t *testing.T) {
	records:=asqRecords(t,"ASQ_P2_PKT","950c47aebd1da882d3cbae62f04b422f588e1e1fdbbc6657545e8d7d367669bf")
	for _,pair:=range [][2]int{{1033,1034},{1985,1987},{4289,4290}} {
		ack:=records[pair[1]-1][44:]
		fs:=&fakeSessionClient{clockMs:binary.LittleEndian.Uint32(ack[6:]),sentCh:make(chan *mod.SendPacketRequest,1)}
		b:=&bridge{guid:"10",session:fs}
		b.handleForcedMovementPacket(0xc7,records[pair[0]-1][44:],10)
		select {
		case p:=<-fs.sentCh:
			if p.Opcode!=0xc7 || string(p.Payload)!=string(ack) {t.Fatalf("wrong teleport ACK #%d",pair[1])}
		case <-time.After(time.Second):t.Fatal("missing teleport ACK")
		}
	}
}

func TestTransportTransferNeverPublishesLocalPosition(t *testing.T) {
    records:=asqRecords(t,"ASQ_P2_PKT","950c47aebd1da882d3cbae62f04b422f588e1e1fdbbc6657545e8d7d367669bf")
    fs:=&fakeSessionClient{sentCh:make(chan *mod.SendPacketRequest,1)}
    b:=&bridge{guid:"10",session:fs}
    for _,ids:=range [][3]int{{1267,1269,1275},{1511,1513,1518},{1826,1828,1832},{2665,2667,2672},{3397,3399,3403},{3766,3768,3774}} {
        for _,id:=range ids[:2] {
            rec:=records[id-1]
            b.mu.Lock()
            b.handleForcedMovementPacket(binary.LittleEndian.Uint32(rec[40:]),rec[44:],10)
            b.mu.Unlock()
        }
        select {
        case ack:=<-fs.sentCh:
            ref:=records[ids[2]-1]
            if ack.Opcode!=binary.LittleEndian.Uint32(ref[40:]) || len(ack.Payload)!=0 || len(ref)!=44 {t.Fatal(ids)}
        case <-time.After(time.Second):t.Fatal("missing worldport ack")
        }
        ride:=ids[0]!=3766
        if b.isMovementBlocked()!=ride || b.positioned==ride || b.serverPositionValid==ride {t.Fatal(ids)}
        if ride && (b.position==b.transportLocal || b.serverPosition==b.transportLocal) {t.Fatal("local offset exposed")}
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

func TestC07FearConfuseControlHandoff(t *testing.T) {
	u32 := binary.LittleEndian.Uint32
	f32 := func(b []byte, off int) float32 { return math.Float32frombits(u32(b[off : off+4])) }
	mustHex := func(s string) []byte {
		t.Helper()
		b, err := hex.DecodeString(s)
		if err != nil {
			t.Fatal(err)
		}
		return b
	}

	t.Run("real_capture_fear_stop_restore_and_speed_ack", func(t *testing.T) {
		// Exact B-machine WoW 3.3.5a (12340) capture from asq_20261219_flight01.pkt:
		// #45589 SMSG_MONSTER_MOVE (Fear spline), #45590 SMSG_CLIENT_CONTROL_UPDATE (allow=0),
		// #45596 SMSG_MONSTER_MOVE (MonsterMoveStop), #45597 SMSG_CLIENT_CONTROL_UPDATE (allow=1),
		// #45598 SMSG_FORCE_RUN_SPEED_CHANGE (7.0) -> #45599 CMSG_FORCE_RUN_SPEED_CHANGE_ACK.
		fearSpline := mustHex("010a00142eaa43527292c514ae8341e6aa760e0000000000e7060000040000008262a6431e2492c582a98341fb37000004d83f000e703f00")
		ctrlOff := mustHex("010a00")
		fearStop := mustHex("010a008ba1a943026792c508ac834165ab760e01")
		ctrlOn := mustHex("010a01")
		speedReq := mustHex("010a04000000000000e040")

		fs := &recordingSessionClient{clockMs: 0x5d6b}
		preFear := [4]float32{340.36, -4686.29, 16.46, 0.0}
		b := &bridge{
			guid:       "10",
			session:    fs,
			position:   preFear,
			positioned: true,
			runSpeed:   7.0,
			moveFlags:  moveForward, // Simulate player running when Fear hits.
			sequence:   100,
		}

		// 1. Fear spline + 0x159 allow=0 take server control and clear stale moving flags.
		b.mu.Lock()
		b.handleForcedMovementPacket(0x0dd, fearSpline, 10)
		b.sequence++
		b.handleForcedMovementPacket(0x159, ctrlOff, 10)
		b.sequence++
		b.mu.Unlock()

		if !b.isClientControlDisabled() || !b.isMovementBlocked() {
			t.Fatalf("expected control disabled during Fear")
		}
		if b.moveFlags&maskMoving != 0 {
			t.Fatalf("stale moving flags survived Fear start: %#08x", b.moveFlags)
		}

		// FollowPath while feared must emit ZERO client movement packets.
		resp, err := b.FollowPath(context.Background(), &api.PathRequest{
			Run:    true,
			Points: []*api.Waypoint{{X: 342.0, Y: -4686.29, Z: 16.46}},
		})
		if err != nil {
			t.Fatalf("FollowPath during Fear returned error: %v", err)
		}
		if got := len(fs.snapshot()); got != 0 {
			t.Fatalf("fabricated %d client packets while under Fear control", got)
		}
		if len(resp.SubmittedPosition) != 4 || math.Abs(float64(resp.SubmittedPosition[0]-preFear[0])) < 1.0 {
			t.Fatalf("expected Fear spline position during control loss, got %v", resp.SubmittedPosition)
		}

		// 2. Fear ends mid-spline: #45596 MonsterMoveStop + #45597 0x159 allow=1.
		b.mu.Lock()
		b.handleForcedMovementPacket(0x0dd, fearStop, 10)
		b.sequence++
		b.handleForcedMovementPacket(0x159, ctrlOn, 10)
		b.sequence++
		b.mu.Unlock()

		if b.isClientControlDisabled() || b.isCharging() || b.isMovementBlocked() {
			t.Fatalf("expected full control restored after 0x159 allow=1")
		}
		wantStopXYZ := [3]float32{f32(fearStop, 3), f32(fearStop, 7), f32(fearStop, 11)}
		if b.position[0] != wantStopXYZ[0] || b.position[1] != wantStopXYZ[1] || b.position[2] != wantStopXYZ[2] {
			t.Fatalf("post-Fear pos=%v want exact MonsterMoveStop %v", b.position[:3], wantStopXYZ)
		}

		// 3. Server sends #45598 0x0E2 speed change right after restore -> must ACK with stationary flags=0 and exact stop XYZ.
		b.mu.Lock()
		b.handleForcedMovementPacket(0x0e2, speedReq, 10)
		tail := b.ackTail
		b.mu.Unlock()
		select {
		case <-tail:
		case <-time.After(time.Second):
			t.Fatal("timed out waiting for post-Fear 0x0E3 speed ACK")
		}
		sent := fs.snapshot()
		if len(sent) != 1 || sent[0].Opcode != 0x0e3 {
			t.Fatalf("expected single 0x0E3 speed ACK, got %d packets", len(sent))
		}
		ack := sent[0].Payload
		if len(ack) != 40 || u32(ack[6:10]) != 0 {
			t.Fatalf("0x0E3 len=%d flags=%#08x want len=40 flags=0", len(ack), u32(ack[6:10]))
		}
		for i := 0; i < 3; i++ {
			if got := f32(ack, 16+i*4); got != wantStopXYZ[i] {
				t.Fatalf("0x0E3 axis %d=%v want %v (must not pull back to pre-Fear)", i, got, wantStopXYZ[i])
			}
		}

		// 4. Subsequent FollowPath resumes from exact MonsterMoveStop position, never pre-Fear.
		nextTarget := &api.Waypoint{X: wantStopXYZ[0] + 0.5, Y: wantStopXYZ[1], Z: wantStopXYZ[2]}
		if _, err := b.FollowPath(context.Background(), &api.PathRequest{Run: true, Points: []*api.Waypoint{nextTarget}}); err != nil {
			t.Fatalf("post-Fear FollowPath failed: %v", err)
		}
		sentAfter := fs.snapshot()[1:]
		if len(sentAfter) < 2 || sentAfter[0].Opcode != 0x0b5 {
			t.Fatalf("expected post-Fear 0x0B5 start, got %d packets", len(sentAfter))
		}
		startPkt := sentAfter[0].Payload
		for i := 0; i < 3; i++ {
			if got := f32(startPkt, 12+i*4); got != wantStopXYZ[i] {
				t.Fatalf("post-Fear 0x0B5 start axis %d=%v want %v", i, got, wantStopXYZ[i])
			}
		}
	})

	t.Run("real_capture_confuse_polymorph_stop_and_resume", func(t *testing.T) {
		// Exact B-machine WoW 3.3.5a capture from asq_20261219_flight01.pkt:
		// #45560 SMSG_MONSTER_MOVE (Confuse/.aura 118), #45561 0x159 allow=0,
		// #45566 SMSG_MONSTER_MOVE (MonsterMoveStop), #45567 0x159 allow=1.
		confuseSpline := mustHex("010a00142eaa43527292c514ae834197a5760e0000000000ec01000001000000a0eba9436a6992c582a98341")
		ctrlOff := mustHex("010a00")
		confuseStop := mustHex("010a009a1daa431d7092c5f2ac8341d1a5760e01")
		ctrlOn := mustHex("010a01")

		fs := &recordingSessionClient{clockMs: 0x56cb}
		b := &bridge{
			guid:       "10",
			session:    fs,
			position:   [4]float32{340.36, -4686.29, 16.46, 0.0},
			positioned: true,
			runSpeed:   7.0,
			sequence:   50,
		}
		b.mu.Lock()
		b.handleForcedMovementPacket(0x0dd, confuseSpline, 10)
		b.sequence++
		b.handleForcedMovementPacket(0x159, ctrlOff, 10)
		b.sequence++
		b.mu.Unlock()

		if _, err := b.FollowPath(context.Background(), &api.PathRequest{
			Run: true, Points: []*api.Waypoint{{X: 341.0, Y: -4686.29, Z: 16.46}},
		}); err != nil {
			t.Fatal(err)
		}
		if len(fs.snapshot()) != 0 {
			t.Fatalf("must not emit movement packets while confused")
		}

		b.mu.Lock()
		b.handleForcedMovementPacket(0x0dd, confuseStop, 10)
		b.sequence++
		b.handleForcedMovementPacket(0x159, ctrlOn, 10)
		b.sequence++
		b.mu.Unlock()

		wantXYZ := [3]float32{f32(confuseStop, 3), f32(confuseStop, 7), f32(confuseStop, 11)}
		if _, err := b.FollowPath(context.Background(), &api.PathRequest{
			Run: true, Points: []*api.Waypoint{{X: wantXYZ[0] + 0.5, Y: wantXYZ[1], Z: wantXYZ[2]}},
		}); err != nil {
			t.Fatal(err)
		}
		sent := fs.snapshot()
		if len(sent) < 2 || sent[0].Opcode != 0x0b5 {
			t.Fatalf("expected post-Confuse 0x0B5 start, got %d packets", len(sent))
		}
		for i := 0; i < 3; i++ {
			if got := f32(sent[0].Payload, 12+i*4); got != wantXYZ[i] {
				t.Fatalf("post-Confuse 0x0B5 axis %d=%v want %v", i, got, wantXYZ[i])
			}
		}
	})

	t.Run("natural_expiry_without_stop_clears_spline_timer_and_keeps_synced_endpoint", func(t *testing.T) {
		fs := &recordingSessionClient{clockMs: 50000}
		prePos := [4]float32{100.0, 200.0, 30.0, 0.0}
		b := &bridge{
			guid:       "9",
			session:    fs,
			position:   prePos,
			positioned: true,
			runSpeed:   7.0,
			moveFlags:  moveForward,
			sequence:   200,
		}
		makeLinearSpline := func(start, dest [3]float32, splineID, durMs uint32) []byte {
			p := appendPackedGUID(nil, 9)
			p = append(p, 0)
			for _, v := range start {
				p = binary.LittleEndian.AppendUint32(p, math.Float32bits(v))
			}
			p = binary.LittleEndian.AppendUint32(p, splineID)
			p = append(p, 0) // MonsterMoveNormal
			p = binary.LittleEndian.AppendUint32(p, 0) // linear
			p = binary.LittleEndian.AppendUint32(p, durMs)
			p = binary.LittleEndian.AppendUint32(p, 1) // 1 point = dest
			for _, v := range dest {
				p = binary.LittleEndian.AppendUint32(p, math.Float32bits(v))
			}
			return p
		}

		pDisable := append(appendPackedGUID(nil, 9), 0)
		pEnable := append(appendPackedGUID(nil, 9), 1)
		midDest := [3]float32{108.0, 204.0, 30.0}
		finalDest := [3]float32{115.0, 212.0, 31.0}

		// Enter Fear -> two sequential server splines -> speed change while disabled (suppressed).
		b.mu.Lock()
		b.handleForcedMovementPacket(0x159, pDisable, 9)
		b.sequence++
		b.handleForcedMovementPacket(0x0dd, makeLinearSpline([3]float32{100, 200, 30}, midDest, 1, 2000), 9)
		b.sequence++
		b.handleForcedMovementPacket(0x0dd, makeLinearSpline(midDest, finalDest, 2, 5000), 9)
		b.sequence++
		speedWhileFeared := appendPackedGUID(nil, 9)
		speedWhileFeared = binary.LittleEndian.AppendUint32(speedWhileFeared, 1)
		speedWhileFeared = append(speedWhileFeared, 0)
		speedWhileFeared = binary.LittleEndian.AppendUint32(speedWhileFeared, math.Float32bits(7.0))
		b.handleForcedMovementPacket(0x0e2, speedWhileFeared, 9)
		b.mu.Unlock()

		// Calling FollowPath while feared must send ZERO packets.
		if _, err := b.FollowPath(context.Background(), &api.PathRequest{
			Run: true, Points: []*api.Waypoint{{X: 116.0, Y: 212.0, Z: 31.0}},
		}); err != nil {
			t.Fatal(err)
		}
		if len(fs.snapshot()) != 0 {
			t.Fatalf("expected 0 packets while clientControlDisabled=true, got %d", len(fs.snapshot()))
		}

		// Control restored via 0x159 allow=1 BEFORE 5000ms chargingUntil expires (no MonsterMoveStop).
		b.mu.Lock()
		b.handleForcedMovementPacket(0x159, pEnable, 9)
		b.sequence++
		b.mu.Unlock()

		if b.isClientControlDisabled() || b.isCharging() || b.isMovementBlocked() {
			t.Fatalf("expected control immediately restored after 0x159 allow=1 (charging=%v blocked=%v)",
				b.isCharging(), b.isMovementBlocked())
		}
		if b.position[0] != finalDest[0] || b.position[1] != finalDest[1] || b.position[2] != finalDest[2] {
			t.Fatalf("post-restore pos=%v want %v", b.position[:3], finalDest)
		}

		// FollowPath immediately resumes from finalDest (115, 212, 31), never prePos (100, 200, 30)!
		if _, err := b.FollowPath(context.Background(), &api.PathRequest{
			Run: true, Points: []*api.Waypoint{{X: 115.5, Y: 212.0, Z: 31.0}},
		}); err != nil {
			t.Fatalf("post-restore FollowPath failed: %v", err)
		}
		sent := fs.snapshot()
		if len(sent) < 2 || sent[0].Opcode != 0x0b5 {
			t.Fatalf("expected 0x0B5 resume packet, got %d packets", len(sent))
		}
		for i := 0; i < 3; i++ {
			if got := f32(sent[0].Payload, 12+i*4); got != finalDest[i] {
				t.Fatalf("resumed 0x0B5 start axis %d=%v want %v (must not pull back to %v)",
					i, got, finalDest[i], prePos[i])
			}
		}
	})
}

