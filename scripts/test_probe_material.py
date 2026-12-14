import unittest
from agent_wow_probe_plan import ProbeScheduler
from agent_wow_pool_memory import PoolMemory

class MaterialTests(unittest.TestCase):
 def test_same_block_poll_churn_and_changed_target(self):
  m=PoolMemory();s=ProbeScheduler();routes=[{'route_id':'a'},{'route_id':'b'}]
  obj={'guid':'1','level':14,'health':300,'position':[10,20,30]}
  m.observe('a',100,[obj]);s.observe('a',[obj]);s.block('a',100,'path threat')
  for now in range(101,121):
   m.observe('a',now,[obj]);s.observe('a',[obj])
   self.assertIsNone(s.choose(m,routes,[0,0,0],now,100,lambda r:(1,1)))
  obj=dict(obj,guid='2');m.observe('a',121,[obj]);s.observe('a',[obj])
  self.assertEqual(s.choose(m,routes,[0,0,0],121,100,lambda r:(1,1)).pool_id,'a')
 def test_target_motion_does_not_clear_failed_approach(self):
  m=PoolMemory();s=ProbeScheduler();o={'guid':'1','level':14,'health':300,'position':[0,0,0]}
  m.observe('a',100,[o]);s.observe('a',[o]);s.block('a',100,'actual approach path threat',275)
  moved=dict(o,position=[20,0,0]);m.observe('a',120,[moved]);s.observe('a',[moved])
  self.assertIsNone(s.choose(m,[{'route_id':'a'}],[0,0,0],120,100,lambda r:(1,1)))
  self.assertIsNotNone(s.choose(m,[{'route_id':'a'}],[0,0,0],376,100,lambda r:(1,1)))
 def test_other_pool_origin_and_return_budget(self):
  m=PoolMemory();s=ProbeScheduler();obj={'guid':'1','level':14,'health':300}
  for key in ['a','b']:m.observe(key,100,[obj]);s.observe(key,[obj])
  s.block('a',100,'danger');p=s.choose(m,[{'route_id':k} for k in ['a','b']],[1,2,3],101,100,lambda r:(1,1))
  self.assertEqual(p.route_id,'b');self.assertEqual(p.actualorigin,(1,2,3))
  self.assertIsNone(s.choose(m,[{'route_id':'b'}],[1,2,3],101,100,lambda r:(500,200)))
  self.assertFalse(s.validate(p,[4,5,6],101,100,{'self':{'in_combat':False},'transport_poll':{'caught_up':True}}))
if __name__=='__main__':unittest.main()
