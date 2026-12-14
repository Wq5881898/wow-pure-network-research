"""Evidence-based pool revisits; respawn times are estimates, never guarantees."""
from dataclasses import dataclass, field


@dataclass
class Pool:
    last_observed_at: float = 0
    live: dict = field(default_factory=dict)
    last_kill_or_despawn: float = 0
    empty_count: int = 0
    next_check_at: float = 0
    arrival_cost: float = 0


class PoolMemory:
    def __init__(self, respawn_estimate=275):
        self.pools = {}; self.respawn_estimate = respawn_estimate

    def observe(self, pool_id, now, candidates):
        p = self.pools.setdefault(pool_id, Pool())
        evidence = {o['guid']: {'level': o['level'], 'health': o['health']} for o in candidates}
        changed = bool(set(evidence)-set(p.live)) or any(
            p.live.get(g, {}).get('level') != v['level'] for g, v in evidence.items())
        p.last_observed_at = now
        if set(p.live)-set(evidence): p.last_kill_or_despawn = now
        p.live = evidence
        if evidence:
            p.empty_count = 0
            if changed: p.next_check_at = now
        else:
            p.empty_count += 1
            p.next_check_at = max(p.next_check_at,
                                 now + min(180, 30 * 2**min(p.empty_count-1, 3)))
        return changed

    def killed(self, pool_id, guid, now):
        p = self.pools.setdefault(pool_id, Pool())
        p.live.pop(guid, None); p.last_kill_or_despawn = now
        if not p.live: p.next_check_at = now + self.respawn_estimate

    def can_visit(self, pool_id, now):
        return now >= self.pools.setdefault(pool_id, Pool()).next_check_at

    def snapshot(self):
        from dataclasses import asdict
        return {key: dict(asdict(p), respawn_estimated_at=(p.last_kill_or_despawn+self.respawn_estimate
                    if p.last_kill_or_despawn else None), respawn_scope='estimate only')
                for key,p in self.pools.items()}


def movement_budget(now, last_xp, move_seconds, return_seconds, reserve=10):
    remaining = 600-(now-last_xp)
    needed = max(0,move_seconds)+max(0,return_seconds)+reserve
    return {'allowed': remaining >= needed, 'remaining_noXP':remaining,
            'estimated_move':move_seconds,'estimated_safe_return':return_seconds,
            'needed_with_reserve':needed,'scope':'cost estimate, actual latency may differ'}
