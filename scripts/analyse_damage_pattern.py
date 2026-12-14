"""Offline analysis: who damaged us, how health decayed, and where time went."""
import json
import math
import sys
from collections import Counter, defaultdict
from pathlib import Path
from agent_wow_worldstate import IncrementalWorld

ROOT = Path(__file__).resolve().parents[1]


def analyse(run):
    packets = ROOT / f'results/pure_network/agent_wow_bridge_{run}.packets.json'
    capture = json.loads(packets.read_bytes())
    world = IncrementalWorld(capture['session_id'], capture['self_guid'])
    world.max_packets = 100000
    seen = {}
    incoming = Counter()
    timeline = []
    hp = None
    max_hp = None
    for packet in capture['packets']:
        state = world.apply([packet])
        for obj in state.get('visible_objects', []):
            if obj.get('entry'):
                seen[obj['guid']] = obj['entry']
        me = state.get('self') or {}
        if me.get('health') is not None:
            hp = me['health']
            max_hp = me.get('max_health') or max_hp
            timeline.append((packet['sequence'], packet.get('monotonic_ms', 0), hp,
                             me.get('in_combat'), me.get('ghost')))
        for event in state.get('event_log', []):
            if event.get('sequence') != packet['sequence']:
                continue
            if event.get('kind') != 'attacker_state':
                continue
            attack = event.get('attack') or {}
            if attack.get('target_guid') != capture['self_guid']:
                continue
            attacker = attack.get('attacker_guid')
            incoming[(seen.get(attacker, attacker), attack.get('full_damage'))] += 1
    drops = []
    for index in range(1, len(timeline)):
        previous = timeline[index - 1]
        current = timeline[index]
        if current[2] < previous[2]:
            drops.append({'seq': current[0], 'ms': current[1], 'from': previous[2], 'to': current[2],
                          'loss': previous[2] - current[2], 'in_combat': current[3]})
    out_of_combat_losses = [d for d in drops if not d['in_combat']]
    return {'run': run, 'packets': len(capture['packets']),
            'capture_complete': capture.get('capture_complete'),
            'errors': state['errors'], 'min_hp': min((t[2] for t in timeline), default=None),
            'max_hp': max_hp, 'damage_events': incoming.most_common(),
            'health_drop_events': len(drops),
            'drops_out_of_combat': len(out_of_combat_losses),
            'largest_out_of_combat_losses': sorted(out_of_combat_losses, key=lambda d: -d['loss'])[:8],
            'total_loss': sum(d['loss'] for d in drops)}


if __name__ == '__main__':
    for name in sys.argv[1:]:
        print(json.dumps(analyse(name), ensure_ascii=False, indent=2))
