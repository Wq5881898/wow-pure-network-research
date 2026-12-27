"""Zero-token silent watcher that wakes immediately when a leveling_chain exits or faults.

Read-only tool placed under tools/ so it never alters scripts/*.py hash manifests.

Usage:
    python3 -B tools/watch_chain_exit.py --char-guid 14 --interval 30

Exit codes:
    0 - Chain exited normally (done / stop_level_reached / stopped_after_segment / max_segments_reached / stopped_by_signal)
    2 - Chain entered fault state, state file missing/unreadable, or supervisor died unexpectedly
"""
import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / '.cache'

ACTIVE_STATES = frozenset({
    'preflight',
    'running_segment',
    'cooldown',
    'corpse_recovery',
})

NORMAL_EXIT_STATES = frozenset({
    'done',
    'stop_level_reached',
    'stopped_after_segment',
    'max_segments_reached',
    'stopped_by_signal',
})

FAULT_EXIT_STATES = frozenset({
    'stopped_fault',
    'stopped_repair_needed',
    'stopped_preflight',
    'preflight_blocked',
    'dry_run_blocked',
})


def resolve_state_path(char_guid, state_file=None, *, cache_dir=CACHE):
    """Resolve the chain state JSON path (supports both *_state.json and *.json naming)."""
    if state_file:
        return Path(state_file)
    base = Path(cache_dir)
    primary = base / f'leveling_chain_guid{char_guid}_state.json'
    if primary.is_file():
        return primary
    legacy = base / f'leveling_chain_guid{char_guid}.json'
    if legacy.is_file():
        return legacy
    return primary


def pid_start_token(pid):
    """Return kernel process start-time token from /proc/<pid>/stat, or None if not alive."""
    if pid is None:
        return None
    try:
        raw = Path(f'/proc/{int(pid)}/stat').read_text(encoding='utf-8')
        return raw.rsplit(')', 1)[1].split()[19]
    except (OSError, ValueError, TypeError, IndexError):
        return None


def is_pid_alive(pid, expected_token=None):
    """Check Linux /proc liveness with optional start-time token anti-reuse check."""
    token = pid_start_token(pid)
    if token is None:
        return False
    if expected_token is not None and str(token) != str(expected_token):
        return False
    return True


def read_json_safe(path):
    """Read JSON file tolerating brief atomic-replace windows; returns dict or None."""
    p = Path(path)
    if not p.is_file():
        return None
    for attempt in range(2):
        try:
            data = json.loads(p.read_text(encoding='utf-8'))
            return data if isinstance(data, dict) else None
        except (OSError, json.JSONDecodeError):
            if attempt == 0:
                time.sleep(0.05)
    return None


def evaluate_snapshot(data, *, sup_alive, wrk_alive):
    """Classify a single chain state snapshot into sleep vs exit (rc=0 or rc=2)."""
    if not isinstance(data, dict):
        return {
            'action': 'exit',
            'rc': 2,
            'state': 'missing_state',
            'reason': 'state_file_missing_or_unreadable',
            'sup_alive': False,
            'wrk_alive': False,
        }

    st = str(data.get('state') or '')
    reason = data.get('reason')

    if st in NORMAL_EXIT_STATES:
        return {
            'action': 'exit',
            'rc': 0,
            'state': st,
            'reason': reason or st,
            'sup_alive': bool(sup_alive),
            'wrk_alive': bool(wrk_alive),
        }

    if st in FAULT_EXIT_STATES:
        return {
            'action': 'exit',
            'rc': 2,
            'state': st,
            'reason': reason or st,
            'sup_alive': bool(sup_alive),
            'wrk_alive': bool(wrk_alive),
        }

    if st in ACTIVE_STATES:
        if sup_alive:
            return {
                'action': 'sleep',
                'rc': None,
                'state': st,
                'reason': reason,
                'sup_alive': True,
                'wrk_alive': bool(wrk_alive),
            }
        return {
            'action': 'exit',
            'rc': 2,
            'state': st,
            'reason': reason or 'supervisor_dead',
            'sup_alive': False,
            'wrk_alive': bool(wrk_alive),
        }

    return {
        'action': 'exit',
        'rc': 2,
        'state': st or 'unknown',
        'reason': reason or ('supervisor_dead' if not sup_alive else 'unexpected_state'),
        'sup_alive': bool(sup_alive),
        'wrk_alive': bool(wrk_alive),
    }


def format_compact_line(verdict, data, char_guid):
    """Format a single concise line for wake-up notifications."""
    d = data if isinstance(data, dict) else {}
    tot = d.get('totals') if isinstance(d.get('totals'), dict) else {}
    chain_id = d.get('chain_id') or 'none'
    stage_id = d.get('stage_id') or 'none'
    segs = tot.get('segments_completed', len(d.get('segments') or ()))
    kills = tot.get('total_kills', 0)
    xp = tot.get('total_xp_net', 0)
    reason = str(verdict.get('reason') or 'none').replace('\n', ' ').strip()
    tag = 'watch_active' if verdict['action'] == 'sleep' else 'watch_exit'
    rc_part = f"rc={verdict['rc']} " if verdict['rc'] is not None else ''
    return (
        f"{tag} {rc_part}guid={char_guid} chain={chain_id} stage={stage_id} "
        f"state={verdict['state']} reason={reason} "
        f"sup_alive={verdict['sup_alive']} wrk_alive={verdict['wrk_alive']} "
        f"segs={segs} kills={kills} xp=+{xp}"
    )


def watch_chain(
    char_guid='14',
    *,
    interval=30.0,
    state_file=None,
    cache_dir=CACHE,
    once=False,
    read_fn=read_json_safe,
    alive_fn=is_pid_alive,
    sleep_fn=time.sleep,
    out_stream=None,
):
    """Poll chain state silently while active; print compact status line and return exit code on stop/fault."""
    stream = out_stream if out_stream is not None else sys.stdout
    interval = max(0.0, float(interval))

    while True:
        path = resolve_state_path(char_guid, state_file=state_file, cache_dir=cache_dir)
        data = read_fn(path)
        sup_alive = False
        wrk_alive = False
        if isinstance(data, dict):
            sup_pid = data.get('supervisor_pid')
            sup_tok = data.get('supervisor_token')
            wrk_pid = data.get('worker_pid')
            wrk_tok = data.get('worker_token')
            sup_alive = bool(alive_fn(sup_pid, sup_tok)) if sup_pid else False
            wrk_alive = bool(alive_fn(wrk_pid, wrk_tok)) if wrk_pid else False

        verdict = evaluate_snapshot(data, sup_alive=sup_alive, wrk_alive=wrk_alive)
        if verdict['action'] == 'exit':
            print(format_compact_line(verdict, data, char_guid), file=stream, flush=True)
            return int(verdict['rc'])

        if once:
            print(format_compact_line(verdict, data, char_guid), file=stream, flush=True)
            return 0

        sleep_fn(interval)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Silent zero-token watcher for leveling_chain exit/fault.')
    parser.add_argument('--char-guid', default='14', help='Character GUID to monitor (default: 14)')
    parser.add_argument('--interval', type=float, default=30.0, help='Polling interval in seconds (default: 30)')
    parser.add_argument('--state-file', default=None, help='Optional explicit path to chain state JSON')
    parser.add_argument('--once', action='store_true', help='Check once and exit immediately')
    args = parser.parse_args(argv)
    rc = watch_chain(
        char_guid=str(args.char_guid),
        interval=args.interval,
        state_file=args.state_file,
        once=args.once,
    )
    raise SystemExit(rc)


if __name__ == '__main__':
    main()
