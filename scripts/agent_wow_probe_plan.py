"""A pool probe owns its route and due; evidence is consumed once per plan."""
from dataclasses import dataclass, asdict
import math
from agent_wow_probe_evidence import signature


@dataclass(frozen=True)
class ProbePlan:
    pool_id: str
    due: float
    route_id: str
    actualorigin: tuple
    estimated_travel: float
    estimated_return: float
    reason: str
    evidence_epoch: float
    evidence_signature: str = ''
    estimated_fight: float = 40
    reserve: float = 20

    def record(self): return asdict(self)


class ProbeScheduler:
    def __init__(self, minimum_interval=30):
        self.minimum_interval=minimum_interval
        self.completed={}
        self.evidence={}
        self.blocked={}
        self.target_sets={}
        self.progress_guard=None
        self.field_deadline=float('inf')

    def observe(self, pool_id, candidates, risks=()):
        self.evidence[pool_id]=signature(candidates,risks)
        self.target_sets[pool_id]=tuple(sorted(o['guid'] for o in candidates))

    def block(self, pool_id, now, reason, cooldown=180):
        self.blocked[pool_id]={'signature':self.evidence.get(pool_id),
                               'targets':self.target_sets.get(pool_id,()),
                               'retry_at':now+cooldown,'reason':reason}

    def choose(self, memory, routes, here, now, last_xp, travel_cost):
        plans=[]
        for route in routes:
            key=route['route_id'];pool=memory.pools.get(key)
            if pool is None:continue
            previous=self.completed.get(key)
            evidence=pool.last_observed_at
            fingerprint=self.evidence.get(key,signature(list(dict(v,guid=g) for g,v in pool.live.items()),()))
            blocked=self.blocked.get(key)
            # A moving target does not prove a previously rejected approach
            # corridor is clear. New targets may justify a different approach;
            # the same target needs cooldown or explicit reviewed clearance.
            if blocked and (fingerprint==blocked['signature'] or
                            self.target_sets.get(key)==blocked.get('targets')) and now<blocked['retry_at']:
                continue
            if previous and fingerprint==previous.get('signature') and now<previous['completed_at']+180:
                continue
            if previous and evidence<=previous['evidence_epoch']:
                continue  # no repeated probe of the same consumed evidence
            due=max(pool.next_check_at, previous['completed_at']+self.minimum_interval if previous else now)
            move,back=travel_cost(route)
            wait=max(0,due-now)
            if self.progress_guard is not None:
                # Far route remains required, but is not a progress TTL.
                if not math.isfinite(back) or back<0:continue
                if not self.progress_guard.permit(now,last_xp,due,move,40,self.field_deadline,
                                                  known_spawn=bool(pool.last_kill_or_despawn)):continue
            elif wait+move+back+40+20>=600-(now-last_xp):continue
            plans.append(ProbePlan(key,due,key,tuple(here),move,back,
                                   'material evidence or bounded retry; reviewed surface dispatch',evidence,fingerprint))
        return min(plans,key=lambda p:(max(0,p.due-now)+p.estimated_travel,p.pool_id)) if plans else None

    def validate(self, plan, here, now, last_xp, state):
        if not plan or math.dist(plan.actualorigin,here)>.15:return False
        me=state.get('self') or {}
        if (me.get('in_combat') is not False or me.get('ghost')
                or not state.get('transport_poll',{}).get('caught_up')):return False
        if self.progress_guard is not None:
            return self.progress_guard.permit(now,last_xp,plan.due,plan.estimated_travel,
                                              plan.estimated_fight,self.field_deadline,known_spawn=False)
        return (max(0,plan.due-now)+plan.estimated_travel+plan.estimated_return
                +plan.estimated_fight+plan.reserve<600-(now-last_xp))

    def complete(self, plan, memory, now, live_candidates):
        # An actual caught-up observation (including empty) is required by caller.
        memory.observe(plan.pool_id,now,live_candidates)
        pool=memory.pools[plan.pool_id]
        pool.next_check_at=max(pool.next_check_at,now+self.minimum_interval)
        fingerprint=self.evidence.get(plan.pool_id,signature(live_candidates,()))
        self.completed[plan.pool_id]={'completed_at':now,'evidence_epoch':pool.last_observed_at,
                                      'signature':fingerprint}
        if self.progress_guard is not None:self.progress_guard.completed(now,live_candidates)
