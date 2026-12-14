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

    def test_walk_regen_returns_ready_immediately_above_eat_threshold_zero_dead_zone(self):
        t = [100.0]
        # 1550 / 2131 = 72.7% (>= 72% eat line, < 75% search line) -> MUST return True immediately (0s dead wait)
        st = _make_state(
            class_id=1, level=38, hp=1550, max_hp=2131,
            bag_items=[{'guid': 2001, 'entry': 4599, 'count': 20, 'slot': 23}],
        )
        b = FakeBackend(st)
        ctrl = cons.ConsumablesController(
            b, self_guid='9',
            config={'enabled': True, 'eat_below_hp_ratio': 0.72, 'stop_hp_ratio': 0.82, 'min_missing_hp_for_food': 120},
            catalog=SAMPLE_CATALOG,
            clock=lambda: t[0],
            sleep=lambda s: t.__setitem__(0, t[0] + s),
        )
        sess = ctrl.new_recovery_session(target_hp_ratio=0.75, allow_walk_regen=True)
        self.assertTrue(sess.tick(st, [0, 0, 0]))
        self.assertEqual(b.rpcs, [])
        self.assertEqual(ctrl.stats['eats_dispatched'], 0)

    def test_below_eat_threshold_eats_without_120hp_dead_zone_and_stops_at_stop_hp_ratio(self):
        t = [100.0]
        # 1520 / 2131 = 71.3% (< 72% eat line), missing to 75% (1599) is only 79 (< 120!)
        # Previously blocked by missing_hp >= 120! Now must eat immediately and stop at stop_hp_ratio (0.82 = 1747.4).
        st = _make_state(
            class_id=1, level=38, hp=1520, max_hp=2131,
            bag_items=[{'guid': 2001, 'entry': 4599, 'count': 20, 'slot': 23}],
        )
        b = FakeBackend(st)
        ctrl = cons.ConsumablesController(
            b, self_guid='9',
            config={'enabled': True, 'eat_below_hp_ratio': 0.72, 'stop_hp_ratio': 0.82, 'min_missing_hp_for_food': 120},
            catalog=SAMPLE_CATALOG,
            clock=lambda: t[0],
            sleep=lambda s: t.__setitem__(0, t[0] + s),
        )
        sess = ctrl.new_recovery_session(target_hp_ratio=0.75, allow_walk_regen=True)
        # Tick 1: dispatches food immediately despite missing_to_75% < 120
        self.assertFalse(sess.tick(st, [0, 0, 0]))
        self.assertEqual(len(b.rpcs), 1)
        self.assertEqual(b.rpcs[0][0], 'bridge.use_food')
        # Aura confirms
        st['self']['stand_state'] = 1
        st['event_log'].append({'sequence': 30, 'opcode': 0x495, 'payload_base64': _aura_packet(9, 1, 1129, 30000)})
        t[0] += 0.2
        self.assertFalse(sess.tick(st, [0, 0, 0]))
        self.assertEqual(ctrl.stats['eats_confirmed'], 1)
        # At 75.1% (1600): still actively eating toward stop_hp_ratio (82% = 1747.4)
        st['self']['health'] = 1600
        t[0] += 2.0
        self.assertFalse(sess.tick(st, [0, 0, 0]))
        # At 82.1% (1750): immediately stands up via bridge.stop_food and returns True!
        st['self']['health'] = 1750
        st['self']['stand_state'] = 0
        st['event_log'].append({'sequence': 31, 'opcode': 0x495, 'payload_base64': _aura_packet(9, 1, 0, 0)})
        t[0] += 3.0
        self.assertTrue(sess.tick(st, [0, 0, 0]))
        self.assertEqual(b.rpcs[-1][0], 'bridge.stop_food')
        self.assertEqual(ctrl.stats['early_stands_reached_target'], 1)

    def test_walk_regen_mana_class_no_dead_zone_and_independent_hp_mana_hysteresis(self):
        t = [100.0]
        # Mage at 80% HP (>=72%) and 70% Mana (>=65%): immediate ready with 0 RPCs
        st = _make_state(
            class_id=8, level=38, hp=1120, max_hp=1400, mana=1400, max_mana=2000,
            bag_items=[
                {'guid': 3001, 'entry': 4599, 'count': 10, 'slot': 23},
                {'guid': 3002, 'entry': 1645, 'count': 10, 'slot': 24},
            ],
        )
        b = FakeBackend(st)
        ctrl = cons.ConsumablesController(
            b, self_guid='9',
            config={'enabled': True, 'eat_below_hp_ratio': 0.72, 'stop_hp_ratio': 0.82, 'drink_below_mana_ratio': 0.65, 'stop_mana_ratio': 0.85},
            catalog=SAMPLE_CATALOG,
            clock=lambda: t[0],
            sleep=lambda s: t.__setitem__(0, t[0] + s),
        )
        sess_ok = ctrl.new_recovery_session(target_hp_ratio=0.75, allow_walk_regen=True)
        self.assertTrue(sess_ok.tick(st, [0, 0, 0]))
        self.assertEqual(b.rpcs, [])

        # Mage at 60% HP (<72%) and 70% Mana (>=65%): eats food to 82% HP and stands up WITHOUT waiting for 85% mana!
        st['self']['health'] = 840
        sess_hp = ctrl.new_recovery_session(target_hp_ratio=0.75, allow_walk_regen=True)
        self.assertFalse(sess_hp.tick(st, [0, 0, 0]))
        self.assertEqual(b.rpcs[-1][1]['entry'], 4599)
        st['self']['stand_state'] = 1
        st['event_log'].append({'sequence': 40, 'opcode': 0x495, 'payload_base64': _aura_packet(9, 1, 1129, 30000)})
        t[0] += 0.2
        self.assertFalse(sess_hp.tick(st, [0, 0, 0]))
        st['self']['health'] = 1150  # 82.1%
        st['self']['stand_state'] = 0
        st['event_log'].append({'sequence': 41, 'opcode': 0x495, 'payload_base64': _aura_packet(9, 1, 0, 0)})
        t[0] += 4.0
        self.assertTrue(sess_hp.tick(st, [0, 0, 0]))
        self.assertEqual(b.rpcs[-1][0], 'bridge.stop_food')
        self.assertEqual(ctrl.stats['drinks_dispatched'], 0)

    def test_strict_prepull_keeps_target_ratio_and_anchor_keeps_min_missing_hp(self):
        t = [100.0]
        # Strict pre-pull (allow_walk_regen=False, target_hp_ratio=0.75):
        # At 72.7% (1550/2131): must NOT return True yet and must NOT waste food; returns True once >= 75% (1599).
        st = _make_state(
            class_id=1, level=38, hp=1550, max_hp=2131,
            bag_items=[{'guid': 2001, 'entry': 4599, 'count': 20, 'slot': 23}],
        )
        b = FakeBackend(st)
        ctrl = cons.ConsumablesController(
            b, self_guid='9',
            config={'enabled': True, 'eat_below_hp_ratio': 0.72, 'stop_hp_ratio': 0.82, 'min_missing_hp_for_food': 120},
            catalog=SAMPLE_CATALOG,
            clock=lambda: t[0],
            sleep=lambda s: t.__setitem__(0, t[0] + s),
        )
        sess = ctrl.new_recovery_session(target_hp_ratio=0.75, allow_walk_regen=False)
        self.assertFalse(sess.tick(st, [0, 0, 0]))
        self.assertEqual(b.rpcs, [])
        st['self']['health'] = 1600
        self.assertTrue(sess.tick(st, [0, 0, 0]))
        self.assertEqual(b.rpcs, [])

        # Anchor settle (target_hp_ratio=1.0) with 41 HP scratch (< 120): must NOT waste food
        st['self']['health'] = 2090
        sess_anchor = ctrl.new_recovery_session(target_hp_ratio=1.0, allow_walk_regen=False)
        self.assertFalse(sess_anchor.tick(st, [0, 0, 0]))
        self.assertEqual(b.rpcs, [])

    def test_lv45_roasted_quail_preferred_and_4599_compatible_plus_field_exhaustion(self):
        cat = cons.load_consumables_catalog()
        self.assertIn(8952, cat)
        self.assertEqual(cat[8952]['required_level'], 45)
        self.assertIn(4599, cat)
        offers = [
            {'slot': 10, 'item': 4599, 'stock': -1, 'price': 1900, 'buy_count': 5, 'extended': 0},
            {'slot': 12, 'item': 8952, 'stock': -1, 'price': 3800, 'buy_count': 5, 'extended': 0},
        ]
        # Lv45+ honors explicit preferred_item_id=8952 (Roasted Quail); Lv44 falls back to 4599
        off46 = town._select_vendor_consumable_offer(
            offers, cat, want_kind='food', player_level=46, class_id=1, preferred_item_id=8952,
        )
        self.assertEqual(off46['item'], 8952)
        off44 = town._select_vendor_consumable_offer(
            offers, cat, want_kind='food', player_level=44, class_id=1, preferred_item_id=8952,
        )
        self.assertEqual(off44['item'], 4599)

        # Consumables controller prefers 8952 over 4599 at Lv46, and still eats 4599 when only 4599 is carried
        st_both = _make_state(
            class_id=1, level=46, hp=1400, max_hp=2561,
            bag_items=[
                {'guid': 3001, 'entry': 4599, 'count': 10, 'slot': 23},
                {'guid': 3002, 'entry': 8952, 'count': 20, 'slot': 24},
            ],
        )
        best = cons.select_best_consumable(st_both, '9', cat, want_kind='food')
        self.assertEqual(best['entry'], 8952)
        self.assertEqual(cons.count_usable_consumables(st_both, '9', cat, kind='food'), 30)

        st_4599 = _make_state(
            class_id=1, level=46, hp=1400, max_hp=2561,
            bag_items=[{'guid': 3001, 'entry': 4599, 'count': 5, 'slot': 23}],
        )
        self.assertEqual(cons.select_best_consumable(st_4599, '9', cat, want_kind='food')['entry'], 4599)

        # Field exhaustion triggers safe camp return when food reaches 0 after starting with food or getting kills
        cfg = cons.resolve_consumables_config({
            'enabled': True,
            'resupply': {'enabled': True, 'food_target_count': 100, 'field_return_food_count': 0},
        })
        st_empty = _make_state(class_id=1, level=46, hp=2500, max_hp=2561, bag_items=[])
        ret_yes, det_yes = cons.needs_field_consumables_return(st_empty, '9', cfg, cat, initial_food_count=16, kills=5, has_funds=True)
        self.assertTrue(ret_yes)
        self.assertEqual(det_yes['food_count'], 0)
        ret_nofunds, _ = cons.needs_field_consumables_return(st_empty, '9', cfg, cat, initial_food_count=16, kills=5, has_funds=False)
        self.assertFalse(ret_nofunds)
        ret_hasfood, _ = cons.needs_field_consumables_return(st_4599, '9', cfg, cat, initial_food_count=16, kills=5, has_funds=True)
        self.assertFalse(ret_hasfood)

    def test_buy_consumables_emergency_relaxes_bag_reserve_when_starving(self):
        import base64
        import json
        import struct
        cat = cons.load_consumables_catalog()
        # 16-slot backpack with 14 slots occupied -> only 2 free slots (< reserve_bag_slots=4!)
        occupied = [{'guid': 5000 + i, 'entry': 6948, 'count': 1, 'slot': 23 + i} for i in range(14)]
        st = _make_state(class_id=1, level=46, hp=2561, max_hp=2561, bag_items=occupied)
        # Set coinage = 500000 copper in player fields
        st['event_log'].append({'sequence': 2, 'kind': 1, 'guid': '9', 'fields': {'1170': 500000}})
        st['self']['in_combat'] = False
        st['self']['ghost'] = False
        st['transport_poll'] = {'caught_up': True}
        st['errors'] = []

        t = [100.0]
        seq = [10]
        vendor_guid = '17379391000000003621'

        class BuyFakeBackend:
            def __init__(self, state):
                self.state = state
                self.cursor = 10
                self.buys = 0

            def drain(self):
                return self.state

            def rpc(self, method, params):
                if method == 'bridge.buy_item':
                    self.buys += 1
                    seq[0] += 1
                    self.cursor = seq[0]
                    # Deduct 3800 copper and add 5x 8952 into slot 37 (first buy) then stack up to 20
                    money_ev = next(e for e in reversed(self.state['event_log']) if e.get('guid') == '9' and '1170' in (e.get('fields') or {}))
                    new_money = money_ev['fields']['1170'] - 3800
                    self.state['event_log'].append({'sequence': seq[0], 'kind': 1, 'guid': '9', 'fields': {'1170': new_money}})
                    pkt = struct.pack('<QIiI', int(vendor_guid), int(params['vendorSlot']), -1, 1)
                    self.state['event_log'].append({'sequence': seq[0], 'opcode': 0x1A4, 'payload_base64': base64.b64encode(pkt).decode('ascii')})
                    existing = next((o for o in self.state['visible_objects'] if o.get('entry') == 8952), None)
                    if existing is None:
                        item_guid = 99001
                        self.state['event_log'].append({'sequence': seq[0], 'kind': 1, 'guid': '9', 'fields': {str(324 + 2 * 37): item_guid & 0xFFFFFFFF, str(324 + 2 * 37 + 1): item_guid >> 32}})
                        self.state['visible_objects'].append({'guid': str(item_guid), 'type_id': 1, 'owner_guid': '9', 'entry': 8952, 'stack_count': 5, 'stack_transmitted': True})
                    else:
                        existing['stack_count'] += 5
                    return {'result': {}}
                return {'result': {}}

        b = BuyFakeBackend(st)
        cfg = cons.resolve_consumables_config({
            'enabled': True,
            'resupply': {'enabled': True, 'food_target_count': 100, 'reserve_bag_slots': 4, 'emergency_food_count': 20},
        })
        offers = [{'slot': 12, 'item': 8952, 'stock': -1, 'price': 3800, 'buy_count': 5, 'extended': 0}]
        rep = {'copper_spent': 0, 'purchases': []}
        warn = town._buy_consumables_from_vendor(
            b, vendor_guid, offers,
            self_guid='9', consumables_cfg=cfg, catalog=cat, report=rep,
            save_fn=lambda: None,
            clock=lambda: t[0], sleep=lambda s: t.__setitem__(0, t[0] + s),
            preferred_food_item_id=8952,
        )
        # Bought 4x5 = 20 emergency Roasted Quail into 1 stack (despite free_slots=2 <= reserve=4), then stopped at reserve!
        self.assertEqual(b.buys, 4)
        self.assertEqual(cons.count_usable_consumables(st, '9', cat, kind='food'), 20)
        self.assertEqual(warn, 'buy_bag_reserve_reached')

        # Verify 44_48_azshara_valormok.json disables respect_quests, sets Kurll food_item_id=8952, and sets aggressive_leveling_full
        az = json.loads((ROOT / 'data/stages/44_48_azshara_valormok.json').read_text(encoding='utf-8'))
        self.assertFalse(az['town_service']['respect_quests'])
        self.assertEqual(az['town_service']['supply_vendor']['food_item_id'], 8952)
        self.assertEqual(az['town_service']['sell_profile'], 'aggressive_leveling_full')

    def test_emergency_healing_potion_at_5_percent_hp_selects_highest_and_respects_cd(self):
        t = [100.0]
        pot_cat = {
            1710: {'entry': 1710, 'name': 'Greater Healing Potion', 'required_level': 21, 'item_level': 31, 'spell_id': 2024, 'min_heal': 455, 'max_heal': 585},
            3928: {'entry': 3928, 'name': 'Superior Healing Potion', 'required_level': 35, 'item_level': 45, 'spell_id': 4042, 'min_heal': 700, 'max_heal': 900},
            13446: {'entry': 13446, 'name': 'Major Healing Potion', 'required_level': 45, 'item_level': 55, 'spell_id': 17534, 'min_heal': 1050, 'max_heal': 1750},
        }
        st = _make_state(
            class_id=1, level=46, hp=160, max_hp=2561,  # 6.2% HP -> above 5% threshold
            bag_items=[
                {'guid': 6001, 'entry': 3928, 'count': 5, 'slot': 23},
                {'guid': 6002, 'entry': 13446, 'count': 2, 'slot': 24},
            ],
        )
        b = FakeBackend(st)
        ctrl = cons.ConsumablesController(
            b, self_guid='9',
            config={'enabled': True, 'emergency_potion_hp_ratio': 0.05},
            catalog=SAMPLE_CATALOG,
            healing_potions_catalog=pot_cat,
            clock=lambda: t[0],
            sleep=lambda s: t.__setitem__(0, t[0] + s),
        )
        # Above 5% -> does NOT drink
        self.assertIsNone(ctrl.maybe_use_emergency_potion(st))
        self.assertEqual(b.rpcs, [])

        # Drop to 120 / 2561 (4.69% <= 5%) -> drinks highest-tier usable potion (13446 Major Healing Potion)
        st['self']['health'] = 120
        ev = ctrl.maybe_use_emergency_potion(st, reason='combat_refresh')
        self.assertIsNotNone(ev)
        self.assertTrue(ev['dispatched'])
        self.assertEqual(ev['entry'], 13446)
        self.assertEqual(len(b.rpcs), 1)
        self.assertEqual(b.rpcs[0][0], 'bridge.use_food')
        self.assertEqual(b.rpcs[0][1]['entry'], 13446)
        self.assertEqual(ctrl.stats['potions_dispatched'], 1)

        # Immediately calling again within 62s cooldown -> suppressed
        t[0] += 10.0
        self.assertIsNone(ctrl.maybe_use_emergency_potion(st))
        self.assertEqual(len(b.rpcs), 1)

        # Dead (hp=0) even after cooldown -> never drinks
        t[0] += 65.0
        st['self']['health'] = 0
        self.assertIsNone(ctrl.maybe_use_emergency_potion(st))
        self.assertEqual(len(b.rpcs), 1)


if __name__ == '__main__':
    unittest.main()
