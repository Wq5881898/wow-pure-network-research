"""Class-aware food & drink recovery controller with threat-interrupt stand-up.

Supports:
  - No-mana classes (Warrior=1, Rogue=4, Death Knight=6, or max_mana==0): food only.
  - Mana classes (Paladin=2, Hunter=3, Priest=5, Shaman=7, Mage=8, Warlock=9, Druid=11):
    food + drink (parallel auras supported in WoW 3.3.5a; combo items preferred when equal/better).
  - Priority selection: highest restoration rate / required_level first, smallest stack first
    to free bag slots cleanly.
  - Safety: immediate explicit CMSG_STANDSTATECHANGE(STAND) via `bridge.stop_food` upon
    reaching safe thresholds, entering combat, being targeted, or any hostile mob closing
    within `threat_stand_radius_yards` (prevents WoW 3.3.5a 100% melee crits on seated players).
  - Zero-waste anti-spam: tracks in-flight cast & live 0x495/0x496 aura slots so stacks are
    never spammed on latency or failure.
"""
import base64
import json
import math
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

DEFAULT_CATALOG_FILE = ROOT / 'data/consumables_catalog.json'

NO_MANA_CLASS_IDS = frozenset({1, 4, 6})  # Warrior, Rogue, Death Knight
UNIT_STAND_STATE_STAND = 0
UNIT_STAND_STATE_SIT = 1

DEFAULT_CONSUMABLES_CONFIG = {
    'enabled': False,
    'eat_below_hp_ratio': 0.72,
    'drink_below_mana_ratio': 0.65,
    'stop_hp_ratio': None,       # None -> inherit target_ratio passed to wait_recovery
    'stop_mana_ratio': 0.85,
    'min_missing_hp_for_food': 120,
    'min_missing_mana_for_drink': 180,
    'threat_stand_radius_yards': 14.0,
    'aura_confirm_timeout_seconds': 3.0,
    'reconsume_cooldown_seconds': 2.5,
    'dual_cast_gap_seconds': 0.25,
    'max_consumes_per_recovery': 2,
    'stand_confirm_timeout_seconds': 0.25,
    'allow_dual_consumable': True,
    'resupply': {
        'enabled': False,
        'food_target_count': 100,
        'food_min_trigger_count': 25,
        'drink_target_count': 100,
        'drink_min_trigger_count': 25,
        'reserve_bag_slots': 4,
        'min_copper_reserve': 50000,
    },
}

_CATALOG_CACHE = {}


def load_consumables_catalog(path=None):
    """Load offline-exported food/drink catalog keyed by int item entry."""
    p = Path(path) if path is not None else DEFAULT_CATALOG_FILE
    if not p.is_file() and not p.is_absolute():
        p = ROOT / p
    key = str(p.resolve()) if p.exists() else str(p)
    if key in _CATALOG_CACHE:
        return _CATALOG_CACHE[key]
    if not p.is_file():
        return {}
    raw = json.loads(p.read_text(encoding='utf-8'))
    items_raw = raw.get('items') if isinstance(raw, dict) and 'items' in raw else raw
    out = {}
    if isinstance(items_raw, dict):
        for k, v in items_raw.items():
            try:
                entry = int(k)
            except (TypeError, ValueError):
                continue
            if isinstance(v, dict) and int(v.get('spell_id') or 0) > 0:
                out[entry] = dict(v, entry=entry)
    _CATALOG_CACHE[key] = out
    return out


def resolve_consumables_config(raw_cfg=None, *, enabled_override=None):
    cfg = dict(DEFAULT_CONSUMABLES_CONFIG)
    cfg['resupply'] = dict(DEFAULT_CONSUMABLES_CONFIG['resupply'])
    if isinstance(raw_cfg, dict):
        for k, v in raw_cfg.items():
            if k == 'resupply' and isinstance(v, dict):
                cfg['resupply'].update(v)
            elif k in cfg:
                cfg[k] = v
    if enabled_override is not None:
        cfg['enabled'] = bool(enabled_override)
    return cfg


def is_mana_class(self_state):
    """Return True when the character uses mana (not Warrior/Rogue/DK and max_mana > 0)."""
    me = self_state or {}
    class_id = int(me.get('class_id') or 0)
    if not class_id and isinstance(me.get('bytes0'), int):
        class_id = (me['bytes0'] >> 8) & 0xFF
    if class_id in NO_MANA_CLASS_IDS:
        return False
    max_mana = me.get('max_mana')
    if max_mana is None:
        max_powers = me.get('max_powers') or []
        max_mana = max_powers[0] if max_powers else 0
    return int(max_mana or 0) > 0


