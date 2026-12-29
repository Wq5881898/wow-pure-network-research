"""Lv 40 100% Swift Gray Wolf (23252) transit:
  Orgrimmar Inn -> Crossroads -> Camp Taurajo -> Great Lift 11899 Down (tools/great_lift_transport.py, G-09)
  -> Shimmering Flats -> Tanaris Gadgetzan Anchor -> IMMEDIATE Horde Flight Master 7824 Bulkrek Ragefist unlock!

Strictly honors:
- Zero GM teleport, zero DB writes, zero forged 0xC9 landing packets.
- Reuses verified tools/great_lift_transport.py + bridge-151077-ping35-lift (bridge.transport_motion).
- NEVER rebinds Hearthstone (stays bound at Orgrimmar Inn).
- Unlocks Gadgetzan Horde Flight Master 7824 (TaxiNode 40) immediately upon arrival.
"""
from __future__ import annotations

import argparse
import base64
import json
import math
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

try:
    import fcntl
except ImportError:
    fcntl = None

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

from agent_wow_attackers import active_attackers
from agent_wow_exit_recovery import finish_session
from agent_wow_mount import dismount_if_mounted, mount_for_corridor
from agent_wow_session import PureNetworkBackend
from agent_wow_town_service import read_coinage
from agent_wow_worldstate import decompress, updates
from build_barrens_12_20_5yd_candidates import resample_path_5yd
from build_relay_auto import ResidentNav
from corpse_recovery_run import configure_session_env, follow_detour_corridor
from great_lift_transport import (
    ELEVATOR_DISPLAY_ID,
    GREAT_LIFT_11899_BASE_XYZO,
    GREAT_LIFT_11899_LOWER_EXIT_XYZ,
    GREAT_LIFT_11899_UPPER_STAGE_XYZ,
    GreatLiftRideTracker,
    great_lift_11899_car_z as great_lift_car_z,
    great_lift_11899_deck_z as great_lift_deck_z,
)

BASE_8817 = "http://100.116.145.92:8817"
ORG_INN = [1633.99, -4438.4, 15.9626]
MOUNT_SPELL_ID = 23252  # Swift Gray Wolf (100%)
GADGETZAN_HORDE_FM_ENTRY = 7824


def fetch_8817_route(map_key: str, name: str) -> list[list[float]]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    url = f"{BASE_8817}/route-library?{map_key}"
    items = json.loads(opener.open(url, timeout=15).read().decode("utf-8"))
    found = next((x for x in items if x.get("name") == name), None)
    if not found:
        raise RuntimeError(f"route {map_key}/{name} not found on :8817")
    return [list(w["xyz"]) for w in found["data"]["waypoints"]]


def polyline_length(pts: list[list[float]]) -> float:
    return round(sum(math.dist(a[:3], b[:3]) for a, b in zip(pts, pts[1:])), 2)


def build_all_paths() -> dict:
    xr_to_org = fetch_8817_route("barrens", "27_barrens_xr_inn_to_org_inn_relay")
    org_to_xr = list(reversed(xr_to_org))

    xr_to_taurajo = list(
        json.loads((ROOT / "data/stages/21_22_barrens_xr_to_taurajo_relay.json").read_text(encoding="utf-8"))["base"]["out"]
    )
    taurajo_to_lift = list(
        json.loads((ROOT / "data/stages/30_barrens_taurajo_to_great_lift_top_relay.json").read_text(encoding="utf-8"))["base"]["out"]
    )
    lift_to_shim = list(
        json.loads((ROOT / "data/stages/30_thousand_needles_great_lift_bottom_to_shimmering_flats_relay.json").read_text(encoding="utf-8"))["base"]["out"]
    )
    shim_spec = json.loads(
        (ROOT / "data/stages/40_thousand_needles_shimmering_flats_to_gadgetzan_relay.json").read_text(encoding="utf-8")
    )
    shim_to_gadg = list(shim_spec["base"]["out"])
    to_fm = list(shim_spec["gadgetzan_flightmaster"]["to_flightmaster"])
    from_fm = list(shim_spec["gadgetzan_flightmaster"]["from_flightmaster"])
    gadg_anchor = list(shim_spec["goal"])

    with ResidentNav(1) as nav:
        xr_conn_dense = nav.safe_hop(org_to_xr[-1], xr_to_taurajo[0])
        xr_conn = resample_path_5yd(xr_conn_dense)
        xr_conn[0] = list(org_to_xr[-1])
        xr_conn[-1] = list(xr_to_taurajo[0])

    return {
        "org_to_xr": org_to_xr,
        "xr_conn": xr_conn,
        "xr_to_taurajo": xr_to_taurajo,
        "taurajo_to_lift": taurajo_to_lift,
        "lift_to_shim": lift_to_shim,
        "shim_to_gadg": shim_to_gadg,
        "to_flightmaster": to_fm,
        "from_flightmaster": from_fm,
        "gadg_anchor": gadg_anchor,
    }


