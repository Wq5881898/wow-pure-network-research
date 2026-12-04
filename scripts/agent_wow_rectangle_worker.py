"""Reusable bounded rectangle grinding/patrol worker over the local realm."""
import fcntl, hashlib, json, math, os, signal, sys, time
from pathlib import Path
if 'scripts' not in sys.path:
    sys.path.insert(0, 'scripts')
import agent_wow_session as session
from agent_wow_run_artifacts import validate_run_artifacts
from agent_wow_escape_control import _chunks,_chunk_ok
from agent_wow_exit_recovery import finish_session
from agent_wow_combat_control import fight,estimated_position
from agent_wow_attackers import active_attackers, bounded_encounter, directed_attacker_ids
from agent_wow_danger_ledger import apply_danger
from agent_wow_cycle_boundary import FAILED_TARGETS
from agent_wow_scene_hold import held
from agent_wow_observed_nav import NavCandidateUnavailable,ObservedNav,PlanningYield
from agent_wow_stage_cache import staged_build
from agent_wow_combat_outcome import CombatOutcome
from agent_wow_rectangle_return import return_chunks, saved_return_suffix
from agent_wow_rectangle_surface import ProjectionFailures, surface_prefix
from agent_wow_accepted_escape import bind_reverse,accepted_prefix
from agent_wow_direct_escape import build,xyz,shape,surface
from agent_wow_field_guard import assess
from efficiency_session import player_progress
from agent_wow_neighbor_policy import REVIEWED_NEUTRAL_BEASTS, evaluate
from agent_wow_surface_plan import hostile_entries_from_rows, load_world_rows
from agent_wow_run_ledger import record_trial_report
from agent_wow_target_loop import (
    FAILURE_BLACKLIST_SECONDS, POSTKILL_DWELL_SECONDS, active_objective_counts, choose_from_scan,
    note_failure, occupied, patrol_objective_scores)
from agent_wow_spawn_patrol import SpawnPatrolMemory, generate_frontier_grid
from agent_wow_town_service import load_gray_prices, load_white_trash_prices, loot_corpse_safe, run_town_service
from agent_wow_consumables import ConsumablesController, load_consumables_catalog, resolve_consumables_config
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

def target_engage_min_ratio(player_level, target_level, spec=None):
    cfg=P if spec is None else spec
    if 'pre_pull_hp_ratio' in cfg and cfg['pre_pull_hp_ratio'] is not None:
        return max(0.0, min(1.0, float(cfg['pre_pull_hp_ratio'])))
    return search_hp_ratio(cfg)

DEFAULT_MAX_TARGET_LEVEL_DELTA = 1
DEFAULT_MAX_DEFEND_LEVEL_DELTA = 2
DEFAULT_MAX_SIMULTANEOUS_ATTACKERS = 2
DEFAULT_MULTI_ATTACKER_ENGAGE_MIN_RATIO = 0.65
DEFAULT_SINGLE_ATTACKER_ENGAGE_RATIOS = {
    '<=-2': 0.45,
    '-1': 0.50,
    '0': 0.55,
    '1': 0.60,
    '2': 0.65,
}

def max_target_level_delta(spec=None):
    cfg=P if spec is None else spec
    return int(cfg.get('max_target_level_delta', DEFAULT_MAX_TARGET_LEVEL_DELTA))

def max_defend_level_delta(spec=None):
    cfg=P if spec is None else spec
    return int(cfg.get('max_defend_level_delta', DEFAULT_MAX_DEFEND_LEVEL_DELTA))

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
        prev_count,prev_ts=streaks.get(guid,(0,-1e9))
        count=prev_count+1 if now-prev_ts<=30 else 1
        streaks[guid]=(count,now)
        return 2.0 if count==1 else 5.0 if count==2 else 20.0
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
            o.get('entry') not in P.get('entries', (3248, 4127))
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
            o.get('entry') not in P.get('entries', (3248, 4127))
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
    s_seg, s_tot = move_chunk_caps('search', P)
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
        assess_tgt = unit if (is_hostile and int(unit.get('level') or 99) <= self_lv) else None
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

def trim_path_to_radius(ps, dest, radius):
    """Trim a surface path once it enters `radius` of `dest`, preserving forward progress."""
    if not ps or radius<=0:
        return ps
    trimmed=[]
    for p in ps:
        trimmed.append(p)
        if math.hypot(p['x']-dest[0],p['y']-dest[1])<=radius and len(trimmed)>=2:
            if math.hypot(trimmed[-1]['x']-trimmed[0]['x'],trimmed[-1]['y']-trimmed[0]['y'])>=1.0:
                return trimmed
    return ps

def candidate_identity(o, *, defending=False, player_level=None):
    lo,hi=P.get('level_band',(16,18))
    cur_lv=P.get('start_level',18) if player_level is None else player_level
    hunt_delta=max_target_level_delta()
    defend_delta=max_defend_level_delta()
    if defending:
        lv=o.get('level',99)
        return (o.get('rank',0)==0 and 1<=lv<=cur_lv+defend_delta
                and o.get('health',0)>0 and o.get('guid') not in FAILED_TARGETS and not held(o,route))
    if P.get('skip_gray_mobs') and is_gray_mob(o.get('level',0),cur_lv):
        return False
    if o.get('level',99) > min(hi, cur_lv + hunt_delta):
        return False
    return (o['entry'] in P.get('entries',(3248,4127)) and o.get('rank',0)==0 and lo<=o['level']<=hi
            and o['health']>0 and o['guid'] not in FAILED_TARGETS and not held(o,route))

def allowed(o,pos,here,*,defending=False,player_level=None,allow_outside_here=False):
    band=P.get('target_band')
    radius=float(P.get('attack_radius',30))
    limit=max(radius,30.0) if defending else radius
    here_ok = True if allow_outside_here else inside(here)
    if not (candidate_identity(o,defending=defending,player_level=player_level) and here_ok and math.dist(here,pos)<=limit):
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
APPROACH_CONTACT_CHUNK_YARDS = 10
LEGACY_CHUNK_YARDS = 7


def move_chunk_caps(phase, spec=None):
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
    if phase == 'search':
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
        if math.dist(actual, xyz(chunk[-1])) > 0.15:
            raise RuntimeError('partial guard refuge endpoint; retain owner')
        here = actual
    if math.dist(here, refuge_end) <= 0.2:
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
            if math.dist(actual, xyz(chunk[-1])) > 0.15:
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


def effective_combat_floor(state, base_floor, self_guid=None):
    """Raise the combat retreat HP floor when facing 2+ simultaneous attackers."""
    guid = str(self_guid or current_char_guid())
    attackers = directed_attacker_ids(state, guid)
    if len(attackers) < 2:
        return int(base_floor), False
    max_hp = int(((state or {}).get('self') or {}).get('max_health') or 0)
    ratio = multi_attacker_floor_ratio()
    raised = max(int(base_floor), int(round(max_hp * ratio))) if max_hp > 0 else int(base_floor)
    return raised, True

def scan_candidates(state, here, now, excluded, retry_at, clock):
    view=[]
    self_guid=current_char_guid()
    cur_lv=(state.get('self') or {}).get('level')
    for o in state['visible_objects']:
        if o.get('entry') not in P.get('entries',(3248,4127)) or not o.get('movement') or occupied(o,self_guid) or o['guid'] in excluded or clock<retry_at.get(o['guid'],0):continue
        pos,source=estimated_position(o,now)
        distance=math.dist(pos,here)
        if distance<=P.get('preferred_scan_radius',30) and allowed(o,pos,here,player_level=cur_lv):view.append((distance,o,pos,source))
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
        if o.get('entry') not in P.get('entries',(3248,4127)) or not candidate_identity(o, player_level=cur_lv):continue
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
    return returns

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


def escape_shortcut_targets(actual, anchor, route_back, reviewed_returns=None, current_escape=None, *, max_direct_yards=450.0):
    """Build prioritized, deduplicated targets for straightening an escape route to anchor."""
    act = xyz(actual)
    anc = xyz(anchor)
    raw = []
    d_anc = math.dist(act, anc)
    if 2.0 < d_anc <= max_direct_yards:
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
        for frac in (0.0, 0.2, 0.4, 0.6, 0.8):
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
            raw.append({
                'node': node,
                'tail': cur_pts[idx + 1:],
                'est_len': math.dist(act, node) + rem_cur[idx],
                'source': f'escape_bypass_{int(frac * 100)}',
            })

    raw.sort(key=lambda item: item['est_len'] - (5.0 if item['source'] == 'direct_anchor' else 0.0))
    dedup = []
    for item in raw:
        if any(math.dist(item['node'], prev['node']) <= 12.0 for prev in dedup):
            continue
        dedup.append(item)
    return dedup


