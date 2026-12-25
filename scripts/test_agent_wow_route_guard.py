"""Unit tests for offline 3D route guard, indoor/portal constraints, and edge linearization."""
from __future__ import annotations

import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_wow_route_guard import (
    IndoorRouteSpec,
    MAX_INDOOR_ARRIVAL_RADIUS_YD,
    MAX_INDOOR_RETRIES_PER_STEP,
    PortalEdge,
    RouteGuardError,
    ZGate,
    check_portal_transition,
    linearize_draft_edges,
    linearize_draft_edges_with_meta,
    resolve_indoor_step_constraints,
    simplify_and_verify_polyline,
    validate_route_polyline,
)


class RouteGuardValidationTests(unittest.TestCase):
    def test_valid_gentle_polyline_passes(self) -> None:
        pts = [(0.0, 0.0, 10.0), (10.0, 0.0, 12.0), (20.0, 5.0, 14.0)]
        res = validate_route_polyline(
            pts,
            map_id=1,
            expected_map_id=1,
            max_slope_deg=44.0,
            max_z_step_yd=3.0,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["reasons"], [])
        self.assertTrue(res["map_id_ok"])
        self.assertTrue(res["slope_ok"])
        self.assertTrue(res["exclusions_ok"])
        self.assertTrue(res["z_continuity_ok"])
        self.assertTrue(res["closed_doors_ok"])
        self.assertLess(res["max_slope_deg_observed"], 20.0)

    def test_bidirectional_steep_pit_slope_rejected(self) -> None:
        # 10 yd horizontal, -15 yd vertical drop => ~56.3 deg downhill into a pit.
        pts = [(0.0, 0.0, 50.0), (10.0, 0.0, 35.0), (20.0, 0.0, 35.0)]
        res_bidir = validate_route_polyline(pts, max_slope_deg=44.0, bidirectional=True)
        self.assertFalse(res_bidir["ok"])
        self.assertFalse(res_bidir["slope_ok"])
        self.assertIn("slope_exceeded", res_bidir["reasons"])
        self.assertEqual(len(res_bidir["slope_violations"]), 1)
        self.assertEqual(res_bidir["slope_violations"][0]["edge_idx"], 0)
        self.assertGreater(res_bidir["max_slope_deg_observed"], 55.0)

        # Uphill-only mode ignores downhill drop.
        res_uphill_only = validate_route_polyline(pts, max_slope_deg=44.0, bidirectional=False)
        self.assertTrue(res_uphill_only["ok"])

        # Uphill cliff (+15 yd over 10 yd) is rejected in both modes.
        uphill_pts = [(0.0, 0.0, 35.0), (10.0, 0.0, 50.0)]
        res_up = validate_route_polyline(uphill_pts, max_slope_deg=44.0, bidirectional=False)
        self.assertFalse(res_up["ok"])
        self.assertIn("slope_exceeded", res_up["reasons"])

    def test_exact_2d_segment_to_circle_exclusion_hit(self) -> None:
        # Endpoints are 20 yd away from obstacle at (10, 0.5), but chord passes right through it.
        pts = [(0.0, 0.0, 10.0), (20.0, 0.0, 10.0)]
        exclusions = [{"id": "tree_root_01", "map_id": 1, "wx": 10.0, "wy": 0.5, "radius_yd": 2.0}]
        res = validate_route_polyline(pts, map_id=1, expected_map_id=1, exclusions=exclusions)
        self.assertFalse(res["ok"])
        self.assertFalse(res["exclusions_ok"])
        self.assertIn("exclusion_hit", res["reasons"])
        self.assertEqual(len(res["exclusion_hits"]), 1)
        self.assertEqual(res["exclusion_hits"][0]["exclusion_id"], "tree_root_01")
        self.assertAlmostEqual(res["exclusion_hits"][0]["dist_yd"], 0.5, places=2)

        # Same exclusion on a different map_id does not trigger false hit.
        res_other_map = validate_route_polyline(pts, map_id=0, expected_map_id=0, exclusions=exclusions)
        self.assertTrue(res_other_map["ok"])

    def test_floor_drop_non_portal_z_discontinuity_rejected(self) -> None:
        # Gentle horizontal slope (20 yd run, -12 yd drop => 31 deg), so slope passes,
        # but Z-step continuity catches floor-snap discontinuity!
        pts = [(0.0, 0.0, 40.0), (20.0, 0.0, 28.0)]
        res = validate_route_polyline(pts, max_slope_deg=44.0, max_z_step_yd=4.0)
        self.assertFalse(res["ok"])
        self.assertTrue(res["slope_ok"])
        self.assertFalse(res["z_continuity_ok"])
        self.assertIn("z_step_discontinuity", res["reasons"])
        self.assertEqual(len(res["z_step_violations"]), 1)

        # Same jump explicitly declared as a forward PortalEdge is exempted from floor continuity.
        res_portal = validate_route_polyline(
            pts,
            max_slope_deg=44.0,
            max_z_step_yd=4.0,
            portal_edges=[PortalEdge(from_idx=0, to_idx=1, bidirectional=False, note="sanctum")],
        )
        self.assertTrue(res_portal["ok"])
        self.assertEqual(res_portal["portal_edge_indices"], [0])

    def test_map_id_mismatch_rejected(self) -> None:
        # Mirrors the real Tanaris bug (zone_hash=40151 with map_id=0 instead of 1).
        pts = [(0.0, 0.0, 10.0), (10.0, 0.0, 10.0)]
        res = validate_route_polyline(pts, map_id=0, expected_map_id=1)
        self.assertFalse(res["ok"])
        self.assertFalse(res["map_id_ok"])
        self.assertIn("map_id_mismatch", res["reasons"])

        res_missing = validate_route_polyline(pts, map_id=None, expected_map_id=1)
        self.assertFalse(res_missing["ok"])
        self.assertIn("map_id_mismatch", res_missing["reasons"])

    def test_closed_door_rejection_and_open_door_passthrough(self) -> None:
        pts = [(0.0, 0.0, 10.0), (12.0, 0.0, 10.0)]
        worldstate = {
            "visible_objects": [
                {
                    "guid": "0xF1100001",
                    "entry": 175944,
                    "type_id": 5,
                    "is_closed_door": True,
                    "position_xyzo": (6.0, 0.5, 10.2, 0.0),
                },
                {
                    "guid": "0xF1100002",
                    "entry": 175945,
                    "type_id": 5,
                    "is_closed_door": False,
                    "position_xyzo": (3.0, 0.0, 10.0, 0.0),
                },
            ]
        }
        res_blocked = validate_route_polyline(pts, closed_doors=worldstate)
        self.assertFalse(res_blocked["ok"])
        self.assertFalse(res_blocked["closed_doors_ok"])
        self.assertIn("closed_door_blocked", res_blocked["reasons"])
        self.assertEqual(len(res_blocked["closed_door_hits"]), 1)
        self.assertEqual(res_blocked["closed_door_hits"][0]["guid"], "0xF1100001")

        # Closed door on a different floor (Z=25 vs segment Z=10) does not block.
        other_floor_doors = [{"guid": "door_2f", "x": 6.0, "y": 0.0, "z": 25.0, "is_closed_door": True}]
        res_clear = validate_route_polyline(pts, closed_doors=other_floor_doors)
        self.assertTrue(res_clear["ok"])

    def test_loop_closing_edge_is_validated(self) -> None:
        # Open path is safe, but closing edge (2 -> 0) cuts across an obstacle at (10, 0).
        pts = [(0.0, 0.0, 10.0), (10.0, 10.0, 10.0), (20.0, 0.0, 10.0)]
        excl = [{"id": "center_pit", "map_id": 1, "wx": 10.0, "wy": 0.0, "radius_yd": 2.0}]
        self.assertTrue(validate_route_polyline(pts, map_id=1, exclusions=excl, loop=False)["ok"])
        res_loop = validate_route_polyline(pts, map_id=1, exclusions=excl, loop=True)
        self.assertFalse(res_loop["ok"])
        self.assertIn("exclusion_hit", res_loop["reasons"])
        self.assertEqual(res_loop["exclusion_hits"][0]["from_idx"], 2)
        self.assertEqual(res_loop["exclusion_hits"][0]["to_idx"], 0)


