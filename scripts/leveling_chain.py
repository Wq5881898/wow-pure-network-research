"""Zero-token multi-segment leveling chain supervisor for scripts/leveling_rectangle.py.

Eliminates repetitive LLM polling/supervision between segments by automating:
  - Read-only preflight gating (stage integrity, DB offline/anchor/level/durability, ps/lock check)
  - Frozen code-hash verification between segments (no hot-patching)
  - Exclusive supervisor lock + exact PID/start-time tracking (no PID reuse)
  - Stall watchdog sending a single graceful SIGINT so the worker retreats safely to anchor
  - Full post-run verification via scripts/leveling_postcheck.py (report + packets + DB + ps)
  - Consecutive zero-progress circuit breaker and low-durability repair halt

Usage (in WoWLab WSL for `run`; Windows or WSL for `preflight`/`status`):
  python3 -B scripts/leveling_chain.py preflight data/stages/18_19_barrens_ne.json --char-guid 9
  python3 -B scripts/leveling_chain.py run data/stages/18_19_barrens_ne.json --char-guid 9 --max-segments 4 --dry-run
  python3 -B scripts/leveling_chain.py status --char-guid 9
  python3 -B scripts/leveling_chain.py stop --char-guid 9
"""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time

try:
    import fcntl
except ImportError:  # Windows host (preflight/status only)
    fcntl = None

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

from leveling_postcheck import (
    list_active_game_processes,
    query_live_db,
    run_postcheck,
)

CACHE = ROOT / '.cache'
RESULTS = ROOT / 'results/pure_network'
WORKER_LOCK_PATH = CACHE / 'level15_chain.lock'
DEFAULT_CLI = '/home/wowlab/wow-research/agent-wow-cli-local18'
DEFAULT_BRIDGE = '/home/wowlab/wow-research/spellcapture18-session2'
DEFAULT_MMAPS = '/mnt/c/Azerothcore/azerothcore-wotlk/build/bin/Debug/data/mmaps'


def chain_lock_path(char_guid):
    return CACHE / f'leveling_chain_guid{char_guid}.lock'


def chain_state_path(char_guid):
    return CACHE / f'leveling_chain_guid{char_guid}_state.json'


def pid_start_token(pid):
    """Return kernel process start-time token from /proc/<pid>/stat, or None if not alive."""
    if pid is None:
        return None
    try:
        raw = Path(f'/proc/{int(pid)}/stat').read_text(encoding='utf-8')
        return raw.rsplit(')', 1)[1].split()[19]
    except (OSError, ValueError, TypeError, IndexError):
        return None


def is_pid_alive(pid, expected_token=None):
    token = pid_start_token(pid)
    if token is None:
        return False
    if expected_token is not None and token != expected_token:
        return False
    return True


def is_flock_held(path):
    """Non-destructively probe whether another process holds an exclusive flock on path."""
    if fcntl is None or not Path(path).exists():
        return False
    try:
        with Path(path).open('a+') as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(fh, fcntl.LOCK_UN)
            return False
    except OSError:
        return False


def compute_code_hashes(plan_path, *, root=ROOT):
    files = sorted((Path(root) / 'scripts').glob('*.py'))
    plan = Path(plan_path)
    if plan.is_file():
        files.append(plan)
    out = {}
    for p in files:
        if p.is_file():
            try:
                rel = str(p.resolve().relative_to(Path(root).resolve())).replace('\\', '/')
            except ValueError:
                rel = str(p)
            out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def allocate_run_id(prefix, start_seq=1, *, results_dir=RESULTS):
    clean = re.sub(r'[^A-Za-z0-9_-]+', '_', str(prefix)).strip('_')
    if not clean:
        raise ValueError('run prefix must contain alphanumeric characters')
    results_path = Path(results_dir)
    seq = max(1, int(start_seq))
    while True:
        candidate = f'{clean}_s{seq}'
        if not list(results_path.glob(f'*{candidate}*')):
            return candidate, seq + 1
        seq += 1


def _write_json_atomic(path, payload):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + '.tmp')
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    tmp.replace(p)


def _append_jsonl(path, payload):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open('a', encoding='utf-8') as fh:
        fh.write(json.dumps(payload, ensure_ascii=False, default=str) + '\n')
        fh.flush()


