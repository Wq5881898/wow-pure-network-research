import json
import tempfile
import unittest
from pathlib import Path
from agent_wow_proximity import ProximityRecorder


class ProximityTests(unittest.TestCase):
    def state(self, distance, events=None):
        return {'visible_objects':[{'guid':'42','type_id':3,'entry':3415,'level':12,
                'health':247,'movement':{'position_xyzo':[distance,0,0,0]}}],
                'event_log':events or [], 'transport_poll':{'caught_up':True}}

    def test_attack_records_prior_distance_and_does_not_claim_radius(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'proximity.jsonl'
            recorder=ProximityRecorder(path)
            recorder.observe(self.state(25),[0,0,0],1000,'9')
            event={'sequence':10,'kind':'attack_start',
                   'attack':{'attacker_guid':'42','target_guid':'9'}}
            state=self.state(15,[event])
            recorder.observe(state,[0,0,0],2000,'9','77',{10:1900})
            recorder.observe(state,[0,0,0],2100,'9','77')
            rows=[json.loads(line) for line in path.read_text().splitlines()]
            attacks=[r for r in rows if r['kind']=='directed_hostile_event']
            self.assertEqual(len(attacks),1)
            self.assertEqual(attacks[0]['before'][0]['creature']['distance_3d'],25)
            self.assertEqual(attacks[0]['current']['distance_3d'],15)
            self.assertFalse(attacks[0]['selected_target_event'])
            self.assertEqual(attacks[0]['packet_ms'],1900)

    def test_write_failure_is_not_a_control_exception(self):
        with tempfile.TemporaryDirectory() as folder:
            recorder=ProximityRecorder(Path(folder)/'missing'/'proximity.jsonl')
            self.assertFalse(recorder.observe(self.state(10),[0,0,0],1000,'9')['recorded'])

    def test_unknown_player_position_still_records_attack_without_distance(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'proximity.jsonl'
            event={'sequence':1,'kind':'attack_start',
                   'attack':{'attacker_guid':'42','target_guid':'9'}}
            ProximityRecorder(path).observe(self.state(10,[event]),None,2000,'9',
                                            packet_times={1:1500})
            rows=[json.loads(line) for line in path.read_text().splitlines()]
            attack=next(r for r in rows if r['kind']=='directed_hostile_event')
            self.assertIsNone(attack['current'])
            self.assertEqual(attack['event_consumption_delay_ms'],500)


if __name__=='__main__':
    unittest.main()
