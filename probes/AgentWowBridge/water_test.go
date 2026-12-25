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

func TestUnderwater3DSwimPitchAndFlags(t *testing.T) {
    u32 := binary.LittleEndian.Uint32
    f32 := func(b []byte, off int) float32 { return math.Float32frombits(u32(b[off : off+4])) }

    t.Run("surface_horizontal_swim_stays_pitch_zero", func(t *testing.T) {
        fs := &recordingSessionClient{clockMs: 10000}
        b := &bridge{
            guid:         "10",
            session:      fs,
            position:     [4]float32{0, 0, 56.0, 0},
            positioned:   true,
            swimSpeed:    4.722222,
            pathSwimming: true,
            moveFlags:    moveSwimming,
        }
        // Horizontal surface swim (including tiny sub-epsilon dz=0.0005).
        _, err := b.FollowPath(context.Background(), &api.PathRequest{
            Run:  true,
            Swim: true,
            Points: []*api.Waypoint{
                {X: 0.4, Y: 0, Z: 56.0},
                {X: 0.8, Y: 0, Z: 56.0005},
            },
        })
        if err != nil {
            t.Fatalf("FollowPath horizontal swim failed: %v", err)
        }
        sent := fs.snapshot()
        if len(sent) < 3 {
            t.Fatalf("expected >=3 swim packets (0x0B5, 0x0EE, 0x0B7), got %d", len(sent))
        }
        for i, pkt := range sent {
            if len(pkt.Payload) != 36 {
                t.Fatalf("pkt[%d] op=%#x len=%d want 36 (no jump tail)", i, pkt.Opcode, len(pkt.Payload))
            }
            flags := u32(pkt.Payload[2:6])
            if flags&moveSwimming == 0 || flags&(moveAscending|moveDescending|moveFalling) != 0 {
                t.Fatalf("pkt[%d] op=%#x unexpected flags=%#08x", i, pkt.Opcode, flags)
            }
            if pitchBits := u32(pkt.Payload[28:32]); pitchBits != 0 {
                t.Fatalf("pkt[%d] op=%#x horizontal swim pitch bits=%#08x want 0", i, pkt.Opcode, pitchBits)
            }
        }
        if sent[0].Opcode != 0x0b5 || u32(sent[0].Payload[2:6]) != 0x00200001 {
            t.Fatalf("start pkt op=%#x flags=%#08x want 0x0b5 / 0x00200001", sent[0].Opcode, u32(sent[0].Payload[2:6]))
        }
        last := sent[len(sent)-1]
        if last.Opcode != 0x0b7 || u32(last.Payload[2:6]) != moveSwimming {
            t.Fatalf("stop pkt op=%#x flags=%#08x want 0x0b7 / 0x00200000", last.Opcode, u32(last.Payload[2:6]))
        }
    })

    t.Run("angled_dive_uses_forward_flags_and_negative_pitch_without_descending_bit", func(t *testing.T) {
        fs := &recordingSessionClient{clockMs: 20000}
        b := &bridge{
            guid:         "10",
            session:      fs,
            position:     [4]float32{0, 0, 56.0, 0},
            positioned:   true,
            swimSpeed:    4.722222,
            pathSwimming: true,
            moveFlags:    moveSwimming,
        }
        // Diagonal 45-degree underwater dive: dxy=0.4, dz=-0.4 -> pitch = -pi/4, flags = 0x00200001.
        _, err := b.FollowPath(context.Background(), &api.PathRequest{
            Run:    true,
            Swim:   true,
            Points: []*api.Waypoint{{X: 0.4, Y: 0, Z: 55.6}},
        })
        if err != nil {
            t.Fatalf("FollowPath dive failed: %v", err)
        }
        sent := fs.snapshot()
        if len(sent) < 3 {
            t.Fatalf("expected >=3 dive packets, got %d", len(sent))
        }
        if sent[0].Opcode != 0x0b5 {
            t.Fatalf("dive start op=%#x want 0x0b5", sent[0].Opcode)
        }
        wantPitch := float32(-math.Pi / 4)
        wantFlags := uint32(moveSwimming | moveForward)
        for i, pkt := range sent[:len(sent)-1] {
            if len(pkt.Payload) != 36 {
                t.Fatalf("dive pkt[%d] len=%d want 36", i, len(pkt.Payload))
            }
            flags := u32(pkt.Payload[2:6])
            if flags != wantFlags {
                t.Fatalf("dive pkt[%d] flags=%#08x want %#08x", i, flags, wantFlags)
            }
            if flags&(moveAscending|moveDescending|moveFalling) != 0 {
                t.Fatalf("dive pkt[%d] illegal flags=%#08x", i, flags)
            }
            pitch := f32(pkt.Payload, 28)
            if pitch >= 0 || math.Abs(float64(pitch-wantPitch)) > 1e-4 {
                t.Fatalf("dive pkt[%d] pitch=%v want %v", i, pitch, wantPitch)
            }
        }
        last := sent[len(sent)-1]
        if last.Opcode != 0x0b7 || len(last.Payload) != 36 || u32(last.Payload[2:6]) != moveSwimming || u32(last.Payload[28:32]) != 0 {
            t.Fatalf("dive stop mismatch: op=%#x len=%d flags=%#08x pitch=%#08x",
                last.Opcode, len(last.Payload), u32(last.Payload[2:6]), u32(last.Payload[28:32]))
        }
    })

    t.Run("angled_pitch_transitions_emit_0x0DB_without_vertical_flags", func(t *testing.T) {
        fs := &recordingSessionClient{clockMs: 30000}
        b := &bridge{
            guid:         "10",
            session:      fs,
            position:     [4]float32{0, 0, 50.0, 0},
            positioned:   true,
            swimSpeed:    4.722222,
            pathSwimming: true,
            moveFlags:    moveSwimming,
        }
        // Multi-segment 3D underwater path matching mouse-steered client (#433..#549):
        // ascend (+45 deg) -> level horizontal (0 deg) -> descend (-45 deg) -> steep ascend (clamped +89 deg).
        _, err := b.FollowPath(context.Background(), &api.PathRequest{
            Run:  true,
            Swim: true,
            Points: []*api.Waypoint{
                {X: 0.3, Y: 0, Z: 50.3},
                {X: 0.6, Y: 0, Z: 50.3},
                {X: 0.9, Y: 0, Z: 50.0},
                {X: 0.905, Y: 0, Z: 50.5},
            },
        })
        if err != nil {
            t.Fatalf("FollowPath 3D swim transitions failed: %v", err)
        }
        sent := fs.snapshot()
        sawStartAscend, sawPitchLevel, sawPitchDive, sawPitchClamped := false, false, false, false
        for i, pkt := range sent {
            if len(pkt.Payload) != 36 {
                t.Fatalf("pkt[%d] op=%#x len=%d want 36", i, pkt.Opcode, len(pkt.Payload))
            }
            flags := u32(pkt.Payload[2:6])
            if flags&(moveAscending|moveDescending|moveFalling) != 0 {
                t.Fatalf("pkt[%d] op=%#x angled swim must not set ASCENDING/DESCENDING/FALLING: %#08x", i, pkt.Opcode, flags)
            }
            if pkt.Opcode == 0x359 || pkt.Opcode == 0x3a7 || pkt.Opcode == 0x35a {
                t.Fatalf("pkt[%d] angled swim must not emit vertical opcode %#x", i, pkt.Opcode)
            }
            pitch := f32(pkt.Payload, 28)
            if math.Abs(float64(pitch)) > float64(swimMaxPitch)+1e-6 {
                t.Fatalf("pkt[%d] op=%#x pitch=%v exceeds +/-%v", i, pkt.Opcode, pitch, swimMaxPitch)
            }
            if pkt.Opcode == 0x0b5 && flags == moveSwimming|moveForward && pitch > 0.7 {
                sawStartAscend = true
            }
            if pkt.Opcode == 0x0db && flags == moveSwimming|moveForward && u32(pkt.Payload[28:32]) == 0 {
                sawPitchLevel = true
            }
            if pkt.Opcode == 0x0db && flags == moveSwimming|moveForward && pitch < -0.7 {
                sawPitchDive = true
            }
            if pkt.Opcode == 0x0db && flags == moveSwimming|moveForward && u32(pkt.Payload[28:32]) == math.Float32bits(swimMaxPitch) {
                sawPitchClamped = true
            }
        }
        if !sawStartAscend || !sawPitchLevel || !sawPitchDive || !sawPitchClamped {
            t.Fatalf("missing expected 3D angled swim packets: startAscend=%v pitchLevel=%v pitchDive=%v pitchClamped=%v",
                sawStartAscend, sawPitchLevel, sawPitchDive, sawPitchClamped)
        }
    })

    t.Run("clamping_limits_pure_vertical_and_exact_wire_length", func(t *testing.T) {
        // 1. Pitch clamping to verified +/-89.00 deg (1.553343, 0x3fc6d3f2 / 0xbfc6d3f2) & sign normalization.
        if swimMaxPitch != float32(1.553343) || math.Float32bits(swimMaxPitch) != 0x3fc6d3f2 {
            t.Fatalf("swimMaxPitch=%v (%#08x) want 1.553343 (0x3fc6d3f2)", swimMaxPitch, math.Float32bits(swimMaxPitch))
        }
        if got := clampSwimPitch(2.5); got != swimMaxPitch {
            t.Fatalf("clamp(+2.5)=%v want %v", got, swimMaxPitch)
        }
        if got := clampSwimPitch(-2.5); got != -swimMaxPitch {
            t.Fatalf("clamp(-2.5)=%v want %v", got, -swimMaxPitch)
        }
        if got := clampSwimPitch(float32(math.Pi / 2)); got != swimMaxPitch {
            t.Fatalf("clamp(+pi/2)=%v want %v", got, swimMaxPitch)
        }
        if got := clampSwimPitch(float32(-math.Pi / 2)); got != -swimMaxPitch {
            t.Fatalf("clamp(-pi/2)=%v want %v", got, -swimMaxPitch)
        }
        negZero := float32(math.Copysign(0, -1))
        for _, bad := range []float32{negZero, float32(math.NaN()), float32(math.Inf(1)), float32(math.Inf(-1))} {
            if bits := math.Float32bits(clampSwimPitch(bad)); bits != 0 {
                t.Fatalf("clamp(%v) bits=%#08x want 0", bad, bits)
            }
        }

        // Exact swimSegmentMotion boundary matrix.
        if fl, pt := swimSegmentMotion(0.5, 0.001); fl != moveSwimming|moveForward || math.Float32bits(pt) != 0 {
            t.Fatalf("surface boundary got flags=%#08x pitch=%v", fl, pt)
        }
        if fl, pt := swimSegmentMotion(0.002, -0.5); fl != moveSwimming|moveForward || pt != -swimMaxPitch {
            t.Fatalf("angled steep dive got flags=%#08x pitch=%v", fl, pt)
        }
        if fl, pt := swimSegmentMotion(0.001, -0.5); fl != moveSwimming|moveDescending || math.Float32bits(pt) != 0 {
            t.Fatalf("pure vertical dive boundary got flags=%#08x pitch=%v", fl, pt)
        }
        if fl, pt := swimSegmentMotion(0.001, 0.5); fl != moveSwimming|moveAscending || math.Float32bits(pt) != 0 {
            t.Fatalf("pure vertical ascend boundary got flags=%#08x pitch=%v", fl, pt)
        }

        // 2. Exact wire length (no 16-byte jump tail on swim) for 1-byte and 4-byte packed GUIDs.
        p := [4]float32{1, 2, 3, 0.5}
        w1 := movementPayloadWithPitch(10, moveSwimming|moveForward, 1234, p, -3.0, 500, 9, 9, 9, 9)
        if len(w1) != 36 {
            t.Fatalf("1-byte GUID swim payload len=%d want 36", len(w1))
        }
        if got := f32(w1, 28); got != -swimMaxPitch || u32(w1[28:32]) != 0xbfc6d3f2 {
            t.Fatalf("clamped wire pitch=%v (%#08x) want %v (0xbfc6d3f2)", got, u32(w1[28:32]), -swimMaxPitch)
        }
        if gotFall := u32(w1[32:36]); gotFall != 500 {
            t.Fatalf("fallTime=%d want 500", gotFall)
        }
        w4 := movementPayloadWithPitch(0x01020304, moveSwimming|moveForward, 1234, p, 3.0, 750, 9, 9, 9, 9)
        if len(w4) != 39 {
            t.Fatalf("4-byte GUID swim payload len=%d want 39", len(w4))
        }
        if got := f32(w4, 31); got != swimMaxPitch || u32(w4[31:35]) != 0x3fc6d3f2 {
            t.Fatalf("clamped 4-byte GUID wire pitch=%v (%#08x) want %v (0x3fc6d3f2)", got, u32(w4[31:35]), swimMaxPitch)
        }

        // 3. Pure vertical dive (0x3A7 0x00A00000 -> 0x0EE 0x00A00000 -> 0x35A 0x00200000) and
        // pure vertical ascent (0x359 0x00600000 -> 0x0EE 0x00600000 -> 0x35A 0x00200000),
        // all with pitch = +0.000000 matching real Space/X capture (#597..#674).
        fs := &recordingSessionClient{clockMs: 40000}
        b := &bridge{
            guid:         "10",
            session:      fs,
            position:     [4]float32{10, 20, 50.0, 0},
            positioned:   true,
            swimSpeed:    4.722222,
            pathSwimming: true,
            moveFlags:    moveSwimming,
        }
        if _, err := b.FollowPath(context.Background(), &api.PathRequest{
            Run: true, Swim: true, Points: []*api.Waypoint{{X: 10, Y: 20, Z: 49.5}},
        }); err != nil {
            t.Fatalf("pure vertical dive failed: %v", err)
        }
        diveSent := fs.snapshot()
        if len(diveSent) < 3 || diveSent[0].Opcode != 0x3a7 || diveSent[len(diveSent)-1].Opcode != 0x35a {
            t.Fatalf("unexpected pure vertical dive opcodes: count=%d first=%#x last=%#x",
                len(diveSent), diveSent[0].Opcode, diveSent[len(diveSent)-1].Opcode)
        }
        for i, pkt := range diveSent {
            wantFl := uint32(moveSwimming | moveDescending)
            if i == len(diveSent)-1 {
                wantFl = moveSwimming
            }
            if len(pkt.Payload) != 36 || u32(pkt.Payload[2:6]) != wantFl || u32(pkt.Payload[28:32]) != 0 {
                t.Fatalf("pure vertical dive pkt[%d] op=%#x mismatch: len=%d flags=%#08x want=%#08x pitch=%#08x",
                    i, pkt.Opcode, len(pkt.Payload), u32(pkt.Payload[2:6]), wantFl, u32(pkt.Payload[28:32]))
            }
        }
        if math.Abs(float64(b.position[2]-49.5)) > 1e-4 {
            t.Fatalf("post-dive Z=%v want 49.5", b.position[2])
        }

        beforeAscend := len(diveSent)
        if _, err := b.FollowPath(context.Background(), &api.PathRequest{
            Run: true, Swim: true, Points: []*api.Waypoint{{X: 10, Y: 20, Z: 50.0}},
        }); err != nil {
            t.Fatalf("pure vertical ascend failed: %v", err)
        }
        ascSent := fs.snapshot()[beforeAscend:]
        if len(ascSent) < 3 || ascSent[0].Opcode != 0x359 || ascSent[len(ascSent)-1].Opcode != 0x35a {
            t.Fatalf("unexpected pure vertical ascend opcodes: count=%d first=%#x last=%#x",
                len(ascSent), ascSent[0].Opcode, ascSent[len(ascSent)-1].Opcode)
        }
        for i, pkt := range ascSent {
            wantFl := uint32(moveSwimming | moveAscending)
            if i == len(ascSent)-1 {
                wantFl = moveSwimming
            }
            if len(pkt.Payload) != 36 || u32(pkt.Payload[2:6]) != wantFl || u32(pkt.Payload[28:32]) != 0 {
                t.Fatalf("pure vertical ascend pkt[%d] op=%#x mismatch: len=%d flags=%#08x want=%#08x pitch=%#08x",
                    i, pkt.Opcode, len(pkt.Payload), u32(pkt.Payload[2:6]), wantFl, u32(pkt.Payload[28:32]))
            }
        }
        if math.Abs(float64(b.position[2]-50.0)) > 1e-4 {
            t.Fatalf("post-ascend Z=%v want 50.0", b.position[2])
        }
    })
}

