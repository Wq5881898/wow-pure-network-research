import base64
import struct
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from courier_route import quest_step, matched_reward, courier_defender
from route_metrics import RouteMetrics


class CourierTests(unittest.TestCase):
    def test_er_single_low_level_attacker_handoff_only(self):
        b=Mock(self_guid='9')
        target={'guid':'42','type_id':3,'entry':3125,'level':6,'health':102}
        state={'self':{'health':237,'max_health':237,'ghost':False},
               'visible_objects':[target],'event_log':[{'kind':'attack_start',
               'attack':{'attacker_guid':'42','target_guid':'9'}}]}
        self.assertTrue(courier_defender(b,state))
        state['self']['health']=183
        self.assertTrue(courier_defender(b,state))
        state['self']['health']=150
        self.assertFalse(courier_defender(b,state))
    def test_reward_matching_ignores_old_and_wrong_quest(self):
        event=lambda seq,q:{'sequence':seq,'opcode':0x191,
                            'payload_base64':base64.b64encode(struct.pack('<I',q)).decode()}
        self.assertFalse(matched_reward({'event_log':[event(10,840),event(12,842)]},10,840))
        self.assertTrue(matched_reward({'event_log':[event(12,840)]},10,840))

    @patch('courier_route.nearby_giver', return_value='123')
    def test_turnin_requires_matched_offer_then_single_reward(self, giver):
        b=Mock(cursor=10)
        b.observe.side_effect=[SimpleNamespace(quest_log=[{'quest':840}]),SimpleNamespace(quest_log=[])]
        encode=lambda raw:base64.b64encode(raw).decode()
        offer={'event_log':[{'sequence':11,'opcode':0x18d,
                            'payload_base64':encode(struct.pack('<QI',123,840))}]}
        reward={'event_log':[{'sequence':12,'opcode':0x191,
                             'payload_base64':encode(struct.pack('<I',840))}]}
        b.drain.side_effect=[offer,reward]
        record={}
        quest_step(b,{'quest':840,'kind':'turn_in','npc_entry':3337},record,Mock())
        self.assertEqual(record['status'],'reward_confirmed')
        self.assertEqual([call.args[0] for call in b.rpc.call_args_list],
                         ['bridge.complete_quest','bridge.reward_quest'])

    def test_unknown_turnin_not_automatically_resubmitted(self):
        b=Mock()
        b.observe.return_value=SimpleNamespace(quest_log=[])
        with self.assertRaises(RuntimeError):
            quest_step(b,{'quest':840,'kind':'turn_in'}, {},Mock())
        b.rpc.assert_not_called()

    @patch('courier_route.nearby_giver', return_value='123')
    @patch('courier_route.time.sleep')
    def test_eu_request_items_requires_request_reward_once(self, sleep, giver):
        b=Mock(cursor=10)
        b.observe.side_effect=[SimpleNamespace(quest_log=[{'quest':840}]),SimpleNamespace(quest_log=[])]
        event=lambda seq,op,raw:{'sequence':seq,'opcode':op,
                                'payload_base64':base64.b64encode(raw).decode()}
        items=event(11,0x18b,struct.pack('<QI',123,840))
        offer=event(12,0x18d,struct.pack('<QI',123,840))
        done=event(13,0x191,struct.pack('<I',840))
        b.drain.side_effect=[{'event_log':[items]}, {'event_log':[items,offer]}, {'event_log':[done]}]
        quest_step(b,{'kind':'turn_in','quest':840,'npc_entry':3337},{},Mock())
        self.assertEqual([c.args[0] for c in b.rpc.call_args_list],
                         ['bridge.complete_quest','bridge.request_reward','bridge.reward_quest'])

    def test_metrics_level_crossing_and_disconnect_gap(self):
        clock=Mock(side_effect=[0,0,60,300])
        m=RouteMetrics(clock)
        m.observe({'level':10,'xp':7500,'next_xp':7600})
        value=m.observe({'level':11,'xp':20,'next_xp':8800})
        self.assertEqual(value['earned_xp_observed'],120)
        value=m.observe({'level':11,'xp':120,'next_xp':8800})
        self.assertEqual(value['earned_xp_observed'],220)
        self.assertEqual(value['window_active_seconds'],60)
        self.assertEqual(value['wall_seconds'],300)

    def test_movement_batches_wider_stride_reduces_flat_pauses(self):
        from agent_wow_travel import movement_batches
        pts = [{'x': float(i * 2), 'y': 0.0, 'z': 10.0} for i in range(1, 12)]
        self.assertGreaterEqual(len(list(movement_batches(pts, [0.0, 0.0, 10.0], distance=7.0))), 3)
        self.assertEqual(len(list(movement_batches(pts, [0.0, 0.0, 10.0], distance=24.0))), 1)

    @patch('courier_route.nearby_giver', return_value='123')
    @patch('courier_route.free_backpack_slots', return_value=0)
    def test_turnin_blocks_immediately_when_backpack_is_full(self, free_slots, giver):
        b = Mock(cursor=10, self_guid='11', state={'self': {'guid': '11'}})
        b.observe.return_value = SimpleNamespace(quest_log=[{'quest': 788}])
        rec = {}
        with self.assertRaisesRegex(RuntimeError, 'insufficient_bag_slots_before_turn_in'):
            quest_step(b, {'kind': 'turn_in', 'quest': 788, 'npc_entry': 3143}, rec, Mock())
        self.assertEqual(rec.get('free_backpack_slots'), 0)
        b.rpc.assert_not_called()


if __name__=='__main__':unittest.main()