def _densify_nav_connector(backend, start, destination, raw):
    samples = (raw or {}).get('surface_samples')
    st = xyz(start)
    dst = xyz(destination)
    if not samples or math.dist(samples[0], st) > 1.0 or math.dist(samples[-1], dst) > 1.0:
        raise RuntimeError('endpoint projection >1')
    densify_fn = getattr(backend, '_densify', session.PureNetworkBackend._densify)
    path = [dict(zip(('x', 'y', 'z'), st))] + densify_fn(
        dict(raw, waypoints=samples), st, slope_tolerance=0.7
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
            1 if m['crooked'] else 0,
            new_adds,
            1 if runs_into_attacker else 0,
            round(m['max_away_yards'], 1),
            round(m['length'], 1),
        )
    else:
        score = (
            high_adds,
            new_adds,
            1 if m['crooked'] else 0,
            round(m['max_away_yards'], 1),
            round(m['length'], 1),
        )
    detail = {
        **m,
        'high_level_adds': high_adds,
        'new_hostile_adds': new_adds,
        'runs_into_attacker': runs_into_attacker,
    }
    return score, detail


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
):
    """Replace a crooked or bloated escape trail with a straight corridor-validated Detour route."""
    if not escape or not escape.get('points'):
        return escape, None
    act = xyz(actual)
    anc = xyz(anchor)
    if math.dist(act, anc) <= 15.0:
        return escape, None
    nav = getattr(backend, '_nav', None)
    if nav is None:
        return escape, None
    fast_nav = emergency if use_emergency_nav is None else bool(use_emergency_nav)

    t0 = clock()
    base_score, base_detail = score_escape_candidate(
        escape['points'], act, anc, state, hostile, self_guid, now, emergency=emergency
    )
    targets = escape_shortcut_targets(act, anc, route_back, reviewed_returns, escape)
    if not targets:
        return escape, None

    best_score = base_score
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

    for item in targets[:max_targets]:
        rem = wall_budget - (clock() - t0)
        if rem <= 0.05:
            break
        node = item['node']
        tail = item['tail']
        conn = None
        queries_tried += 1
        try:
            raw = _run_nav(act, node, rem)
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
            if ('surface walk left planned corridor' in str(exc)
                    and math.dist(act, node) >= 60.0
                    and (wall_budget - (clock() - t0)) >= 0.18):
                mid_hint = [(act[i] + node[i]) / 2.0 for i in range(3)]
                try:
                    mid = _run_ground(mid_hint, wall_budget - (clock() - t0))
                    if mid is not None:
                        r1 = _run_nav(act, mid, wall_budget - (clock() - t0))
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
        if not in_escape_corridor(cand, bounds, route_back):
            continue

        cand_score, cand_detail = score_escape_candidate(
            cand, act, anc, state, hostile, self_guid, now, emergency=emergency
        )
        if cand_score < best_score:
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

    if best_cand is None:
        return escape, None
    # Avoid negligible churn when both routes are already clean and straight.
    if (not emergency
            and not base_detail['crooked'] and not best_detail['crooked']
            and base_detail['high_level_adds'] == best_detail['high_level_adds']
            and base_detail['new_hostile_adds'] == best_detail['new_hostile_adds']
            and best_detail['length'] > base_detail['length'] - 15.0):
        return escape, None

    src_prefix = 'emergency_' if emergency else 'straight_'
    src = src_prefix + best_target['source']
    rebound = {
        **escape,
        'origin': act,
        'points': best_cand,
        'safe_anchor': anc,
        'source': src,
    }
    info = {
        'mode': 'emergency' if emergency else 'proactive',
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
    'recovery_incoming_hp_disadvantage',
    'incoming encounter not eligible for continued combat',
    'unsafe hold',
    'combat_recovery_retreat',
})
DEFAULT_MAX_SESSION_RESUMES=3
DEFAULT_MIN_RESUME_REMAINING_SECONDS=180.0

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
):
    if not enabled:
        return False,'disabled'
    if stop_requested_reason:
        return False,'stop_requested'
    if field_stop not in IN_SESSION_RESUMABLE_STOPS:
        return False,'stop_not_resumable'
    if int(kills)>=int(max_kills):
        return False,'max_kills_reached'
    if int(kills)<=int(last_resume_kills) and not (allow_zero_kill_first_resume and int(resumes_done)==0):
        return False,'no_kill_since_last_resume'
    if int(resumes_done)>=int(max_resumes):
        return False,'max_resumes_reached'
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
):
    """When outside `bounds`, Detour-navigate back to the nearest safe in-bounds point keeping escape bound."""
    start_pos = list(here[:3])
    if inside_fn(start_pos):
        return True, {'status': 'already_inside', 'actual': start_pos}
    cands = []
    for margin in (2.0, 5.0, 0.5):
        pt = nearest_point_in_bounds(start_pos, rects, margin=margin)
        if pt is not None and all(math.dist(pt, c) > 0.5 for c in cands):
            cands.append(pt)
    if escape and escape.get('points'):
        in_esc = [xyz(p) for p in escape['points'] if inside_fn(xyz(p))]
        if in_esc:
            near_esc = min(in_esc, key=lambda p: math.dist(start_pos, p))
            if all(math.dist(near_esc, c) > 0.5 for c in cands):
                cands.append(near_esc)
    for pt in extra_candidates or ():
        p3 = list(pt[:3])
        if inside_fn(p3) and all(math.dist(p3, c) > 0.5 for c in cands):
            cands.append(p3)
    if goal is not None:
        g3 = list(goal[:3])
        if inside_fn(g3) and all(math.dist(g3, c) > 0.5 for c in cands):
            cands.append(g3)
    attempts = []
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
                return False, {'status': 'partial_return_to_bounds', 'origin': start_pos, 'target': dest, 'actual': actual, 'attempts': attempts}
        elif fallback_pass is None and assess_path_fn(st, start_pos, ps, None, allow_pass_fightable=True):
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
            return False, {'status': 'move_stopped_pass_through', 'origin': start_pos, 'target': dest, 'actual': actual, 'moved': moved, 'attempts': attempts}
    return False, {'status': 'no_safe_return_path', 'origin': start_pos, 'attempts': attempts}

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

def is_field_leash_safe(state, here, *, self_guid, hostile, now_ms, max_level_delta=None, max_defend_delta=None):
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
        max_level_delta=hunt_d, max_defend_level_delta=def_d, allow_pass_fightable=False,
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
    fallback_anchor_resume_fn=None,
    record_move_fn=None,
    max_level_delta=None,
    max_defend_delta=None,
    target_hp_ratio=0.75,
    leash_confirm_seconds=1.0,
    leash_confirm_polls=2,
    min_post_recovery_seconds=60.0,
    max_re_retreats=3,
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

    cur_state = drain_fn()
    me = (cur_state or {}).get('self') or {}
    if (me.get('health') or 0) <= 0 or me.get('ghost'):
        raise RuntimeError('corpse recovery required')
    if hamstring_before_fn is not None and should_cast_pre_retreat_hamstring(
        get_pos()[:3], anchor[:3], in_combat=me.get('in_combat') is True
    ):
        hamstring_before_fn(cur_state)
        cur_state = drain_fn()
    rpc_fn('bridge.stop_attack', {})

    require_step = (reason == 'unsafe hold')
    for _attempt in range(max(0, int(max_re_retreats)) + 1):
        t_ret = clock()
        attempt_start_chunks = rec['chunks_retreated']
        escape = get_escape()
        max_steps = max(len((escape or {}).get('points') or ()) + 20, 200)
        for _ in range(max_steps):
            if stop_requested.get('reason'):
                rec['retreat_seconds'] = round(rec['retreat_seconds'] + max(0.0, clock() - t_ret), 2)
                return finish('aborted_stop_requested', stop_reason=stop_requested['reason'])
            here = list(get_pos()[:3])
            if math.dist(here, anchor[:3]) <= 0.2:
                rec['reached_anchor'] = True
                break
            if not (require_step and rec['chunks_retreated'] == attempt_start_chunks):
                ok_now, _why = is_field_leash_safe(
                    cur_state, here, self_guid=self_guid, hostile=hostile, now_ms=stream_now_fn(),
                    max_level_delta=max_level_delta, max_defend_delta=max_defend_delta,
                )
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
                        ok_again, _why2 = is_field_leash_safe(
                            cur_state, here, self_guid=self_guid, hostile=hostile, now_ms=stream_now_fn(),
                            max_level_delta=max_level_delta, max_defend_delta=max_defend_delta,
                        )
                        if not ok_again:
                            ok_now = False
                            break
                        c_polls += 1
                    if ok_now:
                        rec['leashed_in_field'] = True
                        rec['leash_position'] = list(here)
                        break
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
            if math.dist(actual, xyz(chunk[-1])) > 0.1:
                raise RuntimeError('partial field leash recovery endpoint; retain owner')
            suffix = [p for tail in chunks[1:] for p in tail]
            new_escape = dict(escape, origin=actual, points=points([actual]) + suffix)
            set_escape(new_escape)
            rec['chunks_retreated'] += 1
            rec['distance_retreated'] = round(rec['distance_retreated'] + math.dist(here, actual), 2)
            if record_move_fn is not None:
                record_move_fn('field_leash_retreat', here, chunk, actual)
            cur_state = drain_fn()
            me_s = (cur_state or {}).get('self') or {}
            if (me_s.get('health') or 0) <= 0 or me_s.get('ghost'):
                raise RuntimeError('corpse recovery required')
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
        if rec_status == 'incoming_engage':
            return finish('resumed_incoming_engage', actual=list(get_pos()[:3]), recovery_detail=rec_detail)
        if rec_status == 'incoming_retreat':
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
            t_retb = clock()
            ok_bounds, bounds_rec = return_to_bounds_fn()
            rec['return_to_bounds_seconds'] = round(rec['return_to_bounds_seconds'] + max(0.0, clock() - t_retb), 2)
            rec['return_to_bounds'] = bounds_rec
            if not ok_bounds:
                st_b = drain_fn()
                me_b = (st_b or {}).get('self') or {}
                if me_b.get('in_combat') is not False or directed_attacker_ids(st_b, self_guid):
                    rec['re_retreats'] += 1
                    rec['leashed_in_field'] = False
                    require_step = False
                    cur_state = st_b
                    rpc_fn('bridge.stop_attack', {})
                    continue
                return _fallback_to_anchor('aborted_return_to_bounds')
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
    if not (inside_fn(here) and math.dist(here,goal[:3])<=0.15):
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

