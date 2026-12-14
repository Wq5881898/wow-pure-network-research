"""Unified append-only run telemetry ledger (results/pure_network/run_ledger.jsonl).

Summarizes every grind, survey, prep, or recovery report into one consistent
JSONL row so multi-run efficiency, overhead ratios, combat rotation health,
and failure reasons can be tracked without scraping thousands of raw JSONs.
"""
import argparse
import glob
import json
import math
import subprocess
import time
from pathlib import Path

DEFAULT_LEDGER = Path('results/pure_network/run_ledger.jsonl')


def current_git_rev():
    try:
        out = subprocess.check_output(
            ['git', 'rev-parse', '--short', 'HEAD'],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=5,
        ).strip()
        return out or None
    except Exception:
        return None


def _percentile(values, pct):
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(float(ordered[0]), 2)
    idx = (len(ordered) - 1) * (pct / 100.0)
    lo = int(math.floor(idx))
    hi = int(math.ceil(idx))
    if lo == hi:
        return round(float(ordered[lo]), 2)
    frac = idx - lo
    return round(float(ordered[lo] * (1.0 - frac) + ordered[hi] * frac), 2)


def _interkill_seconds(report):
    units = report.get('units') or []
    kill_times = []
    # Prefer unit-level completion timestamps if present; fall back to contacts + duration.
    contacts = report.get('contacts') or []
    for idx, unit in enumerate(units):
        if unit.get('terminal') != 'dead' and unit.get('result') != 'target_dead':
            continue
        if 'finished_at' in unit:
            kill_times.append(float(unit['finished_at']))
        elif 'started_at' in unit and 'duration' in unit:
            kill_times.append(float(unit['started_at']) + float(unit['duration']))
        elif idx < len(contacts) and contacts[idx].get('monotonic_ms') is not None:
            kill_times.append(float(contacts[idx]['monotonic_ms']) / 1000.0 + float(unit.get('duration', 0.0)))
    if len(kill_times) < 2:
        return []
    return [max(0.0, b - a) for a, b in zip(kill_times, kill_times[1:])]


def _classify_failure_tag(report):
    err = str(report.get('error') or '')
    ret_err = str(report.get('return_error') or '')
    stop = str(report.get('field_stop') or '')
    combined = f'{err} {ret_err} {stop}'.lower()
    if 'corpse recovery' in combined or 'ghost' in combined:
        return 'death_or_corpse'
    if 'bridge session not ready' in combined or 'transport' in combined:
        return 'bridge_disconnect'
    if 'timed out' in combined or 'timeout' in combined:
        return 'timeout'
    if 'projection' in combined or 'nav' in combined:
        return 'nav_projection'
    if 'neighbor' in combined or 'risk gate' in combined:
        return 'risk_or_neighbor_gate'
    if 'incoming' in combined or 'attacker' in combined:
        return 'add_or_incoming'
    if 'stop_level_reached' in combined:
        return 'stop_level_reached'
    if err or ret_err:
        return 'other_error'
    return 'clean'


