package main

import (
 "encoding/binary"
 "testing"
)
func TestSellPayload(t *testing.T){
 data,err:=sellPayload(0x1122334455667788,9,11)
 if err!=nil||len(data)!=20{t.Fatal(data,err)}
 if binary.LittleEndian.Uint64(data[:8])!=0x1122334455667788||binary.LittleEndian.Uint64(data[8:16])!=9||binary.LittleEndian.Uint32(data[16:])!=11{t.Fatal("wrong wire layout")}
 if _,err=sellPayload(1,2,0);err==nil{t.Fatal("zero count would imply whole-stack ambiguity")}
}

func TestRepairPayload(t *testing.T){
 data,err:=repairPayload(123,456)
 if err!=nil||len(data)!=17||data[16]!=0{t.Fatal(data,err)}
 if binary.LittleEndian.Uint64(data[:8])!=123||binary.LittleEndian.Uint64(data[8:16])!=456{t.Fatal("wrong repair layout")}
 if _,err=repairPayload(123,0);err==nil{t.Fatal("implicit repair all not allowed")}
}

func TestEquipPayload(t *testing.T){
 data,err:=equipPayload(0x1122334455667788,4)
 if err!=nil||len(data)!=9||data[8]!=4||binary.LittleEndian.Uint64(data[:8])!=0x1122334455667788{t.Fatal(data,err)}
 for slot:=uint32(19);slot<=22;slot++{p,e:=equipPayload(1,slot);if e!=nil||p[8]!=byte(slot){t.Fatal("valid bag slot rejected")}}
 if _,err=equipPayload(1,23);err==nil{t.Fatal("non-equipment slot accepted")}
}

func TestAutoStoreBagItemPayload(t *testing.T) {
	data, err := autoStoreBagItemPayload(255, 15, 22)
	if err != nil || len(data) != 3 || data[0] != 255 || data[1] != 15 || data[2] != 22 {
		t.Fatal(data, err)
	}
	if _, err = autoStoreBagItemPayload(255, 15, 5); err == nil {
		t.Fatal("invalid destination bag accepted")
	}
}

func TestDestroyItemPayload(t *testing.T) {
	data, err := destroyItemPayload(19, 6, 0)
	if err != nil || len(data) != 6 || data[0] != 19 || data[1] != 6 || data[2] != 0 || data[3] != 0 || data[4] != 0 || data[5] != 0 {
		t.Fatal(data, err)
	}
	if _, err = destroyItemPayload(255, 19, 0); err == nil {
		t.Fatal("equipped bag destroy should be blocked")
	}
}
