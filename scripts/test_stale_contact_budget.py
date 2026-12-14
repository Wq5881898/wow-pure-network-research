import json
import unittest
from pathlib import Path

from agent_wow_stale_contact import ContactRecheck, stale_start


class ContactBudgetTests(unittest.TestCase):
    def setUp(self):
        self.b = ContactRecheck()
        self.b.failed('a', 100, 10, [1, 2, 3])
        self.c = dict(target_guid='a', fresh=True, distance=5, motion_sequence=100,
                      reference_position=[1, 2, 3], recent_same_guid_melee=True)

    def test_new_time_or_unrelated_cursor_is_not_new_contact(self):
        self.assertFalse(self.b.allow('a', {'a'}, dict(self.c, monotonic_ms=99999), None, 11))

    def test_one_new_swing_or_motion_only(self):
        self.assertTrue(self.b.allow('a', {'a'}, self.c, 101, 11))
        self.b.failed('a', 101, 11.1, [1, 2, 3])
        self.assertFalse(self.b.allow('a', {'a'}, self.c, 102, 11.2))
        self.b.clear(); self.b.failed('a', 200, 20, [1, 2, 3])
        self.assertTrue(self.b.allow('a', {'a'}, dict(self.c, motion_sequence=201), None, 21))

    def test_invalid_recheck_cases(self):
        for guid,ids,update,now in [('b',{'b'},{'target_guid':'b'},11),('a',{'a','b'},{},11),
                                    ('a',set(),{},11),('a',{'a'},{},14),('a',{'a'},{'distance':5.01},11),
                                    ('a',{'a'},{'fresh':False},11),('a',{'a'},{'reference_position':[1,3,3]},11)]:
            with self.subTest(guid=guid,ids=ids,update=update,now=now):
                self.assertFalse(self.b.allow(guid,ids,dict(self.c,**update),101,now))

    def test_historical_33_reject_burst_is_bounded(self):
        root=Path(__file__).resolve().parents[1]
        path=root/'results/pure_network/trial_wintergps_59_60_r1_20261212_s1.json'
        if not path.is_file(): self.skipTest('local winterGPS evidence unavailable')
        d=json.loads(path.read_text(encoding='utf-8')); self.assertEqual(len(d['units']),len(d['contacts']))
        pairs=[(u,c) for u,c in zip(d['units'],d['contacts']) if u['guid'].endswith('29233449') and stale_start({'outcome':u['result']})]; self.assertEqual(len(pairs),33)
        b=ContactRecheck(); attempts=0
        for u,c in pairs:
            if not b.allow(u['guid'],set(c['attackers']),c,c.get('melee_sequence'),u['started_at']): break
            attempts+=1; b.failed(u['guid'],u['stop_detail']['cursor'],u['finished_at'],u['stop_detail']['origin'])
        self.assertIn(attempts,(1,2))
        print('recorded stale attempts: 33; admitted before recovery in replay:',attempts)


if __name__=='__main__': unittest.main()
