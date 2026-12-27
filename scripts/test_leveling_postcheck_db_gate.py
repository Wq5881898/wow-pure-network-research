"""Unit tests for WSL_INTEROP staleness recovery in leveling_postcheck.query_live_db."""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

import leveling_chain as lc
import leveling_postcheck as lp


class TestWslDbGateRecovery(unittest.TestCase):
    def test_stale_wsl_interop_is_dropped_first(self):
        with mock.patch.object(lp.os.path, 'exists', return_value=False), \
             mock.patch.object(lp.Path, 'is_dir', return_value=False):
            candidates = lp._wsl_db_gate_envs({'PATH': '/usr/bin', 'WSL_INTEROP': '/run/WSL/dead_interop'})
        self.assertEqual(candidates, [{'PATH': '/usr/bin'}])

    def test_live_wsl_interop_is_kept_first_with_stripped_fallback(self):
        with mock.patch.object(lp.os.path, 'exists', return_value=True), \
             mock.patch.object(lp.Path, 'is_dir', return_value=False):
            candidates = lp._wsl_db_gate_envs({'PATH': '/usr/bin', 'WSL_INTEROP': '/run/WSL/live_interop'})
        self.assertEqual(candidates[0].get('WSL_INTEROP'), '/run/WSL/live_interop')
        self.assertNotIn('WSL_INTEROP', candidates[1])

    def test_query_live_db_retries_on_transient_called_process_error(self):
        payload = {'char_guid': '14', 'level': 10, 'online': 0}
        calls = []

        def fake_check_output(cmd, cwd=None, env=None, text=None, timeout=None):
            calls.append(dict(env))
            if len(calls) == 1:
                raise subprocess.CalledProcessError(1, cmd)
            return json.dumps(payload)

        with mock.patch.object(lp.os, 'name', 'posix'), \
             mock.patch.object(lp, '_wsl_db_gate_envs', return_value=[{'WSL_INTEROP': 'dead'}, {'PATH': '/usr/bin'}]), \
             mock.patch.object(lp.subprocess, 'check_output', side_effect=fake_check_output), \
             mock.patch.object(lp.time, 'sleep'):
            result = lp.query_live_db('14', retries=3)

        self.assertEqual(result, payload)
        self.assertEqual(len(calls), 2)
        self.assertIn('WSL_INTEROP', calls[0])
        self.assertNotIn('WSL_INTEROP', calls[1])

    def test_query_live_db_raises_after_retries_exhausted(self):
        with mock.patch.object(lp.os, 'name', 'posix'), \
             mock.patch.object(lp, '_wsl_db_gate_envs', return_value=[{'PATH': '/usr/bin'}]), \
             mock.patch.object(lp.subprocess, 'check_output', side_effect=subprocess.CalledProcessError(1, ['python.exe'])), \
             mock.patch.object(lp.time, 'sleep'):
            with self.assertRaises(subprocess.CalledProcessError):
                lp.query_live_db('14', retries=2)

    def test_query_live_corpse_retries_on_transient_called_process_error(self):
        payload = {'position': [-2625.26, -2160.7, 95.9437], 'map': 1}
        calls = []

        def fake_check_output(cmd, cwd=None, env=None, text=None, timeout=None):
            calls.append(dict(env))
            if len(calls) == 1:
                raise subprocess.CalledProcessError(1, cmd)
            return json.dumps(payload)

        with mock.patch.object(lc.os, 'name', 'posix'), \
             mock.patch.object(lc, '_wsl_db_gate_envs', return_value=[{'WSL_INTEROP': 'dead'}, {'PATH': '/usr/bin'}]), \
             mock.patch.object(lc.subprocess, 'check_output', side_effect=fake_check_output), \
             mock.patch.object(lc.time, 'sleep'):
            result = lc.query_live_corpse('14', retries=3)

        self.assertEqual(result, payload)
        self.assertEqual(len(calls), 2)
        self.assertIn('WSL_INTEROP', calls[0])
        self.assertNotIn('WSL_INTEROP', calls[1])

    def test_query_live_corpse_raises_after_retries_exhausted(self):
        with mock.patch.object(lc.os, 'name', 'posix'), \
             mock.patch.object(lc, '_wsl_db_gate_envs', return_value=[{'PATH': '/usr/bin'}]), \
             mock.patch.object(lc.subprocess, 'check_output', side_effect=subprocess.CalledProcessError(1, ['python.exe'])), \
             mock.patch.object(lc.time, 'sleep'):
            with self.assertRaises(subprocess.CalledProcessError):
                lc.query_live_corpse('14', retries=2)


if __name__ == '__main__':
    unittest.main()
