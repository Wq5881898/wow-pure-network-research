"""Lv 36 Orgrimmar prep (buy >=120 x 3771 food, train all Lv32-36 warrior skills) +
mounted 60% wolf transit (Orgrimmar -> Crossroads -> Camp Taurajo -> Brackenwall Village) +
optional Brackenwall flight path unlock (11899 Shardi).

Strictly never touches mail (Level 40/50 mail untouched) and never modifies game DB.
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
import urllib.request
from pathlib import Path

try:
    import fcntl
except ImportError:
    fcntl = None

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

from agent_wow_attackers import active_attackers, directed_attacker_ids
from agent_wow_exit_recovery import finish_session
from agent_wow_mount import dismount_if_mounted, mount_for_corridor
from agent_wow_session import PureNetworkBackend
from agent_wow_town_service import (
    carried_item_slots,
    parse_vendor_inventory,
    read_coinage,
)
from build_barrens_12_20_5yd_candidates import resample_path_5yd
from build_relay_auto import ResidentNav
from corpse_recovery_run import configure_session_env, follow_detour_corridor
from train_warrior_once import buy_spell_verified, request_list, select_next_trainable

BASE_8817 = 'http://100.116.145.92:8817'
ORG_INN = [1633.99, -4438.4, 15.9626]
INNKEEPER_ENTRY = 6929
TRAINER_ENTRY = 3353
FLIGHTMASTER_ENTRY = 11899
FLIGHTMASTER_STAND = [-3148.5, -2845.0, 34.65]
FOOD_3771 = 3771
MOUNT_SPELL_ID = 580


def fetch_8817_route(map_key, name):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    url = f'{BASE_8817}/route-library?{map_key}'
    items = json.loads(opener.open(url, timeout=15).read().decode('utf-8'))
    found = next((x for x in items if x.get('name') == name), None)
    if not found:
        raise RuntimeError(f'route {map_key}/{name} not found on :8817')
    return [list(w['xyz']) for w in found['data']['waypoints']]


def polyline_length(pts):
    return round(sum(math.dist(a[:3], b[:3]) for a, b in zip(pts, pts[1:])), 2)


def build_all_paths():
    stage = json.loads((ROOT / 'data/stages/36_40_dustwallow_brackenwall_5yd.json').read_text(encoding='utf-8'))
    anchor = list(stage['login_anchor'])
    xr_to_taurajo = list(json.loads((ROOT / 'data/stages/21_22_barrens_xr_to_taurajo_relay.json').read_text(encoding='utf-8'))['base']['out'])
    taurajo_to_brack = list(json.loads((ROOT / 'data/stages/36_barrens_taurajo_to_brackenwall_relay.json').read_text(encoding='utf-8'))['base']['out'])

    inn_to_trainer = fetch_8817_route('orgrimmar', 'orgrimmar_inn_to_warrior_trainer_corridor')
    xr_to_org = fetch_8817_route('barrens', '27_barrens_xr_inn_to_org_inn_relay')
    org_to_xr = list(reversed(xr_to_org))

    with ResidentNav(1) as nav:
        # Connector from Crossroads Inn end of org_to_xr -> start of xr_to_taurajo
        xr_conn_dense = nav.safe_hop(org_to_xr[-1], xr_to_taurajo[0])
        xr_conn = resample_path_5yd(xr_conn_dense)
        xr_conn[0] = list(org_to_xr[-1])
        xr_conn[-1] = list(xr_to_taurajo[0])

        # Connector inside Brackenwall Village: anchor -> 11899 Shardi flightmaster -> anchor
        to_fm_dense = nav.safe_hop(anchor, FLIGHTMASTER_STAND)
        to_fm = resample_path_5yd(to_fm_dense)
        to_fm[0] = list(anchor)
        from_fm = list(reversed(to_fm))

    return {
        'anchor': anchor,
        'inn_to_trainer': inn_to_trainer,
        'trainer_to_inn': list(reversed(inn_to_trainer)),
        'org_to_xr': org_to_xr,
        'xr_conn': xr_conn,
        'xr_to_taurajo': xr_to_taurajo,
        'taurajo_to_brack': taurajo_to_brack,
        'to_flightmaster': to_fm,
        'from_flightmaster': from_fm,
    }


def count_item_in_bags(state, self_guid, item_entry):
    by_guid = {o.get('guid'): o for o in state.get('visible_objects', [])}
    total = 0
    rows, _ = carried_item_slots(state, str(self_guid))
    for _, _, ig in rows:
        obj = by_guid.get(ig)
        if obj and int(obj.get('entry') or 0) == int(item_entry):
            total += int(obj.get('stack_count') or 1)
    return total


def buy_item_to_target(backend, self_guid, vendor_entry, item_entry, target_count, report, save_fn):
    state = backend.drain()
    here = list((backend.submitted_position or backend.observed_position)[:3])
    vendors = [
        o for o in state.get('visible_objects', [])
        if o.get('entry') == vendor_entry and math.dist(here, o['movement']['position_xyzo'][:3]) <= 8.0
    ]
    if not vendors:
        raise RuntimeError(f'vendor entry={vendor_entry} not visible within 8yd of {here}')
    vendor = min(vendors, key=lambda o: math.dist(here, o['movement']['position_xyzo'][:3]))
    vguid = str(vendor['guid'])
    b0 = backend.cursor
    inv_reply = backend.rpc('bridge.vendor_inventory', {'guid': vguid})
    if isinstance(inv_reply, dict) and 'error' in inv_reply:
        raise RuntimeError(f'bridge.vendor_inventory rejected: {inv_reply}')
    offers = None
    inv_deadline = time.monotonic() + 8.0
    while time.monotonic() < inv_deadline:
        st_inv = backend.drain()
        for ev in reversed(st_inv.get('event_log', [])):
            if int(ev.get('sequence') or 0) <= b0:
                break
            if ev.get('opcode') == 0x19F and ev.get('payload_base64'):
                gid, rows = parse_vendor_inventory(base64.b64decode(ev['payload_base64']))
                if gid == vguid:
                    offers = rows
                    break
        if offers is not None:
            break
        time.sleep(0.15)
    if offers is None:
        raise RuntimeError(f'SMSG_LIST_INVENTORY (0x19F) not confirmed for vendor {vendor_entry}')
    offer = next((r for r in offers if int(r.get('item') or 0) == int(item_entry)), None)
    if not offer:
        raise RuntimeError(f'item {item_entry} not sold by vendor {vendor_entry}')

    buy_count = max(1, int(offer.get('buy_count') or 1))
    price = int(offer.get('price') or 0)
    slot = int(offer['slot'])
    cur = count_item_in_bags(backend.drain(), self_guid, item_entry)
    rec = {
        'vendor_entry': vendor_entry,
        'vendor_guid': vguid,
        'item': item_entry,
        'buy_count': buy_count,
        'price_per_pack': price,
        'count_before': cur,
        'target_count': target_count,
        'packs_bought': 0,
    }
    report['food_purchase'] = rec
    save_fn()

    while cur < target_count:
        st = backend.drain()
        before_money = read_coinage(st, str(self_guid))
        if before_money is None or before_money - price < 50000:
            raise RuntimeError(f'insufficient copper: {before_money}')
        baseline = backend.cursor
        reply = backend.rpc('bridge.buy_item', {
            'vendorGuid': vguid,
            'item': int(item_entry),
            'vendorSlot': slot,
            'count': 1,
        })
        if isinstance(reply, dict) and 'error' in reply:
            raise RuntimeError(f'bridge.buy_item rejected: {reply}')
        deadline = time.monotonic() + 5.0
        confirmed = False
        while time.monotonic() < deadline:
            time.sleep(0.12)
            st = backend.drain()
            pkt_ok = False
            for ev in st.get('event_log', []):
                if int(ev.get('sequence') or 0) <= baseline:
                    continue
                if ev.get('opcode') in (0x1A5, 0x112):
                    raise RuntimeError(f'buy failed opcode={hex(ev.get("opcode"))}')
                if ev.get('opcode') == 0x1A4 and ev.get('payload_base64'):
                    data = base64.b64decode(ev['payload_base64'])
                    if len(data) == 20:
                        vg, vs, _, cnt = struct.unpack('<QIiI', data)
                        if str(vg) == vguid and vs == slot and cnt == 1:
                            pkt_ok = True
            after_money = read_coinage(st, str(self_guid))
            new_cur = count_item_in_bags(st, self_guid, item_entry)
            if pkt_ok and after_money == before_money - price and new_cur >= cur + buy_count:
                cur = new_cur
                rec['packs_bought'] += 1
                rec['count_after'] = cur
                confirmed = True
                break
        if not confirmed:
            raise RuntimeError(f'buy pack unconfirmed after 5s (cur={cur})')
        save_fn()
    rec['count_after'] = cur
    rec['status'] = 'ok'
    save_fn()
    return rec


def preflight_db(char_guid):
    win_py = os.environ.get('AGENT_WOW_WIN_PYTHON', '/mnt/c/APP/Python/python.exe')
    db_gate = r'C:\APP\opencode\project\wow pure network\scripts\agent_wow_db_gate.py'
    db = json.loads(subprocess.check_output(
        [win_py, '-B', db_gate, '--char-guid', str(char_guid)], text=True, timeout=15
    ))
    ps = subprocess.check_output(['ps', '-eo', 'args'], text=True)
    if (db['online'] or (int(db.get('flags') or 0) & ~0x20) or db['health'] <= 0
            or 'agent-wow-cli' in ps or 'leveling_rectangle.py _worker' in ps):
        raise SystemExit(f'unsafe preflight: db={db}')
    return db


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--verify-only', action='store_true')
    parser.add_argument('--run-id', default='ora_lv36_prep_transit_20261228')
    parser.add_argument('--char-guid', default='14')
    parser.add_argument('--food-target', type=int, default=120)
    args = parser.parse_args()

    paths = build_all_paths()
    summary = {
        'inn_to_trainer_yd': polyline_length(paths['inn_to_trainer']),
        'org_to_xr_yd': polyline_length(paths['org_to_xr']),
        'xr_conn_yd': polyline_length(paths['xr_conn']),
        'xr_to_taurajo_yd': polyline_length(paths['xr_to_taurajo']),
        'taurajo_to_brack_yd': polyline_length(paths['taurajo_to_brack']),
        'to_flightmaster_yd': polyline_length(paths['to_flightmaster']),
        'gaps': {
            'org_inn_to_trainer_start': round(math.dist(ORG_INN, paths['inn_to_trainer'][0]), 3),
            'org_inn_to_org_to_xr_start': round(math.dist(ORG_INN, paths['org_to_xr'][0]), 3),
            'org_to_xr_end_to_xr_conn_start': round(math.dist(paths['org_to_xr'][-1], paths['xr_conn'][0]), 3),
            'xr_conn_end_to_xr_to_taurajo_start': round(math.dist(paths['xr_conn'][-1], paths['xr_to_taurajo'][0]), 3),
            'xr_to_taurajo_end_to_taurajo_to_brack_start': round(math.dist(paths['xr_to_taurajo'][-1], paths['taurajo_to_brack'][0]), 3),
            'taurajo_to_brack_end_to_anchor': round(math.dist(paths['taurajo_to_brack'][-1], paths['anchor']), 3),
        },
        'total_transit_yd': round(
            polyline_length(paths['org_to_xr'])
            + polyline_length(paths['xr_conn'])
            + polyline_length(paths['xr_to_taurajo'])
            + polyline_length(paths['taurajo_to_brack']),
            1,
        ),
    }
    if args.verify_only:
        print(json.dumps(summary, indent=2))
        return

    report_path = ROOT / f'results/pure_network/prep_transit_{args.run_id}.json'
    if report_path.exists():
        raise SystemExit(f'report already exists: {report_path}')

    db_before = preflight_db(args.char_guid)
    if math.dist(db_before['position'], ORG_INN) > 3.0:
        raise SystemExit(f'expected Ora at Orgrimmar Inn {ORG_INN}, got {db_before["position"]}')

    lock_file = None
    if fcntl is not None:
        lock_path = ROOT / '.cache/level15_chain.lock'
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_file = lock_path.open('a+')
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)

    os.environ.setdefault('AGENT_WOW_CLI', '/home/wowlab/wow-research/agent-wow-cli-ping35')
    os.environ.setdefault('AGENT_WOW_BRIDGE_DIR', '/home/wowlab/wow-research/bridge-151077-ping35')
    os.environ.setdefault('AGENT_WOW_LOCAL_REALM_ID', '1')
    os.environ.setdefault('AGENT_WOW_LOCAL_REALM_ADDRESS', '127.0.0.1:8085')
    os.environ.setdefault('AGENT_WOW_MMAPS', '/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/mmaps')
    configure_session_env()

    char_guid = str(args.char_guid)
    backend = PureNetworkBackend(args.run_id, self_guid=char_guid)
    report = {
        'run_id': args.run_id,
        'char_guid': char_guid,
        'status': 'started',
        'started_at': time.time(),
        'db_before': db_before,
        'path_summary': summary,
        'purchases': [],
        'phases': [],
    }

    def save(_=None):
        tmp = report_path.with_suffix('.json.tmp')
        tmp.write_text(json.dumps(report, indent=2), encoding='utf-8')
        tmp.replace(report_path)

    try:
        backend.open()
        st0 = backend.drain()
        report['initial_pos'] = list((backend.submitted_position or backend.observed_position)[:3])
        report['initial_money'] = read_coinage(st0, char_guid)
        save()

        # Phase 1: Buy >= 120 x 3771 Wild Hog Shank at 6929 Innkeeper Gryshka
        buy_item_to_target(backend, char_guid, INNKEEPER_ENTRY, FOOD_3771, args.food_target, report, save)
        report['phases'].append({'phase': 'food_bought', 'epoch': time.time()})
        save()

        # Phase 2: Walk to 3353 Grezz Ragefist and train all available Lv 32-36 warrior spells
        follow_detour_corridor(backend, paths['inn_to_trainer'], phase='to_trainer', max_segment=12.0, max_total=28.0, require_alive=True, save_fn=save)
        st = backend.drain()
        here = list((backend.submitted_position or backend.observed_position)[:3])
        trainers = [o for o in st.get('visible_objects', []) if o.get('entry') == TRAINER_ENTRY and math.dist(here, o['movement']['position_xyzo'][:3]) <= 8.0]
        if not trainers:
            raise RuntimeError(f'warrior trainer {TRAINER_ENTRY} not visible within 8yd of {here}')
        tguid = str(trainers[0]['guid'])
        listing = request_list(backend, tguid)
        while len(report['purchases']) < 20:
            money_now = read_coinage(backend.drain(), char_guid)
            nxt = select_next_trainable(listing, money_copper=money_now, reserve=50000, max_level=36)
            if nxt is None:
                break
            listing = buy_spell_verified(backend, tguid, nxt, self_guid=char_guid, report=report, save=save)
        report['phases'].append({'phase': 'trained_spells', 'count': len(report['purchases']), 'epoch': time.time()})
        save()

        # Walk back to Orgrimmar Inn
        follow_detour_corridor(backend, paths['trainer_to_inn'], phase='from_trainer', max_segment=12.0, max_total=28.0, require_alive=True, save_fn=save)
        report['phases'].append({'phase': 'back_at_org_inn', 'epoch': time.time()})
        save()

        # Phase 3: Mounted 60% wolf transit Orgrimmar -> Crossroads -> Camp Taurajo -> Brackenwall Village
        org_to_xr = paths['org_to_xr']
        # Walk first ~12 waypoints out of the Inn doorway before mounting outdoors
        exit_idx = min(20, len(org_to_xr) - 1)
        follow_detour_corridor(backend, org_to_xr[:exit_idx + 1], phase='org_inn_exit', max_segment=12.0, max_total=28.0, require_alive=True, save_fn=save)

        mount_ev = mount_for_corridor(
            backend, self_guid=char_guid, known_spells={MOUNT_SPELL_ID},
            mount_spell_id=MOUNT_SPELL_ID, min_distance=60.0, path_distance=6000.0,
            reason='org_to_brackenwall_transit', cast_count=1,
        )
        report['mount_event_1'] = mount_ev
        save()

        # If still indoors (mount failed), walk another 40 waypoints past gate and mount again
        cur_idx = exit_idx
        if not mount_ev.get('mounted'):
            next_idx = min(exit_idx + 60, len(org_to_xr) - 1)
            follow_detour_corridor(backend, org_to_xr[cur_idx:next_idx + 1], phase='org_gate_exit', max_segment=12.0, max_total=28.0, require_alive=True, save_fn=save)
            cur_idx = next_idx
            mount_ev2 = mount_for_corridor(
                backend, self_guid=char_guid, known_spells={MOUNT_SPELL_ID},
                mount_spell_id=MOUNT_SPELL_ID, min_distance=60.0, path_distance=6000.0,
                reason='org_gate_mount_retry', cast_count=2,
            )
            report['mount_event_2'] = mount_ev2
            save()

        follow_detour_corridor(backend, org_to_xr[cur_idx:], phase='org_to_xr', max_segment=12.0, max_total=32.0, require_alive=True, save_fn=save)
        report['phases'].append({'phase': 'arrived_xr_inn', 'pos': list(backend.submitted_position[:3]), 'epoch': time.time()})
        save()

        follow_detour_corridor(backend, paths['xr_conn'], phase='xr_conn', max_segment=12.0, max_total=32.0, require_alive=True, save_fn=save)
        follow_detour_corridor(backend, paths['xr_to_taurajo'], phase='xr_to_taurajo', max_segment=12.0, max_total=32.0, require_alive=True, save_fn=save)
        report['phases'].append({'phase': 'arrived_taurajo', 'pos': list(backend.submitted_position[:3]), 'epoch': time.time()})
        save()

        # Re-ensure mounted if dismounted by any stray hit on Barrens road
        st_t = backend.drain()
        if st_t['self'].get('in_combat') is False:
            mount_t = mount_for_corridor(
                backend, self_guid=char_guid, known_spells={MOUNT_SPELL_ID},
                mount_spell_id=MOUNT_SPELL_ID, min_distance=60.0, path_distance=2660.0,
                reason='taurajo_to_brack_ensure_mount', cast_count=3,
            )
            report['mount_event_taurajo'] = mount_t
            save()

        follow_detour_corridor(backend, paths['taurajo_to_brack'], phase='taurajo_to_brack', max_segment=12.0, max_total=32.0, require_alive=True, save_fn=save)
        report['phases'].append({'phase': 'arrived_brackenwall_anchor', 'pos': list(backend.submitted_position[:3]), 'epoch': time.time()})
        save()

        # Dismount cleanly at Brackenwall Village
        dismount_if_mounted(backend, reason='brackenwall_arrival')
        time.sleep(0.5)

        # Phase 4 (best-effort bonus): unlock Brackenwall flight master 11899 Shardi
        st_b = backend.drain()
        if st_b['self'].get('in_combat') is False and not active_attackers(st_b, char_guid):
            try:
                follow_detour_corridor(backend, paths['to_flightmaster'], phase='to_flightmaster', max_segment=12.0, max_total=28.0, require_alive=True, save_fn=save)
                st_fm = backend.drain()
                here_fm = list(backend.submitted_position[:3])
                fms = [o for o in st_fm.get('visible_objects', []) if o.get('entry') == FLIGHTMASTER_ENTRY and math.dist(here_fm, o['movement']['position_xyzo'][:3]) <= 8.0]
                if fms:
                    fm_guid = str(fms[0]['guid'])
                    b0 = backend.cursor
                    r_en = backend.rpc('bridge.enable_taxi', {'guid': fm_guid})
                    time.sleep(0.5)
                    r_qn = backend.rpc('bridge.taxi_query_nodes', {'guid': fm_guid})
                    time.sleep(1.5)
                    st_after_fm = backend.drain()
                    taxi_ops = [hex(e.get('opcode')) for e in st_after_fm.get('event_log', []) if e.get('sequence', 0) > b0 and e.get('opcode') in (0x1ab, 0x1ad, 0x1ae)]
                    report['flightmaster_unlock'] = {'guid': fm_guid, 'enable_reply': r_en, 'query_reply': r_qn, 'opcodes': taxi_ops}
                follow_detour_corridor(backend, paths['from_flightmaster'], phase='from_flightmaster', max_segment=12.0, max_total=28.0, require_alive=True, save_fn=save)
                report['phases'].append({'phase': 'returned_brackenwall_anchor', 'pos': list(backend.submitted_position[:3]), 'epoch': time.time()})
            except Exception as fm_exc:
                report['flightmaster_unlock_error'] = repr(fm_exc)
        save()

        st_end = backend.drain()
        report['final_pos'] = list(backend.submitted_position[:3])
        report['final_money'] = read_coinage(st_end, char_guid)
        report['final_food_3771'] = count_item_in_bags(st_end, char_guid, FOOD_3771)
        report['final_anchor_gap'] = round(math.dist(report['final_pos'], paths['anchor']), 4)
        report['status'] = 'prep_and_transit_verified'
    except Exception as exc:
        report['status'] = 'error'
        report['error'] = f'{type(exc).__name__}: {exc}'
        save()
    finally:
        try:
            finish_session(backend, report=report, hold_ownership=True, finish_budget_seconds=25.0, checkpoint=save)
        except Exception as exc:
            report['exit_error'] = repr(exc)
        report['finished_at'] = time.time()
        save()
        if lock_file is not None:
            lock_file.close()

    print(json.dumps({
        'run_id': report['run_id'],
        'status': report['status'],
        'food_purchase': report.get('food_purchase'),
        'spells_trained': [p['spell'] for p in report.get('purchases', []) if p.get('confirmed')],
        'flightmaster_unlock': report.get('flightmaster_unlock'),
        'final_pos': report.get('final_pos'),
        'final_anchor_gap': report.get('final_anchor_gap'),
        'final_food_3771': report.get('final_food_3771'),
        'error': report.get('error'),
    }, ensure_ascii=False, indent=2))
    if report['status'] != 'prep_and_transit_verified':
        raise SystemExit(1)


if __name__ == '__main__':
    main()
