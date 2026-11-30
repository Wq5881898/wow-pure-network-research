package main

import (
	"encoding/binary"
	"testing"
)

func TestMailPayloads(t *testing.T) {
	if _, err := mailListPayload(0); err == nil {
		t.Fatal("expected error for zero mailbox GUID")
	}
	got, err := mailListPayload(0xf1100257ea003d6c)
	if err != nil || len(got) != 8 || binary.LittleEndian.Uint64(got) != 0xf1100257ea003d6c {
		t.Fatalf("unexpected mailListPayload: %x, err=%v", got, err)
	}

	if _, err := mailTakeItemPayload(1, 0, 1707); err == nil {
		t.Fatal("expected error for zero mail ID")
	}
	if _, err := mailTakeItemPayload(1, 2, 0); err == nil {
		t.Fatal("expected error for zero item low GUID")
	}
	gotItem, err := mailTakeItemPayload(0x123456789abcdef0, 2, 1707)
	if err != nil || len(gotItem) != 16 {
		t.Fatalf("unexpected mailTakeItemPayload len: %d, err=%v", len(gotItem), err)
	}
	if binary.LittleEndian.Uint64(gotItem[0:8]) != 0x123456789abcdef0 ||
		binary.LittleEndian.Uint32(gotItem[8:12]) != 2 ||
		binary.LittleEndian.Uint32(gotItem[12:16]) != 1707 {
		t.Fatalf("unexpected mailTakeItemPayload bytes: %x", gotItem)
	}

	if _, err := mailTakeMoneyPayload(1, 0); err == nil {
		t.Fatal("expected error for zero mail ID on take money")
	}
	gotMoney, err := mailTakeMoneyPayload(0x123456789abcdef0, 3)
	if err != nil || len(gotMoney) != 12 {
		t.Fatalf("unexpected mailTakeMoneyPayload len: %d, err=%v", len(gotMoney), err)
	}
	if binary.LittleEndian.Uint64(gotMoney[0:8]) != 0x123456789abcdef0 ||
		binary.LittleEndian.Uint32(gotMoney[8:12]) != 3 {
		t.Fatalf("unexpected mailTakeMoneyPayload bytes: %x", gotMoney)
	}
}
