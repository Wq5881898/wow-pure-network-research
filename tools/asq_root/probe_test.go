package main

import (
    "bytes"
    "context"
    "encoding/binary"
    "math"
    "testing"
    "time"
    mod "github.com/agent-wow/agent-wow/pkg/modules/v1"
    "google.golang.org/grpc"
    "google.golang.org/protobuf/types/known/emptypb"
)

type probeClock struct {
    recordingSessionClient
    times []uint32
}

func TestZeppelinReference(t *testing.T) {
    records:=asqRecords(t,"ASQ_ZEP_PKT","5e1758f83bf28261eb7242404a53d316ab5ffde257b6be98da74146e4ae9cf10")
    u32:=binary.LittleEndian.Uint32
    for _,id:=range []int{1251,1258,1259,3583,3589,3590,4334,4336,4337,6083,6089,6091} {
        raw:=records[id-1][44:]
        guid,n,ok:=readPackedGUID(raw[28:]);if !ok {t.Fatal(id)}
        p,_,_,_,_,_,_:=decodeFallFull(raw)
        base:=[4]float32{1318.1068,-4658.0469,71.86043,4.8073}
        if id>=3583 && id<6083 {base=[4]float32{2062.376,292.99805,114.97295,2.87231}}
        off:=28+n
        got:=liftMovement(p,base,guid,u32(raw[8:]),u32(raw[off+16:]),u32(raw[off+21:]),u32(raw[2:]))
        if !bytes.Equal(got[:off],raw[:off]) || !bytes.Equal(got[off+16:],raw[off+16:]) {t.Fatal(id)}
        if guid==0 {
            if (id!=3590 && id!=6091) || !bytes.Equal(got,raw) {t.Fatal("detach")}
            continue
        }
        var expected [4]float32
        for k:=range expected {expected[k]=math.Float32frombits(u32(raw[off+k*4:]))}
        if !shipNear(shipOffset(p,base),expected,.005) {t.Fatalf("zeppelin transform #%d",id)}
    }
}

func TestShipReturnReference(t *testing.T) {
    records:=asqRecords(t,"ASQ_SHIP_RETURN_PKT","0277be70fd19c9b002db3911a2456d7e8ad53e31d30cab8d9527a0981a76d772")
    u32:=binary.LittleEndian.Uint32
    for _,id:=range []int{695,699,700,961,963,983,985} {
        raw:=records[id-1][44:]
        guid,n,ok:=readPackedGUID(raw[28:]);if !ok {t.Fatal(id)}
        p,_,_,_,_,_,_:=decodeFallFull(raw)
        base:=[4]float32{-14277.7451,582.86615,0,2.8190644}
        if id>=961 {base=[4]float32{-1005.6134,-3841.6477,0,2.6234884}}
        off:=28+n
        got:=liftMovement(p,base,guid,u32(raw[8:]),u32(raw[off+16:]),u32(raw[off+21:]),u32(raw[2:]))
        if !bytes.Equal(got[:off],raw[:off]) || !bytes.Equal(got[off+16:],raw[off+16:]) {t.Fatal(id)}
        if guid==0 {
            if id!=985 || !bytes.Equal(got,raw) {t.Fatal("return detach")}
            continue
        }
        local:=shipOffset(p,base)
        for k,v:=range local {
            ref:=math.Float32frombits(u32(raw[off+k*4:]))
            // B's visual ship motion differs from the server's yaw-only frame.
            if math.Abs(float64(v-ref)) > []float64{.05,.06,.14,.001}[k] {t.Fatalf("return #%d field %d",id,k)}
        }
    }
}

