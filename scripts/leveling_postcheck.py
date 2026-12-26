"""Deterministic post-run audit, raw-packet proof, independent DB/process check, and chain verdict.

Replaces repetitive manual post-run inspections with one reproducible command:
  python -X utf8 scripts/leveling_postcheck.py <run_id> [--plan data/stages/18_19_barrens_ne.json]
  python3 -B scripts/leveling_postcheck.py <run_id> --offline --json
"""
import argparse
from collections import Counter
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

from agent_wow_run_ledger import summarize_trial_report
from agent_wow_stage_identity import stage_identity_blockers
from agent_wow_worldstate import IncrementalWorld

RESULTS = ROOT / 'results/pure_network'
WIN_PYTHON = os.environ.get('AGENT_WOW_WIN_PYTHON', '/mnt/c/APP/Python/python.exe')
WIN_DB_GATE = r'C:\APP\opencode\project\wow pure network\scripts\agent_wow_db_gate.py'

GAME_PROCESS_PATTERNS = (
    'agent-wow-cli',
    'leveling_rectangle.py _worker',
    'agent_wow_rectangle_worker',
    'netprobe_idle.py _hold',
    'corpse_recovery_run.py',
)

RETRYABLE_FIELD_STOPS = frozenset({
    None,
    '',
    'bounded patrol without a confirmed kill',
    'incoming encounter not eligible for continued combat',
    'recovery_incoming_hp_disadvantage',
    'no executable unused reviewed patrol edge at accepted position',
    'unsafe hold',
    'combat_recovery_retreat',
    'consumables_exhausted',
    'bag_full_economy_return',
})


def resolve_report_path(run_or_path):
    candidate = Path(run_or_path)
    if candidate.is_file():
        return candidate
    if not candidate.is_absolute():
        rel = ROOT / candidate
        if rel.is_file():
            return rel
    by_id = RESULTS / f'trial_{run_or_path}.json'
    if by_id.is_file():
        return by_id
    raise FileNotFoundError(f'trial report not found for {run_or_path!r}')


def resolve_packets_path(run_id, explicit=None):
    if explicit is not None:
        p = Path(explicit)
        return p if p.is_file() else (ROOT / p if (ROOT / p).is_file() else None)
    for suffix in ('.packets.json', '.checkpoint.packets.json'):
        p = RESULTS / f'agent_wow_bridge_{run_id}{suffix}'
        if p.is_file():
            return p
    return None


def resolve_plan_path(report, explicit=None):
    if explicit is not None:
        p = Path(explicit)
        return p if p.is_file() else (ROOT / p if (ROOT / p).is_file() else None)
    plan_ref = (report.get('trial_config') or {}).get('plan')
    if not plan_ref:
        return None
    p = Path(plan_ref)
    if p.is_file():
        return p
    rel = ROOT / p
    return rel if rel.is_file() else None


