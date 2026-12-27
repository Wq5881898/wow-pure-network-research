"""Strict offline decoder for captured AzerothCore 3.3.5 object updates."""
import argparse
import base64
import copy
import hashlib
import json
import math
import struct
import zlib
from agent_wow_attackers import AttackerIndex
from pathlib import Path

MAX_BYTES = 8 << 20

# Verified against local AzerothCore UnitDefines.h:254-289 and Unit.h:784
UNIT_FLAG_SERVER_CONTROLLED = 0x00000001
UNIT_FLAG_DISABLE_MOVE = 0x00000004
UNIT_FLAG_SILENCED = 0x00002000
UNIT_FLAG_PACIFIED = 0x00020000
UNIT_FLAG_STUNNED = 0x00040000
UNIT_FLAG_IN_COMBAT = 0x00080000
UNIT_FLAG_TAXI_FLIGHT = 0x00100000
UNIT_FLAG_DISARMED = 0x00200000
UNIT_FLAG_CONFUSED = 0x00400000
UNIT_FLAG_FLEEING = 0x00800000
UNIT_FLAG_POSSESSED = 0x01000000
UNIT_FLAG_CROWD_CONTROLLED_MASK = UNIT_FLAG_STUNNED | UNIT_FLAG_CONFUSED | UNIT_FLAG_FLEEING
MOVEMENTFLAG_ROOT = 0x00000800

# Verified against local AzerothCore 3.3.5a source:
# - Entities/Object/Updates/UpdateFields.h:31,131,161 (OBJECT_END=6,
#   UNIT_FIELD_BYTES_1 = 6+0x44 = 74, UNIT_FIELD_BYTES_2 = 6+0x74 = 122)
# - Entities/Unit/UnitDefines.h:24-46 (UnitBytes1Offsets, UnitStandStateType)
# - Entities/Unit/UnitDefines.h:127-134 (SheathState, MAX_SHEATH_STATE=3)
# - Entities/Unit/Unit.h:1779-1780, Unit.cpp:13131-13144 (SMSG_STANDSTATE_UPDATE 0x29D)
UNIT_FIELD_BYTES_1 = 0x0006 + 0x0044  # 74
UNIT_FIELD_BYTES_2 = 0x0006 + 0x0074  # 122

UNIT_STAND_STATE_STAND = 0
UNIT_STAND_STATE_SIT = 1
UNIT_STAND_STATE_SIT_CHAIR = 2
UNIT_STAND_STATE_SLEEP = 3
UNIT_STAND_STATE_SIT_LOW_CHAIR = 4
UNIT_STAND_STATE_SIT_MEDIUM_CHAIR = 5
UNIT_STAND_STATE_SIT_HIGH_CHAIR = 6
UNIT_STAND_STATE_DEAD = 7
UNIT_STAND_STATE_KNEEL = 8
UNIT_STAND_STATE_SUBMERGED = 9
UNIT_STAND_STATE_NAMES = {
    UNIT_STAND_STATE_STAND: "stand",
    UNIT_STAND_STATE_SIT: "sit",
    UNIT_STAND_STATE_SIT_CHAIR: "sit_chair",
    UNIT_STAND_STATE_SLEEP: "sleep",
    UNIT_STAND_STATE_SIT_LOW_CHAIR: "sit_low_chair",
    UNIT_STAND_STATE_SIT_MEDIUM_CHAIR: "sit_medium_chair",
    UNIT_STAND_STATE_SIT_HIGH_CHAIR: "sit_high_chair",
    UNIT_STAND_STATE_DEAD: "dead",
    UNIT_STAND_STATE_KNEEL: "kneel",
    UNIT_STAND_STATE_SUBMERGED: "submerged",
}

SHEATH_STATE_UNARMED = 0
SHEATH_STATE_MELEE = 1
SHEATH_STATE_RANGED = 2
MAX_SHEATH_STATE = 3
SHEATH_STATE_NAMES = {
    SHEATH_STATE_UNARMED: "unarmed",
    SHEATH_STATE_MELEE: "melee",
    SHEATH_STATE_RANGED: "ranged",
}

# Verified against local AzerothCore Player.h:557-562 (enum MirrorTimerType)
MIRROR_TIMER_NAMES = {
    0: "fatigue",
    1: "breath",
    2: "fire",
}

# Verified against local AzerothCore Player.h:825-834 (enum EnviromentalDamage)
ENVIRONMENTAL_DAMAGE_NAMES = {
    0: "exhausted",
    1: "drowning",
    2: "fall",
    3: "lava",
    4: "slime",
    5: "fire",
    6: "fall_to_void",
}


# Verified against local AzerothCore:
# - Entities/Object/ObjectGuid.h:31-40 (TYPEID_GAMEOBJECT = 5)
# - Entities/Object/Updates/UpdateFields.h:24-30, 395-406 (OBJECT_END = 6,
#   GAMEOBJECT_DISPLAYID = 8, GAMEOBJECT_FLAGS = 9, GAMEOBJECT_BYTES_1 = 17)
# - Entities/GameObject/GameObject.h:203-210 (GAMEOBJECT_BYTES_1 bytes:
#   0=GOState, 1=GameobjectTypes, 2=ArtKit, 3=AnimProgress)
# - Entities/GameObject/GameObjectData.h:706-711 (enum GOState)
# - SharedDefines.h:1562-1616 (enum GameobjectTypes, enum GameObjectFlags)
# - Entities/GameObject/GameObject.cpp:174, 2509, 2966 (collision active iff
#   GetGoState() == GO_STATE_READY or IsTransport())
TYPEID_GAMEOBJECT = 5
GAMEOBJECT_DISPLAYID = 0x0008
GAMEOBJECT_FLAGS = 0x0009
GAMEOBJECT_BYTES_1 = 0x0011

GAMEOBJECT_TYPE_DOOR = 0
GAMEOBJECT_TYPE_BUTTON = 1
GAMEOBJECT_TYPE_TRAPDOOR = 35
DOOR_GAMEOBJECT_TYPES = (GAMEOBJECT_TYPE_DOOR, GAMEOBJECT_TYPE_TRAPDOOR)

GO_STATE_ACTIVE = 0
GO_STATE_READY = 1
GO_STATE_ACTIVE_ALTERNATIVE = 2
GO_STATE_NAMES = {
    GO_STATE_ACTIVE: "active",
    GO_STATE_READY: "ready",
    GO_STATE_ACTIVE_ALTERNATIVE: "active_alternative",
}

GO_FLAG_IN_USE = 0x00000001
GO_FLAG_LOCKED = 0x00000002
GO_FLAG_INTERACT_COND = 0x00000004
GO_FLAG_TRANSPORT = 0x00000008
GO_FLAG_NOT_SELECTABLE = 0x00000010
GO_FLAG_NODESPAWN = 0x00000020
GO_FLAG_TRIGGERED = 0x00000040
GO_FLAG_DAMAGED = 0x00000200
GO_FLAG_DESTROYED = 0x00000400


class DecodeError(ValueError):
    pass


class Reader:
    def __init__(self, data):
        self.data, self.pos = data, 0

    def take(self, n):
        if n < 0 or self.pos + n > len(self.data):
            raise DecodeError(f"truncated payload at {self.pos}, need {n}")
        out = self.data[self.pos:self.pos+n]
        self.pos += n
        return out

    def unpack(self, fmt):
        return struct.unpack("<" + fmt, self.take(struct.calcsize("<" + fmt)))

    def u8(self): return self.unpack("B")[0]
    def u16(self): return self.unpack("H")[0]
    def u32(self): return self.unpack("I")[0]
    def i32(self): return self.unpack("i")[0]

    def floats(self, n):
        values = self.unpack("f" * n)
        if not all(map(math.isfinite, values)):
            raise DecodeError("nonfinite coordinate")
        return list(values)

    def guid(self):
        mask = self.u8()
        return str(sum(self.u8() << (8*i) for i in range(8) if mask & (1 << i)))

    def end(self):
        if self.pos != len(self.data):
            raise DecodeError(f"trailing bytes: {len(self.data)-self.pos}")

    def string(self):
        end = self.data.find(b"\0", self.pos)
        if end < 0 or end-self.pos > 4096:
            raise DecodeError("unterminated/oversize string")
        return self.take(end-self.pos+1)[:-1].decode("utf-8")


