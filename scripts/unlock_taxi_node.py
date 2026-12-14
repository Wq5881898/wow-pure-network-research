"""Unlock a flight master taxi node via validated Detour surface paths and bridge taxi RPCs.

Reusable across characters and flight masters. Honors prebuilt AGENT_WOW_BRIDGE_DIR,
exclusive owner lock, independent DB + ps preflight, offline Detour surface path &
static hostile-blocker screening, live SMSG_NEW_TAXI_PATH (0x1AF) / SMSG_TAXINODE_STATUS
(0x1AB) verification, full Detour return to anchor, and clean logout.
"""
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
except ImportError:  # pragma: no cover - Windows import
    fcntl = None

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

from agent_wow_exit_recovery import finish_session
from agent_wow_session import PureNetworkBackend
from agent_wow_surface_plan import OfflineSurfaceNav, blockers, path as surface_path
from agent_wow_town_service import _is_safe_idle, _walk_town_path
from corpse_recovery_run import configure_session_env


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
        raise SystemExit(f'unsafe preflight for taxi unlock: db={db}')
    return db


def _decode_taxi_status(event):
    b64 = event.get('payload_base64')
    if not b64:
        return None
    raw = base64.b64decode(b64)
    if len(raw) < 9:
        return None
    guid, known = struct.unpack_from('<QB', raw, 0)
    return {'guid': str(guid), 'known': bool(known)}


