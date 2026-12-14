"""Unit tests for reusable post-kill auto-loot and town vendor sell/repair service."""
import base64
import json
import math
import struct
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

import agent_wow_town_service as town


def _guid_fields(index, guid_int):
    return {str(index): guid_int & 0xFFFFFFFF, str(index + 1): (guid_int >> 32) & 0xFFFFFFFF}


def _make_base_state(self_guid='9', money=620, in_combat=False, hp=486, max_hp=486, quest_log=None):
    g_int = int(self_guid)
    # Backpack slot 23: Hearthstone (6948), slot 24: gray Shed Lizard Skin (5128 x2)
    # Bag 19 (6 slots, owner_7 omitted as creation-zero!): slot 0: gray Long Tail Hair (5120 x3), slot 1: white tail (5470 x4), slot 2: green BoE (99999 x1)
    # Equipped slot 9: Light Chain Gloves (2403, 12/20 dur), slot 15: Bearded Axe (2025, 51/65 dur)
    hs_guid = (0x40000000 << 32) | 702
    skin_guid = (0x40000000 << 32) | 8001
    bag19_guid = (0x40000000 << 32) | 8867
    hair_guid = (0x40000000 << 32) | 8002
    tail_guid = (0x40000000 << 32) | 8003
    green_guid = (0x40000000 << 32) | 8004
    gloves_guid = (0x40000000 << 32) | 1493
    axe_guid = (0x40000000 << 32) | 1576

    me_fields = {'1170': money}
    me_fields.update(_guid_fields(324 + 2 * 9, gloves_guid))
    me_fields.update(_guid_fields(324 + 2 * 15, axe_guid))
    me_fields.update(_guid_fields(324 + 2 * 19, bag19_guid))
    me_fields.update(_guid_fields(324 + 2 * 23, hs_guid))
    me_fields.update(_guid_fields(324 + 2 * 24, skin_guid))

    bag_fields = {'6': g_int, '64': 6}  # owner high half '7' intentionally omitted (creation zero!)
    bag_fields.update(_guid_fields(66 + 2 * 0, hair_guid))
    bag_fields.update(_guid_fields(66 + 2 * 1, tail_guid))
    bag_fields.update(_guid_fields(66 + 2 * 2, green_guid))

    events = [
        {'sequence': 1, 'kind': 3, 'guid': self_guid, 'fields': me_fields},
        {'sequence': 2, 'kind': 2, 'guid': str(bag19_guid), 'fields': bag_fields},
        {'sequence': 3, 'kind': 2, 'guid': str(gloves_guid), 'fields': {'3': 2403, '60': 12, '61': 20}},
        {'sequence': 4, 'kind': 2, 'guid': str(axe_guid), 'fields': {'3': 2025, '60': 51, '61': 65}},
        {'sequence': 5, 'kind': 2, 'guid': str(hs_guid), 'fields': {'3': 6948, '14': 1}},
        {'sequence': 6, 'kind': 2, 'guid': str(skin_guid), 'fields': {'3': 5128, '14': 2}},
        {'sequence': 7, 'kind': 2, 'guid': str(hair_guid), 'fields': {'3': 5120, '14': 3}},
        {'sequence': 8, 'kind': 2, 'guid': str(tail_guid), 'fields': {'3': 5470, '14': 4}},
        {'sequence': 9, 'kind': 2, 'guid': str(green_guid), 'fields': {'3': 99999, '14': 1}},
    ]
    visible = [
        {'guid': str(hs_guid), 'type_id': 1, 'entry': 6948, 'owner_guid': self_guid, 'stack_count': 1, 'stack_transmitted': True},
        {'guid': str(skin_guid), 'type_id': 1, 'entry': 5128, 'owner_guid': self_guid, 'stack_count': 2, 'stack_transmitted': True},
        {'guid': str(hair_guid), 'type_id': 1, 'entry': 5120, 'owner_guid': self_guid, 'stack_count': 3, 'stack_transmitted': True},
        {'guid': str(tail_guid), 'type_id': 1, 'entry': 5470, 'owner_guid': self_guid, 'stack_count': 4, 'stack_transmitted': True},
        {'guid': str(green_guid), 'type_id': 1, 'entry': 99999, 'owner_guid': self_guid, 'stack_count': 1, 'stack_transmitted': True},
        {'guid': str(gloves_guid), 'type_id': 1, 'entry': 2403, 'owner_guid': self_guid, 'stack_count': 1, 'stack_transmitted': True},
        {'guid': str(axe_guid), 'type_id': 1, 'entry': 2025, 'owner_guid': self_guid, 'stack_count': 1, 'stack_transmitted': True},
    ]
    return {
        'self': {
            'guid': self_guid, 'level': 21, 'health': hp, 'max_health': max_hp,
            'ghost': False, 'in_combat': in_combat, 'quest_log': list(quest_log or []),
        },
        'transport_poll': {'caught_up': True},
        'errors': [],
        'visible_objects': visible,
        'event_log': events,
    }, {
        'hs': str(hs_guid), 'skin': str(skin_guid), 'bag19': str(bag19_guid),
        'hair': str(hair_guid), 'tail': str(tail_guid), 'green': str(green_guid),
        'gloves': str(gloves_guid), 'axe': str(axe_guid),
    }


