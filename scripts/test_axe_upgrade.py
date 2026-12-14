import struct
import unittest
from upgrade_axe_once import vendor_list, SALES


class AxeTests(unittest.TestCase):
    def test_menu_slot_is_one_based_not_database_slot(self):
        raw=struct.pack('<QB',123,1)+struct.pack('<IIIiIIII',4,2479,0,-1,102,30,1,0)
        guid,rows=vendor_list(raw)
        self.assertEqual(guid,'123')
        self.assertEqual(rows[0]['slot'],4)
        self.assertEqual(rows[0]['price'],102)
        self.assertEqual(sum(count*price for count,price in SALES.values()),54)
    def test_truncated_menu_rejected(self):
        with self.assertRaises(ValueError):vendor_list(struct.pack('<QB',123,2))
