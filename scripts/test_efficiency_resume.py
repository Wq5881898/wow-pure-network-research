"""Production recovery continuation must retain ownership and stop new attacks at goal."""
import unittest
from unittest.mock import Mock, patch
from efficiency_session import resume_ready, goal_reached, return_to_goal, isolated_candidate, save_report


class ResumeTests(unittest.TestCase):
    def test_fq_sharing_conflict_is_retried(self):
        path=Mock()
        temp=path.with_suffix.return_value
        temp.replace.side_effect=[PermissionError('sharing'),None]
        report={}
        self.assertTrue(save_report(path,report,sleep=lambda _:None))
        self.assertEqual(temp.replace.call_count,2)

    def test_persistent_save_failure_returns_without_breaking_observation(self):
        path=Mock()
        path.with_suffix.return_value.replace.side_effect=PermissionError('sharing')
        report={}
        self.assertFalse(save_report(path,report,sleep=lambda _:None))
        self.assertEqual(report['report_save_error']['attempt'],6)
    def test_local_isolation_rejects_mixed_creatures_and_outside_area(self):
        target={'guid':'42','type_id':3,'level':8,'health':156,
                'movement':{'position_xyzo':[0,0,0]}}
        other={'guid':'43','type_id':3,'level':9,'health':176,
               'movement':{'position_xyzo':[20,0,0]}}
        self.assertFalse(isolated_candidate({'visible_objects':[target,other]},target,0,25))
        self.assertTrue(isolated_candidate({'visible_objects':[target]},target,0,25,[0,0,0],40))
        self.assertFalse(isolated_candidate({'visible_objects':[target]},target,0,25,[50,0,0],40))
    @patch('efficiency_session.resume_ready')
    @patch('efficiency_session.travel')
    def test_en_retreat_clear_does_not_finish_return(self, travel, ready):
        def move(backend, **kw):
            kw['report']['travel'] = {'reached_goal_area': travel.call_count == 2}
        travel.side_effect = move
        report = {}
        self.assertTrue(return_to_goal(Mock(), report, [1,2,3], Mock()))
        self.assertEqual(travel.call_count, 2)
        self.assertEqual(len(report['attempts']), 2)

    @patch('efficiency_session.resume_ready')
    @patch('efficiency_session.travel')
    def test_position_loss_does_not_repeat_same_movement(self, travel, ready):
        def move(backend, **kw):
            kw['report']['travel'] = {'reached_goal_area':False, 'legs':[
                {'failure':'fresh login position required'}]}
        travel.side_effect = move
        self.assertFalse(return_to_goal(Mock(), {}, [1,2,3], Mock()))
        self.assertEqual(travel.call_count, 1)

    def state(self, combat=False, hp=203, level=8):
        return {'self': {'health': hp, 'max_health': 203, 'in_combat': combat,
                         'ghost': False, 'level': level}}

    @patch('efficiency_session.resolve_combat_before_exit')
    def test_dw_login_recovers_then_returns_same_backend(self, recover):
        backend = Mock()
        backend.drain.side_effect = [self.state(True, 193), self.state(), self.state()]
        recover.return_value = {'combat_cleared': True, 'samples': [{'health':153}]}
        report = {}
        state = resume_ready(backend, report, Mock(), 'login unsafe departure', sleep=lambda _:None)
        self.assertEqual(state['self']['level'], 8)
        self.assertTrue(report['recoveries'][0]['resumed'])
        backend.close.assert_not_called()
        backend.execute.assert_not_called()
        self.assertEqual(recover.call_args_list[0].kwargs['passive_seconds'], 0)

    @patch('efficiency_session.resolve_combat_before_exit')
    def test_unknown_not_accepted_as_safe(self, recover):
        backend = Mock()
        backend.drain.side_effect = [self.state(None), self.state(), self.state()]
        recover.side_effect = [{'combat_cleared':False}, {'combat_cleared':True}]
        resume_ready(backend, {}, Mock(), 'unknown', sleep=lambda _:None)
        self.assertEqual(recover.call_count, 2)

    def test_nine_is_stop_before_dispatch(self):
        self.assertFalse(goal_reached(self.state(level=8), 9))
        self.assertTrue(goal_reached(self.state(level=9), 9))

    def test_death_requires_separate_recovery(self):
        backend = Mock()
        backend.drain.return_value = self.state(hp=0)
        with self.assertRaises(RuntimeError):
            resume_ready(backend, {}, Mock(), 'dead')
        backend.close.assert_not_called()
