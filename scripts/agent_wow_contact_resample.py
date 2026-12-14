"""Finite noncombat landing resampling; no planning after a successful gate."""
import math
import time


def resample(backend,anchor,remember,route,once,reference_changed,*,attempts=3,
             budget=18,clock=time.monotonic):
    began=None;history=[];last=None
    def bound(escape):
        if math.dist(escape['origin'],backend.submitted_position[:3])>.15:
            raise RuntimeError('resample escape actualorigin mismatch')
        remember(escape)
    for index in range(min(3,attempts)):
        state=backend.drain()
        from agent_wow_attackers import active_attackers
        if state['self'].get('in_combat') is not False or active_attackers(state,'9'):
            return {'ready':False,'reason':'actual combat; existing-route reconcile required'}
        try:
            gate=once(backend,anchor,bound,route,attempts=1,budget=budget)
        except reference_changed as exc:
            # Long initial staging is not the final correction budget.
            # Start that budget only after its actual landing is known.
            if began is None:began=clock()
            last=str(exc);history.append({'attempt':index,'actualorigin':list(backend.submitted_position[:3]),'reason':last})
            if clock()-began>=budget:break
            continue
        if gate.get('ready'):
            return gate  # no drain/nav/report callback after final freshgate
        if began is None:began=clock()
        last=gate.get('reason','contact unavailable')
        if clock()-began>=budget:break
    return {'ready':False,'reason':last or 'bounded final resampling exhausted','resamples':history}