class SimplifyAndVerifyTests(unittest.TestCase):
    def test_rdp_cutting_into_exclusion_catches_and_falls_back(self) -> None:
        # Original polyline bows gently around obstacle at (10, 0.5, r=1.2) by 1.8 yd (< epsilon=2.5).
        # Naive RDP deletes the midpoint and pulls straight chord (0,0)->(20,0) straight into the circle!
        pts = [
            (0.0, 0.0, 10.0),
            (10.0, 2.2, 10.0),
            (20.0, 0.0, 10.0),
        ]
        exclusions = [{"id": "tree_mid", "map_id": 1, "wx": 10.0, "wy": 0.2, "radius_yd": 1.2}]
        res = simplify_and_verify_polyline(
            pts,
            epsilon_yd=3.0,
            min_z_feature_yd=2.5,
            map_id=1,
            expected_map_id=1,
            exclusions=exclusions,
        )
        self.assertTrue(res["ok"])
        self.assertFalse(res["used_simplified"])
        self.assertTrue(res["fallback_to_original"])
        self.assertEqual(res["reason"], "simplified_unsafe_fallback_to_original")
        self.assertEqual(res["points"], pts)
        self.assertIsNotNone(res["simplified_validation"])
        self.assertFalse(res["simplified_validation"]["ok"])
        self.assertIn("exclusion_hit", res["simplified_validation"]["reasons"])

    def test_simplify_preserves_vertical_feature_and_verifies_safe_output(self) -> None:
        # Straight in XY, with a 4 yd bridge crest at x=15 (exceeds min_z_feature_yd=2.5)
        # and redundant flat points at x=5 and x=25.
        pts = [
            (0.0, 0.0, 10.0),
            (7.5, 0.1, 12.0),
            (15.0, 0.0, 14.0),
            (22.5, 0.1, 12.0),
            (30.0, 0.0, 10.0),
        ]
        res = simplify_and_verify_polyline(pts, epsilon_yd=1.0, min_z_feature_yd=2.5, map_id=1)
        self.assertTrue(res["ok"])
        self.assertTrue(res["used_simplified"])
        self.assertFalse(res["fallback_to_original"])
        # The crest (15.0, 0.0, 14.0) MUST be preserved even though XY deviation is 0!
        self.assertIn((15.0, 0.0, 14.0), res["points"])
        self.assertEqual(len(res["points"]), 3)

    def test_simplify_fails_cleanly_when_original_unsafe(self) -> None:
        unsafe_pts = [(0.0, 0.0, 10.0), (5.0, 0.0, 30.0)]  # 76 deg cliff
        res = simplify_and_verify_polyline(unsafe_pts, max_slope_deg=44.0)
        self.assertFalse(res["ok"])
        self.assertEqual(res["points"], [])
        self.assertEqual(res["reason"], "original_polyline_unsafe")


