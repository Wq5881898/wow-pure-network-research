package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/binary"
	"fmt"
	"os"
	"testing"
)

// Read the real server PKT locally. Do not embed chat, session data or generated
// replacement packets in a fixture. Pin the capture because records are numbered.
func asqRecords(t *testing.T, variable, hash string) [][]byte {
	t.Helper()
	path := os.Getenv(variable)
	if path == "" {
		t.Skipf("provide %s for offline reference-client parity", variable)
	}
	data, err := os.ReadFile(path)
	if err != nil {
		t.Fatal(err)
	}
	if fmt.Sprintf("%x", sha256.Sum256(data)) != hash {
		t.Fatal("wrong Asq reference capture")
	}
	// PacketLog.cpp:25-59, 114-148 (packed PKT 3.1).
	u32 := binary.LittleEndian.Uint32
	var records [][]byte
	for off := 66; off < len(data); {
		h := data[off:]
		size := 20 + int(u32(h[12:])) + int(u32(h[16:]))
		records = append(records, h[:size])
		off += size
	}
	return records
}

func TestAsqFlightCapture(t *testing.T) {
	records := asqRecords(t, "ASQ_REFERENCE_PKT", "53f7670be0ce06330c0b99df9efd4f9dab67a7097fa93188d168deb95ae1e445")
	u32 := binary.LittleEndian.Uint32
	var request []byte
	var opcode, lastFlags, lastFall uint32
	var lastPos [4]float32
	moves, pairs := 0, 0
	for i, h := range records {
		seq := i+1
		op := u32(h[40:])
		body := h[44:]
		switch seq {
		case 232, 1191:
			if string(h[:4]) != "SMSG" || (seq == 232 && op != flightEnable) || (seq == 1191 && op != flightDisable) {
				t.Fatal("unexpected flight change")
			}
			request, opcode = body, op
		case 234, 1193:
			if string(h[:4]) != "CMSG" || op != 0x345 {
				t.Fatal("expected permission ACK")
			}
			// Position at enable is independently available in the first
			// takeoff packet; position at disable is the prior landing.
			if seq == 234 {
				lastPos, _, _, _, _, _, _ = decodeFallFull(records[585-1][44:])
			}
			got, ok := groundedFlightAck(opcode, request, 10, lastFlags, u32(body[12:]), lastPos, lastFall)
			if !ok || !bytes.Equal(got, body) {
				t.Fatalf("permission ACK differs at #%d", seq)
			}
			if _, ok := groundedFlightAck(opcode, request, 11, lastFlags, 0, lastPos, lastFall); ok {
				t.Fatal("accepted another mover")
			}
			pairs++
		case 585, 586, 588, 805, 807, 810, 812, 815, 816, 875, 880, 882:
			pos, ft, z, x, y, xy, _ := decodeFallFull(body)
			lastFlags, lastFall, lastPos = u32(body[2:]), ft, pos
			got := movementPayloadWithFall(10, lastFlags, u32(body[8:]), pos, ft, z, x, y, xy)
			if string(h[:4]) != "CMSG" || !bytes.Equal(got, body) {
				t.Fatalf("motion encoding differs at #%d", seq)
			}
			moves++
		}
	}
	if moves != 12 || pairs != 2 {
		t.Fatalf("incomplete reference sample: %d moves, %d ACKs", moves, pairs)
	}
}