def creature_query(data):
    r = Reader(data)
    entry = r.u32()
    if entry & 0x80000000:
        r.end()
        return {"entry": entry & 0x7fffffff, "found": False}
    names = [r.string() for _ in range(4)]
    title, icon = r.string(), r.string()
    flags, creature_type, family, rank = r.unpack("4I")
    credit = list(r.unpack("2I"))
    models = list(r.unpack("4I"))
    modifiers = r.floats(2)
    leader = r.u8()
    items = list(r.unpack("6I"))
    movement_id = r.u32()
    r.end()
    return {"entry": entry, "found": True, "name": names[0], "alternate_names": names[1:], "title": title, "icon": icon,
            "type_flags": flags, "creature_type": creature_type, "family": family, "rank": rank,
            "kill_credit": credit, "models": models, "modifiers": modifiers, "racial_leader": leader,
            "quest_items": items, "movement_id": movement_id}


def monster_move(data):
    r = Reader(data)
    guid = r.guid()
    toggle = r.u8()
    start = r.floats(3)
    spline_id, kind = r.u32(), r.u8()
    out = {"guid": guid, "start_xyz": start, "spline_id": spline_id, "move_type": kind, "toggle": toggle}
    if kind == 1:
        r.end()
        return {**out, "stopped": True}
    if kind == 2: out["facing_point"] = r.floats(3)
    elif kind == 3: out["facing_guid"] = str(r.unpack("Q")[0])
    elif kind == 4: out["facing_angle"] = r.floats(1)[0]
    elif kind != 0: raise DecodeError("unknown monster move type")
    flags = r.u32()
    out["spline_flags"] = flags
    if flags & 0x200000:
        out["animation"] = {"id": r.u8(), "start_ms": r.u32()}
    out["duration_ms"] = r.u32()
    if flags & 0x800:
        out["vertical_acceleration"] = r.floats(1)[0]
        out["effect_start_ms"] = r.u32()
    count = r.u32()
    if not 1 <= count <= 100000: raise DecodeError("invalid monster path node count")
    if flags & 0x42000:
        out["path_kind"] = "catmullrom"
        points = [r.floats(3) for _ in range(count)]
    else:
        out["path_kind"] = "linear"
        destination = r.floats(3)
        middle = [(a+b)/2 for a, b in zip(start, destination)]
        points = []
        for _ in range(count-1):
            packed = r.u32()
            parts = [(packed & 0x7ff, 11), ((packed >> 11) & 0x7ff, 11), ((packed >> 22) & 0x3ff, 10)]
            offsets = [(v-(1<<bits) if v & (1<<(bits-1)) else v)/4 for v, bits in parts]
            points.append([m-v for m, v in zip(middle, offsets)])
        points.append(destination)
    r.end()
    out["path_xyz"] = [start, *points]
    out["position_semantics"] = "server-directed path, not observed arrival"
    return out


def attack_stop(data):
    r = Reader(data)
    attacker = r.guid()
    # CombatHandler::SendAttackStop(nullptr) emits only the attacker's
    # packed GUID. This says nothing about a target's death.
    if r.pos == len(data):
        return {'attacker_guid': attacker, 'target_guid': None, 'target_dead': None}
    target = r.guid()
    dead = r.u32()
    r.end()
    return {"attacker_guid": attacker, "target_guid": target, "target_dead": bool(dead)}


def loot_packet(op,data):
    r=Reader(data)
    if op==0x160:
        out={'guid':str(r.unpack('Q')[0]),'loot_type':r.u8()}
        if out['loot_type']==0:out['error']=r.u8()
        else:
            out['money']=r.u32();out['items']=[]
            for _ in range(r.u8()):
                slot=r.u8();item,count,display,suffix,prop=r.unpack('5I');slot_type=r.u8()
                out['items'].append({'slot':slot,'entry':item,'count':count,'display':display,'suffix':suffix,'property':prop,'slot_type':slot_type})
    elif op==0x161:out={'guid':str(r.unpack('Q')[0]),'released':bool(r.u8())}
    elif op==0x162:out={'slot_removed':r.u8()}
    elif op==0x166:
        out={'player_guid':str(r.unpack('Q')[0])}
        out.update(zip(('received','created','show_chat'),r.unpack('3I')))
        out['bag_slot']=r.u8()
        out.update(zip(('item_slot','entry','suffix','property','count','inventory_count'),r.unpack('6I')))
    else:raise DecodeError('unknown loot opcode')
    r.end();return out


def quest_packet(op,data):
    r=Reader(data)
    out={'guid':str(r.unpack('Q')[0])}
    if op==0x17d:
        out['menu_id']=r.u32();out['text_id']=r.u32();out['options']=[]
        n=r.u32()
        if n>64:raise DecodeError('too many gossip options')
        for _ in range(n):
            option=r.u32();icon=r.u8();coded=r.u8();money=r.u32();text=r.string();box=r.string()
            out['options'].append({'option':option,'text':text})
        out['quests']=[]
        n=r.u32()
        if n>64:raise DecodeError('too many gossip quests')
        for _ in range(n):
            quest,icon,level,flags=r.unpack('IIiI');repeatable=r.u8();title=r.string()
            out['quests'].append({'quest':quest,'icon':icon,'level':level,'flags':flags,'title':title})
        r.end()
    elif op==0x185:
        out['greeting']=r.string();out['emote_delay']=r.u32();out['emote']=r.u32();out['quests']=[]
        for _ in range(r.u8()):
            quest,icon,level,flags=r.unpack('IIiI');repeatable=r.u8();title=r.string()
            out['quests'].append({'quest':quest,'icon':icon,'level':level,'flags':flags,'repeatable':repeatable,'title':title})
        r.end()
    elif op==0x188:
        out['divider']=str(r.unpack('Q')[0]);out['quest']=r.u32()
        out['title']=r.string();out['details']=r.string();out['objectives']=r.string()
        out['activate_accept']=r.u8();out['flags']=r.u32();out['suggested_players']=r.u32();out['is_finished']=r.u8()
        # Reward trailer is retained raw, not mislabeled as fully parsed details.
        out['reward_trailer_base64']=base64.b64encode(r.take(len(data)-r.pos)).decode()
        out['parse_scope']='details prefix and raw reward trailer'
    else:raise DecodeError('unknown quest opcode')
    return out


def attacker_state(data):
    r = Reader(data)
    hit_info = r.u32()
    attacker, target = r.guid(), r.guid()
    full_damage, overkill, count = r.u32(), r.u32(), r.u8()
    if not 1 <= count <= 2: raise DecodeError("invalid damage school count")
    damages=[]
    for _ in range(count):
        school = r.u32(); amount_float = r.unpack("f")[0]; amount = r.u32()
        if not math.isfinite(amount_float): raise DecodeError("nonfinite damage")
        damages.append({"school_mask":school,"amount":amount,"amount_float":amount_float})
    absorbs = []
    if hit_info & (0x20 | 0x40): absorbs=[r.u32() for _ in range(count)]
    resists = []
    if hit_info & (0x80 | 0x100): resists=[r.u32() for _ in range(count)]
    victim_state=r.u8(); unknown=r.u32(); spell_id=r.u32()
    blocked=r.u32() if hit_info & 0x2000 else 0
    if hit_info & 0x800000: r.u32()
    if hit_info & 0x01: r.take(4+4*10+4)
    r.end()
    return {"hit_info":hit_info,"attacker_guid":attacker,"target_guid":target,"full_damage":full_damage,"overkill":overkill,"damages":damages,"absorbs":absorbs,"resists":resists,"victim_state":victim_state,"blocked":blocked,"spell_id":spell_id}


