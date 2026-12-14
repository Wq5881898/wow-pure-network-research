"""Unified live neighbor risk policy (critter, reviewed neutral, active aggro & same-faction assist)."""
import math
from agent_wow_combat_control import estimated_position
from agent_wow_neighbor_kind import harmless_critter

VERIFIED_FRIENDLY_PAIRS = frozenset({
    (3300, 7),
    (5951, 31),
    (4166, 188),
    (12296, 188),
    (3501, 85),
    (3489, 29),
    (3682, 29),
    # Ashenvale · Splintertree Post & Warsong road Horde friendlies (verified acore_world)
    (12903, 85),
    (6028, 104),
    (15131, 29),
    (12196, 29),
    (12616, 29),
    (17355, 1074),
    (12724, 29),
    (12696, 104),
    (12737, 29),
    (11720, 104),
    (11829, 29),
    (12877, 29),
    (12720, 126),
    (12722, 68),
    (12723, 104),
    (12837, 104),
    (11656, 83),
    (11680, 83),
    (11681, 83),
    (11682, 83),
    (11683, 83),
    (11684, 83),
    (8016, 85),
    (8582, 125),
    (12718, 29),
    (11820, 29),
    (12862, 29),
    (11749, 104),
    (12867, 126),
    (25884, 83),
    (17100, 1604),
    (26520, 188),
    (16781, 35),
    (25994, 775),
    # Stranglethorn Vale · Nesingwary's Expedition & Grom'gol Base Camp friendlies (verified acore_world)
    (715, 35),
    (716, 35),
    (717, 35),
    (718, 35),
    (1064, 85),
    (1146, 29),
    (1147, 29),
    (1148, 29),
    (1149, 29),
    (1381, 29),
    (1382, 29),
    (1385, 29),
    (1387, 29),
    (1404, 29),
    (2464, 29),
    (2465, 29),
    (2483, 35),
    (2497, 126),
    (2519, 126),
    (2856, 29),
    (3149, 29),
    (3624, 29),
    (5814, 29),
    (7485, 29),
    (12137, 29),
    (15760, 35),
    (16094, 29),
    (16096, 85),
    (32823, 35),
    # Tanaris · Gadgetzan (Steamwheedle Cartel / Horde flight master / Spirit Healer, verified acore_world)
    (5411, 474),
    (8129, 474),
    (7733, 474),
    (7824, 29),
    (9460, 475),
    (21448, 475),
    (8661, 474),
    (7564, 474),
    (7804, 474),
    (7799, 474),
    (8124, 474),
    (8125, 474),
    (8126, 474),
    (8128, 474),
    (8131, 474),
    (4708, 474),
    (5594, 474),
    (6568, 474),
    (7407, 475),
    (7408, 475),
    (7583, 474),
    (7724, 475),
    (7763, 35),
    (7771, 474),
    (7876, 475),
    (8736, 474),
    (9985, 474),
    (11756, 474),
    (11758, 35),
    (14567, 1475),
    (14743, 474),
    (16014, 474),
    (16417, 35),
    (19859, 35),
    (19860, 35),
    (19861, 474),
    (20102, 35),
    (20278, 35),
    (28126, 35),
    (6491, 35),
    # Dustwallow Marsh · Brackenwall Village & Azshara · Valormok Horde friendlies (verified acore_world)
    (4884, 29),
    (4879, 29),
    (10361, 29),
    (3621, 29),
})

REVIEWED_NEUTRAL_BEASTS = frozenset({3248, 3426, 3463, 3466, 3818})


