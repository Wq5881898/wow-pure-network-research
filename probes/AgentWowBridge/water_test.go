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

func TestFollowPathAirborneKnockbackToDeepWaterEntry(t *testing.T) {
    u32 := binary.LittleEndian.Uint32
    // Crystal Lake knock-water #834 contact point and clock (docs/277).
    const (
        swimClock uint32 = 1789169989
        fallMs    uint32 = 1283
    )
    target := [3]float32{-9492.47754, -364.66632, 56.06456}
    // 1.4 yd back along the #834 knockback trajectory at water surface Z=57.631035
    // so both b.fallXY > 0 and horizontal distance > 0.001 hold at water entry.
    startPos := [4]float32{
        target[0] + float32(0.23641*1.4),
        target[1] + float32(0.97165*1.4),
        57.631035,
        0.5236,
    }
    yaw := float32(math.Atan2(float64(target[1]-startPos[1]), float64(target[0]-startPos[0])))
    if yaw < 0 {
        yaw += 2 * math.Pi
    }
    wantPos := [4]float32{target[0], target[1], target[2], yaw}

    t.Run("airborne_knockback_clears_flags_and_preserves_fallTime", func(t *testing.T) {
        fs := &recordingSessionClient{clockMs: swimClock - 50}
        now := time.Now()
        b := &bridge{
            guid:              "10",
            session:           fs,
            position:          startPos,
            positioned:        true,
            runSpeed:          7.0,
            swimSpeed:         4.722222,
            pathFalling:       true,
            moveFlags:         1 | moveFalling | 0x4000, // FORWARD | FALLING | PENDING_STOP
            fallXY:            10.0,
            fallClientStart:   swimClock - fallMs,
            fallClientElapsed: fallMs - 50,
            fallStepCount:     2,
            fallLastStep:      now,
            fallDeadline:      now,
            fallStart:         now.Add(-time.Duration(fallMs) * time.Millisecond),
        }
        nextSwim := &api.Waypoint{X: target[0] - 0.2, Y: target[1] - 0.2, Z: target[2]}
        _, err := b.FollowPath(context.Background(), &api.PathRequest{
            Run: true,
            Points: []*api.Waypoint{
                {X: target[0], Y: target[1], Z: target[2]},
                nextSwim,
            },
            FallSegments: []bool{false, false},
            SwimSegments: []bool{true, true},
            FallStepMs:   []uint32{1, 1},
        })
        if err != nil {
            t.Fatalf("FollowPath failed: %v", err)
        }
        if b.pathFalling || !b.pathSwimming {
            t.Fatalf("post-entry state: pathFalling=%v pathSwimming=%v want false/true", b.pathFalling, b.pathSwimming)
        }
        if b.ackFall.ms != fallMs {
            t.Fatalf("ackFall.ms=%d want %d", b.ackFall.ms, fallMs)
        }
        sent := fs.snapshot()
        if c9 := countOpcode(sent, 0xc9); c9 != 0 {
            t.Fatalf("airborne water entry must never emit 0x0C9, got %d", c9)
        }
        if len(sent) < 2 {
            t.Fatalf("expected >=2 packets (0x0CA then 0x0B5), got %d", len(sent))
        }
        entry := sent[0]
        if entry.Opcode != 0xca {
            t.Fatalf("sent[0].Opcode=%#x want 0xca", entry.Opcode)
        }
        wantPayload := swimStartPayload(10, swimClock, fallMs, wantPos)
        if len(entry.Payload) != 36 || !bytes.Equal(entry.Payload, wantPayload) {
            t.Fatalf("0x0CA payload mismatch (len=%d):\ngot =%x\nwant=%x", len(entry.Payload), entry.Payload, wantPayload)
        }
        if flags := u32(entry.Payload[2:6]); flags != 0x00200000 {
            t.Fatalf("0x0CA flags=%#08x want 0x00200000", flags)
        }
        if gotFall := u32(entry.Payload[32:36]); gotFall != fallMs {
            t.Fatalf("0x0CA fallTime=%d want %d", gotFall, fallMs)
        }
        // Subsequent swim segment must start forward with 0x0B5 (0x00200001) and frozen fallTime.
        fwd := sent[1]
        if fwd.Opcode != 0xb5 || u32(fwd.Payload[2:6]) != 0x00200001 || u32(fwd.Payload[32:36]) != fallMs {
            t.Fatalf("post-entry forward swim packet mismatch: op=%#x flags=%#08x fallTime=%d",
                fwd.Opcode, u32(fwd.Payload[2:6]), u32(fwd.Payload[32:36]))
        }
    })

    t.Run("non_falling_forward_swim_entry_keeps_0x00200001", func(t *testing.T) {
        fs := &recordingSessionClient{clockMs: 9000}
        b := &bridge{
            guid:       "10",
            session:    fs,
            position:   [4]float32{0, 0, 0, 0},
            positioned: true,
            runSpeed:   7.0,
            swimSpeed:  4.722222,
        }
        _, err := b.FollowPath(context.Background(), &api.PathRequest{
            Run:          true,
            Points:       []*api.Waypoint{{X: 0.5, Y: 0, Z: 0}},
            SwimSegments: []bool{true},
        })
        if err != nil {
            t.Fatalf("FollowPath failed: %v", err)
        }
        sent := fs.snapshot()
        if c9 := countOpcode(sent, 0xc9); c9 != 0 {
            t.Fatalf("non-falling swim entry must not emit 0x0C9, got %d", c9)
        }
        if len(sent) == 0 || sent[0].Opcode != 0xca {
            t.Fatalf("expected 0x0CA first, got %d packets", len(sent))
        }
        if flags := u32(sent[0].Payload[2:6]); flags != 0x00200001 {
            t.Fatalf("non-falling 0x0CA flags=%#08x want 0x00200001", flags)
        }
    })
}