def movement(r):
    flags = r.u16()
    if flags & ~0x3ff:
        raise DecodeError(f"unknown update flags {flags:#x}")
    result = {"update_flags": flags}
    if flags & 0x20:
        mf, extra, clock = r.u32(), r.u16(), r.u32()
        result.update(position_xyzo=r.floats(4), movement_flags=mf, movement_clock=clock)
        if mf & 0x200:
            ride = dict(guid=r.guid(), local_xyzo=r.floats(4), time=r.u32(), seat=r.unpack('b')[0])
            if extra & 0x400: ride['time2'] = r.u32()
            result['transport'] = ride
        if mf & 0x2200000 or extra & 0x20: r.take(4)
        r.take(4)
        if mf & 0x1000: r.take(16)
        if mf & 0x4000000: r.take(4)
        result["speeds"] = r.floats(9)
        if mf & 0x8000000:
            sf = r.u32()
            if sf & 0x20000: r.take(4)
            elif sf & 0x10000: r.take(8)
            elif sf & 0x8000: r.take(12)
            r.take(28)
            nodes = r.u32()
            if nodes > 100000: raise DecodeError("spline node count exceeds bound")
            r.take(nodes*12+1+12)
            result["spline_nodes"] = nodes
    elif flags & 0x100:
        r.guid()
        xyz = r.floats(3)
        r.take(12)
        orientation = r.floats(1)[0]
        r.take(4)
        result["position_xyzo"] = xyz + [orientation]
    elif flags & 0x40:
        result["position_xyzo"] = r.floats(4)
    if flags & 8: r.take(4)
    if flags & 0x10: r.take(4)
    if flags & 4: result["victim_guid"] = r.guid()
    if flags & 2: result['transport_progress_ms'] = r.u32()
    if flags & 0x80: r.take(8)
    if flags & 0x200: r.take(8)
    return result


def fields(r):
    masks = [r.u32() for _ in range(r.u8())]
    return {str(i*32+b): r.u32() for i, mask in enumerate(masks) for b in range(32) if mask & (1 << b)}


def decompress(data):
    r = Reader(data)
    expected = r.u32()
    if expected > MAX_BYTES: raise DecodeError("decompression size exceeds bound")
    decoder = zlib.decompressobj()
    try:
        raw = decoder.decompress(r.take(len(data)-4), expected+1)
    except zlib.error as exc:
        raise DecodeError(f"zlib: {exc}") from exc
    if len(raw) != expected or not decoder.eof or decoder.unconsumed_tail or decoder.unused_data:
        raise DecodeError("compressed stream length/completion mismatch")
    return raw


def updates(data):
    r = Reader(data)
    count = r.u32()
    if count > 100000: raise DecodeError("update count exceeds bound")
    out = []
    for _ in range(count):
        kind = r.u8()
        if kind in (4, 5):
            n = r.u32()
            if n > 100000: raise DecodeError("GUID count exceeds bound")
            out.append({"kind": kind, "guids": [r.guid() for _ in range(n)]})
            continue
        if kind not in (0, 1, 2, 3): raise DecodeError(f"unknown update type {kind}")
        event = {"kind": kind, "guid": r.guid()}
        if kind in (2, 3): event["type_id"] = r.u8()
        if kind in (1, 2, 3): event["movement"] = movement(r)
        if kind != 1: event["fields"] = fields(r)
        out.append(event)
    r.end()
    return out


def _decode_force_speed_change(data, *, has_extra_byte=False):
    try:
        r = Reader(data)
        guid = r.guid()
        r.u32()
        if has_extra_byte:
            r.u8()
        speed = r.floats(1)[0]
        if math.isfinite(speed) and 0.1 <= speed <= 60.0:
            return guid, float(speed)
    except (DecodeError, ValueError, struct.error):
        pass
    return None, None


def mirror_timer_packet(op, data):
    """Decode SMSG_START/PAUSE/STOP_MIRROR_TIMER (MiscPackets.cpp:101-126)."""
    r = Reader(data)
    if op == 0x1D9:
        timer_id = r.u32()
        value = r.u32()
        max_value = r.u32()
        scale = r.i32()
        paused = bool(r.u8())
        spell_id = r.u32()
        r.end()
        return {
            "timer": timer_id,
            "name": MIRROR_TIMER_NAMES.get(timer_id, f"timer_{timer_id}"),
            "value_ms": value,
            "max_value_ms": max_value,
            "scale": scale,
            "paused": paused,
            "spell_id": spell_id,
        }
    if op == 0x1DA:
        timer_id = r.u32()
        paused = bool(r.u8())
        r.end()
        return {
            "timer": timer_id,
            "name": MIRROR_TIMER_NAMES.get(timer_id, f"timer_{timer_id}"),
            "paused": paused,
        }
    if op == 0x1DB:
        timer_id = r.u32()
        r.end()
        return {
            "timer": timer_id,
            "name": MIRROR_TIMER_NAMES.get(timer_id, f"timer_{timer_id}"),
        }
    raise DecodeError(f"unknown mirror timer opcode {op:#x}")


def environmental_damage_packet(data):
    """Decode SMSG_ENVIRONMENTAL_DAMAGE_LOG 0x1FC (CombatLogPackets.cpp:20-29)."""
    r = Reader(data)
    victim = str(r.unpack("Q")[0])
    dmg_type = r.u8()
    amount, resisted, absorbed = r.unpack("3I")
    r.end()
    return {
        "victim_guid": victim,
        "damage_type": dmg_type,
        "damage_name": ENVIRONMENTAL_DAMAGE_NAMES.get(dmg_type, f"env_{dmg_type}"),
        "amount": amount,
        "resisted": resisted,
        "absorbed": absorbed,
    }


def client_control_update_packet(data):
    """Decode SMSG_CLIENT_CONTROL_UPDATE 0x159 (Player.cpp:12943-12946)."""
    r = Reader(data)
    guid = r.guid()
    allow_move = bool(r.u8())
    r.end()
    return {"guid": guid, "allow_move": allow_move}


def transfer_pending_packet(data):
    """Decode SMSG_TRANSFER_PENDING 0x03F (Player.cpp:1561-1565)."""
    r = Reader(data)
    map_id = r.u32()
    out = {"map": map_id}
    if r.pos + 8 == len(data):
        out["transport_entry"] = r.u32()
        out["orig_map"] = r.u32()
    r.end()
    return out


def new_world_packet(data):
    """Decode SMSG_NEW_WORLD 0x03E (Player.cpp:1581-1589)."""
    r = Reader(data)
    map_id = r.u32()
    xyzo = r.floats(4)
    r.end()
    return {"map": map_id, "position_xyzo": xyzo}


def transfer_aborted_packet(data):
    """Decode SMSG_TRANSFER_ABORTED 0x040 (Player.cpp:11734-11751)."""
    r = Reader(data)
    map_id = r.u32()
    reason = r.u8()
    out = {"map": map_id, "reason": reason}
    if r.pos < len(data):
        out["arg"] = r.u8()
    r.end()
    return out


def estimate_mirror_timer(entry, now_monotonic_ms=None):
    """Estimate current value and remaining seconds for an active mirror timer."""
    if not isinstance(entry, dict):
        return None
    val = int(entry.get("value_ms", 0))
    max_val = max(1, int(entry.get("max_value_ms", 1)))
    scale = int(entry.get("scale", 0))
    paused = bool(entry.get("paused", False))
    updated_ms = int(entry.get("updated_monotonic_ms", 0) or 0)
    if now_monotonic_ms is None or paused:
        elapsed_ms = 0
    else:
        elapsed_ms = max(0, int(round(float(now_monotonic_ms))) - updated_ms)
    current_ms = max(0, min(max_val, val + scale * elapsed_ms))
    draining = (scale < 0) and not paused
    if draining:
        remaining_seconds = round(current_ms / (1000.0 * abs(scale)), 3)
    elif paused:
        remaining_seconds = round(current_ms / 1000.0, 3)
    else:
        remaining_seconds = None
    return {
        "timer": int(entry.get("timer", 0)),
        "name": str(entry.get("name", "")),
        "value_ms": val,
        "current_ms": int(current_ms),
        "max_value_ms": int(max_val),
        "ratio": round(current_ms / float(max_val), 4),
        "scale": scale,
        "paused": paused,
        "draining": draining,
        "remaining_seconds": remaining_seconds,
        "spell_id": int(entry.get("spell_id", 0)),
        "updated_sequence": int(entry.get("updated_sequence", 0)),
        "updated_monotonic_ms": updated_ms,
    }