def current_mana_pair(self_state):
    me = self_state or {}
    mana = me.get('mana')
    max_mana = me.get('max_mana')
    if mana is None:
        powers = me.get('powers') or []
        mana = powers[0] if powers else 0
    if max_mana is None:
        max_powers = me.get('max_powers') or []
        max_mana = max_powers[0] if max_powers else 0
    return int(mana or 0), int(max_mana or 0)


def current_stand_state(self_state):
    me = self_state or {}
    if 'stand_state' in me and isinstance(me['stand_state'], int):
        return int(me['stand_state']) & 0xFF
    if 'bytes1' in me and isinstance(me['bytes1'], int):
        return int(me['bytes1']) & 0xFF
    return UNIT_STAND_STATE_STAND


def _class_allowed(item_meta, class_id):
    mask = int(item_meta.get('allowable_class', -1))
    if mask <= 0 or not class_id:
        return True
    return bool(mask & (1 << (int(class_id) - 1)))


def scan_carried_consumables(state, self_guid, catalog, *, player_level=None, class_id=None):
    """List usable carried consumables from live bag state (never equipped slots)."""
    from agent_wow_town_service import carried_item_slots

    g = str(self_guid)
    me = (state or {}).get('self') or {}
    lv = int(player_level if player_level is not None else (me.get('level') or 0))
    if lv <= 0:
        return []
    cid = int(class_id if class_id is not None else (me.get('class_id') or (((me.get('bytes0') or 0) >> 8) & 0xFF)))

    slots, _ = carried_item_slots(state, g)
    by_guid = {str(o.get('guid')): o for o in (state or {}).get('visible_objects', [])}
    rows = []
    for bag, slot, item_guid in slots:
        obj = by_guid.get(item_guid)
        if not obj or obj.get('type_id') != 1:
            continue
        if str(obj.get('owner_guid')) != g:
            continue
        if obj.get('stack_transmitted') is not True:
            continue
        count = obj.get('stack_count')
        entry = obj.get('entry')
        if not isinstance(count, int) or count <= 0 or entry not in catalog:
            continue
        meta = catalog[entry]
        if int(meta.get('required_level') or 0) > lv:
            continue
        if not _class_allowed(meta, cid):
            continue
        rows.append({
            'bag': int(bag),
            'slot': int(slot),
            'item_guid': str(item_guid),
            'entry': int(entry),
            'count': int(count),
            'name': meta.get('name', str(entry)),
            'kind': meta.get('kind', 'food'),
            'spell_id': int(meta['spell_id']),
            'required_level': int(meta.get('required_level') or 0),
            'item_level': int(meta.get('item_level') or 0),
            'hp_per_sec': float(meta.get('hp_per_sec') or 0.0),
            'mana_per_sec': float(meta.get('mana_per_sec') or 0.0),
            'duration_s': float(meta.get('duration_s') or 20.0),
        })
    return rows


def count_usable_consumables(state, self_guid, catalog, *, kind='food', player_level=None, class_id=None):
    """Count total usable items of given kind ('food' or 'drink'; 'both' counts for each)."""
    items = scan_carried_consumables(state, self_guid, catalog, player_level=player_level, class_id=class_id)
    if kind == 'food':
        return sum(r['count'] for r in items if r['kind'] in ('food', 'both'))
    if kind == 'drink':
        return sum(r['count'] for r in items if r['kind'] in ('drink', 'both'))
    return sum(r['count'] for r in items)


def select_best_consumable(state, self_guid, catalog, *, want_kind='food', player_level=None, class_id=None):
    """Choose highest-rate / highest-level usable item; break ties by smallest stack first."""
    items = scan_carried_consumables(state, self_guid, catalog, player_level=player_level, class_id=class_id)
    if want_kind == 'food':
        pool = [r for r in items if r['kind'] in ('food', 'both') and r['hp_per_sec'] > 0]
        key = lambda r: (-r['hp_per_sec'], -r['required_level'], -r['item_level'], r['count'], r['bag'], r['slot'])
    elif want_kind == 'drink':
        pool = [r for r in items if r['kind'] in ('drink', 'both') and r['mana_per_sec'] > 0]
        key = lambda r: (-r['mana_per_sec'], -r['required_level'], -r['item_level'], r['count'], r['bag'], r['slot'])
    elif want_kind == 'both':
        pool = [r for r in items if r['kind'] == 'both' and r['hp_per_sec'] > 0 and r['mana_per_sec'] > 0]
        key = lambda r: (-(r['hp_per_sec'] + r['mana_per_sec']), -r['required_level'], -r['item_level'], r['count'], r['bag'], r['slot'])
    else:
        return None
    return min(pool, key=key) if pool else None


