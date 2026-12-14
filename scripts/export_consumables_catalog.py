"""Export verified Lv1-80 food/drink catalog & white vendor trash prices from local AzerothCore DB + Spell.dbc.

Read-only against local MySQL and DBC files. Generates:
  - data/consumables_catalog.json
  - data/white_vendor_trash_prices.json
  - optional Go whitelist table for WSL bridge (`--emit-go <path>`)
"""
import argparse
import json
import os
import struct
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / 'scripts') not in sys.path:
    sys.path.insert(0, str(ROOT / 'scripts'))

DEFAULT_DBC_DIR = Path(r'C:\Azerothcore\azerothcore-wotlk\build\bin\Debug\data\dbc')
AURA_INTERRUPT_NOT_SEATED = 0x40000
AURA_MOD_REGEN = 84
AURA_MOD_POWER_REGEN = 85
AURA_PERIODIC_HEAL = 8
AURA_PERIODIC_ENERGIZE = 23
AURA_PERIODIC_DUMMY = 226


def load_spell_dbc(dbc_dir: Path):
    dur_bytes = (dbc_dir / 'SpellDuration.dbc').read_bytes()
    _, dn, _, dr, _ = struct.unpack_from('<4s4I', dur_bytes, 0)
    durs = {}
    for i in range(dn):
        did, base_ms = struct.unpack_from('<Ii', dur_bytes, 20 + i * dr)
        durs[did] = base_ms

    dbc = (dbc_dir / 'Spell.dbc').read_bytes()
    _, nrec, nfld, rsize, _ = struct.unpack_from('<4s4I', dbc, 0)
    spells = {}
    for i in range(nrec):
        off = 20 + i * rsize
        sid = struct.unpack_from('<I', dbc, off)[0]
        aura_int = struct.unpack_from('<I', dbc, off + 32 * 4)[0]
        if not (aura_int & AURA_INTERRUPT_NOT_SEATED):
            continue
        dur_idx = struct.unpack_from('<I', dbc, off + 40 * 4)[0]
        dur_ms = durs.get(dur_idx, 0)
        if dur_ms < 10000 or dur_ms > 60000:
            continue
        bp = struct.unpack_from('<3i', dbc, off + 80 * 4)
        aura = struct.unpack_from('<3i', dbc, off + 95 * 4)
        amp = struct.unpack_from('<3i', dbc, off + 98 * 4)  # EffectAmplitude (periodic ms)

        hp_per_sec = 0.0
        mana_per_sec = 0.0
        has_food = False
        has_drink = False
        for idx in range(3):
            an = aura[idx]
            val = bp[idx] + 1
            if an == AURA_MOD_REGEN:
                has_food = True
                if val > 0:
                    hp_per_sec = max(hp_per_sec, val / 5.0)
            elif an == AURA_PERIODIC_HEAL:
                has_food = True
                tick_s = max(1.0, (amp[idx] or 3000) / 1000.0)
                if val > 0:
                    hp_per_sec = max(hp_per_sec, val / tick_s)
            elif an == AURA_MOD_POWER_REGEN:
                has_drink = True
                if val > 0:
                    mana_per_sec = max(mana_per_sec, val / 5.0)
            elif an == AURA_PERIODIC_ENERGIZE:
                has_drink = True
                tick_s = max(1.0, (amp[idx] or 3000) / 1000.0)
                if val > 0:
                    mana_per_sec = max(mana_per_sec, val / tick_s)
        # WoW 3.3.5a standard drink spells (430/431/432/1133/1135/1137/27089/...) store
        # mana/5s in Effect 1 PERIODIC_DUMMY (aura=226) when Effect 0 MOD_POWER_REGEN has bp=-1.
        for idx in range(3):
            if aura[idx] == AURA_PERIODIC_DUMMY and bp[idx] + 1 > 0:
                val = bp[idx] + 1
                if has_drink and mana_per_sec <= 0.0:
                    mana_per_sec = val / 5.0
                elif has_food and hp_per_sec <= 0.0:
                    hp_per_sec = val / 5.0
        if not (has_food or has_drink):
            continue
        if hp_per_sec <= 0.0 and mana_per_sec <= 0.0:
            continue
        kind = 'both' if (has_food and has_drink) else ('food' if has_food else 'drink')
        spells[sid] = {
            'spell_id': sid,
            'kind': kind,
            'duration_s': round(dur_ms / 1000.0, 1),
            'hp_per_sec': round(hp_per_sec, 2),
            'mana_per_sec': round(mana_per_sec, 2),
        }
    return spells