def mirror_timer_safety_status(
    state,
    now_monotonic_ms=None,
    *,
    breath_warn_sec=15.0,
    fatigue_warn_sec=15.0,
    fire_warn_sec=5.0,
    hazard_damage_window_ms=6000,
):
    """Evaluate underwater breath, fatigue, and lava/slime hazard status from worldstate."""
    raw_timers = (state or {}).get("mirror_timers") or {}
    if now_monotonic_ms is None:
        now_monotonic_ms = 0
        for t in raw_timers.values():
            if isinstance(t, dict):
                now_monotonic_ms = max(now_monotonic_ms, int(t.get("updated_monotonic_ms") or 0))
        for dmg in ((state or {}).get("environmental_damage") or []):
            if isinstance(dmg, dict):
                now_monotonic_ms = max(now_monotonic_ms, int(dmg.get("monotonic_ms") or 0))

    timers = {}
    reasons = []
    must_surface = False
    must_retreat_shore = False
    in_hazard_liquid = False

    for name, entry in raw_timers.items():
        est = estimate_mirror_timer(entry, now_monotonic_ms)
        if est is None:
            continue
        timers[name] = est
        rem = est["remaining_seconds"]
        if name == "breath" and est["draining"] and rem is not None and rem <= float(breath_warn_sec):
            must_surface = True
            reasons.append(f"low_breath:{rem:.1f}s")
        elif name == "fatigue" and est["draining"] and rem is not None and rem <= float(fatigue_warn_sec):
            must_retreat_shore = True
            reasons.append(f"low_fatigue:{rem:.1f}s")
        elif name == "fire" and est["draining"] and (rem is None or rem <= float(fire_warn_sec)):
            in_hazard_liquid = True
            reasons.append(f"hazard_fire:{0.0 if rem is None else rem:.1f}s")

    self_guid = str(((state or {}).get("self") or {}).get("guid") or "")
    for dmg in reversed((state or {}).get("environmental_damage") or []):
        if not isinstance(dmg, dict):
            continue
        if self_guid and str(dmg.get("victim_guid") or "") != self_guid:
            continue
        dmg_ms = int(dmg.get("monotonic_ms") or 0)
        if now_monotonic_ms and (now_monotonic_ms - dmg_ms) > int(hazard_damage_window_ms):
            continue
        dname = dmg.get("damage_name")
        if dname in ("lava", "slime", "fire"):
            in_hazard_liquid = True
            reasons.append(f"env_damage:{dname}")
            break
        if dname == "drowning":
            must_surface = True
            reasons.append("env_damage:drowning")
            break
        if dname == "exhausted":
            must_retreat_shore = True
            reasons.append("env_damage:exhausted")
            break

    return {
        "safe": not (must_surface or must_retreat_shore or in_hazard_liquid),
        "must_surface": must_surface,
        "must_retreat_shore": must_retreat_shore,
        "in_hazard_liquid": in_hazard_liquid,
        "need_surface_or_shore": bool(must_surface or must_retreat_shore or in_hazard_liquid),
        "reasons": reasons,
        "timers": timers,
    }


def _try_update_active_cast(objects, op, data, seq, monotonic_ms, self_guid=None):
    """Best-effort cast state tracking from 0x130/0x131/0x132/0x133/0x2A6 without failing strict replay."""
    try:
        from agent_wow_spell_cast_evidence import decode_spell
        dec = decode_spell(op, data)
    except Exception:
        return
    if not dec:
        return
    if op == 0x131:
        caster = str(dec.get("caster") or "")
        cast_ms = int(dec.get("cast_time_ms") or 0)
        if caster in objects and cast_ms > 0:
            objects[caster]["active_cast"] = {
                "spell": int(dec.get("spell") or 0),
                "cast_count": int(dec.get("cast_count") or 0),
                "cast_time_ms": cast_ms,
                "started_sequence": seq,
                "started_monotonic_ms": int(monotonic_ms or 0),
            }
    elif op in (0x132, 0x133, 0x2A6):
        caster = str(dec.get("caster") or "")
        if caster in objects:
            objects[caster]["active_cast"] = None
    elif op == 0x130:
        spell_id = int(dec.get("spell") or 0)
        targets = [objects[str(self_guid)]] if (self_guid and str(self_guid) in objects) else list(objects.values())
        for obj in targets:
            ac = obj.get("active_cast")
            if isinstance(ac, dict) and (not spell_id or ac.get("spell") == spell_id):
                obj["active_cast"] = None


