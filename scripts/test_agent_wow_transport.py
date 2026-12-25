"""Unit tests for the reusable non-GM transport registry & arrival tracker (G-09)."""
from __future__ import annotations

import math
from pathlib import Path
import sys
import unittest

SCRIPTS = Path(__file__).resolve().parent
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from agent_wow_transport import (
    MOVEMENTFLAG_ONTRANSPORT,
    PHASE_ABOARD,
    PHASE_ARRIVED_AT_DOCK,
    PHASE_BOARD_READY,
    PHASE_CROSS_MAP_CONFIRMED,
    PHASE_DISEMBARKED,
    PHASE_IDLE,
    PHASE_STAGED,
    PHASE_TRANSFERRING,
    TRANSPORT_ROUTES,
    TransportRideTracker,
    angular_diff_rad,
    berth_matches,
    compute_transport_phase_ms,
    find_live_transport_anchor,
    find_transport_leg,
    get_transport_leg,
    get_transport_route,
    is_phase_in_window,
    reconstruct_transport_base,
)
from agent_wow_worldstate import TYPEID_GAMEOBJECT


def _make_world(
    *,
    current_map: int,
    self_xyzo: tuple[float, float, float, float],
    move_flags: int = 0,
    transport_guid: str | None = None,
    transport_local_xyzo: tuple[float, float, float, float] | None = None,
    transfer_pending: bool = False,
    in_combat: bool = False,
    transport_obj: dict | None = None,
    transport_passenger: dict | None = None,
    event_log: list[dict] | None = None,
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
    vis = []
    if transport_obj is not None:
        vis.append(transport_obj)
    out: dict = {
        "current_map": current_map,
        "transfer_pending": transfer_pending,
        "self": {
            "guid": "10",
            "in_combat": in_combat,
            "movement": mv,
        },
        "visible_objects": vis,
        "event_log": list(event_log or []),
    }
    if transport_passenger is not None:
        out["transport_passenger"] = dict(transport_passenger)
    return out


def _make_transport_go(
    guid: str,
    entry: int,
    display_id: int,
    pos_xyzo: tuple[float, float, float, float],
    progress_ms: int,
    *,
    period_ms: int | None = None,
    last_seq: int = 10,
) -> dict:
    fields = {"3": entry, "8": display_id}
    if period_ms is not None:
        fields["16"] = period_ms
    return {
        "guid": guid,
        "type_id": TYPEID_GAMEOBJECT,
        "entry": entry,
        "display_id": display_id,
        "fields": fields,
        "last_seq": last_seq,
        "movement": {
            "position_xyzo": list(pos_xyzo),
            "transport_progress_ms": progress_ms,
        },
    }


class TransportRegistryTests(unittest.TestCase):
    def test_registry_covers_all_three_verified_routes_and_directions(self):
        self.assertEqual(
            set(TRANSPORT_ROUTES.keys()),
            {
                "thunder_bluff_lift_4170",
                "ratchet_booty_bay_ship_20808",
                "durotar_tirisfal_zeppelin_164871",
            },
        )
        # Lookup by integer entry and direction aliases
        r_lift, leg_down = get_transport_leg(4170, "down")
        self.assertEqual((r_lift.display_id, r_lift.period_ms, r_lift.cross_map), (360, 30033, False))
        self.assertEqual((leg_down.board_mode, leg_down.exit_mode), ("forward", "strafe_right"))
        _, leg_up = get_transport_leg(4170, "up")
        self.assertEqual((leg_up.board_mode, leg_up.exit_mode), ("forward", "strafe_left"))

        r_ship, leg_ship_out = get_transport_leg(20808, "outbound")
        self.assertEqual((r_ship.display_id, r_ship.period_ms, r_ship.cross_map), (3015, 231110, True))
        self.assertEqual((leg_ship_out.board_mode, leg_ship_out.exit_mode), ("forward", "forward"))
        self.assertEqual((leg_ship_out.from_map, leg_ship_out.to_map), (1, 0))

        r_zep, leg_zep_out = get_transport_leg(164871, "durotar_to_tirisfal")
        self.assertEqual((r_zep.display_id, r_zep.period_ms, r_zep.cross_map), (3031, 239262, True))
        self.assertEqual((leg_zep_out.board_mode, leg_zep_out.exit_mode), ("strafe_right", "strafe_left"))
        self.assertEqual((leg_zep_out.from_map, leg_zep_out.to_map), (1, 0))

        # Spatial leg lookup picks Ratchet ship near Ratchet and Durotar zeppelin near Orgrimmar
        found_ship = find_transport_leg(1, 0, near_xyz=(-994.0, -3829.0, 5.6))
        self.assertIsNotNone(found_ship)
        self.assertEqual(found_ship[0].entry, 20808)
        found_zep = find_transport_leg(1, 0, near_xyz=(1322.0, -4652.0, 53.8))
        self.assertIsNotNone(found_zep)
        self.assertEqual(found_zep[0].entry, 164871)

        with self.assertRaises(KeyError):
            get_transport_route(999999)
        with self.assertRaises(KeyError):
            get_transport_leg(4170, "sideways")

    def test_phase_math_wraparound_and_base_reconstruction(self):
        self.assertLess(angular_diff_rad(6.28317, 0.00001), 1e-4)
        self.assertEqual(compute_transport_phase_ms(29000, 1000, 3033, 30033), 1000)
        self.assertTrue(is_phase_in_window(55000, (50000, 65000), 239262))
        self.assertFalse(is_phase_in_window(70000, (50000, 65000), 239262))
        self.assertTrue(is_phase_in_window(500, (29500, 1000), 30033))

        # Reconstruct Booty Bay ship berth from docs/271 observed passenger deck position
        # Deck world (-14271.509, 589.12744, 6.09897, 4.389887), local (-3.930, -7.914, 6.099, 1.57082)
        recon = reconstruct_transport_base(
            (-14271.509, 589.12744, 6.09897, 4.389887),
            (-3.930, -7.914, 6.099, 1.5708226),
            fixed_z=0.0,
        )
        self.assertTrue(berth_matches(recon, (-14277.7451, 582.86615, 0.0, 2.8190644), max_xyz_dist=0.05, max_yaw_diff=0.01))

    def test_lift_4170_disambiguates_4171_and_tracks_down_ride(self):
        tracker = TransportRideTracker(4170, "down")
        # Nearby wrong lift (4171 / different base) must be ignored
        wrong_lift = _make_transport_go("777", 4170, 360, (-1200.0, 100.0, 130.08, -1.07338), 1500)
        right_lift = _make_transport_go("417001", 4170, 360, (-1286.24, 189.72, 130.08, -1.07338), 1200, last_seq=20)
        stage = tracker.leg.board_stage_xyzo

        w_wrong = _make_world(current_map=1, self_xyzo=stage, transport_obj=wrong_lift)
        self.assertIsNone(find_live_transport_anchor(w_wrong, tracker.route))
        st = tracker.update(w_wrong, now_monotonic_ms=1000)
        self.assertEqual(st["phase"], PHASE_STAGED)
        self.assertFalse(st["ready_to_board"])

        # Right lift arrives in upper board window [1150, 2050]
        w_ready = _make_world(current_map=1, self_xyzo=stage, transport_obj=right_lift)
        st = tracker.update(w_ready, now_monotonic_ms=1300)
        self.assertEqual(st["phase"], PHASE_BOARD_READY)
        self.assertTrue(st["ready_to_board"])
        self.assertEqual(st["transport_guid"], "417001")

        # Boarded at upper stop: land navigation locked
        w_aboard = _make_world(
            current_map=1,
            self_xyzo=(-1286.24, 189.72, 130.12, 3.17),
            move_flags=MOVEMENTFLAG_ONTRANSPORT,
            transport_guid="417001",
            transport_local_xyzo=(0.06, 0.0, 0.04, 3.17),
            transport_obj=right_lift,
        )
        st = tracker.update(w_aboard, now_monotonic_ms=5000)
        self.assertEqual(st["phase"], PHASE_ABOARD)
        self.assertTrue(st["block_land_navigation"])
        self.assertFalse(st["ready_to_disembark"])

        # Lower stop arrival window [16100, 16800]: progress 1200 + (16500-1300) = 16400ms
        st = tracker.update(w_aboard, now_monotonic_ms=16500)
        self.assertEqual(st["phase"], PHASE_ARRIVED_AT_DOCK)
        self.assertTrue(st["ready_to_disembark"])
        self.assertEqual(tracker.disembark_plan()["exit_mode"], "strafe_right")

        # CHNG_TRANSPORT disembark frame (ONTRANSPORT + guid=0) -> cleared -> DISEMBARKED
        w_exit = _make_world(
            current_map=1,
            self_xyzo=(-1282.24, 182.79, 68.55182, 0.52),
            move_flags=MOVEMENTFLAG_ONTRANSPORT,
            transport_guid="0",
        )
        st = tracker.update(w_exit, now_monotonic_ms=17500)
        self.assertEqual(st["phase"], PHASE_DISEMBARKED)
        self.assertFalse(st["block_land_navigation"])

    def test_ship_20808_cross_map_never_docks_before_transport_arrival_and_berth(self):
        tracker = TransportRideTracker(20808, "ratchet_to_booty_bay")
        ship_ratchet = _make_transport_go(
            "208081", 20808, 3015,
            (-1005.6134, -3841.6477, 0.0, 2.6234884),
            50000, period_ms=231110, last_seq=50,
        )
        # Stage & board at Ratchet
        w_ready = _make_world(current_map=1, self_xyzo=tracker.leg.board_stage_xyzo, transport_obj=ship_ratchet)
        st = tracker.update(w_ready, now_monotonic_ms=10000)
        self.assertEqual(st["phase"], PHASE_BOARD_READY)

        # Boarded ship at Ratchet
        w_aboard = _make_world(
            current_map=1,
            self_xyzo=(-998.2799, -3836.7185, 6.09897, 4.194285),
            move_flags=MOVEMENTFLAG_ONTRANSPORT,
            transport_guid="208081",
            transport_local_xyzo=(-3.930, -7.914, 6.099, 1.5708),
            transport_obj=ship_ratchet,
        )
        st = tracker.update(w_aboard, now_monotonic_ms=12000)
        self.assertEqual(st["phase"], PHASE_ABOARD)

        # Mid-transfer (SMSG_TRANSFER_PENDING / NEW_WORLD local)
        w_xfer = _make_world(
            current_map=0,
            self_xyzo=(-3.930, -7.914, 6.099, 1.5708),
            move_flags=MOVEMENTFLAG_ONTRANSPORT,
            transport_guid="208081",
            transfer_pending=True,
            transport_passenger={"map": 0, "orig_map": 1, "transport_entry": 20808, "local_xyzo": [-3.930, -7.914, 6.099, 1.5708]},
        )
        st = tracker.update(w_xfer, now_monotonic_ms=70000)
        self.assertEqual(st["phase"], PHASE_TRANSFERRING)
        self.assertFalse(st["ready_to_disembark"])
        self.assertTrue(st["block_land_navigation"])

        # Arrived in Map 0 mid-ocean (transport_arrival emitted, but NOT in dock phase / NOT at berth!)
        ship_ocean = _make_transport_go(
            "208081", 20808, 3015,
            (-14000.0, 200.0, 0.0, 2.8190644),
            125000, period_ms=231110, last_seq=200,
        )
        w_ocean = _make_world(
            current_map=0,
            self_xyzo=(-13993.7, 206.2, 6.09897, 4.389887),
            move_flags=MOVEMENTFLAG_ONTRANSPORT,
            transport_guid="208081",
            transport_local_xyzo=(-3.930, -7.914, 6.099, 1.5708226),
            transfer_pending=False,
            transport_obj=ship_ocean,
            transport_passenger={"map": 0, "orig_map": 1, "transport_entry": 20808, "local_xyzo": [-3.930, -7.914, 6.099, 1.5708226]},
            event_log=[{"sequence": 201, "kind": "transport_arrival", "transport_guid": "208081", "map": 0}],
        )
        st = tracker.update(w_ocean, now_monotonic_ms=85000)
        self.assertEqual(st["phase"], PHASE_CROSS_MAP_CONFIRMED)
        self.assertTrue(st["cross_map_confirmed"])
        self.assertFalse(st["ready_to_disembark"])

        # Ship reaches Booty Bay berth in exit window [166000, 178000] (125000 + 45000 = 170000ms)
        w_docked = _make_world(
            current_map=0,
            self_xyzo=(-14271.509, 589.12744, 6.09897, 4.389887),
            move_flags=MOVEMENTFLAG_ONTRANSPORT,
            transport_guid="208081",
            transport_local_xyzo=(-3.930, -7.914, 6.099, 1.5708226),
            transfer_pending=False,
            transport_obj=ship_ocean,
            transport_passenger={"map": 0, "orig_map": 1, "transport_entry": 20808, "local_xyzo": [-3.930, -7.914, 6.099, 1.5708226]},
            event_log=[{"sequence": 201, "kind": "transport_arrival", "transport_guid": "208081", "map": 0}],
        )
        st = tracker.update(w_docked, now_monotonic_ms=130000)
        self.assertEqual(st["phase"], PHASE_ARRIVED_AT_DOCK)
        self.assertTrue(st["ready_to_disembark"])
        self.assertEqual(tracker.disembark_plan()["exit_mode"], "forward")

        # Walked off ship onto Booty Bay pier
        w_pier = _make_world(
            current_map=0,
            self_xyzo=(-14278.500, 568.20760, 6.431036, 4.389887),
            move_flags=0,
        )
        st = tracker.update(w_pier, now_monotonic_ms=134000)
        self.assertEqual(st["phase"], PHASE_DISEMBARKED)
        self.assertFalse(st["block_land_navigation"])
        self.assertAlmostEqual(st["disembark_position_xyzo"][2], 6.431036, places=4)

    def test_zeppelin_164871_uses_strafe_right_board_and_strafe_left_exit(self):
        tracker = TransportRideTracker(164871, "durotar_to_tirisfal")
        self.assertEqual(tracker.board_plan()["board_mode"], "strafe_right")
        self.assertEqual(tracker.disembark_plan()["exit_mode"], "strafe_left")

        zep_durotar = _make_transport_go(
            "16487101", 164871, 3031,
            (1318.1068, -4658.0469, 71.86043, 4.807300),
            55000, period_ms=239262, last_seq=10,
        )
        st = tracker.update(
            _make_world(current_map=1, self_xyzo=tracker.leg.board_stage_xyzo, transport_obj=zep_durotar),
            now_monotonic_ms=1000,
        )
        self.assertEqual(st["phase"], PHASE_BOARD_READY)

        # Boarded at Durotar
        st = tracker.update(
            _make_world(
                current_map=1,
                self_xyzo=(1314.5802, -4653.258, 54.12625, 4.807300),
                move_flags=MOVEMENTFLAG_ONTRANSPORT,
                transport_guid="16487101",
                transport_local_xyzo=(-5.10, -3.05, -17.734, 0.0),
                transport_obj=zep_durotar,
            ),
            now_monotonic_ms=2500,
        )
        self.assertEqual(st["phase"], PHASE_ABOARD)

        # Crossed to Tirisfal (Map 0) and berthed in exit window [176000, 186000]
        # World = base + rotate(local, 2.872310) -> compute exact Tirisfal deck world pos
        bx, by, bz, yaw = tracker.leg.exit_berth_xyzo
        lx, ly, lz, lo = (-5.10, -3.05, -17.734, 0.0)
        wx = bx + lx * math.cos(yaw) - ly * math.sin(yaw)
        wy = by + lx * math.sin(yaw) + ly * math.cos(yaw)
        wz = bz + lz
        wo = (yaw + lo) % math.tau
        zep_tirisfal = _make_transport_go(
            "16487101", 164871, 3031,
            (bx, by, bz, yaw),
            180000, period_ms=239262, last_seq=120,
        )
        st = tracker.update(
            _make_world(
                current_map=0,
                self_xyzo=(wx, wy, wz, wo),
                move_flags=MOVEMENTFLAG_ONTRANSPORT,
                transport_guid="16487101",
                transport_local_xyzo=(lx, ly, lz, lo),
                transport_obj=zep_tirisfal,
                transport_passenger={"map": 0, "orig_map": 1, "transport_entry": 164871, "local_xyzo": [lx, ly, lz, lo]},
                event_log=[{"sequence": 121, "kind": "transport_arrival", "transport_guid": "16487101", "map": 0}],
            ),
            now_monotonic_ms=126000,
        )
        self.assertEqual(st["phase"], PHASE_ARRIVED_AT_DOCK)
        self.assertTrue(st["ready_to_disembark"])
        self.assertEqual(tracker.disembark_plan()["exit_dock_model"], "Lorderonzeppelin.wmo")

        # Strafe-left disembarked onto Tirisfal tower
        st = tracker.update(
            _make_world(current_map=0, self_xyzo=(2065.962, 286.82156, 97.03141, 2.872310), move_flags=0),
            now_monotonic_ms=128000,
        )
        self.assertEqual(st["phase"], PHASE_DISEMBARKED)
        self.assertFalse(st["block_land_navigation"])


if __name__ == "__main__":
    unittest.main()
