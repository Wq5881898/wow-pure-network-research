import base64
from dataclasses import replace
import struct
import unittest
from unittest.mock import Mock

from agent_wow_food import FoodObservation, FoodRecovery, choose_food


class FoodTests(unittest.TestCase):
    def setUp(self):
        self.now = 10.
        self.backend = Mock(self_guid='9')
        self.food = FoodRecovery(self.backend, clock=lambda: self.now)
        self.obs = FoodObservation(10., 'test', True, True, True, True)
        self.state = {'session_id': 'test',
                      'self': {'health': 49, 'max_health': 100, 'level': 16,
                               'ghost': False, 'in_combat': False},
                      'visible_objects': [{'guid': '100', 'type_id': 1, 'entry': 3770,
                                           'owner_guid': '9', 'stack_count': 3,
                                           'stack_transmitted': True}],
                      'event_log': [{'sequence': 1, 'kind': 2, 'guid': '9',
                                     'fields': {'370': 100, '371': 0}}]}

    def tick(self):
        return self.food.tick(self.state, replace(self.obs, observed_at=self.now))

    def aura(self, spell=435, opcode=0x495, sequence=2, slot=1):
        raw = b'\x01\x09'
        if spell is not None:
            raw += struct.pack('<BI', slot, spell)
            if spell:
                raw += struct.pack('<BBBII', 0x28, 16, 1, 24000, 24000)
        self.state['event_log'].append(dict(sequence=sequence, opcode=opcode,
                                            payload_base64=base64.b64encode(raw).decode()))

    def test_strict_half_and_unknown_gates(self):
        for key, value in [('health', 50), ('health', 0), ('health', float('nan')),
                           ('max_health', 0), ('ghost', None), ('ghost', True),
                           ('in_combat', None), ('level', 0)]:
            old = self.state['self'][key]
            self.state['self'][key] = value
            self.assertEqual(self.tick()['status'], 'normal_rest')
            self.state['self'][key] = old
        for obs in [replace(self.obs, observed_at=8), replace(self.obs, observed_at=11),
                    replace(self.obs, complete=False), replace(self.obs, stationary=False),
                    replace(self.obs, alive_non_ghost_verified=False),
                    replace(self.obs, food_aura_absent_verified=False),
                    replace(self.obs, session_id='other')]:
            self.food.tick(self.state, obs)
        self.backend.rpc.assert_not_called()

    def test_real_backpack_and_bag_position(self):
        self.assertEqual(choose_food(self.state, '9')['slot'], 23)
        self.state['event_log'][0]['fields'] = {'362': 200, '363': 0}
        self.state['event_log'].append({'sequence': 2, 'guid': '200', 'kind': 2,
                                       'fields': {'6': 9, '7': 0, '64': 6,
                                                  '70': 100, '71': 0}})
        item = choose_food(self.state, '9')
        self.assertEqual((item['bag'], item['slot']), (19, 2))
        self.state['event_log'].append({'sequence': 3, 'guid': '200', 'kind': 2, 'fields': {}})
        self.assertIsNone(choose_food(self.state, '9'))

    def test_reject_wrong_items_levels_unknown_count_owner_and_location(self):
        obj = self.state['visible_objects'][0]
        for key, value in [('entry', 4995), ('entry', 6948), ('entry', 118),
                           ('entry', 999999), ('owner_guid', '10'),
                           ('stack_count', 0), ('stack_transmitted', False), ('guid', '101')]:
            old = obj[key]; obj[key] = value
            self.assertIsNone(choose_food(self.state, '9'))
            obj[key] = old
        self.state['self']['level'] = 14
        self.assertIsNone(choose_food(self.state, '9'))
        self.state['self']['level'] = 16
        del self.state['event_log'][0]['fields']['371']
        self.assertIsNone(choose_food(self.state, '9'))

    def test_rpc_is_not_food_success_and_no_repeat(self):
        result = self.tick()
        self.assertFalse(result['eating_confirmed'])
        self.backend.rpc.assert_called_once_with('bridge.use_food',
            {'entry': 3770, 'bag': 255, 'slot': 23, 'itemGuid': '100', 'castCount': 1})
        for _ in range(20):
            self.tick()
        self.backend.rpc.assert_called_once()

    def test_separate_aura_hp_quantity_and_full_health(self):
        self.tick(); self.aura()
        result = self.tick()
        self.assertTrue(result['eating_confirmed'])
        self.assertFalse(result['hp_increased'])
        self.assertFalse(result['quantity_decreased'])
        self.state['self']['health'] = 60
        self.state['visible_objects'][0]['stack_count'] = 2
        result = self.tick()
        self.assertTrue(result['hp_increased'])
        self.assertTrue(result['quantity_decreased'])
        self.state['self']['health'] = 100
        self.assertEqual(self.tick()['status'], 'complete')
        self.backend.rpc.assert_called_with('bridge.stop_food', {})
        self.tick()
        self.assertEqual(self.backend.rpc.call_count, 2)

    def test_combat_interrupts_and_hands_off(self):
        self.tick(); self.aura(); self.tick()
        self.state['self']['in_combat'] = True
        self.assertEqual(self.tick()['status'], 'combat_recovery')
        self.backend.rpc.assert_called_with('bridge.stop_food', {})
        self.tick()
        self.assertEqual(self.backend.rpc.call_count, 2)

    def test_removal_replacement_and_empty_full_snapshot(self):
        for mode in ('remove', 'replace', 'all'):
            with self.subTest(mode=mode):
                self.setUp(); self.tick(); self.aura(); self.tick()
                self.aura(spell=None if mode == 'all' else (0 if mode == 'remove' else 6673),
                          opcode=0x496 if mode == 'all' else 0x495, sequence=3)
                self.assertEqual(self.tick()['reason'], 'aura_removed_or_expired')
                self.assertTrue(self.tick()['eating_confirmed'])  # historical evidence

    def test_expiry_stale_packets_do_not_extend_and_timeout(self):
        self.tick(); self.aura(); self.tick()
        self.now = 35
        self.assertEqual(self.tick()['reason'], 'aura_removed_or_expired')
        self.setUp(); self.tick(); self.now = 15
        self.assertEqual(self.tick()['reason'], 'food_unconfirmed')
        self.now = 100
        self.tick()
        self.assertEqual(self.backend.rpc.call_count, 2)
        self.setUp(); self.tick(); self.aura(); self.now = 38
        self.assertEqual(self.tick()['reason'], 'timeout')

    def test_no_food_is_normal_rest_and_transport_is_latched(self):
        self.state['visible_objects'] = []
        self.assertEqual(self.tick()['reason'], 'no_usable_food')
        self.backend.rpc.assert_not_called()
        self.setUp(); self.backend.rpc.side_effect = TimeoutError
        self.tick(); self.tick()
        self.backend.rpc.assert_called_once()
        self.assertEqual(self.food.course['rpc_error'], 'TimeoutError')

    def test_explicit_stop_and_malformed_aura(self):
        self.tick(); self.food.stop(); self.tick()
        self.assertEqual(self.backend.rpc.call_count, 2)
        self.setUp(); self.tick()
        self.state['event_log'].append({'sequence': 2, 'opcode': 0x495, 'payload_base64': 'AQ=='})
        self.assertEqual(self.tick()['reason'], 'unknown_aura')

    def test_session_change_never_sends_stop_into_new_session(self):
        self.tick()
        self.state['session_id'] = 'other'
        self.state['self']['in_combat'] = True
        self.assertEqual(self.tick()['reason'], 'session_changed')
        self.backend.rpc.assert_called_once()

    def test_local_dbc_health_food_not_potion_mechanism(self):
        from read_spell_dbc import SPELL, DBC, load_dbc, read_format
        from agent_wow_food import FOODS
        records, _ = load_dbc(SPELL, read_format('SpellEntryfmt'))
        spells = {r[0]: r for r in records}
        durations, _ = load_dbc(DBC/'SpellDuration.dbc', read_format('SpellDurationfmt'))
        durations = {r[0]: r[1] for r in durations}
        for spell, _, seconds in FOODS.values():
            r = spells[spell]
            self.assertEqual(r[71:74], (6, 0, 0))  # APPLY_AURA only
            self.assertEqual(r[95:98], (84, 0, 0))  # MOD_REGEN, not direct HEAL
            self.assertTrue(r[32] & 0x40000)  # requires seated
            self.assertTrue(r[4] & 0x10000000)  # NOT_IN_COMBAT_ONLY_PEACEFUL
            self.assertEqual(durations[r[40]], seconds*1000)


if __name__ == '__main__':
    unittest.main()
