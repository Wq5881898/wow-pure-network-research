"""Lv 46 Orgrimmar prep for Ora (GUID 14):
1. Reuse :8817 `orgrimmar_inn_to_warrior_trainer_corridor` to visit 3353 Grezz Ragefist
   and learn all Lv 42-46 Warrior spells.
2. Walk Detour-verified Warrior Trainer -> Weapon Master (11868 Sayoc / 2704 Hanashi)
   corridor and learn Bows (spell 264).
3. Step ~8yd to 3409 Zendo'jian: repair all equipped to 1.0 and sell gray/junk (quality=0).
4. Walk Detour-verified corridor back to Orgrimmar Inn (6929 Innkeeper Gryshka) and top up
   Lv 45 food 8952 (Roasted Quail) to >=140 total (NEVER rebind Hearthstone; NEVER touch mailbox).
5. Publish 5yd-sampled Warrior Trainer -> Weapon Master -> Orgrimmar Inn corridor to :8817
   `orgrimmar` (`orgrimmar_warrior_trainer_to_weapon_master_to_inn_corridor`, overwrite=False,
   GET-verify match=True, bypass proxy).
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
import urllib.error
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

from agent_wow_exit_recovery import finish_session
from agent_wow_mount import dismount_if_mounted, extract_known_spells_from_state
from agent_wow_route_guard import validate_route_polyline
from agent_wow_session import PureNetworkBackend
from agent_wow_surface_plan import OfflineSurfaceNav, path as surface_path
from agent_wow_town_service import read_coinage
from build_barrens_12_20_5yd_candidates import resample_path_5yd
from city_milestone_runner import (
    _preflight_db_and_ps,
    sell_replaced_at_vendor,
    train_all_at_npc,
)
from corpse_recovery_run import configure_session_env, follow_detour_corridor
from ora_lv40_orgrimmar_prep import (
    buy_item_to_target,
    count_item_in_bags,
    repair_all_damaged_at_vendor,
)
from repair_equipped_once import snapshot
from train_warrior_once import buy_spell_verified, request_list, safe

BASE_8817 = "http://100.116.145.92:8817"
ROUTE_NAME_INN_TO_WT = "orgrimmar_inn_to_warrior_trainer_corridor"
ROUTE_NAME_WT_TO_WM_TO_INN = "orgrimmar_warrior_trainer_to_weapon_master_to_inn_corridor"

INN_STAND = [1633.98999, -4438.3999, 15.96256]
WT_STAND = [1978.0, -4799.74023, 56.62803]
# Verified in acore_world:
#   11868 Sayoc   (Weapon Master, trains 264 Bows): (2091.02, -4826.49, 24.4375)
#   2704  Hanashi (Weapon Master, trains 264 Bows): (2090.27, -4824.21, 24.449)
WM_11868_POS = [2091.02, -4826.49, 24.4375]
WM_2704_POS = [2090.27, -4824.21, 24.449]
WM_STAND_TARGET = [2092.0, -4825.2, 24.44]
VENDOR_STAND = [2097.22998, -4818.8501, 24.50251]
MAILBOX_STAND = [2078.0, -4822.5, 23.90927]

WARRIOR_TRAINER_ENTRY = 3353
WM_PRIMARY_ENTRY = 11868
WM_FALLBACK_ENTRY = 2704
VENDOR_ENTRY = 3409
INNKEEPER_ENTRY = 6929
BOW_SPELL = 264
FOOD_8952 = 8952

PROTECTED_ENTRIES = frozenset({
    6948,   # Hearthstone
    8952,   # Roasted Quail
    4599,   # Cured Ham Steak
    7131, 11407, 5117, 8623,  # Quest items
})


def fetch_8817_route(map_key: str, name: str) -> list[list[float]]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    url = f"{BASE_8817}/route-library?{map_key}"
    items = json.loads(opener.open(url, timeout=15).read().decode("utf-8"))
    found = next((x for x in items if x.get("name") == name), None)
    if not found:
        raise RuntimeError(f"route {map_key}/{name} not found on :8817")
    return [list(w["xyz"]) for w in found["data"]["waypoints"]]


def make_patrol_draft_v1(source_map: str, points: list[list[float]]) -> dict:
    waypoints = [
        {"xyz": [round(float(p[0]), 3), round(float(p[1]), 3), round(float(p[2]), 3)]}
        for p in points
    ]
    edges = [[i, i + 1] for i in range(len(waypoints) - 1)]
    return {
        "schema": "patrol-draft/v1",
        "source": source_map,
        "loop": False,
        "waypoints": waypoints,
        "edges": edges,
    }


def publish_to_8817(map_key: str, name: str, draft: dict, *, overwrite: bool = False) -> dict:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    post_url = f"{BASE_8817}/route-library?{map_key}"
    body = json.dumps({
        "action": "save",
        "name": name,
        "data": draft,
        "overwrite": bool(overwrite),
    }).encode("utf-8")
    req = urllib.request.Request(
        post_url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with opener.open(req, timeout=15) as resp:
            post_status = resp.status
            post_body = resp.read().decode("utf-8")
    except urllib.error.HTTPError as err:
        post_status = err.code
        post_body = err.read().decode("utf-8", errors="replace")
        if post_status != 409:
            raise RuntimeError(f":8817 POST {map_key}/{name} failed HTTP {post_status}: {post_body}")

    items = json.loads(opener.open(post_url, timeout=15).read().decode("utf-8"))
    found = next((x for x in items if x.get("name") == name), None)
    match = bool(found and found.get("data") == draft)
    return {
        "map_key": map_key,
        "name": name,
        "post_status": post_status,
        "match": match,
        "waypoints": len(draft["waypoints"]),
    }


def stitch_paths(*legs: list[list[float]]) -> list[list[float]]:
    out: list[list[float]] = []
    for leg in legs:
        for p in leg:
            if not out or math.dist(out[-1][:3], p[:3]) > 1e-4:
                out.append([float(p[0]), float(p[1]), float(p[2])])
    return out


def polyline_length(pts: list[list[float]]) -> float:
    return round(sum(math.dist(a[:3], b[:3]) for a, b in zip(pts, pts[1:])), 2)


def build_corridors() -> dict:
    milestones = json.loads((ROOT / "data/towns/orgrimmar_milestones.json").read_text(encoding="utf-8"))
    vc = milestones["verified_corridors"]
    nav = OfflineSurfaceNav(map_id=1)

    # Leg 1: Reuse :8817 orgrimmar_inn_to_warrior_trainer_corridor (matches milestone)
    inn_to_wt_8817 = fetch_8817_route("orgrimmar", ROUTE_NAME_INN_TO_WT)
    inn_to_wt_dense = list(vc["innkeeper_to_warrior_trainer"])

    # Leg 2: Warrior Trainer -> Hall of the Brave ramp bottom -> Weapon Master (11868 Sayoc / 2704 Hanashi)
    w2r = vc["warrior_trainer_to_riding_trainer"]
    w2i = vc["warrior_trainer_to_innkeeper"]
    ramp_idx = min(range(len(w2r)), key=lambda i: math.dist(w2r[i], [1973.6, -4706.13, 29.30]))
    join_idx = min(range(len(w2i)), key=lambda i: math.dist(w2i[i], [1951.69, -4695.66, 28.52]))
    wt_to_ramp = list(w2r[: ramp_idx + 1])
    ramp_to_wm = surface_path(wt_to_ramp[-1], WM_STAND_TARGET, map_id=1, nav=nav)
    wm_stand = list(ramp_to_wm[-1])
    wt_to_wm_dense = stitch_paths(wt_to_ramp, ramp_to_wm)

    # Leg 3: Weapon Master -> 3409 Zendo'jian (repair/sell)
    wm_to_vendor_dense = surface_path(wm_stand, VENDOR_STAND, map_id=1, nav=nav)

    # Leg 4: 3409 Zendo'jian -> Weapon Master -> ramp bottom -> join warrior_trainer_to_innkeeper -> Inn
    ramp_to_join = surface_path(wt_to_ramp[-1], w2i[join_idx], map_id=1, nav=nav)
    vendor_to_inn_dense = stitch_paths(
        list(reversed(wm_to_vendor_dense)),
        list(reversed(ramp_to_wm)),
        ramp_to_join,
        w2i[join_idx:],
    )

    # Combined Warrior Trainer -> Weapon Master -> Orgrimmar Inn corridor for :8817 (5yd sampled)
    wt_wm_inn_dense = stitch_paths(
        wt_to_wm_dense,
        list(reversed(ramp_to_wm)),
        ramp_to_join,
        w2i[join_idx:],
    )
    wt_wm_inn_5yd = resample_path_5yd(wt_wm_inn_dense)
    wt_wm_inn_5yd[0] = list(WT_STAND)
    wt_wm_inn_5yd[-1] = list(INN_STAND)

    return {
        "inn_to_wt_8817": inn_to_wt_8817,
        "inn_to_wt_dense": inn_to_wt_dense,
        "wt_to_wm_dense": wt_to_wm_dense,
        "wm_to_vendor_dense": wm_to_vendor_dense,
        "vendor_to_inn_dense": vendor_to_inn_dense,
        "wt_wm_inn_5yd": wt_wm_inn_5yd,
        "wm_stand": wm_stand,
        "metrics": {
            "inn_to_wt_8817_pts": len(inn_to_wt_8817),
            "inn_to_wt_dense_yd": polyline_length(inn_to_wt_dense),
            "wt_to_wm_yd": polyline_length(wt_to_wm_dense),
            "wm_to_vendor_yd": polyline_length(wm_to_vendor_dense),
            "vendor_to_inn_yd": polyline_length(vendor_to_inn_dense),
            "wt_wm_inn_5yd_pts": len(wt_wm_inn_5yd),
            "wt_wm_inn_5yd_yd": polyline_length(wt_wm_inn_5yd),
            "wm_stand_dist_11868": round(math.dist(wm_stand, WM_11868_POS), 2),
            "wm_stand_dist_2704": round(math.dist(wm_stand, WM_2704_POS), 2),
            "guard_ramp_to_wm_max_z": validate_route_polyline(ramp_to_wm, max_slope_deg=48.0, max_z_step_yd=2.5, loop=False)["max_z_step_yd_observed"],
            "guard_wm_to_vendor_ok": validate_route_polyline(wm_to_vendor_dense, max_slope_deg=48.0, max_z_step_yd=2.5, loop=False)["ok"],
            "guard_ramp_to_join_max_z": validate_route_polyline(ramp_to_join, max_slope_deg=48.0, max_z_step_yd=2.5, loop=False)["max_z_step_yd_observed"],
        },
    }


def learn_bow_at_weapon_master(backend, char_guid, report, save_fn) -> dict:
    st = safe(backend, char_guid)
    known_before = extract_known_spells_from_state(st)
    if BOW_SPELL in known_before:
        return {"status": "already_known", "spell": BOW_SPELL}

    for entry in (WM_PRIMARY_ENTRY, WM_FALLBACK_ENTRY):
        matches = [o for o in st.get("visible_objects", []) if int(o.get("entry") or 0) == entry]
        if not matches:
            continue
        tguid = str(matches[0]["guid"])
        listing = request_list(backend, tguid)
        row = next((r for r in (listing.get("spells") or []) if int(r.get("spell") or 0) == BOW_SPELL), None)
        if row is None:
            continue
        if int(row.get("usable") or 0) == 2:
            return {"status": "already_known_trainer", "trainer_entry": entry, "spell": BOW_SPELL}
        if int(row.get("usable") or 0) != 0:
            raise RuntimeError(f"Bows (264) not trainable at entry={entry}: {row}")
        buy_spell_verified(backend, tguid, row, self_guid=char_guid, report=report, save=save_fn)
        return {"status": "learned", "trainer_entry": entry, "trainer_guid": tguid, "spell": BOW_SPELL, "cost": int(row.get("cost") or 0)}

    raise RuntimeError("Neither 11868 Sayoc nor 2704 Hanashi visible/trainable for Bows (264)")


def load_gray_entries() -> set[int]:
    p = ROOT / "data/gray_item_prices.json"
    if not p.is_file():
        return set()
    data = json.loads(p.read_text(encoding="utf-8"))
    return {int(k) for k in (data.get("prices") or {}).keys()} - set(PROTECTED_ENTRIES)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--plan-only", action="store_true")
    ap.add_argument("--publish", action="store_true")
    ap.add_argument("--execute", action="store_true")
    ap.add_argument("--run-id", default="ora_lv46_org_prep_20261230")
    ap.add_argument("--char-guid", default="14")
    ap.add_argument("--food-target", type=int, default=140)
    args = ap.parse_args()

    corridors = build_corridors()
    if args.plan_only and not args.publish and not args.execute:
        print(json.dumps(corridors["metrics"], indent=2))
        return

    pub_result = None
    if args.publish:
        draft = make_patrol_draft_v1("orgrimmar", corridors["wt_wm_inn_5yd"])
        pub_result = publish_to_8817("orgrimmar", ROUTE_NAME_WT_TO_WM_TO_INN, draft, overwrite=False)
        print(json.dumps({"publish": pub_result, "metrics": corridors["metrics"]}, indent=2))
        if not pub_result["match"]:
            raise SystemExit("8817 GET verification failed (match=False)")
        if not args.execute:
            return

    if not args.execute:
        print(json.dumps(corridors["metrics"], indent=2))
        return

    report_path = ROOT / f"results/pure_network/lv46_org_prep_{args.run_id}.json"
    if report_path.exists():
        raise SystemExit(f"report already exists: {report_path}")

    db_before = _preflight_db_and_ps(args.char_guid)
    if math.dist(db_before["position"][:3], INN_STAND[:3]) > 6.0:
        raise SystemExit(f"Ora not at Orgrimmar Inn: {db_before['position']}")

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
        "publish_8817": pub_result,
        "corridor_metrics": corridors["metrics"],
        "legs": [],
        "purchases": [],
        "sales": [],
        "repairs": [],
    }

    def save(*_):
        report_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = report_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(report_path)

    def walk_leg(name: str, pts: list[list[float]]):
        cur = list((backend.submitted_position or backend.observed_position)[:3])
        leg_pts = list(pts)
        if math.dist(cur, leg_pts[0][:3]) > 0.25:
            leg_pts = [cur] + leg_pts
        rec = {
            "leg": name,
            "start": cur,
            "target": list(leg_pts[-1][:3]),
            "yards": polyline_length(leg_pts),
            "started_at": time.time(),
        }
        report["legs"].append(rec)
        save()
        follow_detour_corridor(
            backend, leg_pts,
            phase=name, max_segment=12.0, max_total=28.0,
            require_alive=True, save_fn=save,
        )
        rec["end"] = list((backend.submitted_position or backend.observed_position)[:3])
        rec["gap_yd"] = round(math.dist(rec["end"], rec["target"]), 3)
        rec["finished_at"] = time.time()
        save()
        if rec["gap_yd"] > 2.5:
            raise RuntimeError(f"leg {name} ended too far from target: gap={rec['gap_yd']}yd")

    try:
        backend.open()
        st0 = safe(backend, char_guid)
        if (st0.get("self") or {}).get("mounted"):
            dismount_if_mounted(backend, reason="lv46_org_prep_start")
            st0 = safe(backend, char_guid)
        report["before"] = snapshot(st0, self_guid=char_guid)
        save()

        # 1. Inn -> Warrior Trainer (3353 Grezz Ragefist)
        walk_leg("inn_to_warrior_trainer", corridors["inn_to_wt_dense"])
        report["warrior_training"] = train_all_at_npc(
            backend, char_guid, WARRIOR_TRAINER_ENTRY,
            max_level=46, reserve=50000, report=report, save=save,
        )
        save()

        # 2. Warrior Trainer -> Weapon Master (11868 Sayoc / 2704 Hanashi): learn Bows (264)
        walk_leg("warrior_trainer_to_weapon_master", corridors["wt_to_wm_dense"])
        report["weapon_master_bows"] = learn_bow_at_weapon_master(backend, char_guid, report, save)
        save()

        # 3. Weapon Master -> 3409 Zendo'jian: sell gray/junk + repair to 1.0
        walk_leg("weapon_master_to_zendo", corridors["wm_to_vendor_dense"])
        gray_entries = load_gray_entries()
        report["gray_sales"] = sell_replaced_at_vendor(
            backend, char_guid, VENDOR_ENTRY, gray_entries, report["sales"], save,
        )
        report["repair"] = repair_all_damaged_at_vendor(
            backend, char_guid, VENDOR_ENTRY, report["repairs"], save,
        )
        save()

        # 4. 3409 Zendo'jian -> Orgrimmar Inn (6929 Innkeeper Gryshka): top up 8952 Roasted Quail
        walk_leg("zendo_to_inn", corridors["vendor_to_inn_dense"])
        report["food_8952_before"] = count_item_in_bags(safe(backend, char_guid), char_guid, FOOD_8952)
        report["food_purchase"] = buy_item_to_target(
            backend, char_guid, INNKEEPER_ENTRY, FOOD_8952, int(args.food_target), report, save,
        )
        report["food_8952_after"] = count_item_in_bags(safe(backend, char_guid), char_guid, FOOD_8952)
        report["after"] = snapshot(safe(backend, char_guid), self_guid=char_guid)
        report["status"] = "lv46_org_prep_verified"
        save()
    except Exception as exc:
        report["status"] = "error"
        report["error"] = f"{type(exc).__name__}: {exc}"
        save()
        raise
    finally:
        finish_session(backend, report=report, hold_ownership=True, finish_budget_seconds=20.0, checkpoint=save)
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
        "warrior_spells_learned": (report.get("warrior_training") or {}).get("purchased"),
        "weapon_master_bows": report.get("weapon_master_bows"),
        "gray_sold_count": (report.get("gray_sales") or {}).get("sold_count"),
        "repair": report.get("repair"),
        "food_8952_before": report.get("food_8952_before"),
        "food_8952_after": report.get("food_8952_after"),
        "publish_8817": report.get("publish_8817"),
    }, indent=2))


if __name__ == "__main__":
    main()
