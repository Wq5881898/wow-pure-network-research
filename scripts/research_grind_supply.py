"""Read-only item/vendor research for the grind loop."""
import json
import os
import subprocess
import sys
from pathlib import Path
from check_route_safety import database_settings, MYSQL

ENTRIES = [771, 3171, 4562, 828, 2643, 818, 3287, 5466, 4867, 4872, 769]
CENTERS = {'Kargal': (303.432, -3686.16), 'Uzzek': (185.746, -3597.21),
           'RazorHill_Jark': (321.548, -4838.4)}


def query(sql, db=None):
    host, port, user, password, default_db = database_settings()
    target = db or default_db
    result = subprocess.run([MYSQL, '-h', host, '-P', port, '-u', user, '-N', '-B',
                             target, '-e', sql],
                            env={**os.environ, 'MYSQL_PWD': password}, capture_output=True,
                            text=True, timeout=90)
    if result.returncode:
        print('QUERY_FAILED', sql[:80], result.stderr.strip()[:200])
        return []
    return [row.split('\t') for row in result.stdout.splitlines()]


def main():
    ids = ','.join(map(str, ENTRIES))
    items = query(f"SELECT entry,name,Quality,class,subclass,InventoryType,armor,SellPrice,"
                  f"ItemLevel,RequiredLevel,Bonding FROM item_template WHERE entry IN ({ids})")
    quest_use = query("SELECT RequiredItemId,COUNT(*) FROM quest_template WHERE RequiredItemId IN "
                      f"({ids}) GROUP BY RequiredItemId")
    print('ITEMS')
    for row in items:
        print('\t'.join(row))
    print('QUEST_ITEM_USE', quest_use)
    for label, (x, y) in CENTERS.items():
        rows = query("SELECT n.entry,ct.name,round(c.position_x,1),round(c.position_y,1),"
                      "round(c.position_z,1),COUNT(*) FROM creature c "
                      "JOIN creature_template ct ON ct.entry=c.id1 "
                      "JOIN npc_vendor v ON v.entry=c.id1 WHERE c.map=1 AND "
                      f"ABS(c.position_x-{x})<600 AND ABS(c.position_y-{y})<600 "
                      "GROUP BY n.entry,ct.name,c.position_x,c.position_y,c.position_z "
                      "ORDER BY ABS(c.position_x-%f)+ABS(c.position_y-%f) LIMIT 12" % (x, y))
        print('VENDORS', label, rows)
    if len(sys.argv) > 1 and sys.argv[1] == 'vendors':
        for entry in (3164, 3163, 3159, 3314, 3186):
            rows = query(f"SELECT v.item, i.name, i.SellPrice, i.InventoryType FROM npc_vendor v "
                         f"JOIN item_template i ON i.entry=v.item WHERE v.entry={entry} "
                         "AND (i.class=2 OR i.class=4) LIMIT 40")
            print('ARMOR_WEAPONS', entry, rows)


if __name__ == '__main__':
    main()
