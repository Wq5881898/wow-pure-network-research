"""Safe corridor mount and dismount helpers for AzerothCore 3.3.5a pure-network sessions.

Uses bridge.cast_warrior_spell (CMSG_CAST_SPELL 0x12e) for Orc wolf ground mounts
and bridge.dismount (CMSG_CANCEL_MOUNT_AURA 0x375) for clean dismount before combat
or town service. Mount speed synchronization (SMSG_FORCE_RUN_SPEED_CHANGE 0x0e2 ->
CMSG_FORCE_RUN_SPEED_CHANGE_ACK 0x0e3) is handled inside the Go bridge.
"""
import base64
import struct
import time

from agent_wow_attackers import active_attackers

# Fastest mounts first (all in bridge warrior_spells.go allowlist).
PREFERRED_MOUNT_SPELLS = (
    23252,  # Swift Gray Wolf (100%)
    23251,  # Swift Timber Wolf (100%)
    23250,  # Swift Brown Wolf (100%)
    6654,   # Brown Wolf (60%)
    6653,   # Dire Wolf (60%)
    580,    # Timber Wolf (60%)
    64658,  # Black Wolf (60%)
)


def extract_known_spells_from_state(state):
    """Parse known spell IDs from SMSG_INITIAL_SPELLS (0x12a) and SMSG_LEARNED_SPELL (0x12b)."""
    known = set()
    for ev in (state or {}).get('event_log') or ():
        if ev.get('kind') != 'training_raw':
            continue
        op = ev.get('opcode')
        raw_b64 = ev.get('payload_base64')
        if not raw_b64:
            continue
        try:
            data = base64.b64decode(raw_b64)
        except Exception:
            continue
        if op == 0x12a and len(data) >= 3:
            count = struct.unpack_from('<H', data, 1)[0]
            off = 3
            for _ in range(count):
                if off + 6 > len(data):
                    break
                spell_id = struct.unpack_from('<I', data, off)[0]
                if spell_id > 0:
                    known.add(spell_id)
                off += 6
        elif op == 0x12b and len(data) >= 4:
            spell_id = struct.unpack_from('<I', data, 0)[0]
            if spell_id > 0:
                known.add(spell_id)
    return known


def select_mount_spell(known_spells=None, *, configured_spell_id=None):
    """Return the best usable mount spell ID, or None if no mount spell is known."""
    if configured_spell_id is not None:
        sid = int(configured_spell_id)
        if sid <= 0:
            return None
        if known_spells and sid not in known_spells:
            # Fall through to auto-pick from known mounts if configured one is absent.
            pass
        else:
            return sid
    known = {int(s) for s in (known_spells or ())}
    for sid in PREFERRED_MOUNT_SPELLS:
        if sid in known:
            return sid
    return None


def mount_for_corridor(
    backend,
    *,
    self_guid,
    known_spells=None,
    mount_spell_id=None,
    min_distance=60.0,
    path_distance=None,
    cast_timeout=3.8,
    reason='corridor',
    cast_count=1,
    sleep_fn=time.sleep,
    clock_fn=time.monotonic,
):
    """Attempt to mount out of combat before a long corridor traversal.

    Never raises on mount failure (e.g., indoors or interrupted by combat); callers
    can safely proceed on foot if mounting does not confirm.
    """
    if path_distance is not None and float(path_distance) < float(min_distance):
        return {'status': 'skipped_short_path', 'reason': reason, 'path_distance': round(float(path_distance), 2)}

    state = backend.drain()
    me = (state or {}).get('self') or {}
    if me.get('ghost') or (me.get('health') or 0) <= 0:
        return {'status': 'skipped_dead_or_ghost', 'reason': reason}
    if me.get('in_combat') is not False or active_attackers(state, self_guid):
        return {'status': 'skipped_in_combat', 'reason': reason}
    if me.get('mounted'):
        return {
            'status': 'already_mounted',
            'reason': reason,
            'mount_display_id': int(me.get('mount_display_id') or 0),
        }

    if known_spells is None:
        known_spells = extract_known_spells_from_state(state)
    spell_id = select_mount_spell(known_spells, configured_spell_id=mount_spell_id)
    if not spell_id:
        return {'status': 'no_mount_spell', 'reason': reason}

    t0 = clock_fn()
    try:
        reply = backend.rpc('bridge.cast_warrior_spell', {
            'spell': int(spell_id),
            'targetGuid': '0',
            'castCount': int(cast_count) & 0xFF or 1,
        })
    except Exception as exc:
        return {'status': 'rpc_error', 'reason': reason, 'spell_id': spell_id, 'error': str(exc)}
    if isinstance(reply, dict) and 'error' in reply:
        return {'status': 'rpc_rejected', 'reason': reason, 'spell_id': spell_id, 'reply': reply}

    deadline = t0 + float(cast_timeout)
    while clock_fn() < deadline:
        sleep_fn(0.15)
        state = backend.drain()
        me = (state or {}).get('self') or {}
        if me.get('mounted'):
            return {
                'status': 'mounted',
                'reason': reason,
                'spell_id': spell_id,
                'mount_display_id': int(me.get('mount_display_id') or 0),
                'elapsed_s': round(clock_fn() - t0, 3),
            }
        if me.get('ghost') or (me.get('health') or 0) <= 0 or me.get('in_combat') is not False or active_attackers(state, self_guid):
            return {
                'status': 'aborted_combat',
                'reason': reason,
                'spell_id': spell_id,
                'elapsed_s': round(clock_fn() - t0, 3),
            }

    return {
        'status': 'mount_timeout',
        'reason': reason,
        'spell_id': spell_id,
        'elapsed_s': round(clock_fn() - t0, 3),
    }


def dismount_if_mounted(
    backend,
    *,
    confirm_timeout=1.5,
    reason='corridor_end',
    sleep_fn=time.sleep,
    clock_fn=time.monotonic,
):
    """Send CMSG_CANCEL_MOUNT_AURA (bridge.dismount) if currently mounted and confirm."""
    state = backend.drain()
    me = (state or {}).get('self') or {}
    if not me.get('mounted'):
        return {'status': 'not_mounted', 'reason': reason}

    t0 = clock_fn()
    try:
        reply = backend.rpc('bridge.dismount', {})
    except Exception as exc:
        return {'status': 'rpc_error', 'reason': reason, 'error': str(exc)}
    if isinstance(reply, dict) and 'error' in reply:
        return {'status': 'rpc_rejected', 'reason': reason, 'reply': reply}

    deadline = t0 + float(confirm_timeout)
    while clock_fn() < deadline:
        sleep_fn(0.1)
        state = backend.drain()
        me = (state or {}).get('self') or {}
        if not me.get('mounted'):
            return {
                'status': 'dismounted',
                'reason': reason,
                'elapsed_s': round(clock_fn() - t0, 3),
            }

    return {
        'status': 'dismount_timeout',
        'reason': reason,
        'elapsed_s': round(clock_fn() - t0, 3),
    }