def evaluate(state, target, here, now, rows, attackers, caught_up, *, max_defend_level_delta=2, hostile_entries=None):
    records = []
    self_level = state['self']['level']
    for o in state['visible_objects']:
        if o.get('type_id') != 3 or o.get('health', 0) <= 0 or not o.get('movement') or o['guid'] == target['guid']:
            continue
        pos, source = estimated_position(o, now)
        tg = math.dist(pos[:3], target['position'])
        pg = math.dist(pos[:3], here)
        entry = o.get('entry')
        q = rows.get(entry, {})
        faction = q.get('faction')
        motion = o.get('server_motion') or {}
        if min(tg, pg) > 110 and o['guid'] not in attackers:
            continue
        block, reason = False, 'distant observation accepted for bounded field trial'
        extra = {}
        if not caught_up:
            block, reason = True, 'transport unknown'
        elif o['guid'] in attackers:
            block, reason = True, 'actual extra attacker'
        elif harmless_critter(o, q, attackers, caught_up):
            reason = 'authoritative type8 faction31 nonattacking critter'
        elif (entry, faction) in VERIFIED_FRIENDLY_PAIRS:
            reason = 'verified critter/friendly'
        elif q.get('type') == 10:
            reason = 'non-combat trigger/unspecified unit'
        elif entry in REVIEWED_NEUTRAL_BEASTS and faction == 189 and q.get('rank') == 0 and o.get('rank', 0) == 0 and o.get('faction', 189) == 189:
            future, future_source = estimated_position(o, now + 2000)
            block = (
                source.startswith('unsupported')
                or future_source.startswith('unsupported')
                or min(tg, pg, math.dist(future[:3], here), math.dist(future[:3], target['position'])) < 8
            )
            reason = 'reviewed neutral wildlife; current and predicted adjacency'
        elif entry in (3244, 3246, 3242) and faction == 189:
            block, reason = tg < 8 or pg < 8, 'neutral adjacency'
        elif entry in (3255, 3256, 685, 686, 856) and faction == 48 and q.get('rank', 0) == 0 and o.get('rank', 0) == 0:
            future = estimated_position(o, now + 2000)[0][:3] if motion else pos[:3]
            future_pg = min(math.dist(pos[:3], here), math.dist(future, here))
            future_tg = min(math.dist(pos[:3], target['position']), math.dist(future, target['position']))
            aggro = max(5, min(45, 18 + o.get('level', 99) - self_level))
            helper = rows.get(target.get('entry'), {}).get('faction') == 48
            block = future_pg < aggro + 3 or (helper and future_tg < 13)
            reason = f'reviewed{entry} detection18+leveldelta/motion2s; faction48 assist only qualified same faction'
            extra = {
                'actual_aggro': aggro,
                'future_player_gap': future_pg,
                'future_target_gap': future_tg,
                'faction48_helper_qualified': helper,
            }
        elif entry in (3245, 3240, 3238, 3249) and faction == 14 and q.get('rank', 0) == 0 and o.get('rank', 0) == 0:
            future = estimated_position(o, now + 2000)[0][:3] if motion else pos[:3]
            future_pg = min(math.dist(pos[:3], here), math.dist(future, here))
            future_tg = min(math.dist(pos[:3], target['position']), math.dist(future, target['position']))
            aggro = max(5, min(45, 18 + o.get('level', 99) - self_level))
            helper = rows.get(target.get('entry'), {}).get('faction') == 14
            block = future_pg < aggro + 3 or (helper and future_tg < 13)
            reason = f'reviewed{entry} detection18+leveldelta/motion2s; conservative faction14 margin'
            extra = {
                'actual_aggro': aggro,
                'future_player_gap': future_pg,
                'future_target_gap': future_tg,
                'faction14_helper_qualified': helper,
            }
        elif entry in (3241, 3239, 3782, 3784, 681, 682, 683, 736, 1085) and faction == 16 and q.get('rank', 0) == 0 and o.get('rank', 0) == 0:
            future = estimated_position(o, now + 2000)[0][:3] if motion else pos[:3]
            future_pg = min(math.dist(pos[:3], here), math.dist(future, here))
            future_tg = min(math.dist(pos[:3], target['position']), math.dist(future, target['position']))
            aggro = max(5, min(45, 18 + o.get('level', 99) - self_level))
            helper = rows.get(target.get('entry'), {}).get('faction') == 16
            block = future_pg < aggro + 3 or (helper and future_tg < 13)
            reason = f'reviewed{entry} detection18+leveldelta/motion2s; faction16 assist only qualified same faction'
            extra = {
                'actual_aggro': aggro,
                'future_player_gap': future_pg,
                'future_target_gap': future_tg,
                'faction16_helper_qualified': helper,
            }
        elif entry == 3425:
            future = estimated_position(o, now + 2000)[0][:3]
            future_pg = min(math.dist(pos[:3], here), math.dist(future, here))
            future_tg = min(math.dist(pos[:3], target['position']), math.dist(future, target['position']))
            aggro = max(5, min(45, 18 + o.get('level', 99) - self_level)) + 3
            helper = target.get('entry') == 3425
            block = future_pg < aggro or (helper and future_tg < 13)
            reason = 'reviewed3425 active detection and samefaction10yd delay margin'
            extra = {'future_player_gap': future_pg, 'future_target_gap': future_tg}
        elif entry in (4127, 4128, 4129, 3825) and faction == 38 and q.get('rank', 0) == 0 and o.get('rank', 0) == 0:
            future = estimated_position(o, now + 2000)[0][:3] if motion else pos[:3]
            future_pg = min(math.dist(pos[:3], here), math.dist(future, here))
            future_tg = min(math.dist(pos[:3], target['position']), math.dist(future, target['position']))
            aggro = max(5, min(45, 18 + o.get('level', 99) - self_level))
            helper = rows.get(target.get('entry'), {}).get('faction') == 38
            block = future_pg < aggro + 3 or (helper and future_tg < 13)
            reason = f'reviewed{entry} detection18+leveldelta/motion2s; faction38 assist only qualified same faction'
            extra = {
                'actual_aggro': aggro,
                'future_player_gap': future_pg,
                'future_target_gap': future_tg,
                'faction38_helper_qualified': helper,
            }
        elif entry in (3810,) and faction == 44 and q.get('rank', 0) == 0 and o.get('rank', 0) == 0:
            future = estimated_position(o, now + 2000)[0][:3] if motion else pos[:3]
            future_pg = min(math.dist(pos[:3], here), math.dist(future, here))
            future_tg = min(math.dist(pos[:3], target['position']), math.dist(future, target['position']))
            aggro = max(5, min(45, 18 + o.get('level', 99) - self_level))
            helper = rows.get(target.get('entry'), {}).get('faction') == 44
            block = future_pg < aggro + 3 or (helper and future_tg < 13)
            reason = f'reviewed{entry} detection18+leveldelta/motion2s; faction44 assist only qualified same faction'
            extra = {
                'actual_aggro': aggro,
                'future_player_gap': future_pg,
                'future_target_gap': future_tg,
                'faction44_helper_qualified': helper,
            }
        else:
            if hostile_entries is not None and entry is not None and entry in rows and entry not in hostile_entries:
                if q.get('type') != 1:
                    block, reason = False, 'non-hostile non-beast npc'
                else:
                    future, future_source = estimated_position(o, now + 2000)
                    block = (
                        source.startswith('unsupported')
                        or future_source.startswith('unsupported')
                        or min(tg, pg, math.dist(future[:3], here), math.dist(future[:3], target['position'])) < 8
                    )
                    reason = 'neutral wildlife; current and predicted adjacency'
            else:
                o_lv = o.get('level')
                fightable_ordinary = (
                    isinstance(o_lv, (int, float))
                    and 1 <= o_lv <= self_level + int(max_defend_level_delta)
                    and q.get('rank', 0) == 0 and o.get('rank', 0) == 0
                )
                aggro = max(5, min(45, (18 if fightable_ordinary else 20) + (o_lv if isinstance(o_lv, (int, float)) else 99) - self_level))
                active = entry in (3415, 3243) and faction == 16
                future = estimated_position(o, now + 2000)[0] if motion else pos
                future_pg = math.dist(future[:3], here)
                future_tg = math.dist(future[:3], target['position'])
                if active:
                    block = min(pg, future_pg) < aggro + 3 or min(tg, future_tg) < 13
                    reason = 'near active aggro or10yd assistance with delay margin'
                elif fightable_ordinary:
                    t_faction = rows.get(target.get('entry'), {}).get('faction')
                    same_faction = faction is not None and faction == t_faction
                    block = min(pg, future_pg) < aggro + 3 or (same_faction and min(tg, future_tg) < 13)
                    reason = 'unreviewed fightable ordinary mob; detection18+leveldelta/motion2s'
                    extra = {
                        'actual_aggro': aggro,
                        'future_player_gap': min(pg, future_pg),
                        'future_target_gap': min(tg, future_tg),
                        'same_faction_helper': same_faction,
                    }
                elif min(pg, tg) < 30:
                    block, reason = True, 'near unreviewed qualification'
        row = {
            'neighbor': o['guid'],
            'entry': entry,
            'level': o.get('level'),
            'target': target['position'],
            'player': here,
            'neighbor_model': pos[:3],
            'target_gap': tg,
            'player_gap': pg,
            'blocked': block,
            'reason': reason,
            'motion': motion,
            'source': source,
        }
        row.update(extra)
        records.append(row)
    return records
