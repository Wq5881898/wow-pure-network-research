import unittest
from agent_wow_probe_plan import ProbeScheduler
from agent_wow_pool_memory import PoolMemory
from agent_wow_pool_wait import wait_until

class Tests(unittest.TestCase):
 def test_275_due_budget_and_correct_route(self):
  m=PoolMemory();m.observe('local',100,[]);m.pools['local'].next_check_at=375
  s=ProbeScheduler();p=s.choose(m,[{'route_id':'local'}],[1,2,3],100,100,lambda r:(34,153))
  self.assertIsNotNone(p);self.assertEqual(p.route_id,'local');self.assertEqual(p.due,375)
  self.assertIsNone(s.choose(m,[{'route_id':'local'}],[1,2,3],100,0,lambda r:(34,153)))
 def test_wait_no_clock_refresh_early_candidate_and_budget(self):
  class Backend:
   submitted_position=[1,2,3];cursor=0
   def drain(self):self.cursor+=1;return {'self':{'health':394,'in_combat':False}}
  b=Backend();t=[100];rows=[]
  def sleep(dt):self.assertGreater(dt,0);t[0]+=dt
  result=wait_until(b,375,100,4000,lambda s,p:True,rows.append,lambda:t[0],sleep,remaining_cost=230,ready=lambda s:b.cursor==4)
  self.assertEqual(result,'early_candidate');self.assertTrue(all(r['lastXP']==100 for r in rows));self.assertLess(t[0],375)
  t[0]=480
  self.assertEqual(wait_until(b,500,100,4000,lambda s,p:True,rows.append,lambda:t[0],sleep,remaining_cost=230),'time_boundary')
 def test_unsafe_is_immediate_recovery(self):
  class B:
   submitted_position=[0,0,0];cursor=1
   def drain(self):return {'self':{'in_combat':True}}
  self.assertEqual(wait_until(B(),375,100,4000,lambda s,p:False,lambda r:None,lambda:100,lambda dt:self.fail('waited')),'recovery_required')
if __name__=='__main__':unittest.main()
