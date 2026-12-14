"""Zero-token offline operations CLI for leveling telemetry, diagnostics, zone scouting, and stage validation.

Never opens a game session or modifies database state. Subcommands:
  ledger           Multi-run scorecard and docs/246 acceptance rollup from run_ledger.jsonl
  diagnose         Deep single-run time split, rejection breakdown, warrior spell health, and long-gap attribution
  report-chain     Compact one-screen end-to-end report for a completed/active chain (replaces ad-hoc scripts)
  scout            Offline spatial clustering over world DB or JSON spawns to propose next-level hunting rectangles
  validate-stages  Verify data/stages/*.json and data/leveling_stages.json have zero .cache refs and valid links
"""
import argparse
from collections import Counter, defaultdict
import json
import math
import os
from pathlib import Path
import statistics
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

from agent_wow_run_ledger import DEFAULT_LEDGER, read_ledger
from leveling_catalog import CATALOG, load_catalog
from leveling_postcheck import (
    audit_packets,
    resolve_packets_path,
    resolve_report_path,
    summarize_diagnostics,
)


def gray_level(player_level):
    pl = int(player_level)
    if pl <= 5:
        return 0
    if pl <= 39:
        return pl - 5 - pl // 10
    if pl <= 59:
        return pl - 1 - pl // 5
    return pl - 9


def rollup_ledger(
    rows,
    *,
    stage_id=None,
    char_guid=None,
    git_rev=None,
    task_type=None,
    min_kills=0,
    window_min_field_s=540.0,
):
    """Aggregate run_ledger.jsonl rows into weighted efficiency and docs/246 acceptance metrics."""
    filtered = []
    for r in rows:
        if stage_id is not None and r.get('stage_id') != stage_id:
            continue
        if char_guid is not None and str(r.get('char_guid')) != str(char_guid):
            continue
        if git_rev is not None and r.get('git_rev') != git_rev:
            continue
        if task_type is not None and r.get('task_type') != task_type:
            continue
        if int(r.get('kills') or 0) < int(min_kills):
            continue
        filtered.append(r)

    if not filtered:
        return {
            'runs': 0,
            'filters': {'stage_id': stage_id, 'char_guid': char_guid, 'git_rev': git_rev, 'task_type': task_type},
            'totals': {},
            'acceptance': {},
            'run_ids': [],
        }

    total_wall = round(sum(float(r.get('wall_s') or 0.0) for r in filtered), 2)
    total_field = round(sum(float(r.get('field_s') or 0.0) for r in filtered), 2)
    total_combat = round(sum(float(r.get('combat_s') or 0.0) for r in filtered), 2)
    total_gray_combat = round(sum(float(r.get('gray_combat_s') or 0.0) for r in filtered), 2)
    total_rest = round(sum(float(r.get('rest_s') or 0.0) for r in filtered), 2)
    total_nav = round(sum(float(r.get('nav_s') or 0.0) for r in filtered), 2)
    total_kills = sum(int(r.get('kills') or 0) for r in filtered)
    total_eff_kills = sum(int(r.get('effective_kills') or 0) for r in filtered)
    total_gray_kills = sum(int(r.get('gray_kills') or 0) for r in filtered)
    total_xp = sum(int(r.get('xp_net') or 0) for r in filtered)
    total_deaths = sum(int(r.get('deaths') or 0) for r in filtered)
    safe65_ok = sum(1 for r in filtered if r.get('safe65'))

    hps = [int(r['min_hp']) for r in filtered if r.get('min_hp') is not None]
    meds = [float(r['median_interkill_s']) for r in filtered if r.get('median_interkill_s') is not None]
    max_gaps = [float(r['max_interkill_s']) for r in filtered if r.get('max_interkill_s') is not None]

    tags = Counter(r.get('failure_tag') or 'unknown' for r in filtered)
    by_rev_windows = Counter()
    for r in filtered:
        is_safe = bool(r.get('safe65')) and int(r.get('deaths') or 0) == 0 and not r.get('error') and not r.get('return_error')
        qualifies_len = (float(r.get('field_s') or 0.0) >= window_min_field_s) or (r.get('stop_reason') == 'stop_level_reached')
        if is_safe and qualifies_len:
            by_rev_windows[r.get('git_rev') or 'unknown'] += 1

    best_rev, best_rev_count = by_rev_windows.most_common(1)[0] if by_rev_windows else (None, 0)
    distinct_guids = sorted({str(r.get('char_guid')) for r in filtered if r.get('char_guid') is not None})
    long_gap_runs = [
        {'run_id': r.get('run_id'), 'max_interkill_s': r.get('max_interkill_s')}
        for r in filtered
        if (r.get('max_interkill_s') or 0) > 180.0
    ]

    weighted_wall_xph = round(total_xp * 3600.0 / total_wall, 1) if total_wall > 0 else None
    weighted_field_xph = round(total_xp * 3600.0 / total_field, 1) if total_field > 0 else None
    weighted_overhead = round((total_wall - total_field) / total_wall, 4) if total_wall > 0 else None
    avg_sec_per_kill = round(total_field / total_kills, 2) if total_kills > 0 else None

    return {
        'runs': len(filtered),
        'filters': {'stage_id': stage_id, 'char_guid': char_guid, 'git_rev': git_rev, 'task_type': task_type},
        'totals': {
            'wall_s': total_wall,
            'field_s': total_field,
            'combat_s': total_combat,
            'gray_combat_s': total_gray_combat,
            'rest_s': total_rest,
            'nav_s': total_nav,
            'weighted_overhead_ratio': weighted_overhead,
            'kills': total_kills,
            'effective_kills': total_eff_kills,
            'gray_kills': total_gray_kills,
            'xp_net': total_xp,
            'weighted_wall_xph': weighted_wall_xph,
            'weighted_field_xph': weighted_field_xph,
            'avg_field_s_per_kill': avg_sec_per_kill,
            'median_of_medians_interkill_s': round(statistics.median(meds), 2) if meds else None,
            'max_interkill_s': round(max(max_gaps), 2) if max_gaps else None,
            'min_hp': min(hps) if hps else None,
            'deaths': total_deaths,
            'safe65_passed': safe65_ok,
            'failure_tags': dict(tags),
        },
        'acceptance': {
            'same_rev_3_window_met': best_rev_count >= 3,
            'best_rev': best_rev,
            'best_rev_qualified_windows': best_rev_count,
            'interkill_under_120s_met': (avg_sec_per_kill is not None and avg_sec_per_kill <= 120.0),
            'zero_deaths_met': total_deaths == 0,
            'all_safe65_met': safe65_ok == len(filtered),
            'cross_character_verified': len(distinct_guids) >= 2,
            'distinct_char_guids': distinct_guids,
            'long_gap_gt_180s_runs': long_gap_runs,
        },
        'run_ids': [r.get('run_id') for r in filtered],
    }


