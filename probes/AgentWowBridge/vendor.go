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

func sellPayload(vendor, item uint64, count uint32) ([]byte,error) {
 if vendor==0 || item==0 || count==0 { return nil,status.Error(codes.InvalidArgument,"vendor, item and positive count required") }
 data:=binary.LittleEndian.AppendUint64(nil,vendor)
 data=binary.LittleEndian.AppendUint64(data,item)
 return binary.LittleEndian.AppendUint32(data,count),nil
}

func(b *bridge) VendorInventory(ctx context.Context,r *api.LootRequest)(*emptypb.Empty,error){
 if r.Guid==0{return nil,status.Error(codes.InvalidArgument,"vendor GUID required")}
 return b.session.SendPacket(ctx,&mod.SendPacketRequest{Opcode:0x19e,Payload:binary.LittleEndian.AppendUint64(nil,r.Guid)})
}

func(b *bridge) SellItem(ctx context.Context,r *api.SellRequest)(*emptypb.Empty,error){
 data,err:=sellPayload(r.VendorGuid,r.ItemGuid,r.Count);if err!=nil{return nil,err}
 return b.session.SendPacket(ctx,&mod.SendPacketRequest{Opcode:0x1a0,Payload:data})
}

func repairPayload(vendor, item uint64)([]byte,error){
 if vendor==0||item==0{return nil,status.Error(codes.InvalidArgument,"explicit vendor and item GUID required")}
 data:=binary.LittleEndian.AppendUint64(nil,vendor)
 data=binary.LittleEndian.AppendUint64(data,item)
 return append(data,0),nil // guildBank=false; do not spend guild funds.
}

func(b *bridge) RepairItem(ctx context.Context,r *api.RepairRequest)(*emptypb.Empty,error){
 data,err:=repairPayload(r.VendorGuid,r.ItemGuid);if err!=nil{return nil,err}
 return b.session.SendPacket(ctx,&mod.SendPacketRequest{Opcode:0x2a8,Payload:data})
}

func equipPayload(item uint64, slot uint32)([]byte,error){
 if item==0||slot>=23{return nil,status.Error(codes.InvalidArgument,"item GUID and equipment/bag slot 0..22 required")}
 return append(binary.LittleEndian.AppendUint64(nil,item),byte(slot)),nil
}
func(b *bridge) EquipItem(ctx context.Context,r *api.EquipRequest)(*emptypb.Empty,error){
 data,err:=equipPayload(r.ItemGuid,r.Slot);if err!=nil{return nil,err}
 return b.session.SendPacket(ctx,&mod.SendPacketRequest{Opcode:0x10f,Payload:data})
}

func buyPayload(vendor uint64,item,slot,count uint32)([]byte,error){
 if vendor==0||item==0||slot==0||count!=1{return nil,status.Error(codes.InvalidArgument,"explicit vendor/item/one-based slot and count1 required")}
 data:=binary.LittleEndian.AppendUint64(nil,vendor)
 data=binary.LittleEndian.AppendUint32(data,item)
 data=binary.LittleEndian.AppendUint32(data,slot)
 data=binary.LittleEndian.AppendUint32(data,count)
 return append(data,0),nil
}
func(b *bridge) BuyItem(ctx context.Context,r *api.BuyRequest)(*emptypb.Empty,error){
 data,err:=buyPayload(r.VendorGuid,r.Item,r.VendorSlot,r.Count);if err!=nil{return nil,err}
 return b.session.SendPacket(ctx,&mod.SendPacketRequest{Opcode:0x1a2,Payload:data})
}

// CMSG_AUTOSTORE_BAG_ITEM = 0x10B (AzerothCore Opcodes.h:297, ItemPackets.cpp:108-113):
// uint8 SourceBag, uint8 SourceSlot, uint8 DestinationBag.
func autoStoreBagItemPayload(sourceBag, sourceSlot, destinationBag uint32) ([]byte, error) {
	if sourceBag > 255 || sourceSlot > 255 || (destinationBag != 255 && (destinationBag < 19 || destinationBag > 22)) {
		return nil, status.Error(codes.InvalidArgument, "valid source bag/slot (0..255) and destination bag (255 or 19..22) required")
	}
	return []byte{byte(sourceBag), byte(sourceSlot), byte(destinationBag)}, nil
}

func (b *bridge) AutoStoreBagItem(ctx context.Context, r *api.AutoStoreBagItemRequest) (*emptypb.Empty, error) {
	data, err := autoStoreBagItemPayload(r.SourceBag, r.SourceSlot, r.DestinationBag)
	if err != nil {
		return nil, err
	}
	return b.session.SendPacket(ctx, &mod.SendPacketRequest{Opcode: 0x10b, Payload: data})
}

// CMSG_DESTROYITEM = 0x111 (AzerothCore Opcodes.h:303, ItemPackets.cpp:55-63):
// uint8 Bag, uint8 Slot, uint8 Count, uint8 Data1, uint8 Data2, uint8 Data3.
func destroyItemPayload(bag, slot, count uint32) ([]byte, error) {
	if bag > 255 || slot > 255 || count > 255 {
		return nil, status.Error(codes.InvalidArgument, "bag, slot and count must fit uint8")
	}
	if bag == 255 && slot >= 19 && slot <= 22 {
		return nil, status.Error(codes.InvalidArgument, "destroying equipped bag slots 19..22 is blocked")
	}
	return []byte{byte(bag), byte(slot), byte(count), 0, 0, 0}, nil
}

func (b *bridge) DestroyItem(ctx context.Context, r *api.DestroyItemRequest) (*emptypb.Empty, error) {
	data, err := destroyItemPayload(r.Bag, r.Slot, r.Count)
	if err != nil {
		return nil, err
	}
	return b.session.SendPacket(ctx, &mod.SendPacketRequest{Opcode: 0x111, Payload: data})
}
