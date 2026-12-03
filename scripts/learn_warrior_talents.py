"""Spend warrior talent points safely at a verified offline safe anchor via bridge.learn_talent.

Reusable across characters and levels. Honors prebuilt AGENT_WOW_BRIDGE_DIR,
exclusive owner lock, independent DB + ps preflight, verifies SMSG_TALENTS_INFO
(0x4C0) after each CMSG_LEARN_TALENT (0x251) dispatch, and logs out cleanly.
"""
import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows unit test import
    fcntl = None

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

from agent_wow_attackers import active_attackers, directed_attacker_ids
from agent_wow_exit_recovery import finish_session
from agent_wow_session import PureNetworkBackend
from corpse_recovery_run import configure_session_env


def parse_talent_specs(specs):
    """Parse ['talent_id:rank', ...] into [(int(talent_id), int(rank)), ...]."""
    out = []
    for raw in specs:
        parts = str(raw).strip().split(':')
        if len(parts) != 2:
            raise ValueError(f'expected talent_id:rank, got {raw!r}')
        tid, rank = int(parts[0]), int(parts[1])
        if tid <= 0 or not (0 <= rank <= 4):
            raise ValueError(f'invalid talent_id/rank: {raw!r}')
        out.append((tid, rank))
    return out


def _safe(backend, self_guid):
    state = backend.drain()
    me = state['self']
    if me.get('in_combat') is not False or me.get('ghost') or (me.get('health') or 0) <= 0:
        raise RuntimeError(f'unsafe state for talent learning: {me}')
    if directed_attacker_ids(state, self_guid) or active_attackers(state, self_guid):
        raise RuntimeError('active attackers during talent learning')
    return state


def _events(backend, opcode, baseline):
    return [
        e for e in backend.drain()['event_log']
        if e.get('opcode') == opcode and e['sequence'] > baseline
    ]


def _preflight_db_and_ps(char_guid):
    win_py = os.environ.get('AGENT_WOW_WIN_PYTHON', '/mnt/c/APP/Python/python.exe')
    db_gate = r'C:\APP\opencode\project\wow pure network\scripts\agent_wow_db_gate.py'
    db = json.loads(subprocess.check_output(
        [win_py, '-B', db_gate, '--char-guid', str(char_guid)], text=True, timeout=15
    ))
    ps = subprocess.check_output(['ps', '-eo', 'args'], text=True)
    if (db['online'] or (int(db.get('flags') or 0) & ~0x20) or db['health'] <= 0
            or 'agent-wow-cli' in ps or 'netprobe_idle.py _hold' in ps
            or 'leveling_rectangle.py _worker' in ps):
        raise SystemExit(f'unsafe preflight for talent learning: db={db}')
    return db


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--char-guid', default='9')
    parser.add_argument('--safe65', action='store_true')
    parser.add_argument('talents', nargs='+', help='Ordered talent_id:rank pairs (0-based rank 0..4)')
    args = parser.parse_args()

    plan = parse_talent_specs(args.talents)
    path = ROOT / f'results/pure_network/talents_{args.run_id}.json'
    if path.exists():
        raise SystemExit(f'talent report already exists: {path}')

    db_before = _preflight_db_and_ps(args.char_guid)

    lock_file = None
    if fcntl is not None:
        lock_path = ROOT / '.cache/level15_chain.lock'
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_file = lock_path.open('a+')
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)

    os.environ.setdefault('AGENT_WOW_CLI', '/home/wowlab/wow-research/agent-wow-cli-local18')
    os.environ.setdefault('AGENT_WOW_LOCAL_REALM_ID', '1')
    os.environ.setdefault('AGENT_WOW_LOCAL_REALM_ADDRESS', '127.0.0.1:8085')
    os.environ.setdefault('AGENT_WOW_MMAPS', '/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/mmaps')
    default_bridge = Path('/home/wowlab/wow-research/spellcapture18-session2')
    if 'AGENT_WOW_BRIDGE_DIR' not in os.environ and (default_bridge / 'config.yaml').is_file():
        os.environ['AGENT_WOW_BRIDGE_DIR'] = str(default_bridge)
    configure_session_env()

    char_guid = str(args.char_guid)
    backend = PureNetworkBackend(args.run_id, self_guid=char_guid)
    report = {
        'run_id': args.run_id,
        'char_guid': char_guid,
        'status': 'unknown',
        'started_at': time.time(),
        'db_before': db_before,
        'planned': [{'talent_id': tid, 'rank': r} for tid, r in plan],
        'learned': [],
    }

    def save(_=None):
        tmp = path.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(report, indent=2), encoding='utf-8')
        tmp.replace(path)

    try:
        backend.open()
        _safe(backend, char_guid)
        save()

        for tid, rank in plan:
            _safe(backend, char_guid)
            baseline = backend.cursor
            entry = {
                'talent_id': tid,
                'rank': rank,
                'dispatched': True,
                'epoch': time.time(),
            }
            report['learned'].append(entry)
            save()
            reply = backend.rpc('bridge.learn_talent', {'talentId': tid, 'rank': rank})
            entry['reply'] = reply
            if 'error' in (reply or {}):
                raise RuntimeError(f'learn_talent RPC rejected for {tid}:{rank}: {reply}')

            deadline = time.monotonic() + 6.0
            got_info = False
            got_spell = False
            while time.monotonic() < deadline:
                if _events(backend, 0x4c0, baseline):
                    got_info = True
                if _events(backend, 0x12b, baseline):
                    got_spell = True
                if got_info:
                    break
                time.sleep(0.15)
            entry['talents_info_ack'] = got_info
            entry['learned_spell_ack'] = got_spell
            save()
            if not got_info:
                raise RuntimeError(f'SMSG_TALENTS_INFO (0x4C0) not confirmed for {tid}:{rank}')
            time.sleep(0.2)

        if args.safe65:
            safe_until = time.monotonic() + 65.0
            while time.monotonic() < safe_until:
                st = _safe(backend, char_guid)
                me = st['self']
                if me['health'] != me['max_health']:
                    raise RuntimeError(f'safe65 HP drop during talent settle: {me}')
                time.sleep(2.0)
            report['safe65'] = True

        report['status'] = 'talents_verified'
    except Exception as exc:
        report['error'] = f'{type(exc).__name__}: {exc}'
    finally:
        finish_session(backend, report=report, hold_ownership=True, finish_budget_seconds=0, checkpoint=save)
        report['finished_at'] = time.time()
        save()
        if lock_file is not None:
            lock_file.close()

    print(json.dumps({
        'run_id': report.get('run_id'),
        'status': report.get('status'),
        'error': report.get('error'),
        'learned_count': len(report.get('learned') or []),
        'safe65': report.get('safe65'),
    }, ensure_ascii=False, indent=2))
    raise SystemExit(0 if report.get('status') == 'talents_verified' and not report.get('error') else 1)


if __name__ == '__main__':
    main()