def evaluate_recovery_incoming(state, here, escape, health_floor, encounter_fn, now_ms, *, allow_outside_bounds=False):
    self_guid=current_char_guid()
    me=state['self']; ids=directed_attacker_ids(state,self_guid)
    poll=state.get('transport_poll') or {}
    here_ok = True if allow_outside_bounds else inside(here)
    if (not level_in_stage(me.get('level',0)) or me.get('ghost') or me.get('health',0)<=health_floor
        or state.get('errors') or not poll.get('caught_up') or not here_ok
        or not escape or math.dist(escape['origin'],here[:3])>.15):
        return 'retreat',{'reason':'unsafe_recovery_state','self_hp':me.get('health'),'health_floor':health_floor}
    if not ids:
        return 'pending',{'reason':'combat_without_directed_attacker','self_hp':me.get('health'),'in_combat':me.get('in_combat')}
    attackers=active_attackers(state,self_guid)
    if len(attackers)!=len(ids):
        return 'retreat',{'reason':'unknown_attacker_health','self_hp':me.get('health'),'directed_ids':sorted(ids),'resolved_ids':sorted(u['guid'] for u in attackers)}
    if not encounter_fn(state,None):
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
    if self_hp>enemy_hp:
        return 'engage',{**detail,'reason':'self_hp_above_enemy'}
    if len(attackers)==1:
        atk_lv=int(attackers[0].get('level',player_lv))
        min_ratio=single_attacker_engage_min_ratio(player_lv,atk_lv)
        if min_ratio is not None and self_hp>=min_ratio*max_hp:
            reason='healthy_single_lower_level_attacker' if atk_lv<=player_lv-2 else 'healthy_single_near_level_attacker'
            return 'engage',{**detail,'reason':reason,'min_ratio':min_ratio}
    elif 2<=len(attackers)<=max_simultaneous_attackers():
        max_atk_lv=max(int(u.get('level',player_lv)) for u in attackers)
        any_elite=any(int(u.get('rank') or 0)>0 for u in attackers)
        multi_ratio=multi_attacker_engage_min_ratio()
        if not any_elite and max_atk_lv<=player_lv+max_defend_level_delta() and self_hp>=multi_ratio*max_hp:
            reason='healthy_two_ordinary_attackers' if len(attackers)==2 else 'healthy_multi_ordinary_attackers'
            return 'engage',{**detail,'reason':reason,'min_ratio':multi_ratio}
    return 'retreat',{**detail,'reason':'self_hp_not_above_enemy'}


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
    if me['health']<=combat_floor() or me['health']<min_ratio*me['max_health']:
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

def bounded_contact(attempt,record,retries):
    """Each attempt consumes fresh state; only explicit safe misses retry."""
    for index in range(retries+1):
        result=attempt(index)
        record.append(dict(result,attempt=index))
        if result['branch']!='retry_contact':return result
    return dict(result,branch='reapproach_limit')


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


