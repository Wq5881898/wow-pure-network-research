"""Seamless Lv1->10 Orc Warrior orchestrator with single-session town/quest/train/relay transitions.

Flow:
  Phase 1: Accept 788 at Gornek (zero detour)
  Phase 2: Grind Valley of Trials North Boars Lv1 -> Lv3 (prefer_near_level, open allowlist w/ faction+critter filter)
  Phase 3: Grind Valley of Trials South Scorpids (3124) Lv3 -> Lv5
  Phase 4 (SINGLE SESSION): Sell trash at Duokna 3158 -> Turn in 788 at Gornek -> Accept/Turn in 2383 at Frang
           -> Walk Lv5 relay straight out of Valley of Trials to Razor Hill -> Train warrior skills at 3169 Tarshaw -> RH anchor
  Phase 5: Grind Razor Hill South Lv5 -> Lv9 (single long 3600s segment, open allowlist + prefer_near_level)
  Phase 6 (SINGLE SESSION): Repair + Sell at Cutac 3166 -> Train Lv6/8 warrior skills at 3169 Tarshaw
           -> Walk Lv9 relay straight to Far Watch -> FW anchor
  Phase 7: Grind Far Watch East Lv9 -> Lv10 (single long 3600s segment)
"""
import argparse
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

DEFAULT_BRIDGE = '/home/wowlab/wow-research/bridge-151077'
DEFAULT_CLI = '/home/wowlab/wow-research/agent-wow-cli-local18'

BIRTH = [-618.518, -4251.67, 38.718]
DUOKNA_GOAL = [-567.5, -4213.5, 41.6]
GORNEK_GOAL = [-601.5, -4188.0, 41.2]
FRANG_GOAL = [-637.5, -4231.0, 38.5]
RH_ANCHOR = [285.0, -4835.0, 10.79351]
TARSHAW_GOAL = [310.0, -4829.0, 9.91759]
CUTAC_GOAL = [366.0, -4772.0, 12.83568]
FW_ANCHOR = [305.92584, -3701.81812, 26.84814]


def run_step(label, cmd, env):
    print(f'\n==================== {label} ====================', flush=True)
    print('CMD:', ' '.join(cmd), flush=True)
    res = subprocess.run(cmd, cwd=ROOT, env=env)
    if res.returncode != 0:
        raise SystemExit(f'{label} failed with exit code {res.returncode}')


def _sell_trash(backend, guid, vendor_entry, report_list):
    from agent_wow_town_service import find_sellable_items, load_gray_prices, load_white_trash_prices
    from courier_route import nearby_giver
    state = backend.drain()
    vguid = nearby_giver(backend, vendor_entry)
    sellable = find_sellable_items(
        state, self_guid=str(guid),
        gray_prices=load_gray_prices(),
        white_trash_prices=load_white_trash_prices(),
    )
    for item in sellable:
        backend.rpc('bridge.sell_item', {
            'vendor_guid': vguid, 'item_guid': item['guid'], 'count': int(item.get('count', 1)),
        })
        report_list.append({'vendor': vendor_entry, 'entry': item['entry'], 'count': int(item.get('count', 1))})
        time.sleep(0.2)
    backend.drain()
    return vguid


def _train_affordable_skills(backend, guid, trainer_entry, report_list, *, reserve=20):
    from agent_wow_town_service import read_coinage
    from courier_route import nearby_giver, wait_for
    from train_warrior_once import trainer_list, select_next_trainable
    tguid = nearby_giver(backend, trainer_entry)
    for _ in range(12):
        baseline = backend.cursor
        backend.rpc('bridge.trainer_list', {'guid': tguid})
        state = wait_for(
            backend,
            lambda s: any(e.get('sequence', 0) > baseline and e.get('opcode') == 0x1b1 for e in s.get('event_log', ())),
            seconds=6,
        )
        ev = next(e for e in reversed(state['event_log']) if e.get('sequence', 0) > baseline and e.get('opcode') == 0x1b1)
        listing = trainer_list(base64.b64decode(ev['payload_base64']))
        money = read_coinage(state, self_guid=str(guid)) or 0
        pick = select_next_trainable(listing, money_copper=money, reserve=reserve, exclude_spells=(100,))
        if not pick:
            break
        backend.rpc('bridge.trainer_buy', {'guid': tguid, 'spell': int(pick['spell'])})
        report_list.append({'trainer': trainer_entry, 'spell': int(pick['spell']), 'cost': int(pick['cost'])})
        time.sleep(0.4)
        backend.drain()


