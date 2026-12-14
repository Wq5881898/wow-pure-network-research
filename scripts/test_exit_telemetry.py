import unittest,types
from agent_wow_exit_telemetry import ExitTelemetry
from agent_wow_candidate_domain import candidate_domain
class Test(unittest.TestCase):
 def test_minimum_and_rpc_transparency(self):
  b=types.SimpleNamespace(target={'guid':'enemy'},submitted_position=[0,0,0],cursor=394,state={'self':{'health':97,'in_combat':True}});d={};t=ExitTelemetry(b,d)
  t.begin({'origin':[0,0,0],'points':[{'x':0,'y':0,'z':0}]});calls=[]
  rpc=t.wrap_rpc(lambda m,p:calls.append(m) or {'result':{}})
  self.assertEqual(rpc('bridge.follow_path',{'points':[]}),{'result':{}})
  b.state={'self':{'health':9,'in_combat':True}};b.cursor=510;t.observe(b.state)
  self.assertEqual(d['exit_evidence'][0]['minimum'],9);self.assertEqual(calls,['bridge.follow_path'])
 def test_temporary_levels_not_general_policy(self):
  r={'active_levels':[14],'entry_allowlist':[3425],'out':[[0,0,0]],'back':[[0,0,0]]}
  o={'guid':'x','entry':3425,'level':15,'position':[1,0,0]}
  self.assertFalse(candidate_domain(o,r,[0,0,0]));o['level']=14;self.assertTrue(candidate_domain(o,r,[0,0,0]))
if __name__=='__main__':unittest.main()
