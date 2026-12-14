import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from agent_wow_activity import ActivityRecorder


class ExclusiveActivityTests(unittest.TestCase):
    def test_live_snapshot_includes_inflight_parent_without_double_count(self):
        with tempfile.TemporaryDirectory() as folder:
            recorder=ActivityRecorder(Path(folder)/'events')
            recorder.stack=[{'phase':'travel','started_monotonic':0,'_child_seconds':2},
                            {'phase':'navigation','started_monotonic':5,'_child_seconds':0}]
            recorder.exclusive_seconds={'rpc_wait':2}
            with patch('agent_wow_activity.time.monotonic',return_value=10):
                result=recorder.snapshot()
            self.assertEqual(result,{'rpc_wait':2,'travel':3,'navigation':5})
            self.assertEqual(sum(result.values()),10)

    def test_child_time_removed_from_parent(self):
        with tempfile.TemporaryDirectory() as folder:
            recorder = ActivityRecorder(Path(folder) / 'events')
            with patch.object(recorder, '_active'), patch.object(recorder, '_append'), \
                    patch('agent_wow_activity.time.monotonic', side_effect=[0, 2, 5, 10, 10, 10]):
                with recorder.phase('outer'):
                    with recorder.phase('inner'):
                        pass
            self.assertEqual(recorder.exclusive_seconds['inner'], 3)
            self.assertEqual(recorder.exclusive_seconds['outer'], 7)
