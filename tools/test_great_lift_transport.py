"""Offline unit tests for The Great Lift (11899 / GUID 16876) transport & 3-stage relay.

Covers:
  1. TransportAnimation.dbc interpolation, stationary windows, upper/lower Z heights.
  2. Anchor disambiguation (ignores Freewind Post 11899 GUID 16877 and North Great Lift 11898 GUID 16874).
  3. GreatLiftRideTracker state machine (down & up), land-navigation lock, CHNG_TRANSPORT guid=0 detach.
  4. Relative coordinate transform round-trip (world <-> transport local <-> reconstruct_transport_base).
  5. Board & disembark motion frame invariants (zero fall, zero forged landing packets, doorway alignment,
     stationary-window margin enforcement).
  6. Full 3-stage GreatLiftRelayRunner end-to-end offline dry run (Segment A -> Lift Down -> Segment C).
  7. Generated stage JSON continuity, Z reasonableness, polyline slope/Z validation, return_chunks,
     and patrol-draft/v1 schema validation for :8817 submission.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

from agent_wow_rectangle_return import return_chunks
from agent_wow_route_guard import validate_route_polyline
from agent_wow_worldstate import TYPEID_GAMEOBJECT
from great_lift_transport import (
    ELEVATOR_CAR_DECK_LOCAL_Z,
    ELEVATOR_STATION_WMO,
    FREEWIND_POST_11899_BASE_XYZO,
    GREAT_LIFT_11898_BASE_XYZO,
    GREAT_LIFT_11899_ANIMATION_NODES,
    GREAT_LIFT_11899_BASE_XYZO,
    GREAT_LIFT_11899_LOWER_CAR_Z,
    GREAT_LIFT_11899_LOWER_EXIT_XYZ,
    GREAT_LIFT_11899_LOWER_FLOOR_Z,
    GREAT_LIFT_11899_UPPER_CAR_Z,
    GREAT_LIFT_11899_UPPER_FLOOR_Z,
    GREAT_LIFT_11899_UPPER_STAGE_XYZ,
    GREAT_LIFT_CAR_11899_ROUTE,
    GreatLiftRideTracker,
    MOVEMENTFLAG_FORWARD,
    MOVEMENTFLAG_ONTRANSPORT,
    OPCODE_MOVE_CHANGE_TRANSPORT,
    OPCODE_MOVE_SET_FACING,
    OPCODE_MOVE_START_FORWARD,
    OPCODE_MOVE_STOP,
    PHASE_ABOARD,
    PHASE_ARRIVED_AT_DOCK,
    PHASE_BOARD_READY,
    PHASE_DISEMBARKED,
    PHASE_IDLE,
    PHASE_STAGED,
    find_live_transport_anchor,
    get_great_lift_leg,
    great_lift_11899_car_z,
    great_lift_11899_deck_z,
    interpolate_animation_dz,
    is_great_lift_stationary_at,
    reconstruct_transport_base,
    transport_local_to_world,
    world_to_transport_local,
)
from relay_taurajo_great_lift_shimmering_flats import (
    GREAT_LIFT_BOTTOM_EXIT,
    GREAT_LIFT_TOP_STAGE,
    GreatLiftRelayRunner,
    SEG_A_STAGE_ID,
    SEG_A_STAGE_PATH,
    SEG_C_STAGE_ID,
    SEG_C_STAGE_PATH,
    SHIMMERING_FLATS_ANCHOR,
    TARGET_SHIMMERING_STAGE_PATH,
    TAURAJO_ANCHOR,
    build_combined_relay_plan,
    make_relay_patrol_draft_v1,
    polyline_length_yd,
    validate_relay_draft,
)
from route_library_store import MAP_REGIONS, validate_draft


def _make_world(
    *,
    current_map: int = 1,
    self_xyzo: tuple[float, float, float, float],
    move_flags: int = 0,
    transport_guid: str | None = None,
    transport_local_xyzo: tuple[float, float, float, float] | None = None,
    in_combat: bool = False,
    transport_objs: list[dict] | None = None,
) -> dict:
    mv: dict = {
        "movement_flags": move_flags,
        "position_xyzo": list(self_xyzo),
    }
    if transport_guid is not None:
        mv["transport"] = {
            "guid": transport_guid,
            "local_xyzo": list(transport_local_xyzo or (0.0, 0.0, 0.0, 0.0)),
        }
    return {
        "current_map": current_map,
        "transfer_pending": False,
        "self": {
            "guid": "14",
            "in_combat": in_combat,
            "movement": mv,
        },
        "visible_objects": list(transport_objs or []),
        "event_log": [],
    }


def _make_lift_go(
    guid: str,
    entry: int,
    pos_xyzo: tuple[float, float, float, float],
    progress_ms: int,
    *,
    display_id: int = 360,
    last_seq: int = 10,
) -> dict:
    return {
        "guid": guid,
        "type_id": TYPEID_GAMEOBJECT,
        "entry": entry,
        "display_id": display_id,
        "fields": {"3": entry, "8": display_id},
        "last_seq": last_seq,
        "movement": {
            "position_xyzo": list(pos_xyzo),
            "transport_progress_ms": progress_ms,
        },
    }


class GreatLiftAnimationAndTransformTests(unittest.TestCase):
    def test_dbc_animation_stops_and_heights(self):
        self.assertEqual(GREAT_LIFT_11899_ANIMATION_NODES[0], (0, 0.0))
        self.assertEqual(GREAT_LIFT_11899_ANIMATION_NODES[-1], (30000, 0.0))
        # Lower stop [0, 5000] ms
        for ms in (0, 1000, 2500, 4999, 5000):
            self.assertAlmostEqual(interpolate_animation_dz(ms), 0.0, places=6)
            self.assertAlmostEqual(great_lift_11899_car_z(ms), GREAT_LIFT_11899_LOWER_CAR_Z, places=5)
            self.assertTrue(is_great_lift_stationary_at(ms, "lower"))
            self.assertFalse(is_great_lift_stationary_at(ms, "upper"))
        # Upper stop [15000, 20000] ms
        for ms in (15000, 16500, 18000, 19999, 20000):
            self.assertAlmostEqual(interpolate_animation_dz(ms), 129.55368, places=5)
            self.assertAlmostEqual(great_lift_11899_car_z(ms), GREAT_LIFT_11899_UPPER_CAR_Z, places=5)
            self.assertTrue(is_great_lift_stationary_at(ms, "upper"))
            self.assertFalse(is_great_lift_stationary_at(ms, "lower"))
        # Mid-descent monotonic drop between 20000 and 30000
        z_22 = great_lift_11899_car_z(22000)
        z_25 = great_lift_11899_car_z(25000)
        z_28 = great_lift_11899_car_z(28000)
        self.assertGreater(GREAT_LIFT_11899_UPPER_CAR_Z, z_22)
        self.assertGreater(z_22, z_25)
        self.assertGreater(z_25, z_28)
        self.assertGreater(z_28, GREAT_LIFT_11899_LOWER_CAR_Z)
        # Deck offset matches Elevatorcar.m2.vmo (local_z = 0.039980)
        self.assertAlmostEqual(
            great_lift_11899_deck_z(16500) - great_lift_11899_car_z(16500),
            ELEVATOR_CAR_DECK_LOCAL_Z,
            places=6,
        )
        # Nearly flush static WMO transitions (no drop / no ceiling clip)
        self.assertAlmostEqual(great_lift_11899_deck_z(16500) - GREAT_LIFT_11899_UPPER_FLOOR_Z, 0.13004, places=4)
        self.assertAlmostEqual(great_lift_11899_deck_z(1500) - GREAT_LIFT_11899_LOWER_FLOOR_Z, 0.07400, places=4)

    def test_world_local_roundtrip_and_base_reconstruction(self):
        base_upper = (
            GREAT_LIFT_11899_BASE_XYZO[0],
            GREAT_LIFT_11899_BASE_XYZO[1],
            GREAT_LIFT_11899_UPPER_CAR_Z,
            GREAT_LIFT_11899_BASE_XYZO[3],
        )
        sample_world = (-4668.90, -1850.30, GREAT_LIFT_11899_UPPER_CAR_Z + ELEVATOR_CAR_DECK_LOCAL_Z, 2.792527)
        local = world_to_transport_local(sample_world, base_upper)
        self.assertAlmostEqual(local[2], ELEVATOR_CAR_DECK_LOCAL_Z, places=6)
        back_world = transport_local_to_world(local, base_upper)
        for a, b in zip(sample_world[:3], back_world[:3]):
            self.assertAlmostEqual(a, b, places=5)
        self.assertAlmostEqual(sample_world[3] % math.tau, back_world[3] % math.tau, places=5)
        recon_base = reconstruct_transport_base(sample_world, local)
        for a, b in zip(base_upper[:3], recon_base[:3]):
            self.assertAlmostEqual(a, b, places=5)
        self.assertAlmostEqual(base_upper[3] % math.tau, recon_base[3] % math.tau, places=5)


class GreatLiftRideTrackerTests(unittest.TestCase):
    def test_disambiguates_freewind_post_and_north_car(self):
        tracker = GreatLiftRideTracker("down")
        freewind_11899 = _make_lift_go("1687700", 11899, FREEWIND_POST_11899_BASE_XYZO, 16500)
        north_11898 = _make_lift_go("1687400", 11898, GREAT_LIFT_11898_BASE_XYZO, 16500)
        south_11899 = _make_lift_go("1687600", 11899, GREAT_LIFT_11899_BASE_XYZO, 16500, last_seq=25)
        stage = tracker.leg.board_stage_xyzo

        # Wrong instances must NEVER match
        w_wrong = _make_world(self_xyzo=stage, transport_objs=[freewind_11899, north_11898])
        self.assertIsNone(find_live_transport_anchor(w_wrong, GREAT_LIFT_CAR_11899_ROUTE))
        st = tracker.update(w_wrong, now_monotonic_ms=1000)
        self.assertEqual(st["phase"], PHASE_STAGED)
        self.assertFalse(st["ready_to_board"])

        # Real South Great Lift 11899 matches uniquely even when all three are visible
        w_all = _make_world(self_xyzo=stage, transport_objs=[freewind_11899, north_11898, south_11899])
        anchor = find_live_transport_anchor(w_all, GREAT_LIFT_CAR_11899_ROUTE, observed_monotonic_ms=1000)
        self.assertIsNotNone(anchor)
        self.assertEqual(anchor.guid, "1687600")
        st = tracker.update(w_all, now_monotonic_ms=1000)
        self.assertEqual(st["phase"], PHASE_BOARD_READY)
        self.assertTrue(st["ready_to_board"])
        self.assertEqual(st["transport_guid"], "1687600")

    def test_down_ride_phase_machine_and_land_lock(self):
        tracker = GreatLiftRideTracker("barrens_to_thousand_needles")
        self.assertEqual(tracker.leg.direction, "down")
        stage = tracker.leg.board_stage_xyzo
        lift = _make_lift_go("1687601", 11899, GREAT_LIFT_11899_BASE_XYZO, 10000, last_seq=10)

        # Off-stage -> IDLE
        st = tracker.update(_make_world(self_xyzo=(-4650.0, -1850.0, 85.32, 2.79), transport_objs=[lift]), now_monotonic_ms=1000)
        self.assertEqual(st["phase"], PHASE_IDLE)

        # On-stage while lift is ascending (phase=10000ms) -> STAGED (not board ready)
        st = tracker.update(_make_world(self_xyzo=stage, transport_objs=[lift]), now_monotonic_ms=1000)
        self.assertEqual(st["phase"], PHASE_STAGED)
        self.assertFalse(st["ready_to_board"])
        self.assertFalse(st["block_land_navigation"])

        # Lift reaches upper board window [16000, 17200]: 10000 + (7500 - 1000) = 16500ms -> BOARD_READY
        st = tracker.update(_make_world(self_xyzo=stage, transport_objs=[lift]), now_monotonic_ms=7500)
        self.assertEqual(st["phase"], PHASE_BOARD_READY)
        self.assertTrue(st["ready_to_board"])

        # Boarded at upper stop -> ABOARD, land navigation locked
        aboard_upper = (
            GREAT_LIFT_11899_BASE_XYZO[0],
            GREAT_LIFT_11899_BASE_XYZO[1],
            great_lift_11899_deck_z(17500),
            stage[3],
        )
        st = tracker.update(
            _make_world(
                self_xyzo=aboard_upper,
                move_flags=MOVEMENTFLAG_ONTRANSPORT,
                transport_guid="1687601",
                transport_local_xyzo=(0.0, 0.0, ELEVATOR_CAR_DECK_LOCAL_Z, 2.975),
                transport_objs=[lift],
            ),
            now_monotonic_ms=8500,  # phase=17500ms (still upper stop)
        )
        self.assertEqual(st["phase"], PHASE_ABOARD)
        self.assertTrue(st["block_land_navigation"])
        self.assertFalse(st["ready_to_disembark"])

        # Mid-descent (phase=25000ms -> now=16000ms): MUST stay ABOARD, NEVER ready_to_disembark!
        st = tracker.update(
            _make_world(
                self_xyzo=(GREAT_LIFT_11899_BASE_XYZO[0], GREAT_LIFT_11899_BASE_XYZO[1], great_lift_11899_deck_z(25000), stage[3]),
                move_flags=MOVEMENTFLAG_ONTRANSPORT,
                transport_guid="1687601",
                transport_local_xyzo=(0.0, 0.0, ELEVATOR_CAR_DECK_LOCAL_Z, 2.975),
                transport_objs=[lift],
            ),
            now_monotonic_ms=16000,
        )
        self.assertEqual(st["phase"], PHASE_ABOARD)
        self.assertFalse(st["ready_to_disembark"])
        self.assertTrue(st["block_land_navigation"])

        # Lower stop exit window [1000, 2200]: (10000 + 21500) % 30000 = 1500ms -> ARRIVED_AT_DOCK
        st = tracker.update(
            _make_world(
                self_xyzo=(GREAT_LIFT_11899_BASE_XYZO[0], GREAT_LIFT_11899_BASE_XYZO[1], great_lift_11899_deck_z(1500), stage[3]),
                move_flags=MOVEMENTFLAG_ONTRANSPORT,
                transport_guid="1687601",
                transport_local_xyzo=(0.0, 0.0, ELEVATOR_CAR_DECK_LOCAL_Z, 2.975),
                transport_objs=[lift],
            ),
            now_monotonic_ms=22500,
        )
        self.assertEqual(st["phase"], PHASE_ARRIVED_AT_DOCK)
        self.assertTrue(st["ready_to_disembark"])
        self.assertTrue(st["block_land_navigation"])

        # CHNG_TRANSPORT detach frame (ONTRANSPORT + guid='0') -> DISEMBARKED, land unlocked!
        st = tracker.update(
            _make_world(
                self_xyzo=tracker.leg.exit_stage_xyzo,
                move_flags=MOVEMENTFLAG_ONTRANSPORT,
                transport_guid="0",
            ),
            now_monotonic_ms=23600,
        )
        self.assertEqual(st["phase"], PHASE_DISEMBARKED)
        self.assertFalse(st["block_land_navigation"])
        self.assertTrue(st["disembarked"])

    def test_board_and_disembark_motion_frames_invariants(self):
        tracker = GreatLiftRideTracker("down")
        # Must reject boarding outside [16000, 17200]
        with self.assertRaises(ValueError):
            tracker.plan_board_motion(19500, "1687601")
        with self.assertRaises(ValueError):
            tracker.plan_board_motion(1500, "1687601")

        b_frames = tracker.plan_board_motion(16400, "1687601")
        self.assertEqual(b_frames[0].opcode, OPCODE_MOVE_START_FORWARD)
        self.assertEqual(b_frames[0].movement_flags, MOVEMENTFLAG_FORWARD)
        self.assertIsNone(b_frames[0].transport_guid)
        # Must NEVER emit a forged landing opcode (0xC9)
        self.assertTrue(all(f.opcode != 0xC9 for f in b_frames))
        bind_f = next(f for f in b_frames if f.opcode == OPCODE_MOVE_CHANGE_TRANSPORT)
        self.assertEqual(bind_f.transport_guid, "1687601")
        self.assertTrue(bool(bind_f.movement_flags & MOVEMENTFLAG_ONTRANSPORT))
        self.assertAlmostEqual(bind_f.local_xyzo[2], ELEVATOR_CAR_DECK_LOCAL_Z, places=5)
        self.assertEqual(b_frames[-1].opcode, OPCODE_MOVE_STOP)
        self.assertEqual(b_frames[-1].movement_flags, MOVEMENTFLAG_ONTRANSPORT)
        self.assertLess(math.hypot(b_frames[-1].local_xyzo[0], b_frames[-1].local_xyzo[1]), 0.05)

        # Must reject disembarking outside [1000, 2200]
        with self.assertRaises(ValueError):
            tracker.plan_disembark_motion(4800, "1687601")

        d_frames = tracker.plan_disembark_motion(1400, "1687601")
        self.assertEqual(d_frames[0].opcode, OPCODE_MOVE_SET_FACING)
        self.assertEqual(d_frames[0].movement_flags, MOVEMENTFLAG_ONTRANSPORT)
        self.assertEqual(d_frames[1].opcode, OPCODE_MOVE_START_FORWARD)
        self.assertTrue(all(f.opcode != 0xC9 for f in d_frames))
        detach_f = next(f for f in d_frames if f.opcode == OPCODE_MOVE_CHANGE_TRANSPORT)
        self.assertEqual(detach_f.transport_guid, "0")
        # Asq #333 invariant: detach frame carries absolute world XYZO in local slot
        self.assertEqual(detach_f.local_xyzo, detach_f.world_xyzo)
        self.assertEqual(detach_f.support_surface, ELEVATOR_STATION_WMO)
        self.assertEqual(d_frames[-1].opcode, OPCODE_MOVE_STOP)
        self.assertEqual(d_frames[-1].movement_flags, 0)
        self.assertLess(math.dist(d_frames[-1].world_xyzo[:3], GREAT_LIFT_11899_LOWER_EXIT_XYZ), 0.001)

    def test_up_leg_aliases_and_windows(self):
        _, leg_up = get_great_lift_leg("thousand_needles_to_barrens")
        self.assertEqual(leg_up.direction, "up")
        self.assertEqual(leg_up.board_phase_window_ms, (1000, 2200))
        self.assertEqual(leg_up.exit_phase_window_ms, (16000, 17200))
        tracker_up = GreatLiftRideTracker("up")
        bf = tracker_up.plan_board_motion(1500, "1687601")
        df = tracker_up.plan_disembark_motion(16500, "1687601")
        self.assertLess(math.dist(df[-1].world_xyzo[:3], GREAT_LIFT_11899_UPPER_STAGE_XYZ), 0.001)
        self.assertEqual(bf[-1].opcode, OPCODE_MOVE_STOP)


class CombinedRelayAndAssetsTests(unittest.TestCase):
    def test_three_stage_runner_offline_dry_run(self):
        _, leg = get_great_lift_leg("down")
        lift = _make_lift_go("1687699", 11899, GREAT_LIFT_11899_BASE_XYZO, 15500, last_seq=50)
        # Simulated worldstate timeline across ticks
        timeline = [
            # Waiting at upper stage before board window (phase=15500ms)
            (_make_world(self_xyzo=leg.board_stage_xyzo, transport_objs=[lift]), 1000),
            # Upper board window opens (phase=16500ms)
            (_make_world(self_xyzo=leg.board_stage_xyzo, transport_objs=[lift]), 2000),
            # Mid-descent aboard (phase=24500ms)
            (
                _make_world(
                    self_xyzo=(GREAT_LIFT_11899_BASE_XYZO[0], GREAT_LIFT_11899_BASE_XYZO[1], great_lift_11899_deck_z(24500), leg.board_stage_xyzo[3]),
                    move_flags=MOVEMENTFLAG_ONTRANSPORT,
                    transport_guid="1687699",
                    transport_local_xyzo=(0.0, 0.0, ELEVATOR_CAR_DECK_LOCAL_Z, 2.975),
                    transport_objs=[lift],
                ),
                10000,
            ),
            # Lower arrival window opens (phase=(15500+16000)%30000=1500ms)
            (
                _make_world(
                    self_xyzo=(GREAT_LIFT_11899_BASE_XYZO[0], GREAT_LIFT_11899_BASE_XYZO[1], great_lift_11899_deck_z(1500), leg.board_stage_xyzo[3]),
                    move_flags=MOVEMENTFLAG_ONTRANSPORT,
                    transport_guid="1687699",
                    transport_local_xyzo=(0.0, 0.0, ELEVATOR_CAR_DECK_LOCAL_Z, 2.975),
                    transport_objs=[lift],
                ),
                17000,
            ),
            # Cleanly disembarked on static lower WMO floor
            (_make_world(self_xyzo=leg.exit_stage_xyzo, move_flags=0), 18500),
        ]
        idx = {"i": 0}
        sent: list[tuple[str, int]] = []
        land_calls: list[str] = []

        def walk_land(stage_id: str, start: list[float], goal: list[float]):
            land_calls.append(stage_id)
            yaw = leg.board_stage_xyzo[3] if stage_id == SEG_A_STAGE_ID else 0.0
            return (goal[0], goal[1], goal[2], yaw)

        def read_world():
            item = timeline[min(idx["i"], len(timeline) - 1)]
            idx["i"] += 1
            return item

        def send_frames(kind: str, frames: list):
            sent.append((kind, len(frames)))

        runner = GreatLiftRelayRunner(
            walk_land_fn=walk_land,
            read_world_fn=read_world,
            send_lift_frames_fn=send_frames,
        )
        res = runner.execute()
        self.assertTrue(res.completed)
        self.assertEqual(land_calls, [SEG_A_STAGE_ID, SEG_C_STAGE_ID])
        self.assertEqual(
            res.stage_history,
            ["segment_a_done", "segment_b_boarded", "segment_b_disembark_sent", "segment_b_disembarked", "segment_c_done"],
        )
        self.assertEqual([k for k, _ in sent], ["board", "disembark"])
        self.assertGreaterEqual(res.board_frames, 4)
        self.assertGreaterEqual(res.disembark_frames, 4)
        self.assertLess(math.dist(res.final_position_xyzo[:3], SHIMMERING_FLATS_ANCHOR), 0.001)

    def test_generated_stage_assets_continuity_z_and_schema(self):
        self.assertTrue(SEG_A_STAGE_PATH.is_file(), f"missing {SEG_A_STAGE_PATH}")
        self.assertTrue(SEG_C_STAGE_PATH.is_file(), f"missing {SEG_C_STAGE_PATH}")
        seg_a = json.loads(SEG_A_STAGE_PATH.read_text(encoding="utf-8"))
        seg_c = json.loads(SEG_C_STAGE_PATH.read_text(encoding="utf-8"))
        shim = json.loads(TARGET_SHIMMERING_STAGE_PATH.read_text(encoding="utf-8"))

        # Exact 0.000 yd handoffs across all 3 segments + target Shimmering Flats stage
        self.assertLess(math.dist(seg_a["login_anchor"], TAURAJO_ANCHOR), 1e-4)
        self.assertLess(math.dist(seg_a["goal"], GREAT_LIFT_TOP_STAGE), 1e-4)
        self.assertLess(math.dist(seg_a["base"]["out"][0], TAURAJO_ANCHOR), 1e-4)
        self.assertLess(math.dist(seg_a["base"]["out"][-1], GREAT_LIFT_TOP_STAGE), 1e-4)

        self.assertLess(math.dist(seg_c["login_anchor"], GREAT_LIFT_BOTTOM_EXIT), 1e-4)
        self.assertLess(math.dist(seg_c["goal"], shim["login_anchor"]), 1e-4)
        self.assertLess(math.dist(seg_c["base"]["out"][0], GREAT_LIFT_BOTTOM_EXIT), 1e-4)
        self.assertLess(math.dist(seg_c["base"]["out"][-1], shim["login_anchor"]), 1e-4)

        # Polyline slope, Z step, Z range, and return_chunks checks
        for name, spec, map_key, z_lo, z_hi in (
            ("seg_a", seg_a, "barrens", 75.0, 110.0),
            ("seg_c", seg_c, "thousand-needles", -75.0, -25.0),
        ):
            out_pts = spec["base"]["out"]
            back_pts = spec["base"]["back"]
            self.assertGreater(len(out_pts), 500)
            self.assertTrue(all(z_lo <= p[2] <= z_hi and all(math.isfinite(v) for v in p) for p in out_pts), name)
            self.assertTrue(all(z_lo <= p[2] <= z_hi and all(math.isfinite(v) for v in p) for p in back_pts), name)
            chk_out = validate_route_polyline(out_pts, max_slope_deg=35.0, max_z_step_yd=2.5, loop=False)
            chk_back = validate_route_polyline(back_pts, max_slope_deg=35.0, max_z_step_yd=2.5, loop=False)
            self.assertTrue(chk_out["ok"], f"{name} out: {chk_out}")
            self.assertTrue(chk_back["ok"], f"{name} back: {chk_back}")
            return_chunks([dict(zip("xyz", p)) for p in out_pts], spec["login_anchor"], spec["goal"])
            return_chunks([dict(zip("xyz", p)) for p in back_pts], spec["goal"], spec["login_anchor"])
            # Average spacing ~5 yd
            avg_step = polyline_length_yd(out_pts) / (len(out_pts) - 1)
            self.assertTrue(4.0 <= avg_step <= 5.5, f"{name} avg_step={avg_step}")
            # patrol-draft/v1 schema valid for :8817 route library
            draft = make_relay_patrol_draft_v1(map_key, out_pts)
            validate_relay_draft(draft, map_key)
            if map_key in MAP_REGIONS:
                validate_draft(draft, map_key)
            self.assertFalse(draft["loop"])
            self.assertEqual(len(draft["edges"]), len(draft["waypoints"]) - 1)

        # Segment C strictly zero hostile blockers
        self.assertEqual(seg_c["hazard_avoidance"]["hostile_blockers_5yd"], 0)
        self.assertEqual(seg_c["hazard_avoidance"]["hostile_blockers_dense"], 0)
        self.assertEqual(seg_c["hazard_avoidance"]["strict_hostile_violations"], [])

        # Combined plan metadata matches
        plan = build_combined_relay_plan()
        self.assertEqual(len(plan["segments"]), 3)
        self.assertEqual(plan["segments"][1]["entry"], 11899)
        self.assertEqual(plan["segments"][1]["db_guid"], 16876)


if __name__ == "__main__":
    unittest.main()