def summarize(obj):
    out = {k: v for k, v in obj.items() if k != "fields"}
    f = obj["fields"]
    out["field_count"] = len(f)
    out["entry"] = f.get("3", 0)
    speeds_live = obj.get("speeds_live") or {}
    mv_speeds = (obj.get("movement") or {}).get("speeds") or []
    run_sp = speeds_live.get("run")
    if run_sp is None and len(mv_speeds) >= 2 and math.isfinite(mv_speeds[1]) and 0.1 <= mv_speeds[1] <= 30.0:
        run_sp = float(mv_speeds[1])
    if run_sp is not None:
        out["run_speed"] = float(run_sp)
    walk_sp = speeds_live.get("walk")
    if walk_sp is None and len(mv_speeds) >= 1 and math.isfinite(mv_speeds[0]) and 0.1 <= mv_speeds[0] <= 30.0:
        walk_sp = float(mv_speeds[0])
    if walk_sp is not None:
        out["walk_speed"] = float(walk_sp)
    if obj.get('type_id') in (1,2):
        out['owner_guid']=str(f.get('6',0)|(f.get('7',0)<<32))
        out['stack_count']=f.get('14',0)
        out['stack_transmitted']='14' in f
    if obj.get("type_id") in (3, 4):
        for key, index in {"health": 0x18, "max_health": 0x20, "level": 0x36, "faction": 0x37, "npc_flags": 0x52, "bytes0": 0x17}.items():
            out[key] = f.get(str(index), 0)
        # Same precedent as stack_transmitted/unit_flags_transmitted: a field
        # the server never sent reads as creation zero, which is not a
        # transmitted zero value.
        out["health_transmitted"] = "24" in f
        out["powers"] = [f.get(str(0x19+i), 0) for i in range(7)]
        out["max_powers"] = [f.get(str(0x21+i), 0) for i in range(7)]
        out["race_id"] = out["bytes0"] & 0xFF
        out["class_id"] = (out["bytes0"] >> 8) & 0xFF
        out["gender"] = (out["bytes0"] >> 16) & 0xFF
        out["display_id"] = f.get("67", 0)
        out["native_display_id"] = f.get("68", 0)
        if "4" in f:
            try:
                _sc = struct.unpack("<f", struct.pack("<I", int(f["4"]) & 0xFFFFFFFF))[0]
                out["scale_x"] = float(_sc) if (math.isfinite(_sc) and 0.1 <= _sc <= 10.0) else 1.0
            except (ValueError, struct.error):
                out["scale_x"] = 1.0
        else:
            out["scale_x"] = 1.0
        out["power_type"] = (out["bytes0"] >> 24) & 0xFF
        out["mana"] = out["powers"][0]
        out["max_mana"] = out["max_powers"][0]
        out["bytes1"] = f.get("74", 0)
        out["bytes1_transmitted"] = str(UNIT_FIELD_BYTES_1) in f
        stand_state = obj["stand_state_override"] if "stand_state_override" in obj else (out["bytes1"] & 0xFF)
        out["stand_state"] = int(stand_state) & 0xFF
        out["stand_state_name"] = UNIT_STAND_STATE_NAMES.get(out["stand_state"], f"unknown_{out['stand_state']}")
        out["bytes2"] = f.get(str(UNIT_FIELD_BYTES_2), 0)
        out["bytes2_transmitted"] = str(UNIT_FIELD_BYTES_2) in f
        out["sheath_state"] = out["bytes2"] & 0xFF
        out["sheath_state_name"] = SHEATH_STATE_NAMES.get(out["sheath_state"], f"unknown_{out['sheath_state']}")
        out["mount_display_id"] = f.get("69", 0)
        out["mounted"] = bool(out["mount_display_id"])
        out["unit_flags"] = f.get("59", 0)
        out["unit_flags_transmitted"] = "59" in f
        out["in_combat"] = bool(f["59"] & 0x80000) if "59" in f else None
        uf = out["unit_flags"]
        mv_flags = int((obj.get("movement") or {}).get("movement_flags") or 0)
        out["stunned"] = bool(uf & UNIT_FLAG_STUNNED)
        out["confused"] = bool(uf & UNIT_FLAG_CONFUSED)
        out["fleeing"] = bool(uf & UNIT_FLAG_FLEEING)
        out["pacified"] = bool(uf & UNIT_FLAG_PACIFIED)
        out["silenced"] = bool(uf & UNIT_FLAG_SILENCED)
        out["disarmed"] = bool(uf & UNIT_FLAG_DISARMED)
        out["server_controlled"] = bool(uf & UNIT_FLAG_SERVER_CONTROLLED)
        out["disable_move"] = bool(uf & UNIT_FLAG_DISABLE_MOVE)
        out["taxi_flight"] = bool(uf & UNIT_FLAG_TAXI_FLIGHT)
        out["possessed"] = bool(uf & UNIT_FLAG_POSSESSED)
        # A later explicit unroot supersedes the cached movement snapshot.
        # New movement flags retire this override at the update boundary below.
        out["rooted"] = bool(obj.get("force_rooted", mv_flags & MOVEMENTFLAG_ROOT))
        out["client_control_disabled"] = bool(obj.get("client_control_disabled"))
        out["crowd_controlled"] = bool(uf & UNIT_FLAG_CROWD_CONTROLLED_MASK)
        out["active_cast"] = obj.get("active_cast")
        out["casting"] = bool(out["active_cast"])
        out["movement_blocked"] = bool(
            out["crowd_controlled"]
            or out["rooted"]
            or out["client_control_disabled"]
            or out["server_controlled"]
            or out["disable_move"]
            or out["taxi_flight"]
        )
        out["control_state"] = {
            "stunned": out["stunned"],
            "confused": out["confused"],
            "fleeing": out["fleeing"],
            "pacified": out["pacified"],
            "silenced": out["silenced"],
            "disarmed": out["disarmed"],
            "rooted": out["rooted"],
            "client_control_disabled": out["client_control_disabled"],
            "server_controlled": out["server_controlled"],
            "disable_move": out["disable_move"],
            "taxi_flight": out["taxi_flight"],
            "possessed": out["possessed"],
            "crowd_controlled": out["crowd_controlled"],
            "casting": out["casting"],
            "movement_blocked": out["movement_blocked"],
        }
        out["dynamic_flags"] = f.get("79", 0)
        out["dynamic_flags_transmitted"] = "79" in f
        out["lootable"] = bool(f.get("79", 0) & 0x1)
    if obj.get('type_id')==4:
        out['player_flags']=f.get('150',0)
        out['ammo_id']=f.get(str(0x94 + 0x41a))  # AzerothCore PLAYER_AMMO_ID (private).
        out['ghost']=bool(f.get('150',0)&0x10)
        # UNIT_END=0x94; 25 slots, five uint32 fields per slot.
        out['quest_log']=[{'slot':i,'quest':f.get(str(0x9e+5*i),0),'state':f.get(str(0x9f+5*i),0),'counters':[f.get(str(0xa0+5*i),0),f.get(str(0xa1+5*i),0)]} for i in range(25) if f.get(str(0x9e+5*i),0)]
    if obj.get("type_id") == TYPEID_GAMEOBJECT:
        out["display_id"] = f.get(str(GAMEOBJECT_DISPLAYID), 0)
        out["go_flags"] = f.get(str(GAMEOBJECT_FLAGS), 0)
        out["go_flags_transmitted"] = str(GAMEOBJECT_FLAGS) in f
        out["go_bytes1_transmitted"] = str(GAMEOBJECT_BYTES_1) in f
        if str(GAMEOBJECT_BYTES_1) in f:
            out.update(decode_gameobject_bytes1(f[str(GAMEOBJECT_BYTES_1)]))
        else:
            out["go_bytes1"] = None
            out["go_state"] = None
            out["go_state_name"] = None
            out["go_type"] = None
            out["go_art_kit"] = None
            out["go_anim_progress"] = None
        if "4" in f:
            try:
                _sc = struct.unpack("<f", struct.pack("<I", int(f["4"]) & 0xFFFFFFFF))[0]
                out["scale_x"] = float(_sc) if (math.isfinite(_sc) and 0.05 <= _sc <= 20.0) else 1.0
            except (ValueError, struct.error):
                out["scale_x"] = 1.0
        else:
            out["scale_x"] = 1.0
        out["go_locked"] = bool(out["go_flags"] & GO_FLAG_LOCKED)
        out["go_destroyed"] = bool(out["go_flags"] & GO_FLAG_DESTROYED)
        out["is_door"] = bool(out["go_type"] in DOOR_GAMEOBJECT_TYPES)
        # AzerothCore GameObject.cpp:174, 2509, 2966: collision enabled when
        # GO_STATE_READY (1) and disabled when GO_STATE_ACTIVE (0) or
        # GO_STATE_ACTIVE_ALTERNATIVE (2).
        out["is_closed_door"] = bool(
            out["is_door"]
            and out["go_state"] == GO_STATE_READY
            and not out["go_destroyed"]
        )
    return out


def decode_gameobject_bytes1(raw_value):
    """Decode AzerothCore GAMEOBJECT_BYTES_1 (field 17 / 0x11) packed bytes."""
    b1 = int(raw_value) & 0xFFFFFFFF
    go_state = b1 & 0xFF
    go_type = (b1 >> 8) & 0xFF
    go_art_kit = (b1 >> 16) & 0xFF
    go_anim_progress = (b1 >> 24) & 0xFF
    return {
        "go_bytes1": b1,
        "go_state": go_state,
        "go_state_name": GO_STATE_NAMES.get(go_state, f"unknown_{go_state}"),
        "go_type": go_type,
        "go_art_kit": go_art_kit,
        "go_anim_progress": go_anim_progress,
    }


def _iter_visible_objects(world_or_objects):
    if world_or_objects is None:
        return ()
    if isinstance(world_or_objects, dict):
        return world_or_objects.get("visible_objects") or ()
    return world_or_objects


def _object_position_xyzo(obj):
    if not isinstance(obj, dict):
        return None
    xyzo = (obj.get("movement") or {}).get("position_xyzo")
    if xyzo is None:
        xyzo = obj.get("position_xyzo")
    if not isinstance(xyzo, (list, tuple)) or len(xyzo) < 3:
        return None
    try:
        x, y, z = float(xyzo[0]), float(xyzo[1]), float(xyzo[2])
        o = float(xyzo[3]) if len(xyzo) >= 4 else 0.0
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z) and math.isfinite(o)):
        return None
    return [x, y, z, o]


def _validate_xyz(pt, label):
    if not isinstance(pt, (list, tuple)) or len(pt) < 3:
        raise ValueError(f"{label} must be a 3-element (x, y, z) sequence")
    x, y, z = float(pt[0]), float(pt[1]), float(pt[2])
    if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
        raise ValueError(f"{label} contains non-finite coordinate")
    return x, y, z


