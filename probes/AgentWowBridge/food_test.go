package main

import (
    "bytes"
    "encoding/binary"
    "testing"
    api "wow-research/bridge/api"
)

func TestFoodWire(t *testing.T) {
    r := &api.FoodRequest{Entry:2287, Bag:255, Slot:23, ItemGuid:0x0102030405060708, CastCount:7}
    got, err := foodPayload(r)
    want := []byte{255,23,7,178,1,0,0,8,7,6,5,4,3,2,1,0,0,0,0,0,0,0,0,0}
    if err != nil || !bytes.Equal(got,want) { t.Fatalf("wire %x err %v",got,err) }
    for _, entry := range []uint32{117,2681,4540,2287,4541,4592,3770,4542,1132,5665,5668,46099,18796,18797,18798} {
        r.Entry=entry; r.Bag=19; r.Slot=0
        if _,err:=foodPayload(r); err!=nil { t.Fatal(err) }
    }
}

func TestReviewedPotionUsesItemTemplateSpell(t *testing.T) {
    r := &api.FoodRequest{Entry:13446, Bag:19, Slot:12, ItemGuid:1, CastCount:7}
    got, err := foodPayload(r)
    if err != nil || binary.LittleEndian.Uint32(got[3:7]) != 17534 { t.Fatalf("wire %x err %v",got,err) }
}

func TestHearthstoneUsesItemTemplateSpell(t *testing.T) {
    r := &api.FoodRequest{Entry:6948, Bag:255, Slot:23, ItemGuid:0x0102030405060708, CastCount:1}
    got, err := foodPayload(r)
    if err != nil || len(got) != 24 || binary.LittleEndian.Uint32(got[3:7]) != 8690 {
        t.Fatalf("hearthstone wire %x err %v", got, err)
    }
    if binary.LittleEndian.Uint64(got[7:15]) != 0x0102030405060708 {
        t.Fatalf("hearthstone item guid mismatch: %x", got[7:15])
    }
}

func TestFoodRejectsInjectionAndInvalidPositions(t *testing.T) {
    if _,err:=foodPayload(nil); err==nil { t.Fatal("nil accepted") }
    for _,r := range []*api.FoodRequest{
        {Entry:4995,Bag:255,Slot:23,ItemGuid:1},
        {Entry:118,Bag:255,Slot:23,ItemGuid:1},
        {Entry:117,Bag:0,Slot:23,ItemGuid:1},
        {Entry:117,Bag:255,Slot:22,ItemGuid:1},
        {Entry:117,Bag:255,Slot:39,ItemGuid:1},
        {Entry:117,Bag:23,Slot:0,ItemGuid:1},
        {Entry:117,Bag:19,Slot:36,ItemGuid:1},
        {Entry:117,Bag:255,Slot:23},
        {Entry:117,Bag:255,Slot:23,ItemGuid:1,CastCount:256},
    } { if _,err:=foodPayload(r);err==nil { t.Fatalf("accepted %+v",r) } }
}