def audit_packets(packets_path, *, stop_level=None, char_guid=None):
    """Replay raw capture packets once in bounded chunks and extract hard protocol proofs."""
    path = Path(packets_path)
    capture = json.loads(path.read_text(encoding='utf-8'))
    packets = capture.get('packets') or []
    self_guid = str(char_guid or capture.get('self_guid') or '9')
    world = IncrementalWorld(capture['session_id'], self_guid)
    state = {'event_log': [], 'errors': [], 'packets': 0}
    chunk_size = 2048
    for idx in range(0, len(packets), chunk_size):
        state = world.apply(packets[idx:idx + chunk_size])

    types = {}
    entries = {}
    seen_alive = set()
    hp0_targets = set()
    hp0_transitions = set()
    hp0_entry_counts = Counter()

    min_hp = None
    min_level = None
    max_level = None
    first_stop_level_seq = None
    post_stop_attacks = []
    player_zero_hp_seqs = []
    player_ghost_seqs = []

    active_directed = set()
    max_concurrent_attackers = 0
    attacker_entries = Counter()
    loot_items = Counter()

    for ev in state.get('event_log') or []:
        kind = ev.get('kind')
        seq = int(ev.get('sequence') or 0)
        if kind in (0, 2, 3):
            guid = str(ev.get('guid') or '')
            if kind in (2, 3):
                types[guid] = ev.get('type_id')
            fields = ev.get('fields') or {}
            if '3' in fields:
                entries[guid] = int(fields['3'])
            if guid == self_guid:
                if '24' in fields:
                    hp = int(fields['24'])
                    min_hp = hp if min_hp is None else min(min_hp, hp)
                    if hp <= 0:
                        player_zero_hp_seqs.append(seq)
                if '54' in fields:
                    lv = int(fields['54'])
                    min_level = lv if min_level is None else min(min_level, lv)
                    max_level = lv if max_level is None else max(max_level, lv)
                    if stop_level is not None and first_stop_level_seq is None and lv >= int(stop_level):
                        first_stop_level_seq = seq
                if '150' in fields and (int(fields['150']) & 0x10):
                    player_ghost_seqs.append(seq)
            elif types.get(guid) == 3 and '24' in fields:
                hp = int(fields['24'])
                if hp > 0:
                    seen_alive.add(guid)
                elif hp == 0:
                    if guid not in hp0_targets:
                        hp0_targets.add(guid)
                        if guid in entries:
                            hp0_entry_counts[entries[guid]] += 1
                    if guid in seen_alive:
                        hp0_transitions.add(guid)
                    active_directed.discard(guid)
        elif kind == 4:
            for guid in ev.get('guids') or []:
                active_directed.discard(str(guid))
        elif kind == 'attack_start':
            atk = ev.get('attack') or {}
            attacker = str(atk.get('attacker_guid') or '')
            target = str(atk.get('target_guid') or '')
            if attacker == self_guid and first_stop_level_seq is not None and seq >= first_stop_level_seq:
                post_stop_attacks.append({'sequence': seq, 'target_guid': target})
            if target == self_guid and attacker and attacker != self_guid:
                active_directed.add(attacker)
                if len(active_directed) > max_concurrent_attackers:
                    max_concurrent_attackers = len(active_directed)
                attacker_entries[entries.get(attacker, attacker)] += 1
        elif kind == 'attack_stop':
            atk = ev.get('attack') or {}
            attacker = str(atk.get('attacker_guid') or '')
            target = str(atk.get('target_guid') or '')
            if target == self_guid or not target:
                active_directed.discard(attacker)
        elif kind == 'loot' and ev.get('opcode') == 0x166:
            push = ev.get('loot') or {}
            entry = push.get('entry')
            if entry:
                loot_items[int(entry)] += int(push.get('count') or 1)

    last_seq = int(packets[-1]['sequence']) if packets else 0
    return {
        'packets_path': str(path),
        'session_id': capture.get('session_id'),
        'self_guid': self_guid,
        'packet_count': len(packets),
        'last_sequence': last_seq,
        'capture_complete': bool(capture.get('capture_complete')),
        'decode_errors': len(state.get('errors') or []),
        'distinct_hp0_targets': len(hp0_targets),
        'distinct_hp0_transitions': len(hp0_transitions),
        'hp0_entries': {str(k): v for k, v in hp0_entry_counts.most_common()},
        'min_captured_health': min_hp,
        'player_zero_hp_sequences': player_zero_hp_seqs,
        'player_ghost_sequences': player_ghost_seqs,
        'min_captured_level': min_level,
        'max_captured_level': max_level,
        'stop_level': int(stop_level) if stop_level is not None else None,
        'first_stop_level_sequence': first_stop_level_seq,
        'post_stop_level_attack_starts': post_stop_attacks,
        'max_concurrent_directed_attackers': max_concurrent_attackers,
        'directed_attacker_entries': {str(k): v for k, v in attacker_entries.most_common()},
        'loot_items': {str(k): v for k, v in loot_items.most_common()},
    }


def _kill_records(report):
    out = []
    for idx, u in enumerate(report.get('units') or []):
        if u.get('terminal') != 'dead' and u.get('result') != 'target_dead':
            continue
        t_start = u.get('started_at')
        t_end = u.get('finished_at')
        if t_end is None and t_start is not None and u.get('duration') is not None:
            t_end = float(t_start) + float(u['duration'])
        out.append({
            'unit_index': idx,
            'guid': u.get('guid'),
            'started_at': float(t_start) if t_start is not None else None,
            'finished_at': float(t_end) if t_end is not None else None,
            'duration': float(u.get('duration') or 0.0),
        })
    return out


