import unittest
from agent_wow_progress_guard import ProgressGuard
from agent_wow_probe_plan import ProbeScheduler
from agent_wow_pool_memory import PoolMemory
class Test(unittest.TestCase):
 def test_real501_495_far_not_progress_ttl(self):
  g=ProgressGuard();s=ProbeScheduler();s.progress_guard=g;s.field_deadline=4000
  m=PoolMemory();m.observe('pool',105,[]);m.pools['pool'].next_check_at=285;m.pools['pool'].last_kill_or_despawn=1
  p=s.choose(m,[{'route_id':'pool'}],[0,0,0],105,0,lambda r:(34,227))
  self.assertIsNotNone(p);self.assertEqual(g.last_xp,0)
 def test_one_extension_empty_consumes_and_clock_unchanged(self):
  g=ProgressGuard();self.assertTrue(g.permit(590,0,700,17,40,3600,known_spawn=True))
  self.assertTrue(g.active(650,0));g.completed(720,False)
  self.assertFalse(g.permit(721,0,900,17,40,3600,known_spawn=True));self.assertEqual(g.last_xp,0)
  self.assertFalse(g.permit(3500,3300,3590,17,40,3600,known_spawn=True))
 def test_unknown_no_extension(self):
  self.assertFalse(ProgressGuard().permit(590,0,700,17,40,3600,known_spawn=False))
if __name__=='__main__':unittest.main()