func TestShipWalkReference(t *testing.T) {
    records:=asqRecords(t,"ASQ_SHIP_PKT","302a32a736d4a71cdd792245ca3d01a88967b7c68c3134711a1da16ad2e11ad3")
    u32:=binary.LittleEndian.Uint32
    for _,id:=range []int{543,548,551,868,889} {
        raw:=records[id-1][44:]
        guid,n,ok:=readPackedGUID(raw[28:]);if !ok {t.Fatal(id)}
        p,_,_,_,_,_,_:=decodeFallFull(raw)
        off:=28+n
        base:=[4]float32{-1005.6134,-3841.6477,0,2.6234884}
        if id>=868 {base=[4]float32{-14277.7451,582.86615,0,2.8190644}}
        got:=liftMovement(p,base,guid,u32(raw[8:]),u32(raw[off+16:]),u32(raw[off+21:]),u32(raw[2:]))
        if !bytes.Equal(got[:off],raw[:off]) || !bytes.Equal(got[off+16:],raw[off+16:]) {t.Fatal(id)}
        if guid==0 && !bytes.Equal(got,raw) {t.Fatal("detach")}
        // The reference client animates the ship visually. Server transform
        // is yaw-only; bound observed offset differences, not bit equality.
        for k:=off;k<off+16;k+=4 {
            if math.Abs(float64(math.Float32frombits(u32(got[k:]))-math.Float32frombits(u32(raw[k:]))))>.1 {t.Fatalf("ship local %d",id)}
        }
    }
}

func TestWalkLiftRealPackets(t *testing.T) {
    records:=asqRecords(t,"ASQ_LIFT_WALK_PKT","7ed93d2a122620f6a957c2d115689f16a06e76748eee1c7beb39f5aa4e1844b2")
    checkWalkProjection(t,records,[]int{135,140,143,324,330,333},324,false)
}

func TestWalkLiftUpRealPackets(t *testing.T) {
    records:=asqRecords(t,"ASQ_LIFT_UP_PKT","44c78c52d95d817aad537d9ca37fcfb67f2a991b143e95caaecd89e023a436a0")
    checkWalkProjection(t,records,[]int{640,649,655,849,851,857},849,true)
}

func checkWalkProjection(t *testing.T,records [][]byte,ids []int,exit int,up bool) {
    u32:=binary.LittleEndian.Uint32
    for _,id:=range ids {
        raw:=records[id-1][44:]
        guid,n,ok:=readPackedGUID(raw[28:]);if !ok {t.Fatal(id)}
        p,_,_,_,_,_,_:=decodeFallFull(raw)
        base:=[4]float32{-1286.24,189.72,130.08,-1.07338}
        if (id<exit)==up {base[2]-=61.244316}
        off:=28+n
        got:=liftMovement(p,base,guid,u32(raw[8:]),u32(raw[off+16:]),u32(raw[off+21:]),u32(raw[2:]))
        if !bytes.Equal(got[:off],raw[:off]) || !bytes.Equal(got[off+16:],raw[off+16:]) {t.Fatal(id)}
        for k:=off;k<off+16;k+=4 {if math.Abs(float64(math.Float32frombits(u32(got[k:]))-math.Float32frombits(u32(raw[k:]))))>.001 {t.Fatalf("local at %d",id)}}
    }
}

func TestAsqLiftContact(t *testing.T) {
    records:=asqRecords(t,"ASQ_P2_PKT","950c47aebd1da882d3cbae62f04b422f588e1e1fdbbc6657545e8d7d367669bf")
    raw:=records[1035-1][44:]
    u32:=binary.LittleEndian.Uint32
    guid,_,ok:=readPackedGUID(raw[28:]);if !ok {t.Fatal("transport")}
    var p,base [4]float32
    for i:=range p {
        p[i]=math.Float32frombits(u32(raw[12+4*i:]))
        base[i]=math.Float32frombits(u32(records[335-1][44+457+4*i:]))
    }
    got:=liftContact(p,base,guid,u32(raw[8:]),u32(raw[48:]),u32(raw[53:]))
    if !bytes.Equal(got[:32],raw[:32]) || !bytes.Equal(got[48:],raw[48:]) {t.Fatal("lift wire layout")}
    for off:=32;off<48;off+=4 {
        if math.Abs(float64(math.Float32frombits(u32(got[off:]))-math.Float32frombits(u32(raw[off:]))))>.0001 {t.Fatalf("relative field %d",off)}
    }
}

