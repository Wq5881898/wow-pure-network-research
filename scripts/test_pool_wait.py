import unittest
from types import SimpleNamespace
from agent_wow_pool_wait import wait_plan,wait_until
from agent_wow_pool_memory import PoolMemory


class Tests(unittest.TestCase):
    def test_real_fourkill_cooling_can_wait(self):
        m=PoolMemory();m.observe('a',100,[]);m.observe('b',100,[])
        p=wait_plan(105,90,m,5,60,200)
        self.assertTrue(p['allowed']);self.assertEqual(p['due'],130)
    def test_due_live_kill_reward_continues_not_logout(self):
        clock=[100];last=80;samples=[]
        b=SimpleNamespace(submitted_position=[1,0,0],cursor=1,drain=lambda:{'self':{'health':394,'in_combat':False}})
        def sleep(seconds):clock[0]+=seconds
        result=wait_until(b,104,last,1000,lambda *_:True,samples.append,lambda:clock[0],sleep)
        self.assertEqual(result,'due');self.assertEqual(last,80);self.assertGreater(len(samples),1)
        # Continuation consumes fresh live target and reward in the caller,
        # never a fake wait progress timestamp.
        m=PoolMemory();m.observe('a',clock[0],[{'guid':'new','level':14,'health':300}]);self.assertTrue(m.can_visit('a',clock[0]));m.killed('a','new',105)
    def test_unknown_extra_enemy_no_stay(self):
        b=SimpleNamespace(submitted_position=[0,0,0],cursor=1,drain=lambda:{'self':{'health':394,'in_combat':True}})
        self.assertEqual(wait_until(b,120,100,1000,lambda *_:False,lambda _:self.fail(),lambda:110,lambda _:self.fail()),'recovery_required')
    def test_noxp_deadline_not_refreshed(self):
        b=SimpleNamespace(drain=lambda:{'self':{}},submitted_position=[0,0,0])
        self.assertEqual(wait_until(b,1800,1000,3000,lambda *_:True,lambda _:None,lambda:1600,lambda _:self.fail()),'time_boundary')
        m=PoolMemory();m.observe('a',1595,[]);self.assertFalse(wait_plan(1595,1000,m,10,100,300)['allowed'])


if __name__=='__main__':unittest.main()