def _read_json_safe(path):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def preflight_stage(
    plan_path,
    *,
    char_guid=None,
    stage_id=None,
    start_level=None,
    stop_level=None,
    min_durability=None,
    max_anchor_dist=0.1,
    check_runtime_bins=None,
    check_locks=True,
    db_fn=query_live_db,
    ps_fn=list_active_game_processes,
):
    """Read-only preflight check before launching any segment; never opens a game session."""
    plan = Path(plan_path)
    if not plan.is_file() and (ROOT / plan).is_file():
        plan = ROOT / plan
    blockers = []
    warnings = []
    if not plan.is_file():
        return {'ready': False, 'blockers': [f'plan_missing:{plan_path}'], 'warnings': []}

    raw_text = plan.read_text(encoding='utf-8')
    if '.cache/' in raw_text or '.cache\\' in raw_text:
        blockers.append('stage_contains_cache_reference')
    spec = json.loads(raw_text)

    guid = str(char_guid or spec.get('char_guid') or '9')
    eff_stage_id = stage_id or spec.get('stage_id')
    start_lv = int(start_level if start_level is not None else (spec.get('start_level') or 0))
    stop_lv = int(stop_level if stop_level is not None else (spec.get('stop_level') or 0))
    if start_lv < 1 or stop_lv <= start_lv:
        blockers.append(f'invalid_level_band:{start_lv}->{stop_lv}')

    base = spec.get('base') or {}
    anchor = base.get('login_anchor') or spec.get('login_anchor')
    if not (isinstance(anchor, list) and len(anchor) >= 3):
        blockers.append('missing_login_anchor')
    if not base.get('out') or not base.get('back'):
        blockers.append('missing_base_corridor')
    if not (isinstance(spec.get('bounds'), list) and len(spec['bounds']) == 4):
        blockers.append('missing_bounds')

    world_rows_ref = spec.get('world_rows_file')
    if world_rows_ref:
        wr_path = Path(world_rows_ref) if Path(world_rows_ref).is_absolute() else (ROOT / world_rows_ref)
        if not wr_path.is_file():
            blockers.append(f'missing_world_rows:{world_rows_ref}')

    spawn_spots = 0
    spawn_ref = spec.get('spawn_memory_file')
    if spawn_ref:
        sp_path = Path(spawn_ref) if Path(spawn_ref).is_absolute() else (ROOT / spawn_ref)
        if sp_path.is_file():
            try:
                spawn_spots = len((json.loads(sp_path.read_text(encoding='utf-8')) or {}).get('spots') or [])
            except ValueError:
                blockers.append(f'corrupt_spawn_memory:{spawn_ref}')
        else:
            warnings.append(f'spawn_memory_will_initialize:{spawn_ref}')

    if check_runtime_bins is None:
        check_runtime_bins = (os.name != 'nt')
    if check_runtime_bins:
        cli = Path(os.environ.get('AGENT_WOW_CLI', DEFAULT_CLI))
        bridge_cfg = Path(os.environ.get('AGENT_WOW_BRIDGE_DIR', DEFAULT_BRIDGE)) / 'config.yaml'
        mmaps = Path(os.environ.get('AGENT_WOW_MMAPS', DEFAULT_MMAPS))
        res_nav = Path(os.environ.get('AGENT_WOW_RESIDENT_NAV', str(CACHE / 'region_nav_resident')))
        fb_nav = Path(os.environ.get('AGENT_WOW_NAV', str(CACHE / 'region_nav_review_candidate')))
        if not cli.is_file():
            blockers.append(f'missing_cli:{cli}')
        if not bridge_cfg.is_file():
            blockers.append(f'missing_bridge_config:{bridge_cfg}')
        if not mmaps.is_dir():
            blockers.append(f'missing_mmaps:{mmaps}')
        if not res_nav.is_file() and not fb_nav.is_file():
            blockers.append('missing_nav_binary')
        elif not res_nav.is_file():
            warnings.append('resident_nav_missing_using_fallback')

    if check_locks and os.name != 'nt':
        if is_flock_held(WORKER_LOCK_PATH):
            blockers.append('worker_lock_held')

    procs = ps_fn()
    if procs:
        blockers.append(f"active_game_processes:{[p['pid'] for p in procs]}")

    db = db_fn(guid)
    min_hp = int(spec.get('min_start_health', 1))
    min_dur = float(min_durability if min_durability is not None else spec.get('min_durability_ratio', 0.30))
    if db.get('online'):
        blockers.append('db_online')
    if int(db.get('flags') or 0) & ~0x20:  # allow PLAYER_FLAGS_RESTING (0x20) at camp/inn anchors
        blockers.append(f"db_flags_nonzero:{db.get('flags')}")
    lv = int(db.get('level', 0))
    if stop_lv and lv >= stop_lv:
        blockers.append(f'already_at_or_above_stop_level:{lv}>={stop_lv}')
    elif start_lv and lv < start_lv:
        blockers.append(f'below_start_level:{lv}<{start_lv}')
    if int(db.get('health', 0)) < min_hp:
        blockers.append(f"health_below_min:{db.get('health')}<{min_hp}")
    if float(db.get('durability_ratio', 0.0)) < min_dur:
        blockers.append(f"durability_below_min:{db.get('durability_ratio'):.2f}<{min_dur:.2f}")
    anchor_dist = None
    if anchor is not None and db.get('position') is not None:
        anchor_dist = round(math.dist(db['position'][:3], anchor[:3]), 4)
        if anchor_dist > max_anchor_dist:
            blockers.append(f'outside_login_anchor:{anchor_dist}yd>{max_anchor_dist}yd')

    return {
        'ready': len(blockers) == 0,
        'checked_at': round(time.time(), 3),
        'plan': str(plan),
        'stage_id': eff_stage_id,
        'char_guid': guid,
        'level_band': [start_lv, stop_lv],
        'anchor_distance': anchor_dist,
        'spawn_memory_spots': spawn_spots,
        'blockers': blockers,
        'warnings': warnings,
        'db': db,
        'active_processes': procs,
    }


