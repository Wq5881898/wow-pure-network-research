import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_wow_evidence_journal import EvidenceJournal, encoded, digest


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.j = EvidenceJournal(self.root)

    def unit(self):
        return {'unit': {'selected': {'guid': '123', 'level': 15},
                         'outcome': 'exit', 'initial': {'xp': 10},
                         'final': {'xp': 111}}, 'xp': 101,
                'route': {'points': [[1, 2, 3]]}, 'forced_reason': 'actualHP'}

    def test_roundtrip_unit_xp_route_reason_and_immutable_copy(self):
        evidence = self.unit()
        self.assertTrue(self.j.append('unit', evidence).ok)
        evidence['unit']['outcome'] = 'mutated'
        self.assertTrue(self.j.write_heartbeat(epoch=1, phase='rest', xp=111).ok)
        self.assertTrue(self.j.force_snapshot('terminal').ok)
        recovered = EvidenceJournal(self.root)
        self.assertTrue(recovered.status.ok)
        self.assertEqual(recovered.events[0]['evidence'], self.unit())
        self.assertLess(self.j.heartbeat.stat().st_size, 4096)

    def test_tail_repair_before_next_append(self):
        self.j.append('unit', self.unit())
        with self.j.log.open('ab') as stream:
            stream.write(b'{"seq":2,"broken":"\xe4')
        recovered = EvidenceJournal(self.root)
        self.assertTrue(recovered.status.ok)
        self.assertTrue(recovered.status.warnings)
        self.assertTrue(recovered.append('unit', self.unit()).ok)
        self.assertEqual(len(EvidenceJournal(self.root).events), 2)

    def test_non_tail_corruption_and_terminated_bad_last_rejected(self):
        for suffix in (b'broken\n', b'broken\n{}\n'):
            with self.subTest(suffix=suffix):
                self.j.log.write_bytes(suffix)
                before = self.j.log.read_bytes()
                recovered = EvidenceJournal(self.root)
                self.assertFalse(recovered.status.ok)
                self.assertFalse(recovered.append('unit', {}).ok)
                self.assertEqual(self.j.log.read_bytes(), before)

    def test_snapshot_missing_and_short_log(self):
        self.j.append('unit', self.unit())
        first = self.j.log.read_bytes()
        self.j.append('unit', self.unit())
        self.j.force_snapshot('end')
        for raw in (None, first):
            if raw is None:
                self.j.log.unlink()
            else:
                self.j.log.write_bytes(raw)
            recovered = EvidenceJournal(self.root)
            self.assertTrue(recovered.status.ok)
            self.assertEqual(len(recovered.events), 2)
            self.assertIn('snapshot_covers_missing_log_prefix_or_tail', recovered.status.warnings)
            self.assertTrue(recovered.append('unit', {}).ok)
            self.assertEqual(len(EvidenceJournal(self.root).events), 3)

    def test_missing_tail_detected_by_heartbeat(self):
        self.j.append('unit', {})
        self.j.force_snapshot('boundary')
        self.j.append('unit', {})
        self.j.write_heartbeat(epoch=1, phase='rest')
        self.j.log.write_bytes(b'')
        self.assertFalse(EvidenceJournal(self.root).status.ok)

    def test_duplicates_conflict_gap_checksum(self):
        self.j.append('unit', {})
        line = self.j.log.read_bytes()
        self.j.log.write_bytes(line + line)
        recovered = EvidenceJournal(self.root)
        self.assertTrue(recovered.status.ok)
        self.assertEqual(len(recovered.events), 1)
        self.assertIn('identical_duplicate_seq:1', recovered.status.warnings)
        other = self.root / 'other'
        other.mkdir()
        alternative = EvidenceJournal(other)
        alternative.append('unit', {'different': True})
        self.j.log.write_bytes(line + alternative.log.read_bytes())
        self.assertFalse(EvidenceJournal(self.root).status.ok)
        self.j.log.write_bytes(line.replace(b'"seq":1', b'"seq":2'))
        self.assertFalse(EvidenceJournal(self.root).status.ok)
        gap = json.loads(line)
        gap['seq'] = 3
        gap['sha256'] = digest({k: v for k, v in gap.items() if k != 'sha256'})
        self.j.log.write_bytes(line + encoded(gap) + b'\n')
        self.assertFalse(EvidenceJournal(self.root).status.ok)
        self.j.log.write_bytes(line.replace(b'"unit"', b'"evil"'))
        self.assertFalse(EvidenceJournal(self.root).status.ok)

    def test_write_failures_are_status_not_recovery_exception(self):
        with patch('pathlib.Path.open', side_effect=OSError('secret error')):
            result = self.j.append('unit', self.unit())
        self.assertFalse(result.ok)
        self.assertNotIn('secret error', result.error)
        self.assertFalse(self.j.append('unit', {}).ok)
        recovered = EvidenceJournal(self.root)
        with patch('agent_wow_evidence_journal.os.replace', side_effect=PermissionError):
            self.assertFalse(recovered.write_heartbeat(epoch=1, phase='combat').ok)
            self.assertFalse(recovered.force_snapshot('end').ok)
        self.assertTrue(recovered.append('unit', {}).ok)

    def test_sensitive_state_and_invalid_values_rejected(self):
        for value in ({'state': {}}, {'unit': {'access_token': 'hidden'}},
                      {'password': 'hidden'}, {'xp': float('nan')}):
            j = EvidenceJournal(self.root)
            self.assertFalse(j.append('unit', value).ok)
        self.assertFalse(self.j.log.exists())

    def test_bad_snapshot_and_suffix_after_snapshot(self):
        self.j.append('unit', {})
        self.j.force_snapshot('end')
        self.j.append('unit', {'xp': 10})
        self.assertEqual(len(EvidenceJournal(self.root).events), 2)
        snap = json.loads(self.j.snapshot.read_bytes())
        snap['events'][0]['evidence'] = {'tampered': True}
        self.j.snapshot.write_bytes(encoded(snap))
        self.assertFalse(EvidenceJournal(self.root).status.ok)


if __name__ == '__main__':
    unittest.main()
