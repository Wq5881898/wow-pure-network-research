import unittest

import agent_wow_rectangle_worker as worker


class TargetingAndRetryPolicyTests(unittest.TestCase):
    def test_transient_cooldown_escalates_on_same_reason_not_different_reasons(self):
        streaks = {}
        # First transient failure: age > 500ms -> 2.0s
        c1 = worker.failure_cooldown_seconds(
            'preconditions_not_met', 'g1', streaks, 100.0, adaptive=True,
            detail={'reason': 'contact_age_exceeds_500ms'},
        )
        self.assertEqual(c1, 2.0)

        # Second failure with DIFFERENT transient reason -> stays 2.0s (not 5.0s)
        c2 = worker.failure_cooldown_seconds(
            'preconditions_not_met', 'g1', streaks, 106.0, adaptive=True,
            detail={'reason': 'contact_motion_sequence_changed'},
        )
        self.assertEqual(c2, 2.0)

        # Third failure with SAME reason as previous -> escalates to 5.0s
        c3 = worker.failure_cooldown_seconds(
            'preconditions_not_met', 'g1', streaks, 110.0, adaptive=True,
            detail={'reason': 'contact_motion_sequence_changed'},
        )
        self.assertEqual(c3, 5.0)

        # Fourth failure hits total safety cap -> 20.0s
        c4 = worker.failure_cooldown_seconds(
            'preconditions_not_met', 'g1', streaks, 114.0, adaptive=True,
            detail={'reason': 'contact_age_exceeds_500ms'},
        )
        self.assertEqual(c4, 20.0)

    def test_use_entry_allowlist_toggle_and_safety_filters(self):
        boar = {'guid': 'm1', 'entry': 3098, 'type_id': 3, 'level': 2, 'rank': 0, 'health': 50, 'max_health': 55, 'faction': 189}
        scorpid = {'guid': 'm2', 'entry': 3124, 'type_id': 3, 'level': 3, 'rank': 0, 'health': 70, 'max_health': 71, 'faction': 7}
        lazy_peon = {'guid': 'lp', 'entry': 10556, 'type_id': 3, 'level': 4, 'rank': 0, 'health': 65, 'max_health': 65, 'faction': 29}
        hare = {'guid': 'cr1', 'entry': 5951, 'type_id': 3, 'type': 8, 'level': 1, 'rank': 0, 'health': 1, 'max_health': 1, 'faction': 31}
        adder = {'guid': 'cr2', 'entry': 3300, 'type_id': 3, 'level': 1, 'rank': 0, 'health': 5, 'max_health': 5, 'faction': 7}
        vendor = {'guid': 'n1', 'entry': 3158, 'type_id': 3, 'level': 5, 'rank': 0, 'health': 100, 'max_health': 100, 'npc_flags': 128}
        immune = {'guid': 'n2', 'entry': 9999, 'type_id': 3, 'level': 3, 'rank': 0, 'health': 70, 'max_health': 70, 'unit_flags': 0x100}
        player = {'guid': 'p1', 'entry': 0, 'type_id': 4, 'level': 3, 'rank': 0, 'health': 90, 'max_health': 90}

        strict_plan = {'entries': [3098], 'use_entry_allowlist': True, 'exclude_entries': [3281]}
        self.assertTrue(worker.entry_allowed_by_config(boar, strict_plan))
        self.assertFalse(worker.entry_allowed_by_config(scorpid, strict_plan))

        open_plan = {'entries': [3098], 'use_entry_allowlist': False, 'exclude_entries': [3281]}
        self.assertTrue(worker.entry_allowed_by_config(boar, open_plan))
        self.assertTrue(worker.entry_allowed_by_config(scorpid, open_plan))
        self.assertFalse(worker.entry_allowed_by_config(lazy_peon, open_plan))
        self.assertFalse(worker.entry_allowed_by_config(hare, open_plan))
        self.assertFalse(worker.entry_allowed_by_config(adder, open_plan))
        self.assertFalse(worker.entry_allowed_by_config({'entry': 3281, 'type_id': 3, 'max_health': 90}, open_plan))
        self.assertFalse(worker.entry_allowed_by_config(vendor, open_plan))
        self.assertFalse(worker.entry_allowed_by_config(immune, open_plan))
        self.assertFalse(worker.entry_allowed_by_config(player, open_plan))

    def test_choose_from_scan_prefer_near_level_picks_lv3_over_farther_lv1(self):
        from agent_wow_target_loop import choose_from_scan
        lv1 = {'guid': 'u1', 'entry': 3098, 'level': 1}
        lv3 = {'guid': 'u3', 'entry': 3124, 'level': 3}
        view = [
            (12.0, lv1, [12.0, 0.0, 0.0], 'est'),
            (20.0, lv3, [20.0, 0.0, 0.0], 'est'),
        ]
        # Without prefer_near_level, efficiency_first picks closer lv1
        p_dist = choose_from_scan(view, player_level=3, efficiency_first=True, prefer_near_level=False)
        self.assertEqual(p_dist[1]['guid'], 'u1')
        # With prefer_near_level, lv3 at 20yd (score 20) beats lv1 at 12yd (score 12 + 16 = 28)
        p_lv = choose_from_scan(view, player_level=3, efficiency_first=True, prefer_near_level=True)
        self.assertEqual(p_lv[1]['guid'], 'u3')


if __name__ == '__main__':
    unittest.main()
