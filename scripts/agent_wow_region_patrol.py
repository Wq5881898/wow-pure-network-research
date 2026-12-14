"""Reproducible patrol over reviewed surface legs, with combat handoff.

This module does not log in, plan straight-line connectors, or close sessions.
The owner supplies the existing fight and shared recovery implementations.
"""
import math
import random

from agent_wow_attackers import active_attackers
from agent_wow_combat_control import estimated_position
from agent_wow_escape_control import _chunks, _chunk_ok


def xyz(point):
    return [point[k] for k in ('x', 'y', 'z')] if isinstance(point, dict) else list(point[:3])


def order_nodes(rows, mode, seed):
    """Rows contain node IDs, not interpolated geometric points."""
    if mode not in ('S', 'Z', 'random'):
        raise ValueError('unknown patrol mode')
    result = []
    for index, row in enumerate(rows):
        result.extend(reversed(row) if mode == 'S' and index % 2 else row)
    if len(set(result)) != len(result):
        raise ValueError('duplicate node identity')
    if mode == 'random':
        random.Random(seed).shuffle(result)
    return result


def validate_path(path, start, end):
    if not path or math.dist(xyz(path[0]), start) > .15:
        raise ValueError('surface origin mismatch')
    previous = start
    chunks = _chunks([dict(zip(('x', 'y', 'z'), xyz(p))) for p in path], start,
                     max_segment=7, max_total=7)
    for chunk in chunks:
        if not _chunk_ok(chunk, previous):
            raise ValueError('bridge invalid')
        previous = xyz(chunk[-1])
    if not chunks or math.dist(previous, end) > .15:
        raise ValueError('surface endpoint missing')
    return chunks


def validate_manifest(manifest, order):
    nodes, legs = manifest['nodes'], manifest['legs']
    for node in order:
        record = nodes[node]
        if not record.get('reviewed'):
            raise ValueError('node not reviewed')
        validate_path(record['escape'], record['position'], manifest['anchor'])
    for a, b in zip(order, order[1:]):
        for start, end in ((a, b), (b, a)):
            leg = legs.get(start + '>' + end)
            if not leg or leg.get('status') != 'PASS' or not leg.get('risk_reviewed'):
                raise ValueError('missing reviewed bidirectional leg: ' + start + '>' + end)
            validate_path(leg['path'], nodes[start]['position'], nodes[end]['position'])


def action(state, here, route, gate, now_ms, allowed_entries, forbidden):
    """Health alone never authorizes patrol while an attacker is unresolved."""
    me = state.get('self') or {}
    attackers = active_attackers(state, '9')
    poll = state.get('transport_poll') or {}
    if (not route or not route.get('origin') or not route.get('points')
            or math.dist(route['origin'], here) > .15):
        return 'recover', None, 'accepted escape does not match actual landing'
    if (not poll.get('caught_up') or state.get('errors') or me.get('ghost')
            or me.get('health', 0) <= 100 or me.get('in_combat') is None):
        return 'recover', None, 'unknown connection/death/actual low HP'
    if not attackers and me.get('in_combat') is False:
        if me.get('health') != me.get('max_health'):
            return 'rest', None, 'full health before next proactive target'
        return 'patrol', None, 'no unresolved attacker'
    if len(attackers) != 1:
        return 'recover', None, 'multiple or unidentified attacker'
    target = attackers[0]
    contact = (gate or {}).get('contact') or {}
    route_ok = bool(route and route.get('origin') and route.get('points')
                    and math.dist(route['origin'], here) <= .15
                    and route.get('direct_shape_verified'))
    legal = (target.get('entry') in allowed_entries and target['guid'] not in forbidden
             and 15 <= target.get('level', 99) <= min(17, me.get('level', 0))
             and target.get('rank', 0) == 0)
    ready = ((gate or {}).get('ready') and contact.get('fresh')
             and contact.get('target_guid') == target['guid']
             and contact.get('distance', 999) <= 5
             and 0 <= now_ms - contact.get('monotonic_ms', -9999) <= 500)
    if legal and ready and route_ok and me.get('health', 0) > 150:
        return 'fight', target, 'unique legal actual attacker; no disengage required'
    return 'recover', target, 'identity/contact/route/HP margin not qualified'