def _run_world_tsv(sql, *, timeout=45):
    if os.name != 'nt':
        win_py = os.environ.get('AGENT_WOW_WIN_PYTHON', '/mnt/c/APP/Python/python.exe')
        proc = subprocess.run(
            [win_py, '-X', 'utf8', '-B', '-c',
             'import sys,json;sys.path.insert(0,"scripts");'
             'from leveling_ops import _run_world_tsv;'
             'print(json.dumps(_run_world_tsv(sys.stdin.read())))'],
            input=sql,
            cwd=str(ROOT),
            encoding='utf-8',
            capture_output=True,
            timeout=timeout,
            check=True,
        )
        return json.loads(proc.stdout)
    from xp_targets import MYSQL, database_settings
    host, port, user, password, database = database_settings()
    proc = subprocess.run(
        [MYSQL, '-h', host, '-P', port, '-u', user,
         '-N', '-B', '--raw', '--default-character-set=utf8mb4', database, '-e', sql],
        cwd=str(ROOT),
        env={**os.environ, 'MYSQL_PWD': password},
        encoding='utf-8',
        capture_output=True,
        timeout=timeout,
    )
    if proc.returncode:
        raise RuntimeError(f'world TSV SELECT failed: {proc.stderr.strip()}')
    return [line.split('\t') for line in proc.stdout.splitlines() if line.strip()]


def query_map_spawns(map_id=1, *, query_fn=None):
    """Read-only world DB query returning all attackable/hostile spawns on a map."""
    from plan_rectangle_area import attackable_factions
    factions = attackable_factions()
    fac_sql = ','.join(str(int(f)) for f in factions) or '0'
    sql = (
        f"SELECT c.guid, t.entry, t.faction, t.type, t.rank, "
        f"t.minlevel, t.maxlevel, c.position_x, c.position_y, c.position_z, "
        f"c.spawntimesecs, c.wander_distance, "
        f"REPLACE(REPLACE(t.name, CHAR(9), ' '), CHAR(10), ' ') "
        f"FROM creature c JOIN creature_template t ON t.entry=c.id1 "
        f"WHERE c.map={int(map_id)} AND t.type<>8 AND t.faction IN ({fac_sql}) "
        f"ORDER BY c.guid"
    )
    if query_fn is not None:
        return query_fn(sql)
    out = []
    for cols in _run_world_tsv(sql):
        if len(cols) < 13:
            continue
        out.append({
            'spawn': int(cols[0]),
            'entry': int(cols[1]),
            'faction': int(cols[2]),
            'type': int(cols[3]),
            'rank': int(cols[4]),
            'min': int(cols[5]),
            'max': int(cols[6]),
            'x': float(cols[7]),
            'y': float(cols[8]),
            'z': float(cols[9]),
            'respawn': int(cols[10]),
            'wander': float(cols[11]),
            'name': cols[12],
        })
    return out


