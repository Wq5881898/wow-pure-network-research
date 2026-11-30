package main
import("testing";"encoding/binary")
func TestTrainerPayload(t *testing.T){
 for _,buy:=range []bool{false,true}{
  p,e:=trainerPayload(0x123456789,3127,buy);if e!=nil{t.Fatal(e)}
  want:=8;if buy{want=12};if len(p)!=want||binary.LittleEndian.Uint64(p)!=0x123456789{t.Fatal(p)}
  if buy&&binary.LittleEndian.Uint32(p[8:])!=3127{t.Fatal(p)}
 }
 if _,e:=trainerPayload(0,3127,true);e==nil{t.Fatal("zero GUID accepted")}
 if _,e:=trainerPayload(1,0,true);e==nil{t.Fatal("zero spell accepted")}
}