class Patrol:
    def __init__(self, manifest, rows, mode, seed, allowed_entries, forbidden=()):
        self.order = order_nodes(rows, mode, seed)
        validate_manifest(manifest, self.order)
        self.manifest = manifest
        self.allowed_entries = set(allowed_entries)
        self.forbidden = set(forbidden)
        self.log = {'seed': seed, 'mode': mode, 'order': self.order,
                    'events': [], 'observed_guids': set(), 'eligible_guids': set()}

    def move_leg(self, backend, start, end, bind_escape, contact_gate,
                 threats, fight, recover, rest):
        """Return to caller on ordinary failure or combat; never logout here.

        bind_escape receives the actual submitted landing, and must return
        its prevalidated accepted escape without expensive combat-time nav.
        """
        path = self.manifest['legs'][start + '>' + end]['path']
        chunks = validate_path(path, self.manifest['nodes'][start]['position'],
                               self.manifest['nodes'][end]['position'])
        for index, chunk in enumerate(chunks):
            state = backend.drain()
            here = list(backend.submitted_position[:3])
            route = bind_escape(here)
            attackers = active_attackers(state, '9')
            gate = contact_gate(attackers[0]) if len(attackers) == 1 else {}
            choice, target, reason = action(state, here, route, gate,
                                             backend.stream_now(), self.allowed_entries,
                                             self.forbidden)
            observations = []
            for obj in state.get('visible_objects', []):
                if obj.get('type_id') != 3 or not obj.get('movement') or obj.get('health', 0) <= 0:
                    continue
                position, source = estimated_position(obj, backend.stream_now())
                if math.dist(here, position[:3]) > 100:
                    continue
                self.log['observed_guids'].add(obj['guid'])
                eligible = (obj.get('entry') in self.allowed_entries
                            and 15 <= obj.get('level', 99) <= min(17, state['self'].get('level', 0))
                            and obj['guid'] not in self.forbidden)
                if eligible:
                    self.log['eligible_guids'].add(obj['guid'])
                observations.append({'guid': obj['guid'], 'entry': obj.get('entry'),
                                     'level': obj.get('level'), 'eligible': eligible,
                                     'source': source, 'position': position[:3]})
            self.log['events'].append({'leg': [start, end], 'chunk': index,
                                      'actual_landing': here, 'cursor': backend.cursor,
                                      'action': choice, 'reason': reason,
                                      'observations': observations})
            if choice == 'fight':
                fight(target, route, gate)
                rest()
                continue
            if choice == 'recover':
                recover(route, reason)
                return 'recovered'
            if choice == 'rest':
                rest()
                return 'rested'
            blocked = threats(state, here, chunk)
            if blocked:
                recover(route, blocked)
                return 'recovered'
            replies, failure = backend._send_path(chunk, run=True, contact_stop=True)
            landed_state = backend.drain()  # never replace drain
            landing = list(backend.submitted_position[:3])
            landed_route = bind_escape(landing)
            landed_attackers = active_attackers(landed_state, '9')
            landed_gate = contact_gate(landed_attackers[0]) if len(landed_attackers) == 1 else {}
            landed_action, target, reason = action(
                landed_state, landing, landed_route, landed_gate, backend.stream_now(),
                self.allowed_entries, self.forbidden)
            self.log['events'].append({'leg': [start, end], 'chunk': index,
                                      'actual_landing': landing, 'cursor': backend.cursor,
                                      'action': landed_action, 'reason': reason})
            if landed_action == 'fight':
                fight(target, landed_route, landed_gate)
                rest()
                # The fight callback must remain at this accepted landing.
                # Continuing the existing surface suffix needs no new nav.
                if math.dist(backend.submitted_position[:3], landing) > .15:
                    return 'reconnect_required'
                if math.dist(landing, xyz(chunk[-1])) > .15:
                    return 'next_point'
                continue
            if landed_action == 'recover':
                recover(landed_route, reason)
                return 'recovered'
            if landed_action == 'rest':
                rest()
                return 'rested'
            if failure:
                self.log['events'].append({'leg': [start, end], 'reason': failure,
                                          'actual_landing': list(backend.submitted_position[:3])})
                return 'next_point'  # caller reconnects from the actual landing
        return 'arrived'
