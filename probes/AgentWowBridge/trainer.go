package main

import (
 "context"
 "encoding/binary"
 api "wow-research/bridge/api"
 mod "github.com/agent-wow/agent-wow/pkg/modules/v1"
 "google.golang.org/grpc/codes"
 "google.golang.org/grpc/status"
 "google.golang.org/protobuf/types/known/emptypb"
)

func trainerPayload(guid uint64, spell uint32, buy bool) ([]byte,error) {
 if guid==0 || (buy && spell==0) { return nil,status.Error(codes.InvalidArgument,"trainer GUID and explicit spell required") }
 data:=binary.LittleEndian.AppendUint64(nil,guid)
 if buy { data=binary.LittleEndian.AppendUint32(data,spell) }
 return data,nil
}
func(b *bridge) TrainerList(ctx context.Context,r *api.LootRequest)(*emptypb.Empty,error){
 data,err:=trainerPayload(r.Guid,0,false);if err!=nil{return nil,err}
 return b.session.SendPacket(ctx,&mod.SendPacketRequest{Opcode:0x1b0,Payload:data})
}
func(b *bridge) TrainerBuy(ctx context.Context,r *api.TrainRequest)(*emptypb.Empty,error){
 data,err:=trainerPayload(r.Guid,r.Spell,true);if err!=nil{return nil,err}
 return b.session.SendPacket(ctx,&mod.SendPacketRequest{Opcode:0x1b2,Payload:data})
}

func(b *bridge) BattleShout(ctx context.Context,r *api.ShoutRequest)(*emptypb.Empty,error){
 if r.CastCount>255{return nil,status.Error(codes.InvalidArgument,"cast count exceeds byte")}
 data:=[]byte{byte(r.CastCount)}
 data=binary.LittleEndian.AppendUint32(data,6673)
 data=append(data,0) // castFlags=0
 data=binary.LittleEndian.AppendUint32(data,0) // caster area raid: no explicit target
 return b.session.SendPacket(ctx,&mod.SendPacketRequest{Opcode:0x12e,Payload:data})
}
