"""Read-only distance history and observed hostile engagement evidence.

Attack events mark observation boundaries, not exact server aggro radii.
This recorder neither dispatches actions nor changes combat decisions.
"""
import json
import math
from collections import deque
from pathlib import Path

from agent_wow_combat_control import estimated_position


class ProximityRecorder:
    def __init__(self, path, interval_ms=1000, history_ms=15000):
        self.path = Path(path)
        self.interval_ms = interval_ms
        self.history_ms = history_ms
        self.history = deque(maxlen=120)
        self.cursor = 0
        self.last_sample = None

    def observe(self, state, position, stream_ms, player_guid,
                selected_guid=None, packet_times=None,
                position_source='caller submitted position; not server echo',
                position_stream_ms=None):
        """Return an I/O error as data; logging must never abort recovery."""
        position_known = bool(position and len(position) >= 3)
        rows = []
        for obj in state.get('visible_objects', []):
            if not position_known:
                break
            if obj.get('type_id') != 3 or obj.get('health', 0) <= 0:
                continue
            try:
                location, source = estimated_position(obj, stream_ms)
                distance = math.dist(position[:3], location[:3])
            except (KeyError, TypeError, ValueError, IndexError):
                continue
            if not math.isfinite(distance) or distance > 100:
                continue
            motion = obj.get('server_motion') or {}
            rows.append({'guid': obj['guid'], 'entry': obj.get('entry'),
                'level': obj.get('level'), 'position': list(location[:3]),
                'distance_3d': round(distance, 3),
                'distance_xy': round(math.dist(position[:2], location[:2]), 3),
                'height_difference': round(location[2]-position[2], 3),
                'band': next((f'0-{n}' for n in (10,20,30,50,100) if distance <= n), '>100'),
                'position_source': source,
                'motion_age_ms': (stream_ms-motion['received_monotonic_ms']
                                  if 'received_monotonic_ms' in motion else None),
                'motion_sequence': motion.get('source_sequence'),
                'faction_template': obj.get('faction_template', obj.get('faction'))})
        sample = {'stream_ms': stream_ms,
                  'player_position': list(position[:3]) if position_known else None,
                  'player_position_source': position_source if position_known else 'unknown',
                  'position_stream_ms': position_stream_ms,
                  'caught_up': (state.get('transport_poll') or {}).get('caught_up'),
                  'selected_guid': selected_guid, 'creatures': rows}
        recent = list(self.history)
        output = []
        packet_times = packet_times or {}
        for event in state.get('event_log', []):
            sequence = event.get('sequence', 0)
            if sequence <= self.cursor:
                continue
            attack = event.get('attack') or {}
            attacker = attack.get('attacker_guid')
            if (event.get('kind') in ('attack_start', 'attacker_state')
                    and attacker != player_guid and attack.get('target_guid') == player_guid):
                output.append({'kind': 'directed_hostile_event', 'sequence': sequence,
                    'event_kind': event['kind'], 'attacker_guid': attacker,
                    'packet_ms': packet_times.get(sequence),
                    'event_consumption_delay_ms': (stream_ms-packet_times[sequence]
                                                  if sequence in packet_times else None),
                    'observed_stream_ms': stream_ms,
                    'selected_target_event': attacker == selected_guid,
                    'current': next((r for r in rows if r['guid'] == attacker), None),
                    'before': [{'stream_ms': s['stream_ms'], 'player_position':s['player_position'],
                                'creature': r}
                               for s in recent if 0 <= stream_ms-s['stream_ms'] <= self.history_ms
                               for r in s['creatures'] if r['guid'] == attacker],
                    'interpretation': 'Observed attack, not proof of exact detection radius or cause; '
                                      'may be retaliation, assistance, or proximity aggro.'})
        self.cursor = max(self.cursor, max((e.get('sequence',0)
                          for e in state.get('event_log', [])), default=0))
        if self.last_sample is None or stream_ms-self.last_sample >= self.interval_ms:
            self.history.append(sample)
            self.last_sample = stream_ms
            output.insert(0, {'kind':'proximity_sample', **sample})
        if not output:
            return {'recorded': True, 'rows': 0}
        try:
            with self.path.open('a', encoding='utf-8') as handle:
                for row in output:
                    handle.write(json.dumps(row, ensure_ascii=False)+'\n')
        except OSError as exc:
            return {'recorded': False, 'error': str(exc)}
        return {'recorded': True, 'rows': len(output)}
