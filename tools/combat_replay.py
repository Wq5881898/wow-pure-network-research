#!/usr/bin/env python3
"""Human-readable Chinese combat log & live text replay for pure-network leveling runs.

Read-only: never interferes with any live worker or bridge session.

Usage:
  python -X utf8 -B tools/combat_replay.py --latest --char-guid 14 --tail 25
  python -X utf8 -B tools/combat_replay.py --run ora_tanaris_manual_40_43_20261229_r12_s1
  python -X utf8 -B tools/combat_replay.py --follow --char-guid 14 --interval 5
"""

from __future__ import annotations

import argparse
import datetime
import json
import pathlib
import sys
import time
from typing import Any

TZ = datetime.timezone(datetime.timedelta(hours=8))
RESULTS_DIR = pathlib.Path(__file__).resolve().parent.parent / "results" / "pure_network"

MOB_NAMES: dict[int, str] = {
    5419: "石化蜥蜴(Glasshide Basilisk)",
    5420: "巨型石化蜥蜴(Glasshide Gazer)",
    5422: "沙漠毒蝎(Scorpid Hunter)",
    5423: "毒尾蝎(Scorpid Tail Lasher)",
    5425: "饥饿土狼(Starving Blisterpaw)",
    5426: "暴躁土狼(Blisterpaw Hyena)",
    5428: "大鹏鸟(Roc)",
    5429: "火焰大鹏(Fire Roc)",
    4393: "泥浆怪(Mire Lord)",
    4394: "软泥怪(Black Slime)",
}


def fmt_ts(epoch: float | None) -> str:
    if not epoch:
        return "--:--:--"
    return datetime.datetime.fromtimestamp(float(epoch), tz=TZ).strftime("%H:%M:%S")


def mob_label(entry: int | None, level: int | None = None) -> str:
    if entry is None:
        base = "未知怪"
    else:
        base = MOB_NAMES.get(int(entry), f"怪#{entry}")
    if level is not None:
        return f"Lv{level} {base}"
    return base


def _unit_map(trial: dict[str, Any]) -> dict[str, dict[str, Any]]:
    umap: dict[str, dict[str, Any]] = {}
    for u in trial.get("units") or []:
        g = str(u.get("guid") or "")
        if g:
            umap[g] = u
    for c in trial.get("contacts") or []:
        g = str(c.get("guid") or "")
        if g and g not in umap:
            umap[g] = c
    return umap