def nearby_hostile_threat(state, here, hostile_entries, *, radius=14.0):
    """Return closest alive hostile mob within `radius` yards of `here`, or None."""
    if not here or len(here) < 3 or not hostile_entries or radius <= 0:
        return None
    closest = None
    best_dist = float(radius) + 1e-6
    for obj in (state or {}).get('visible_objects', []):
        if obj.get('type_id') != 3 or (obj.get('health') or 0) <= 0:
            continue
        if obj.get('entry') not in hostile_entries:
            continue
        pos = ((obj.get('movement') or {}).get('position_xyzo') or [])[:3]
        if len(pos) < 3:
            continue
        dist = math.dist(here[:3], pos)
        if dist <= best_dist:
            best_dist = dist
            closest = {'guid': str(obj.get('guid')), 'entry': obj.get('entry'), 'level': obj.get('level'), 'distance': round(dist, 2)}
    return closest


class ConsumablesController:
    """Session-scoped food/drink recovery controller wired into worker wait_recovery."""

    def __init__(
        self,
        backend,
        *,
        self_guid='9',
        config=None,
        catalog=None,
        hostile_entries=None,
        clock=time.monotonic,
        sleep=time.sleep,
    ):
        self.backend = backend
        self.self_guid = str(self_guid)
        self.cfg = resolve_consumables_config(config)
        self.catalog = load_consumables_catalog() if catalog is None else catalog
        self.hostile_entries = set(hostile_entries or ())
        self.clock = clock
        self.sleep = sleep

        self._food_spells = {int(v['spell_id']) for v in self.catalog.values() if v.get('kind') in ('food', 'both')}
        self._drink_spells = {int(v['spell_id']) for v in self.catalog.values() if v.get('kind') in ('drink', 'both')}

        self._cursor = 0
        self._cast_count = 0
        self._active_auras = {}  # slot -> {'spell': int, 'expires': float}
        self._last_cast_failure_seq = 0

        self.stats = {
            'enabled': bool(self.cfg['enabled']),
            'eats_dispatched': 0,
            'eats_confirmed': 0,
            'drinks_dispatched': 0,
            'drinks_confirmed': 0,
            'early_stands_reached_target': 0,
            'emergency_stands_threat': 0,
            'emergency_stands_combat': 0,
            'confirm_failures': 0,
            'hp_restored_while_seated': 0,
            'mana_restored_while_seated': 0,
            'by_entry': {},
        }

    @property
    def enabled(self):
        return bool(self.cfg.get('enabled'))

    def update(self, state):
        """Incrementally parse aura updates (0x495/0x496) and cast/inventory failures."""
        from warrior_shout import aura_records

        now = self.clock()
        for ev in (state or {}).get('event_log', []):
            seq = int(ev.get('sequence') or 0)
            if seq <= self._cursor:
                continue
            self._cursor = seq
            op = ev.get('opcode')
            if op in (0x495, 0x496) and ev.get('payload_base64'):
                try:
                    raw = base64.b64decode(ev['payload_base64'])
                    recs = aura_records(raw)
                except Exception:
                    continue
                for rec in recs:
                    if str(rec.get('guid')) != self.self_guid:
                        continue
                    slot = int(rec['slot'])
                    spell = int(rec.get('spell') or 0)
                    if spell == 0:
                        self._active_auras.pop(slot, None)
                    else:
                        dur_ms = int(rec.get('duration') or 30000)
                        self._active_auras[slot] = {'spell': spell, 'expires': now + dur_ms / 1000.0, 'seq': seq}
            elif op in (0x130, 0x133, 0x112):
                self._last_cast_failure_seq = seq

        # Prune expired tracked auras
        for slot in [k for k, v in self._active_auras.items() if v['expires'] <= now]:
            self._active_auras.pop(slot, None)

    def has_active_food_aura(self):
        now = self.clock()
        return any(v['spell'] in self._food_spells and v['expires'] > now for v in self._active_auras.values())

    def has_active_drink_aura(self):
        now = self.clock()
        return any(v['spell'] in self._drink_spells and v['expires'] > now for v in self._active_auras.values())

    def targets_satisfied(self, state, *, target_hp_ratio):
        me = (state or {}).get('self') or {}
        max_hp = int(me.get('max_health') or 0)
        hp = int(me.get('health') or 0)
        if max_hp <= 0:
            return False
        stop_hp = float(target_hp_ratio)
        if hp < max_hp * stop_hp:
            return False
        if self.enabled and is_mana_class(me):
            mana, max_mana = current_mana_pair(me)
            stop_mana = float(self.cfg.get('stop_mana_ratio', 0.85))
            if max_mana > 0 and mana < max_mana * stop_mana:
                return False
        return True

    def stand_up(self, *, reason='reached_target', confirm=True):
        """Send explicit CMSG_STANDSTATECHANGE(STAND) via bridge.stop_food."""
        try:
            reply = self.backend.rpc('bridge.stop_food', {})
        except Exception:
            reply = {'error': 'rpc_exception'}
        if reason == 'reached_target':
            self.stats['early_stands_reached_target'] += 1
        elif reason == 'threat':
            self.stats['emergency_stands_threat'] += 1
        elif reason == 'combat':
            self.stats['emergency_stands_combat'] += 1
        if confirm and not (isinstance(reply, dict) and 'error' in reply):
            until = self.clock() + float(self.cfg.get('stand_confirm_timeout_seconds', 0.25))
            while self.clock() < until:
                try:
                    st = self.backend.drain()
                    self.update(st)
                    if current_stand_state(st.get('self')) == UNIT_STAND_STATE_STAND and not self.has_active_food_aura() and not self.has_active_drink_aura():
                        break
                except Exception:
                    break
                self.sleep(0.05)
        return reply

    def _dispatch_item(self, item, state):
        self._cast_count = (self._cast_count + 1) % 256
        if self._cast_count == 0:
            self._cast_count = 1
        seq_before = self._cursor
        reply = self.backend.rpc('bridge.use_food', {
            'bag': int(item['bag']),
            'slot': int(item['slot']),
            'castCount': int(self._cast_count),
            'entry': int(item['entry']),
            'itemGuid': str(item['item_guid']),
        })
        if isinstance(reply, dict) and 'error' in reply:
            return False, seq_before, reply
        ek = str(item['entry'])
        self.stats['by_entry'][ek] = self.stats['by_entry'].get(ek, 0) + 1
        if item['kind'] in ('food', 'both'):
            self.stats['eats_dispatched'] += 1
        if item['kind'] in ('drink', 'both'):
            self.stats['drinks_dispatched'] += 1
        return True, seq_before, reply

    def new_recovery_session(self, *, target_hp_ratio):
        return _RecoverySession(self, target_hp_ratio=target_hp_ratio)

    def summary(self):
        return dict(self.stats, by_entry=dict(self.stats['by_entry']))


