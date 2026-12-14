"""Reviewed, opt-in responses to a confirmed three-attacker Jadefire encounter."""
import math
from dataclasses import dataclass, replace

from agent_wow_attackers import active_attackers, directed_attacker_ids

STAGE = '54_56_felwood_jadefire_run'


@dataclass(frozen=True)
class Profile:
    entries: tuple[int, ...]
    min_hp_ratio: float
    retreat_ratio: float
    potion_ratio: float
    burst: bool


PROFILES = {
    'mixed_arms_burst': Profile((7107, 7108, 7111), .80, .08, .55, True),
    'double_betrayer_burst': Profile((7108, 7108, 7111), .90, .08, .55, True),
    'mixed_retreat': Profile((7107, 7108, 7111), 1., 1., 0., False),
    'double_betrayer_retreat': Profile((7108, 7108, 7111), 1., 1., 0., False),
}


def load_profiles(spec):
    config = spec.get('jadefire_three_response')
    if config is None:
        return {}
    if spec.get('stage_id') != STAGE or spec.get('map') != 1 or not isinstance(config, dict):
        raise ValueError('three-attacker response requires the Jadefire stage')
    if type(config.get('resume_in_field', False)) is not bool:
        raise ValueError('Jadefire resume_in_field must be a boolean')
    enabled = config.get('profiles')
    if not isinstance(enabled, list) or not all(isinstance(n, str) and n in PROFILES for n in enabled):
        raise ValueError('unknown Jadefire response profile')
    overrides = config.get('overrides', {})
    if not isinstance(overrides, dict) or overrides.keys() - set(enabled):
        raise ValueError('Jadefire overrides must refer to enabled profiles')
    routes = {}
    for name in enabled:
        profile = PROFILES[name]
        opts = overrides.get(name, {})
        if (not isinstance(opts, dict) or opts.keys() - {'min_hp_ratio', 'retreat_ratio', 'potion_ratio'}
                or any(type(v) not in (int, float) or not 0 <= v <= 1 for v in opts.values())):
            raise ValueError(f'invalid ratios for {name}')
        profile = replace(profile, **opts)
        if profile.burst and (profile.min_hp_ratio <= profile.retreat_ratio
                              or (profile.potion_ratio and profile.potion_ratio <= profile.retreat_ratio)):
            raise ValueError(f'inconsistent health thresholds for {name}')
        if profile.entries in routes:
            raise ValueError('duplicate Jadefire response for the same pack')
        routes[profile.entries] = (name, profile)
    return routes


def select_profile(routes, state, guid, here, escape, anchor, rows, *, full_at_start):
    if not routes or not full_at_start:
        return None
    me = state.get('self') or {}
    hp, max_hp = me.get('health', 0), me.get('max_health', 0)
    if (me.get('in_combat') is not True or me.get('ghost') or not hp or not max_hp
            or (state.get('transport_poll') or {}).get('caught_up') is not True or state.get('errors')
            or not escape or not escape.get('points') or not escape.get('origin') or not escape.get('safe_anchor')
            or math.dist(here, escape['origin']) > .15 or math.dist(anchor, escape['safe_anchor']) > .15):
        return None
    ids = directed_attacker_ids(state, guid)
    if len(ids) != 3:
        return None
    actors = active_attackers(state, guid)
    if {u['guid'] for u in actors} != ids:
        return None
    if any(u.get('rank', rows.get(u.get('entry'), {}).get('rank')) != 0
           or not u.get('movement') or not 52 <= (u.get('level') or 0) <= 54 for u in actors):
        return None
    result = routes.get(tuple(sorted(u.get('entry', 0) for u in actors)))
    if not result or (result[1].burst and hp < max_hp * result[1].min_hp_ratio):
        return None
    return (*result, actors)
