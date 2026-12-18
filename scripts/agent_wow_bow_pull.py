"""Confirmed Shoot events for the opt-in PvE bow pull."""
import base64
import math

from agent_wow_combat_control import estimated_position
from agent_wow_spell_cast_evidence import decode_spell


SHOOT = 3018


def bow_declined_before_shot(branch):
    return branch in {'neighbor_risk_rejected', 'bow_pull_safety_or_range',
                      'bow_target_assist_risk', 'bow_face_rejected',
                      'bow_pull_state_changed', 'bow_no_line_of_sight'}


def melee_entry_blockers(here, target, blockers_at, *, standoff=4.0):
    """Check the proposed melee landing, not just the current firing spot."""
    distance = math.dist(here, target)
    if distance <= 5.0:
        return []
    fraction = (distance - standoff) / distance
    landing = [a + (b - a) * fraction for a, b in zip(here, target)]
    return list(blockers_at(landing))


def choose_pull_route(here, target, blockers_at, hostile_entries, *, los_check=None):
    """Stay out of a pack: bow only if melee is risky and the shot is clear (and LoS is open)."""
    close_risks = melee_entry_blockers(here, target, blockers_at)
    triggers = [r['neighbor'] for r in close_risks if r['entry'] in hostile_entries]
    if not triggers:
        return 'melee', [], []
    firing_risks = list(blockers_at(here))
    if firing_risks:
        return 'skip', triggers, firing_risks
    if los_check is not None and los_check(here, target) is False:
        return 'skip', triggers, [{'reason': 'no_line_of_sight'}]
    return 'bow', triggers, []


def bow_assist_blockers(target, units, now_ms, rows, hostile_entries, radius):
    """Screen assistance at the target before firing, while both units can still move."""
    faction = rows.get(target['entry'], {}).get('faction')
    refs = [estimated_position(target, now_ms + dt)[0] for dt in (0, 1000, 2000)]
    blockers = []
    for unit in units:
        if (unit['guid'] == target['guid'] or unit.get('entry') not in hostile_entries
                or rows.get(unit['entry'], {}).get('faction') != faction
                or not unit.get('movement') or unit.get('health', 0) <= 0):
            continue
        # Cross-sample because a hit may occur between snapshots and the server
        # distance check includes both creatures' reach.
        positions = [estimated_position(unit, now_ms + dt)[0] for dt in (0, 1000, 2000)]
        gap = min(math.dist(a, b) for a in refs for b in positions)
        if gap <= radius:
            blockers.append({'guid': unit['guid'], 'entry': unit['entry'], 'gap': round(gap, 2)})
    return blockers


def settled_bow_gap(here, motion, *, shot_cursor, now_ms):
    """A fresh, completed chase just outside the strict melee gate."""
    if (not motion or motion.get('path_kind') != 'linear' or motion.get('stopped')
            or motion.get('spline_flags', 0) & (0x800 | 0x80000 | 0x200)
            or motion.get('source_sequence', 0) <= shot_cursor or not motion.get('path_xyz')):
        return None
    elapsed = now_ms - motion['received_monotonic_ms'] - motion['duration_ms']
    endpoint = motion['path_xyz'][-1]
    if 0 <= elapsed <= 1000 and 5 < math.dist(here, endpoint) <= 5.75:
        return endpoint
    return None


def bow_combat_seconds(report):
    """Merge failed pulls, successful pulls and melee without double counting."""
    intervals = sorted(
        (row['started_at'], row['finished_at'])
        for row in [*(report.get('bow_pulls') or []), *(report.get('units') or [])]
        if isinstance(row.get('started_at'), (int, float))
        and isinstance(row.get('finished_at'), (int, float))
        and row['finished_at'] > row['started_at']
    )
    total = 0.0
    end = 0.0
    for start, finish in intervals:
        total += max(0.0, finish - max(start, end))
        end = max(end, finish)
    return round(total, 2)


def shot_evidence(state, *, self_guid, target_guid, after):
    for event in reversed(state.get('event_log', ())):
        seq = int(event.get('sequence') or 0)
        if not seq:
            continue
        if seq <= after:
            break  # IncrementalWorld appends events in packet sequence order.
        if event.get('opcode') not in (0x130, 0x132):
            continue
        try:
            dec = decode_spell(event['opcode'], base64.b64decode(event['payload_base64'])) or {}
        except (KeyError, ValueError):
            continue
        if dec.get('spell') != SHOOT:
            continue
        if event['opcode'] == 0x130:
            return {'status': 'cast_failed', 'sequence': seq, 'reason': dec.get('reason')}
        if str(dec.get('caster')) != str(self_guid):
            continue
        if str(target_guid) in {str(x) for x in dec.get('hits', ())}:
            return {'status': 'hit', 'sequence': seq}
        if any(str(m.get('target')) == str(target_guid) for m in dec.get('misses', ())):
            return {'status': 'miss', 'sequence': seq}
    return None