def nearby_closed_doors(world_or_objects, pos_xyz, radius=10.0, *, max_z_delta=None):
    """Return visible closed door GameObjects within radius of pos_xyz.

    Advisory query built strictly from decoded UPDATE_OBJECT GameObject state
    (GAMEOBJECT_BYTES_1); does not fabricate VMap mesh hits.
    """
    px, py, pz = _validate_xyz(pos_xyz, "pos_xyz")
    radius_f = float(radius)
    if not math.isfinite(radius_f) or radius_f < 0.0:
        raise ValueError("radius must be finite and >= 0")
    max_dz = None if max_z_delta is None else float(max_z_delta)
    if max_dz is not None and (not math.isfinite(max_dz) or max_dz < 0.0):
        raise ValueError("max_z_delta must be finite and >= 0")

    matches = []
    for obj in _iter_visible_objects(world_or_objects):
        if not isinstance(obj, dict) or obj.get("type_id") != TYPEID_GAMEOBJECT:
            continue
        if not obj.get("is_closed_door"):
            continue
        xyzo = _object_position_xyzo(obj)
        if xyzo is None:
            continue
        dx, dy, dz_signed = xyzo[0] - px, xyzo[1] - py, xyzo[2] - pz
        dist_xy = math.hypot(dx, dy)
        dz = abs(dz_signed)
        dist_3d = math.sqrt(dx * dx + dy * dy + dz_signed * dz_signed)
        if max_dz is not None:
            if dist_xy > radius_f or dz > max_dz:
                continue
        elif dist_3d > radius_f:
            continue
        matches.append({
            "guid": obj.get("guid"),
            "entry": obj.get("entry", 0),
            "display_id": obj.get("display_id", 0),
            "go_type": obj.get("go_type"),
            "go_state": obj.get("go_state"),
            "go_state_name": obj.get("go_state_name"),
            "go_flags": obj.get("go_flags", 0),
            "go_locked": bool(obj.get("go_locked", False)),
            "scale_x": float(obj.get("scale_x", 1.0)),
            "position_xyzo": xyzo,
            "dist_xy": dist_xy,
            "dist_3d": dist_3d,
            "dz": dz,
            "source": "worldstate_gameobject",
        })
    matches.sort(key=lambda item: (item["dist_3d"], str(item.get("guid") or "")))
    return matches


def door_blocks_segment(world_or_objects, start_xyz, end_xyz, *, clearance_xy=2.5, max_z_delta=3.5):
    """Check whether any closed door GameObject lies within clearance of a 3D segment.

    Advisory proximity test over decoded UPDATE_OBJECT GameObject door states;
    does not synthesize or spoof VMap ray hits.
    """
    sx, sy, sz = _validate_xyz(start_xyz, "start_xyz")
    ex, ey, ez = _validate_xyz(end_xyz, "end_xyz")
    clear_f = float(clearance_xy)
    max_dz = float(max_z_delta)
    if not math.isfinite(clear_f) or clear_f < 0.0:
        raise ValueError("clearance_xy must be finite and >= 0")
    if not math.isfinite(max_dz) or max_dz < 0.0:
        raise ValueError("max_z_delta must be finite and >= 0")

    vx, vy, vz = ex - sx, ey - sy, ez - sz
    seg_xy_sq = vx * vx + vy * vy

    blockers = []
    for obj in _iter_visible_objects(world_or_objects):
        if not isinstance(obj, dict) or obj.get("type_id") != TYPEID_GAMEOBJECT:
            continue
        if not obj.get("is_closed_door"):
            continue
        xyzo = _object_position_xyzo(obj)
        if xyzo is None:
            continue
        gx, gy, gz = xyzo[0], xyzo[1], xyzo[2]
        if seg_xy_sq <= 1e-12:
            t = 0.0
        else:
            t = ((gx - sx) * vx + (gy - sy) * vy) / seg_xy_sq
            if t < 0.0:
                t = 0.0
            elif t > 1.0:
                t = 1.0
        cx = sx + t * vx
        cy = sy + t * vy
        cz = sz + t * vz
        dist_xy = math.hypot(gx - cx, gy - cy)
        dz = abs(gz - cz)
        if dist_xy <= clear_f and dz <= max_dz:
            blockers.append({
                "guid": obj.get("guid"),
                "entry": obj.get("entry", 0),
                "display_id": obj.get("display_id", 0),
                "go_type": obj.get("go_type"),
                "go_state": obj.get("go_state"),
                "go_state_name": obj.get("go_state_name"),
                "go_flags": obj.get("go_flags", 0),
                "go_locked": bool(obj.get("go_locked", False)),
                "scale_x": float(obj.get("scale_x", 1.0)),
                "position_xyzo": xyzo,
                "t": t,
                "dist_xy": dist_xy,
                "dz": dz,
                "closest_xyz": [cx, cy, cz],
                "source": "worldstate_gameobject",
            })
    blockers.sort(key=lambda item: (item["t"], item["dist_xy"], str(item.get("guid") or "")))
    return {
        "blocked": bool(blockers),
        "blockers": blockers,
        "clearance_xy": clear_f,
        "max_z_delta": max_dz,
        "source": "worldstate_gameobject",
    }


