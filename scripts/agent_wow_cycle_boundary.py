"""Shared safe-boundary policy; last XP is never reset by travel/recovery."""
FAILED_TARGETS = {
    '17379391016515147329': 'multi r1 actual83 exit minimum17',
    '17379391016515147328': 'multi r1 actual94 exit minimum71',
    '17379391031262336395': 'roadpool r1 two actual100 exits89/67 without kill',
    '17379391031262338157': 'precise r1 actual100 exit minimum68; preserve failure despite later kill',
    '17379391031262339274': 'contract r1 actual97 exit minimum72; do not retry via TTL',
    '17379391031262340984': 'current r2 actual79 exit minimum59; persistent danger qualification',
    '17379391016515169313': 'arrival r1 actual84 exit minimum65; do not retry via TTL',
    '17379391031262342895': 'long18 r1 actual100 exit; later kill does not erase failure qualification',
}


def boundary(now, last_xp, started, level, health, max_health, combat, ghost,
             maintenance_seconds=1800):
    if ghost or health <= 0:
        return 'recovery_required'
    if combat is not False:
        return 'resolve_current_combat'
    if level >= 18:
        return 'level18_complete'
    if now-last_xp >= 600:
        return 'global_noXP600'
    if now-started >= maintenance_seconds:
        return 'maintenance1800' if maintenance_seconds==1800 else 'field_time_boundary'
    if health != max_health:
        return 'rest'
    return 'continue'
