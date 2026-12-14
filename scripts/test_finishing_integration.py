import ast
import unittest
from pathlib import Path
from dataclasses import replace
from agent_wow_finishing import FinishingEvidence, FinishingWindow, coordinate_exit
from agent_wow_finishing_runtime import should_exit, fight_check


class IntegrationTests(unittest.TestCase):
    def evidence(self):
        return FinishingEvidence('t','t',99,21,frozenset(('t',)),3,100,True,True,True,
                                 (30,32),(10,12),3200,2100,100,7000,100)

    def test_refresh_and_timer_share_nonrenewable_window(self):
        clock=[0];window=FinishingWindow(lambda:clock[0]);records=[];e=self.evidence()
        self.assertFalse(should_exit('actual_hp_floor',e,window,records.append))
        deadline=window.deadline;clock[0]=1
        check=fight_check(lambda s,t:e,window,records.append)
        self.assertTrue(check('continuation_unsafe',{},{}));self.assertEqual(window.deadline,deadline)
        clock[0]=8;self.assertFalse(check('continuation_unsafe',{},{}))
        self.assertTrue(all('forced_reason' in r and 'inputs' in r for r in records))

    def test_independent_exit_not_overridden(self):
        for reason in ('extra_or_identity','hard_budget','no_progress','transport_unknown','target_left_melee'):
            self.assertFalse(coordinate_exit(reason,self.evidence(),FinishingWindow(lambda:0)))

    def test_actual_generated_calls(self):
        source=Path('.cache/finishing_integrated_offline.py').read_text();ast.parse(source)
        self.assertIn('finishing_check=fight_check(',source)
        self.assertIn('exit_now = should_exit(',source)


if __name__=='__main__':unittest.main()
