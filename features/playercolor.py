# -*- coding: utf-8 -*-
"""Индивидуальный цвет игрока в CS2 (палитра 5 цветов).

В CS2 у каждого игрока есть "цвет игрока" (player color): в команде из 5
человек каждому выдаётся СВОЙ цвет из палитры - голубой, зелёный, жёлтый,
оранжевый, фиолетовый. Этот цвет видно в игре (миникарта, рамка ника в
табло) и он хранится в контроллере игрока:

    CCSPlayerController::m_iCompTeammateColor  (0..4, -1 = цвета нет)

Отсюда берём цвет для радара и для glow.

Порядок индексов и сами цвета подтверждены двумя независимыми CS2-источниками:
  * cs2-dma-radar (client/src/components/Map.vue):
        teammateNames = ['Blue', 'Green', 'Yellow', 'Orange', 'Purple']
  * Osiris (Classes/Entities/CCSPlayerController.h):
        enum class PlayerColorIndex { Blue=0, Green=1, Yellow=2, Orange=3, Purple=4 };

Значения RGB взяты из иконок cs2-dma-radar (teammate_icon_0..4.png) - это
цвета, которыми игра красит игроков.

Смещение павна на его контроллер: C_CSPlayerPawnBase::m_hOriginalController
(handle). Handle -> указатель контроллера - через entity-list.
"""

import time

from functions import memfuncs


# --- палитра (индекс m_iCompTeammateColor -> цвет) ---------------------------
NAMES = ("Blue", "Green", "Yellow", "Orange", "Purple")
PALETTE = ("#89CEF5", "#009F81", "#F1E442", "#E6812B", "#BE2D97")

# --- entity-list геометрия (та же, что в features/esp/core.py) --------------
ENT_BUCKET_STEP = 0x8
ENT_IDENTITY = 0x10
ENT_STRIDE = 112
HANDLE_SER_MASK = 0x7FFF
HANDLE_IDX_MASK = 0x1FF

REFRESH_SEC = 1.0        # цвет игрока меняется редко - кэш на секунду
_MAX_CACHE = 256

# pawn -> (controller_ptr, color_index|None, ts)
_cache = {}

# резервная карта pawn->цвет (перебор контроллеров), кэш на REFRESH_SEC
_scan_cache = {"ts": 0.0, "map": {}}


def color_hex(index):
    """HEX-цвет по индексу m_iCompTeammateColor. None - цвета нет."""
    try:
        i = int(index)
    except Exception:
        return None
    if 0 <= i < len(PALETTE):
        return PALETTE[i]
    return None


def color_name(index):
    try:
        i = int(index)
    except Exception:
        return None
    if 0 <= i < len(NAMES):
        return NAMES[i]
    return None


def hex_to_rgb(hexstr):
    """'#RRGGBB' -> (r, g, b) 0..255. None - если строка кривая."""
    try:
        s = str(hexstr).strip().lstrip("#")
        if len(s) != 6:
            return None
        return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
    except Exception:
        return None


def rgb_for_index(index):
    """(r, g, b) 0..255 по индексу цвета игрока."""
    h = color_hex(index)
    return hex_to_rgb(h) if h else None


def _resolve_entity(proc, entity_list, handle):
    """handle -> указатель сущности в entity-list (None, если нет)."""
    try:
        index = int(handle) & HANDLE_SER_MASK
        le = memfuncs.ProcMemHandler.ReadPointer(
            proc, entity_list + ENT_BUCKET_STEP * (index >> 9) + ENT_IDENTITY)
        if not le:
            return None
        return memfuncs.ProcMemHandler.ReadPointer(
            proc, le + ENT_STRIDE * (index & HANDLE_IDX_MASK)) or None
    except Exception:
        return None