def summarize_trial_report(report, *, stage_id=None, char_guid=None, task_type=None, git_rev=None):
    tc = report.get('trial_config') or {}
    started = report.get('started')
    finished = report.get('finished')
    field_start = report.get('field_start')
    field_end = report.get('field_end')

    wall_s = round(finished - started, 2) if (started and finished) else None
    field_s = round(field_end - field_start, 2) if (field_start and field_end) else None
    entry_s = round(field_start - started, 2) if (started and field_start) else None
    exit_safe65_s = round(finished - field_end, 2) if (field_end and finished) else None

    units = report.get('units') or []
    kills = [u for u in units if u.get('terminal') == 'dead' or u.get('result') == 'target_dead']
    gray_kills = [
        u for u in kills
        if ((u.get('after') or {}).get('xp') or 0) - ((u.get('before') or {}).get('xp') or 0) == 0
        and (u.get('after') or {}).get('level') == (u.get('before') or {}).get('level')
    ]
    effective_kills = len(kills) - len(gray_kills)
    combat_s = round(sum(float(u.get('duration', 0.0)) for u in units), 2)
    if tc.get('bow_pull'):
        from agent_wow_bow_pull import bow_combat_seconds
        combat_s = bow_combat_seconds(report)
    gray_combat_s = round(sum(float(u.get('duration', 0.0)) for u in gray_kills), 2)

    waits = report.get('waits') or []
    rest_s = round(sum(float(w.get('seconds', w.get('elapsed', 0.0))) for w in waits if isinstance(w, dict)), 2)

    navs = report.get('nav') or []
    nav_s = round(sum(float(n.get('elapsed', 0.0)) for n in navs if isinstance(n, dict)), 2)

    resumes = [x for x in (report.get('session_resumes') or []) if isinstance(x, dict)]
    resume_count = sum(1 for x in resumes if x.get('status') == 'resumed')
    resume_s = round(sum(float(x.get('total_seconds', 0.0)) for x in resumes), 2)

    move_other_s = (
        round(max(0.0, field_s - combat_s - rest_s - nav_s - resume_s), 2)
        if field_s is not None
        else None
    )
    overhead_ratio = (
        round((wall_s - field_s) / wall_s, 4)
        if (wall_s and field_s is not None and wall_s > 0)
        else None
    )

    initial = report.get('initial') or {}
    final = report.get('final') or {}
    level_start = initial.get('level')
    level_end = final.get('level') if final else (units[-1].get('after', {}).get('level') if units else level_start)
    xp_start = initial.get('xp')
    xp_end = final.get('xp') if final else (units[-1].get('after', {}).get('xp') if units else xp_start)
    if xp_start is not None and xp_end is not None:
        if level_end == level_start:
            xp_net = int(xp_end) - int(xp_start)
        elif level_end == (level_start or 0) + 1 and initial.get('next_xp'):
            xp_net = int(initial['next_xp']) - int(xp_start) + int(xp_end)
        else:
            # Sum per-unit positive deltas plus any post-levelup residual when crossing a level boundary.
            unit_xp = sum(
                max(0, int(u.get('after', {}).get('xp', 0)) - int(u.get('before', {}).get('xp', 0)))
                for u in units
                if u.get('after', {}).get('level') == u.get('before', {}).get('level')
                and u.get('after', {}).get('xp') is not None and u.get('before', {}).get('xp') is not None
            )
            xp_net = unit_xp + int(xp_end)
    else:
        xp_net = None

    hps = []
    for key in (initial, final):
        if isinstance(key, dict) and isinstance(key.get('health'), (int, float)):
            hps.append(int(key['health']))
    for u in units:
        for side in ('before', 'after'):
            hp = (u.get(side) or {}).get('health')
            if isinstance(hp, (int, float)):
                hps.append(int(hp))
    min_hp = min(hps) if hps else None

    deaths = 1 if ('corpse recovery' in str(report.get('return_error') or '').lower() or 'ghost' in str(report.get('error') or '').lower()) else 0

    field_xph = round(xp_net * 3600.0 / field_s, 1) if (xp_net is not None and field_s and field_s > 0) else None
    wall_xph = round(xp_net * 3600.0 / wall_s, 1) if (xp_net is not None and wall_s and wall_s > 0) else None

    gaps = _interkill_seconds(report)
    inferred_type = task_type
    if not inferred_type:
        if report.get('survey') is not None:
            inferred_type = 'survey'
        elif report.get('mode') or str(report.get('run_id', '')).startswith('level19_prep'):
            inferred_type = 'prep'
        elif report.get('field_stop') == 'return only':
            inferred_type = 'recovery'
        else:
            inferred_type = 'grind'

    wc = (report.get('warrior_combat') or {}).get('stats')
    spawn_spots = len((report.get('spawn_patrol') or {}).get('spots') or [])
    bexp_events = (report.get('bounds_expansion') or {}).get('events') or []
    bexp_zones = [str(ev.get('zone_id')) for ev in bexp_events if ev.get('zone_id')]

    return {
        'schema': 1,
        'recorded_at': round(time.time(), 3),
        'run_id': report.get('run') or report.get('run_id'),
        'git_rev': git_rev if git_rev is not None else current_git_rev(),
        'char_guid': str(char_guid or report.get('char_guid') or tc.get('char_guid') or '9'),
        'stage_id': stage_id or report.get('stage_id') or tc.get('stage_id'),
        'task_type': inferred_type,
        'plan': tc.get('plan'),
        'started': started,
        'finished': finished,
        'wall_s': wall_s,
        'entry_s': entry_s,
        'field_s': field_s,
        'combat_s': combat_s,
        'gray_combat_s': gray_combat_s,
        'rest_s': rest_s,
        'nav_s': nav_s,
        'nav_queries': len(navs),
        'resume_count': resume_count,
        'resume_s': resume_s,
        'move_other_s': move_other_s,
        'exit_safe65_s': exit_safe65_s,
        'overhead_ratio': overhead_ratio,
        'kills': len(kills),
        'effective_kills': effective_kills,
        'gray_kills': len(gray_kills),
        'level_start': level_start,
        'level_end': level_end,
        'xp_start': xp_start,
        'xp_end': xp_end,
        'xp_net': xp_net,
        'field_xph': field_xph,
        'wall_xph': wall_xph,
        'median_interkill_s': _percentile(gaps, 50),
        'p90_interkill_s': _percentile(gaps, 90),
        'max_interkill_s': round(max(gaps), 2) if gaps else None,
        'min_hp': min_hp,
        'deaths': deaths,
        'safe65': bool(report.get('safe65')),
        'stop_reason': report.get('field_stop') or report.get('status'),
        'return_error': report.get('return_error'),
        'error': report.get('error'),
        'failure_tag': _classify_failure_tag(report),
        'dispatch_rejections': len(report.get('dispatch_rejections') or []),
        'commit_to_kill': len(report.get('commit_to_kill') or []),
        'retreat_hamstrings': len(report.get('retreat_hamstrings') or []),
        'spawn_spots_count': spawn_spots,
        'bounds_expansion_count': len(bexp_events),
        'bounds_expansion_zones': bexp_zones,
        'skip_gray_mobs': bool(tc.get('skip_gray_mobs')),
        'dynamic_patrol': bool(tc.get('dynamic_patrol')),
        'warrior_combat': bool(tc.get('warrior_combat')),
        'warrior_combat_stats': wc,
    }