def attribute_long_gaps(report, threshold_seconds=120.0):
    """Explain every adjacent inter-kill gap >= threshold_seconds using report events."""
    kills = _kill_records(report)
    if len(kills) < 2:
        return []

    pauses = report.get('pauses') or []
    rejections = report.get('dispatch_rejections') or []
    rec_decisions = report.get('recovery_incoming_decisions') or []
    moves = report.get('moves') or []
    contacts = report.get('contact_attempts') or []
    patrols = report.get('patrol_attempts') or []
    resumes = report.get('session_resumes') or []

    def _cursor_range(t0, t1):
        cursors = [int(m['cursor']) for m in moves if m.get('epoch') is not None and t0 <= float(m['epoch']) <= t1 and m.get('cursor') is not None]
        return (min(cursors), max(cursors)) if cursors else (None, None)

    attributed = []
    for i in range(len(kills) - 1):
        a, b = kills[i], kills[i + 1]
        if a['finished_at'] is None or b['finished_at'] is None:
            continue
        gap = round(b['finished_at'] - a['finished_at'], 2)
        if gap < threshold_seconds:
            continue
        t0, t1 = a['finished_at'], b['finished_at']
        c0, c1 = _cursor_range(t0, t1)

        in_pauses = Counter(p.get('reason') for p in pauses if p.get('epoch') is not None and t0 <= float(p['epoch']) <= t1)
        in_rej = Counter(r.get('outcome') for r in rejections if r.get('epoch') is not None and t0 <= float(r['epoch']) <= t1)
        in_rec = Counter(r.get('reason') or r.get('decision') for r in rec_decisions if r.get('epoch') is not None and t0 <= float(r['epoch']) <= t1)
        in_moves = Counter(m.get('phase') for m in moves if m.get('epoch') is not None and t0 <= float(m['epoch']) <= t1)
        in_resumes = Counter(
            f"{r.get('status')}:{r.get('reason')}"
            for r in resumes
            if r.get('epoch') is not None and t0 <= float(r['epoch']) <= t1
        )

        in_contacts = Counter()
        in_patrols = Counter()
        if c0 is not None and c1 is not None:
            for c in contacts:
                cur = c.get('cursor')
                if cur is not None and c0 <= int(cur) <= c1 and c.get('branch') != 'ready':
                    in_contacts[c.get('branch')] += 1
            for p in patrols:
                cur = p.get('cursor')
                if cur is not None and c0 <= int(cur) <= c1:
                    in_patrols[p.get('status')] += 1

        attributed.append({
            'from_kill': i + 1,
            'to_kill': i + 2,
            'gap_seconds': gap,
            'from_epoch': round(t0, 2),
            'to_epoch': round(t1, 2),
            'next_fight_seconds': round(b['duration'], 2),
            'move_chunks': dict(in_moves),
            'pauses': dict(in_pauses),
            'contact_stops': dict(in_contacts),
            'patrol_statuses': dict(in_patrols),
            'dispatch_rejections': dict(in_rej),
            'recovery_decisions': dict(in_rec),
            'session_resumes': dict(in_resumes),
        })
    return attributed