def run_lv5_seamless_transition(guid, run_id, bridge_dir, cli_path):
    """Single online session: Duokna sell -> Gornek 788/2383 -> Frang 2383 -> Valley->RH relay -> Tarshaw train -> RH anchor."""
    os.environ['AGENT_WOW_BRIDGE_DIR'] = bridge_dir
    os.environ['AGENT_WOW_CLI'] = cli_path
    import agent_wow_session as session
    from agent_wow_session import PureNetworkBackend
    from agent_wow_exit_recovery import finish_session
    from agent_wow_travel import travel
    from build_relay_auto import ResidentNav
    from courier_route import quest_step

    session.folder = Path(bridge_dir)
    session.ensure_bridge_module = lambda: None

    relay_out = json.loads((ROOT / 'data/stages/05_09_durotar_valley_to_razorhill_relay.json').read_text(encoding='utf-8'))['base']['out']
    with ResidentNav(1) as nav:
        p_bd = nav.safe_hop(BIRTH, DUOKNA_GOAL); d_pt = p_bd[-1]
        p_dg = nav.safe_hop(d_pt, GORNEK_GOAL); g_pt = p_dg[-1]
        p_gf = nav.safe_hop(g_pt, FRANG_GOAL); f_pt = p_gf[-1]
        p_fb = nav.safe_hop(f_pt, BIRTH)
        p_rt = nav.safe_hop(RH_ANCHOR, TARSHAW_GOAL); t_pt = p_rt[-1]
        p_tr = nav.safe_hop(t_pt, RH_ANCHOR)

    p_bd[0], p_bd[-1] = list(BIRTH), list(d_pt)
    p_dg[0], p_dg[-1] = list(d_pt), list(g_pt)
    p_gf[0], p_gf[-1] = list(g_pt), list(f_pt)
    p_fb[0], p_fb[-1] = list(f_pt), list(BIRTH)
    p_rt[0], p_rt[-1] = list(RH_ANCHOR), list(t_pt)
    p_tr[0], p_tr[-1] = list(t_pt), list(RH_ANCHOR)

    report = {'run_id': run_id, 'char_guid': str(guid), 'sold': [], 'steps': [], 'trained': []}
    out_path = ROOT / f'results/pure_network/seamless_{run_id}.json'
    save = lambda _=None: out_path.write_text(json.dumps(report, indent=2), encoding='utf-8')

    backend = PureNetworkBackend(run_id, self_guid=str(guid))
    backend.escape_safe_anchors = [BIRTH, RH_ANCHOR]
    try:
        backend.open()
        backend.incremental.max_packets = 100000
        backend.drain()

        # 1. Sell trash at Duokna 3158
        travel(backend, report={}, goal=d_pt, legs=50, radius=28.0, stop_distance=3, validated_corridor=p_bd, batch_distance=24.0)
        _sell_trash(backend, guid, 3158, report['sold'])
        save()

        # 2. Gornek 3143: turn in 788, accept 2383
        travel(backend, report={}, goal=g_pt, legs=50, radius=28.0, stop_distance=3, validated_corridor=p_dg, batch_distance=24.0)
        for step in (
            {'kind': 'turn_in', 'quest': 788, 'npc_entry': 3143},
            {'kind': 'accept', 'quest': 2383, 'npc_entry': 3143, 'expected_item': 12635},
        ):
            rec = {'content': step}
            report['steps'].append(rec)
            quest_step(backend, step, rec, save)

        # 3. Frang 3153: turn in 2383 -> Birth -> Relay directly to Razor Hill (NO logout!)
        travel(backend, report={}, goal=f_pt, legs=50, radius=28.0, stop_distance=3, validated_corridor=p_gf, batch_distance=24.0)
        rec = {'content': {'kind': 'turn_in', 'quest': 2383, 'npc_entry': 3153}}
        report['steps'].append(rec)
        quest_step(backend, rec['content'], rec, save)

        travel(backend, report={}, goal=BIRTH, legs=50, radius=28.0, stop_distance=3, validated_corridor=p_fb, batch_distance=24.0)
        travel(backend, report={}, goal=RH_ANCHOR, legs=120, radius=28.0, stop_distance=3, validated_corridor=relay_out, batch_distance=24.0)

        # 4. Train Lv1-5 warrior skills at 3169 Tarshaw Jaggedscar -> RH anchor
        travel(backend, report={}, goal=t_pt, legs=50, radius=28.0, stop_distance=3, validated_corridor=p_rt, batch_distance=24.0)
        _train_affordable_skills(backend, guid, 3169, report['trained'])
        travel(backend, report={}, goal=RH_ANCHOR, legs=50, radius=28.0, stop_distance=3, validated_corridor=p_tr, batch_distance=24.0)

        report['status'] = 'content_complete'
        save()
    finally:
        finish_session(backend, report=report, hold_ownership=True, finish_budget_seconds=0, checkpoint=save)
        save()
    if report.get('status') != 'content_complete':
        raise SystemExit(f'Lv5 seamless transition incomplete: {report.get("status")}')
    print(f'Phase 4 complete: sold={len(report["sold"])}, trained={len(report["trained"])}, landed at Razor Hill', flush=True)