def append_ledger_row(row, ledger_path=DEFAULT_LEDGER):
    path = Path(ledger_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(row, ensure_ascii=False, default=str) + '\n'
    with path.open('a', encoding='utf-8') as fh:
        try:
            import fcntl
            fcntl.flock(fh, fcntl.LOCK_EX)
        except Exception:
            pass
        fh.write(line)
        fh.flush()
    return row


def record_trial_report(report, *, ledger_path=DEFAULT_LEDGER, **kwargs):
    row = summarize_trial_report(report, **kwargs)
    return append_ledger_row(row, ledger_path=ledger_path)


def read_ledger(ledger_path=DEFAULT_LEDGER):
    path = Path(ledger_path)
    if not path.is_file():
        return []
    rows = []
    for line in path.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--ledger', type=Path, default=DEFAULT_LEDGER)
    parser.add_argument('--backfill', nargs='+', help='Report JSON path(s) or glob(s) to append if run_id not already present')
    parser.add_argument('--stage-id', default=None)
    parser.add_argument('--summary', action='store_true', help='Print compact summary table of ledger rows')
    args = parser.parse_args()

    existing = read_ledger(args.ledger)
    seen_ids = {r.get('run_id') for r in existing}
    if args.backfill:
        added = 0
        for pattern in args.backfill:
            for match in sorted(glob.glob(pattern)):
                report = json.loads(Path(match).read_text(encoding='utf-8'))
                rid = report.get('run') or report.get('run_id')
                if rid in seen_ids:
                    continue
                row = record_trial_report(report, ledger_path=args.ledger, stage_id=args.stage_id)
                seen_ids.add(rid)
                existing.append(row)
                added += 1
        print(f'backfilled={added} total={len(existing)}')
    if args.summary or not args.backfill:
        for r in existing:
            print(
                f"{r.get('run_id')} | guid={r.get('char_guid')} | stage={r.get('stage_id')} "
                f"| wall={r.get('wall_s')}s fld={r.get('field_s')}s ovh={r.get('overhead_ratio')} "
                f"| k={r.get('kills')}(gray={r.get('gray_kills')}) xp={r.get('xp_net')} "
                f"| fld_xph={r.get('field_xph')} wall_xph={r.get('wall_xph')} "
                f"| min_hp={r.get('min_hp')} safe65={r.get('safe65')} tag={r.get('failure_tag')}"
            )


if __name__ == '__main__':
    main()