def _events(backend, opcode, baseline):
    return [
        e for e in backend.drain().get('event_log', [])
        if e.get('opcode') == opcode and e.get('sequence', 0) > baseline
    ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--char-guid', default='9')
    parser.add_argument('--map-id', type=int, default=1)
    parser.add_argument('--npc-entry', type=int, required=True)
    parser.add_argument('--npc-pos', nargs=3, type=float, required=True)
    parser.add_argument('--stand-pos', nargs=3, type=float, required=True)
    parser.add_argument('--return-pos', nargs=3, type=float, default=None)
    parser.add_argument('--world-rows-file', default='data/world_creatures_map1.json')
    args = parser.parse_args()

    out_path = ROOT / f'results/pure_network/taxi_{args.run_id}.json'
    if out_path.exists():
        raise SystemExit(f'taxi report already exists: {out_path}')

    db_before = _preflight_db_and_ps(args.char_guid)
    start_pos = list(db_before['position'])
    anchor = [float(x) for x in args.return_pos] if args.return_pos else list(start_pos)
    stand = [float(x) for x in args.stand_pos]
    npc_pos = [float(x) for x in args.npc_pos]

    nav = OfflineSurfaceNav(map_id=args.map_id)
    p_out = [list(start_pos)] if math.dist(start_pos, stand) <= 0.5 else surface_path(start_pos, stand, map_id=args.map_id, nav=nav)
    p_back = surface_path(p_out[-1], anchor, map_id=args.map_id, nav=nav)
    b_out = [] if len(p_out) < 2 else blockers(p_out, player_level=db_before['level'], world_rows_file=args.world_rows_file)
    b_back = blockers(p_back, player_level=db_before['level'], world_rows_file=args.world_rows_file)
    if b_out or b_back:
        raise SystemExit(f'hostile blockers on taxi path: out={b_out} back={b_back}')
    if math.dist(p_out[-1], npc_pos) > 5.0:
        raise SystemExit(f'stand point too far from flight master: {math.dist(p_out[-1], npc_pos):.2f}yd')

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
        'npc_entry': args.npc_entry,
        'npc_pos': npc_pos,
        'anchor': anchor,
        'stand': p_out[-1],
        'out_yards': round(sum(math.dist(a, b) for a, b in zip(p_out, p_out[1:])), 2),
        'back_yards': round(sum(math.dist(a, b) for a, b in zip(p_back, p_back[1:])), 2),
        'status': 'unknown',
        'started_at': time.time(),
        'db_before': db_before,
        'moves': [],
    }

    def save(_=None):
        tmp = out_path.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(report, indent=2), encoding='utf-8')
        tmp.replace(out_path)

    walked_out = False
    try:
        backend.open()
        state = backend.drain()
        if not _is_safe_idle(state, char_guid):
            raise RuntimeError(f'unsafe initial state: {state.get("self")}')
        save()

        ok_out, _, reason_out = _walk_town_path(
            backend, p_out, p_out[-1], self_guid=char_guid,
            phase='to_flight_master', record_move_fn=report['moves'].append, run_id=args.run_id,
        )
        walked_out = True
        report['walk_out'] = {'ok': ok_out, 'reason': reason_out, 'pos': list(backend.submitted_position[:3])}
        save()
        if not ok_out:
            raise RuntimeError(f'failed walking to flight master: {reason_out}')

        # Locate flight master by entry
        fm = None
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and fm is None:
            state = backend.drain()
            matches = [o for o in state.get('visible_objects', []) if o.get('entry') == args.npc_entry]
            if matches:
                here = backend.submitted_position[:3]
                matches.sort(key=lambda o: math.dist(here, o.get('position', npc_pos)[:3]))
                fm = matches[0]
                break
            time.sleep(0.2)
        if fm is None:
            raise RuntimeError(f'flight master entry={args.npc_entry} not visible at stand point')

        fm_guid = int(fm['guid'])
        report['flight_master'] = {
            'guid': str(fm_guid),
            'entry': fm.get('entry'),
            'position': fm.get('position'),
            'distance': round(math.dist(backend.submitted_position[:3], (fm.get('position') or npc_pos)[:3]), 2),
        }

        here = backend.submitted_position[:3]
        fpos = fm.get('position') or npc_pos
        angle = math.atan2(fpos[1] - here[1], fpos[0] - here[0]) % (2.0 * math.pi)
        backend.rpc('bridge.face', {'angle': angle})

        # 1. Query status before unlock
        base_q = backend.cursor
        q_reply = backend.rpc('bridge.taxi_status_query', {'guid': fm_guid})
        report['status_query_reply'] = q_reply
        status_before = None
        dl = time.monotonic() + 5.0
        while time.monotonic() < dl:
            evs = _events(backend, 0x1ab, base_q)
            if evs:
                status_before = _decode_taxi_status(evs[-1])
                break
            time.sleep(0.15)
        report['taxi_status_before'] = status_before
        save()

        # 2. Unlock taxi node via CMSG_ENABLETAXI (0x493 -> HandleTaxiQueryAvailableNodes)
        base_e = backend.cursor
        e_reply = backend.rpc('bridge.enable_taxi', {'guid': fm_guid})
        report['enable_taxi_reply'] = e_reply
        if 'error' in (e_reply or {}):
            raise RuntimeError(f'enable_taxi RPC error: {e_reply}')

        got_new_path = False
        got_show_nodes = False
        status_after = None
        dl = time.monotonic() + 6.0
        while time.monotonic() < dl:
            if _events(backend, 0x1af, base_e):
                got_new_path = True
            if _events(backend, 0x1a9, base_e):
                got_show_nodes = True
            evs = _events(backend, 0x1ab, base_e)
            if evs:
                status_after = _decode_taxi_status(evs[-1])
            if got_new_path and status_after and status_after.get('known'):
                break
            if got_show_nodes and status_before and status_before.get('known'):
                break
            time.sleep(0.15)

        report['new_taxi_path_ack'] = got_new_path
        report['show_taxi_nodes_ack'] = got_show_nodes
        report['taxi_status_after'] = status_after
        save()

        # Always return to anchor even if unlock status needs review
        ok_back, _, reason_back = _walk_town_path(
            backend, p_back, anchor, self_guid=char_guid,
            phase='return_to_anchor', record_move_fn=report['moves'].append, run_id=args.run_id,
        )
        report['walk_back'] = {'ok': ok_back, 'reason': reason_back, 'pos': list(backend.submitted_position[:3])}
        save()
        if not ok_back:
            raise RuntimeError(f'failed returning to anchor: {reason_back}')

        if not (got_new_path or got_show_nodes or (status_after and status_after.get('known'))):
            raise RuntimeError('no taxi unlock acknowledgement received')
        report['status'] = 'taxi_unlocked' if got_new_path else 'taxi_already_known'
    except Exception as exc:
        report['error'] = f'{type(exc).__name__}: {exc}'
        if walked_out and math.dist(backend.submitted_position[:3], anchor[:3]) > 0.2:
            try:
                ok_ret, _, reason_ret = _walk_town_path(
                    backend, p_back, anchor, self_guid=char_guid,
                    phase='emergency_return_to_anchor', record_move_fn=report['moves'].append, run_id=args.run_id,
                )
                report['emergency_walk_back'] = {'ok': ok_ret, 'reason': reason_ret, 'pos': list(backend.submitted_position[:3])}
            except Exception as exc2:
                report['emergency_walk_back_error'] = f'{type(exc2).__name__}: {exc2}'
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
        'taxi_status_before': report.get('taxi_status_before'),
        'new_taxi_path_ack': report.get('new_taxi_path_ack'),
        'taxi_status_after': report.get('taxi_status_after'),
        'walk_back': report.get('walk_back'),
    }, ensure_ascii=False, indent=2))
    raise SystemExit(0 if report.get('status') in ('taxi_unlocked', 'taxi_already_known') and not report.get('error') else 1)


if __name__ == '__main__':
    main()
