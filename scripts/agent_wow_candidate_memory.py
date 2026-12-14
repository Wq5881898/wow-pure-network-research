"""Offline candidate negative-cache proposal. No game, persistence or worker hooks.

Membership means shared observed supply, not proof of a server respawn group.
Risk inputs must come from the authoritative route assessment: raw visibility,
positions and poll timestamps alone are never clearance evidence.
"""
from dataclasses import dataclass
import hashlib
import json


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def threat_signature(risks):
    """Only assessed route-relevant risks; omit harmless visibility churn.

    risk_band/segment are assessment results, not rounded world coordinates.
    An actual attacker or explicit blocked result is retained even for a
    neutral/critter: its classification must never erase real danger.
    """
    return digest(sorted({(str(r.get('neighbor', r.get('guid', ''))),
                          str(r.get('entry', '')), str(r.get('level', '')),
                          str(r.get('reason', '')), str(r.get('risk_band', '')),
                          str(r.get('segment', '')))
                         for r in risks if r.get('blocked') is True or
                         r.get('actual_attacker') is True or
                         (r.get('route_relevant') is True and r.get('hostile') is True)}))


@dataclass(frozen=True)
class Block:
    reason: str
    routehash: str
    threatsignature: str
    expiry: float
    scenehold: bool = False


class CandidateMemory:
    def __init__(self, danger_guids=(), staticspawn=None):
        # Private copy: this module has no mechanism to remove danger entries.
        self._danger = frozenset(str(g) for g in danger_guids)
        self.staticspawn = dict(staticspawn or {})
        self.membership = {}
        self.blocks = {}
        self.empty = {}
        self.pool_blocks = {}

    def identity(self, guid):
        return str(self.staticspawn.get(str(guid), str(guid)))

    def observe(self, view, guids):
        ids = {self.identity(g) for g in guids}
        self.membership.setdefault(view, set()).update(ids)
        return ids

    def shared(self, a, b):
        return self.membership.get(a, set()) & self.membership.get(b, set())

    def record(self, guid, *, reason, routehash, risks, now, ttl=275, scenehold=False):
        old = self.blocks.get(self.identity(guid))
        if old and old.scenehold:
            return  # ordinary failures cannot replace a reviewed scene hold
        self.blocks[self.identity(guid)] = Block(reason, routehash, threat_signature(risks), now+ttl, scenehold)

    def allowed(self, guid, *, entrypoint, routehash, risks, now, reviewed=False):
        if entrypoint not in ('selector', 'planner'):
            raise ValueError('explicit selector/planner entrypoint required')
        if str(guid) in self._danger:
            return False
        old = self.blocks.get(self.identity(guid))
        if old is None:
            return True
        changed = routehash != old.routehash or threat_signature(risks) != old.threatsignature
        if old.scenehold:
            # Match the existing stricter explicit reviewed route AND risk contract.
            return bool(reviewed and routehash != old.routehash and
                        threat_signature(risks) != old.threatsignature)
        return now >= old.expiry or changed

    def attempt(self, guid, planner, *, routehash, risks, now, ttl=275, reviewed=False):
        """Planner entrypoint, including direct calls bypassing a selector.

        Caller still owns safety gates. Exceptions remain exceptions; record
        before propagating so a caught failure cannot silently lose memory.
        """
        if not self.allowed(guid, entrypoint='planner', routehash=routehash,
                            risks=risks, now=now, reviewed=reviewed):
            return None
        try:
            return planner()
        except Exception as exc:
            self.record(guid, reason=str(exc), routehash=routehash, risks=risks, now=now, ttl=ttl)
            raise

    def record_empty(self, pool, guids, *, now, ttl=180):
        self.empty[pool] = (frozenset(self.identity(g) for g in guids), now+ttl)

    def record_pool(self, guids, **kwargs):
        """Block only the exact observed membership, never an entire region.

        A new GUID gets its own assessment even when seen from the same view.
        An existing member remains blocked when a different view sees it.
        """
        members = frozenset(self.identity(g) for g in guids)
        if not members:
            return
        self.pool_blocks[members] = Block(kwargs['reason'], kwargs['routehash'],
            threat_signature(kwargs['risks']), kwargs['now']+kwargs.get('ttl', 275))

    def pool_allowed(self, guids, *, entrypoint, routehash, risks, now):
        if entrypoint not in ('selector', 'planner'):
            raise ValueError('explicit selector/planner entrypoint required')
        members = frozenset(self.identity(g) for g in guids)
        old = self.pool_blocks.get(members)
        return (old is None or now >= old.expiry or routehash != old.routehash or
                threat_signature(risks) != old.threatsignature)

    def can_visit(self, pool, guids, *, now):
        old = self.empty.get(pool)
        ids = {self.identity(g) for g in guids}
        return old is None or now >= old[1] or bool(ids-old[0])
