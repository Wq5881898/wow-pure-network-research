"""Offline unit tests for scripts/learn_riding_mount_once.py and Orgrimmar/Razor Hill hub graphs.

Zero live sessions, zero DB queries, zero running process touches.
"""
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

from agent_wow_rectangle_return import return_chunks
from learn_riding_mount_once import (
    APPRENTICE_RIDING_SPELL,
    BIND_SPELL_ID,
    MOUNT_ITEM_TO_SPELL,
    bind_hearthstone_at_innkeeper,
    buy_and_learn_mount_at_vendor,
    compute_training_reserve,
    execute_hub_session,
    find_nearest_anchor,
    learn_riding_skill_at_trainer,
    plan_corridor_route,
    resolve_npc_anchor,
)
from use_hearthstone_once import OP_BINDPOINTUPDATE, OP_PLAYERBOUND


def _initial_spells_b64(spell_ids):
    buf = bytearray(struct.pack('<BH', 0, len(spell_ids)))
    for sid in spell_ids:
        buf.extend(struct.pack('<IH', int(sid), 0))
    return base64.b64encode(bytes(buf)).decode()


def _learned_spell_b64(spell_id):
    return base64.b64encode(struct.pack('<I', int(spell_id))).decode()


def _vendor_inventory_b64(vendor_guid, rows):
    buf = bytearray(struct.pack('<QB', int(vendor_guid), len(rows)))
    for slot, item, price in rows:
        buf.extend(struct.pack('<IIIiIIII', slot, item, 16208, -1, price, 0, 1, 0))
    return base64.b64encode(bytes(buf)).decode()


def _buy_item_ack_b64(vendor_guid, vendor_slot, count=1):
    return base64.b64encode(struct.pack('<QIiI', int(vendor_guid), int(vendor_slot), -1, int(count))).decode()


def _make_state(
    self_guid='14',
    *,
    money_copper=100000,
    pos=(1633.0, -4438.6, 15.76),
    known_spells=(),
    extra_objects=(),
    bag_items=(),
    extra_events=(),
):
    fields = {'1170': int(money_copper)}  # PLAYER_FIELD_COINAGE = 1170 (UpdateFields.h)
    visible = [
        {'guid': str(self_guid), 'type_id': 4, 'movement': {'position_xyzo': [*pos, 0.0]}},
    ]
    for idx, (iguid, entry) in enumerate(bag_items):
        slot_field = 370 + idx * 2  # backpack slot 23+idx
        fields[str(slot_field)] = int(iguid) & 0xFFFFFFFF
        fields[str(slot_field + 1)] = (int(iguid) >> 32) & 0xFFFFFFFF
        visible.append({'guid': str(iguid), 'entry': int(entry), 'owner_guid': str(self_guid)})
    visible.extend(extra_objects)
    events = [
        {'sequence': 1, 'kind': 3, 'guid': str(self_guid), 'fields': fields},
    ]
    if known_spells:
        events.append({
            'sequence': 2,
            'kind': 'training_raw',
            'opcode': 0x12A,
            'payload_base64': _initial_spells_b64(known_spells),
        })
    events.extend(extra_events)
    return {
        'login': {'map': 1, 'position_xyzo': [*pos, 0.0]},
        'self': {
            'guid': str(self_guid),
            'health': 800,
            'max_health': 800,
            'level': 20,
            'ghost': False,
            'in_combat': False,
            'mounted': False,
        },
        'visible_objects': visible,
        'event_log': events,
    }


class FakeClock:
    def __init__(self):
        self.now = 50.0

    def __call__(self):
        return self.now

    def sleep(self, dt):
        self.now += dt


class FakeHubBackend:
    def __init__(self, states, *, pos=(1700.46, -4378.4, 26.1503)):
        self.states = list(states)
        self.idx = 0
        self.cursor = 5
        self.rpc_calls = []
        self.submitted_position = list(pos)
        self.observed_position = list(pos)

    def drain(self):
        st = self.states[min(self.idx, len(self.states) - 1)]
        if self.idx < len(self.states) - 1:
            self.idx += 1
        return st

    def rpc(self, method, payload):
        self.rpc_calls.append((method, payload))
        return {}


