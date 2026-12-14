"""Offline audit of a grinding run: killed entries, loot entries, time split."""
import json
import struct
import sys
from collections import Counter
from pathlib import Path
from agent_wow_worldstate import IncrementalWorld

ROOT = Path(__file__).resolve().parents[1]


def audit(run):
    packets = ROOT / f'results/pure_network/agent_wow_bridge_{run}.packets.json'
    capture = json.loads(packets.read_bytes())
    world = IncrementalWorld(capture['session_id'], capture['self_guid'])
    world.max_packets = 100000
    killed = Counter()
    loot = Counter()
    attackers = Counter()
    seen = {}
    minimum = None
    for packet in capture['packets']:
        state = world.apply([packet])
        for obj in state.get('visible_objects', []):
            if obj.get('entry'):
                seen[obj['guid']] = obj['entry']
        me = state.get('self') or {}
        if me.get('health') is not None and (minimum is None or me['health'] < minimum):
            minimum = me['health']
        for event in state.get('event_log', []):
            if event.get('sequence') != packet['sequence']:
                continue
            kind = event.get('kind')
            attack = event.get('attack') or {}
            if kind == 'attacker_state':
                attacker = attack.get('attacker_guid')
                if attacker:
                    attackers[seen.get(attacker, attacker)] += 1
            if kind == 'spell_damage_raw':
                continue
            if kind == 'loot' and event.get('opcode') == 0x166:
                push = event.get('loot') or {}
                entry = push.get('entry')
                if entry:
                    loot[entry] += int(push.get('count') or 1)
            if kind == 'attack_stop':
                pass
        for obj in state.get('visible_objects', []):
            if obj.get('health') == 0 and obj.get('entry'):
                killed[obj['entry']] += 1
    return {'run': run, 'packets': len(capture['packets']), 'errors': state['errors'],
            'capture_complete': capture.get('capture_complete'),
            'visible_zero_health_entries': dict(killed.most_common()),
            'attacker_state_entries': dict(attackers.most_common()),
            'loot_entries': dict(loot.most_common()),
            'minimum_captured_health': minimum}


if __name__ == '__main__':
    for name in sys.argv[1:]:
        print(json.dumps(audit(name), indent=2))