def build_timeline(trial: dict[str, Any]) -> list[tuple[float, str, str]]:
    """Return sorted list of (epoch, kind, formatted_line)."""
    events: list[tuple[float, str, str]] = []
    umap = _unit_map(trial)
    run_id = trial.get("run") or "?"
    init = trial.get("initial") or {}
    max_hp = int(init.get("max_health") or 0)

    def lookup(guid: str | None) -> str:
        if not guid:
            return "未知目标"
        u = umap.get(str(guid)) or {}
        return mob_label(u.get("entry"), u.get("level"))

    if trial.get("started"):
        lv = init.get("level", "?")
        xp = init.get("xp", "?")
        hp = init.get("health", "?")
        events.append((
            float(trial["started"]),
            "start",
            f"[{fmt_ts(trial['started'])}] [上线] {run_id} | Lv{lv} XP={xp} HP={hp}/{max_hp or '?'}",
        ))

    if trial.get("field_start"):
        ss = trial.get("surface_stats") or {}
        events.append((
            float(trial["field_start"]),
            "field_start",
            f"[{fmt_ts(trial['field_start'])}] [入场] 抵达猎区开始打怪 (跌落={ss.get('fall_events', 0)}, 陡坡={ss.get('steep_count', 0)})",
        ))

    # Kills & combat outcomes from combat_handoffs + contacts
    kill_idx = 0
    seen_dead: set[str] = set()
    for ch in trial.get("combat_handoffs") or []:
        ep = ch.get("epoch")
        if not ep:
            continue
        guid = str(ch.get("guid") or "")
        outcome = str(ch.get("outcome") or ch.get("action") or "")
        hp = ch.get("health")
        att = ch.get("attackers") or []
        mob = lookup(guid)
        if outcome in ("target_dead", "killed"):
            kill_idx += 1
            seen_dead.add(guid)
            xp_part = f" XP={ch['xp']}" if ch.get("xp") is not None else ""
            hp_part = f" 剩血={hp}/{max_hp or '?'}" if hp is not None else ""
            events.append((
                float(ep),
                "kill",
                f"[{fmt_ts(ep)}] [击杀 #{kill_idx}] {mob}{hp_part}{xp_part}",
            ))
        elif outcome in ("face_rejected", "approach_rejected", "retreat", "abort", "combat_recovery_retreat"):
            events.append((
                float(ep),
                "warn",
                f"[{fmt_ts(ep)}] [异常交战] {outcome} | 目标={mob} | 攻击者={len(att)}只 | 自身HP={hp}/{max_hp or '?'}",
            ))

    # If trial uses contacts with status=target_dead that weren't in combat_handoffs
    for c in trial.get("contacts") or []:
        ep = c.get("ended") or c.get("epoch")
        if not ep:
            continue
        guid = str(c.get("guid") or "")
        st = str(c.get("status") or c.get("outcome") or "")
        if st == "target_dead" and guid not in seen_dead:
            kill_idx += 1
            seen_dead.add(guid)
            mob = mob_label(c.get("entry"), c.get("level"))
            hp = c.get("self_health_end") or c.get("health")
            hp_part = f" 剩血={hp}/{max_hp or '?'}" if hp is not None else ""
            events.append((
                float(ep),
                "kill",
                f"[{fmt_ts(ep)}] [击杀 #{kill_idx}] {mob}{hp_part}",
            ))

    # Field leash retreats & resumes
    for r in trial.get("field_leash_resumes") or []:
        ep = r.get("epoch")
        if not ep:
            continue
        events.append((
            float(ep),
            "retreat",
            f"[{fmt_ts(ep)}] [野外拉脱] 状态={r.get('status')} | 原因={r.get('reason')} | "
            f"撤退{r.get('distance_retreated', 0)}yd({r.get('retreat_seconds', 0)}s) "
            f"中途截停={r.get('partial_stops', 0)}次 | 冷却怪={len(r.get('cooled_down_guids') or [])}只",
        ))

    # Recovery incoming decisions
    for dec in trial.get("recovery_incoming_decisions") or []:
        ep = dec.get("epoch")
        if not ep:
            continue
        atts = dec.get("attackers") or []
        att_txt = ", ".join(mob_label(a.get("entry"), a.get("level")) for a in atts) if atts else "无/重连态"
        events.append((
            float(ep),
            "decision",
            f"[{fmt_ts(ep)}] [恢复期遇袭决策] {dec.get('decision')} ({dec.get('reason')}) | "
            f"自身HP={dec.get('self_hp')}/{dec.get('max_hp') or max_hp or '?'} | 来袭={att_txt}",
        ))

    # Attack stop reason (if recorded with epoch or fallback to field_end)
    asr = trial.get("attack_stop_reason")
    if isinstance(asr, dict) and asr:
        ep = asr.get("epoch") or trial.get("field_end") or trial.get("finished")
        if ep:
            atts = asr.get("directed_attackers") or []
            events.append((
                float(ep) - 0.01,
                "stop",
                f"[{fmt_ts(ep)}] [停手触发] branch={asr.get('branch')} | 围攻={len(atts)}只(最高Lv{asr.get('max_attacker_level')}) | "
                f"自身HP={asr.get('health')}/{asr.get('max_health')} | 目标残血={asr.get('target_health')}/{asr.get('target_max_health')}",
            ))

    if trial.get("field_end"):
        events.append((
            float(trial["field_end"]),
            "field_end",
            f"[{fmt_ts(trial['field_end'])}] [离场回城] 击杀={trial.get('kills', 0)} | 原因={trial.get('field_stop') or '满窗正常离场'}",
        ))

    if trial.get("finished"):
        fin = trial.get("final") or {}
        ts_info = trial.get("town_service") or {}
        ts_txt = f" 城内整备={ts_info.get('status')}" if ts_info else ""
        err_txt = f" 错误={trial.get('error')}" if trial.get("error") else ""
        events.append((
            float(trial["finished"]),
            "finish",
            f"[{fmt_ts(trial['finished'])}] [本段结束] safe65={trial.get('safe65')} | "
            f"Lv{fin.get('level', '?')} XP={fin.get('xp', '?')} HP={fin.get('health', '?')} | "
            f"总杀={trial.get('kills', 0)}{ts_txt}{err_txt}",
        ))

    events.sort(key=lambda x: x[0])
    return events


