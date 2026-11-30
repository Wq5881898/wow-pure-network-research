package main

import (
	"context"
	"encoding/binary"

	mod "github.com/agent-wow/agent-wow/pkg/modules/v1"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/types/known/emptypb"
	api "wow-research/bridge/api"
)

// CMSG_GET_MAIL_LIST (0x23a): MailHandler.cpp HandleGetMailList(ObjectGuid mailbox).
func mailListPayload(mailbox uint64) ([]byte, error) {
	if mailbox == 0 {
		return nil, status.Error(codes.InvalidArgument, "mailbox GUID required")
	}
	return binary.LittleEndian.AppendUint64(nil, mailbox), nil
}

// CMSG_MAIL_TAKE_ITEM (0x246): MailHandler.cpp HandleMailTakeItem(ObjectGuid mailbox, uint32 mailId, uint32 itemLowGuid).
func mailTakeItemPayload(mailbox uint64, mailID, itemLowGUID uint32) ([]byte, error) {
	if mailbox == 0 || mailID == 0 || itemLowGUID == 0 {
		return nil, status.Error(codes.InvalidArgument, "mailbox GUID, mail ID, and item low GUID required")
	}
	data := binary.LittleEndian.AppendUint64(nil, mailbox)
	data = binary.LittleEndian.AppendUint32(data, mailID)
	return binary.LittleEndian.AppendUint32(data, itemLowGUID), nil
}

// CMSG_MAIL_TAKE_MONEY (0x245): MailHandler.cpp HandleMailTakeMoney(ObjectGuid mailbox, uint32 mailId).
func mailTakeMoneyPayload(mailbox uint64, mailID uint32) ([]byte, error) {
	if mailbox == 0 || mailID == 0 {
		return nil, status.Error(codes.InvalidArgument, "mailbox GUID and mail ID required")
	}
	data := binary.LittleEndian.AppendUint64(nil, mailbox)
	return binary.LittleEndian.AppendUint32(data, mailID), nil
}

func (b *bridge) MailList(ctx context.Context, r *api.LootRequest) (*emptypb.Empty, error) {
	data, err := mailListPayload(r.Guid)
	if err != nil {
		return nil, err
	}
	return b.session.SendPacket(ctx, &mod.SendPacketRequest{Opcode: 0x23a, Payload: data})
}

func (b *bridge) MailTakeItem(ctx context.Context, r *api.MailTakeItemRequest) (*emptypb.Empty, error) {
	data, err := mailTakeItemPayload(r.MailboxGuid, r.MailId, r.ItemLowGuid)
	if err != nil {
		return nil, err
	}
	return b.session.SendPacket(ctx, &mod.SendPacketRequest{Opcode: 0x246, Payload: data})
}

func (b *bridge) MailTakeMoney(ctx context.Context, r *api.MailTakeMoneyRequest) (*emptypb.Empty, error) {
	data, err := mailTakeMoneyPayload(r.MailboxGuid, r.MailId)
	if err != nil {
		return nil, err
	}
	return b.session.SendPacket(ctx, &mod.SendPacketRequest{Opcode: 0x245, Payload: data})
}