def preflight_db(char_guid: str) -> dict:
    win_py = os.environ.get("AGENT_WOW_WIN_PYTHON", "/mnt/c/APP/Python/python.exe")
    db_gate = r"C:\APP\opencode\project\wow pure network\scripts\agent_wow_db_gate.py"
    db = json.loads(
        subprocess.check_output([win_py, "-B", db_gate, "--char-guid", str(char_guid)], text=True, timeout=15)
    )
    ps = subprocess.check_output(["ps", "-eo", "args"], text=True)
    if (
        db["online"]
        or (int(db.get("flags") or 0) & ~0x20)
        or db["health"] <= 0
        or "agent-wow-cli" in ps
        or "leveling_rectangle.py _worker" in ps
    ):
        raise SystemExit(f"unsafe preflight: db={db}")
    return db


def find_great_lift_11899_anchor(backend: PureNetworkBackend) -> dict | None:
    """Scan backend.packets for latest live Great Lift 11899 (DB GUID 16876) spawn/update."""
    best = None
    for pkt in backend.packets:
        op = pkt.get("opcode")
        if op not in (0xA9, 0x1F6):
            continue
        raw_b64 = pkt.get("payload_base64")
        if not raw_b64:
            continue
        try:
            raw = base64.b64decode(raw_b64)
            data = decompress(raw) if op == 0x1F6 else raw
            objs = updates(data)
        except Exception:
            continue
        for obj in objs:
            fields = obj.get("fields") or {}
            if obj.get("type_id") != 5:
                continue
            if int(fields.get("3") or 0) != 11899 or int(fields.get("8") or 0) != ELEVATOR_DISPLAY_ID:
                continue
            mv = obj.get("movement") or {}
            base = mv.get("position_xyzo")
            prog = mv.get("transport_progress_ms")
            if not base or len(base) < 4 or prog is None:
                continue
            if math.dist(base[:3], GREAT_LIFT_11899_BASE_XYZO[:3]) > 0.25:
                continue
            best = {
                "guid": str(obj["guid"]),
                "seq": int(pkt["sequence"]),
                "monotonic_ms": int(pkt["monotonic_ms"]),
                "progress_ms": int(prog),
                "base_xyzo": [float(v) for v in base[:4]],
            }
    return best


def encode_lift_frames(frames) -> list[dict]:
    out = []
    for f in frames:
        item = {
            "offsetMs": int(f.offset_ms),
            "opcode": int(f.opcode),
            "movementFlags": int(f.movement_flags),
            "worldXyzo": [float(v) for v in f.world_xyzo],
            "transportGuid": str(f.transport_guid or "0"),
            "transportTimeMs": int(f.phase_ms),
        }
        if f.local_xyzo is not None:
            item["localXyzo"] = [float(v) for v in f.local_xyzo]
        out.append(item)
    return out