def query_world_sql(sql: str):
    from leveling_run import MYSQL
    from xp_targets import database_settings as world_settings

    host, port, user, password, world_db = world_settings()
    proc = subprocess.run(
        [MYSQL, '-h', host, '-P', port, '-u', user, '-N', '-B', world_db, '-e', sql],
        cwd=str(ROOT),
        env=dict(os.environ, MYSQL_PWD=password),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    return [line.split('\t') for line in proc.stdout.splitlines() if line.strip()]


def export_catalog(dbc_dir: Path):
    spells = load_spell_dbc(dbc_dir)
    # Query all class=0, subclass=5 (Food & Drink) items with use spellid_1
    rows = query_world_sql(
        "SELECT entry, name, Quality, RequiredLevel, ItemLevel, AllowableClass, AllowableRace, "
        "spellid_1, spelltrigger_1, spellcharges_1, stackable, BuyCount, BuyPrice, SellPrice, Flags, Map, area "
        "FROM item_template "
        "WHERE class=0 AND subclass=5 AND spellid_1 > 0 AND spelltrigger_1 = 0 "
        "AND Map = 0 AND area = 0 "
        "ORDER BY entry;"
    )
    items = {}
    for r in rows:
        entry = int(r[0])
        name = r[1]
        quality = int(r[2])
        req_lv = int(r[3])
        ilvl = int(r[4])
        allow_class = int(r[5])
        allow_race = int(r[6])
        spell_id = int(r[7])
        charges = int(r[9])
        stackable = int(r[10])
        buy_count = int(r[11])
        buy_price = int(r[12])
        sell_price = int(r[13])
        if spell_id not in spells:
            continue
        # Only normal consumable food/drink (charges -1 or 0 -> consumed on use)
        if charges not in (-1, 0):
            continue
        if quality > 2:
            continue
        sp = spells[spell_id]
        items[str(entry)] = {
            'entry': entry,
            'name': name,
            'kind': sp['kind'],
            'required_level': req_lv,
            'item_level': ilvl,
            'allowable_class': allow_class,
            'allowable_race': allow_race,
            'spell_id': spell_id,
            'duration_s': sp['duration_s'],
            'hp_per_sec': sp['hp_per_sec'],
            'mana_per_sec': sp['mana_per_sec'],
            'stackable': max(1, stackable),
            'buy_count': max(1, buy_count),
            'buy_price': max(0, buy_price),
            'sell_price': max(0, sell_price),
        }
    return items


def export_white_vendor_trash():
    """Export common white (Quality=1) trade/meat/hide/junk drops safe to sell when not needed by active quests."""
    rows = query_world_sql(
        "SELECT entry, name, class, subclass, SellPrice "
        "FROM item_template "
        "WHERE Quality = 1 AND SellPrice > 0 "
        "AND ((class = 7 AND subclass IN (6, 8, 11)) OR (class = 15 AND subclass = 0)) "
        "AND bonding = 0 AND spellid_1 = 0 AND startquest = 0 "
        "ORDER BY entry;"
    )
    prices = {}
    for r in rows:
        entry = int(r[0])
        sell_price = int(r[4])
        # Never put Hearthstone (6948) or bags/containers/consumables in trash
        if entry == 6948:
            continue
        if sell_price > 0:
            prices[str(entry)] = sell_price
    return prices


def load_healing_potion_spells(dbc_dir: Path):
    """Extract SPELL_EFFECT_HEAL (10) spells from Spell.dbc -> {spell_id: {min_heal, max_heal}}."""
    dbc = (dbc_dir / 'Spell.dbc').read_bytes()
    _, nrec, _, rsize, _ = struct.unpack_from('<4s4I', dbc, 0)
    spells = {}
    for i in range(nrec):
        off = 20 + i * rsize
        sid = struct.unpack_from('<I', dbc, off)[0]
        eff = struct.unpack_from('<3I', dbc, off + 71 * 4)
        die = struct.unpack_from('<3i', dbc, off + 74 * 4)
        bp = struct.unpack_from('<3i', dbc, off + 80 * 4)
        best_min = 0
        best_max = 0
        for idx in range(3):
            if eff[idx] == 10:  # SPELL_EFFECT_HEAL
                mn = bp[idx] + 1
                mx = bp[idx] + max(1, die[idx])
                if mx > best_max:
                    best_min, best_max = mn, mx
        if best_max > 0:
            spells[sid] = {'spell_id': sid, 'min_heal': best_min, 'max_heal': best_max}
    return spells


def export_healing_potions(dbc_dir: Path):
    """Export standard Lv1-80 usable healing potions from acore_world + Spell.dbc."""
    heal_spells = load_healing_potion_spells(dbc_dir)
    rows = query_world_sql(
        "SELECT entry, name, Quality, RequiredLevel, ItemLevel, AllowableClass, AllowableRace, "
        "spellid_1, spellcharges_1, spellcategory_1, stackable, SellPrice "
        "FROM item_template "
        "WHERE class=0 AND subclass=1 AND spellid_1 > 0 AND spelltrigger_1 = 0 "
        "AND spellcharges_1 = -1 AND spellcategory_1 = 4 "
        "AND Map = 0 AND area = 0 AND Quality <= 2 "
        "ORDER BY RequiredLevel, entry;"
    )
    excluded_terms = ('PvP', 'Arena', 'Combat', 'Injector', 'Alchemist', 'Endless')
    out = {}
    for r in rows:
        entry = int(r[0])
        name = r[1]
        if any(term in name for term in excluded_terms):
            continue
        spell_id = int(r[7])
        if spell_id not in heal_spells:
            continue
        sp = heal_spells[spell_id]
        out[str(entry)] = {
            'entry': entry,
            'name': name,
            'kind': 'healing_potion',
            'required_level': int(r[3]),
            'item_level': int(r[4]),
            'allowable_class': int(r[5]),
            'allowable_race': int(r[6]),
            'spell_id': spell_id,
            'min_heal': int(sp['min_heal']),
            'max_heal': int(sp['max_heal']),
            'stackable': max(1, int(r[10])),
            'sell_price': max(0, int(r[11])),
        }
    return out


def export_vendor_sell_catalog():
    """Export bucketed vendor-sell catalog and hard-protected item entry sets from acore_world."""
    # Hard-protected: mounts (class=15, subclass=5), quest items (class=12 or startquest>0), Quality>=3
    mount_rows = query_world_sql(
        "SELECT entry FROM item_template WHERE class = 15 AND subclass = 5 ORDER BY entry;"
    )
    quest_rows = query_world_sql(
        "SELECT entry FROM item_template WHERE class = 12 OR startquest > 0 ORDER BY entry;"
    )
    hq_rows = query_world_sql(
        "SELECT entry FROM item_template WHERE Quality >= 3 ORDER BY entry;"
    )
    protected_mounts = [int(r[0]) for r in mount_rows]
    protected_quest = [int(r[0]) for r in quest_rows]
    protected_high_quality = [int(r[0]) for r in hq_rows]
    protected_projectiles = [int(r[0]) for r in query_world_sql(
        "SELECT entry FROM item_template WHERE class = 6 ORDER BY entry;"
    )]
    hard_protected = set(protected_mounts) | set(protected_quest) | set(protected_high_quality) | set(protected_projectiles) | {6948}

    def _query_bucket(where_clause):
        rows = query_world_sql(
            f"SELECT entry, SellPrice FROM item_template "
            f"WHERE SellPrice > 0 AND startquest = 0 AND ({where_clause}) ORDER BY entry;"
        )
        res = {}
        for r in rows:
            e, sp = int(r[0]), int(r[1])
            if e > 0 and sp > 0 and e not in hard_protected:
                res[str(e)] = sp
        return res

    buckets = {
        'white_materials': _query_bucket("Quality = 1 AND class = 7 AND bonding = 0 AND spellid_1 = 0"),
        'white_gear': _query_bucket("Quality = 1 AND class IN (2, 4) AND bonding = 0"),
        'unequipped_bags': _query_bucket("Quality IN (0, 1, 2) AND class = 1"),
        'green_gear': _query_bucket("Quality = 2 AND class IN (2, 4)"),
        'green_misc': _query_bucket("Quality = 2 AND class IN (7, 9, 15) AND NOT (class = 15 AND subclass = 5)"),
    }
    return {
        'source': 'local acore_world item_template',
        'protected_mounts': protected_mounts,
        'protected_quest': protected_quest,
        'protected_high_quality': protected_high_quality,
        'protected_projectiles': protected_projectiles,
        'buckets': buckets,
    }


def emit_go_table(items: dict, go_path: Path, healing_potions: dict = None):
    lines = [
        'package main',
        '',
        '// Auto-generated by scripts/export_consumables_catalog.py from local acore_world + Spell.dbc.',
        '// Reviewed ordinary food, drink, combo consumables, healing potions and Orc wolf mount items.',
        'var reviewedUseItemSpells = map[uint32]uint32{',
    ]
    # Keep mount items explicitly
    mounts = {
        1132: 55884, 5665: 55884, 5668: 55884, 46099: 55884,
        18796: 55884, 18797: 55884, 18798: 55884,
    }
    merged = {}
    for k, v in items.items():
        merged[int(k)] = int(v['spell_id'])
    if healing_potions:
        for k, v in healing_potions.items():
            merged[int(k)] = int(v['spell_id'])
    merged.update(mounts)
    for entry in sorted(merged):
        lines.append(f'\t{entry}: {merged[entry]},')
    lines.append('}')
    lines.append('')
    go_path.write_text('\n'.join(lines), encoding='utf-8')


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--dbc-dir', type=Path, default=DEFAULT_DBC_DIR)
    ap.add_argument('--out-catalog', type=Path, default=ROOT / 'data/consumables_catalog.json')
    ap.add_argument('--out-white-trash', type=Path, default=ROOT / 'data/white_vendor_trash_prices.json')
    ap.add_argument('--out-healing-potions', type=Path, default=ROOT / 'data/healing_potions_catalog.json')
    ap.add_argument('--out-vendor-sell-catalog', type=Path, default=ROOT / 'data/vendor_sell_catalog.json')
    ap.add_argument('--emit-go', type=Path, default=None)
    args = ap.parse_args()

    items = export_catalog(args.dbc_dir)
    args.out_catalog.parent.mkdir(parents=True, exist_ok=True)
    args.out_catalog.write_text(
        json.dumps({'source': 'local acore_world + Spell.dbc', 'count': len(items), 'items': items}, indent=2),
        encoding='utf-8',
    )
    trash = export_white_vendor_trash()
    args.out_white_trash.write_text(
        json.dumps({'source': 'local acore_world Quality=1 sellable non-quest trade/misc drops', 'count': len(trash), 'prices': trash}, indent=2),
        encoding='utf-8',
    )
    healing_potions = export_healing_potions(args.dbc_dir)
    args.out_healing_potions.write_text(
        json.dumps({'source': 'local acore_world + Spell.dbc', 'count': len(healing_potions), 'items': healing_potions}, indent=2),
        encoding='utf-8',
    )
    vendor_sell = export_vendor_sell_catalog()
    args.out_vendor_sell_catalog.write_text(
        json.dumps(vendor_sell, indent=2),
        encoding='utf-8',
    )
    if args.emit_go:
        emit_go_table(items, args.emit_go, healing_potions=healing_potions)

    kinds = {}
    for it in items.values():
        kinds[it['kind']] = kinds.get(it['kind'], 0) + 1
    print(f'Exported {len(items)} consumables ({kinds}) -> {args.out_catalog}')
    print(f'Exported {len(trash)} white trash items -> {args.out_white_trash}')
    print(f'Exported {len(healing_potions)} healing potions -> {args.out_healing_potions}')
    print(f"Exported vendor sell catalog ({ {k: len(v) for k, v in vendor_sell['buckets'].items()} }) -> {args.out_vendor_sell_catalog}")
    for check in ('117', '3771', '4599', '8952', '1708', '1645', '8766'):
        if check in items:
            it = items[check]
            print(f"  sample {check} {it['name']}: kind={it['kind']} req={it['required_level']} spell={it['spell_id']} hp/s={it['hp_per_sec']} mp/s={it['mana_per_sec']}")
    for check in ('118', '929', '1710', '3928', '13446', '22829', '33447'):
        if check in healing_potions:
            it = healing_potions[check]
            print(f"  potion {check} {it['name']}: req={it['required_level']} spell={it['spell_id']} heal={it['min_heal']}-{it['max_heal']}")


if __name__ == '__main__':
    main()