def default_launch_segment(
    plan_path,
    run_id,
    *,
    char_guid,
    stage_id=None,
    start_level=None,
    stop_level=None,
    field_seconds=None,
    max_kills=None,
    spawn_memory_file=None,
    no_bounds_expansion=False,
    expand_all_bounds=False,
    bounds_expansion_dry_seconds=None,
):
    """Invoke the fixed reusable entry scripts/leveling_rectangle.py start."""
    cmd = [
        sys.executable, '-B', str(ROOT / 'scripts/leveling_rectangle.py'),
        'start', str(plan_path), str(run_id),
        '--char-guid', str(char_guid),
    ]
    if stage_id:
        cmd.extend(['--stage-id', str(stage_id)])
    if start_level is not None:
        cmd.extend(['--start-level', str(int(start_level))])
    if stop_level is not None:
        cmd.extend(['--stop-level', str(int(stop_level))])
    if field_seconds is not None:
        cmd.extend(['--field-seconds', str(int(field_seconds))])
    if max_kills is not None:
        cmd.extend(['--max-kills', str(int(max_kills))])
    if spawn_memory_file is not None:
        cmd.extend(['--spawn-memory-file', str(spawn_memory_file)])
    if no_bounds_expansion:
        cmd.append('--no-bounds-expansion')
    if expand_all_bounds:
        cmd.append('--expand-all-bounds')
    if bounds_expansion_dry_seconds is not None:
        cmd.extend(['--bounds-expansion-dry-seconds', str(float(bounds_expansion_dry_seconds))])
    proc = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True, timeout=45)
    if proc.returncode != 0:
        raise RuntimeError(f'launch failed (rc={proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()}')
    return json.loads(proc.stdout)


