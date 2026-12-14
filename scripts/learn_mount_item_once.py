"""Safely use a reviewed mount-learning item via bridge.use_food and log out cleanly.

Honors exclusive owner lock, independent DB + ps preflight, verifies item consumption,
and cleanly exits via finish_session.
"""
import argparse
import json
import os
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

from agent_wow_exit_recovery import finish_session
from agent_wow_session import PureNetworkBackend
from agent_wow_town_service import carried_item_slots
from corpse_recovery_run import configure_session_env
from equip_items_once import _preflight_db_and_ps, _safe
from repair_equipped_once import snapshot


def find_carried_entry(state, self_guid, entry):
    g = str(self_guid)
    slots, _ = carried_item_slots(state, g)
    by_guid = {str(o.get('guid')): o for o in (state or {}).get('visible_objects', [])}
    for bag, slot, item_guid in slots:
        obj = by_guid.get(str(item_guid))
        if obj and obj.get('entry') == int(entry):
            return {'bag': int(bag), 'slot': int(slot), 'item_guid': str(item_guid), 'entry': int(entry)}
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--char-guid', default='9')
    parser.add_argument('--item-entry', type=int, required=True)
    args = parser.parse_args()

    path = ROOT / f'results/pure_network/learn_mount_{args.run_id}.json'
    if path.exists():
        raise SystemExit(f'report already exists: {path}')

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
        'item_entry': args.item_entry,
        'status': 'unknown',
        'started_at': time.time(),
        'db_before': db_before,
    }

    def save(_=None):
        tmp = path.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(report, indent=2), encoding='utf-8')
        tmp.replace(path)

    try:
        backend.open()
        state = _safe(backend, char_guid)
        report['before'] = snapshot(state)
        item = find_carried_entry(state, char_guid, args.item_entry)
        if not item:
            raise RuntimeError(f'item entry={args.item_entry} not found in carried bags')
        report['found_item'] = item
        save()

        reply = backend.rpc('bridge.use_food', {
            'bag': item['bag'],
            'slot': item['slot'],
            'castCount': 1,
            'entry': item['entry'],
            'itemGuid': item['item_guid'],
        })
        report['rpc_reply'] = reply
        if isinstance(reply, dict) and 'error' in reply:
            raise RuntimeError(f'bridge.use_food error: {reply}')

        consumed = False
        deadline = time.time() + 8.0
        while time.time() < deadline:
            time.sleep(0.4)
            state = _safe(backend, char_guid)
            if find_carried_entry(state, char_guid, args.item_entry) is None:
                consumed = True
                break
        report['consumed'] = consumed
        report['after'] = snapshot(state)
        report['status'] = 'learned_verified' if consumed else 'item_still_present'
    except Exception as exc:
        report['status'] = 'error'
        report['error'] = str(exc)
    finally:
        try:
            report['exit'] = finish_session(backend, report, save)
        except Exception as exc:
            report['exit_error'] = str(exc)
        try:
            backend.close()
        except Exception:
            pass
        report['finished_at'] = time.time()
        save()
        if lock_file is not None:
            lock_file.close()

    print(json.dumps({
        'run_id': report['run_id'],
        'status': report['status'],
        'consumed': report.get('consumed'),
        'error': report.get('error'),
    }, indent=2))
    if report['status'] != 'learned_verified':
        raise SystemExit(1)


if __name__ == '__main__':
    main()
