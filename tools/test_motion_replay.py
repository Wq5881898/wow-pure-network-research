"""Offline checks against recorded evidence; no world packets are constructed."""
import json
import math
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from tools.motion_replay import ROOT, document, endpoints, jump_model, record_paths, sent, server_positions


REPORTS = ROOT / 'results/pure_network'
MMAPS = Path('/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/mmaps')


class MotionReplayTests(unittest.TestCase):
    def evidence(self, filename):
        path = REPORTS / filename
        if not path.exists():
            self.skipTest('local evidence missing: ' + filename)
        return json.loads(path.read_bytes())

    @unittest.skipUnless(MMAPS.is_dir(), 'WoWLab map data required')
    def test_vertical_contact_times_from_asq_captures(self):
        from agent_wow_surface import create_default_motion_solver
        from tools.flight_evidence import audit, movement, constants, packet_stream, Reader
        game = MMAPS.parents[4] / 'src/server/game'
        flight = REPORTS/'asq_20261219_flight01_preserved.pkt'
        force = REPORTS/'asq_20261220_force01_preserved.pkt'
        if not flight.exists() or not force.exists():
            self.skipTest('local Asq evidence unavailable')
        with flight.open('rb') as stream:
            report = audit(stream, game.parent, 10)
        self.assertFalse(report['issues'])
        release, floor = report['moves'][-2:]
        flags = constants(game/'Entities/Unit/UnitDefines.h')
        observed = []
        with force.open('rb') as stream:
            for seq, (direction, _, _, _, raw) in enumerate(packet_stream(stream),1):
                if seq in (3395,3404):
                    self.assertEqual(direction,b'CMSG')
                    reader = Reader(raw)
                    self.assertEqual(reader.guid(),'10')
                    observed.append(movement(reader,flags))
                    reader.end()
        start, land = observed
        solver = create_default_motion_solver(0,mmaps_dir=MMAPS,race=1)
        try:
            steps, _, event = solver.solve_fall_segment(release['xyz'],floor['xyz'],xy_speed=0)
            self.assertEqual(sum(s['step_ms'] for s in steps),floor['clock']-release['clock'])
            self.assertLess(math.dist(event['pos'],floor['xyz']),.001)
            arc = solver.solve_jump_trajectory(start['xyz'],heading=start['o'],xy_speed=0)
            self.assertEqual(sum(arc.fall_step_ms),land['clock']-start['clock'])
            self.assertLess(math.dist(arc.events[-1]['pos'],land['xyz']),.001)
        finally:
            solver.surface.close()

    def test_recorded_endpoints_not_planned_waypoints(self):
        data = self.evidence('trial_orcw_vot_20261213_p5_relay_rh_r2_s1.json')
        rows = endpoints(data)
        self.assertEqual([r['xyz'] for r in rows], [m['actual'][:3] for m in data['moves']])
        self.assertEqual((len(rows), rows[-1]['t']), (63, 226141))
        self.assertTrue(all('vz' not in r and 'vxy' not in r for r in rows))

    def test_server_teleports_never_connect(self):
        data = self.evidence('agent_wow_bridge_tc08_standby_1797491560.packets.json')
        mid, rows = server_positions(data)
        self.assertEqual(mid, 1)
        self.assertEqual([s['seq'] for s in rows], [5, 513, 658, 813])
        self.assertTrue(all(r['break_before'] for r in rows[1:]))
        self.assertEqual(rows[-1]['t'], 345317)

    @unittest.skipUnless(MMAPS.is_dir(), 'WoWLab map data required')
    def test_jump_is_explicitly_modelled(self):
        data = self.evidence('agent_wow_bridge_orcw_pit_jump_20261215.packets.json')
        mid, rows = jump_model(data, MMAPS)
        self.assertEqual(mid, 1)
        self.assertEqual({s['origin'] for s in rows}, {'solver'})
        self.assertEqual([s['state'] for s in rows[-3:]], ['falling', 'sliding', 'ground'])
        self.assertGreater(max(s['xyz'][2] for s in rows), rows[0]['xyz'][2] + 1)
        self.assertAlmostEqual(rows[-1]['ground_z'], rows[-1]['xyz'][2])

    def test_recording_does_not_reissue_failed_actions(self):
        class Transport:
            calls = 0

            def rpc(self, method, params):
                self.calls += 1
                raise TimeoutError

        backend = Transport()
        before = backend.rpc
        with TemporaryDirectory() as tmp:
            log = Path(tmp) / 'motion.jsonl'
            with self.assertRaises(TimeoutError), record_paths(backend, log):
                backend.rpc('bridge.follow_path', {})
            self.assertEqual(backend.calls, 1)
            self.assertEqual(backend.rpc, before)
            self.assertEqual(sent(log.read_text().splitlines()), (None, []))

    def test_rejects_nonfinite_values_and_backwards_time(self):
        for t, z in ((-1, 0), (20, math.nan)):
            with self.assertRaises(ValueError):
                document([dict(t=0, xyz=[1, 2, 3]), dict(t=t, xyz=[1, 2, z])], 1, None, 'invalid')
