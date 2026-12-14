"""Separate resolvable combat/rest boundaries from terminal field stops."""
def boundary_action(dispatch_result):
    if dispatch_result=='continue':return 'continue'
    if dispatch_result in ('resolve_current_combat','recover_to_full_health','rest'):
        return 'resolve'
    return 'stop'
