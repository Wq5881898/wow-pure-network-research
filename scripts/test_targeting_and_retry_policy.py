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

    def test_open_allowlist_prefer_near_level_pipeline_and_world_rows_safety(self):
        from agent_wow_target_loop import choose_from_scan
        orig_P = dict(worker.P)
        orig_route = worker.route
        try:
            worker.P.clear()
            worker.P.update({
                'bounds': [-2635, -2450, -2135, -1680],
                'start_level': 22,
                'stop_level': 24,
                'level_band': [18, 24],
                'entries': [3239, 3466],
                'use_entry_allowlist': False,
                'prefer_near_level': True,
                'skip_gray_mobs': True,
                'efficiency_first': True,
                'exclude_entries': [3235, 3236, 3237],
                'attack_radius': 30,
                'preferred_scan_radius': 30,
                '_world_rows_by_entry': {
                    3239: {'entry': 3239, 'faction': 16, 'type': 1, 'rank': 0},
                    3424: {'entry': 3424, 'faction': 14, 'type': 1, 'rank': 0},
                    3466: {'entry': 3466, 'faction': 189, 'type': 1, 'rank': 0},
                    3236: {'entry': 3236, 'faction': 15, 'type': 1, 'rank': 0},
                    4166: {'entry': 4166, 'faction': 188, 'type': 8, 'rank': 0},
                    3501: {'entry': 3501, 'faction': 85, 'type': 7, 'rank': 0},
                    5797: {'entry': 5797, 'faction': 124, 'type': 7, 'rank': 2},
                },
            })
            worker.route = {'bounds': worker.P['bounds']}
            here = [-2550.0, -2060.0, 92.0]

            def mk_mob(guid, entry, level, xy, **extra):
                obj = {
                    'guid': guid, 'entry': entry, 'type_id': 3, 'level': level,
                    'health': 500, 'max_health': 500, 'in_combat': False,
                    'movement': {'position_xyzo': [xy[0], xy[1], 92.0, 0.0]},
                }
                obj.update(extra)
                return obj

            # Simulate raw visible_objects from wire (no type/rank/faction on some objects)
            state = {
                'self': {'guid': '14', 'level': 22},
                'visible_objects': [
                    mk_mob('m_3239_lv20', 3239, 20, (-2550.0, -2050.0)),   # 10yd, lv20 -> score 10+16=26
                    mk_mob('m_3424_lv22', 3424, 22, (-2550.0, -2038.0)),   # 22yd, lv22 (outside entries!) -> score 22
                    mk_mob('m_kodo_excl', 3236, 20, (-2550.0, -2055.0)),   # excluded Kodo herd
                    mk_mob('m_gazelle',   4166, 20, (-2550.0, -2056.0)),   # critter via _world_rows_by_entry (type=8)
                    mk_mob('m_guard',     3501, 22, (-2550.0, -2057.0)),   # Horde friendly via _world_rows_by_entry (fac=85)
                    mk_mob('m_rare_elite',5797, 22, (-2550.0, -2058.0)),   # Rare Elite via _world_rows_by_entry (rank=2)
                    mk_mob('m_gray',      3424, 14, (-2550.0, -2054.0)),   # gray mob at lv22
                    mk_mob('m_overlv',    3424, 24, (-2550.0, -2053.0)),   # > cur_lv + hunt_delta (22+1=23)
                    mk_mob('m_npc',       9991, 22, (-2550.0, -2052.0), npc_flags=2),
                    mk_mob('m_immune',    9992, 22, (-2550.0, -2051.0), unit_flags=0x100),
                ],
            }
            view = worker.scan_candidates(state, here, 1000, set(), {}, 0.0)
            guids = {row[1]['guid'] for row in view}
            self.assertEqual(guids, {'m_3239_lv20', 'm_3424_lv22'})

            picked = choose_from_scan(view, player_level=22, player_guid='14', efficiency_first=True, prefer_near_level=True)
            self.assertIsNotNone(picked)
            self.assertEqual(picked[1]['guid'], 'm_3424_lv22')

            # Same-level tiebreak picks nearer isolated target (avoiding <8yd crowd penalty)
            state['visible_objects'].append(mk_mob('m_3424_lv22_near', 3424, 22, (-2536.0, -2060.0)))  # 14yd east
            view2 = worker.scan_candidates(state, here, 1000, set(), {}, 0.0)
            picked2 = choose_from_scan(view2, player_level=22, player_guid='14', efficiency_first=True, prefer_near_level=True)
            self.assertEqual(picked2[1]['guid'], 'm_3424_lv22_near')

            # Visible patrol hints & rect counter also recognize non-entries 3424 beyond 30yd
            far_state = {
                'self': {'guid': '14', 'level': 22},
                'visible_objects': [
                    mk_mob('far_3424', 3424, 22, (-2550.0, -2010.0)),  # 50yd
                    mk_mob('far_kodo', 3236, 20, (-2550.0, -2015.0)),  # 45yd excluded
                    mk_mob('far_rare', 5797, 22, (-2550.0, -2012.0)),  # 48yd rank=2
                ],
            }
            hints = worker.select_visible_patrol_hints(far_state, here, 1000, set(), {}, {}, 0.0)
            self.assertEqual([h['unit']['guid'] for h in hints], ['far_3424'])
            cnt = worker.count_visible_targets_in_rects(far_state, here, 1000, set(), {}, 0.0, [worker.P['bounds']])
            self.assertEqual(cnt, 1)
        finally:
            worker.P.clear()
            worker.P.update(orig_P)
            worker.route = orig_route

    def test_worldstate_summarize_decodes_faction_and_npc_flags(self):
        import agent_wow_worldstate as ws
        summary = ws.summarize({
            'guid': '100',
            'type_id': 3,
            'fields': {'3': 3501, '24': 500, '32': 500, '54': 40, '55': 85, '59': 0, '82': 128},
        })
        self.assertEqual(summary['faction'], 85)
        self.assertEqual(summary['npc_flags'], 128)


if __name__ == '__main__':
    unittest.main()
