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
)

func TestSwimStartPayload(t *testing.T) {
    // Verified 36-byte WoW 3.3.5a client packet: asq_20261225_knock_water_ref01.pkt #834.
    want, err := hex.DecodeString("010a0000200000004591a46ae95114c64a55b6c31c426042a60a063f0000000003050000")
    if err != nil {
        t.Fatal(err)
    }
    u32 := binary.LittleEndian.Uint32
    f32 := func(off int) float32 { return math.Float32frombits(u32(want[off:])) }
    p := [4]float32{f32(12), f32(16), f32(20), f32(24)}
    got := swimStartPayload(10, 1789169989, 1283, p)
    if len(got) != 36 {
        t.Fatalf("len=%d want 36", len(got))
    }
    if !bytes.Equal(got, want) {
        t.Fatalf("swimStartPayload mismatch:\ngot =%x\nwant=%x", got, want)
    }
    if u32(got[2:6]) != 0x00200000 || binary.LittleEndian.Uint16(got[6:8]) != 0 ||
        u32(got[8:12]) != 1789169989 || u32(got[28:32]) != 0 || u32(got[32:36]) != 1283 {
        t.Fatalf("unexpected swimStartPayload fields: %x", got)
    }
    // Verify exact parity with movementPayloadWithFall for multi-byte packed GUIDs and zero fallMs.
    for _, tc := range []struct {
        guid   uint64
        fallMs uint32
        wantN  int
    }{
        {10, 0, 36},
        {0x01020304, 750, 39},
    } {
        a := swimStartPayload(tc.guid, 12345, tc.fallMs, p)
        b := movementPayloadWithFall(tc.guid, 0x00200000, 12345, p, tc.fallMs, 0, 0, 0, 0)
        if len(a) != tc.wantN || !bytes.Equal(a, b) {
            t.Fatalf("guid=%#x fallMs=%d mismatch: len=%d got=%x want=%x", tc.guid, tc.fallMs, len(a), a, b)
        }
    }
}

// Replay only the final vertical step using the original client's measured
// clock and contact coordinates. Terrain and the full trajectory are checked
// separately. No invented packets or network connection.
func TestAsqWaterContact(t *testing.T) {
    records := asqRecords(t, "ASQ_P2_PKT", "950c47aebd1da882d3cbae62f04b422f588e1e1fdbbc6657545e8d7d367669bf")
    u32 := binary.LittleEndian.Uint32
    for _, seq := range []int{4104, 4477} {
        ack, prior, next := 4102, 4102, 4129
        if seq == 4477 { ack, prior, next = 4468, 4475, 4488 }
        request := records[ack-2-1]
        body := records[ack-1][44:]
        start := u32(body[12:])
        p, _, _, _, _, _, _ := decodeFallFull(append(append([]byte{},body[:2]...),body[6:]...))
        got, ok := hoverReleaseAck(request[44:],10,flightPermit|moveFlying,start,p)
        if !ok || u32(request[40:])!=flightDisable || !bytes.Equal(got,body) { t.Fatalf("release #%d",ack) }
        if prior != ack { p, _, _, _, _, _, _ = decodeFallFull(records[prior-1][44:]) }
        entry := records[seq-1][44:]
        target, ft, _, _, _, _, _ := decodeFallFull(entry)
        fs := &recordingSessionClient{clockMs:u32(entry[8:])-50}
        now := time.Now()
        b := &bridge{guid:"10", session:fs, position:p, positioned:true, pathFalling:true,
            moveFlags:moveFalling, fallClientStart:start, fallLastStep:now, fallDeadline:now,
            fallStart:now.Add(-time.Duration(ft)*time.Millisecond)}
        _, err := b.FollowPath(context.Background(), &api.PathRequest{Run:true,
            Points:[]*api.Waypoint{{X:target[0],Y:target[1],Z:target[2]}},
            FallSegments:[]bool{false}, SwimSegments:[]bool{true}})
        if err!=nil { t.Fatal(err) }
        sent := fs.snapshot()
        if len(sent)==0 || sent[0].Opcode!=0xca || !bytes.Equal(sent[0].Payload,entry) || countOpcode(sent,0xc9)!=0 || b.ackFall.ms!=ft {
            t.Fatalf("wrong water entry #%d",seq)
        }
        forward := records[next-1][44:]
        fs.clockMs=u32(forward[8:])-50
        if err=b.movePacket(context.Background(),0xb5,0x00200001,target);err!=nil { t.Fatal(err) }
        if !bytes.Equal(fs.snapshot()[len(sent)].Payload,forward) { t.Fatalf("swim start #%d",next) }
        exit:=4139;if seq==4477 {exit=4496}
        out:=records[exit-1][44:]
        shore,_,_,_,_,speed,_:=decodeFallFull(out)
        b.position=shore;b.moveFlags=u32(forward[2:]);b.swimSpeed=speed
        fs.clockMs=u32(out[8:])-50
        if err=b.leaveWaterOnFoot(context.Background(),shore,1,0);err!=nil {t.Fatal(err)}
        pair:=fs.snapshot()[len(sent)+1:]
        if len(pair)!=2 || !bytes.Equal(pair[0].Payload,out) || !bytes.Equal(pair[1].Payload,records[exit][44:]) {t.Fatalf("shore #%d",exit)}
    }
}
