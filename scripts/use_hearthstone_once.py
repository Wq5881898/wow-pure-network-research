"""Safely cast Hearthstone (item 6948 / spell 8690), wait for teleport ACK, verify homebind landing, and log out cleanly.

Verified against local AzerothCore 3.3.5a source:
- CMSG_USE_ITEM (0x0AB): SpellHandler.cpp:58-200 -> item 6948 casts spell 8690 (10s cast, TARGET_DEST_HOME)
- Same-map Hearthstone: SpellEffects.cpp:1225-1234 -> NearTeleportTo -> Server MSG_MOVE_TELEPORT_ACK (0x0C7)
  -> Bridge auto-replies Client MSG_MOVE_TELEPORT_ACK (0x0C7) (MovementHandler.cpp:274-282, force_state.go:655-688)
- Cross-map Hearthstone: SpellEffects.cpp:1236-1237 -> TeleportTo -> SMSG_TRANSFER_PENDING (0x03F) + SMSG_NEW_WORLD (0x03E)
  -> Bridge auto-replies Client MSG_MOVE_WORLDPORT_ACK (0x0DC) (MovementHandler.cpp:45-49, force_state.go:749-807)
- Homebind update packet: SMSG_BINDPOINTUPDATE (0x155) = <fffII (x, y, z, mapId, areaId) (Player.cpp:11563, SpellEffects.cpp:6326)

Honors exclusive owner lock, independent read-only DB + ps preflight, out-of-combat check,
auto-dismount before cast, homebind landing check, and guarded finish_session logout.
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

from agent_wow_attackers import active_attackers, directed_attacker_ids
from agent_wow_exit_recovery import finish_session
from agent_wow_mount import dismount_if_mounted
from agent_wow_session import PureNetworkBackend
from agent_wow_spell_cast_evidence import decode_spell
from agent_wow_town_service import carried_item_slots
from corpse_recovery_run import configure_session_env
from equip_items_once import _preflight_db_and_ps
from repair_equipped_once import snapshot

HEARTHSTONE_ITEM_ENTRY = 6948
HEARTHSTONE_SPELL_ID = 8690

OP_NEW_WORLD = 0x03E
OP_TRANSFER_PENDING = 0x03F
OP_TRANSFER_ABORTED = 0x040
OP_TELEPORT_ACK = 0x0C7
OP_INVENTORY_CHANGE_FAILURE = 0x112
OP_CAST_FAILED = 0x130
OP_SPELL_START = 0x131
OP_SPELL_GO = 0x132
OP_SPELL_FAILURE = 0x133
OP_BINDPOINTUPDATE = 0x155
OP_PLAYERBOUND = 0x158
OP_SPELL_FAILED_OTHER = 0x2A6


def decode_bindpoint_update(raw):
    """Decode SMSG_BINDPOINTUPDATE (0x155): float x, y, z + uint32 mapId + uint32 areaId (20 bytes)."""
    if len(raw) != 20:
        raise ValueError(f'SMSG_BINDPOINTUPDATE length must be 20, got {len(raw)}')
    x, y, z, map_id, area_id = struct.unpack('<fffII', raw)
    if not all(math.isfinite(v) for v in (x, y, z)):
        raise ValueError('non-finite coordinates in SMSG_BINDPOINTUPDATE')
    return {
        'map_id': int(map_id),
        'area_id': int(area_id),
        'position': [float(x), float(y), float(z)],
        'source': 'SMSG_BINDPOINTUPDATE',
    }


def decode_player_bound(raw):
    """Decode SMSG_PLAYERBOUND (0x158): uint64 casterGuid + uint32 areaId (12 bytes)."""
    if len(raw) != 12:
        raise ValueError(f'SMSG_PLAYERBOUND length must be 12, got {len(raw)}')
    caster_guid, area_id = struct.unpack('<QI', raw)
    return {
        'caster_guid': str(caster_guid),
        'area_id': int(area_id),
    }


def extract_latest_homebind_from_state(state):
    """Return latest decoded SMSG_BINDPOINTUPDATE (0x155) from worldstate event_log, or None."""
    latest = None
    for ev in (state or {}).get('event_log') or ():
        if ev.get('opcode') != OP_BINDPOINTUPDATE:
            continue
        raw_b64 = ev.get('payload_base64')
        if not raw_b64:
            continue
        try:
            dec = decode_bindpoint_update(base64.b64decode(raw_b64))
            dec['sequence'] = int(ev.get('sequence') or 0)
            latest = dec
        except Exception:
            continue
    return latest


def parse_expected_homebind_arg(raw):
    """Parse --expected-homebind 'map_id,x,y,z' into normalized homebind dict."""
    parts = [p.strip() for p in str(raw).split(',')]
    if len(parts) != 4:
        raise ValueError(f'expected map_id,x,y,z for --expected-homebind, got {raw!r}')
    map_id = int(parts[0])
    pos = [float(parts[1]), float(parts[2]), float(parts[3])]
    if not all(math.isfinite(v) for v in pos):
        raise ValueError(f'non-finite coordinates in --expected-homebind: {raw!r}')
    return {'map_id': map_id, 'position': pos, 'source': 'cli_override'}


def query_character_homebind_db(char_guid, *, timeout=15):
    """Read-only query of character_homebind (never writes to DB)."""
    guid_text = str(char_guid).strip()
    if not guid_text.isdigit():
        raise ValueError(f'char_guid must be a positive integer, got {char_guid!r}')
    guid_int = int(guid_text)
    if os.name == 'nt':
        from leveling_run import MYSQL, database_settings
        host, port, user, password, char_db = database_settings()
        sql = (
            f'SELECT mapId, zoneId, posX, posY, posZ '
            f'FROM `{char_db}`.character_homebind WHERE guid={guid_int};'
        )
        proc = subprocess.run(
            [MYSQL, '-h', host, '-P', port, '-u', user, '-N', '-B', '-e', sql],
            cwd=str(ROOT),
            env=dict(os.environ, MYSQL_PWD=password),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if proc.returncode:
            raise RuntimeError(f'character_homebind DB query failed (rc={proc.returncode})')
        lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        if not lines:
            raise RuntimeError(f'no character_homebind row for guid={guid_int}')
        vals = lines[0].split('\t')
        return {
            'map_id': int(vals[0]),
            'zone_id': int(vals[1]),
            'position': [float(vals[2]), float(vals[3]), float(vals[4])],
            'source': 'character_homebind_db',
        }
    win_py = os.environ.get('AGENT_WOW_WIN_PYTHON', '/mnt/c/APP/Python/python.exe')
    script = (
        'import json, sys; sys.path.insert(0, r"C:\\APP\\opencode\\project\\wow pure network\\scripts"); '
        'from use_hearthstone_once import query_character_homebind_db; '
        f'print(json.dumps(query_character_homebind_db({guid_int!r})))'
    )
    out = subprocess.check_output([win_py, '-B', '-c', script], text=True, timeout=timeout)
    return json.loads(out)


def find_hearthstone_slot(state, self_guid, *, entry=HEARTHSTONE_ITEM_ENTRY):
    """Locate Hearthstone (6948) in carried backpack (255:23..38) or bags (19..22:0..35)."""
    g = str(self_guid)
    slots, _ = carried_item_slots(state, g)
    by_guid = {str(o.get('guid')): o for o in (state or {}).get('visible_objects', [])}
    for bag, slot, item_guid in slots:
        obj = by_guid.get(str(item_guid))
        if obj and int(obj.get('entry') or 0) == int(entry):
            return {
                'bag': int(bag),
                'slot': int(slot),
                'item_guid': str(item_guid),
                'entry': int(entry),
            }
    return None


def check_safe_to_hearth(state, self_guid):
    """Verify character is alive, not a ghost, out of combat, with zero active/directed attackers."""
    me = (state or {}).get('self') or {}
    if me.get('ghost') or (me.get('health') or 0) <= 0:
        return False, 'dead_or_ghost'
    if me.get('in_combat') is not False:
        return False, 'in_combat'
    if directed_attacker_ids(state, self_guid) or active_attackers(state, self_guid):
        return False, 'active_attackers'
    return True, 'ok'


def verify_landing_matches_homebind(landed_map, landed_xyz, expected_homebind, *, tolerance_yd=5.0):
    """Compare landed (map_id, xyz) against expected character_homebind within 3D tolerance."""
    if expected_homebind is None:
        return {
            'matched': True,
            'verified_against_homebind': False,
            'reason': 'no_expected_homebind_provided',
            'landed_map': int(landed_map) if landed_map is not None else None,
            'landed_xyz': [float(v) for v in landed_xyz[:3]],
        }
    exp_map = int(expected_homebind['map_id'])
    exp_xyz = [float(v) for v in expected_homebind['position'][:3]]
    got_map = int(landed_map) if landed_map is not None else None
    got_xyz = [float(v) for v in landed_xyz[:3]]
    map_match = (got_map == exp_map)
    dist = round(math.dist(got_xyz, exp_xyz), 3) if map_match else None
    matched = bool(map_match and dist is not None and dist <= float(tolerance_yd))
    return {
        'matched': matched,
        'verified_against_homebind': True,
        'map_match': map_match,
        'distance_yd': dist,
        'tolerance_yd': float(tolerance_yd),
        'landed_map': got_map,
        'expected_map': exp_map,
        'landed_xyz': got_xyz,
        'expected_xyz': exp_xyz,
        'homebind_source': expected_homebind.get('source'),
    }


def inspect_hearthstone_events(event_log, *, baseline_seq, self_guid, spell_id=HEARTHSTONE_SPELL_ID):
    """Scan inbound packets after baseline_seq for Hearthstone cast lifecycle & teleport arrival."""
    self_g = str(self_guid)
    out = {
        'spell_start': None,
        'spell_go': None,
        'cast_failed': None,
        'inventory_failure': None,
        'transfer_pending': None,
        'transfer_aborted': None,
        'teleport_event': None,
    }
    for ev in event_log or ():
        seq = int(ev.get('sequence') or 0)
        if seq <= int(baseline_seq):
            continue
        op = ev.get('opcode')
        kind = ev.get('kind')

        if op == OP_INVENTORY_CHANGE_FAILURE:
            out['inventory_failure'] = {'sequence': seq, 'opcode': op}
        elif op == OP_TRANSFER_PENDING or kind == 'transfer_pending':
            out['transfer_pending'] = {'sequence': seq, 'map': ev.get('map')}
        elif op == OP_TRANSFER_ABORTED or kind == 'transfer_aborted':
            out['transfer_aborted'] = {'sequence': seq, 'map': ev.get('map'), 'reason': ev.get('reason')}
        elif (op == OP_TELEPORT_ACK or kind == 'teleport_ack') and ev.get('position_xyzo'):
            ev_guid = ev.get('guid')
            if not ev_guid or str(ev_guid) == self_g:
                out['teleport_event'] = {
                    'kind': 'same_map_teleport_ack',
                    'opcode': OP_TELEPORT_ACK,
                    'sequence': seq,
                    'position_xyzo': [float(v) for v in ev['position_xyzo'][:4]],
                }
        elif (op == OP_NEW_WORLD or kind == 'new_world') and ev.get('position_xyzo') is not None and 'local_xyzo' not in ev:
            out['teleport_event'] = {
                'kind': 'cross_map_new_world',
                'opcode': OP_NEW_WORLD,
                'sequence': seq,
                'map': int(ev['map']) if ev.get('map') is not None else None,
                'position_xyzo': [float(v) for v in ev['position_xyzo'][:4]],
            }
        elif op in (OP_CAST_FAILED, OP_SPELL_START, OP_SPELL_GO, OP_SPELL_FAILURE, OP_SPELL_FAILED_OTHER):
            raw_b64 = ev.get('payload_base64')
            if not raw_b64:
                continue
            try:
                dec = decode_spell(op, base64.b64decode(raw_b64))
            except Exception:
                continue
            if not dec or int(dec.get('spell') or 0) != int(spell_id):
                continue
            caster = dec.get('caster')
            if caster is not None and str(caster) != self_g:
                continue
            row = dict(dec, sequence=seq)
            if op == OP_SPELL_START:
                out['spell_start'] = row
            elif op == OP_SPELL_GO:
                out['spell_go'] = row
            else:
                out['cast_failed'] = row
    return out


def _current_map_and_pos(backend, state):
    map_id = getattr(backend, 'current_map_id', None)
    if map_id is None:
        map_id = ((state or {}).get('login') or {}).get('map')
    pos = (
        getattr(backend, 'submitted_position', None)
        or getattr(backend, 'observed_position', None)
        or (((state or {}).get('self') or {}).get('movement') or {}).get('position_xyzo')
    )
    return (int(map_id) if map_id is not None else None), (list(pos[:3]) if pos else None)


def execute_hearthstone(
    backend,
    *,
    char_guid,
    expected_homebind=None,
    cast_timeout=16.0,
    post_teleport_settle=1.5,
    homebind_tolerance=5.0,
    report=None,
    save_fn=None,
    sleep_fn=time.sleep,
    clock_fn=time.monotonic,
):
    """Core Hearthstone workflow: out-of-combat check -> dismount -> use 6948 -> wait ACK -> verify landing."""
    g = str(char_guid)
    rep = report if report is not None else {}

    def _save():
        if save_fn is not None:
            save_fn()

    state = backend.drain()
    safe_ok, safe_reason = check_safe_to_hearth(state, g)
    if not safe_ok:
        rep['status'] = f'aborted_unsafe_{safe_reason}'
        _save()
        return rep

    me = (state or {}).get('self') or {}
    if me.get('mounted'):
        rep['dismount'] = dismount_if_mounted(
            backend, reason='pre_hearthstone', sleep_fn=sleep_fn, clock_fn=clock_fn,
        )
        state = backend.drain()
        safe_ok, safe_reason = check_safe_to_hearth(state, g)
        if not safe_ok:
            rep['status'] = f'aborted_unsafe_{safe_reason}'
            _save()
            return rep

    start_map, start_pos = _current_map_and_pos(backend, state)
    rep['start_map'] = start_map
    rep['start_position'] = start_pos

    packet_homebind = extract_latest_homebind_from_state(state)
    if packet_homebind is not None:
        rep['packet_homebind'] = packet_homebind
    target_homebind = expected_homebind or packet_homebind
    rep['target_homebind'] = target_homebind

    item = find_hearthstone_slot(state, g)
    if item is None:
        rep['status'] = 'hearthstone_not_in_bags'
        rep['error'] = f'item entry={HEARTHSTONE_ITEM_ENTRY} not found in carried bags'
        _save()
        return rep
    rep['hearthstone_item'] = item

    baseline = int(getattr(backend, 'cursor', 0) or 0)
    rep['baseline_sequence'] = baseline
    t0 = clock_fn()
    reply = backend.rpc('bridge.use_food', {
        'bag': item['bag'],
        'slot': item['slot'],
        'castCount': 1,
        'entry': HEARTHSTONE_ITEM_ENTRY,
        'itemGuid': item['item_guid'],
    })
    rep['rpc_reply'] = reply
    if isinstance(reply, dict) and 'error' in reply:
        rep['status'] = 'rpc_rejected'
        rep['error'] = str(reply.get('error'))
        _save()
        return rep
    _save()

    deadline = t0 + float(cast_timeout)
    inspected = None
    while clock_fn() < deadline:
        sleep_fn(0.25)
        state = backend.drain()
        inspected = inspect_hearthstone_events(
            state.get('event_log') or (),
            baseline_seq=baseline,
            self_guid=g,
        )
        rep['cast_evidence'] = inspected

        if inspected['cast_failed'] is not None:
            rep['status'] = 'cast_failed'
            rep['error'] = f"hearthstone cast failed: reason={inspected['cast_failed'].get('reason')}"
            _save()
            return rep
        if inspected['inventory_failure'] is not None:
            rep['status'] = 'inventory_change_failure'
            rep['error'] = 'server sent SMSG_INVENTORY_CHANGE_FAILURE (0x112)'
            _save()
            return rep
        if inspected['transfer_aborted'] is not None:
            rep['status'] = 'transfer_aborted'
            rep['error'] = f"SMSG_TRANSFER_ABORTED: {inspected['transfer_aborted']}"
            _save()
            return rep

        if inspected['teleport_event'] is not None:
            tp = inspected['teleport_event']
            # Wait briefly so Bridge async 0x0C7 / 0x0DC ACK completes round-trip & settles server state.
            settle_end = clock_fn() + max(0.0, float(post_teleport_settle))
            while clock_fn() < settle_end:
                sleep_fn(0.25)
                state = backend.drain()
            landed_map = tp['map'] if tp.get('map') is not None else start_map
            landed_xyz = list(tp['position_xyzo'][:3])
            cur_map, cur_pos = _current_map_and_pos(backend, state)
            if cur_map is not None:
                landed_map = cur_map
            if cur_pos is not None and math.dist(cur_pos, landed_xyz) <= 1.0:
                landed_xyz = cur_pos

            rep['teleport_elapsed_s'] = round(clock_fn() - t0, 3)
            rep['teleport_mode'] = tp['kind']
            rep['landed_map'] = landed_map
            rep['landed_position'] = landed_xyz
            verify = verify_landing_matches_homebind(
                landed_map, landed_xyz, target_homebind, tolerance_yd=homebind_tolerance,
            )
            rep['homebind_verification'] = verify
            rep['status'] = 'hearthstone_verified' if verify['matched'] else 'hearthstone_position_mismatch'
            if not verify['matched']:
                rep['error'] = (
                    f"landed at map={landed_map} pos={landed_xyz} != expected homebind {target_homebind}"
                )
            _save()
            return rep

        safe_ok, safe_reason = check_safe_to_hearth(state, g)
        if not safe_ok:
            rep['status'] = f'aborted_{safe_reason}_during_cast'
            rep['error'] = f'interrupted during Hearthstone cast: {safe_reason}'
            _save()
            return rep

    rep['status'] = 'hearthstone_timeout'
    rep['error'] = f'no 0x0C7/0x03E teleport packet observed within {cast_timeout}s'
    _save()
    return rep


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--char-guid', default='14')
    parser.add_argument('--cast-timeout', type=float, default=16.0)
    parser.add_argument('--post-teleport-settle', type=float, default=1.5)
    parser.add_argument('--homebind-tolerance', type=float, default=5.0)
    parser.add_argument('--expected-homebind', default=None, help='Optional map_id,x,y,z override')
    parser.add_argument('--skip-db-homebind', action='store_true', help='Do not query character_homebind via DB')
    args = parser.parse_args()

    report_path = ROOT / f'results/pure_network/hearthstone_{args.run_id}.json'
    if report_path.exists():
        raise SystemExit(f'report already exists: {report_path}')

    db_before = _preflight_db_and_ps(args.char_guid)
    expected_homebind = None
    if args.expected_homebind:
        expected_homebind = parse_expected_homebind_arg(args.expected_homebind)
    elif not args.skip_db_homebind:
        expected_homebind = query_character_homebind_db(args.char_guid)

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
        'status': 'started',
        'started_at': time.time(),
        'db_before': db_before,
        'db_homebind': expected_homebind if (expected_homebind and expected_homebind.get('source') == 'character_homebind_db') else None,
    }

    def save(*_):
        report_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = report_path.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(report, indent=2), encoding='utf-8')
        tmp.replace(report_path)

    try:
        backend.open()
        state = backend.drain()
        report['before'] = snapshot(state, self_guid=char_guid)
        save()
        execute_hearthstone(
            backend,
            char_guid=char_guid,
            expected_homebind=expected_homebind,
            cast_timeout=args.cast_timeout,
            post_teleport_settle=args.post_teleport_settle,
            homebind_tolerance=args.homebind_tolerance,
            report=report,
            save_fn=save,
        )
        report['after'] = snapshot(backend.drain(), self_guid=char_guid)
    except Exception as exc:
        report['status'] = 'error'
        report['error'] = f'{type(exc).__name__}: {exc}'
        save()
    finally:
        try:
            finish_session(
                backend,
                report=report,
                hold_ownership=True,
                finish_budget_seconds=20.0,
                checkpoint=save,
            )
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
        'char_guid': report['char_guid'],
        'status': report['status'],
        'teleport_mode': report.get('teleport_mode'),
        'landed_map': report.get('landed_map'),
        'landed_position': report.get('landed_position'),
        'homebind_verification': report.get('homebind_verification'),
        'error': report.get('error'),
    }, indent=2))
    if report['status'] != 'hearthstone_verified':
        raise SystemExit(1)


if __name__ == '__main__':
    main()
