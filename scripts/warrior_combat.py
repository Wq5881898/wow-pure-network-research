"""Warrior combat rotation, commit-to-kill policy, and retreat Hamstring.

Tracks learned spells, self/target auras, GCD, cooldowns, and swing queue
strictly from captured inbound server packets. Never alters transport/identity/
extra-attacker safety gates.
"""
import base64
import math
import struct
import time

from agent_wow_attackers import active_attackers, directed_attacker_ids
from agent_wow_spell_cast_evidence import decode_spell
from warrior_shout import aura_records

# Spell IDs (WotLK 3.3.5a Spell.dbc verified against local server)
BATTLE_STANCE = 2457
FORM_BATTLE_STANCE = 17
BATTLE_SHOUT_RANKS = (11549, 6192, 5242, 6673)
HEROIC_STRIKE_RANKS = (11565, 11564, 1608, 285, 284, 78)
REND_RANKS = (11572, 6548, 6547, 6546, 772)
EXECUTE_RANKS = (20660, 20658, 5308)
MORTAL_STRIKE_RANKS = (12294,)
VICTORY_RUSH = 34428
VICTORIOUS_AURA = 32216
TASTE_FOR_BLOOD_AURA = 60503
OVERPOWER = 7384
EXECUTE = 5308
BLOODRAGE = 2687
BLOOD_FURY = 20572
HAMSTRING = 1715
IMP_HS_TALENT_SPELLS = {12282: 10, 12663: 20, 12664: 30}  # rage*10 reduction

DEFAULT_EXECUTE_HP = 80
DEFAULT_EXECUTE_RATIO = 0.25
EXECUTE_MIN_TARGET_HP = 35


def decode_initial_spells(raw):
    """Parse SMSG_INITIAL_SPELLS (0x12A) into a set of learned spell IDs."""
    if len(raw) < 3:
        return set()
    _talent_spec, count = struct.unpack_from('<BH', raw, 0)
    if len(raw) < 3 + count * 6:
        return set()
    return {struct.unpack_from('<I', raw, 3 + i * 6)[0] for i in range(count)}


def decode_learned_spell(raw):
    """Parse SMSG_LEARNED_SPELL (0x12B) into spell ID or None."""
    if len(raw) < 4:
        return None
    return struct.unpack_from('<I', raw, 0)[0]


def decode_talents_info(raw):
    """Parse SMSG_TALENTS_INFO (0x4C0) for player talent state."""
    if len(raw) < 7:
        raise ValueError('truncated SMSG_TALENTS_INFO')
    pet = raw[0]
    if pet:
        return {'pet': True}
    free_points, spec_count, active_spec = struct.unpack_from('<IBB', raw, 1)
    off = 7
    specs = []
    for _ in range(spec_count):
        if off >= len(raw):
            raise ValueError('truncated talent spec')
        t_count = raw[off]
        off += 1
        talents = {}
        for _ in range(t_count):
            if off + 5 > len(raw):
                raise ValueError('truncated talent entry')
            tid, rank = struct.unpack_from('<IB', raw, off)
            off += 5
            talents[tid] = rank
        if off >= len(raw):
            raise ValueError('truncated glyph count')
        g_count = raw[off]
        off += 1
        glyphs = []
        for _ in range(g_count):
            if off + 2 > len(raw):
                raise ValueError('truncated glyph entry')
            glyphs.append(struct.unpack_from('<H', raw, off)[0])
            off += 2
        specs.append({'talents': talents, 'glyphs': glyphs})
    return {
        'pet': False,
        'free_points': free_points,
        'spec_count': spec_count,
        'active_spec': active_spec,
        'specs': specs,
    }


def self_shapeshift_form(state, self_guid='9'):
    """Extract UNIT_FIELD_BYTES_2 byte 3 (shapeshift form; 17=Battle, 19=Berserker)."""
    val = None
    for event in state.get('event_log', []):
        if event.get('guid') == self_guid:
            f = event.get('fields')
            if f and '122' in f:
                val = f['122']
    if val is None:
        return None
    return (int(val) >> 24) & 0xFF