def scout_grinding_zones(
    spawns,
    *,
    player_level,
    min_level=None,
    max_level=None,
    creature_types=None,
    anchor=None,
    max_anchor_distance=None,
    box_radius=95.0,
    bounds_pad=25.0,
    hazard_margin=20.0,
    min_spawns=8,
    top=10,
):
    """Cluster non-gray normal spawns into compact, low-hazard candidate hunting rectangles."""
    lv = int(player_level)
    gray = gray_level(lv)
    lo = int(min_level) if min_level is not None else max(gray + 1, lv - 3)
    hi = int(max_level) if max_level is not None else max(1, lv - 1)
    lo = max(lo, gray + 1)
    if lo > hi:
        raise ValueError(f'empty level target band: [{lo}, {hi}] (gray={gray})')

    allowed_types = {int(t) for t in creature_types} if creature_types else None
    eligible = []
    hazards = []
    for row in spawns:
        if 'x' not in row or 'y' not in row or 'z' not in row:
            continue
        r_type = int(row.get('type', 0))
        if r_type == 8:
            continue
        r_min = int(row.get('min', 0))
        r_max = int(row.get('max', 0))
        r_rank = int(row.get('rank', 0))
        if r_rank > 0 or r_max > lv:
            hazards.append(row)
            continue
        if allowed_types is not None and r_type not in allowed_types:
            continue
        if r_min >= gray + 1 and r_max >= lo and r_max <= hi:
            if anchor is not None and max_anchor_distance is not None:
                if math.hypot(row['x'] - anchor[0], row['y'] - anchor[1]) > float(max_anchor_distance):
                    continue
            eligible.append(row)

    cell = max(10.0, float(box_radius))
    grid = defaultdict(list)
    for idx, r in enumerate(eligible):
        grid[(int(math.floor(r['x'] / cell)), int(math.floor(r['y'] / cell)))].append(idx)

    def neighbors_of(i):
        a = eligible[i]
        cx, cy = int(math.floor(a['x'] / cell)), int(math.floor(a['y'] / cell))
        found = []
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for j in grid.get((cx + dx, cy + dy), ()):
                    b = eligible[j]
                    if math.hypot(a['x'] - b['x'], a['y'] - b['y']) <= box_radius and abs(a['z'] - b['z']) <= 25.0:
                        found.append(j)
        return found

    adj = [neighbors_of(i) for i in range(len(eligible))]
    unassigned = set(range(len(eligible)))
    clusters = []

    while unassigned:
        best_seed = max(
            unassigned,
            key=lambda i: (
                sum(1 for j in adj[i] if j in unassigned),
                -math.hypot(eligible[i]['x'] - anchor[0], eligible[i]['y'] - anchor[1]) if anchor else 0.0,
                -i,
            ),
        )
        members = [j for j in adj[best_seed] if j in unassigned]
        if len(members) < int(min_spawns):
            break
        for j in members:
            unassigned.discard(j)

        rows = [eligible[j] for j in members]
        xs = [r['x'] for r in rows]
        ys = [r['y'] for r in rows]
        zs = [r['z'] for r in rows]
        bounds = [
            round(min(xs) - bounds_pad, 1),
            round(max(xs) + bounds_pad, 1),
            round(min(ys) - bounds_pad, 1),
            round(max(ys) + bounds_pad, 1),
        ]
        center = [
            round(sum(xs) / len(xs), 2),
            round(sum(ys) / len(ys), 2),
            round(sum(zs) / len(zs), 2),
        ]
        width = max(1.0, bounds[1] - bounds[0])
        height = max(1.0, bounds[3] - bounds[2])
        area_10k = (width * height) / 10000.0
        density = round(len(rows) / area_10k, 2)

        hx0, hx1 = bounds[0] - hazard_margin, bounds[1] + hazard_margin
        hy0, hy1 = bounds[2] - hazard_margin, bounds[3] + hazard_margin
        near_hazards = [
            h for h in hazards
            if hx0 <= h['x'] <= hx1 and hy0 <= h['y'] <= hy1 and abs(h['z'] - center[2]) <= 35.0
        ]
        elite_hazards = sum(1 for h in near_hazards if int(h.get('rank', 0)) > 0)

        by_entry = defaultdict(list)
        for r in rows:
            by_entry[int(r['entry'])].append(r)
        entry_summary = []
        for entry, erows in sorted(by_entry.items(), key=lambda kv: (-len(kv[1]), kv[0])):
            respawns = [int(r.get('respawn') or 300) for r in erows]
            entry_summary.append({
                'entry': entry,
                'name': erows[0].get('name', ''),
                'type': int(erows[0].get('type', 0)),
                'count': len(erows),
                'levels': [min(r['min'] for r in erows), max(r['max'] for r in erows)],
                'avg_respawn_s': round(sum(respawns) / len(respawns), 1),
            })

        avg_respawn = round(sum(int(r.get('respawn') or 300) for r in rows) / len(rows), 1)
        spawns_per_hour = round(sum(3600.0 / max(30, int(r.get('respawn') or 300)) for r in rows), 1)
        dist_anchor = round(math.hypot(center[0] - anchor[0], center[1] - anchor[1]), 1) if anchor else None

        # Prefer high sustained spawn rate, zero elite/high-level hazards, and reasonable travel distance.
        hazard_penalty = len(near_hazards) * 25.0 + elite_hazards * 80.0
        anchor_penalty = (dist_anchor / 50.0) if dist_anchor is not None else 0.0
        score = round(spawns_per_hour + density * 4.0 - hazard_penalty - anchor_penalty, 2)

        clusters.append({
            'score': score,
            'spawn_count': len(rows),
            'spawns_per_hour_cap': spawns_per_hour,
            'density_per_10k_sqyd': density,
            'avg_respawn_s': avg_respawn,
            'bounds': bounds,
            'center': center,
            'distance_from_anchor': dist_anchor,
            'nearby_hazards': len(near_hazards),
            'nearby_elites': elite_hazards,
            'entries': entry_summary,
        })

    clusters.sort(key=lambda c: (-c['score'], -c['spawn_count']))
    return {
        'player_level': lv,
        'gray_level': gray,
        'target_band': [lo, hi],
        'eligible_spawns_total': len(eligible),
        'hazards_total': len(hazards),
        'candidates': clusters[:max(1, int(top))],
    }