def find_latest_trial(char_guid: str) -> pathlib.Path | None:
    candidates = sorted(
        RESULTS_DIR.glob("trial_*.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for p in candidates[:40]:
        try:
            with p.open("r", encoding="utf-8") as f:
                head = f.read(4096)
            if f'"char_guid": "{char_guid}"' in head or f'"char_guid":"{char_guid}"' in head:
                return p
        except OSError:
            continue
    return None


def load_json_safe(path: pathlib.Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def main() -> int:
    ap = argparse.ArgumentParser(description="Human-readable Chinese combat replay & live monitor")
    ap.add_argument("--run", help="Specific run_id (without trial_ prefix / .json suffix)")
    ap.add_argument("--latest", action="store_true", help="Replay latest trial for --char-guid")
    ap.add_argument("--follow", action="store_true", help="Live follow latest trial for --char-guid")
    ap.add_argument("--char-guid", default="14", help="Character GUID (default: 14)")
    ap.add_argument("--tail", type=int, default=0, help="Only print last N events (0 = all)")
    ap.add_argument("--interval", type=float, default=5.0, help="Poll interval seconds in --follow mode")
    args = ap.parse_args()

    if args.follow:
        print(f"=== 实时战斗文字监控启动 (char_guid={args.char_guid}, 每 {args.interval:.0f}s 刷新, Ctrl+C 退出) ===", flush=True)
        current_path: pathlib.Path | None = None
        seen_keys: set[tuple[float, str, str]] = set()
        try:
            while True:
                p = find_latest_trial(args.char_guid)
                if p and p != current_path:
                    current_path = p
                    seen_keys.clear()
                    print(f"\n--- 切换监控段: {p.name} ---", flush=True)
                if current_path:
                    data = load_json_safe(current_path)
                    if data:
                        tl = build_timeline(data)
                        new_items = [item for item in tl if item not in seen_keys]
                        if not seen_keys and args.tail > 0 and len(new_items) > args.tail:
                            for item in new_items[:-args.tail]:
                                seen_keys.add(item)
                            new_items = new_items[-args.tail:]
                        for item in new_items:
                            seen_keys.add(item)
                            print(item[2], flush=True)
                time.sleep(args.interval)
        except KeyboardInterrupt:
            print("\n=== 监控已退出 ===")
            return 0

    if args.run:
        path = RESULTS_DIR / f"trial_{args.run}.json"
    else:
        path = find_latest_trial(args.char_guid)
        if not path:
            print(f"未找到 char_guid={args.char_guid} 的 trial 记录", file=sys.stderr)
            return 1

    data = load_json_safe(path)
    if not data:
        print(f"无法读取 {path}", file=sys.stderr)
        return 1

    tl = build_timeline(data)
    if args.tail > 0:
        tl = tl[-args.tail:]
    print(f"=== 文字战斗回放: {data.get('run')} (总杀={data.get('kills', 0)}, safe65={data.get('safe65')}) ===")
    for _, _, line in tl:
        print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