def summarize_diagnostics(report, *, long_gap_seconds=120.0):
    """Build compact failure/efficiency diagnostics without dumping raw multi-MB arrays."""
    summary = summarize_trial_report(report)
    contacts = Counter(c.get('branch') for c in (report.get('contact_attempts') or []))
    patrols = Counter(p.get('status') for p in (report.get('patrol_attempts') or []))
    pauses = Counter(p.get('reason') for p in (report.get('pauses') or []))
    rejections = Counter(r.get('outcome') for r in (report.get('dispatch_rejections') or []))
    stale = Counter(u['result'] for u in report.get('units', []) if u.get('result') in
                    ('dispatch_contact_stale_precheck', 'dispatch_contact_stale_postcheck'))
    stale['earlier_contact_age_exceeds_500ms'] = sum(
        (u.get('precondition_detail') or {}).get('reason') == 'contact_age_exceeds_500ms'
        for u in report.get('units', []))
    rec_decisions = Counter(
        f"{r.get('decision')}:{r.get('reason')}"
        for r in (report.get('recovery_incoming_decisions') or [])
    )

    wc_raw = (report.get('warrior_combat') or {}).get('stats') or {}
    dispatches = wc_raw.get('dispatches') or {}
    go_hits = wc_raw.get('go_hits') or {}
    go_misses = wc_raw.get('go_misses') or {}
    cast_failed = wc_raw.get('cast_failed') or {}
    spell_ids = sorted(set(dispatches) | set(go_hits) | set(go_misses) | set(cast_failed))
    spell_health = {}
    for sid in spell_ids:
        d_n = int(dispatches.get(sid, 0))
        h_n = int(go_hits.get(sid, 0))
        m_n = int(go_misses.get(sid, 0))
        f_n = int(cast_failed.get(sid, 0))
        spell_health[str(sid)] = {
            'dispatches': d_n,
            'go_hits': h_n,
            'go_misses': m_n,
            'cast_failed': f_n,
            'hit_rate': round(h_n / d_n, 3) if d_n > 0 else None,
        }

    long_gaps = attribute_long_gaps(report, threshold_seconds=long_gap_seconds)

    hints = []
    if summary.get('overhead_ratio') is not None and summary['overhead_ratio'] > 0.30 and (summary.get('field_s') or 0) < 900:
        hints.append(f"overhead_ratio={summary['overhead_ratio']:.1%}: consider longer field_seconds (>=1440s) to amortize fixed travel+safe65")
    if (summary.get('gray_kills') or 0) > 0:
        hints.append(f"gray_kills={summary['gray_kills']}: enable skip_gray_mobs to eliminate zero-XP fights")
    if any(g['gap_seconds'] > 180 for g in long_gaps):
        hints.append(f"{sum(1 for g in long_gaps if g['gap_seconds'] > 180)} inter-kill gap(s) > 180s require review (docs/246 threshold)")
    if sum(stale.values()) >= 3:
        hints.append('frequent stale contact at dispatch: inspect guard latency or moving-target reapproach')
    for sid, st in spell_health.items():
        if st['dispatches'] >= 10 and st['cast_failed'] > st['dispatches'] * 0.45:
            hints.append(f"spell {sid} cast_failed={st['cast_failed']}/{st['dispatches']}: check rage/cooldown gating")

    bexp_raw = report.get('bounds_expansion') or {}
    bexp_events = [
        {
            'tier': ev.get('tier'),
            'zone_id': ev.get('zone_id'),
            'reason': ev.get('reason'),
            'dry_seconds': ev.get('dry_seconds'),
            'dry_search_steps': ev.get('dry_search_steps'),
            'visible_in_zone_count': ev.get('visible_in_zone_count'),
            'active_spots': ev.get('active_spots'),
            'seeded_spawns': ev.get('seeded_spawns'),
        }
        for ev in (bexp_raw.get('events') or [])
    ]

    return {
        'summary': summary,
        'contact_branches': dict(contacts.most_common(10)),
        'patrol_statuses': dict(patrols.most_common(10)),
        'pause_reasons': dict(pauses.most_common(10)),
        'dispatch_rejection_outcomes': dict(rejections.most_common(10)),
        'stale_unit_outcomes': dict(stale),
        'recovery_incoming_decisions': dict(rec_decisions.most_common(10)),
        'escape_compactions': len(report.get('escape_compactions') or []),
        'combat_handoffs': len(report.get('combat_handoffs') or []),
        'session_resumes': list(report.get('session_resumes') or []),
        'bounds_expansion': {
            'enabled': bool((report.get('trial_config') or {}).get('bounds_expansion')),
            'events': bexp_events,
            'active_rects': len(bexp_raw.get('active_rects') or []),
        },
        'movement_stop': report.get('movement_stop'),
        'last_contact_stop': report.get('last_contact_stop'),
        'last_path_blockers': (report.get('last_path_blockers') or [])[:5],
        'warrior_spells': spell_health,
        'long_gaps': long_gaps,
        'hints': hints,
    }


def _wsl_db_gate_envs(base_env=None):
    """Build candidate environments for invoking Windows python.exe from WSL.

    When leveling_chain.py is detached inside WSL after its launching wsl.exe
    exits, the inherited WSL_INTEROP socket (/run/WSL/<pid>_interop) can be
    stale and cause `UtilAcceptVsock:251: accept4 failed 110`. Dropping the
    stale socket (and trying live /run/WSL/*_interop fallbacks) prevents a
    transient interop miss from killing a healthy long-running chain.
    """
    env = dict(os.environ if base_env is None else base_env)
    candidates = []
    current = env.get('WSL_INTEROP')
    if current and os.path.exists(current):
        candidates.append(env)
    stripped = {k: v for k, v in env.items() if k != 'WSL_INTEROP'}
    if stripped not in candidates:
        candidates.append(stripped)
    run_wsl = Path('/run/WSL')
    if run_wsl.is_dir():
        for sock in sorted(run_wsl.glob('*_interop')):
            if sock.exists() and str(sock) != current:
                alt = dict(stripped, WSL_INTEROP=str(sock))
                if alt not in candidates:
                    candidates.append(alt)
    return candidates