func TestAsqSeaGravity(t *testing.T) {
    records:=asqRecords(t,"ASQ_P2_PKT","950c47aebd1da882d3cbae62f04b422f588e1e1fdbbc6657545e8d7d367669bf")
    u32:=binary.LittleEndian.Uint32
    for _,ids:=range [][]int{{4102,4104},{4468,4473,4475,4477}} {
        ack:=records[ids[0]-1][44:]
        p,_,_,x,y,_,_:=decodeFallFull(append(append([]byte{},ack[:2]...),ack[6:]...))
        fs:=&probeClock{}
        for _,id:=range ids[1:] {fs.times=append(fs.times,u32(records[id-1][52:]))}
        b:=&bridge{guid:"10",session:fs,positioned:true,position:p,moveFlags:moveFalling,ackFall:fallSnapshot{x:x,y:y,valid:true}}
        if _,err:=b.coastDrop(context.Background(),p,-1.4347,u32(ack[12:]),0);err!=nil {t.Fatal(err)}
        if !b.pathSwimming || len(fs.sent)!=len(ids)-1 {t.Fatal("missing swim")}
        for i,pkt:=range fs.sent {
            h:=records[ids[i+1]-1];ref:=h[44:]
            z:=func(raw []byte)float64{return float64(math.Float32frombits(u32(raw[20:])))}
            if pkt.Opcode!=u32(h[40:]) || !bytes.Equal(pkt.Payload[:20],ref[:20]) || math.Abs(z(pkt.Payload)-z(ref))>.00001 || !bytes.Equal(pkt.Payload[24:],ref[24:]) {t.Fatalf("drop #%d",ids[i+1])}
        }
    }
}

func (c *probeClock) GetClock(context.Context,*emptypb.Empty,...grpc.CallOption)(*mod.ClockResponse,error){
    tick:=c.times[0]
    c.times=c.times[1:]
    return &mod.ClockResponse{ClientTimeMs:tick},nil
}

func TestAsqVerticalReference(t *testing.T) {
    records:=asqRecords(t,"ASQ_REFERENCE_PKT","53f7670be0ce06330c0b99df9efd4f9dab67a7097fa93188d168deb95ae1e445")
    fs:=&probeClock{times:[]uint32{0,317,917,1178,1380}}
    p,_,_,_,_,_,_:=decodeFallFull(records[585-1][44:])
    b:=&bridge{guid:"10",position:p,session:fs,positioned:true,moveFlags:flightPermit}
    if err:=b.flightProbe(context.Background(),p,p[2],0,"vertical");err!=nil{t.Fatal(err)}
    sent:=fs.snapshot()
    if len(sent)!=6 || b.position!=p || b.moveFlags!=flightPermit {t.Fatal("incomplete vertical roundtrip")}
    for i,ref:=range []int{585,586,588,875,880,882}{
        h:=records[ref-1]
        if sent[i].Opcode!=binary.LittleEndian.Uint32(h[40:]) || len(sent[i].Payload)!=len(h[44:]) || !bytes.Equal(sent[i].Payload[:8],h[44:52]) {t.Fatalf("motion differs from reference #%d",ref)}
    }
}

func TestAsqProbeReference(t *testing.T) {
    records:=asqRecords(t,"ASQ_FORCE_PKT","42c04cd12650034e778d1cba5469d9c6a05f537843751c1add1452703088cd9b")
    for k,seq:=range map[string]int{"root":1751,"end":3693} {
        if !bytes.Equal(records[seq-1][44:],probePayload(k)){t.Fatal(k)}
    }
    if probePayload("other")!=nil { t.Fatal("not a test action") }
    for k,seq:=range map[string]int{"enable":231,"disable":1190} {
        if !bytes.Equal(records[seq-1][44:],probePayload(k)){t.Fatal(k)}
    }
}

