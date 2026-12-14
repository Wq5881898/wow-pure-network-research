"""One post-unit dispatcher for all recovery and ordinary continuation paths."""
from agent_wow_cycle_boundary import boundary


def dispatch_after_unit(backend, monitor, record, save, now, move=None):
    state = backend.drain(); me = state['self']
    result = boundary(now(), monitor.last_progress, monitor.start, me['level'],
                      me['health'], me['max_health'], me.get('in_combat'), me.get('ghost'),
                      maintenance_seconds=getattr(monitor,'field_time_limit',1800))
    record.setdefault('dispatch_after_unit', []).append({
        'epoch': now(), 'lastXP': monitor.last_progress, 'result': result,
        'actualorigin': list(backend.submitted_position[:3]), 'cursor': backend.cursor,
        'movement_requested': move is not None})
    if result in ('global_noXP600','maintenance1800','field_time_boundary','level18_complete'):
        record['stop_reason'] = result; save(force=True); return False
    if result != 'continue':
        return False
    if move is not None:
        move()
    return True
