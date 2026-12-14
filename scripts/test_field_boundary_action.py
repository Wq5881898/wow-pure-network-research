import unittest
from agent_wow_field_boundary_action import boundary_action

class Tests(unittest.TestCase):
 def test_observed_combat_is_not_end_of_session(self):
  self.assertEqual(boundary_action('resolve_current_combat'),'resolve')
  self.assertEqual(boundary_action('recover_to_full_health'),'resolve')
  for r in ('global_noXP600','level18_complete','field_time_boundary'):
   self.assertEqual(boundary_action(r),'stop')
if __name__=='__main__':unittest.main()