def validate_stages(*, root=ROOT, check_surface=False):
    """Check catalog and all versioned stage assets under data/stages/."""
    base_root = Path(root)
    issues = []
    checked_stages = []
    checked_memories = []
    surface_solvers = {}
    if check_surface:
        from agent_wow_surface import create_default_motion_solver
        import agent_wow_session as _sess
        default_mmaps = _sess.MMAPS
        if not Path(default_mmaps).exists() and Path('/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/mmaps').exists():
            default_mmaps = '/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/mmaps'
    else:
        default_mmaps = None

    catalog_path = base_root / 'data/leveling_stages.json'
    try:
        catalog = load_catalog(catalog_path)
        for st in catalog['stages']:
            for ev in st.get('evidence') or []:
                if ev.startswith('.cache/'):
                    continue  # historical notes may cite local cache summaries
                if not (base_root / ev).is_file():
                    issues.append(f"catalog {st['from']}->{st['to']} missing evidence: {ev}")
    except Exception as exc:
        issues.append(f'catalog invalid: {exc}')

    stages_dir = base_root / 'data/stages'
    if not stages_dir.is_dir():
        issues.append('data/stages directory missing')
    else:
        for path in sorted(stages_dir.glob('*.json')):
            raw = path.read_text(encoding='utf-8')
            rel = str(path.relative_to(base_root)).replace('\\', '/')
            if '.cache/' in raw or '.cache\\' in raw:
                issues.append(f'{rel}: contains .cache reference')
            try:
                data = json.loads(raw)
            except ValueError as exc:
                issues.append(f'{rel}: invalid JSON ({exc})')
                continue

            if path.name.endswith('_spawns.json'):
                spots = data.get('spots')
                if not isinstance(spots, list):
                    issues.append(f'{rel}: spawn memory missing spots list')
                else:
                    checked_memories.append({'file': rel, 'spots': len(spots)})
                continue

            stage_issues = []
            from agent_wow_jadefire_profiles import load_profiles
            try:
                load_profiles(data)
            except ValueError as exc:
                stage_issues.append(f'invalid jadefire_three_response: {exc}')
            for key in ('stage_id', 'start_level', 'stop_level', 'bounds', 'base'):
                if key not in data:
                    stage_issues.append(f'missing {key}')
            if data.get('start_level', 0) >= data.get('stop_level', 0):
                stage_issues.append('invalid start_level/stop_level')
            raw_bfp = data.get('bag_full_policy')
            if raw_bfp is None and isinstance(data.get('default_flags'), dict):
                raw_bfp = data['default_flags'].get('bag_full_policy')
            if raw_bfp is not None and str(raw_bfp).strip().lower() not in ('xp', 'economy'):
                stage_issues.append(f'invalid bag_full_policy: {raw_bfp!r}')
            cons = data.get('consumables')
            if cons is not None:
                if not isinstance(cons, dict):
                    stage_issues.append('consumables must be an object')
                else:
                    resup = cons.get('resupply')
                    if resup is not None:
                        if not isinstance(resup, dict):
                            stage_issues.append('consumables.resupply must be an object')
                        else:
                            from agent_wow_consumables import validate_food_resupply_counts
                            stage_issues.extend(validate_food_resupply_counts(resup))
            base = data.get('base') or {}
            anchor = base.get('login_anchor') or data.get('login_anchor')
            out = base.get('out') or []
            back = base.get('back') or []
            if not anchor or not out or not back:
                stage_issues.append('missing base.login_anchor/out/back')
            else:
                if math.dist(out[0], anchor) > 0.15:
                    stage_issues.append('base.out[0] != login_anchor')
                if math.dist(out[-1], back[0]) > 0.15:
                    stage_issues.append('base.out[-1] != base.back[0]')
                if math.dist(back[-1], anchor) > 0.15:
                    stage_issues.append('base.back[-1] != login_anchor')
            for ref_key in ('world_rows_file', 'reviewed_surface', 'spawn_memory_file', 'gray_price_file'):
                ref = data.get(ref_key)
                if ref and not (base_root / ref).is_file():
                    stage_issues.append(f'missing {ref_key}: {ref}')
            tail = data.get('guard_retreat_tail')
            if isinstance(tail, dict) and anchor:
                to_ref = tail.get('to_refuge') or []
                from_ref = tail.get('from_refuge') or []
                if not to_ref or not from_ref:
                    stage_issues.append('guard_retreat_tail missing to_refuge/from_refuge')
                else:
                    if math.dist(to_ref[0], anchor) > 0.15:
                        stage_issues.append('guard_retreat_tail.to_refuge[0] != login_anchor')
                    if math.dist(to_ref[-1], from_ref[0]) > 0.15:
                        stage_issues.append('guard_retreat_tail.to_refuge[-1] != from_refuge[0]')
                    if math.dist(from_ref[-1], anchor) > 0.15:
                        stage_issues.append('guard_retreat_tail.from_refuge[-1] != login_anchor')
            svc = data.get('town_service')
            if isinstance(svc, dict) and anchor:
                if not svc.get('vendor_entry'):
                    stage_issues.append('town_service missing vendor_entry')
                to_v = svc.get('to_vendor') or []
                from_v = svc.get('from_vendor') or []
                stand = svc.get('stand_point')
                if to_v or from_v:
                    if not to_v or not from_v:
                        stage_issues.append('town_service missing to_vendor or from_vendor')
                    else:
                        if math.dist(to_v[0], anchor) > 0.15:
                            stage_issues.append('town_service.to_vendor[0] != login_anchor')
                        if math.dist(to_v[-1], from_v[0]) > 0.15:
                            stage_issues.append('town_service.to_vendor[-1] != from_vendor[0]')
                        if math.dist(from_v[-1], anchor) > 0.15:
                            stage_issues.append('town_service.from_vendor[-1] != login_anchor')
                        if stand and math.dist(to_v[-1], stand) > 0.15:
                            stage_issues.append('town_service.stand_point != to_vendor[-1]')
            bexp = data.get('bounds_expansion')
            if bexp is not None:
                if not isinstance(bexp, dict):
                    stage_issues.append('bounds_expansion must be an object')
                else:
                    def _valid_rect(r):
                        return (
                            isinstance(r, list) and len(r) == 4
                            and all(isinstance(v, (int, float)) and math.isfinite(v) for v in r)
                            and float(r[0]) < float(r[1]) and float(r[2]) < float(r[3])
                        )
                    def _rects_touch(a, b, tol=1.0):
                        return (
                            float(a[0]) <= float(b[1]) + tol and float(b[0]) <= float(a[1]) + tol
                            and float(a[2]) <= float(b[3]) + tol and float(b[2]) <= float(a[3]) + tol
                        )
                    for num_key in (
                        'dry_seconds', 'dry_search_steps',
                        'visible_outside_dry_seconds', 'visible_outside_dry_steps',
                        'step_cooldown_seconds', 'prefer_expand_seconds',
                    ):
                        if num_key in bexp and (
                            not isinstance(bexp[num_key], (int, float)) or float(bexp[num_key]) < 0
                        ):
                            stage_issues.append(f'bounds_expansion.{num_key} must be >= 0')
                    if 'selection_mode' in bexp and str(bexp['selection_mode']).strip().lower() not in ('priority', 'nearest'):
                        stage_issues.append(f"bounds_expansion.selection_mode invalid: {bexp['selection_mode']!r}")
                    zones = bexp.get('zones')
                    if not isinstance(zones, list) or not zones:
                        stage_issues.append('bounds_expansion.zones must be a non-empty list')
                    else:
                        prim = data.get('bounds')
                        cum_rects = [prim] if _valid_rect(prim) else []
                        seen_zids = set()
                        for zi, z in enumerate(zones):
                            if not isinstance(z, dict):
                                stage_issues.append(f'bounds_expansion.zones[{zi}] must be an object')
                                continue
                            zid = str(z.get('id') or '').strip()
                            if not zid:
                                stage_issues.append(f'bounds_expansion.zones[{zi}] missing id')
                            elif zid in seen_zids:
                                stage_issues.append(f'bounds_expansion duplicate zone id: {zid}')
                            seen_zids.add(zid)
                            z_rects = z.get('rects') if 'rects' in z else ([z['bounds']] if 'bounds' in z else [])
                            if not isinstance(z_rects, list) or not z_rects or not all(_valid_rect(r) for r in z_rects):
                                stage_issues.append(f'bounds_expansion.zones[{zi}] invalid bounds/rects')
                                continue
                            if cum_rects and not any(_rects_touch(r, prev) for r in z_rects for prev in cum_rects):
                                stage_issues.append(f'bounds_expansion zone {zid or zi} is disconnected from prior bounds')
                            cum_rects.extend(z_rects)
                        sp_list = bexp.get('spawns')
                        if sp_list is not None:
                            if not isinstance(sp_list, list):
                                stage_issues.append('bounds_expansion.spawns must be a list')
                            else:
                                exp_rects = cum_rects[1:] if _valid_rect(prim) else cum_rects
                                for si, sp in enumerate(sp_list):
                                    pos = sp.get('position') or sp.get('pos') if isinstance(sp, dict) else None
                                    if not (isinstance(pos, list) and len(pos) >= 3 and all(isinstance(v, (int, float)) and math.isfinite(v) for v in pos[:3])):
                                        stage_issues.append(f'bounds_expansion.spawns[{si}] invalid position')
                                        continue
                                    if exp_rects and not any(float(r[0]) <= float(pos[0]) <= float(r[1]) and float(r[2]) <= float(pos[1]) <= float(r[3]) for r in exp_rects):
                                        stage_issues.append(f'bounds_expansion.spawns[{si}] outside configured expansion zones')

            surface_audit = None
            if check_surface and out and back:
                map_id = int(data.get('map', 1))
                if map_id not in surface_solvers:
                    surface_solvers[map_id] = create_default_motion_solver(map_id, mmaps_dir=default_mmaps)
                solver = surface_solvers.get(map_id)
                if solver is not None:
                    paths = [out, back]
                    if isinstance(tail, dict):
                        if tail.get('to_refuge'): paths.append(tail['to_refuge'])
                        if tail.get('from_refuge'): paths.append(tail['from_refuge'])
                    if isinstance(svc, dict):
                        if svc.get('to_vendor'): paths.append(svc['to_vendor'])
                        if svc.get('from_vendor'): paths.append(svc['from_vendor'])
                    tot = {'total_points': 0, 'map_snapped': 0, 'vmap_snapped': 0, 'fallback_nav': 0, 'steep_count': 0, 'drop_count': 0, 'max_z_delta': 0.0}
                    for raw_p in paths:
                        if len(raw_p) < 2: continue
                        pts_d = [{'x': p[0], 'y': p[1], 'z': p[2]} for p in raw_p[1:]]
                        solved = solver.solve_path(raw_p[0], pts_d, allow_swim=bool(data.get('allow_water_nav')))
                        sm = solved.summary
                        for k in ('total_points', 'map_snapped', 'vmap_snapped', 'fallback_nav', 'steep_count'):
                            tot[k] += int(sm.get(k, 0))
                        tot['max_z_delta'] = max(tot['max_z_delta'], float(sm.get('max_z_delta', 0.0)))
                        tot['drop_count'] += int(sm.get('fall_events', 0))
                    fb_ratio = round(tot['fallback_nav'] / max(1, tot['total_points']), 4)
                    tot['fallback_ratio'] = fb_ratio
                    surface_audit = tot
                    if fb_ratio > 0.25:
                        stage_issues.append(f'high surface fallback ratio: {fb_ratio:.1%} ({tot["fallback_nav"]}/{tot["total_points"]})')

            if stage_issues:
                issues.extend(f'{rel}: {msg}' for msg in stage_issues)
            entry_rec = {
                'file': rel,
                'stage_id': data.get('stage_id'),
                'band': [data.get('start_level'), data.get('stop_level')],
                'default_flags': data.get('default_flags'),
                'ok': len(stage_issues) == 0,
            }
            if surface_audit is not None:
                entry_rec['surface_audit'] = surface_audit
            checked_stages.append(entry_rec)

    for solver in surface_solvers.values():
        if solver is not None:
            try:
                solver.surface.close()
            except Exception:
                pass

    return {
        'ok': len(issues) == 0,
        'stages': checked_stages,
        'spawn_memories': checked_memories,
        'issues': issues,
    }


