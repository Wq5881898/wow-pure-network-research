import unittest
from agent_wow_target_loop import (
    FAILURE_BLACKLIST_SECONDS, POSTKILL_DWELL_SECONDS, attacking_self,
    choose_from_scan, note_failure, occupied, score, short_step_toward)


def row(guid, distance, level=16, pos=None, **unit):
    point = pos or [distance, 0, 0]
    body = dict(guid=guid, level=level, in_combat=False, target_guid=None)
    body.update(unit)
    return (distance, body, point, 'linear')


class Tests(unittest.TestCase):
    def test_efficiency_mode_can_pick_nearby_lower_level_over_quest_target(self):
        near = row('near', 5, level=12, entry=1)
        far = row('far', 20, level=18, entry=2)
        objectives = {2: 1}
        self.assertEqual(choose_from_scan([near, far], 18, active_objectives=objectives), far)
        self.assertEqual(choose_from_scan([near, far], 18, active_objectives=objectives,
                                         efficiency_first=True), near)

    def test_pr18_score_prefers_higher_level_and_penalizes_crowd(self):
        self.assertLess(score(10, 0, 18, 18), score(10, 0, 16, 18))
        self.assertGreater(score(10, 2, 16, 18), score(20, 0, 16, 18))

    def test_skip_unit_already_fighting_someone_else(self):
        busy = row('a', 5, in_combat=True, target_guid='other')
        free = row('b', 12)
        self.assertTrue(occupied(busy[1], '9'))
        self.assertFalse(attacking_self(busy[1], '9'))
        picked = choose_from_scan([busy, free], 18)
        self.assertEqual(picked[1]['guid'], 'b')

    def test_self_attacker_beats_nearer_idle(self):
        idle = row('near', 4)
        aggro = row('far', 18, in_combat=True, target_guid='9', pos=[18, 0, 0])
        picked = choose_from_scan([idle, aggro], 18)
        self.assertEqual(picked[1]['guid'], 'far')
        self.assertTrue(attacking_self(aggro[1], '9'))

    def test_isolated_farther_unit_can_beat_crowded_near_unit(self):
        crowded = row('pack', 8, pos=[8, 0, 0])
        isolated = row('solo', 18, pos=[18, 0, 0])
        extra = [(8.5, 0.2), (7.6, -0.4)]
        picked = choose_from_scan([crowded, isolated], 18, neighbor_xy=extra + [(18, 0)])
        self.assertEqual(picked[1]['guid'], 'solo')

    def test_failure_blacklist_is_short_and_not_applied_on_select(self):
        retry = {}
        view = [row('a', 10), row('b', 11)]
        picked = choose_from_scan(view, 18)
        self.assertEqual(picked[1]['guid'], 'a')
        self.assertEqual(retry, {})
        until = note_failure(retry, 'a', 100)
        self.assertEqual(until, 100 + FAILURE_BLACKLIST_SECONDS)
        self.assertEqual(FAILURE_BLACKLIST_SECONDS, 45)
        self.assertEqual(POSTKILL_DWELL_SECONDS, 5)

    def test_short_step_uses_current_height_and_falls_back_inside(self):
        here = [0.0, 0.0, 10.0]
        dest = [40.0, 0.0, 99.0]
        step = short_step_toward(here, dest)
        self.assertEqual(step, [12.0, 0.0, 10.0])
        blocked = short_step_toward(here, dest, inside=lambda p: p[0] <= 5)
        self.assertEqual(blocked, [4.0, 0.0, 10.0])
        self.assertIsNone(short_step_toward(here, here))


if __name__ == '__main__':
    unittest.main()