def replay(trace, _resume=None):
    if len(trace.get("packets", [])) > 4096:
        raise DecodeError("capture packet count exceeds bound")
    if _resume is None:
        objects, events, errors = {}, [], []
        last_seq = 0
        login = None
        templates = {}
        motions = []
        extra = {"mirror_timers": {}, "transfer_pending": False, "environmental_damage": []}
    else:
        objects,events,errors,last_seq,login,templates,motions=_resume[:7]
        extra = _resume[7] if len(_resume) >= 8 else {"mirror_timers": {}, "transfer_pending": False, "environmental_damage": []}
    for packet in trace["packets"]:
        seq, op = packet["sequence"], packet["opcode"]
        before = copy.deepcopy(objects)
        before_extra = copy.deepcopy(extra)
        before_login = copy.deepcopy(login)
        event_count = len(events)
        try:
            if seq != last_seq+1: raise DecodeError("capture sequence gap")
            data = base64.b64decode(packet["payload_base64"], validate=True)
            if len(data) > MAX_BYTES: raise DecodeError("packet exceeds bound")
            if op == 0x236:
                r = Reader(data); login = {"map": r.u32(), "position_xyzo": r.floats(4)}; r.end()
                decoded = []
            elif op == 0xaa:
                r = Reader(data); guid = str(r.unpack("Q")[0]); r.u8(); r.end()
                decoded = [{"kind": 4, "guids": [guid], "source": "destroy"}]
            elif op in (0xa9, 0x1f6):
                decoded = updates(decompress(data) if op == 0x1f6 else data)
            elif op == 0x061:
                template = creature_query(data)
                templates[str(template["entry"])] = template
                decoded = []
            elif op == 0x0ef:
                # Unit.cpp:15403-15409. This is an impulse, not a position.
                r = Reader(data)
                guid, counter = r.guid(), r.u32()
                dx, dy, speed, wire_z = r.floats(4)
                r.end()
                events.append(dict(sequence=seq, kind='knockback', opcode=op, guid=guid,
                                   counter=counter, direction=[dx, dy], vxy=speed, vz=-wire_z))
                decoded = []
            elif op == 0x0dd:
                motion = monster_move(data)
                motion.update(source_sequence=seq, received_monotonic_ms=packet["monotonic_ms"])
                motions.append(motion)
                if motion["guid"] in objects:
                    objects[motion["guid"]]["server_motion"] = motion
                decoded = []
            elif op in (0x143,0x144,0x14a):
                # Preserve combat samples; minimal semantic parse added separately.
                if op==0x143:
                    r=Reader(data)
                    attack={'attacker_guid':str(r.unpack('Q')[0]),'target_guid':str(r.unpack('Q')[0])}
                    r.end()
                    events.append({'sequence':seq,'kind':'attack_start','attack':attack})
                if op==0x144: events.append({"sequence":seq,"kind":"attack_stop","attack":attack_stop(data)})
                if op==0x14a: events.append({"sequence":seq,"kind":"attacker_state","attack":attacker_state(data)})
                decoded = []
            elif op in (0x130, 0x131, 0x132, 0x133, 0x2a6, 0x24b, 0x260, 0x495, 0x496):
                events.append({'sequence':seq, 'kind':'spell_control_raw', 'opcode':op,
                               'payload_base64':base64.b64encode(data).decode()})
                if op in (0x130, 0x131, 0x132, 0x133, 0x2a6):
                    _try_update_active_cast(objects, op, data, seq, packet.get('monotonic_ms', 0), self_guid=trace.get('self_guid'))
                decoded=[]
            elif op in (0x12a, 0x12b, 0x1b1, 0x1b3, 0x1b4, 0x4c0):
                events.append({'sequence': seq, 'kind': 'training_raw', 'opcode': op,
                               'payload_base64': base64.b64encode(data).decode(),
                               'semantics': 'training protocol retained for explicit bounded parser'})
                decoded = []
            elif op in (0x19f, 0x1a1, 0x1a4, 0x1a5):
                events.append({'sequence': seq, 'kind': 'vendor', 'opcode': op,
                               'payload_base64': base64.b64encode(data).decode()})
                decoded = []
            elif op in (0x239, 0x23b):
                events.append({'sequence': seq, 'kind': 'mail', 'opcode': op,
                               'payload_base64': base64.b64encode(data).decode()})
                decoded = []
            elif op == 0x112:
                if not data:
                    raise DecodeError('empty inventory failure payload')
                events.append({'sequence': seq, 'kind': 'inventory_failure',
                               'opcode': op, 'inventory_error_code': data[0],
                               'payload_base64': base64.b64encode(data).decode()})
                decoded = []
            elif op in (0x160,0x161,0x162,0x166):
                events.append({'sequence':seq,'kind':'loot','opcode':op,'loot':loot_packet(op,data)})
                decoded=[]
            elif op in (0x185,0x188):
                events.append({'sequence':seq,'kind':'quest','opcode':op,'quest':quest_packet(op,data)})
                decoded=[]
            elif op==0x17d:
                events.append({'sequence':seq,'kind':'quest','opcode':op,'quest':quest_packet(op,data)});decoded=[]
            elif op in (0x18b,0x18d,0x191):
                events.append({'sequence':seq,'kind':'quest_response','opcode':op,'payload_base64':base64.b64encode(data).decode()});decoded=[]
            elif op==0x199:
                r=Reader(data);quest,entry,current,required=r.unpack('4I');guid=str(r.unpack('Q')[0]);r.end()
                events.append({'sequence':seq,'kind':'quest_kill','quest':quest,'entry':entry,'current':current,'required':required,'guid':guid});decoded=[]
            elif op==0x198:
                r=Reader(data);quest=r.u32();r.end()
                events.append({'sequence':seq,'kind':'quest_objectives_complete','quest':quest});decoded=[]
            elif op==0x216:
                r=Reader(data);found=r.u8();corpse={'found':bool(found)}
                if found:
                    corpse['map']=r.u32();corpse['position_xyz']=r.floats(3);corpse['corpse_map']=r.u32();corpse['unknown']=r.u32()
                r.end();events.append({'sequence':seq,'kind':'corpse','corpse':corpse});decoded=[]
            elif op in (0x250,0x24e):
                events.append({'sequence':seq,'kind':'spell_damage_raw','opcode':op,
                               'payload_base64':base64.b64encode(data).decode(),
                               'semantics':'captured only; damage fields not decoded'});decoded=[]
            elif op in (0x378,0x269):
                events.append({'sequence':seq,'kind':'recovery','opcode':op,'payload_base64':base64.b64encode(data).decode()});decoded=[]
            elif op in (0x1a9,0x1ab,0x1af):
                events.append({'sequence':seq,'kind':'taxi','opcode':op,'payload_base64':base64.b64encode(data).decode()});decoded=[]
            elif op in (0x155,0x158):
                events.append({'sequence':seq,'kind':'homebind','opcode':op,'payload_base64':base64.b64encode(data).decode()});decoded=[]
            elif op == 0x0e2:
                ev = {'sequence':seq,'kind':'force_run_speed_change','opcode':op,'payload_base64':base64.b64encode(data).decode()}
                sp_guid, sp_val = _decode_force_speed_change(data, has_extra_byte=True)
                if sp_guid is not None and sp_val is not None:
                    ev['guid'] = sp_guid
                    ev['speed'] = sp_val
                    if sp_guid in objects:
                        objects[sp_guid].setdefault('speeds_live', {})['run'] = sp_val
                events.append(ev);decoded=[]
            elif op in (0x0e4,0x0e6,0x2da,0x2dc,0x2de,0x381,0x383,0x45c):
                ev = {'sequence':seq,'kind':'force_speed_change','opcode':op,'payload_base64':base64.b64encode(data).decode()}
                if op in (0x0e6, 0x2da):
                    sp_guid, sp_val = _decode_force_speed_change(data, has_extra_byte=False)
                    if sp_guid is not None and sp_val is not None:
                        ev['guid'] = sp_guid
                        ev['speed'] = sp_val
                        if sp_guid in objects:
                            objects[sp_guid].setdefault('speeds_live', {})['swim' if op == 0x0e6 else 'walk'] = sp_val
                events.append(ev);decoded=[]
            elif op in (0x343,0x344):
                # Permission order only; not evidence that the player is airborne.
                reader = Reader(data)
                guid, counter = reader.guid(), reader.u32()
                reader.end()
                events.append(dict(sequence=seq, kind='flight_permission', guid=guid,
                                   counter=counter, enabled=op == 0x343, opcode=op))
                decoded=[]
            elif op in (0x0e8,0x0ea):
                ev = {'sequence':seq,'kind':'force_root' if op == 0x0e8 else 'force_unroot','opcode':op,'payload_base64':base64.b64encode(data).decode()}
                root_reader = Reader(data)
                ev['guid'] = root_reader.guid()
                ev['counter'] = root_reader.u32()
                root_reader.end()
                if ev['guid'] in objects:
                    objects[ev['guid']]['force_rooted'] = (op == 0x0e8)
                events.append(ev);decoded=[]
            elif op == 0x0c7:
                ev = {'sequence':seq,'kind':'teleport_ack','opcode':op,'payload_base64':base64.b64encode(data).decode()}
                try:
                    r_tp = Reader(data)
                    ev['guid'] = r_tp.guid()
                    r_tp.u32()
                    ev['movement_flags'] = r_tp.u32()
                    r_tp.u16()
                    r_tp.u32()
                    ev['position_xyzo'] = r_tp.floats(4)
                    if ev['guid']==trace['self_guid'] and not ev['movement_flags'] & 0x200:
                        extra.pop('passenger',None)
                except (DecodeError, ValueError, struct.error):
                    pass
                events.append(ev);decoded=[]
            elif op == 0x390:
                events.append({'sequence':seq,'kind':'time_sync_req','opcode':op,'payload_base64':base64.b64encode(data).decode()});decoded=[]
            elif op == 0x159:
                ctrl = client_control_update_packet(data)
                if ctrl["guid"] in objects:
                    objects[ctrl["guid"]]["client_control_disabled"] = not ctrl["allow_move"]
                events.append({'sequence':seq,'kind':'client_control_update','opcode':op,**ctrl});decoded=[]
            elif op == 0x1d9:
                mt = mirror_timer_packet(op, data)
                mt.update(active=True, updated_sequence=seq, updated_monotonic_ms=int(packet.get('monotonic_ms') or 0))
                extra["mirror_timers"][mt["name"]] = mt
                events.append({'sequence':seq,'kind':'mirror_timer_start','opcode':op,'mirror_timer':dict(mt)});decoded=[]
            elif op == 0x1da:
                mt = mirror_timer_packet(op, data)
                now_ms = int(packet.get('monotonic_ms') or 0)
                cur = extra["mirror_timers"].get(mt["name"])
                if isinstance(cur, dict):
                    est = estimate_mirror_timer(cur, now_ms)
                    if est is not None:
                        cur["value_ms"] = est["current_ms"]
                    cur["paused"] = bool(mt["paused"])
                    cur["updated_sequence"] = seq
                    cur["updated_monotonic_ms"] = now_ms
                events.append({'sequence':seq,'kind':'mirror_timer_pause','opcode':op,'mirror_timer':dict(mt)});decoded=[]
            elif op == 0x1db:
                mt = mirror_timer_packet(op, data)
                extra["mirror_timers"].pop(mt["name"], None)
                events.append({'sequence':seq,'kind':'mirror_timer_stop','opcode':op,'mirror_timer':dict(mt)});decoded=[]
            elif op == 0x1fc:
                dmg = environmental_damage_packet(data)
                dmg.update(sequence=seq, monotonic_ms=int(packet.get('monotonic_ms') or 0))
                extra["environmental_damage"].append(dmg)
                if len(extra["environmental_damage"]) > 64:
                    del extra["environmental_damage"][:-64]
                events.append({'sequence':seq,'kind':'environmental_damage','opcode':op,'environmental_damage':dict(dmg)});decoded=[]
            elif op == 0x29d:
                # SMSG_STANDSTATE_UPDATE (Unit.cpp:13139-13142): single uint8 stand state.
                r = Reader(data)
                stand_state = r.u8()
                r.end()
                self_g = str(trace.get("self_guid") or "")
                if self_g in objects:
                    objects[self_g]["stand_state_override"] = stand_state
                events.append({
                    "sequence": seq,
                    "kind": "stand_state_update",
                    "opcode": op,
                    "stand_state": stand_state,
                    "stand_state_name": UNIT_STAND_STATE_NAMES.get(stand_state, f"unknown_{stand_state}"),
                })
                decoded = []
            elif op == 0x03f:
                tp = transfer_pending_packet(data)
                extra['pending_transfer'] = tp
                extra["transfer_pending"] = True
                events.append({'sequence':seq,'kind':'transfer_pending','opcode':op,**tp});decoded=[]
            elif op == 0x040:
                ab = transfer_aborted_packet(data)
                extra.pop('pending_transfer', None)
                extra["transfer_pending"] = False
                events.append({'sequence':seq,'kind':'transfer_aborted','opcode':op,**ab});decoded=[]
            elif op == 0x03e:
                nw = new_world_packet(data)
                pending = extra.pop('pending_transfer', {})
                if 'transport_entry' in pending:
                    if pending['map'] != nw['map']:
                        raise DecodeError('transport destination changed')
                    nw.update(pending, local_xyzo=nw.pop('position_xyzo'))
                    extra['passenger'] = dict(nw)
                    login = None
                else:
                    extra.pop('passenger', None)
                    login = {"map": nw["map"], "position_xyzo": list(nw["position_xyzo"])}
                extra["transfer_pending"] = login is None
                extra["mirror_timers"].clear()
                self_g = str(trace.get("self_guid") or "")
                kept_self = objects.get(self_g)
                objects.clear()
                if kept_self is not None:
                    kept_self.pop("server_motion", None)
                    kept_self["force_rooted"] = False
                    kept_self["client_control_disabled"] = False
                    kept_self["active_cast"] = None
                    kept_self.pop("stand_state_override", None)
                    mv = dict(kept_self.get("movement") or {})
                    if login is None:
                        mv.pop('position_xyzo', None)
                    else:
                        mv['position_xyzo'] = list(nw['position_xyzo'])
                    mv.pop('transport', None)
                    kept_self["movement"] = mv
                    objects[self_g] = kept_self
                motions.clear()
                events.append({'sequence':seq,'kind':'new_world','opcode':op,**nw});decoded=[]
            else: raise DecodeError(f"unexpected capture opcode {op:#x}")
            # Decode the entire packet before mutating state.
            for e in decoded:
                kind = e["kind"]
                if kind == 4:
                    for guid in e["guids"]: objects.pop(guid, None)
                elif kind == 5:
                    pass
                else:
                    guid = e["guid"]
                    if kind in (2, 3): objects[guid] = {"guid": guid, "type_id": e["type_id"], "fields": {}, "created_seq": seq}
                    if guid not in objects: raise DecodeError(f"delta without create: {guid}")
                    obj = objects[guid]
                    obj["fields"].update(e.get("fields", {}))
                    if str(UNIT_FIELD_BYTES_1) in e.get("fields", {}):
                        obj.pop("stand_state_override", None)
                    if "59" in e.get("fields", {}):
                        obj['combat_flag_sequence'] = seq
                        obj['combat_flag_packet_ms'] = packet.get('monotonic_ms')
                if "movement" in e:
                    obj["movement"] = e["movement"]
                    if 'movement_flags' in e['movement']:
                        obj.pop('force_rooted', None)
                    obj["last_seq"] = seq
                events.append({"sequence": seq, **e})
            passenger = extra.get('passenger')
            if passenger and login is None and 'pending_transfer' not in extra:
                # Restore world coordinates only from a matching server create,
                # never by treating the passenger offset as a world position.
                mv = objects.get(trace['self_guid'], {}).get('movement', {})
                ride = mv.get('transport') or {}
                ship = objects.get(ride.get('guid'), {})
                if (ship.get('fields', {}).get('3') == passenger['transport_entry'] and
                        ship.get('type_id') == 5 and ride.get('guid') != '0' and
                        math.dist(ride['local_xyzo'],passenger['local_xyzo']) < .005):
                    login = dict(map=passenger['map'],position_xyzo=list(mv['position_xyzo']))
                    extra['transfer_pending'] = False
                    events.append(dict(sequence=seq,kind='transport_arrival',transport_guid=ride['guid'],**login))
        except (ValueError, struct.error) as exc:
            objects = before
            extra = before_extra
            login = before_login
            del events[event_count:]
            errors.append({"sequence": seq, "opcode": op, "error": str(exc)})
        last_seq = seq
    result={"status": "PASS" if not errors and trace.get("capture_complete") else "INCOMPLETE", "session_id": trace["session_id"],
            "field_semantics": "Raw fields retain transmitted indices only; absent summary fields use creation zero-default, not proof of public visibility.",
            "scope": "object lifecycle, last update position and server-directed motion paths; no position interpolation", "packets": last_seq, "events": len(events),
            "login": login, "self": summarize(objects[trace["self_guid"]]) if trace["self_guid"] in objects else None,
            "visible_objects": [summarize(o) for o in objects.values()], "creature_templates": templates, "motions": motions, "mirror_timers": {k: dict(v) for k, v in extra["mirror_timers"].items()}, "environmental_damage": list(extra["environmental_damage"]), "current_map": (login.get("map") if isinstance(login, dict) else None), "transfer_pending": bool(extra.get("transfer_pending", False)), "errors": errors, "event_log": events}
    if extra.get('passenger'):
        result['transport_passenger'] = dict(extra['passenger'])
        result['current_map'] = extra['passenger']['map']
    if _resume is not None:
        _resume[:]=[objects,events,errors,last_seq,login,templates,motions,extra]
    return result


