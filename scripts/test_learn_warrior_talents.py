import unittest
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

from learn_warrior_talents import parse_talent_specs


class TestLearnWarriorTalents(unittest.TestCase):
    def test_parse_valid_specs(self):
        self.assertEqual(
            parse_talent_specs(['2250:0', '2250:1', '2250:2', '127:1', '130:4']),
            [(2250, 0), (2250, 1), (2250, 2), (127, 1), (130, 4)],
        )

    def test_rejects_bad_specs(self):
        for bad in (['2250'], ['0:0'], ['2250:5'], ['2250:-1']):
            with self.assertRaises(ValueError):
                parse_talent_specs(bad)


if __name__ == '__main__':
    unittest.main()
