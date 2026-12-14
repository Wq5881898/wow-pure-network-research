"""Bounded noncombat resampling around an unchanged contact implementation."""
import time


def contact(backend, anchor, remember, route, once, attempts=3, budget=18,
            clock=time.monotonic, record=None):
    started = clock()
    history = []
    for index in range(attempts):
        state = backend.drain()
        if state['self'].get('in_combat') is not False:
            return backend._contact_gate(seconds=0)  # no combat-time nav/chase
        begin = clock()
        gate = once(backend, anchor, remember, route, attempts=1, budget=budget)
        history.append({'attempt': index, 'duration': clock()-begin,
                        'actual_submitted': list(backend.submitted_position[:3]),
                        'gate': gate})
        if gate.get('ready'):
            # No report callback or blocking replan after final fresh gate.
            return dict(gate, noncombat_reconciliation=history)
        state = backend.drain()
        if state['self'].get('in_combat') is not False:
            return backend._contact_gate(seconds=0)
        if record:
            record(history[-1])
        if clock()-started >= budget:
            break
        backend._refresh_target()
    return dict(gate, noncombat_reconciliation=history)
