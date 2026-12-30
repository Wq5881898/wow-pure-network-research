"""Lv 46 100% Swift Gray Wolf (23252) transit:
  Orgrimmar Inn [1633.99, -4438.4, 15.9626]
  -> Orgrimmar West Gate -> East Ashenvale -> Ashenvale-Azshara Bridge -> Azshara Main Road
  -> Valormok Anchor [3598.0, -4395.0, 115.33008]
  -> IMMEDIATE Horde Flight Master 8610 Kroum (TaxiNode 44) unlock -> return to Valormok Anchor!

Strictly honors:
- Zero GM teleport, zero DB writes, zero Spirit Healer.
- Uses AGENT_WOW_RESIDENT_NAV=/nonexistent, ping35 bridge/CLI.
- NEVER rebinds Hearthstone (stays bound at Orgrimmar Inn).
- Unlocks Valormok Flight Master 8610 Kroum immediately upon arrival (Travel Iron Rule).
"""
from __future__ import annotations

import argparse
import base64
import json
import math
import os
import struct
import subprocess
import sys
import time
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
from corpse_recovery_run import configure_session_env, follow_detour_corridor

STAGE_PATH = ROOT / "data/stages/46_orgrimmar_inn_to_azshara_valormok_relay.json"
MOUNT_SPELL_ID = 23252  # Swift Gray Wolf (100%)
VALORMOK_FM_ENTRY = 8610
WEST_GATE_MOUNT_PT = [1637.0, -3828.0, 50.7]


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


def _events(backend, opcode, baseline):
    return [
        e for e in backend.drain().get("event_log", [])
        if e.get("opcode") == opcode and int(e.get("sequence") or 0) > baseline
    ]


def _decode_taxi_status(event):
    b64 = event.get("payload_base64")
    if not b64:
        return None
    raw = base64.b64decode(b64)
    if len(raw) < 9:
        return None
    guid, known = struct.unpack_from("<QB", raw, 0)
    return {"guid": str(guid), "known": bool(known)}


def ensure_mounted(backend, char_guid, reason, cast_count, path_distance=2500.0):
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