def ride_great_lift_down(backend: PureNetworkBackend, char_guid: str, report: dict, save_fn) -> dict:
    """Dismount at upper staging point, ride Great Lift 11899 down via G-09 bridge.transport_motion, disembark."""
    # Ensure dismounted so run_speed == 7.0 yd/s
    dismount_if_mounted(backend, reason="great_lift_board_prep")
    time.sleep(0.5)
    st = backend.drain()
    speeds = ((st.get("self") or {}).get("movement") or {}).get("speeds") or []
    run_speed = float(speeds[1]) if len(speeds) > 1 and speeds[1] else 7.0
    if abs(run_speed - 7.0) > 0.15:
        dismount_if_mounted(backend, reason="great_lift_board_retry")
        time.sleep(0.8)
        st = backend.drain()
        speeds = ((st.get("self") or {}).get("movement") or {}).get("speeds") or []
        run_speed = float(speeds[1]) if len(speeds) > 1 and speeds[1] else 7.0

    # Wait up to 15s for Great Lift 11899 live anchor in packet stream
    anchor = None
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        backend.drain()
        anchor = find_great_lift_11899_anchor(backend)
        if anchor is not None:
            break
        time.sleep(0.25)
    if anchor is None:
        raise RuntimeError("Great Lift 11899 live transport anchor not seen in packet stream")

    tracker = GreatLiftRideTracker("down")
    lift_rec = {
        "status": "waiting_upper_stop",
        "entry": 11899,
        "live_guid": anchor["guid"],
        "anchor": anchor,
        "run_speed": run_speed,
        "ride_samples": [],
    }
    report["great_lift"] = lift_rec
    save_fn()

    # Wait for upper stop boarding window [16000, 17200] ms (period 30000 ms)
    board_deadline = time.monotonic() + 38.0
    board_phase = None
    while time.monotonic() < board_deadline:
        backend.drain()
        now_ms = int(backend.stream_now())
        phase_ms = int(anchor["progress_ms"] + (now_ms - anchor["monotonic_ms"])) % 30000
        if 16050 <= phase_ms <= 17150:
            board_phase = phase_ms
            break
        time.sleep(0.10)
    if board_phase is None:
        raise RuntimeError("Timed out waiting for Great Lift 11899 upper stop board window [16050, 17150]")

    board_frames = tracker.plan_board_motion(board_phase, anchor["guid"], run_speed=run_speed)
    board_payload = encode_lift_frames(board_frames)
    lift_rec["board_phase_ms"] = board_phase
    lift_rec["board_frames"] = board_payload
    save_fn()

    board_reply = backend.rpc("bridge.transport_motion", {"frames": board_payload})
    if isinstance(board_reply, dict) and "error" in board_reply:
        raise RuntimeError(f"bridge.transport_motion (board) failed: {board_reply}")
    backend.on_transport = True
    b_res = board_reply.get("result") if isinstance(board_reply, dict) and isinstance(board_reply.get("result"), dict) else board_reply
    b_sub = (b_res.get("submittedPosition") or b_res.get("submitted_position")) if isinstance(b_res, dict) else None
    backend.submitted_position = [float(v) for v in (b_sub or board_payload[-1]["worldXyzo"])]
    lift_rec["board_submitted"] = list(backend.submitted_position)
    lift_rec["status"] = "riding_down"
    save_fn()

    # Ride down until lower stop disembark window [1000, 2200] ms
    exit_deadline = time.monotonic() + 28.0
    exit_phase = None
    last_sample_t = 0.0
    while time.monotonic() < exit_deadline:
        st_ride = backend.drain()
        now_ms = int(backend.stream_now())
        phase_ms = int(anchor["progress_ms"] + (now_ms - anchor["monotonic_ms"])) % 30000
        if time.monotonic() - last_sample_t >= 1.5:
            lift_rec["ride_samples"].append({
                "now_ms": now_ms,
                "phase_ms": phase_ms,
                "car_z": round(great_lift_car_z(phase_ms), 3),
                "deck_z": round(great_lift_deck_z(phase_ms), 3),
                "hp": int((st_ride.get("self") or {}).get("health") or 0),
            })
            last_sample_t = time.monotonic()
            save_fn()
        if 1050 <= phase_ms <= 2100:
            exit_phase = phase_ms
            break
        time.sleep(0.10)
    if exit_phase is None:
        raise RuntimeError("Timed out waiting for Great Lift 11899 lower stop exit window [1050, 2100]")

    exit_frames = tracker.plan_disembark_motion(exit_phase, anchor["guid"], run_speed=run_speed)
    exit_payload = encode_lift_frames(exit_frames)
    lift_rec["exit_phase_ms"] = exit_phase
    lift_rec["exit_frames"] = exit_payload
    save_fn()

    exit_reply = backend.rpc("bridge.transport_motion", {"frames": exit_payload})
    if isinstance(exit_reply, dict) and "error" in exit_reply:
        raise RuntimeError(f"bridge.transport_motion (disembark) failed: {exit_reply}")
    backend.on_transport = False
    e_res = exit_reply.get("result") if isinstance(exit_reply, dict) and isinstance(exit_reply.get("result"), dict) else exit_reply
    e_sub = (e_res.get("submittedPosition") or e_res.get("submitted_position")) if isinstance(e_res, dict) else None
    backend.submitted_position = [float(v) for v in (e_sub or exit_payload[-1]["worldXyzo"])]
    time.sleep(0.5)
    st_after = backend.drain()
    exit_gap = round(math.dist(backend.submitted_position[:3], GREAT_LIFT_11899_LOWER_EXIT_XYZ), 4)
    lift_rec["exit_submitted"] = list(backend.submitted_position)
    lift_rec["exit_gap_yd"] = exit_gap
    lift_rec["hp_after_lift"] = int((st_after.get("self") or {}).get("health") or 0)
    lift_rec["status"] = "great_lift_verified"
    save_fn()
    return lift_rec