class ChainSupervisor:
    """Deterministic multi-segment leveling loop with zero LLM token usage."""

    def __init__(
        self,
        plan_path,
        *,
        char_guid=None,
        stage_id=None,
        start_level=None,
        stop_level=None,
        run_prefix=None,
        max_segments=6,
        field_seconds=None,
        max_kills=None,
        spawn_memory_file=None,
        no_bounds_expansion=False,
        expand_all_bounds=False,
        bounds_expansion_dry_seconds=None,
        stall_seconds=600.0,
        poll_seconds=30.0,
        cooldown_seconds=5.0,
        min_durability=None,
        max_zero_progress=2,
        skip_packet_audit=False,
        state_file=None,
        journal_file=None,
        results_dir=RESULTS,
        launch_fn=default_launch_segment,
        postcheck_fn=run_postcheck,
        db_fn=query_live_db,
        ps_fn=list_active_game_processes,
        pid_alive_fn=is_pid_alive,
        pid_token_fn=pid_start_token,
        signal_fn=os.kill,
        hash_fn=compute_code_hashes,
        read_report_fn=_read_json_safe,
        clock_fn=time.time,
        sleep_fn=time.sleep,
        check_runtime_bins=None,
        check_locks=True,
    ):
        self.plan_path = Path(plan_path)
        if not self.plan_path.is_file() and (ROOT / self.plan_path).is_file():
            self.plan_path = ROOT / self.plan_path
        self.spec = json.loads(self.plan_path.read_text(encoding='utf-8'))
        self.stage_id = stage_id or self.spec.get('stage_id') or self.plan_path.stem
        self.start_level = int(start_level) if start_level is not None else None
        self.stop_level = int(stop_level) if stop_level is not None else None
        self.char_guid = str(char_guid or self.spec.get('char_guid') or '9')
        stamp = time.strftime('%Y%m%d_%H%M%S', time.gmtime(clock_fn()))
        self.run_prefix = run_prefix or f'chain_{self.stage_id}_g{self.char_guid}_{stamp}'
        self.max_segments = max(1, int(max_segments))
        self.field_seconds = field_seconds
        self.max_kills = max_kills
        self.spawn_memory_file = spawn_memory_file
        self.no_bounds_expansion = bool(no_bounds_expansion)
        self.expand_all_bounds = bool(expand_all_bounds)
        self.bounds_expansion_dry_seconds = (
            float(bounds_expansion_dry_seconds) if bounds_expansion_dry_seconds is not None else None
        )
        self.stall_seconds = float(stall_seconds)
        self.poll_seconds = max(0.05, float(poll_seconds))
        self.cooldown_seconds = max(0.0, float(cooldown_seconds))
        self.min_durability = min_durability
        self.max_zero_progress = max(1, int(max_zero_progress))
        self.skip_packet_audit = bool(skip_packet_audit)
        self.results_dir = Path(results_dir)
        self.state_file = Path(state_file) if state_file else chain_state_path(self.char_guid)
        self.journal_file = Path(journal_file) if journal_file else (self.results_dir / f'chain_{self.run_prefix}.jsonl')

        self.launch_fn = launch_fn
        self.postcheck_fn = postcheck_fn
        self.db_fn = db_fn
        self.ps_fn = ps_fn
        self.pid_alive_fn = pid_alive_fn
        self.pid_token_fn = pid_token_fn
        self.signal_fn = signal_fn
        self.hash_fn = hash_fn
        self.read_report_fn = read_report_fn
        self.clock_fn = clock_fn
        self.sleep_fn = sleep_fn
        self.check_runtime_bins = check_runtime_bins
        self.check_locks = check_locks

        self.stop_requested = False
        self.active_worker_pid = None
        self.active_worker_token = None
        self.worker_signal_sent = False

    def request_graceful_stop(self, signum=None):
        self.stop_requested = True
        if self.active_worker_pid is not None and not self.worker_signal_sent:
            if self.pid_alive_fn(self.active_worker_pid, self.active_worker_token):
                try:
                    self.signal_fn(self.active_worker_pid, signal.SIGINT)
                    self.worker_signal_sent = True
                except OSError:
                    pass

    def _save_state(self, state):
        _write_json_atomic(self.state_file, state)

    def _log_event(self, kind, payload):
        _append_jsonl(self.journal_file, {'epoch': round(self.clock_fn(), 3), 'event': kind, **payload})

    def _aggregate_segments(self, segments):
        total_wall = round(sum(float(s.get('wall_s') or 0.0) for s in segments), 2)
        total_field = round(sum(float(s.get('field_s') or 0.0) for s in segments), 2)
        total_kills = sum(int(s.get('kills') or 0) for s in segments)
        total_gray = sum(int(s.get('gray_kills') or 0) for s in segments)
        total_xp = sum(int(s.get('xp_net') or 0) for s in segments)
        total_resumes = sum(int(s.get('resume_count') or 0) for s in segments)
        total_resume_s = round(sum(float(s.get('resume_s') or 0.0) for s in segments), 2)
        return {
            'segments_completed': len(segments),
            'total_wall_s': total_wall,
            'total_field_s': total_field,
            'total_kills': total_kills,
            'total_gray_kills': total_gray,
            'total_xp_net': total_xp,
            'total_resumes': total_resumes,
            'total_resume_s': total_resume_s,
            'overall_wall_xph': round(total_xp * 3600.0 / total_wall, 1) if total_wall > 0 else None,
            'overall_field_xph': round(total_xp * 3600.0 / total_field, 1) if total_field > 0 else None,
        }

    def run(self, *, dry_run=False):
        started_at = self.clock_fn()
        baseline_hashes = self.hash_fn(self.plan_path)
        segments = []
        next_seq = 1
        consecutive_zero = 0

        state = {
            'chain_id': self.run_prefix,
            'supervisor_pid': os.getpid(),
            'supervisor_token': self.pid_token_fn(os.getpid()),
            'plan': str(self.plan_path),
            'stage_id': self.stage_id,
            'char_guid': self.char_guid,
            'started_at': round(started_at, 3),
            'state': 'preflight',
            'reason': None,
            'current_run': None,
            'worker_pid': None,
            'segments': segments,
            'totals': self._aggregate_segments(segments),
        }

        if dry_run:
            pre = preflight_stage(
                self.plan_path,
                char_guid=self.char_guid,
                stage_id=self.stage_id,
                start_level=self.start_level,
                stop_level=self.stop_level,
                min_durability=self.min_durability,
                check_runtime_bins=self.check_runtime_bins,
                check_locks=self.check_locks,
                db_fn=self.db_fn,
                ps_fn=self.ps_fn,
            )
            run_id, _ = allocate_run_id(self.run_prefix, next_seq, results_dir=self.results_dir)
            return {
                **state,
                'state': 'dry_run_ready' if pre['ready'] else 'dry_run_blocked',
                'reason': None if pre['ready'] else '; '.join(pre['blockers']),
                'next_run_id': run_id,
                'preflight': pre,
            }

        self._save_state(state)
        self._log_event('chain_start', {
            'chain_id': self.run_prefix,
            'plan': str(self.plan_path),
            'stage_id': self.stage_id,
            'char_guid': self.char_guid,
            'max_segments': self.max_segments,
        })

        for seg_idx in range(1, self.max_segments + 1):
            if self.stop_requested:
                state.update(state='stopped_by_signal', reason='graceful_stop_before_launch')
                break

            if self.hash_fn(self.plan_path) != baseline_hashes:
                state.update(state='stopped_hash_changed', reason='code_or_stage_modified_on_disk')
                self._log_event('halt', {'state': state['state'], 'reason': state['reason']})
                break

            pre = preflight_stage(
                self.plan_path,
                char_guid=self.char_guid,
                stage_id=self.stage_id,
                start_level=self.start_level,
                stop_level=self.stop_level,
                min_durability=self.min_durability,
                check_runtime_bins=self.check_runtime_bins,
                check_locks=self.check_locks,
                db_fn=self.db_fn,
                ps_fn=self.ps_fn,
            )
            if not pre['ready']:
                state.update(state='stopped_preflight', reason='; '.join(pre['blockers']), preflight=pre)
                self._log_event('halt', {'state': state['state'], 'blockers': pre['blockers']})
                break

            run_id, next_seq = allocate_run_id(self.run_prefix, next_seq, results_dir=self.results_dir)
            launch_kw = {
                'char_guid': self.char_guid,
                'stage_id': self.stage_id,
                'field_seconds': self.field_seconds,
                'max_kills': self.max_kills,
                'spawn_memory_file': self.spawn_memory_file,
            }
            if self.start_level is not None:
                launch_kw['start_level'] = self.start_level
            if self.stop_level is not None:
                launch_kw['stop_level'] = self.stop_level
            if self.no_bounds_expansion:
                launch_kw['no_bounds_expansion'] = True
            if self.expand_all_bounds:
                launch_kw['expand_all_bounds'] = True
            if self.bounds_expansion_dry_seconds is not None:
                launch_kw['bounds_expansion_dry_seconds'] = self.bounds_expansion_dry_seconds
            launch = self.launch_fn(self.plan_path, run_id, **launch_kw)
            worker_pid = int(launch['pid'])
            worker_token = self.pid_token_fn(worker_pid)
            self.active_worker_pid = worker_pid
            self.active_worker_token = worker_token
            self.worker_signal_sent = False

            report_path = self.results_dir / f'trial_{run_id}.json'
            launch_epoch = self.clock_fn()
            last_progress_epoch = launch_epoch
            last_kills = 0
            last_xp_key = (int(pre['db']['level']), int(pre['db']['xp']))
            stall_triggered = False

            state.update(
                state='running_segment',
                reason=None,
                segment_index=seg_idx,
                current_run=run_id,
                worker_pid=worker_pid,
                worker_token=worker_token,
                launch_epoch=round(launch_epoch, 3),
                last_progress_epoch=round(last_progress_epoch, 3),
                live_kills=0,
            )
            self._save_state(state)
            self._log_event('segment_launched', {
                'segment_index': seg_idx,
                'run_id': run_id,
                'worker_pid': worker_pid,
                'db_before': pre['db'],
            })

            pid_reused = False
            while True:
                now = self.clock_fn()
                cur_token = self.pid_token_fn(worker_pid)
                if cur_token is not None and worker_token is not None and cur_token != worker_token:
                    pid_reused = True
                    break
                alive = self.pid_alive_fn(worker_pid, worker_token)
                rep = self.read_report_fn(report_path) if report_path.is_file() else {}
                units = rep.get('units') or []
                cur_kills = sum(1 for u in units if u.get('terminal') == 'dead' or u.get('result') == 'target_dead')
                cur_xp_key = last_xp_key
                if units:
                    after = units[-1].get('after') or {}
                    if after.get('level') is not None and after.get('xp') is not None:
                        cur_xp_key = (int(after['level']), int(after['xp']))
                if cur_kills > last_kills or cur_xp_key > last_xp_key:
                    last_kills = cur_kills
                    last_xp_key = cur_xp_key
                    last_progress_epoch = now
                elif rep.get('field_start') is None:
                    # Do not count entry-walk travel against the field stall watchdog.
                    last_progress_epoch = now

                state.update(
                    observed_at=round(now, 3),
                    live_kills=cur_kills,
                    live_level_xp=list(cur_xp_key),
                    last_progress_epoch=round(last_progress_epoch, 3),
                    stall_signal_sent=stall_triggered,
                )
                self._save_state(state)

                if not alive:
                    break

                if (
                    self.stall_seconds > 0
                    and rep.get('field_start') is not None
                    and not self.worker_signal_sent
                    and (now - last_progress_epoch) >= self.stall_seconds
                ):
                    try:
                        self.signal_fn(worker_pid, signal.SIGINT)
                        self.worker_signal_sent = True
                        stall_triggered = True
                        self._log_event('stall_watchdog_sigint', {
                            'run_id': run_id,
                            'worker_pid': worker_pid,
                            'idle_seconds': round(now - last_progress_epoch, 2),
                        })
                    except OSError:
                        pass

                self.sleep_fn(self.poll_seconds)

            self.active_worker_pid = None
            self.active_worker_token = None

            if pid_reused:
                state.update(state='stopped_fault', reason='worker_pid_reused')
                self._log_event('halt', {'state': state['state'], 'reason': state['reason'], 'run_id': run_id})
                break

            # Wait briefly if the bridge CLI is still finalizing its transport close.
            for _ in range(10):
                if not self.ps_fn():
                    break
                self.sleep_fn(min(1.0, self.poll_seconds))

            post_kw = {
                'plan_path': self.plan_path,
                'char_guid': self.char_guid,
                'offline': False,
                'skip_packets': self.skip_packet_audit,
                'min_durability': self.min_durability,
                'db_fn': self.db_fn,
                'ps_fn': self.ps_fn,
            }
            if self.start_level is not None:
                post_kw['start_level'] = self.start_level
            if self.stop_level is not None:
                post_kw['stop_level'] = self.stop_level
            post = self.postcheck_fn(str(report_path), **post_kw)
            verdict = post['verdict']
            summary = post['summary']
            seg_record = {
                'segment_index': seg_idx,
                'run_id': run_id,
                'decision': verdict['decision'],
                'safe_offline': verdict['safe_offline'],
                'faults': verdict['faults'],
                'warnings': verdict['warnings'],
                'wall_s': summary.get('wall_s'),
                'field_s': summary.get('field_s'),
                'kills': summary.get('kills'),
                'gray_kills': summary.get('gray_kills'),
                'xp_net': summary.get('xp_net'),
                'wall_xph': summary.get('wall_xph'),
                'field_xph': summary.get('field_xph'),
                'min_hp': summary.get('min_hp'),
                'resume_count': summary.get('resume_count', 0),
                'resume_s': summary.get('resume_s', 0.0),
                'stop_reason': summary.get('stop_reason'),
                'stall_triggered': stall_triggered,
                'db_after': post.get('db'),
            }
            segments.append(seg_record)
            state.update(
                current_run=None,
                worker_pid=None,
                worker_token=None,
                segments=segments,
                totals=self._aggregate_segments(segments),
                last_postcheck=verdict,
            )
            self._log_event('segment_finished', seg_record)

            decision = verdict['decision']
            if decision == 'done':
                state.update(state='done', reason='stop_level_reached_and_verified')
                break
            if decision == 'repair_needed':
                state.update(state='stopped_repair_needed', reason='; '.join(verdict['warnings']))
                break
            if decision == 'stopped_by_signal':
                state.update(state='stopped_by_signal', reason='worker_stopped_cleanly_by_signal')
                break
            if decision != 'ready':
                state.update(state='stopped_fault', reason='; '.join(verdict['faults']))
                break
            if self.stop_requested:
                state.update(state='stopped_by_signal', reason='graceful_stop_after_segment')
                break

            if int(summary.get('xp_net') or 0) <= 0 and int(summary.get('kills') or 0) <= 0:
                consecutive_zero += 1
            else:
                consecutive_zero = 0
            if consecutive_zero >= self.max_zero_progress:
                state.update(
                    state='stopped_zero_progress_limit',
                    reason=f'{consecutive_zero} consecutive segments with 0 kills and 0 XP',
                )
                break

            if seg_idx < self.max_segments:
                state.update(state='cooldown', reason=None)
                self._save_state(state)
                if self.cooldown_seconds > 0:
                    self.sleep_fn(self.cooldown_seconds)
            else:
                state.update(state='max_segments_reached', reason=f'completed {self.max_segments} segments safely')

        state['finished_at'] = round(self.clock_fn(), 3)
        state['totals'] = self._aggregate_segments(segments)
        self._save_state(state)
        self._log_event('chain_end', {'state': state['state'], 'reason': state['reason'], 'totals': state['totals']})
        summary_path = self.results_dir / f'chain_{self.run_prefix}_summary.json'
        _write_json_atomic(summary_path, state)
        state['summary_path'] = str(summary_path)
        return state