def query_live_db(char_guid='9', *, timeout=20, retries=3):
    """Independent read-only MySQL character state query (works from both Windows and WSL)."""
    if os.name == 'nt':
        from agent_wow_db_gate import query_character_state
        return query_character_state(char_guid, timeout=timeout)
    cmd = [WIN_PYTHON, '-B', WIN_DB_GATE, '--char-guid', str(char_guid)]
    env_candidates = _wsl_db_gate_envs()
    last_exc = None
    attempts = max(1, int(retries))
    for attempt in range(attempts):
        env = env_candidates[min(attempt, len(env_candidates) - 1)]
        try:
            out = subprocess.check_output(
                cmd,
                cwd=str(ROOT),
                env=env,
                text=True,
                timeout=timeout,
            )
            return json.loads(out)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
            last_exc = exc
            if attempt + 1 < attempts:
                time.sleep(0.5 * (attempt + 1))
    raise last_exc


def list_active_game_processes(*, timeout=15):
    """Return lingering game CLI or worker processes in WoWLab."""
    if os.name == 'nt':
        cmd = ['wsl.exe', '-d', 'WoWLab', '-u', 'wowlab', '--', 'ps', '-eo', 'pid,args']
    else:
        cmd = ['ps', '-eo', 'pid,args']
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=True)
    out = proc.stdout
    my_pid = os.getpid()
    active = []
    for line in out.splitlines()[1:]:
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split(None, 1)
        if len(parts) < 2 or not parts[0].isdigit():
            continue
        pid = int(parts[0])
        args = parts[1]
        if os.name != 'nt' and pid == my_pid:
            continue
        if any(pat in args for pat in GAME_PROCESS_PATTERNS):
            active.append({'pid': pid, 'args': args})
    return active


