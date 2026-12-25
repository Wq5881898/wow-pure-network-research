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
