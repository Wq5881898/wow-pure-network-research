import unittest
from agent_wow_candidate_domain import candidate_domain
class Test(unittest.TestCase):
 def test_nearer_zhevra_does_not_displace_trial_lion(self):
  r={'entry_allowlist':[3425],'out':[[0,0,0],[100,0,0]],'back':[[100,0,0],[0,0,0]]}
  zebra=dict(guid='z',entry=3242,level=14,health=300,position=[2,0,0])
  lion=dict(guid='l',entry=3425,level=14,health=300,position=[60,0,0])
  self.assertEqual([o['guid'] for o in [zebra,lion] if candidate_domain(o,r,[0,0,0])],['l'])
  for changes in [dict(level=18),dict(rank=1),dict(entry=999)]:
   self.assertFalse(candidate_domain(dict(lion,**changes),r,[0,0,0]))
if __name__=='__main__':unittest.main()
