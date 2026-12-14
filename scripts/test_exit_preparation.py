import unittest,struct,base64
from agent_wow_exit_preparation import ExitPreparation
def packed(g):
    b=g.to_bytes(8,'little');return bytes([sum(1<<i for i,x in enumerate(b) if x)])+bytes(x for x in b if x)
class Test(unittest.TestCase):
 def test_one_shot_reserve_hardfloor_and_dead(self):
  p=ExitPreparation(99);self.assertEqual(p.action(230,200,15),'prepare')
  self.assertEqual(p.action(230,100,15),'continue');self.assertEqual(p.action(199,100,15),'exit_unprepared')
  p.attempted(10);self.assertNotEqual(p.action(230,300,15),'prepare')
  self.assertEqual(p.action(100,300,15),'exit');self.assertEqual(p.action(90,300,15,target_dead=True),'dead')
 def test_hit_aura_unknown_expiry_and_extra(self):
  now=[0];p=ExitPreparation(99,clock=lambda:now[0]);p.attempted(10)
  def packet(seq,op,data):return dict(sequence=seq,opcode=op,monotonic_ms=seq,payload_base64=base64.b64encode(data).decode())
  go=packed(9)+packed(9)+struct.pack('<BIII',1,1715,0,42)+b'\1'+struct.pack('<Q',99)+b'\0'
  p.observe([packet(11,0x132,go)]);now[0]=1
  self.assertEqual(p.action(215,200,15),'exit_unconfirmed') # hit is not aura
  aura=packed(99)+struct.pack('<BIBBB',0,1715,32,17,1)+packed(9)+struct.pack('<II',15000,14000)
  p.observe([packet(12,0x496,aura)]);self.assertEqual(p.action(215,100,15),'continue')
  self.assertEqual(p.action(300,100,15,unique=False),'exit')
  now[0]=15;self.assertEqual(p.action(215,100,15),'exit_unconfirmed')
if __name__=='__main__':unittest.main()
