"""Compare every event-bearing packet boundary against the legacy fold semantics."""
import json
import unittest
from itertools import groupby
from pathlib import Path

from agent_wow_attackers import AttackerIndex, directed_attacker_ids, indexed_attackers
from agent_wow_combat_outcome import CombatOutcome
from agent_wow_worldstate import IncrementalWorld


class IndexParity(unittest.TestCase):
    def test_recorded_packet_boundaries(self):
        p = Path(__file__).resolve().parents[1] / 'results/pure_network/agent_wow_bridge_wintergps_59_60_r1_20261212_s1.packets.json'
        capture = json.loads(p.read_text(encoding='utf8'))
        packets = capture['packets']; session = capture['session_id']; player = '9'
        world = IncrementalWorld(session, player)
        for i in range(0, len(packets), 256):
            decoded = world.apply(packets[i:i+256])
            self.assertFalse(decoded['errors'])
        groups = {seq:list(g) for seq,g in groupby(decoded['event_log'], key=lambda e:e['sequence'])}
        # Incremental reference: active target per attacker, plus visibility retirement.
        targets, hidden, history = {}, set(), []
        idx = AttackerIndex(session, player)
        for packet in packets:
            seq = packet['sequence']; events = groups.get(seq, ())
            for e in events:
                kind = e.get('kind'); a = e.get('attack') or {}; who = a.get('attacker_guid')
                if kind == 4: hidden.update(e.get('guids', ()))
                if e.get('fields', {}).get('24') == 0: targets.pop(e.get('guid'), None)
                if who and who != player:
                    if kind == 'attack_stop': targets.pop(who, None)
                    elif kind == 'attack_start' or (kind == 'attacker_state' and a.get('target_guid') == player):
                        if a.get('target_guid') == player: targets[who] = player; hidden.discard(who)
                        elif kind == 'attack_start': targets.pop(who, None)
            history.extend(events)
            view = idx.publish(dict(packets=seq, session_id=session, event_log=history, self={'guid':player}))
            self.assertEqual(indexed_attackers(view, player)[0], set(targets))
            view['self']['in_combat'] = False
            self.assertEqual(directed_attacker_ids(view, player), set(targets)-hidden)
            if seq % 2048 == 0 or seq == len(packets):
                self.assertEqual(directed_attacker_ids(view, player), directed_attacker_ids(dict(view), player))
                for g in set(targets) | {'unknown'}:
                    def outcome(st): return CombatOutcome(session,g,max(0,seq-256)).observe(st)
                    view['transport_poll']={'caught_up':True}
                    self.assertEqual(outcome(view), outcome(dict(view)))
        print('packet boundaries matched:',len(packets))


if __name__=='__main__': unittest.main()