func TestAsqAirReleaseReference(t *testing.T) {
    records:=asqRecords(t,"ASQ_AIR_PKT","519d1b2af75c2754db0cd6cfe7aa7af8b947491bbeb4c0050330a85cdc5b4764")
    u32:=binary.LittleEndian.Uint32
    for _,idx:=range [][4]int{{160,433,435,439},{732,1184,1187,1190}} {
        top,req,ack,land:=records[idx[0]-1][44:],records[idx[1]-1][44:],records[idx[2]-1][44:],records[idx[3]-1][44:]
        pos,_,_,_,_,_,_:=decodeFallFull(top)
        floor,_,_,_,_,_,_:=decodeFallFull(land)
        fs:=&probeClock{times:[]uint32{u32(land[8:])}}
        b:=&bridge{guid:"10",session:fs,positioned:true,position:pos,moveFlags:u32(top[2:])}
        ctx,cancel:=context.WithTimeout(context.Background(),time.Second)
        _,err:=b.releaseHover(ctx,req,pos,floor[2],0,b.moveFlags,u32(ack[12:]))
        cancel()
        if err!=nil {t.Fatal(err)}
        got:=fs.snapshot()
        if len(got)!=2 || !bytes.Equal(got[0].Payload,ack) || !bytes.Equal(got[1].Payload,land){t.Fatalf("release mismatch #%d",idx[2])}
    }
}

func TestAsqHorizontalReference(t *testing.T) {
    records:=asqRecords(t,"ASQ_REFERENCE_PKT","53f7670be0ce06330c0b99df9efd4f9dab67a7097fa93188d168deb95ae1e445")
    fs:=&probeClock{}
    for _,seq:=range []int{585,588,805,807,810,812,815,816} {
        fs.times=append(fs.times,binary.LittleEndian.Uint32(records[seq-1][52:]))
    }
    p,_,_,_,_,_,_:=decodeFallFull(records[585-1][44:])
    b:=&bridge{guid:"10",position:p,session:fs,positioned:true,moveFlags:flightPermit}
    if err:=b.flightProbe(context.Background(),p,p[2],0,"horizontal");err!=nil{t.Fatal(err)}
    sent:=fs.snapshot()
    if len(sent)!=9{t.Fatal("incomplete horizontal flight")}
    for i,seq:=range []int{585,586,588,805,807,810,812,815,816}{
        pkt:=records[seq-1]
        if sent[i].Opcode!=binary.LittleEndian.Uint32(pkt[40:]) || !bytes.Equal(sent[i].Payload,pkt[44:]){t.Fatalf("differs from #%d",seq)}
    }
}

func TestAsqComboReference(t *testing.T) {
    records:=asqRecords(t,"ASQ_COMBO_PKT","44bbc52913ee773fcd441d24b2fd1d43a4e6f8c0545d9280d72bc7bde17b11fc")
    u32:=binary.LittleEndian.Uint32
    // Pair the server orders to client ACKs, using only the preceding hover
    // and client time to predict the Z at the pending-root transition.
    for _,idx:=range [][3]int{{315,319,321},{1346,1351,1353}} {
        release,req,ack:=records[idx[0]-1][44:],records[idx[1]-1][44:],records[idx[2]-1][44:]
        _,counter,ok:=parseForceRoot(req);if !ok{t.Fatal("order")}
        clock:=u32(ack[12:]);dt:=clock-u32(release[12:])
        var p [4]float32
        for i:=range p {p[i]=math.Float32frombits(u32(release[16+i*4:]))}
        p[2]-=float32(.5*wowGravity*math.Pow(float64(dt)/1000,2))
        z:=math.Float32frombits(u32(ack[24:]))
        if math.Abs(float64(p[2]-z))>.001 {t.Fatalf("unexpected pending height %f vs %f",p[2],z)}
        p[2]=z
        if !bytes.Equal(ack,verticalRootAck(10,counter,pendingRoot|moveFalling,clock,dt,p)) {t.Fatal("pending root ACK mismatch")}
    }
    pos,_,_,_,_,_,_:=decodeFallFull(records[735-1][44:])
    for _,i:=range []int{792,817} {
        ack:=records[i-1][44:];req:=records[map[int]int{792:790,817:816}[i]-1][44:]
        _,counter,ok:=parseForceRoot(req);if !ok{t.Fatal("order")}
        flags:=uint32(moveFalling);if i==792{flags=moveRoot}
        got:=verticalRootAck(10,counter,flags,u32(ack[12:]),0,pos)
        if i==792{got=binary.LittleEndian.AppendUint32(got,0)}
        if !bytes.Equal(ack,got){t.Fatalf("held revoke #%d",i)}
    }
}
