"""Unit tests for class-aware consumables controller, bag selection, threat stand-up, and town resupply."""
import base64
import struct
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

import agent_wow_consumables as cons
import agent_wow_town_service as town
import agent_wow_worldstate as ws


def _pack_guid(g: int) -> bytes:
    mask = 0
    out = bytearray()
    for i in range(8):
        b = (g >> (8 * i)) & 0xFF
        if b:
            mask |= 1 << i
            out.append(b)
    return bytes([mask]) + bytes(out)


def _aura_packet(player_guid: int, slot: int, spell: int, duration_ms: int = 30000) -> str:
    data = bytearray(_pack_guid(player_guid))
    data.append(slot)
    data.extend(struct.pack('<I', spell))
    if spell:
        # flags=0x28 (no caster, has duration), level=35, stacks=0
        data.extend(bytes([0x28, 35, 0]))
        data.extend(struct.pack('<II', duration_ms, duration_ms))
    return base64.b64encode(bytes(data)).decode('ascii')


def _make_state(
    *,
    class_id=1,
    level=35,
    hp=1000,
    max_hp=1900,
    mana=0,
    max_mana=0,
    stand_state=0,
    in_combat=False,
    bag_items=(),
    extra_visible=(),
    event_log=(),
    coinage=500000,
):
    me_fields = {'1170': coinage}
    visible = []
    ev_log = [{'kind': 3, 'guid': '9', 'fields': me_fields}]
    for idx, it in enumerate(bag_items):
        slot = it.get('slot', 23 + idx)
        ig = int(it['guid'])
        me_fields[str(324 + 2 * slot)] = ig & 0xFFFFFFFF
        me_fields[str(324 + 2 * slot + 1)] = (ig >> 32) & 0xFFFFFFFF
        visible.append({
            'guid': str(ig),
            'type_id': 1,
            'entry': int(it['entry']),
            'owner_guid': '9',
            'stack_transmitted': True,
            'stack_count': int(it['count']),
        })
    visible.extend(extra_visible)
    ev_log.extend(event_log)
    bytes0 = (class_id & 0xFF) << 8
    return {
        'self': {
            'level': level,
            'health': hp,
            'max_health': max_hp,
            'powers': [mana, 0, 0, 0, 0, 0, 0],
            'max_powers': [max_mana, 0, 0, 0, 0, 0, 0],
            'mana': mana,
            'max_mana': max_mana,
            'class_id': class_id,
            'bytes0': bytes0,
            'bytes1': stand_state,
            'stand_state': stand_state,
            'in_combat': in_combat,
            'ghost': False,
            'quest_log': [],
        },
        'visible_objects': visible,
        'event_log': ev_log,
        'transport_poll': {'caught_up': True},
        'errors': [],
    }


SAMPLE_CATALOG = {
    3771: {'entry': 3771, 'name': 'Wild Hog Shank', 'kind': 'food', 'required_level': 25, 'item_level': 35, 'allowable_class': -1, 'spell_id': 1127, 'duration_s': 27.0, 'hp_per_sec': 32.4, 'mana_per_sec': 0.0, 'stackable': 20, 'buy_count': 5, 'buy_price': 1000},
    4599: {'entry': 4599, 'name': 'Cured Ham Steak', 'kind': 'food', 'required_level': 35, 'item_level': 45, 'allowable_class': -1, 'spell_id': 1129, 'duration_s': 30.0, 'hp_per_sec': 46.4, 'mana_per_sec': 0.0, 'stackable': 20, 'buy_count': 5, 'buy_price': 2000},
    8952: {'entry': 8952, 'name': 'Roasted Quail', 'kind': 'food', 'required_level': 45, 'item_level': 55, 'allowable_class': -1, 'spell_id': 1131, 'duration_s': 30.0, 'hp_per_sec': 71.6, 'mana_per_sec': 0.0, 'stackable': 20, 'buy_count': 5, 'buy_price': 4000},
    1645: {'entry': 1645, 'name': 'Moonberry Juice', 'kind': 'drink', 'required_level': 35, 'item_level': 45, 'allowable_class': -1, 'spell_id': 1135, 'duration_s': 30.0, 'hp_per_sec': 0.0, 'mana_per_sec': 66.4, 'stackable': 20, 'buy_count': 5, 'buy_price': 2000},
}


