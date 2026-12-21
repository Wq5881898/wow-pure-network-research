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
    api "wow-research/bridge/api"
)

type releaseClock struct {
    recordingSessionClient
    times []uint32
}

func (c *releaseClock) GetClock(context.Context,*emptypb.Empty,...grpc.CallOption)(*mod.ClockResponse,error) {
    tick:=c.times[0]
    c.times=c.times[1:]
    return &mod.ClockResponse{ClientTimeMs:tick},nil
}

func TestAsqSharedVerticalRelease(t *testing.T) {
    records:=asqRecords(t,"ASQ_COMBO_PKT","44bbc52913ee773fcd441d24b2fd1d43a4e6f8c0545d9280d72bc7bde17b11fc")
    u32:=binary.LittleEndian.Uint32
    req,ack,land:=records[816-1],records[817-1],records[823-1]
    pos,_,_,_,_,_,_:=decodeFallFull(records[735-1][44:])
    floor,_,_,_,_,_,_:=decodeFallFull(land[44:])
    fs:=&releaseClock{times:[]uint32{u32(ack[56:]),u32(land[52:])}}
    b:=&bridge{session:fs,guid:"10",positioned:true,position:pos,sequence:815,rootSeq:781,rooted:true,moveFlags:moveRoot,started:time.Now()}
    proof:=&api.RootSupport{Sequence:781,Xyz:pos[:3],FloorZ:&floor[2],VerticalClear:true}
    ctx,cancel:=context.WithTimeout(context.Background(),time.Second)
    defer cancel()
    if _,err:=b.Poll(ctx,&api.PollRequest{After:815,Support:proof});err!=nil {t.Fatal(err)}
    if _,err:=b.OnPacket(ctx,&mod.WorldPacket{Opcode:u32(req[40:]),Payload:req[44:]});err!=nil {t.Fatal(err)}
    page,err:=b.Poll(ctx,&api.PollRequest{After:815})
    if err!=nil || page.SettledUnroot!=816 || len(page.SettledXyz)!=3 || page.SettledXyz[2]!=floor[2] || b.rooted {
        t.Fatal("missing settled endpoint",page,err)
    }
    sent:=fs.snapshot()
    if len(sent)!=2 || !bytes.Equal(sent[0].Payload,ack[44:]) || !bytes.Equal(sent[1].Payload,land[44:]) {t.Fatal("release differs from #817/823")}
    next,err:=b.Poll(ctx,&api.PollRequest{After:816})
    if err!=nil || next.SettledUnroot!=0 {t.Fatal("duplicate delivery")}
}

func TestVerticalProofBoundaries(t *testing.T) {
    b:=&bridge{positioned:true,position:[4]float32{1,2,4,0},rootSeq:7,rooted:true,moveFlags:moveRoot}
    for _,floor:=range []float32{0,3.5,4,5,float32(math.NaN())} {
        b.confirmRootContact(7,0,[3]float32{1,2,4},floor,true)
        if b.rootSupport!=nil {t.Fatal("invalid clearance",floor)}
    }
}