def _print_ledger(res):
    if res['runs'] == 0:
        print('no matching ledger rows')
        return
    t = res['totals']
    a = res['acceptance']
    print(f"runs={res['runs']} wall={t['wall_s']}s field={t['field_s']}s overhead={t['weighted_overhead_ratio']}")
    print(f"kills={t['kills']}(eff={t['effective_kills']},gray={t['gray_kills']}) xp=+{t['xp_net']} wall_xph={t['weighted_wall_xph']} field_xph={t['weighted_field_xph']}")
    print(f"pacing: avg_field_s/kill={t['avg_field_s_per_kill']}s med_interkill={t['median_of_medians_interkill_s']}s max_gap={t['max_interkill_s']}s min_hp={t['min_hp']} deaths={t['deaths']} safe65={t['safe65_passed']}/{res['runs']}")
    print(
        f"docs/246 gates: 3_win_same_rev={a['same_rev_3_window_met']}({a['best_rev']}:{a['best_rev_qualified_windows']}) "
        f"<=120s/kill={a['interkill_under_120s_met']} zero_deaths={a['zero_deaths_met']} "
        f"cross_char={a['cross_character_verified']}({a['distinct_char_guids']}) gaps>180s={len(a['long_gap_gt_180s_runs'])}"
    )


def _print_diagnose(diag, pkt=None):
    s = diag['summary']
    print(f"run={s.get('run_id')} stage={s.get('stage_id')} guid={s.get('char_guid')} tag={s.get('failure_tag')} stop={s.get('stop_reason')}")
    res_part = f" resume={s.get('resume_s')}s({s.get('resume_count')}x)" if (s.get('resume_count') or s.get('resume_s')) else ''
    print(
        f"time: wall={s.get('wall_s')}s entry={s.get('entry_s')}s field={s.get('field_s')}s "
        f"(combat={s.get('combat_s')}s gray={s.get('gray_combat_s')}s rest={s.get('rest_s')}s nav={s.get('nav_s')}s/{s.get('nav_queries')}q{res_part} move={s.get('move_other_s')}s) "
        f"exit+65={s.get('exit_safe65_s')}s ovh={s.get('overhead_ratio')}"
    )
    print(f"yield: kills={s.get('kills')}(gray={s.get('gray_kills')}) xp=+{s.get('xp_net')} wall_xph={s.get('wall_xph')} field_xph={s.get('field_xph')} min_hp={s.get('min_hp')} gaps={s.get('median_interkill_s')}/{s.get('p90_interkill_s')}/{s.get('max_interkill_s')}s")
    if diag['contact_branches']:
        print(f"contacts: {diag['contact_branches']}")
    if diag['patrol_statuses']:
        print(f"patrol: {diag['patrol_statuses']}")
    if diag['dispatch_rejection_outcomes']:
        print(f"dispatch_rejections: {diag['dispatch_rejection_outcomes']}")
    if any(diag.get('stale_unit_outcomes', {}).values()):
        print(f"stale_unit_outcomes: {diag['stale_unit_outcomes']}")
    if diag['recovery_incoming_decisions']:
        print(f"recovery_incoming: {diag['recovery_incoming_decisions']}")
    if diag['warrior_spells']:
        parts = [f"{sid}:{st['go_hits']}/{st['dispatches']}(fail={st['cast_failed']})" for sid, st in diag['warrior_spells'].items()]
        print('warrior_spells: ' + ', '.join(parts))
    bexp = diag.get('bounds_expansion') or {}
    if bexp.get('enabled') or bexp.get('events'):
        evs = bexp.get('events') or []
        ev_str = ', '.join(
            f"t{e.get('tier')}:{e.get('zone_id')}({e.get('reason')},dry={e.get('dry_seconds')}s,vis={e.get('visible_in_zone_count')},spots={e.get('active_spots')})"
            for e in evs
        ) or 'none'
        print(f"bounds_expansion: enabled={bexp.get('enabled')} rects={bexp.get('active_rects')} events={len(evs)} [{ev_str}]")
    if diag['long_gaps']:
        print(f"long_gaps({len(diag['long_gaps'])}):")
        for g in diag['long_gaps']:
            print(f"  kill {g['from_kill']}->{g['to_kill']} gap={g['gap_seconds']}s fight={g['next_fight_seconds']}s moves={g['move_chunks']} contacts={g['contact_stops']} patrol={g['patrol_statuses']}")
    if pkt:
        print(f"packets: n={pkt['packet_count']} complete={pkt['capture_complete']} hp0={pkt['distinct_hp0_targets']} min_hp={pkt['min_captured_health']} post_stop_attacks={len(pkt['post_stop_level_attack_starts'])}")
    if diag['hints']:
        print('hints: ' + ' | '.join(diag['hints']))


