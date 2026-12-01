import struct
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

from train_warrior_once import select_next_trainable, trainer_list


class TrainWarriorOnceTests(unittest.TestCase):
    def test_trainer_list_decode_and_select_next_trainable(self):
        # Build 3 synthetic trainer entries:
        # 1) Battle Shout R2 (5242, lv12, usable=0, cost=1000)
        # 2) Battle Shout R3 (6192, lv22, usable=1 [prereq locked], cost=6000)
        # 3) Charge R1 (100, lv4, usable=0, cost=100)
        rows = [
            (5242, 0, 1000, 0, 0, 12, 0, 0, 0, 0, 0),
            (6192, 1, 6000, 0, 0, 22, 0, 0, 5242, 0, 0),
            (100, 0, 100, 0, 0, 4, 0, 0, 0, 0, 0),
        ]
        raw = bytearray(struct.pack('<QII', 123456, 0, len(rows)))
        for row in rows:
            raw.extend(struct.pack('<IBIIIBIIIII', *row))
        raw.extend(b'Ready to train?\x00')

        parsed = trainer_list(bytes(raw))
        self.assertEqual(parsed['guid'], '123456')
        self.assertEqual(len(parsed['spells']), 3)

        # Lowest required_level usable==0 comes first (Charge R1 lv4)
        first = select_next_trainable(parsed, money_copper=10000, reserve=50)
        self.assertEqual(first['spell'], 100)

        # Excluding 100 selects Battle Shout R2 (5242); Battle Shout R3 (usable=1) is skipped
        second = select_next_trainable(parsed, money_copper=10000, reserve=50, exclude_spells={100})
        self.assertEqual(second['spell'], 5242)

        # Insufficient funds respecting reserve returns None
        none_row = select_next_trainable(parsed, money_copper=1020, reserve=50, exclude_spells={100})
        self.assertIsNone(none_row)

        # Once server unlocks Battle Shout R3 (usable -> 0), it gets selected next
        parsed['spells'][1]['usable'] = 0
        third = select_next_trainable(parsed, money_copper=9000, reserve=50, exclude_spells={100, 5242})
        self.assertEqual(third['spell'], 6192)


if __name__ == '__main__':
    unittest.main()
