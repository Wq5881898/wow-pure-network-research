"""Offline component timings at captured cursors. No bridge/session or game calls."""
import json
import statistics
import time
from pathlib import Path

import agent_wow_rectangle_worker as worker
from agent_wow_attackers import bounded_encounter, directed_attacker_ids
from agent_wow_combat_control import fight
from agent_wow_combat_outcome import CombatOutcome
from agent_wow_worldstate import IncrementalWorld


def main():
    root = Path(__file__).resolve().parents[1]
    base = root / 'results/pure_network'
    run = 'wintergps_59_60_r1_20261212_s1'
    report = json.loads((base / f'trial_{run}.json').read_text())
    capture = json.loads((base / f'agent_wow_bridge_{run}.packets.json').read_text())
    worker.configure('offline_timing', root / 'data/stages/57_60_winterspring_wintergps.json', char_guid='9')
    worker.P.update(report['trial_config'])
    early = report['attack_dispatch'][0]
    late = next(u['stop_detail'] for u in report['units'] if u['guid'].endswith('29233449') and 'stale' in u['result'])
    failed = next(u for u in report['units'] if u.get('stop_detail') is late)
    # Activity durations are wall measurements. drain contains its child poll RPC.
    with (base / f'activity_{run}.jsonl').open(encoding='utf-8') as stream:
        ops = [r for line in stream if (r := json.loads(line)).get('event') == 'end'
               and failed['started_at'] <= r['started_at'] < failed['finished_at']]
    for r in ops:
        print('recorded_ms', round(1000*(r['started_at']-failed['started_at']), 1),
              (r.get('details') or {}).get('method') or r['phase'], round(1000*r['elapsed_seconds'], 1))
    retreat = report['field_leash_resumes'][0]
    print('recorded recovery:', retreat['reason'], retreat['status'], retreat['total_seconds'])
    world = IncrementalWorld(capture['session_id'], '9')
    offset = 0
    for name, row in [('early', early), ('late', late)]:
        idx = row['cursor']
        while offset < idx:
            stop = min(idx, offset + 256)
            state = world.apply(capture['packets'][offset:stop]); offset = stop
        assert not state['errors']
        state['transport_poll'] = {'caught_up': True}
        guid, origin = row['guid'], row['origin']
        now = row['now_before_ms']
        target = next(o for o in state['visible_objects'] if o['guid'] == guid)
        contact = dict(target_guid=guid, monotonic_ms=now, motion_sequence=(target.get('server_motion') or {}).get('source_sequence'), distance=row['distance3d'])
        # Freeze the evidence clock to exercise all local checks; no measured RPC or I/O here.
        enc = lambda st, g: bounded_encounter(st, '9', g, max_level_delta=4, multi_max_level_delta=4)
        incoming = lambda st, g: g in directed_attacker_ids(st, '9') and enc(st, g)
        class Backend:
            def drain(self): return self.state
        backend = Backend(); backend.state = state
        samples = []
        for _ in range(5):
            perf = {}
            proof = CombatOutcome(capture['session_id'], guid, idx, encounter_check=enc)
            def refresh():
                stopped, dead = worker.evaluate_refresh_guard(state, guid, proof.observe(state), now, 1e20, 1., 950, True, enc, idx)
                assert stopped is None, stopped
                return dead
            def rpc(method, params):
                if method == 'bridge.start_attack':
                    t = time.perf_counter()
                    stopped, _ = worker.evaluate_dispatch_guard(state,guid,guid,origin,lambda:now,1e20,1.,contact,
                        {'origin':origin,'points':[]},origin,set(),True,'bounded_add_trial',enc,incoming,lambda *_:[],idx)
                    perf['dispatch_guard_ms'] = round((time.perf_counter()-t)*1000,3)
                    assert stopped is None, stopped
                    raise StopIteration
                return {}
            try:
                fight(rpc,backend.drain,guid,origin,lambda:now,contact_evidence=contact,refresh_target=refresh,
                      attacker_check=incoming,start_range=5,first_start_times=perf)
            except StopIteration:
                pass
            assert 'dispatch_guard_ms' in perf, perf
            samples.append(perf)
        print(name, idx, len(state['event_log']), {key:round(statistics.median(r[key] for r in samples),2) for key in samples[0]})


if __name__ == '__main__':
    main()
