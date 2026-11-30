package main

import (
	"bytes"
	"testing"
)

func TestHamstringWireFormat(t *testing.T) {
	for _, tc := range []struct { guid uint64; packed []byte }{
		{9, []byte{1, 9}},
		{0xf130000000001234, []byte{0xc3, 0x34, 0x12, 0x30, 0xf1}},
		{0xffffffffffffffff, []byte{255,255,255,255,255,255,255,255,255}},
	} {
		p, err := hamstringPayload(tc.guid, 255)
		want := append([]byte{255, 0xb3, 0x06, 0, 0, 0, 2, 0, 0, 0}, tc.packed...)
		if err != nil || !bytes.Equal(p, want) { t.Fatalf("wire %x want %x: %v", p, want, err) }
	}
	for _, tc := range []struct { guid uint64; count uint32 }{{0,0},{1,256}} {
		if _, err := hamstringPayload(tc.guid, tc.count); err == nil { t.Fatal("invalid request accepted") }
	}
}