def summarize_chain_report(chain_or_path, *, with_packets=False, results_dir=None):
    """Build a compact mutually-exclusive end-to-end summary for a chain run."""
    res_dir = Path(results_dir) if results_dir else (ROOT / 'results/pure_network')
    p = Path(chain_or_path)
    if not p.is_file():
        cand = res_dir / f'chain_{chain_or_path}_summary.json'
        p = cand if cand.is_file() else (ROOT / chain_or_path)
    if not p.is_file():
        raise FileNotFoundError(f'chain summary not found for {chain_or_path!r}')
    ch = json.loads(p.read_text(encoding='utf-8'))
    segs = ch.get('segments') or []

    totals = {'wall_s': 0.0, 'entry_s': 0.0, 'field_s': 0.0, 'combat_s': 0.0, 'rest_s': 0.0,
              'nav_s': 0.0, 'resume_s': 0.0, 'move_other_s': 0.0, 'exit_safe65_s': 0.0,
              'kills': 0, 'gray_kills': 0, 'xp_net': 0, 'resume_count': 0}
    min_hps = []
    seg_rows = []
    last_pkt = None
    for s in segs:
        rid = s.get('run_id')
        t_path = res_dir / f'trial_{rid}.json'
        row = None
        if t_path.is_file():
            rep = json.loads(t_path.read_text(encoding='utf-8'))
            from agent_wow_run_ledger import summarize_trial_report
            row = summarize_trial_report(rep, git_rev='')
        wall_s = float((row or {}).get('wall_s') if (row and row.get('wall_s') is not None) else (s.get('wall_s') or 0.0))
        field_s = float((row or {}).get('field_s') if (row and row.get('field_s') is not None) else (s.get('field_s') or 0.0))
        entry_s = float((row or {}).get('entry_s') or 0.0)
        exit_s = float((row or {}).get('exit_safe65_s') or max(0.0, wall_s - field_s - entry_s))
        combat_s = float((row or {}).get('combat_s') or 0.0)
        rest_s = float((row or {}).get('rest_s') or 0.0)
        nav_s = float((row or {}).get('nav_s') or 0.0)
        resume_s = float((row or {}).get('resume_s') if row else (s.get('resume_s') or 0.0))
        resume_n = int((row or {}).get('resume_count') if row else (s.get('resume_count') or 0))
        move_s = float((row or {}).get('move_other_s') if (row and row.get('move_other_s') is not None) else max(0.0, field_s - combat_s - rest_s - nav_s - resume_s))
        kills = int(s.get('kills') or 0)
        gray = int(s.get('gray_kills') or 0)
        xp = int(s.get('xp_net') or 0)
        mhp = s.get('min_hp')
        if mhp is not None:
            min_hps.append(int(mhp))
        totals['wall_s'] += wall_s
        totals['entry_s'] += entry_s
        totals['field_s'] += field_s
        totals['combat_s'] += combat_s
        totals['rest_s'] += rest_s
        totals['nav_s'] += nav_s
        totals['resume_s'] += resume_s
        totals['move_other_s'] += move_s
        totals['exit_safe65_s'] += exit_s
        totals['kills'] += kills
        totals['gray_kills'] += gray
        totals['xp_net'] += xp
        totals['resume_count'] += resume_n
        seg_rows.append({
            'seg': s.get('segment_index'), 'run_id': rid, 'wall_s': round(wall_s, 1), 'field_s': round(field_s, 1),
            'kills': kills, 'xp_net': xp, 'wall_xph': s.get('wall_xph'), 'field_xph': s.get('field_xph'),
            'resumes': resume_n, 'min_hp': mhp, 'stop': s.get('stop_reason'),
        })

    started_at = ch.get('started_at')
    finished_at = ch.get('finished_at')
    end_to_end_s = round(max(totals['wall_s'], float(finished_at) - float(started_at)), 2) if (started_at and finished_at) else round(totals['wall_s'], 2)
    inter_seg_s = round(max(0.0, end_to_end_s - totals['wall_s']), 2)

    def _rate(sec):
        if sec <= 0:
            return {'minutes': 0.0, 'kills_per_min': None, 'xp_per_min': None, 'xph': None}
        m = sec / 60.0
        return {
            'minutes': round(m, 1),
            'kills_per_min': round(totals['kills'] / m, 2),
            'xp_per_min': round(totals['xp_net'] / m, 1),
            'xph': round(totals['xp_net'] * 3600.0 / sec, 1),
        }

    if with_packets and segs:
        last_rid = segs[-1].get('run_id')
        p_path = resolve_packets_path(last_rid)
        if p_path is not None:
            t_last = res_dir / f'trial_{last_rid}.json'
            stop_lv = None
            if t_last.is_file():
                stop_lv = (json.loads(t_last.read_text(encoding='utf-8')).get('trial_config') or {}).get('stop_level')
            last_pkt = audit_packets(p_path, stop_level=stop_lv, char_guid=ch.get('char_guid'))

    return {
        'chain_id': ch.get('chain_id'),
        'stage_id': ch.get('stage_id'),
        'char_guid': ch.get('char_guid'),
        'state': ch.get('state'),
        'reason': ch.get('reason'),
        'segments_completed': len(segs),
        'kills': totals['kills'],
        'gray_kills': totals['gray_kills'],
        'xp_net': totals['xp_net'],
        'min_hp': min(min_hps) if min_hps else None,
        'resume_count': totals['resume_count'],
        'time_s': {k: round(v, 1) for k, v in {**totals, 'end_to_end_s': end_to_end_s, 'inter_seg_s': inter_seg_s}.items() if k.endswith('_s')},
        'rates': {'field': _rate(totals['field_s']), 'sum_wall': _rate(totals['wall_s']), 'end_to_end': _rate(end_to_end_s)},
        'segments': seg_rows,
        'last_db': (segs[-1].get('db_after') if segs else None),
        'last_packet_audit': last_pkt,
    }


