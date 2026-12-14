"""Finite cooling wait, with unchanged global XP clock and fresh safety checks."""
def wait_plan(now,last_xp,pool_memory,move_seconds,far_seconds,roundtrip_seconds):
    due=min((p.next_check_at for p in pool_memory.pools.values()),default=now)
    wait=max(0,due-now)
    remaining=600-(now-last_xp)
    allowed=(move_seconds+wait+far_seconds+40+20<remaining
             and move_seconds+wait<roundtrip_seconds)
    return {'allowed':allowed,'due':due,'wait_seconds':wait,'remaining_noXP':remaining,
            'move_estimate':move_seconds,'far_estimate':far_seconds,
            'reason':'bounded near wait cheaper than roundtrip' if allowed else 'wait/time/risk budget not useful'}


def wait_until(backend,due,last_xp,field_deadline,safe,record,now,sleep,
               remaining_cost=0,ready=None,progress_guard=None):
    while True:
        state=backend.drain();t=now();me=state.get('self') or {}
        if t>=field_deadline or (t>=last_xp+600 and not(progress_guard and progress_guard.active(t,last_xp))) or (progress_guard is None and t+remaining_cost>=last_xp+600):
            return 'time_boundary'
        if not safe(state,list(backend.submitted_position[:3])):
            return 'recovery_required'
        if ready and ready(state):return 'early_candidate'
        record({'phase':'pool_wait','epoch':t,'due':due,'lastXP':last_xp,
                'actual':list(backend.submitted_position[:3]),'cursor':backend.cursor,
                'health':me.get('health'),'combat':me.get('in_combat')})
        if t>=due:return 'due'
        sleep(min(2,max(.05,due-t)))