func TestAsqSwimPitchCapture(t *testing.T) {
    records := asqRecords(t, "ASQ_SWIM_PITCH_PKT", "77632d0d826abaf1157acbd8b4c342299bf7560f744694da61b1f417663c56a3")
    u32 := binary.LittleEndian.Uint32
    f32 := func(b []byte, off int) float32 { return math.Float32frombits(u32(b[off : off+4])) }

    // 1. Verify exact +/-89.00 deg pitch clamp (#473 -1.553343, #542 +1.553343) and mouse-steered
    // angled swim (#433..#549: never sets ASCENDING/DESCENDING, always within +/-swimMaxPitch).
    angledCount := 0
    for seq := 433; seq <= 549; seq++ {
        h := records[seq-1]
        if string(h[:4]) != "CMSG" {
            continue
        }
        op := u32(h[40:])
        switch op {
        case 0x0b5, 0x0b7, 0x0db, 0x0ee:
        default:
            continue
        }
        body := h[44:]
        if len(body) != 36 {
            t.Fatalf("angled swim #%d op=%#x len=%d want 36", seq, op, len(body))
        }
        flags := u32(body[2:6])
        if flags&(moveAscending|moveDescending) != 0 {
            t.Fatalf("angled swim #%d op=%#x unexpected vertical flags=%#08x", seq, op, flags)
        }
        pitch := f32(body, 28)
        if math.Abs(float64(pitch)) > float64(swimMaxPitch)+1e-6 {
            t.Fatalf("angled swim #%d pitch=%v exceeds +/-%v", seq, pitch, swimMaxPitch)
        }
        angledCount++
    }
    if angledCount < 20 {
        t.Fatalf("expected >=20 angled swim packets in #433..#549, got %d", angledCount)
    }

    // 2. Byte-exact wire parity against real client packets across both mouse-steered pitch
    // clamp extremes (#473, #542) and pure vertical Space/X sequences (#597..#626).
    for _, tc := range []struct {
        seq       int
        wantOp    uint32
        wantFlags uint32
        wantPitch float32
    }{
        {473, 0x0b5, moveSwimming | moveForward, -swimMaxPitch},
        {542, 0x0db, moveSwimming, swimMaxPitch},
        {597, 0x3a7, moveSwimming | moveDescending, 0},
        {600, 0x0ee, moveSwimming | moveDescending, 0},
        {605, 0x35a, moveSwimming, 0},
        {620, 0x359, moveSwimming | moveAscending, 0},
        {622, 0x0ee, moveSwimming | moveAscending, 0},
        {626, 0x35a, moveSwimming, 0},
    } {
        h := records[tc.seq-1]
        if string(h[:4]) != "CMSG" || u32(h[40:]) != tc.wantOp {
            t.Fatalf("#%d got dir=%q op=%#x want CMSG %#x", tc.seq, string(h[:4]), u32(h[40:]), tc.wantOp)
        }
        body := h[44:]
        if len(body) != 36 {
            t.Fatalf("#%d len=%d want 36", tc.seq, len(body))
        }
        if gotFlags := u32(body[2:6]); gotFlags != tc.wantFlags {
            t.Fatalf("#%d flags=%#08x want %#08x", tc.seq, gotFlags, tc.wantFlags)
        }
        if gotPitchBits := u32(body[28:32]); gotPitchBits != math.Float32bits(tc.wantPitch) {
            t.Fatalf("#%d pitch=%v (%#08x) want %v (%#08x)",
                tc.seq, f32(body, 28), gotPitchBits, tc.wantPitch, math.Float32bits(tc.wantPitch))
        }
        p := [4]float32{f32(body, 12), f32(body, 16), f32(body, 20), f32(body, 24)}
        got := movementPayloadWithPitch(10, tc.wantFlags, u32(body[8:12]), p, tc.wantPitch, u32(body[32:36]), 0, 0, 0, 0)
        if !bytes.Equal(got, body) {
            t.Fatalf("#%d byte mismatch:\ngot =%x\nwant=%x", tc.seq, got, body)
        }
    }
}