def _print_chain_report(rep):
    t = rep['time_s']
    e2e = max(1e-6, t['end_to_end_s'])
    rf, rw, re = rep['rates']['field'], rep['rates']['sum_wall'], rep['rates']['end_to_end']
    print(f"chain={rep['chain_id']} stage={rep['stage_id']} guid={rep['char_guid']} state={rep['state']} reason={rep['reason']} segs={rep['segments_completed']}")
    print(f"yield: kills={rep['kills']}(gray={rep['gray_kills']}) xp=+{rep['xp_net']} min_hp={rep['min_hp']} resumes={rep['resume_count']}({t['resume_s']}s)")
    print(f"rates: field={rf['minutes']}m ({rf['kills_per_min']}/m, {rf['xp_per_min']}xp/m, {rf['xph']}xp/h) | wall={rw['minutes']}m ({rw['kills_per_min']}/m, {rw['xph']}xp/h) | e2e={re['minutes']}m ({re['kills_per_min']}/m, {re['xp_per_min']}xp/m, {re['xph']}xp/h)")
    print(
        f"split(e2e={t['end_to_end_s']}s): combat={t['combat_s']}s({t['combat_s']/e2e:.1%}) "
        f"move={t['move_other_s']}s({t['move_other_s']/e2e:.1%}) rest={t['rest_s']}s({t['rest_s']/e2e:.1%}) "
        f"nav={t['nav_s']}s({t['nav_s']/e2e:.1%}) resume={t['resume_s']}s({t['resume_s']/e2e:.1%}) "
        f"entry={t['entry_s']}s({t['entry_s']/e2e:.1%}) exit+65={t['exit_safe65_s']}s({t['exit_safe65_s']/e2e:.1%}) "
        f"inter={t['inter_seg_s']}s({t['inter_seg_s']/e2e:.1%})"
    )
    for s in rep['segments']:
        print(f"  s{s['seg']:2d}: wall={s['wall_s']:6.1f}s field={s['field_s']:6.1f}s kills={s['kills']:2d} xp=+{s['xp_net']:4d} wxph={s['wall_xph']} res={s['resumes']} mhp={s['min_hp']} stop={s['stop']}")
    if rep.get('last_db'):
        db = rep['last_db']
        print(f"last_db: lv={db.get('level')} xp={db.get('xp')} hp={db.get('health')} online={db.get('online')} flags={db.get('flags')} dur={db.get('durability_ratio')} pos={db.get('position')}")
    if rep.get('last_packet_audit'):
        pa = rep['last_packet_audit']
        print(f"last_pkt: n={pa['packet_count']} complete={pa['capture_complete']} hp0={pa['distinct_hp0_targets']} min_hp={pa['min_captured_health']} first_stop_seq={pa['first_stop_level_sequence']} post_stop_atk={len(pa['post_stop_level_attack_starts'])} err={pa['decode_errors']}")


