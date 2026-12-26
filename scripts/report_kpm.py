"""Standalone strictly read-only KPM (kills/min) reporter for run_ledger.jsonl and chain summaries.

Never opens a game session, never modifies game DB, never writes ledger or worker files.
Computes per-segment and overall field KPM, wall KPM, end-to-end KPM, and effective (non-gray) KPM.

Usage:
  python -X utf8 -B scripts/report_kpm.py --char-guid 14
  python -X utf8 -B scripts/report_kpm.py --chain ora_fw_east_lv10_13_r2
  python -X utf8 -B scripts/report_kpm.py --stage-id 19_20_barrens_nw --min-kills 5
"""
import argparse
from collections import defaultdict
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

from agent_wow_run_ledger import DEFAULT_LEDGER, read_ledger


def _kpm(kills, seconds):
    if kills is None or seconds is None or float(seconds) <= 0:
        return None
    return round(float(kills) * 60.0 / float(seconds), 2)


def _fmt(v, width=5):
    return f'{v:{width}.2f}' if v is not None else ' ' * (width - 1) + '-'


def report_ledger(ledger_path, *, char_guid=None, stage_id=None, min_kills=0, last=0):
    rows = read_ledger(ledger_path)
    filtered = []
    for r in rows:
        if char_guid is not None and str(r.get('char_guid')) != str(char_guid):
            continue
        if stage_id is not None and r.get('stage_id') != stage_id:
            continue
        if int(r.get('kills') or 0) < int(min_kills):
            continue
        filtered.append(r)
    if last and last > 0:
        filtered = filtered[-last:]

    runs = []
    by_stage = defaultdict(lambda: {'runs': 0, 'kills': 0, 'eff_kills': 0, 'gray_kills': 0, 'field_s': 0.0, 'wall_s': 0.0, 'xp_net': 0})
    tot = {'runs': 0, 'kills': 0, 'eff_kills': 0, 'gray_kills': 0, 'field_s': 0.0, 'wall_s': 0.0, 'xp_net': 0}

    for r in filtered:
        kills = int(r.get('kills') or 0)
        gray = int(r.get('gray_kills') or 0)
        eff = int(r.get('effective_kills') if r.get('effective_kills') is not None else max(0, kills - gray))
        fld = float(r.get('field_s') or 0.0)
        wall = float(r.get('wall_s') or 0.0)
        xp = int(r.get('xp_net') or 0)
        sid = r.get('stage_id') or 'unknown'
        runs.append({
            'run_id': r.get('run_id'),
            'char_guid': str(r.get('char_guid')),
            'stage_id': sid,
            'kills': kills,
            'eff_kills': eff,
            'gray_kills': gray,
            'field_s': round(fld, 1),
            'wall_s': round(wall, 1),
            'field_kpm': _kpm(kills, fld),
            'eff_field_kpm': _kpm(eff, fld),
            'wall_kpm': _kpm(kills, wall),
            'field_xph': r.get('field_xph'),
            'wall_xph': r.get('wall_xph'),
            'median_interkill_s': r.get('median_interkill_s'),
        })
        for bucket in (by_stage[sid], tot):
            bucket['runs'] += 1
            bucket['kills'] += kills
            bucket['eff_kills'] += eff
            bucket['gray_kills'] += gray
            bucket['field_s'] += fld
            bucket['wall_s'] += wall
            bucket['xp_net'] += xp

    stage_summary = []
    for sid, b in sorted(by_stage.items()):
        stage_summary.append({
            'stage_id': sid,
            'runs': b['runs'],
            'kills': b['kills'],
            'eff_kills': b['eff_kills'],
            'gray_kills': b['gray_kills'],
            'field_min': round(b['field_s'] / 60.0, 2),
            'wall_min': round(b['wall_s'] / 60.0, 2),
            'field_kpm': _kpm(b['kills'], b['field_s']),
            'eff_field_kpm': _kpm(b['eff_kills'], b['field_s']),
            'wall_kpm': _kpm(b['kills'], b['wall_s']),
            'field_xph': round(b['xp_net'] * 3600.0 / b['field_s'], 1) if b['field_s'] > 0 else None,
            'wall_xph': round(b['xp_net'] * 3600.0 / b['wall_s'], 1) if b['wall_s'] > 0 else None,
        })

    totals = {
        'runs': tot['runs'],
        'kills': tot['kills'],
        'eff_kills': tot['eff_kills'],
        'gray_kills': tot['gray_kills'],
        'field_min': round(tot['field_s'] / 60.0, 2),
        'wall_min': round(tot['wall_s'] / 60.0, 2),
        'field_kpm': _kpm(tot['kills'], tot['field_s']),
        'eff_field_kpm': _kpm(tot['eff_kills'], tot['field_s']),
        'wall_kpm': _kpm(tot['kills'], tot['wall_s']),
        'field_xph': round(tot['xp_net'] * 3600.0 / tot['field_s'], 1) if tot['field_s'] > 0 else None,
        'wall_xph': round(tot['xp_net'] * 3600.0 / tot['wall_s'], 1) if tot['wall_s'] > 0 else None,
    }
    return {'mode': 'ledger', 'runs': runs, 'by_stage': stage_summary, 'totals': totals}


