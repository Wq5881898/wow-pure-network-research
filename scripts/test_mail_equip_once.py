"""Unit & real-capture tests for scripts/mail_equip_once.py and data/towns/razorhill_milestones.json."""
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
from mail_equip_once import (
    decode_mail_list_result,
    decode_send_mail_result,
    filter_safe_mails,
    plan_equipment_slots,
    split_bag_and_gear_attachments,
)


class MailEquipOnceTests(unittest.TestCase):
    def test_decode_real_captured_mail_packets(self):
        captures = [
            'results/pure_network/agent_wow_bridge_mail_and_equip_20261128_r3.packets.json',
            'results/pure_network/agent_wow_bridge_org_lv40_mail_plate_sell_20261206.packets.json',
            'results/pure_network/agent_wow_bridge_wintergps_59_mail_gear_20261212.packets.json',
        ]
        checked_23b = 0
        checked_239 = 0
        for rel in captures:
            p = ROOT / rel
            if not p.is_file():
                continue
            pkts = json.loads(p.read_text(encoding='utf-8')).get('packets') or []
            for pkt in pkts:
                if pkt.get('opcode') == 0x23b:
                    res = decode_mail_list_result(base64.b64decode(pkt['payload_base64']))
                    self.assertEqual(res['mail_count'], len(res['mails']))
                    self.assertGreaterEqual(res['mail_count'], 1)
                    for m in res['mails']:
                        self.assertEqual(m['cod'], 0)
                        self.assertEqual(m['item_count'], len(m['attachments']))
                    checked_23b += 1
                elif pkt.get('opcode') == 0x239:
                    dec = decode_send_mail_result(base64.b64decode(pkt['payload_base64']))
                    self.assertEqual(dec['error'], 0)
                    checked_239 += 1
        self.assertGreaterEqual(checked_23b, 3)
        self.assertGreaterEqual(checked_239, 10)

    def test_cls04_cod_and_expired_rejection(self):
        mails = [
            {'mail_id': 1, 'cod': 0, 'money': 10000000, 'days_left': 29.5, 'subject': '4x18 Bags', 'attachments': []},
            {'mail_id': 2, 'cod': 500, 'money': 0, 'days_left': 29.5, 'subject': 'Scam COD', 'attachments': []},
            {'mail_id': 3, 'cod': 0, 'money': 0, 'days_left': 0.0, 'subject': 'Expired', 'attachments': []},
            {'mail_id': 4, 'cod': 0, 'money': 0, 'days_left': 29.5, 'subject': 'Level 10 Armor (1/2)', 'attachments': []},
            {'mail_id': 5, 'cod': 0, 'money': 0, 'days_left': 29.5, 'subject': 'Level 10 Armor (2/2)', 'attachments': []},
        ]
        safe_mails, skipped = filter_safe_mails(mails)
        self.assertEqual([m['mail_id'] for m in safe_mails], [1, 4, 5])
        reasons = {s['mail_id']: s['reason'] for s in skipped}
        self.assertEqual(reasons[2], 'cod_blocked')
        self.assertEqual(reasons[3], 'expired_or_invalid_days_left')

    def test_bags_first_and_multi_mail_full_slots_0_to_18(self):
        # 18-slot bags (4) + 18 armor/weapon pieces split across 2 mails (>12 attachments)
        item_meta = {
            21843: {'name': 'Imbued Netherweave Bag', 'class': 1, 'inventory_type': 18, 'container_slots': 18, 'required_level': 0, 'quality': 2, 'item_level': 65},
            1001: {'name': 'Head', 'class': 4, 'inventory_type': 1, 'container_slots': 0, 'required_level': 10, 'quality': 2, 'item_level': 15},
            1002: {'name': 'Neck', 'class': 4, 'inventory_type': 2, 'container_slots': 0, 'required_level': 10, 'quality': 2, 'item_level': 15},
            1003: {'name': 'Shoulder', 'class': 4, 'inventory_type': 3, 'container_slots': 0, 'required_level': 10, 'quality': 2, 'item_level': 15},
            1004: {'name': 'Shirt', 'class': 4, 'inventory_type': 4, 'container_slots': 0, 'required_level': 1, 'quality': 1, 'item_level': 1},
            1005: {'name': 'Chest', 'class': 4, 'inventory_type': 5, 'container_slots': 0, 'required_level': 10, 'quality': 2, 'item_level': 15},
            1006: {'name': 'Waist', 'class': 4, 'inventory_type': 6, 'container_slots': 0, 'required_level': 10, 'quality': 2, 'item_level': 15},
            1007: {'name': 'Legs', 'class': 4, 'inventory_type': 7, 'container_slots': 0, 'required_level': 10, 'quality': 2, 'item_level': 15},
            1008: {'name': 'Feet', 'class': 4, 'inventory_type': 8, 'container_slots': 0, 'required_level': 10, 'quality': 2, 'item_level': 15},
            1009: {'name': 'Wrists', 'class': 4, 'inventory_type': 9, 'container_slots': 0, 'required_level': 10, 'quality': 2, 'item_level': 15},
            1010: {'name': 'Hands', 'class': 4, 'inventory_type': 10, 'container_slots': 0, 'required_level': 10, 'quality': 2, 'item_level': 15},
            1011: {'name': 'Ring1', 'class': 4, 'inventory_type': 11, 'container_slots': 0, 'required_level': 10, 'quality': 2, 'item_level': 15},
            1012: {'name': 'Ring2', 'class': 4, 'inventory_type': 11, 'container_slots': 0, 'required_level': 10, 'quality': 2, 'item_level': 14},
            1013: {'name': 'Trinket1', 'class': 4, 'inventory_type': 12, 'container_slots': 0, 'required_level': 10, 'quality': 2, 'item_level': 15},
            1014: {'name': 'Trinket2', 'class': 4, 'inventory_type': 12, 'container_slots': 0, 'required_level': 10, 'quality': 2, 'item_level': 14},
            1015: {'name': 'Cloak', 'class': 4, 'inventory_type': 16, 'container_slots': 0, 'required_level': 10, 'quality': 2, 'item_level': 15},
            1016: {'name': '2H Axe', 'class': 2, 'inventory_type': 17, 'container_slots': 0, 'required_level': 10, 'quality': 2, 'item_level': 15},
            1017: {'name': 'Shield', 'class': 4, 'inventory_type': 14, 'container_slots': 0, 'required_level': 10, 'quality': 2, 'item_level': 15},
            1018: {'name': 'Bow', 'class': 2, 'inventory_type': 15, 'container_slots': 0, 'required_level': 10, 'quality': 2, 'item_level': 15},
            1019: {'name': 'Tabard', 'class': 4, 'inventory_type': 19, 'container_slots': 0, 'required_level': 1, 'quality': 1, 'item_level': 1},
            1020: {'name': 'Future Lv12 Helm', 'class': 4, 'inventory_type': 1, 'container_slots': 0, 'required_level': 12, 'quality': 3, 'item_level': 20},
        }
        mail1_entries = [1001, 1002, 1003, 1004, 1005, 1006, 1007, 1008, 1009, 1010, 1011, 1012]
        mail2_entries = [1013, 1014, 1015, 1016, 1017, 1018, 1019, 1020]
        safe_mails = [
            {'mail_id': 10, 'cod': 0, 'days_left': 29.0, 'subject': 'Level 10 Armor 1',
             'attachments': [{'item_low_guid': 100 + i, 'entry': e} for i, e in enumerate(mail1_entries)]},
            {'mail_id': 11, 'cod': 0, 'days_left': 29.0, 'subject': 'Level 10 Armor 2 + Weapon',
             'attachments': [{'item_low_guid': 200 + i, 'entry': e} for i, e in enumerate(mail2_entries)]},
            {'mail_id': 12, 'cod': 0, 'days_left': 29.0, 'subject': 'Bags',
             'attachments': [{'item_low_guid': 300 + i, 'entry': 21843} for i in range(4)]},
        ]
        bags, gear = split_bag_and_gear_attachments(safe_mails, item_meta)
        self.assertEqual(len(bags), 4)
        self.assertTrue(all(b['entry'] == 21843 for b in bags))
        self.assertEqual(len(gear), 20)

        plan, deferred = plan_equipment_slots(gear, item_meta, player_level=10, prefer_2h=True)
        slots = [s for s, _ in plan]
        # Slots 0..15, 17, 18 filled (slot 16 offhand intentionally skipped because 2H weapon is equipped on 15)
        self.assertEqual(slots, [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 17, 18])
        self.assertEqual([d['entry'] for d in deferred], [1020])

        # With prefer_2h=False + 1H weapon, shield goes to slot 16
        plan_sh, _ = plan_equipment_slots(gear, item_meta, player_level=10, prefer_2h=False)
        self.assertIn(16, [s for s, _ in plan_sh])

    def test_razorhill_milestones_graph_valid(self):
        mp = ROOT / 'data/towns/razorhill_milestones.json'
        self.assertTrue(mp.is_file(), 'razorhill_milestones.json missing')
        doc = json.loads(mp.read_text(encoding='utf-8'))
        self.assertEqual(doc['anchors']['rh_anchor'], [285.0, -4835.0, 10.31274])
        for name, d in doc['stand_distances_yd'].items():
            self.assertLessEqual(d, 4.5, f'{name} stand too far: {d}')
        for cname, path in doc['verified_corridors'].items():
            chunks = return_chunks([dict(zip('xyz', p)) for p in path], path[0], path[-1])
            self.assertGreaterEqual(len(chunks), 1, f'empty chunks for {cname}')


if __name__ == '__main__':
    unittest.main()