def inspect_status(char_guid='9', state_file=None):
    path = Path(state_file) if state_file else chain_state_path(char_guid)
    if not path.is_file():
        return {'status': 'no_chain_state', 'state_file': str(path)}
    data = _read_json_safe(path)
    sup_pid = data.get('supervisor_pid')
    sup_tok = data.get('supervisor_token')
    wrk_pid = data.get('worker_pid')
    wrk_tok = data.get('worker_token')
    if os.name != 'nt':
        data['supervisor_alive'] = is_pid_alive(sup_pid, sup_tok) if sup_pid else False
        data['worker_alive'] = is_pid_alive(wrk_pid, wrk_tok) if wrk_pid else False
    return data


def send_stop(char_guid='9', state_file=None):
    if os.name == 'nt':
        raise RuntimeError('stop must be executed inside WoWLab WSL where the supervisor PID runs')
    path = Path(state_file) if state_file else chain_state_path(char_guid)
    if not path.is_file():
        return {'stopped': False, 'reason': 'no_chain_state'}
    data = _read_json_safe(path)
    sup_pid = data.get('supervisor_pid')
    sup_tok = data.get('supervisor_token')
    if sup_pid and is_pid_alive(sup_pid, sup_tok):
        os.kill(int(sup_pid), signal.SIGINT)
        return {'stopped': True, 'signaled_pid': int(sup_pid), 'target': 'supervisor'}
    wrk_pid = data.get('worker_pid')
    wrk_tok = data.get('worker_token')
    if wrk_pid and is_pid_alive(wrk_pid, wrk_tok):
        os.kill(int(wrk_pid), signal.SIGINT)
        return {'stopped': True, 'signaled_pid': int(wrk_pid), 'target': 'worker'}
    return {'stopped': False, 'reason': 'no_live_supervisor_or_worker'}