def report_chain(chain_or_path, *, results_dir=None):
    res_dir = Path(results_dir) if results_dir else (ROOT / 'results/pure_network')
    p = Path(chain_or_path)
    if not p.is_file():
        cand = res_dir / f'chain_{chain_or_path}_summary.json'
        p = cand if cand.is_file() else (ROOT / chain_or_path)
    if not p.is_file():
        raise FileNotFoundError(f'chain summary not found: {chain_or_path}')
    ch = json.loads(p.read_text(encoding='utf-8'))
    segs = ch.get('segments') or []

    seg_rows = []
    sum_wall = sum_field = 0.0
    sum_kills = sum_gray = sum_xp = 0
    for s in segs:
        kills = int(s.get('kills') or 0)
        gray = int(s.get('gray_kills') or 0)
        eff = max(0, kills - gray)
        wall_s = float(s.get('wall_s') or 0.0)
        field_s = float(s.get('field_s') or 0.0)
        xp = int(s.get('xp_net') or 0)
        sum_wall += wall_s
        sum_field += field_s
        sum_kills += kills
        sum_gray += gray
        sum_xp += xp
        seg_rows.append({
            'seg': s.get('segment_index'),
            'run_id': s.get('run_id'),
            'kills': kills,
            'gray_kills': gray,
            'field_s': round(field_s, 1),
            'wall_s': round(wall_s, 1),
            'field_kpm': _kpm(kills, field_s),
            'eff_field_kpm': _kpm(eff, field_s),
            'wall_kpm': _kpm(kills, wall_s),
            'xp_net': xp,
            'stop': s.get('stop_reason'),
        })

    started = ch.get('started_at')
    finished = ch.get('finished_at')
    e2e_s = max(sum_wall, float(finished) - float(started)) if (started and finished) else sum_wall
    eff_total = max(0, sum_kills - sum_gray)
    return {
        'mode': 'chain',
        'chain_id': ch.get('chain_id'),
        'stage_id': ch.get('stage_id'),
        'char_guid': str(ch.get('char_guid')),
        'state': ch.get('state'),
        'segments': seg_rows,
        'totals': {
            'segments': len(seg_rows),
            'kills': sum_kills,
            'eff_kills': eff_total,
            'gray_kills': sum_gray,
            'field_min': round(sum_field / 60.0, 2),
            'wall_min': round(sum_wall / 60.0, 2),
            'e2e_min': round(e2e_s / 60.0, 2),
            'field_kpm': _kpm(sum_kills, sum_field),
            'eff_field_kpm': _kpm(eff_total, sum_field),
            'wall_kpm': _kpm(sum_kills, sum_wall),
            'e2e_kpm': _kpm(sum_kills, e2e_s),
            'xp_net': sum_xp,
        },
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--chain', default=None, help='Chain prefix or summary JSON path')
    parser.add_argument('--ledger', type=Path, default=ROOT / DEFAULT_LEDGER)
    parser.add_argument('--char-guid', default=None)
    parser.add_argument('--stage-id', default=None)
    parser.add_argument('--min-kills', type=int, default=0)
    parser.add_argument('--last', type=int, default=0)
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args()

    if args.chain:
        res = report_chain(args.chain)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return
        t = res['totals']
        print(f"chain={res['chain_id']} stage={res['stage_id']} guid={res['char_guid']} state={res['state']} segs={t['segments']}")
        print(f"TOTAL: kills={t['kills']}(gray={t['gray_kills']}) field={t['field_min']}m({t['field_kpm']} KPM, eff={t['eff_field_kpm']}) | wall={t['wall_min']}m({t['wall_kpm']} KPM) | e2e={t['e2e_min']}m({t['e2e_kpm']} KPM)")
        for s in res['segments']:
            print(f"  s{str(s['seg']):>2s} {s['run_id']}: k={s['kills']:3d}(g={s['gray_kills']}) fld={s['field_s']:6.1f}s({_fmt(s['field_kpm'])}/m) wall={s['wall_s']:6.1f}s({_fmt(s['wall_kpm'])}/m) xp=+{s['xp_net']} stop={s['stop']}")
        return

    res = report_ledger(args.ledger, char_guid=args.char_guid, stage_id=args.stage_id, min_kills=args.min_kills, last=args.last)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return
    t = res['totals']
    print(f"LEDGER KPM (runs={t['runs']}): kills={t['kills']}(eff={t['eff_kills']},gray={t['gray_kills']}) field={t['field_min']}m({t['field_kpm']} KPM, eff={t['eff_field_kpm']}) | wall={t['wall_min']}m({t['wall_kpm']} KPM) | fld_xph={t['field_xph']} wall_xph={t['wall_xph']}")
    print("BY STAGE:")
    for st in res['by_stage']:
        print(f"  {st['stage_id']:38s} runs={st['runs']:2d} k={st['kills']:4d}(g={st['gray_kills']:2d}) fld={st['field_min']:6.1f}m({_fmt(st['field_kpm'])}/m) wall={st['wall_min']:6.1f}m({_fmt(st['wall_kpm'])}/m) fld_xph={st['field_xph']}")
    if res['runs']:
        print("RUNS:")
        for r in res['runs']:
            print(f"  {r['run_id']:44s} k={r['kills']:3d}(g={r['gray_kills']}) fld={r['field_s']:6.1f}s({_fmt(r['field_kpm'])}/m) wall={r['wall_s']:6.1f}s({_fmt(r['wall_kpm'])}/m) med_gap={r['median_interkill_s']}s")


if __name__ == '__main__':
    main()
