import math
import sys
import unittest

sys.path.insert(0, 'scripts')
from agent_wow_spawn_patrol import (
    SpawnPatrolMemory,
    generate_frontier_grid,
    plan_tsp_tour,
)


class SpawnPatrolTests(unittest.TestCase):
    def test_tsp_tour_eliminates_crossing(self):
        # Square vertices given in crossed bowtie order: (0,0), (100,100), (100,0), (0,100)
        coords = [[0, 0, 0], [100, 100, 0], [100, 0, 0], [0, 100, 0]]
        order = plan_tsp_tour(coords)
        self.assertEqual(sorted(order), [0, 1, 2, 3])
        # Perimeter of uncrossed 100x100 square is 400 (bowtie would be ~482.8)
        total = sum(
            math.hypot(coords[order[i]][0] - coords[order[(i + 1) % 4]][0],
                       coords[order[i]][1] - coords[order[(i + 1) % 4]][1])
            for i in range(4)
        )
        self.assertAlmostEqual(total, 400.0, places=3)

    def test_explore_to_patrol_transition_at_configurable_threshold(self):
        bounds = [640, 800, -2705, -2490]
        frontiers = generate_frontier_grid(bounds, 92.0, spacing=40.0)
        self.assertGreaterEqual(len(frontiers), 12)
        mem = SpawnPatrolMemory(bounds, min_patrol_spots=5, cluster_radius=18.0,
                                spot_radius=20.0, attack_radius=30.0,
                                frontier_points=frontiers)
        self.assertEqual(mem.mode, 'explore')

        # Record 4 distinct spots + 1 duplicate within cluster_radius -> still explore
        pts = [
            [713.6, -2598.5, 93.0],
            [729.6, -2617.9, 91.8],
            [743.9, -2619.0, 91.8],
            [715.3, -2564.8, 93.3],
        ]
        # Note: (729.6,-2617.9) and (743.9,-2619.0) are 14.3 yd apart -> merged into 1 cluster at cluster_radius=18!
        for idx, p in enumerate(pts):
            mem.record_encounter(p, now=10.0 * (idx + 1), killed=True, entry=3248, level=15)
        self.assertEqual(len(mem.spots), 3)
        self.assertEqual(mem.mode, 'explore')

        # Add 2 more distinct spots -> reaches 5 -> switches to patrol mode!
        mem.record_encounter([762.7, -2560.8, 91.8], now=50.0, killed=True, entry=3242, level=14)
        self.assertEqual(mem.mode, 'explore')
        mem.record_encounter([754.2, -2515.9, 91.8], now=60.0, killed=True, entry=3242, level=13)
        self.assertEqual(len(mem.spots), 5)
        self.assertEqual(mem.mode, 'patrol')
        self.assertEqual(len(mem.tour), 5)
        self.assertEqual(len(mem.mode_transitions), 1)
        self.assertEqual(mem.mode_transitions[0]['to'], 'patrol')

    def test_patrol_expands_south_when_known_spots_are_cooling_and_revisits_oldest_after_full_map(self):
        bounds = [640, 800, -2705, -2490]
        frontiers = generate_frontier_grid(bounds, 92.0, spacing=45.0)
        mem = SpawnPatrolMemory(bounds, min_patrol_spots=5, cluster_radius=16.0,
                                respawn_estimate_seconds=240.0, frontier_points=frontiers)
        five_north_mid = [
            [713.6, -2598.5, 93.0],
            [743.9, -2619.0, 91.8],
            [715.3, -2564.8, 93.3],
            [762.7, -2560.8, 91.8],
            [754.2, -2515.9, 91.8],
        ]
        for i, p in enumerate(five_north_mid):
            mem.record_encounter(p, now=10.0 + i * 30.0, killed=True)
        self.assertEqual(mem.mode, 'patrol')

        # At t=160, all 5 spots were killed < 240s ago -> should auto-expand to unexplored frontier!
        dest = mem.next_destination([754.0, -2516.0, 91.8], now=160.0)
        self.assertIsNotNone(dest)
        self.assertEqual(dest['kind'], 'explore_expand')

        # Discover a southern 6th spot while expanding -> tour grows to 6!
        _, created = mem.record_encounter([725.9, -2654.5, 91.8], now=190.0, killed=True)
        self.assertTrue(created)
        self.assertEqual(len(mem.spots), 6)
        self.assertEqual(len(mem.tour), 6)

        # At t=260, spot #1 (killed at t=10 -> 250s ago >= 240s) is now DUE!
        dest2 = mem.next_destination([725.9, -2654.5, 91.8], now=260.0)
        self.assertEqual(dest2['kind'], 'patrol')
        self.assertEqual(dest2['spot_id'], 1)

        # If all frontiers are marked visited and all spots are cooling, pick oldest-killed spot!
        for fp in mem.frontiers:
            fp['visited'] = True
        mem.record_encounter(five_north_mid[0], now=270.0, killed=True)  # spot #1 now fresh
        # Oldest killed is now spot #2 (killed at t=40)
        dest3 = mem.next_destination([713.6, -2598.5, 93.0], now=275.0)
        self.assertEqual(dest3['kind'], 'patrol_respawn')
        self.assertEqual(dest3['spot_id'], 2)

    def test_blocked_destination_is_skipped_and_serialization_roundtrips(self):
        bounds = [640, 800, -2705, -2490]
        mem = SpawnPatrolMemory(bounds, min_patrol_spots=2, cluster_radius=15.0)
        mem.record_encounter([700.0, -2580.0, 92.0], now=10.0, killed=True)
        mem.record_encounter([750.0, -2540.0, 92.0], now=20.0, killed=True)
        self.assertEqual(mem.mode, 'patrol')
        # At t=300 both spots are due; block spot 2 -> should choose spot 1
        mem.mark_blocked('spot:2', now=300.0, ttl=20.0)
        dest = mem.next_destination([730.0, -2555.0, 92.0], now=305.0)
        self.assertEqual(dest['spot_id'], 1)

        # Roundtrip serialization restores spots and patrol mode with fresh timestamps
        saved = mem.to_dict()
        restored = SpawnPatrolMemory.from_dict(saved)
        self.assertEqual(restored.mode, 'patrol')
        self.assertEqual(len(restored.spots), 2)
        self.assertIsNone(restored.spots[0]['last_killed_at'])

    def test_patrol_respawn_sweeps_all_spots_without_ping_ponging_never_killed_spot(self):
        # Regression from live r11: spot 7 had a neighbor-rejected mob (kills=0, last_killed_at=None)
        # while spots 1..4 were killed earlier. Patrol must sweep oldest-visited spots (including 3 & 4)
        # rather than ping-ponging spot 7 <-> spot 1.
        bounds = [640, 800, -2705, -2490]
        mem = SpawnPatrolMemory(bounds, min_patrol_spots=4, cluster_radius=15.0,
                                respawn_estimate_seconds=240.0, visit_cooldown_seconds=25.0)
        mem.record_encounter([712.8, -2568.7, 93.5], now=170.0, killed=True)  # spot 1
        mem.record_encounter([713.1, -2593.2, 93.6], now=183.0, killed=True)  # spot 2
        mem.record_encounter([730.6, -2653.8, 91.9], now=236.0, killed=True)  # spot 3 (south)
        mem.record_encounter([659.5, -2654.9, 94.2], now=291.0, killed=True)  # spot 4 (south)
        mem.record_encounter([751.3, -2517.6, 92.2], now=350.0, killed=False)  # spot 5 (never killed)
        # Mark spot 1 & spot 5 recently visited at t=360/365; spots 2, 3, 4 are much older.
        mem.mark_nearby_visited([712.8, -2568.7, 93.5], now=360.0)
        mem.mark_nearby_visited([751.3, -2517.6, 92.2], now=365.0)

        # Standing at spot 5 at t=370: should visit oldest-visited spot (spot 2, last_visited=183), not spot 1!
        d1 = mem.next_destination([751.3, -2517.6, 92.2], now=370.0)
        self.assertEqual(d1['kind'], 'patrol_respawn')
        self.assertEqual(d1['spot_id'], 2)

        # After arriving at spot 2 at t=375, next must be spot 3 (south, last_visited=236), NOT back to spot 5!
        mem.mark_nearby_visited([713.1, -2593.2, 93.6], now=375.0)
        d2 = mem.next_destination([713.1, -2593.2, 93.6], now=376.0)
        self.assertEqual(d2['spot_id'], 3)

        # After arriving at spot 3 at t=382, next must be spot 4 (south, last_visited=291)!
        mem.mark_nearby_visited([730.6, -2653.8, 91.9], now=382.0)
        d3 = mem.next_destination([730.6, -2653.8, 91.9], now=383.0)
        self.assertEqual(d3['spot_id'], 4)

        # mark_blocked_near blocks the spot near a rejected mob for the TTL
        mem.mark_blocked_near([751.3, -2517.6, 92.2], now=400.0, ttl=45.0)
        self.assertTrue(mem._is_blocked('spot:5', now=420.0))
        self.assertFalse(mem._is_blocked('spot:5', now=450.0))

    def test_heading_inertia_prefers_forward_due_spot_without_breaking_legacy_default(self):
        bounds = [0, 200, 0, 200]
        mem = SpawnPatrolMemory(bounds, min_patrol_spots=3, cluster_radius=10.0,
                                spot_radius=12.0, attack_radius=30.0,
                                respawn_estimate_seconds=60.0, visit_cooldown_seconds=10.0)
        # Linear corridor along Y: spot 1 (south), spot 2 (mid), spot 3 (north)
        mem.record_encounter([100.0, 50.0, 0.0], now=1.0, killed=False)   # spot 1 (40yd south of mid)
        mem.record_encounter([100.0, 90.0, 0.0], now=2.0, killed=False)   # spot 2 (mid)
        mem.record_encounter([100.0, 145.0, 0.0], now=3.0, killed=False)  # spot 3 (55yd north of mid)
        self.assertEqual(mem.mode, 'patrol')

        here = [100.0, 90.0, 0.0]
        # Legacy default (heading=None): picks closer spot 1 (40yd < 55yd)
        d_legacy = mem.next_destination(here, now=100.0)
        self.assertEqual(d_legacy['spot_id'], 1)

        # Moving north (+Y): forward spot 3 (55yd + 0 pen) beats backward spot 1 (40yd + 45 pen = 85)
        d_north = mem.next_destination(here, now=100.0, heading=(0.0, 10.0))
        self.assertEqual(d_north['spot_id'], 3)

        # If forward spot is very far (e.g. blocked or 100yd away), still turns around cleanly
        mem.mark_blocked('spot:3', now=100.0, ttl=20.0)
        d_turn = mem.next_destination(here, now=105.0, heading=(0.0, 10.0))
        self.assertEqual(d_turn['spot_id'], 1)

    def test_record_encounter_prevents_nav_pos_drift_away_from_spawn_anchor(self):
        bounds = [0, 200, 0, 200]
        mem = SpawnPatrolMemory(bounds, min_patrol_spots=2, cluster_radius=25.0)
        # Initial spot created with ground_pos 6yd from spawn anchor
        spot, created = mem.record_encounter([100.0, 100.0, 0.0], ground_pos=[106.0, 100.0, 0.0], now=10.0, killed=True)
        self.assertTrue(created)
        self.assertEqual(spot['nav_pos'], [106.0, 100.0, 0.0])

        # Subsequent kill stands 20yd away on edge: must NOT drag nav_pos away from anchor!
        spot2, created2 = mem.record_encounter([102.0, 100.0, 0.0], ground_pos=[120.0, 100.0, 0.0], now=20.0, killed=True)
        self.assertFalse(created2)
        self.assertEqual(spot2['nav_pos'], [106.0, 100.0, 0.0])

        # A strictly closer grounded position (2yd from anchor) IS allowed to tighten nav_pos
        spot3, _ = mem.record_encounter([101.0, 100.0, 0.0], ground_pos=[102.0, 100.0, 0.0], now=30.0, killed=True)
        self.assertEqual(spot3['nav_pos'], [102.0, 100.0, 0.0])

    def test_active_rects_expansion_seeds_safely_and_isolates_dormant_spots(self):
        primary = [0.0, 100.0, 0.0, 100.0]
        ext_rect = [100.0, 200.0, 0.0, 100.0]
        mem = SpawnPatrolMemory(
            primary, min_patrol_spots=3, cluster_radius=20.0,
            spot_radius=15.0, attack_radius=30.0,
            respawn_estimate_seconds=240.0, visit_cooldown_seconds=25.0,
        )
        # Seed 3 primary spots; spot 3 sits near the eastern primary border (x=92).
        mem.record_encounter([20.0, 20.0, 0.0], now=10.0, killed=True)
        mem.record_encounter([50.0, 50.0, 0.0], now=12.0, killed=True)
        border_spot, _ = mem.record_encounter([92.0, 50.0, 0.0], now=50.0, killed=True)
        self.assertEqual(mem.mode, 'patrol')
        self.assertFalse(mem.inside([150.0, 50.0, 0.0]))

        # Unlock adjacent eastern expansion rect with an expansion frontier.
        info = mem.set_active_rects(
            [ext_rect],
            extra_frontiers=[[175.0, 50.0, 0.0]],
            now=60.0,
            prefer_expand_seconds=45.0,
        )
        self.assertEqual(info['active_rects'], 2)
        self.assertEqual(info['added_frontiers'], 1)
        self.assertTrue(mem.inside([150.0, 50.0, 0.0]))

        # During prefer_expand window, frontier in new rect is preferred over cooling primary spots.
        d_exp = mem.next_destination([80.0, 50.0, 0.0], now=65.0)
        self.assertEqual(d_exp['kind'], 'explore_expand')
        self.assertEqual(d_exp['point'], [175.0, 50.0, 0.0])

        # Seed static spawns: one near border_spot (12yd <= cluster_radius=20), two clustered in new rect.
        added = mem.seed_spots([
            {'position': [104.0, 50.0, 0.0], 'entry': 3239},  # within cluster_radius of border_spot -> skip
            {'position': [145.0, 50.0, 0.0], 'entry': 3239},  # new spot in expansion rect
            {'position': [152.0, 50.0, 0.0], 'entry': 3466},  # clusters with 145 -> deduplicated
        ])
        self.assertEqual(added, 1)
        # border_spot's cooldown and seen_count MUST NOT be wiped or inflated.
        self.assertEqual(border_spot['last_killed_at'], 50.0)
        self.assertEqual(border_spot['seen_count'], 1)
        new_spot = mem.spots[-1]
        self.assertIsNone(new_spot['last_visited_at'])
        self.assertIsNone(new_spot['last_killed_at'])

        # Newly seeded due spot in recent expansion rect is immediately prioritized.
        d_spot = mem.next_destination([80.0, 50.0, 0.0], now=66.0)
        self.assertEqual(d_spot['kind'], 'patrol')
        self.assertEqual(d_spot['spot_id'], new_spot['id'])

        # Save & reload: expansion spot starts dormant under primary bounds until unlocked.
        reloaded = SpawnPatrolMemory.from_dict(mem.to_dict())
        self.assertEqual(len(reloaded.active_rects), 1)
        self.assertEqual(len(reloaded._active_spots()), 3)
        self.assertEqual(len(reloaded.spots), 4)

        # Walking near the eastern border & killing near x=98 must not mark or drag a dormant spot at x=112.
        reloaded.spots.append({
            'id': 99, 'pos': [112.0, 80.0, 0.0], 'nav_pos': [112.0, 80.0, 0.0],
            'first_seen_at': 0.0, 'last_seen_at': 0.0,
            'last_visited_at': None, 'last_killed_at': None,
            'kills': 1, 'seen_count': 1, 'entries': [3239], 'levels': [21], 'last_guid': None,
        })
        reloaded.mark_nearby_visited([99.0, 80.0, 0.0], now=100.0)
        dormant = reloaded._spot_by_id(99)
        self.assertIsNone(dormant['last_visited_at'])
        p_spot, p_created = reloaded.record_encounter([98.0, 80.0, 0.0], now=105.0, killed=True)
        self.assertTrue(p_created)
        self.assertNotEqual(p_spot['id'], 99)
        self.assertEqual(dormant['nav_pos'], [112.0, 80.0, 0.0])

        # Once expanded, dormant spots unlock cleanly with fresh due status.
        unlock_info = reloaded.set_active_rects([ext_rect], now=110.0, prefer_expand_seconds=45.0)
        self.assertEqual(unlock_info['unlocked_spots'], 2)
        self.assertIsNone(dormant['last_visited_at'])


if __name__ == '__main__':
    unittest.main()