def commit_to_kill_allowed(state, target, health_floor, *,
                           execute_hp=DEFAULT_EXECUTE_HP,
                           execute_ratio=DEFAULT_EXECUTE_RATIO,
                           self_guid='9',
                           max_attackers=2):
    """Decide whether to finish the mob instead of retreating at low HP.

    High-priority survival rule: when our HP drops at or below ``health_floor``
    during an active single-target fight, DO NOT stop attacking and run away if EITHER:
      1. The target is in execute range (HP <= execute_hp or <= execute_ratio of max HP), OR
      2. The target's remaining HP is strictly less than our remaining HP.
    When facing 2..max_attackers simultaneous attackers, only finish if the primary target
    is in strict execute range and self HP retains survivability margin.
    """
    me = (state or {}).get('self') or {}
    self_hp = me.get('health')
    if not isinstance(self_hp, (int, float)) or self_hp <= 0 or me.get('ghost'):
        return False, {'reason': 'self_dead_or_ghost', 'self_hp': self_hp}
    attackers = directed_attacker_ids(state, self_guid)
    limit = max(1, int(max_attackers))
    if len(attackers) > limit:
        return False, {'reason': 'multi_attacker_no_commit', 'self_hp': int(self_hp), 'attackers': sorted(attackers)}
    if not target or not target.get('health_transmitted', True):
        return False, {'reason': 'target_health_unknown', 'self_hp': int(self_hp)}
    target_hp = target.get('health')
    if not isinstance(target_hp, (int, float)) or target_hp <= 0:
        return False, {'reason': 'target_not_alive', 'self_hp': int(self_hp), 'target_hp': target_hp}

    self_hp = int(self_hp)
    max_hp = int(me.get('max_health') or self_hp or 1)
    target_hp = int(target_hp)
    target_max = int(target.get('max_health') or 0)
    if len(attackers) >= 2:
        strict_exec = (target_hp <= execute_hp) or (
            target_max > 0 and target_hp <= target_max * min(0.20, execute_ratio)
        )
        survivable_2v1 = self_hp > max(120, int(round(max_hp * 0.12)))
        detail = {
            'self_hp': self_hp,
            'max_hp': max_hp,
            'target_hp': target_hp,
            'target_max_hp': target_max,
            'health_floor': health_floor,
            'attackers': sorted(attackers),
            'in_execute': strict_exec,
        }
        if strict_exec and survivable_2v1:
            return True, {**detail, 'reason': 'multi_attacker_execute_finish'}
        return False, {**detail, 'reason': 'multi_attacker_no_commit'}
    in_execute = (target_hp <= execute_hp) or (
        target_max > 0 and target_hp <= target_max * execute_ratio
    )
    hp_advantage = target_hp < self_hp
    detail = {
        'self_hp': self_hp,
        'target_hp': target_hp,
        'target_max_hp': target_max,
        'health_floor': health_floor,
        'execute_hp': execute_hp,
        'execute_ratio': execute_ratio,
        'in_execute': in_execute,
        'hp_advantage': hp_advantage,
    }
    if in_execute and hp_advantage:
        return True, {**detail, 'reason': 'execute_range_and_hp_advantage'}
    if in_execute:
        return True, {**detail, 'reason': 'execute_range'}
    if hp_advantage:
        return True, {**detail, 'reason': 'target_hp_below_self'}
    return False, {**detail, 'reason': 'retreat_required'}


def should_override_low_hp_stop(state, target, proof_state, health_floor, *,
                                execute_hp=DEFAULT_EXECUTE_HP,
                                execute_ratio=DEFAULT_EXECUTE_RATIO,
                                self_guid='9',
                                max_attackers=2):
    """Gate low-HP commit-to-kill without ever suppressing non-HP safety stops."""
    reasons = getattr(proof_state, 'reasons', None)
    if getattr(proof_state, 'recovery_required', False):
        if not reasons or tuple(reasons) != ('actual100',):
            return False, {
                'reason': 'non_hp_recovery_required',
                'non_hp_reasons': list(reasons) if reasons else ['opaque_recovery_required'],
            }
    return commit_to_kill_allowed(
        state, target, health_floor,
        execute_hp=execute_hp, execute_ratio=execute_ratio,
        self_guid=self_guid, max_attackers=max_attackers,
    )


