package main

import (
	"encoding/binary"
	"math"
)

// Offline candidate only. Unit.cpp:16553, MiscHandler.cpp:1496-1540,
// WorldSession.cpp:1006-1040 and Asq PKT #232/234, #1191/1193.
const (
	flightEnable  = 0x343
	flightDisable = 0x344
	flightPermit  = 0x01000000
	moveFlying    = 0x02000000
)

// Asq air01 #435, #1187: revoke from stationary hover starts a vertical fall,
// with zero initial velocity. The ACK is not a landing.
func hoverReleaseAck(request []byte, self uint64, flags, clock uint32, pos [4]float32) ([]byte, bool) {
	guid, counter, ok := parseForceRoot(request)
	if !ok || guid != self || self == 0 || flags != flightPermit|moveFlying { return nil,false }
	for _, v := range pos {
		if math.IsNaN(float64(v)) || math.IsInf(float64(v),0) {return nil,false}
	}
	move := movementPayloadWithFall(self,moveFalling,clock,pos,0,0,float32(math.Cos(float64(pos[3]))),float32(math.Sin(float64(pos[3]))),0)
	return binary.LittleEndian.AppendUint32(insertMovementCounter(self,counter,move),0),true
}

// Only the stationary, on-foot permission change has a reference capture.
// Never infer that revoking permission can stop an airborne character.
func groundedFlightAck(op uint32, request []byte, self uint64, flags, clock uint32, pos [4]float32, fallMS uint32) ([]byte, bool) {
	guid, counter, ok := parseForceRoot(request) // Same packed GUID + order counter.
	if !ok || guid != self || self == 0 || flags &^ flightPermit != 0 {
		return nil, false
	}
	for _, v := range pos {
		if math.IsNaN(float64(v)) || math.IsInf(float64(v), 0) {
			return nil, false
		}
	}
	var applied float32
	switch {
	case op == flightEnable && flags&flightPermit == 0:
		flags |= flightPermit
		applied = 1
	case op == flightDisable && flags&flightPermit != 0:
		flags &^= flightPermit
	default:
		return nil, false
	}
	move := movementPayloadWithFall(self, flags, clock, pos, fallMS, 0, 0, 0, 0)
	buf := insertMovementCounter(self, counter, move)
	return binary.LittleEndian.AppendUint32(buf, math.Float32bits(applied)), true
}
