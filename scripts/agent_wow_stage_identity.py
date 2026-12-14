"""Profile checks shared by stage preflight and standalone launch."""


def stage_identity_blockers(spec, db):
    identity = spec.get('character_profile') or {}
    checks = {
        'race': identity.get('race'),
        'class_id': identity.get('class_id'),
        'map': spec.get('map'),
    }
    return [f'character_{key}_mismatch:{db.get(key)}!={expected}'
            for key, expected in checks.items()
            if expected is not None and db.get(key) != expected]