class IndoorAndPortalTests(unittest.TestCase):
    def test_portal_edge_forward_vs_reverse_one_way_block(self) -> None:
        portals = [
            PortalEdge(from_idx=20, to_idx=21, bidirectional=False, note="Wizard Sanctum exit"),
            PortalEdge(from_idx=5, to_idx=6, bidirectional=True, note="Two-way elevator"),
        ]

        # Forward traversal of one-way portal: allowed ONLY via portal handler, NEVER XY walk.
        fwd = check_portal_transition(20, True, portals)
        self.assertTrue(fwd["is_portal"])
        self.assertTrue(fwd["allowed"])
        self.assertFalse(fwd["walk_xy_allowed"])
        self.assertTrue(fwd["requires_portal_handler"])
        self.assertEqual(fwd["reason"], "portal_transition_required")

        # Reverse traversal of one-way portal: hard-blocked!
        rev = check_portal_transition(20, False, portals)
        self.assertTrue(rev["is_portal"])
        self.assertFalse(rev["allowed"])
        self.assertFalse(rev["walk_xy_allowed"])
        self.assertFalse(rev["requires_portal_handler"])
        self.assertEqual(rev["reason"], "portal_one_way_blocked")

        # Reverse traversal of bidirectional portal: allowed via portal handler, still no XY walk.
        bi_rev = check_portal_transition(5, False, portals)
        self.assertTrue(bi_rev["is_portal"])
        self.assertTrue(bi_rev["allowed"])
        self.assertFalse(bi_rev["walk_xy_allowed"])
        self.assertTrue(bi_rev["requires_portal_handler"])

        # Normal edge is walkable.
        normal = check_portal_transition(10, True, portals)
        self.assertFalse(normal["is_portal"])
        self.assertTrue(normal["allowed"])
        self.assertTrue(normal["walk_xy_allowed"])

    def test_stair_z_gate_enforces_tight_radius_no_strafe_no_simplify_and_retry_cap(self) -> None:
        spec = IndoorRouteSpec(
            key="theramore_mage_tower",
            map_id=1,
            waypoints_world=((0.0, 0.0, 20.0), (5.0, 0.0, 35.0)),
            default_arrival_radius_yd=2.5,  # intentionally loose to test hard cap
            default_detour_strafe=True,
            max_retries_per_step=5,  # intentionally loose to test hard cap
            no_simplify=False,
            z_gates=(
                ZGate(
                    z_min=31.8,
                    detour_strafe=True,  # stair gate MUST override to False
                    arrival_radius_yd=2.2,  # MUST be capped to <= 1.65
                    is_stair_gate=True,
                ),
            ),
        )

        # On spiral staircase (Z=35.0 >= 31.8): tight radius, no strafe, no simplify, retries <= 2.
        stair_c = resolve_indoor_step_constraints(spec, (5.0, 0.0, 35.0))
        self.assertEqual(stair_c["matched_z_gate"], 0)
        self.assertLessEqual(stair_c["arrival_radius_yd"], MAX_INDOOR_ARRIVAL_RADIUS_YD)
        self.assertFalse(stair_c["detour_strafe"])
        self.assertFalse(stair_c["allow_simplify"])
        self.assertLessEqual(stair_c["max_retries_per_step"], MAX_INDOOR_RETRIES_PER_STEP)

        # On ground floor (Z=20.0 < 31.8): default strafe allowed, still capped on indoor radius/retries.
        ground_c = resolve_indoor_step_constraints(spec, (0.0, 0.0, 20.0))
        self.assertIsNone(ground_c["matched_z_gate"])
        self.assertTrue(ground_c["detour_strafe"])
        self.assertLessEqual(ground_c["arrival_radius_yd"], MAX_INDOOR_ARRIVAL_RADIUS_YD)
        self.assertLessEqual(ground_c["max_retries_per_step"], MAX_INDOOR_RETRIES_PER_STEP)


