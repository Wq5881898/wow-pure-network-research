import unittest
from agent_wow_pool_memory import PoolMemory,movement_budget
from agent_wow_cycle_boundary import FAILED_TARGETS


class Tests(unittest.TestCase):
    def test_real595_plus111_rejected(self):
        self.assertFalse(movement_budget(1595,1000,111,100)['allowed'])
    def test_empty_cooldown_and_new_live_evidence(self):
        m=PoolMemory();m.observe('a',100,[])
        self.assertFalse(m.can_visit('a',110));self.assertTrue(m.can_visit('b',110))
        m.observe('a',111,[{'guid':'new','level':15,'health':328}])
        self.assertTrue(m.can_visit('a',111))
    def test_kill_estimate_not_new_supply(self):
        m=PoolMemory();m.observe('a',100,[{'guid':'20','level':15,'health':328}]);m.killed('a','20',120)
        self.assertFalse(m.can_visit('a',200));self.assertEqual(m.snapshot()['a']['respawn_estimated_at'],395)
    def test_all_known_danger_retained(self):
        for g in ['17379391016515147329','17379391016515147328','17379391031262336395','17379391031262338157','17379391031262339274']:self.assertIn(g,FAILED_TARGETS)


if __name__=='__main__':unittest.main()