def evaluate_postcheck(
    report,
    *,
    spec=None,
    packet_audit=None,
    db=None,
    active_processes=None,
    min_durability=None,
    max_anchor_dist=0.5,
    expected_run_id=None,
    expected_char_guid=None,
    start_level=None,
    stop_level=None,
):
    """Pure deterministic safety & continuation verdict for a finished run."""
    faults = []
    warnings = []
    summary = summarize_trial_report(report)
    tc = report.get('trial_config') or {}

    run_id = report.get('run') or report.get('run_id')
    char_guid = str(report.get('char_guid') or tc.get('char_guid') or '9')
    if expected_run_id is not None and run_id != expected_run_id:
        faults.append(f'run_id_mismatch:{run_id}!={expected_run_id}')
    if expected_char_guid is not None and char_guid != str(expected_char_guid):
        faults.append(f'char_guid_mismatch:{char_guid}!={expected_char_guid}')

    start_lv = int(start_level if start_level is not None else (tc.get('start_level') or (spec or {}).get('start_level') or 0))
    stop_lv = int(stop_level if stop_level is not None else (tc.get('stop_level') or (spec or {}).get('stop_level') or 0))
    min_hp = int((spec or {}).get('min_start_health', 1))
    min_dur = float(
        min_durability if min_durability is not None
        else (spec or {}).get('min_durability_ratio', 0.30)
    )
    anchor = None
    if spec:
        if spec.get('settle_at_survey_goal') and report.get('settled_at'):
            anchor = (spec.get('base') or {}).get('goal') or spec.get('goal')
        else:
            anchor = (spec.get('base') or {}).get('login_anchor') or spec.get('login_anchor')

    if report.get('error'):
        faults.append(f"worker_error:{report['error']}")
    if report.get('return_error'):
        faults.append(f"return_error:{report['return_error']}")
    if not report.get('safe65') and not report.get('settled_at'):
        faults.append('safe65_not_confirmed')

    ending = report.get('session_ending') or {}
    if ending.get('closed_after') != 'logout' or ending.get('transport_closed') is not True:
        faults.append(
            f"logout_unconfirmed:closed_after={ending.get('closed_after')},transport_closed={ending.get('transport_closed')}"
        )

    if (summary.get('deaths') or 0) > 0:
        faults.append('death_reported')
    if summary.get('min_hp') is not None and summary['min_hp'] <= 0:
        faults.append('min_hp_zero_in_report')

    if packet_audit is not None:
        if packet_audit.get('decode_errors', 0) > 0:
            faults.append(f"packet_decode_errors:{packet_audit['decode_errors']}")
        if packet_audit.get('player_zero_hp_sequences'):
            faults.append(f"packet_player_zero_hp:{packet_audit['player_zero_hp_sequences'][:3]}")
        if packet_audit.get('player_ghost_sequences'):
            faults.append(f"packet_player_ghost:{packet_audit['player_ghost_sequences'][:3]}")
        if packet_audit.get('post_stop_level_attack_starts'):
            faults.append(f"post_stop_level_attack_start:{len(packet_audit['post_stop_level_attack_starts'])}")
        reported_kills = int(summary.get('kills') or 0)
        hp0_distinct = int(packet_audit.get('distinct_hp0_targets') or 0)
        if hp0_distinct != reported_kills:
            msg = f'kill_count_vs_packet_hp0_diff:reported={reported_kills},hp0={hp0_distinct},complete={packet_audit.get("capture_complete")}'
            if packet_audit.get('capture_complete'):
                faults.append(msg)
            else:
                warnings.append(msg)
        if not packet_audit.get('capture_complete'):
            warnings.append('packet_capture_incomplete_boundary')

    if active_processes is not None and len(active_processes) > 0:
        faults.append(f"lingering_game_processes:{[p['pid'] for p in active_processes]}")

    db_level = None
    db_durability = None
    anchor_distance = None
    if db is not None:
        if str(db.get('char_guid')) != char_guid:
            faults.append(f"db_character_guid_mismatch:{db.get('char_guid')}!={char_guid}")
        faults.extend(stage_identity_blockers(spec or {}, db))
        finished = report.get('finished')
        if not finished or float(db['epoch']) < float(finished):
            faults.append(f"db_stale:db_epoch={db.get('epoch')}<finished={finished}")
        if db.get('online'):
            faults.append('db_still_online')
        if int(db.get('flags') or 0) & ~0x20:  # allow PLAYER_FLAGS_RESTING (0x20) at camp/inn anchors
            faults.append(f"db_nonzero_flags:{db.get('flags')}")
        if int(db.get('health', 0)) < min_hp:
            faults.append(f"db_health_below_min:{db.get('health')}<{min_hp}")
        if anchor is not None and db.get('position') is not None:
            anchor_distance = round(math.dist(db['position'][:3], anchor[:3]), 4)
            if anchor_distance > max_anchor_dist:
                faults.append(f'db_anchor_mismatch:{anchor_distance}yd>{max_anchor_dist}yd')
        db_level = int(db['level'])
        db_durability = float(db['durability_ratio'])
        if stop_lv and db_level > stop_lv:
            faults.append(f'exceeded_stop_level:{db_level}>{stop_lv}')
        elif start_lv and db_level < start_lv:
            faults.append(f'below_start_level:{db_level}<{start_lv}')

    if faults:
        return {
            'decision': 'stop_fault',
            'safe_offline': not any(f.startswith(('db_character_guid_mismatch', 'db_still_online', 'db_nonzero_flags', 'lingering_game_processes', 'logout_unconfirmed', 'safe65_not_confirmed')) for f in faults),
            'faults': faults,
            'warnings': warnings,
            'anchor_distance': anchor_distance,
        }

    field_stop = report.get('field_stop')
    reached_stop_level = False
    if stop_lv and db_level is not None and db_level == stop_lv:
        reached_stop_level = True
    elif db is None and (field_stop == 'stop_level_reached' or (stop_lv and (summary.get('level_end') or 0) == stop_lv)):
        reached_stop_level = True

    if reached_stop_level:
        if db_durability is not None and db_durability < min_dur:
            warnings.append(f'repair_recommended_after_stage:durability={db_durability:.2f}<{min_dur:.2f}')
        return {
            'decision': 'done',
            'safe_offline': True,
            'faults': [],
            'warnings': warnings,
            'anchor_distance': anchor_distance,
        }

    if db_durability is not None and db_durability < min_dur:
        return {
            'decision': 'repair_needed',
            'safe_offline': True,
            'faults': [],
            'warnings': warnings + [f'durability_below_gate:{db_durability:.2f}<{min_dur:.2f}'],
            'anchor_distance': anchor_distance,
        }

    if isinstance(field_stop, str) and field_stop.startswith('graceful_stop_signal'):
        return {
            'decision': 'stopped_by_signal',
            'safe_offline': True,
            'faults': [],
            'warnings': warnings + [f'stopped_cleanly_by:{field_stop}'],
            'anchor_distance': anchor_distance,
        }

    if (spec or {}).get('survey_only') and field_stop == 'survey terminal':
        return {
            'decision': 'done' if ((spec or {}).get('settle_at_survey_goal') and report.get('settled_at')) else 'ready',
            'safe_offline': True,
            'faults': [],
            'warnings': warnings,
            'anchor_distance': anchor_distance,
        }

    jadefire_response = report.get('jadefire_three_response') or {}
    jadefire_terminal = (
        (spec or {}).get('stage_id') == '54_56_felwood_jadefire_run'
        and jadefire_response.get('profile') in ((spec or {}).get('jadefire_three_response') or {}).get('profiles', [])
        and jadefire_response.get('status') == field_stop
        and field_stop in ('three_killed', 'profile_retreat', 'retreat_hp_floor', 'never_confirmed_full_pack')
    )
    if field_stop not in RETRYABLE_FIELD_STOPS and not jadefire_terminal:
        return {
            'decision': 'stop_fault',
            'safe_offline': True,
            'faults': [f'unclassified_field_stop:{field_stop}'],
            'warnings': warnings,
            'anchor_distance': anchor_distance,
        }

    return {
        'decision': 'ready',
        'safe_offline': True,
        'faults': [],
        'warnings': warnings,
        'anchor_distance': anchor_distance,
    }