class EdgeLinearizationTests(unittest.TestCase):
    def test_out_of_order_patrol_draft_edges_linearized_properly(self) -> None:
        # Waypoints inserted/deleted in 3D editor so physical array order != path order.
        # True path order is 0 -> 3 -> 1 -> 2.
        wps = [
            [0.0, 0.0, 10.0],   # 0
            [20.0, 0.0, 10.0],  # 1
            [30.0, 0.0, 10.0],  # 2
            [10.0, 0.0, 10.0],  # 3
        ]
        edges = [[0, 3], [3, 1], [1, 2]]
        ordered = linearize_draft_edges(wps, edges, loop=False)
        self.assertEqual(ordered, [wps[0], wps[3], wps[1], wps[2]])

        # Closed loop with closing edge [2, 0] and mixed-direction edit [1, 3] instead of [3, 1].
        loop_edges = [[0, 3], [1, 3], [1, 2], [2, 0]]
        loop_pts, order, closed = linearize_draft_edges_with_meta(wps, loop_edges, loop=True)
        self.assertTrue(closed)
        self.assertEqual(order, [0, 3, 1, 2])
        self.assertEqual(loop_pts, [wps[0], wps[3], wps[1], wps[2]])

    def test_malformed_edge_graphs_rejected(self) -> None:
        wps = [[0, 0, 0], [1, 0, 0], [2, 0, 0], [3, 0, 0]]
        # Open path rejected when loop=True.
        with self.assertRaises(RouteGuardError):
            linearize_draft_edges(wps, [[0, 1], [1, 2], [2, 3]], loop=True)
        # Branching graph (node 1 has degree 3) rejected.
        with self.assertRaises(RouteGuardError):
            linearize_draft_edges(wps, [[0, 1], [1, 2], [1, 3]], loop=False)
        # Disconnected components rejected.
        with self.assertRaises(RouteGuardError):
            linearize_draft_edges(wps, [[0, 1], [2, 3]], loop=False)
        # Self-loop rejected.
        with self.assertRaises(RouteGuardError):
            linearize_draft_edges(wps, [[0, 0]], loop=False)


if __name__ == "__main__":
    unittest.main()
