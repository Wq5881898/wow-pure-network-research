import unittest
from agent_wow_cycle_boundary import boundary, FAILED_TARGETS


class Tests(unittest.TestCase):
    def test_recovery_does_not_reset_lastxp(self):
        for point in ['unit', 'recovery_end', 'before_outbound']:
            self.assertEqual(boundary(1601,1000,900,17,394,394,False,False),'global_noXP600',point)
    def test_live_combat_resolved_before_boundary(self):
        self.assertEqual(boundary(3000,1000,900,17,180,394,True,False),'resolve_current_combat')
    def test_success_target_and_maintenance(self):
        self.assertEqual(boundary(1100,1090,1000,17,394,394,False,False),'continue')
        self.assertEqual(boundary(2800,2790,1000,17,394,394,False,False),'maintenance1800')
        self.assertEqual(boundary(1100,1090,1000,18,394,394,False,False),'level18_complete')
    def test_persistent_failed_is_not_ordinary_ttl(self):
        self.assertIn('17379391031262336395',FAILED_TARGETS)
        self.assertNotIn('ordinary_failed_contact',FAILED_TARGETS)


if __name__=='__main__':unittest.main()