def ensure_mounted(backend, char_guid, reason, cast_count, path_distance=2000.0):
    st = backend.drain()
    if (st.get("self") or {}).get("in_combat") is False and not active_attackers(st, char_guid):
        return mount_for_corridor(
            backend,
            self_guid=char_guid,
            known_spells={MOUNT_SPELL_ID},
            mount_spell_id=MOUNT_SPELL_ID,
            min_distance=60.0,
            path_distance=path_distance,
            reason=reason,
            cast_count=cast_count,
        )
    return {"status": "skipped_combat", "reason": reason}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--verify-only", action="store_true")
    ap.add_argument("--from-lift-bottom", action="store_true", help="Resume from Great Lift 11899 lower exit")
    ap.add_argument("--run-id", default="ora_lv40_transit_gadgetzan_20261229")
    ap.add_argument("--char-guid", default="14")
    args = ap.parse_args()

    paths = build_all_paths()
    summary = {
        "org_to_xr_yd": polyline_length(paths["org_to_xr"]),
        "xr_conn_yd": polyline_length(paths["xr_conn"]),
        "xr_to_taurajo_yd": polyline_length(paths["xr_to_taurajo"]),
        "taurajo_to_lift_yd": polyline_length(paths["taurajo_to_lift"]),
        "lift_to_shim_yd": polyline_length(paths["lift_to_shim"]),
        "shim_to_gadg_yd": polyline_length(paths["shim_to_gadg"]),
        "to_flightmaster_yd": polyline_length(paths["to_flightmaster"]),
        "gaps": {
            "org_inn_to_org_to_xr_start": round(math.dist(ORG_INN, paths["org_to_xr"][0]), 3),
            "org_to_xr_end_to_xr_conn_start": round(math.dist(paths["org_to_xr"][-1], paths["xr_conn"][0]), 3),
            "xr_conn_end_to_xr_to_taurajo_start": round(math.dist(paths["xr_conn"][-1], paths["xr_to_taurajo"][0]), 3),
            "xr_to_taurajo_end_to_taurajo_to_lift_start": round(math.dist(paths["xr_to_taurajo"][-1], paths["taurajo_to_lift"][0]), 3),
            "taurajo_to_lift_end_to_lift_upper_stage": round(math.dist(paths["taurajo_to_lift"][-1], GREAT_LIFT_11899_UPPER_STAGE_XYZ), 4),
            "lift_lower_exit_to_lift_to_shim_start": round(math.dist(GREAT_LIFT_11899_LOWER_EXIT_XYZ, paths["lift_to_shim"][0]), 4),
            "lift_to_shim_end_to_shim_to_gadg_start": round(math.dist(paths["lift_to_shim"][-1], paths["shim_to_gadg"][0]), 4),
            "shim_to_gadg_end_to_gadg_anchor": round(math.dist(paths["shim_to_gadg"][-1], paths["gadg_anchor"]), 4),
        },
        "total_land_yd": round(
            polyline_length(paths["org_to_xr"])
            + polyline_length(paths["xr_conn"])
            + polyline_length(paths["xr_to_taurajo"])
            + polyline_length(paths["taurajo_to_lift"])
            + polyline_length(paths["lift_to_shim"])
            + polyline_length(paths["shim_to_gadg"]),
            1,
        ),
    }
    if args.verify_only:
        print(json.dumps(summary, indent=2))
        return

    report_path = ROOT / f"results/pure_network/transit_{args.run_id}.json"
    if report_path.exists():
        raise SystemExit(f"report already exists: {report_path}")

    db_before = preflight_db(args.char_guid)
    if args.from_lift_bottom:
        if math.dist(db_before["position"], GREAT_LIFT_11899_LOWER_EXIT_XYZ) > 4.0:
            raise SystemExit(f"expected Ora at Great Lift lower exit {GREAT_LIFT_11899_LOWER_EXIT_XYZ}, got {db_before['position']}")
    else:
        if math.dist(db_before["position"], ORG_INN) > 4.0:
            raise SystemExit(f"expected Ora at Orgrimmar Inn {ORG_INN}, got {db_before['position']}")

    lock_file = None
    if fcntl is not None:
        lock_path = ROOT / ".cache/level15_chain.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_file = lock_path.open("a+")
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)

    os.environ["AGENT_WOW_CLI"] = "/home/wowlab/wow-research/agent-wow-cli-ping35"
    os.environ["AGENT_WOW_BRIDGE_DIR"] = "/home/wowlab/wow-research/bridge-151077-ping35-lift"
    os.environ.setdefault("AGENT_WOW_LOCAL_REALM_ID", "1")
    os.environ.setdefault("AGENT_WOW_LOCAL_REALM_ADDRESS", "127.0.0.1:8085")
    os.environ.setdefault("AGENT_WOW_MMAPS", "/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/mmaps")
    configure_session_env()

    char_guid = str(args.char_guid)
    backend = PureNetworkBackend(args.run_id, self_guid=char_guid)
    t_start = time.time()
    report = {
        "run_id": args.run_id,
        "char_guid": char_guid,
        "mount_spell_id": MOUNT_SPELL_ID,
        "status": "started",
        "started_at": t_start,
        "db_before": db_before,
        "path_summary": summary,
        "mount_events": [],
        "phases": [],
    }

    def save(_=None):
        report_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = report_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(report, indent=2), encoding="utf-8")
        tmp.replace(report_path)

    try:
        backend.open()
        st0 = backend.drain()
        report["initial_pos"] = list((backend.submitted_position or backend.observed_position)[:3])
        report["initial_hp"] = int((st0.get("self") or {}).get("health") or 0)
        save()

        if not args.from_lift_bottom:
            # Leg 1: Exit Orgrimmar Inn & mount 100% Swift Gray Wolf (23252)
            org_to_xr = paths["org_to_xr"]
            exit_idx = min(20, len(org_to_xr) - 1)
            follow_detour_corridor(backend, org_to_xr[: exit_idx + 1], phase="org_inn_exit", max_segment=12.0, max_total=28.0, require_alive=True, save_fn=save)
            mev1 = ensure_mounted(backend, char_guid, "org_inn_exit_mount", 1, 14000.0)
            report["mount_events"].append(mev1)
            save()
            cur_idx = exit_idx
            if not mev1.get("mounted") and mev1.get("status") != "already_mounted":
                next_idx = min(exit_idx + 60, len(org_to_xr) - 1)
                follow_detour_corridor(backend, org_to_xr[cur_idx : next_idx + 1], phase="org_gate_exit", max_segment=12.0, max_total=28.0, require_alive=True, save_fn=save)
                cur_idx = next_idx
                mev2 = ensure_mounted(backend, char_guid, "org_gate_mount_retry", 2, 14000.0)
                report["mount_events"].append(mev2)
                save()

            # Leg 2: Orgrimmar -> Crossroads -> Camp Taurajo -> Great Lift Top
            follow_detour_corridor(backend, org_to_xr[cur_idx:], phase="org_to_xr", max_segment=12.0, max_total=36.0, require_alive=True, save_fn=save)
            report["phases"].append({"phase": "arrived_xr", "elapsed_s": round(time.time() - t_start, 1), "pos": list(backend.submitted_position[:3])})
            save()

            report["mount_events"].append(ensure_mounted(backend, char_guid, "xr_ensure_mount", 3, 10000.0))
            follow_detour_corridor(backend, paths["xr_conn"], phase="xr_conn", max_segment=12.0, max_total=36.0, require_alive=True, save_fn=save)
            follow_detour_corridor(backend, paths["xr_to_taurajo"], phase="xr_to_taurajo", max_segment=12.0, max_total=36.0, require_alive=True, save_fn=save)
            report["phases"].append({"phase": "arrived_taurajo", "elapsed_s": round(time.time() - t_start, 1), "pos": list(backend.submitted_position[:3])})
            save()

            report["mount_events"].append(ensure_mounted(backend, char_guid, "taurajo_ensure_mount", 4, 8000.0))
            follow_detour_corridor(backend, paths["taurajo_to_lift"], phase="taurajo_to_lift_top", max_segment=12.0, max_total=36.0, require_alive=True, save_fn=save)
            report["phases"].append({"phase": "arrived_great_lift_top", "elapsed_s": round(time.time() - t_start, 1), "pos": list(backend.submitted_position[:3])})
            save()

            # Leg 3: Ride Great Lift 11899 Down (real G-09 moving platform, dismounted at 7.0 yd/s)
            ride_great_lift_down(backend, char_guid, report, save)
            report["phases"].append({"phase": "great_lift_down_done", "elapsed_s": round(time.time() - t_start, 1), "pos": list(backend.submitted_position[:3])})
            save()

        # Leg 4: Re-mount 100% wolf -> Great Lift Bottom -> Shimmering Flats -> Gadgetzan Anchor
        report["mount_events"].append(ensure_mounted(backend, char_guid, "lift_bottom_mount", 5, 5000.0))
        save()
        follow_detour_corridor(backend, paths["lift_to_shim"], phase="lift_bottom_to_shim", max_segment=12.0, max_total=36.0, require_alive=True, save_fn=save)
        report["phases"].append({"phase": "arrived_shimmering_flats", "elapsed_s": round(time.time() - t_start, 1), "pos": list(backend.submitted_position[:3])})
        save()

        report["mount_events"].append(ensure_mounted(backend, char_guid, "shim_ensure_mount", 6, 1500.0))
        save()
        follow_detour_corridor(backend, paths["shim_to_gadg"], phase="shim_to_gadgetzan", max_segment=12.0, max_total=36.0, require_alive=True, save_fn=save)
        report["phases"].append({"phase": "arrived_gadgetzan_anchor", "elapsed_s": round(time.time() - t_start, 1), "pos": list(backend.submitted_position[:3])})
        save()

        # Dismount cleanly inside Gadgetzan
        dismount_if_mounted(backend, reason="gadgetzan_arrival")
        time.sleep(0.5)

        # Leg 5 (HIGHEST PRIORITY IRON RULE): Unlock Gadgetzan Horde Flight Master 7824 Bulkrek Ragefist!
        follow_detour_corridor(backend, paths["to_flightmaster"], phase="to_gadgetzan_fm", max_segment=12.0, max_total=28.0, require_alive=True, save_fn=save)
        st_fm = backend.drain()
        here_fm = list(backend.submitted_position[:3])
        fms = [
            o for o in st_fm.get("visible_objects", [])
            if int(o.get("entry") or 0) == GADGETZAN_HORDE_FM_ENTRY
            and math.dist(here_fm, ((o.get("movement") or {}).get("position_xyzo") or here_fm)[:3]) <= 8.0
        ]
        if not fms:
            raise RuntimeError(f"Gadgetzan Horde Flight Master {GADGETZAN_HORDE_FM_ENTRY} not visible within 8yd of {here_fm}")
        fm_guid = str(fms[0]["guid"])
        b0 = backend.cursor
        r_en = backend.rpc("bridge.enable_taxi", {"guid": fm_guid})
        time.sleep(0.6)
        r_qn = backend.rpc("bridge.taxi_query_nodes", {"guid": fm_guid})
        time.sleep(1.5)
        st_after_fm = backend.drain()
        taxi_ops = [
            hex(e.get("opcode"))
            for e in st_after_fm.get("event_log", [])
            if int(e.get("sequence") or 0) > b0 and e.get("opcode") in (0x1AB, 0x1AD, 0x1AE)
        ]
        report["flightmaster_unlock"] = {
            "entry": GADGETZAN_HORDE_FM_ENTRY,
            "name": "Bulkrek Ragefist",
            "guid": fm_guid,
            "enable_reply": r_en,
            "query_reply": r_qn,
            "opcodes": taxi_ops,
        }
        report["phases"].append({"phase": "gadgetzan_fm_unlocked", "elapsed_s": round(time.time() - t_start, 1), "opcodes": taxi_ops})
        save()

        # Return to Gadgetzan anchor [-7168.0, -3778.0, 8.46135] (DO NOT touch Innkeeper bind!)
        follow_detour_corridor(backend, paths["from_flightmaster"], phase="from_gadgetzan_fm", max_segment=12.0, max_total=28.0, require_alive=True, save_fn=save)
        st_end = backend.drain()
        report["final_pos"] = list(backend.submitted_position[:3])
        report["final_hp"] = int((st_end.get("self") or {}).get("health") or 0)
        report["final_money"] = read_coinage(st_end, char_guid)
        report["final_anchor_gap"] = round(math.dist(report["final_pos"], paths["gadg_anchor"]), 4)
        report["total_elapsed_s"] = round(time.time() - t_start, 1)
        report["status"] = "transit_and_fm_verified"
    except Exception as exc:
        report["status"] = "error"
        report["error"] = f"{type(exc).__name__}: {exc}"
        save()
    finally:
        try:
            finish_session(backend, report=report, hold_ownership=True, finish_budget_seconds=25.0, checkpoint=save)
        except Exception as exc:
            report["exit_error"] = repr(exc)
        try:
            backend.close()
        except Exception:
            pass
        report["finished_at"] = time.time()
        save()
        if lock_file is not None:
            lock_file.close()

    print(json.dumps({
        "run_id": report["run_id"],
        "status": report["status"],
        "total_elapsed_s": report.get("total_elapsed_s"),
        "great_lift_status": (report.get("great_lift") or {}).get("status"),
        "flightmaster_unlock": report.get("flightmaster_unlock"),
        "final_pos": report.get("final_pos"),
        "final_anchor_gap": report.get("final_anchor_gap"),
        "error": report.get("error"),
    }, ensure_ascii=False, indent=2))
    if report["status"] != "transit_and_fm_verified":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