def unlock_valormok_flightmaster(backend, char_guid, fm_pos, report, save_fn) -> dict:
    fm = None
    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline and fm is None:
        st = backend.drain()
        matches = [o for o in st.get("visible_objects", []) if int(o.get("entry") or 0) == VALORMOK_FM_ENTRY]
        if matches:
            here = (backend.submitted_position or backend.observed_position)[:3]
            matches.sort(key=lambda o: math.dist(here, ((o.get("movement") or {}).get("position_xyzo") or o.get("position") or fm_pos)[:3]))
            fm = matches[0]
            break
        time.sleep(0.2)
    if fm is None:
        raise RuntimeError(f"Flight master {VALORMOK_FM_ENTRY} (Kroum) not visible at Valormok stand")

    fm_guid = int(fm["guid"])
    here = (backend.submitted_position or backend.observed_position)[:3]
    fpos = ((fm.get("movement") or {}).get("position_xyzo") or fm.get("position") or fm_pos)[:3]
    angle = math.atan2(fpos[1] - here[1], fpos[0] - here[0]) % (2.0 * math.pi)
    backend.rpc("bridge.face", {"angle": angle})

    rec = {
        "entry": VALORMOK_FM_ENTRY,
        "name": "Kroum",
        "guid": str(fm_guid),
        "distance_yd": round(math.dist(here, fpos), 2),
    }
    report["valormok_flightmaster"] = rec
    save_fn()

    # 1. Query status before
    b0 = backend.cursor
    backend.rpc("bridge.taxi_status_query", {"guid": fm_guid})
    status_before = None
    dl = time.monotonic() + 5.0
    while time.monotonic() < dl:
        evs = _events(backend, 0x1AB, b0)
        if evs:
            status_before = _decode_taxi_status(evs[-1])
            break
        time.sleep(0.15)
    rec["status_before"] = status_before
    save_fn()

    # 2. Unlock taxi node via CMSG_ENABLETAXI (0x493)
    b1 = backend.cursor
    e_reply = backend.rpc("bridge.enable_taxi", {"guid": fm_guid})
    rec["enable_taxi_reply"] = e_reply
    if isinstance(e_reply, dict) and "error" in e_reply:
        raise RuntimeError(f"enable_taxi rejected: {e_reply}")

    got_new = False
    got_show = False
    status_after = None
    dl = time.monotonic() + 6.0
    while time.monotonic() < dl:
        if _events(backend, 0x1AF, b1):
            got_new = True
        if _events(backend, 0x1A9, b1):
            got_show = True
        evs = _events(backend, 0x1AB, b1)
        if evs:
            status_after = _decode_taxi_status(evs[-1])
        if got_new and status_after and status_after.get("known"):
            break
        if got_show and status_before and status_before.get("known"):
            break
        time.sleep(0.15)

    rec["new_taxi_path_ack"] = got_new
    rec["show_taxi_nodes_ack"] = got_show
    rec["status_after"] = status_after
    rec["status"] = "taxi_unlocked" if got_new else ("taxi_already_known" if got_show else "unconfirmed")
    save_fn()
    if not (got_new or got_show or (status_after and status_after.get("known"))):
        raise RuntimeError(f"Valormok flight master unlock unconfirmed: {rec}")
    return rec


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--run-id", default="ora_lv46_transit_valormok_20261230")
    ap.add_argument("--char-guid", default="14")
    ap.add_argument("--from-west-gate", action="store_true", help="Resume from Orgrimmar West Gate [1637.0, -3828.0, 50.7]")
    ap.add_argument("--unlock-only", action="store_true", help="Already at Valormok anchor; only unlock Kroum")
    args = ap.parse_args()

    spec = json.loads(STAGE_PATH.read_text(encoding="utf-8"))
    p5_out = list(spec["base"]["out"])
    to_fm = list(spec["valormok_flightmaster"]["to_flightmaster"])
    from_fm = list(spec["valormok_flightmaster"]["from_flightmaster"])
    fm_pos = list(spec["valormok_flightmaster"]["position"])
    valormok_anchor = list(spec["goal"])

    # Pre-validate return_chunks offline BEFORE opening game session
    from agent_wow_rectangle_return import return_chunks
    wgate_idx = min(range(len(p5_out)), key=lambda i: math.dist(p5_out[i][:3], WEST_GATE_MOUNT_PT))
    for seg_name, seg_pts, mt in (
        ("org_to_wgate", p5_out[: wgate_idx + 1], 28.0),
        ("wgate_to_valormok", p5_out[wgate_idx:], 36.0),
        ("to_fm", to_fm, 28.0),
        ("from_fm", from_fm, 28.0),
    ):
        pts_dict = [dict(zip("xyz", p[:3])) for p in seg_pts]
        return_chunks(pts_dict, tuple(seg_pts[0][:3]), tuple(seg_pts[-1][:3]), max_segment=12.0, max_total=mt)

    report_path = ROOT / f"results/pure_network/lv46_transit_valormok_{args.run_id}.json"
    if report_path.exists():
        raise SystemExit(f"report already exists: {report_path}")

    db_before = preflight_db(args.char_guid)

    lock_file = None
    if fcntl is not None:
        lock_path = ROOT / ".cache/level15_chain.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_file = lock_path.open("a+")
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)

    os.environ.setdefault("AGENT_WOW_CLI", "/home/wowlab/wow-research/agent-wow-cli-ping35")
    os.environ.setdefault("AGENT_WOW_BRIDGE_DIR", "/home/wowlab/wow-research/bridge-151077-ping35")
    os.environ.setdefault("AGENT_WOW_RESIDENT_NAV", "/nonexistent")
    os.environ.setdefault("AGENT_WOW_LOCAL_REALM_ID", "1")
    os.environ.setdefault("AGENT_WOW_LOCAL_REALM_ADDRESS", "127.0.0.1:8085")
    os.environ.setdefault("AGENT_WOW_MMAPS", "/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/mmaps")
    configure_session_env()

    char_guid = str(args.char_guid)
    backend = PureNetworkBackend(args.run_id, self_guid=char_guid)
    report = {
        "run_id": args.run_id,
        "char_guid": char_guid,
        "status": "started",
        "started_at": time.time(),
        "db_before": db_before,
        "mounts": [],
        "legs": [],
    }

    def save(*_):
        report_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = report_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(report_path)

    def run_leg(name: str, pts: list[list[float]], max_total: float = 36.0):
        cur = list((backend.submitted_position or backend.observed_position)[:3])
        leg_pts = list(pts)
        if math.dist(cur, leg_pts[0][:3]) > 0.25:
            leg_pts = [cur] + leg_pts
        rec = {
            "leg": name,
            "start": cur,
            "target": list(leg_pts[-1][:3]),
            "started_at": time.time(),
        }
        report["legs"].append(rec)
        save()
        follow_detour_corridor(
            backend, leg_pts,
            phase=name, max_segment=12.0, max_total=max_total,
            require_alive=True, save_fn=save,
        )
        rec["end"] = list((backend.submitted_position or backend.observed_position)[:3])
        rec["gap_yd"] = round(math.dist(rec["end"], rec["target"]), 3)
        rec["finished_at"] = time.time()
        save()
        return rec

    try:
        backend.open()
        st0 = backend.drain()
        me0 = st0.get("self") or {}
        if me0.get("ghost") or (me0.get("health") or 0) <= 0:
            raise RuntimeError(f"unsafe start state: {me0}")
        save()

        if not args.unlock_only:
            if not args.from_west_gate:
                run_leg("org_inn_to_west_gate", p5_out[: wgate_idx + 1], max_total=28.0)

            # Mount 100% Swift Gray Wolf (23252) outside West Gate for fast wild transit
            m1 = ensure_mounted(backend, char_guid, "west_gate_to_valormok", cast_count=1, path_distance=3200.0)
            report["mounts"].append(m1)
            save()

            run_leg("west_gate_to_valormok", p5_out[wgate_idx:], max_total=36.0)

            # Dismount at Valormok anchor before visiting Flight Master
            if (backend.drain().get("self") or {}).get("mounted"):
                dismount_if_mounted(backend, reason="valormok_arrival")

        # TOP-PRIORITY TRAVEL IRON RULE: Unlock Valormok Flight Master 8610 Kroum FIRST!
        run_leg("valormok_to_kroum", to_fm, max_total=28.0)
        unlock_valormok_flightmaster(backend, char_guid, fm_pos, report, save)
        run_leg("kroum_to_valormok", from_fm, max_total=28.0)

        end_pos = list((backend.submitted_position or backend.observed_position)[:3])
        report["end_position"] = end_pos
        report["valormok_anchor_gap_yd"] = round(math.dist(end_pos, valormok_anchor), 3)
        report["status"] = "valormok_transit_and_taxi_verified"
        save()
    except Exception as exc:
        report["status"] = "error"
        report["error"] = f"{type(exc).__name__}: {exc}"
        save()
        raise
    finally:
        finish_session(backend, report=report, hold_ownership=True, finish_budget_seconds=25.0, checkpoint=save)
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
        "end_position": report.get("end_position"),
        "valormok_anchor_gap_yd": report.get("valormok_anchor_gap_yd"),
        "valormok_flightmaster": report.get("valormok_flightmaster"),
        "mounts": report.get("mounts"),
    }, indent=2))


if __name__ == "__main__":
    main()
