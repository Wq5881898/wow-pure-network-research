import unittest,struct,base64,json
from pathlib import Path
from agent_wow_spell_cast_evidence import *
def packed(g):
    bs=g.to_bytes(8,'little');return bytes([sum(1<<i for i,b in enumerate(bs) if b)])+bytes(b for b in bs if b)
class Test(unittest.TestCase):
 def packet(self,op,b):return {'sequence':10,'monotonic_ms':100,'opcode':op,'payload_base64':base64.b64encode(b).decode()}
 def test_go_raw_guid_lists_reflect_and_packed_header(self):
  b=packed(9)+packed(9)+struct.pack('<BIII',0,1715,0,123)+bytes([1])+struct.pack('<Q',123456)+bytes([2])+struct.pack('<QB',99,4)+struct.pack('<QBB',100,11,2)
  d=decode_spell(0x132,b);self.assertEqual(d['hits'],['123456']);self.assertEqual(d['misses'][1]['reflect_result'],2)
  e=SpellCastEvidence(9,99,0);e.consume(self.packet(0x132,b));self.assertEqual(e.outcome,'parry');self.assertFalse(e.aura_confirmed)
  for size in range(len(b)):
   with self.assertRaises(SpellPacketError):decode_spell(0x132,b[:size])
 def test_fail_resist_unknown_and_aura_independent(self):
  self.assertIsNone(decode_spell(999,b''))
  e=SpellCastEvidence(9,99,0);e.consume(self.packet(0x130,struct.pack('<BIB',0,1715,3)));self.assertEqual(e.outcome,'fail')
  a=packed(99)+struct.pack('<BIBBB',2,1715,0,17,1)+packed(9)
  e.consume(self.packet(0x496,a));self.assertTrue(e.aura_confirmed);self.assertEqual(e.outcome,'fail')
  self.assertEqual(decode_spell(0x260,struct.pack('<QQIB',9,99,1715,0))['outcome'],'resist')
 def test_actual_old_aura_packets_are_bounded(self):
  p=Path('results/pure_network/agent_wow_bridge_level18_lionlegs_20261120_r1.packets.json')
  packets=json.loads(p.read_text())['packets'];count=0
  for p in packets:
   if p['opcode'] in (0x495,0x496):decode_spell(p['opcode'],base64.b64decode(p['payload_base64']));count+=1
  self.assertGreater(count,0)
if __name__=='__main__':unittest.main()