class IncrementalWorld:
    """Same strict decoder, processing only a newly received contiguous suffix.

    Results reference internal history; deep-copy a result if retaining an old
    snapshot. Session switching and replaying old messages are rejected.
    """
    def __init__(self,session_id,self_guid):
        self.session_id=session_id
        self.self_guid=self_guid
        self._state=[{},[],[],0,None,{},[],{"mirror_timers": {}, "transfer_pending": False, "environmental_damage": []}]
        self.packet_count=0
        self._attackers=AttackerIndex(session_id,self_guid)
        # Bound a single decode operation, not the lifetime of a live session.
        # The receiver supplies contiguous suffixes; a cumulative cap made
        # every recovery drain permanently fail after thirty minutes online.
        self.max_packets=4096

    def apply(self,packets):
        if packets and packets[0]['sequence']!=self._state[3]+1:
            raise DecodeError('incremental cursor mismatch')
        if len(packets)>self.max_packets:raise DecodeError('incremental packet batch budget exceeded')
        self.packet_count+=len(packets)
        state=replay({'session_id':self.session_id,'self_guid':self.self_guid,'capture_complete':True,'packets':packets},self._state)
        return self._attackers.publish(state)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path); parser.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.capture.stat().st_size > 16 << 20:
        raise SystemExit("Capture file exceeds 16 MiB input bound")
    raw = args.capture.read_bytes()
    result = replay(json.loads(raw))
    result["capture_sha256"] = hashlib.sha256(raw).hexdigest()
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2)+"\n", encoding="utf-8")
    print(json.dumps({k: result[k] for k in ("status", "packets", "events", "self", "errors")}, ensure_ascii=False, indent=2))
    raise SystemExit(0 if result["status"] == "PASS" else 1)