class _RecoverySession:
    """Per-wait_recovery state machine preventing spam eats and guaranteeing stand-up."""

    def __init__(self, ctrl: ConsumablesController, *, target_hp_ratio: float):
        self.ctrl = ctrl
        self.target_hp_ratio = float(target_hp_ratio)
        self.seated_by_us = False
        self.consumes_this_round = 0
        self.latched_failed = False
        self.in_flight = None  # {'kind', 'entry', 'spell_id', 'seq_before', 'sent_at', 'item_guid', 'count_before'}
        self.last_dispatch_at = -1e9
        self.hp_at_seat = None
        self.mana_at_seat = None
        self.events = []

    def poll_interval(self):
        if self.seated_by_us or self.in_flight is not None:
            return 0.10
        return 0.25

    def check_pre_combat_threat(self, state, here, *, allow_incoming=True):
        """Stand up immediately before a hostile closes into melee range (prevents 100% sitting crit)."""
        if not allow_incoming:
            return None
        if not (self.seated_by_us or self.in_flight is not None or current_stand_state((state or {}).get('self')) == UNIT_STAND_STATE_SIT):
            return None
        radius = float(self.ctrl.cfg.get('threat_stand_radius_yards', 14.0))
        threat = nearby_hostile_threat(state, here, self.ctrl.hostile_entries, radius=radius)
        if threat is not None:
            self.ctrl.stand_up(reason='threat', confirm=False)
            self.seated_by_us = False
            self.in_flight = None
            self.events.append({'event': 'emergency_stand_threat', **threat})
            return threat
        return None

    def on_combat_interrupt(self, state):
        if self.seated_by_us or self.in_flight is not None or current_stand_state((state or {}).get('self')) == UNIT_STAND_STATE_SIT:
            self.ctrl.stand_up(reason='combat', confirm=False)
            self.seated_by_us = False
            self.in_flight = None
            self.events.append({'event': 'emergency_stand_combat'})

    def _check_in_flight(self, state):
        if self.in_flight is None:
            return
        now = self.ctrl.clock()
        inf = self.in_flight
        # Confirmed if matching aura is active OR stand_state transitioned to SIT OR stack decreased
        aura_ok = (
            (inf['kind'] in ('food', 'both') and self.ctrl.has_active_food_aura())
            or (inf['kind'] in ('drink', 'both') and self.ctrl.has_active_drink_aura())
        )
        sit_ok = current_stand_state((state or {}).get('self')) == UNIT_STAND_STATE_SIT
        stack_dropped = False
        cur_items = {str(o.get('guid')): o for o in (state or {}).get('visible_objects', [])}
        obj = cur_items.get(inf['item_guid'])
        if obj is None or int(obj.get('stack_count') or 0) < inf['count_before']:
            stack_dropped = True

        if aura_ok or (sit_ok and stack_dropped):
            self.seated_by_us = True
            me = (state or {}).get('self') or {}
            if self.hp_at_seat is None:
                self.hp_at_seat = int(me.get('health') or 0)
            if self.mana_at_seat is None:
                self.mana_at_seat = current_mana_pair(me)[0]
            if inf['kind'] in ('food', 'both'):
                self.ctrl.stats['eats_confirmed'] += 1
            if inf['kind'] in ('drink', 'both'):
                self.ctrl.stats['drinks_confirmed'] += 1
            self.events.append({'event': 'consume_confirmed', 'entry': inf['entry'], 'kind': inf['kind'], 'aura': aura_ok, 'sit': sit_ok})
            self.in_flight = None
            return

        if self.ctrl._last_cast_failure_seq > inf['seq_before']:
            self.ctrl.stats['confirm_failures'] += 1
            self.latched_failed = True
            self.events.append({'event': 'consume_failed_packet', 'entry': inf['entry']})
            self.in_flight = None
            return

        if now - inf['sent_at'] >= float(self.ctrl.cfg.get('aura_confirm_timeout_seconds', 3.0)):
            self.ctrl.stats['confirm_failures'] += 1
            self.latched_failed = True
            self.events.append({'event': 'consume_confirm_timeout', 'entry': inf['entry']})
            self.in_flight = None

    def tick(self, state, here, *, allow_incoming=True):
        """Advance food/drink state machine once per wait_recovery poll.

        Returns True if safe targets are satisfied (having explicitly stood up if seated).
        """
        self.ctrl.update(state)
        self._check_in_flight(state)

        # 1. Check if recovery targets are now met -> stand up immediately!
        if self.ctrl.targets_satisfied(state, target_hp_ratio=self.target_hp_ratio):
            self._finish_seated(state, reason='reached_target', confirm=True)
            return True

        if not self.ctrl.enabled or self.latched_failed:
            return False

        # 2. Do not sit/eat if a hostile mob is already within threat radius
        if allow_incoming and nearby_hostile_threat(state, here, self.ctrl.hostile_entries, radius=float(self.ctrl.cfg.get('threat_stand_radius_yards', 14.0))):
            self.check_pre_combat_threat(state, here, allow_incoming=allow_incoming)
            return False

        # 3. Respect in-flight / cooldown / max consumes per recovery
        if self.in_flight is not None:
            return False
        now = self.ctrl.clock()
        if self.consumes_this_round >= int(self.ctrl.cfg.get('max_consumes_per_recovery', 2)):
            return False

        me = (state or {}).get('self') or {}
        max_hp = int(me.get('max_health') or 0)
        hp = int(me.get('health') or 0)
        if max_hp <= 0:
            return False

        # Determine HP & Mana needs
        eat_ratio = min(float(self.ctrl.cfg.get('eat_below_hp_ratio', 0.72)), self.target_hp_ratio)
        if self.target_hp_ratio >= 0.99:
            # Anchor full-HP settle: eat whenever missing enough HP so we don't wait 30s standing
            eat_ratio = 0.99
        missing_hp = max(0, int(math.ceil(max_hp * self.target_hp_ratio)) - hp)
        need_food = (
            not self.ctrl.has_active_food_aura()
            and hp < max_hp * eat_ratio
            and missing_hp >= int(self.ctrl.cfg.get('min_missing_hp_for_food', 120))
        )

        need_drink = False
        if is_mana_class(me):
            mana, max_mana = current_mana_pair(me)
            drink_ratio = float(self.ctrl.cfg.get('drink_below_mana_ratio', 0.65))
            stop_mana = float(self.ctrl.cfg.get('stop_mana_ratio', 0.85))
            missing_mana = max(0, int(math.ceil(max_mana * stop_mana)) - mana)
            need_drink = (
                max_mana > 0
                and not self.ctrl.has_active_drink_aura()
                and mana < max_mana * drink_ratio
                and missing_mana >= int(self.ctrl.cfg.get('min_missing_mana_for_drink', 180))
            )

        if not need_food and not need_drink:
            return False

        # For mana classes needing BOTH: allow short 0.25s gap for second parallel cast; otherwise use reconsume cooldown
        parallel_second = (need_drink and self.ctrl.has_active_food_aura()) or (need_food and self.ctrl.has_active_drink_aura())
        min_gap = float(self.ctrl.cfg.get('dual_cast_gap_seconds', 0.25)) if parallel_second else float(self.ctrl.cfg.get('reconsume_cooldown_seconds', 2.5))
        if now - self.last_dispatch_at < min_gap:
            return False

        # Select best item (prefer combo when both needed & equal/better)
        chosen = None
        if need_food and need_drink and self.ctrl.cfg.get('allow_dual_consumable', True):
            combo = select_best_consumable(state, self.ctrl.self_guid, self.ctrl.catalog, want_kind='both')
            best_f = select_best_consumable(state, self.ctrl.self_guid, self.ctrl.catalog, want_kind='food')
            best_d = select_best_consumable(state, self.ctrl.self_guid, self.ctrl.catalog, want_kind='drink')
            if combo is not None:
                f_rate = best_f['hp_per_sec'] if best_f else 0.0
                d_rate = best_d['mana_per_sec'] if best_d else 0.0
                if combo['hp_per_sec'] >= f_rate * 0.85 and combo['mana_per_sec'] >= d_rate * 0.85:
                    chosen = combo
            if chosen is None:
                chosen = best_f or best_d
        elif need_food:
            chosen = select_best_consumable(state, self.ctrl.self_guid, self.ctrl.catalog, want_kind='food')
        elif need_drink:
            chosen = select_best_consumable(state, self.ctrl.self_guid, self.ctrl.catalog, want_kind='drink')

        if chosen is None:
            return False

        ok, seq_before, reply = self.ctrl._dispatch_item(chosen, state)
        self.last_dispatch_at = now
        if not ok:
            self.ctrl.stats['confirm_failures'] += 1
            self.latched_failed = True
            self.events.append({'event': 'consume_rpc_rejected', 'entry': chosen['entry'], 'reply': reply})
            return False

        self.consumes_this_round += 1
        self.in_flight = {
            'kind': chosen['kind'],
            'entry': chosen['entry'],
            'spell_id': chosen['spell_id'],
            'item_guid': chosen['item_guid'],
            'count_before': chosen['count'],
            'seq_before': seq_before,
            'sent_at': now,
        }
        self.events.append({'event': 'consume_dispatched', 'entry': chosen['entry'], 'name': chosen['name'], 'kind': chosen['kind'], 'bag': chosen['bag'], 'slot': chosen['slot']})
        return False

    def _finish_seated(self, state, *, reason='reached_target', confirm=True):
        me = (state or {}).get('self') or {}
        if self.hp_at_seat is not None and me.get('health') is not None:
            self.ctrl.stats['hp_restored_while_seated'] += max(0, int(me['health']) - self.hp_at_seat)
            self.hp_at_seat = None
        if self.mana_at_seat is not None:
            self.ctrl.stats['mana_restored_while_seated'] += max(0, current_mana_pair(me)[0] - self.mana_at_seat)
            self.mana_at_seat = None
        if self.seated_by_us or self.in_flight is not None or current_stand_state(me) == UNIT_STAND_STATE_SIT:
            self.ctrl.stand_up(reason=reason, confirm=confirm)
            self.seated_by_us = False
            self.in_flight = None

    def ensure_standing(self, state=None):
        """Guaranteed stand-up hook for `finally` block of wait_recovery."""
        me = (state or {}).get('self') or {}
        if self.seated_by_us or self.in_flight is not None or current_stand_state(me) == UNIT_STAND_STATE_SIT:
            self._finish_seated(state or {}, reason='cleanup', confirm=False)
