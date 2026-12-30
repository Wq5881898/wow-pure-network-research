"""Reusable bounded rectangle grinding/patrol worker over the local realm."""
import base64, fcntl, hashlib, json, math, os, signal, sys, time
from pathlib import Path
if 'scripts' not in sys.path:
    sys.path.insert(0, 'scripts')
import agent_wow_session as session
from agent_wow_worldstate import Reader
from warrior_shout import aura_records
from agent_wow_run_artifacts import validate_run_artifacts
from agent_wow_stale_contact import ContactRecheck, stale_start
from agent_wow_escape_control import _chunks,_chunk_ok
from agent_wow_exit_recovery import finish_session
from agent_wow_combat_control import fight,estimated_position
from agent_wow_attackers import active_attackers, bounded_encounter, directed_attacker_ids
from agent_wow_danger_ledger import load_danger
from agent_wow_cycle_boundary import FAILED_TARGETS
from agent_wow_scene_hold import held
from agent_wow_observed_nav import NavCandidateUnavailable,ObservedNav,PlanningYield
from agent_wow_stage_cache import staged_build
from agent_wow_combat_outcome import CombatOutcome
from agent_wow_rectangle_return import remaining_return_suffix, return_chunks, saved_return_suffix
from agent_wow_rectangle_surface import ProjectionFailures, melee_surface_prefix, surface_prefix
from agent_wow_accepted_escape import (
    SEGMENT_MATCH_TOL,
    accepted_prefix,
    bind_reverse,
)
from agent_wow_movement_progress import commit_accepted_move, movement_progress, submitted_path_points
from agent_wow_direct_escape import build,xyz,shape,surface
from agent_wow_field_guard import assess
from efficiency_session import player_progress
from agent_wow_neighbor_policy import REVIEWED_NEUTRAL_BEASTS, evaluate
from agent_wow_surface_plan import hostile_entries_from_rows, load_world_rows
from agent_wow_run_ledger import record_trial_report
from agent_wow_bow_pull import SHOOT, bow_assist_blockers, bow_declined_before_shot, choose_pull_route, settled_bow_gap, shot_evidence
from agent_wow_liquid import OutdoorLiquidMap, arrival_depth_ok, outdoor_depth, swim_segments
from agent_wow_surface import (
    check_line_of_sight,
    create_default_motion_solver,
    expected_solved_endpoint,
    gravity_enabled_by_env,
    send_solved_follow_path,
    unsafe_ground_transition,
)


def expected_landing_endpoint(chunk, solved_info=None):
    """Return expected landing XYZ: solver predicted landing for fall/surface-snapped segments, else chunk[-1]."""
    return expected_solved_endpoint(xyz(chunk[-1]), solved_info)


from agent_wow_target_loop import (
    FAILURE_BLACKLIST_SECONDS, POSTKILL_DWELL_SECONDS, active_objective_counts, choose_from_scan,
    note_failure, occupied, patrol_objective_scores)
from agent_wow_spawn_patrol import SpawnPatrolMemory, generate_frontier_grid
from agent_wow_town_service import ARROW_ENTRY, arrow_count, load_gray_prices, load_white_trash_prices, loot_corpse_safe, read_coinage, run_town_service
from agent_wow_consumables import (
    ConsumablesController, count_usable_consumables, load_consumables_catalog,
    needs_field_consumables_return, resolve_consumables_config,
)
from agent_wow_mount import (
    dismount_if_mounted, extract_known_spells_from_state, mount_for_corridor,
)
from warrior_combat import (
    DEFAULT_EXECUTE_HP, DEFAULT_EXECUTE_RATIO, WarriorCombat,
    commit_to_kill_allowed, post_kill_low_hp_safe, should_override_low_hp_stop,
)

RUN='rectangle_run'; C=Path('.cache'); R=Path('results/pure_network')
PLAN=Path('data/stages/18_19_barrens_ne.json')
P=json.loads(PLAN.read_text(encoding='utf-8')) if PLAN.is_file() else {}
route=P.get('base') or {}
anchor=(route.get('back') or [[0.0,0.0,0.0]])[-1]

def current_char_guid():
    return str(P.get('char_guid','9'))

def stage_danger_path(spec, char_guid, cache):
    if spec.get('danger_ledger'):
        return Path(spec['danger_ledger'])
    stage = spec.get('stage_id') or '18_19_barrens_ne'
    if str(char_guid) == '9' and stage != '12_13_barrens_farwatch':
        return cache / 'level18_danger_ledger.json'
    return cache / f'leveling_danger_guid{int(char_guid)}_{hashlib.sha256(stage.encode()).hexdigest()[:16]}.json'

AFLAG_DURATION = 0x20
AFLAG_NEGATIVE = 0x80
PERIODIC_DAMAGE_AURA_TYPES = (3, 89)  # SPELL_AURA_PERIODIC_DAMAGE, SPELL_AURA_PERIODIC_DAMAGE_PERCENT


def decode_periodic_damage_log(raw):
    """Decode SMSG_PERIODICAURALOG (0x24e) periodic damage ticks per AC Unit.cpp:6800-6830."""
    try:
        r = Reader(raw)
        target = r.guid()
        caster = r.guid()
        spell = r.u32()
        count = r.u32()
        aura_type = r.u32()
        if aura_type not in PERIODIC_DAMAGE_AURA_TYPES:
            return None
        damage = r.u32()
        overkill = r.u32()
        school = r.u32()
        absorb = r.u32()
        resist = r.u32()
        critical = r.u8()
        return {
            'target': target,
            'caster': caster,
            'spell': spell,
            'count': count,
            'aura_type': aura_type,
            'damage': damage,
            'overkill': overkill,
            'school': school,
            'absorb': absorb,
            'resist': resist,
            'critical': critical,
        }
    except Exception:
        return None


class SelfDotTracker:
    """Incrementally track active negative auras and periodic damage ticks on self from server packets."""

    def __init__(self, self_guid, *, max_short_debuff_ms=45000):
        self.self_guid = str(self_guid)
        self.max_short_debuff_ms = int(max_short_debuff_ms)
        self.cursor = 0
        self.active_auras = {}
        self.periodic_damage_spells = {}
        self.last_periodic_damage_seq = 0

    def update(self, state):
        for event in (state or {}).get('event_log') or ():
            seq = int(event.get('sequence') or 0)
            if seq <= self.cursor:
                continue
            self.cursor = seq
            op = event.get('opcode')
            if op not in (0x495, 0x496, 0x24e):
                continue
            payload_b64 = event.get('payload_base64')
            if not payload_b64:
                continue
            try:
                raw = base64.b64decode(payload_b64, validate=True)
            except Exception:
                continue
            if op in (0x495, 0x496):
                try:
                    target_guid = Reader(raw).guid()
                    rows = aura_records(raw)
                except Exception:
                    continue
                if op == 0x495 and target_guid == self.self_guid:
                    self.active_auras.clear()
                for row in rows:
                    if row.get('guid') != self.self_guid:
                        continue
                    slot = row['slot']
                    if not row.get('spell'):
                        self.active_auras.pop(slot, None)
                    else:
                        self.active_auras[slot] = {
                            'spell': int(row['spell']),
                            'flags': int(row.get('flags') or 0),
                            'max_duration': row.get('max_duration'),
                            'duration': row.get('duration'),
                            'caster': row.get('caster'),
                            'sequence': seq,
                        }
            elif op == 0x24e:
                tick = decode_periodic_damage_log(raw)
                if tick and tick['target'] == self.self_guid and tick['damage'] > 0:
                    self.periodic_damage_spells[int(tick['spell'])] = seq
                    self.last_periodic_damage_seq = seq

    def blocking_debuffs(self):
        out = []
        for slot, aura in sorted(self.active_auras.items()):
            flags = int(aura.get('flags') or 0)
            if not (flags & AFLAG_NEGATIVE):
                continue
            spell = int(aura['spell'])
            dur = aura.get('duration')
            is_periodic = spell in self.periodic_damage_spells
            is_short_timed = bool(flags & AFLAG_DURATION) and isinstance(dur, int) and 0 < dur <= self.max_short_debuff_ms
            if is_periodic or is_short_timed:
                out.append({'slot': slot, 'spell': spell, 'flags': flags, 'duration': dur, 'periodic': is_periodic})
        return out


def confirm_anchor_safe65(
    drain_fn,
    *,
    self_guid,
    level_check=None,
    duration_seconds=65.0,
    poll_interval=2.0,
    settle_budget_seconds=90.0,
    max_short_debuff_ms=45000,
    clock=time.monotonic,
    sleep=time.sleep,
    events_out=None,
):
    """Verify an unbroken `duration_seconds` safe window at the login anchor.

    Preserves all safety invariants (full HP, non-ghost, out-of-combat, no directed
    attackers, valid stage level for 65 continuous seconds):
    - Waits within `settle_budget_seconds` for active short negative debuffs or
      confirmed periodic-damage DoTs on self to expire and HP to recover to max_health
      before starting the 65s proof clock.
    - During the 65s window, any combat, directed attacker, ghost, zero HP, decoder
      error, or out-of-stage level fails immediately.
    - An out-of-combat HP dip during the window restarts the full 65s proof from 0
      only when backed by an active blocking debuff or newly observed
      SMSG_PERIODICAURALOG damage on self within `settle_budget_seconds`; unexplained
      HP drops fail immediately.
    """
    lv_ok_fn = level_at_or_in_stage if level_check is None else level_check
    tracker = SelfDotTracker(self_guid, max_short_debuff_ms=max_short_debuff_ms)
    settle_deadline = clock() + float(settle_budget_seconds)
    window_start = None
    window_start_dot_seq = 0
    restarts = 0
    recorded_pre_wait = False

    while True:
        now = clock()
        st = drain_fn()
        tracker.update(st)
        me = st['self']
        level = me.get('level', 0)
        hp = me['health']
        max_hp = me['max_health']
        ghost = bool(me.get('ghost'))
        in_combat = me.get('in_combat')
        attackers = directed_attacker_ids(st, str(self_guid))

        if (not lv_ok_fn(level) or ghost or hp <= 0 or in_combat is not False
                or attackers or bool(st.get('errors'))):
            raise RuntimeError(
                f'safe65_unsafe:level={level},hp={hp}/{max_hp},ghost={ghost},'
                f'in_combat={in_combat},attackers={sorted(attackers)}'
            )

        debuffs = tracker.blocking_debuffs()
        if window_start is None:
            if hp == max_hp and not debuffs:
                window_start = now
                window_start_dot_seq = tracker.last_periodic_damage_seq
                if events_out is not None and (restarts > 0 or recorded_pre_wait):
                    events_out.append({
                        'event': 'safe65_window_started',
                        'restarts': restarts,
                        'health': hp,
                        'max_health': max_hp,
                        'dot_seq': window_start_dot_seq,
                    })
            else:
                if now >= settle_deadline:
                    raise RuntimeError(
                        f'safe65_dot_settle_timeout:hp={hp}/{max_hp},debuffs={debuffs}'
                    )
                if events_out is not None and not recorded_pre_wait:
                    recorded_pre_wait = True
                    events_out.append({
                        'event': 'safe65_pre_settle_wait',
                        'health': hp,
                        'max_health': max_hp,
                        'debuffs': debuffs,
                        'dot_seq': tracker.last_periodic_damage_seq,
                    })
                sleep(min(float(poll_interval), max(0.0, settle_deadline - now)))
                continue

        if hp < max_hp:
            dot_evidenced = bool(debuffs) or (tracker.last_periodic_damage_seq > window_start_dot_seq)
            if dot_evidenced and now < settle_deadline:
                restarts += 1
                if events_out is not None:
                    events_out.append({
                        'event': 'safe65_dot_restart',
                        'restarts': restarts,
                        'health': hp,
                        'max_health': max_hp,
                        'debuffs': debuffs,
                        'dot_seq': tracker.last_periodic_damage_seq,
                    })
                window_start = None
                sleep(min(float(poll_interval), max(0.0, settle_deadline - now)))
                continue
            raise RuntimeError(
                f'safe65_hp_drop:hp={hp}/{max_hp},in_combat={in_combat},'
                f'debuffs={debuffs},dot_seq={tracker.last_periodic_damage_seq}'
            )

        if now - window_start >= float(duration_seconds):
            return st
        sleep(float(poll_interval))


def level_in_stage(level, plan=None):
    cfg=P if plan is None else plan
    lo=int(cfg.get('start_level',18))
    hi=int(cfg.get('stop_level',lo+1))
    return lo<=int(level)<hi

def level_at_or_in_stage(level, plan=None):
    cfg=P if plan is None else plan
    lo=int(cfg.get('start_level',18))
    hi=int(cfg.get('stop_level',lo+1))
    return lo<=int(level)<=hi

def configure(run,plan,*,char_guid=None):
    global RUN,PLAN,P,route,anchor,reviewed_node_returns
    RUN,PLAN=run,Path(plan)
    P=json.loads(PLAN.read_text(encoding='utf-8'));route=P['base'];anchor=route['back'][-1]
    if char_guid is not None:
        P['char_guid']=str(char_guid)
    reviewed_node_returns=build_reviewed_node_returns(P)
def normalize_bounds_rect(rect):
    if not (isinstance(rect, (list, tuple)) and len(rect) == 4):
        raise ValueError(f'invalid bounds rectangle: {rect!r}')
    vals = [float(v) for v in rect]
    if not all(math.isfinite(v) for v in vals) or not (vals[0] < vals[1] and vals[2] < vals[3]):
        raise ValueError(f'bounds rectangle must satisfy x0<x1 and y0<y1: {rect!r}')
    return vals

def _in_bounds_rect(p, rect):
    x, y = float(p[0]), float(p[1])
    return float(rect[0]) <= x <= float(rect[1]) and float(rect[2]) <= y <= float(rect[3])

def _rects_touch(a, b, tol=1.0):
    return (
        float(a[0]) <= float(b[1]) + tol and float(b[0]) <= float(a[1]) + tol
        and float(a[2]) <= float(b[3]) + tol and float(b[2]) <= float(a[3]) + tol
    )

def active_bounds_rects(cfg=None):
    src = P if cfg is None else cfg
    rects = src.get('_active_bounds_rects')
    if rects:
        return [list(r) for r in rects]
    b = src.get('bounds')
    return [list(b)] if b else []

def normalize_bounds_expansion_config(cfg=None):
    src = P if cfg is None else cfg
    raw = src.get('bounds_expansion')
    if not isinstance(raw, dict) or src.get('no_bounds_expansion'):
        return {
            'enabled': False, 'zones': [],
            'selection_mode': 'priority',
            'dry_seconds': 35.0, 'dry_search_steps': 4,
            'visible_outside_dry_seconds': 20.0, 'visible_outside_dry_steps': 2,
            'step_cooldown_seconds': 30.0, 'prefer_expand_seconds': 45.0,
            'expand_all': False,
        }
    zones = []
    seen = set()
    for idx, z in enumerate(raw.get('zones') or ()):
        if not isinstance(z, dict):
            continue
        zid = str(z.get('id') or f'tier_{idx + 1}').strip()
        if not zid or zid in seen:
            continue
        raw_rects = z.get('rects') if 'rects' in z else ([z['bounds']] if 'bounds' in z else [])
        norm_rects = []
        for r in raw_rects or ():
            try:
                norm_rects.append(normalize_bounds_rect(r))
            except ValueError:
                norm_rects = []
                break
        if not norm_rects:
            continue
        seen.add(zid)
        zones.append({'id': zid, 'rects': norm_rects})
    dry_s = src.get('bounds_expansion_dry_seconds')
    if dry_s is None:
        dry_s = raw.get('dry_seconds', 35.0)
    vis_dry_s = float(raw.get('visible_outside_dry_seconds', min(20.0, float(dry_s))))
    if src.get('bounds_expansion_dry_seconds') is not None:
        vis_dry_s = min(vis_dry_s, float(dry_s))
    sel_mode = str(raw.get('selection_mode') or 'priority').strip().lower()
    if sel_mode not in ('priority', 'nearest'):
        sel_mode = 'priority'
    return {
        'enabled': bool(raw.get('enabled', True)) and bool(zones),
        'zones': zones,
        'selection_mode': sel_mode,
        'dry_seconds': max(0.0, float(dry_s)),
        'dry_search_steps': max(0, int(raw.get('dry_search_steps', 4))),
        'visible_outside_dry_seconds': max(0.0, vis_dry_s),
        'visible_outside_dry_steps': max(0, int(raw.get('visible_outside_dry_steps', 2))),
        'step_cooldown_seconds': max(0.0, float(raw.get('step_cooldown_seconds', 30.0))),
        'prefer_expand_seconds': max(0.0, float(raw.get('prefer_expand_seconds', 45.0))),
        'expand_all': bool(src.get('expand_all_bounds') or raw.get('expand_all', False)),
    }

class BoundsExpansionController:
    """Manages monotonic, config-driven expansion of safe hunting rectangles when mobs run dry."""

    def __init__(self, primary_bounds, config, *, now=0.0):
        self.primary_bounds = normalize_bounds_rect(primary_bounds)
        self.config = dict(config or {})
        self.zones = [
            {'id': z['id'], 'rects': [list(r) for r in z['rects']]}
            for z in (self.config.get('zones') or ())
        ]
        self.enabled = bool(self.config.get('enabled')) and bool(self.zones)
        self.active_zone_ids = []
        self.last_kill_at = float(now)
        self.last_expand_at = -1e9
        self.dry_search_steps = 0
        self.history = []

    def active_rects(self):
        rects = [list(self.primary_bounds)]
        by_id = {z['id']: z for z in self.zones}
        for zid in self.active_zone_ids:
            for r in by_id[zid]['rects']:
                if r not in rects:
                    rects.append(list(r))
        return rects

    def inactive_zones(self, *, require_adjacent=True):
        if not self.enabled:
            return []
        cur = self.active_rects()
        out = []
        for z in self.zones:
            if z['id'] in self.active_zone_ids:
                continue
            if not require_adjacent or any(_rects_touch(r, a) for r in z['rects'] for a in cur):
                out.append(z)
        return out

    def note_kill(self, now):
        self.last_kill_at = float(now)
        self.dry_search_steps = 0

    def note_search_step(self, *, found_target=False):
        if found_target:
            self.dry_search_steps = 0
        else:
            self.dry_search_steps += 1

    def reset_to_primary(self, now):
        self.active_zone_ids = []
        self.last_kill_at = float(now)
        self.last_expand_at = -1e9
        self.dry_search_steps = 0

    def _activate_zone(self, zone, now, *, reason, dry_seconds, dry_steps, visible_count):
        prev_rects = self.active_rects()
        self.active_zone_ids.append(zone['id'])
        cur_rects = self.active_rects()
        added_rects = [r for r in cur_rects if r not in prev_rects]
        self.last_expand_at = float(now)
        self.dry_search_steps = 0
        rec = {
            'tier': len(self.active_zone_ids),
            'zone_id': zone['id'],
            'reason': reason,
            'dry_seconds': round(float(dry_seconds), 1),
            'dry_search_steps': int(dry_steps),
            'visible_in_zone_count': int(visible_count),
            'added_rects': added_rects,
            'active_rects': cur_rects,
        }
        self.history.append(rec)
        return rec

    def expand_all(self, now, *, reason='configured_expand_all'):
        events = []
        while True:
            cand = self.inactive_zones(require_adjacent=True)
            if not cand:
                break
            events.append(self._activate_zone(
                cand[0], now, reason=reason, dry_seconds=0.0, dry_steps=0, visible_count=0,
            ))
        return events

    def maybe_expand(self, now, *, has_active_target=False, visible_by_zone=None, here=None):
        if not self.enabled or has_active_target:
            return None
        candidates = self.inactive_zones(require_adjacent=True)
        if not candidates:
            return None
        now_f = float(now)
        if self.active_zone_ids and (now_f - self.last_expand_at) < float(self.config.get('step_cooldown_seconds', 30.0)):
            return None
        dry_s = max(0.0, now_f - self.last_kill_at)
        steps = self.dry_search_steps
        vis_map = dict(visible_by_zone or {})

        # Fast path: primary/current area is dry AND live eligible mob(s) are already visible inside an adjacent expansion zone.
        vis_dry_s = float(self.config.get('visible_outside_dry_seconds', 20.0))
        vis_steps = int(self.config.get('visible_outside_dry_steps', 2))
        if dry_s >= vis_dry_s and steps >= vis_steps:
            vis_candidates = [z for z in candidates if int(vis_map.get(z['id'], 0)) > 0]
            if vis_candidates:
                chosen = max(vis_candidates, key=lambda z: (int(vis_map.get(z['id'], 0)), -candidates.index(z)))
                return self._activate_zone(
                    chosen, now_f, reason='visible_mob_in_expansion_zone',
                    dry_seconds=dry_s, dry_steps=steps, visible_count=int(vis_map.get(chosen['id'], 0)),
                )

        # General dry-patrol path: area cleared out even with no visible mob across the border yet.
        req_dry_s = float(self.config.get('dry_seconds', 35.0))
        req_steps = int(self.config.get('dry_search_steps', 4))
        if dry_s >= req_dry_s and steps >= req_steps:
            chosen = candidates[0]
            sel_mode = str(self.config.get('selection_mode') or 'priority').strip().lower()
            if sel_mode == 'nearest' and here is not None and len(candidates) > 1:
                def _zone_dist(z):
                    return min(
                        math.hypot(
                            max(r[0] - here[0], 0.0, here[0] - r[1]),
                            max(r[2] - here[1], 0.0, here[1] - r[3]),
                        )
                        for r in z['rects']
                    )
                chosen = min(candidates, key=lambda z: (_zone_dist(z), candidates.index(z)))
            return self._activate_zone(
                chosen, now_f, reason='dry_patrol_scarcity',
                dry_seconds=dry_s, dry_steps=steps, visible_count=int(vis_map.get(chosen['id'], 0)),
            )
        return None

def inside(p):
    rects = active_bounds_rects()
    return any(_in_bounds_rect(p, r) for r in rects)
def points(ps):return [dict(zip(('x','y','z'),p)) for p in ps]
def gray_level(player_level):
    pl=int(player_level)
    if pl<=5:return 0
    if pl<=39:return pl-5-pl//10
    if pl<=59:return pl-1-pl//5
    return pl-9

def is_gray_mob(mob_level, player_level=18):
    return int(mob_level)<=gray_level(player_level)

def search_hp_ratio(spec=None):
    cfg=P if spec is None else spec
    if 'search_hp_ratio' in cfg:
        return float(cfg['search_hp_ratio'])
    if cfg.get('engage_on_contact_trial'):
        return 0.75
    if cfg.get('continuous_grind'):
        return 0.85
    return 1.0

def search_move_hp_ratio(spec=None):
    """Minimum HP ratio required to search/move/plan paths while regenerating out of combat.

    When consumables are enabled, aligns movement floor with `eat_below_hp_ratio` (clamped
    <= search_hp_ratio) so post-kill recovery returns immediately once above the eat threshold
    and regenerates passively while running to the next spawn, without ObservedNav or
    healthy_search rejecting movement. Pre-pull safety still enforces target_engage_min_ratio.
    """
    cfg=P if spec is None else spec
    base=search_hp_ratio(cfg)
    if cfg.get('strict_field_recovery'):
        return base
    if 'search_move_hp_ratio' in cfg and cfg['search_move_hp_ratio'] is not None:
        return min(base, max(0.0, float(cfg['search_move_hp_ratio'])))
    cons_cfg=resolve_consumables_config(cfg.get('consumables'))
    if cons_cfg.get('enabled'):
        eat_ratio=float(cons_cfg.get('eat_below_hp_ratio', 0.72))
        if 0.0 < eat_ratio < base:
            return eat_ratio
    return base

def target_engage_min_ratio(player_level, target_level, spec=None):
    cfg=P if spec is None else spec
    if 'pre_pull_hp_ratio' in cfg and cfg['pre_pull_hp_ratio'] is not None:
        base = max(0.0, min(1.0, float(cfg['pre_pull_hp_ratio'])))
    else:
        base = search_hp_ratio(cfg)
    if player_level is not None and target_level is not None:
        s_ratio = single_attacker_engage_min_ratio(int(player_level), int(target_level), cfg)
        if s_ratio is not None and s_ratio > base:
            return max(0.0, min(1.0, float(s_ratio)))
    return base

DEFAULT_MAX_TARGET_LEVEL_DELTA = 1
DEFAULT_MAX_DEFEND_LEVEL_DELTA = 2
DEFAULT_MAX_SIMULTANEOUS_ATTACKERS = 2
DEFAULT_MULTI_ATTACKER_ENGAGE_MIN_RATIO = 0.65
DEFAULT_INCOMING_PENDING_TIMEOUT_SECONDS = 2.5
DEFAULT_INCOMING_RECONCILE_WAIT_SECONDS = 4.5
DEFAULT_INCOMING_CONTACT_HYSTERESIS_RATIO = 0.08
UNIT_FLAG_FLEEING = 0x00800000
DEFAULT_FLEEING_LOW_HP_RATIO = 0.25
DEFAULT_FLEEING_WAIT_MIN_SELF_HP_RATIO = 0.60
DEFAULT_FLEEING_PENDING_TIMEOUT_SECONDS = 10.0
DEFAULT_FLEEING_WAIT_BUDGET_SECONDS = 12.0
DEFAULT_FIELD_LEASH_ATTACKER_COOLDOWN_SECONDS = 75.0
DEFAULT_MAX_FIELD_LEASH_RESUMES_WITHOUT_KILL = 2
DEFAULT_SINGLE_ATTACKER_ENGAGE_RATIOS = {
    '<=-2': 0.45,
    '-1': 0.50,
    '0': 0.55,
    '1': 0.60,
    '2': 0.65,
    '3': 0.72,
}

def max_target_level_delta(spec=None):
    cfg=P if spec is None else spec
    return int(cfg.get('max_target_level_delta', DEFAULT_MAX_TARGET_LEVEL_DELTA))

def max_defend_level_delta(spec=None):
    cfg=P if spec is None else spec
    return int(cfg.get('max_defend_level_delta', DEFAULT_MAX_DEFEND_LEVEL_DELTA))

def multi_attacker_max_level_delta(spec=None):
    cfg=P if spec is None else spec
    max_def=max_defend_level_delta(cfg)
    raw=cfg.get('multi_attacker_max_level_delta')
    if raw is None:
        return min(max_def, DEFAULT_MAX_DEFEND_LEVEL_DELTA)
    return min(max_def, int(raw))

def incoming_pending_timeout_seconds(spec=None):
    cfg=P if spec is None else spec
    return max(0.6, float(cfg.get('incoming_pending_timeout_seconds', DEFAULT_INCOMING_PENDING_TIMEOUT_SECONDS)))

def incoming_reconcile_wait_seconds(spec=None):
    cfg=P if spec is None else spec
    return max(2.0, float(cfg.get('incoming_reconcile_wait_seconds', DEFAULT_INCOMING_RECONCILE_WAIT_SECONDS)))

def corridor_path_safe(state, origin, ps, *, assess_path_fn, allow_pass_fightable=True):
    """Evaluate town-to-field corridor safety: always hard-block high-danger/elite/over-level mobs,
    and optionally allow passing ordinary fightable mobs along the corridor."""
    if assess_path_fn(state, origin, ps, None, allow_pass_fightable=False):
        return True, False
    if allow_pass_fightable and assess_path_fn(state, origin, ps, None, allow_pass_fightable=True):
        return True, True
    return False, False

def max_simultaneous_attackers(spec=None):
    cfg=P if spec is None else spec
    return max(1, int(cfg.get('max_simultaneous_attackers', DEFAULT_MAX_SIMULTANEOUS_ATTACKERS)))

def multi_attacker_floor_ratio(spec=None):
    cfg=P if spec is None else spec
    return float(cfg.get('multi_attacker_floor_ratio', MULTI_ATTACKER_FLOOR_RATIO))

def multi_attacker_engage_min_ratio(spec=None):
    cfg=P if spec is None else spec
    return float(cfg.get('multi_attacker_engage_min_ratio', DEFAULT_MULTI_ATTACKER_ENGAGE_MIN_RATIO))

def single_attacker_engage_ratios(spec=None):
    cfg=P if spec is None else spec
    raw=cfg.get('single_attacker_engage_ratios')
    merged=dict(DEFAULT_SINGLE_ATTACKER_ENGAGE_RATIOS)
    if isinstance(raw, dict):
        for k, v in raw.items():
            if v is None:
                merged[str(k)] = None
            else:
                merged[str(k)] = float(v)
    return merged

def blockers_all_fightable(blockers, player_level, *, max_defend_delta=None):
    if not blockers:
        return False
    delta = max_defend_level_delta() if max_defend_delta is None else int(max_defend_delta)
    plv = int(player_level)
    return all(
        int(r.get('rank') or 0) == 0
        and not r.get('high_danger')
        and isinstance(r.get('level'), (int, float))
        and 1 <= r['level'] <= plv + delta
        for r in blockers
    )

def has_high_danger_blocker(blockers, player_level, *, max_defend_delta=None):
    if not blockers:
        return False
    delta = max_defend_level_delta() if max_defend_delta is None else int(max_defend_delta)
    plv = int(player_level)
    return any(
        int(r.get('rank') or 0) > 0
        or bool(r.get('high_danger'))
        or not isinstance(r.get('level'), (int, float))
        or r['level'] > plv + delta
        for r in blockers
    )

def patrol_block_ttl(blockers, player_level, *, default_ttl=15.0, high_danger_ttl=120.0, max_defend_delta=None):
    return (
        float(high_danger_ttl)
        if has_high_danger_blocker(blockers, player_level, max_defend_delta=max_defend_delta)
        else float(default_ttl)
    )

TRANSIENT_APPROACH_REASONS=frozenset({
    'reapproach_not_short','reapproach_path_not_short','reapproach_limit','approach_move_rejected',
})
TRANSIENT_PRECONDITION_REASONS=frozenset({
    'prestart_range_exceeds_start_range',
    'contact_age_exceeds_500ms',
    'contact_motion_sequence_changed',
})
TRANSIENT_RANGE_OUTCOMES=frozenset({
    'target_left_melee',
    'target_outside_bounds_range_or_eligibility',
    'dispatch_distance_exceeds_5',
    'dispatch_contact_stale_precheck',
})
BLOCKER_UNLOCKABLE_REASONS=frozenset({
    'target_outside_bounds_range_or_eligibility','target_left_melee',
    'dispatch_distance_exceeds_5',
})

VISIBLE_PATROL_HINT_MAX_RADIUS = 75.0
VISIBLE_PATROL_HINT_HOSTILE_STANDOFF = 23.5
VISIBLE_PATROL_HINT_HOSTILE_MIN_SAFE = 20.5
VISIBLE_PATROL_HINT_NEUTRAL_STANDOFF = 20.0
VISIBLE_PATROL_HINT_BLOCK_TTL = 15.0

def failure_cooldown_seconds(
    reason, guid, streaks, now, default_seconds=FAILURE_BLACKLIST_SECONDS,
    *, adaptive=False, detail=None, transient_range_short_cooldown=True,
):
    if not adaptive:
        return default_seconds
    is_legacy_transient = reason in ('target_left_melee','target_outside_bounds_range_or_eligibility')
    is_extended_transient = (
        transient_range_short_cooldown
        and (
            reason in TRANSIENT_RANGE_OUTCOMES
            or (
                reason == 'preconditions_not_met'
                and isinstance(detail, dict)
                and detail.get('reason') in TRANSIENT_PRECONDITION_REASONS
            )
        )
    )
    if is_legacy_transient or is_extended_transient:
        sub_reason = (
            detail.get('reason')
            if reason == 'preconditions_not_met' and isinstance(detail, dict) and detail.get('reason')
            else reason
        )
        prev = streaks.get(guid)
        if prev is None:
            same_count, prev_ts, prev_reason, total_count = 0, -1e9, None, 0
        elif len(prev) == 2:
            same_count, prev_ts = prev
            prev_reason, total_count = sub_reason, same_count
        else:
            same_count, prev_ts, prev_reason, total_count = prev
        if now - prev_ts <= 30:
            total_count += 1
            same_count = (same_count + 1) if prev_reason == sub_reason else 1
        else:
            same_count, total_count = 1, 1
        streaks[guid] = (same_count, now, sub_reason, total_count)
        if same_count >= 3 or total_count >= 4:
            return 20.0
        if same_count == 2:
            return 5.0
        return 2.0
    if reason in TRANSIENT_APPROACH_REASONS:
        return 8.0
    return default_seconds

def _patrol_heading_penalty(here, target_pos, heading, max_penalty=25.0):
    if heading is None or max_penalty <= 0.0:
        return 0.0
    hx, hy = float(heading[0]), float(heading[1])
    hn = math.hypot(hx, hy)
    if hn < 1e-3:
        return 0.0
    dx = float(target_pos[0]) - float(here[0])
    dy = float(target_pos[1]) - float(here[1])
    dn = math.hypot(dx, dy)
    if dn < 1e-3:
        return 0.0
    cos_sim = max(-1.0, min(1.0, (hx * dx + hy * dy) / (hn * dn)))
    return float(max_penalty) * (1.0 - cos_sim) * 0.5

def trim_path_for_visible_hint(ps, dest, standoff, *, min_safe_dist=0.0):
    """Trim a Detour path toward a visible mob so search stops at `standoff` without dipping under `min_safe_dist`."""
    if not ps or len(ps) < 2:
        return None
    trimmed = [ps[0]]
    for p in ps[1:]:
        d_dest = math.hypot(p['x'] - dest[0], p['y'] - dest[1])
        if min_safe_dist > 0.0 and d_dest < min_safe_dist:
            break
        trimmed.append(p)
        if d_dest <= standoff:
            break
    if len(trimmed) < 2:
        return None
    if math.hypot(trimmed[-1]['x'] - trimmed[0]['x'], trimmed[-1]['y'] - trimmed[0]['y']) < 1.5:
        return None
    start_d = math.hypot(trimmed[0]['x'] - dest[0], trimmed[0]['y'] - dest[1])
    end_d = math.hypot(trimmed[-1]['x'] - dest[0], trimmed[-1]['y'] - dest[1])
    if end_d >= start_d - 1.0:
        return None
    return trimmed

def select_visible_patrol_hints(
    state, here, now, excluded, retry_at, hint_blocked_until, clock,
    *, hostile=(), heading=None, max_radius=VISIBLE_PATROL_HINT_MAX_RADIUS,
    heading_penalty=25.0, max_candidates=3,
):
    """Rank visible in-bounds mobs beyond scan radius (up to `max_radius`) for safe patrol guidance."""
    self_guid = current_char_guid()
    cur_lv = (state.get('self') or {}).get('level')
    if not inside(here):
        return []
    scan_r = float(P.get('preferred_scan_radius', P.get('attack_radius', 30)))
    min_r = max(VISIBLE_PATROL_HINT_HOSTILE_STANDOFF + 1.0, scan_r - 1.0)
    band = P.get('target_band')
    hostile_positions = []
    for o in state.get('visible_objects', ()):
        if o.get('type_id') != 3 or (o.get('health') or 0) <= 0 or not o.get('movement'):
            continue
        if o.get('entry') in hostile:
            hp_pos, _ = estimated_position(o, now)
            hostile_positions.append((o['guid'], hp_pos))
    rows = []
    for o in state.get('visible_objects', ()):
        if (
            not entry_allowed_by_config(o)
            or not o.get('movement')
            or occupied(o, self_guid)
            or o['guid'] in excluded
            or clock < retry_at.get(o['guid'], 0)
            or clock < hint_blocked_until.get(o['guid'], 0)
        ):
            continue
        if not candidate_identity(o, defending=False, player_level=cur_lv):
            continue
        pos, source = estimated_position(o, now)
        if not inside(pos):
            continue
        if band is not None and not (band[0] <= pos[0] <= band[1] and band[2] <= pos[1] <= band[3]):
            continue
        distance = math.dist(pos, here)
        if not (min_r < distance <= float(max_radius)):
            continue
        nearby_hostiles = sum(
            1 for hg, hp in hostile_positions
            if hg != o['guid'] and math.dist(hp, pos) < 22.0
        )
        rank = distance + nearby_hostiles * 30.0 + _patrol_heading_penalty(here, pos, heading, heading_penalty)
        rows.append((rank, distance, o, pos, source, nearby_hostiles))
    rows.sort(key=lambda r: (r[0], r[1], str(r[2]['guid'])))
    return [
        {
            'rank': round(r[0], 2),
            'distance': r[1],
            'unit': r[2],
            'pos': r[3],
            'source': r[4],
            'nearby_hostiles': r[5],
        }
        for r in rows[:max_candidates]
    ]

def expansion_static_spawns(spawns, added_rects):
    """Normalize reviewed static spawn rows (area_inventory style) that fall inside newly added rects."""
    out = []
    for sp in spawns or ():
        if not isinstance(sp, dict):
            continue
        pos = sp.get('position') or sp.get('pos')
        if not (isinstance(pos, (list, tuple)) and len(pos) >= 3):
            continue
        try:
            p = [float(pos[0]), float(pos[1]), float(pos[2])]
        except (TypeError, ValueError):
            continue
        if not all(math.isfinite(v) for v in p):
            continue
        if not any(_in_bounds_rect(p, r) for r in added_rects or ()):
            continue
        out.append({'pos': p, 'entry': sp.get('entry')})
    return out

def atomic_write_json(path, payload, *, max_retries=5, retry_delay=0.05, sleep_fn=time.sleep):
    """Write JSON atomically via sibling .tmp, retrying transient DrvFs PermissionError on replace."""
    target = Path(path)
    tmp = target.with_suffix('.tmp')
    tmp.write_text(json.dumps(payload, separators=(',', ':'), default=str))
    attempts = max(1, int(max_retries) + 1)
    for attempt in range(attempts):
        try:
            tmp.replace(target)
            return
        except PermissionError:
            if attempt + 1 >= attempts:
                raise
            if retry_delay > 0:
                sleep_fn(retry_delay)


def choose_patrol_stepping_stones(here, target_pt, candidates, *, min_hop=25.0, max_hop=105.0, ideal_hop=65.0, min_progress=20.0, limit=4):
    """Pick up to `limit` medium-length interior stepping stones that strictly advance from `here` toward `target_pt`."""
    d_total = math.hypot(target_pt[0] - here[0], target_pt[1] - here[1])
    if d_total < min_hop + min_progress:
        return []
    scored = []
    for raw in candidates or ():
        pt = xyz(raw)
        if not inside(pt):
            continue
        d_hop = math.hypot(pt[0] - here[0], pt[1] - here[1])
        if d_hop < min_hop or d_hop > max_hop:
            continue
        d_rem = math.hypot(target_pt[0] - pt[0], target_pt[1] - pt[1])
        if d_rem >= d_total - min_progress:
            continue
        # Favor low-detour stones near `ideal_hop` (~65yd) so Detour surface corridors stay reliable.
        detour = (d_hop + d_rem) - d_total
        scored.append((detour + 0.5 * abs(d_hop - ideal_hop), d_hop, pt))
    scored.sort(key=lambda item: (item[0], item[1]))
    out = []
    for _, _, pt in scored:
        if any(math.hypot(pt[0] - prev[0], pt[1] - prev[1]) < 12.0 for prev in out):
            continue
        out.append(pt)
        if len(out) >= limit:
            break
    return out


def find_in_bounds_stepping_stone(
    here, target_pt, stone_pool, *, surface_fn, field_path_fn,
    projection_failures=None, min_hop=12.0, max_hop=105.0,
):
    """When a direct Detour path clips outside composite active_rects (e.g. L-shape corner),
    route via an interior stepping stone whose surface path stays fully in bounds.
    First tries monotonic stepping stones; falls back to concave-corner bridge stones
    (preferring stones inside a rect containing `target_pt`)."""
    candidates = list(choose_patrol_stepping_stones(here, target_pt, stone_pool, min_hop=min_hop, max_hop=max_hop))
    rects = active_bounds_rects()
    target_rects = [r for r in rects if _in_bounds_rect(target_pt, r)]
    d_total = math.hypot(target_pt[0] - here[0], target_pt[1] - here[1])
    corner_scored = []
    for raw in stone_pool or ():
        pt = xyz(raw)
        if not inside(pt):
            continue
        d_hop = math.hypot(pt[0] - here[0], pt[1] - here[1])
        if d_hop < min_hop or d_hop > max_hop:
            continue
        d_rem = math.hypot(target_pt[0] - pt[0], target_pt[1] - pt[1])
        if d_rem > d_total + 30.0:
            continue
        shares_target_rect = any(_in_bounds_rect(pt, r) for r in target_rects)
        corner_scored.append((0 if shares_target_rect else 1, d_rem + 0.35 * d_hop, d_hop, pt))
    corner_scored.sort(key=lambda item: (item[0], item[1], item[2]))
    for _, _, _, pt in corner_scored:
        if any(math.hypot(pt[0] - prev[0], pt[1] - prev[1]) < 10.0 for prev in candidates):
            continue
        candidates.append(pt)
        if len(candidates) >= 8:
            break
    for stone in candidates:
        if projection_failures is not None and projection_failures.contains(here, stone):
            continue
        try:
            ps = surface_fn(here, stone)
        except PlanningYield:
            raise
        except RuntimeError as exc:
            if projection_failures is not None:
                projection_failures.record(here, stone, exc)
            continue
        if ps and field_path_fn(here, ps):
            return stone, ps
    return None, None

def count_visible_targets_in_rects(
    state, here, now, excluded, retry_at, clock, rects,
    *, exclude_rects=None, max_radius=VISIBLE_PATROL_HINT_MAX_RADIUS,
):
    """Count live eligible mobs within `max_radius` whose position falls inside `rects` and outside `exclude_rects`."""
    if not rects:
        return 0
    self_guid = current_char_guid()
    cur_lv = (state.get('self') or {}).get('level')
    band = P.get('target_band')
    count = 0
    for o in state.get('visible_objects', ()):
        if (
            not entry_allowed_by_config(o)
            or not o.get('movement')
            or occupied(o, self_guid)
            or o['guid'] in excluded
            or clock < retry_at.get(o['guid'], 0)
        ):
            continue
        if not candidate_identity(o, defending=False, player_level=cur_lv):
            continue
        pos, _ = estimated_position(o, now)
        if exclude_rects and any(_in_bounds_rect(pos, r) for r in exclude_rects):
            continue
        if not any(_in_bounds_rect(pos, r) for r in rects):
            continue
        if band is not None and not (band[0] <= pos[0] <= band[1] and band[2] <= pos[1] <= band[3]):
            continue
        if math.dist(pos, here) <= float(max_radius):
            count += 1
    return count

def plan_visible_patrol_leg(
    state, here, now, excluded, retry_at, hint_blocked_until, clock,
    *, hostile, heading, surface_fn, assess_path_fn, projection_failures=None,
    max_radius=None, max_candidates=3, block_ttl=VISIBLE_PATROL_HINT_BLOCK_TTL,
):
    """Try up to `max_candidates` visible in-bounds mobs (beyond scan radius) and return
    `(leg_dict, attempts)` for the first safe Detour guidance leg, or `(None, attempts)`."""
    eff_radius = float(
        P.get('visible_patrol_hint_radius', VISIBLE_PATROL_HINT_MAX_RADIUS)
        if max_radius is None else max_radius
    )
    hints = select_visible_patrol_hints(
        state, here, now, excluded, retry_at, hint_blocked_until, clock,
        hostile=hostile, heading=heading, max_radius=eff_radius,
        max_candidates=max_candidates,
    )
    attempts = []
    self_lv = int(((state or {}).get('self') or {}).get('level') or 0)
    s_seg, s_tot = move_chunk_caps('search', P, open_search=is_open_search_area(state, here, now, hostile=hostile))
    for cand in hints:
        unit = cand['unit']
        guid = unit['guid']
        pos = list(cand['pos'][:3])
        key = f"hint:{guid}"
        base_att = {
            'edge': key,
            'kind': 'visible_hint',
            'mode': 'patrol',
            'origin': here,
            'target': pos,
            'target_entry': unit.get('entry'),
            'target_distance': round(cand['distance'], 1),
        }
        if projection_failures is not None and projection_failures.contains(here, pos):
            hint_blocked_until[guid] = clock + float(block_ttl)
            continue
        try:
            ps_full = surface_fn(here, pos)
        except PlanningYield as exc:
            attempts.append({**base_att, 'status': 'planning_yield', 'reason': str(exc)})
            return None, attempts
        except RuntimeError as exc:
            if projection_failures is not None:
                projection_failures.record(here, pos, exc)
            hint_blocked_until[guid] = clock + float(block_ttl)
            attempts.append({**base_att, 'status': 'nav_rejected', 'reason': str(exc)})
            continue
        is_hostile = unit.get('entry') in hostile
        standoff = (
            float(P.get('visible_patrol_hint_standoff', VISIBLE_PATROL_HINT_HOSTILE_STANDOFF))
            if is_hostile else VISIBLE_PATROL_HINT_NEUTRAL_STANDOFF
        )
        min_safe = VISIBLE_PATROL_HINT_HOSTILE_MIN_SAFE if is_hostile else 0.0
        ps = trim_path_for_visible_hint(ps_full, pos, standoff, min_safe_dist=min_safe)
        if not ps or not field_path(here, ps):
            hint_blocked_until[guid] = clock + float(block_ttl)
            attempts.append({**base_att, 'status': 'hint_trim_rejected'})
            continue
        self_me = (state or {}).get('self') or {}
        self_hp = float(self_me.get('health') or 0)
        self_max = float(self_me.get('max_health') or 0)
        unit_lv = int(unit.get('level') or 99)
        can_exempt = (
            is_hostile
            and candidate_identity(unit, defending=False, player_level=self_lv)
            and (self_max <= 0 or self_hp >= self_max * target_engage_min_ratio(self_lv, unit_lv))
        )
        assess_tgt = unit if can_exempt else None
        first_chunk = next(iter(_chunks(ps, here, max_segment=s_seg, max_total=s_tot)), None)
        if (
            not first_chunk
            or not assess_path_fn(state, here, first_chunk, assess_tgt)
            or not assess_path_fn(state, here, ps, assess_tgt)
        ):
            hint_blocked_until[guid] = clock + float(block_ttl)
            attempts.append({**base_att, 'status': 'preflight blocked'})
            continue
        return {
            'key': key,
            'kind': 'visible_hint',
            'mode': 'patrol',
            'unit': unit,
            'target': pos,
            'target_entry': unit.get('entry'),
            'target_distance': round(cand['distance'], 1),
            'is_hostile': is_hostile,
            'points': ps,
            'assess_target': assess_tgt,
        }, attempts
    return None, attempts

def clear_transient_blocker_blacklists(blockers, retry_at, retry_reasons, *, max_distance=None):
    """Unlock targets cooled off for edge/range drift once they walk inside attack range and block patrol."""
    if max_distance is None:
        max_distance=max(5.0,float(P.get('attack_radius',30.0))-2.0)
    cleared=[]
    for blk in blockers or ():
        g=blk.get('guid')
        if not g or g not in retry_at:
            continue
        if retry_reasons.get(g) not in BLOCKER_UNLOCKABLE_REASONS:
            continue
        dist=blk.get('current_player_distance')
        if dist is not None and float(dist)>max_distance:
            continue
        retry_at.pop(g,None)
        retry_reasons.pop(g,None)
        cleared.append(g)
    return cleared

def clear_neighbor_blacklists(retry_at, retry_reasons):
    """After killing a mob, clear neighbor_risk_rejected blacklists so newly isolated neighbors unlock."""
    cleared=[]
    for g,reason in list(retry_reasons.items()):
        if reason=='neighbor_risk_rejected':
            retry_at.pop(g,None)
            retry_reasons.pop(g,None)
            cleared.append(g)
    return cleared

BLOCKER_ENGAGE_MAX_DISTANCE = 42.0
BLOCKER_ENGAGE_COOLDOWN_SECONDS = 20.0

def select_safe_blocker_to_engage(
    state, here, blockers, now, *,
    excluded=(), retry_at=None, retry_reasons=None,
    blocker_engage_cooldown=None, clock=0.0,
    hostile=(), self_guid=None, max_engage_distance=BLOCKER_ENGAGE_MAX_DISTANCE,
    combat_floor_hp=0, neighbor_eval_fn=None,
):
    """When patrol preflight is blocked by a single isolated legal stage target,
    promote it directly to an engage candidate instead of bouncing on preflight blocked.

    Strictly preserves all safety gates:
    - Rejects empty blockers, multi-blocker packs (>1), elites (rank>0), high-danger
      or non-target mobs, out-of-level-band/over-delta/gray mobs, and occupied mobs.
    - Rejects low-HP, in-combat, error/uncaught-up transport, or out-of-bounds states.
    - Rejects hard-blacklisted targets (neighbor_risk_rejected, approach_plan_rejected, etc.).
    - Rejects any blocker with nearby hostile adds around its position (via neighbor_eval_fn
      and direct hostile-crowd check).
    """
    if not blockers or len(blockers) != 1:
        return None
    me = (state or {}).get('self') or {}
    self_guid = current_char_guid() if self_guid is None else str(self_guid)
    if (
        me.get('ghost')
        or me.get('in_combat') is not False
        or directed_attacker_ids(state, self_guid)
        or state.get('errors')
        or not (state.get('transport_poll') or {}).get('caught_up')
    ):
        return None
    self_hp = float(me.get('health') or 0)
    self_max = float(me.get('max_health') or 0)
    self_lv = int(me.get('level') or 0)
    if self_hp <= float(combat_floor_hp) or not inside(here):
        return None
    if has_high_danger_blocker(blockers, self_lv):
        return None
    blk = blockers[0]
    guid = blk.get('guid')
    if not guid or guid in excluded:
        return None
    if blocker_engage_cooldown is not None and clock < blocker_engage_cooldown.get(guid, 0):
        return None
    retry_at = retry_at or {}
    retry_reasons = retry_reasons or {}
    if clock < retry_at.get(guid, 0):
        if retry_reasons.get(guid) not in BLOCKER_UNLOCKABLE_REASONS:
            return None
    unit = next((o for o in state.get('visible_objects', ()) if o.get('guid') == guid), None)
    if (
        not unit
        or not unit.get('movement')
        or (unit.get('health') or 0) <= 0
        or occupied(unit, self_guid)
    ):
        return None
    if not candidate_identity(unit, defending=False, player_level=self_lv, blocker=True):
        return None
    mob_lv = int(unit.get('level') or 99)
    need_ratio = target_engage_min_ratio(self_lv, mob_lv)
    if self_max > 0 and self_hp < self_max * need_ratio:
        return None
    pos, source = estimated_position(unit, now)
    if not inside(pos):
        return None
    band = P.get('target_band')
    if band is not None and not (band[0] <= pos[0] <= band[1] and band[2] <= pos[1] <= band[3]):
        return None
    dist = math.dist(here, pos)
    if dist > float(max_engage_distance):
        return None
    if is_blocker_only_target(unit) and dist > float(P.get('attack_radius', 30.0)):
        return None  # Avoid seeking out a blocker that is not already in attack range.
    if neighbor_eval_fn is not None:
        if list(neighbor_eval_fn(state, dict(unit, position=pos), pos, now, set(), True)):
            return None
    defend_delta = max_defend_level_delta()
    for other in state.get('visible_objects', ()):
        if (
            other.get('guid') == guid
            or other.get('entry') not in hostile
            or (other.get('health') or 0) <= 0
            or not other.get('movement')
        ):
            continue
        o_pos, _ = estimated_position(other, now)
        o_fut = estimated_position(other, now + 2000)[0] if other.get('server_motion') else o_pos
        d_mob = min(math.dist(o_pos, pos), math.dist(o_fut, pos))
        d_here = min(math.dist(o_pos, here), math.dist(o_fut, here))
        o_lv = other.get('level', 99)
        o_rank = int(other.get('rank') or 0)
        is_danger = o_rank > 0 or not isinstance(o_lv, (int, float)) or o_lv > self_lv + defend_delta
        if is_danger:
            if min(d_mob, d_here) < 35.0:
                return None
        else:
            aggro = max(5.0, min(45.0, 18.0 + float(o_lv) - self_lv)) + 3.0
            if d_mob < aggro:
                return None
    attack_r = float(P.get('attack_radius', 30.0))
    return {
        'unit': unit,
        'pos': pos,
        'source': source,
        'distance': dist,
        'in_attack_range': dist <= attack_r,
    }

def trim_path_to_radius(ps, dest, radius, *, liquid=None, max_water_depth=0.3, dry_shore_margin=1.5):
    """Trim a surface path once it enters `radius` of `dest`, preserving forward progress.

    When `liquid` is provided and `dest` is on dry ground (or shallower than a
    candidate early-stop point in water), never truncate inside water or right on
    the wet shoreline lip where Detour water polygons can reject the next surface
    walk; keep advancing onto solid dry shore or all the way to `dest`.
    """
    if not ps or radius<=0:
        return ps
    dest_depth = outdoor_depth(liquid, dest[0], dest[1]) if liquid is not None else 0.0
    if dest_depth is None:
        return ps
    last_wet_pt = None
    trimmed=[]
    for p in ps:
        trimmed.append(p)
        p_depth = outdoor_depth(liquid, p['x'], p['y']) if liquid is not None else 0.0
        if p_depth is None or p_depth > 0.0:
            last_wet_pt = (p['x'], p['y'])
        if math.hypot(p['x']-dest[0],p['y']-dest[1])<=radius and len(trimmed)>=2:
            if math.hypot(trimmed[-1]['x']-trimmed[0]['x'],trimmed[-1]['y']-trimmed[0]['y'])>=1.0:
                if liquid is not None:
                    if not arrival_depth_ok(p_depth, dest_depth, max_water_depth):
                        continue
                    if dest_depth <= 0.0 and last_wet_pt is not None and math.hypot(p['x']-last_wet_pt[0], p['y']-last_wet_pt[1]) < dry_shore_margin:
                        continue
                return trimmed
    return ps

def is_blocker_only_target(unit):
    entry=unit.get('entry')
    return entry in (P.get('isolated_blocker_entries') or ()) and entry not in P.get('entries',(3248,4127))


def jadefire_priority_caster(unit):
    guids = P.get('jadefire_priority_caster_guids') or ()
    return (P.get('stage_id') == '54_56_felwood_jadefire_run' and unit.get('entry') == 7111
            and len(guids) == 2 and unit.get('guid') in guids)


def jadefire_aggressive_pack():
    return (P.get('stage_id') == '54_56_felwood_jadefire_run'
            and P.get('jadefire_aggressive_pack') is True)


def jadefire_pack_units(state, ids, *, now):
    """Resolve the entire planned/live pack without enlarging the three-unit budget."""
    me = state['self']
    if (len(ids) > 3 or me.get('ghost') or not level_in_stage(me.get('level',0))
            or state.get('errors') or not state.get('transport_poll', {}).get('caught_up')
            or me.get('health',0) <= 0):
        return None
    units = {u['guid']:u for u in state['visible_objects'] if u.get('guid') in ids}
    delta = multi_attacker_max_level_delta() if len(ids) > 1 else max_defend_level_delta()
    if len(units) != len(ids) or any(
        u.get('type_id') != 3 or not candidate_identity(u,defending=True,player_level=me['level'])
        or u['level'] > me['level']+delta or not u.get('movement')
        or estimated_position(u,now)[1].startswith('unsupported') for u in units.values()
    ):
        return None
    return units


def jadefire_committed_pack(state, *, now):
    if not jadefire_aggressive_pack():
        return False
    ids=directed_attacker_ids(state,current_char_guid())
    return bool(ids and jadefire_pack_units(state,ids,now=now) is not None)


def triple_kill_decision(triple, state, confirmed_casts):
    """Use the encounter snapshot, not the cooldown after casting, to decide the exit."""
    if state.get('errors') or not state.get('transport_poll',{}).get('caught_up'):
        return None
    if triple['mode']=='try_burst' and confirmed_casts>triple['baseline']:
        triple['mode']='burst'
    if triple['mode']=='burst':return None
    for e in reversed(state.get('event_log',())):
        if e.get('sequence',0)<=triple['cursor']:break
        attack=e.get('attack') or {}
        dead=(e.get('guid') if e.get('fields',{}).get('24')==0 else
              attack.get('target_guid') if e.get('kind')=='attack_stop' and attack.get('target_dead') is True else None)
        if dead in triple['ids']:
            triple.update(mode='kill_one',dead_guid=dead,death_cursor=e['sequence'])
            return 'jadefire_peel_after_one'
    return None


def jadefire_planned_pack(state, seed, *, self_guid, now, risks_for_unit):
    """Count the target, path blockers, and their nearby helpers in one budget."""
    ids = set(seed)
    attackers = directed_attacker_ids(state,self_guid)
    if state['self'].get('in_combat') is not False or attackers:
        return None
    if state['self'].get('health',0) < state['self'].get('max_health',0)*search_move_hp_ratio():
        return None
    checked = set()
    while True:
        units = jadefire_pack_units(state,ids,now=now)
        if units is None or any(occupied(u,self_guid) for u in units.values()):
            return None
        unchecked = ids - checked
        if not unchecked:
            return ids
        for guid in unchecked:
            ids.update(risks_for_unit(units[guid]))
        checked.update(unchecked)


def jadefire_review_approach(state, here, ps, risks, target, *, self_guid, now, neighbors_fn, assist_fn):
    if any(r.get('high_danger') or not r.get('fightable') for r in risks):
        return None
    def nearby(unit):
        ref=estimated_position(unit,now)[0]
        target_at=dict(unit,position=ref)
        return {r['neighbor'] for landing in (here,xyz(ps[-1]),ref) for r in
                neighbors_fn(state,target_at,landing,now,set(),True)} | {r['guid'] for r in assist_fn(unit)}
    ids={r['guid'] for r in risks} | ({target['guid']} if target else set())
    return jadefire_planned_pack(state,ids,self_guid=self_guid,now=now,risks_for_unit=nearby)


_FRIENDLY_FACTION_CACHE = None


def _is_friendly_horde_faction(faction_id, factions=None):
    if faction_id is None:
        return False
    global _FRIENDLY_FACTION_CACHE
    if factions is None:
        if _FRIENDLY_FACTION_CACHE is None:
            try:
                from agent_wow_surface_plan import load_faction_table
                fs = load_faction_table()
                _FRIENDLY_FACTION_CACHE = {
                    fid for fid, f in fs.items()
                    if (f[4] & 5) or any(x in (2, 76) for x in f[10:14])
                }
            except Exception:
                _FRIENDLY_FACTION_CACHE = {29, 35, 85}
        return int(faction_id) in _FRIENDLY_FACTION_CACHE
    f = factions.get(int(faction_id))
    return bool(f and ((f[4] & 5) or any(x in (2, 76) for x in f[10:14])))


def entry_allowed_by_config(o, plan=None, factions=None):
    cfg = P if plan is None else plan
    entry = o.get('entry') if isinstance(o, dict) else o
    if entry in (cfg.get('exclude_entries') or ()):
        return False
    if not cfg.get('use_entry_allowlist', True):
        if isinstance(o, dict):
            meta = (cfg.get('_world_rows_by_entry') or {}).get(entry) or {}
            if o.get('type_id', 3) != 3:
                return False
            if o.get('npc_flags', 0):
                return False
            if o.get('unit_flags', 0) & 0x102:
                return False
            ctype = o.get('type') if o.get('type') is not None else o.get('creature_type')
            if ctype is None:
                ctype = meta.get('type')
            if ctype == 8:
                return False
            max_hp = o.get('max_health')
            if max_hp is not None and max_hp <= 15:
                return False
            faction = o.get('faction') or meta.get('faction')
            if _is_friendly_horde_faction(faction, factions=factions):
                return False
        return True
    return entry in cfg.get('entries', (3248, 4127))


def candidate_identity(o, *, defending=False, player_level=None, blocker=False):
    lo,hi=P.get('level_band',(16,18))
    cur_lv=P.get('start_level',18) if player_level is None else player_level
    hunt_delta=max_target_level_delta()
    defend_delta=max_defend_level_delta()
    failed = P.get('_failed_targets', FAILED_TARGETS)
    rank = o.get('rank')
    if rank is None:
        rank = ((P.get('_world_rows_by_entry') or {}).get(o.get('entry')) or {}).get('rank', 0)
    if defending:
        lv=o.get('level',99)
        return (rank==0 and 1<=lv<=cur_lv+defend_delta
                and o.get('entry') not in (P.get('exclude_entries') or ())
                and o.get('health',0)>0 and o.get('guid') not in failed and not held(o,route))
    if P.get('no_flee_pursuit') and _unit_is_fleeing_or_low_hp(o):
        return False
    if P.get('skip_gray_mobs') and is_gray_mob(o.get('level',0),cur_lv):
        return False
    if o.get('level',99) > min(hi, cur_lv + hunt_delta):
        return False
    return ((entry_allowed_by_config(o) or jadefire_priority_caster(o) or (blocker and is_blocker_only_target(o)))
            and o.get('entry') not in (P.get('exclude_entries') or ()) and rank==0 and lo<=o['level']<=hi
            and o['health']>0 and o['guid'] not in failed and not held(o,route))

def allowed(o,pos,here,*,defending=False,player_level=None,allow_outside_here=False,blocker=False):
    band=P.get('target_band')
    radius=float(P.get('attack_radius',30))
    limit=max(radius,30.0) if defending else radius
    here_ok = True if allow_outside_here else inside(here)
    if not (candidate_identity(o,defending=defending,player_level=player_level,blocker=blocker) and here_ok and math.dist(here,pos)<=limit):
        return False
    if defending:
        return True
    return inside(pos) and (band is None or band[0]<=pos[0]<=band[1] and band[2]<=pos[1]<=band[3])
def field_path(here,ps):return inside(here) and all(inside(xyz(p)) for p in ps)
def field_move_params(here,chunk):
    if not field_path(here,chunk):raise RuntimeError('field surface outside rectangle')
    return {'points':chunk,'run':True}

MULTI_ATTACKER_FLOOR_RATIO = 0.35
MULTI_ATTACKER_ABORT_TARGET_RATIO = 0.20
MULTI_ATTACKER_LEVEL_DELTA = 2
RETREAT_FAST_CHUNK_YARDS = 30
RETREAT_HAMSTRING_CHUNK_YARDS = 14
MIGRATION_CHUNK_SEGMENT_YARDS = 12
MIGRATION_CHUNK_TOTAL_YARDS = 24
SEARCH_CHUNK_SEGMENT_YARDS = 12
SEARCH_CHUNK_TOTAL_YARDS = 18
SEARCH_OPEN_CHUNK_SEGMENT_YARDS = 12
SEARCH_OPEN_CHUNK_TOTAL_YARDS = 28
SEARCH_OPEN_CLEAR_RADIUS_YARDS = 40.0
APPROACH_CONTACT_CHUNK_YARDS = 10
LEGACY_CHUNK_YARDS = 7


def is_open_search_area(state, here, now, *, hostile=None, radius=SEARCH_OPEN_CLEAR_RADIUS_YARDS, self_guid=None):
    """True when no alive target-candidate or hostile creature is visible within `radius` yards."""
    if not state or not here:
        return False
    guid = str(self_guid or current_char_guid())
    cur_lv = (state.get('self') or {}).get('level')
    hostile_set = set(hostile) if hostile is not None else set()
    r = float(radius)
    for o in state.get('visible_objects', ()):
        if o.get('type_id') != 3 or (o.get('health') or 0) <= 0:
            continue
        if not o.get('movement') and not o.get('server_motion'):
            continue
        is_hostile = o.get('entry') in hostile_set
        is_target_mob = candidate_identity(o, defending=False, player_level=cur_lv) and not occupied(o, guid)
        if not (is_hostile or is_target_mob):
            continue
        pos, _ = estimated_position(o, now)
        if math.dist(pos[:3], here[:3]) <= r:
            return False
    return True


def move_chunk_caps(phase, spec=None, *, open_search=False):
    """Return (max_segment, max_total) bridge chunk bounds for a movement phase."""
    cfg = P if spec is None else spec
    if cfg.get('return_only'):
        return LEGACY_CHUNK_YARDS, LEGACY_CHUNK_YARDS
    overrides = cfg.get('move_chunk_yards') or {}
    if phase in overrides and isinstance(overrides[phase], (int, float)):
        tot = max(float(LEGACY_CHUNK_YARDS), min(float(RETREAT_FAST_CHUNK_YARDS), float(overrides[phase])))
        return min(12.0, tot), tot
    if phase == 'migration':
        return MIGRATION_CHUNK_SEGMENT_YARDS, MIGRATION_CHUNK_TOTAL_YARDS
    if phase == 'return_to_bounds':
        return SEARCH_CHUNK_SEGMENT_YARDS, SEARCH_CHUNK_TOTAL_YARDS
    if phase == 'search':
        if open_search and cfg.get('dynamic_search_chunks', True):
            return SEARCH_OPEN_CHUNK_SEGMENT_YARDS, SEARCH_OPEN_CHUNK_TOTAL_YARDS
        return SEARCH_CHUNK_SEGMENT_YARDS, SEARCH_CHUNK_TOTAL_YARDS
    if phase == 'approach':
        if cfg.get('engage_on_contact_trial'):
            return APPROACH_CONTACT_CHUNK_YARDS, APPROACH_CONTACT_CHUNK_YARDS
        return LEGACY_CHUNK_YARDS, LEGACY_CHUNK_YARDS
    return LEGACY_CHUNK_YARDS, LEGACY_CHUNK_YARDS


def should_cast_pre_retreat_hamstring(pos, safe_anchor, *, in_combat, min_anchor_distance=2.0):
    """Only cast pre_retreat Hamstring when actually moving away from the current spot.

    Standing stationary at safe_anchor and casting Hamstring repeatedly (e.g. from
    session_ending supervision loops) resets the server's damage leash timer while
    moving 0 yards (2026-12-01 sb_smoke_20261201_s1 postmortem).
    """
    if in_combat is not True or not pos or not safe_anchor:
        return False
    return math.dist(pos[:3], safe_anchor[:3]) > float(min_anchor_distance)


def resolve_guard_retreat_tail(spec):
    """Resolve optional Detour-verified anchor -> deeper guard refuge paths."""
    tail = (spec or {}).get('guard_retreat_tail')
    if isinstance(tail, dict) and tail.get('to_refuge'):
        to_ref = tail['to_refuge']
        from_ref = tail.get('from_refuge') or list(reversed(to_ref))
        return to_ref, from_ref
    svc = (spec or {}).get('town_service')
    if isinstance(svc, dict) and svc.get('to_vendor'):
        to_ref = svc['to_vendor']
        from_ref = svc.get('from_vendor') or list(reversed(to_ref))
        return to_ref, from_ref
    return None, None


def anchor_defense_target(state, self_guid, entries):
    """Bind only a single positively identified ordinary attacker at the anchor."""
    me=state.get('self') or {}
    if (not entries or me.get('in_combat') is not True or me.get('ghost')
            or (me.get('health') or 0)<=0 or state.get('errors')
            or not state.get('transport_poll',{}).get('caught_up')):
        return None
    ids=directed_attacker_ids(state,self_guid)
    attackers=active_attackers(state,self_guid)
    if len(ids)!=1 or len(attackers)!=1 or attackers[0]['guid'] not in ids:
        return None
    unit=attackers[0]
    if (unit.get('entry') not in entries or unit.get('rank',0)!=0
            or not 1<=(unit.get('level') or 0)<=(me.get('level') or 0)
            or not (unit.get('server_motion') or (unit.get('movement') or {}).get('position_xyzo'))):
        return None
    return unit


def guard_retreat_tail_options(spec):
    """Return behavior flags for guard_retreat_tail (guarded town vs open-field refuge)."""
    tail = (spec or {}).get('guard_retreat_tail')
    if isinstance(tail, dict) and tail.get('to_refuge'):
        guarded = bool(tail.get('guarded', True))
        default_settle = 25.0 if guarded else 10.0
        return {
            'guarded': guarded,
            'settle_seconds': float(tail.get('settle_seconds', default_settle)),
            'allow_self_defense': bool(tail.get('allow_self_defense', True)),
        }
    return {'guarded': True, 'settle_seconds': 25.0, 'allow_self_defense': True}


def defend_at_refuge(
    *,
    self_guid,
    get_pos,
    drain_fn,
    rpc_fn,
    stream_now_fn,
    fight_fn=fight,
    estimated_position_fn=estimated_position,
    combat_tick_fn=None,
    max_fights=4,
    total_budget_seconds=65.0,
    approach_wait_seconds=12.0,
    melee_range=6.5,
    clock=time.monotonic,
    sleep=time.sleep,
):
    """Bounded last-stand self-defense at a verified refuge when a chaser refuses to evade.

    Standing passively at an unguarded refuge while an 8 yd/s or ranged-casting chaser
    refreshes its own leash guarantees death (2026-12-01 sb_smoke_r2_20261201_s1).
    Only invoked AFTER full retreat + tail sprint + settle failed to clear combat.
    """
    t0 = clock()
    deadline = t0 + float(total_budget_seconds)
    rec = {
        'status': 'started',
        'fights': [],
        'kills': 0,
        'cleared_combat': False,
        'min_hp': None,
        'elapsed_s': 0.0,
    }

    def observe():
        st = drain_fn()
        me = (st or {}).get('self') or {}
        hp = me.get('health')
        if isinstance(hp, (int, float)):
            rec['min_hp'] = int(hp) if rec['min_hp'] is None else min(rec['min_hp'], int(hp))
        if (hp is not None and hp <= 0) or me.get('ghost'):
            raise RuntimeError('corpse recovery required')
        in_c = me.get('in_combat') is not False or bool(active_attackers(st, self_guid))
        return st, me, in_c

    def living_scored(st):
        here = list(get_pos()[:3])
        now_ms = stream_now_fn()
        scored = []
        for unit in active_attackers(st, self_guid):
            if (unit.get('health') or 0) <= 0:
                continue
            pos, _ = estimated_position_fn(unit, now_ms)
            dist = math.dist(here, pos[:3])
            scored.append((dist, unit, pos))
        scored.sort(key=lambda item: item[0])
        return here, scored

    while clock() < deadline and len(rec['fights']) < int(max_fights):
        st, _me, in_combat = observe()
        if not in_combat:
            rec['cleared_combat'] = True
            rec['status'] = 'combat_cleared'
            break
        here, scored = living_scored(st)
        in_reach = [(u.get('health') or 999999, dist, u, pos) for dist, u, pos in scored if dist <= melee_range]
        if not in_reach:
            # Wait boundedly for a chaser (e.g. Lizard Bolt caster walking in between casts)
            # to either evade or enter melee range at the verified refuge.
            wait_end = min(deadline, clock() + float(approach_wait_seconds))
            faced_guid = None
            while clock() < wait_end:
                st, _me, in_combat = observe()
                if not in_combat:
                    rec['cleared_combat'] = True
                    rec['status'] = 'combat_cleared'
                    break
                here, scored = living_scored(st)
                in_reach = [(u.get('health') or 999999, dist, u, pos) for dist, u, pos in scored if dist <= melee_range]
                if in_reach:
                    break
                if scored and scored[0][1]['guid'] != faced_guid:
                    dx = scored[0][2][0] - here[0]
                    dy = scored[0][2][1] - here[1]
                    if math.hypot(dx, dy) >= 0.05:
                        try:
                            rpc_fn('bridge.face', {'angle': float(math.atan2(dy, dx) % (2 * math.pi))})
                            faced_guid = scored[0][1]['guid']
                        except Exception:
                            pass
                sleep(0.25)
            if rec['cleared_combat']:
                break
            if not in_reach:
                rec['status'] = 'no_attacker_in_melee'
                break
        _, dist_before, tgt, _ = min(in_reach, key=lambda item: (item[0], item[1]))
        fight_budget = max(5.0, min(30.0, deadline - clock()))
        phase, _ = fight_fn(
            rpc_fn,
            drain_fn,
            tgt['guid'],
            list(get_pos()[:3]),
            stream_now_fn,
            budget=fight_budget,
            start_range=melee_range,
            on_combat_tick=combat_tick_fn,
        )
        outcome = (phase or {}).get('outcome')
        rec['fights'].append({
            'guid': tgt['guid'],
            'entry': tgt.get('entry'),
            'level': tgt.get('level'),
            'hp_before': tgt.get('health'),
            'distance_before': round(dist_before, 2),
            'outcome': outcome,
        })
        if outcome == 'target_dead':
            rec['kills'] += 1
        sleep(0.15)

    st, _me, in_combat = observe()
    if not in_combat:
        rec['cleared_combat'] = True
        rec['status'] = 'combat_cleared'
    elif rec['status'] == 'started':
        rec['status'] = 'combat_persisted_after_defense'
    rec['elapsed_s'] = round(max(0.0, clock() - t0), 2)
    return rec


def retreat_through_guard_tail(
    *,
    to_refuge,
    from_refuge,
    safe_anchor,
    self_guid,
    get_pos,
    set_pos,
    drain_fn,
    follow_path_fn,
    record_move_fn=None,
    settle_seconds=25.0,
    guarded=True,
    defend_fn=None,
    estimated_position_fn=estimated_position,
    stream_now_fn=None,
    get_last_solved_info_fn=None,
    clock=time.monotonic,
    sleep=time.sleep,
):
    """When still in combat at safe_anchor, sprint deeper into guard cover to break ranged/chaser aggro, then return."""
    t0 = clock()
    anchor_xyz = [float(v) for v in safe_anchor[:3]]
    refuge_end = [float(v) for v in to_refuge[-1][:3]]
    rec = {
        'status': 'started',
        'chunks_out': 0,
        'chunks_back': 0,
        'cleared_combat': False,
        'returned_to_anchor': False,
        'min_hp': None,
        'elapsed_s': 0.0,
    }

    def _solved_info():
        if get_last_solved_info_fn is not None:
            return get_last_solved_info_fn()
        return getattr(follow_path_fn, 'last_solved_info', None)

    def observe():
        st = drain_fn()
        me = (st or {}).get('self') or {}
        hp = me.get('health')
        if isinstance(hp, (int, float)):
            rec['min_hp'] = int(hp) if rec['min_hp'] is None else min(rec['min_hp'], int(hp))
        if (hp is not None and hp <= 0) or me.get('ghost'):
            raise RuntimeError('corpse recovery required')
        in_c = me.get('in_combat') is not False or bool(active_attackers(st, self_guid))
        return st, me, in_c

    here = list(get_pos()[:3])
    traversed_out = [list(here)]
    st, _, in_combat = observe()
    if not in_combat:
        rec['status'] = 'already_clear'
        rec['cleared_combat'] = True
        rec['returned_to_anchor'] = math.dist(here, anchor_xyz) <= 0.2
        rec['elapsed_s'] = round(max(0.0, clock() - t0), 2)
        return rec

    reached_end = False
    last_out_solved = None
    chunks_out = return_chunks(
        points(to_refuge), here, refuge_end,
        max_segment=12, max_total=RETREAT_FAST_CHUNK_YARDS,
    )
    for chunk in chunks_out:
        st, _, in_combat = observe()
        if not in_combat:
            break
        here = list(get_pos()[:3])
        assert _chunk_ok(chunk, here)
        reply = follow_path_fn(chunk)
        land = (reply.get('result') or {}).get('submittedPosition')
        if not land:
            raise RuntimeError('guard refuge recovery command not accepted')
        actual = list(land[:3])
        set_pos(land)
        rec['chunks_out'] += 1
        for pt in chunk:
            traversed_out.append([float(pt['x']), float(pt['y']), float(pt['z'])])
        traversed_out.append(list(actual))
        if record_move_fn is not None:
            record_move_fn('recovery_guard_tail', here, chunk, actual)
        last_out_solved = _solved_info()
        expected_end = expected_landing_endpoint(chunk, last_out_solved)
        if math.dist(actual, expected_end) > 0.15:
            raise RuntimeError('partial guard refuge endpoint; retain owner')
        here = actual
    if (
        math.dist(here, refuge_end) <= 0.2
        or (
            math.hypot(here[0] - refuge_end[0], here[1] - refuge_end[1]) <= 0.2
            and math.dist(here, expected_solved_endpoint(refuge_end, last_out_solved)) <= 0.2
        )
    ):
        reached_end = True

    # Wait boundedly inside guard cover for combat to clear (guards kill / visibility drop).
    wait_until = clock() + float(settle_seconds)
    while True:
        st, _, in_combat = observe()
        if not in_combat:
            rec['cleared_combat'] = True
            break
        if not guarded and defend_fn is not None and stream_now_fn is not None:
            cur_pos = list(get_pos()[:3])
            now_ms = stream_now_fn()
            if any(
                (u.get('health') or 0) > 0
                and math.dist(cur_pos, estimated_position_fn(u, now_ms)[0][:3]) <= 6.5
                for u in active_attackers(st, self_guid)
            ):
                break
        if clock() >= wait_until:
            break
        sleep(0.4)

    if not rec['cleared_combat'] and defend_fn is not None:
        def_rec = defend_fn()
        rec['refuge_defense'] = def_rec
        st, _, in_combat = observe()
        if not in_combat:
            rec['cleared_combat'] = True

    if not rec['cleared_combat']:
        rec['status'] = 'combat_persisted_at_refuge'
        rec['elapsed_s'] = round(max(0.0, clock() - t0), 2)
        return rec

    # Walk cleanly back to safe_anchor once out of combat.
    here = list(get_pos()[:3])
    if math.dist(here, anchor_xyz) > 0.15:
        back_pts = from_refuge if (reached_end and from_refuge) else list(reversed(traversed_out))
        chunks_back = return_chunks(
            points(back_pts), here, anchor_xyz,
            max_segment=12, max_total=RETREAT_FAST_CHUNK_YARDS,
        )
        for chunk in chunks_back:
            st, _, in_combat = observe()
            if in_combat:
                rec['status'] = 'reaggro_returning_from_refuge'
                rec['elapsed_s'] = round(max(0.0, clock() - t0), 2)
                return rec
            here = list(get_pos()[:3])
            assert _chunk_ok(chunk, here)
            reply = follow_path_fn(chunk)
            land = (reply.get('result') or {}).get('submittedPosition')
            if not land:
                raise RuntimeError('guard refuge return command not accepted')
            actual = list(land[:3])
            set_pos(land)
            rec['chunks_back'] += 1
            if record_move_fn is not None:
                record_move_fn('recovery_guard_return', here, chunk, actual)
            expected_end = expected_landing_endpoint(chunk, _solved_info())
            if math.dist(actual, expected_end) > 0.15:
                raise RuntimeError('partial guard refuge return endpoint; retain owner')
            here = actual

    rec['returned_to_anchor'] = math.dist(get_pos()[:3], anchor_xyz) <= 0.2
    rec['status'] = 'cleared_and_returned' if rec['returned_to_anchor'] else 'cleared_not_at_anchor'
    rec['elapsed_s'] = round(max(0.0, clock() - t0), 2)
    return rec


def combat_floor():
    if 'combat_floor' in P:
        return int(P['combat_floor'])
    return 100 if P.get('progression') else 220


def post_kill_anti_burst_floor(max_hp, base_floor=None):
    """Extreme anti-burst floor for finishing a remaining single ordinary mob after a 1v2 kill."""
    floor = max(220, int(round(max_hp * 0.15))) if int(max_hp or 0) > 0 else 220
    if base_floor is not None:
        return min(int(base_floor), floor)
    return floor


def should_handoff_post_kill_attacker(state, *, self_guid, encounter_fn, base_floor, active_auras=None, latched_stand_and_fight=False):
    """Decide whether to immediately hand off to remaining in-combat attacker(s) after a kill.

    Normal case: HP > base_floor and encounter is eligible.
    1v2->1v1 low-HP finish case: if only 1 legal ordinary mob remains (rank==0, <= self+max_defend_level_delta),
    keep fighting as long as HP is above the anti-burst floor max(220, 0.15*max_hp) OR above the mob's HP.
    Slowed/snared stand-and-fight case: if slowed/snared (or latched for this combat) and all attackers are killable
    ordinary mobs, never turn our back to flee — continue fighting.
    """
    me = (state or {}).get('self') or {}
    if me.get('ghost') or (me.get('health') or 0) <= 0:
        return False, False
    stand_slow, _ = should_stand_and_fight_slowed(
        state, self_guid=self_guid, active_auras=active_auras, latched=latched_stand_and_fight,
    )
    if stand_slow:
        return True, True
    if not encounter_fn(state, None):
        return False, False
    self_hp = int(me.get('health') or 0)
    if self_hp > int(base_floor):
        return True, False
    rem_ids = directed_attacker_ids(state, self_guid)
    rem_units = active_attackers(state, self_guid)
    if len(rem_ids) == 1 and len(rem_units) == 1:
        u = rem_units[0]
        self_lv = int(me.get('level') or 0)
        u_lv = int(u.get('level') or 0)
        u_rank = int(u.get('rank') or 0)
        u_hp = int(u.get('health') or 0)
        max_hp = int(me.get('max_health') or self_hp or 0)
        anti_burst = post_kill_anti_burst_floor(max_hp, base_floor=base_floor)
        legal_ordinary = (u_rank == 0 and 1 <= u_lv <= self_lv + max_defend_level_delta())
        if legal_ordinary and (self_hp > anti_burst or (u_hp > 0 and self_hp > u_hp)):
            return True, True
    return False, False


def effective_combat_floor(state, base_floor, self_guid=None):
    """Raise the combat retreat HP floor only when facing > max_simultaneous_attackers (3+围攻).

    For legal 1v2 ordinary fights (<= max_simultaneous_attackers, no elite, <= self+multi_attacker_max_level_delta),
    keep a low anti-burst floor (<= 20% max_hp, capped at base_floor) instead of raising to multi_attacker_floor_ratio.
    """
    guid = str(self_guid or current_char_guid())
    attackers = directed_attacker_ids(state, guid)
    if len(attackers) < 2:
        return int(base_floor), False
    me = (state or {}).get('self') or {}
    max_hp = int(me.get('max_health') or 0)
    max_att = max_simultaneous_attackers()
    if len(attackers) <= max_att:
        self_lv = int(me.get('level') or 0)
        multi_delta = multi_attacker_max_level_delta()
        units_by_guid = {o['guid']: o for o in (state or {}).get('visible_objects', ())}
        att_objs = [units_by_guid.get(g) or {} for g in attackers]
        any_elite = any(int(u.get('rank') or 0) > 0 for u in att_objs)
        max_att_lv = max((int(u.get('level') or 0) for u in att_objs), default=0)
        if not any_elite and max_att_lv <= self_lv + multi_delta and max_hp > 0:
            low_1v2_floor = min(int(base_floor), max(120, int(round(max_hp * 0.20))))
            return low_1v2_floor, True
        return int(base_floor), True
    ratio = multi_attacker_floor_ratio()
    raised = max(int(base_floor), int(round(max_hp * ratio))) if max_hp > 0 else int(base_floor)
    return raised, True

def jadefire_caster_pull_health(state):
    me = state['self']
    return me['health'] >= .80 * me['max_health'] and me['health'] > combat_floor()


def jadefire_caster_partner_ids(state, target, now):
    if not (target and jadefire_priority_caster(target) and P.get('bounded_add_trial')
            and max_simultaneous_attackers() >= 2 and not state.get('errors')
            and state.get('transport_poll', {}).get('caught_up')):
        return set()
    me = state['self']
    if me.get('in_combat') is not True and not jadefire_caster_pull_health(state):
        return set()
    directed = directed_attacker_ids(state, current_char_guid())
    return {u['guid'] for u in state['visible_objects'] if u['guid'] != target['guid']
            and jadefire_priority_caster(u) and u.get('movement')
            and (u['guid'] in directed or not occupied(u,current_char_guid()))
            and candidate_identity(u, defending=True, player_level=me['level'])
            and not estimated_position(u,now)[1].startswith('unsupported')}


def scan_candidates(state, here, now, excluded, retry_at, clock):
    view=[]
    self_guid=current_char_guid()
    cur_lv=(state.get('self') or {}).get('level')
    for o in state['visible_objects']:
        caster = jadefire_priority_caster(o)
        if (not (entry_allowed_by_config(o) or caster)
                or not o.get('movement') or occupied(o,self_guid) or o['guid'] in excluded or clock<retry_at.get(o['guid'],0)):continue
        if caster and not jadefire_caster_pull_health(state):continue
        pos,source=estimated_position(o,now)
        distance=math.dist(pos,here)
        scan_radius = P.get('attack_radius',30) if caster else P.get('preferred_scan_radius',30)
        if distance<=scan_radius and allowed(o,pos,here,player_level=cur_lv):view.append((distance,o,pos,source))
    return view

def neighbor_xy(state, now):
    points=[]
    cur_lv=(state.get('self') or {}).get('level')
    for o in state['visible_objects']:
        if not candidate_identity(o, player_level=cur_lv):continue
        if not o.get('server_motion') and not (o.get('movement') or {}).get('position_xyzo'):continue
        pos,_=estimated_position(o,now)
        points.append(pos[:2])
    return points

def search_boundary(state, here, healthy, scan):
    if not healthy(state):return 'unsafe',[]
    view=scan(state,here)
    return ('select' if view else 'continue'),view

def survey_score(state, here, edge, now, radius):
    scores=[]
    cur_lv=(state.get('self') or {}).get('level')
    for o in state['visible_objects']:
        if not entry_allowed_by_config(o) or not candidate_identity(o, player_level=cur_lv):continue
        # Hints are optional; movement metadata alone is not position evidence.
        if not o.get('server_motion') and not (o.get('movement') or {}).get('position_xyzo'):continue
        pos,_=estimated_position(o,now)
        distance=math.dist(here,pos)
        if not 30<distance<=radius or not allowed(o,pos,pos,player_level=cur_lv):continue
        end_distance=math.dist(edge['path'][-1],pos)
        if end_distance<distance:scores.append(end_distance)
    return min(scores,default=math.inf)

def reviewed_exit_risks(state, here, ps, target, hostile, now, attackers, endpoint):
    risks=assess(
        state,here,ps,None,hostile,now,attackers-{target['guid']},
        max_level_delta=max_target_level_delta(),
        max_defend_level_delta=max_defend_level_delta(),
    )
    if P.get('engage_on_contact_trial'):
        return [r for r in risks if r['blocked'] and r['guid']!=target['guid']]
    refs=[estimated_position(target,now+offset)[0] for offset in (0,2000)]
    checks=[shape(ps,here,ref,endpoint) for ref in refs]
    if all(ok for ok,_ in checks):
        return [r for r in risks if r['blocked'] and r['guid']!=target['guid']]
    return [{'guid':target['guid'],'blocked':True,'reason':'exit does not separate from current and predicted target',
             'shape_now':checks[0][1],'shape_plus_2s':checks[1][1]}]+[r for r in risks if r['blocked']]

def validate_escape_points(ps, origin, endpoint):
    if not ps or math.dist(xyz(ps[0]),origin[:3])>.1 or math.dist(xyz(ps[-1]),endpoint[:3])>.1:
        return False
    try:
        return_chunks(ps,origin[:3],endpoint[:3])
    except ValueError:
        return False
    here=list(origin[:3])
    chunks=_chunks(ps,here)
    if not chunks:
        return False
    for chunk in chunks:
        if not _chunk_ok(chunk,here):
            return False
        here=xyz(chunk[-1])
    return math.dist(here,endpoint[:3])<=.1

def build_reviewed_node_returns(spec):
    base=spec.get('base') or {}
    back=base.get('back') or []
    goal=base.get('goal')
    if not back or not goal:
        return []
    endpoint=back[-1]
    if math.dist(goal,back[0])>.15 or math.dist(back[-1],endpoint)>.15:
        return []
    nodes=[list(goal[:3])]
    raw_edges=[]
    if spec.get('cycle_patrol'):
        raw_edges=spec.get('edges') or [dict(id=str(i),path=leg) for i,leg in enumerate(spec.get('legs') or [])]
        for edge in raw_edges:
            leg=edge.get('path') or []
            if len(leg)<2:
                continue
            for pt in (leg[0],leg[-1]):
                if not any(math.dist(pt,n)<=.15 for n in nodes):
                    nodes.append(list(pt[:3]))
    def node_index(pt):
        for idx,node in enumerate(nodes):
            if math.dist(pt,node)<=.15:
                return idx
        return None
    adj={idx:[] for idx in range(len(nodes))}
    for edge in raw_edges:
        leg=edge.get('path') or []
        if len(leg)<2:
            continue
        u,v=node_index(leg[0]),node_index(leg[-1])
        if u is not None and v is not None and u!=v:
            dist=sum(math.dist(a,z) for a,z in zip(leg,leg[1:]))
            adj[u].append((v,dist,leg))
    best={0:(0.0,[list(goal[:3])])}
    changed=True
    while changed:
        changed=False
        for u in range(len(nodes)):
            for v,dist,leg in adj[u]:
                if v in best:
                    cand_dist=dist+best[v][0]
                    if u not in best or cand_dist<best[u][0]-1e-6:
                        best[u]=(cand_dist,leg+best[v][1][1:])
                        changed=True
    returns=[]
    for u,(dist,path_to_goal) in sorted(best.items()):
        full=path_to_goal+back[1:]
        if validate_escape_points(points(full),nodes[u],endpoint):
            returns.append({
                'node':nodes[u],
                'path':full,
                'to_goal_yards':round(dist,2),
                'source':'reviewed_goal_return' if u==0 else 'reviewed_patrol_node_return',
            })
    for idx,entry in enumerate(spec.get('reviewed_returns') or ()):
        if not isinstance(entry,dict):
            continue
        raw_path=entry.get('path') or []
        if len(raw_path)<2:
            continue
        path_xyz=[xyz(p) for p in raw_path]
        node=xyz(entry.get('node') or path_xyz[0])
        if math.dist(node,path_xyz[0])>.15:
            continue
        if math.dist(path_xyz[-1],endpoint)<=.15:
            full=path_xyz
            to_goal=sum(math.dist(a,b) for a,b in zip(path_xyz,path_xyz[1:]))
        elif math.dist(path_xyz[-1],goal)<=.15:
            full=path_xyz+back[1:]
            to_goal=sum(math.dist(a,b) for a,b in zip(path_xyz,path_xyz[1:]))
        else:
            continue
        if validate_escape_points(points(full),node,endpoint):
            returns.append({
                'node':list(node[:3]),
                'path':full,
                'to_goal_yards':round(to_goal,2),
                'source':str(entry.get('source') or f'reviewed_stage_return_{idx}'),
            })
    return returns

def prune_escape_self_loops(ps, origin, endpoint, *, match_tol=1.5, max_dz=0.5, min_trim=4):
    """Collapse internal self-loops in an escape trail using O(n) spatial grid lookup.

    Walks forward from origin; whenever the trail revisits a spot within `match_tol`
    (horizontal) and `max_dz` (vertical) at a much later index, jumps directly to the
    furthest matching index. The resulting path is strictly verified with
    `validate_escape_points` before being returned.
    """
    if not ps or len(ps) < min_trim + 2:
        return None
    orig = xyz(origin)
    anc = xyz(endpoint)
    pts = [xyz(p) for p in ps]
    if math.dist(pts[0], orig) > 0.15 or math.dist(pts[-1], anc) > 0.15:
        return None
    n = len(pts)
    cell = max(0.5, float(match_tol))
    tol_sq = float(match_tol) * float(match_tol)
    buckets = {}
    for idx, p in enumerate(pts):
        key = (int(math.floor(p[0] / cell)), int(math.floor(p[1] / cell)))
        buckets.setdefault(key, []).append(idx)
    kept = [0]
    i = 0
    while i < n - 1:
        px, py, pz = pts[i]
        cx = int(math.floor(px / cell))
        cy = int(math.floor(py / cell))
        best = i + 1
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for j in reversed(buckets.get((cx + dx, cy + dy), ())):
                    if j <= best:
                        break
                    qx, qy, qz = pts[j]
                    if (px - qx) * (px - qx) + (py - qy) * (py - qy) <= tol_sq and abs(pz - qz) <= max_dz:
                        best = j
                        break
        kept.append(best)
        i = best
    if len(kept) > n - int(min_trim):
        return None
    cand = [dict(zip(('x', 'y', 'z'), orig))] + [dict(ps[k]) for k in kept[1:]]
    if validate_escape_points(cand, orig, anc):
        return cand
    return None

def compact_escape(escape, actual, endpoint, state, assess_fn, node_returns, *, match_tol=.4, min_trim=4):
    if not escape or not escape.get('points'):
        return escape,None
    ps=escape['points']
    if math.dist(xyz(ps[0]),actual[:3])>.15 or math.dist(xyz(ps[-1]),endpoint[:3])>.15:
        return escape,None
    before_len=len(ps)
    candidates=[]
    for idx in range(len(ps)-2,min_trim-1,-1):
        if math.dist(xyz(ps[idx]),actual[:3])<=match_tol:
            cand=[dict(zip(('x','y','z'),actual[:3]))]+ps[idx+1:]
            if len(cand)<before_len:
                candidates.append((len(cand),'loop_pruned_escape',cand))
            break
    for loop_tol in (0.5, 1.5):
        pruned=prune_escape_self_loops(ps,actual,endpoint,match_tol=loop_tol,min_trim=min_trim)
        if pruned and len(pruned)<before_len:
            candidates.append((len(pruned),'self_loop_pruned_escape',pruned))
    for entry in node_returns or ():
        if math.dist(actual[:3],entry['node'])<=match_tol:
            cand=points([actual[:3]]+entry['path'][1:])
            if len(cand)<before_len:
                candidates.append((len(cand),entry['source'],cand))
    candidates.sort(key=lambda item:(item[0],0 if item[1].startswith('reviewed_') else 1))
    for after_len,source,cand in candidates:
        if validate_escape_points(cand,actual,endpoint) and assess_fn(state,actual[:3],cand):
            rebound={**escape,'origin':list(actual[:3]),'points':cand,'safe_anchor':list(endpoint[:3]),'source':source}
            info={'before_len':before_len,'after_len':after_len,'trimmed':before_len-after_len,'source':source,'origin':list(actual[:3])}
            return rebound,info
    return escape,None


def escape_geometry_metrics(ps, origin, anchor, *, stride=6.0):
    """Audit an escape route for zigzags, hairpin turns, backward loops, and detour bloat."""
    orig = xyz(origin)
    anc = xyz(anchor)
    pts = [orig] + [xyz(p) for p in (ps or ())]
    straight = math.dist(orig, anc)
    if len(pts) < 2:
        return {
            'length': 0.0, 'straight': round(straight, 1), 'detour_ratio': 1.0,
            'excess_yards': 0.0, 'max_away_yards': 0.0, 'sharp_turns': 0,
            'min_cos': 1.0, 'crooked': False, 'bloated': False, 'needs_straightening': False,
        }
    length = 0.0
    min_d = math.hypot(pts[0][0] - anc[0], pts[0][1] - anc[1])
    max_away = 0.0
    for a, b in zip(pts, pts[1:]):
        length += math.dist(a, b)
        d = math.hypot(b[0] - anc[0], b[1] - anc[1])
        if d < min_d:
            min_d = d
        elif d - min_d > max_away:
            max_away = d - min_d
    sampled = [pts[0]]
    for p in pts[1:]:
        if math.hypot(p[0] - sampled[-1][0], p[1] - sampled[-1][1]) >= stride:
            sampled.append(p)
    if math.hypot(pts[-1][0] - sampled[-1][0], pts[-1][1] - sampled[-1][1]) >= 2.0:
        sampled.append(pts[-1])
    sharp = 0
    min_cos = 1.0
    for a, b, c in zip(sampled, sampled[1:], sampled[2:]):
        v1 = (b[0] - a[0], b[1] - a[1])
        v2 = (c[0] - b[0], c[1] - b[1])
        n1 = math.hypot(*v1)
        n2 = math.hypot(*v2)
        if n1 > 1.0 and n2 > 1.0:
            cos_t = (v1[0] * v2[0] + v1[1] * v2[1]) / (n1 * n2)
            if cos_t < min_cos:
                min_cos = cos_t
            if cos_t < -0.15:
                sharp += 1
    detour = (length / straight) if straight > 1.0 else 1.0
    excess = max(0.0, length - straight)
    crooked = bool(sharp > 0 or max_away > 12.0)
    bloated = bool(straight >= 25.0 and length > max(straight * 1.32, straight + 45.0))
    return {
        'length': round(length, 1),
        'straight': round(straight, 1),
        'detour_ratio': round(detour, 2),
        'excess_yards': round(excess, 1),
        'max_away_yards': round(max_away, 1),
        'sharp_turns': sharp,
        'min_cos': round(min_cos, 2),
        'crooked': crooked,
        'bloated': bloated,
        'needs_straightening': bool(crooked or bloated),
    }


def in_escape_corridor(ps, bounds, back, *, bounds_pad=25.0, back_pad=55.0):
    """Ensure a candidate escape stays inside the stage hunting bounds (single rect or rect list) or verified back corridor."""
    if not ps:
        return False
    if not bounds and not back:
        return True
    rects = []
    if bounds:
        if len(bounds) == 4 and all(isinstance(v, (int, float)) for v in bounds):
            rects = [bounds]
        elif isinstance(bounds, (list, tuple)):
            rects = [r for r in bounds if isinstance(r, (list, tuple)) and len(r) == 4]
    back_samples = []
    if back:
        back_xyz = [xyz(p) for p in back]
        back_samples = back_xyz[::4]
        if not back_samples or back_samples[-1] != back_xyz[-1]:
            back_samples.append(back_xyz[-1])
    pad_sq = back_pad * back_pad
    for raw_pt in ps:
        px, py = xyz(raw_pt)[:2]
        if rects and any(
            (r[0] - bounds_pad) <= px <= (r[1] + bounds_pad)
            and (r[2] - bounds_pad) <= py <= (r[3] + bounds_pad)
            for r in rects
        ):
            continue
        if back_samples and any((px - bx) ** 2 + (py - by) ** 2 <= pad_sq for bx, by, _ in back_samples):
            continue
        return False
    return True


def _straight_segment_in_corridor(a, b, bounds, route_back):
    """Quick corridor check along straight-line interior samples from a to b."""
    if not bounds and not route_back:
        return True
    ax, ay, az = xyz(a)
    bx, by, bz = xyz(b)
    dist_xy = math.hypot(bx - ax, by - ay)
    steps = max(6, int(math.ceil(dist_xy / 15.0)))
    samples = [
        [ax + (bx - ax) * (i / steps), ay + (by - ay) * (i / steps), az + (bz - az) * (i / steps)]
        for i in range(1, steps)
    ]
    return in_escape_corridor(samples, bounds, route_back, bounds_pad=10.0, back_pad=30.0)


def escape_shortcut_targets(actual, anchor, route_back, reviewed_returns=None, current_escape=None, *, max_direct_yards=450.0, min_direct_yards=2.0, validate_escape_tails=False, bounds=None):
    """Build prioritized, deduplicated targets for straightening an escape route to anchor.

    When `bounds` is provided, targets whose straight connector stays inside the
    verified bounds/back corridor are ranked ahead of cross-corridor targets (e.g.
    across city walls or enemy flight masters) so nearby in-corridor reviewed
    returns are never starved by unreachable direct-anchor / back-corridor nodes.
    """
    act = xyz(actual)
    anc = xyz(anchor)
    raw = []
    d_anc = math.dist(act, anc)
    if float(min_direct_yards) < d_anc <= max_direct_yards:
        raw.append({'node': anc, 'tail': [], 'est_len': d_anc, 'source': 'direct_anchor'})

    for item in reviewed_returns or ():
        node = xyz(item['node'])
        path = [xyz(p) for p in (item.get('path') or ())]
        if not path:
            continue
        rem = sum(math.dist(a, b) for a, b in zip(path, path[1:]))
        raw.append({'node': node, 'tail': path[1:], 'est_len': math.dist(act, node) + rem, 'source': item.get('source', 'reviewed_return')})

    if route_back and len(route_back) >= 2:
        b_xyz = [xyz(p) for p in route_back]
        rem_dist = [0.0] * len(b_xyz)
        for i in range(len(b_xyz) - 2, -1, -1):
            rem_dist[i] = rem_dist[i + 1] + math.dist(b_xyz[i], b_xyz[i + 1])
        back_fracs = (0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9) if validate_escape_tails else (0.0, 0.2, 0.4, 0.6, 0.8)
        for frac in back_fracs:
            idx = min(len(b_xyz) - 2, int(len(b_xyz) * frac))
            node = b_xyz[idx]
            if math.dist(act, node) <= 2.0:
                continue
            raw.append({
                'node': node,
                'tail': b_xyz[idx + 1:],
                'est_len': math.dist(act, node) + rem_dist[idx],
                'source': f'back_node_{int(frac * 100)}',
            })

    if validate_escape_tails and reviewed_returns:
        # In repair mode (e.g. after a steep-slope fall/slide detour), also sample
        # intermediate gentle/corridor waypoints along nearby reviewed patrol returns
        # so multi-azimuth bypass options exist around steep hills.
        for r_idx, item in enumerate(reviewed_returns):
            path = [xyz(p) for p in (item.get('path') or ())]
            if len(path) < 12:
                continue
            if math.dist(act, path[0]) > 220.0:
                continue
            rem_p = [0.0] * len(path)
            for i in range(len(path) - 2, -1, -1):
                rem_p[i] = rem_p[i + 1] + math.dist(path[i], path[i + 1])
            walked = 0.0
            last_emit = 0.0
            for idx in range(1, len(path) - 1):
                walked += math.dist(path[idx - 1], path[idx])
                if walked > 140.0:
                    break
                if walked - last_emit < 35.0:
                    continue
                node = path[idx]
                if math.dist(act, node) <= 4.0:
                    continue
                last_emit = walked
                raw.append({
                    'node': node,
                    'tail': path[idx + 1:],
                    'est_len': math.dist(act, node) + rem_p[idx],
                    'source': f"reviewed_mid_{r_idx}_{idx}",
                })

    cur_pts = [xyz(p) for p in ((current_escape or {}).get('points') or ())]
    if len(cur_pts) >= 24:
        rem_cur = [0.0] * len(cur_pts)
        for i in range(len(cur_pts) - 2, -1, -1):
            rem_cur[i] = rem_cur[i + 1] + math.dist(cur_pts[i], cur_pts[i + 1])
        start_idx = max(8, len(cur_pts) // 4)
        for frac in (0.45, 0.65, 0.82):
            idx = max(start_idx, min(len(cur_pts) - 2, int(len(cur_pts) * frac)))
            node = cur_pts[idx]
            if math.dist(act, node) <= 8.0 or math.dist(node, anc) >= d_anc:
                continue
            tail_xyz = cur_pts[idx + 1:]
            if validate_escape_tails and not validate_escape_points(points([node] + tail_xyz), node, anc):
                continue
            raw.append({
                'node': node,
                'tail': tail_xyz,
                'est_len': math.dist(act, node) + rem_cur[idx],
                'source': f'escape_bypass_{int(frac * 100)}',
            })

    check_corr = bool(bounds)
    for item in raw:
        item['in_corridor'] = _straight_segment_in_corridor(act, item['node'], bounds, route_back) if check_corr else True

    raw.sort(key=lambda item: (
        0 if item['in_corridor'] else 1,
        item['est_len'] - (5.0 if item['source'] == 'direct_anchor' else 0.0),
    ))
    dedup_radius = 10.0 if validate_escape_tails else 12.0
    dedup = []
    for item in raw:
        if any(math.dist(item['node'], prev['node']) <= dedup_radius for prev in dedup):
            continue
        dedup.append(item)
    return dedup


def _endpoint_projection_ok(req, proj):
    """Mirror AgentWowNav endpointProjectionOk: strict XY (<=0.6yd) allows <=2.5yd steep-slope voxel Z."""
    dxy = math.hypot(proj[0] - req[0], proj[1] - req[1])
    dz = abs(proj[2] - req[2])
    if dxy <= 0.6:
        return dz <= 2.5
    return math.hypot(dxy, dz) <= 1.0


def _densify_nav_connector(backend, start, destination, raw):
    samples = (raw or {}).get('surface_samples')
    st = xyz(start)
    dst = xyz(destination)
    if (
        not samples
        or not _endpoint_projection_ok(st, samples[0])
        or not _endpoint_projection_ok(dst, samples[-1])
    ):
        raise RuntimeError('endpoint projection >1')
    waypoints = [list(p[:3]) for p in samples]
    # Replace XY-coincident Detour voxel endpoints with the live ground-snapped start/destination
    # so densification never emits a synthetic vertical-only seam (dxy < 0.001, |dz| > 0.55).
    while len(waypoints) > 1 and math.hypot(waypoints[0][0] - st[0], waypoints[0][1] - st[1]) < 0.05:
        waypoints.pop(0)
    if waypoints and math.hypot(waypoints[-1][0] - dst[0], waypoints[-1][1] - dst[1]) < 0.05:
        waypoints[-1] = list(dst)
    densify_fn = getattr(backend, '_densify', session.PureNetworkBackend._densify)
    path = [dict(zip(('x', 'y', 'z'), st))] + densify_fn(
        dict(raw, waypoints=waypoints), st, slope_tolerance=0.7
    )
    end_gap = math.dist(xyz(path[-1]), dst)
    if 0.05 < end_gap <= 0.35 and abs(xyz(path[-1])[2] - dst[2]) <= 0.35:
        path.append(dict(zip(('x', 'y', 'z'), dst)))
    here = st
    for chunk in _chunks(path, st):
        if not _chunk_ok(chunk, here):
            raise RuntimeError('bridge invalid')
        here = xyz(chunk[-1])
    return path


def score_escape_candidate(cand, origin, anchor, state, hostile, self_guid, now, *, emergency=False):
    """Rank an escape path by safety (no overleveled/new adds) and straightness (no hairpins/loops)."""
    orig = xyz(origin)
    m = escape_geometry_metrics(cand, orig, anchor)
    attackers = active_attackers(state, self_guid) if state else []
    attacker_ids = {str(u['guid']) for u in attackers}
    self_lv = ((state or {}).get('self') or {}).get('level') or 0
    high_adds = 0
    new_adds = 0
    if state and (state.get('transport_poll') or {}).get('caught_up'):
        try:
            risks = assess(
                state, orig, cand, None, hostile, now, set(),
                max_level_delta=max_target_level_delta(),
                max_defend_level_delta=max_defend_level_delta(),
            )
        except RuntimeError:
            risks = []
        for r in risks:
            if not r.get('blocked') or str(r.get('guid')) in attacker_ids:
                continue
            new_adds += 1
            if (r.get('level') or 0) > self_lv:
                high_adds += 1
    runs_into_attacker = False
    if emergency and attackers:
        prefix = [orig]
        walk = 0.0
        for p in cand:
            pt = xyz(p)
            walk += math.dist(prefix[-1], pt)
            prefix.append(pt)
            if walk >= 25.0:
                break
        for u in attackers:
            if (u.get('health') or 0) <= 0:
                continue
            apos = estimated_position(u, now)[0]
            cur_d = math.dist(orig, apos[:3])
            if cur_d > 6.0 and any(math.dist(pt, apos[:3]) < cur_d - 2.0 for pt in prefix[1:]):
                runs_into_attacker = True
                break
    if emergency:
        score = (
            high_adds,
            m['sharp_turns'],
            new_adds,
            1 if runs_into_attacker else 0,
            round(m['length'], 1),
            round(m['max_away_yards'], 1),
        )
    else:
        score = (
            high_adds,
            new_adds,
            m['sharp_turns'],
            round(m['length'], 1),
            round(m['max_away_yards'], 1),
        )
    detail = {
        **m,
        'high_level_adds': high_adds,
        'new_hostile_adds': new_adds,
        'runs_into_attacker': runs_into_attacker,
    }
    return score, detail


def _retreat_prefix_walkable(backend, origin, cand, anchor):
    """Verify a retreat candidate's opening chunk solves physically without sliding back or hitting unverified height."""
    from agent_wow_surface import get_surface_solver, resolve_move_speed
    solver = get_surface_solver(backend)
    if solver is None:
        return True
    try:
        chunks = return_chunks(cand, origin, anchor, max_segment=12, max_total=RETREAT_FAST_CHUNK_YARDS)
    except ValueError:
        return False
    if not chunks:
        return True
    ch0 = chunks[0]
    try:
        solved = solver.solve_path(
            list(origin[:3]),
            ch0,
            allow_swim=bool(getattr(backend, 'allow_swim', False)),
            snap_ground=True,
            enable_gravity=gravity_enabled_by_env(),
            run_speed=resolve_move_speed(backend, run=True),
        )
    except ValueError:
        return False
    if not solved.points:
        return False
    if unsafe_ground_transition(origin, solved):
        return False
    end = xyz(solved.points[-1])
    goal = xyz(ch0[-1])
    if math.dist(origin[:3], goal) >= 5.0 and math.dist(origin[:3], end) < 2.0:
        return False
    if math.dist(end, goal) <= 3.0:
        return True
    suffix = remaining_return_suffix(chunks)
    if suffix and min(math.dist(end, xyz(p)) for p in suffix[:40]) <= 3.0:
        return True
    return False


def reconcile_retreat_escape_after_chunk(
    escape,
    chunks,
    actual,
    *,
    replan_fn=None,
    endpoint_tol=1.5,
    suffix_match_tol=2.5,
):
    """Advance retreat escape after a chunk without stitching an unverified chord after a fall/slide detour.

    When gravity/sliding diverts `actual` away from `chunks[0][-1]` by more than `endpoint_tol`:
    1) If `actual` landed on/near a later verified waypoint already in `suffix`, trim `suffix`
       to that verified waypoint instead of creating a straight chord across terrain.
    2) Otherwise, invoke `replan_fn(actual)` to build a fresh Detour + surface-verified escape
       from `actual`. Never stitch an unverified multi-yard chord across terrain.
    """
    act = list(actual[:3])
    anchor = escape['safe_anchor']
    chunk_goal = xyz(chunks[0][-1])
    suffix = remaining_return_suffix(chunks)
    endpoint_gap = math.dist(act, chunk_goal)
    if endpoint_gap <= float(endpoint_tol):
        return dict(escape, origin=act, points=points([act]) + suffix), suffix, None

    if suffix:
        best_idx = None
        best_dist = float(suffix_match_tol) + 1e-9
        for idx, pt in enumerate(suffix):
            d_pt = math.dist(act, xyz(pt))
            if d_pt < best_dist:
                best_dist = d_pt
                best_idx = idx
        if best_idx is not None:
            p_match = xyz(suffix[best_idx])
            tail = suffix[best_idx + 1:] if math.dist(act[:2], p_match[:2]) < 0.05 else suffix[best_idx:]
            cand_pts = points([act]) + tail
            if validate_escape_points(cand_pts, act, anchor):
                return (
                    dict(escape, origin=act, points=cand_pts, source='retreat_detour_suffix_rejoin'),
                    tail,
                    {
                        'mode': 'detour_suffix_rejoin',
                        'endpoint_gap': round(endpoint_gap, 3),
                        'match_dist': round(best_dist, 3),
                        'trimmed_suffix_pts': best_idx,
                    },
                )

    if replan_fn is not None:
        rebound, info = replan_fn(act)
        if rebound is not None and info is not None and validate_escape_points(rebound.get('points') or [], act, anchor):
            new_tail = list(rebound['points'][1:]) if len(rebound['points']) > 1 else []
            return rebound, new_tail, {**info, 'detour_endpoint_gap': round(endpoint_gap, 3)}

    raise RuntimeError(
        f'retreat fall/slide detour ({endpoint_gap:.2f}yd from chunk endpoint) could not replan verified route'
    )


MAX_CONSECUTIVE_PARTIAL_RETREAT_STALLS = 30
MAX_PARTIAL_RETREAT_STALL_SECONDS = 12.0
MAX_TOTAL_PARTIAL_RETREAT_STOPS = 60
PARTIAL_RETREAT_PROGRESS_YARDS = 0.25
PARTIAL_RETREAT_STALL_SLEEP_SECONDS = 0.35
PARTIAL_RETREAT_PROGRESS_SLEEP_SECONDS = 0.25


def reconcile_partial_retreat_chunk(
    escape,
    chunks,
    chunk,
    here,
    actual,
    solved_info=None,
    *,
    replan_fn=None,
    segment_tol=SEGMENT_MATCH_TOL,
):
    """Validate a mid-chunk retreat stop on the submitted polyline and return `(new_escape, suffix, info)`.

    Returns `(None, None, None)` when `actual` is off the submitted polyline (callers must fail closed).
    """
    act = list(actual[:3])
    anchor = escape['safe_anchor']
    committed = submitted_path_points(chunk, solved_info)
    progress = movement_progress(committed, here, act, segment_tol=segment_tol)
    if progress is None:
        return None, None, None
    rem_chunk = progress.remaining

    moved_dist = math.dist(here, act)
    if math.dist(act, anchor[:3]) <= 0.15:
        return (
            dict(escape, origin=act, points=points([act]), source='partial_retreat_reached_anchor'),
            [],
            {'mode': 'partial_retreat_reached_anchor', 'moved_dist': round(moved_dist, 3)},
        )

    tail_after_chunk = remaining_return_suffix(chunks)

    def _build_candidate(rem_pts):
        cand_tail = list(rem_pts)
        if tail_after_chunk:
            if cand_tail and math.dist(xyz(cand_tail[-1]), xyz(tail_after_chunk[0])) < 1e-3:
                cand_tail.extend(tail_after_chunk[1:])
            else:
                cand_tail.extend(tail_after_chunk)
        return cand_tail, points([act]) + cand_tail

    cand_tail, cand_pts = _build_candidate(rem_chunk)
    if validate_escape_points(cand_pts, act, anchor):
        return (
            dict(escape, origin=act, points=cand_pts, source='partial_retreat_chunk_resumed'),
            cand_tail,
            {
                'mode': 'partial_retreat_chunk_resumed',
                'moved_dist': round(moved_dist, 3),
                'remaining_chunk_pts': len(rem_chunk),
            },
        )

    if committed is not chunk and len(committed) == len(chunk) and rem_chunk:
        raw_rem = [dict(p) for p in chunk[len(chunk) - len(rem_chunk):]]
        raw_tail, raw_pts = _build_candidate(raw_rem)
        if validate_escape_points(raw_pts, act, anchor):
            return (
                dict(escape, origin=act, points=raw_pts, source='partial_retreat_chunk_resumed_raw_tail'),
                raw_tail,
                {
                    'mode': 'partial_retreat_chunk_resumed_raw_tail',
                    'moved_dist': round(moved_dist, 3),
                    'remaining_chunk_pts': len(raw_rem),
                },
            )

    if moved_dist <= 0.1 and validate_escape_points(escape.get('points') or [], act, anchor):
        kept_pts = points([act]) + list(escape['points'][1:])
        return (
            dict(escape, origin=act, points=kept_pts, source='partial_retreat_zero_progress_keep'),
            list(kept_pts[1:]),
            {
                'mode': 'partial_retreat_zero_progress_keep',
                'moved_dist': round(moved_dist, 3),
                'remaining_chunk_pts': len(rem_chunk),
            },
        )

    return reconcile_retreat_escape_after_chunk(escape, chunks, act, replan_fn=replan_fn)


def recalibrate_retreat_escape(
    escape,
    actual,
    safe_anchor,
    *,
    replan_fn=None,
    origin_tol=0.15,
    anchor_tol=0.2,
    segment_tol=SEGMENT_MATCH_TOL,
):
    """Ensure retreat `escape` is anchored at `actual` without raising AssertionError."""
    act = list(actual[:3])
    anc = list(((escape.get('safe_anchor') if escape else None) or safe_anchor)[:3])
    origin_gap = (
        math.dist(act, escape['origin'][:3])
        if (escape and escape.get('origin') is not None)
        else None
    )
    if (
        escape
        and escape.get('points')
        and origin_gap is not None
        and origin_gap <= float(origin_tol)
        and escape.get('safe_anchor') is not None
        and math.dist(escape['safe_anchor'][:3], anc) <= float(anchor_tol)
    ):
        return escape, None

    if math.dist(act, anc) <= float(anchor_tol):
        return (
            dict(escape or {}, origin=act, points=points([act]), safe_anchor=anc, source='recalibrated_at_anchor'),
            {
                'mode': 'recalibrated_at_anchor',
                'origin_gap': round(origin_gap, 3) if origin_gap is not None else None,
            },
        )

    if escape and escape.get('points') and escape.get('origin') is not None:
        progress = movement_progress(
            escape['points'], escape['origin'], act, segment_tol=segment_tol,
        )
        if progress is not None:
            cand_pts = points([act]) + progress.remaining
            if validate_escape_points(cand_pts, act, anc):
                return (
                    dict(
                        escape,
                        origin=act,
                        points=cand_pts,
                        safe_anchor=anc,
                        source='recalibrated_on_escape_polyline',
                    ),
                    {
                        'mode': 'recalibrated_on_escape_polyline',
                        'origin_gap': round(origin_gap, 3) if origin_gap is not None else None,
                    },
                )

    if replan_fn is not None:
        rebound, info = replan_fn(act)
        if rebound is not None and info is not None and validate_escape_points(rebound.get('points') or [], act, anc):
            return (
                rebound,
                {
                    **info,
                    'mode': info.get('mode') or 'recalibrated_origin_mismatch',
                    'origin_gap': round(origin_gap, 3) if origin_gap is not None else None,
                },
            )

    if origin_gap is None:
        raise RuntimeError('retreat escape missing; could not recalibrate verified route')
    raise RuntimeError(
        f'retreat escape origin mismatch ({origin_gap:.2f}yd); could not recalibrate verified route'
    )


def straighten_escape(
    *,
    escape,
    actual,
    anchor,
    bounds,
    route_back,
    reviewed_returns,
    state,
    hostile,
    self_guid,
    now,
    backend,
    emergency=False,
    use_emergency_nav=None,
    max_targets=5,
    wall_budget=0.40,
    query_timeout=0.22,
    clock=time.monotonic,
    force_repair=False,
):
    """Replace a crooked or bloated escape trail with a straight corridor-validated Detour route."""
    if not escape or not escape.get('points'):
        return escape, None
    act = xyz(actual)
    anc = xyz(anchor)
    base_valid = False if force_repair else validate_escape_points(escape['points'], act, anc)
    if base_valid and math.dist(act, anc) <= 15.0:
        return escape, None
    nav = getattr(backend, '_nav', None)
    if nav is None:
        return escape, None
    fast_nav = emergency if use_emergency_nav is None else bool(use_emergency_nav)

    t0 = clock()
    base_score, base_detail = score_escape_candidate(
        escape['points'], act, anc, state, hostile, self_guid, now, emergency=emergency
    )
    targets = escape_shortcut_targets(
        act, anc, route_back, reviewed_returns, escape,
        bounds=bounds,
        min_direct_yards=0.1 if not base_valid else 2.0,
        validate_escape_tails=not base_valid,
    )
    if not targets:
        return escape, None
    if force_repair:
        targets = sorted(
            targets,
            key=lambda item: (
                0 if item.get('in_corridor', True) else 1,
                round(math.dist(act, item['node']) / 25.0),
                item['est_len'],
            ),
        )
    eff_max_targets = max(max_targets, len(targets)) if not base_valid else max_targets

    best_score = base_score if base_valid else None
    best_detail = base_detail
    best_cand = None
    best_target = None
    queries_tried = 0

    def _run_nav(start_pt, end_pt, rem_s):
        if fast_nav:
            return nav.query_escape(start_pt, end_pt, timeout=min(query_timeout, max(0.05, rem_s)))
        nav.reset()
        return nav(start_pt, end_pt)

    def _run_ground(mid_pt, rem_s):
        if fast_nav:
            return nav.ground_escape(mid_pt[0], mid_pt[1], mid_pt[2], timeout=min(0.12, max(0.05, rem_s)))
        nav.reset()
        return nav.ground(mid_pt[0], mid_pt[1], mid_pt[2])

    nav_start = act
    start_voxel_probed = False

    def _resolve_xy_coincident_nav_start(rem_s):
        nonlocal nav_start, start_voxel_probed
        if start_voxel_probed:
            return nav_start
        start_voxel_probed = True
        try:
            g = _run_ground(act, rem_s)
        except PlanningYield:
            if fast_nav:
                raise
            return nav_start
        except Exception:
            g = None
        if g is not None:
            g_xy = math.hypot(g[0] - act[0], g[1] - act[1])
            g_z_cap = 2.5 if g_xy <= 0.15 else 2.0
            if g_xy <= 0.85 and abs(g[2] - act[2]) <= g_z_cap:
                nav_start = list(g[:3])
        return nav_start

    repair_bounds_pad = 25.0
    repair_back_pad = 55.0
    if not base_valid and not in_escape_corridor([act], bounds, route_back):
        # If a steep-slope fall/slide displaced the character slightly past the normal
        # 25yd bounds pad (or into an expansion zone not listed in base bounds), allow
        # enough pad (capped at 95yd) for a local gentle-exit sidestep to re-enter bounds.
        out_dist = 0.0
        if bounds:
            b_rects = (
                [bounds]
                if len(bounds) == 4 and all(isinstance(v, (int, float)) for v in bounds)
                else [r for r in bounds if isinstance(r, (list, tuple)) and len(r) == 4]
            )
            if b_rects:
                out_dist = min(
                    math.hypot(
                        max(r[0] - act[0], 0.0, act[0] - r[1]),
                        max(r[2] - act[1], 0.0, act[1] - r[3]),
                    )
                    for r in b_rects
                )
        repair_bounds_pad = min(95.0, max(60.0, out_dist + 35.0))
        repair_back_pad = min(115.0, max(85.0, out_dist + 55.0))

    def _prefix_unit_xy(pts):
        for raw_p in pts[1:]:
            p = xyz(raw_p)
            dx, dy = p[0] - act[0], p[1] - act[1]
            d = math.hypot(dx, dy)
            if d >= 8.0:
                return (dx / d, dy / d)
        if len(pts) >= 2:
            p = xyz(pts[-1])
            dx, dy = p[0] - act[0], p[1] - act[1]
            d = math.hypot(dx, dy)
            if d > 1e-3:
                return (dx / d, dy / d)
        return None

    prefix_rejected_dirs = []
    prefix_rejected_targets = []

    for item in targets[:eff_max_targets]:
        if best_cand is not None and not item.get('in_corridor', True):
            break
        rem = wall_budget - (clock() - t0)
        if rem <= 0.05:
            break
        node = item['node']
        tail = item['tail']
        conn = None
        queries_tried += 1
        try:
            raw = _run_nav(nav_start, node, rem)
            conn = _densify_nav_connector(backend, act, node, raw)
        except PlanningYield:
            if fast_nav:
                raise
            return escape, None
        except NavCandidateUnavailable:
            if fast_nav and not getattr(nav, 'persistent', False):
                break
            continue
        except RuntimeError as exc:
            msg = str(exc)
            if ('experimental endpoint projection exceeds 1 yard' in msg
                    and not start_voxel_probed
                    and (wall_budget - (clock() - t0)) >= 0.12):
                alt_start = _resolve_xy_coincident_nav_start(wall_budget - (clock() - t0))
                if alt_start != act and (wall_budget - (clock() - t0)) > 0.05:
                    try:
                        raw = _run_nav(alt_start, node, wall_budget - (clock() - t0))
                        conn = _densify_nav_connector(backend, act, node, raw)
                    except PlanningYield:
                        if fast_nav:
                            raise
                        return escape, None
                    except (NavCandidateUnavailable, RuntimeError):
                        conn = None
            elif ('surface walk left planned corridor' in msg
                    and math.dist(act, node) >= 60.0
                    and (wall_budget - (clock() - t0)) >= 0.18):
                mid_hint = [(act[i] + node[i]) / 2.0 for i in range(3)]
                try:
                    mid = _run_ground(mid_hint, wall_budget - (clock() - t0))
                    if mid is not None:
                        r1 = _run_nav(nav_start, mid, wall_budget - (clock() - t0))
                        c1 = _densify_nav_connector(backend, act, mid, r1)
                        r2 = _run_nav(mid, node, wall_budget - (clock() - t0))
                        c2 = _densify_nav_connector(backend, mid, node, r2)
                        conn = c1 + (c2[1:] if len(c2) > 1 and math.dist(xyz(c1[-1]), xyz(c2[0])) <= 0.1 else c2)
                except PlanningYield:
                    if fast_nav:
                        raise
                    return escape, None
                except (NavCandidateUnavailable, RuntimeError):
                    conn = None
            else:
                conn = None
        if not conn:
            continue

        tail_pts = points(tail) if tail else []
        if tail_pts and math.dist(xyz(conn[-1]), xyz(tail_pts[0])) <= 0.05:
            tail_pts = tail_pts[1:]
        cand = conn + tail_pts
        if not validate_escape_points(cand, act, anc):
            continue
        if not in_escape_corridor(cand, bounds, route_back, bounds_pad=repair_bounds_pad, back_pad=repair_back_pad):
            continue
        if not base_valid and not _retreat_prefix_walkable(backend, act, cand, anc):
            prefix_rejected_targets.append(item)
            pdir = _prefix_unit_xy(cand)
            if pdir is not None:
                prefix_rejected_dirs.append(pdir)
            if (best_cand is None
                    and len(prefix_rejected_dirs) >= 3
                    and (wall_budget - (clock() - t0)) > 0.35):
                u0 = prefix_rejected_dirs[0]
                if all((u[0] * u0[0] + u[1] * u0[1]) >= 0.85 for u in prefix_rejected_dirs[-3:]):
                    break
            continue

        cand_score, cand_detail = score_escape_candidate(
            cand, act, anc, state, hostile, self_guid, now, emergency=emergency
        )
        if best_score is None or cand_score < best_score:
            best_score = cand_score
            best_detail = cand_detail
            best_cand = cand
            best_target = item
            if (cand_detail['high_level_adds'] == 0
                    and cand_detail['new_hostile_adds'] == 0
                    and not cand_detail['crooked']
                    and not cand_detail['runs_into_attacker']
                    and cand_detail['detour_ratio'] <= 1.15):
                break

    if (best_cand is None
            and not base_valid
            and prefix_rejected_targets
            and hasattr(nav, 'ground_escape' if fast_nav else 'ground')
            and (wall_budget - (clock() - t0)) > 0.15):
        # All direct single-hop Detour queries climbed a >50deg Recast slope rejected by
        # _retreat_prefix_walkable. Probe local radial waypoints in gentle/perpendicular
        # directions to exit steep terrain first, then connect to reachable corridor targets.
        bx = sum(u[0] for u in prefix_rejected_dirs)
        by = sum(u[1] for u in prefix_rejected_dirs)
        bn = math.hypot(bx, by)
        blocked_u = (bx / bn, by / bn) if bn > 1e-3 else None
        radial_hints = []
        for rad_r in (45.0, 30.0, 60.0):
            ang_items = []
            for deg in range(0, 360, 30):
                rad = math.radians(deg)
                ux, uy = math.cos(rad), math.sin(rad)
                if blocked_u is not None and (ux * blocked_u[0] + uy * blocked_u[1]) > 0.85:
                    continue
                tx, ty = act[0] + rad_r * ux, act[1] + rad_r * uy
                if not in_escape_corridor(
                    [[tx, ty, act[2]]], bounds, route_back,
                    bounds_pad=repair_bounds_pad, back_pad=repair_back_pad,
                ):
                    continue
                align = abs(ux * blocked_u[0] + uy * blocked_u[1]) if blocked_u is not None else 0.0
                ang_items.append((align, tx, ty, deg, rad_r))
            ang_items.sort(key=lambda t: t[0])
            radial_hints.extend(ang_items)

        for _, tx, ty, _deg, _rad_r in radial_hints:
            rem = wall_budget - (clock() - t0)
            if rem <= 0.10:
                break
            try:
                mid = _run_ground([tx, ty, act[2]], rem)
            except PlanningYield:
                if fast_nav:
                    raise
                return escape, None
            except (NavCandidateUnavailable, RuntimeError):
                continue
            if mid is None or math.dist(act, mid) < 10.0:
                continue
            rem = wall_budget - (clock() - t0)
            if rem <= 0.10:
                break
            queries_tried += 1
            try:
                r1 = _run_nav(nav_start, mid, rem)
                c1 = _densify_nav_connector(backend, act, mid, r1)
            except PlanningYield:
                if fast_nav:
                    raise
                return escape, None
            except (NavCandidateUnavailable, RuntimeError):
                continue
            if not c1 or not in_escape_corridor(
                c1, bounds, route_back, bounds_pad=repair_bounds_pad, back_pad=repair_back_pad
            ):
                continue
            if not _retreat_prefix_walkable(backend, act, c1, mid):
                continue

            leg2_targets = sorted(
                prefix_rejected_targets,
                key=lambda it: math.dist(mid, it['node']) + it['est_len'],
            )[:3]
            for item in leg2_targets:
                rem = wall_budget - (clock() - t0)
                if rem <= 0.08:
                    break
                node = item['node']
                tail = item['tail']
                queries_tried += 1
                try:
                    r2 = _run_nav(mid, node, rem)
                    c2 = _densify_nav_connector(backend, mid, node, r2)
                except PlanningYield:
                    if fast_nav:
                        raise
                    return escape, None
                except (NavCandidateUnavailable, RuntimeError):
                    continue
                conn = c1 + (c2[1:] if len(c2) > 1 and math.dist(xyz(c1[-1]), xyz(c2[0])) <= 0.1 else c2)
                tail_pts = points(tail) if tail else []
                if tail_pts and math.dist(xyz(conn[-1]), xyz(tail_pts[0])) <= 0.05:
                    tail_pts = tail_pts[1:]
                cand = conn + tail_pts
                if not validate_escape_points(cand, act, anc):
                    continue
                if not in_escape_corridor(
                    cand, bounds, route_back, bounds_pad=repair_bounds_pad, back_pad=repair_back_pad
                ):
                    continue
                if not _retreat_prefix_walkable(backend, act, cand, anc):
                    continue
                cand_score, cand_detail = score_escape_candidate(
                    cand, act, anc, state, hostile, self_guid, now, emergency=emergency
                )
                if best_score is None or cand_score < best_score:
                    best_score = cand_score
                    best_detail = cand_detail
                    best_cand = cand
                    best_target = {**item, 'source': f"local_bypass_{item['source']}"}
                    if cand_detail['high_level_adds'] == 0 and cand_detail['new_hostile_adds'] == 0:
                        break
            if best_cand is not None and best_detail['high_level_adds'] == 0 and best_detail['new_hostile_adds'] == 0:
                break

    if best_cand is None:
        return escape, None
    # Avoid negligible churn when both routes are already clean and straight.
    if (base_valid and not emergency
            and base_detail['sharp_turns'] == 0 and best_detail['sharp_turns'] == 0
            and base_detail['high_level_adds'] == best_detail['high_level_adds']
            and base_detail['new_hostile_adds'] == best_detail['new_hostile_adds']
            and best_detail['length'] > base_detail['length'] - 15.0):
        return escape, None

    src_prefix = 'repair_' if not base_valid else ('emergency_' if emergency else 'straight_')
    src = src_prefix + best_target['source']
    rebound = {
        **escape,
        'origin': act,
        'points': best_cand,
        'safe_anchor': anc,
        'source': src,
    }
    info = {
        'mode': 'repair' if not base_valid else ('emergency' if emergency else 'proactive'),
        'repaired_invalid_escape': not base_valid,
        'source': src,
        'node': list(best_target['node'][:3]),
        'origin': act,
        'before_len': len(escape['points']),
        'after_len': len(best_cand),
        'trimmed': len(escape['points']) - len(best_cand),
        'before_yards': base_detail['length'],
        'after_yards': best_detail['length'],
        'before_sharp_turns': base_detail['sharp_turns'],
        'after_sharp_turns': best_detail['sharp_turns'],
        'before_max_away': base_detail['max_away_yards'],
        'after_max_away': best_detail['max_away_yards'],
        'new_hostile_adds': best_detail['new_hostile_adds'],
        'high_level_adds': best_detail['high_level_adds'],
        'queries': queries_tried,
        'elapsed_ms': round((clock() - t0) * 1000.0, 1),
    }
    return rebound, info

reviewed_node_returns=build_reviewed_node_returns(P)

def select_chunk_exit(state, here, chunk, base, target, hostile, now, alternatives):
    landing=xyz(chunk[-1]); anchor=base['safe_anchor']
    projected=bind_reverse(base,[*points([here]),*chunk],landing)
    candidates=[(path,'reviewed junction') for path in alternatives if math.dist(path[0],landing)<=.05]
    candidates.sort(key=lambda item:sum(math.dist(a,z) for a,z in zip(item[0],item[0][1:])))
    rejects=[]
    for path,source in candidates+[(None,'accepted prefix')]:
        ps=points([landing]+path[1:]) if path else projected['points']
        risks=reviewed_exit_risks(state,landing,ps,target,hostile,now,set(),anchor)
        if not risks:return dict(origin=landing,points=ps,safe_anchor=anchor,source=source),rejects
        rejects.append({'source':source,'risks':risks})
    return None,rejects

def approach_movement_points(here, path):
    """Remove only leading origin markers, never a displaced landing."""
    index=0
    while index<len(path) and xyz(path[index])==list(here):
        index+=1
    return path[index:]

IN_SESSION_RESUMABLE_STOPS=frozenset({
    'jadefire_peel_after_one',
    'jadefire_four_attackers',
    'recovery_incoming_hp_disadvantage',
    'incoming encounter not eligible for continued combat',
    'unsafe hold',
    'combat_recovery_retreat',
})
DEFAULT_MAX_SESSION_RESUMES=3
DEFAULT_MIN_RESUME_REMAINING_SECONDS=180.0
DEFAULT_MAX_UNSAFE_HOLD_RESUMES=40
DEFAULT_MAX_UNSAFE_HOLD_SINCE_KILL=3
JADEFIRE_FIELD_RESUMABLE_STOPS=frozenset({'three_killed','profile_retreat','retreat_hp_floor'})

def is_unsafe_hold_micro_resume(stop_reason, rec=None):
    """True when an 'unsafe hold' 5s field-leash micro-step should not consume max_session_resumes."""
    if stop_reason != 'unsafe hold':
        return False
    if rec is None:
        return True
    return (
        rec.get('mode') == 'field_leash'
        and rec.get('status') in ('resumed_in_field', 'resumed_incoming_engage')
        and not rec.get('fallback_to_anchor')
    )

BAG_FULL_POLICIES=('xp','economy')
DEFAULT_BAG_FULL_POLICY='xp'


def resolve_bag_full_policy(spec=None):
    """Resolve bag-full handling policy: 'xp' (stop looting, keep hunting) or 'economy' (return to town after combat)."""
    cfg=P if spec is None else spec
    raw=cfg.get('bag_full_policy')
    if raw is None or (isinstance(raw,str) and not raw.strip()):
        raw=(cfg.get('default_flags') or {}).get('bag_full_policy')
    if raw is None or (isinstance(raw,str) and not raw.strip()):
        return DEFAULT_BAG_FULL_POLICY
    val=str(raw).strip().lower()
    if val not in BAG_FULL_POLICIES:
        raise ValueError(f'invalid bag_full_policy {raw!r}; expected one of {BAG_FULL_POLICIES}')
    return val


def should_trigger_bag_full_economy_return(
    spec=None,
    *,
    bags_full,
    state=None,
    self_guid=None,
    stop_requested_reason=None,
    auto_town_service=None,
):
    """Return (True, detail) when bag_full_policy=='economy' should trigger a safe retryable town return."""
    cfg=P if spec is None else spec
    policy=resolve_bag_full_policy(cfg)
    detail={'policy':policy,'bags_full':bool(bags_full)}
    if policy!='economy':
        detail['reason']='policy_xp_keep_hunting'
        return False,detail
    if not bags_full:
        detail['reason']='bags_not_full'
        return False,detail
    if stop_requested_reason:
        detail['reason']='stop_requested'
        return False,detail
    if cfg.get('return_only') or cfg.get('survey_only'):
        detail['reason']='non_grind_mode'
        return False,detail
    town_enabled=bool(cfg.get('auto_town_service')) if auto_town_service is None else bool(auto_town_service)
    if not (town_enabled and cfg.get('town_service')):
        detail['reason']='town_service_disabled'
        return False,detail
    if state is not None:
        me=state.get('self') or {}
        g=str(self_guid if self_guid is not None else current_char_guid())
        attackers=sorted(directed_attacker_ids(state,g))
        if me.get('ghost') or (me.get('health') or 0)<=0 or me.get('in_combat') is not False or attackers:
            detail['reason']='not_safe_out_of_combat'
            detail['in_combat']=me.get('in_combat')
            detail['attackers']=attackers
            return False,detail
    detail['reason']='bag_full_economy_return'
    return True,detail


def in_session_resume_enabled(spec=None):
    cfg=P if spec is None else spec
    if 'in_session_resume' in cfg:
        return bool(cfg['in_session_resume'])
    return bool(
        cfg.get('dynamic_patrol')
        and cfg.get('engage_on_contact_trial')
        and cfg.get('cycle_patrol')
        and not cfg.get('survey_only')
        and not cfg.get('return_only')
    )

def field_leash_resume_enabled(spec=None):
    cfg=P if spec is None else spec
    if 'field_leash_resume' in cfg and cfg['field_leash_resume'] is not None:
        return bool(cfg['field_leash_resume'])
    return in_session_resume_enabled(cfg)

def can_resume_in_session(
    *,
    enabled,
    field_stop,
    stop_requested_reason,
    kills,
    max_kills,
    last_resume_kills,
    resumes_done,
    max_resumes,
    remaining_seconds,
    min_remaining_seconds,
    self_state,
    has_valid_escape,
    has_corridor,
    allow_zero_kill_first_resume=False,
    exempt_unsafe_hold=False,
    unsafe_hold_resumes=0,
    max_unsafe_hold_resumes=DEFAULT_MAX_UNSAFE_HOLD_RESUMES,
    unsafe_hold_since_kill=0,
    max_unsafe_hold_since_kill=DEFAULT_MAX_UNSAFE_HOLD_SINCE_KILL,
    resumes_without_kill=0,
    max_resumes_without_kill=0,
    resumable_stops=IN_SESSION_RESUMABLE_STOPS,
):
    if not enabled:
        return False,'disabled'
    if stop_requested_reason:
        return False,'stop_requested'
    if field_stop not in resumable_stops:
        return False,'stop_not_resumable'
    if int(kills)>=int(max_kills):
        return False,'max_kills_reached'
    is_uh_exempt = bool(exempt_unsafe_hold and field_stop == 'unsafe hold')
    if is_uh_exempt:
        if int(unsafe_hold_resumes)>=int(max_unsafe_hold_resumes):
            return False,'max_unsafe_hold_resumes_reached'
        if int(unsafe_hold_since_kill)>=int(max_unsafe_hold_since_kill):
            return False,'too_many_unsafe_holds_without_kill'
    else:
        if int(resumes_done)>=int(max_resumes):
            return False,'max_resumes_reached'
        if int(kills)<=int(last_resume_kills):
            allowed_without_kill = int(max_resumes_without_kill)
            if allowed_without_kill <= 0 and allow_zero_kill_first_resume and int(resumes_done) == 0:
                allowed_without_kill = 1
            if int(resumes_without_kill) >= allowed_without_kill:
                return False,'no_kill_since_last_resume'
    if float(remaining_seconds)<float(min_remaining_seconds):
        return False,'insufficient_remaining_time'
    me=self_state or {}
    if not level_in_stage(me.get('level',0)):
        return False,'level_out_of_stage'
    if me.get('ghost') or (me.get('health') or 0)<=0:
        return False,'dead_or_ghost'
    if not has_valid_escape or not has_corridor:
        return False,'missing_escape_or_corridor'
    return True,'eligible'


def apply_field_leash_attacker_cooldown(
    retry_at,
    retry_reasons,
    trigger_guids,
    now_mono,
    *,
    cooldown_seconds=DEFAULT_FIELD_LEASH_ATTACKER_COOLDOWN_SECONDS,
    active_guids=None,
):
    """Put mobs that triggered a successful field_leash retreat on a short cooldown (60-90s)."""
    cd = float(cooldown_seconds)
    if cd <= 0.0:
        return []
    skip = {str(g) for g in (active_guids or ()) if g}
    cooled = []
    for raw_g in sorted({str(g) for g in (trigger_guids or ()) if g}):
        if raw_g in skip:
            continue
        note_failure(retry_at, raw_g, now_mono, cd)
        retry_reasons[raw_g] = 'field_leash_retreat'
        cooled.append(raw_g)
    return cooled

def nearest_point_in_bounds(here, rects, *, margin=2.0):
    """Return the closest point inside `rects` (inset by `margin` when possible) to `here`."""
    hx, hy, hz = float(here[0]), float(here[1]), float(here[2])
    best = None
    best_dist = math.inf
    for r in rects or ():
        x0, x1, y0, y1 = float(r[0]), float(r[1]), float(r[2]), float(r[3])
        mx = min(float(margin), max(0.0, (x1 - x0) * 0.25))
        my = min(float(margin), max(0.0, (y1 - y0) * 0.25))
        cx = min(max(hx, x0 + mx), x1 - mx)
        cy = min(max(hy, y0 + my), y1 - my)
        d = math.hypot(cx - hx, cy - hy)
        if d < best_dist:
            best_dist = d
            best = [cx, cy, hz]
    return best

def return_inside_bounds(
    *,
    here,
    rects,
    inside_fn,
    surface_fn,
    assess_path_fn,
    move_fn,
    drain_fn,
    get_pos,
    goal=None,
    escape=None,
    extra_candidates=None,
    max_pass_through_retries=2,
):
    """When outside `bounds`, Detour-navigate back to the nearest safe in-bounds point keeping escape bound."""
    start_pos = list(here[:3])
    if inside_fn(start_pos):
        return True, {'status': 'already_inside', 'actual': start_pos}

    def _build_candidates(origin_pos):
        out = []
        for margin in (2.0, 5.0, 0.5):
            pt = nearest_point_in_bounds(origin_pos, rects, margin=margin)
            if pt is not None and all(math.dist(pt, c) > 0.5 for c in out):
                out.append(pt)
        if escape and escape.get('points'):
            in_esc = [xyz(p) for p in escape['points'] if inside_fn(xyz(p))]
            if in_esc:
                near_esc = min(in_esc, key=lambda p: math.dist(origin_pos, p))
                if all(math.dist(near_esc, c) > 0.5 for c in out):
                    out.append(near_esc)
        sorted_extra = sorted(
            (list(pt[:3]) for pt in (extra_candidates or ())),
            key=lambda p3: math.dist(origin_pos, p3),
        )
        for p3 in sorted_extra:
            if inside_fn(p3) and all(math.dist(p3, c) > 0.5 for c in out):
                out.append(p3)
        if goal is not None:
            g3 = list(goal[:3])
            if inside_fn(g3) and all(math.dist(g3, c) > 0.5 for c in out):
                out.append(g3)
        return out

    def _in_combat_state(st_chk):
        me_chk = (st_chk or {}).get('self') or {}
        if me_chk.get('in_combat') is True:
            return True
        return bool(directed_attacker_ids(st_chk or {}, current_char_guid()))

    attempts = []

    def _retry_pass_through(cur_pos, first_target=None):
        pos_now = list(cur_pos[:3])
        last_target = first_target
        last_moved = False
        for round_idx in range(1, max(1, int(max_pass_through_retries)) + 1):
            if inside_fn(pos_now):
                return True, {'status': 'returned_to_bounds', 'origin': start_pos, 'retry_origin': pos_now, 'target': last_target, 'actual': pos_now, 'pass_through': True, 'pass_through_round': round_idx, 'attempts': attempts}
            st_pre = drain_fn()
            if _in_combat_state(st_pre):
                return False, {'status': 'combat_during_return_to_bounds', 'origin': start_pos, 'target': last_target, 'actual': pos_now, 'in_combat': True, 'pass_through': True, 'attempts': attempts}
            progressed = False
            found_pass = False
            for d2 in _build_candidates(pos_now):
                try:
                    ps2 = surface_fn(pos_now, d2)
                except Exception as exc:
                    attempts.append({'target': d2, 'status': 'nav_rejected', 'reason': repr(exc), 'retry_round': round_idx})
                    continue
                if not ps2 or not inside_fn(xyz(ps2[-1])):
                    attempts.append({'target': d2, 'status': 'endpoint_outside', 'retry_round': round_idx})
                    continue
                st_r = drain_fn()
                if _in_combat_state(st_r):
                    return False, {'status': 'combat_during_return_to_bounds', 'origin': start_pos, 'target': d2, 'actual': pos_now, 'in_combat': True, 'pass_through': True, 'attempts': attempts}
                if not assess_path_fn(st_r, pos_now, ps2, None, allow_pass_fightable=True):
                    attempts.append({'target': d2, 'status': 'high_danger_blocked', 'retry_round': round_idx})
                    continue
                found_pass = True
                last_target = d2
                last_moved = move_fn(ps2, 'return_to_bounds', allow_pass_fightable=True)
                actual2 = list(get_pos()[:3])
                if inside_fn(actual2):
                    return True, {'status': 'returned_to_bounds', 'origin': start_pos, 'retry_origin': pos_now, 'target': d2, 'actual': actual2, 'pass_through': True, 'pass_through_round': round_idx, 'attempts': attempts}
                attempts.append({'target': d2, 'status': 'move_stopped_pass_through', 'moved': last_moved, 'actual': actual2, 'retry_round': round_idx})
                st_after = drain_fn()
                if _in_combat_state(st_after):
                    return False, {'status': 'combat_during_return_to_bounds', 'origin': start_pos, 'target': d2, 'actual': actual2, 'in_combat': True, 'pass_through': True, 'attempts': attempts}
                if math.dist(actual2, pos_now) > 0.15:
                    pos_now = actual2
                    progressed = True
                break
            if not found_pass:
                return False, {'status': 'no_safe_return_path', 'origin': start_pos, 'actual': pos_now, 'high_danger_blocked': any(a.get('status') == 'high_danger_blocked' for a in attempts), 'attempts': attempts}
            if not progressed:
                break
        return False, {'status': 'move_stopped_pass_through', 'origin': start_pos, 'target': last_target, 'actual': pos_now, 'moved': last_moved, 'high_danger_blocked': False, 'attempts': attempts}

    cands = _build_candidates(start_pos)
    fallback_pass = None
    for dest in cands:
        try:
            ps = surface_fn(start_pos, dest)
        except Exception as exc:
            attempts.append({'target': dest, 'status': 'nav_rejected', 'reason': repr(exc)})
            continue
        if not ps or not inside_fn(xyz(ps[-1])):
            attempts.append({'target': dest, 'status': 'endpoint_outside'})
            continue
        st = drain_fn()
        if assess_path_fn(st, start_pos, ps, None, allow_pass_fightable=False):
            moved = move_fn(ps, 'return_to_bounds', allow_pass_fightable=False)
            actual = list(get_pos()[:3])
            if inside_fn(actual):
                return True, {'status': 'returned_to_bounds', 'origin': start_pos, 'target': dest, 'actual': actual, 'pass_through': False, 'attempts': attempts}
            attempts.append({'target': dest, 'status': 'move_stopped', 'moved': moved, 'actual': actual})
            if math.dist(actual, start_pos) > 0.15:
                st_mid = drain_fn()
                if _in_combat_state(st_mid):
                    return False, {'status': 'combat_during_return_to_bounds', 'origin': start_pos, 'target': dest, 'actual': actual, 'in_combat': True, 'attempts': attempts}
                return _retry_pass_through(actual, first_target=dest)
        elif assess_path_fn(st, start_pos, ps, None, allow_pass_fightable=True):
            if fallback_pass is None:
                fallback_pass = (dest, ps)
            attempts.append({'target': dest, 'status': 'deferred_fightable_pass_through'})
        else:
            attempts.append({'target': dest, 'status': 'high_danger_blocked'})
    if fallback_pass is not None:
        dest, ps = fallback_pass
        st = drain_fn()
        if assess_path_fn(st, start_pos, ps, None, allow_pass_fightable=True):
            moved = move_fn(ps, 'return_to_bounds', allow_pass_fightable=True)
            actual = list(get_pos()[:3])
            if inside_fn(actual):
                return True, {'status': 'returned_to_bounds', 'origin': start_pos, 'target': dest, 'actual': actual, 'pass_through': True, 'attempts': attempts}
            attempts.append({'target': dest, 'status': 'move_stopped_pass_through', 'moved': moved, 'actual': actual})
            st_after = drain_fn()
            if _in_combat_state(st_after):
                return False, {'status': 'combat_during_return_to_bounds', 'origin': start_pos, 'target': dest, 'actual': actual, 'in_combat': True, 'pass_through': True, 'attempts': attempts}
            if math.dist(actual, start_pos) > 0.15 and max_pass_through_retries > 1:
                return _retry_pass_through(actual, first_target=dest)
            return False, {'status': 'move_stopped_pass_through', 'origin': start_pos, 'target': dest, 'actual': actual, 'moved': moved, 'high_danger_blocked': False, 'attempts': attempts}
    all_high_danger = bool(attempts) and any(a.get('status') == 'high_danger_blocked' for a in attempts) and not any(a.get('status') == 'deferred_fightable_pass_through' for a in attempts)
    return False, {'status': 'no_safe_return_path', 'origin': start_pos, 'high_danger_blocked': all_high_danger, 'attempts': attempts}

def patrol_forward_chunk(path, here, risks_fn, can_pass_fn, *, planned_pack=None):
    """Keep moving along a grounded prefix without committing to a blocked leg."""
    short = surface_prefix(path, here, 10.0)
    if not short or math.dist(here, xyz(short[-1])) < 2.0:
        return [], None
    risks = risks_fn(short)
    if planned_pack is not None:
        ids = planned_pack(short, risks)
        if ids is not None:
            return short, tuple(sorted(ids))
    if not risks:
        return short, None
    if len(risks) == 1 and can_pass_fn(risks[0]):
        return short, risks[0]['guid']
    for n in range(len(short)-1, 0, -1):
        if math.dist(here, xyz(short[n-1])) < 2.0:
            break
        if not risks_fn(short[:n]):
            return short[:n], None
    return [], None


def single_patrol_blocker_eligible(state, risk, self_guid, now, clearance_fn):
    me = state['self']
    if (not risk['fightable'] or risk['high_danger'] or me.get('in_combat') is not False
            or directed_attacker_ids(state,self_guid) or me.get('ghost') or state.get('errors')
            or not state.get('transport_poll',{}).get('caught_up')
            or me['health'] < .80*me['max_health'] or me['health'] <= combat_floor()):
        return False
    unit = next((u for u in state['visible_objects'] if u.get('guid') == risk['guid']), None)
    return bool(unit and unit.get('movement') and not occupied(unit,self_guid)
                and candidate_identity(unit,defending=True,player_level=me['level'])
                and not estimated_position(unit,now)[1].startswith('unsupported')
                and clearance_fn(unit))


def evaluate_patrol_hold_safety(state, actual, escape, *, assess_path_fn, scan_fn, healthy_search_fn, clear_blockers_fn=None, last_blockers=None):
    """Evaluate patrol_hold tick: never trigger unsafe hold for non-combat fightable ordinary blockers."""
    if not healthy_search_fn(state) or not escape or math.dist(escape['origin'], actual) > .15:
        return 'unsafe_hold', False, None
    pt = points([actual])
    if not assess_path_fn(state, actual, pt, None, allow_pass_fightable=False):
        if clear_blockers_fn is not None:
            unlocked = clear_blockers_fn(last_blockers)
            if unlocked and scan_fn(state, actual):
                return 'eligible_target', True, {'unlocked': unlocked}
        if scan_fn(state, actual):
            return 'eligible_target', True, None
        # Only high-danger mobs (elite or > self_lv + max_defend_level_delta) make a non-combat hold unsafe.
        if assess_path_fn(state, actual, pt, None, allow_pass_fightable=True):
            return 'fightable_blocker_pass_through', True, None
        return 'unsafe_hold', False, None
    if scan_fn(state, actual):
        return 'eligible_target', True, None
    return 'continue', True, None

def is_field_leash_safe(state, here, *, self_guid, hostile, now_ms, max_level_delta=None, max_defend_delta=None,
                        strict_hostile_clearance=False):
    """Authoritative out-of-combat + immediate threat check for stopping retreat in the field."""
    me = (state or {}).get('self') or {}
    poll = (state or {}).get('transport_poll') or {}
    if not poll.get('caught_up') or (state or {}).get('errors'):
        return False, 'transport_or_errors'
    if me.get('ghost') or (me.get('health') or 0) <= 0:
        return False, 'dead_or_ghost'
    if not level_in_stage(me.get('level', 0)):
        return False, 'level_out_of_stage'
    if me.get('in_combat') is not False:
        return False, 'still_in_combat'
    if active_attackers(state, self_guid):
        return False, 'active_attackers'
    if directed_attacker_ids(state, self_guid):
        return False, 'directed_attackers'
    hunt_d = max_target_level_delta() if max_level_delta is None else int(max_level_delta)
    def_d = max_defend_level_delta() if max_defend_delta is None else int(max_defend_delta)
    risks = assess(
        state, here[:3], [dict(zip(('x', 'y', 'z'), here[:3]))], None, hostile, now_ms, set(),
        max_level_delta=hunt_d, max_defend_level_delta=def_d, allow_pass_fightable=not strict_hostile_clearance,
    )
    if any(r.get('blocked') for r in risks):
        return False, 'immediate_hostile_threat'
    return True, 'leashed_and_safe'

def execute_field_leash_retreat_and_resume(
    *,
    reason,
    kills_so_far,
    anchor,
    self_guid,
    hostile,
    deadline,
    stop_requested,
    get_pos,
    set_pos,
    get_escape,
    set_escape,
    drain_fn,
    rpc_fn,
    stream_now_fn,
    wait_recovery_fn,
    return_to_bounds_fn,
    inside_fn,
    hamstring_before_fn=None,
    hamstring_mid_fn=None,
    needs_hamstring_chunk_fn=None,
    incoming_handoff_fn=None,
    fallback_anchor_resume_fn=None,
    record_move_fn=None,
    repair_escape_fn=None,
    max_level_delta=None,
    max_defend_delta=None,
    target_hp_ratio=0.75,
    leash_confirm_seconds=1.0,
    leash_confirm_polls=2,
    min_post_recovery_seconds=60.0,
    max_re_retreats=3,
    strict_hostile_clearance=False,
    clock=time.monotonic,
    wall_clock=time.time,
    sleep=time.sleep,
):
    """Chunked retreat along escape['points']; stop in place as soon as authoritative leash+safety is confirmed."""
    t0 = clock()
    rec = {
        'epoch': wall_clock(),
        'mode': 'field_leash',
        'reason': reason,
        'kills_so_far': int(kills_so_far),
        'origin': list(get_pos()[:3]),
        'status': 'started',
        'chunks_retreated': 0,
        'distance_retreated': 0.0,
        'leashed_in_field': False,
        'leash_position': None,
        'reached_anchor': False,
        're_retreats': 0,
        'retreat_seconds': 0.0,
        'recovery_seconds': 0.0,
        'return_to_bounds_seconds': 0.0,
        'total_seconds': 0.0,
    }
    def finish(status, **extra):
        rec['status'] = status
        rec['total_seconds'] = round(max(0.0, clock() - t0), 2)
        rec.update(extra)
        return status in ('resumed_in_field', 'resumed_incoming_engage', 'resumed'), rec

    def _fallback_to_anchor(why):
        if fallback_anchor_resume_fn is None:
            return finish(why)
        resumed, anchor_rec = fallback_anchor_resume_fn()
        rec['fallback_to_anchor'] = True
        rec['fallback_reason'] = why
        rec['anchor_resume'] = anchor_rec
        if resumed:
            return finish('resumed', actual=anchor_rec.get('actual', list(get_pos()[:3])))
        return finish(anchor_rec.get('status') or why)

    def check_safe(state, here):
        return is_field_leash_safe(
            state, here, self_guid=self_guid, hostile=hostile, now_ms=stream_now_fn(),
            max_level_delta=max_level_delta, max_defend_delta=max_defend_delta,
            strict_hostile_clearance=strict_hostile_clearance,
        )

    def handoff_if_eligible(state, here, *, since=None):
        if incoming_handoff_fn is None or stop_requested.get('reason') or clock() >= deadline:
            return None
        detail = incoming_handoff_fn(state, here)
        if detail is None:
            return None
        if since is not None:
            rec['retreat_seconds'] = round(rec['retreat_seconds'] + max(0.0, clock() - since), 2)
        return finish('resumed_incoming_engage', actual=list(here), retreat_incoming=detail)

    cur_state = drain_fn()
    me = (cur_state or {}).get('self') or {}
    if (me.get('health') or 0) <= 0 or me.get('ghost'):
        raise RuntimeError('corpse recovery required')
    handoff = handoff_if_eligible(cur_state, get_pos()[:3], since=t0)
    if handoff is not None:
        return handoff
    if hamstring_before_fn is not None and should_cast_pre_retreat_hamstring(
        get_pos()[:3], anchor[:3], in_combat=me.get('in_combat') is True
    ):
        hamstring_before_fn(cur_state)
        cur_state = drain_fn()
    rpc_fn('bridge.stop_attack', {})

    require_step = (reason in ('unsafe hold', 'bounded patrol without a confirmed kill','jadefire_peel_after_one'))
    esc_init = get_escape()
    if esc_init and esc_init.get('points') and reason!='jadefire_peel_after_one':
        here_init = list(get_pos()[:3])
        pruned_init = prune_escape_self_loops(esc_init['points'], here_init, esc_init['safe_anchor'], match_tol=1.5)
        if pruned_init and len(pruned_init) < len(esc_init['points']):
            set_escape(dict(esc_init, origin=here_init, points=pruned_init, source='field_leash_self_loop_pruned'))
    for _attempt in range(max(0, int(max_re_retreats)) + 1):
        t_ret = clock()
        attempt_start_chunks = rec['chunks_retreated']
        escape = get_escape()
        max_steps = max(len((escape or {}).get('points') or ()) + 20, 200)
        progress_steps = 0
        total_partial_stops = 0
        consecutive_stalled_partials = 0
        stalled_since = None
        while progress_steps < max_steps:
            if stop_requested.get('reason'):
                rec['retreat_seconds'] = round(rec['retreat_seconds'] + max(0.0, clock() - t_ret), 2)
                return finish('aborted_stop_requested', stop_reason=stop_requested['reason'])
            here = list(get_pos()[:3])
            if math.dist(here, anchor[:3]) <= 0.2:
                rec['reached_anchor'] = True
                break
            if not (require_step and rec['chunks_retreated'] == attempt_start_chunks):
                ok_now, _why = check_safe(cur_state, here)
                if ok_now:
                    c_start = clock()
                    c_polls = 1
                    step_wait = max(0.25, float(leash_confirm_seconds) / max(1, int(leash_confirm_polls)))
                    while c_polls < int(leash_confirm_polls) or (clock() - c_start) < float(leash_confirm_seconds):
                        if stop_requested.get('reason'):
                            rec['retreat_seconds'] = round(rec['retreat_seconds'] + max(0.0, clock() - t_ret), 2)
                            return finish('aborted_stop_requested', stop_reason=stop_requested['reason'])
                        rem = float(leash_confirm_seconds) - (clock() - c_start)
                        sleep(min(step_wait, max(0.05, rem)))
                        cur_state = drain_fn()
                        me_c = (cur_state or {}).get('self') or {}
                        if (me_c.get('health') or 0) <= 0 or me_c.get('ghost'):
                            raise RuntimeError('corpse recovery required')
                        ok_again, _why2 = check_safe(cur_state, here)
                        if not ok_again:
                            ok_now = False
                            break
                        c_polls += 1
                    if ok_now:
                        rec['leashed_in_field'] = True
                        rec['leash_position'] = list(here)
                        break
            handoff = handoff_if_eligible(cur_state, here, since=t_ret)
            if handoff is not None:
                return handoff
            escape = get_escape()
            if not escape:
                rec['reached_anchor'] = math.dist(here, anchor[:3]) <= 0.25
                break
            if (repair_escape_fn is not None
                    and not validate_escape_points(escape.get('points') or [], here, escape['safe_anchor'])):
                repair_escape_fn(cur_state, here)
                escape = get_escape()
                if not escape:
                    rec['reached_anchor'] = math.dist(here, anchor[:3]) <= 0.25
                    break
            if (needs_hamstring_chunk_fn is not None
                    and ((cur_state or {}).get('self') or {}).get('in_combat') is True
                    and needs_hamstring_chunk_fn(cur_state, here)):
                seg_cap, tot_cap = 12, RETREAT_HAMSTRING_CHUNK_YARDS
            else:
                seg_cap, tot_cap = 12, RETREAT_FAST_CHUNK_YARDS
            chunks = return_chunks(escape['points'], here, escape['safe_anchor'], max_segment=seg_cap, max_total=tot_cap)
            if not chunks:
                rec['reached_anchor'] = math.dist(here, anchor[:3]) <= 0.25
                break
            chunk = chunks[0]
            assert _chunk_ok(chunk, here)
            reply = rpc_fn('bridge.follow_path', {'points': chunk, 'run': True})
            land = (reply.get('result') or {}).get('submittedPosition')
            if not land:
                raise RuntimeError('field leash recovery command not accepted')
            actual = list(land[:3])
            set_pos(land)
            last_solved = getattr(rpc_fn, 'last_solved_info', None)
            expected_end = expected_landing_endpoint(chunk, last_solved)

            def _replan_fl_detour(cur_act):
                if repair_escape_fn is None:
                    return None, None
                before_esc = get_escape()
                try:
                    repair_escape_fn(cur_state, cur_act, force_repair=True)
                except TypeError:
                    repair_escape_fn(cur_state, cur_act)
                after_esc = get_escape()
                if after_esc and after_esc is not before_esc:
                    return after_esc, {'mode': 'field_leash_detour_repair', 'source': after_esc.get('source', 'repaired')}
                return None, None

            if math.dist(actual, expected_end) > 0.1:
                cur_state = drain_fn()
                me_s = (cur_state or {}).get('self') or {}
                if (me_s.get('health') or 0) <= 0 or me_s.get('ghost'):
                    raise RuntimeError('corpse recovery required')
                new_escape, suffix, _partial_info = reconcile_partial_retreat_chunk(
                    escape, chunks, chunk, here, actual, last_solved, replan_fn=_replan_fl_detour,
                )
                if new_escape is None:
                    raise RuntimeError('partial field leash recovery endpoint; retain owner')
                set_escape(new_escape)
                total_partial_stops += 1
                rec['partial_stops'] = int(rec.get('partial_stops', 0)) + 1
                moved_dist = math.dist(here, actual)
                if moved_dist >= 0.05:
                    rec['distance_retreated'] = round(rec['distance_retreated'] + moved_dist, 2)
                    if record_move_fn is not None:
                        record_move_fn('field_leash_retreat', here, chunk, actual)
                if moved_dist >= PARTIAL_RETREAT_PROGRESS_YARDS:
                    rec['chunks_retreated'] += 1
                    progress_steps += 1
                    consecutive_stalled_partials = 0
                    stalled_since = None
                else:
                    consecutive_stalled_partials += 1
                    if stalled_since is None:
                        stalled_since = clock()
                handoff = handoff_if_eligible(cur_state, actual, since=t_ret)
                if handoff is not None:
                    return handoff
                if (hamstring_mid_fn is not None and moved_dist >= PARTIAL_RETREAT_PROGRESS_YARDS
                        and me_s.get('in_combat') is True and math.dist(actual, escape['safe_anchor']) > 0.2):
                    hamstring_mid_fn(cur_state, here, actual)
                    cur_state = drain_fn()
                if not suffix:
                    rec['reached_anchor'] = math.dist(actual, anchor[:3]) <= 0.25
                    break
                if (total_partial_stops >= MAX_TOTAL_PARTIAL_RETREAT_STOPS
                        or consecutive_stalled_partials >= MAX_CONSECUTIVE_PARTIAL_RETREAT_STALLS
                        or (stalled_since is not None and (clock() - stalled_since) >= MAX_PARTIAL_RETREAT_STALL_SECONDS)):
                    raise RuntimeError('partial field leash recovery stalled; retain owner')
                if stop_requested.get('reason'):
                    rec['retreat_seconds'] = round(rec['retreat_seconds'] + max(0.0, clock() - t_ret), 2)
                    return finish('aborted_stop_requested', stop_reason=stop_requested['reason'])
                wait_s = (
                    PARTIAL_RETREAT_STALL_SLEEP_SECONDS
                    if moved_dist < PARTIAL_RETREAT_PROGRESS_YARDS
                    else PARTIAL_RETREAT_PROGRESS_SLEEP_SECONDS
                )
                sleep(wait_s)
                cur_state = drain_fn()
                me_w = (cur_state or {}).get('self') or {}
                if (me_w.get('health') or 0) <= 0 or me_w.get('ghost'):
                    raise RuntimeError('corpse recovery required')
                continue

            new_escape, suffix, _detour_info = reconcile_retreat_escape_after_chunk(
                escape, chunks, actual, replan_fn=_replan_fl_detour,
            )
            set_escape(new_escape)
            consecutive_stalled_partials = 0
            stalled_since = None
            progress_steps += 1
            rec['chunks_retreated'] += 1
            rec['distance_retreated'] = round(rec['distance_retreated'] + math.dist(here, actual), 2)
            if record_move_fn is not None:
                record_move_fn('field_leash_retreat', here, chunk, actual)
            cur_state = drain_fn()
            me_s = (cur_state or {}).get('self') or {}
            if (me_s.get('health') or 0) <= 0 or me_s.get('ghost'):
                raise RuntimeError('corpse recovery required')
            handoff = handoff_if_eligible(cur_state, actual, since=t_ret)
            if handoff is not None:
                return handoff
            if (hamstring_mid_fn is not None and me_s.get('in_combat') is True
                    and math.dist(actual, escape['safe_anchor']) > 0.2):
                hamstring_mid_fn(cur_state, here, actual)
                cur_state = drain_fn()
            if not suffix:
                rec['reached_anchor'] = math.dist(actual, anchor[:3]) <= 0.25
                break
        rec['retreat_seconds'] = round(rec['retreat_seconds'] + max(0.0, clock() - t_ret), 2)

        if rec['reached_anchor'] or not rec['leashed_in_field']:
            return _fallback_to_anchor('reached_anchor_without_field_leash')

        # Leashed and safe in the field! Heal in place to search_hp_ratio().
        t_rec = clock()
        rec_status, rec_detail = wait_recovery_fn(
            min(deadline, clock() + 45.0),
            target_ratio=target_hp_ratio,
            allow_incoming=True,
            allow_outside_bounds=True,
        )
        rec['recovery_seconds'] = round(rec['recovery_seconds'] + max(0.0, clock() - t_rec), 2)
        if rec_status == 'stop_requested':
            return finish('aborted_stop_requested', stop_reason=stop_requested.get('reason'))
        if rec_status == 'incoming_engage' and not strict_hostile_clearance:
            return finish('resumed_incoming_engage', actual=list(get_pos()[:3]), recovery_detail=rec_detail)
        if rec_status == 'incoming_engage' and incoming_handoff_fn is not None:
            handoff = handoff_if_eligible(drain_fn(), get_pos()[:3])
            if handoff is not None:
                return handoff
        if rec_status in ('incoming_engage','incoming_retreat'):
            rec['re_retreats'] += 1
            rec['leashed_in_field'] = False
            require_step = True
            cur_state = drain_fn()
            rpc_fn('bridge.stop_attack', {})
            continue
        if rec_status != 'ready':
            return _fallback_to_anchor(f'field_recovery_{rec_status}')
        if deadline - clock() < float(min_post_recovery_seconds):
            return finish('aborted_deadline')

        here_after = list(get_pos()[:3])
        if not inside_fn(here_after):
            ok_bounds = False
            bounds_rec = None
            re_retreat_needed = False
            engage_on_return = False
            def_d_eff = max_defend_level_delta() if max_defend_delta is None else int(max_defend_delta)
            multi_d_eff = min(def_d_eff, multi_attacker_max_level_delta())
            max_att_eff = max_simultaneous_attackers()
            for ret_try in range(3):
                t_retb = clock()
                ok_bounds, bounds_rec = return_to_bounds_fn()
                rec['return_to_bounds_seconds'] = round(rec['return_to_bounds_seconds'] + max(0.0, clock() - t_retb), 2)
                rec['return_to_bounds'] = bounds_rec
                if ok_bounds:
                    break
                st_b = drain_fn()
                handoff = handoff_if_eligible(st_b, get_pos()[:3])
                if handoff is not None:
                    return handoff
                me_b = (st_b or {}).get('self') or {}
                att_ids_b = directed_attacker_ids(st_b, self_guid)
                if me_b.get('in_combat') is not False or att_ids_b:
                    att_units_b = active_attackers(st_b, self_guid)
                    self_lv_b = int(me_b.get('level') or 0)
                    self_hp_b = int(me_b.get('health') or 0)
                    max_hp_b = int(me_b.get('max_health') or self_hp_b or 1)
                    d_lim = def_d_eff if len(att_ids_b) <= 1 else multi_d_eff
                    fightable_att = (
                        1 <= len(att_ids_b) <= max_att_eff
                        and len(att_units_b) == len(att_ids_b)
                        and self_hp_b > combat_floor()
                        and self_hp_b >= multi_attacker_engage_min_ratio() * max_hp_b
                        and all(
                            int(u.get('rank') or 0) == 0
                            and 1 <= int(u.get('level') or 0) <= self_lv_b + d_lim
                            for u in att_units_b
                        )
                    )
                    if fightable_att and not strict_hostile_clearance:
                        engage_on_return = True
                        break
                    re_retreat_needed = True
                    cur_state = st_b
                    break
                if isinstance(bounds_rec, dict) and bounds_rec.get('high_danger_blocked'):
                    break
                if stop_requested.get('reason') or (deadline - clock()) < float(min_post_recovery_seconds):
                    break
                if ret_try < 2:
                    sleep(0.5)
            if engage_on_return:
                return finish('resumed_incoming_engage', actual=list(get_pos()[:3]), bounds_return=bounds_rec)
            if re_retreat_needed:
                rec['re_retreats'] += 1
                rec['leashed_in_field'] = False
                require_step = False
                rpc_fn('bridge.stop_attack', {})
                continue
            if not ok_bounds:
                if stop_requested.get('reason'):
                    return finish('aborted_stop_requested', stop_reason=stop_requested.get('reason'))
                return _fallback_to_anchor('aborted_return_to_bounds')
        if strict_hostile_clearance:
            cur_state = drain_fn()
            ok_resume, _why = check_safe(cur_state, list(get_pos()[:3]))
            me_resume = cur_state.get('self') or {}
            if _why == 'dead_or_ghost':
                raise RuntimeError('corpse recovery required')
            if _why in ('transport_or_errors', 'level_out_of_stage'):
                return finish(f'field_resume_{_why}')
            if me_resume.get('health', 0) < me_resume.get('max_health', 0) * target_hp_ratio or not ok_resume:
                rec['re_retreats'] += 1
                rec['leashed_in_field'] = False
                require_step = True
                continue
        return finish('resumed_in_field', actual=list(get_pos()[:3]))
    return _fallback_to_anchor('max_re_retreats_exceeded')

def execute_anchor_retreat_and_resume(
    *,
    reason,
    kills_so_far,
    anchor,
    goal,
    out_points,
    back_points,
    deadline,
    stop_requested,
    get_pos,
    drain_fn,
    retreat_fn,
    readiness_fn,
    assess_path_fn,
    reset_escape_to_anchor_fn,
    move_out_fn,
    rebind_escape_to_back_fn,
    inside_fn,
    active_attackers_fn,
    get_last_solved_info_fn=None,
    corridor_wait_seconds=20.0,
    min_post_readiness_seconds=120.0,
    clock=time.monotonic,
    wall_clock=time.time,
    sleep=time.sleep,
):
    """Retreat safely to anchor, confirm full readiness, clear corridor gate, and re-enter field."""
    t0=clock()
    rec={
        'epoch':wall_clock(),
        'reason':reason,
        'kills_so_far':int(kills_so_far),
        'status':'started',
        'retreat_seconds':0.0,
        'readiness_seconds':0.0,
        'reentry_seconds':0.0,
        'total_seconds':0.0,
    }
    def finish(status, **extra):
        rec['status']=status
        rec['total_seconds']=round(max(0.0,clock()-t0),2)
        rec.update(extra)
        return status=='resumed',rec

    if math.dist(get_pos()[:3],anchor[:3])>0.2:
        retreat_fn()
    t_ret=clock()
    rec['retreat_seconds']=round(max(0.0,t_ret-t0),2)
    if math.dist(get_pos()[:3],anchor[:3])>0.2:
        return finish('aborted_not_at_anchor')
    if stop_requested.get('reason'):
        return finish('aborted_stop_requested',stop_reason=stop_requested['reason'])

    ready_ok=readiness_fn(min(deadline,clock()+60.0))
    t_ready=clock()
    rec['readiness_seconds']=round(max(0.0,t_ready-t_ret),2)
    if stop_requested.get('reason'):
        return finish('aborted_stop_requested',stop_reason=stop_requested['reason'])
    if not ready_ok:
        return finish('aborted_readiness')
    if deadline-clock()<min_post_readiness_seconds:
        return finish('aborted_deadline')

    s=drain_fn()
    me=(s or {}).get('self') or {}
    if not level_in_stage(me.get('level',0)):
        return finish('aborted_stop_level')
    if (me.get('health')!=me.get('max_health') or me.get('ghost') or me.get('in_combat') is not False
        or active_attackers_fn(s) or not (s.get('transport_poll') or {}).get('caught_up') or s.get('errors')):
        return finish('aborted_anchor_unsafe')

    corridor_until=min(deadline-min_post_readiness_seconds,clock()+max(0.0,float(corridor_wait_seconds)))
    while True:
        if stop_requested.get('reason'):
            return finish('aborted_stop_requested',stop_reason=stop_requested['reason'])
        s=drain_fn();me=(s or {}).get('self') or {}
        if (not level_in_stage(me.get('level',0)) or me.get('health')!=me.get('max_health')
            or me.get('ghost') or me.get('in_combat') is not False or active_attackers_fn(s)
            or not (s.get('transport_poll') or {}).get('caught_up') or s.get('errors')):
            return finish('aborted_anchor_unsafe')
        if assess_path_fn(s,anchor,out_points) and assess_path_fn(s,goal,back_points):
            break
        if clock()>=corridor_until:
            return finish('aborted_corridor_risk')
        sleep(min(2.0,max(0.0,corridor_until-clock())))

    reset_escape_to_anchor_fn()
    moved=move_out_fn(out_points)
    rec['reentry_seconds']=round(max(0.0,clock()-t_ready),2)
    if not moved:
        return finish('aborted_reentry_move')
    here=list(get_pos()[:3])
    expected_goal=expected_solved_endpoint(
        goal[:3], get_last_solved_info_fn() if get_last_solved_info_fn is not None else None
    )
    if not (inside_fn(here) and math.dist(here,expected_goal)<=0.15):
        return finish('aborted_reentry_endpoint',actual=here)
    rebind_escape_to_back_fn(here)
    return finish('resumed',actual=here)

def single_attacker_engage_min_ratio(player_lv, attacker_lv, spec=None):
    """Minimum self HP ratio to stand and fight a single ordinary incoming attacker when self_hp <= enemy_hp."""
    cfg = P if spec is None else spec
    delta = int(attacker_lv) - int(player_lv)
    max_def = max_defend_level_delta(cfg)
    if delta > max_def:
        return None
    ratios = single_attacker_engage_ratios(cfg)
    if delta <= -2:
        for key in (str(delta), '<=-2', '-2'):
            if key in ratios:
                return ratios[key]
        return 0.45
    for key in (str(delta), f'+{delta}' if delta > 0 else str(delta)):
        if key in ratios:
            return ratios[key]
    return min(0.85, 0.55 + 0.05 * max(0, delta))

SLOW_RUN_SPEED_THRESHOLD = 6.5
# Verified in Spell.dbc: 1604=Dazed, 3604=Tendon Rip, 7992=Slowing Poison
KNOWN_SLOW_AURA_SPELLS = frozenset({1604, 3604, 7992})
DEFAULT_CC_WAIT_BUDGET_SECONDS = 8.0
VERTICAL_SETTLE_ESCAPE_MAX_DZ = 3.0


def self_slowed_snared(
    state,
    *,
    self_guid=None,
    active_auras=None,
    speed_threshold=SLOW_RUN_SPEED_THRESHOLD,
    now=None,
):
    """Detect inescapable slowed/snared/rooted state from verified bridge state['self'] fields and active auras."""
    me = (state or {}).get('self') or {}
    run_sp = me.get('run_speed')
    if run_sp is None:
        mv_speeds = (me.get('movement') or {}).get('speeds') or []
        if len(mv_speeds) >= 2:
            run_sp = mv_speeds[1]
    if isinstance(run_sp, (int, float)) and math.isfinite(run_sp) and 0.0 < float(run_sp) < float(speed_threshold):
        return True, {
            'reason': 'run_speed_slowed',
            'run_speed': round(float(run_sp), 3),
            'speed_threshold': float(speed_threshold),
        }
    if me.get('rooted') is True:
        return True, {'reason': 'rooted', 'run_speed': run_sp}

    matched_auras = set()
    aura_sources = []
    if active_auras is not None:
        aura_sources.append(active_auras)
    if me.get('auras') is not None:
        aura_sources.append(me.get('auras'))
    for src in aura_sources:
        items = src.values() if isinstance(src, dict) else (src if isinstance(src, (list, tuple, set, frozenset)) else ())
        for entry in items:
            if isinstance(entry, int):
                sid = entry
                expires = None
            elif isinstance(entry, dict):
                sid = entry.get('spell')
                expires = entry.get('expires')
            else:
                continue
            if not isinstance(sid, int) or sid not in KNOWN_SLOW_AURA_SPELLS:
                continue
            if now is not None and isinstance(expires, (int, float)) and expires <= now:
                continue
            matched_auras.add(int(sid))
    if matched_auras:
        return True, {
            'reason': 'slow_aura',
            'slow_auras': sorted(matched_auras),
            'run_speed': run_sp,
        }
    return False, {'reason': 'not_slowed', 'run_speed': run_sp}


def all_attackers_killable_ordinary(state, *, self_guid=None, defend_delta=None):
    """True iff at least one directed attacker exists and ALL attackers are rank-0 ordinary mobs <= self + defend_delta."""
    guid = str(self_guid or current_char_guid())
    me = (state or {}).get('self') or {}
    self_lv = int(me.get('level') or 0)
    delta = max_defend_level_delta() if defend_delta is None else int(defend_delta)
    att_ids = directed_attacker_ids(state, guid)
    if not att_ids:
        return False, {'reason': 'no_attackers'}
    units_by_guid = {o['guid']: o for o in (state or {}).get('visible_objects', ())}
    max_lv = 0
    for aid in att_ids:
        u = units_by_guid.get(aid)
        if not u or (u.get('health') or 0) <= 0:
            return False, {'reason': 'unresolved_attacker', 'guid': aid}
        if int(u.get('rank') or 0) > 0:
            return False, {'reason': 'elite_attacker', 'guid': aid, 'rank': u.get('rank')}
        u_lv = u.get('level')
        if not isinstance(u_lv, (int, float)) or not (1 <= int(u_lv) <= self_lv + delta):
            return False, {'reason': 'over_level_attacker', 'guid': aid, 'level': u_lv, 'max_level': self_lv + delta}
        max_lv = max(max_lv, int(u_lv))
    return True, {
        'attacker_count': len(att_ids),
        'max_attacker_level': max_lv,
        'directed_attackers': sorted(att_ids),
    }


def should_stand_and_fight_slowed(
    state,
    *,
    self_guid=None,
    active_auras=None,
    defend_delta=None,
    speed_threshold=SLOW_RUN_SPEED_THRESHOLD,
    now=None,
    latched=False,
):
    """Prohibit fleeing when slowed/snared (or latched for this combat) against exclusively killable ordinary mobs."""
    if not state or state.get('errors') or not (state.get('transport_poll') or {}).get('caught_up'):
        return False, {'reason': 'unsafe_transport_or_errors'}
    me = state.get('self') or {}
    if me.get('ghost') or (me.get('health') or 0) <= 0 or not level_in_stage(me.get('level', 0)):
        return False, {'reason': 'self_not_fightable'}
    slowed, slow_info = self_slowed_snared(
        state, self_guid=self_guid, active_auras=active_auras, speed_threshold=speed_threshold, now=now,
    )
    if not slowed and not latched:
        return False, slow_info
    killable, att_info = all_attackers_killable_ordinary(
        state, self_guid=self_guid, defend_delta=defend_delta,
    )
    if not killable:
        return False, {**slow_info, **att_info}
    if not slowed and latched:
        return True, {'stand_and_fight_slowed': True, 'latched': True, **slow_info, 'reason': 'stand_and_fight_latched', **att_info}
    return True, {'stand_and_fight_slowed': True, 'latched': bool(latched), **slow_info, **att_info}


def should_reset_stand_and_fight_latch(state, *, self_guid=None, defend_delta=None):
    """True when combat-scoped stand_and_fight_slowed latch must be cleared.

    Clears on death/ghost, clean out-of-combat transition, or when an elite/over-level
    attacker (> self + max_defend_level_delta) joins and retreat must be unlocked.
    """
    if not state:
        return True
    me = state.get('self') or {}
    if me.get('ghost') or (me.get('health') or 0) <= 0:
        return True
    guid = str(self_guid or current_char_guid())
    att_ids = directed_attacker_ids(state, guid)
    if me.get('in_combat') is False and not att_ids:
        return True
    if att_ids:
        killable, att_info = all_attackers_killable_ordinary(
            state, self_guid=guid, defend_delta=defend_delta,
        )
        if not killable and att_info.get('reason') in ('elite_attacker', 'over_level_attacker'):
            return True
    return False


def retreat_slowed_stand_and_fight_handoff(
    state,
    here,
    escape,
    *,
    self_guid,
    active_auras=None,
    defend_delta=None,
    max_attacker_distance=25.0,
    now_ms=None,
    latched=False,
):
    """Abort retreat and turn around to stand-and-fight if slowed/dazed/rooted mid-retreat against ordinary mobs."""
    if not state or ((state.get('self') or {}).get('in_combat') is not True):
        return None
    if not _escape_origin_matches(escape, here):
        return None
    stand_slow, stand_info = should_stand_and_fight_slowed(
        state, self_guid=self_guid, active_auras=active_auras, defend_delta=defend_delta, latched=latched,
    )
    if not stand_slow:
        return None
    attackers = active_attackers(state, self_guid)
    if not attackers:
        return None
    nearby = []
    for unit in attackers:
        dist = None
        if now_ms is not None and (unit.get('server_motion') or (unit.get('movement') or {}).get('position_xyzo')):
            ref, source = estimated_position(unit, now_ms)
            if not source.startswith('unsupported'):
                dist = math.dist(here[:3], ref)
        if dist is None or dist <= float(max_attacker_distance):
            nearby.append((float(dist) if dist is not None else 0.0, unit['guid'], unit))
    if not nearby:
        return None
    distance, _, unit = min(nearby)
    return {
        **stand_info,
        'guid': unit['guid'],
        'entry': unit.get('entry'),
        'distance': round(distance, 3),
        'health': (state.get('self') or {}).get('health'),
        'slow_reason': stand_info.get('reason'),
        'reason': 'stand_and_fight_slowed',
    }


def is_temporary_cc_state(state):
    """True when verified bridge control flags indicate temporary stun/CC/root/movement block."""
    me = (state or {}).get('self') or {}
    return bool(
        me.get('stunned')
        or me.get('crowd_controlled')
        or me.get('rooted')
        or me.get('movement_blocked')
        or me.get('client_control_disabled')
    )


def cc_wait_eligible(state, *, self_guid=None, health_floor=0, defend_delta=None, max_attackers=None):
    """True when HP is healthy and attackers are legal ordinary mobs within cap, safe to wait out temporary CC."""
    if not state or state.get('errors') or not (state.get('transport_poll') or {}).get('caught_up'):
        return False, {'reason': 'unsafe_transport_or_errors'}
    me = state.get('self') or {}
    hp = int(me.get('health') or 0)
    if me.get('ghost') or hp <= int(health_floor) or not level_in_stage(me.get('level', 0)):
        return False, {'reason': 'self_hp_or_state_unsafe', 'self_hp': hp, 'health_floor': int(health_floor)}
    guid = str(self_guid or current_char_guid())
    max_att = max_simultaneous_attackers() if max_attackers is None else int(max_attackers)
    att_ids = directed_attacker_ids(state, guid)
    if not (1 <= len(att_ids) <= max_att):
        return False, {'reason': 'attacker_count_out_of_range', 'attacker_count': len(att_ids), 'max_attackers': max_att}
    killable, att_info = all_attackers_killable_ordinary(state, self_guid=guid, defend_delta=defend_delta)
    if not killable:
        return False, att_info
    return True, {'self_hp': hp, 'health_floor': int(health_floor), **att_info}


def _escape_origin_matches(escape, here, *, max_dz=VERTICAL_SETTLE_ESCAPE_MAX_DZ):
    if not escape or escape.get('origin') is None or not here or len(here) < 3:
        return False
    orig = escape['origin'][:3]
    if math.dist(orig, here[:3]) <= 0.15:
        return True
    return (
        math.hypot(orig[0] - here[0], orig[1] - here[1]) <= 0.15
        and abs(orig[2] - here[2]) <= float(max_dz)
    )


def sync_escape_vertical_origin(escape, here, *, max_dz=VERTICAL_SETTLE_ESCAPE_MAX_DZ):
    """Sync escape origin Z after in-place vertical ground settling (e.g. unroot fall)."""
    if not escape or not escape.get('origin') or not escape.get('points') or not here or len(here) < 3:
        return escape, False
    orig = escape['origin'][:3]
    if math.dist(orig, here[:3]) <= 0.15:
        return escape, False
    if math.hypot(orig[0] - here[0], orig[1] - here[1]) <= 0.15 and abs(orig[2] - here[2]) <= float(max_dz):
        pts = list(escape['points'])
        first = dict(pts[0], x=float(here[0]), y=float(here[1]), z=float(here[2])) if isinstance(pts[0], dict) else list(here[:3])
        synced = dict(escape, origin=list(here[:3]), points=[first] + pts[1:])
        return synced, True
    return escape, False


def evaluate_recovery_incoming(state, here, escape, health_floor, encounter_fn, now_ms, *, allow_outside_bounds=False, post_kill_handoff=False, active_auras=None, latched_stand_and_fight=False):
    self_guid=current_char_guid()
    me=state['self']; ids=directed_attacker_ids(state,self_guid)
    if jadefire_aggressive_pack() and len(ids)>=4:
        return 'retreat',{'reason':'jadefire_four_attackers','directed_ids':sorted(ids)}
    poll=state.get('transport_poll') or {}
    here_ok = True if allow_outside_bounds else inside(here)
    committed=jadefire_committed_pack(state,now=now_ms)
    stand_slow, stand_info = should_stand_and_fight_slowed(
        state, self_guid=self_guid, active_auras=active_auras, latched=latched_stand_and_fight,
    )
    if committed or stand_slow:
        health_floor=0
    if (not level_in_stage(me.get('level',0)) or me.get('ghost') or me.get('health',0)<=health_floor
        or state.get('errors') or not poll.get('caught_up') or not here_ok
        or not _escape_origin_matches(escape, here)):
        return 'retreat',{'reason':'unsafe_recovery_state','self_hp':me.get('health'),'health_floor':health_floor}
    if not ids:
        return 'pending',{'reason':'combat_without_directed_attacker','self_hp':me.get('health'),'in_combat':me.get('in_combat')}
    attackers=active_attackers(state,self_guid)
    if len(attackers)!=len(ids):
        return 'retreat',{'reason':'unknown_attacker_health','self_hp':me.get('health'),'directed_ids':sorted(ids),'resolved_ids':sorted(u['guid'] for u in attackers)}
    if not encounter_fn(state,None) and not stand_slow:
        return 'retreat',{'reason':'encounter_ineligible','self_hp':me.get('health'),'directed_ids':sorted(ids)}
    attacker_rows=[]
    for u in attackers:
        if not candidate_identity(u,defending=True,player_level=me.get('level')):
            return 'retreat',{'reason':'attacker_ineligible','self_hp':me.get('health'),'guid':u['guid'],'entry':u.get('entry'),'level':u.get('level')}
        attacker_rows.append({'guid':u['guid'],'entry':u.get('entry'),'level':u.get('level'),'health':u['health'],'max_health':u.get('max_health')})
    self_hp=int(me['health'])
    max_hp=int(me.get('max_health') or self_hp or 1)
    player_lv=int(me.get('level',0))
    enemy_hp=sum(int(u['health']) for u in attackers)
    detail={'self_hp':self_hp,'max_hp':max_hp,'enemy_hp':enemy_hp,'attackers':attacker_rows}
    if committed:
        return 'engage',{**detail,'reason':'jadefire_hold_confirmed_pack'}
    if stand_slow:
        return 'engage',{**detail,**stand_info,'slow_reason':stand_info.get('reason'),'reason':'stand_and_fight_slowed'}
    if self_hp>enemy_hp:
        return 'engage',{**detail,'reason':'self_hp_above_enemy'}
    if len(attackers)==1:
        atk_lv=int(attackers[0].get('level',player_lv))
        min_ratio=single_attacker_engage_min_ratio(player_lv,atk_lv)
        if min_ratio is not None and self_hp>=min_ratio*max_hp:
            reason='healthy_single_lower_level_attacker' if atk_lv<=player_lv-2 else 'healthy_single_near_level_attacker'
            return 'engage',{**detail,'reason':reason,'min_ratio':min_ratio}
        if post_kill_handoff and int(attackers[0].get('rank') or 0)==0 and 1<=atk_lv<=player_lv+max_defend_level_delta():
            anti_burst=post_kill_anti_burst_floor(max_hp)
            if self_hp>anti_burst or self_hp>enemy_hp:
                return 'engage',{**detail,'reason':'post_kill_single_ordinary_handoff','anti_burst_floor':anti_burst}
    elif 2<=len(attackers)<=max_simultaneous_attackers():
        max_atk_lv=max(int(u.get('level',player_lv)) for u in attackers)
        any_elite=any(int(u.get('rank') or 0)>0 for u in attackers)
        multi_ratio=multi_attacker_engage_min_ratio()
        if not any_elite and max_atk_lv<=player_lv+multi_attacker_max_level_delta() and self_hp>=multi_ratio*max_hp:
            reason='healthy_two_ordinary_attackers' if len(attackers)==2 else 'healthy_multi_ordinary_attackers'
            return 'engage',{**detail,'reason':reason,'min_ratio':multi_ratio}
    return 'retreat',{**detail,'reason':'self_hp_not_above_enemy'}


def can_recover_out_of_combat_in_place(
    state, *, self_guid, health_floor, deadline, mono_now, stop_requested=None,
):
    """True when the character is safely out of combat with HP dipped below search_move_hp_ratio
    (e.g. from a lingering poison/bleed DoT tick) and should eat/recover in place instead of fleeing."""
    if not state or state.get('errors') or not (state.get('transport_poll') or {}).get('caught_up'):
        return False
    if mono_now >= deadline or (stop_requested and stop_requested.get('reason')):
        return False
    me = state.get('self') or {}
    if me.get('ghost') or not level_in_stage(me.get('level', 0)):
        return False
    if me.get('in_combat') is not False or directed_attacker_ids(state, self_guid):
        return False
    hp = int(me.get('health') or 0)
    max_hp = int(me.get('max_health') or 0)
    if max_hp <= 0 or hp <= int(health_floor):
        return False
    return hp < max_hp * search_move_hp_ratio()


def _unit_is_fleeing_or_low_hp(unit, *, max_hp_ratio=DEFAULT_FLEEING_LOW_HP_RATIO):
    if not isinstance(unit, dict) or unit.get('type_id') != 3:
        return False
    hp = int(unit.get('health') or 0)
    if hp <= 0:
        return False
    if int(unit.get('unit_flags') or 0) & UNIT_FLAG_FLEEING:
        return True
    max_hp = int(unit.get('max_health') or 0)
    return max_hp > 0 and hp <= max_hp * float(max_hp_ratio)


def incoming_step_target_limit(unit, ids, *, reviewed_pack=False):
    """Permit bounded defensive approaches without pursuing fleeing targets."""
    if _unit_is_fleeing_or_low_hp(unit):
        return 0.0
    ranged = P.get('incoming_ranged_step_entries') or ()
    if reviewed_pack and unit['guid'] in ids and 1 <= len(ids) <= 3:
        return 32.0 if unit.get('entry') in ranged else 9.0
    if ranged:
        paired = (jadefire_priority_caster(unit) and P.get('bounded_add_trial')
                  and max_simultaneous_attackers() >= 2 and unit['guid'] in ids
                  and ids <= set(P['jadefire_priority_caster_guids']))
        if unit.get('entry') in ranged and (ids == {unit['guid']} or paired):
            return 32.0
        if P.get('jadefire_single_pursuer_counterattack') is True and ids == {unit['guid']}:
            return 9.0
        return 0.0
    return 25.0


def fleeing_return_wait_eligible(
    state,
    here,
    *,
    self_guid,
    hostile=None,
    max_radius=45.0,
    max_hp_ratio=DEFAULT_FLEEING_LOW_HP_RATIO,
    min_self_hp_ratio=DEFAULT_FLEEING_WAIT_MIN_SELF_HP_RATIO,
):
    """True when we should hold in place (pending_timeout=10s, wait_budget=12s) for a
    fleeing / <=25%-HP ordinary mob to return, including 1 ordinary add tolerance."""
    me = (state or {}).get('self') or {}
    max_hp = int(me.get('max_health') or 0)
    hp = int(me.get('health') or 0)
    if max_hp <= 0 or me.get('ghost') or hp <= combat_floor() or hp < max_hp * float(min_self_hp_ratio):
        return False, {'reason': 'self_hp_too_low'}
    player_lv = int(me.get('level') or 0)
    max_def = max_defend_level_delta()
    attackers = active_attackers(state, self_guid)
    directed_ids = directed_attacker_ids(state, self_guid)
    for u in attackers:
        if int(u.get('rank') or 0) > 0:
            return False, {'reason': 'elite_attacker'}
        u_lv = int(u.get('level') or 0)
        if u_lv > player_lv + max_def:
            return False, {'reason': 'over_level_attacker'}

    fleeing_guids = set()
    hostile_set = set(hostile) if hostile else None
    for obj in (state or {}).get('visible_objects', ()):
        if obj.get('type_id') != 3 or int(obj.get('health') or 0) <= 0:
            continue
        pos = ((obj.get('movement') or {}).get('position_xyzo') or [])[:3]
        if len(pos) < 3 or not here or len(here) < 3:
            continue
        dist = math.dist(here[:3], pos)
        if int(obj.get('rank') or 0) > 0:
            if dist <= 25.0 and (obj.get('guid') in directed_ids or obj.get('in_combat') is True):
                return False, {'reason': 'nearby_elite_threat'}
            continue
        if dist > float(max_radius):
            continue
        if hostile_set is not None and obj.get('entry') not in hostile_set and obj.get('guid') not in directed_ids:
            continue
        u_lv = int(obj.get('level') or 0)
        if u_lv > player_lv + max_def:
            continue
        if _unit_is_fleeing_or_low_hp(obj, max_hp_ratio=max_hp_ratio):
            fleeing_guids.add(obj['guid'])

    if not fleeing_guids:
        return False, {'reason': 'no_fleeing_low_hp_mob'}

    other_attacker_guids = {u['guid'] for u in attackers if u['guid'] not in fleeing_guids}
    other_directed_guids = {g for g in directed_ids if g not in fleeing_guids}
    other_adds = max(len(other_attacker_guids), len(other_directed_guids))
    if other_adds > 1:
        return False, {'reason': 'too_many_other_adds', 'other_adds': other_adds}
    return True, {
        'reason': 'fleeing_low_hp_wait',
        'fleeing_guids': sorted(fleeing_guids),
        'other_adds': other_adds,
    }


def evaluate_reconcile_incoming_action(
    state, here, escape, *,
    self_guid, health_floor, encounter_fn, now_ms,
    elapsed_pending=0.0, pending_timeout=None,
    allow_outside_bounds=False,
    stepped_in=False, non_closing_seconds=0.0,
    post_kill_handoff=False,
    hostile=None,
    active_auras=None,
    cc_wait_elapsed=0.0,
    cc_wait_budget=DEFAULT_CC_WAIT_BUDGET_SECONDS,
    recent_face_rejected=False,
    latched_stand_and_fight=False,
):
    """Pure per-tick policy for `reconcile_incoming`.

    Eliminates false panic-fleeing on non-whitelist/ordinary incoming mobs, 100%-HP
    pending `in_combat` before `SMSG_ATTACKSTART`, fleeing low-HP mobs, temporary
    CC/stun `face_rejected`, and melee-desync/ranged attackers while strictly
    preserving all elite/rare/over-level/3+-attacker/low-HP retreats (unless slowed
    or latched stand-and-fight against exclusively killable ordinary mobs).
    """
    me = (state or {}).get('self') or {}
    ids = directed_attacker_ids(state, self_guid)
    if me.get('in_combat') is False and not ids:
        return 'cleared', {'reason': 'combat_cleared', 'self_hp': me.get('health')}
    flee_ok, flee_info = fleeing_return_wait_eligible(
        state, here, self_guid=self_guid, hostile=hostile,
    )
    decision, detail = evaluate_recovery_incoming(
        state, here, escape, health_floor, encounter_fn, now_ms,
        allow_outside_bounds=allow_outside_bounds,
        post_kill_handoff=post_kill_handoff,
        active_auras=active_auras,
        latched_stand_and_fight=latched_stand_and_fight,
    )
    if decision == 'retreat':
        return 'retreat', detail
    if decision == 'pending':
        timeout = incoming_pending_timeout_seconds() if pending_timeout is None else float(pending_timeout)
        if flee_ok:
            timeout = max(timeout, float(P.get('fleeing_pending_timeout_seconds', DEFAULT_FLEEING_PENDING_TIMEOUT_SECONDS)))
        if float(elapsed_pending) >= timeout:
            return 'retreat', {**detail, 'reason': 'pending_attacker_timeout', 'elapsed_pending': round(float(elapsed_pending), 3)}
        if flee_ok:
            return 'pending', {**detail, 'fleeing_wait': True, 'fleeing_guids': flee_info['fleeing_guids'], 'pending_timeout': timeout}
        return 'pending', detail
    cc_active = is_temporary_cc_state(state)
    if (cc_active or recent_face_rejected) and float(cc_wait_elapsed) < float(cc_wait_budget):
        cc_ok, cc_info = cc_wait_eligible(state, self_guid=self_guid, health_floor=health_floor)
        if cc_ok and (cc_active or float(cc_wait_elapsed) < 0.4):
            return 'wait', {
                **detail,
                'reason': 'temporary_cc_wait',
                'cc_wait': True,
                'cc_active': cc_active,
                'recent_face_rejected': bool(recent_face_rejected),
                'cc_wait_elapsed': round(float(cc_wait_elapsed), 3),
                'cc_wait_budget': float(cc_wait_budget),
                'cc_info': cc_info,
            }
    melee_candidates = []
    closing_candidates = []
    reviewed_pack = jadefire_aggressive_pack() and jadefire_pack_units(state,ids,now=now_ms) is not None
    for unit in active_attackers(state, self_guid):
        ref, source = estimated_position(unit, now_ms)
        if not allowed(unit, ref, here, defending=True, player_level=me.get('level'), allow_outside_here=allow_outside_bounds):
            continue
        dist = math.dist(here, ref)
        if dist <= 5.0:
            melee_candidates.append((dist, unit, ref, source))
        elif dist <= incoming_step_target_limit(unit, ids, reviewed_pack=reviewed_pack):
            closing_candidates.append((dist, unit, ref, source))
    if me.get('in_combat') is True and melee_candidates:
        dist, unit, ref, source = min(melee_candidates, key=lambda x: (x[1]['health'], x[0], x[1]['guid']))
        return 'contact', {**detail, 'unit': unit, 'distance': dist, 'position': ref, 'source': source}
    if not melee_candidates and closing_candidates:
        dist, unit, ref, source = min(closing_candidates, key=lambda x: (x[0], x[1]['health'], x[1]['guid']))
        if not stepped_in and me.get('in_combat') is True:
            if (dist <= 9.0 and float(non_closing_seconds) >= 0.4) or (dist > 9.0 and float(non_closing_seconds) >= 0.8):
                return 'step_in', {**detail, 'unit': unit, 'distance': dist, 'position': ref, 'source': source}
        return 'wait', {**detail, 'unit': unit, 'distance': dist, 'position': ref, 'source': source, 'reason': 'attacker_closing'}
    if melee_candidates:
        dist, unit, ref, source = min(melee_candidates, key=lambda x: (x[0], x[1]['health'], x[1]['guid']))
        return 'wait', {**detail, 'unit': unit, 'distance': dist, 'position': ref, 'source': source, 'reason': 'awaiting_combat_flag'}
    if flee_ok:
        return 'wait', {**detail, 'reason': 'fleeing_target_return_wait', 'fleeing_wait': True}
    return 'wait', {**detail, 'reason': 'attacker_closing_from_far'}


def patrol_retreat_handoff(state, here, escape, *, self_guid, health_floor, encounter_fn, now_ms):
    """Yield a patrol retreat to combat for one confirmed, fightable pursuer."""
    ids=directed_attacker_ids(state,self_guid)
    if state['self'].get('in_combat') is not True or not 1 <= len(ids) <= (3 if jadefire_aggressive_pack() else 1):
        return None
    decision, detail = evaluate_recovery_incoming(
        state, here, escape, health_floor, encounter_fn, now_ms, allow_outside_bounds=True,
    )
    if decision != 'engage':
        return None
    nearby=[]
    for unit in active_attackers(state,self_guid):
        if not (unit.get('server_motion') or (unit.get('movement') or {}).get('position_xyzo')):
            continue
        ref, source = estimated_position(unit,now_ms)
        distance = math.dist(here,ref)
        if not source.startswith('unsupported') and distance <= 40 and (distance <= 5 or not _unit_is_fleeing_or_low_hp(unit)):
            nearby.append((distance,unit['guid'],unit))
    if not nearby:
        return None
    distance,_,unit=min(nearby)
    return {'guid':unit['guid'],'entry':unit.get('entry'),'distance':distance,
            'health':state['self']['health'],'reason':detail['reason']}


def incoming_contact_status(state, here, target, attackers, escape, hostile, now, anchor):
    self_guid=current_char_guid()
    me=state['self']
    if (not state.get('transport_poll',{}).get('caught_up') or state.get('errors')
        or me.get('in_combat') is not True or me.get('ghost') or not level_in_stage(me.get('level',0))):
        return 'unsafe incoming state',None
    if not target or attackers!={target['guid']}:return 'incoming attacker mismatch',None
    ref,source=estimated_position(target,now)
    if not allowed(target,ref,here,defending=True,player_level=me.get('level'),allow_outside_here=True):
        return 'incoming target ineligible',None
    min_ratio=single_attacker_engage_min_ratio(me.get('level',0),target.get('level',me.get('level',0)))
    if min_ratio is None:
        return 'unsafe incoming state',None
    hysteresis=max(0.0, float(P.get('incoming_contact_hysteresis_ratio', DEFAULT_INCOMING_CONTACT_HYSTERESIS_RATIO)))
    effective_min_ratio=max(0.0, float(min_ratio) - hysteresis)
    if me['health']<=combat_floor() or me['health']<effective_min_ratio*me['max_health']:
        return 'unsafe incoming state',None
    if not escape or math.dist(escape['origin'],here)>.15:return 'incoming escape origin mismatch',None
    distance=math.dist(here,ref)
    # Already engaged by a fightable attacker during approach: fight directly instead of
    # rejecting over unrelated distant mobs along the retreat path.
    if distance<=5:return 'contact',{'distance':distance}
    motion=target.get('server_motion') or {}
    if (motion.get('facing_guid')==self_guid and source=='linear receive-time estimate'
        and motion.get('path_xyz') and math.dist(here,motion['path_xyz'][-1])<distance):
        return 'wait',{'distance':distance}
    return 'incoming target not closing',{'distance':distance}

def patrol_edges(spec,alternate=False):
    edges=spec.get('edges') or [dict(id=str(i),path=leg) for i,leg in enumerate(spec['legs'])]
    split=spec.get('primary_loop_size')
    if split is None:return edges
    return edges[:split-1]+edges[split:] if alternate else edges[:split]

def patrol_candidates(here,attempted,alternate=False):
    edges=patrol_edges(P,alternate)
    ids=set(attempted)
    for edge in edges:
        if edge['id'] in ids:continue
        ids.add(edge['id'])
        if math.dist(here,edge['path'][0])<=.15:
            yield edge

def predict_approach_lead_point(target, here, now_ms, *, inside_fn, run_speed=7.0, max_lead_yards=10.0, max_lead_ms=2500.0):
    """Predict a bounded short-horizon intercept point along a moving target's active linear spline.

    Falls back to the current estimated position if the target is stationary,
    unsupported, nearly finished with its spline, or if the predicted point
    leaves the hunting bounds.
    """
    cur_pos, src = estimated_position(target, now_ms)
    if src != 'linear receive-time estimate':
        return cur_pos
    motion = target.get('server_motion') or {}
    dur = float(motion.get('duration_ms') or 0.0)
    elapsed = max(0.0, float(now_ms) - float(motion.get('received_monotonic_ms') or now_ms))
    rem_ms = max(0.0, dur - elapsed)
    if rem_ms < 150.0:
        return cur_pos
    dist = math.dist(here[:3], cur_pos)
    travel_ms = (dist / max(1.0, float(run_speed))) * 1000.0
    lead_ms = min(rem_ms, travel_ms, float(max_lead_ms))
    if lead_ms < 150.0:
        return cur_pos
    lead_pos, _ = estimated_position(target, now_ms + lead_ms)
    shift = math.dist(cur_pos, lead_pos)
    if shift > 0.5 and shift <= float(max_lead_yards) and inside_fn(lead_pos):
        return lead_pos
    return cur_pos


def should_early_start_attack(plan_cfg, target, state, *, self_guid, distance, mounted=False):
    """Decide whether CMSG_ATTACKSWING (bridge.start_attack) may be dispatched early before closing in.

    Verified against AzerothCore source:
    - CombatHandler.cpp::HandleAttackSwingOpcode has no distance limit and calls Player::Attack(victim, true).
    - Unit.cpp::Unit::Attack sets UNIT_STATE_MELEE_ATTACKING (rejects mounted/dead/evading) without pulling neutral mobs early.
    - PlayerUpdates.cpp::Player::Update polls IsWithinMeleeRange every 100ms while moving and executes the first swing immediately upon entering melee reach.
    """
    if not plan_cfg or not plan_cfg.get('engage_on_contact_trial'):
        return False
    if not plan_cfg.get('early_attack_on_approach', True):
        return False
    if mounted or not target or not state:
        return False
    me = state.get('self') or {}
    if me.get('ghost') or (me.get('health') or 0) <= 0 or me.get('in_combat') is not False:
        return False
    if (target.get('health') or 0) <= 0 or occupied(target, self_guid):
        return False
    if active_attackers(state, self_guid) or directed_attacker_ids(state, self_guid):
        return False
    max_dist = float(plan_cfg.get('early_attack_max_distance', 35.0))
    return float(distance) <= max_dist


def bounded_contact(attempt,record,retries,on_abort=None):
    """Each attempt consumes fresh state; only explicit safe misses retry."""
    for index in range(retries+1):
        result=attempt(index)
        record.append(dict(result,attempt=index))
        if result['branch']!='retry_contact':
            if result['branch']!='ready' and on_abort is not None:
                on_abort(result)
            return result
    final=dict(result,branch='reapproach_limit')
    if on_abort is not None:
        on_abort(final)
    return final


class DispatchStop(Exception):
    def __init__(self, reason, detail=None):
        super().__init__(reason)
        self.reason = reason
        self.detail = dict(detail or {})


def unsafe_state_detail(state, deadline, mono_now, health_floor):
    me = state['self']
    poll = state.get('transport_poll') or {}
    reasons = []
    if not level_in_stage(me.get('level', 0)):
        reasons.append('level_out_of_stage')
    if me['health'] <= health_floor:
        reasons.append('health_at_or_below_floor')
    if me.get('ghost'):
        reasons.append('ghost')
    if state.get('errors'):
        reasons.append('state_errors')
    if not poll.get('caught_up'):
        reasons.append('transport_not_caught_up')
    if mono_now >= deadline:
        reasons.append('deadline_exceeded')
    return {
        'unsafe_reasons': reasons,
        'level': me.get('level'),
        'health': me.get('health'),
        'max_health': me.get('max_health'),
        'health_floor': health_floor,
        'ghost': me.get('ghost'),
        'in_combat': me.get('in_combat'),
        'caught_up': poll.get('caught_up'),
        'errors': state.get('errors'),
        'remaining_seconds': round(deadline - mono_now, 3),
    }


def fresh_contact_rejection_detail(gate, contact, guid, stream_now_ms, inside_fn, cycle_patrol, fallback_ref):
    reasons = []
    if not gate.get('ready'):
        reasons.append('gate_not_ready')
    if contact.get('distance', 999) > 5:
        reasons.append('contact_distance_exceeds_5')
    if cycle_patrol and contact.get('target_guid') != guid:
        reasons.append('contact_guid_mismatch')
    if cycle_patrol and not contact.get('fresh'):
        reasons.append('contact_not_fresh')
    age_ms = stream_now_ms - contact.get('monotonic_ms', -9999)
    if not 0 <= age_ms <= 500:
        reasons.append('contact_age_out_of_window')
    if not inside_fn(contact.get('target_position', fallback_ref)):
        reasons.append('contact_target_outside_bounds')
    return {
        'fresh_reject_reasons': reasons,
        'gate_ready': gate.get('ready'),
        'gate_reason': gate.get('reason'),
        'contact_guid': contact.get('target_guid'),
        'contact_distance': contact.get('distance'),
        'contact_fresh': contact.get('fresh'),
        'contact_monotonic_ms': contact.get('monotonic_ms'),
        'stream_now_ms': stream_now_ms,
        'contact_age_ms': round(age_ms, 2),
        'contact_target_position': contact.get('target_position'),
    }


REFRESH_DEADLINE_GRACE_SECONDS = 60.0


def should_continue_in_combat_past_soft_stop(
    state, *, self_guid, deadline, mono_now, stop_requested=None,
    add_trial=False, engage_on_contact=False, encounter_fn=None,
    health_floor=None, grace_seconds=REFRESH_DEADLINE_GRACE_SECONDS,
    wall_now=None,
):
    """Allow finishing an already-active winnable fight past soft deadline/stop_requested."""
    if not (add_trial or engage_on_contact):
        return False
    if not state or state.get('errors') or not (state.get('transport_poll') or {}).get('caught_up'):
        return False
    me = state.get('self') or {}
    if me.get('ghost') or not level_in_stage(me.get('level', 0)):
        return False
    floor = combat_floor() if health_floor is None else health_floor
    if (me.get('health') or 0) <= floor:
        return False
    att_ids = directed_attacker_ids(state, self_guid)
    if me.get('in_combat') is False and not att_ids:
        return False
    grace = max(0.0, float(grace_seconds))
    if mono_now >= deadline + grace:
        return False
    if stop_requested and stop_requested.get('reason'):
        stop_ep = stop_requested.get('epoch')
        now_ep = time.time() if wall_now is None else float(wall_now)
        if stop_ep is not None and (now_ep - float(stop_ep)) >= grace:
            return False
    if encounter_fn is not None and not encounter_fn(state, None):
        return False
    return True


def evaluate_refresh_guard(state, target_guid, proof_state, stream_now_ms, deadline, mono_now, health_floor, progression, encounter_fn, cursor, *, on_commit=None, execute_hp=DEFAULT_EXECUTE_HP, execute_ratio=DEFAULT_EXECUTE_RATIO, deadline_grace_seconds=REFRESH_DEADLINE_GRACE_SECONDS, active_auras=None, on_stand_and_fight=None, latched_stand_and_fight=False):
    if jadefire_aggressive_pack():
        ids=directed_attacker_ids(state,current_char_guid())
        if len(ids)>=4:
            return ('jadefire_four_attackers', {'cursor':cursor,'directed_attackers':sorted(ids)}), None
    if proof_state.terminal == 'dead':
        return None, next((v for v in state['visible_objects'] if v['guid'] == target_guid), None)
    living_target = next((v for v in state['visible_objects'] if v['guid'] == target_guid), None)
    if not living_target:
        return ('refresh_target_missing', {
            'stage': 'refresh',
            'guid': target_guid,
            'cursor': cursor,
            'now_ms': stream_now_ms,
        }), None
    me = state['self']
    self_guid = current_char_guid()
    self_lv = int(me.get('level') or 0)
    defend_delta = max_defend_level_delta()
    max_att = max_simultaneous_attackers()
    pos, pos_source = estimated_position(living_target, stream_now_ms)
    tgt_rank = int(living_target.get('rank') or 0)
    tgt_lv = living_target.get('level')
    legal_combat_target = (
        tgt_rank == 0
        and isinstance(tgt_lv, (int, float))
        and 1 <= tgt_lv <= self_lv + defend_delta
    )
    if not inside(pos) and not legal_combat_target:
        return ('refresh_target_outside_bounds', {
            'stage': 'refresh',
            'guid': target_guid,
            'cursor': cursor,
            'now_ms': stream_now_ms,
            'target_position': pos,
            'position_source': pos_source,
            'bounds': P['bounds'],
        }), None
    eff_floor, multi_attackers = effective_combat_floor(state, health_floor, self_guid=self_guid)
    pre_slow_eff_floor = eff_floor
    jadefire_committed=jadefire_committed_pack(state,now=stream_now_ms)
    stand_slow, stand_detail = should_stand_and_fight_slowed(
        state, self_guid=self_guid, active_auras=active_auras, latched=latched_stand_and_fight,
    )
    if jadefire_committed or stand_slow:
        eff_floor=0
    if multi_attackers:
        att_ids = directed_attacker_ids(state, self_guid)
        units_by_guid = {o['guid']: o for o in state.get('visible_objects', [])}
        att_objs = [units_by_guid.get(g) or {} for g in att_ids]
        max_att_lv = max((int(u.get('level') or 0) for u in att_objs), default=0)
        any_elite = any(int(u.get('rank') or 0) > 0 for u in att_objs)
        t_hp = living_target.get('health') or 0
        t_max = living_target.get('max_health') or 0
        # Stand and fight up to `max_simultaneous_attackers` ordinary fightable mobs
        # (lv <= self+multi_attacker_max_level_delta, rank 0) down to eff_floor; only early-abort
        # when exceeding max_attackers, encountering elites, or exceeding multi defend level delta.
        # If slowed/snared (or latched for this combat) against exclusively killable ordinary mobs,
        # do NOT turn back to run.
        multi_defend_delta = multi_attacker_max_level_delta()
        overwhelming = len(att_ids) > max_att or any_elite or max_att_lv > self_lv + multi_defend_delta
        if overwhelming and t_max > 0 and t_hp > t_max * MULTI_ATTACKER_ABORT_TARGET_RATIO:
            if stand_slow:
                if on_stand_and_fight is not None:
                    on_stand_and_fight({**stand_detail, 'trigger': 'overwhelming', 'cursor': cursor})
            else:
                return ('refresh_multi_attacker_retreat', {
                    'stage': 'refresh',
                    'guid': target_guid,
                    'cursor': cursor,
                    'health': me.get('health'),
                    'max_health': me.get('max_health'),
                    'target_health': t_hp,
                    'target_max_health': t_max,
                    'max_attacker_level': max_att_lv,
                    'any_elite': any_elite,
                    'directed_attackers': sorted(att_ids),
                    'health_floor': eff_floor,
                }), None
    committed = None
    if proof_state.recovery_required and not ((jadefire_committed or stand_slow) and set(proof_state.reasons) <= {'actual100'}):
        override, commit_detail = should_override_low_hp_stop(
            state, living_target, proof_state, eff_floor,
            execute_hp=execute_hp, execute_ratio=execute_ratio,
            self_guid=self_guid, max_attackers=max_att,
        )
        if override:
            committed = commit_detail
        else:
            return ('refresh_recovery_required', {
                'stage': 'refresh',
                'guid': target_guid,
                'cursor': cursor,
                'terminal': proof_state.terminal,
                'recovery_required': proof_state.recovery_required,
                'health': me.get('health'),
                'target_health': living_target.get('health'),
                'in_combat': me.get('in_combat'),
                'directed_attackers': sorted(directed_attacker_ids(state, self_guid)),
                'commit_check': commit_detail,
            }), None
    elif proof_state.recovery_required and stand_slow and set(proof_state.reasons) <= {'actual100'}:
        if on_stand_and_fight is not None:
            on_stand_and_fight({**stand_detail, 'trigger': 'low_hp_actual100', 'cursor': cursor})
    if stand_slow and me['health'] <= pre_slow_eff_floor and on_stand_and_fight is not None:
        on_stand_and_fight({**stand_detail, 'trigger': 'low_health', 'cursor': cursor})
    if me['health'] <= eff_floor:
        if committed is None:
            override, commit_detail = commit_to_kill_allowed(
                state, living_target, eff_floor,
                execute_hp=execute_hp, execute_ratio=execute_ratio,
                self_guid=self_guid, max_attackers=max_att,
            )
            if override:
                committed = commit_detail
            else:
                return ('refresh_low_health', {
                    'stage': 'refresh',
                    'guid': target_guid,
                    'cursor': cursor,
                    'health': me.get('health'),
                    'max_health': me.get('max_health'),
                    'target_health': living_target.get('health'),
                    'health_floor': eff_floor,
                    'multi_attackers': multi_attackers,
                    'commit_check': commit_detail,
                }), None
    elif stand_slow and me['health'] <= int(health_floor):
        if on_stand_and_fight is not None:
            on_stand_and_fight({**stand_detail, 'trigger': 'low_health', 'cursor': cursor})
    in_active_combat = (
        me.get('in_combat') is True
        or target_guid in directed_attacker_ids(state, self_guid)
        or (living_target.get('in_combat') is True and living_target.get('target_guid') in (None, self_guid))
        or (
            isinstance(living_target.get('health'), (int, float))
            and isinstance(living_target.get('max_health'), (int, float))
            and living_target['max_health'] > 0
            and living_target['health'] < living_target['max_health']
        )
    )
    if mono_now >= deadline:
        hard_deadline = deadline + max(0.0, float(deadline_grace_seconds))
        if not (legal_combat_target and in_active_combat) or mono_now >= hard_deadline:
            return ('refresh_deadline_exceeded', {
                'stage': 'refresh',
                'guid': target_guid,
                'cursor': cursor,
                'remaining_seconds': round(deadline - mono_now, 3),
                'hard_remaining_seconds': round(hard_deadline - mono_now, 3),
                'in_active_combat': in_active_combat,
                'legal_combat_target': legal_combat_target,
            }), None
    if not level_in_stage(me.get('level', 0)):
        return ('refresh_level_changed', {
            'stage': 'refresh',
            'guid': target_guid,
            'cursor': cursor,
            'level': me.get('level'),
        }), None
    if progression:
        if not encounter_fn(state, target_guid) and not stand_slow:
            return ('refresh_encounter_ineligible', {
                'stage': 'refresh',
                'guid': target_guid,
                'cursor': cursor,
                'directed_attackers': sorted(directed_attacker_ids(state, current_char_guid())),
                'active_attackers': [a['guid'] for a in active_attackers(state, current_char_guid())],
            }), None
        if state.get('errors'):
            return ('refresh_state_errors', {
                'stage': 'refresh',
                'guid': target_guid,
                'cursor': cursor,
                'errors': state.get('errors'),
            }), None
        if not state.get('transport_poll', {}).get('caught_up'):
            return ('refresh_transport_not_caught_up', {
                'stage': 'refresh',
                'guid': target_guid,
                'cursor': cursor,
                'transport_poll': state.get('transport_poll'),
            }), None
    if committed is not None and on_commit is not None:
        on_commit(dict(committed, guid=target_guid, cursor=cursor))
    return None, None


def evaluate_dispatch_guard(
    state, target_guid, params_guid, origin, stream_now_fn, deadline, mono_now,
    contact, escape, anchor, hostile, add_trial, handoff,
    encounter_fn, incoming_check_fn, neighbor_blockers_fn, cursor,
    contact_timing=None, deadline_grace_seconds=REFRESH_DEADLINE_GRACE_SECONDS,
    health_floor=None, blocker_clearance_fn=None,
):
    t_guard0 = time.perf_counter()
    me = state['self']
    now = stream_now_fn()
    origin_xyz = list(origin[:3])
    v = next((obj for obj in state['visible_objects'] if obj['guid'] == target_guid), None)
    escape_points = escape.get('points', []) if escape else []
    base_meta = {
        'stage': 'dispatch',
        'guid': target_guid,
        'cursor': cursor,
        'origin': origin_xyz,
        'now_before_ms': now,
        'contact_monotonic_ms': contact.get('monotonic_ms'),
        'contact_age_before_ms': round(now - contact['monotonic_ms'], 2),
        'escape_points_len': len(escape_points),
        'visible_objects_len': len(state.get('visible_objects', [])),
    }
    if contact_timing:
        base_meta.update(contact_timing)

    if not v:
        return ('dispatch_target_missing', base_meta), None
    if params_guid != target_guid:
        return ('dispatch_guid_mismatch', {**base_meta, 'params_guid': params_guid}), None
    self_guid = current_char_guid()
    if jadefire_aggressive_pack():
        ids=directed_attacker_ids(state,self_guid)
        if len(ids)>=4:
            return ('jadefire_four_attackers', {**base_meta,'directed_attackers':sorted(ids)}), None
        if (ids or me.get('in_combat') is True) and target_guid not in ids:
            return ('incoming attacker changed', {**base_meta,'directed_attackers':sorted(ids)}), None
    defending_in_combat = (
        handoff in ('bounded_add_trial', 'selected_attacker_at_accepted_landing')
        or me.get('in_combat') is True
        or target_guid in directed_attacker_ids(state, self_guid)
    )
    if mono_now >= deadline:
        hard_deadline = deadline + max(0.0, float(deadline_grace_seconds))
        if not defending_in_combat or mono_now >= hard_deadline:
            return ('dispatch_deadline_exceeded', {
                **base_meta,
                'remaining_seconds': round(deadline - mono_now, 3),
                'hard_remaining_seconds': round(hard_deadline - mono_now, 3),
                'defending_in_combat': defending_in_combat,
            }), None
    if not level_in_stage(me.get('level', 0)):
        return ('dispatch_level_changed', {**base_meta, 'level': me.get('level')}), None
    eff_dispatch_floor = combat_floor() if health_floor is None else int(health_floor)
    if jadefire_committed_pack(state,now=now):
        eff_dispatch_floor=0
    if me['health'] <= eff_dispatch_floor:
        return ('dispatch_low_health', {**base_meta, 'health': me.get('health'), 'max_health': me.get('max_health'), 'health_floor': eff_dispatch_floor}), None
    if not state.get('transport_poll', {}).get('caught_up'):
        return ('dispatch_transport_not_caught_up', {**base_meta, 'transport_poll': state.get('transport_poll')}), None
    if state.get('errors'):
        return ('dispatch_state_errors', {**base_meta, 'errors': state.get('errors')}), None
    if not 0 <= now - contact['monotonic_ms'] <= 500:
        return ('dispatch_contact_stale_precheck', {
            **base_meta,
            'contact_motion_sequence': contact.get('motion_sequence'),
            'live_motion_sequence': (v.get('server_motion') or {}).get('source_sequence'),
            'transport_poll': state.get('transport_poll'),
        }), None
    if not encounter_fn(state, target_guid):
        return ('dispatch_encounter_ineligible', {
            **base_meta,
            'directed_attackers': sorted(directed_attacker_ids(state, self_guid)),
            'active_attackers': [a['guid'] for a in active_attackers(state, self_guid)],
        }), None

    pos_now, pos_source = estimated_position(v, now)
    distance = math.dist(origin_xyz, pos_now)
    pos_meta = {
        **base_meta,
        'target_position': pos_now,
        'position_source': pos_source,
        'distance3d': distance,
        'contact_distance': contact.get('distance'),
        'contact_motion_sequence': contact.get('motion_sequence'),
        'live_motion_sequence': (v.get('server_motion') or {}).get('source_sequence'),
    }
    attackers = {a['guid'] for a in active_attackers(state, self_guid)}
    if handoff == 'selected_attacker_at_accepted_landing':
        status, evidence = incoming_contact_status(state, origin_xyz, v, attackers, escape, hostile, now, anchor)
        if status != 'contact':
            return (status, {
                **pos_meta,
                'handoff': handoff,
                'incoming_status': status,
                'incoming_evidence': evidence,
                'attackers': sorted(attackers),
            }), None
    if handoff == 'bounded_add_trial' and not incoming_check_fn(state, target_guid):
        return ('incoming attacker changed', {
            **pos_meta,
            'handoff': handoff,
            'in_combat': me.get('in_combat'),
            'directed_attackers': sorted(directed_attacker_ids(state, self_guid)),
            'attackers': sorted(attackers),
        }), None
    if target_guid not in attackers and occupied(v, self_guid):
        return ('dispatch_target_occupied', {
            **pos_meta,
            'target_in_combat': v.get('in_combat'),
            'target_target_guid': v.get('target_guid'),
            'attackers': sorted(attackers),
        }), None
    if not allowed(
        v, pos_now, origin_xyz,
        defending=handoff in ('bounded_add_trial', 'selected_attacker_at_accepted_landing'),
        player_level=me.get('level'),
        allow_outside_here=handoff in ('bounded_add_trial', 'selected_attacker_at_accepted_landing'),
        blocker=blocker_clearance_fn is not None,
    ):
        return ('dispatch_target_not_allowed', {
            **pos_meta,
            'entry': v.get('entry'),
            'level': v.get('level'),
            'rank': v.get('rank'),
            'health': v.get('health'),
            'origin_inside': inside(origin_xyz),
            'target_inside': inside(pos_now),
            'bounds': P['bounds'],
            'level_band': P.get('level_band'),
        }), None
    if distance > 5:
        return ('dispatch_distance_exceeds_5', {
            **pos_meta,
            'contact_target_position': contact.get('target_position'),
        }), None
    if blocker_clearance_fn is not None and not blocker_clearance_fn(state,v,origin_xyz):
        return ('dispatch_blocker_no_longer_isolated', pos_meta), None
    escape_origin_gap = math.dist(escape['origin'], origin_xyz)
    if escape_origin_gap > .15:
        return ('dispatch_escape_origin_mismatch', {
            **pos_meta,
            'escape_origin': escape['origin'],
            'escape_origin_gap': escape_origin_gap,
        }), None

    # When already engaged in melee by an eligible attacker (defending / landing), fight back instead of aborting over bystanders
    defending_active = (
        handoff == 'bounded_add_trial'
        or (handoff == 'selected_attacker_at_accepted_landing' and add_trial and incoming_check_fn(state, target_guid))
    )

    exit_risks_ms = 0.0
    if (
        not P.get('continuous_grind')
        and not P.get('field_leash_resume')
        and P.get('reviewed_contact')
        and not defending_active
    ):
        t0 = time.perf_counter()
        exit_risks = reviewed_exit_risks(state, origin_xyz, escape['points'], v, hostile, now, set() if add_trial else attackers, anchor)
        exit_risks_ms = (time.perf_counter() - t0) * 1000
        if exit_risks:
            return ('exit_live_risk_at_dispatch', {
                **pos_meta,
                'exit_risks_ms': round(exit_risks_ms, 2),
                'guard_elapsed_ms': round((time.perf_counter() - t_guard0) * 1000, 2),
                'blockers': exit_risks,
            }), None

    shape_ms = 0.0
    if not P.get('continuous_grind') and not P.get('engage_on_contact_trial') and (P.get('intercept') or P.get('progression')):
        t0 = time.perf_counter()
        shape_ok, shape_reason = shape(escape['points'], origin_xyz, pos_now, anchor)
        shape_ms = (time.perf_counter() - t0) * 1000
        if not shape_ok:
            return ('exit_shape_at_dispatch', {
                **pos_meta,
                'shape_reason': shape_reason,
                'exit_risks_ms': round(exit_risks_ms, 2),
                'shape_ms': round(shape_ms, 2),
                'guard_elapsed_ms': round((time.perf_counter() - t_guard0) * 1000, 2),
            }), None

    neighbors_ms = 0.0
    if not P.get('continuous_grind') and not defending_active:
        t0 = time.perf_counter()
        neighbors = list(neighbor_blockers_fn(state, dict(v, position=pos_now), origin_xyz, now, attackers, True))
        neighbors_ms = (time.perf_counter() - t0) * 1000
        if neighbors:
            return ('neighbor_risk_at_dispatch', {
                **pos_meta,
                'exit_risks_ms': round(exit_risks_ms, 2),
                'shape_ms': round(shape_ms, 2),
                'neighbors_ms': round(neighbors_ms, 2),
                'guard_elapsed_ms': round((time.perf_counter() - t_guard0) * 1000, 2),
                'blockers': neighbors,
            }), None

    now_after = stream_now_fn()
    guard_elapsed_ms = (time.perf_counter() - t_guard0) * 1000
    timing = {
        'now_before_ms': now,
        'now_after_ms': now_after,
        'contact_age_before_ms': round(now - contact['monotonic_ms'], 2),
        'contact_age_after_ms': round(now_after - contact['monotonic_ms'], 2),
        'guard_elapsed_ms': round(guard_elapsed_ms, 2),
        'exit_risks_ms': round(exit_risks_ms, 2),
        'shape_ms': round(shape_ms, 2),
        'neighbors_ms': round(neighbors_ms, 2),
        'escape_points_len': len(escape_points),
        'visible_objects_len': len(state.get('visible_objects', [])),
        'position_source': pos_source,
    }
    if contact_timing:
        timing.update(contact_timing)
    if not 0 <= now_after - contact['monotonic_ms'] <= 500:
        return ('dispatch_contact_stale_postcheck', {**pos_meta, **timing}), None
    return None, {'distance3d': distance, 'origin': origin_xyz, 'target': pos_now, 'cursor': cursor, **timing}


def classify_non_dead_post_fight(
    state,
    *,
    self_guid,
    progression,
    healthy,
    add_trial,
    engage_on_contact,
    encounter_fn,
    active_auras=None,
    latched_stand_and_fight=False,
):
    """Decide next action when a fight ends with terminal != 'dead'.

    Never fall through to bare segment exit ('stop') while an active attacker
    is already targeting the character (even if in_combat is still False for the
    first 100ms before the mob swings). Either hand off directly into combat if
    the encounter is eligible (or slowed/latched stand-and-fight applies), or trigger
    combat_recovery_retreat (which uses in-field leash when enabled) instead of
    blindly running back to camp.
    """
    me = (state or {}).get('self') or {}
    in_combat = me.get('in_combat')
    directed = directed_attacker_ids(state, self_guid)
    live_attackers = active_attackers(state, self_guid)
    stand_slow, _ = should_stand_and_fight_slowed(
        state, self_guid=self_guid, active_auras=active_auras, latched=latched_stand_and_fight,
    )
    if in_combat is not False:
        if (add_trial or engage_on_contact) and (encounter_fn(state, None) or stand_slow) and not me.get('ghost'):
            return 'combat_handoff'
        return 'combat_recovery_retreat'
    if live_attackers or directed:
        if (add_trial or engage_on_contact) and (encounter_fn(state, None) or stand_slow):
            return 'pre_combat_attacker_handoff'
        return 'combat_recovery_retreat'
    if progression and healthy:
        return 'dispatch_rejection'
    return 'stop'

def install_graceful_stop_handlers(stop_state):
    """Install SIGINT/SIGTERM handlers that request a safe anchor retreat on first signal."""
    previous = {}
    def _handler(signum, _frame):
        stop_state['count'] = int(stop_state.get('count', 0)) + 1
        if stop_state['count'] == 1:
            stop_state['reason'] = f'graceful_stop_signal:{signum}'
            stop_state['epoch'] = time.time()
            return
        if signum == signal.SIGINT:
            raise KeyboardInterrupt
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            previous[sig] = signal.getsignal(sig)
            signal.signal(sig, _handler)
        except (ValueError, OSError):
            pass
    return previous


def restore_signal_handlers(previous):
    for sig, handler in (previous or {}).items():
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError):
            pass


def main():
    C.mkdir(parents=True,exist_ok=True);R.mkdir(parents=True,exist_ok=True)
    self_guid=current_char_guid()
    three_trial=P.get('jadefire_three_trial')
    from agent_wow_jadefire_profiles import load_profiles, select_profile
    three_profiles=load_profiles(P)
    if three_profiles or three_trial is not None or jadefire_aggressive_pack():
        import agent_wow_jadefire_three_trial as jadefire_three
    if three_trial is not None:
        camp_path=three_trial.get('route') or []
        if (P.get('stage_id') != jadefire_three.STAGE or P.get('map') != 1
                or not camp_path or math.dist(camp_path[0],route['goal'])>.15
                or math.dist(camp_path[-1],jadefire_three.FIRING_POINT)>.15
                or not validate_escape_points(points(camp_path),camp_path[0],camp_path[-1])
                or three_trial.get('floor_ratio') not in (0.0, .08)):
            raise ValueError('invalid Jadefire South one-pull trial')
    stop_requested={'reason':None,'count':0,'epoch':None}
    prev_signals=install_graceful_stop_handlers(stop_requested)
    lock=(C/'level15_chain.lock').open('a+');fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    manifest=validate_run_artifacts(Path('.'),RUN,Path(__file__).read_text(),[f'.cache/{RUN}_owner.json',f'.cache/{RUN}_frozen.json',f'.cache/{RUN}_console.log'])
    bridge=Path(os.environ.get('AGENT_WOW_BRIDGE_DIR','/home/wowlab/wow-research/spellcapture18-session2'))
    resident_nav=Path(os.environ.get('AGENT_WOW_RESIDENT_NAV',str(C/'region_nav_resident')))
    fallback_nav=Path(os.environ.get('AGENT_WOW_NAV',str(C/'region_nav_review_candidate')))
    use_resident_nav=resident_nav.is_file() and not P.get('disable_resident_nav')
    nav_bin=(resident_nav if use_resident_nav else fallback_nav).resolve()
    danger_path=stage_danger_path(P,self_guid,C)
    world_rows=load_world_rows(P.get('world_rows_file'))
    # Regional spawn rows can omit alternate creature_template IDs (id2/id3).
    # Append reviewed templates so the same faction/type feeds every live guard.
    world_rows=[*world_rows, *(P.get('alternate_spawn_templates') or ())]
    files=[Path(__file__),PLAN,nav_bin,danger_path,*Path('scripts').glob('*.py'),Path(os.environ.get('AGENT_WOW_CLI','/home/wowlab/wow-research/agent-wow-cli-local18')),bridge/'config.yaml',*(bridge/'modules/bridge'/name for name in ('module','module.pb','module.yaml'))]
    manifest['hashes']={str(f):hashlib.sha256(f.read_bytes()).hexdigest() for f in files if f.is_file()}
    (C/f'{RUN}_frozen.json').write_text(json.dumps(manifest,indent=2));(C/f'{RUN}_owner.json').write_text(json.dumps({'pid':os.getpid(),'identity':Path('/proc/self/stat').read_text().split()[21],'char_guid':self_guid}))
    log=(C/f'{RUN}_console.log').open('x');os.dup2(log.fileno(),1);os.dup2(log.fileno(),2)
    P['_failed_targets'] = {**FAILED_TARGETS, **{guid: r['reason'] for guid, r in load_danger(danger_path).items()}}
    rows={r['entry']:r for r in world_rows}
    P['_world_rows_by_entry']=rows
    hostile=hostile_entries_from_rows(world_rows)
    session.NAV=nav_bin;session.ensure_bridge_module=lambda:None
    session.folder=bridge
    b=session.PureNetworkBackend(RUN,self_guid=self_guid,checkpoint_interval_seconds=float(P.get('checkpoint_interval_seconds',60.0)));report=R/f'trial_{RUN}.json'
    combat_rot=WarriorCombat(b,self_guid=self_guid,creature_types={e:r.get('type') for e,r in rows.items() if r.get('type') is not None}) if P.get('warrior_combat') else None
    consumables_cfg=resolve_consumables_config(P.get('consumables'))
    consumables_catalog=load_consumables_catalog(P.get('consumables_catalog_file')) if consumables_cfg.get('enabled') else {}
    consumables_ctrl=ConsumablesController(
        b,
        self_guid=self_guid,
        config=consumables_cfg,
        catalog=consumables_catalog,
        hostile_entries=hostile,
    ) if consumables_cfg.get('enabled') else None
    bag_full_policy=resolve_bag_full_policy(P)
    resupply_cfg=consumables_cfg.get('resupply') or {}
    static_spawns=(P.get('area_inventory') or {}).get('spawns') or [r for r in world_rows if 'x' in r and r['entry'] in P.get('entries',(3248,4127)) and r.get('rank',0)==0 and inside([r['x'],r['y']])]
    d={'run':RUN,'char_guid':self_guid,'stage_id':P.get('stage_id'),'started':time.time(),'area':P['area'],'bounds':P['bounds'],'trial_config':{'char_guid':self_guid,'stage_id':P.get('stage_id'),'start_level':P.get('start_level'),'stop_level':P.get('stop_level'),'use_entry_allowlist':bool(P.get('use_entry_allowlist',True)),'prefer_near_level':bool(P.get('prefer_near_level',False)),'level_band':P.get('level_band'),'exclude_entries':P.get('exclude_entries'),'engage_on_contact_trial':bool(P.get('engage_on_contact_trial')),'bounded_add_trial':bool(P.get('bounded_add_trial')),'skip_gray_mobs':bool(P.get('skip_gray_mobs')),'dynamic_patrol':bool(P.get('dynamic_patrol')),'warrior_combat':bool(P.get('warrior_combat')),'auto_loot':bool(P.get('auto_loot')),'auto_town_service':bool(P.get('auto_town_service')),'bag_full_policy':bag_full_policy,'consumables_enabled':bool(consumables_cfg.get('enabled')),'food_resupply_enabled':bool(resupply_cfg.get('enabled')),'food_target_count':int(resupply_cfg.get('food_target_count',0)),'food_min_trigger_count':int(resupply_cfg.get('food_min_trigger_count',0)),'visible_patrol_hint':bool(P.get('visible_patrol_hint',True)),'patrol_heading_inertia':bool(P.get('patrol_heading_inertia',True)),'transient_range_short_cooldown':bool(P.get('transient_range_short_cooldown',True)),'in_session_resume':in_session_resume_enabled(P),'field_leash_resume':field_leash_resume_enabled(P),'max_session_resumes':int(P.get('max_session_resumes',DEFAULT_MAX_SESSION_RESUMES)),'max_target_level_delta':max_target_level_delta(P),'max_defend_level_delta':max_defend_level_delta(P),'multi_attacker_max_level_delta':multi_attacker_max_level_delta(P),'max_simultaneous_attackers':max_simultaneous_attackers(P),'multi_attacker_floor_ratio':multi_attacker_floor_ratio(P),'multi_attacker_engage_min_ratio':multi_attacker_engage_min_ratio(P),'single_attacker_engage_ratios':single_attacker_engage_ratios(P),'incoming_pending_timeout_seconds':incoming_pending_timeout_seconds(P),'incoming_reconcile_wait_seconds':incoming_reconcile_wait_seconds(P),'pre_pull_hp_ratio':target_engage_min_ratio(P.get('start_level',18),P.get('start_level',18),P),'checkpoint_interval_seconds':float(P.get('checkpoint_interval_seconds',60.0)),'report_save_interval_seconds':float(P.get('report_save_interval_seconds',30.0)),'patrol_min_spots':int(P.get('patrol_min_spots',5)),'spot_radius':float(P.get('spot_radius',20.0)),'attack_radius':float(P.get('attack_radius',30.0)),'resident_nav':bool(use_resident_nav),'search_hp_ratio':search_hp_ratio(),'search_move_hp_ratio':search_move_hp_ratio(),'field_seconds':P.get('field_seconds'),'max_kills':P.get('max_kills'),'plan':str(PLAN),'spawn_memory_file':P.get('spawn_memory_file')},'static_spawns':static_spawns, 'moves':[],'locks':[],'units':[],'nav':[],'waits':[]};escape=None;deadline=None
    auto_loot_enabled=bool(P.get('auto_loot'))
    loot_bags_full=False
    loot_stats={'enabled':auto_loot_enabled,'policy':bag_full_policy,'attempts':0,'looted_corpses':0,'empty_corpses':0,'items_taken':0,'by_entry':{},'bags_full':False,'interrupted':0}
    if P.get('allow_water_nav'):
        os.environ['AGENT_WOW_NAV_INCLUDE_FLAGS']='13'
    else:
        os.environ.pop('AGENT_WOW_NAV_INCLUDE_FLAGS',None)
    b._nav=ObservedNav(b,session.NAV,session.MMAPS,d['nav'].append,wall_budget=4,max_queries=3 if use_resident_nav else 2,query_timeout=2.0 if use_resident_nav else 1.6,min_health_ratio=search_move_hp_ratio(),persistent=use_resident_nav,map_id=int(P.get('map',1)))
    liquid = (OutdoorLiquidMap(os.environ.get('AGENT_WOW_MAPS', str(Path(session.MMAPS).parent/'maps')), P.get('map',1))
              if P.get('allow_water_nav') else None)
    if liquid is not None:
        d['trial_config']['liquid_movement']='outdoor_terrain_depth_per_leg'
    surface_solver = create_default_motion_solver(int(P.get('map',1)), mmaps_dir=session.MMAPS)
    b.surface_solver = surface_solver
    b.allow_swim = bool(P.get('allow_water_nav'))
    d['trial_config']['surface_snapping'] = (
        'map+vmap' if (surface_solver and surface_solver.surface.vmap)
        else ('map_only' if surface_solver else 'disabled')
    )

    def _temp_settle_airborne_knockback():
        """TEMPORARY WORKAROUND (2026-12-31): settle 0x0EF knockback airborne state
        via the real parabolic gravity solver until the official engine fix lands."""
        if surface_solver is None or not hasattr(surface_solver, 'solve_fall_segment'):
            return False
        import base64 as _b64, struct as _struct
        vcos, vsin, hspd, wire_z = 0.0, 0.0, 0.0, 0.0
        kb_seq = None
        for pkt in reversed(getattr(b, 'packets', None) or []):
            if int(pkt.get('opcode') or 0) != 0x0EF:
                continue
            b64 = pkt.get('payload_base64') or ''
            if not b64:
                continue
            raw = _b64.b64decode(b64)
            if len(raw) < 22:
                continue
            mask = raw[0]
            off = 1
            pg = 0
            for bit in range(8):
                if mask & (1 << bit):
                    if off >= len(raw):
                        pg = -1
                        break
                    pg |= raw[off] << (bit * 8)
                    off += 1
            if str(pg) != str(self_guid) or off + 20 > len(raw):
                continue
            _ctr, vcos, vsin, hspd, wire_z = _struct.unpack_from('<Iffff', raw, off)
            kb_seq = pkt.get('sequence')
            break
        cur = list((b.submitted_position or b.observed_position)[:3])
        if hspd > 1e-4 and (abs(vcos) > 1e-4 or abs(vsin) > 1e-4):
            target_xyz = [cur[0] + vcos * 20.0, cur[1] + vsin * 20.0, cur[2]]
        else:
            target_xyz = [cur[0], cur[1], cur[2] - 20.0]
        steps, end_fstate, land_ev = surface_solver.solve_fall_segment(
            cur, target_xyz, xy_speed=float(hspd), initial_vz=float(-wire_z), allow_swim=True
        )
        if not steps or not bool(steps[0].get('falling')):
            return False
        vpts = [{'x': st['x'], 'y': st['y'], 'z': st['z']} for st in steps]
        vswim = [bool(st.get('swim')) for st in steps]
        vfall = [bool(st.get('falling')) for st in steps]
        from agent_wow_surface import chunk_solved_path as _chunk_solved_path
        subchunks = _chunk_solved_path(vpts, origin=cur, swim_flags=vswim, fall_flags=vfall, target_length=50.0)
        offset = 0
        settled_ok = False
        for sc_pts, sc_swim, sc_fall, _, _ in subchunks:
            arc = steps[offset:offset + len(sc_pts)]
            offset += len(sc_pts)
            sc_params = {'points': sc_pts, 'run': True}
            if any(sc_swim):
                sc_params['swimSegments'] = sc_swim
            if any(sc_fall):
                sc_params['fallSegments'] = sc_fall
                sc_params['fallStepMs'] = [s['step_ms'] for s in arc]
                sc_params['fallZspeeds'] = [-s['vz'] if s['falling'] else 0.0 for s in arc]
            rep = b.rpc('bridge.follow_path', sc_params)
            if 'error' in rep:
                d.setdefault('temp_knockback_settles', []).append({
                    'seq': kb_seq, 'origin': cur, 'hspd': hspd, 'wire_z': wire_z,
                    'ok': False, 'error': str(rep.get('error')),
                })
                return False
            sub_p = (rep.get('result') or {}).get('submittedPosition')
            if sub_p is not None:
                b.submitted_position = [float(sub_p[0]), float(sub_p[1]), float(sub_p[2])]
                settled_ok = True
        b.fall_state = end_fstate
        d.setdefault('temp_knockback_settles', []).append({
            'seq': kb_seq, 'origin': cur, 'landed': list(b.submitted_position[:3]),
            'hspd': hspd, 'wire_z': wire_z, 'steps': len(steps), 'land_ev': land_ev, 'ok': settled_ok,
        })
        return settled_ok

    def movement_rpc(method, params):
        if method!='bridge.follow_path':
            return b.rpc(method,params)
        origin=list(b.submitted_position[:3])
        extra={k:v for k,v in params.items() if k!='points'}
        def _dismount_before_swim():
            if ((b.state or {}).get('self') or {}).get('mounted'):
                return ensure_dismounted('enter_swim_leg')
            return {'status':'not_mounted'}
        movement_rpc.last_solved_info=None
        reply,solved_info=send_solved_follow_path(
            b,
            params.get('points') or [],
            run=bool(params.get('run',True)),
            origin=origin,
            target_length=50.0,
            allow_swim=bool(P.get('allow_water_nav')),
            enable_gravity=gravity_enabled_by_env(),
            extra_params=extra,
            liquid=liquid,
            dismount_before_swim_fn=_dismount_before_swim,
            drain_between_chunks_fn=b.drain,
        )
        # TEMPORARY WORKAROUND (2026-12-31): if 0x0EF knockback left the bridge
        # airborne, settle the real parabolic landing arc and retry once.
        if (isinstance(reply, dict)
                and 'airborne continuation requires fresh gravity solution' in str(reply.get('error') or '')
                and _temp_settle_airborne_knockback()):
            origin = list(b.submitted_position[:3])
            reply,solved_info=send_solved_follow_path(
                b,
                params.get('points') or [],
                run=bool(params.get('run',True)),
                origin=origin,
                target_length=50.0,
                allow_swim=bool(P.get('allow_water_nav')),
                enable_gravity=gravity_enabled_by_env(),
                extra_params=extra,
                liquid=liquid,
                dismount_before_swim_fn=_dismount_before_swim,
                drain_between_chunks_fn=b.drain,
            )
        movement_rpc.last_solved_info=solved_info
        if solved_info.get('solved'):
            st=d.setdefault('surface_stats',{'calls':0,'map_snapped':0,'vmap_snapped':0,'fallback_nav':0,'wade_points':0,'fall_events':0,'steep_count':0,'max_z_delta':0.0})
            st['calls']+=1
            sm=solved_info.get('summary') or {}
            for k in ('map_snapped','vmap_snapped','fallback_nav','wade_points','fall_events','steep_count'):
                st[k]+=int(sm.get(k,0))
            st['max_z_delta']=max(st['max_z_delta'],float(sm.get('max_z_delta',0.0)))
            swim_segs=solved_info.get('swim_segments') or []
            if P.get('allow_water_nav') and any(swim_segs):
                d.setdefault('swim_moves',[]).append({'origin':origin,'destination':solved_info.get('endpoint') or xyz((solved_info.get('points') or params['points'])[-1]),
                                                    'swim_legs':sum(swim_segs),'legs':len(swim_segs),'cursor':b.cursor,
                                                    'accepted':bool((reply.get('result') or {}).get('submittedPosition'))})
        return reply
    movement_rpc.last_solved_info=None

    add_trial=P.get('bounded_add_trial',False)
    combat_stand_and_fight_latched=False
    combat_stand_and_fight_logged=False
    def _self_active_auras(st=None):
        if st is not None and combat_rot is not None:
            combat_rot.update(st)
        return (combat_rot.auras.get(self_guid) if combat_rot is not None else None)
    def sync_stand_and_fight_latch(st):
        nonlocal combat_stand_and_fight_latched,combat_stand_and_fight_logged
        if combat_stand_and_fight_latched and should_reset_stand_and_fight_latch(st,self_guid=self_guid):
            combat_stand_and_fight_latched=False
            combat_stand_and_fight_logged=False
        return combat_stand_and_fight_latched
    def latch_stand_and_fight(info, *, guid=None):
        nonlocal combat_stand_and_fight_latched,combat_stand_and_fight_logged
        combat_stand_and_fight_latched=True
        if not combat_stand_and_fight_logged:
            combat_stand_and_fight_logged=True
            row={**info,'epoch':time.time()}
            if guid is not None:
                row['guid']=guid
            d.setdefault('stand_and_fight_events',[]).append(row)
    def encounter(state,guid):
        if jadefire_aggressive_pack():
            ids=directed_attacker_ids(state,self_guid) | ({guid} if guid else set())
            return jadefire_pack_units(state,ids,now=b.stream_now()) is not None
        ok = (
            bounded_encounter(
                state,self_guid,guid,
                max_level_delta=max_defend_level_delta(),
                max_attackers=max_simultaneous_attackers(),
                multi_max_level_delta=multi_attacker_max_level_delta(),
            )
            if add_trial else not (directed_attacker_ids(state,self_guid)-{guid})
        )
        if not ok and (guid is None or guid in directed_attacker_ids(state,self_guid)):
            stand_slow,_=should_stand_and_fight_slowed(
                state,self_guid=self_guid,active_auras=_self_active_auras(state),
                latched=sync_stand_and_fight_latch(state),
            )
            if stand_slow:
                return True
        return ok
    def incoming_check(state,guid):
        return guid in directed_attacker_ids(state,self_guid) and encounter(state,guid)
    def neighbor_blockers(state,target,here,now,attackers,caught_up):
        records=evaluate(state,target,here,now,rows,attackers,caught_up,max_defend_level_delta=max_defend_level_delta(),hostile_entries=hostile)
        partners=jadefire_caster_partner_ids(state,target,now) if caught_up else set()
        for risk in records:
            if not risk['blocked']:continue
            if risk['neighbor'] in partners:continue
            if add_trial and caught_up:
                if risk['neighbor'] in attackers and encounter(state,target['guid']):continue
                if (risk['neighbor'] not in directed_attacker_ids(state,self_guid)
                    and not risk['source'].startswith('unsupported')
                    and ((risk['entry'] in REVIEWED_NEUTRAL_BEASTS and risk['reason']=='reviewed neutral wildlife; current and predicted adjacency')
                         or risk['reason']=='neutral wildlife; current and predicted adjacency')):continue
            yield risk
    def isolated_blocker_clear(state,unit,here):
        ids=directed_attacker_ids(state,self_guid)
        if ids-{unit['guid']} or state.get('errors') or not state.get('transport_poll',{}).get('caught_up'):
            return False
        now=b.stream_now()
        ref=estimated_position(unit,now)[0]
        return (not list(neighbor_blockers(state,dict(unit,position=ref),here,now,ids,True))
                and not list(neighbor_blockers(state,dict(unit,position=ref),ref,now,ids,True))
                and not bow_assist_blockers(unit,state['visible_objects'],now,rows,hostile,
                                            float(P.get('bow_assist_screen_yards',18))))
    last_report_save={'t':None}
    report_save_interval=float(P.get('report_save_interval_seconds',30.0))
    def save(*_, force=False):
        now_s=time.monotonic()
        if not force and last_report_save['t'] is not None and report_save_interval>0 and (now_s-last_report_save['t'])<report_save_interval:
            return False
        atomic_write_json(report, d)
        last_report_save['t']=time.monotonic()
        return True
    def commit(chunk,reply,actual):
        nonlocal escape
        escape,committed=commit_accepted_move(escape,chunk,reply,actual,getattr(movement_rpc,'last_solved_info',None))
        b._escape_route=b.travel_return_route=escape
        return committed
    pending_three=None
    triple=None
    def triple_tick(st):
        nonlocal triple
        if not jadefire_aggressive_pack():return None
        ids=directed_attacker_ids(st,self_guid)
        if not ids and st['self'].get('in_combat') is False:
            triple=None;return None
        if len(ids)>=4:return 'jadefire_four_attackers'
        if combat_rot and (triple or len(ids)==3):combat_rot.update(st)
        if triple is None and len(ids)==3 and jadefire_pack_units(st,ids,now=b.stream_now()) is not None:
            active=bool(combat_rot and combat_rot.has_aura(self_guid,20230))
            ready=bool(combat_rot and combat_rot.jadefire_retaliation_ready())
            triple={'ids':sorted(ids),'cursor':b.cursor,'baseline':combat_rot.retaliation_confirmations if combat_rot else 0,
                    'mode':'burst' if active else 'try_burst' if ready else 'kill_one',
                    'origin':list(b.submitted_position[:3])}
            d.setdefault('jadefire_triples',[]).append(triple)
        if triple:
            return triple_kill_decision(triple,st,combat_rot.retaliation_confirmations if combat_rot else 0)
        return None
    full_at_combat_start=False
    three_used=False
    def observe_three(state,source):
        nonlocal pending_three,full_at_combat_start
        if not three_profiles or three_used:return False
        if pending_three is not None:return True
        if stop_requested['reason']:return False
        here=list(b.submitted_position[:3])
        me=state.get('self') or {}
        if me.get('in_combat') is False and not directed_attacker_ids(state,self_guid):
            full_at_combat_start=jadefire_three.full_idle(state,self_guid)
            return False
        if not inside(here) or not level_in_stage(me.get('level',0)):return False
        selected=select_profile(three_profiles,state,self_guid,here,escape,anchor,rows,
                                full_at_start=full_at_combat_start)
        if not selected:return False
        name,profile,actors=selected
        pending_three=(name,profile,{u['guid'] for u in actors})
        d['jadefire_three_response']={'status':'selected','profile':name,'source':source,
            'trigger_cursor':b.cursor,'trigger_time':time.time(),'trigger_health':me['health'],
            'full_at_combat_start':full_at_combat_start,'retreat_ratio':profile.retreat_ratio,
            'potion_ratio':profile.potion_ratio,
            'origin':here,'peak_attackers':3,'pack':[{'guid':u['guid'],'entry':u['entry'],
                'level':u['level'],'health':u['health']} for u in actors]}
        return True
    def assess_path(state,here,ps,target=None,*,allow_pass_fightable=False):
        aa={x['guid'] for x in active_attackers(state,self_guid)}
        # Target exception is usable only in a validated contact approach.
        lb=P.get('level_band',(16,18))
        opts={
            'max_level_delta':max_target_level_delta(),
            'max_defend_level_delta':max_defend_level_delta(),
            'allow_pass_fightable':bool(allow_pass_fightable and P.get('path_pass_fightable', True)),
        }
        if target and P.get('reviewed_contact'):
            opts.update({'selected_min':lb[0] if P.get('database_targets') else 16,'selected_max':lb[1]})
        now=b.stream_now()
        partners=jadefire_caster_partner_ids(state,target,now)
        risks=[x for x in assess(state,here,ps,target,hostile,now,aa,**opts)
               if x['blocked'] and (x['guid'] not in partners or x['high_danger'])]
        if target and jadefire_aggressive_pack() and not aa:
            return plan_pack(state,here,ps,risks,target) is not None
        if risks:d['last_path_blockers']=risks
        return not risks
    def plan_pack(state,here,ps,risks,target=None):
        now=b.stream_now()
        return jadefire_review_approach(state,here,ps,risks,target,self_guid=self_guid,now=now,
            neighbors_fn=neighbor_blockers,
            assist_fn=lambda unit:bow_assist_blockers(unit,state['visible_objects'],now,rows,hostile,
                                                      float(P.get('bow_assist_screen_yards',18))))
    def melee_neighbors(state,target,here,now,attackers,caught_up):
        risks=list(neighbor_blockers(state,target,here,now,attackers,caught_up))
        if jadefire_aggressive_pack() and caught_up and not attackers:
            if plan_pack(state,here,points([here]),[],target) is not None:
                return []
            if not risks:
                return [{'reason':'jadefire_pack_not_admitted'}]
        return risks
    def incoming_surface_clear(state,here,ps,target,ids,*,restricted):
        now=b.stream_now()
        partners=jadefire_caster_partner_ids(state,target,now)
        if jadefire_aggressive_pack():
            actual=directed_attacker_ids(state,self_guid)
            if target['guid'] not in actual or jadefire_pack_units(state,actual,now=now) is None:
                return False
            partners=actual-{target['guid']}
        if restricted and ids-({target['guid']} | partners):return False
        risks=assess(state,here,ps,target,hostile,now,ids-partners,
                     max_level_delta=max(max_target_level_delta(),max_defend_level_delta()) if ids else max_target_level_delta(),
                     max_defend_level_delta=max_defend_level_delta(),allow_pass_fightable=not restricted,
                     selected_min=1 if restricted else None,
                     selected_max=state['self']['level']+max_defend_level_delta() if restricted else None)
        return not any(r['blocked'] and (r['guid'] not in partners or r['high_danger']) for r in risks)
    pending_search=None
    last_search_heading=None
    def forward_risks(state,here,ps):
        return [r for r in assess(state,here,ps,None,hostile,b.stream_now(),set(),
                                   max_level_delta=max_target_level_delta(),max_defend_level_delta=max_defend_level_delta()) if r['blocked']]
    def can_pass_forward_blocker(state,here,risk):
        return single_patrol_blocker_eligible(state,risk,self_guid,b.stream_now(),
                                              lambda unit:isolated_blocker_clear(state,unit,here))
    def move(ps,phase,target=None,edge_id=None,on_search_step=None,hint_target=None,allow_pass_fightable=False,blocker=False,forward_single=None,approach_pack=None):
        nonlocal pending_search,escape,last_search_heading
        here=list(b.submitted_position[:3]);is_field=phase in ('search','approach')
        d.pop('movement_stop',None)
        def stopped(reason,**kw):
            d['movement_stop']={'phase':phase,'origin':here,'reason':reason,'cursor':b.cursor,**kw}
            return False
        if is_field and not field_path(here,ps):raise RuntimeError('field surface outside rectangle')
        if phase=='approach' and P.get('check_approach_chunk_exit') and not P.get('engage_on_contact_trial'):
            if not approach_movement_points(here,ps):return stopped('approach has no displaced point')
        use_dynamic_search=(phase=='search')
        if use_dynamic_search:
            static_chunks=None
            remaining_ps=list(ps)
        else:
            seg_cap,tot_cap=move_chunk_caps(phase,P)
            static_chunks=list(_chunks(ps,here,max_segment=seg_cap,max_total=tot_cap))
            remaining_ps=None
        state=None
        index=0
        while True:
            if use_dynamic_search:
                if not remaining_ps:break
                if state is None:
                    state=b.drain()
                here=list(b.submitted_position[:3])
                open_now=is_open_search_area(state,here,b.stream_now(),hostile=hostile,self_guid=self_guid)
                seg_cap,tot_cap=move_chunk_caps('search',P,open_search=open_now)
                dyn_chunks=list(_chunks(remaining_ps,here,max_segment=seg_cap,max_total=tot_cap))
                if not dyn_chunks:break
                chunk=dyn_chunks[0]
                rest_after=[p for tail in dyn_chunks[1:] for p in tail]
                rem_before_chunk=len(dyn_chunks)
                rem_after_chunk=len(dyn_chunks)-1
            else:
                if index>=len(static_chunks):break
                chunk=static_chunks[index]
                rest_after=[p for tail in static_chunks[index+1:] for p in tail]
                rem_before_chunk=len(static_chunks)-index
                rem_after_chunk=len(static_chunks)-index-1
                if state is None:
                    state=b.drain()
                here=list(b.submitted_position[:3])
            me=state['self']
            if is_field and observe_three(state,phase):return stopped('three_response_pending')
            def _mounted_ride_through_ok(st_m):
                if phase!='migration' or not corridor_mount_enabled:
                    return False
                me_m=(st_m or {}).get('self') or {}
                if me_m.get('ghost'):
                    return False
                hp_m=float(me_m.get('health') or 0)
                max_hp_m=float(me_m.get('max_health') or 1)
                return hp_m>max(combat_floor(),max_hp_m*0.60)
            if me['health']<=combat_floor() or me.get('ghost'):return stopped('movement_state_unsafe')
            if (me['in_combat'] is not False or active_attackers(state,self_guid)) and not _mounted_ride_through_ok(state):return stopped('movement_state_unsafe')
            if stop_requested['reason']:return stopped(stop_requested['reason'])
            if is_field and not healthy_search(state):return stopped('field_state_or_budget')
            live=None
            hint_assess=None
            if target:
                live=next((o for o in state['visible_objects'] if o['guid']==target['guid']),None)
                if not live or occupied(live,self_guid):return stopped('target_became_ineligible')
                ref=estimated_position(live,b.stream_now())[0]
                if not allowed(live,ref,here,player_level=me.get('level'),blocker=blocker):return stopped('target_became_ineligible')
                if jadefire_priority_caster(live) and not jadefire_caster_pull_health(state):return stopped('caster_pull_health_below_minimum')
                if blocker and not isolated_blocker_clear(state,live,here):return stopped('blocker_no_longer_isolated')
                if P.get('short_step_approach') and math.dist(here,ref)<=(2.5 if P.get('engage_on_contact_trial') and not jadefire_aggressive_pack() else 5):return True
            elif phase=='search' and hint_target is not None:
                hint_live=next((o for o in state['visible_objects'] if o['guid']==hint_target['guid']),None)
                if not hint_live or occupied(hint_live,self_guid) or not candidate_identity(hint_live,defending=False,player_level=me.get('level')):
                    return stopped('hint_target_gone')
                hint_ref=estimated_position(hint_live,b.stream_now())[0]
                if not inside(hint_ref):
                    return stopped('hint_target_outside')
                scan_r=float(P.get('preferred_scan_radius',P.get('attack_radius',30)))
                if math.dist(here,hint_ref)<=scan_r:
                    action,view=search_boundary(state,here,healthy_search,scan)
                    if action=='select':
                        d.setdefault('search_yields',[]).append({'origin':here,'cursor':b.cursor,'edge':edge_id,'remaining_chunks':rem_before_chunk,'eligible':[v[1]['guid'] for v in view]})
                        return 'select'
                if hint_live.get('entry') in hostile:
                    cur_lv=int(me.get('level') or 0)
                    hint_lv=int(hint_live.get('level') or 99)
                    cur_hp=float(me.get('health') or 0)
                    cur_max=float(me.get('max_health') or 0)
                    if candidate_identity(hint_live,defending=False,player_level=cur_lv) and (cur_max<=0 or cur_hp>=cur_max*target_engage_min_ratio(cur_lv,hint_lv)):
                        if min(math.hypot(p['x']-hint_ref[0],p['y']-hint_ref[1]) for p in chunk)<VISIBLE_PATROL_HINT_HOSTILE_MIN_SAFE:
                            return stopped('hint_chunk_near_hostile')
                        hint_assess=hint_live
            forward_ok=False
            if approach_pack is not None:
                path_risks=forward_risks(state,here,chunk)
                reviewed=plan_pack(state,here,chunk,path_risks,live)
                if reviewed is None or not reviewed <= approach_pack:
                    return stopped('approach_pack_changed')
                forward_ok=True
            if forward_single is not None:
                if (phase!='search' or target is not None or directed_attacker_ids(state,self_guid)
                        or not escape or math.dist(escape['origin'],here)>.15):
                    return stopped('forward_step_state_changed')
                risks=forward_risks(state,here,chunk)
                if isinstance(forward_single,tuple):
                    reviewed=plan_pack(state,here,chunk,risks)
                    forward_ok=reviewed is not None and reviewed <= set(forward_single)
                    if not forward_ok:return stopped('forward_pack_changed')
                else:
                    forward_ok=(not risks or (len(risks)==1 and risks[0]['guid']==forward_single
                                              and can_pass_forward_blocker(state,here,risks[0])))
            if not _chunk_ok(chunk,here) or (not forward_ok and not _mounted_ride_through_ok(state) and not assess_path(state,here,chunk,live if target else hint_assess,allow_pass_fightable=allow_pass_fightable)):
                d['movement_stop']={'phase':phase,'origin':here,'destination':xyz(chunk[-1]),'reason':'bridge or live path risk gate','cursor':b.cursor};return False
            prepared=[]
            if phase=='approach' and P.get('check_approach_chunk_exit') and not P.get('engage_on_contact_trial'):
                now=b.stream_now()
                base_points=escape['points'] if escape else []
                if (not base_points or math.dist(here,escape['origin'])>.05
                    or math.dist(here,xyz(base_points[0]))>.05
                    or math.dist(xyz(base_points[-1]),anchor)>.1
                    or not assess_path(state,here,base_points)):
                    return stopped('current origin has no clear prebound return')
                for end in range(1,len(chunk)+1):
                    # _chunks prepends the origin to every RPC block. It is
                    # already covered by the prebound-return check above.
                    if not approach_movement_points(here,chunk[:end]):continue
                    candidate,rejects=select_chunk_exit(state,here,chunk[:end],escape,live,hostile,now,P.get('approach_exits',[]))
                    if not candidate or (P.get('approach_templates') and candidate['source']!='reviewed junction'):
                        d.setdefault('approach_exit_checks',[]).append({'cursor':b.cursor,'chunk':index+1,'proposed':xyz(chunk[end-1]),'selected':None,'rejected':rejects})
                        return stopped('approach chunk has no reviewed exit',destination=xyz(chunk[end-1]))
                    prepared.append(candidate)
                if not prepared:return stopped('approach chunk has no displaced point')
                d.setdefault('approach_exit_checks',[]).append({'cursor':b.cursor,'chunk':index+1,'proposed':xyz(chunk[-1]),'selected':prepared[-1]['source'],'reviewed_landings':len(prepared)})
            params=field_move_params(here,chunk) if is_field else {'points':chunk,'run':True}
            try:
                reply=movement_rpc('bridge.follow_path',params)
            except ValueError as exc:
                if is_field:
                    return stopped(f'surface_rejected:{exc}')
                raise
            land=reply.get('result',{}).get('submittedPosition')
            if not land:return stopped('missing_accepted_landing',reply=reply)
            actual=list(land[:3]);b.submitted_position=actual;b.position_context.submitted(land,b.cursor,RUN+str(len(d['moves'])),time.monotonic())
            committed=commit(chunk,reply,actual);d['moves'].append({'phase':phase,'origin':here,'points':committed,'actual':actual,'run':True,'cursor':b.cursor,'epoch':time.time()})
            matched=min(prepared,key=lambda e:math.dist(e['origin'],actual),default=None)
            if matched and math.dist(matched['origin'],actual)<=.05:
                escape=dict(matched,origin=actual,points=points([actual])+matched['points'][1:]);b._escape_route=b.travel_return_route=escape
            state=b.drain()
            if is_field and observe_three(state,phase+'_landing'):
                return stopped('three_response_pending',actual=actual)
            expected_end=expected_landing_endpoint(chunk,getattr(movement_rpc,'last_solved_info',None))
            if math.dist(actual,expected_end)>.15 or (is_field and not inside(actual)):return stopped('partial_or_outside_landing',actual=actual)
            if len(d['moves'])==1 or (P.get('progression') and len(d['moves'])%20==0):save()
            if state['self']['in_combat'] is not False or active_attackers(state,self_guid) or (jadefire_aggressive_pack() and directed_attacker_ids(state,self_guid)):
                if is_field and jadefire_aggressive_pack():
                    return stopped('jadefire_pack_handoff',actual=actual)
                if phase=='approach' and (P.get('reviewed_contact') or P.get('engage_on_contact_trial')) and target:
                    aa={a['guid'] for a in active_attackers(state,self_guid)}
                    da=directed_attacker_ids(state,self_guid)
                    if aa=={target['guid']} or (state['self']['in_combat'] is True and da=={target['guid']}):
                        return 'incoming'
                if phase=='approach' and math.dist(actual,xyz(ps[-1]))<=.15:return True
                if _mounted_ride_through_ok(state):
                    d.setdefault('mount_ride_throughs',[]).append({'origin':here,'actual':actual,'hp':state['self'].get('health'),'cursor':b.cursor,'epoch':time.time()})
                else:
                    return stopped('combat_after_accepted_landing',actual=actual)
            if phase=='search':
                if math.hypot(actual[0]-here[0],actual[1]-here[1])>=2.0:
                    last_search_heading=(actual[0]-here[0],actual[1]-here[1])
                if escape and healthy_search(state):
                    compacted,compact_info=compact_escape(escape,actual,anchor,state,assess_path,reviewed_node_returns)
                    if compact_info:
                        escape=compacted;b._escape_route=b.travel_return_route=escape
                        d.setdefault('escape_compactions',[]).append({**compact_info,'cursor':b.cursor,'epoch':time.time()})
                if on_search_step is not None:
                    on_search_step(state,actual)
                action,view=search_boundary(state,actual,healthy_search,scan)
                if action=='unsafe':return stopped('field_state_after_accepted_landing',actual=actual)
                if action=='select':
                    if rest_after:pending_search=(actual,points([actual])+rest_after,edge_id)
                    d.setdefault('search_yields',[]).append({'origin':actual,'cursor':b.cursor,'edge':edge_id,'remaining_chunks':rem_after_chunk,'eligible':[v[1]['guid'] for v in view]})
                    return 'select' if rest_after else 'select_at_end'
            if use_dynamic_search:
                remaining_ps=(points([actual])+rest_after) if rest_after else []
            index+=1
        return True
    def maybe_drink_emergency_potion(st, reason):
        if consumables_ctrl is None:
            return None
        ev = consumables_ctrl.maybe_use_emergency_potion(st, reason=reason)
        if ev is not None:
            d.setdefault('emergency_potions', []).append({**ev, 'cursor': b.cursor, 'epoch': time.time()})
            d['consumables_summary'] = consumables_ctrl.summary()
        return ev
    corridor_mount_enabled = bool(P.get('corridor_mount_enabled', True))
    corridor_mount_spell_id = P.get('mount_spell_id')
    known_mount_spells = set()
    mount_cast_seq = [0]
    def _known_mount_set():
        s = set(known_mount_spells)
        if combat_rot is not None and getattr(combat_rot, 'known_spells', None):
            s.update(combat_rot.known_spells)
        return s
    def try_mount_corridor(reason, path_distance=None):
        if not corridor_mount_enabled:
            return None
        if liquid is not None and liquid.swim_at(b.submitted_position[:3]):
            return None
        mount_cast_seq[0] = (mount_cast_seq[0] % 250) + 1
        ev = mount_for_corridor(
            b,
            self_guid=self_guid,
            known_spells=_known_mount_set() or None,
            mount_spell_id=corridor_mount_spell_id,
            min_distance=float(P.get('corridor_mount_min_distance', 60.0)),
            path_distance=path_distance,
            reason=reason,
            cast_count=mount_cast_seq[0],
        )
        d.setdefault('mount_events', []).append({**ev, 'cursor': b.cursor, 'epoch': time.time()})
        return ev
    def ensure_dismounted(reason):
        ev = dismount_if_mounted(b, reason=reason)
        if ev.get('status') != 'not_mounted':
            d.setdefault('mount_events', []).append({**ev, 'cursor': b.cursor, 'epoch': time.time()})
        return ev
    def retreat():
        nonlocal escape,last_search_heading
        last_search_heading=None
        def _face_for_hamstring(angle):
            b.rpc('bridge.face',{'angle':float(angle)})
        cur_state=b.drain()
        if cur_state['self']['health']<=0 or cur_state['self'].get('ghost'):
            raise RuntimeError('corpse recovery required')
        target_anchor=list(((escape.get('safe_anchor') if escape else None) or anchor)[:3])
        escape_valid=False
        def _replan_retreat_from(cur_origin, st_live, *, force_repair=False):
            in_c_loc=st_live['self'].get('in_combat') is not False or bool(active_attackers(st_live,self_guid))
            seed_esc=(
                escape
                if (escape and escape.get('points'))
                else {
                    'origin': list(cur_origin[:3]),
                    'points': points([cur_origin[:3], target_anchor]),
                    'safe_anchor': list(target_anchor),
                    'source': 'emergency_recalibrate_seed',
                }
            )
            return straighten_escape(
                escape=seed_esc,
                actual=cur_origin,
                anchor=target_anchor,
                bounds=active_bounds_rects() or P.get('bounds'),
                route_back=route.get('back') or [],
                reviewed_returns=reviewed_node_returns,
                state=st_live,
                hostile=hostile,
                self_guid=self_guid,
                now=b.stream_now(),
                backend=b,
                emergency=in_c_loc,
                use_emergency_nav=True,
                max_targets=12 if (not escape_valid or force_repair) else 8,
                wall_budget=(1.60 if in_c_loc else 4.00) if (not escape_valid or force_repair) else (0.40 if in_c_loc else 0.80),
                query_timeout=(0.45 if in_c_loc else 0.80) if (not escape_valid or force_repair) else (0.22 if in_c_loc else 0.40),
                force_repair=force_repair,
            )
        here_entry=list(b.submitted_position[:3])
        escape,recal_info=recalibrate_retreat_escape(
            escape,
            here_entry,
            target_anchor,
            replan_fn=(None if P.get('return_only') else (lambda cur_act: _replan_retreat_from(cur_act, cur_state, force_repair=True))),
        )
        b._escape_route=b.travel_return_route=escape
        if recal_info:
            d.setdefault('emergency_escape_replans',[]).append({**recal_info,'trigger':'retreat_origin_mismatch','cursor':b.cursor,'epoch':time.time()})
        maybe_drink_emergency_potion(cur_state,'pre_retreat')
        if combat_rot is not None:
            combat_rot.update(cur_state)
        if combat_rot is not None and should_cast_pre_retreat_hamstring(
            b.submitted_position[:3], escape['safe_anchor'], in_combat=cur_state['self'].get('in_combat') is True
        ):
            ham=combat_rot.cast_retreat_hamstring(cur_state,b.submitted_position[:3],estimated_position,b.stream_now(),face_fn=_face_for_hamstring)
            if ham is not None:
                d.setdefault('retreat_hamstrings',[]).append({**ham,'stage':'pre_retreat','cursor':b.cursor})
                time.sleep(.08)
                cur_state=b.drain()
                combat_rot.update(cur_state)
        b.rpc('bridge.stop_attack',{})
        reverse_peel=d.get('field_stop')=='jadefire_peel_after_one'
        if not reverse_peel and not P.get('return_only') and escape and escape.get('points'):
            here_prune=list(b.submitted_position[:3])
            pruned_ps=prune_escape_self_loops(escape['points'],here_prune,escape['safe_anchor'],match_tol=1.5)
            if pruned_ps and len(pruned_ps)<len(escape['points']):
                before_n=len(escape['points'])
                escape=dict(escape,origin=here_prune,points=pruned_ps,source='retreat_self_loop_pruned')
                b._escape_route=b.travel_return_route=escape
                d.setdefault('escape_compactions',[]).append({'mode':'retreat_prune','source':'retreat_self_loop_pruned','before_len':before_n,'after_len':len(pruned_ps),'trimmed':before_n-len(pruned_ps),'origin':here_prune,'cursor':b.cursor,'epoch':time.time()})
        here_now=list(b.submitted_position[:3])
        escape_valid=validate_escape_points(escape['points'],here_now,escape['safe_anchor'])
        prefix_walkable=(_retreat_prefix_walkable(b,here_now,escape['points'],escape['safe_anchor']) if escape_valid else False)
        if not P.get('return_only') and ((not escape_valid) or (not prefix_walkable) or (not reverse_peel and math.dist(here_now,escape['safe_anchor'])>15.0)):
            geom=escape_geometry_metrics(escape['points'],here_now,escape['safe_anchor'])
            if (not escape_valid) or (not prefix_walkable) or geom['crooked'] or geom['bloated'] or (geom['straight']>=40.0 and geom['length']>geom['straight']*1.22+20.0):
                try:
                    rebound,info=_replan_retreat_from(here_now,cur_state,force_repair=(not prefix_walkable))
                    if info:
                        escape=rebound;b._escape_route=b.travel_return_route=escape
                        d.setdefault('emergency_escape_replans',[]).append({**info,'cursor':b.cursor,'epoch':time.time()})
                except PlanningYield:
                    cur_state=b.drain()
                    if cur_state['self']['health']<=0 or cur_state['self'].get('ghost'):
                        raise RuntimeError('corpse recovery required')
                except Exception as exc:
                    d.setdefault('emergency_escape_replans',[]).append({'status':'fallback_existing','reason':repr(exc),'cursor':b.cursor,'epoch':time.time()})
        max_steps=max(len(escape['points'])+20,200)
        if (not P.get('return_only')
                and cur_state['self'].get('in_combat') is False
                and not active_attackers(cur_state, self_guid)):
            mount_ev = try_mount_corridor('return_retreat', path_distance=math.dist(b.submitted_position[:3], escape['safe_anchor']))
            if mount_ev and mount_ev.get('status') == 'mounted':
                here_mounted = list(b.submitted_position[:3])
                if not _retreat_prefix_walkable(b, here_mounted, escape['points'], escape['safe_anchor']):
                    try:
                        cur_state = b.drain()
                        rebound, info = _replan_retreat_from(here_mounted, cur_state, force_repair=True)
                        if info:
                            escape = rebound; b._escape_route = b.travel_return_route = escape
                            d.setdefault('emergency_escape_replans', []).append({**info, 'trigger': 'post_mount_prefix_check', 'cursor': b.cursor, 'epoch': time.time()})
                    except PlanningYield:
                        cur_state = b.drain()
                        if cur_state['self']['health'] <= 0 or cur_state['self'].get('ghost'):
                            raise RuntimeError('corpse recovery required')
                    except Exception as exc:
                        d.setdefault('emergency_escape_replans', []).append({'status': 'post_mount_fallback_existing', 'reason': repr(exc), 'cursor': b.cursor, 'epoch': time.time()})
        last_valerr_replan_origin=None
        progress_steps=0
        total_partial_stops=0
        consecutive_stalled_partials=0
        stalled_since=None
        try:
            while progress_steps<max_steps:
                here=list(b.submitted_position[:3])
                if math.dist(here,escape['safe_anchor'])<=.1:
                    break
                if P.get('return_only'):
                    seg_cap,tot_cap=7,7
                elif (combat_rot is not None and cur_state['self'].get('in_combat') is True
                      and combat_rot.needs_hamstring_chunk(cur_state,here,estimated_position,b.stream_now())):
                    seg_cap,tot_cap=12,RETREAT_HAMSTRING_CHUNK_YARDS
                else:
                    seg_cap,tot_cap=12,RETREAT_FAST_CHUNK_YARDS
                chunks=return_chunks(escape['points'],here,escape['safe_anchor'],max_segment=seg_cap,max_total=tot_cap)
                if not chunks:
                    break
                chunk=chunks[0]
                assert _chunk_ok(chunk,here)
                if P.get('return_only'):
                    state=b.drain();me=state['self']
                    if (me['in_combat'] is not False or active_attackers(state,self_guid) or me.get('ghost')
                        or me['health']!=me['max_health'] or state.get('errors')
                        or not assess_path(state,here,chunk)):
                        raise RuntimeError('return-only corridor blocked by live state')
                try:
                    reply=movement_rpc('bridge.follow_path',{'points':chunk,'run':True})
                except ValueError as exc:
                    if (not P.get('return_only')
                            and (last_valerr_replan_origin is None or math.dist(here,last_valerr_replan_origin)>0.5)):
                        last_valerr_replan_origin=list(here)
                        cur_state=b.drain()
                        if cur_state['self']['health']<=0 or cur_state['self'].get('ghost'):
                            raise RuntimeError('corpse recovery required')
                        rebound,info=_replan_retreat_from(here,cur_state,force_repair=True)
                        if info:
                            escape=rebound;b._escape_route=b.travel_return_route=escape
                            d.setdefault('emergency_escape_replans',[]).append({**info,'trigger':repr(exc),'cursor':b.cursor,'epoch':time.time()})
                            continue
                    raise
                land=reply.get('result',{}).get('submittedPosition')
                if not land:raise RuntimeError('recovery command not accepted')
                actual=list(land[:3]);b.submitted_position=actual;b.position_context.submitted(land,b.cursor,RUN+str(len(d['moves'])),time.monotonic())
                last_solved=getattr(movement_rpc,'last_solved_info',None)
                expected_end=expected_landing_endpoint(chunk,last_solved)
                if math.dist(actual,expected_end)>.1:
                    if P.get('return_only'):
                        d['partial_return']={'origin':here,'requested':list(expected_end),'submitted':actual,'cursor':b.cursor}
                        raise RuntimeError('partial recovery endpoint; retain owner')
                    cur_state=b.drain()
                    maybe_drink_emergency_potion(cur_state,'mid_retreat')
                    if combat_rot is not None:
                        combat_rot.update(cur_state)
                    if cur_state['self']['health']<=0 or cur_state['self'].get('ghost'):
                        raise RuntimeError('corpse recovery required')
                    new_escape,suffix,partial_info=reconcile_partial_retreat_chunk(
                        escape,
                        chunks,
                        chunk,
                        here,
                        actual,
                        last_solved,
                        replan_fn=(lambda cur_act: _replan_retreat_from(cur_act, cur_state, force_repair=True)),
                    )
                    if new_escape is None:
                        d['partial_return']={'origin':here,'requested':list(expected_end),'submitted':actual,'cursor':b.cursor}
                        raise RuntimeError('partial recovery endpoint; retain owner')
                    escape=new_escape;b._escape_route=b.travel_return_route=escape
                    total_partial_stops+=1
                    moved_dist=math.dist(here,actual)
                    d.setdefault('partial_returns',[]).append({
                        'origin':here,'requested':list(expected_end),'submitted':actual,
                        'moved_dist':round(moved_dist,3),'mode':(partial_info or {}).get('mode'),
                        'cursor':b.cursor,'epoch':time.time(),
                    })
                    if moved_dist>=0.05:
                        d['moves'].append({'phase':'recovery','origin':here,'points':chunk,'actual':actual,'run':True,'cursor':b.cursor,'epoch':time.time()})
                    if moved_dist>=PARTIAL_RETREAT_PROGRESS_YARDS:
                        progress_steps+=1
                        consecutive_stalled_partials=0
                        stalled_since=None
                        if (combat_rot is not None and cur_state['self'].get('in_combat') is True
                            and math.dist(actual,escape['safe_anchor'])>.2
                            and combat_rot.needs_hamstring_chunk(cur_state,actual,estimated_position,b.stream_now())):
                            back_angle=math.atan2(here[1]-actual[1],here[0]-actual[0])%(2*math.pi)
                            ham=combat_rot.cast_retreat_hamstring(cur_state,actual,estimated_position,b.stream_now(),face_fn=_face_for_hamstring,fallback_face_angle=back_angle)
                            if ham is not None:
                                d.setdefault('retreat_hamstrings',[]).append({**ham,'stage':'mid_retreat','cursor':b.cursor})
                                time.sleep(.08)
                                cur_state=b.drain()
                                combat_rot.update(cur_state)
                    else:
                        consecutive_stalled_partials+=1
                        if stalled_since is None:
                            stalled_since=time.monotonic()
                    if not suffix:
                        break
                    if (total_partial_stops>=MAX_TOTAL_PARTIAL_RETREAT_STOPS
                            or consecutive_stalled_partials>=MAX_CONSECUTIVE_PARTIAL_RETREAT_STALLS
                            or (stalled_since is not None and (time.monotonic()-stalled_since)>=MAX_PARTIAL_RETREAT_STALL_SECONDS)):
                        d['partial_return']={'origin':here,'requested':list(expected_end),'submitted':actual,'stalled':True,'cursor':b.cursor}
                        raise RuntimeError('partial recovery stalled; retain owner')
                    time.sleep(
                        PARTIAL_RETREAT_STALL_SLEEP_SECONDS
                        if moved_dist<PARTIAL_RETREAT_PROGRESS_YARDS
                        else PARTIAL_RETREAT_PROGRESS_SLEEP_SECONDS
                    )
                    cur_state=b.drain()
                    if cur_state['self']['health']<=0 or cur_state['self'].get('ghost'):
                        raise RuntimeError('corpse recovery required')
                    continue
                consecutive_stalled_partials=0
                stalled_since=None
                progress_steps+=1
                d['moves'].append({'phase':'recovery','origin':here,'points':chunk,'actual':actual,'run':True,'cursor':b.cursor,'epoch':time.time()})
                cur_state=b.drain()
                maybe_drink_emergency_potion(cur_state,'mid_retreat')
                if combat_rot is not None:
                    combat_rot.update(cur_state)
                if cur_state['self']['health']<=0 or cur_state['self'].get('ghost'):raise RuntimeError('corpse recovery required')
                escape,suffix,detour_info=reconcile_retreat_escape_after_chunk(
                    escape,
                    chunks,
                    actual,
                    replan_fn=(None if P.get('return_only') else (lambda cur_act: _replan_retreat_from(cur_act, cur_state, force_repair=True))),
                )
                b._escape_route=b.travel_return_route=escape
                if detour_info:
                    d.setdefault('emergency_escape_replans',[]).append({**detour_info,'cursor':b.cursor,'epoch':time.time()})
                if (combat_rot is not None and cur_state['self'].get('in_combat') is True
                    and math.dist(actual,escape['safe_anchor'])>.2
                    and combat_rot.needs_hamstring_chunk(cur_state,actual,estimated_position,b.stream_now())):
                    back_angle=math.atan2(here[1]-actual[1],here[0]-actual[0])%(2*math.pi)
                    ham=combat_rot.cast_retreat_hamstring(cur_state,actual,estimated_position,b.stream_now(),face_fn=_face_for_hamstring,fallback_face_angle=back_angle)
                    if ham is not None:
                        d.setdefault('retreat_hamstrings',[]).append({**ham,'stage':'mid_retreat','cursor':b.cursor})
                        time.sleep(.08)
                        cur_state=b.drain()
                        combat_rot.update(cur_state)
                if not suffix:
                    break
        finally:
            ensure_dismounted('post_retreat')
        if not P.get('return_only') and math.dist(b.submitted_position[:3],escape['safe_anchor'])<=.2:
            cur_state=b.drain()
            if cur_state['self'].get('in_combat') is not False or active_attackers(cur_state,self_guid):
                to_refuge,from_refuge=resolve_guard_retreat_tail(P)
                if to_refuge:
                    if (combat_rot is not None and cur_state['self'].get('in_combat') is True
                            and math.dist(b.submitted_position[:3],to_refuge[-1][:3])>20.0):
                        combat_rot.update(cur_state)
                        ham=combat_rot.cast_retreat_hamstring(cur_state,b.submitted_position[:3],estimated_position,b.stream_now(),face_fn=_face_for_hamstring)
                        if ham is not None:
                            d.setdefault('retreat_hamstrings',[]).append({**ham,'stage':'pre_guard_tail','cursor':b.cursor})
                            time.sleep(.08)
                            cur_state=b.drain()
                            combat_rot.update(cur_state)
                            b.rpc('bridge.stop_attack',{})
                    def _set_tail_pos(land_pos):
                        pos3=list(land_pos[:3])
                        b.submitted_position=pos3
                        b.position_context.submitted(land_pos,b.cursor,RUN+str(len(d['moves'])),time.monotonic())
                    def _rec_tail_move(phase_name,origin_pt,ch,act):
                        d['moves'].append({'phase':phase_name,'origin':origin_pt,'points':ch,'actual':act,'run':True,'cursor':b.cursor,'epoch':time.time()})
                    tail_opts=guard_retreat_tail_options(P)
                    def _defend_tail():
                        tick_cb=(lambda st,tgt,dist:combat_rot.tick_combat(st,tgt,dist)) if combat_rot is not None else None
                        return defend_at_refuge(
                            self_guid=self_guid,
                            get_pos=lambda:b.submitted_position,
                            drain_fn=b.drain,
                            rpc_fn=movement_rpc,
                            stream_now_fn=b.stream_now,
                            combat_tick_fn=tick_cb,
                        )
                    tail_rec=retreat_through_guard_tail(
                        to_refuge=to_refuge,
                        from_refuge=from_refuge,
                        safe_anchor=escape['safe_anchor'],
                        self_guid=self_guid,
                        get_pos=lambda:b.submitted_position,
                        set_pos=_set_tail_pos,
                        drain_fn=b.drain,
                        follow_path_fn=lambda ch:movement_rpc('bridge.follow_path',{'points':ch,'run':True}),
                        record_move_fn=_rec_tail_move,
                        settle_seconds=tail_opts['settle_seconds'],
                        guarded=tail_opts['guarded'],
                        defend_fn=_defend_tail if tail_opts['allow_self_defense'] else None,
                        stream_now_fn=b.stream_now,
                        get_last_solved_info_fn=lambda:getattr(movement_rpc,'last_solved_info',None),
                    )
                    d.setdefault('guard_refuge_retreats',[]).append({**tail_rec,'cursor':b.cursor,'epoch':time.time()})
                    act_now=list(b.submitted_position[:3])
                    if tail_rec.get('returned_to_anchor'):
                        escape=dict(escape,origin=act_now,points=points([act_now]));b._escape_route=b.travel_return_route=escape
                    elif math.dist(act_now,escape['origin'])>.15:
                        back_tail=from_refuge if (from_refuge and math.dist(act_now,from_refuge[0][:3])<=.25) else list(reversed(to_refuge))
                        idx_near=min(range(len(back_tail)),key=lambda i:math.dist(act_now,back_tail[i][:3]))
                        escape=dict(escape,origin=act_now,points=points([act_now]+back_tail[idx_near+1:]))
                        b._escape_route=b.travel_return_route=escape
    def wait_recovery(limit, *, target_ratio=1.0, allow_incoming=False, allow_stop_level=False, anchor_combat_wait_seconds=0.0, allow_outside_bounds=False, allow_walk_regen=False):
        nonlocal escape
        if P.get('strict_field_recovery'):
            target_ratio=max(target_ratio,search_hp_ratio())
            allow_walk_regen=False
        pending_since=None
        anchor_combat_since=None
        cc_wait_since=None
        cc_wait_budget_s=float(P.get('cc_wait_budget_seconds',DEFAULT_CC_WAIT_BUDGET_SECONDS))
        cons_sess=consumables_ctrl.new_recovery_session(target_hp_ratio=target_ratio, allow_walk_regen=allow_walk_regen) if consumables_ctrl is not None else None
        last_state=None
        try:
            while time.monotonic()<limit:
                if not allow_stop_level and stop_requested['reason']:
                    return 'stop_requested',{'reason':stop_requested['reason'],'health':(b.state or {}).get('self',{}).get('health')}
                s=b.drain();last_state=s;m=s['self'];cur_here=list(b.submitted_position[:3])
                escape,esc_synced=sync_escape_vertical_origin(escape,cur_here)
                if esc_synced:
                    b._escape_route=b.travel_return_route=escape
                lv_ok=level_at_or_in_stage(m.get('level',0)) if allow_stop_level else level_in_stage(m.get('level',0))
                if m['health']<=0 or m.get('ghost') or not lv_ok or s.get('errors') or not s.get('transport_poll',{}).get('caught_up'):
                    return 'unsafe',{'health':m.get('health'),'max_health':m.get('max_health'),'in_combat':m.get('in_combat'),'level':m.get('level')}
                if m['in_combat'] is not False or directed_attacker_ids(s,self_guid):
                    if cons_sess is not None:
                        cons_sess.on_combat_interrupt(s)
                    if allow_incoming and observe_three(s,'recovery'):
                        return 'incoming_engage',{'reason':'three_response_pending','cursor':b.cursor}
                    if not allow_incoming:
                        if anchor_combat_wait_seconds>0 and math.dist(cur_here,anchor[:3])<=0.25:
                            if anchor_combat_since is None:
                                anchor_combat_since=time.monotonic()
                            if time.monotonic()-anchor_combat_since<anchor_combat_wait_seconds:
                                time.sleep(.25);continue
                        return 'unsafe',{'health':m.get('health'),'in_combat':m.get('in_combat'),'attackers':sorted(directed_attacker_ids(s,self_guid))}
                    if is_temporary_cc_state(s) and cc_wait_eligible(s,self_guid=self_guid,health_floor=combat_floor())[0]:
                        if cc_wait_since is None:
                            cc_wait_since=time.monotonic()
                        if time.monotonic()-cc_wait_since<cc_wait_budget_s:
                            time.sleep(.15);continue
                    cc_wait_since=None
                    decision,detail=evaluate_recovery_incoming(s,cur_here,escape,combat_floor(),encounter,b.stream_now(),allow_outside_bounds=allow_outside_bounds,active_auras=_self_active_auras(s),latched_stand_and_fight=sync_stand_and_fight_latch(s))
                    if decision=='engage' and detail.get('reason')=='stand_and_fight_slowed':
                        latch_stand_and_fight({**detail,'trigger':'recovery_slowed','cursor':b.cursor})
                    if decision=='pending':
                        if pending_since is None:pending_since=time.monotonic()
                        flee_ok,_=fleeing_return_wait_eligible(s,cur_here,self_guid=self_guid,hostile=hostile)
                        pend_lim=max(incoming_pending_timeout_seconds(),float(P.get('fleeing_pending_timeout_seconds',DEFAULT_FLEEING_PENDING_TIMEOUT_SECONDS))) if flee_ok else incoming_pending_timeout_seconds()
                        if time.monotonic()-pending_since>=pend_lim:
                            d.setdefault('recovery_incoming_decisions',[]).append({'decision':'retreat','cursor':b.cursor,'epoch':time.time(),**detail,'reason':'pending_attacker_timeout'})
                            return 'incoming_retreat',detail
                        time.sleep(.08);continue
                    d.setdefault('recovery_incoming_decisions',[]).append({'decision':decision,'cursor':b.cursor,'epoch':time.time(),**detail})
                    return ('incoming_engage' if decision=='engage' else 'incoming_retreat'),detail
                sync_stand_and_fight_latch(s)
                pending_since=None
                anchor_combat_since=None
                if combat_rot is not None:
                    combat_rot.tick_idle(s)
                if cons_sess is not None:
                    cons_sess.check_pre_combat_threat(s,cur_here,allow_incoming=allow_incoming)
                    if cons_sess.tick(s,cur_here,allow_incoming=allow_incoming):
                        d['consumables_summary']=consumables_ctrl.summary()
                        ret_detail={'health':m['health'],'max_health':m['max_health'],'target_ratio':target_ratio}
                        if allow_walk_regen:
                            ret_detail['allow_walk_regen']=True
                        if cons_sess.events:
                            ret_detail['consumables']=cons_sess.events
                        return 'ready',ret_detail
                    time.sleep(cons_sess.poll_interval())
                else:
                    if m['health']>=m['max_health']*target_ratio:
                        return 'ready',{'health':m['health'],'max_health':m['max_health'],'target_ratio':target_ratio}
                    time.sleep(.25)
            return 'timeout',{'health':b.state['self'].get('health'),'target_ratio':target_ratio}
        finally:
            if cons_sess is not None:
                cons_sess.ensure_standing(last_state or b.state)
                d['consumables_summary']=consumables_ctrl.summary()
    def defend_login_anchor_once(limit):
        here=list(b.submitted_position[:3]); entries=P.get('anchor_defense_entries') or ()
        if not entries or math.dist(here,anchor)>.15:
            return False
        until=min(limit,time.monotonic()+9.0)
        initial=b.drain()
        target=anchor_defense_target(initial,self_guid,entries)
        if target is None or initial['self']['health']<.65*initial['self']['max_health']:
            return False
        guid=target['guid']
        rec={'entry':target['entry'],'guid':guid,'cursor':b.cursor,'health':initial['self']['health'],
             'status':'awaiting_melee'}
        d.setdefault('anchor_self_defense',[]).append(rec);save()

        def check(st, target_guid):
            live=anchor_defense_target(st,self_guid,entries)
            return live is not None and live['guid']==target_guid

        contact=None
        while time.monotonic()<until:
            st=b.drain()
            if (st['self'].get('in_combat') is False and not directed_attacker_ids(st,self_guid)
                    and st.get('transport_poll',{}).get('caught_up') and not st.get('errors')):
                rec['status']='leashed_while_closing';return True
            if not check(st,guid) or st['self']['health']<.60*st['self']['max_health']:
                break
            b.target=next(u for u in st['visible_objects'] if u['guid']==guid)
            gate=b._contact_gate(seconds=0,attacker_check=check,min_health_ratio=.60)
            if gate.get('ready'):
                contact=gate.get('contact');break
            time.sleep(.12)
        if not contact:
            rec['status']='melee_unconfirmed';save();return False

        def refresh():
            st=b.state
            if not check(st,guid):
                raise DispatchStop('anchor_attacker_changed',{'cursor':b.cursor})
            maybe_drink_emergency_potion(st,'anchor_defense')

        def dispatch(method,params):
            if method=='bridge.start_attack' and not check(b.state,guid):
                raise DispatchStop('anchor_attacker_changed',{'cursor':b.cursor})
            return b.rpc(method,params)

        proof=CombatOutcome(b.session_id,guid,b.cursor)
        rec.update(status='fighting',dispatch_cursor=b.cursor);save()
        try:
            phase,_=fight(dispatch,b.drain,guid,here,b.stream_now,budget=min(30.0,max(0.,limit-time.monotonic())),
                start_range=5,contact_evidence=contact,refresh_target=refresh,attacker_check=check,
                on_combat_tick=combat_rot.tick_combat if combat_rot is not None else None)
            rec['status']=phase['outcome']
        except DispatchStop as exc:
            rec['status']=exc.reason
        after=b.drain();terminal=proof.observe(after).terminal
        rec.update(terminal=terminal,health_after=after['self']['health'],finished_cursor=b.cursor)
        if combat_rot is not None:d['warrior_combat']=combat_rot.summary()
        save()
        return terminal=='dead' or (after['self']['in_combat'] is False and not directed_attacker_ids(after,self_guid))

    def readiness(limit):
        defense_enabled=bool(P.get('anchor_defense_entries')) and not P.get('return_only')
        status,detail=wait_recovery(limit,target_ratio=1.0,allow_incoming=False,allow_stop_level=True,
                                    anchor_combat_wait_seconds=0.0 if defense_enabled else 60.0)
        if defense_enabled and status=='unsafe' and detail.get('in_combat') is True and defend_login_anchor_once(limit):
            status,detail=wait_recovery(limit,target_ratio=1.0,allow_incoming=False,allow_stop_level=True,allow_walk_regen=True)
        d.setdefault('anchor_readiness',[]).append({'status':status,'detail':detail,'cursor':b.cursor})
        return status=='ready'
    def healthy_search(state):
        m=state['self']
        need=m['max_health']*search_move_hp_ratio()
        return (level_in_stage(m.get('level',0)) and m['health']>=need and not m.get('ghost')
                and m['in_combat'] is False and not active_attackers(state,self_guid)
                and (not jadefire_aggressive_pack() or not directed_attacker_ids(state,self_guid))
                and state.get('transport_poll',{}).get('caught_up') and not state.get('errors')
                and time.monotonic()<deadline)

    projection_failures=ProjectionFailures()
    def connect_patrol(here,attempted,attempted_connectors,alternate=False):
        """Recover a reviewed next leg from a displaced accepted landing."""
        edges=patrol_edges(P,alternate)
        starts=[]
        for e in edges:
            node=e['path'][0]
            if e['id'] not in attempted and node not in starts:starts.append(node)
        candidates=[n for n in starts if (tuple(here),tuple(n)) not in attempted_connectors
                    and not projection_failures.contains(here,n)]
        for node in sorted(candidates,key=lambda n:math.dist(here,n))[:2]:
            key=(tuple(here),tuple(node))
            if key in attempted_connectors:continue
            attempted_connectors.add(key)
            state=b.drain()
            if not healthy_search(state):return False
            try:
                b._nav.reset();ps=surface(b,here,node)
            except PlanningYield as exc:
                d.setdefault('patrol_connectors',[]).append({'to':node,'branch':'planning_yield','reason':str(exc)})
                return False
            except RuntimeError as exc:
                projection_failures.record(here,node,exc)
                d.setdefault('patrol_connectors',[]).append({'to':node,'branch':'nav_rejected','reason':str(exc)});continue
            state=b.drain()
            if not healthy_search(state):return False
            if not field_path(here,ps) or not assess_path(state,here,ps):
                d.setdefault('patrol_connectors',[]).append({'to':node,'branch':'bounds_or_risk'});continue
            arrived=move(ps,'search')
            d.setdefault('patrol_connectors',[]).append({'to':node,'branch':arrived if isinstance(arrived,str) else 'arrived' if arrived else 'movement_stopped','actual':list(b.submitted_position[:3])})
            if arrived or math.dist(here,b.submitted_position[:3])>.15:return arrived
        return False

    bow_pull = bool(P.get('bow_pull'))
    bow_cast_count = 0
    d['trial_config']['bow_pull'] = bow_pull
    d['trial_config']['jadefire_aggressive_pack'] = jadefire_aggressive_pack()
    d['trial_config']['jadefire_priority_caster_guids'] = list(P.get('jadefire_priority_caster_guids') or ())
    if bow_pull:
        d['trial_config']['bow_policy'] = 'risky_melee_landing_safe_firing_spot'

    def pull_with_bow(guid, here, end):
        nonlocal bow_cast_count
        assist_radius = float(P.get('bow_assist_screen_yards', 0))

        def sample():
            st = b.drain()
            v = next((v for v in st['visible_objects'] if v['guid'] == guid), None)
            if not v:
                return st, None, None
            ref = estimated_position(v, b.stream_now())[0]
            return st, v, ref

        def bow_los(a, c):
            return check_line_of_sight(b, a, c)

        def bow_route(st, v, ref):
            now = b.stream_now()
            target_at = dict(v, position=ref)
            return choose_pull_route(here, ref,
                                     lambda pos: neighbor_blockers(st,target_at,pos,now,set(),True),
                                     hostile, los_check=bow_los)

        def permitted(st, v, ref):
            observe_three(st,'bow_preflight')
            return (not stop_requested['reason'] and healthy_search(st) and v is not None
                    and not directed_attacker_ids(st,self_guid)
                    and not st['self'].get('mounted') and st['self'].get('stand_state') == 0
                    and st['self'].get('ammo_id') == ARROW_ENTRY and arrow_count(st, self_guid) > 0
                    and 9 <= math.dist(here, ref) <= 30 and abs(here[2] - ref[2]) <= 5
                    and allowed(v, ref, here, player_level=st['self'].get('level'))
                    and not occupied(v, self_guid)
                    and bow_los(here, ref) is not False
                    and bow_route(st, v, ref)[0] == 'bow'
                    and (not jadefire_aggressive_pack() or plan_pack(st,here,points([here]),[],v) is not None)
                    and assess_path(st, here, points([here]), v))

        st, v, ref = sample()
        if v is not None and ref is not None and bow_los(here, ref) is False:
            return end('bow_no_line_of_sight')
        if not permitted(st, v, ref):
            return end('bow_pull_safety_or_range')
        if assist_radius and (blocked := bow_assist_blockers(v, st['visible_objects'], b.stream_now(), rows, hostile, assist_radius)):
            return end('bow_target_assist_risk', blockers=blocked)
        angle = math.atan2(ref[1] - here[1], ref[0] - here[0]) % (2 * math.pi)
        if 'error' in b.rpc('bridge.face', {'angle': angle}):
            return end('bow_face_rejected')
        st, v, ref = sample()
        if not permitted(st, v, ref):
            return end('bow_pull_state_changed')
        if assist_radius and (blocked := bow_assist_blockers(v, st['visible_objects'], b.stream_now(), rows, hostile, assist_radius)):
            return end('bow_target_assist_risk', blockers=blocked)
        bow_cast_count = (bow_cast_count % 250) + 1
        base = b.cursor
        row = {'guid': guid, 'entry': v['entry'], 'started_at': time.time(), 'cursor': base,
               'distance': round(math.dist(here, ref), 2), 'arrows_before': arrow_count(st, self_guid)}
        d.setdefault('bow_pulls', []).append(row)
        cancelled = False
        shot_observed = False
        step_attempted = False
        last_state = st

        def step_in(endpoint):
            if not escape or math.dist(escape['origin'],here)>.15:
                return 'no_bound_return', here
            try:
                raw=b._nav.query_escape(here,endpoint,timeout=.25)
                step=surface_prefix(_densify_nav_connector(b,here,endpoint,raw),here,1.25)
            except (PlanningYield,RuntimeError,ValueError) as exc:
                return f'nav_rejected: {exc}', here
            if not step or not field_path(here,step) or not _chunk_ok(step,here,max_total=1.25):
                return 'no_safe_short_path', here
            fresh, target, ref_now = sample()
            now = b.stream_now()
            fm = fresh['self']
            if (stop_requested['reason'] or time.monotonic()>=until or target is None
                or fresh.get('errors') or not fresh.get('transport_poll',{}).get('caught_up')
                or fm.get('mounted') or fm.get('ghost') or fm.get('in_combat') is not True
                or fm['health']<=max(combat_floor(),fm['max_health']*search_hp_ratio())
                or directed_attacker_ids(fresh,self_guid)!={guid}
                or {a['guid'] for a in active_attackers(fresh,self_guid)}!={guid}
                or _unit_is_fleeing_or_low_hp(target)
                or not allowed(target,ref_now,here,defending=True,player_level=fm.get('level'))
                or not settled_bow_gap(here,target.get('server_motion'),shot_cursor=base,now_ms=now)
                or math.dist(ref_now,endpoint)>.25 or math.dist(xyz(step[-1]),ref_now)>4.8):
                return 'live_contact_changed', here
            if (list(neighbor_blockers(fresh,dict(target,position=ref_now),xyz(step[-1]),now,{guid},True))
                or not assess_path(fresh,here,step,target)):
                return 'live_neighbor_risk', here
            moved=movement_rpc('bridge.follow_path',{'points':step,'run':True})
            land=(moved.get('result') or {}).get('submittedPosition')
            if not land:
                return 'movement_rejected', here
            actual=list(land[:3])
            b.submitted_position=actual
            b.position_context.submitted(land,b.cursor,RUN+'_bow_step',time.monotonic())
            committed=commit(step,moved,actual)
            d['moves'].append({'phase':'bow_step_in','origin':here,'points':committed,'actual':actual,'cursor':b.cursor,'epoch':time.time()})
            return 'stepped',actual
        try:
            reply = b.rpc('bridge.cast_warrior_spell', {'spell': SHOOT, 'targetGuid': guid, 'castCount': bow_cast_count})
            if 'error' in reply:
                return end('bow_rpc_rejected')
            until = min(deadline, time.monotonic() + 9.0)
            next_inventory_check = time.monotonic() + 1.25
            while time.monotonic() < until and not stop_requested['reason']:
                st, live, ref = sample()
                last_state = st
                if not st.get('transport_poll', {}).get('caught_up') or st.get('errors'):
                    return end('bow_observation_unsafe')
                aa = directed_attacker_ids(st, self_guid) | {a['guid'] for a in active_attackers(st, self_guid)}
                me = st['self']
                proof = row.get('shot') or shot_evidence(st, self_guid=self_guid, target_guid=guid, after=base)
                if proof:
                    row['shot'] = proof
                if not shot_observed:
                    shot_observed = bool(proof and proof['status'] in ('hit', 'miss'))
                    if not proof and time.monotonic() >= next_inventory_check:
                        shot_observed = arrow_count(st, self_guid) < row['arrows_before']
                        next_inventory_check = time.monotonic() + .45
                    if shot_observed:
                        row['shot_observed_at'] = time.time()
                        row['arrows_after'] = arrow_count(st,self_guid)
                if live and math.dist(here, ref) <= 5:
                    row.setdefault('first_in_range_at', time.time())
                if shot_observed and not cancelled:
                    cancelled = 'error' not in b.rpc('bridge.stop_shoot', {})
                    row['cancel_confirmed_by_bridge'] = cancelled
                    if not cancelled:
                        return end('bow_cancel_rejected')
                if observe_three(st,'bow'):
                    return end('three_response_pending')
                if aa - {guid} or me.get('ghost') or me['health'] <= combat_floor():
                    return end('bow_extra_attacker_or_low_health')
                if proof and proof['status'] == 'cast_failed' and not shot_observed:
                    return end('bow_cast_failed')
                if (not step_attempted and cancelled and live and aa == {guid}
                    and not _unit_is_fleeing_or_low_hp(live)
                    and me.get('in_combat') is True and me['health']>me['max_health']*search_hp_ratio()):
                    endpoint=settled_bow_gap(here,live.get('server_motion'),shot_cursor=base,now_ms=b.stream_now())
                    if endpoint:
                        step_attempted=True
                        status,here=step_in(endpoint)
                        row['step_in']={'status':status,'landing':here,'epoch':time.time()}
                        if status=='stepped':
                            continue  # Reacquire the same target and recheck <=5 after landing.
                if shot_observed and live and aa == {guid} and math.dist(here, ref) <= 5:
                    b.target = live
                    gate = b._contact_gate(seconds=0, min_health_ratio=0.0)
                    contact = gate.get('contact') or {}
                    if gate.get('ready') and contact.get('fresh') and contact.get('target_guid') == guid and contact.get('distance', 999) <= 5:
                        row['handoff'] = True
                        row['handoff_ready_at'] = time.time()
                        return end('ready', contact=contact, handoff='selected_attacker_at_accepted_landing', bow_started_at=row['started_at'])
                    row['last_contact_rejection'] = gate.get('reason') or 'contact_not_fresh'
                time.sleep(.08)
            return end('bow_handoff_timeout')
        finally:
            row['finished_at'] = time.time()
            if not cancelled:
                try:
                    row['cancel_confirmed_by_bridge'] = 'error' not in b.rpc('bridge.stop_shoot', {})
                except OSError as exc:
                    row['cancel_error'] = repr(exc)
            # A fresh handoff expires quickly. Save with the fight result rather than
            # serializing the entire growing report before dispatching melee.
            if not row.get('handoff'):
                row['arrows_after'] = arrow_count(last_state, self_guid)
                save()

    def attempt_contact(guid,index,*,blocker=False,melee_fallback=None,early_attack_state=None):
        nonlocal escape
        state=b.drain();here=list(b.submitted_position[:3]);me=state['self'];aa={a['guid'] for a in active_attackers(state,self_guid)}
        live=next((v for v in state['visible_objects'] if v['guid']==guid),None)
        detail={'guid':guid,'origin':here,'cursor':b.cursor,'combat':me['in_combat'],'attackers':sorted(aa)}
        def end(branch,**kw):return dict(detail,branch=branch,**kw)
        aggressive=jadefire_aggressive_pack()
        if melee_fallback:detail['bow_to_melee']=melee_fallback
        if aggressive and stop_requested['reason']:return end('stop_requested')
        if not level_in_stage(me.get('level',0)) or me['health']<=combat_floor() or me.get('ghost') or state.get('errors') or not state.get('transport_poll',{}).get('caught_up') or time.monotonic()>=deadline:
            return end('unsafe_state',**unsafe_state_detail(state,deadline,time.monotonic(),combat_floor()))
        if live is None:return end('target_missing')
        priority_caster=jadefire_priority_caster(live)
        if priority_caster:
            if stop_requested['reason']:return end('stop_requested',reason=stop_requested['reason'])
            if pending_three is not None:return end('three_response_pending')
            if me.get('in_combat') is False and not jadefire_caster_pull_health(state):return end('caster_pull_health_below_minimum')
        if guid not in aa and occupied(live,self_guid):return end('target_occupied',target_in_combat=live.get('in_combat'),target_target_guid=live.get('target_guid'))
        ref,ref_source=estimated_position(live,b.stream_now());distance=math.dist(here,ref)
        detail.update(target=ref,position_source=ref_source,distance3d=distance)
        if not allowed(live,ref,here,player_level=me.get('level'),blocker=blocker):
            return end('target_outside_bounds_range_or_eligibility',entry=live.get('entry'),level=live.get('level'),rank=live.get('rank'),health=live.get('health'),origin_inside=inside(here),target_inside=inside(ref))
        if aa-{guid} or (aggressive and directed_attacker_ids(state,self_guid)):return end('extra_attacker',directed_attackers=sorted(directed_attacker_ids(state,self_guid)))
        if not escape or math.dist(escape['origin'],here)>.15:
            return end('escape_origin_mismatch',escape_origin=escape['origin'] if escape else None,escape_origin_gap=math.dist(escape['origin'],here) if escape else None)
        if blocker and not isolated_blocker_clear(state,live,here):return end('neighbor_risk_rejected',target_entry=live.get('entry'))
        if bow_pull and not melee_fallback and not priority_caster and not blocker and me.get('in_combat') is False and not aa and not directed_attacker_ids(state,self_guid):
            now = b.stream_now()
            target_at = dict(live, position=ref)
            at = lambda pos: neighbor_blockers(state,target_at,pos,now,set(),True)
            route_choice, triggers, firing_risks = choose_pull_route(
                here, ref, at, hostile, los_check=lambda a, c: check_line_of_sight(b, a, c))
            if route_choice != 'melee':
                detail['bow_trigger_neighbors'] = triggers
                outcome=(end('neighbor_risk_rejected',blockers=firing_risks) if route_choice=='skip'
                         else pull_with_bow(guid,here,end))
                if aggressive and bow_declined_before_shot(outcome['branch']):
                    return attempt_contact(guid,index,blocker=blocker,melee_fallback=outcome['branch'],early_attack_state=early_attack_state)
                return outcome
        direct_approach=priority_caster or aggressive
        if distance>5 and P.get('intercept') and not blocker and not direct_approach:
            from agent_wow_intercept import plan_intercept,active_spline,WAIT_MS
            if not healthy_search(state):return end('intercept_requires_healthy_idle')
            def read_target():
                s=b.drain()
                if not healthy_search(s):return None
                v=next((v for v in s['visible_objects'] if v['guid']==guid),None)
                return v if v and allowed(v,estimated_position(v,b.stream_now())[0],here,player_level=s['self'].get('level')) else None
            b._nav.reset()
            intercept,reason=plan_intercept(b,live,escape,P,inside,
                lambda origin,ps,target:assess_path(b.drain(),origin,ps,target),read_target)
            if not intercept:return end('intercept_plan_rejected',reason=reason)
            detail['intercept']={k:v for k,v in intercept.items() if k!='path'}
            if not move(intercept['path'],'approach',live):return end('intercept_move_stopped',movement=d.get('movement_stop'))
            until=min(deadline,time.monotonic()+WAIT_MS/1000)
            started=time.monotonic()
            while True:
                state=b.drain();here=list(b.submitted_position[:3]);me=state['self']
                aa={a['guid'] for a in active_attackers(state,self_guid)}
                live=next((v for v in state['visible_objects'] if v['guid']==guid),None)
                if not live:return end('intercept_target_missing')
                now=b.stream_now();ref=estimated_position(live,now)[0];distance=math.dist(here,ref)
                detail.update(landing=here,target=ref,distance3d=distance,wait_seconds=time.monotonic()-started,cursor=b.cursor)
                if not allowed(live,ref,here,player_level=me.get('level')) or aa-{guid}:return end('intercept_target_or_attacker_ineligible')
                if distance<=5:break
                if not healthy_search(state):return end('intercept_wait_unsafe')
                if not assess_path(state,here,points([here]),live):return end('intercept_wait_risk')
                if time.monotonic()>=until:return end('intercept_wait_expired')
                if active_spline(live,now) is None or live['server_motion']['source_sequence']!=intercept['spline_sequence']:return end('intercept_spline_expired_or_changed')
                time.sleep(.1)
        close_moving=(not aggressive and P.get('engage_on_contact_trial') and P.get('short_step_approach')
                      and distance>3.2 and ref_source=='linear receive-time estimate'
                      and healthy_search(state) and index<max(2, int(P.get('reapproaches', 2)))
                      and math.hypot(ref[0]-here[0],ref[1]-here[1])>1.6)
        if distance>5 or close_moving:
            if not healthy_search(state):return end('moving_target_not_safe_to_reapproach')
            max_reapproach_dist=float(P.get('max_reapproach_dist', 30 if P.get('engage_on_contact_trial') else 20))
            if index and distance>max_reapproach_dist:return end('reapproach_not_short')
            plan=None
            try:
                def clear(origin,ps):return assess_path(b.drain(),origin,ps,live)
                def clear_exit(origin,ps):
                    s=b.drain();v=next((x for x in s['visible_objects'] if x['guid']==guid),None)
                    if not v or {a['guid'] for a in active_attackers(s,self_guid)}-{guid}:return False
                    return not reviewed_exit_risks(s,origin,ps,v,hostile,b.stream_now(),set(),anchor)
                if P.get('short_step_approach'):
                    b._nav.reset()
                    step_state=b.drain()
                    moving_target=(ref_source=='linear receive-time estimate')
                    use_lead=(not aggressive and P.get('engage_on_contact_trial') and P.get('early_attack_on_approach', True) and moving_target)
                    lead_ref=predict_approach_lead_point(live,here,b.stream_now(),inside_fn=inside) if use_lead else ref
                    aim_candidates=[lead_ref,ref] if lead_ref!=ref else [ref]
                    seen_steps=set()
                    standoff=0.0 if (P.get('engage_on_contact_trial') and moving_target and P.get('early_attack_on_approach', True)) else (1.5 if P.get('engage_on_contact_trial') else 2.5)
                    step_limits=(35,) if direct_approach else (((35,25,18,12,8,4) if float(P.get('max_reapproach_len', 0))>=35 else (25,18,12,8,4)) if P.get('engage_on_contact_trial') else (12,8,4))
                    for aim_ref in aim_candidates:
                        try:
                            grounded=surface(b,here,aim_ref)
                        except (RuntimeError,ValueError):
                            if aim_ref!=ref:continue
                            raise
                        for limit in step_limits:
                            maximum=min(limit,max(0.5,math.hypot(aim_ref[0]-here[0],aim_ref[1]-here[1])-standoff)) if P.get('cycle_patrol') and not direct_approach else limit
                            ps=melee_surface_prefix(grounded,here,aim_ref,maximum) if direct_approach else surface_prefix(grounded,here,maximum)
                            if not ps:continue
                            dest=xyz(ps[-1])
                            if tuple(dest) in seen_steps:continue
                            seen_steps.add(tuple(dest))
                            if not field_path(here,ps):continue
                            reviewed=None
                            if aggressive:
                                if not healthy_search(step_state):break
                                reviewed=plan_pack(step_state,here,ps,forward_risks(step_state,here,ps),live)
                                if reviewed is None:continue
                            elif not assess_path(step_state,here,ps,live):continue
                            if ps:
                                plan={'approach':ps,'escape':escape,'keep_bound_escape':True,'reviewed_pack':reviewed}
                                detail['short_step']=dest
                                if aim_ref!=ref:
                                    detail['approach_lead_target']=aim_ref
                                break
                        if plan:break
                    if not plan:
                        if distance<=5:plan=None
                        else:return end('short_step_live_risk' if seen_steps else 'no_short_step')
                elif P.get('approach_templates'):
                    plan=None
                    for template in sorted(P['approach_templates'],key=lambda t:math.dist(t['approach'][-1],ref)):
                        if template.get('follow_up_only') and not index:continue
                        if math.dist(template['origin'],here)>.01 or math.dist(template['approach'][-1],ref)>5:continue
                        ps=points(template['approach']);landing=xyz(ps[-1])
                        if not field_path(here,ps) or not clear(here,ps):continue
                        for candidate in P['approach_exits']:
                            if math.dist(candidate[0],landing)>.01:continue
                            exit_points=points(candidate)
                            if clear_exit(landing,exit_points):
                                plan={'approach':ps,'escape':{'origin':landing,'points':exit_points,'safe_anchor':anchor,'source':'reviewed side exit'}}
                                detail['template_sequence']=template['sequence'];break
                        if plan:break
                    if not plan:return end('no_live_side_exit_template')
                else:
                    opts={'clear_exit':clear_exit} if P.get('reviewed_contact') else {}
                    plan=staged_build(b,(tuple(here),tuple(ref),guid),lambda:build(b,here,ref,anchor,route,clear,**opts))
            except (RuntimeError,ValueError) as exc:
                if distance<=5 and close_moving:plan=None
                else:return end('approach_plan_rejected',reason=str(exc))
            if not plan:
                if distance>5:return end('approach_plan_rejected')
            if plan:
                ps=plan['approach']
                if not field_path(here,ps):return end('approach_leaves_rectangle')
                length=sum(math.dist(a,z) for a,z in zip([here]+[xyz(p) for p in ps], [xyz(p) for p in ps]))
                max_reapproach_len=float(P.get('max_reapproach_len', 35 if direct_approach else (32 if P.get('engage_on_contact_trial') else 24)))
                if (index or direct_approach) and length>max_reapproach_len:return end('reapproach_path_not_short',length=length)
                if plan.get('reviewed_pack') is not None:
                    detail['planned_pack']=sorted(plan['reviewed_pack'])
                if (early_attack_state is not None and not early_attack_state.get('active')
                        and not aggressive
                        and should_early_start_attack(P,live,state,self_guid=self_guid,distance=distance)):
                    dest_pt=xyz(ps[-1])
                    dest_neighbors=([] if P.get('continuous_grind')
                                    else list(melee_neighbors(state,dict(live,position=ref),dest_pt,b.stream_now(),aa,state.get('transport_poll',{}).get('caught_up'))))
                    if not dest_neighbors:
                        atk_reply=b.rpc('bridge.start_attack',{'guid':guid})
                        if 'error' not in (atk_reply or {}):
                            early_attack_state['active']=True
                            early_attack_state['guid']=guid
                            detail['early_attack_dispatched']=True
                            d.setdefault('early_attack_dispatches',[]).append({
                                'guid':guid,'entry':live.get('entry'),'hostile':live.get('entry') in hostile,
                                'distance3d':round(distance,2),'attempt':index,'cursor':b.cursor,'epoch':time.time(),
                            })
                        else:
                            detail['early_attack_error']=atk_reply
                moved=move(ps,'approach',live,blocker=blocker,approach_pack=plan.get('reviewed_pack'))
                if not moved:return end('approach_move_rejected',movement=d.get('movement_stop'))
                if moved=='incoming':
                    started=time.monotonic();until=min(deadline,started+max(3.0,incoming_reconcile_wait_seconds()-1.0))
                    while True:
                        s=b.drain();here=list(b.submitted_position[:3]);now=b.stream_now()
                        v=next((x for x in s['visible_objects'] if x['guid']==guid),None)
                        aa={a['guid'] for a in active_attackers(s,self_guid)}
                        status,evidence=incoming_contact_status(s,here,v,aa,escape,hostile,now,anchor)
                        detail.update(landing=here,cursor=b.cursor,attackers=sorted(aa),incoming=evidence,wait_seconds=time.monotonic()-started)
                        if status=='contact':
                            b.target=v;gate=b._contact_gate(seconds=0,min_health_ratio=0.0);contact=gate.get('contact') or {}
                            if (not gate.get('ready') or contact.get('target_guid')!=guid or not contact.get('fresh')
                                or contact.get('distance',math.inf)>5
                                or not 0<=b.stream_now()-contact.get('monotonic_ms',-math.inf)<=500):
                                if time.monotonic()<until and (not contact.get('fresh') or contact.get('distance',math.inf)>5):
                                    time.sleep(.08);continue
                                return end('incoming_fresh_contact_rejected',gate=gate)
                            s=b.state;v=next((x for x in s['visible_objects'] if x['guid']==guid),None)
                            aa={a['guid'] for a in active_attackers(s,self_guid)}
                            status,evidence=incoming_contact_status(s,here,v,aa,escape,hostile,b.stream_now(),anchor)
                            if status!='contact':return end('incoming_recheck_rejected',reason=status,incoming=evidence)
                            return end('ready',contact=contact,handoff='selected_attacker_at_accepted_landing')
                        if status=='incoming target not closing' and time.monotonic()-started<0.8 and (evidence or {}).get('distance',999)<=8.0 and time.monotonic()<until:
                            time.sleep(.08);continue
                        if status!='wait' or time.monotonic()>=until:
                            return end('incoming_contact_rejected',reason=status if status!='wait' else 'stationary wait expired')
                        time.sleep(.08)
                state=b.drain();here=list(b.submitted_position[:3]);me=state['self'];aa={a['guid'] for a in active_attackers(state,self_guid)}
                live=next((v for v in state['visible_objects'] if v['guid']==guid),None)
                detail.update(landing=here,cursor=b.cursor,combat=me['in_combat'],attackers=sorted(aa),length=length)
                if live is None:return end('target_missing_after_approach')
                ref,ref_source=estimated_position(live,b.stream_now());distance=math.dist(here,ref)
                detail.update(target=ref,position_source=ref_source,distance3d=distance)
                if not allowed(live,ref,here,player_level=me.get('level'),blocker=blocker):
                    return end('target_ineligible_after_approach',entry=live.get('entry'),level=live.get('level'),rank=live.get('rank'),health=live.get('health'),origin_inside=inside(here),target_inside=inside(ref))
                if aa-{guid}:return end('extra_attacker_after_approach',directed_attackers=sorted(directed_attacker_ids(state,self_guid)))
                if plan.get('keep_bound_escape'):
                    ok,reason=shape(escape['points'],here,ref,anchor) if escape else (False,'no bound escape')
                    if not ok and distance<=5 and not P.get('engage_on_contact_trial'):return end('exit_shape_rejected',reason=reason)
                    elif not ok:detail['exit_shape_rejection']=reason
                else:
                    direct=plan['escape']
                    ok,reason=shape(direct['points'],here,ref,anchor)
                    if ok and P.get('reviewed_contact') and not P.get('field_leash_resume'):
                        bound_points=points([here])+direct['points'][1:]
                        risks=reviewed_exit_risks(state,here,bound_points,live,hostile,b.stream_now(),aa,anchor)
                        if risks:return end('exit_live_risk_after_approach',blockers=risks)
                    if ok:
                        escape=dict(direct,origin=here,points=points([here])+direct['points'][1:]);b._escape_route=b.travel_return_route=escape
                    elif distance<=5:return end('exit_shape_rejected',reason=reason)
                    else:detail['exit_shape_rejection']=reason
        if distance>5:
            return end('retry_contact' if healthy_search(state) else 'outside_five_in_combat',reason='fresh distance exceeds 5')
        if not level_in_stage(me.get('level',0)) or me['health']<=combat_floor() or me.get('ghost') or state.get('errors') or not state.get('transport_poll',{}).get('caught_up') or time.monotonic()>=deadline:
            return end('unsafe_state_at_contact',**unsafe_state_detail(state,deadline,time.monotonic(),combat_floor()))
        if not P.get('continuous_grind'):
            blocked=list(melee_neighbors(state,dict(live,position=ref),here,b.stream_now(),aa,state.get('transport_poll',{}).get('caught_up')))
            if blocked:return end('neighbor_risk_rejected',blockers=blocked,target_entry=live.get('entry'),target_level=live.get('level'),escape_points_len=len(escape.get('points',[])) if escape else 0)
        if guid not in aa and occupied(live,self_guid):return end('target_occupied',target_in_combat=live.get('in_combat'),target_target_guid=live.get('target_guid'))
        b.target=live;gate=b._contact_gate(seconds=0);contact=gate.get('contact') or {}
        gate_now=b.stream_now()
        if (not gate.get('ready') or contact.get('distance',999)>5
            or (P.get('cycle_patrol') and (contact.get('target_guid')!=guid or not contact.get('fresh')))
            or not 0<=gate_now-contact.get('monotonic_ms',-9999)<=500 or not inside(contact.get('target_position',ref))):
            return end('retry_contact' if healthy_search(b.state) and gate.get('reason','').startswith('contact stale or not approaching') else 'fresh_contact_rejected',
                       gate=gate,**fresh_contact_rejection_detail(gate,contact,guid,gate_now,inside,P.get('cycle_patrol',False),ref))
        post_gate_shape_ms=0.0
        if not P.get('engage_on_contact_trial'):
            t_shape0=time.perf_counter()
            ok,reason=shape(escape['points'],here,contact['target_position'],anchor)
            post_gate_shape_ms=round((time.perf_counter()-t_shape0)*1000,2)
            if not ok:return end('fresh_contact_exit_shape_rejected',reason=reason,post_gate_shape_ms=post_gate_shape_ms,escape_points_len=len(escape.get('points',[])))
        return end('ready',contact=contact,post_gate_shape_ms=post_gate_shape_ms,escape_points_len=len(escape.get('points',[])),stream_now_ms=b.stream_now(),contact_age_at_ready_ms=round(b.stream_now()-contact['monotonic_ms'],2))
    b.recover_combat_before_close=retreat
    try:
        login_anchor=route.get('login_anchor',anchor)
        save(force=True);b.open();init_state=b.drain();d['initial']=player_progress(init_state);assert level_in_stage(d['initial']['level'])
        known_mount_spells.update(extract_known_spells_from_state(init_state))
        if combat_rot is not None:
            combat_rot.update(init_state)
            if combat_rot.ensure_battle_stance(init_state) is not None:
                time.sleep(.25)
                combat_rot.update(b.drain())
            d['warrior_combat']=combat_rot.summary()
        here=list(b.submitted_position[:3]);assert math.dist(here,login_anchor)<=.15
        escape={'origin':here,'points':points([here]),'safe_anchor':login_anchor}
        if bow_pull and (init_state['self'].get('ammo_id') != ARROW_ENTRY or arrow_count(init_state, self_guid) < 10):
            raise RuntimeError('bow_preflight_unconfirmed_ammo')
        if bow_pull:
            d['ammo_departure']={'entry':init_state['self'].get('ammo_id'),'count':arrow_count(init_state,self_guid)}
        if recovery:=P.get('return_only'):
            historical=json.loads(Path(recovery['report']).read_text())
            historical_base=json.loads(Path(recovery['surface']).read_text())['base']
            suffix=saved_return_suffix(historical,historical_base,here,accepted_prefix)
            return_chunks(suffix,here,anchor)
            escape={'origin':here,'points':suffix,'safe_anchor':anchor}
            b._escape_route=b.travel_return_route=escape
            d.update(field_stop='return only',kills=0);save()
            return
        allow_corridor_pass=bool(P.get('corridor_pass_fightable', P.get('engage_on_contact_trial') or add_trial))
        if route.get('login_anchor'):
            until=time.monotonic()+min(30,max(0,P.get('entry_wait_seconds',0)))
            d['entry_checks']=[]
            while True:
                s=b.drain();me=s['self']
                if (not level_in_stage(me.get('level',0)) or me['health']!=me['max_health'] or me.get('ghost')
                    or me['in_combat'] is not False or active_attackers(s,self_guid)
                    or not s.get('transport_poll',{}).get('caught_up') or s.get('errors')):
                    raise RuntimeError('local entry observation unsafe')
                d.pop('last_path_blockers',None)
                out_ok,out_pass=corridor_path_safe(s,here,points(route['out']),assess_path_fn=assess_path,allow_pass_fightable=allow_corridor_pass)
                out_blocks=d.pop('last_path_blockers',[])
                back_ok,back_pass=corridor_path_safe(s,route['goal'],points(route['back']),assess_path_fn=assess_path,allow_pass_fightable=allow_corridor_pass)
                back_blocks=d.get('last_path_blockers',[])
                if out_blocks and not back_blocks:d['last_path_blockers']=out_blocks
                d['entry_checks'].append({'cursor':b.cursor,'epoch':time.time(),'out':out_blocks,'back':back_blocks,'out_pass_through':out_pass,'back_pass_through':back_pass})
                save()
                if out_ok and back_ok:break
                if time.monotonic()>=until:raise RuntimeError('local corridor live risk gate')
                time.sleep(min(2,max(0,until-time.monotonic())))
        out_pts=route['out']
        out_dist=sum(math.dist(a,z) for a,z in zip(out_pts,out_pts[1:]))
        try_mount_corridor('outbound_migration',path_distance=out_dist)
        try:
            moved_out=move(points(out_pts),'migration',allow_pass_fightable=allow_corridor_pass)
        finally:
            ensure_dismounted('post_outbound_migration')
        if not moved_out:raise RuntimeError('migration stopped by live safety gate')
        here=list(b.submitted_position[:3]);assert inside(here) and math.dist(here,expected_solved_endpoint(route['goal'],getattr(movement_rpc,'last_solved_info',None)))<=.15
        escape={'origin':here,'points':points([here]+route['back'][1:]),'safe_anchor':anchor}
        b._escape_route=b.travel_return_route=escape
        if use_resident_nav:
            try:
                b._nav.warm(here)
            except PlanningYield:
                pass
        if P.get('survey_only'):
            s=b.drain();now=b.stream_now()
            observed=[]
            for obj in s['visible_objects']:
                if not entry_allowed_by_config(obj) or not obj.get('health') or not (obj.get('server_motion') or (obj.get('movement') or {}).get('position_xyzo')):continue
                pos,_=estimated_position(obj,now)
                observed.append({'guid':obj['guid'],'entry':obj['entry'],'level':obj.get('level'),'rank':obj.get('rank',0),'position':pos,'distance':math.dist(pos,here),'lock_eligible':allowed(obj,pos,here,player_level=s['self'].get('level'))})
            d['survey']={'cursor':b.cursor,'actual':here,'observed':observed};d['field_stop']='survey terminal';d['kills']=0;save()
            if P.get('settle_at_survey_goal'):
                # Keep the complete return route until the new anchor is verified.
                until=time.monotonic()+65
                while True:
                    s=b.drain();me=s['self']
                    if (not level_in_stage(me.get('level',0)) or me['health']!=me['max_health'] or me.get('ghost')
                        or me['in_combat'] is not False or active_attackers(s,self_guid)
                        or not s.get('transport_poll',{}).get('caught_up') or s.get('errors')
                        or not assess_path(s,here,points([here]))):
                        raise RuntimeError('new anchor failed live settlement check')
                    if time.monotonic()>=until:break
                    time.sleep(min(2,max(0,until-time.monotonic())))
                d.update(settled_at=here,settled_cursor=b.cursor,safe65=True,final=player_progress(s));save()
            return
        spawn_patrol=None
        if P.get('dynamic_patrol'):
            ground_fn=None
            if use_resident_nav:
                def _ground_probe(gx,gy,gz):
                    b._nav.reset()
                    return b._nav.ground(gx,gy,gz)
                ground_fn=_ground_probe
            try:
                frontiers=generate_frontier_grid(P['bounds'],here[2],ground_fn=ground_fn,spacing=42.0,margin_x=30.0,margin_y=25.0)
            except PlanningYield:
                frontiers=[]
            if use_resident_nav and frontiers:
                reachable_frontiers=[]
                for fp in frontiers:
                    try:
                        b._nav.reset()
                        b._nav(here,fp)
                        b._nav(fp,here)
                        reachable_frontiers.append(fp)
                    except (PlanningYield,RuntimeError):
                        continue
                if reachable_frontiers:
                    frontiers=reachable_frontiers
            mem_file=Path(P['spawn_memory_file']) if P.get('spawn_memory_file') else None
            if mem_file and mem_file.is_file():
                spawn_patrol=SpawnPatrolMemory.from_dict(json.loads(mem_file.read_text(encoding='utf-8')),frontier_points=frontiers)
                spawn_patrol.min_patrol_spots=max(1,int(P.get('patrol_min_spots',spawn_patrol.min_patrol_spots)))
                spawn_patrol.spot_radius=float(P.get('spot_radius',spawn_patrol.spot_radius))
                spawn_patrol.attack_radius=float(P.get('attack_radius',spawn_patrol.attack_radius))
                if P.get('visit_cooldown_seconds') is not None:
                    spawn_patrol.visit_cooldown_seconds=float(P['visit_cooldown_seconds'])
            else:
                spawn_patrol=SpawnPatrolMemory(
                    P['bounds'],
                    min_patrol_spots=int(P.get('patrol_min_spots',5)),
                    cluster_radius=float(P.get('cluster_radius',18.0)),
                    spot_radius=float(P.get('spot_radius',20.0)),
                    attack_radius=float(P.get('attack_radius',30.0)),
                    respawn_estimate_seconds=float(P.get('respawn_estimate_seconds',240.0)),
                    visit_cooldown_seconds=float(P.get('visit_cooldown_seconds',25.0)),
                    frontier_points=frontiers,
                )
            spawn_patrol.liquid=liquid
            d['spawn_patrol']=spawn_patrol.to_dict()
        P['_active_bounds_rects']=None
        bexp=None
        bexp_cfg=normalize_bounds_expansion_config()
        d['trial_config']['bounds_expansion']=bool(bexp_cfg['enabled'] and P.get('dynamic_patrol'))
        if spawn_patrol is not None and bexp_cfg['enabled']:
            bexp=BoundsExpansionController(P['bounds'],bexp_cfg,now=time.monotonic())
            d['bounds_expansion']={'config':bexp_cfg,'events':[],'active_rects':bexp.active_rects()}
        def apply_bounds_expansion(rec,here_now):
            """Commit a controller expansion: widen inside(), add frontier/spawn hints in the new space."""
            rects=bexp.active_rects()
            P['_active_bounds_rects']=rects
            extra=[]
            for r in rec.get('added_rects') or ():
                try:
                    extra.extend(generate_frontier_grid(r,here_now[2],ground_fn=ground_fn,spacing=42.0,margin_x=20.0,margin_y=20.0))
                except Exception as exc:  # frontier hints are optional; never abort the field loop over them
                    rec.setdefault('frontier_errors',[]).append(repr(exc))
            info=spawn_patrol.set_active_rects(rects[1:],extra_frontiers=extra,now=time.monotonic(),prefer_expand_seconds=bexp_cfg['prefer_expand_seconds'])
            seeded=spawn_patrol.seed_spots(
                expansion_static_spawns((P.get('bounds_expansion') or {}).get('spawns') or [],rec.get('added_rects') or ()),
                ground_fn=ground_fn,
            )
            if seeded and rec.get('added_rects'):
                spawn_patrol._prefer_expand_until=max(spawn_patrol._prefer_expand_until,time.monotonic()+bexp_cfg['prefer_expand_seconds'])
                spawn_patrol._recent_expand_rects=[list(r) for r in rec['added_rects']]
            info['active_spots']=len(spawn_patrol._active_spots())
            rec.update(info,seeded_spawns=seeded,cursor=b.cursor,epoch=time.time(),origin=list(here_now))
            d['bounds_expansion']['events'].append(rec)
            d['bounds_expansion']['active_rects']=rects
            d['spawn_patrol']=spawn_patrol.to_dict()
            save()
        if bexp is not None and bexp_cfg['expand_all']:
            for rec in bexp.expand_all(time.monotonic()):
                apply_bounds_expansion(rec,here)
        deadline=time.monotonic()+P['field_seconds'];d['field_start']=time.time();kills=0;excluded=set();attempted=set();attempted_connectors=set();d['patrol_attempts']=[];d['contact_attempts']=[]
        last_progress=time.monotonic();last_kill=None;waited_kill=None;retry_at={};retry_reasons={};failure_streaks={};hint_blocked_until={}
        blocker_engage_cooldown={};pending_blocker_engage=None;step_via_streak={'key':None,'count':0,'origins':[]}
        stale_budget=ContactRecheck()
        last_nav_compact_move=0
        recovery_incoming_handoff=False
        patrol_incoming_handoff=False
        post_kill_low_hp_handoff=False
        recent_face_rejected_until=0.0
        session_resumes=0
        resumes_without_kill=0
        last_resume_mode=None
        unsafe_hold_resumes=0
        unsafe_hold_since_kill=0
        last_unsafe_hold_kill_count=-1
        last_resume_kills=0
        resume_enabled=in_session_resume_enabled(P)
        max_session_resumes=max(0,int(P.get('max_session_resumes',DEFAULT_MAX_SESSION_RESUMES)))
        max_field_leash_resumes_without_kill=max(0,int(P.get('max_field_leash_resumes_without_kill',DEFAULT_MAX_FIELD_LEASH_RESUMES_WITHOUT_KILL)))
        max_unsafe_hold_resumes=max(0,int(P.get('max_unsafe_hold_resumes',DEFAULT_MAX_UNSAFE_HOLD_RESUMES)))
        max_unsafe_hold_since_kill=max(1,int(P.get('max_unsafe_hold_since_kill',DEFAULT_MAX_UNSAFE_HOLD_SINCE_KILL)))
        min_resume_remaining=float(P.get('min_resume_remaining_seconds',DEFAULT_MIN_RESUME_REMAINING_SECONDS))
        initial_food_count=(
            count_usable_consumables(b.state,self_guid,consumables_catalog,kind='food')
            if (consumables_cfg.get('enabled') and consumables_catalog) else None
        )
        wait_budget=P.get('patrol_recheck_seconds',5 if P.get('cycle_patrol') else 0)
        no_progress=P.get('patrol_no_progress_seconds',120 if P.get('cycle_patrol') else 0)
        continuous_jadefire=P.get('jadefire_continuous') is True and P.get('stage_id')=='54_56_felwood_jadefire_run'
        single_pursuer_counterattack=continuous_jadefire and P.get('jadefire_single_pursuer_counterattack') is True
        forward_patrol=continuous_jadefire and P.get('jadefire_forward_patrol') is True
        d['trial_config']['jadefire_forward_patrol']=forward_patrol
        d['trial_config']['jadefire_single_pursuer_counterattack']=single_pursuer_counterattack
        dry_patrol_stop='bounded patrol without a confirmed kill'
        completed_edges=set()
        rotation_edges=set()
        alternate=False
        def scan(s,pos):return scan_candidates(s,pos,b.stream_now(),excluded,retry_at,time.monotonic())
        def refresh_escape_shortcut(st, actual, *, force=False, wall_budget=None):
            nonlocal escape, last_nav_compact_move
            if not (escape and healthy_search(st)):
                return False
            escape_valid = validate_escape_points(escape.get('points') or [], actual, anchor)
            if escape_valid and math.dist(actual, anchor) <= 15.0:
                return False
            geom = escape_geometry_metrics(escape['points'], actual, anchor)
            if not force and escape_valid:
                if not geom['needs_straightening']:
                    return False
                min_gap = max(8, int(P.get('escape_compact_min_gap', 8)))
                if len(d['moves']) - last_nav_compact_move < min_gap:
                    return False
            last_nav_compact_move = len(d['moves'])
            budget = min(0.35, float(P.get('escape_compact_wall_budget', 0.35))) if wall_budget is None else float(wall_budget)
            if not escape_valid:
                budget = max(budget, 0.80)
            rebound, info = straighten_escape(
                escape=escape,
                actual=actual,
                anchor=anchor,
                bounds=active_bounds_rects() or P.get('bounds'),
                route_back=route.get('back') or [],
                reviewed_returns=reviewed_node_returns,
                state=st,
                hostile=hostile,
                self_guid=self_guid,
                now=b.stream_now(),
                backend=b,
                emergency=False,
                max_targets=8 if not escape_valid else 5,
                wall_budget=budget,
                query_timeout=min(0.40 if not escape_valid else 0.25, budget),
            )
            if info:
                escape = rebound
                b._escape_route = b.travel_return_route = escape
                d.setdefault('escape_compactions', []).append({**info, 'cursor': b.cursor, 'epoch': time.time()})
                return True
            return False
        def on_dynamic_search_step(st,actual):
            if spawn_patrol is not None:
                spawn_patrol.mark_nearby_visited(actual,time.monotonic())
            if escape and healthy_search(st):
                refresh_escape_shortcut(st, actual, force=False)
        def maybe_expand_bounds(here):
            if bexp is None:
                return None
            cands=bexp.inactive_zones(require_adjacent=True)
            if not cands:
                return None
            st=b.drain()
            if not healthy_search(st):
                return None
            cur=bexp.active_rects()
            now_s=b.stream_now();clock=time.monotonic()
            vis={z['id']:count_visible_targets_in_rects(st,here,now_s,excluded,retry_at,clock,z['rects'],exclude_rects=cur) for z in cands}
            rec=bexp.maybe_expand(clock,has_active_target=False,visible_by_zone=vis,here=here)
            if rec:
                apply_bounds_expansion(rec,here)
            return rec
        def dynamic_patrol_step(here):
            nonlocal pending_blocker_engage
            maybe_expand_bounds(here)
            if P.get('visible_patrol_hint',True):
                st_hint=b.drain()
                if not healthy_search(st_hint):
                    return False
                heading_use=last_search_heading if P.get('patrol_heading_inertia',True) else None
                def _hint_surface(a,pt):
                    b._nav.reset();return surface(b,a,pt)
                hint_leg,hint_attempts=plan_visible_patrol_leg(
                    st_hint,here,b.stream_now(),excluded,retry_at,hint_blocked_until,time.monotonic(),
                    hostile=hostile,heading=heading_use,surface_fn=_hint_surface,
                    assess_path_fn=assess_path,projection_failures=projection_failures,
                )
                for att in hint_attempts:
                    d['patrol_attempts'].append({**att,'cursor':b.cursor})
                if any(att.get('status')=='planning_yield' for att in hint_attempts):
                    return False
                if hint_leg is not None:
                    moved=move(hint_leg['points'],'search',edge_id=hint_leg['key'],on_search_step=on_dynamic_search_step,hint_target=hint_leg['unit'])
                    actual=list(b.submitted_position[:3])
                    spawn_patrol.mark_nearby_visited(actual,time.monotonic())
                    d['patrol_attempts'].append({
                        'edge':hint_leg['key'],'kind':'visible_hint','mode':'patrol',
                        'origin':here,'target':hint_leg['target'],
                        'target_entry':hint_leg['target_entry'],'target_distance':hint_leg['target_distance'],
                        'actual':actual,'status':moved if isinstance(moved,str) else 'arrived' if moved else 'stopped during move',
                        'cursor':b.cursor,
                    })
                    d['spawn_patrol']=spawn_patrol.to_dict()
                    if moved is False and math.dist(actual,here)<=.15:
                        hint_blocked_until[hint_leg['unit']['guid']]=time.monotonic()+VISIBLE_PATROL_HINT_BLOCK_TTL
                    elif moved or math.dist(actual,here)>.15:
                        return moved or True
            pass_through_candidate=None
            non_bounds_attempts=0
            batch_exhausted=True
            for _ in range(16):
                if non_bounds_attempts>=6:
                    break
                now_mono=time.monotonic()
                heading_use=last_search_heading if P.get('patrol_heading_inertia',True) else None
                dest=spawn_patrol.next_destination(here,now_mono,heading=heading_use)
                if dest is None:
                    batch_exhausted=False
                    break
                target_pt=dest['point']
                if projection_failures.contains(here,target_pt):
                    spawn_patrol.mark_blocked(dest['key'],now_mono,ttl=25.0)
                    continue
                st=b.drain()
                if not healthy_search(st):
                    return False
                step_via=False
                stone_pool=None
                def _get_stone_pool():
                    nonlocal stone_pool
                    if stone_pool is None:
                        stone_pool=(
                            [s['nav_pos'] for s in spawn_patrol._active_spots()]
                            +[fp['pos'] for fp in spawn_patrol.frontiers if spawn_patrol.inside(fp['pos'])]
                            +([route['goal']] if route.get('goal') else [])
                            +list(P.get('out_via') or ())
                            +list(P.get('patrol_stepping_stones') or ())
                        )
                    return stone_pool
                def _patrol_surface(a,pt):
                    b._nav.reset();return surface(b,a,pt)
                try:
                    ps=_patrol_surface(here,target_pt)
                except PlanningYield as exc:
                    d['patrol_attempts'].append({'edge':dest['key'],'kind':dest['kind'],'mode':dest['mode'],'origin':here,'status':'planning_yield','reason':str(exc),'cursor':b.cursor})
                    return False
                except RuntimeError as exc:
                    ps=None
                    if 'surface walk left planned corridor' in str(exc) and math.dist(here,target_pt)>=70.0:
                        for stone in choose_patrol_stepping_stones(here,target_pt,_get_stone_pool()):
                            if projection_failures.contains(here,stone):
                                continue
                            try:
                                ps=_patrol_surface(here,stone)
                                target_pt=stone;step_via=True;break
                            except PlanningYield as yexc:
                                d['patrol_attempts'].append({'edge':dest['key'],'kind':dest['kind'],'mode':dest['mode'],'origin':here,'status':'planning_yield','reason':str(yexc),'cursor':b.cursor})
                                return False
                            except RuntimeError as sexc:
                                projection_failures.record(here,stone,sexc)
                    if ps is None:
                        non_bounds_attempts+=1
                        projection_failures.record(here,target_pt,exc)
                        spawn_patrol.mark_blocked(dest['key'],now_mono,ttl=30.0)
                        d['patrol_attempts'].append({'edge':dest['key'],'kind':dest['kind'],'mode':dest['mode'],'origin':here,'target':target_pt,'status':'nav_rejected','reason':str(exc),'cursor':b.cursor})
                        continue
                ps=trim_path_to_radius(ps,target_pt,(10.0 if step_via else dest['arrival_radius']*0.85),liquid=liquid)
                if ps and not field_path(here,ps) and not step_via:
                    try:
                        stone,stone_ps=find_in_bounds_stepping_stone(
                            here,target_pt,_get_stone_pool(),
                            surface_fn=_patrol_surface,field_path_fn=field_path,
                            projection_failures=projection_failures,min_hop=15.0,
                        )
                    except PlanningYield as yexc:
                        d['patrol_attempts'].append({'edge':dest['key'],'kind':dest['kind'],'mode':dest['mode'],'origin':here,'status':'planning_yield','reason':str(yexc),'cursor':b.cursor})
                        return False
                    if stone is not None and stone_ps:
                        if (step_via_streak['key']==dest['key']
                            and (step_via_streak['count']>=2
                                 or any(math.hypot(stone[0]-o[0],stone[1]-o[1])<18.0 for o in step_via_streak['origins']))):
                            spawn_patrol.mark_blocked(dest['key'],time.monotonic(),ttl=45.0)
                            d['patrol_attempts'].append({'edge':dest['key'],'kind':dest['kind'],'mode':dest['mode'],'origin':here,'target':stone,'status':'step_via_pingpong_blocked','blockers':[],'cursor':b.cursor})
                            step_via_streak.update(key=None,count=0,origins=[])
                            continue
                        target_pt=stone;step_via=True
                        ps=trim_path_to_radius(stone_ps,target_pt,10.0,liquid=liquid)
                st=b.drain()
                if not healthy_search(st):
                    return False
                s_seg,s_tot=move_chunk_caps('search',P,open_search=is_open_search_area(st,here,b.stream_now(),hostile=hostile,self_guid=self_guid))
                first_chunk=next(iter(_chunks(ps,here,max_segment=s_seg,max_total=s_tot)),None)
                if not ps or not first_chunk or not field_path(here,ps):
                    spawn_patrol.mark_blocked(dest['key'],time.monotonic(),ttl=30.0)
                    d['patrol_attempts'].append({'edge':dest['key'],'kind':dest['kind'],'mode':dest['mode'],'origin':here,'target':target_pt,'status':'bounds_rejected','blockers':[],'cursor':b.cursor})
                    continue
                non_bounds_attempts+=1
                d.pop('last_path_blockers',None)
                if not assess_path(st,here,first_chunk):
                    blockers=d.get('last_path_blockers',[])
                    unlocked=clear_transient_blocker_blacklists(blockers,retry_at,retry_reasons)
                    if unlocked and scan(st,here):
                        d.setdefault('blocker_unlocks',[]).append({'stage':'patrol_preflight','edge':dest['key'],'cleared':unlocked,'cursor':b.cursor,'epoch':time.time()})
                        return 'select'
                    if scan(st,here):
                        return 'select'
                    blk_cand=select_safe_blocker_to_engage(
                        st,here,blockers,b.stream_now(),
                        excluded=excluded,retry_at=retry_at,retry_reasons=retry_reasons,
                        blocker_engage_cooldown=blocker_engage_cooldown,clock=time.monotonic(),
                        hostile=hostile,self_guid=self_guid,
                        combat_floor_hp=combat_floor(),neighbor_eval_fn=neighbor_blockers,
                    )
                    if blk_cand is not None:
                        blk_u=blk_cand['unit'];blk_g=blk_u['guid'];blk_pos=blk_cand['pos']
                        blocker_engage_cooldown[blk_g]=time.monotonic()+BLOCKER_ENGAGE_COOLDOWN_SECONDS
                        if blk_cand['in_attack_range']:
                            retry_at.pop(blk_g,None);retry_reasons.pop(blk_g,None)
                            pending_blocker_engage=(blk_cand['distance'],blk_u,blk_pos,'patrol_preflight_blocker')
                            d.setdefault('blocker_engages',[]).append({'stage':'patrol_preflight','mode':'direct','edge':dest['key'],'guid':blk_g,'entry':blk_u.get('entry'),'level':blk_u.get('level'),'distance':round(blk_cand['distance'],1),'cursor':b.cursor,'epoch':time.time()})
                            d['patrol_attempts'].append({'edge':dest['key'],'kind':dest['kind'],'mode':dest['mode'],'origin':here,'target':blk_pos,'status':'engage_blocker','blocker_guid':blk_g,'blocker_entry':blk_u.get('entry'),'cursor':b.cursor})
                            return 'engage_blocker'
                        if not projection_failures.contains(here,blk_pos):
                            try:
                                ps_blk_full=_patrol_surface(here,blk_pos)
                            except PlanningYield as yexc:
                                d['patrol_attempts'].append({'edge':f'blocker:{blk_g}','kind':'blocker_engage','mode':'patrol','origin':here,'status':'planning_yield','reason':str(yexc),'cursor':b.cursor})
                                return False
                            except RuntimeError as bexc:
                                projection_failures.record(here,blk_pos,bexc)
                                ps_blk_full=None
                            if ps_blk_full:
                                blk_standoff=max(VISIBLE_PATROL_HINT_HOSTILE_MIN_SAFE,min(float(P.get('attack_radius',30.0))-5.0,VISIBLE_PATROL_HINT_HOSTILE_STANDOFF))
                                ps_blk=trim_path_for_visible_hint(ps_blk_full,blk_pos,blk_standoff,min_safe_dist=VISIBLE_PATROL_HINT_HOSTILE_MIN_SAFE)
                                fc_blk=next(iter(_chunks(ps_blk,here,max_segment=s_seg,max_total=s_tot)),None) if ps_blk else None
                                if ps_blk and fc_blk and field_path(here,ps_blk) and assess_path(st,here,fc_blk,blk_u) and assess_path(st,here,ps_blk,blk_u):
                                    moved_blk=move(ps_blk,'search',edge_id=f'blocker:{blk_g}',on_search_step=on_dynamic_search_step,hint_target=blk_u)
                                    actual_blk=list(b.submitted_position[:3])
                                    spawn_patrol.mark_nearby_visited(actual_blk,time.monotonic())
                                    d.setdefault('blocker_engages',[]).append({'stage':'patrol_preflight','mode':'step_in','edge':dest['key'],'guid':blk_g,'entry':blk_u.get('entry'),'level':blk_u.get('level'),'distance':round(blk_cand['distance'],1),'actual':actual_blk,'status':moved_blk,'cursor':b.cursor,'epoch':time.time()})
                                    d['patrol_attempts'].append({'edge':f'blocker:{blk_g}','kind':'blocker_engage','mode':'patrol','origin':here,'target':blk_pos,'actual':actual_blk,'status':moved_blk if isinstance(moved_blk,str) else 'engage_blocker_step' if moved_blk else 'stopped during move','blocker_guid':blk_g,'blocker_entry':blk_u.get('entry'),'cursor':b.cursor})
                                    d['spawn_patrol']=spawn_patrol.to_dict()
                                    if moved_blk or math.dist(actual_blk,here)>.15:
                                        return moved_blk or True
                    if (P.get('path_pass_fightable', True) and pass_through_candidate is None and ps and first_chunk and field_path(here,ps)
                            and blockers_all_fightable(blockers,st['self'].get('level',0))
                            and assess_path(st,here,first_chunk,allow_pass_fightable=True)):
                        pass_through_candidate=(dest,target_pt,ps,blockers)
                    if (forward_patrol and getattr(spawn_patrol,'sweep_ids',None)
                            and escape and math.dist(escape['origin'],here)<=.15
                            and not directed_attacker_ids(st,self_guid)):
                        step, single=patrol_forward_chunk(first_chunk,here,
                            lambda path:forward_risks(st,here,path),
                            lambda risk:not jadefire_aggressive_pack() and can_pass_forward_blocker(st,here,risk),
                            planned_pack=(lambda path,risks:plan_pack(st,here,path,risks)) if jadefire_aggressive_pack() else None)
                        if step:
                            moved=move(step,'search',edge_id=dest['key'],on_search_step=on_dynamic_search_step,
                                       forward_single=single)
                            actual=list(b.submitted_position[:3])
                            if math.dist(here,actual)>.15:
                                d['patrol_attempts'].append({'edge':dest['key'],'status':'forward_short_step',
                                     'origin':here,'actual':actual,'single_blocker':single if isinstance(single,str) else None,
                                     'planned_pack':list(single) if isinstance(single,tuple) else [],'cursor':b.cursor})
                                return moved or True
                            if not healthy_search(b.state) or directed_attacker_ids(b.state,self_guid):return False
                    block_ttl=patrol_block_ttl(blockers,st['self'].get('level',0))
                    spawn_patrol.mark_blocked(dest['key'],time.monotonic(),ttl=block_ttl)
                    d['patrol_attempts'].append({'edge':dest['key'],'kind':dest['kind'],'mode':dest['mode'],'origin':here,'target':target_pt,'status':'preflight blocked','blockers':blockers,'block_ttl':block_ttl,'cursor':b.cursor})
                    continue
                moved=move(ps,'search',edge_id=dest['key'],on_search_step=on_dynamic_search_step)
                actual=list(b.submitted_position[:3])
                if step_via:
                    if step_via_streak['key']==dest['key']:
                        step_via_streak['count']+=1
                        step_via_streak['origins'].append(here)
                    else:
                        step_via_streak.update(key=dest['key'],count=1,origins=[here])
                else:
                    step_via_streak.update(key=None,count=0,origins=[])
                spawn_patrol.mark_nearby_visited(actual,time.monotonic())
                d['patrol_attempts'].append({'edge':dest['key'],'kind':dest['kind'],'mode':dest['mode'],'origin':here,'target':target_pt,'actual':actual,'status':moved if isinstance(moved,str) else 'arrived' if moved else 'stopped during move','cursor':b.cursor})
                d['spawn_patrol']=spawn_patrol.to_dict()
                if moved is False and math.dist(actual,here)<=.15:
                    block_ttl=patrol_block_ttl(d.get('last_path_blockers',[]),st['self'].get('level',0))
                    spawn_patrol.mark_blocked(dest['key'],time.monotonic(),ttl=block_ttl)
                    continue
                return moved or math.dist(actual,here)>.15
            if pass_through_candidate is not None:
                dest,target_pt,ps,blockers=pass_through_candidate
                st=b.drain()
                if not healthy_search(st):
                    return False
                if scan(st,here):
                    return 'select'
                s_seg,s_tot=move_chunk_caps('search',P,open_search=is_open_search_area(st,here,b.stream_now(),hostile=hostile,self_guid=self_guid))
                first_chunk=next(iter(_chunks(ps,here,max_segment=s_seg,max_total=s_tot)),None)
                if first_chunk and field_path(here,ps) and assess_path(st,here,first_chunk,allow_pass_fightable=True):
                    moved=move(ps,'search',edge_id=dest['key'],on_search_step=on_dynamic_search_step,allow_pass_fightable=True)
                    actual=list(b.submitted_position[:3])
                    spawn_patrol.mark_nearby_visited(actual,time.monotonic())
                    d['patrol_attempts'].append({'edge':dest['key'],'kind':dest['kind'],'mode':dest['mode'],'origin':here,'target':target_pt,'actual':actual,'pass_through_fightable':True,'ignored_blockers':blockers,'status':moved if isinstance(moved,str) else 'arrived' if moved else 'stopped during move','cursor':b.cursor})
                    d['spawn_patrol']=spawn_patrol.to_dict()
                    if moved or math.dist(actual,here)>.15:
                        return moved or True
            if (batch_exhausted and forward_patrol and getattr(spawn_patrol,'sweep_ids',None)
                    and not stop_requested['reason'] and healthy_search(b.state)):
                dest=spawn_patrol.next_destination(here,time.monotonic())
                if dest is not None:
                    d['patrol_attempts'].append({'status':'batch_continue','edge':dest['key'],
                                                 'origin':here,'cursor':b.cursor})
                    return 'batch_continue'
            return False
        def reconcile_incoming(state,here,*,require_hp_advantage=False,post_kill_handoff=False,patrol_handoff=False,recent_face_rejected=False):
            nonlocal escape
            t_rec_start=time.monotonic()
            wait_budget_s=incoming_reconcile_wait_seconds()
            if patrol_handoff or jadefire_aggressive_pack():
                wait_budget_s=max(wait_budget_s,8.0)
            cc_wait_budget_s=float(P.get('cc_wait_budget_seconds',DEFAULT_CC_WAIT_BUDGET_SECONDS))
            if recent_face_rejected or is_temporary_cc_state(state):
                wait_budget_s=max(wait_budget_s,cc_wait_budget_s+1.5)
            pending_timeout_s=incoming_pending_timeout_seconds()
            flee_wait_budget_s=max(wait_budget_s,float(P.get('fleeing_wait_budget_seconds',DEFAULT_FLEEING_WAIT_BUDGET_SECONDS)))
            until=min(deadline+REFRESH_DEADLINE_GRACE_SECONDS,t_rec_start+wait_budget_s)
            pending_since=None
            cc_wait_since=None
            stepped_in=False
            prev_min_dist=None
            non_closing_since=None
            while True:
                here=list(b.submitted_position[:3])
                escape,esc_synced=sync_escape_vertical_origin(escape,here)
                if esc_synced:
                    b._escape_route=b.travel_return_route=escape
                if observe_three(state,'reconcile'):return None
                if triple_tick(state):return None
                allow_outside=not inside(here)
                now_mono=time.monotonic()
                elapsed_pending=(now_mono-pending_since) if pending_since is not None else 0.0
                elapsed_cc=(now_mono-cc_wait_since) if cc_wait_since is not None else 0.0
                non_closing_s=(now_mono-non_closing_since) if non_closing_since is not None else 0.0
                rec_floor=combat_floor()
                if post_kill_handoff:
                    me_r=(state or {}).get('self') or {}
                    rem_u=active_attackers(state,self_guid)
                    if len(rem_u)==1 and int(me_r.get('health') or 0)>int(rem_u[0].get('health') or 0):
                        rec_floor=0
                    else:
                        rec_floor=post_kill_anti_burst_floor(me_r.get('max_health') or 0,base_floor=rec_floor)
                action,detail=evaluate_reconcile_incoming_action(
                    state,here,escape,
                    self_guid=self_guid,health_floor=rec_floor,
                    encounter_fn=encounter,now_ms=b.stream_now(),
                    elapsed_pending=elapsed_pending,pending_timeout=pending_timeout_s,
                    allow_outside_bounds=allow_outside,
                    stepped_in=stepped_in,non_closing_seconds=non_closing_s,
                    post_kill_handoff=post_kill_handoff,
                    hostile=hostile,
                    active_auras=_self_active_auras(state),
                    cc_wait_elapsed=elapsed_cc,
                    cc_wait_budget=cc_wait_budget_s,
                    recent_face_rejected=recent_face_rejected,
                    latched_stand_and_fight=sync_stand_and_fight_latch(state),
                )
                if action!='retreat' and detail.get('reason')=='stand_and_fight_slowed':
                    latch_stand_and_fight({**detail,'trigger':'reconcile_slowed','cursor':b.cursor})
                if detail.get('fleeing_wait'):
                    until=max(until,min(deadline+REFRESH_DEADLINE_GRACE_SECONDS,t_rec_start+flee_wait_budget_s))
                if detail.get('cc_wait'):
                    if cc_wait_since is None:
                        cc_wait_since=now_mono
                    until=max(until,min(deadline+REFRESH_DEADLINE_GRACE_SECONDS,t_rec_start+cc_wait_budget_s+1.5))
                    if now_mono>=until:
                        return None
                    time.sleep(.15);state=b.drain();continue
                else:
                    cc_wait_since=None
                if action=='cleared':
                    return None
                if stale_budget.guid is not None and action!='contact':
                    return None  # A stale handoff permits a stationary recheck only.
                if action=='retreat':
                    d.setdefault('recovery_incoming_decisions',[]).append({'decision':'retreat','stage':'reconcile','cursor':b.cursor,'epoch':time.time(),**detail})
                    return None
                if action=='pending':
                    if pending_since is None:pending_since=now_mono
                    if now_mono>=until:return None
                    time.sleep(.08);state=b.drain();continue
                pending_since=None
                if action=='contact':
                    non_closing_since=None;prev_min_dist=None
                    unit=detail['unit'];b.target=unit
                    gate=b._contact_gate(seconds=0,attacker_check=incoming_check,min_health_ratio=0.0)
                    contact=gate.get('contact') or {}
                    if gate.get('ready') and contact.get('fresh') and contact.get('target_guid')==unit['guid']:
                        if allowed(unit,contact['target_position'],here,defending=True,player_level=state['self'].get('level'),allow_outside_here=allow_outside) and contact['distance']<=5:
                            return unit,dict(branch='ready',contact=contact,handoff='bounded_add_trial')
                elif action=='step_in':
                    stepped_in=True
                    non_closing_since=None;prev_min_dist=None
                    step_unit=detail['unit'];step_ref=detail['position']
                    step_rec={'guid':step_unit['guid'],'entry':step_unit.get('entry'),'level':step_unit.get('level'),'origin':list(here),'target':list(step_ref),'distance':round(detail['distance'],2),'cursor':b.cursor,'epoch':time.time()}
                    ps_in=None
                    restricted_step=bool(P.get('incoming_ranged_step_entries'))
                    melee_step=restricted_step and step_unit.get('entry') not in P['incoming_ranged_step_entries']
                    try:
                        b._nav.reset()
                        ps_raw=(_densify_nav_connector(b,here,step_ref,b._nav.query_escape(here,step_ref,timeout=.5))
                                if restricted_step else surface(b,here,step_ref))
                        horiz=math.hypot(step_ref[0]-here[0],step_ref[1]-here[1])
                        step_len=max(1.0,min(32.0 if restricted_step else 18.0,horiz-1.8))
                        ps_in=(melee_surface_prefix(ps_raw,here,step_ref,9.0 if melee_step else 35.0)
                                if melee_step or jadefire_priority_caster(step_unit) or jadefire_aggressive_pack()
                               else surface_prefix(ps_raw,here,step_len))
                    except (PlanningYield,RuntimeError,ValueError) as exc:
                        step_rec['status']='nav_failed';step_rec['reason']=str(exc)
                    if ps_in and len(ps_in)>=2:
                        dest=xyz(ps_in[-1])
                        if restricted_step and not field_path(here,ps_in):
                            step_rec['status']='outside_step_limit'
                        elif not (inside(dest) or allow_outside or math.dist(here,step_ref)<=12.0):
                            step_rec['status']='outside_step_limit'
                        else:
                            if not incoming_surface_clear(state,here,ps_in,step_unit,set(),restricted=restricted_step):
                                step_rec['status']='high_danger_blocked'
                            else:
                                moved_chunks=0
                                for ch in _chunks(ps_in,here,max_segment=10,max_total=10):
                                    cur_h=list(b.submitted_position[:3])
                                    state=b.drain()
                                    live_u=next((v for v in active_attackers(state,self_guid) if v['guid']==step_unit['guid']),None)
                                    ids_now=directed_attacker_ids(state,self_guid)
                                    reviewed=jadefire_aggressive_pack() and jadefire_pack_units(state,ids_now,now=b.stream_now()) is not None
                                    limit=incoming_step_target_limit(live_u,ids_now,reviewed_pack=reviewed) if live_u else 0
                                    if (not _chunk_ok(ch,cur_h) or stop_requested['reason'] or time.monotonic()>=until
                                        or not limit
                                        or not state.get('transport_poll',{}).get('caught_up') or state.get('errors')):break
                                    ref_now=estimated_position(live_u,b.stream_now())[0]
                                    if not 5<math.dist(cur_h,ref_now)<=limit or math.dist(ref_now,step_ref)>3:break
                                    if restricted_step and (state['self']['in_combat'] is not True
                                        or evaluate_recovery_incoming(state,cur_h,escape,combat_floor(),encounter,b.stream_now(),active_auras=_self_active_auras(state),latched_stand_and_fight=sync_stand_and_fight_latch(state))[0]!='engage'
                                        or not incoming_surface_clear(state,cur_h,ch,live_u,ids_now,restricted=True)):break
                                    reply=movement_rpc('bridge.follow_path',{'points':ch,'run':True})
                                    land=reply.get('result',{}).get('submittedPosition')
                                    if not land:break
                                    actual=list(land[:3]);b.submitted_position=actual
                                    b.position_context.submitted(land,b.cursor,RUN+str(len(d['moves'])),time.monotonic())
                                    committed=commit(ch,reply,actual)
                                    d['moves'].append({'phase':'incoming_step_in','origin':cur_h,'points':committed,'actual':actual,'run':True,'cursor':b.cursor,'epoch':time.time()})
                                    moved_chunks+=1
                                    state=b.drain();here=actual
                                    dec_chk,_=evaluate_recovery_incoming(state,here,escape,combat_floor(),encounter,b.stream_now(),allow_outside_bounds=not inside(here),active_auras=_self_active_auras(state),latched_stand_and_fight=sync_stand_and_fight_latch(state))
                                    if dec_chk=='retreat':break
                                    live_u=next((v for v in state.get('visible_objects',[]) if v.get('guid')==step_unit['guid']),None)
                                    if live_u and math.dist(here,estimated_position(live_u,b.stream_now())[0])<=4.2:break
                                step_rec['status']='stepped' if moved_chunks else 'no_move'
                                step_rec['chunks']=moved_chunks;step_rec['actual']=list(b.submitted_position[:3])
                                if moved_chunks:
                                    until=max(until,min(deadline+REFRESH_DEADLINE_GRACE_SECONDS,time.monotonic()+1.5))
                    elif 'status' not in step_rec:
                        step_rec['status']='no_prefix'
                    d.setdefault('incoming_step_ins',[]).append(step_rec)
                    state=b.drain();continue
                elif action=='wait':
                    cur_dist=detail.get('distance')
                    if cur_dist is not None and cur_dist>5.0:
                        if prev_min_dist is not None and cur_dist<=prev_min_dist-0.6:
                            prev_min_dist=cur_dist;non_closing_since=None
                        else:
                            if prev_min_dist is None:prev_min_dist=cur_dist
                            if non_closing_since is None:non_closing_since=now_mono
                    else:
                        prev_min_dist=None;non_closing_since=None
                if time.monotonic()>=until:
                    if patrol_handoff:
                        d.setdefault('recovery_incoming_decisions',[]).append({
                            'decision':'contact_timeout','stage':'patrol_handoff','cursor':b.cursor,
                            'epoch':time.time(),'action':action,'reason':detail.get('reason'),
                            'distance':detail.get('distance'),'health':state['self']['health'],
                        })
                    return None
                time.sleep(.08);state=b.drain()
        def return_to_bounds_if_needed():
            cur_here=list(b.submitted_position[:3])
            if inside(cur_here):
                return True,{'status':'already_inside','actual':cur_here}
            extra_cands=[]
            if spawn_patrol is not None:
                extra_cands=[s['nav_pos'] for s in spawn_patrol._active_spots()]
            def _ret_surface(a,pt):
                b._nav.reset();return surface(b,a,pt)
            ok_b,b_rec=return_inside_bounds(
                here=cur_here,
                rects=active_bounds_rects() or [P['bounds']],
                inside_fn=inside,
                surface_fn=_ret_surface,
                assess_path_fn=assess_path,
                move_fn=move,
                drain_fn=b.drain,
                get_pos=lambda:b.submitted_position,
                goal=route.get('goal'),
                escape=escape,
                extra_candidates=extra_cands,
            )
            d.setdefault('bounds_returns',[]).append({**b_rec,'cursor':b.cursor,'epoch':time.time()})
            return ok_b,b_rec
        def maybe_resume_via_anchor(stop_reason, *, jadefire_pack=None):
            nonlocal escape,last_progress,last_resume_kills,session_resumes,resumes_without_kill,last_resume_mode,unsafe_hold_resumes,unsafe_hold_since_kill,last_unsafe_hold_kill_count,pending_search,recovery_incoming_handoff,post_kill_low_hp_handoff,patrol_incoming_handoff
            jadefire_field_only=jadefire_pack is not None
            cur_pos=list(b.submitted_position[:3])
            has_valid_escape=bool(escape and math.dist(cur_pos,escape['origin'])<=.15 and math.dist(escape['safe_anchor'],anchor)<=.15)
            has_corridor=bool(route.get('out') and route.get('back') and math.dist(route['out'][0],anchor)<=.15 and math.dist(route['back'][-1],anchor)<=.15)
            cur_me=(b.state or {}).get('self') or {}
            use_field_leash=(jadefire_field_only or field_leash_resume_enabled(P)) and not P.get('return_only')
            strict_field_leash=(jadefire_field_only or not P.get('path_pass_fightable', True))
            cur_uh_since_kill=unsafe_hold_since_kill if kills==last_unsafe_hold_kill_count else 0
            eff_max_without_kill=max_field_leash_resumes_without_kill if (use_field_leash and last_resume_mode in (None,'field_leash')) else 0
            ok,_why=can_resume_in_session(
                enabled=use_field_leash if jadefire_field_only else (resume_enabled or use_field_leash),
                field_stop=stop_reason,
                stop_requested_reason=stop_requested['reason'],
                kills=kills,
                max_kills=P['max_kills'],
                last_resume_kills=last_resume_kills,
                resumes_done=session_resumes,
                max_resumes=max_session_resumes,
                remaining_seconds=deadline-time.monotonic(),
                min_remaining_seconds=60.0 if jadefire_field_only else min_resume_remaining,
                self_state=cur_me,
                has_valid_escape=has_valid_escape,
                has_corridor=has_corridor,
                allow_zero_kill_first_resume=use_field_leash,
                exempt_unsafe_hold=use_field_leash,
                unsafe_hold_resumes=unsafe_hold_resumes,
                max_unsafe_hold_resumes=max_unsafe_hold_resumes,
                unsafe_hold_since_kill=cur_uh_since_kill,
                max_unsafe_hold_since_kill=max_unsafe_hold_since_kill,
                resumes_without_kill=resumes_without_kill,
                max_resumes_without_kill=eff_max_without_kill,
                resumable_stops=(JADEFIRE_FIELD_RESUMABLE_STOPS if jadefire_field_only else
                    IN_SESSION_RESUMABLE_STOPS | {dry_patrol_stop} if continuous_jadefire else IN_SESSION_RESUMABLE_STOPS),
            )
            if not ok:
                if jadefire_field_only:d['jadefire_three_response']['field_recovery']={'status':_why}
                return False
            def _reset_anchor_escape():
                nonlocal escape
                escape={'origin':list(anchor[:3]),'points':points([anchor]),'safe_anchor':anchor}
                b._escape_route=b.travel_return_route=escape
            def _rebind_back_escape(goal_here):
                nonlocal escape
                escape={'origin':list(goal_here[:3]),'points':points([goal_here]+route['back'][1:]),'safe_anchor':anchor}
                b._escape_route=b.travel_return_route=escape
            def _move_out_migration(ps):
                if combat_rot is not None:
                    if combat_rot.ensure_battle_stance(b.drain()) is not None:
                        time.sleep(.25)
                        combat_rot.update(b.drain())
                    d['warrior_combat']=combat_rot.summary()
                ps_dist=sum(math.dist(xyz(a),xyz(z)) for a,z in zip(ps,ps[1:]))
                try_mount_corridor('resume_outbound_migration',path_distance=ps_dist)
                try:
                    return move(ps,'migration',allow_pass_fightable=allow_corridor_pass)
                finally:
                    ensure_dismounted('post_resume_outbound_migration')
            def _run_anchor_resume():
                return execute_anchor_retreat_and_resume(
                    reason=stop_reason,
                    kills_so_far=kills,
                    anchor=anchor,
                    goal=route['goal'],
                    out_points=points(route['out']),
                    back_points=points(route['back']),
                    deadline=deadline,
                    stop_requested=stop_requested,
                    get_pos=lambda:b.submitted_position,
                    drain_fn=b.drain,
                    retreat_fn=retreat,
                    readiness_fn=readiness,
                    assess_path_fn=lambda st_c,orig_c,pts_c:corridor_path_safe(st_c,orig_c,pts_c,assess_path_fn=assess_path,allow_pass_fightable=allow_corridor_pass)[0],
                    reset_escape_to_anchor_fn=_reset_anchor_escape,
                    move_out_fn=_move_out_migration,
                    rebind_escape_to_back_fn=_rebind_back_escape,
                    inside_fn=inside,
                    active_attackers_fn=lambda st:active_attackers(st,self_guid),
                    get_last_solved_info_fn=lambda:getattr(movement_rpc,'last_solved_info',None),
                )
            cursor_before=b.cursor
            leash_trigger_guids=set(jadefire_pack or ())
            if use_field_leash:
                st_trig=b.state or {}
                leash_trigger_guids.update(directed_attacker_ids(st_trig,self_guid))
                leash_trigger_guids.update(u['guid'] for u in active_attackers(st_trig,self_guid) if u.get('guid'))
                if isinstance(b.target,dict) and b.target.get('guid'):
                    leash_trigger_guids.add(str(b.target['guid']))
                def _face_for_ham(angle):
                    b.rpc('bridge.face',{'angle':float(angle)})
                def _ham_before(st_h):
                    if combat_rot is None:return
                    combat_rot.update(st_h)
                    ham=combat_rot.cast_retreat_hamstring(st_h,b.submitted_position[:3],estimated_position,b.stream_now(),face_fn=_face_for_ham)
                    if ham is not None:
                        d.setdefault('retreat_hamstrings',[]).append({**ham,'stage':'field_leash_pre','cursor':b.cursor})
                        time.sleep(.08)
                def _ham_mid(st_h,prev_here,act_here):
                    if combat_rot is None:return
                    combat_rot.update(st_h)
                    if not combat_rot.needs_hamstring_chunk(st_h,act_here,estimated_position,b.stream_now()):return
                    back_angle=math.atan2(prev_here[1]-act_here[1],prev_here[0]-act_here[0])%(2*math.pi)
                    ham=combat_rot.cast_retreat_hamstring(st_h,act_here,estimated_position,b.stream_now(),face_fn=_face_for_ham,fallback_face_angle=back_angle)
                    if ham is not None:
                        d.setdefault('retreat_hamstrings',[]).append({**ham,'stage':'field_leash_mid','cursor':b.cursor})
                        time.sleep(.08)
                def _needs_ham(st_h,cur_h):
                    if combat_rot is None:return False
                    combat_rot.update(st_h)
                    return combat_rot.needs_hamstring_chunk(st_h,cur_h,estimated_position,b.stream_now())
                def _single_pursuer_handoff(st_h,cur_h):
                    detail=patrol_retreat_handoff(st_h,cur_h,escape,self_guid=self_guid,
                        health_floor=combat_floor(),encounter_fn=encounter,now_ms=b.stream_now())
                    return dict(detail,cursor=b.cursor) if detail is not None else None
                pre_retreat_latched=bool(combat_stand_and_fight_latched)
                def _retreat_handoff(st_h,cur_h):
                    if (single_pursuer_counterattack
                            and stop_reason in ('unsafe hold',dry_patrol_stop)):
                        single_det=_single_pursuer_handoff(st_h,cur_h)
                        if single_det is not None:
                            return single_det
                    if stop_reason=='incoming encounter not eligible for continued combat' and pre_retreat_latched:
                        return None
                    sync_stand_and_fight_latch(st_h)
                    slow_det=retreat_slowed_stand_and_fight_handoff(
                        st_h,cur_h,escape,
                        self_guid=self_guid,
                        active_auras=_self_active_auras(st_h),
                        now_ms=b.stream_now(),
                        latched=combat_stand_and_fight_latched,
                    )
                    if slow_det is not None:
                        latch_stand_and_fight(
                            {**slow_det,'trigger':'retreat_slowed_turnaround','cursor':b.cursor},
                            guid=slow_det.get('guid'),
                        )
                        return dict(slow_det,cursor=b.cursor)
                    return None
                def _set_pos_fl(land):
                    pos3=list(land[:3])
                    b.submitted_position=pos3
                    b.position_context.submitted(land,b.cursor,RUN+str(len(d['moves'])),time.monotonic())
                def _set_esc_fl(new_esc):
                    nonlocal escape
                    escape=new_esc
                    b._escape_route=b.travel_return_route=escape
                def _rec_move_fl(phase_name,origin_pt,ch,act):
                    d['moves'].append({'phase':phase_name,'origin':origin_pt,'points':ch,'actual':act,'run':True,'cursor':b.cursor,'epoch':time.time()})
                def _repair_escape_fl(st_r,cur_r,*,force_repair=False):
                    nonlocal escape
                    if not escape or not escape.get('points'):
                        return
                    in_c_r = ((st_r or {}).get('self') or {}).get('in_combat') is not False or bool(active_attackers(st_r, self_guid))
                    try:
                        rebound_r, info_r = straighten_escape(
                            escape=escape,
                            actual=cur_r,
                            anchor=escape['safe_anchor'],
                            bounds=active_bounds_rects() or P.get('bounds'),
                            route_back=route.get('back') or [],
                            reviewed_returns=reviewed_node_returns,
                            state=st_r,
                            hostile=hostile,
                            self_guid=self_guid,
                            now=b.stream_now(),
                            backend=b,
                            emergency=in_c_r,
                            use_emergency_nav=True,
                            max_targets=12,
                            wall_budget=1.20 if in_c_r else 2.50,
                            query_timeout=0.45 if in_c_r else 0.80,
                            force_repair=force_repair,
                        )
                        if info_r:
                            escape = rebound_r
                            b._escape_route = b.travel_return_route = escape
                            d.setdefault('emergency_escape_replans', []).append({**info_r, 'cursor': b.cursor, 'epoch': time.time()})
                    except Exception as exc_r:
                        d.setdefault('emergency_escape_replans', []).append({'status': 'field_leash_repair_failed', 'reason': repr(exc_r), 'cursor': b.cursor, 'epoch': time.time()})
                resumed,rec=execute_field_leash_retreat_and_resume(
                    reason=stop_reason,
                    kills_so_far=kills,
                    anchor=anchor,
                    self_guid=self_guid,
                    hostile=hostile,
                    deadline=deadline,
                    stop_requested=stop_requested,
                    get_pos=lambda:b.submitted_position,
                    set_pos=_set_pos_fl,
                    get_escape=lambda:escape,
                    set_escape=_set_esc_fl,
                    drain_fn=b.drain,
                    rpc_fn=movement_rpc,
                    stream_now_fn=b.stream_now,
                    wait_recovery_fn=lambda lim,**kw:wait_recovery(lim,allow_walk_regen=True,**kw),
                    return_to_bounds_fn=return_to_bounds_if_needed,
                    inside_fn=inside,
                    hamstring_before_fn=_ham_before if combat_rot is not None else None,
                    hamstring_mid_fn=_ham_mid if combat_rot is not None else None,
                    needs_hamstring_chunk_fn=_needs_ham if combat_rot is not None else None,
                    incoming_handoff_fn=(_retreat_handoff if not jadefire_field_only else None),
                    fallback_anchor_resume_fn=(None if strict_field_leash and not (continuous_jadefire and resume_enabled)
                                               else _run_anchor_resume),
                    record_move_fn=_rec_move_fl,
                    repair_escape_fn=_repair_escape_fl,
                    max_level_delta=max_target_level_delta(),
                    max_defend_delta=max_defend_level_delta(),
                    target_hp_ratio=1.0 if jadefire_field_only else search_hp_ratio(),
                    min_post_recovery_seconds=15.0 if jadefire_field_only else 60.0,
                    strict_hostile_clearance=strict_field_leash,
                )
                rec['cursor_before']=cursor_before
                rec['cursor_after']=b.cursor
                d.setdefault('field_leash_resumes',[]).append(rec)
                d.setdefault('session_resumes',[]).append(rec)
                if jadefire_field_only:d['jadefire_three_response']['field_recovery']=rec
            else:
                resumed,rec=_run_anchor_resume()
                rec['cursor_before']=cursor_before
                rec['cursor_after']=b.cursor
                d.setdefault('session_resumes',[]).append(rec)
            if not resumed:
                if rec.get('status')=='aborted_stop_level':
                    d['field_stop']='stop_level_reached'
                elif stop_requested['reason']:
                    d['field_stop']=stop_requested['reason']
                save()
                return False
            d['field_stop']=None
            if rec.get('retreat_incoming'):
                rec['counted_toward_resume_budget']=False
                patrol_incoming_handoff=True
                last_progress+=float(rec.get('total_seconds',0.0))
                pending_search=None
                b.target=None
                save()
                return True
            if is_unsafe_hold_micro_resume(stop_reason, rec):
                rec['counted_toward_resume_budget']=False
                unsafe_hold_resumes+=1
                if kills==last_unsafe_hold_kill_count:
                    unsafe_hold_since_kill+=1
                else:
                    last_unsafe_hold_kill_count=kills
                    unsafe_hold_since_kill=1
            else:
                rec['counted_toward_resume_budget']=True
                session_resumes+=1
                resumes_without_kill+=1
                last_resume_kills=kills
                last_resume_mode='field_leash' if (rec.get('mode')=='field_leash' and not rec.get('fallback_to_anchor')) else 'anchor'
            last_progress+=float(rec.get('total_seconds',0.0))
            retry_at.clear();retry_reasons.clear();failure_streaks.clear()
            if use_field_leash and rec.get('mode')=='field_leash' and not rec.get('fallback_to_anchor') and leash_trigger_guids:
                leash_cd=float(P.get('field_leash_attacker_cooldown_seconds',DEFAULT_FIELD_LEASH_ATTACKER_COOLDOWN_SECONDS))
                active_now=directed_attacker_ids(b.state or {},self_guid) if rec.get('status')=='resumed_incoming_engage' else set()
                cooled=apply_field_leash_attacker_cooldown(
                    retry_at,retry_reasons,leash_trigger_guids,time.monotonic(),
                    cooldown_seconds=leash_cd,active_guids=active_now,
                )
                if cooled:
                    rec['cooled_down_guids']=cooled
                    rec['cooldown_seconds']=leash_cd
            attempted.clear();attempted_connectors.clear();completed_edges.clear()
            pending_search=None;recovery_incoming_handoff=(rec.get('status')=='resumed_incoming_engage');post_kill_low_hp_handoff=False;b.target=None
            if spawn_patrol is not None:
                spawn_patrol.blocked_until.clear()
                if use_field_leash and rec.get('mode') == 'field_leash' and rec.get('origin'):
                    leash_ttl=float(P.get('field_leash_origin_block_seconds',120.0))
                    leash_rad=float(P.get('field_leash_origin_block_radius',35.0))
                    if leash_ttl>0.0:
                        rec['origin_blocked_spots']=spawn_patrol.mark_blocked_near(
                            rec['origin'],time.monotonic(),ttl=leash_ttl,radius=leash_rad
                        )
            if bexp is not None:
                # Retreat/resume time is not patrol scarcity; restart the dry clock (expanded zones stay active).
                bexp.note_kill(time.monotonic())
            save()
            return True
        def three_combat_callbacks(potion_ratio):
                def camp_caster_step(unit,floor_ratio):
                    origin=list(b.submitted_position[:3]);ref=estimated_position(unit,b.stream_now())[0]
                    if _unit_is_fleeing_or_low_hp(unit) or not 5<math.dist(origin,ref)<=32 or not field_path(origin,points([ref])):
                        return 'out_of_range_or_fleeing'
                    try:
                        raw=b._nav.query_escape(origin,ref,timeout=.5)
                        ps=_densify_nav_connector(b,origin,ref,raw)
                    except (PlanningYield,RuntimeError,ValueError) as exc:
                        return f'nav_rejected: {exc}'
                    ps=surface_prefix(ps,origin,math.hypot(ref[0]-origin[0],ref[1]-origin[1])-2)
                    if not ps or not field_path(origin,ps):return 'no_bounded_path'
                    for ch in _chunks(ps,origin,max_segment=7,max_total=7):
                        st=b.drain();current=list(b.submitted_position[:3]);now=b.stream_now()
                        live=next((u for u in active_attackers(st,self_guid) if u['guid']==unit['guid']),None)
                        if (stop_requested['reason'] or not live or _unit_is_fleeing_or_low_hp(live)
                                or jadefire_three.stop_reason(st,self_guid,{unit['guid']},floor_ratio)
                                or math.dist(estimated_position(live,now)[0],ref)>2
                                or not _chunk_ok(ch,current)):return 'live_step_cancelled'
                        if math.dist(current,estimated_position(live,now)[0])<=5:return 'in_melee'
                        if any(r['blocked'] for r in assess(st,current,ch,live,hostile,now,{unit['guid']},selected_min=52,selected_max=54)):
                            return 'live_step_blocked'
                        reply=movement_rpc('bridge.follow_path',{'points':ch,'run':True})
                        land=(reply.get('result') or {}).get('submittedPosition')
                        if not land:return 'movement_unconfirmed'
                        actual=list(land[:3]);b.submitted_position=actual
                        b.position_context.submitted(land,b.cursor,RUN+'_three_caster',time.monotonic())
                        committed=commit(ch,reply,actual)
                        d['moves'].append({'phase':'three_trial_caster_step','origin':current,'points':committed,'actual':actual,'cursor':b.cursor,'epoch':time.time()})
                    return 'step_complete'
                def trial_potion(st, reason):
                    if potion_ratio is None or consumables_ctrl is None:
                        return maybe_drink_emergency_potion(st,reason)
                    cfg=consumables_ctrl.cfg
                    previous=cfg.get('emergency_potion_hp_ratio',.05)
                    cfg['emergency_potion_hp_ratio']=potion_ratio
                    try:
                        return maybe_drink_emergency_potion(st,reason)
                    finally:
                        cfg['emergency_potion_hp_ratio']=previous
                return camp_caster_step,trial_potion

        def run_three_response():
            nonlocal three_used,pending_three
            _,profile,guids=pending_three
            pending_three=None
            three_used=True
            event=d['jadefire_three_response']
            event.update(takeover_cursor=b.cursor,takeover_time=time.time())
            event['handoff_seconds']=round(event['takeover_time']-event['trigger_time'],3)
            if not profile.burst:
                event['status']='profile_retreat'
            elif stop_requested['reason']:
                event['status']=stop_requested['reason']
            elif event['source'] in ('bow','qualification_bow') and not (
                    (d.get('bow_pulls') or [{}])[-1].get('cancel_confirmed_by_bridge')):
                event['status']='three_response_bow_cancel_unconfirmed'
            elif combat_rot is None:
                event['status']='three_response_rotation_unavailable'
            else:
                movement,potion=three_combat_callbacks(profile.potion_ratio)
                event['status']=jadefire_three.fight_pack(b,d,event,guids,hostile=hostile,
                    rotation=combat_rot,checkpoint=save,movement=movement,emergency_potion=potion,
                    stopped=lambda:bool(stop_requested['reason']) or not level_in_stage(b.state['self'].get('level',0)),
                    floor_ratio=profile.retreat_ratio,burst=True)
                if combat_rot is not None:d['warrior_combat']=combat_rot.summary()
            return event['status']

        while True:
            now_loop=time.monotonic()
            state=b.drain();me=state['self'];here=list(b.submitted_position[:3]);view=[]
            sync_stand_and_fight_latch(state)
            triple_stop=triple_tick(state)
            if triple_stop=='jadefire_peel_after_one':
                d['field_stop']=triple_stop
                if maybe_resume_via_anchor(triple_stop):
                    triple=None;continue
                break
            if jadefire_aggressive_pack():
                ids=directed_attacker_ids(state,self_guid)
                if len(ids)>=4:
                    d['field_stop']='jadefire_four_attackers'
                    d.setdefault('jadefire_pack_retreats',[]).append({'cursor':b.cursor,'guids':sorted(ids),'origin':here})
                    if maybe_resume_via_anchor(d['field_stop']):continue
                    break
            if pending_three is not None or (now_loop<deadline and kills<P['max_kills'] and observe_three(state,'field')):
                d['field_stop']=run_three_response()
                kills=sum(u.get('terminal')=='dead' for u in d['units']);save()
                if (three_trial is None and P['jadefire_three_response'].get('resume_in_field',False)
                        and d['field_stop'] in JADEFIRE_FIELD_RESUMABLE_STOPS):
                    pack={u['guid'] for u in d['jadefire_three_response']['pack']}
                    if maybe_resume_via_anchor(d['field_stop'],jadefire_pack=pack):continue
                break
            soft_stop=(now_loop>=deadline or kills>=P['max_kills'] or bool(stop_requested['reason']))
            if soft_stop:
                if not should_continue_in_combat_past_soft_stop(
                    state,self_guid=self_guid,deadline=deadline,mono_now=now_loop,
                    stop_requested=stop_requested,add_trial=add_trial,
                    engage_on_contact=bool(P.get('engage_on_contact_trial')),encounter_fn=encounter,
                ):
                    if stop_requested['reason']:
                        d['field_stop']=stop_requested['reason']
                    break
            if (not soft_stop and no_progress and now_loop-last_progress>=no_progress
                    and not (single_pursuer_counterattack and (me['in_combat'] is not False or directed_attacker_ids(state,self_guid)))):
                d['field_stop']=dry_patrol_stop
                if continuous_jadefire and maybe_resume_via_anchor(dry_patrol_stop):
                    last_progress=time.monotonic();continue
                break
            if three_trial is not None and math.dist(here,jadefire_three.FIRING_POINT)<=.3 and healthy_search(state):
                d['jadefire_three_trial']={'status':'recovering_to_full_before_pull'};save()
                status,detail=wait_recovery(min(deadline,time.monotonic()+70),target_ratio=1.0,allow_walk_regen=True)
                d['jadefire_three_trial']['recovery']={'status':status,'detail':detail}
                if status=='ready':
                    burst=bool(three_trial.get('burst'))
                    movement,potion=three_combat_callbacks(.55 if burst else None)
                    d['field_stop']=jadefire_three.run(b,d,rows=rows,hostile=hostile,escape=escape,anchor=anchor,
                        rotation=combat_rot,checkpoint=save,movement=movement,
                        emergency_potion=potion,stopped=lambda:bool(stop_requested['reason']),
                        floor_ratio=three_trial['floor_ratio'],burst=burst,
                        double_betrayer=bool(three_trial.get('double_betrayer')),
                        on_observation=(lambda st:observe_three(st,'qualification_bow')) if three_profiles else None)
                    if combat_rot is not None:d['warrior_combat']=combat_rot.summary()
                else:
                    d['field_stop']='pre_pull_full_health_not_confirmed'
                d['jadefire_three_trial']['status']=d['field_stop']
                if pending_three is not None:continue
                kills=sum(u.get('terminal')=='dead' for u in d['units']);save();break
            if stale_budget.guid is not None:
                ids=directed_attacker_ids(state,self_guid)
                if (me.get('in_combat') is False and not ids and not state.get('errors')
                        and state.get('transport_poll',{}).get('caught_up') is True):
                    note_failure(retry_at,stale_budget.guid,time.monotonic(),20.0)
                    stale_budget.clear()
                elif ids!={stale_budget.guid} or stale_budget.used or now_loop>stale_budget.deadline:
                    d.setdefault('stale_recheck_actions',[]).append({'guid':stale_budget.guid,'action':'recovery','cursor':b.cursor})
                    d['field_stop']='combat_recovery_retreat'
                    if maybe_resume_via_anchor(d['field_stop']):continue
                    break
            incoming=None
            active_post_kill_handoff=False
            from_patrol_handoff=patrol_incoming_handoff
            patrol_incoming_handoff=False
            if not healthy_search(state):
                req_hp_adv=recovery_incoming_handoff or (P.get('engage_on_contact_trial') and me['health']<me['max_health'] and len(directed_attacker_ids(state,self_guid))<=max_simultaneous_attackers())
                recovery_incoming_handoff=False
                active_post_kill_handoff=post_kill_low_hp_handoff
                post_kill_low_hp_handoff=False
                if can_recover_out_of_combat_in_place(state,self_guid=self_guid,health_floor=combat_floor(),deadline=deadline,mono_now=time.monotonic(),stop_requested=stop_requested):
                    w_start=time.time()
                    rec_status,rec_detail=wait_recovery(min(deadline,time.monotonic()+35),target_ratio=search_hp_ratio(),allow_incoming=bool(P.get('engage_on_contact_trial') or add_trial),allow_outside_bounds=not inside(here),allow_walk_regen=True)
                    d['waits'].append({'purpose':'in-place out-of-combat hp recovery','seconds':time.time()-w_start,'status':rec_status,'detail':rec_detail});save()
                    if rec_status=='ready':
                        continue
                    if rec_status=='incoming_engage':
                        recovery_incoming_handoff=True;continue
                    if rec_status=='stop_requested':
                        d['field_stop']=stop_requested['reason'];break
                    if rec_status=='incoming_retreat':
                        d['field_stop']='recovery_incoming_hp_disadvantage'
                        if maybe_resume_via_anchor(d['field_stop']):continue
                        break
                if (add_trial or P.get('engage_on_contact_trial')) and (me['in_combat'] is not False or directed_attacker_ids(state,self_guid)):
                    incoming=reconcile_incoming(state,here,require_hp_advantage=req_hp_adv,
                                                post_kill_handoff=active_post_kill_handoff,patrol_handoff=from_patrol_handoff,
                                                recent_face_rejected=(time.monotonic()<recent_face_rejected_until))
                    if pending_three is not None:continue
                if not incoming:
                    st_after=b.drain();me_after=st_after['self']
                    if triple_tick(st_after):continue
                    if healthy_search(st_after):
                        recent_face_rejected_until=0.0
                        continue
                    if can_recover_out_of_combat_in_place(st_after,self_guid=self_guid,health_floor=combat_floor(),deadline=deadline,mono_now=time.monotonic(),stop_requested=stop_requested):
                        recent_face_rejected_until=0.0
                        continue
                    if soft_stop and me_after['in_combat'] is False and not directed_attacker_ids(st_after,self_guid):
                        if stop_requested['reason']:
                            d['field_stop']=stop_requested['reason']
                        break
                    d['field_stop']='incoming encounter not eligible for continued combat'
                    if maybe_resume_via_anchor(d['field_stop']):continue
                    break
            elif soft_stop:
                if stop_requested['reason']:
                    d['field_stop']=stop_requested['reason']
                break
            else:
                recovery_incoming_handoff=False
                post_kill_low_hp_handoff=False
                recent_face_rejected_until=0.0
                if not inside(here):
                    ok_ret_b,_=return_to_bounds_if_needed()
                    if ok_ret_b:
                        state=b.drain();me=state['self'];here=list(b.submitted_position[:3])
                    else:
                        continue
            if incoming:
                pending_blocker_engage=None
                unit,contact_result=incoming
                ref=contact_result['contact']['target_position']
                picked=(math.dist(here,ref),unit,ref,'directed attacker handoff')
            elif pending_blocker_engage is not None:
                _,blk_u,_,blk_src=pending_blocker_engage
                pending_blocker_engage=None
                live_blk=next((v for v in state['visible_objects'] if v['guid']==blk_u['guid']),None)
                if live_blk and live_blk.get('movement') and not occupied(live_blk,self_guid):
                    blk_ref,_=estimated_position(live_blk,b.stream_now())
                    if allowed(live_blk,blk_ref,here,player_level=me.get('level'),blocker=True):
                        picked=(math.dist(here,blk_ref),live_blk,blk_ref,blk_src)
                    else:
                        picked=None
                else:
                    picked=None
            else:
                view=scan(state,here)
                d.setdefault('scans',[]).append({'epoch':time.time(),'origin':here,'eligible':[o['guid'] for _,o,_,_ in view]})
                objectives={} if P.get('efficiency_first') else active_objective_counts(P.get('area_inventory',{}),me.get('quest_log',[]))
                casters=[r for r in view if jadefire_priority_caster(r[1])]
                picked=(min(casters,key=lambda r:(r[0],r[1]['guid'])) if casters else
                         choose_from_scan(view,me['level'],player_guid=self_guid,neighbor_xy=neighbor_xy(state,b.stream_now()),active_objectives=objectives,efficiency_first=P.get('efficiency_first',False),prefer_near_level=bool(P.get('prefer_near_level',False)),los_check=lambda a, c: check_line_of_sight(b, a, c),origin=here) if view else None)
            if not picked:
                advanced=False
                if three_trial is not None:
                    near=min(range(len(camp_path)),key=lambda i:math.dist(here,camp_path[i]))
                    for lookahead in (44,22,10):
                        end_idx=min(near+lookahead,len(camp_path)-1)
                        if end_idx==near:break
                        try:
                            b._nav.reset();toward=surface(b,here,camp_path[end_idx])
                        except (PlanningYield,RuntimeError,ValueError):
                            if math.dist(here,camp_path[near])>1:continue
                            toward=points([here]+camp_path[near+1:end_idx+1])
                        if (len(toward)>1 and field_path(here,toward)
                                and assess_path(b.drain(),here,toward)):
                            advanced=move(toward,'search',edge_id='jadefire_three_camp')
                            if advanced or math.dist(here,b.submitted_position[:3])>.15:break
                    if advanced or math.dist(here,b.submitted_position[:3])>.15:continue
                if spawn_patrol is not None:
                    advanced=dynamic_patrol_step(here)
                    if bexp is not None:
                        if advanced in ('select','select_at_end','engage_blocker'):
                            bexp.note_search_step(found_target=True)
                        elif advanced is True or (b.state and healthy_search(b.state)):
                            bexp.note_search_step(found_target=False)
                else:
                    edges=list(patrol_candidates(here,attempted,alternate))
                    if P.get('survey_hint_radius'):
                        edges.sort(key=lambda e:survey_score(state,here,e,b.stream_now(),P['survey_hint_radius']))
                    if objectives and not P.get('edges'):
                        priorities=patrol_objective_scores(P.get('area_inventory',{}),objectives)
                        edges.sort(key=lambda e:-priorities.get(e['id'],0))
                    if pending_search:
                        pos,rest,edge_id=pending_search;pending_search=None
                        if math.dist(pos,here)<=.15:
                            edges.insert(0,dict(id=edge_id,path=[xyz(p) for p in rest]))
                    for edge in edges:
                        leg=points(edge['path'])
                        d.pop('last_path_blockers',None)
                        state=b.drain()
                        if not healthy_search(state):break
                        if not field_path(here,leg) or not assess_path(state,here,leg):
                            blk_list=d.get('last_path_blockers',[])
                            blk_cand=select_safe_blocker_to_engage(
                                state,here,blk_list,b.stream_now(),
                                excluded=excluded,retry_at=retry_at,retry_reasons=retry_reasons,
                                blocker_engage_cooldown=blocker_engage_cooldown,clock=time.monotonic(),
                                hostile=hostile,self_guid=self_guid,
                                combat_floor_hp=combat_floor(),neighbor_eval_fn=neighbor_blockers,
                            )
                            if blk_cand is not None and blk_cand['in_attack_range']:
                                blk_u=blk_cand['unit'];blk_g=blk_u['guid'];blk_pos=blk_cand['pos']
                                blocker_engage_cooldown[blk_g]=time.monotonic()+BLOCKER_ENGAGE_COOLDOWN_SECONDS
                                retry_at.pop(blk_g,None);retry_reasons.pop(blk_g,None)
                                pending_blocker_engage=(blk_cand['distance'],blk_u,blk_pos,'patrol_preflight_blocker')
                                d.setdefault('blocker_engages',[]).append({'stage':'static_patrol_preflight','mode':'direct','edge':edge['id'],'guid':blk_g,'entry':blk_u.get('entry'),'level':blk_u.get('level'),'distance':round(blk_cand['distance'],1),'cursor':b.cursor,'epoch':time.time()})
                                d['patrol_attempts'].append({'edge':edge['id'],'origin':here,'target':blk_pos,'status':'engage_blocker','blocker_guid':blk_g,'blocker_entry':blk_u.get('entry'),'cursor':b.cursor})
                                advanced='engage_blocker'
                                break
                            if edge['id'] is not None:attempted.add(edge['id'])
                            d['patrol_attempts'].append({'edge':edge['id'],'origin':here,'status':'preflight blocked','blockers':blk_list,'cursor':b.cursor});continue
                        advanced=move(leg,'search',edge_id=edge['id'])
                        if advanced is True or advanced=='select_at_end':completed_edges.add(edge['id'])
                        if advanced!='select' and edge['id'] is not None:attempted.add(edge['id'])
                        d['patrol_attempts'].append({'edge':edge['id'],'origin':here,'actual':list(b.submitted_position[:3]),'status':advanced if isinstance(advanced,str) else 'arrived' if advanced else 'stopped during move','cursor':b.cursor})
                        if P.get('primary_loop_size') and advanced is True:
                            rotation_edges.add(edge['id'])
                            if (math.dist(b.submitted_position[:3],route['goal'])<=.1
                                and all(item['id'] in rotation_edges for item in patrol_edges(P,alternate))):
                                alternate=not alternate
                                rotation_edges.clear()
                                attempted.clear();attempted_connectors.clear();completed_edges.clear()
                                d['patrol_laps']=d.get('patrol_laps',0)+1
                                d.setdefault('empty_lap_switches',[]).append({'cursor':b.cursor,'alternate':alternate,'epoch':time.time()})
                        # After partial motion, other edges from the old start
                        # are no longer valid. The accepted escape stays bound.
                        if advanced or math.dist(b.submitted_position[:3],here)>.15:break
                save()
                if pending_three is not None or advanced=='batch_continue':continue
                if not advanced:
                    if add_trial and directed_attacker_ids(b.state,self_guid):continue
                    actual=list(b.submitted_position[:3])
                    if spawn_patrol is None and math.dist(actual,here)<=.15 and not list(patrol_candidates(actual,attempted,alternate)) and connect_patrol(actual,attempted,attempted_connectors,alternate):continue
                    if math.dist(actual,b.submitted_position[:3])>.15:continue
                    # Reopen only when a traversed edge starts here. A batch
                    # of blocked edges alone must not trigger a busy retry.
                    if (spawn_patrol is None and P.get('cycle_patrol') and math.dist(actual,here)<=.15
                        and any(edge['id'] in completed_edges for edge in patrol_candidates(actual,(),alternate))):
                        if math.dist(actual,route['goal'])<=.1:
                            home=points([actual]+route['back'][1:])
                            fresh=b.drain()
                            if healthy_search(fresh) and assess_path(fresh,actual,home):
                                escape={'origin':actual,'points':home,'safe_anchor':anchor}
                                b._escape_route=b.travel_return_route=escape
                        attempted.clear();attempted_connectors.clear();completed_edges.clear()
                        d['patrol_laps']=d.get('patrol_laps',0)+1
                        continue
                    if not P.get('cycle_patrol') and P.get('progression') and last_kill is not None and waited_kill!=last_kill and math.dist(actual,here)<=.15:
                        # One short same-spot dwell per kill, matching PR18
                        # waypoint dwell. Do not sit out a full respawn timer.
                        waited_kill=last_kill;start=time.monotonic();observed=False
                        until=min(deadline,start+P.get('postkill_dwell_seconds',POSTKILL_DWELL_SECONDS))
                        while time.monotonic()<until and not stop_requested['reason']:
                            s=b.drain()
                            if (not healthy_search(s) or not escape or math.dist(escape['origin'],actual)>.15
                                or not assess_path(s,actual,points([actual]))):break
                            now=b.stream_now()
                            if any(entry_allowed_by_config(o) and o.get('movement') and time.monotonic()>=retry_at.get(o['guid'],0)
                                   and allowed(o,estimated_position(o,now)[0],actual,player_level=(s.get('self') or {}).get('level')) for o in s['visible_objects']):
                                observed=True;break
                            time.sleep(2)
                        d['waits'].append({'purpose':'postkill dwell','seconds':time.monotonic()-start,'fresh_candidate':observed})
                        if stop_requested['reason']:
                            d['field_stop']=stop_requested['reason'];break
                        if observed:continue
                    if wait_budget and no_progress:
                        start=time.monotonic();until=min(deadline,last_progress+no_progress,start+wait_budget)
                        wake='timed recheck';safe=True
                        d['patrol_wait_active']={'epoch':time.time(),'origin':actual,'max_seconds':max(0,until-start)};save()
                        while time.monotonic()<until:
                            if stop_requested['reason']:
                                wake=stop_requested['reason'];break
                            s=b.drain()
                            hold_action,hold_safe,hold_meta=evaluate_patrol_hold_safety(
                                s,actual,escape,
                                assess_path_fn=assess_path,scan_fn=scan,healthy_search_fn=healthy_search,
                                clear_blockers_fn=lambda blks:clear_transient_blocker_blacklists(blks,retry_at,retry_reasons),
                                last_blockers=d.get('last_path_blockers'),
                            )
                            if hold_action=='unsafe_hold':
                                wake='unsafe hold';safe=False;break
                            if hold_action=='eligible_target':
                                if hold_meta and hold_meta.get('unlocked'):
                                    d.setdefault('blocker_unlocks',[]).append({'stage':'patrol_hold','cleared':hold_meta['unlocked'],'cursor':b.cursor,'epoch':time.time()})
                                wake='eligible target';break
                            if hold_action=='fightable_blocker_pass_through':
                                wake='fightable_blocker_pass_through';safe=True;break
                            time.sleep(min(2,max(0,until-time.monotonic())))
                        d.pop('patrol_wait_active',None)
                        d['waits'].append({'purpose':'bounded patrol recheck','seconds':time.monotonic()-start,'reason':wake,'origin':actual});save()
                        if stop_requested['reason']:
                            d['field_stop']=stop_requested['reason'];break
                        if safe and time.monotonic()<min(deadline,last_progress+no_progress):
                            attempted.clear();attempted_connectors.clear();completed_edges.clear()
                            if not forward_patrol:
                                if spawn_patrol is not None:spawn_patrol.blocked_until.clear()
                                hint_blocked_until.clear()
                            continue
                        if not safe and (add_trial or P.get('engage_on_contact_trial')) and (b.state['self']['in_combat'] is not False or directed_attacker_ids(b.state,self_guid)):
                            continue
                        d['field_stop']=wake if not safe else 'bounded patrol without a confirmed kill'
                        if not safe and maybe_resume_via_anchor(d['field_stop']):continue
                        if safe and continuous_jadefire and maybe_resume_via_anchor(dry_patrol_stop):
                            last_progress=time.monotonic();continue
                        break
                    d['field_stop']='no executable unused reviewed patrol edge at accepted position';break
                continue
            gap,o,pos,source=picked;b.target=o
            isolated_blocker=source=='patrol_preflight_blocker' and is_blocker_only_target(o)
            assert allowed(o,pos,here,defending=bool(incoming),player_level=me.get('level'),allow_outside_here=bool(incoming),blocker=isolated_blocker)
            if not incoming:
                need_ratio=1.0 if three_trial is not None else target_engage_min_ratio(me['level'],o['level'])
                if me['health']<me['max_health']*need_ratio:
                    w_start=time.time()
                    rec_status,rec_detail=wait_recovery(min(deadline,time.monotonic()+(75 if three_trial is not None else 15)),target_ratio=need_ratio,allow_incoming=bool(P.get('engage_on_contact_trial') or add_trial),allow_walk_regen=three_trial is not None)
                    d['waits'].append({'purpose':'pre-pull high-level hp recovery','seconds':time.time()-w_start,'target_level':o['level'],'status':rec_status,'detail':rec_detail});save()
                    if rec_status=='incoming_engage':
                        recovery_incoming_handoff=True
                        b.target=None;continue
                    if rec_status!='ready':
                        if rec_status=='incoming_retreat':
                            d['field_stop']='recovery_incoming_hp_disadvantage'
                            if maybe_resume_via_anchor(d['field_stop']):continue
                        elif rec_status=='stop_requested':d['field_stop']=stop_requested['reason']
                        break
                    b.target=None;continue
            d['locks'].append({'guid':o['guid'],'level':o['level'],'entry':o['entry'],'origin':here,'target':pos,'distance3d':gap,'source':source,'cursor':b.cursor})
            if not P.get('progression'):excluded.add(o['guid'])
            early_attack_state={'active':False,'guid':None}
            def _stop_early_attack(abort_res=None):
                if early_attack_state.get('active'):
                    try:
                        b.rpc('bridge.stop_attack',{})
                    except OSError:
                        pass
                    d.setdefault('early_attack_aborts',[]).append({
                        'guid':early_attack_state.get('guid'),
                        'branch':(abort_res or {}).get('branch') if isinstance(abort_res,dict) else str(abort_res),
                        'cursor':b.cursor,'epoch':time.time(),
                    })
                    early_attack_state['active']=False
                    early_attack_state['guid']=None
            try:
                result=incoming[1] if incoming else bounded_contact(
                    lambda i:attempt_contact(o['guid'],i,blocker=isolated_blocker,early_attack_state=early_attack_state),
                    d['contact_attempts'],P.get('reapproaches',0),on_abort=_stop_early_attack)
            except Exception:
                _stop_early_attack('exception')
                raise
            if result['branch']!='ready':
                d['last_contact_stop']=result['branch'];save()
                d.setdefault('pauses',[]).append({'reason':result['branch'],'guid':o['guid'],'epoch':time.time(),'origin':list(b.submitted_position[:3])})
                ttl=failure_cooldown_seconds(result['branch'],o['guid'],failure_streaks,time.monotonic(),P.get('failure_blacklist_seconds',FAILURE_BLACKLIST_SECONDS),adaptive=bool(P.get('engage_on_contact_trial')),transient_range_short_cooldown=bool(P.get('transient_range_short_cooldown',True)))
                note_failure(retry_at,o['guid'],time.monotonic(),ttl)
                retry_reasons[o['guid']]=result['branch']
                if spawn_patrol is not None and result['branch']=='neighbor_risk_rejected':
                    spawn_patrol.mark_blocked_near(pos,time.monotonic(),ttl=ttl)
                fresh=b.drain()
                if observe_three(fresh,'contact'):continue
                if not healthy_search(fresh):
                    if (add_trial or P.get('engage_on_contact_trial')) and (fresh['self']['in_combat'] is not False or directed_attacker_ids(fresh,self_guid)):continue
                    if can_recover_out_of_combat_in_place(fresh,self_guid=self_guid,health_floor=combat_floor(),deadline=deadline,mono_now=time.monotonic(),stop_requested=stop_requested):
                        b.target=None;continue
                    if (time.monotonic()>=deadline and not fresh['self'].get('ghost')
                        and fresh['self'].get('health',0)>combat_floor()
                        and level_in_stage(fresh['self'].get('level',0)) and not fresh.get('errors')):
                        break
                    d['field_stop']=result['branch'];break
                b.target=None;continue
            contact=result['contact'];here=list(b.submitted_position[:3]);handoff=result.get('handoff')
            if stale_budget.guid is not None and not stale_budget.allow(
                    o['guid'],directed_attacker_ids(b.state,self_guid),contact,
                    contact.get('melee_sequence'),time.monotonic()):
                _stop_early_attack('stale_budget')
                d.setdefault('stale_recheck_actions',[]).append({'guid':stale_budget.guid,'action':'recovery_no_new_contact','cursor':b.cursor})
                d['field_stop']='combat_recovery_retreat'
                if maybe_resume_via_anchor(d['field_stop']):continue
                break
            contact_timing={
                'post_gate_shape_ms':result.get('post_gate_shape_ms'),
                'contact_age_at_ready_ms':result.get('contact_age_at_ready_ms'),
                'contact_age_at_fight_enter_ms':round(b.stream_now()-contact['monotonic_ms'],2),
            }
            d.setdefault('contacts',[]).append(contact)
            bow_started_at=result.get('bow_started_at')
            melee_dispatch_at=None
            before=player_progress(b.state);proof=CombatOutcome(b.session_id,o['guid'],b.cursor,encounter_check=encounter if add_trial else None);start=bow_started_at or time.time()
            commit_logged=False
            stand_and_fight_slowed=bool(sync_stand_and_fight_latch(b.state))
            def on_commit(info):
                nonlocal commit_logged
                if not commit_logged:
                    commit_logged=True
                    d.setdefault('commit_to_kill',[]).append({**info,'epoch':time.time()})
            def on_stand_and_fight(info):
                nonlocal stand_and_fight_slowed
                stand_and_fight_slowed=True
                latch_stand_and_fight(info,guid=o['guid'])
            fight_health_floor=(
                post_kill_anti_burst_floor(((b.state or {}).get('self') or {}).get('max_health') or 0,base_floor=combat_floor())
                if active_post_kill_handoff else combat_floor()
            )
            def refresh():
                nonlocal stand_and_fight_slowed
                s=b.state
                stand_and_fight_slowed=bool(sync_stand_and_fight_latch(s))
                decision=triple_tick(s)
                if decision:raise DispatchStop(decision,{'cursor':b.cursor})
                if observe_three(s,'melee'):
                    raise DispatchStop('three_response_pending',{'cursor':b.cursor})
                current=proof.observe(s)
                maybe_drink_emergency_potion(s,'combat_refresh')
                stopped,dead_target=evaluate_refresh_guard(
                    s,o['guid'],current,b.stream_now(),deadline,time.monotonic(),
                    fight_health_floor,bool(P.get('progression')),encounter,b.cursor,
                    on_commit=on_commit,active_auras=_self_active_auras(s),
                    on_stand_and_fight=on_stand_and_fight,
                    latched_stand_and_fight=combat_stand_and_fight_latched)
                if stopped is not None:
                    reason,detail=stopped
                    d['attack_stop_reason']=dict(detail,branch=reason)
                    raise DispatchStop(reason,detail)
                return dead_target
            def fight_rpc(method,params):
                nonlocal melee_dispatch_at
                if method=='bridge.start_attack':
                    guard_enter=time.perf_counter()
                    if stale_budget.guid is not None and directed_attacker_ids(b.state,self_guid)!={o['guid']}:
                        raise DispatchStop('stale_recheck_budget_exhausted',{'cursor':b.cursor})
                    if (P.get('strict_field_recovery') and b.state['self'].get('in_combat') is False
                            and not directed_attacker_ids(b.state,self_guid)
                            and b.state['self']['health'] < b.state['self']['max_health']*search_hp_ratio()):
                        raise DispatchStop('below_pre_pull_health',{'cursor':b.cursor})
                    if observe_three(b.state,'melee_dispatch'):
                        raise DispatchStop('three_response_pending',{'cursor':b.cursor})
                    if (jadefire_priority_caster(o) and b.state['self'].get('in_combat') is False
                            and not jadefire_caster_pull_health(b.state)):
                        raise DispatchStop('caster_pull_health_below_minimum',{'cursor':b.cursor})
                    disp_floor=fight_health_floor
                    if active_post_kill_handoff:
                        s_d=b.state or {}
                        me_d=s_d.get('self') or {}
                        tgt_d=next((v for v in s_d.get('visible_objects',()) if v.get('guid')==o['guid']),None)
                        if tgt_d and int(me_d.get('health') or 0)>int(tgt_d.get('health') or 0)>0:
                            disp_floor=0
                    if disp_floor>0:
                        disp_slow,_=should_stand_and_fight_slowed(
                            b.state,self_guid=self_guid,active_auras=_self_active_auras(b.state),
                            latched=sync_stand_and_fight_latch(b.state),
                        )
                        if disp_slow:
                            disp_floor=0
                    stopped,telemetry=evaluate_dispatch_guard(
                        b.state,o['guid'],params['guid'],b.submitted_position[:3],b.stream_now,
                        deadline,time.monotonic(),contact,escape,anchor,hostile,add_trial,handoff,
                         encounter,incoming_check,melee_neighbors,b.cursor,contact_timing=contact_timing,
                          health_floor=disp_floor,blocker_clearance_fn=isolated_blocker_clear if isolated_blocker else None)
                    first_start_times['dispatch_guard_ms']=round((time.perf_counter()-guard_enter)*1000,3)
                    if stopped is not None:
                        reason,detail=stopped
                        d['attack_stop_reason']=dict(detail,branch=reason)
                        raise DispatchStop(reason,detail)
                    if stale_budget.guid is not None and time.monotonic()>stale_budget.deadline:
                        raise DispatchStop('stale_recheck_budget_exhausted',{'cursor':b.cursor})
                    melee_dispatch_at=time.time()
                    d.setdefault('attack_dispatch',[]).append({'guid':o['guid'],'epoch':melee_dispatch_at,**telemetry})
                return b.rpc(method,params)
            def combat_tick(st,tgt,dist):
                nonlocal stand_and_fight_slowed
                stand_and_fight_slowed=bool(sync_stand_and_fight_latch(st))
                ids=directed_attacker_ids(st,self_guid)
                if jadefire_aggressive_pack() and len(ids)>=4:
                    raise DispatchStop('jadefire_four_attackers',{'cursor':b.cursor,'directed_attackers':sorted(ids)})
                maybe_drink_emergency_potion(st,'combat_tick')
                if not stand_and_fight_slowed:
                    st_slow,st_info=should_stand_and_fight_slowed(st,self_guid=self_guid,active_auras=_self_active_auras(st))
                    if st_slow and (len(ids)>max_simultaneous_attackers() or int((st.get('self') or {}).get('health') or 0)<=fight_health_floor):
                        on_stand_and_fight({**st_info,'trigger':'combat_tick','cursor':b.cursor})
                if combat_rot is not None:
                    if jadefire_aggressive_pack() and len(ids)>=2 and jadefire_pack_units(st,ids,now=b.stream_now()) is not None:
                        count=jadefire_three.burst_melee_count(st,list(b.submitted_position[:3]),tgt,b.stream_now(),self_guid,ids,hostile)
                        return combat_rot.tick_combat(st,tgt,dist,jadefire_melees=count,
                            jadefire_retaliation=bool(triple and triple['mode']=='try_burst'),
                            stand_and_fight=stand_and_fight_slowed)
                    return combat_rot.tick_combat(st,tgt,dist,stand_and_fight=stand_and_fight_slowed)
                return []
            first_start_times={}
            try:
                with b.defer_checkpoint():
                    result,_=fight(fight_rpc,b.drain,o['guid'],here,b.stream_now,budget=38,start_range=5,contact_evidence=contact,escape_path_planned=True,refresh_target=refresh,attacker_check=incoming_check if add_trial else None,on_combat_tick=combat_tick,first_start_times=first_start_times)
            except DispatchStop as exc:result={'outcome':exc.reason,'stop_detail':exc.detail}
            state=b.drain();terminal=proof.observe(state);after=player_progress(state);kills+=int(terminal.terminal=='dead')
            if combat_rot is not None:
                combat_rot.update(state)
                d['warrior_combat']=combat_rot.summary()
            if terminal.terminal=='dead':
                recent_face_rejected_until=0.0
                last_progress=last_kill=time.monotonic()
                resumes_without_kill=0
                step_via_streak.update(key=None,count=0,origins=[])
                if bexp is not None:
                    bexp.note_kill(last_kill)
                rotation_edges.clear()
                failure_streaks.pop(o['guid'],None)
                retry_reasons.pop(o['guid'],None)
                cleared_neighbors=clear_neighbor_blacklists(retry_at,retry_reasons)
                if cleared_neighbors:
                    d.setdefault('neighbor_blacklist_clears',[]).append({'after_kill':o['guid'],'cleared':cleared_neighbors,'epoch':time.time()})
                if spawn_patrol is not None:
                    spawn_patrol.record_encounter(pos,ground_pos=list(b.submitted_position[:3]),now=time.monotonic(),killed=True,guid=o['guid'],entry=o['entry'],level=o['level'])
                    d['spawn_patrol']=spawn_patrol.to_dict()
            finished_unit=time.time()
            unit_row={'guid':o['guid'],'entry':o['entry'],'selection_source':source,'level':o['level'],'before':before,'after':after,'terminal':terminal.terminal,'started_at':start,'finished_at':finished_unit,'duration':finished_unit-start,'result':result['outcome']}
            unit_row['first_start_times']=first_start_times
            if terminal.terminal=='dead' or melee_dispatch_at is not None:
                stale_budget.clear()
            elif P.get('bounded_stale_recheck',P.get('stage_id')=='57_60_winterspring_wintergps') and stale_start(result):
                stale_budget.failed(o['guid'],b.cursor,time.monotonic(),here)
            if bow_started_at is not None:
                unit_row['bow_pull'] = True
                unit_row['melee_dispatch_at'] = melee_dispatch_at
            if result.get('stop_detail'):unit_row['stop_detail']=result['stop_detail']
            if result.get('precondition_detail'):unit_row['precondition_detail']=result['precondition_detail']
            d['units'].append(unit_row);save()
            if not level_in_stage(after['level']):
                d['field_stop']='stop_level_reached';break
            if jadefire_aggressive_pack() and (result['outcome']=='jadefire_four_attackers'
                    or len(directed_attacker_ids(state,self_guid))>=4):
                d['field_stop']='jadefire_four_attackers'
                ids=(result.get('stop_detail') or {}).get('directed_attackers') or sorted(directed_attacker_ids(state,self_guid))
                d.setdefault('jadefire_pack_retreats',[]).append({'cursor':b.cursor,'guids':ids,'origin':list(b.submitted_position[:3])})
                if maybe_resume_via_anchor(d['field_stop']):continue
                break
            if observe_three(state,'melee_exit'):continue
            if (triple_tick(state)=='jadefire_peel_after_one' or result['outcome']=='jadefire_peel_after_one'
                    or (triple and triple['mode']!='burst' and terminal.terminal=='dead' and o['guid'] in triple['ids'])):
                d['field_stop']='jadefire_peel_after_one'
                if maybe_resume_via_anchor(d['field_stop']):
                    triple=None;continue
                break
            if unit_row.get('bow_pull') and terminal.terminal=='dead' and os.environ.get('AGENT_WOW_BOW_SMOKE')=='1':
                break
            if terminal.terminal=='dead' and jadefire_committed_pack(state,now=b.stream_now()):
                b.target=None;continue
            post_latched=sync_stand_and_fight_latch(state)
            post_stand_slow,_=should_stand_and_fight_slowed(state,self_guid=self_guid,active_auras=_self_active_auras(state),latched=post_latched)
            if terminal.recovery_required and not post_kill_low_hp_safe(state,terminal,self_guid=self_guid) and not (post_stand_slow and set(terminal.reasons)<={'actual100'}):
                if not after.get('ghost') and (after.get('health') or 0)>0:
                    d['field_stop']='combat_recovery_retreat'
                    if maybe_resume_via_anchor(d['field_stop']):continue
                break
            if terminal.terminal!='dead':
                action=classify_non_dead_post_fight(
                    state,
                    self_guid=self_guid,
                    progression=bool(P.get('progression')),
                    healthy=healthy_search(state),
                    add_trial=bool(add_trial),
                    engage_on_contact=bool(P.get('engage_on_contact_trial')),
                    encounter_fn=encounter,
                    active_auras=_self_active_auras(state),
                    latched_stand_and_fight=post_latched,
                )
                if action in ('combat_handoff','pre_combat_attacker_handoff'):
                    if result['outcome']=='face_rejected':
                        recent_face_rejected_until=time.monotonic()+float(P.get('cc_wait_budget_seconds',DEFAULT_CC_WAIT_BUDGET_SECONDS))
                        if is_temporary_cc_state(state):
                            time.sleep(.2)
                    d.setdefault('combat_handoffs',[]).append({
                        'guid':o['guid'],
                        'outcome':result['outcome'],
                        'action':action,
                        'attackers':sorted(directed_attacker_ids(state,self_guid)),
                        'health':state['self'].get('health'),
                        'cursor':b.cursor,
                        'epoch':time.time(),
                    })
                    b.target=None;continue
                if action=='combat_recovery_retreat':
                    if not after.get('ghost') and (after.get('health') or 0)>0:
                        d['field_stop']='combat_recovery_retreat'
                        if maybe_resume_via_anchor(d['field_stop']):continue
                    break
                if action=='dispatch_rejection':
                    # A dispatch rejection must not lock the same target again
                    # from the same position on the very next iteration.
                    ttl=failure_cooldown_seconds(result['outcome'],o['guid'],failure_streaks,time.monotonic(),P.get('failure_blacklist_seconds',FAILURE_BLACKLIST_SECONDS),adaptive=bool(P.get('engage_on_contact_trial')),detail=result.get('precondition_detail') or result.get('stop_detail'),transient_range_short_cooldown=bool(P.get('transient_range_short_cooldown',True)))
                    retry_until=note_failure(retry_at,o['guid'],time.monotonic(),ttl)
                    retry_reasons[o['guid']]=result['outcome']
                    rej_detail=result.get('stop_detail') or result.get('precondition_detail') or (result.get('observations')[-1] if result.get('observations') else None)
                    d.setdefault('dispatch_rejections',[]).append({'guid':o['guid'],'cursor':b.cursor,
                        'origin':list(b.submitted_position[:3]),'outcome':result['outcome'],'cooldown_seconds':ttl,'retry_until':retry_until,'detail':rej_detail})
                    save()
                    b.target=None
                    continue
                break
            if state['self']['in_combat'] is not False:
                if (add_trial or P.get('engage_on_contact_trial')):
                    can_handoff, low_hp_handoff = should_handoff_post_kill_attacker(
                        state, self_guid=self_guid, encounter_fn=encounter, base_floor=combat_floor(),
                        active_auras=_self_active_auras(state),
                        latched_stand_and_fight=post_latched,
                    )
                    if can_handoff:
                        post_kill_low_hp_handoff = bool(low_hp_handoff)
                        b.target=None;continue
                if not after.get('ghost') and (after.get('health') or 0)>0:
                    d['field_stop']='combat_recovery_retreat'
                    if maybe_resume_via_anchor(d['field_stop']):continue
                break
            if auto_loot_enabled and not loot_bags_full and not stop_requested['reason']:
                loot_stats['attempts']+=1
                lres=loot_corpse_safe(b,o['guid'],self_guid=self_guid)
                if lres['status']=='empty_corpse':
                    loot_stats['empty_corpses']+=1
                elif lres['status']=='interrupted_combat':
                    loot_stats['interrupted']+=1
                elif lres.get('bags_full'):
                    loot_bags_full=True
                    loot_stats['bags_full']=True
                    d.setdefault('loot_events',[]).append(lres)
                if lres.get('items_taken'):
                    loot_stats['looted_corpses']+=1
                    for it in lres['items_taken']:
                        cnt=int(it.get('count') or 1)
                        ek=str(it['entry'])
                        loot_stats['items_taken']+=cnt
                        loot_stats['by_entry'][ek]=loot_stats['by_entry'].get(ek,0)+cnt
                    d.setdefault('loot_events',[]).append(lres)
                d['loot_summary']=dict(loot_stats)
            postkill_exiting=(kills>=P['max_kills'] or time.monotonic()>=deadline or bool(stop_requested['reason']))
            post_state=b.drain() if postkill_exiting else (b.state or {})
            post_me=post_state.get('self') or {}
            post_hp_ok=(
                post_me.get('in_combat') is False
                and not directed_attacker_ids(post_state,self_guid)
                and (post_me.get('max_health') or 0)>0
                and (post_me.get('health') or 0)>=post_me['max_health']*search_move_hp_ratio()
            )
            if postkill_exiting and post_hp_ok:
                if stop_requested['reason']:
                    d['field_stop']=stop_requested['reason']
                break
            rec_limit=(
                min(deadline+REFRESH_DEADLINE_GRACE_SECONDS,time.monotonic()+20)
                if postkill_exiting
                else min(deadline,time.monotonic()+(75 if three_trial is not None else 45))
            )
            start=time.time()
            rec_status,rec_detail=wait_recovery(rec_limit,target_ratio=1.0 if three_trial is not None else search_hp_ratio(),allow_incoming=bool(P.get('engage_on_contact_trial') or add_trial),allow_outside_bounds=not inside(b.submitted_position[:3]),allow_walk_regen=True)
            d['waits'].append({'purpose':'same-position postkill recovery','seconds':time.time()-start,'full_health':rec_status=='ready','status':rec_status,'detail':rec_detail});save()
            if rec_status=='incoming_engage':
                recovery_incoming_handoff=True
                if P.get('progression'):attempted.clear();attempted_connectors.clear();completed_edges.clear()
                b.target=None;continue
            if rec_status!='ready':
                if rec_status=='incoming_retreat':
                    d['field_stop']='recovery_incoming_hp_disadvantage'
                    if maybe_resume_via_anchor(d['field_stop']):continue
                elif rec_status=='stop_requested':d['field_stop']=stop_requested['reason']
                break
            if kills>=P['max_kills'] or time.monotonic()>=deadline or stop_requested['reason']:
                if stop_requested['reason']:
                    d['field_stop']=stop_requested['reason']
                break
            if (P.get('auto_town_service') and P.get('town_service')
                    and not P.get('return_only') and not P.get('survey_only')
                    and consumables_cfg.get('enabled') and consumables_catalog):
                st_food=b.drain()
                coinage_now=read_coinage(st_food,self_guid)
                min_res_copper=int((consumables_cfg.get('resupply') or {}).get('min_copper_reserve',50000))
                has_funds_now=(coinage_now is None) or (coinage_now>=min_res_copper)
                need_food_ret,food_ret_det=needs_field_consumables_return(
                    st_food,self_guid,consumables_cfg,consumables_catalog,
                    initial_food_count=initial_food_count,kills=kills,has_funds=has_funds_now,
                )
                if need_food_ret:
                    d['field_stop']='consumables_exhausted'
                    d['consumables_exhausted_detail']=food_ret_det
                    save()
                    break
            if loot_bags_full:
                st_bag=b.drain()
                need_bag_ret,bag_ret_det=should_trigger_bag_full_economy_return(
                    P,
                    bags_full=loot_bags_full,
                    state=st_bag,
                    self_guid=self_guid,
                    stop_requested_reason=stop_requested['reason'],
                )
                if need_bag_ret:
                    d['field_stop']='bag_full_economy_return'
                    d['bag_full_return_detail']=bag_ret_det
                    save()
                    break
            if not inside(b.submitted_position[:3]):
                return_to_bounds_if_needed()
            if escape:
                st_post=b.drain()
                here_post=list(b.submitted_position[:3])
                if healthy_search(st_post) and escape_geometry_metrics(escape['points'],here_post,anchor)['needs_straightening']:
                    refresh_escape_shortcut(st_post,here_post,force=False)
            if P.get('progression'):attempted.clear();attempted_connectors.clear();completed_edges.clear()
            # Resume on the same ring only if an actual matching node exists;
            # otherwise use a bounded observed in-rectangle surface connector.
            b.target=None
        d['field_end']=time.time();d['kills']=kills
        if spawn_patrol is not None:
            d['spawn_patrol']=spawn_patrol.to_dict()
            if P.get('spawn_memory_file') and three_trial is None:
                mem_path=Path(P['spawn_memory_file'])
                mem_path.parent.mkdir(parents=True,exist_ok=True)
                mem_path.write_text(json.dumps(d['spawn_patrol'],indent=2),encoding='utf-8')
    except Exception as e:
        d['error']=repr(e);save(force=True)
    finally:
        try:
            try:
                if not d.get('settled_at'):
                    safe_target=escape['safe_anchor'] if escape else anchor
                    need_retreat=bool(
                        b.submitted_position
                        and math.dist(b.submitted_position[:3],safe_target[:3])>.2
                    )
                    if not need_retreat and escape and not P.get('return_only') and resolve_guard_retreat_tail(P)[0]:
                        st_fin=b.drain();me_fin=st_fin.get('self') or {}
                        if (not me_fin.get('ghost') and (me_fin.get('health') or 0)>0
                                and (me_fin.get('in_combat') is not False or active_attackers(st_fin,self_guid))):
                            need_retreat=True
                    if need_retreat:retreat()
                    if not escape or math.dist(b.submitted_position,escape['safe_anchor'])>=.2:
                        raise RuntimeError('return_anchor_not_reached')
                    if not readiness(time.monotonic()+90):
                        raise RuntimeError('return_anchor_readiness_unconfirmed')
                    if (P.get('auto_town_service') and P.get('town_service')
                            and not P.get('return_only') and not P.get('survey_only')
                            and not d.get('error') and not stop_requested['reason']):
                        gray_prices=load_gray_prices(P.get('gray_price_file'))
                        white_trash_prices=load_white_trash_prices(P.get('white_vendor_trash_file')) if P.get('white_vendor_trash_file') else None
                        svc_res=run_town_service(
                            b,P['town_service'],
                            self_guid=self_guid,anchor=anchor,gray_prices=gray_prices,
                            white_trash_prices=white_trash_prices,
                            consumables_cfg=consumables_cfg,
                            consumables_catalog=consumables_catalog,
                            assess_path_fn=assess_path,
                            record_move_fn=d['moves'].append,
                            checkpoint_fn=save,
                            force_resupply=(d.get('field_stop')=='consumables_exhausted'),
                            arrow_target=400 if bow_pull and arrow_count(b.state, self_guid) < 100 else 0,
                            bags_full=loot_bags_full,
                            run_id=RUN,
                        )
                        d['town_service']=svc_res
                        save(force=True)
                        if math.dist(b.submitted_position,escape['safe_anchor'])>=.2 or not readiness(time.monotonic()+90):
                            raise RuntimeError('post_service_anchor_readiness_unconfirmed')
                    safe65_events=[]
                    confirm_anchor_safe65(
                        b.drain,
                        self_guid=self_guid,
                        level_check=level_at_or_in_stage,
                        duration_seconds=65.0,
                        poll_interval=2.0,
                        settle_budget_seconds=90.0,
                        events_out=safe65_events,
                    )
                    if safe65_events:
                        d['safe65_settle_events']=safe65_events
                    if bow_pull:
                        d['ammo_return']={'entry':b.state['self'].get('ammo_id'),'count':arrow_count(b.state,self_guid)}
                    d['safe65']=True;d['final']=player_progress(b.state)
            except Exception as e:d['return_error']=repr(e)
            finish_session(b,report=d,hold_ownership=True,checkpoint=save,finish_budget_seconds=0);d['finished']=time.time();save(force=True)
            try:
                record_trial_report(d,stage_id=P.get('stage_id'),char_guid=self_guid)
            except Exception as exc:
                d['ledger_error']=repr(exc);save(force=True)
        finally:
            try:
                b._nav.close()
            except Exception:
                pass
            try:
                if surface_solver is not None:
                    surface_solver.surface.close()
            except Exception:
                pass
            restore_signal_handlers(prev_signals)
if __name__=='__main__':main()