def post_kill_low_hp_safe(state, terminal, self_guid='9'):
    """True if a kill finished at <=100 HP cleanly out of combat with no other risks."""
    if getattr(terminal, 'terminal', None) != 'dead':
        return False
    non_hp_reasons = tuple(r for r in getattr(terminal, 'reasons', ()) if r != 'actual100')
    if non_hp_reasons:
        return False
    me = (state or {}).get('self') or {}
    if me.get('ghost') or (me.get('health') or 0) <= 0:
        return False
    if me.get('in_combat') is not False:
        return False
    if directed_attacker_ids(state, self_guid):
        return False
    if state.get('errors') or not (state.get('transport_poll') or {}).get('caught_up'):
        return False
    return True


class WarriorCombat:
    """Stateful incremental warrior rotation controller over bridge.cast_warrior_spell."""

    def __init__(self, backend, *, clock=time.monotonic, learned_spells=None,
                 self_guid='9', use_blood_fury=True, use_bloodrage=True,
                 use_heroic_strike=True, use_rend=True, use_battle_shout=True,
                 use_victory_rush=True, use_overpower=True, use_execute=True,
                 use_retreat_hamstring=True):
        self.backend = backend
        self.clock = clock
        self.self_guid = str(self_guid)
        self.learned_spells = set(learned_spells or ())
        self.use_blood_fury = use_blood_fury
        self.use_bloodrage = use_bloodrage
        self.use_heroic_strike = use_heroic_strike
        self.use_rend = use_rend
        self.use_battle_shout = use_battle_shout
        self.use_victory_rush = use_victory_rush
        self.use_overpower = use_overpower
        self.use_execute = use_execute
        self.use_retreat_hamstring = use_retreat_hamstring

        self.cursor = 0
        self.counter = 0
        self.shapeshift = None
        self.auras = {}  # guid -> {slot: {'spell': int, 'caster': str|None, 'expires': float}}
        self.gcd_until = 0.0
        self.blood_fury_cd_until = 0.0
        self.bloodrage_cd_until = 0.0
        self.hs_queued = False
        self.hs_queued_at = -100.0
        self.overpower_target = None
        self.overpower_until = 0.0
        self.last_cast_by_spell = {}
        self.last_hamstring_attempt = {}  # target_guid -> mono_time
        self.last_incoming_melee = {}  # attacker_guid -> mono_time
        self.last_incoming_spell_cast = {}  # attacker_guid -> mono_time
        self.pending_rage_spend = 0
        self.pending_rage_until = 0.0
        self.pending_rage_seen_go = False
        self.dead_targets = set()
        self.stats = {
            'dispatches': {},
            'go_hits': {},
            'go_misses': {},
            'cast_failed': {},
            'retreat_hamstrings': 0,
        }
        self.records = []

    def _bump(self, bucket, spell):
        key = str(spell)
        self.stats[bucket][key] = self.stats[bucket].get(key, 0) + 1

    def _highest(self, ranks):
        for sid in ranks:
            if sid in self.learned_spells:
                return sid
        return None

    def heroic_strike_cost(self):
        reduction = max((red for sid, red in IMP_HS_TALENT_SPELLS.items()
                         if sid in self.learned_spells), default=0)
        return max(100, 150 - reduction)

    def _apply_aura_packet(self, opcode, payload, now):
        rows = aura_records(payload)
        if opcode == 0x495:
            # SMSG_AURA_UPDATE_ALL (0x495) replaces the full aura table for this unit;
            # SMSG_AURA_UPDATE (0x496) is an incremental single/partial slot update.
            from agent_wow_worldstate import Reader
            guid = Reader(payload).guid()
            self.auras[guid] = {}
        for row in rows:
            guid = row['guid']
            slot = row['slot']
            unit_auras = self.auras.setdefault(guid, {})
            if row['spell'] == 0:
                unit_auras.pop(slot, None)
            else:
                dur_ms = row.get('duration')
                expires = (now + dur_ms / 1000.0) if isinstance(dur_ms, int) and dur_ms > 0 else (now + 3600.0)
                unit_auras[slot] = {
                    'spell': row['spell'],
                    'caster': row.get('caster'),
                    'expires': expires,
                }

    def update(self, state):
        now = self.clock()
        max_seq = self.cursor
        for event in state.get('event_log', []):
            seq = event.get('sequence', 0)
            if seq <= self.cursor:
                continue
            if seq > max_seq:
                max_seq = seq
            if event.get('guid') == self.self_guid:
                f = event.get('fields')
                if f:
                    if '122' in f:
                        self.shapeshift = (int(f['122']) >> 24) & 0xFF
                    if '26' in f and self.pending_rage_seen_go:
                        self.pending_rage_spend = 0
                        self.pending_rage_seen_go = False
            kind = event.get('kind')
            if kind == 'attacker_state':
                atk = event.get('attack') or {}
                if (atk.get('overkill') or 0) > 0 and atk.get('target_guid'):
                    self.dead_targets.add(str(atk['target_guid']))
                if atk.get('attacker_guid') == self.self_guid:
                    # Any outgoing melee swing consumes a queued Heroic Strike.
                    self.hs_queued = False
                    if atk.get('victim_state') == 2:  # VICTIMSTATE_DODGE
                        self.overpower_target = atk.get('target_guid')
                        self.overpower_until = now + 4.5
                elif (atk.get('target_guid') == self.self_guid
                      and atk.get('attacker_guid')):
                    # Incoming melee swing proves the attacker is in melee reach
                    # even when its cached movement position is stale.
                    self.last_incoming_melee[str(atk['attacker_guid'])] = now
                continue
            op = event.get('opcode')
            if op is None:
                continue
            b64 = event.get('payload_base64')
            if not b64:
                continue
            try:
                raw = base64.b64decode(b64)
            except ValueError:
                continue
            if op == 0x12a:
                self.learned_spells.update(decode_initial_spells(raw))
            elif op == 0x12b:
                sid = decode_learned_spell(raw)
                if sid:
                    self.learned_spells.add(sid)
            elif op in (0x495, 0x496):
                try:
                    self._apply_aura_packet(op, raw, now)
                except Exception:
                    pass
            elif op in (0x130, 0x131, 0x132, 0x133):
                try:
                    dec = decode_spell(op, raw)
                except Exception:
                    continue
                if not dec:
                    continue
                spell = dec.get('spell')
                caster = dec.get('caster', self.self_guid)
                if caster != self.self_guid:
                    if op == 0x131 and (dec.get('cast_time_ms') or 0) > 0:
                        self.last_incoming_spell_cast[str(caster)] = now
                    elif op == 0x132 and self.self_guid in (dec.get('hits') or ()):
                        self.last_incoming_spell_cast[str(caster)] = now
                    continue
                if op == 0x131:
                    continue
                if op == 0x132:
                    if spell == BLOOD_FURY:
                        self.blood_fury_cd_until = now + 120.0
                    elif spell == BLOODRAGE:
                        self.bloodrage_cd_until = now + 60.0
                    if spell in HEROIC_STRIKE_RANKS:
                        self.hs_queued = False
                    if spell == OVERPOWER:
                        self.overpower_until = 0.0
                    if (self.pending_rage_spend > 0
                            and spell not in HEROIC_STRIKE_RANKS
                            and spell not in (BLOOD_FURY, BLOODRAGE)):
                        self.pending_rage_seen_go = True
                    if dec.get('misses'):
                        self._bump('go_misses', spell)
                    else:
                        self._bump('go_hits', spell)
                elif op in (0x130, 0x133):
                    self._bump('cast_failed', spell)
                    if spell in HEROIC_STRIKE_RANKS:
                        self.hs_queued = False
                    elif spell == BLOOD_FURY and dec.get('reason') == 67:
                        # SPELL_FAILED_NOT_READY: back off Blood Fury check
                        self.blood_fury_cd_until = max(self.blood_fury_cd_until, now + 15.0)
                    elif spell == BLOODRAGE and dec.get('reason') == 67:
                        self.bloodrage_cd_until = max(self.bloodrage_cd_until, now + 15.0)
                    elif spell == OVERPOWER:
                        self.overpower_until = 0.0
                    if op == 0x130 and spell not in HEROIC_STRIKE_RANKS and spell not in (BLOOD_FURY, BLOODRAGE):
                        self.pending_rage_spend = 0
                        self.pending_rage_seen_go = False
                        if dec.get('reason') != 67:
                            self.gcd_until = 0.0
        self.cursor = max_seq
        return state

    def has_aura(self, guid, spell_ids, now=None, *, caster=None, margin=0.0):
        now = self.clock() if now is None else now
        if isinstance(spell_ids, int):
            spell_ids = (spell_ids,)
        for aura in self.auras.get(str(guid), {}).values():
            if aura['spell'] in spell_ids and aura['expires'] > now + margin:
                if caster is None or aura.get('caster') in (None, str(caster)):
                    return True
        return False

    def has_battle_shout(self, now=None, margin=10.0):
        return self.has_aura(self.self_guid, BATTLE_SHOUT_RANKS, now, margin=margin)

    def has_victorious(self, now=None):
        return self.has_aura(self.self_guid, VICTORIOUS_AURA, now, margin=0.2)

    def has_rend(self, target_guid, now=None):
        return self.has_aura(target_guid, REND_RANKS, now, caster=self.self_guid, margin=1.0)

    def has_hamstring(self, target_guid, now=None):
        return self.has_aura(target_guid, HAMSTRING, now, caster=self.self_guid, margin=1.5)

    def _dispatch(self, spell, target_guid, *, gcd=False, reason='', rage_cost=0):
        now = self.clock()
        self.counter = (self.counter + 1) % 256
        params = {'spell': int(spell), 'targetGuid': str(target_guid or 0), 'castCount': self.counter}
        reply = self.backend.rpc('bridge.cast_warrior_spell', params)
        self.last_cast_by_spell[spell] = now
        if gcd:
            self.gcd_until = now + 1.55
        if rage_cost > 0 and 'error' not in (reply or {}):
            self.pending_rage_spend += int(rage_cost)
            self.pending_rage_until = now + 0.8
            self.pending_rage_seen_go = False
        self._bump('dispatches', spell)
        rec = {
            'epoch': time.time(),
            'spell': int(spell),
            'target_guid': str(target_guid or 0),
            'reason': reason,
            'ok': 'error' not in (reply or {}),
        }
        if 'error' in (reply or {}):
            rec['error'] = reply['error']
        if len(self.records) < 400:
            self.records.append(rec)
        return rec

    def _stance_ok(self):
        # Battle Stance (17) or Berserker Stance (19); allow None only before first field update
        return self.shapeshift in (None, FORM_BATTLE_STANCE, 19)

    def ensure_battle_stance(self, state):
        """Ensure Battle Stance (2457 / form 17) is active; re-apply if missing."""
        self.update(state)
        me = (state or {}).get('self') or {}
        if me.get('ghost') or (me.get('health') is not None and (me.get('health') or 0) <= 0):
            return None
        if state and state.get('errors'):
            return None
        if self.shapeshift == FORM_BATTLE_STANCE:
            return None
        if self.learned_spells and BATTLE_STANCE not in self.learned_spells:
            return None
        now = self.clock()
        if now - self.last_cast_by_spell.get(BATTLE_STANCE, -100) < 2.0:
            return None
        return self._dispatch(BATTLE_STANCE, '0', gcd=False, reason='ensure_battle_stance')

    def _effective_rage(self, me, now):
        if now >= self.pending_rage_until:
            self.pending_rage_spend = 0
            self.pending_rage_seen_go = False
        powers = me.get('powers') or []
        raw_rage = int(powers[1]) if len(powers) > 1 else 0
        return max(0, raw_rage - self.pending_rage_spend)

    def tick_combat(self, state, target, distance):
        """Called every ~200ms during an active melee fight."""
        self.update(state)
        me = (state or {}).get('self') or {}
        if me.get('ghost') or (me.get('health') or 0) <= 0:
            return []
        if not target or (target.get('health') or 0) <= 0:
            return []
        t_guid = str(target['guid'])
        if t_guid in self.dead_targets:
            return []
        if state.get('errors') or not (state.get('transport_poll') or {}).get('caught_up'):
            return []
        if not math.isfinite(distance) or distance > 5.5:
            return []

        dispatched = []
        if self.shapeshift != FORM_BATTLE_STANCE:
            rec = self.ensure_battle_stance(state)
            if rec is not None:
                dispatched.append(rec)
        if not self._stance_ok():
            return dispatched

        now = self.clock()
        rage = self._effective_rage(me, now)
        t_hp = int(target['health'])
        t_max = int(target.get('max_health') or 0)
        self_hp = int(me['health'])
        self_max = int(me.get('max_health') or 0)

        # 1. Off-GCD: Blood Fury (0 rage, 2-min CD) & Bloodrage (0 rage, 1-min CD) on healthy pull
        if (self.use_blood_fury and BLOOD_FURY in self.learned_spells
                and now >= self.blood_fury_cd_until
                and now - self.last_cast_by_spell.get(BLOOD_FURY, -100) >= 3.0
                and t_hp >= 200 and self_hp >= 220):
            dispatched.append(self._dispatch(BLOOD_FURY, 0, gcd=False, reason='blood_fury_burst'))
        if (self.use_bloodrage and BLOODRAGE in self.learned_spells
                and now >= self.bloodrage_cd_until
                and now - self.last_cast_by_spell.get(BLOODRAGE, -100) >= 3.0
                and rage < 200 and t_hp >= 220
                and self_hp >= max(300, int(self_max * 0.70))):
            dispatched.append(self._dispatch(BLOODRAGE, 0, gcd=False, reason='bloodrage_opener'))

        # 2. GCD priority: Victory Rush -> Execute (<20% HP) -> Battle Shout -> Overpower -> Rend -> Mortal Strike
        bs_spell = self._highest(BATTLE_SHOUT_RANKS) if self.use_battle_shout else None
        rend_spell = self._highest(REND_RANKS) if self.use_rend else None
        hs_spell = self._highest(HEROIC_STRIKE_RANKS) if self.use_heroic_strike else None
        exec_spell = self._highest(EXECUTE_RANKS) if self.use_execute else None
        ms_spell = self._highest(MORTAL_STRIKE_RANKS)
        hs_cost = self.heroic_strike_cost()
        if self.hs_queued and now - self.hs_queued_at >= 4.2:
            self.hs_queued = False
        need_bs = bool(bs_spell and not self.has_battle_shout(now, margin=10.0))
        need_rend = bool(rend_spell and t_hp >= 150 and not self.has_rend(t_guid, now))
        op_ready = bool(
            (self.overpower_target == t_guid and now < self.overpower_until)
            or self.has_aura(self.self_guid, (TASTE_FOR_BLOOD_AURA,), now, margin=0.2)
        )
        # Exact AzerothCore Unit.cpp:631 AURA_STATE_HEALTHLESS_20_PERCENT: HealthBelowPct(20) => hp*100 < max*20
        need_execute = bool(
            exec_spell
            and t_max > 0 and t_hp * 100 < t_max * 20
            and t_hp >= EXECUTE_MIN_TARGET_HP
        )

        if now >= self.gcd_until:
            if (self.use_victory_rush and VICTORY_RUSH in self.learned_spells
                    and self.has_victorious(now)
                    and now - self.last_cast_by_spell.get(VICTORY_RUSH, -100) >= 1.5):
                dispatched.append(self._dispatch(VICTORY_RUSH, t_guid, gcd=True, reason='victory_rush'))
            elif (need_execute and rage >= 150
                  and now - self.last_cast_by_spell.get(exec_spell, -100) >= 1.5):
                exec_spend = min(rage, 300)
                dispatched.append(self._dispatch(exec_spell, t_guid, gcd=True, reason='execute_finisher', rage_cost=exec_spend))
                rage = max(0, rage - exec_spend)
                need_execute = False
            elif (need_bs and rage >= 100
                  and (not self.hs_queued or rage >= 100 + hs_cost)
                  and now - self.last_cast_by_spell.get(bs_spell, -100) >= 4.0):
                dispatched.append(self._dispatch(bs_spell, 0, gcd=True, reason='battle_shout_combat', rage_cost=100))
                rage -= 100
                need_bs = False
            elif (self.use_overpower and OVERPOWER in self.learned_spells
                  and self.shapeshift in (None, 17)
                  and op_ready
                  and rage >= 50
                  and now - self.last_cast_by_spell.get(OVERPOWER, -100) >= 1.5):
                dispatched.append(self._dispatch(OVERPOWER, t_guid, gcd=True, reason='overpower_proc', rage_cost=50))
                rage -= 50
            elif (need_rend and rage >= 100
                  and (not self.hs_queued or rage >= 100 + hs_cost)
                  and now - self.last_cast_by_spell.get(rend_spell, -100) >= 3.0):
                dispatched.append(self._dispatch(rend_spell, t_guid, gcd=True, reason='rend_apply', rage_cost=100))
                rage -= 100
                need_rend = False
            elif (ms_spell and rage >= 300
                  and (not self.hs_queued or rage >= 300 + hs_cost)
                  and now - self.last_cast_by_spell.get(ms_spell, -100) >= 6.0):
                dispatched.append(self._dispatch(ms_spell, t_guid, gcd=True, reason='mortal_strike', rage_cost=300))
                rage -= 300

        # 3. Off-GCD: Heroic Strike (next melee swing queue)
        if hs_spell:
            # Reserve rage for Execute (<20% target) or Battle Shout/Rend on a non-dying mob
            if need_execute:
                reserve = 150
            elif (need_bs or need_rend) and t_hp > 110:
                reserve = 100
            else:
                reserve = 0
            if (not self.hs_queued and rage >= hs_cost + reserve
                    and now - self.hs_queued_at >= 0.5):
                dispatched.append(self._dispatch(hs_spell, t_guid, gcd=False, reason='heroic_strike'))
                self.hs_queued = True
                self.hs_queued_at = now

        return dispatched

    def tick_idle(self, state):
        """Out-of-combat hook: spend decaying leftover rage to refresh Battle Shout."""
        self.update(state)
        if not self.use_battle_shout:
            return None
        me = (state or {}).get('self') or {}
        if me.get('ghost') or (me.get('health') or 0) <= 0 or me.get('in_combat') is not False:
            return None
        if state.get('errors') or not (state.get('transport_poll') or {}).get('caught_up'):
            return None
        bs_spell = self._highest(BATTLE_SHOUT_RANKS)
        if not bs_spell:
            return None
        now = self.clock()
        rage = self._effective_rage(me, now)
        if (rage >= 100 and now >= self.gcd_until
                and not self.has_battle_shout(now, margin=25.0)
                and now - self.last_cast_by_spell.get(bs_spell, -100) >= 5.0):
            return self._dispatch(bs_spell, 0, gcd=True, reason='battle_shout_postkill_rage', rage_cost=100)
        return None

    def has_unsnared_attacker(self, state):
        """True if in combat with at least one living attacker lacking Hamstring."""
        if not self.use_retreat_hamstring or HAMSTRING not in self.learned_spells:
            return False
        me = (state or {}).get('self') or {}
        if me.get('ghost') or (me.get('health') or 0) <= 0 or me.get('in_combat') is not True:
            return False
        now = self.clock()
        return any(
            (unit.get('health') or 0) > 0 and not self.has_hamstring(str(unit['guid']), now)
            for unit in active_attackers(state, self.self_guid)
        )

    def needs_hamstring_chunk(self, state, here, estimated_position_fn, now_ms, *,
                              max_distance=8.0, recent_melee_seconds=2.5):
        """True only when an unsnared close/melee attacker is actually hamstringable now.

        Prevents locking combat retreats into slow 14-yard chunks for distant
        ranged casters (e.g. Thunderhead 5401 Lizard Bolt at 15-30yd) or when
        rage < 100.
        """
        if not self.use_retreat_hamstring or HAMSTRING not in self.learned_spells:
            return False
        me = (state or {}).get('self') or {}
        if me.get('ghost') or (me.get('health') or 0) <= 0 or me.get('in_combat') is not True:
            return False
        if not self._stance_ok():
            return False
        powers = me.get('powers') or []
        rage = int(powers[1]) if len(powers) > 1 else 0
        if rage < 100:
            return False
        now = self.clock()
        for unit in active_attackers(state, self.self_guid):
            if (unit.get('health') or 0) <= 0:
                continue
            guid = str(unit['guid'])
            if self.has_hamstring(guid, now):
                continue
            if now - self.last_hamstring_attempt.get(guid, -100) < 3.0:
                continue
            pos, _ = estimated_position_fn(unit, now_ms)
            dist = math.dist(here[:3], pos[:3])
            if dist <= max_distance:
                return True
            melee_t = self.last_incoming_melee.get(guid, -1e9)
            spell_t = self.last_incoming_spell_cast.get(guid, -1e9)
            if (now - melee_t) <= recent_melee_seconds and spell_t <= melee_t:
                return True
        return False

    def cast_retreat_hamstring(self, state, here, estimated_position_fn, now_ms, *,
                               face_fn=None, fallback_face_angle=None,
                               recent_melee_seconds=2.5):
        """Before or during a combat retreat, snare an in-melee attacker with Hamstring."""
        self.update(state)
        if not self.use_retreat_hamstring or HAMSTRING not in self.learned_spells:
            return None
        me = (state or {}).get('self') or {}
        if me.get('ghost') or (me.get('health') or 0) <= 0 or me.get('in_combat') is not True:
            return None
        if not self._stance_ok():
            return None
        now = self.clock()
        powers = me.get('powers') or []
        rage = int(powers[1]) if len(powers) > 1 else 0
        if rage < 100:
            return None
        attackers = active_attackers(state, self.self_guid)
        if not attackers:
            return None
        candidates = []
        for unit in attackers:
            if (unit.get('health') or 0) <= 0:
                continue
            guid = str(unit['guid'])
            if self.has_hamstring(guid, now):
                continue
            if now - self.last_hamstring_attempt.get(guid, -100) < 3.0:
                continue
            pos, _ = estimated_position_fn(unit, now_ms)
            dist = math.dist(here[:3], pos[:3])
            melee_t = self.last_incoming_melee.get(guid, -1e9)
            spell_t = self.last_incoming_spell_cast.get(guid, -1e9)
            melee_age = now - melee_t
            if dist <= 6.0:
                dx, dy = pos[0] - here[0], pos[1] - here[1]
                angle = (math.atan2(dy, dx) % (2 * math.pi)) if math.hypot(dx, dy) >= 0.05 else fallback_face_angle
                candidates.append((0, dist, guid, 'position', dist, angle))
            elif melee_age <= recent_melee_seconds and spell_t <= melee_t:
                angle = (float(fallback_face_angle) % (2 * math.pi)) if fallback_face_angle is not None else None
                candidates.append((1, melee_age, guid, 'recent_melee', dist, angle))
        if not candidates:
            return None
        _, _, target_guid, matched_via, dist, angle = min(candidates)
        faced = False
        if face_fn is not None and angle is not None:
            try:
                face_fn(angle)
                faced = True
            except Exception:
                faced = False
        self.last_hamstring_attempt[target_guid] = now
        self.stats['retreat_hamstrings'] += 1
        rec = self._dispatch(HAMSTRING, target_guid, gcd=True, reason='retreat_hamstring')
        rec['distance'] = round(dist, 2)
        rec['matched_via'] = matched_via
        rec['faced'] = faced
        return rec

    def summary(self):
        return {
            'learned_combat_spells': sorted(
                s for s in self.learned_spells
                if s in (BATTLE_STANCE, *BATTLE_SHOUT_RANKS, *HEROIC_STRIKE_RANKS, *REND_RANKS,
                         *EXECUTE_RANKS, *MORTAL_STRIKE_RANKS,
                         VICTORY_RUSH, OVERPOWER, BLOODRAGE, BLOOD_FURY,
                         HAMSTRING, *IMP_HS_TALENT_SPELLS)
            ),
            'heroic_strike_cost': self.heroic_strike_cost(),
            'shapeshift': self.shapeshift,
            'stats': self.stats,
            'sample_casts': self.records[:25],
            'total_casts': sum(self.stats['dispatches'].values()),
        }
