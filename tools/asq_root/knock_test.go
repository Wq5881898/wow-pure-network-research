package main

import (
    "bytes"
    "encoding/binary"
    "math"
    "testing"
)

func TestKnockWestReference(t *testing.T) {
    records:=asqRecords(t,"ASQ_KNOCK_PKT","b1625c54c788802a3055898c1f44e5928f64615804e7afa673df2d08d9a1c026")
    for phase,id:=range map[string]int{"knock-stage":8297,"knock-show":8751,"knock-off":8763,"knock-push":8776,"knock-on":8796,"knock-hide":8809,"knock-up":9738} {
        if !bytes.Equal(probePayload(phase),records[id-1][44:]) {t.Fatal(phase)}
    }
    u32:=binary.LittleEndian.Uint32
    for _,ids:=range [][]int{{8302,8779,8783,8786,8789},{9284,9741,9743,9749}} {
        origin,_,_,_,_,_,_:=decodeFallFull(records[ids[0]-1][44:])
        v,ok:=readImpulse(records[ids[1]-1][44:],ids[1]==9741);if !ok {t.Fatal(ids)}
        ack:=records[ids[2]-1][44:];start:=u32(ack[12:])
        if !bytes.Equal(ack,insertMovementCounter(10,v.counter,v.body(start,0,origin))) {t.Fatal("ACK mismatch")}
        for _,id:=range ids[3:] {
            raw:=records[id-1][44:];dt:=u32(raw[8:])-start
            pos,_,_,_,_,_,_:=decodeFallFull(raw)
            if !bytes.Equal(raw,v.body(start+dt,dt,pos)){t.Fatal("heartbeat",id)}
            tSec:=float64(dt)/1000
            if math.Abs(float64(pos[0]-origin[0])+float64(v.xy)*tSec)>.001 || math.Abs(float64(pos[2]-origin[2])+float64(v.wireZ)*tSec+.5*wowGravity*tSec*tSec)>.001 {t.Fatal("arc",id)}
        }
    }
    if _,ok:=readImpulse(records[7276-1][44:],false);ok {t.Fatal("accepted deflected east path")}
}

func TestKnockGeneralDirections(t *testing.T) {
    records:=asqRecords(t,"ASQ_KNOCK_ABC_PKT","aa27f93049303530d676e3ada1f72c7e228a0660173462a6574f8f3448adbff5")
    u32:=binary.LittleEndian.Uint32
    // Verify byte-exact ACK and heartbeat encoding for SE 330, S 270, and N 090.
    for _,ids:=range [][]int{
        {331,334,337,346},   // SE 330
        {837,841,844,851},   // S 270
        {1227,1228,1231},    // N 090
    } {
        v,ok:=readGeneralImpulse(records[ids[0]-1][44:],false)
        if !ok {t.Fatal("readGeneralImpulse",ids[0])}
        ack:=records[ids[1]-1][44:]
        // CMSG_MOVE_KNOCK_BACK_ACK has uint32 counter (4 bytes) before MovementInfo;
        // decode position/clock from the matching offset so origin/start are exact.
        withoutCounter:=append(append([]byte{},ack[:2]...),ack[6:]...)
        origin,_,_,_,_,_,_:=decodeFallFull(withoutCounter)
        start:=u32(withoutCounter[8:])
        want:=insertMovementCounter(10,v.counter,v.body(start,0,origin))
        if !bytes.Equal(ack,want) {
            t.Fatalf("general ACK mismatch %d:\ngot =%x\nwant=%x",ids[1],ack,want)
        }
        for _,id:=range ids[2:] {
            raw:=records[id-1][44:]
            dt:=u32(raw[8:])-start
            pos,_,_,_,_,_,_:=decodeFallFull(raw)
            if !bytes.Equal(raw,v.body(start+dt,dt,pos)) {
                t.Fatal("general heartbeat mismatch",id)
            }
            tSec:=float64(dt)/1000
            px:=float64(origin[0])+float64(v.x)*float64(v.xy)*tSec
            py:=float64(origin[1])+float64(v.y)*float64(v.xy)*tSec
            pz:=float64(origin[2])-float64(v.wireZ)*tSec-.5*wowGravity*tSec*tSec
            if math.Abs(float64(pos[0])-px)>.001 || math.Abs(float64(pos[1])-py)>.001 || math.Abs(float64(pos[2])-pz)>.001 {
                t.Fatal("general arc mismatch",id)
            }
        }
    }
}

func TestKnockWaterReference(t *testing.T) {
    records:=asqRecords(t,"ASQ_KNOCK_WATER_PKT","2704d1c4d21b2ac03d18e7a0137cfeecc1d21775264e1d15fbba86f26351b23b")
    u32:=binary.LittleEndian.Uint32
    v,ok:=readGeneralImpulse(records[803-1][44:],false)
    if !ok {t.Fatal("readGeneralImpulse water order")}
    ack:=records[804-1][44:]
    withoutCounter:=append(append([]byte{},ack[:2]...),ack[6:]...)
    origin,_,_,_,_,_,_:=decodeFallFull(withoutCounter)
    start:=u32(withoutCounter[8:])
    if !bytes.Equal(ack,insertMovementCounter(10,v.counter,v.body(start,0,origin))) {
        t.Fatal("water ACK mismatch")
    }
    for _,id:=range []int{818,828} {
        raw:=records[id-1][44:]
        dt:=u32(raw[8:])-start
        pos,_,_,_,_,_,_:=decodeFallFull(raw)
        if !bytes.Equal(raw,v.body(start+dt,dt,pos)) {t.Fatal("water heartbeat mismatch",id)}
    }
    swimRaw:=records[834-1][44:]
    swimDt:=u32(swimRaw[8:])-start
    swimPos,_,_,_,_,_,_:=decodeFallFull(swimRaw)
    // decodeFallFull skips pitch when SWIMMING; read exact xyzo directly from #834 payload (offset 12..28).
    f32:=func(off int)float32{return math.Float32frombits(u32(swimRaw[off:]))}
    swimPos=[4]float32{f32(12),f32(16),f32(20),f32(24)}
    wantSwim:=swimStartPayload(10,start+swimDt,swimDt,swimPos)
    if !bytes.Equal(swimRaw,wantSwim) {
        t.Fatalf("MSG_MOVE_START_SWIM mismatch:\ngot =%x\nwant=%x",swimRaw,wantSwim)
    }
    // Verify parabolic entry matches liquid_z=57.631035 minus measured immersion 1.566475 yd.
    sec,pos,ok:=v.waterContact(origin,57.631035,1.566475)
    if !ok || math.Abs(sec*1000-float64(swimDt))>1.0 {
        t.Fatalf("waterContact dt mismatch: pred=%.2f ref=%d ok=%v",sec*1000,swimDt,ok)
    }
    if math.Abs(float64(pos[0]-swimPos[0]))>.01 || math.Abs(float64(pos[1]-swimPos[1]))>.01 || math.Abs(float64(pos[2]-swimPos[2]))>.005 {
        t.Fatalf("waterContact pos mismatch: pred=%v ref=%v",pos,swimPos)
    }
}