class TownServiceTests(unittest.TestCase):
    def test_gray_price_catalog_safety(self):
        prices = town.load_gray_prices()
        self.assertGreater(len(prices), 1500)
        # Known Barrens South gray drops present
        for entry, expected in ((5119, 118), (5120, 193), (5125, 155), (5128, 202), (25703, 100)):
            self.assertEqual(prices.get(entry), expected)
        # Non-gray / essential items strictly excluded
        for excluded in (6948, 118, 159, 3770, 5470, 4895, 5086, 2025):
            self.assertNotIn(excluded, prices)

    def test_inventory_inspection_handles_bags_with_zero_high_owner_and_protects_non_gray(self):
        st, guids = _make_base_state(self_guid='42', money=1234)
        prices = town.load_gray_prices()
        self.assertEqual(town.read_coinage(st, '42'), 1234)

        eq = town.read_equipped_durability(st, '42')
        self.assertEqual(len(eq), 2)
        self.assertAlmostEqual(town.min_equipped_durability_ratio(eq), 0.60, places=3)

        slots, total = town.carried_item_slots(st, '42')
        self.assertEqual(total, 22)  # 16 backpack + 6 in bag 19
        carried_guids = {g for _, _, g in slots}
        self.assertIn(guids['skin'], carried_guids)
        self.assertIn(guids['hair'], carried_guids)
        self.assertNotIn(guids['gloves'], carried_guids)
        self.assertNotIn(guids['axe'], carried_guids)

        # Without quests: gray + extra_sell_prices(5470) matched; Hearthstone & green 99999 untouched
        sellables = town.find_sellable_items(st, '42', prices, extra_prices={'5470': 28}, respect_quests=True)
        self.assertEqual({x['entry'] for x in sellables}, {5128, 5120, 5470})

        # With active quest: extra_sell_prices(5470) skipped; pure Quality-0 grays still sellable
        st['self']['quest_log'].append({'slot': 0, 'quest': 888, 'state': 0, 'counters': [0, 0]})
        sellables_q = town.find_sellable_items(st, '42', prices, extra_prices={'5470': 28}, respect_quests=True)
        self.assertEqual({x['entry'] for x in sellables_q}, {5128, 5120})

    def test_loot_corpse_safe_empty_looted_bag_full_and_combat_interrupt(self):
        t = [100.0]
        clock = lambda: t[0]
        sleep = lambda dt: t.__setitem__(0, t[0] + dt)

        class FakeLootBackend:
            def __init__(self, state, on_rpc=None):
                self.state = state
                self.cursor = max((e.get('sequence', 0) for e in state['event_log']), default=10)
                self.calls = []
                self.on_rpc = on_rpc

            def drain(self):
                return self.state

            def rpc(self, method, params):
                self.calls.append((method, dict(params)))
                if self.on_rpc:
                    return self.on_rpc(self, method, params)
                return {'result': {}}

        # 1) Empty non-lootable corpse -> zero RPCs!
        st_empty, _ = _make_base_state()
        st_empty['visible_objects'].append({'guid': '9001', 'type_id': 3, 'health': 0, 'dynamic_flags_transmitted': True, 'lootable': False})
        b1 = FakeLootBackend(st_empty)
        r1 = town.loot_corpse_safe(b1, '9001', '9', clock=clock, sleep=sleep)
        self.assertEqual(r1['status'], 'empty_corpse')
        self.assertEqual(b1.calls, [])

        # 2) Successful loot with 2 items -> open, 2 takes, release
        st_ok, _ = _make_base_state()
        st_ok['visible_objects'].append({'guid': '9002', 'type_id': 3, 'health': 0, 'dynamic_flags_transmitted': True, 'lootable': True})
        def on_ok(bk, method, params):
            bk.cursor += 1
            if method == 'bridge.open_loot':
                bk.state['event_log'].append({
                    'sequence': bk.cursor, 'kind': 'loot', 'opcode': 0x160,
                    'loot': {'guid': '9002', 'loot_type': 1, 'money': 0, 'items': [
                        {'slot': 0, 'entry': 5128, 'count': 1},
                        {'slot': 1, 'entry': 5470, 'count': 2},
                    ]},
                })
            elif method == 'bridge.take_loot':
                sl = params['slot']
                en, cnt = (5128, 1) if sl == 0 else (5470, 2)
                bk.state['event_log'].append({'sequence': bk.cursor, 'kind': 'loot', 'opcode': 0x162, 'loot': {'slot_removed': sl}})
                bk.cursor += 1
                bk.state['event_log'].append({'sequence': bk.cursor, 'kind': 'loot', 'opcode': 0x166, 'loot': {'player_guid': '9', 'entry': en, 'count': cnt, 'inventory_count': cnt}})
            return {'result': {}}
        b2 = FakeLootBackend(st_ok, on_ok)
        r2 = town.loot_corpse_safe(b2, '9002', '9', clock=clock, sleep=sleep)
        self.assertEqual(r2['status'], 'looted')
        self.assertEqual(len(r2['items_taken']), 2)
        self.assertFalse(r2['bags_full'])
        self.assertEqual([m for m, _ in b2.calls], ['bridge.open_loot', 'bridge.take_loot', 'bridge.take_loot', 'bridge.release_loot'])

        # 3) Bag full (0x112 EQUIP_ERR_INVENTORY_FULL=50) -> stops looting cleanly, releases loot
        st_full, _ = _make_base_state()
        st_full['visible_objects'].append({'guid': '9003', 'type_id': 3, 'health': 0, 'dynamic_flags_transmitted': True, 'lootable': True})
        def on_full(bk, method, params):
            bk.cursor += 1
            if method == 'bridge.open_loot':
                bk.state['event_log'].append({
                    'sequence': bk.cursor, 'kind': 'loot', 'opcode': 0x160,
                    'loot': {'guid': '9003', 'loot_type': 1, 'money': 0, 'items': [{'slot': 0, 'entry': 5120, 'count': 1}]},
                })
            elif method == 'bridge.take_loot':
                bk.state['event_log'].append({'sequence': bk.cursor, 'kind': 'inventory_failure', 'opcode': 0x112, 'inventory_error_code': 50})
            return {'result': {}}
        b3 = FakeLootBackend(st_full, on_full)
        r3 = town.loot_corpse_safe(b3, '9003', '9', clock=clock, sleep=sleep)
        self.assertEqual(r3['status'], 'bags_full')
        self.assertTrue(r3['bags_full'])
        self.assertIn('bridge.release_loot', [m for m, _ in b3.calls])

        # 4) Combat starts while looting -> immediately interrupts & releases
        st_add, _ = _make_base_state()
        st_add['visible_objects'].append({'guid': '9004', 'type_id': 3, 'health': 0, 'dynamic_flags_transmitted': True, 'lootable': True})
        def on_add(bk, method, params):
            bk.cursor += 1
            if method == 'bridge.open_loot':
                bk.state['self']['in_combat'] = True
            return {'result': {}}
        b4 = FakeLootBackend(st_add, on_add)
        r4 = town.loot_corpse_safe(b4, '9004', '9', clock=clock, sleep=sleep)
        self.assertEqual(r4['status'], 'interrupted_combat')
        self.assertIn('bridge.release_loot', [m for m, _ in b4.calls])

    def test_run_town_service_sells_repairs_and_returns_and_handles_insufficient_funds(self):
        anchor = [-2445.0, -2060.0, 97.7301]
        mid = [-2410.0, -2010.0, 97.0]
        stand = [-2372.26, -1950.79, 96.2]
        v_pos = [-2374.26, -1948.79, 96.17]
        svc_cfg = {
            'vendor_entry': 10380,
            'vendor_name': 'Sanuye Runetotem',
            'stand_point': stand,
            'can_repair': True,
            'repair_below_ratio': 0.85,
            'sell_min_stacks': 1,
            'extra_sell_prices': {'5470': 28},
            'to_vendor': [anchor, mid, stand],
            'from_vendor': [stand, mid, anchor],
        }
        prices = town.load_gray_prices()

        def build_backend(money=620, repair_costs=None):
            st, guids = _make_base_state(self_guid='9', money=money)
            vendor_guid_int = 17379391020000010380
            st['visible_objects'].append({
                'guid': str(vendor_guid_int), 'type_id': 3, 'entry': 10380, 'health': 1000,
                'movement': {'position_xyzo': v_pos + [0.0]},
            })
            t = [500.0]
            costs = dict(repair_costs or {guids['gloves']: 120, guids['axe']: 250})

            class FakeTownBackend:
                def __init__(self):
                    self.state = st
                    self.cursor = 20
                    self.submitted_position = list(anchor)
                    self.position_context = None
                    self.calls = []
                    self.cur_money = money

                def drain(self):
                    return self.state

                def rpc(self, method, params):
                    self.calls.append((method, dict(params)))
                    self.cursor += 1
                    if method == 'bridge.follow_path':
                        dest = params['points'][-1]
                        t[0] += 4.0
                        return {'result': {'submittedPosition': [dest['x'], dest['y'], dest['z'], 0.0]}}
                    if method == 'bridge.vendor_inventory':
                        raw = struct.pack('<QB', vendor_guid_int, 0)
                        self.state['event_log'].append({
                            'sequence': self.cursor, 'kind': 'vendor', 'opcode': 0x19f,
                            'payload_base64': base64.b64encode(raw).decode(),
                        })
                        return {'result': {}}
                    if method == 'bridge.sell_item':
                        ig = params['itemGuid']
                        cnt = params['count']
                        obj = next(o for o in self.state['visible_objects'] if o['guid'] == ig)
                        unit_p = prices.get(obj['entry'], 28 if obj['entry'] == 5470 else 0)
                        self.cur_money += cnt * unit_p
                        # Clear item slot & destroy object & update coinage
                        self.state['event_log'].append({'sequence': self.cursor, 'kind': 4, 'guids': [ig]})
                        self.cursor += 1
                        clear_f = {'1170': self.cur_money}
                        if ig == guids['skin']:
                            clear_f.update({'372': 0, '373': 0})
                        self.state['event_log'].append({'sequence': self.cursor, 'kind': 0, 'guid': '9', 'fields': clear_f})
                        if ig in (guids['hair'], guids['tail']):
                            idx = 0 if ig == guids['hair'] else 1
                            self.cursor += 1
                            self.state['event_log'].append({'sequence': self.cursor, 'kind': 0, 'guid': guids['bag19'], 'fields': {str(66 + 2 * idx): 0, str(67 + 2 * idx): 0}})
                        return {'result': {}}
                    if method == 'bridge.repair_item':
                        ig = params['itemGuid']
                        cost = costs.get(ig, 100)
                        if self.cur_money >= cost:
                            self.cur_money -= cost
                            mx = 20 if ig == guids['gloves'] else 65
                            self.state['event_log'].append({'sequence': self.cursor, 'kind': 0, 'guid': ig, 'fields': {'60': mx}})
                            self.cursor += 1
                            self.state['event_log'].append({'sequence': self.cursor, 'kind': 0, 'guid': '9', 'fields': {'1170': self.cur_money}})
                        return {'result': {}}
                    return {'result': {}}

            return FakeTownBackend(), guids, t

        # 1) Happy path: sells 5128(x2=404) + 5120(x3=579) + 5470(x4=112) = +1095c, repairs gloves(120c) & axe(250c) = -370c, returns to anchor!
        bk, guids, t = build_backend(money=620)
        res = town.run_town_service(
            bk, svc_cfg, self_guid='9', anchor=anchor, gray_prices=prices,
            clock=lambda: t[0], sleep=lambda dt: t.__setitem__(0, t[0] + dt),
        )
        self.assertEqual(res['status'], 'completed')
        self.assertTrue(res['returned_to_anchor'])
        self.assertEqual(res['copper_earned'], 404 + 579 + 112)
        self.assertEqual(res['copper_spent'], 120 + 250)
        self.assertEqual(res['money_after'], 620 + 1095 - 370)
        self.assertEqual(res['durability_after'], 1.0)
        self.assertEqual(bk.submitted_position, anchor)
        # Gloves (0.60) repaired BEFORE axe (0.78)
        self.assertEqual([r['item_guid'] for r in res['repairs']], [guids['gloves'], guids['axe']])

        # 2) Insufficient repair funds: still returns cleanly to anchor without raising!
        bk2, guids2, t2 = build_backend(money=10, repair_costs={guids['gloves']: 999999, guids['axe']: 999999})
        res2 = town.run_town_service(
            bk2, svc_cfg, self_guid='9', anchor=anchor, gray_prices=prices,
            clock=lambda: t2[0], sleep=lambda dt: t2.__setitem__(0, t2[0] + dt),
        )
        self.assertEqual(res2['status'], 'completed_with_warnings')
        self.assertEqual(res2['repair_warning'], 'unconfirmed_or_insufficient_funds')
        self.assertTrue(res2['returned_to_anchor'])
        self.assertEqual(bk2.submitted_position, anchor)

    def test_sell_profiles_hard_protections_highest_potion_and_empty_bags(self):
        # Player 42 carries:
        # slot 23: 6948 Hearthstone (hard-protected)
        # slot 24: 5668 Mount (hard-protected)
        # slot 25: 937 Blue item (Quality>=3 hard-protected)
        # slot 26: 4306 Silk Cloth (white material)
        # slot 27: 10001 Green gear
        # slot 28: 10002 Green misc recipe
        # slot 29: 1710 Greater Healing Potion (lower tier)
        # slot 30: 3928 Superior Healing Potion (highest tier carried -> protected!)
        # slot 31: 4500 Empty unequipped 10-slot bag (type_id=2 -> sellable!)
        # slot 32: 4501 Non-empty unequipped bag (type_id=2, contains item -> NEVER sold!)
        # bag 19 (equipped): 4500 Equipped bag (NEVER sold!)
        me_fields = {'1170': 10000}
        slots_spec = [
            (23, 5001), (24, 5002), (25, 5003), (26, 5004), (27, 5005),
            (28, 5006), (29, 5007), (30, 5008), (31, 5009), (32, 5010),
            (33, 5011), (34, 5012),
        ]
        for s, g in slots_spec:
            me_fields[str(324 + 2 * s)] = g
            me_fields[str(324 + 2 * s + 1)] = 0
        # Equipped bag 19 = guid 5099
        me_fields[str(324 + 2 * 19)] = 5099
        me_fields[str(324 + 2 * 19 + 1)] = 0

        st = {
            'self': {'level': 46, 'quest_log': [{'quest': 1}]},
            'event_log': [
                {'kind': 2, 'guid': '42', 'fields': me_fields},
                {'kind': 2, 'guid': '5099', 'fields': {'6': 42, '7': 0, '64': 16}},
                {'kind': 2, 'guid': '5009', 'fields': {'6': 42, '7': 0, '64': 10}},  # empty unequipped bag
                {'kind': 2, 'guid': '5010', 'fields': {'6': 42, '7': 0, '64': 10, '66': 9999, '67': 0}},  # non-empty bag
            ],
            'visible_objects': [
                {'guid': '5001', 'type_id': 1, 'owner_guid': '42', 'entry': 6948, 'stack_count': 1, 'stack_transmitted': True},
                {'guid': '5002', 'type_id': 1, 'owner_guid': '42', 'entry': 5668, 'stack_count': 1, 'stack_transmitted': True},
                {'guid': '5003', 'type_id': 1, 'owner_guid': '42', 'entry': 937, 'stack_count': 1, 'stack_transmitted': True},
                {'guid': '5004', 'type_id': 1, 'owner_guid': '42', 'entry': 4306, 'stack_count': 20, 'stack_transmitted': True},
                {'guid': '5005', 'type_id': 1, 'owner_guid': '42', 'entry': 10001, 'stack_count': 1, 'stack_transmitted': True},
                {'guid': '5006', 'type_id': 1, 'owner_guid': '42', 'entry': 10002, 'stack_count': 1, 'stack_transmitted': True},
                {'guid': '5007', 'type_id': 1, 'owner_guid': '42', 'entry': 1710, 'stack_count': 3, 'stack_transmitted': True},
                {'guid': '5008', 'type_id': 1, 'owner_guid': '42', 'entry': 3928, 'stack_count': 5, 'stack_transmitted': True},
                {'guid': '5009', 'type_id': 2, 'owner_guid': '42', 'entry': 4500},
                {'guid': '5010', 'type_id': 2, 'owner_guid': '42', 'entry': 4501},
                {'guid': '5011', 'type_id': 1, 'owner_guid': '42', 'entry': 11285, 'stack_count': 200, 'stack_transmitted': True},
                {'guid': '5012', 'type_id': 1, 'owner_guid': '42', 'entry': 3030, 'stack_count': 200, 'stack_transmitted': True},
                {'guid': '5099', 'type_id': 2, 'owner_guid': '42', 'entry': 4500},
            ],
        }
        cat = {
            'protected_mounts': {5668},
            'protected_quest': set(),
            'protected_high_quality': {937},
            'protected_projectiles': {3030},
            'buckets': {
                'white_materials': {4306: 150},
                'white_gear': {},
                'unequipped_bags': {4500: 2500, 4501: 2500},
                'green_gear': {10001: 5000},
                'green_misc': {10002: 3000},
            },
        }
        pot_cat = {
            1710: {'entry': 1710, 'required_level': 21, 'item_level': 31, 'spell_id': 2024, 'max_heal': 585},
            3928: {'entry': 3928, 'required_level': 35, 'item_level': 45, 'spell_id': 4042, 'max_heal': 900},
        }

        # 1. aggressive_leveling: sells white_materials + green_gear + empty unequipped bag (4500), keeps green_misc (10002) & non-empty bag (4501)
        pol_agg = town.resolve_sell_policy({'sell_profile': 'aggressive_leveling'})
        items_agg = town.find_sellable_items(
            st, '42', {},
            sell_policy=pol_agg, vendor_sell_catalog=cat, healing_potions_catalog=pot_cat,
        )
        self.assertEqual({x['entry'] for x in items_agg}, {4306, 10001, 4500})
        self.assertEqual([x['guid'] for x in items_agg if x['entry'] == 4500], ['5009'])

        # 2. aggressive_leveling_full: also sells green_misc (10002), still NEVER sells 6948/5668/937/3928/5010/5099
        pol_full = town.resolve_sell_policy({'sell_profile': 'aggressive_leveling_full'})
        items_full = town.find_sellable_items(
            st, '42', {},
            explicit_sell_prices={6948: 1, 5668: 5000, 937: 9000, 3928: 250, 1710: 125, 11285: 1, 3030: 1},
            sell_policy=pol_full, vendor_sell_catalog=cat, healing_potions_catalog=pot_cat,
        )
        sold_entries = {x['entry'] for x in items_full}
        self.assertEqual(sold_entries, {4306, 10001, 10002, 4500, 1710})
        self.assertNotIn(6948, sold_entries)
        self.assertNotIn(5668, sold_entries)
        self.assertNotIn(937, sold_entries)
        self.assertNotIn(3928, sold_entries)  # highest carried healing potion protected!
        self.assertNotIn(4501, sold_entries)  # non-empty bag protected!


if __name__ == '__main__':
    unittest.main()
