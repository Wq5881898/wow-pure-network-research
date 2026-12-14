"""Explicit release route scope and non-expiring scene review holds."""
import hashlib
import json


def route_hash(route):
    return hashlib.sha256(json.dumps({k:route[k] for k in ('out','back')},sort_keys=True).encode()).hexdigest()


class RouteScope:
    def __init__(self, approved, holds=()):
        self.approved=frozenset(approved)
        if not self.approved:raise ValueError('empty approved route scope')
        self.holds={row['route_id']:dict(row) for row in holds}

    def manifest(self, routes):
        result=[r for r in routes if r['route_id'] in self.approved and r['route_id'] not in self.holds]
        if not result:raise ValueError('no approved unblocked routes')
        ids=[r['route_id'] for r in result]
        if len(set(ids))!=len(ids):raise ValueError('duplicate route identity')
        return result

    def release(self, route, threat_signature, *, reviewed):
        """Both revised route and threat evidence must be explicitly reviewed.

        A clock tick, target movement, or TTL expiration cannot release a hold.
        This does not alter the independent permanent danger GUID ledger.
        """
        old=self.holds.get(route['route_id'])
        if not old:return False
        if not reviewed or route_hash(route)==old['route_hash'] or threat_signature==old['threat_signature']:
            return False
        del self.holds[route['route_id']]
        return True