def run_postcheck(
    run_or_report,
    *,
    plan_path=None,
    packets_path=None,
    char_guid=None,
    offline=False,
    skip_packets=False,
    min_durability=None,
    max_anchor_dist=0.5,
    long_gap_seconds=120.0,
    start_level=None,
    stop_level=None,
    db_fn=query_live_db,
    ps_fn=list_active_game_processes,
):
    report_path = resolve_report_path(run_or_report)
    report = json.loads(report_path.read_text(encoding='utf-8'))
    run_id = report.get('run') or report.get('run_id') or report_path.stem.removeprefix('trial_')
    guid = str(char_guid or report.get('char_guid') or (report.get('trial_config') or {}).get('char_guid') or '9')

    resolved_plan = resolve_plan_path(report, plan_path)
    spec = json.loads(resolved_plan.read_text(encoding='utf-8')) if resolved_plan else None
    tc = report.get('trial_config') or {}
    stop_lv = stop_level if stop_level is not None else (tc.get('stop_level') or (spec or {}).get('stop_level'))

    packet_audit = None
    if not skip_packets:
        resolved_packets = resolve_packets_path(run_id, packets_path)
        if resolved_packets is not None:
            packet_audit = audit_packets(resolved_packets, stop_level=stop_lv, char_guid=guid)

    db = None
    procs = None
    if not offline:
        db = db_fn(guid)
        procs = ps_fn()

    verdict = evaluate_postcheck(
        report,
        spec=spec,
        packet_audit=packet_audit,
        db=db,
        active_processes=procs,
        min_durability=min_durability,
        max_anchor_dist=max_anchor_dist,
        expected_run_id=run_id,
        expected_char_guid=guid,
        start_level=start_level,
        stop_level=stop_level,
    )
    diagnostics = summarize_diagnostics(report, long_gap_seconds=long_gap_seconds)

    return {
        'checked_at': round(time.time(), 3),
        'run_id': run_id,
        'char_guid': guid,
        'report_path': str(report_path),
        'plan_path': str(resolved_plan) if resolved_plan else None,
        'offline_mode': bool(offline),
        'verdict': verdict,
        'summary': diagnostics['summary'],
        'packet_audit': packet_audit,
        'db': db,
        'active_processes': procs,
        'diagnostics': {k: v for k, v in diagnostics.items() if k != 'summary'},
    }


