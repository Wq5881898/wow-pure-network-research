"""Offline builder, verifier, 3-stage relay orchestrator & :8817 publisher for:
  Camp Taurajo -> The Great Lift (11899 / GUID 16876) -> Shimmering Flats Anchor.

Strictly offline-safe:
  - NEVER opens a game session, NEVER modifies game DB, NEVER edits ``scripts/*.py``.
  - Reuses ``tools/great_lift_transport.py`` (which subclasses ``scripts/agent_wow_transport.py:TransportRideTracker``).
  - Produces two ~5 yd verified land relay stage JSON assets:
      * ``data/stages/30_barrens_taurajo_to_great_lift_top_relay.json``
      * ``data/stages/30_thousand_needles_great_lift_bottom_to_shimmering_flats_relay.json``
  - Links Segment A goal == Great Lift 11899 upper staging point (0.000 yd error),
    Great Lift 11899 lower exit == Segment C login_anchor (0.000 yd error),
    and Segment C goal == ``30_36_thousand_needles_shimmering_flats_5yd.json`` login_anchor (0.000 yd error).
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
import math
from pathlib import Path
import sys
from typing import Any, Callable
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

from great_lift_transport import (
    ELEVATOR_STATION_WMO,
    GREAT_LIFT_11899_DB_GUID,
    GREAT_LIFT_11899_LOWER_EXIT_XYZ,
    GREAT_LIFT_11899_UPPER_STAGE_XYZ,
    GREAT_LIFT_CAR_11899_ROUTE,
    GreatLiftRideTracker,
    PHASE_ARRIVED_AT_DOCK,
    PHASE_BOARD_READY,
    PHASE_DISEMBARKED,
    verify_great_lift_vmap_support,
)

SEG_A_STAGE_ID = "30_barrens_taurajo_to_great_lift_top_relay"
SEG_C_STAGE_ID = "30_thousand_needles_great_lift_bottom_to_shimmering_flats_relay"
TARGET_SHIMMERING_STAGE_PATH = ROOT / "data/stages/30_36_thousand_needles_shimmering_flats_5yd.json"
SEG_A_STAGE_PATH = ROOT / f"data/stages/{SEG_A_STAGE_ID}.json"
SEG_C_STAGE_PATH = ROOT / f"data/stages/{SEG_C_STAGE_ID}.json"

ROUTE_PLANNER_BASE_URL = "http://100.116.145.92:8817"
MAPS_DIR = Path("/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/maps")
MMAPS_DIR = "/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/mmaps"

# Verified anchors:
# - Camp Taurajo South Gate (matches 21_22_barrens_xr_to_taurajo_relay.json goal & 24_26_barrens_taurajo_to_south_beasts_relay.json login_anchor)
TAURAJO_ANCHOR: list[float] = [-2445.0, -2060.0, 97.7301]
GREAT_LIFT_TOP_STAGE: list[float] = list(GREAT_LIFT_11899_UPPER_STAGE_XYZ)
GREAT_LIFT_BOTTOM_EXIT: list[float] = list(GREAT_LIFT_11899_LOWER_EXIT_XYZ)
# Exact login_anchor of data/stages/30_36_thousand_needles_shimmering_flats_5yd.json (Mirage Raceway neutral anchor)
SHIMMERING_FLATS_ANCHOR: list[float] = [-6218.44629, -3968.57983, -58.75008]

# Detour-verified hazard-avoiding via waypoints (Segment A: Barrens plateau, >=52 yd from Alliance Outrunners 5797-5800)
SEG_A_VIA: list[list[float]] = [
    [-2456.0, -2056.0, 95.71258], [-2472.0, -2056.0, 92.23312], [-2488.0, -2040.0, 92.41611],
    [-2504.0, -2032.0, 92.33324], [-2512.0, -2016.0, 92.11627], [-2528.0, -2008.0, 91.96609],
    [-2544.0, -2000.0, 91.88302], [-2560.0, -2008.0, 91.983], [-2584.0, -2032.0, 91.88302],
    [-2608.0, -2056.0, 91.93301], [-2632.0, -2080.0, 92.5162], [-2640.0, -2096.0, 93.82931],
    [-2656.0, -2112.0, 95.34969], [-2672.0, -2120.0, 94.51491], [-2704.0, -2120.0, 92.42287],
    [-2720.0, -2112.0, 93.82393], [-2736.0, -2104.0, 96.0117], [-2756.0, -2113.0, 96.20654],
    [-2776.0, -2096.0, 94.11984], [-2792.0, -2080.0, 94.42609], [-2808.0, -2072.0, 93.47895],
    [-2824.0, -2064.0, 93.06672], [-2824.0, -2032.0, 93.3321], [-2824.0, -2008.0, 94.34525],
    [-2832.0, -1992.0, 96.07397], [-2856.0, -1968.0, 92.7579], [-2872.0, -1976.0, 92.32423],
    [-2883.34155, -1985.78601, 91.93778], [-2920.0, -1952.0, 91.7737], [-2936.0, -1944.0, 92.71044],
    [-2944.0, -1960.0, 91.72392], [-2952.0, -1976.0, 91.98988], [-2960.0, -1992.0, 92.25107],
    [-2976.0, -2000.0, 92.89048], [-2992.0, -1992.0, 92.85561], [-3008.06421, -1971.40637, 92.8587],
    [-3043.66821, -1975.79456, 101.08087], [-3080.0, -2000.0, 93.84261], [-3096.0, -2000.0, 97.87727],
    [-3112.0, -1992.0, 97.6675], [-3128.0, -2000.0, 94.76376], [-3144.0, -1992.0, 92.86727],
    [-3160.0, -1984.0, 92.82388], [-3176.0, -1976.0, 92.00494], [-3216.0, -1952.0, 93.93607],
    [-3240.0, -1928.0, 95.87984], [-3256.0, -1920.0, 96.07954], [-3280.0, -1896.0, 94.94621],
    [-3296.0, -1904.0, 94.64986], [-3312.0, -1904.0, 94.73592], [-3320.0, -1920.0, 92.87955],
    [-3320.0, -1944.0, 92.24578], [-3344.0, -1968.0, 94.71769], [-3360.0, -1976.0, 94.18055],
    [-3376.0, -1984.0, 92.87953], [-3392.0, -1976.0, 92.31288], [-3416.0, -1952.0, 92.51261],
    [-3432.0, -1944.0, 93.9125], [-3448.0, -1952.0, 93.08084], [-3464.0, -1968.0, 92.84621],
    [-3480.0, -1968.0, 94.12917], [-3504.0, -1944.0, 93.31257], [-3520.0, -1936.0, 93.27954],
    [-3552.0, -1936.0, 93.51283], [-3584.0, -1936.0, 93.07954], [-3600.0, -1928.0, 94.54847],
    [-3608.0, -1912.0, 95.27868], [-3624.0, -1896.0, 92.41628], [-3624.0, -1880.0, 91.89606],
    [-3656.0, -1864.0, 92.07954], [-3680.0, -1864.0, 92.71271], [-3696.0, -1856.0, 92.87952],
    [-3712.0, -1856.0, 91.81288], [-3720.0, -1872.0, 92.04634], [-3720.0, -1888.0, 92.48054],
    [-3712.0, -1904.0, 92.57954], [-3728.0, -1920.0, 92.34621], [-3744.0, -1928.0, 92.58356],
    [-3768.0, -1904.0, 92.95045], [-3784.0, -1896.0, 93.05045], [-3800.0, -1904.0, 92.01664],
    [-3816.0, -1912.0, 91.77213], [-3840.0, -1936.0, 91.91664], [-3840.0, -1952.0, 92.64998],
    [-3832.0, -1968.0, 93.151], [-3832.0, -2000.0, 91.81664], [-3832.0, -2016.0, 92.1942],
    [-3848.0, -2024.0, 94.65863], [-3864.0, -2032.0, 94.91716], [-3896.0, -2032.0, 97.05054],
    [-3928.0, -2032.0, 97.15314], [-3952.0, -2032.0, 96.64996], [-3968.0, -2048.0, 92.78329],
    [-4000.0, -2048.0, 91.71664], [-4032.0, -2048.0, 91.71664], [-4064.0, -2048.0, 91.71664],
    [-4088.0, -2048.0, 91.71664], [-4104.0, -2040.0, 91.71664], [-4120.0, -2032.0, 91.78329],
    [-4144.0, -2008.0, 91.81654], [-4160.0, -1992.0, 91.81664], [-4168.0, -1976.0, 91.96777],
    [-4176.0, -1960.0, 91.98331], [-4176.0, -1944.0, 91.81664], [-4200.0, -1920.0, 91.71664],
    [-4208.0, -1904.0, 92.48169], [-4224.0, -1896.0, 92.11664], [-4240.0, -1896.0, 92.2515],
    [-4256.0, -1888.0, 92.2915], [-4272.0, -1888.0, 92.03845], [-4288.0, -1880.0, 92.03846],
    [-4320.0, -1880.0, 91.51635], [-4352.0, -1880.0, 90.10513], [-4384.0, -1880.0, 87.5631],
    [-4416.0, -1880.0, 86.2718], [-4448.0, -1880.0, 86.33816], [-4464.0, -1872.0, 86.1718],
    [-4480.0, -1864.0, 86.1718], [-4504.0, -1864.0, 86.38291], [-4520.0, -1856.0, 86.1718],
    [-4536.0, -1848.0, 86.36852], [-4568.0, -1848.0, 86.23846], [-4584.0, -1840.0, 86.1718],
    [-4600.0, -1832.0, 86.1718], [-4602.0, -1835.0, 86.1718],
]

# Detour-verified zero-blocker via waypoints (Segment C: Thousand Needles canyon -> Shimmering Flats)
SEG_C_VIA: list[list[float]] = [
    [-4693.0, -1856.5, -49.0], [-4695.6001, -1841.20007, -53.56147], [-4704.0, -1824.0, -54.35512],
    [-4712.0, -1808.0, -50.05328], [-4736.0, -1808.0, -45.09485], [-4752.0, -1800.0, -45.22695],
    [-4768.0, -1800.0, -46.20274], [-4784.0, -1792.0, -49.16156], [-4808.0, -1792.0, -52.94699],
    [-4832.0, -1816.0, -53.13059], [-4848.0, -1824.0, -52.46367], [-4864.0, -1824.0, -49.59699],
    [-4888.0, -1800.0, -36.56221], [-4904.0, -1784.0, -35.42659], [-4916.0, -1780.0, -42.0],
    [-4928.0, -1760.0, -52.53032], [-4944.0, -1752.0, -56.65029], [-4960.0, -1744.0, -59.19678],
    [-4976.0, -1736.0, -62.52786], [-5000.0, -1760.0, -64.42211], [-5032.0, -1760.0, -65.33031],
    [-5064.0, -1760.0, -66.00919], [-5096.0, -1760.0, -65.44184], [-5120.0, -1760.0, -65.86365],
    [-5136.0, -1768.0, -65.40536], [-5152.0, -1776.0, -63.98389], [-5176.0, -1800.0, -63.31928],
    [-5192.0, -1816.0, -62.93032], [-5200.0, -1832.0, -62.93032], [-5200.0, -1848.0, -63.09719],
    [-5208.0, -1864.0, -62.61923], [-5224.0, -1880.0, -64.00255], [-5224.0, -1912.0, -63.89702],
    [-5224.0, -1944.0, -63.19679], [-5224.0, -1968.0, -62.66365], [-5224.0, -1992.0, -62.93032],
    [-5232.0, -2008.0, -62.922], [-5248.0, -2024.0, -62.73032], [-5256.0, -2040.0, -62.43034],
    [-5264.0, -2056.0, -61.54059], [-5272.0, -2072.0, -61.0635], [-5272.0, -2088.0, -59.53095],
    [-5280.0, -2104.0, -58.29759], [-5280.0, -2136.0, -52.84537], [-5280.0, -2168.0, -52.16778],
    [-5288.0, -2184.0, -53.03383], [-5296.0, -2200.0, -53.83424], [-5320.0, -2224.0, -55.36711],
    [-5336.0, -2240.0, -55.6369], [-5336.0, -2264.0, -54.75266], [-5344.0, -2280.0, -54.57853],
    [-5344.0, -2304.0, -53.50356], [-5352.0, -2320.0, -51.77809], [-5344.0, -2336.0, -47.72197],
    [-5336.0, -2352.0, -45.17765], [-5336.0, -2384.0, -43.07898], [-5328.0, -2400.0, -43.63478],
    [-5320.0, -2416.0, -43.73265], [-5320.0, -2448.0, -42.70663], [-5328.0, -2464.0, -43.26755],
    [-5344.0, -2480.0, -45.83673], [-5352.0, -2496.0, -47.17025], [-5360.0, -2512.0, -48.9233],
    [-5376.0, -2528.0, -50.3036], [-5392.0, -2536.0, -49.3687], [-5424.0, -2536.0, -48.10422],
    [-5440.0, -2544.0, -48.90357], [-5456.0, -2544.0, -48.96612], [-5480.0, -2568.0, -54.78669],
    [-5504.0, -2592.0, -55.74355], [-5512.0, -2608.0, -54.21872], [-5512.0, -2632.0, -51.49601],
    [-5504.0, -2648.0, -51.17023], [-5520.0, -2664.0, -48.69546], [-5512.0, -2680.0, -49.30702],
    [-5520.0, -2696.0, -49.77301], [-5544.0, -2720.0, -52.15701], [-5552.0, -2736.0, -54.0485],
    [-5552.0, -2768.0, -53.08364], [-5544.0, -2784.0, -51.97342], [-5536.0, -2824.0, -49.86782],
    [-5552.0, -2840.0, -55.00534], [-5560.0, -2856.0, -54.07454], [-5584.0, -2880.0, -48.98519],
    [-5592.0, -2896.0, -46.75531], [-5600.0, -2912.0, -47.27636], [-5616.0, -2928.0, -49.54206],
    [-5624.0, -2944.0, -50.14074], [-5640.0, -2960.0, -48.60743], [-5640.0, -2976.0, -47.82323],
    [-5624.0, -2992.0, -49.88955], [-5616.0, -3008.0, -50.34076], [-5592.0, -3032.0, -50.34959],
    [-5576.0, -3032.0, -50.57407], [-5560.0, -3024.0, -49.05121], [-5536.0, -3024.0, -46.20135],
    [-5512.0, -3048.0, -42.88844], [-5518.0, -3055.0, -42.33577], [-5496.0, -3064.0, -33.06762],
    [-5512.0, -3072.0, -33.69637], [-5536.0, -3096.0, -32.69308], [-5552.0, -3104.0, -34.63729],
    [-5568.0, -3128.0, -39.67175], [-5584.0, -3144.0, -41.82224], [-5584.0, -3176.0, -39.02972],
    [-5584.0, -3192.0, -40.01136], [-5584.0, -3216.0, -44.90959], [-5576.0, -3232.0, -45.57164],
    [-5576.0, -3248.0, -46.30828], [-5560.0, -3264.0, -44.30803], [-5560.0, -3296.0, -42.23233],
    [-5584.0, -3320.0, -39.70783], [-5600.0, -3336.0, -39.22407], [-5608.0, -3352.0, -38.40881],
    [-5608.0, -3384.0, -40.01734], [-5608.0, -3416.0, -46.70809], [-5600.0, -3432.0, -46.85812],
    [-5624.0, -3456.0, -50.30805], [-5640.0, -3464.0, -51.43901], [-5656.0, -3464.0, -50.62473],
    [-5680.0, -3488.0, -56.50804], [-5704.0, -3512.0, -58.30803], [-5720.0, -3520.0, -58.44136],
    [-5744.0, -3544.0, -58.65251], [-5768.0, -3568.0, -58.95348], [-5784.0, -3584.0, -59.17468],
    [-5792.0, -3600.0, -59.50802], [-5816.0, -3624.0, -59.60802], [-5824.0, -3640.0, -59.10802],
    [-5832.0, -3656.0, -58.54133], [-5856.0, -3680.0, -58.70802], [-5888.0, -3680.0, -58.50679],
    [-5904.0, -3672.0, -59.57417], [-5920.0, -3672.0, -59.5235], [-5936.0, -3664.0, -58.50679],
    [-5952.0, -3656.0, -58.70679], [-5968.0, -3656.0, -58.70679], [-5992.0, -3632.0, -58.70679],
    [-6008.0, -3624.0, -58.70679], [-6040.0, -3624.0, -58.70679], [-6056.0, -3632.0, -58.70679],
    [-6080.0, -3656.0, -58.70679], [-6104.0, -3680.0, -58.84013], [-6128.0, -3704.0, -59.72897],
    [-6152.0, -3728.0, -58.60679], [-6160.0, -3744.0, -58.74434], [-6168.0, -3760.0, -58.74434],
    [-6176.0, -3776.0, -58.74434], [-6184.0, -3792.0, -58.74434], [-6192.0, -3808.0, -58.74434],
    [-6200.0, -3824.0, -58.74434], [-6208.0, -3840.0, -58.74434], [-6216.0, -3856.0, -58.51494],
    [-6216.0, -3888.0, -59.05582], [-6224.0, -3904.0, -60.34433], [-6248.0, -3928.0, -58.74434],
    [-6256.0, -3944.0, -58.74434],
]


def make_relay_patrol_draft_v1(source_map: str, points: list[list[float]]) -> dict[str, Any]:
    """Build a non-loop patrol-draft/v1 object matching route_library_store.validate_draft."""
    if len(points) < 2:
        raise ValueError("relay requires at least 2 waypoints")
    waypoints = [{"xyz": [round(float(p[0]), 3), round(float(p[1]), 3), round(float(p[2]), 3)]} for p in points]
    edges = [[i, i + 1] for i in range(len(waypoints) - 1)]
    return {
        "schema": "patrol-draft/v1",
        "source": source_map,
        "loop": False,
        "waypoints": waypoints,
        "edges": edges,
    }


def polyline_length_yd(points: list[list[float]]) -> float:
    """Compute 3D polyline length in yards."""
    return sum(math.dist(a[:3], b[:3]) for a, b in zip(points, points[1:]))


VALID_PLANNER_MAPS = {"barrens": {"barrens"}, "thousand-needles": {"thousand-needles"}}


def validate_relay_draft(data: dict[str, Any], map_key: str) -> None:
    """Validate patrol-draft/v1 schema matching :8817 route-library contract."""
    if map_key not in VALID_PLANNER_MAPS:
        raise ValueError(f"unsupported planner map_key: {map_key!r}")
    if (
        not isinstance(data, dict)
        or data.get("schema") != "patrol-draft/v1"
        or not isinstance(data.get("source"), str)
        or data["source"] not in VALID_PLANNER_MAPS[map_key]
        or type(data.get("loop")) is not bool
    ):
        raise ValueError("invalid patrol-draft/v1 header or map/source mismatch")
    points, edges = data.get("waypoints"), data.get("edges")
    if (
        not isinstance(points, list)
        or not 0 < len(points) <= 10000
        or not all(
            isinstance(p, dict)
            and isinstance(xyz := p.get("xyz"), list)
            and len(xyz) == 3
            and all(type(v) in (int, float) and math.isfinite(v) for v in xyz)
            for p in points
        )
    ):
        raise ValueError("invalid patrol-draft/v1 waypoints")
    if "edges" in data and (
        not isinstance(edges, list)
        or len(edges) > 20000
        or not all(
            isinstance(e, list)
            and len(e) == 2
            and e[0] != e[1]
            and all(type(i) is int and 0 <= i < len(points) for i in e)
            for e in edges
        )
    ):
        raise ValueError("invalid patrol-draft/v1 edges")


def publish_to_8817(
    map_key: str,
    route_name: str,
    draft: dict[str, Any],
    *,
    base_url: str = ROUTE_PLANNER_BASE_URL,
    overwrite: bool = False,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Submit a patrol-draft/v1 route directly (bypassing HTTP proxy) and GET-verify match=True."""
    validate_relay_draft(draft, map_key)
    url = f"{base_url.rstrip('/')}/route-library?{map_key}"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    payload = json.dumps(
        {"action": "save", "name": route_name, "data": draft, "overwrite": bool(overwrite)},
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with opener.open(req, timeout=timeout) as resp:
        save_res = json.loads(resp.read().decode("utf-8"))

    with opener.open(url, timeout=timeout) as resp:
        items = json.loads(resp.read().decode("utf-8"))

    found = next((x for x in items if isinstance(x, dict) and x.get("name") == route_name), None)
    match = found is not None and found.get("data") == draft
    return {
        "map": map_key,
        "name": route_name,
        "url": url,
        "overwrite": bool(overwrite),
        "save_res": save_res,
        "stored_count": len(items),
        "found": found is not None,
        "match": bool(match),
        "waypoints": len(draft["waypoints"]),
        "edges": len(draft["edges"]),
    }


def build_combined_relay_plan() -> dict[str, Any]:
    """Return the canonical 3-stage transfer plan combining land + Great Lift 11899."""
    leg = GREAT_LIFT_CAR_11899_ROUTE.legs["down"]
    return {
        "plan_id": "ora_lv30_taurajo_great_lift_shimmering_flats",
        "map": 1,
        "segments": [
            {
                "id": "segment_a_land",
                "kind": "land_relay",
                "stage_file": str(SEG_A_STAGE_PATH.relative_to(ROOT)).replace("\\", "/"),
                "stage_id": SEG_A_STAGE_ID,
                "planner_map": "barrens",
                "start": list(TAURAJO_ANCHOR),
                "goal": list(GREAT_LIFT_TOP_STAGE),
            },
            {
                "id": "segment_b_lift",
                "kind": "elevator",
                "route_id": GREAT_LIFT_CAR_11899_ROUTE.route_id,
                "direction": "down",
                "entry": GREAT_LIFT_CAR_11899_ROUTE.entry,
                "db_guid": GREAT_LIFT_11899_DB_GUID,
                "display_id": GREAT_LIFT_CAR_11899_ROUTE.display_id,
                "period_ms": GREAT_LIFT_CAR_11899_ROUTE.period_ms,
                "station_wmo": ELEVATOR_STATION_WMO,
                "board_stage_xyzo": list(leg.board_stage_xyzo),
                "exit_stage_xyzo": list(leg.exit_stage_xyzo),
                "board_phase_window_ms": list(leg.board_phase_window_ms),
                "exit_phase_window_ms": list(leg.exit_phase_window_ms),
                "board_floor_z": leg.board_floor_z,
                "exit_floor_z": leg.exit_floor_z,
            },
            {
                "id": "segment_c_land",
                "kind": "land_relay",
                "stage_file": str(SEG_C_STAGE_PATH.relative_to(ROOT)).replace("\\", "/"),
                "stage_id": SEG_C_STAGE_ID,
                "planner_map": "thousand-needles",
                "start": list(GREAT_LIFT_BOTTOM_EXIT),
                "goal": list(SHIMMERING_FLATS_ANCHOR),
                "next_hunting_stage": str(TARGET_SHIMMERING_STAGE_PATH.relative_to(ROOT)).replace("\\", "/"),
            },
        ],
    }


@dataclass
class RelayExecutionResult:
    """Outcome summary of the 3-stage combined transfer orchestrator."""

    completed: bool
    stage_history: list[str]
    board_frames: int
    disembark_frames: int
    final_position_xyzo: tuple[float, float, float, float] | None
    tracker_status: dict[str, Any]


class GreatLiftRelayRunner:
    """3-stage combined transfer orchestrator (Land A -> Great Lift 11899 Down -> Land C).

    Strictly decoupled from live game sockets: runtime callers inject ``walk_land_fn``,
    ``read_world_fn``, and ``send_lift_frames_fn`` callbacks, enabling full deterministic
    offline testing with zero live-session side effects.
    """

    def __init__(
        self,
        *,
        walk_land_fn: Callable[[str, list[float], list[float]], tuple[float, float, float, float]],
        read_world_fn: Callable[[], tuple[dict[str, Any], int]],
        send_lift_frames_fn: Callable[[str, list[Any]], None],
        direction: str = "down",
        run_speed: float = 7.0,
        max_wait_ticks: int = 300,
    ) -> None:
        self.walk_land_fn = walk_land_fn
        self.read_world_fn = read_world_fn
        self.send_lift_frames_fn = send_lift_frames_fn
        self.tracker = GreatLiftRideTracker(direction)
        self.run_speed = float(run_speed)
        self.max_wait_ticks = int(max_wait_ticks)

    def execute(self) -> RelayExecutionResult:
        history: list[str] = []
        # Segment A: Camp Taurajo -> Great Lift Top staging point
        pos_a = self.walk_land_fn(SEG_A_STAGE_ID, list(TAURAJO_ANCHOR), list(GREAT_LIFT_TOP_STAGE))
        if math.dist(pos_a[:3], GREAT_LIFT_TOP_STAGE) > self.tracker.stage_pos_tol:
            raise RuntimeError(f"Segment A ended off-stage: {pos_a[:3]} vs {GREAT_LIFT_TOP_STAGE}")
        history.append("segment_a_done")

        # Segment B.1: Wait for Great Lift 11899 upper stop board window (PHASE_BOARD_READY)
        board_frames_sent = 0
        disembark_frames_sent = 0
        st: dict[str, Any] = self.tracker.status()
        for _ in range(self.max_wait_ticks):
            ws, now_ms = self.read_world_fn()
            st = self.tracker.update(ws, now_monotonic_ms=now_ms)
            if st["phase"] == PHASE_BOARD_READY:
                frames = self.tracker.plan_board_motion(
                    st["phase_ms"],
                    st["transport_guid"],
                    run_speed=self.run_speed,
                )
                self.send_lift_frames_fn("board", frames)
                board_frames_sent = len(frames)
                history.append("segment_b_boarded")
                break
        else:
            raise RuntimeError(f"Timed out waiting for Great Lift upper board window (phase={st['phase']})")

        # Segment B.2: Ride down with land navigation locked until PHASE_ARRIVED_AT_DOCK
        for _ in range(self.max_wait_ticks):
            ws, now_ms = self.read_world_fn()
            st = self.tracker.update(ws, now_monotonic_ms=now_ms)
            if st["phase"] == PHASE_ARRIVED_AT_DOCK:
                if not st["block_land_navigation"]:
                    raise RuntimeError("land navigation must remain blocked while docked aboard")
                me_pos = (ws.get("self") or {}).get("movement", {}).get("position_xyzo")
                start_xy = (float(me_pos[0]), float(me_pos[1])) if me_pos and len(me_pos) >= 2 else None
                frames = self.tracker.plan_disembark_motion(
                    st["phase_ms"],
                    st["transport_guid"],
                    start_xy=start_xy,
                    run_speed=self.run_speed,
                )
                self.send_lift_frames_fn("disembark", frames)
                disembark_frames_sent = len(frames)
                history.append("segment_b_disembark_sent")
                break
        else:
            raise RuntimeError(f"Timed out waiting for Great Lift lower arrival (phase={st['phase']})")

        # Segment B.3: Confirm clean disembark (ONTRANSPORT cleared -> PHASE_DISEMBARKED)
        for _ in range(self.max_wait_ticks):
            ws, now_ms = self.read_world_fn()
            st = self.tracker.update(ws, now_monotonic_ms=now_ms)
            if st["phase"] == PHASE_DISEMBARKED:
                if st["block_land_navigation"]:
                    raise RuntimeError("land navigation remained blocked after disembark")
                history.append("segment_b_disembarked")
                break
        else:
            raise RuntimeError(f"Timed out confirming disembark (phase={st['phase']})")

        # Segment C: Great Lift Bottom exit -> Shimmering Flats Anchor
        pos_c = self.walk_land_fn(SEG_C_STAGE_ID, list(GREAT_LIFT_BOTTOM_EXIT), list(SHIMMERING_FLATS_ANCHOR))
        if math.dist(pos_c[:3], SHIMMERING_FLATS_ANCHOR) > 1.0:
            raise RuntimeError(f"Segment C ended off-anchor: {pos_c[:3]} vs {SHIMMERING_FLATS_ANCHOR}")
        history.append("segment_c_done")
        return RelayExecutionResult(
            completed=True,
            stage_history=history,
            board_frames=board_frames_sent,
            disembark_frames=disembark_frames_sent,
            final_position_xyzo=tuple(float(v) for v in pos_c[:4]),
            tracker_status=st,
        )


def _snap_chain_5yd(nav: Any, start: list[float], via: list[list[float]], goal: list[float]) -> tuple[list[list[float]], list[list[float]]]:
    from build_barrens_12_20_5yd_candidates import resample_path_5yd

    dense: list[list[float]] = []
    cur = list(start)
    for nxt in [*via, goal]:
        seg = nav.safe_hop(cur, nxt)
        dense.extend(seg if not dense else seg[1:])
        cur = dense[-1]
    p5 = resample_path_5yd(dense)
    p5 = [[round(float(p[0]), 5), round(float(p[1]), 5), round(float(p[2]), 5)] for p in p5]
    # Preserve exact verified start/goal coordinates (no artificial micro-edge; endpoint xy matches within 0.001 yd)
    p5[0] = [round(float(v), 5) for v in start]
    p5[-1] = [round(float(v), 5) for v in goal]
    return dense, p5


def _audit_patrols_and_elites(
    p5: list[list[float]],
    spawns: list[dict[str, Any]],
    patrols: list[dict[str, Any]],
) -> dict[str, Any]:
    from agent_wow_field_guard import segment_distance

    xs = [p[0] for p in p5]
    ys = [p[1] for p in p5]
    pat_list = []
    for pat in patrols:
        ppts = pat["points"]
        if not any(min(xs) - 120 <= q[0] <= max(xs) + 120 and min(ys) - 120 <= q[1] <= max(ys) + 120 for q in ppts):
            continue
        best_d = min(
            (segment_distance(q, a, b) for q in ppts for a, b in zip(p5, p5[1:]) if abs(q[2] - 0.5 * (a[2] + b[2])) <= 35.0),
            default=float("inf"),
        )
        if best_d < 150.0:
            pat_list.append({
                "entry": pat["entry"],
                "name": pat["name"],
                "levels": [pat["minlevel"], pat["maxlevel"]],
                "rank": pat["rank"],
                "min_yd": round(best_d, 2),
            })
    pat_list.sort(key=lambda x: x["min_yd"])

    elite_list = []
    for s in spawns:
        if s.get("rank", 0) <= 0:
            continue
        pos = [s["x"], s["y"], s["z"]]
        best_d = min(
            (segment_distance(pos, a, b) for a, b in zip(p5, p5[1:]) if abs(pos[2] - 0.5 * (a[2] + b[2])) <= 35.0),
            default=float("inf"),
        )
        if best_d < 200.0:
            elite_list.append({
                "entry": s["entry"],
                "name": s["name"],
                "levels": [s["min"], s["max"]],
                "rank": s["rank"],
                "min_yd": round(best_d, 2),
            })
    elite_list.sort(key=lambda x: x["min_yd"])
    return {
        "nearest_patrols": pat_list[:8],
        "nearest_elites": elite_list[:8],
        "nearest_elite_yd": elite_list[0]["min_yd"] if elite_list else None,
    }


def _load_hostile_patrols_db(factions: dict[int, Any]) -> list[dict[str, Any]]:
    import os
    import subprocess

    conf = Path("/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/configs/worldserver.conf")
    if not conf.is_file():
        return []
    db_info = None
    for line in conf.read_text(encoding="utf-8", errors="ignore").splitlines():
        if line.strip().startswith("WorldDatabaseInfo"):
            db_info = line.split('"')[1].split(";")
            break
    if not db_info:
        return []
    host, port, user, pwd, dbname = db_info
    mysql_cmd = ["/mnt/c/Program Files/MySQL/MySQL Server 8.4/bin/mysql.exe", "-h", host, "-P", port, "-u", user, "-N", "-B"]
    env = dict(os.environ, MYSQL_PWD=pwd, WSLENV="MYSQL_PWD")

    def q(sql: str) -> list[list[str]]:
        r = subprocess.run(mysql_cmd + ["-e", sql], capture_output=True, text=True, env=env, check=True)
        return [ln.split("\t") for ln in r.stdout.splitlines() if ln.strip()]

    rows = q(
        f"SELECT c.guid, c.id1, ct.name, ct.faction, ct.type, ct.minlevel, ct.maxlevel, ct.rank, ca.path_id "
        f"FROM `{dbname}`.creature c "
        f"JOIN `{dbname}`.creature_template ct ON ct.entry=c.id1 "
        f"JOIN `{dbname}`.creature_addon ca ON ca.guid=c.guid AND ca.path_id>0 "
        f"WHERE c.map=1 AND c.position_x BETWEEN -6500 AND -2350 AND c.position_y BETWEEN -4200 AND -1550"
    )
    out = []
    for r in rows:
        fac_id, ctype, rank = int(r[3]), int(r[4]), int(r[7])
        f = factions.get(fac_id)
        is_h = bool(ctype != 8 and f and (f[5] & 5 or 2 in f[6:10]))
        if not (is_h or rank > 0):
            continue
        pid = int(r[8])
        pts = q(f"SELECT position_x, position_y, position_z FROM `{dbname}`.waypoint_data WHERE id={pid} ORDER BY point")
        if pts:
            out.append({
                "guid": int(r[0]),
                "entry": int(r[1]),
                "name": r[2],
                "minlevel": int(r[5]),
                "maxlevel": int(r[6]),
                "rank": rank,
                "path_id": pid,
                "points": [[float(p[0]), float(p[1]), float(p[2])] for p in pts],
            })
    return out


def build_stage_assets(*, write_files: bool = True) -> dict[str, Any]:
    """Build, validate, and optionally write both relay stage JSON assets."""
    from agent_wow_liquid import OutdoorLiquidMap
    from agent_wow_rectangle_return import return_chunks
    from agent_wow_route_guard import validate_route_polyline
    from agent_wow_surface import create_default_motion_solver
    from agent_wow_surface_plan import load_faction_table
    from build_relay_auto import ResidentNav, audit_corridor, max_5yd_slope
    from leveling_ops import query_map_spawns

    # Verify target Shimmering Flats anchor matches exactly
    shim_stage = json.loads(TARGET_SHIMMERING_STAGE_PATH.read_text(encoding="utf-8"))
    if math.dist(shim_stage["login_anchor"], SHIMMERING_FLATS_ANCHOR) > 1e-4:
        raise RuntimeError(
            f"SHIMMERING_FLATS_ANCHOR mismatch: {SHIMMERING_FLATS_ANCHOR} vs {shim_stage['login_anchor']}"
        )

    # Verify Great Lift VMap support & LoS
    solver = create_default_motion_solver(1, mmaps_dir=MMAPS_DIR)
    try:
        vmap_verify = verify_great_lift_vmap_support(solver.surface)
    finally:
        solver.surface.close()

    spawns = query_map_spawns(1)
    factions = load_faction_table()
    patrols = _load_hostile_patrols_db(factions)
    liquid_map = OutdoorLiquidMap(MAPS_DIR, 1) if MAPS_DIR.is_dir() else None

    with ResidentNav(1) as nav:
        dense_a_out, out_a = _snap_chain_5yd(nav, TAURAJO_ANCHOR, SEG_A_VIA, GREAT_LIFT_TOP_STAGE)
        dense_a_back, back_a = _snap_chain_5yd(nav, GREAT_LIFT_TOP_STAGE, list(reversed(SEG_A_VIA)), TAURAJO_ANCHOR)

        dense_c_out, out_c = _snap_chain_5yd(nav, GREAT_LIFT_BOTTOM_EXIT, SEG_C_VIA, SHIMMERING_FLATS_ANCHOR)
        dense_c_back, back_c = _snap_chain_5yd(nav, SHIMMERING_FLATS_ANCHOR, list(reversed(SEG_C_VIA)), GREAT_LIFT_BOTTOM_EXIT)

    # Validate return_chunks on both directions for both segments
    return_chunks([dict(zip("xyz", p)) for p in out_a], TAURAJO_ANCHOR, GREAT_LIFT_TOP_STAGE)
    return_chunks([dict(zip("xyz", p)) for p in back_a], GREAT_LIFT_TOP_STAGE, TAURAJO_ANCHOR)
    return_chunks([dict(zip("xyz", p)) for p in out_c], GREAT_LIFT_BOTTOM_EXIT, SHIMMERING_FLATS_ANCHOR)
    return_chunks([dict(zip("xyz", p)) for p in back_c], SHIMMERING_FLATS_ANCHOR, GREAT_LIFT_BOTTOM_EXIT)

    results: dict[str, Any] = {"vmap_verify": vmap_verify, "segments": {}}
    configs = [
        (
            "segment_a",
            SEG_A_STAGE_ID,
            SEG_A_STAGE_PATH,
            "barrens",
            "The Barrens - Camp Taurajo South Gate to The Great Lift Top (11899 / GUID 16876 upper staging) 5yd relay",
            TAURAJO_ANCHOR,
            SEG_A_VIA,
            GREAT_LIFT_TOP_STAGE,
            dense_a_out,
            out_a,
            back_a,
            False,  # 4 Lv20-23 wander=20 beasts across Southern Barrens plain (same pattern as 23_27_barrens_taurajo_to_south_eastplain_nopatrol_relay.json)
        ),
        (
            "segment_c",
            SEG_C_STAGE_ID,
            SEG_C_STAGE_PATH,
            "thousand-needles",
            "Thousand Needles - The Great Lift Bottom (11899 / GUID 16876 lower exit) to Shimmering Flats Mirage Raceway Anchor 5yd relay",
            GREAT_LIFT_BOTTOM_EXIT,
            SEG_C_VIA,
            SHIMMERING_FLATS_ANCHOR,
            dense_c_out,
            out_c,
            back_c,
            True,   # 0 hostile blockers, 0 strict violations across all 3698 yd!
        ),
    ]

    for key, stage_id, stage_path, map_key, area, start, via, goal, dense_out, p5_out, p5_back, req_clear in configs:
        m_out = audit_corridor(p5_out, spawns, factions, player_level=30)
        m_dense = audit_corridor(dense_out, spawns, factions, player_level=30)
        chk_out = validate_route_polyline(p5_out, max_slope_deg=35.0, max_z_step_yd=2.5, loop=False)
        chk_back = validate_route_polyline(p5_back, max_slope_deg=35.0, max_z_step_yd=2.5, loop=False)
        if not chk_out["ok"]:
            raise RuntimeError(f"{stage_id} out polyline failed validation: {chk_out}")
        if not chk_back["ok"]:
            raise RuntimeError(f"{stage_id} back polyline failed validation: {chk_back}")
        if req_clear and (m_out["hostile_blockers"] > 0 or m_dense["hostile_blockers"] > 0 or m_out["strict_hostile_violations"]):
            raise RuntimeError(f"{stage_id} failed strict hostile clear gate: {m_out}")

        max_water = 0.0
        if liquid_map is not None:
            for p in p5_out + p5_back:
                ts = liquid_map.terrain_sample(p[0], p[1])
                if ts and float(ts.get("water_depth") or 0.0) > max_water:
                    max_water = float(ts["water_depth"])
        if max_water > 0.5:
            raise RuntimeError(f"{stage_id} entered water depth {max_water:.2f} yd")

        pat_audit = _audit_patrols_and_elites(p5_out, spawns, patrols)
        xs = [p[0] for p in p5_out + p5_back]
        ys = [p[1] for p in p5_out + p5_back]
        bounds = [math.floor(min(xs) - 10), math.ceil(max(xs) + 10), math.floor(min(ys) - 10), math.ceil(max(ys) + 10)]

        spec = {
            "stage_id": stage_id,
            "profile": "AzerothCore 3.3.5a / Horde Orc Warrior",
            "area": area,
            "character_profile": {"race": 2, "class_id": 1},
            "map": 1,
            "bounds": bounds,
            "login_anchor": list(start),
            "out_via": via,
            "goal": list(goal),
            "back_via": list(reversed(via)),
            "refuge": list(start),
            "patrol": [],
            "entries": [],
            "level_band": [28, 33],
            "start_level": 30,
            "stop_level": 36,
            "entry_wait_seconds": 15,
            "require_static_corridor_clear": bool(req_clear),
            "survey_only": True,
            "settle_at_survey_goal": True,
            "world_rows_file": "data/world_creatures_map1.json",
            "min_start_health": 600,
            "min_durability_ratio": 0.3,
            "corridor_mount_enabled": True,
            "mount_spell_id": 580,
            "hazard_avoidance": {
                "player_level_audited": 30,
                "hostile_blockers_5yd": m_out["hostile_blockers"],
                "hostile_blockers_dense": m_dense["hostile_blockers"],
                "strict_hostile_violations": m_out["strict_hostile_violations"],
                "min_hostile_margin_yd": m_out["min_hostile_margin_yd"],
                "nearest_elite_yd": pat_audit["nearest_elite_yd"],
                "nearest_elites": pat_audit["nearest_elites"][:5],
                "nearest_patrols": pat_audit["nearest_patrols"][:6],
            },
            "great_lift_handoff": {
                "route_id": GREAT_LIFT_CAR_11899_ROUTE.route_id,
                "entry": GREAT_LIFT_CAR_11899_ROUTE.entry,
                "db_guid": GREAT_LIFT_11899_DB_GUID,
                "role": "approach_to_upper_stage" if key == "segment_a" else "depart_from_lower_exit",
            },
            "patrol_draft_v1_meta": {
                "source": map_key,
                "map": map_key,
                "loop": False,
                "waypoints": len(p5_out),
            },
            "base": {
                "route_id": stage_id,
                "login_anchor": list(start),
                "goal": list(goal),
                "out": p5_out,
                "back": p5_back,
            },
        }
        if write_files:
            stage_path.write_text(json.dumps(spec, separators=(",", ":")) + "\n", encoding="utf-8")

        results["segments"][key] = {
            "stage_id": stage_id,
            "map_key": map_key,
            "waypoints_5yd": len(p5_out),
            "length_yd": round(polyline_length_yd(p5_out), 2),
            "max_slope_deg_out": round(float(chk_out.get("max_slope_deg_observed") or 0.0), 2),
            "max_slope_deg_back": round(float(chk_back.get("max_slope_deg_observed") or 0.0), 2),
            "max_z_step_out": round(float(chk_out.get("max_z_step_yd_observed") or 0.0), 3),
            "max_5yd_slope_dense": round(max_5yd_slope(dense_out), 3),
            "max_water_yd": round(max_water, 3),
            "hostile_blockers_5yd": m_out["hostile_blockers"],
            "hostile_blockers_dense": m_dense["hostile_blockers"],
            "strict_hostile_violations": m_out["strict_hostile_violations"],
            "min_hostile_margin_yd": m_out["min_hostile_margin_yd"],
            "nearest_patrols": pat_audit["nearest_patrols"][:6],
            "nearest_elites": pat_audit["nearest_elites"][:5],
        }

    # Verify zero-gap handoffs
    results["handoff_errors_yd"] = {
        "seg_a_goal_to_lift_upper_stage": round(math.dist(out_a[-1], GREAT_LIFT_TOP_STAGE), 6),
        "lift_lower_exit_to_seg_c_start": round(math.dist(GREAT_LIFT_BOTTOM_EXIT, out_c[0]), 6),
        "seg_c_goal_to_shimmering_anchor": round(math.dist(out_c[-1], shim_stage["login_anchor"]), 6),
    }
    return results


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build", action="store_true", help="Generate and verify both relay stage JSON files")
    parser.add_argument("--verify-only", action="store_true", help="Verify without overwriting stage JSON files")
    parser.add_argument("--publish", action="store_true", help="Publish Segment A & C to :8817 (overwrite=False) and GET verify match=True")
    parser.add_argument("--overwrite", action="store_true", help="Allow overwrite on :8817 (default False)")
    args = parser.parse_args()

    out: dict[str, Any] = {"combined_plan": build_combined_relay_plan()}
    if args.build or args.verify_only or not args.publish:
        out["build"] = build_stage_assets(write_files=not args.verify_only)

    if args.publish:
        seg_a = json.loads(SEG_A_STAGE_PATH.read_text(encoding="utf-8"))
        seg_c = json.loads(SEG_C_STAGE_PATH.read_text(encoding="utf-8"))
        draft_a = make_relay_patrol_draft_v1("barrens", seg_a["base"]["out"])
        draft_c = make_relay_patrol_draft_v1("thousand-needles", seg_c["base"]["out"])
        out["publish_8817"] = {
            "segment_a": publish_to_8817("barrens", SEG_A_STAGE_ID, draft_a, overwrite=args.overwrite),
            "segment_c": publish_to_8817("thousand-needles", SEG_C_STAGE_ID, draft_c, overwrite=args.overwrite),
        }

    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
