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


def emit_go_table(items: dict, go_path: Path):
    lines = [
        'package main',
        '',
        '// Auto-generated by scripts/export_consumables_catalog.py from local acore_world + Spell.dbc.',
        '// Reviewed ordinary food, drink, combo consumables and Orc wolf mount items.',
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
    if args.emit_go:
        emit_go_table(items, args.emit_go)

    kinds = {}
    for it in items.values():
        kinds[it['kind']] = kinds.get(it['kind'], 0) + 1
    print(f'Exported {len(items)} consumables ({kinds}) -> {args.out_catalog}')
    print(f'Exported {len(trash)} white trash items -> {args.out_white_trash}')
    for check in ('117', '3771', '4599', '8952', '1708', '1645', '8766'):
        if check in items:
            it = items[check]
            print(f"  sample {check} {it['name']}: kind={it['kind']} req={it['required_level']} spell={it['spell_id']} hp/s={it['hp_per_sec']} mp/s={it['mana_per_sec']}")


if __name__ == '__main__':
    main()