def format_human(result):
    v = result['verdict']
    s = result['summary']
    lines = [
        f"run={result['run_id']} guid={result['char_guid']} stage={s.get('stage_id')} decision={v['decision']} safe_offline={v['safe_offline']}",
        f"time: wall={s.get('wall_s')}s field={s.get('field_s')}s entry={s.get('entry_s')}s exit+65={s.get('exit_safe65_s')}s overhead={s.get('overhead_ratio')}",
        f"progress: lv {s.get('level_start')}->{s.get('level_end')} kills={s.get('kills')}(eff={s.get('effective_kills')},gray={s.get('gray_kills')}) xp=+{s.get('xp_net')} wall_xph={s.get('wall_xph')} field_xph={s.get('field_xph')}",
        f"safety: min_hp={s.get('min_hp')} deaths={s.get('deaths')} safe65={s.get('safe65')} stop={s.get('stop_reason')} gaps(p50/p90/max)={s.get('median_interkill_s')}/{s.get('p90_interkill_s')}/{s.get('max_interkill_s')}s",
    ]
    pa = result.get('packet_audit')
    if pa:
        lines.append(
            f"packets: n={pa['packet_count']} complete={pa['capture_complete']} hp0_distinct={pa['distinct_hp0_targets']} "
            f"min_hp={pa['min_captured_health']} first_stop_lv_seq={pa['first_stop_level_sequence']} "
            f"post_stop_attacks={len(pa['post_stop_level_attack_starts'])} decode_err={pa['decode_errors']}"
        )
    db = result.get('db')
    if db:
        lines.append(
            f"db: lv={db['level']} xp={db['xp']} hp={db['health']} online={db['online']} flags={db['flags']} "
            f"dur={db['durability_ratio']:.2f} anchor_dist={v.get('anchor_distance')} procs={len(result.get('active_processes') or [])}"
        )
    if v['faults']:
        lines.append('faults: ' + '; '.join(v['faults']))
    if v['warnings']:
        lines.append('warnings: ' + '; '.join(v['warnings']))
    hints = (result.get('diagnostics') or {}).get('hints') or []
    if hints:
        lines.append('hints: ' + ' | '.join(hints))
    return '\n'.join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('run', help='Run ID (e.g. level19_ne_longstay_20261126_r15) or path to trial_*.json')
    parser.add_argument('--plan', type=Path, default=None, help='Stage/plan JSON path (auto-detected from report if omitted)')
    parser.add_argument('--packets', type=Path, default=None, help='Raw packets JSON path (auto-detected if omitted)')
    parser.add_argument('--char-guid', default=None, help='Expected character GUID')
    parser.add_argument('--offline', action='store_true', help='Skip live DB and process queries (report + packet audit only)')
    parser.add_argument('--skip-packets', action='store_true', help='Skip raw packet replay audit')
    parser.add_argument('--min-durability', type=float, default=None, help='Override minimum durability ratio gate')
    parser.add_argument('--max-anchor-dist', type=float, default=0.5, help='Maximum yards allowed from login_anchor (default 0.5)')
    parser.add_argument('--long-gap-seconds', type=float, default=120.0, help='Attribute inter-kill gaps >= this threshold (default 120s)')
    parser.add_argument('--write', action='store_true', help='Write structured JSON to results/pure_network/postcheck_<run_id>.json')
    parser.add_argument('--json', action='store_true', help='Print JSON output instead of compact text')
    args = parser.parse_args()

    result = run_postcheck(
        args.run,
        plan_path=args.plan,
        packets_path=args.packets,
        char_guid=args.char_guid,
        offline=args.offline,
        skip_packets=args.skip_packets,
        min_durability=args.min_durability,
        max_anchor_dist=args.max_anchor_dist,
        long_gap_seconds=args.long_gap_seconds,
    )
    if args.write:
        out_path = RESULTS / f"postcheck_{result['run_id']}.json"
        tmp = out_path.with_suffix('.tmp')
        tmp.write_text(json.dumps(result, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        tmp.replace(out_path)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(format_human(result))
    decision = result['verdict']['decision']
    raise SystemExit(0 if decision in ('ready', 'done', 'stopped_by_signal') else 2 if decision == 'repair_needed' else 1)


if __name__ == '__main__':
    main()