def evaluate_refresh_guard(state, target_guid, proof_state, stream_now_ms, deadline, mono_now, health_floor, progression, encounter_fn, cursor, *, on_commit=None, execute_hp=DEFAULT_EXECUTE_HP, execute_ratio=DEFAULT_EXECUTE_RATIO, deadline_grace_seconds=REFRESH_DEADLINE_GRACE_SECONDS):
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
    if multi_attackers:
        att_ids = directed_attacker_ids(state, self_guid)
        units_by_guid = {o['guid']: o for o in state.get('visible_objects', [])}
        att_objs = [units_by_guid.get(g) or {} for g in att_ids]
        max_att_lv = max((int(u.get('level') or 0) for u in att_objs), default=0)
        any_elite = any(int(u.get('rank') or 0) > 0 for u in att_objs)
        t_hp = living_target.get('health') or 0
        t_max = living_target.get('max_health') or 0
        # Stand and fight up to `max_simultaneous_attackers` ordinary fightable mobs
        # (lv <= self+max_defend_level_delta, rank 0) down to eff_floor; only early-abort
        # when exceeding max_attackers, encountering elites, or exceeding defend level delta.
        overwhelming = len(att_ids) > max_att or any_elite or max_att_lv > self_lv + defend_delta
        if overwhelming and t_max > 0 and t_hp > t_max * MULTI_ATTACKER_ABORT_TARGET_RATIO:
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
    if proof_state.recovery_required:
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
        if not encounter_fn(state, target_guid):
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
    if me['health'] <= combat_floor():
        return ('dispatch_low_health', {**base_meta, 'health': me.get('health'), 'max_health': me.get('max_health')}), None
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
):
    """Decide next action when a fight ends with terminal != 'dead'.

    Never fall through to bare segment exit ('stop') while an active attacker
    is already targeting the character (even if in_combat is still False for the
    first 100ms before the mob swings). Either hand off directly into combat if
    the encounter is eligible, or trigger combat_recovery_retreat (which uses
    in-field leash when enabled) instead of blindly running back to camp.
    """
    me = (state or {}).get('self') or {}
    in_combat = me.get('in_combat')
    directed = directed_attacker_ids(state, self_guid)
    live_attackers = active_attackers(state, self_guid)
    if in_combat is not False:
        if (add_trial or engage_on_contact) and directed and encounter_fn(state, None):
            return 'combat_handoff'
        return 'combat_recovery_retreat'
    if live_attackers or directed:
        if (add_trial or engage_on_contact) and encounter_fn(state, None):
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
    stop_requested={'reason':None,'count':0,'epoch':None}
    prev_signals=install_graceful_stop_handlers(stop_requested)
    lock=(C/'level15_chain.lock').open('a+');fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    manifest=validate_run_artifacts(Path('.'),RUN,Path(__file__).read_text(),[f'.cache/{RUN}_owner.json',f'.cache/{RUN}_frozen.json',f'.cache/{RUN}_console.log'])
    bridge=Path(os.environ.get('AGENT_WOW_BRIDGE_DIR','/home/wowlab/wow-research/spellcapture18-session2'))
    resident_nav=Path(os.environ.get('AGENT_WOW_RESIDENT_NAV',str(C/'region_nav_resident')))
    fallback_nav=Path(os.environ.get('AGENT_WOW_NAV',str(C/'region_nav_review_candidate')))
    use_resident_nav=resident_nav.is_file() and not P.get('disable_resident_nav')
    nav_bin=(resident_nav if use_resident_nav else fallback_nav).resolve()
    danger_path=Path(P['danger_ledger']) if P.get('danger_ledger') else (C/'level18_danger_ledger.json')
    world_rows=load_world_rows(P.get('world_rows_file'))
    files=[Path(__file__),PLAN,nav_bin,danger_path,*Path('scripts').glob('*.py'),Path(os.environ.get('AGENT_WOW_CLI','/home/wowlab/wow-research/agent-wow-cli-local18')),bridge/'config.yaml',*(bridge/'modules/bridge'/name for name in ('module','module.pb','module.yaml'))]
    manifest['hashes']={str(f):hashlib.sha256(f.read_bytes()).hexdigest() for f in files if f.is_file()}
    (C/f'{RUN}_frozen.json').write_text(json.dumps(manifest,indent=2));(C/f'{RUN}_owner.json').write_text(json.dumps({'pid':os.getpid(),'identity':Path('/proc/self/stat').read_text().split()[21],'char_guid':self_guid}))
    log=(C/f'{RUN}_console.log').open('x');os.dup2(log.fileno(),1);os.dup2(log.fileno(),2)
    if danger_path.is_file():
        apply_danger(danger_path)
    rows={r['entry']:r for r in world_rows}
    hostile=hostile_entries_from_rows(world_rows)
    session.NAV=nav_bin;session.ensure_bridge_module=lambda:None
    session.folder=bridge
    b=session.PureNetworkBackend(RUN,self_guid=self_guid,checkpoint_interval_seconds=float(P.get('checkpoint_interval_seconds',5.0)));report=R/f'trial_{RUN}.json'
    combat_rot=WarriorCombat(b,self_guid=self_guid) if P.get('warrior_combat') else None
    consumables_cfg=resolve_consumables_config(P.get('consumables'))
    consumables_catalog=load_consumables_catalog(P.get('consumables_catalog_file')) if consumables_cfg.get('enabled') else {}
    consumables_ctrl=ConsumablesController(
        b,
        self_guid=self_guid,
        config=consumables_cfg,
        catalog=consumables_catalog,
        hostile_entries=hostile,
    ) if consumables_cfg.get('enabled') else None
    static_spawns=(P.get('area_inventory') or {}).get('spawns') or [r for r in world_rows if 'x' in r and r['entry'] in P.get('entries',(3248,4127)) and r.get('rank',0)==0 and inside([r['x'],r['y']])]
    d={'run':RUN,'char_guid':self_guid,'stage_id':P.get('stage_id'),'started':time.time(),'area':P['area'],'bounds':P['bounds'],'trial_config':{'char_guid':self_guid,'stage_id':P.get('stage_id'),'start_level':P.get('start_level'),'stop_level':P.get('stop_level'),'engage_on_contact_trial':bool(P.get('engage_on_contact_trial')),'bounded_add_trial':bool(P.get('bounded_add_trial')),'skip_gray_mobs':bool(P.get('skip_gray_mobs')),'dynamic_patrol':bool(P.get('dynamic_patrol')),'warrior_combat':bool(P.get('warrior_combat')),'auto_loot':bool(P.get('auto_loot')),'auto_town_service':bool(P.get('auto_town_service')),'visible_patrol_hint':bool(P.get('visible_patrol_hint',True)),'patrol_heading_inertia':bool(P.get('patrol_heading_inertia',True)),'transient_range_short_cooldown':bool(P.get('transient_range_short_cooldown',True)),'in_session_resume':in_session_resume_enabled(P),'field_leash_resume':field_leash_resume_enabled(P),'max_session_resumes':int(P.get('max_session_resumes',DEFAULT_MAX_SESSION_RESUMES)),'max_target_level_delta':max_target_level_delta(P),'max_defend_level_delta':max_defend_level_delta(P),'max_simultaneous_attackers':max_simultaneous_attackers(P),'multi_attacker_floor_ratio':multi_attacker_floor_ratio(P),'multi_attacker_engage_min_ratio':multi_attacker_engage_min_ratio(P),'single_attacker_engage_ratios':single_attacker_engage_ratios(P),'pre_pull_hp_ratio':target_engage_min_ratio(P.get('start_level',18),P.get('start_level',18),P),'checkpoint_interval_seconds':float(P.get('checkpoint_interval_seconds',5.0)),'patrol_min_spots':int(P.get('patrol_min_spots',5)),'spot_radius':float(P.get('spot_radius',20.0)),'attack_radius':float(P.get('attack_radius',30.0)),'resident_nav':bool(use_resident_nav),'search_hp_ratio':search_hp_ratio(),'field_seconds':P.get('field_seconds'),'max_kills':P.get('max_kills'),'plan':str(PLAN),'spawn_memory_file':P.get('spawn_memory_file')},'static_spawns':static_spawns, 'moves':[],'locks':[],'units':[],'nav':[],'waits':[]};escape=None;deadline=None
    auto_loot_enabled=bool(P.get('auto_loot'))
    loot_bags_full=False
    loot_stats={'enabled':auto_loot_enabled,'attempts':0,'looted_corpses':0,'empty_corpses':0,'items_taken':0,'by_entry':{},'bags_full':False,'interrupted':0}
    b._nav=ObservedNav(b,session.NAV,session.MMAPS,d['nav'].append,wall_budget=4,max_queries=3 if use_resident_nav else 2,query_timeout=2.0 if use_resident_nav else 1.6,min_health_ratio=search_hp_ratio(),persistent=use_resident_nav,map_id=int(P.get('map',1)))
    add_trial=P.get('bounded_add_trial',False)
    def encounter(state,guid):
        return (
            bounded_encounter(
                state,self_guid,guid,
                max_level_delta=max_defend_level_delta(),
                max_attackers=max_simultaneous_attackers(),
            )
            if add_trial else not (directed_attacker_ids(state,self_guid)-{guid})
        )
    def incoming_check(state,guid):
        return guid in directed_attacker_ids(state,self_guid) and encounter(state,guid)
    def neighbor_blockers(state,target,here,now,attackers,caught_up):
        records=evaluate(state,target,here,now,rows,attackers,caught_up,max_defend_level_delta=max_defend_level_delta())
        for risk in records:
            if not risk['blocked']:continue
            if add_trial and caught_up:
                if risk['neighbor'] in attackers and encounter(state,target['guid']):continue
                if (risk['entry'] in REVIEWED_NEUTRAL_BEASTS and risk['neighbor'] not in directed_attacker_ids(state,self_guid)
                    and risk['reason']=='reviewed neutral wildlife; current and predicted adjacency'
                    and not risk['source'].startswith('unsupported')):continue
            yield risk
    def save(*_):
        tmp=report.with_suffix('.tmp');tmp.write_text(json.dumps(d,separators=(',',':'),default=str));tmp.replace(report)
    def commit(chunk,reply,actual):
        nonlocal escape
        escape=bind_reverse(escape,accepted_prefix(chunk,escape['origin'],[reply]),actual)
        b._escape_route=b.travel_return_route=escape
    def assess_path(state,here,ps,target=None,*,allow_pass_fightable=False):
        aa={x['guid'] for x in active_attackers(state,self_guid)}
        # Target exception is usable only in a validated contact approach.
        lb=P.get('level_band',(16,18))
        opts={
            'max_level_delta':max_target_level_delta(),
            'max_defend_level_delta':max_defend_level_delta(),
            'allow_pass_fightable':bool(allow_pass_fightable),
        }
        if target and P.get('reviewed_contact'):
            opts.update({'selected_min':lb[0] if P.get('database_targets') else 16,'selected_max':lb[1]})
        risks=[x for x in assess(state,here,ps,target,hostile,b.stream_now(),aa,**opts) if x['blocked']]
        if risks:d['last_path_blockers']=risks
        return not risks
    pending_search=None
    last_search_heading=None
    def move(ps,phase,target=None,edge_id=None,on_search_step=None,hint_target=None,allow_pass_fightable=False):
        nonlocal pending_search,escape,last_search_heading
        here=list(b.submitted_position[:3]);is_field=phase in ('search','approach')
        d.pop('movement_stop',None)
        def stopped(reason,**kw):
            d['movement_stop']={'phase':phase,'origin':here,'reason':reason,'cursor':b.cursor,**kw}
            return False
        if is_field and not field_path(here,ps):raise RuntimeError('field surface outside rectangle')
        if phase=='approach' and P.get('check_approach_chunk_exit') and not P.get('engage_on_contact_trial'):
            if not approach_movement_points(here,ps):return stopped('approach has no displaced point')
        seg_cap,tot_cap=move_chunk_caps(phase,P)
        chunks=list(_chunks(ps,here,max_segment=seg_cap,max_total=tot_cap))
        state=None
        for index,chunk in enumerate(chunks):
            if state is None:
                state=b.drain()
            here=list(b.submitted_position[:3]);me=state['self']
            if me['in_combat'] is not False or active_attackers(state,self_guid) or me['health']<=combat_floor() or me.get('ghost'):return stopped('movement_state_unsafe')
            if stop_requested['reason']:return stopped(stop_requested['reason'])
            if is_field and not healthy_search(state):return stopped('field_state_or_budget')
            live=None
            hint_assess=None
            if target:
                live=next((o for o in state['visible_objects'] if o['guid']==target['guid']),None)
                if not live or occupied(live,self_guid):return stopped('target_became_ineligible')
                ref=estimated_position(live,b.stream_now())[0]
                if not allowed(live,ref,here,player_level=me.get('level')):return stopped('target_became_ineligible')
                if P.get('short_step_approach') and math.dist(here,ref)<=(2.5 if P.get('engage_on_contact_trial') else 5):return True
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
                        d.setdefault('search_yields',[]).append({'origin':here,'cursor':b.cursor,'edge':edge_id,'remaining_chunks':len(chunks)-index,'eligible':[v[1]['guid'] for v in view]})
                        return 'select'
                if hint_live.get('entry') in hostile:
                    if int(hint_live.get('level') or 99)<=int(me.get('level') or 0):
                        if min(math.hypot(p['x']-hint_ref[0],p['y']-hint_ref[1]) for p in chunk)<VISIBLE_PATROL_HINT_HOSTILE_MIN_SAFE:
                            return stopped('hint_chunk_near_hostile')
                        hint_assess=hint_live
            if not _chunk_ok(chunk,here) or not assess_path(state,here,chunk,live if target else hint_assess,allow_pass_fightable=allow_pass_fightable):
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
            reply=b.rpc('bridge.follow_path',params);land=reply.get('result',{}).get('submittedPosition')
            if not land:return stopped('missing_accepted_landing',reply=reply)
            actual=list(land[:3]);b.submitted_position=actual;b.position_context.submitted(land,b.cursor,RUN+str(len(d['moves'])),time.monotonic())
            commit(chunk,reply,actual);d['moves'].append({'phase':phase,'origin':here,'points':chunk,'actual':actual,'run':True,'cursor':b.cursor,'epoch':time.time()})
            matched=min(prepared,key=lambda e:math.dist(e['origin'],actual),default=None)
            if matched and math.dist(matched['origin'],actual)<=.05:
                escape=dict(matched,origin=actual,points=points([actual])+matched['points'][1:]);b._escape_route=b.travel_return_route=escape
            state=b.drain()
            if math.dist(actual,xyz(chunk[-1]))>.15 or (is_field and not inside(actual)):return stopped('partial_or_outside_landing',actual=actual)
            if len(d['moves'])==1 or (P.get('progression') and len(d['moves'])%20==0):save()
            if state['self']['in_combat'] is not False or active_attackers(state,self_guid):
                if phase=='approach' and P.get('reviewed_contact') and target:
                    aa={a['guid'] for a in active_attackers(state,self_guid)}
                    if aa=={target['guid']}:return 'incoming'
                if phase=='approach' and math.dist(actual,xyz(ps[-1]))<=.15:return True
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
                    rest=[p for tail in chunks[index+1:] for p in tail]
                    if rest:pending_search=(actual,points([actual])+rest,edge_id)
                    d.setdefault('search_yields',[]).append({'origin':actual,'cursor':b.cursor,'edge':edge_id,'remaining_chunks':len(chunks)-index-1,'eligible':[v[1]['guid'] for v in view]})
                    return 'select' if rest else 'select_at_end'
        return True
    def retreat():
        nonlocal escape,last_search_heading
        last_search_heading=None
        assert escape and math.dist(b.submitted_position[:3],escape['origin'])<=.15
        def _face_for_hamstring(angle):
            b.rpc('bridge.face',{'angle':float(angle)})
        cur_state=b.drain()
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
        if not P.get('return_only') and math.dist(b.submitted_position[:3],escape['safe_anchor'])>15.0:
            here_now=list(b.submitted_position[:3])
            geom=escape_geometry_metrics(escape['points'],here_now,escape['safe_anchor'])
            if geom['crooked'] or geom['bloated'] or (geom['straight']>=40.0 and geom['length']>geom['straight']*1.22+20.0):
                in_c=cur_state['self'].get('in_combat') is not False or bool(active_attackers(cur_state,self_guid))
                try:
                    rebound,info=straighten_escape(
                        escape=escape,
                        actual=here_now,
                        anchor=escape['safe_anchor'],
                        bounds=active_bounds_rects() or P.get('bounds'),
                        route_back=route.get('back') or [],
                        reviewed_returns=reviewed_node_returns,
                        state=cur_state,
                        hostile=hostile,
                        self_guid=self_guid,
                        now=b.stream_now(),
                        backend=b,
                        emergency=in_c,
                        use_emergency_nav=True,
                        max_targets=5,
                        wall_budget=0.40 if in_c else 0.80,
                        query_timeout=0.22 if in_c else 0.40,
                    )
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
        for _ in range(max_steps):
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
            reply=b.rpc('bridge.follow_path',{'points':chunk,'run':True});land=reply.get('result',{}).get('submittedPosition')
            if not land:raise RuntimeError('recovery command not accepted')
            actual=list(land[:3]);b.submitted_position=actual;b.position_context.submitted(land,b.cursor,RUN+str(len(d['moves'])),time.monotonic())
            if math.dist(actual,xyz(chunk[-1]))>.1:
                d['partial_return']={'origin':here,'requested':xyz(chunk[-1]),'submitted':actual,'cursor':b.cursor}
                raise RuntimeError('partial recovery endpoint; retain owner')
            suffix=[p for tail in chunks[1:] for p in tail]
            escape=dict(escape,origin=actual,points=points([actual])+suffix);b._escape_route=b.travel_return_route=escape
            d['moves'].append({'phase':'recovery','origin':here,'points':chunk,'actual':actual,'run':True,'cursor':b.cursor,'epoch':time.time()})
            cur_state=b.drain()
            if combat_rot is not None:
                combat_rot.update(cur_state)
            if cur_state['self']['health']<=0 or cur_state['self'].get('ghost'):raise RuntimeError('corpse recovery required')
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
                            rpc_fn=b.rpc,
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
                        follow_path_fn=lambda ch:b.rpc('bridge.follow_path',{'points':ch,'run':True}),
                        record_move_fn=_rec_tail_move,
                        settle_seconds=tail_opts['settle_seconds'],
                        guarded=tail_opts['guarded'],
                        defend_fn=_defend_tail if tail_opts['allow_self_defense'] else None,
                        stream_now_fn=b.stream_now,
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
    def wait_recovery(limit, *, target_ratio=1.0, allow_incoming=False, allow_stop_level=False, anchor_combat_wait_seconds=0.0, allow_outside_bounds=False):
        pending_since=None
        anchor_combat_since=None
        cons_sess=consumables_ctrl.new_recovery_session(target_hp_ratio=target_ratio) if consumables_ctrl is not None else None
        last_state=None
        try:
            while time.monotonic()<limit:
                if not allow_stop_level and stop_requested['reason']:
                    return 'stop_requested',{'reason':stop_requested['reason'],'health':(b.state or {}).get('self',{}).get('health')}
                s=b.drain();last_state=s;m=s['self'];cur_here=list(b.submitted_position[:3])
                lv_ok=level_at_or_in_stage(m.get('level',0)) if allow_stop_level else level_in_stage(m.get('level',0))
                if m['health']<=0 or m.get('ghost') or not lv_ok or s.get('errors') or not s.get('transport_poll',{}).get('caught_up'):
                    return 'unsafe',{'health':m.get('health'),'max_health':m.get('max_health'),'in_combat':m.get('in_combat'),'level':m.get('level')}
                if m['in_combat'] is not False or directed_attacker_ids(s,self_guid):
                    if cons_sess is not None:
                        cons_sess.on_combat_interrupt(s)
                    if not allow_incoming:
                        if anchor_combat_wait_seconds>0 and math.dist(cur_here,anchor[:3])<=0.25:
                            if anchor_combat_since is None:
                                anchor_combat_since=time.monotonic()
                            if time.monotonic()-anchor_combat_since<anchor_combat_wait_seconds:
                                time.sleep(.25);continue
                        return 'unsafe',{'health':m.get('health'),'in_combat':m.get('in_combat'),'attackers':sorted(directed_attacker_ids(s,self_guid))}
                    decision,detail=evaluate_recovery_incoming(s,cur_here,escape,combat_floor(),encounter,b.stream_now(),allow_outside_bounds=allow_outside_bounds)
                    if decision=='pending':
                        if pending_since is None:pending_since=time.monotonic()
                        if time.monotonic()-pending_since>=0.6:
                            d.setdefault('recovery_incoming_decisions',[]).append({'decision':'retreat','cursor':b.cursor,'epoch':time.time(),**detail,'reason':'pending_attacker_timeout'})
                            return 'incoming_retreat',detail
                        time.sleep(.08);continue
                    d.setdefault('recovery_incoming_decisions',[]).append({'decision':decision,'cursor':b.cursor,'epoch':time.time(),**detail})
                    return ('incoming_engage' if decision=='engage' else 'incoming_retreat'),detail
                pending_since=None
                anchor_combat_since=None
                if combat_rot is not None:
                    combat_rot.tick_idle(s)
                if cons_sess is not None:
                    cons_sess.check_pre_combat_threat(s,cur_here,allow_incoming=allow_incoming)
                    if cons_sess.tick(s,cur_here,allow_incoming=allow_incoming):
                        d['consumables_summary']=consumables_ctrl.summary()
                        ret_detail={'health':m['health'],'max_health':m['max_health'],'target_ratio':target_ratio}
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
    def readiness(limit):
        status,_=wait_recovery(limit,target_ratio=1.0,allow_incoming=False,allow_stop_level=True,anchor_combat_wait_seconds=15.0)
        return status=='ready'
    def healthy_search(state):
        m=state['self']
        need=m['max_health']*search_hp_ratio()
        return (level_in_stage(m.get('level',0)) and m['health']>=need and not m.get('ghost')
                and m['in_combat'] is False and not active_attackers(state,self_guid)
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

    def attempt_contact(guid,index):
        nonlocal escape
        state=b.drain();here=list(b.submitted_position[:3]);me=state['self'];aa={a['guid'] for a in active_attackers(state,self_guid)}
        live=next((v for v in state['visible_objects'] if v['guid']==guid),None)
        detail={'guid':guid,'origin':here,'cursor':b.cursor,'combat':me['in_combat'],'attackers':sorted(aa)}
        def end(branch,**kw):return dict(detail,branch=branch,**kw)
        if not level_in_stage(me.get('level',0)) or me['health']<=combat_floor() or me.get('ghost') or state.get('errors') or not state.get('transport_poll',{}).get('caught_up') or time.monotonic()>=deadline:
            return end('unsafe_state',**unsafe_state_detail(state,deadline,time.monotonic(),combat_floor()))
        if live is None:return end('target_missing')
        if guid not in aa and occupied(live,self_guid):return end('target_occupied',target_in_combat=live.get('in_combat'),target_target_guid=live.get('target_guid'))
        ref,ref_source=estimated_position(live,b.stream_now());distance=math.dist(here,ref)
        detail.update(target=ref,position_source=ref_source,distance3d=distance)
        if not allowed(live,ref,here,player_level=me.get('level')):
            return end('target_outside_bounds_range_or_eligibility',entry=live.get('entry'),level=live.get('level'),rank=live.get('rank'),health=live.get('health'),origin_inside=inside(here),target_inside=inside(ref))
        if aa-{guid}:return end('extra_attacker',directed_attackers=sorted(directed_attacker_ids(state,self_guid)))
        if not escape or math.dist(escape['origin'],here)>.15:
            return end('escape_origin_mismatch',escape_origin=escape['origin'] if escape else None,escape_origin_gap=math.dist(escape['origin'],here) if escape else None)
        if distance>5 and P.get('intercept'):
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
        close_moving=(P.get('engage_on_contact_trial') and P.get('short_step_approach')
                      and distance>3.2 and ref_source=='linear receive-time estimate'
                      and healthy_search(state) and index<2
                      and math.hypot(ref[0]-here[0],ref[1]-here[1])>1.6)
        if distance>5 or close_moving:
            if not healthy_search(state):return end('moving_target_not_safe_to_reapproach')
            max_reapproach_dist=30 if P.get('engage_on_contact_trial') else 20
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
                    grounded=surface(b,here,ref)
                    seen_steps=set()
                    step_state=b.drain()
                    standoff=1.5 if P.get('engage_on_contact_trial') else 2.5
                    step_limits=(25,18,12,8,4) if P.get('engage_on_contact_trial') else (12,8,4)
                    for limit in step_limits:
                        maximum=min(limit,math.hypot(ref[0]-here[0],ref[1]-here[1])-standoff) if P.get('cycle_patrol') else limit
                        ps=surface_prefix(grounded,here,maximum)
                        if not ps:continue
                        dest=xyz(ps[-1])
                        if tuple(dest) in seen_steps:continue
                        seen_steps.add(tuple(dest))
                        if field_path(here,ps) and assess_path(step_state,here,ps,live):
                            plan={'approach':ps,'escape':escape,'keep_bound_escape':True}
                            detail['short_step']=dest
                            break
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
                max_reapproach_len=32 if P.get('engage_on_contact_trial') else 24
                if index and length>max_reapproach_len:return end('reapproach_path_not_short',length=length)
                moved=move(ps,'approach',live)
                if not moved:return end('approach_move_rejected',movement=d.get('movement_stop'))
                if moved=='incoming':
                    started=time.monotonic();until=min(deadline,started+1.5)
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
                                return end('incoming_fresh_contact_rejected',gate=gate)
                            s=b.state;v=next((x for x in s['visible_objects'] if x['guid']==guid),None)
                            aa={a['guid'] for a in active_attackers(s,self_guid)}
                            status,evidence=incoming_contact_status(s,here,v,aa,escape,hostile,b.stream_now(),anchor)
                            if status!='contact':return end('incoming_recheck_rejected',reason=status,incoming=evidence)
                            return end('ready',contact=contact,handoff='selected_attacker_at_accepted_landing')
                        if status!='wait' or time.monotonic()>=until:
                            return end('incoming_contact_rejected',reason=status if status!='wait' else 'stationary wait expired')
                        time.sleep(.08)
                state=b.drain();here=list(b.submitted_position[:3]);me=state['self'];aa={a['guid'] for a in active_attackers(state,self_guid)}
                live=next((v for v in state['visible_objects'] if v['guid']==guid),None)
                detail.update(landing=here,cursor=b.cursor,combat=me['in_combat'],attackers=sorted(aa),length=length)
                if live is None:return end('target_missing_after_approach')
                ref,ref_source=estimated_position(live,b.stream_now());distance=math.dist(here,ref)
                detail.update(target=ref,position_source=ref_source,distance3d=distance)
                if not allowed(live,ref,here,player_level=me.get('level')):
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
            blocked=list(neighbor_blockers(state,dict(live,position=ref),here,b.stream_now(),aa,state.get('transport_poll',{}).get('caught_up')))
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
        save();b.open();init_state=b.drain();d['initial']=player_progress(init_state);assert level_in_stage(d['initial']['level'])
        if combat_rot is not None:
            combat_rot.update(init_state)
            if combat_rot.ensure_battle_stance(init_state) is not None:
                time.sleep(.25)
                combat_rot.update(b.drain())
            d['warrior_combat']=combat_rot.summary()
        here=list(b.submitted_position[:3]);assert math.dist(here,login_anchor)<=.15
        escape={'origin':here,'points':points([here]),'safe_anchor':login_anchor}
        if recovery:=P.get('return_only'):
            historical=json.loads(Path(recovery['report']).read_text())
            historical_base=json.loads(Path(recovery['surface']).read_text())['base']
            suffix=saved_return_suffix(historical,historical_base,here,accepted_prefix)
            return_chunks(suffix,here,anchor)
            escape={'origin':here,'points':suffix,'safe_anchor':anchor}
            b._escape_route=b.travel_return_route=escape
            d.update(field_stop='return only',kills=0);save()
            return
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
                out_ok=assess_path(s,here,points(route['out']))
                out_blocks=d.pop('last_path_blockers',[])
                back_ok=assess_path(s,route['goal'],points(route['back']))
                back_blocks=d.get('last_path_blockers',[])
                if out_blocks and not back_blocks:d['last_path_blockers']=out_blocks
                d['entry_checks'].append({'cursor':b.cursor,'epoch':time.time(),'out':out_blocks,'back':back_blocks})
                save()
                if out_ok and back_ok:break
                if time.monotonic()>=until:raise RuntimeError('local corridor live risk gate')
                time.sleep(min(2,max(0,until-time.monotonic())))
        if not move(points(route['out']),'migration'):raise RuntimeError('migration stopped by live safety gate')
        here=list(b.submitted_position[:3]);assert inside(here) and math.dist(here,route['goal'])<=.15
        escape={'origin':here,'points':points([here]+route['back'][1:]),'safe_anchor':anchor}
        b._escape_route=b.travel_return_route=escape
        if use_resident_nav:
            b._nav.warm(here)
        if P.get('survey_only'):
            s=b.drain();now=b.stream_now()
            observed=[]
            for obj in s['visible_objects']:
                if obj.get('entry') not in P['entries'] or not obj.get('health') or not (obj.get('server_motion') or (obj.get('movement') or {}).get('position_xyzo')):continue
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
            frontiers=generate_frontier_grid(P['bounds'],here[2],ground_fn=ground_fn,spacing=42.0,margin_x=30.0,margin_y=25.0)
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
            else:
                spawn_patrol=SpawnPatrolMemory(
                    P['bounds'],
                    min_patrol_spots=int(P.get('patrol_min_spots',5)),
                    cluster_radius=float(P.get('cluster_radius',18.0)),
                    spot_radius=float(P.get('spot_radius',20.0)),
                    attack_radius=float(P.get('attack_radius',30.0)),
                    respawn_estimate_seconds=float(P.get('respawn_estimate_seconds',240.0)),
                    frontier_points=frontiers,
                )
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
        last_nav_compact_move=0
        recovery_incoming_handoff=False
        session_resumes=0
        last_resume_kills=0
        resume_enabled=in_session_resume_enabled(P)
        max_session_resumes=max(0,int(P.get('max_session_resumes',DEFAULT_MAX_SESSION_RESUMES)))
        min_resume_remaining=float(P.get('min_resume_remaining_seconds',DEFAULT_MIN_RESUME_REMAINING_SECONDS))
        wait_budget=P.get('patrol_recheck_seconds',5 if P.get('cycle_patrol') else 0)
        no_progress=P.get('patrol_no_progress_seconds',120 if P.get('cycle_patrol') else 0)
        completed_edges=set()
        rotation_edges=set()
        alternate=False
        def scan(s,pos):return scan_candidates(s,pos,b.stream_now(),excluded,retry_at,time.monotonic())
        def refresh_escape_shortcut(st, actual, *, force=False, wall_budget=None):
            nonlocal escape, last_nav_compact_move
            if not (escape and healthy_search(st) and math.dist(actual, anchor) > 15.0):
                return False
            geom = escape_geometry_metrics(escape['points'], actual, anchor)
            if not force:
                if not geom['needs_straightening']:
                    return False
                min_gap = max(8, int(P.get('escape_compact_min_gap', 8)))
                if len(d['moves']) - last_nav_compact_move < min_gap:
                    return False
            last_nav_compact_move = len(d['moves'])
            budget = min(0.35, float(P.get('escape_compact_wall_budget', 0.35))) if wall_budget is None else float(wall_budget)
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
                max_targets=3,
                wall_budget=budget,
                query_timeout=min(0.25, budget),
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
            for _ in range(16):
                if non_bounds_attempts>=6:
                    break
                now_mono=time.monotonic()
                heading_use=last_search_heading if P.get('patrol_heading_inertia',True) else None
                dest=spawn_patrol.next_destination(here,now_mono,heading=heading_use)
                if dest is None:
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
                ps=trim_path_to_radius(ps,target_pt,(10.0 if step_via else dest['arrival_radius']*0.85))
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
                        target_pt=stone;step_via=True
                        ps=trim_path_to_radius(stone_ps,target_pt,10.0)
                st=b.drain()
                if not healthy_search(st):
                    return False
                s_seg,s_tot=move_chunk_caps('search',P)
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
                    if (pass_through_candidate is None and ps and first_chunk and field_path(here,ps)
                            and blockers_all_fightable(blockers,st['self'].get('level',0))
                            and assess_path(st,here,first_chunk,allow_pass_fightable=True)):
                        pass_through_candidate=(dest,target_pt,ps,blockers)
                    spawn_patrol.mark_blocked(dest['key'],time.monotonic(),ttl=15.0)
                    d['patrol_attempts'].append({'edge':dest['key'],'kind':dest['kind'],'mode':dest['mode'],'origin':here,'target':target_pt,'status':'preflight blocked','blockers':blockers,'cursor':b.cursor})
                    continue
                moved=move(ps,'search',edge_id=dest['key'],on_search_step=on_dynamic_search_step)
                actual=list(b.submitted_position[:3])
                spawn_patrol.mark_nearby_visited(actual,time.monotonic())
                d['patrol_attempts'].append({'edge':dest['key'],'kind':dest['kind'],'mode':dest['mode'],'origin':here,'target':target_pt,'actual':actual,'status':moved if isinstance(moved,str) else 'arrived' if moved else 'stopped during move','cursor':b.cursor})
                d['spawn_patrol']=spawn_patrol.to_dict()
                if moved is False and math.dist(actual,here)<=.15:
                    spawn_patrol.mark_blocked(dest['key'],time.monotonic(),ttl=15.0)
                    continue
                return moved or math.dist(actual,here)>.15
            if pass_through_candidate is not None:
                dest,target_pt,ps,blockers=pass_through_candidate
                st=b.drain()
                if not healthy_search(st):
                    return False
                if scan(st,here):
                    return 'select'
                s_seg,s_tot=move_chunk_caps('search',P)
                first_chunk=next(iter(_chunks(ps,here,max_segment=s_seg,max_total=s_tot)),None)
                if first_chunk and field_path(here,ps) and assess_path(st,here,first_chunk,allow_pass_fightable=True):
                    moved=move(ps,'search',edge_id=dest['key'],on_search_step=on_dynamic_search_step,allow_pass_fightable=True)
                    actual=list(b.submitted_position[:3])
                    spawn_patrol.mark_nearby_visited(actual,time.monotonic())
                    d['patrol_attempts'].append({'edge':dest['key'],'kind':dest['kind'],'mode':dest['mode'],'origin':here,'target':target_pt,'actual':actual,'pass_through_fightable':True,'ignored_blockers':blockers,'status':moved if isinstance(moved,str) else 'arrived' if moved else 'stopped during move','cursor':b.cursor})
                    d['spawn_patrol']=spawn_patrol.to_dict()
                    if moved or math.dist(actual,here)>.15:
                        return moved or True
            return False
        def reconcile_incoming(state,here,*,require_hp_advantage=False):
            until=min(deadline+REFRESH_DEADLINE_GRACE_SECONDS,time.monotonic()+(4.5 if require_hp_advantage else 2))
            pending_since=None
            allow_outside=not inside(here)
            while True:
                me=state['self']; ids=directed_attacker_ids(state,self_guid)
                if require_hp_advantage:
                    decision,detail=evaluate_recovery_incoming(state,here,escape,combat_floor(),encounter,b.stream_now(),allow_outside_bounds=allow_outside)
                    if decision=='retreat':
                        d.setdefault('recovery_incoming_decisions',[]).append({'decision':'retreat','stage':'reconcile','cursor':b.cursor,'epoch':time.time(),**detail})
                        return None
                    if decision=='pending':
                        if pending_since is None:pending_since=time.monotonic()
                        if time.monotonic()-pending_since>=0.6:
                            d.setdefault('recovery_incoming_decisions',[]).append({'decision':'retreat','stage':'reconcile','cursor':b.cursor,'epoch':time.time(),**detail,'reason':'pending_attacker_timeout'})
                            return None
                        if time.monotonic()>=until:return None
                        time.sleep(.08);state=b.drain();continue
                    pending_since=None
                if (not ids or not encounter(state,None) or me.get('ghost') or not level_in_stage(me.get('level',0))
                    or me['health']<=combat_floor() or state.get('errors')
                    or not state.get('transport_poll',{}).get('caught_up') or not escape
                    or math.dist(here,escape['origin'])>.15):return None
                if me['in_combat'] is True:
                    candidates=[]
                    for unit in active_attackers(state,self_guid):
                        ref=estimated_position(unit,b.stream_now())[0]
                        if allowed(unit,ref,here,defending=True,player_level=me.get('level'),allow_outside_here=allow_outside) and math.dist(here,ref)<=5:
                            candidates.append((unit['health'],unit['guid'],unit))
                    if candidates:
                        unit=min(candidates)[2]; b.target=unit
                        gate=b._contact_gate(seconds=0,attacker_check=incoming_check,min_health_ratio=0.0 if require_hp_advantage else 0.7)
                        contact=gate.get('contact') or {}
                        if gate.get('ready') and contact.get('fresh') and contact.get('target_guid')==unit['guid']:
                            if allowed(unit,contact['target_position'],here,defending=True,player_level=me.get('level'),allow_outside_here=allow_outside) and contact['distance']<=5:
                                return unit,dict(branch='ready',contact=contact,handoff='bounded_add_trial')
                if time.monotonic()>=until:return None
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
        def maybe_resume_via_anchor(stop_reason):
            nonlocal escape,last_progress,last_resume_kills,session_resumes,pending_search,recovery_incoming_handoff
            cur_pos=list(b.submitted_position[:3])
            has_valid_escape=bool(escape and math.dist(cur_pos,escape['origin'])<=.15 and math.dist(escape['safe_anchor'],anchor)<=.15)
            has_corridor=bool(route.get('out') and route.get('back') and math.dist(route['out'][0],anchor)<=.15 and math.dist(route['back'][-1],anchor)<=.15)
            cur_me=(b.state or {}).get('self') or {}
            use_field_leash=field_leash_resume_enabled(P) and not P.get('return_only')
            ok,_why=can_resume_in_session(
                enabled=resume_enabled or use_field_leash,
                field_stop=stop_reason,
                stop_requested_reason=stop_requested['reason'],
                kills=kills,
                max_kills=P['max_kills'],
                last_resume_kills=last_resume_kills,
                resumes_done=session_resumes,
                max_resumes=max_session_resumes,
                remaining_seconds=deadline-time.monotonic(),
                min_remaining_seconds=min_resume_remaining,
                self_state=cur_me,
                has_valid_escape=has_valid_escape,
                has_corridor=has_corridor,
                allow_zero_kill_first_resume=use_field_leash,
            )
            if not ok:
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
                return move(ps,'migration')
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
                    assess_path_fn=assess_path,
                    reset_escape_to_anchor_fn=_reset_anchor_escape,
                    move_out_fn=_move_out_migration,
                    rebind_escape_to_back_fn=_rebind_back_escape,
                    inside_fn=inside,
                    active_attackers_fn=lambda st:active_attackers(st,self_guid),
                )
            cursor_before=b.cursor
            if use_field_leash:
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
                    rpc_fn=b.rpc,
                    stream_now_fn=b.stream_now,
                    wait_recovery_fn=wait_recovery,
                    return_to_bounds_fn=return_to_bounds_if_needed,
                    inside_fn=inside,
                    hamstring_before_fn=_ham_before if combat_rot is not None else None,
                    hamstring_mid_fn=_ham_mid if combat_rot is not None else None,
                    needs_hamstring_chunk_fn=_needs_ham if combat_rot is not None else None,
                    fallback_anchor_resume_fn=_run_anchor_resume,
                    record_move_fn=_rec_move_fl,
                    max_level_delta=max_target_level_delta(),
                    max_defend_delta=max_defend_level_delta(),
                    target_hp_ratio=search_hp_ratio(),
                )
                rec['cursor_before']=cursor_before
                rec['cursor_after']=b.cursor
                d.setdefault('field_leash_resumes',[]).append(rec)
                d.setdefault('session_resumes',[]).append(rec)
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
            session_resumes+=1
            last_resume_kills=kills
            last_progress+=float(rec.get('total_seconds',0.0))
            retry_at.clear();retry_reasons.clear();failure_streaks.clear()
            attempted.clear();attempted_connectors.clear();completed_edges.clear()
            pending_search=None;recovery_incoming_handoff=(rec.get('status')=='resumed_incoming_engage');b.target=None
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
        while True:
            now_loop=time.monotonic()
            soft_stop=(now_loop>=deadline or kills>=P['max_kills'] or bool(stop_requested['reason']))
            if soft_stop:
                st_soft=b.drain()
                if not should_continue_in_combat_past_soft_stop(
                    st_soft,self_guid=self_guid,deadline=deadline,mono_now=now_loop,
                    stop_requested=stop_requested,add_trial=add_trial,
                    engage_on_contact=bool(P.get('engage_on_contact_trial')),
                    encounter_fn=encounter,
                ):
                    if stop_requested['reason']:
                        d['field_stop']=stop_requested['reason']
                    break
            if not soft_stop and no_progress and now_loop-last_progress>=no_progress:
                d['field_stop']='bounded patrol without a confirmed kill';break
            state=b.drain();me=state['self'];here=list(b.submitted_position[:3]);view=[]
            incoming=None
            if not healthy_search(state):
                req_hp_adv=recovery_incoming_handoff or (P.get('engage_on_contact_trial') and me['health']<me['max_health'] and len(directed_attacker_ids(state,self_guid))<=max_simultaneous_attackers())
                recovery_incoming_handoff=False
                if (add_trial or P.get('engage_on_contact_trial')) and (me['in_combat'] is not False or directed_attacker_ids(state,self_guid)):
                    incoming=reconcile_incoming(state,here,require_hp_advantage=req_hp_adv)
                if not incoming:
                    if soft_stop and me['in_combat'] is False and not directed_attacker_ids(state,self_guid):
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
                if not inside(here):
                    ok_ret_b,_=return_to_bounds_if_needed()
                    if ok_ret_b:
                        state=b.drain();me=state['self'];here=list(b.submitted_position[:3])
                    else:
                        continue
            if incoming:
                unit,contact_result=incoming
                ref=contact_result['contact']['target_position']
                picked=(math.dist(here,ref),unit,ref,'directed attacker handoff')
            else:
                view=scan(state,here)
                d.setdefault('scans',[]).append({'epoch':time.time(),'origin':here,'eligible':[o['guid'] for _,o,_,_ in view]})
                objectives={} if P.get('efficiency_first') else active_objective_counts(P.get('area_inventory',{}),me.get('quest_log',[]))
                picked=choose_from_scan(view,me['level'],neighbor_xy=neighbor_xy(state,b.stream_now()),active_objectives=objectives,efficiency_first=P.get('efficiency_first',False)) if view else None
            if not picked:
                advanced=False
                if spawn_patrol is not None:
                    advanced=dynamic_patrol_step(here)
                    if bexp is not None:
                        if advanced in ('select','select_at_end'):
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
                            if edge['id'] is not None:attempted.add(edge['id'])
                            d['patrol_attempts'].append({'edge':edge['id'],'origin':here,'status':'preflight blocked','blockers':d.get('last_path_blockers',[]),'cursor':b.cursor});continue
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
                            if any(o.get('entry') in P['entries'] and o.get('movement') and time.monotonic()>=retry_at.get(o['guid'],0)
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
                            if spawn_patrol is not None:spawn_patrol.blocked_until.clear()
                            hint_blocked_until.clear()
                            continue
                        if not safe and (add_trial or P.get('engage_on_contact_trial')) and (b.state['self']['in_combat'] is not False or directed_attacker_ids(b.state,self_guid)):
                            continue
                        d['field_stop']=wake if not safe else 'bounded patrol without a confirmed kill'
                        if not safe and maybe_resume_via_anchor(d['field_stop']):continue
                        break
                    d['field_stop']='no executable unused reviewed patrol edge at accepted position';break
                continue
            gap,o,pos,source=picked;b.target=o
            assert allowed(o,pos,here,defending=bool(incoming),player_level=me.get('level'),allow_outside_here=bool(incoming))
            if not incoming:
                need_ratio=target_engage_min_ratio(me['level'],o['level'])
                if me['health']<me['max_health']*need_ratio:
                    w_start=time.time()
                    rec_status,rec_detail=wait_recovery(min(deadline,time.monotonic()+15),target_ratio=need_ratio,allow_incoming=bool(P.get('engage_on_contact_trial') or add_trial))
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
            result=incoming[1] if incoming else bounded_contact(lambda i:attempt_contact(o['guid'],i),d['contact_attempts'],P.get('reapproaches',0))
            if result['branch']!='ready':
                d['last_contact_stop']=result['branch'];save()
                d.setdefault('pauses',[]).append({'reason':result['branch'],'guid':o['guid'],'epoch':time.time(),'origin':list(b.submitted_position[:3])})
                ttl=failure_cooldown_seconds(result['branch'],o['guid'],failure_streaks,time.monotonic(),P.get('failure_blacklist_seconds',FAILURE_BLACKLIST_SECONDS),adaptive=bool(P.get('engage_on_contact_trial')),transient_range_short_cooldown=bool(P.get('transient_range_short_cooldown',True)))
                note_failure(retry_at,o['guid'],time.monotonic(),ttl)
                retry_reasons[o['guid']]=result['branch']
                if spawn_patrol is not None and result['branch']=='neighbor_risk_rejected':
                    spawn_patrol.mark_blocked_near(pos,time.monotonic(),ttl=ttl)
                fresh=b.drain()
                if not healthy_search(fresh):
                    if (add_trial or P.get('engage_on_contact_trial')) and (fresh['self']['in_combat'] is not False or directed_attacker_ids(fresh,self_guid)):continue
                    if (time.monotonic()>=deadline and not fresh['self'].get('ghost')
                        and fresh['self'].get('health',0)>combat_floor()
                        and level_in_stage(fresh['self'].get('level',0)) and not fresh.get('errors')):
                        break
                    d['field_stop']=result['branch'];break
                b.target=None;continue
            contact=result['contact'];here=list(b.submitted_position[:3]);handoff=result.get('handoff')
            contact_timing={
                'post_gate_shape_ms':result.get('post_gate_shape_ms'),
                'contact_age_at_ready_ms':result.get('contact_age_at_ready_ms'),
                'contact_age_at_fight_enter_ms':round(b.stream_now()-contact['monotonic_ms'],2),
            }
            d.setdefault('contacts',[]).append(contact)
            before=player_progress(b.state);proof=CombatOutcome(b.session_id,o['guid'],b.cursor,encounter_check=encounter if add_trial else None);start=time.time()
            commit_logged=False
            def on_commit(info):
                nonlocal commit_logged
                if not commit_logged:
                    commit_logged=True
                    d.setdefault('commit_to_kill',[]).append({**info,'epoch':time.time()})
            def refresh():
                s=b.state;current=proof.observe(s)
                stopped,dead_target=evaluate_refresh_guard(
                    s,o['guid'],current,b.stream_now(),deadline,time.monotonic(),
                    combat_floor(),bool(P.get('progression')),encounter,b.cursor,on_commit=on_commit)
                if stopped is not None:
                    reason,detail=stopped
                    d['attack_stop_reason']=dict(detail,branch=reason)
                    raise DispatchStop(reason,detail)
                return dead_target
            def fight_rpc(method,params):
                if method=='bridge.start_attack':
                    stopped,telemetry=evaluate_dispatch_guard(
                        b.state,o['guid'],params['guid'],b.submitted_position[:3],b.stream_now,
                        deadline,time.monotonic(),contact,escape,anchor,hostile,add_trial,handoff,
                        encounter,incoming_check,neighbor_blockers,b.cursor,contact_timing=contact_timing)
                    if stopped is not None:
                        reason,detail=stopped
                        d['attack_stop_reason']=dict(detail,branch=reason)
                        raise DispatchStop(reason,detail)
                    d.setdefault('attack_dispatch',[]).append({'guid':o['guid'],**telemetry})
                return b.rpc(method,params)
            combat_tick=(lambda st,tgt,dist:combat_rot.tick_combat(st,tgt,dist)) if combat_rot is not None else None
            try:result,_=fight(fight_rpc,b.drain,o['guid'],here,b.stream_now,budget=38,start_range=5,contact_evidence=contact,escape_path_planned=True,refresh_target=refresh,attacker_check=incoming_check if add_trial else None,on_combat_tick=combat_tick)
            except DispatchStop as exc:result={'outcome':exc.reason,'stop_detail':exc.detail}
            state=b.drain();terminal=proof.observe(state);after=player_progress(state);kills+=int(terminal.terminal=='dead')
            if combat_rot is not None:
                combat_rot.update(state)
                d['warrior_combat']=combat_rot.summary()
            if terminal.terminal=='dead':
                last_progress=last_kill=time.monotonic()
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
            unit_row={'guid':o['guid'],'level':o['level'],'before':before,'after':after,'terminal':terminal.terminal,'started_at':start,'finished_at':finished_unit,'duration':finished_unit-start,'result':result['outcome']}
            if result.get('stop_detail'):unit_row['stop_detail']=result['stop_detail']
            if result.get('precondition_detail'):unit_row['precondition_detail']=result['precondition_detail']
            d['units'].append(unit_row);save()
            if not level_in_stage(after['level']):
                d['field_stop']='stop_level_reached';break
            if terminal.recovery_required and not post_kill_low_hp_safe(state,terminal,self_guid=self_guid):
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
                )
                if action in ('combat_handoff','pre_combat_attacker_handoff'):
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
                if add_trial and directed_attacker_ids(state,self_guid) and encounter(state,None):continue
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
                and (post_me.get('health') or 0)>=post_me['max_health']*search_hp_ratio()
            )
            if postkill_exiting and post_hp_ok:
                if stop_requested['reason']:
                    d['field_stop']=stop_requested['reason']
                break
            rec_limit=(
                min(deadline+REFRESH_DEADLINE_GRACE_SECONDS,time.monotonic()+20)
                if postkill_exiting
                else min(deadline,time.monotonic()+45)
            )
            start=time.time()
            rec_status,rec_detail=wait_recovery(rec_limit,target_ratio=search_hp_ratio(),allow_incoming=bool(P.get('engage_on_contact_trial') or add_trial),allow_outside_bounds=not inside(b.submitted_position[:3]))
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
            if P.get('spawn_memory_file'):
                mem_path=Path(P['spawn_memory_file'])
                mem_path.parent.mkdir(parents=True,exist_ok=True)
                mem_path.write_text(json.dumps(d['spawn_patrol'],indent=2),encoding='utf-8')
    except Exception as e:
        d['error']=repr(e);save()
    finally:
        try:
            b._nav.close()
        except Exception:
            pass
        try:
            if not d.get('settled_at'):
                if escape:
                    need_retreat=math.dist(b.submitted_position,escape['safe_anchor'])>.2
                    if not need_retreat and not P.get('return_only') and resolve_guard_retreat_tail(P)[0]:
                        st_fin=b.drain();me_fin=st_fin.get('self') or {}
                        if (not me_fin.get('ghost') and (me_fin.get('health') or 0)>0
                                and (me_fin.get('in_combat') is not False or active_attackers(st_fin,self_guid))
                                and math.dist(b.submitted_position[:3],escape['origin'])<=.15):
                            need_retreat=True
                    if need_retreat:retreat()
                assert escape and math.dist(b.submitted_position,escape['safe_anchor'])<.2 and readiness(time.monotonic()+90)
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
                        bags_full=loot_bags_full,
                        run_id=RUN,
                    )
                    d['town_service']=svc_res
                    save()
                    assert math.dist(b.submitted_position,escape['safe_anchor'])<.2 and readiness(time.monotonic()+90)
                until=time.monotonic()+65
                while time.monotonic()<until:
                    me=b.drain()['self'];assert level_at_or_in_stage(me.get('level',0)) and me['health']==me['max_health'] and not me['ghost'] and me['in_combat'] is False
                    time.sleep(2)
                d['safe65']=True;d['final']=player_progress(b.state)
        except Exception as e:d['return_error']=repr(e)
        finish_session(b,report=d,hold_ownership=True,checkpoint=save,finish_budget_seconds=0);d['finished']=time.time();save()
        try:
            record_trial_report(d,stage_id=P.get('stage_id'),char_guid=self_guid)
        except Exception as exc:
            d['ledger_error']=repr(exc);save()
        restore_signal_handlers(prev_signals)
if __name__=='__main__':main()
