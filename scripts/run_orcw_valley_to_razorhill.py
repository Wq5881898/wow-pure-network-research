"""One-take orchestrator: Orcw (GUID 11) Lv1 birth -> accept 788 -> grind -> turn-in 788/2383 -> Lv5 -> relay to Razor Hill."""
import argparse
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BRIDGE_151077 = '/home/wowlab/wow-research/bridge-151077'


def run_step(label, cmd, env):
    print(f'\n==================== {label} ====================', flush=True)
    print('CMD:', ' '.join(cmd), flush=True)
    res = subprocess.run(cmd, cwd=ROOT, env=env)
    if res.returncode != 0:
        raise SystemExit(f'{label} failed with exit code {res.returncode}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--char-guid', default='11')
    parser.add_argument('--run-tag', default='orcw_vot_20261213')
    parser.add_argument('--bridge-dir', default=DEFAULT_BRIDGE_151077)
    parser.add_argument('--start-phase', type=int, default=1, choices=[1, 2, 3, 4, 5])
    args = parser.parse_args()

    env = {
        **os.environ,
        'AGENT_WOW_BRIDGE_DIR': args.bridge_dir,
        'AGENT_WOW_CLI': os.environ.get('AGENT_WOW_CLI', '/home/wowlab/wow-research/agent-wow-cli-local18'),
        'PYTHONPATH': str(ROOT / 'scripts'),
    }
    py = sys.executable
    guid = str(args.char_guid)
    tag = args.run_tag
    mem = str(ROOT / f'.cache/bootstrap_guid{guid}_01_05_durotar_valley_of_trials_spawns.json')

    phases = [
        (1, 'Phase 1: Accept Quest 788 (Cutting Teeth) at Gornek', [
            py, '-B', str(ROOT / 'scripts/courier_route.py'),
            '--char-guid', guid,
            '--run-id', f'{tag}_p1_accept788',
            '--plan', str(ROOT / 'data/quest_routes/vot_accept_788_v1.json'),
        ]),
        (2, 'Phase 2: First Hunt Window (10 kills / complete 788 & Lv2)', [
            py, '-B', str(ROOT / 'scripts/leveling_chain.py'), 'run',
            str(ROOT / 'data/stages/01_05_durotar_valley_of_trials.json'),
            '--char-guid', guid,
            '--start-level', '1', '--stop-level', '3',
            '--run-prefix', f'{tag}_p2_hunt788',
            '--field-seconds', '600', '--max-kills', '10',
            '--max-segments', '1', '--max-auto-corpse-recoveries', '0',
            '--no-bounds-expansion',
            '--spawn-memory-file', mem,
        ]),
        (3, 'Phase 3: Turn in 788 at Gornek & Accept/Turn in 2383 at Frang', [
            py, '-B', str(ROOT / 'scripts/courier_route.py'),
            '--char-guid', guid,
            '--run-id', f'{tag}_p3_turnin788_2383',
            '--plan', str(ROOT / 'data/quest_routes/vot_turnin_788_2383_v1.json'),
        ]),
        (4, 'Phase 4: Grind Valley of Trials Boars to Lv5', [
            py, '-B', str(ROOT / 'scripts/leveling_chain.py'), 'run',
            str(ROOT / 'data/stages/01_05_durotar_valley_of_trials.json'),
            '--char-guid', guid,
            '--start-level', '1', '--stop-level', '5',
            '--run-prefix', f'{tag}_p4_to_lv5',
            '--field-seconds', '3600', '--max-kills', '150',
            '--max-segments', '6',
            '--no-bounds-expansion',
            '--spawn-memory-file', mem,
        ]),
        (5, 'Phase 5: Lv5 Safe Relay Out of Valley of Trials -> Razor Hill', [
            py, '-B', str(ROOT / 'scripts/leveling_chain.py'), 'run',
            str(ROOT / 'data/stages/05_09_durotar_valley_to_razorhill_relay.json'),
            '--char-guid', guid,
            '--start-level', '5', '--stop-level', '9',
            '--run-prefix', f'{tag}_p5_relay_rh',
            '--max-segments', '1', '--max-auto-corpse-recoveries', '0',
        ]),
    ]

    for num, label, cmd in phases:
        if num >= args.start_phase:
            run_step(label, cmd, env)
    print('\n==================== ALL 5 PHASES COMPLETE: ORCW AT RAZOR HILL ====================', flush=True)


if __name__ == '__main__':
    main()
