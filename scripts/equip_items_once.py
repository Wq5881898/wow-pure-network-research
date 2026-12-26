"""Safely equip explicitly specified inventory items via bridge.equip_item and log out cleanly.

Reusable across characters and upgrades. Honors exclusive owner lock, independent DB + ps
preflight (allowing resting playerFlags bit 0x20), prebuilt AGENT_WOW_BRIDGE_DIR, and verifies
each equipped slot GUID via update fields before proceeding.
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
except ImportError:  # pragma: no cover - Windows import
    fcntl = None

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

from agent_wow_attackers import active_attackers, directed_attacker_ids
from agent_wow_exit_recovery import finish_session
from agent_wow_session import PureNetworkBackend
from corpse_recovery_run import configure_session_env
from repair_equipped_once import snapshot
from sell_gray_once import backpack_guids


def parse_item_specs(specs):
    """Parse ['entry:slot', ...] into [(int(entry), int(slot)), ...]."""
    out = []
    for raw in specs:
        parts = str(raw).strip().split(':')
        if len(parts) != 2:
            raise ValueError(f'expected entry:slot, got {raw!r}')
        entry, slot = int(parts[0]), int(parts[1])
        if entry <= 0 or not (0 <= slot < 23):
            raise ValueError(f'invalid entry/slot: {raw!r}')
        out.append((entry, slot))
    return out


def _safe(backend, self_guid):
    state = backend.drain()
    me = state['self']
    if me.get('in_combat') is not False or me.get('ghost') or (me.get('health') or 0) <= 0:
        raise RuntimeError(f'unsafe state for equipping: {me}')
    if directed_attacker_ids(state, self_guid) or active_attackers(state, self_guid):
        raise RuntimeError('active attackers during equipping')
    return state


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
        raise SystemExit(f'unsafe preflight for equip_items_once: db={db}')
    return db


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--char-guid', default='9')
    parser.add_argument('items', nargs='+', help='Ordered entry:slot pairs (slot 0..22)')
    args = parser.parse_args()

    plan = parse_item_specs(args.items)
    path = ROOT / f'results/pure_network/equip_{args.run_id}.json'
    if path.exists():
        raise SystemExit(f'equip report already exists: {path}')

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
        'planned': [{'entry': e, 'slot': s} for e, s in plan],
        'equips': [],
    }

    def save(_=None):
        tmp = path.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(report, indent=2), encoding='utf-8')
        tmp.replace(path)

    try:
        backend.open()
        state = _safe(backend, char_guid)
        report['before'] = snapshot(state, self_guid=char_guid)
        save()

        for entry, slot in plan:
            state = _safe(backend, char_guid)
            carried = backpack_guids(state, self_guid=char_guid)
            candidates = [
                o for o in state.get('visible_objects', [])
                if o.get('entry') == entry
                and str(o.get('owner_guid')) == char_guid
                and o.get('guid') in carried
            ]
            if len(candidates) != 1:
                raise RuntimeError(
                    f'item entry={entry} not uniquely in bags (found {len(candidates)})'
                )
            item = candidates[0]
            row = {
                'entry': entry,
                'slot': slot,
                'item_guid': item['guid'],
                'dispatched': True,
                'epoch': time.time(),
            }
            report['equips'].append(row)
            save()

            reply = backend.rpc('bridge.equip_item', {'itemGuid': item['guid'], 'slot': slot})
            row['reply'] = reply
            if isinstance(reply, dict) and 'error' in reply:
                raise RuntimeError(f'equip_item RPC rejected for {entry}:{slot}: {reply}')

            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                time.sleep(0.2)
                state = _safe(backend, char_guid)
                equipped = snapshot(state, self_guid=char_guid)['equipped']
                if any(i['slot'] == slot and i['guid'] == item['guid'] for i in equipped):
                    row['confirmed'] = True
                    break
            else:
                raise RuntimeError(f'equip unconfirmed for entry={entry} slot={slot}; no retry')
            save()
            time.sleep(0.15)

        time.sleep(0.5)
        report['after'] = snapshot(_safe(backend, char_guid), self_guid=char_guid)
        report['status'] = 'equipped_verified'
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
        'equipped_count': sum(1 for r in report.get('equips', []) if r.get('confirmed')),
        'before_self': (report.get('before') or {}).get('self'),
        'after_self': (report.get('after') or {}).get('self'),
    }, ensure_ascii=False, indent=2))
    raise SystemExit(0 if report.get('status') == 'equipped_verified' and not report.get('error') else 1)


if __name__ == '__main__':
    main()
