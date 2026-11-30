"""Resume a pure path builder by replaying completed queries, never movements.

The builder has no RPC/movement side effects. Cached geometry is not cached
safety: every lookup checkpoints, and the builder re-evaluates live risk.
"""
import time
from agent_wow_observed_nav import BatchYield,PlanningYield,NavCandidateUnavailable

def staged_build(backend,key,builder,*,clock=time.monotonic,max_batches=4,max_wall=9):
    observed=backend._nav
    if not hasattr(observed,'checkpoint'):
        return builder()  # explicitly offline/test backend
    store=getattr(backend,'_stage_geometry',None)
    if store is None or store['key']!=key:
        store={'key':key,'values':{},'failures':{}};backend._stage_geometry=store
    began=clock()
    def query(a,z):
        observed.checkpoint()
        q=(tuple(a),tuple(z))
        if q in store.get('failures',{}):raise NavCandidateUnavailable(store['failures'][q])
        if q not in store['values']:
            try:store['values'][q]=observed(a,z)
            except NavCandidateUnavailable as exc:
                store.setdefault('failures',{})[q]=str(exc)
                if len(store['failures'])>=2:raise PlanningYield('two distinct timed-out candidates; bounded local reselect')
                raise
        return store['values'][q]
    try:
        backend._nav=query
        for batch in range(max_batches):
            observed.checkpoint()
            if clock()-began>=max_wall:break
            observed.reset()
            try:return builder()
            except BatchYield:
                # Return control to normal observation between work units.
                observed.checkpoint()
                if hasattr(backend,'planning_stage_record'):
                    backend.planning_stage_record({'batch':batch,'cached_queries':len(store['values']),
                                                   'cursor':backend.cursor,'elapsed':clock()-began})
        raise PlanningYield('finite staged planner exhausted; retained prebound escape')
    finally:backend._nav=observed