class TestLearnRidingMountOnce(unittest.TestCase):
    def test_orgrimmar_and_razorhill_milestone_graphs_complete_and_connected(self):
        org = json.loads((ROOT / 'data/towns/orgrimmar_milestones.json').read_text(encoding='utf-8'))
        for req_npc in ('warrior_trainer', 'riding_trainer', 'mount_vendor', 'innkeeper', 'mailbox', 'inn_mailbox', 'vendor'):
            self.assertIn(req_npc, org['npcs'])
        self.assertEqual(org['npcs']['warrior_trainer']['entry'], 3353)
        self.assertEqual(org['npcs']['riding_trainer']['entry'], 4752)
        self.assertEqual(org['npcs']['mount_vendor']['entry'], 3362)
        self.assertEqual(org['npcs']['innkeeper']['entry'], 6929)
        for name, d in org['stand_distances_yd'].items():
            self.assertLessEqual(d, 4.5, f'Orgrimmar {name} stand distance too far: {d}')
        for cname, path in org['verified_corridors'].items():
            chunks = return_chunks([dict(zip('xyz', p)) for p in path], path[0], path[-1])
            self.assertGreaterEqual(len(chunks), 1, f'empty chunks for {cname}')

        # Verify full lv20 hub cycle routes cleanly from BOTH drag_entry and innkeeper_stand!
        for start_anchor in ('drag_entry', 'innkeeper_stand'):
            for goal_npc in ('innkeeper', 'inn_mailbox', 'warrior_trainer', 'riding_trainer', 'mount_vendor', 'mailbox', 'vendor'):
                goal_anchor = resolve_npc_anchor(org, goal_npc)
                route = plan_corridor_route(org, start_anchor, goal_anchor)
                if start_anchor != goal_anchor:
                    self.assertGreaterEqual(len(route), 1, f'no route {start_anchor} -> {goal_anchor}')

        # Verify Razor Hill innkeeper addition preserves all existing checks
        rh = json.loads((ROOT / 'data/towns/razorhill_milestones.json').read_text(encoding='utf-8'))
        self.assertEqual(rh['npcs']['innkeeper']['entry'], 6928)
        self.assertLessEqual(rh['stand_distances_yd']['innkeeper'], 4.5)
        for goal_anchor in ('innkeeper_stand', 'tarshaw_stand', 'mailbox_stand', 'wuark_stand'):
            route = plan_corridor_route(rh, 'rh_anchor', goal_anchor)
            self.assertGreaterEqual(len(route), 1)
            back = plan_corridor_route(rh, goal_anchor, 'rh_anchor')
            self.assertGreaterEqual(len(back), 1)

    def test_bind_hearthstone_at_innkeeper_verified(self):
        inn_guid = 0xF130001B11001235
        inn_obj = {'guid': str(inn_guid), 'entry': 6929}
        s0 = _make_state('14', extra_objects=[inn_obj])
        s1 = _make_state('14', extra_objects=[inn_obj], extra_events=[
            {'sequence': 6, 'opcode': OP_BINDPOINTUPDATE,
             'payload_base64': base64.b64encode(struct.pack('<fffII', 1633.0, -4438.6, 15.76, 1, 1637)).decode()},
            {'sequence': 7, 'opcode': OP_PLAYERBOUND,
             'payload_base64': base64.b64encode(struct.pack('<QI', inn_guid, 1637)).decode()},
            {'sequence': 8, 'opcode': 0x1B3,
             'payload_base64': base64.b64encode(struct.pack('<QI', inn_guid, BIND_SPELL_ID)).decode()},
        ])
        backend = FakeHubBackend([s0, s1])
        clock = FakeClock()
        res = bind_hearthstone_at_innkeeper(
            backend, '14', 6929, sleep_fn=clock.sleep, clock_fn=clock,
        )
        self.assertEqual(res['status'], 'bound_verified')
        self.assertEqual(res['bindpoint']['map_id'], 1)
        self.assertEqual(res['bindpoint']['area_id'], 1637)
        self.assertTrue(res['trainer_buy_3286_ack'])
        self.assertEqual(backend.rpc_calls, [('bridge.bind_innkeeper', {'guid': str(inn_guid)})])

    def test_learn_riding_skill_already_known_and_fresh_purchase(self):
        kildar_guid = 0xF130001290001245
        kildar_obj = {'guid': str(kildar_guid), 'entry': 4752}
        # Already known -> no RPCs
        s_known = _make_state('14', known_spells=[APPRENTICE_RIDING_SPELL], extra_objects=[kildar_obj])
        b_known = FakeHubBackend([s_known])
        res_known = learn_riding_skill_at_trainer(
            b_known, '14', 4752, report={'purchases': []}, save_fn=lambda: None,
        )
        self.assertEqual(res_known['status'], 'already_known')
        self.assertEqual(b_known.rpc_calls, [])

        # Fresh learn -> calls buy_spell_fn with 40000c spell 33388
        s_fresh = _make_state('14', money_copper=60000, extra_objects=[kildar_obj])
        b_fresh = FakeHubBackend([s_fresh, s_fresh])
        bought = []

        def fake_list(_b, guid):
            return {'guid': guid, 'spells': [{'spell': APPRENTICE_RIDING_SPELL, 'usable': 0, 'cost': 40000, 'required_level': 20}]}

        def fake_buy(_b, guid, row, **kw):
            bought.append((guid, row['spell'], row['cost']))

        res_fresh = learn_riding_skill_at_trainer(
            b_fresh, '14', 4752, reserve_copper=10000, report={'purchases': []}, save_fn=lambda: None,
            request_list_fn=fake_list, buy_spell_fn=fake_buy,
        )
        self.assertEqual(res_fresh['status'], 'learned_verified')
        self.assertEqual(bought, [(str(kildar_guid), APPRENTICE_RIDING_SPELL, 40000)])

    def test_buy_and_learn_mount_full_flow(self):
        ogu_guid = 0xF130000D22001D17
        ogu_obj = {'guid': str(ogu_guid), 'entry': 3362}
        wolf_item_guid = 880001
        s0 = _make_state('14', money_copper=25000, extra_objects=[ogu_obj])
        s_inv = _make_state('14', money_copper=25000, extra_objects=[ogu_obj], extra_events=[
            {'sequence': 6, 'opcode': 0x19F,
             'payload_base64': _vendor_inventory_b64(ogu_guid, [(1, 1132, 10000), (2, 5665, 10000)])},
        ])
        s_bought = _make_state('14', money_copper=15000, extra_objects=[ogu_obj], bag_items=[(wolf_item_guid, 1132)], extra_events=[
            {'sequence': 7, 'opcode': 0x1A4, 'payload_base64': _buy_item_ack_b64(ogu_guid, 1, 1)},
        ])
        s_learned = _make_state('14', money_copper=15000, extra_objects=[ogu_obj], bag_items=[], extra_events=[
            {'sequence': 8, 'kind': 'training_raw', 'opcode': 0x12B, 'payload_base64': _learned_spell_b64(580)},
        ])
        # drain calls: initial safe -> inv wait -> before_money safe -> buy confirm -> learn confirm
        backend = FakeHubBackend([s0, s_inv, s_inv, s_bought, s_learned])
        clock = FakeClock()
        res = buy_and_learn_mount_at_vendor(
            backend, '14', 3362, mount_item_entry=1132, sleep_fn=clock.sleep, clock_fn=clock,
        )
        self.assertEqual(res['status'], 'learned_verified')
        self.assertEqual(res['mount_spell'], MOUNT_ITEM_TO_SPELL[1132])
        self.assertTrue(res['consumed'])
        self.assertTrue(res['spell_learned'])
        self.assertEqual([c[0] for c in backend.rpc_calls], [
            'bridge.vendor_inventory', 'bridge.buy_item', 'bridge.use_food',
        ])
        self.assertEqual(backend.rpc_calls[1][1]['vendorSlot'], 1)
        self.assertEqual(backend.rpc_calls[2][1]['entry'], 1132)

    def test_compute_training_reserve_protects_riding_and_mount_gold(self):
        self.assertEqual(
            compute_training_reserve(base_reserve=50, will_learn_riding=True, will_buy_mount=True, known_spells=[]),
            50050,
        )
        self.assertEqual(
            compute_training_reserve(base_reserve=50, will_learn_riding=True, will_buy_mount=True, known_spells=[33388, 580]),
            50,
        )

    def test_execute_hub_session_all_lv20_orchestration_from_drag_entry(self):
        org = json.loads((ROOT / 'data/towns/orgrimmar_milestones.json').read_text(encoding='utf-8'))
        start_pos = org['anchors']['drag_entry']
        s0 = _make_state('14', money_copper=80000, pos=start_pos)
        backend = FakeHubBackend([s0], pos=start_pos)
        walked = []
        called_steps = []

        def fake_follow(_b, pts, **kw):
            walked.append(kw.get('phase'))
            return [[pts[0], pts[-1]]], pts[-1]

        def fake_bind(_b, _g, entry, **_kw):
            called_steps.append(('bind', entry))
            return {'status': 'bound_verified', 'innkeeper_entry': entry}

        def fake_mail(_b, _g, entry, **_kw):
            called_steps.append(('mail', entry))
            return {'status': 'mail_collected', 'mailbox_entry': entry}

        def fake_train(_b, _g, entry, **kw):
            called_steps.append(('train', entry, kw['reserve']))
            return {'trainer_entry': entry, 'purchased': [5308]}

        def fake_riding(_b, _g, entry, **kw):
            called_steps.append(('riding', entry, kw['riding_spell'], kw['reserve_copper']))
            return {'status': 'learned_verified', 'spell': kw['riding_spell']}

        def fake_mount(_b, _g, entry, **kw):
            called_steps.append(('mount', entry, kw['mount_item_entry']))
            return {'status': 'learned_verified', 'mount_item': kw['mount_item_entry']}

        rep = execute_hub_session(
            backend, org, char_guid='14',
            bind_innkeeper=True,
            collect_mail=True,
            allow_all_mail_subjects=True,
            train_warrior=True,
            max_level=20,
            learn_riding=True,
            buy_mount=True,
            return_to_inn=True,
            follow_fn=fake_follow,
            bind_fn=fake_bind,
            mail_fn=fake_mail,
            train_fn=fake_train,
            riding_fn=fake_riding,
            mount_fn=fake_mount,
        )
        self.assertEqual(rep['status'], 'hub_milestone_verified')
        self.assertEqual(rep['start_anchor'], 'drag_entry')
        self.assertEqual(rep['end_anchor'], 'innkeeper_stand')
        self.assertEqual(called_steps, [
            ('bind', 6929),
            ('mail', 195554),
            ('train', 3353, 50050),
            ('riding', 4752, 33388, 10050),
            ('mount', 3362, 1132),
        ])
        self.assertIn('hub_drag_entry_to_innkeeper', walked)
        self.assertIn('hub_riding_trainer_to_mount_vendor', walked)


if __name__ == '__main__':
    unittest.main()