def _scan_controllers(proc, entity_list, o, max_slot=64):
    """Резервный путь: найти контроллеры перебором слотов entity-list.

    Возвращает {pawn_ptr: color_index}. Контроллер опознаётся по трём
    признакам сразу (иначе легко поймать ложный цвет):
      * m_iCompTeammateColor в диапазоне 0..4;
      * m_hPlayerPawn (handle) указывает на существующую сущность;
      * команда контроллера совпадает с командой его павна (2 или 3).
    """
    out = {}
    o_c = int(getattr(o, "m_iCompTeammateColor", 0) or 0)
    o_hp = int(getattr(o, "m_hPlayerPawn", 0) or 0)
    o_team = int(getattr(o, "m_iTeamNum", 0) or 0)
    if not (o_c and o_hp and o_team):
        return out
    try:
        for slot in range(1, max_slot):
            ent = _resolve_entity(proc, entity_list, slot)
            if not ent:
                continue
            try:
                val = int(memfuncs.ProcMemHandler.ReadInt(proc, ent + o_c))
            except Exception:
                continue
            if not (0 <= val <= 4):
                continue
            try:
                pawn_h = int(memfuncs.ProcMemHandler.ReadUInt(proc, ent + o_hp))
            except Exception:
                continue
            if not pawn_h:
                continue
            pawn = _resolve_entity(proc, entity_list, pawn_h)
            if not pawn:
                continue
            try:
                c_team = int(memfuncs.ProcMemHandler.ReadInt(proc, ent + o_team))
                p_team = int(memfuncs.ProcMemHandler.ReadInt(proc, pawn + o_team))
            except Exception:
                continue
            if c_team not in (2, 3) or c_team != p_team:
                continue
            out[pawn] = val
    except Exception:
        return out
    return out


def _scan_map(proc, entity_list, o, now):
    """Резервная карта pawn->цвет с кэшем на REFRESH_SEC."""
    global _scan_cache
    if (now - _scan_cache["ts"]) < REFRESH_SEC:
        return _scan_cache["map"]
    m = _scan_controllers(proc, entity_list, o)
    _scan_cache = {"ts": now, "map": m}
    return m



def read_index(proc, entity_list, pawn, o):
    """Индекс цвета игрока (0..4) для павна. None - цвета нет/не прочитано.

    o - экземпляр ext.offsets.Offset (поля m_hOriginalController и
    m_iCompTeammateColor). Кэш на REFRESH_SEC - читать память каждый кадр
    незачем, цвет меняется только в лобби/при смене раунда.
    """
    try:
        o_h = int(getattr(o, "m_hOriginalController", 0) or 0)
        o_c = int(getattr(o, "m_iCompTeammateColor", 0) or 0)
    except Exception:
        return None
    if not (o_h and o_c and entity_list and pawn):
        return None

    now = time.time()
    hit = _cache.get(pawn)
    if hit is not None and (now - hit[2]) < REFRESH_SEC:
        return hit[1]

    ctrl = 0
    try:
        handle = int(memfuncs.ProcMemHandler.ReadUInt(proc, pawn + o_h))
    except Exception:
        handle = 0
    if handle:
        ctrl = _resolve_entity(proc, entity_list, handle) or 0

    val = None
    if ctrl:
        try:
            v = int(memfuncs.ProcMemHandler.ReadInt(proc, ctrl + o_c))
            if 0 <= v <= 4:
                val = v
        except Exception:
            val = None

    if val is None:
        # m_hOriginalController пуст (павн пересоздан) - ищем контроллеры.
        try:
            cmap = _scan_map(proc, entity_list, o, now)
            val = cmap.get(pawn)
        except Exception:
            val = None

    if len(_cache) > _MAX_CACHE:
        _cache.clear()
    _cache[pawn] = (ctrl, val, now)
    return val


def rgb_for_pawn(proc, entity_list, pawn, o):
    """(r, g, b) 0..255 - цвет игрока в игре. None, если цвета нет."""
    idx = read_index(proc, entity_list, pawn, o)
    if idx is None:
        return None
    return rgb_for_index(idx)


def clear_cache():
    """Сброс кэша (смена карты/матча)."""
    global _scan_cache
    _cache.clear()
    _scan_cache = {"ts": 0.0, "map": {}}