def run_lv9_seamless_transition(guid, run_id, bridge_dir, cli_path):
    """Single online session: Cutac 3166 repair+sell -> Tarshaw 3169 train Lv6/8 skills -> RH->FW relay -> FW anchor."""
    os.environ['AGENT_WOW_BRIDGE_DIR'] = bridge_dir
    os.environ['AGENT_WOW_CLI'] = cli_path
    import agent_wow_session as session
    from agent_wow_session import PureNetworkBackend
    from agent_wow_exit_recovery import finish_session
    from agent_wow_travel import travel
    from build_relay_auto import ResidentNav

    session.folder = Path(bridge_dir)
    session.ensure_bridge_module = lambda: None

    relay_out = json.loads((ROOT / 'data/stages/09_12_durotar_razorhill_to_farwatch_relay.json').read_text(encoding='utf-8'))['base']['out']
    with ResidentNav(1) as nav:
        p_rc = nav.safe_hop(RH_ANCHOR, CUTAC_GOAL); c_pt = p_rc[-1]
        p_ct = nav.safe_hop(c_pt, TARSHAW_GOAL); t_pt = p_ct[-1]
        p_tr = nav.safe_hop(t_pt, RH_ANCHOR)

    p_rc[0], p_rc[-1] = list(RH_ANCHOR), list(c_pt)
    p_ct[0], p_ct[-1] = list(c_pt), list(t_pt)
    p_tr[0], p_tr[-1] = list(t_pt), list(RH_ANCHOR)

    report = {'run_id': run_id, 'char_guid': str(guid), 'sold': [], 'repaired': False, 'trained': []}
    out_path = ROOT / f'results/pure_network/seamless_{run_id}.json'
    save = lambda _=None: out_path.write_text(json.dumps(report, indent=2), encoding='utf-8')

    backend = PureNetworkBackend(run_id, self_guid=str(guid))
    backend.escape_safe_anchors = [RH_ANCHOR, FW_ANCHOR]
    try:
        backend.open()
        backend.incremental.max_packets = 100000
        backend.drain()

        # 1. Cutac 3166: repair all + sell trash
        travel(backend, report={}, goal=c_pt, legs=50, radius=28.0, stop_distance=3, validated_corridor=p_rc, batch_distance=24.0)
        vguid = _sell_trash(backend, guid, 3166, report['sold'])
        backend.rpc('bridge.repair_all', {'vendor_guid': vguid})
        report['repaired'] = True
        time.sleep(0.4)
        backend.drain()
        save()

        # 2. Tarshaw 3169: train Lv6/8 skills
        travel(backend, report={}, goal=t_pt, legs=50, radius=28.0, stop_distance=3, validated_corridor=p_ct, batch_distance=24.0)
        _train_affordable_skills(backend, guid, 3169, report['trained'])
        save()

        # 3. Return to RH anchor -> walk Lv9 relay straight to Far Watch (NO logout!)
        travel(backend, report={}, goal=RH_ANCHOR, legs=50, radius=28.0, stop_distance=3, validated_corridor=p_tr, batch_distance=24.0)
        travel(backend, report={}, goal=FW_ANCHOR, legs=120, radius=28.0, stop_distance=3, validated_corridor=relay_out, batch_distance=24.0)

        report['status'] = 'content_complete'
        save()
    finally:
        finish_session(backend, report=report, hold_ownership=True, finish_budget_seconds=0, checkpoint=save)
        save()
    if report.get('status') != 'content_complete':
        raise SystemExit(f'Lv9 seamless transition incomplete: {report.get("status")}')
    print(f'Phase 6 complete: sold={len(report["sold"])}, repaired=True, trained={len(report["trained"])}, landed at Far Watch', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--char-guid', required=True)
    parser.add_argument('--run-tag', required=True)
    parser.add_argument('--bridge-dir', default=DEFAULT_BRIDGE)
    parser.add_argument('--cli', default=DEFAULT_CLI)
    parser.add_argument('--start-phase', type=int, default=1, choices=[1, 2, 3, 4, 5, 6, 7])
    args = parser.parse_args()

    env = {
        **os.environ,
        'AGENT_WOW_BRIDGE_DIR': args.bridge_dir,
        'AGENT_WOW_CLI': args.cli,
        'PYTHONPATH': str(ROOT / 'scripts'),
    }
    py = sys.executable
    guid = str(args.char_guid)
    tag = args.run_tag

    mem_boar = str(ROOT / f'.cache/bootstrap_guid{guid}_01_05_durotar_valley_of_trials_spawns.json')
    mem_scorp = str(ROOT / f'.cache/bootstrap_guid{guid}_03_05_durotar_valley_scorpids_spawns.json')
    mem_rhs = str(ROOT / f'.cache/bootstrap_guid{guid}_05_09_durotar_razorhill_south_spawns.json')
    mem_fwe = str(ROOT / f'.cache/bootstrap_guid{guid}_09_12_durotar_farwatch_east_spawns.json')

    if args.start_phase <= 1:
        run_step('Phase 1: Accept Quest 788 at Gornek', [
            py, '-B', str(ROOT / 'scripts/courier_route.py'),
            '--char-guid', guid,
            '--run-id', f'{tag}_p1_accept788',
            '--plan', str(ROOT / 'data/quest_routes/vot_accept_788_v1.json'),
        ], env)

    if args.start_phase <= 2:
        run_step('Phase 2: Valley of Trials Boars Lv1 -> Lv3', [
            py, '-B', str(ROOT / 'scripts/leveling_chain.py'), 'run',
            str(ROOT / 'data/stages/01_05_durotar_valley_of_trials.json'),
            '--char-guid', guid,
            '--start-level', '1', '--stop-level', '3',
            '--run-prefix', f'{tag}_p2_vot_1_3',
            '--field-seconds', '3600', '--max-kills', '100',
            '--max-segments', '3', '--no-bounds-expansion',
            '--spawn-memory-file', mem_boar,
        ], env)

    if args.start_phase <= 3:
        run_step('Phase 3: Valley of Trials South Scorpids (3124) Lv3 -> Lv5', [
            py, '-B', str(ROOT / 'scripts/leveling_chain.py'), 'run',
            str(ROOT / 'data/stages/03_05_durotar_valley_scorpids.json'),
            '--char-guid', guid,
            '--start-level', '3', '--stop-level', '5',
            '--run-prefix', f'{tag}_p3_scorp_3_5',
            '--field-seconds', '3600', '--max-kills', '120',
            '--max-segments', '3', '--no-bounds-expansion',
            '--spawn-memory-file', mem_scorp,
        ], env)

    if args.start_phase <= 4:
        print('\n==================== Phase 4 (SINGLE SESSION): Sell -> 788/2383 -> Relay RH -> Train 3169 ====================', flush=True)
        run_lv5_seamless_transition(guid, f'{tag}_p4_lv5_seamless', args.bridge_dir, args.cli)

    if args.start_phase <= 5:
        run_step('Phase 5: Razor Hill South Lv5 -> Lv9', [
            py, '-B', str(ROOT / 'scripts/leveling_chain.py'), 'run',
            str(ROOT / 'data/stages/05_09_durotar_razorhill_south.json'),
            '--char-guid', guid,
            '--start-level', '5', '--stop-level', '9',
            '--run-prefix', f'{tag}_p5_rh_5_9',
            '--field-seconds', '3600', '--max-kills', '250',
            '--max-segments', '6', '--no-bounds-expansion',
            '--spawn-memory-file', mem_rhs,
        ], env)

    if args.start_phase <= 6:
        print('\n==================== Phase 6 (SINGLE SESSION): Repair/Sell 3166 -> Train 3169 -> Relay FW ====================', flush=True)
        run_lv9_seamless_transition(guid, f'{tag}_p6_lv9_seamless', args.bridge_dir, args.cli)

    if args.start_phase <= 7:
        run_step('Phase 7: Far Watch East Lv9 -> Lv10', [
            py, '-B', str(ROOT / 'scripts/leveling_chain.py'), 'run',
            str(ROOT / 'data/stages/09_12_durotar_farwatch_east.json'),
            '--char-guid', guid,
            '--start-level', '9', '--stop-level', '10',
            '--run-prefix', f'{tag}_p7_fw_9_10',
            '--field-seconds', '3600', '--max-kills', '200',
            '--max-segments', '4', '--no-bounds-expansion',
            '--spawn-memory-file', mem_fwe,
        ], env)

    print('\n==================== ALL 7 PHASES COMPLETE: REACHED LV10 AT FAR WATCH ====================', flush=True)


if __name__ == '__main__':
    main()