class FakeBackend:
    def __init__(self, state):
        self.state = state
        self.rpcs = []
        self.cursor = 100
        self.submitted_position = [-12357.88281, 155.56027, 4.30149]

    def drain(self):
        return self.state

    def rpc(self, method, params):
        self.rpcs.append((method, params))
        return {'jsonrpc': '2.0', 'id': 1, 'result': {}}


class ConsumablesTests(unittest.TestCase):
    def test_worldstate_summarize_exposes_stand_state_class_and_mana(self):
        obj = {
            'guid': '9',
            'type_id': 4,
            'fields': {
                '3': 0,
                '23': (8 << 8),  # Mage class_id=8, power_type=0
                '24': 1200,
                '25': 850,       # UNIT_FIELD_POWER1 (mana)
                '32': 1500,
                '33': 2000,      # UNIT_FIELD_MAXPOWER1
                '54': 35,
                '59': 0,
                '74': 1,         # UNIT_STAND_STATE_SIT
            },
        }
        s = ws.summarize(obj)
        self.assertEqual(s['class_id'], 8)
        self.assertEqual(s['mana'], 850)
        self.assertEqual(s['max_mana'], 2000)
        self.assertEqual(s['stand_state'], 1)

    def test_select_best_consumable_prefers_highest_level_and_smallest_partial_stack(self):
        st = _make_state(
            class_id=1, level=35,
            bag_items=[
                {'guid': 1001, 'entry': 3771, 'count': 5, 'slot': 23},   # Lv25
                {'guid': 1002, 'entry': 4599, 'count': 20, 'slot': 24},  # Lv35 full stack
                {'guid': 1003, 'entry': 4599, 'count': 4, 'slot': 25},   # Lv35 partial stack!
                {'guid': 1004, 'entry': 8952, 'count': 20, 'slot': 26},  # Lv45 too high!
            ],
        )
        best = cons.select_best_consumable(st, '9', SAMPLE_CATALOG, want_kind='food')
        self.assertIsNotNone(best)
        self.assertEqual(best['entry'], 4599)
        self.assertEqual(best['item_guid'], '1003')  # partial stack consumed first!
        self.assertEqual(best['count'], 4)

    def test_warrior_eats_once_confirms_aura_and_stands_immediately_at_target_hp(self):
        t = [100.0]
        st = _make_state(
            class_id=1, level=35, hp=1000, max_hp=1900,
            bag_items=[{'guid': 2001, 'entry': 4599, 'count': 20, 'slot': 23}],
        )
        b = FakeBackend(st)
        ctrl = cons.ConsumablesController(
            b, self_guid='9',
            config={'enabled': True, 'eat_below_hp_ratio': 0.72, 'min_missing_hp_for_food': 120},
            catalog=SAMPLE_CATALOG,
            hostile_entries={686, 1085},
            clock=lambda: t[0],
            sleep=lambda s: t.__setitem__(0, t[0] + s),
        )
        sess = ctrl.new_recovery_session(target_hp_ratio=0.75)
        # Tick 1: dispatches UseFood once
        done = sess.tick(st, [0, 0, 0])
        self.assertFalse(done)
        self.assertEqual(len(b.rpcs), 1)
        self.assertEqual(b.rpcs[0][0], 'bridge.use_food')
        self.assertEqual(b.rpcs[0][1]['entry'], 4599)
        # Tick 2 before aura arrives: MUST NOT spam a second UseFood!
        t[0] += 0.5
        self.assertFalse(sess.tick(st, [0, 0, 0]))
        self.assertEqual(len(b.rpcs), 1)
        # Aura 1129 + stand_state=SIT arrive
        st['self']['stand_state'] = 1
        st['event_log'].append({'sequence': 10, 'opcode': 0x495, 'payload_base64': _aura_packet(9, 1, 1129, 30000)})
        t[0] += 0.2
        self.assertFalse(sess.tick(st, [0, 0, 0]))
        self.assertEqual(ctrl.stats['eats_confirmed'], 1)
        self.assertEqual(sess.poll_interval(), 0.10)
        # HP reaches 75% (1425) -> immediately sends StopFood and returns True!
        st['self']['health'] = 1430
        st['self']['stand_state'] = 0
        st['event_log'].append({'sequence': 11, 'opcode': 0x495, 'payload_base64': _aura_packet(9, 1, 0, 0)})
        t[0] += 3.0
        self.assertTrue(sess.tick(st, [0, 0, 0]))
        self.assertEqual(b.rpcs[-1][0], 'bridge.stop_food')
        self.assertEqual(ctrl.stats['early_stands_reached_target'], 1)
        self.assertEqual(ctrl.stats['eats_dispatched'], 1)

    def test_mage_parallel_eat_and_drink_and_waits_for_both_hp_and_mana(self):
        t = [100.0]
        st = _make_state(
            class_id=8, level=35, hp=800, max_hp=1400, mana=600, max_mana=2000,
            bag_items=[
                {'guid': 3001, 'entry': 4599, 'count': 10, 'slot': 23},
                {'guid': 3002, 'entry': 1645, 'count': 10, 'slot': 24},
            ],
        )
        b = FakeBackend(st)
        ctrl = cons.ConsumablesController(
            b, self_guid='9',
            config={'enabled': True, 'eat_below_hp_ratio': 0.72, 'drink_below_mana_ratio': 0.65, 'stop_mana_ratio': 0.85},
            catalog=SAMPLE_CATALOG,
            clock=lambda: t[0],
            sleep=lambda s: t.__setitem__(0, t[0] + s),
        )
        sess = ctrl.new_recovery_session(target_hp_ratio=0.75)
        # First dispatches food
        self.assertFalse(sess.tick(st, [0, 0, 0]))
        self.assertEqual(b.rpcs[-1][1]['entry'], 4599)
        # Confirm food aura -> after 0.3s dispatches drink in parallel!
        st['self']['stand_state'] = 1
        st['event_log'].append({'sequence': 20, 'opcode': 0x495, 'payload_base64': _aura_packet(9, 1, 1129, 30000)})
        t[0] += 0.3
        self.assertFalse(sess.tick(st, [0, 0, 0]))
        self.assertEqual(b.rpcs[-1][1]['entry'], 1645)
        st['event_log'].append({'sequence': 21, 'opcode': 0x495, 'payload_base64': _aura_packet(9, 2, 1135, 30000)})
        t[0] += 0.2
        self.assertFalse(sess.tick(st, [0, 0, 0]))
        # HP hits 80% but Mana still 60% -> keeps drinking!
        st['self']['health'] = 1150
        st['self']['mana'] = 1200
        self.assertFalse(sess.tick(st, [0, 0, 0]))
        # Mana hits 85% (1700) -> immediately stands up and returns True!
        st['self']['mana'] = 1710
        st['self']['stand_state'] = 0
        st['event_log'].append({'sequence': 22, 'opcode': 0x495, 'payload_base64': _aura_packet(9, 1, 0, 0)})
        st['event_log'].append({'sequence': 23, 'opcode': 0x495, 'payload_base64': _aura_packet(9, 2, 0, 0)})
        self.assertTrue(sess.tick(st, [0, 0, 0]))
        self.assertEqual(b.rpcs[-1][0], 'bridge.stop_food')
        self.assertEqual(ctrl.stats['eats_confirmed'], 1)
        self.assertEqual(ctrl.stats['drinks_confirmed'], 1)

    def test_hostile_approaching_within_14yd_triggers_immediate_pre_combat_stand(self):
        t = [100.0]
        st = _make_state(
            class_id=1, level=35, hp=1000, max_hp=1900, stand_state=1,
            bag_items=[{'guid': 2001, 'entry': 4599, 'count': 20, 'slot': 23}],
            extra_visible=[{
                'guid': 'mob99', 'type_id': 3, 'entry': 686, 'level': 35, 'health': 1400,
                'movement': {'position_xyzo': [10.0, 0.0, 0.0, 0.0]},
            }],
        )
        b = FakeBackend(st)
        ctrl = cons.ConsumablesController(
            b, self_guid='9',
            config={'enabled': True, 'threat_stand_radius_yards': 14.0},
            catalog=SAMPLE_CATALOG,
            hostile_entries={686},
            clock=lambda: t[0],
        )
        sess = ctrl.new_recovery_session(target_hp_ratio=0.75)
        sess.seated_by_us = True
        threat = sess.check_pre_combat_threat(st, [0.0, 0.0, 0.0], allow_incoming=True)
        self.assertIsNotNone(threat)
        self.assertEqual(b.rpcs[-1][0], 'bridge.stop_food')
        self.assertEqual(ctrl.stats['emergency_stands_threat'], 1)
        self.assertFalse(sess.seated_by_us)

    def test_failed_cast_trips_circuit_breaker_and_prevents_stack_spam(self):
        t = [100.0]
        st = _make_state(
            class_id=1, level=35, hp=1000, max_hp=1900,
            bag_items=[{'guid': 2001, 'entry': 4599, 'count': 20, 'slot': 23}],
        )
        b = FakeBackend(st)
        ctrl = cons.ConsumablesController(
            b, self_guid='9',
            config={'enabled': True, 'aura_confirm_timeout_seconds': 3.0},
            catalog=SAMPLE_CATALOG,
            clock=lambda: t[0],
        )
        sess = ctrl.new_recovery_session(target_hp_ratio=0.75)
        sess.tick(st, [0, 0, 0])
        self.assertEqual(len(b.rpcs), 1)
        t[0] += 3.5
        sess.tick(st, [0, 0, 0])
        self.assertTrue(sess.latched_failed)
        self.assertEqual(ctrl.stats['confirm_failures'], 1)
        # Subsequent ticks MUST NOT retry UseFood
        t[0] += 5.0
        sess.tick(st, [0, 0, 0])
        self.assertEqual(len(b.rpcs), 1)

    def test_town_service_protects_hearthstone_and_food_while_selling_white_trash(self):
        st = _make_state(
            class_id=1, level=35,
            bag_items=[
                {'guid': 4001, 'entry': 6948, 'count': 1, 'slot': 23},   # Hearthstone -> protected!
                {'guid': 4002, 'entry': 4599, 'count': 20, 'slot': 24},  # Lv35 food -> protected!
                {'guid': 4003, 'entry': 12202, 'count': 20, 'slot': 25}, # Tiger Meat -> sellable!
            ],
        )
        items = town.find_sellable_items(
            st, '9', gray_prices={},
            white_trash_prices={12202: 87, 6948: 999, 4599: 500},
            protected_entries=set(SAMPLE_CATALOG.keys()),
            respect_quests=True,
        )
        self.assertEqual([i['entry'] for i in items], [12202])

    def test_vendor_offer_selection_picks_highest_usable_level(self):
        offers = [
            {'slot': 1, 'item': 3771, 'stock': -1, 'price': 1000, 'buy_count': 5, 'extended': 0},
            {'slot': 2, 'item': 4599, 'stock': -1, 'price': 2000, 'buy_count': 5, 'extended': 0},
            {'slot': 3, 'item': 8952, 'stock': -1, 'price': 4000, 'buy_count': 5, 'extended': 0},
            {'slot': 4, 'item': 1645, 'stock': -1, 'price': 2000, 'buy_count': 5, 'extended': 0},
        ]
        # Lv35 Warrior picks 4599 (Cured Ham Steak), NOT 8952 (Lv45)
        f35 = town._select_vendor_consumable_offer(offers, SAMPLE_CATALOG, want_kind='food', player_level=35, class_id=1)
        self.assertEqual(f35['item'], 4599)
        # Lv35 Mage picks 1645 (Moonberry Juice) for drink
        d35 = town._select_vendor_consumable_offer(offers, SAMPLE_CATALOG, want_kind='drink', player_level=35, class_id=8)
        self.assertEqual(d35['item'], 1645)

    def test_catalog_and_white_trash_files_exist_and_cover_stv_level_band(self):
        cat = cons.load_consumables_catalog()
        self.assertGreater(len(cat), 200)
        self.assertIn(4599, cat)
        self.assertEqual(cat[4599]['spell_id'], 1129)
        self.assertIn(1645, cat)
        self.assertEqual(cat[1645]['kind'], 'drink')
        wt = town.load_white_trash_prices()
        self.assertIn(12202, wt)
        self.assertNotIn(6948, wt)

    def test_resolve_consumables_config_preserves_nested_resupply(self):
        cfg = cons.resolve_consumables_config({
            'enabled': True,
            'resupply': {'enabled': True, 'food_target_count': 100, 'food_min_trigger_count': 25},
        })
        self.assertTrue(cfg['enabled'])
        self.assertTrue(cfg['resupply']['enabled'])
        self.assertEqual(cfg['resupply']['food_target_count'], 100)
        self.assertEqual(cfg['resupply']['food_min_trigger_count'], 25)
        self.assertEqual(cfg['resupply']['reserve_bag_slots'], 4)


if __name__ == '__main__':
    unittest.main()
