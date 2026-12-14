"""Non-stop Lv1->10 Orc Warrior orchestrator for Orca (GUID 12):
Phase 1: Accept 788 at Gornek (zero detour)
Phase 2: Grind Valley of Trials (Lv1->5, single long segment, open allowlist for 3098 + 3124)
Phase 3: Sell trash at Duokna 3158 + Turn in 788 at Gornek + Accept/Turn in 2383 at Frang
Phase 4: Lv5 Safe Relay Valley of Trials -> Razor Hill South
Phase 5: Grind Razor Hill South (Lv5->9, long segments)
Phase 6: Lv9 Safe Relay Razor Hill South -> Far Watch
Phase 7: Grind Far Watch East (Lv9->10, long segment)
"""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BRIDGE = '/home/wowlab/wow-research/bridge-151077'
DEFAULT_CLI = '/home/wowlab/wow-research/agent-wow-cli-local18'


def run_step(label, cmd, env):
    print(f'\n==================== {label} ====================', flush=True)
    print('CMD:', ' '.join(cmd), flush=True)
    res = subprocess.run(cmd, cwd=ROOT, env=env)
    if res.returncode != 0:
        raise SystemExit(f'{label} failed with exit code {res.returncode}')


def run_vot_sell_and_turnin(guid, run_id, bridge_dir, cli_path):
    """Sell trash at Duokna 3158, turn in 788 at Gornek 3143, accept & turn in 2383 at Frang 3153, return to Birth."""
    if str(ROOT / 'scripts') not in sys.path:
        sys.path.insert(0, str(ROOT / 'scripts'))
    os.environ['AGENT_WOW_BRIDGE_DIR'] = bridge_dir
    os.environ['AGENT_WOW_CLI'] = cli_path

    import agent_wow_session as session
    from agent_wow_session import PureNetworkBackend
    from agent_wow_exit_recovery import finish_session
    from agent_wow_travel import travel
    from agent_wow_town_service import find_sellable_items, load_gray_prices, load_white_trash_prices
    from build_relay_auto import ResidentNav
    from courier_route import quest_step, nearby_giver

    session.folder = Path(bridge_dir)
    session.ensure_bridge_module = lambda: None

    BIRTH = [-618.518, -4251.67, 38.718]
    DUOKNA_GOAL = [-567.5, -4213.5, 41.6]
    GORNEK_GOAL = [-601.5, -4188.0, 41.2]
    FRANG_GOAL = [-637.5, -4231.0, 38.5]

    with ResidentNav(1) as nav:
        p_bd = nav.safe_hop(BIRTH, DUOKNA_GOAL)
        d_pt = p_bd[-1]
        p_dg = nav.safe_hop(d_pt, GORNEK_GOAL)
        g_pt = p_dg[-1]
        p_gf = nav.safe_hop(g_pt, FRANG_GOAL)
        f_pt = p_gf[-1]
        p_fb = nav.safe_hop(f_pt, BIRTH)

    p_bd[0], p_bd[-1] = list(BIRTH), list(d_pt)
    p_dg[0], p_dg[-1] = list(d_pt), list(g_pt)
    p_gf[0], p_gf[-1] = list(g_pt), list(f_pt)
    p_fb[0], p_fb[-1] = list(f_pt), list(BIRTH)

    report = {'run_id': run_id, 'char_guid': str(guid), 'sold': [], 'steps': []}
    out_path = ROOT / f'results/pure_network/courier_{run_id}.json'

    def save(_=None):
        out_path.write_text(json.dumps(report, indent=2), encoding='utf-8')

    backend = PureNetworkBackend(run_id, self_guid=str(guid))
    backend.escape_safe_anchors = [BIRTH]
    try:
        backend.open()
        backend.incremental.max_packets = 100000
        backend.drain()

        # 1. Birth -> Duokna 3158 & sell trash
        travel(backend, report={}, goal=d_pt, legs=50, radius=28.0, stop_distance=3, validated_corridor=p_bd, batch_distance=24.0)
        state = backend.drain()
        vguid = nearby_giver(backend, 3158)
        sellable = find_sellable_items(
            state, self_guid=str(guid),
            gray_prices=load_gray_prices(),
            white_trash_prices=load_white_trash_prices(),
        )
        for item in sellable:
            backend.rpc('bridge.sell_item', {'vendor_guid': vguid, 'item_guid': item['guid'], 'count': int(item.get('count', 1))})
            report['sold'].append({'entry': item['entry'], 'guid': item['guid'], 'count': item.get('count', 1)})
            time.sleep(0.2)
        backend.drain()
        save()

        # 2. Duokna -> Gornek 3143: turn in 788, accept 2383
        travel(backend, report={}, goal=g_pt, legs=50, radius=28.0, stop_distance=3, validated_corridor=p_dg, batch_distance=24.0)
        for step in (
            {'kind': 'turn_in', 'quest': 788, 'npc_entry': 3143},
            {'kind': 'accept', 'quest': 2383, 'npc_entry': 3143, 'expected_item': 12635},
        ):
            rec = {'content': step}
            report['steps'].append(rec)
            quest_step(backend, step, rec, save)

        # 3. Gornek -> Frang 3153: turn in 2383 -> Birth
        travel(backend, report={}, goal=f_pt, legs=50, radius=28.0, stop_distance=3, validated_corridor=p_gf, batch_distance=24.0)
        rec = {'content': {'kind': 'turn_in', 'quest': 2383, 'npc_entry': 3153}}
        report['steps'].append(rec)
        quest_step(backend, rec['content'], rec, save)

        travel(backend, report={}, goal=BIRTH, legs=50, radius=28.0, stop_distance=3, validated_corridor=p_fb, batch_distance=24.0)
        report['status'] = 'content_complete'
        save()
    finally:
        finish_session(backend, report=report, hold_ownership=True, finish_budget_seconds=0, checkpoint=save)
        save()
    if report.get('status') != 'content_complete':
        raise SystemExit(f'Phase 3 sell/turn-in incomplete: {report.get("status")}')
    print(f'Phase 3 complete: sold={len(report["sold"])} stacks, 788 & 2383 rewarded', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--char-guid', default='12')
    parser.add_argument('--run-tag', default='orca_1_10_20261213')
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

    mem_vot = str(ROOT / f'.cache/bootstrap_guid{guid}_01_05_durotar_valley_of_trials_spawns.json')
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
        run_step('Phase 2: Grind Valley of Trials Lv1 -> Lv5 (non-stop)', [
            py, '-B', str(ROOT / 'scripts/leveling_chain.py'), 'run',
            str(ROOT / 'data/stages/01_05_durotar_valley_of_trials.json'),
            '--char-guid', guid,
            '--start-level', '1', '--stop-level', '5',
            '--run-prefix', f'{tag}_p2_vot_1_5',
            '--field-seconds', '3600', '--max-kills', '180',
            '--max-segments', '4',
            '--no-bounds-expansion',
            '--spawn-memory-file', mem_vot,
        ], env)

    if args.start_phase <= 3:
        print('\n==================== Phase 3: Sell Trash & Turn In 788/2383 ====================', flush=True)
        run_vot_sell_and_turnin(guid, f'{tag}_p3_sell_turnin', args.bridge_dir, args.cli)

    if args.start_phase <= 4:
        run_step('Phase 4: Lv5 Safe Relay Valley of Trials -> Razor Hill', [
            py, '-B', str(ROOT / 'scripts/leveling_chain.py'), 'run',
            str(ROOT / 'data/stages/05_09_durotar_valley_to_razorhill_relay.json'),
            '--char-guid', guid,
            '--start-level', '5', '--stop-level', '9',
            '--run-prefix', f'{tag}_p4_relay_rh',
            '--max-segments', '1', '--max-auto-corpse-recoveries', '0',
        ], env)

    if args.start_phase <= 5:
        run_step('Phase 5: Grind Razor Hill South Lv5 -> Lv9 (non-stop)', [
            py, '-B', str(ROOT / 'scripts/leveling_chain.py'), 'run',
            str(ROOT / 'data/stages/05_09_durotar_razorhill_south.json'),
            '--char-guid', guid,
            '--start-level', '5', '--stop-level', '9',
            '--run-prefix', f'{tag}_p5_rh_5_9',
            '--field-seconds', '3600', '--max-kills', '250',
            '--max-segments', '6',
            '--no-bounds-expansion',
            '--spawn-memory-file', mem_rhs,
        ], env)

    if args.start_phase <= 6:
        run_step('Phase 6: Lv9 Safe Relay Razor Hill -> Far Watch', [
            py, '-B', str(ROOT / 'scripts/leveling_chain.py'), 'run',
            str(ROOT / 'data/stages/09_12_durotar_razorhill_to_farwatch_relay.json'),
            '--char-guid', guid,
            '--start-level', '9', '--stop-level', '12',
            '--run-prefix', f'{tag}_p6_relay_fw',
            '--max-segments', '1', '--max-auto-corpse-recoveries', '0',
        ], env)

    if args.start_phase <= 7:
        run_step('Phase 7: Grind Far Watch East Lv9 -> Lv10 (non-stop)', [
            py, '-B', str(ROOT / 'scripts/leveling_chain.py'), 'run',
            str(ROOT / 'data/stages/09_12_durotar_farwatch_east.json'),
            '--char-guid', guid,
            '--start-level', '9', '--stop-level', '10',
            '--run-prefix', f'{tag}_p7_fw_9_10',
            '--field-seconds', '3600', '--max-kills', '200',
            '--max-segments', '4',
            '--no-bounds-expansion',
            '--spawn-memory-file', mem_fwe,
        ], env)

    print('\n==================== ALL 7 PHASES COMPLETE: ORCA REACHED LV10 AT FAR WATCH ====================', flush=True)


if __name__ == '__main__':
    main()
