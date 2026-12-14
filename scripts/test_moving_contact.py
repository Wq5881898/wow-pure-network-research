import unittest
from unittest.mock import Mock, patch
from agent_wow_session import PureNetworkBackend
from agent_wow_combat_control import ongoing_melee_contact


class MovingContactTests(unittest.TestCase):
    def test_stationary_continuation_requires_unique_recent_hit_and_bounded_distance(self):
        state = {'self':{'in_combat':True}, 'visible_objects':[
            {'guid':'42','type_id':3,'health':210}], 'event_log':[
                {'kind':'attacker_state','attack':{'attacker_guid':'42','target_guid':'9'}}]}
        self.assertTrue(ongoing_melee_contact(state,'42','9',10000,5.014,{1:9900}))
        self.assertFalse(ongoing_melee_contact(state,'42','9',10000,7.01,{1:9900}))
        self.assertFalse(ongoing_melee_contact(state,'42','9',10000,5.014,{1:6000}))
        self.assertFalse(ongoing_melee_contact(state,'77','9',10000,5.014,{1:9900}))

    def backend(self):
        b = PureNetworkBackend('moving_contact_offline')
        b.target = {'guid':'42'}
        b.submitted_position = [0,0,0]
        b.state = {'self':{'in_combat':False}}
        b.drain = Mock(side_effect=lambda:b.state)
        b._refresh_target = Mock(side_effect=lambda:b.target)
        b.stream_now = Mock(return_value=1000)
        return b

    def test_navigation_delay_cannot_authorize_old_four_yard_measurement(self):
        b = self.backend()
        b._nav = Mock(return_value={'waypoints':[[4,0,0]]})
        b._do_approach = Mock(return_value={'reached':False})
        b._contact_gate = Mock(return_value={'ready':False})
        with patch('agent_wow_combat_control.estimated_position',side_effect=[
                ([4,0,0],None),([6.23,0,0],None),([6.23,0,0],None)]):
            result = b._close_distance({},attempts=1)
        self.assertNotIn('skipped',result)
        b._do_approach.assert_called_once()

    def test_accepted_approach_uses_fresh_contact_without_second_nav(self):
        b = self.backend()
        b._nav = Mock(return_value={'waypoints':[[10,0,0]]})
        b._do_approach = Mock(return_value={'reached':True})
        b._contact_gate = Mock(return_value={'ready':True,'contact':{'distance':3.5}})
        with patch('agent_wow_combat_control.estimated_position',return_value=([10,0,0],None)):
            result = b._close_distance({})
        self.assertTrue(result['reached'])
        b._nav.assert_called_once()
        self.assertEqual(result['distance'],3.5)

    def test_combat_started_during_nav_never_sends_approach(self):
        b = self.backend()
        def nav(*args):
            b.state['self']['in_combat'] = True
            return {'waypoints':[[4,0,0]]}
        b._nav = Mock(side_effect=nav)
        b._do_approach = Mock()
        b._contact_gate = Mock(return_value={'ready':False})
        with patch('agent_wow_combat_control.estimated_position',return_value=([4,0,0],None)):
            b._close_distance({})
        b._do_approach.assert_not_called()


if __name__ == '__main__':
    unittest.main()