def _print_scout(res):
    print(f"scout lv={res['player_level']} (gray<={res['gray_level']}) band={res['target_band']} eligible={res['eligible_spawns_total']} hazards={res['hazards_total']}")
    for idx, c in enumerate(res['candidates'], 1):
        names = ', '.join(f"{e['name']}({e['entry']} lv{e['levels'][0]}-{e['levels'][1]} x{e['count']})" for e in c['entries'][:3])
        dist = f" dist={c['distance_from_anchor']}yd" if c['distance_from_anchor'] is not None else ''
        print(f"#{idx} score={c['score']} spawns={c['spawn_count']} cap={c['spawns_per_hour_cap']}/h dens={c['density_per_10k_sqyd']} haz={c['nearby_hazards']}(elite={c['nearby_elites']}){dist} bounds={c['bounds']} | {names}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)

    p_led = sub.add_parser('ledger', help='Aggregate run_ledger.jsonl into weighted efficiency & docs/246 scorecard')
    p_led.add_argument('--ledger', type=Path, default=DEFAULT_LEDGER)
    p_led.add_argument('--stage-id', default=None)
    p_led.add_argument('--char-guid', default=None)
    p_led.add_argument('--git-rev', default=None)
    p_led.add_argument('--task-type', default='grind')
    p_led.add_argument('--min-kills', type=int, default=0)
    p_led.add_argument('--json', action='store_true')

    p_diag = sub.add_parser('diagnose', help='Deep single-run diagnostic summary and long-gap attribution')
    p_diag.add_argument('run', help='Run ID or path to trial_*.json')
    p_diag.add_argument('--long-gap-seconds', type=float, default=120.0)
    p_diag.add_argument('--with-packets', action='store_true')
    p_diag.add_argument('--json', action='store_true')

    p_rc = sub.add_parser('report-chain', help='Compact one-screen end-to-end report for a chain summary')
    p_rc.add_argument('chain', help='Chain ID or path to chain_*_summary.json')
    p_rc.add_argument('--with-packets', action='store_true')
    p_rc.add_argument('--json', action='store_true')

    p_scout = sub.add_parser('scout', help='Find candidate next-level hunting rectangles offline from world DB or JSON')
    p_scout.add_argument('--level', type=int, required=True, help='Player level to scout for (1-60)')
    p_scout.add_argument('--map', type=int, default=1, help='Map ID (default 1=Kalimdor)')
    p_scout.add_argument('--min-level', type=int, default=None)
    p_scout.add_argument('--max-level', type=int, default=None)
    p_scout.add_argument('--types', default=None, help='Comma-separated creature_template.type IDs (e.g. 1 for Beasts)')
    p_scout.add_argument('--anchor', type=float, nargs=3, default=None, metavar=('X', 'Y', 'Z'))
    p_scout.add_argument('--max-anchor-distance', type=float, default=None)
    p_scout.add_argument('--box-radius', type=float, default=95.0)
    p_scout.add_argument('--min-spawns', type=int, default=8)
    p_scout.add_argument('--top', type=int, default=10)
    p_scout.add_argument('--spawns-file', type=Path, default=None, help='Optional pre-exported JSON list of spawn rows')
    p_scout.add_argument('--json', action='store_true')

    p_val = sub.add_parser('validate-stages', help='Validate data/stages/*.json and data/leveling_stages.json')
    p_val.add_argument('--surface', action='store_true', help='Also run .map + vmaps surface/slope audit on all stage corridors')
    p_val.add_argument('--json', action='store_true')

    args = parser.parse_args()

    if args.command == 'ledger':
        rows = read_ledger(args.ledger if args.ledger.is_absolute() else (ROOT / args.ledger))
        res = rollup_ledger(
            rows,
            stage_id=args.stage_id,
            char_guid=args.char_guid,
            git_rev=args.git_rev,
            task_type=args.task_type,
            min_kills=args.min_kills,
        )
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            _print_ledger(res)
        return

    if args.command == 'diagnose':
        report_path = resolve_report_path(args.run)
        report = json.loads(report_path.read_text(encoding='utf-8'))
        diag = summarize_diagnostics(report, long_gap_seconds=args.long_gap_seconds)
        pkt = None
        if args.with_packets:
            run_id = report.get('run') or report_path.stem.removeprefix('trial_')
            p_path = resolve_packets_path(run_id)
            if p_path is not None:
                stop_lv = (report.get('trial_config') or {}).get('stop_level')
                pkt = audit_packets(p_path, stop_level=stop_lv, char_guid=report.get('char_guid'))
        if args.json:
            print(json.dumps({'diagnostics': diag, 'packet_audit': pkt}, ensure_ascii=False, indent=2))
        else:
            _print_diagnose(diag, pkt)
        return

    if args.command == 'report-chain':
        rep = summarize_chain_report(args.chain, with_packets=args.with_packets)
        if args.json:
            print(json.dumps(rep, ensure_ascii=False, indent=2))
        else:
            _print_chain_report(rep)
        return

    if args.command == 'scout':
        if args.spawns_file is not None:
            spawns = json.loads(args.spawns_file.read_text(encoding='utf-8'))
        else:
            spawns = query_map_spawns(args.map)
        creature_types = [int(t.strip()) for t in args.types.split(',') if t.strip()] if args.types else None
        res = scout_grinding_zones(
            spawns,
            player_level=args.level,
            min_level=args.min_level,
            max_level=args.max_level,
            creature_types=creature_types,
            anchor=args.anchor,
            max_anchor_distance=args.max_anchor_distance,
            box_radius=args.box_radius,
            min_spawns=args.min_spawns,
            top=args.top,
        )
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            _print_scout(res)
        return

    if args.command == 'validate-stages':
        res = validate_stages(root=ROOT, check_surface=bool(args.surface))
        print(json.dumps(res, ensure_ascii=False, indent=2))
        raise SystemExit(0 if res['ok'] else 1)


if __name__ == '__main__':
    main()