def _format_preflight(pre):
    lines = [
        f"preflight ready={pre['ready']} stage={pre.get('stage_id')} guid={pre.get('char_guid')} band={pre.get('level_band')}",
        f"db: lv={pre['db']['level']} xp={pre['db']['xp']} hp={pre['db']['health']} online={pre['db']['online']} flags={pre['db']['flags']} dur={pre['db']['durability_ratio']:.2f} anchor_dist={pre.get('anchor_distance')} spots={pre.get('spawn_memory_spots')}",
    ]
    if pre.get('blockers'):
        lines.append('blockers: ' + '; '.join(pre['blockers']))
    if pre.get('warnings'):
        lines.append('warnings: ' + '; '.join(pre['warnings']))
    return '\n'.join(lines)


def _format_status_compact(st):
    if st.get('state') == 'none':
        return f"chain=none guid={st.get('char_guid')}"
    tot = st.get('totals') or {}
    lv_xp = st.get('live_level_xp')
    lv_str = f"lv{lv_xp[0]}:{lv_xp[1]}xp" if isinstance(lv_xp, list) and len(lv_xp) == 2 else 'lv=?'
    res_n = tot.get('total_resumes', 0)
    lines = [
        f"chain={st.get('chain_id')} stage={st.get('stage_id')} state={st.get('state')} reason={st.get('reason')} "
        f"alive(sup/wrk)={st.get('supervisor_alive')}/{st.get('worker_alive')}",
        f"live: seg={st.get('segment_index')} run={st.get('current_run')} kills={st.get('live_kills')} {lv_str} stall={st.get('stall_signal_sent')}",
        f"done: segs={tot.get('segments_completed', 0)} kills={tot.get('total_kills', 0)}(gray={tot.get('total_gray_kills', 0)}) "
        f"xp=+{tot.get('total_xp_net', 0)} resumes={res_n} wall_xph={tot.get('overall_wall_xph')} field_xph={tot.get('overall_field_xph')}",
    ]
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)

    p_pre = sub.add_parser('preflight', help='Read-only preflight check before running a stage')
    p_pre.add_argument('plan', type=Path)
    p_pre.add_argument('--char-guid', default=None)
    p_pre.add_argument('--stage-id', default=None)
    p_pre.add_argument('--start-level', type=int, default=None)
    p_pre.add_argument('--stop-level', type=int, default=None)
    p_pre.add_argument('--min-durability', type=float, default=None)
    p_pre.add_argument('--max-anchor-dist', type=float, default=0.1)
    p_pre.add_argument('--json', action='store_true')

    p_run = sub.add_parser('run', help='Run deterministic multi-segment leveling chain (WoWLab WSL)')
    p_run.add_argument('plan', type=Path)
    p_run.add_argument('--char-guid', default=None)
    p_run.add_argument('--stage-id', default=None)
    p_run.add_argument('--start-level', type=int, default=None)
    p_run.add_argument('--stop-level', type=int, default=None)
    p_run.add_argument('--run-prefix', default=None)
    p_run.add_argument('--max-segments', type=int, default=6)
    p_run.add_argument('--field-seconds', type=int, default=None)
    p_run.add_argument('--max-kills', type=int, default=None)
    p_run.add_argument('--spawn-memory-file', type=Path, default=None)
    p_run.add_argument('--no-bounds-expansion', action='store_true')
    p_run.add_argument('--expand-all-bounds', action='store_true')
    p_run.add_argument('--bounds-expansion-dry-seconds', type=float, default=None)
    p_run.add_argument('--stall-seconds', type=float, default=600.0)
    p_run.add_argument('--poll-seconds', type=float, default=30.0)
    p_run.add_argument('--cooldown-seconds', type=float, default=5.0)
    p_run.add_argument('--min-durability', type=float, default=None)
    p_run.add_argument('--max-zero-progress', type=int, default=2)
    p_run.add_argument('--skip-packet-audit', action='store_true')
    p_run.add_argument('--dry-run', action='store_true', help='Validate preflight and print planned launch without starting any session')
    p_run.add_argument('--json', action='store_true')

    p_st = sub.add_parser('status', help='Inspect chain supervisor state')
    p_st.add_argument('--char-guid', default='9')
    p_st.add_argument('--state-file', type=Path, default=None)
    p_st.add_argument('--compact', action='store_true', help='Print 3-line low-token status summary instead of full JSON')
    p_st.add_argument('--json', action='store_true')

    p_stop = sub.add_parser('stop', help='Send graceful SIGINT to active chain supervisor/worker')
    p_stop.add_argument('--char-guid', default='9')
    p_stop.add_argument('--state-file', type=Path, default=None)

    args = parser.parse_args()

    if args.command == 'preflight':
        res = preflight_stage(
            args.plan,
            char_guid=args.char_guid,
            stage_id=args.stage_id,
            start_level=args.start_level,
            stop_level=args.stop_level,
            min_durability=args.min_durability,
            max_anchor_dist=args.max_anchor_dist,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2) if args.json else _format_preflight(res))
        raise SystemExit(0 if res['ready'] else 1)

    if args.command == 'status':
        res = inspect_status(args.char_guid, args.state_file)
        print(_format_status_compact(res) if args.compact and not args.json else json.dumps(res, ensure_ascii=False, indent=2))
        return

    if args.command == 'stop':
        res = send_stop(args.char_guid, args.state_file)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        raise SystemExit(0 if res.get('stopped') else 1)

    if args.command == 'run':
        if not args.dry_run and (os.name == 'nt' or fcntl is None):
            parser.error('`run` must execute inside WoWLab WSL (use --dry-run on Windows)')
        supervisor = ChainSupervisor(
            args.plan,
            char_guid=args.char_guid,
            stage_id=args.stage_id,
            start_level=args.start_level,
            stop_level=args.stop_level,
            run_prefix=args.run_prefix,
            max_segments=args.max_segments,
            field_seconds=args.field_seconds,
            max_kills=args.max_kills,
            spawn_memory_file=args.spawn_memory_file,
            no_bounds_expansion=args.no_bounds_expansion,
            expand_all_bounds=args.expand_all_bounds,
            bounds_expansion_dry_seconds=args.bounds_expansion_dry_seconds,
            stall_seconds=args.stall_seconds,
            poll_seconds=args.poll_seconds,
            cooldown_seconds=args.cooldown_seconds,
            min_durability=args.min_durability,
            max_zero_progress=args.max_zero_progress,
            skip_packet_audit=args.skip_packet_audit,
        )
        if args.dry_run:
            result = supervisor.run(dry_run=True)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            raise SystemExit(0 if result['state'] == 'dry_run_ready' else 1)

        CACHE.mkdir(parents=True, exist_ok=True)
        lock_file = chain_lock_path(supervisor.char_guid).open('a+')
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps({'state': 'busy', 'reason': f'chain lock held for char_guid={supervisor.char_guid}'}))
            raise SystemExit(2)

        def _on_signal(signum, _frame):
            supervisor.request_graceful_stop(signum)

        prev_int = signal.signal(signal.SIGINT, _on_signal)
        prev_term = signal.signal(signal.SIGTERM, _on_signal)
        try:
            result = supervisor.run(dry_run=False)
        finally:
            signal.signal(signal.SIGINT, prev_int)
            signal.signal(signal.SIGTERM, prev_term)
            lock_file.close()

        print(json.dumps(result, ensure_ascii=False, indent=2))
        raise SystemExit(0 if result['state'] in ('done', 'max_segments_reached', 'stopped_by_signal') else 2 if result['state'] == 'stopped_repair_needed' else 1)


if __name__ == '__main__':
    main()
