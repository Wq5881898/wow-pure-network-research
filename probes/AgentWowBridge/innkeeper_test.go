package main

import (
	"bytes"
	"testing"

	api "wow-research/bridge/api"
)

func TestBindInnkeeperPayload(t *testing.T) {
	got, err := bindInnkeeperPayload(&api.LootRequest{Guid: 0xF130001B11001235})
	want := []byte{0x35, 0x12, 0x00, 0x11, 0x1B, 0x00, 0x30, 0xF1}
	if err != nil || !bytes.Equal(got, want) {
		t.Fatalf("bindInnkeeperPayload got=%x err=%v want=%x", got, err, want)
	}
	if _, err := bindInnkeeperPayload(nil); err == nil {
		t.Fatal("nil request accepted")
	}
	if _, err := bindInnkeeperPayload(&api.LootRequest{Guid: 0}); err == nil {
		t.Fatal("zero GUID accepted")
	}
}
