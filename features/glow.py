# -*- coding: utf-8 -*-
# Обводка персонажей (glow) в CS2: внешняя запись в CGlowProperty павна.
import ctypes
import json
import os
import math
import struct
import time

from functions import buildcheck
from features import game_state
from features import playercolor as _pc
import threading

from functions import logutil
from functions import memfuncs
from functions.process_watcher import ProcessConnector

# --- структурные константы (синхронно с features/esp/core.py) ---
ENT_BUCKET_STEP = 0x8      # шаг бакетов entity list
ENT_IDENTITY = 0x10        # смещение CEntityIdentity в слоте
ENT_STRIDE = 112           # stride слота (контроллеры и павны)
HANDLE_SER_MASK = 0x7FFF   # серийно-индексные биты handle
HANDLE_IDX_MASK = 0x1FF    # индекс внутри бакета
SCAN_MAX = 128             # столько же слотов контроллеров сканирует ESP

MIN_VALID_PTR = 0x10000
MAX_VALID_PTR = 0x7FFFFFFFFFFF

GLOW_TYPE = 3  # CS2: 3 = светится ПОСТОЯННО (0=никогда, 1=когда используется, 2=когда на него смотрят).
LIFESTATE_ALIVE = 0  # младший байт m_lifeState живого павна (поле 1 байт: 852, следом m_bTakesDamage 853).
# пересбор/перевалидация списка павнов (обход ~150 чтений): заодно ловит переиспользованные…
REPAWN_REFRESH = 0.25
# ANTI-PHASE: два воркера (lane 0/1) делают полный обход в РАЗНЫХ фазах (REPAWN_PHASE =
# полпериода), чтобы их ~2ms read-проходы не совпали.
REPAWN_PHASE = REPAWN_REFRESH / 2.0
HP_REFRESH = 0.15          # кэш hp/team/lifeState на павна
TEAM_T = 2                 # m_iTeamNum: Т
TEAM_CT = 3                # m_iTeamNum: КТ
T_COLOR = "#FF6A1A"        # режим Team: Т - оранжевый
CT_COLOR = "#4DA2FF"       # режим Team: КТ - синий
OPTS_REFRESH = 0.1         # кэш настроек: Manager-IPC в мс-цикле запрещён

# пауза между двумя проходами снятия при выключении обводки: даём игре отрисовать "между…
CLEAR_PASS_PAUSE = 0.15

# Обводка оружия: оружие в руках - та же структура C_BaseModelEntity, что и павн (m_Glow тот же
# абсолютный оффсет), поэтому патчим тем же блоком CGlowProperty.
WEAPON_REFRESH = 0.10      # пересбор списка оружия (чтения ws/handle/origin)
WEAPON_DIST_DEFAULT = 500.0  # дистанция по умолчанию, юниты (ключ конфига)
WEAPON_DIST_MIN = 50.0
WEAPON_DIST_MAX = 5000.0

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _valid_ptr(ptr):
    try:
        ptr = int(ptr)
    except Exception:
        return False
    return MIN_VALID_PTR <= ptr <= MAX_VALID_PTR


def _read_ptr(process, address):
    if not _valid_ptr(address):
        return 0
    try:
        v = memfuncs.ProcMemHandler.ReadPointer(process, address)
        return v if _valid_ptr(v) else 0
    except Exception:
        return 0


def _read_int(process, address, default=0):
    if not _valid_ptr(address):
        return default
    try:
        return int(memfuncs.ProcMemHandler.ReadInt(process, address))
    except Exception:
        return default


def _read_int_stable(process, address, default=0, suspect=(0,)):
    """Чтение int с перечиткой «подозрительного» значения.

    memfuncs при сбое ReadProcessMemory отдаёт НУЛИ (см. memfuncs.py), поэтому
    один транзиентный сбой выглядел бы как реальные данные: hp=0 -> «павн мёртв»
    (снятие обводки + выброс из списка до REPAWN_REFRESH), team=0 -> «все
    союзники» (при выключенных союзниках гасится ВСЁ). Перечитываем один раз:
    сбой обычно разовый, а реально мёртвый павн/освобождённый слот отдают ноль
    и во второй раз."""
    v = _read_int(process, address, default)
    if v in suspect:
        v2 = _read_int(process, address, default)
        if v2 not in suspect:
            return v2
    return v


def _read_bytes(process, address, count):
    """Сырые байты (для диагностики: одно чтение 40 байт дешевле двух)."""
    if not _valid_ptr(address):
        return b""
    try:
        raw = memfuncs.ProcMemHandler.ReadBytes(process, address, count)
        if isinstance(raw, (bytes, bytearray)) and len(raw) == count:
            return bytes(raw)
        return b""
    except Exception:
        return b""


def _life_state_byte(process, address):
    """m_lifeState: ОДИН байт (offset 852, следом m_bTakesDamage 853).

    Раньше читали ReadInt и сравнивали с 256 (0x100 = байт0=0, байт1=1):
    результат зависел от соседнего поля m_bTakesDamage. Сбой чтения (как и
    раньше) не считаем смертью - возвращаем LIFESTATE_ALIVE."""
    raw = _read_bytes(process, address, 1)
    if not raw:
        return LIFESTATE_ALIVE
    return raw[0]


def _ent_by_index(process, entity_list, idx):
    """Entity по ИНДЕКСУ слота (не по handle): 1:1 копия ent_by_index из
    nosmoke/esp - бакет (idx >> 9) по шагу 0x8 + 0x10, слот 112."""
    if idx <= 0:
        return 0
    le = _read_ptr(process, entity_list + ENT_BUCKET_STEP * (idx >> 9) + ENT_IDENTITY)
    if not le:
        return 0
    return _read_ptr(process, le + ENT_STRIDE * (idx & HANDLE_IDX_MASK))


def _slot_by_index(process, entity_list, idx):
    """Адрес ячейки entity-листа по индексу (anchor перед записью)."""
    if idx <= 0:
        return 0
    le = _read_ptr(process, entity_list + ENT_BUCKET_STEP * (idx >> 9) + ENT_IDENTITY)
    if not le:
        return 0
    return le + ENT_STRIDE * (idx & HANDLE_IDX_MASK)


def _get_class_name(process, entity, name_off):
    """Имя класса entity через m_designerName (как в nosmoke)."""
    if not name_off:
        return ""
    ident = _read_ptr(process, entity + ENT_IDENTITY)
    if not ident:
        return ""
    name_ptr = _read_ptr(process, ident + name_off)
    if not name_ptr:
        return ""
    raw = _read_bytes(process, name_ptr, 32)
    if not raw:
        return ""
    try:
        return raw.split(b"\x00", 1)[0].decode("utf-8", errors="ignore")
    except Exception:
        return ""


def _write(process, address, raw):
    if not _valid_ptr(address):
        return False
    try:
        memfuncs.ProcMemHandler.WriteBytes(process, address, raw)
        return True
    except Exception:
        return False


# Быстрая запись через WriteProcessMemory напрямую - самый частый вызов в воркере.
_WPM = ctypes.windll.kernel32.WriteProcessMemory
_WPM.argtypes = (ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                 ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t))
_WPM.restype = ctypes.c_int
_WPM_DONE = ctypes.c_size_t(0)
_WBUF_SIZE = 256
_tls = threading.local()


def _wbuf_ptr():
    buf = getattr(_tls, "wbuf", None)
    if buf is None:
        buf = ctypes.create_string_buffer(_WBUF_SIZE)
        _tls.wbuf = buf
        _tls.wbuf_ptr = ctypes.cast(buf, ctypes.c_void_p)
    return _tls.wbuf, _tls.wbuf_ptr


def _write_raw(handle, address, payload):
    if not handle or len(payload) > _WBUF_SIZE or not _valid_ptr(address):
        return False
    try:
        buf, ptr = _wbuf_ptr()
        ctypes.memmove(buf, payload, len(payload))
        return bool(_WPM(handle, ctypes.c_void_p(address), ptr,
                          len(payload), ctypes.byref(_WPM_DONE)))
    except Exception:
        return False


def _check_glow_layout(raw, lo, props):
    """Похожа ли раскладка CGlowProperty на ожидаемую?

    В дампах cs2-dumper НЕТ типов полей, а при смене сборки оффсеты съезжают
    (проверено по краш-дампам: C_CSPlayerPawn разъехался на 48 байт). Если
    m_bGlowing не 0/1 или m_iGlowType вне 0..8 - раскладка чужая, и запись
    бьёт в чужие поля -> порча игровых структур -> краш клиента.
    Тогда НЕ пишем вовсе (фича отключается)."""
    try:
        off_b = int(props.get("m_bGlowing", -1))
        off_t = int(props.get("m_iGlowType", -1))
        if off_b < 0 or off_t < 0:
            return True
        i_b = off_b - lo
        i_t = off_t - lo
        if i_b < 0 or i_b >= len(raw):
            return False
        if i_t < 0 or i_t + 4 > len(raw):
            return False
        if raw[i_b] not in (0, 1):
            return False
        t = struct.unpack_from("<i", raw, i_t)[0]
        if t < 0 or t > 8:
            return False
        off_c = int(props.get("m_fGlowColor", -1))
        if off_c >= 0:
            i_c = off_c - lo
            if 0 <= i_c and i_c + 12 <= len(raw):
                fr, fg, fb = struct.unpack_from("<fff", raw, i_c)
                if not all(math.isfinite(v) for v in (fr, fg, fb)):
                    return False
        return True
    except Exception:
        return True


def _desired_map(r, g, b, rel):
    """Желаемое состояние свечения как {относительный оффсет: байты}."""
    want = {}
    for name, raw in (
        ("m_iGlowType", struct.pack("<i", GLOW_TYPE)),
        ("m_iGlowTeam", struct.pack("<i", 0)),
        ("m_glowColorOverride", struct.pack("<I", _rgba_u32(r, g, b))),
        ("m_fGlowColor", struct.pack("<fff", float(r), float(g), float(b))),
        ("m_bGlowing", b"\x01"),
    ):
        off = rel.get(name, -1)
        if off is not None and off >= 0:
            want[int(off)] = raw
    return want


def _merge_ranges(patch):
    """[(оффсет, байты)] -> соседние диапазоны склеены (меньше вызовов WPM)."""
    out = []
    for off, payload in sorted(patch, key=lambda kv: kv[0]):
        if out and off == out[-1][0] + len(out[-1][1]):
            out[-1][1] += payload
        else:
            out.append([off, payload])
    return [(off, payload) for off, payload in out]


def _put(process, handle, address, payload):
    """Один вызов записи: сырой WPM, иначе путь через memfuncs."""
    if handle and _write_raw(handle, address, payload):
        return True
    return _write(process, address, payload)


def _sync_glow(process, handle, base, lo, raw, want, drift=None, anchor=None):
    """Привести прочитанный блок CGlowProperty к желаемому состоянию.

    Пишем ТОЛЬКО разошедшиеся поля: одно поле - один вызов, несколько -
    один блок-вызов на общий диапазон. Отсутствие расхождений = ни одной
    записи (обычный случай: игра наше свечение не гасит). `anchor` -
    (slot_addr, pawn): перед записью перечитываем ячейку списка и пишем
    только если там всё ещё наш павн (защита от переиспользованного слота).
    Возвращает число сделанных вызовов записи или None, если запись не
    прошла (павн отвалился)."""
    patch = []
    for off, payload in sorted(want.items()):
        cur = raw[off - lo:off - lo + len(payload)]
        if cur != payload:
            patch.append((off, payload))
            if drift is not None:
                drift[off] = drift.get(off, 0) + 1
    if not patch:
        return 0
    if anchor is not None and _read_ptr(process, anchor[0]) != anchor[1]:
        return None
    if len(patch) > 1:
        patch = _merge_ranges(patch)
    if len(patch) == 1:
        off, payload = patch[0]
        return 1 if _put(process, handle, base + off, payload) else None
    first = patch[0][0]
    last = patch[-1][0] + len(patch[-1][1])
    buf = bytearray(raw[first - lo:last - lo])
    for off, payload in patch:
        pos = off - first
        buf[pos:pos + len(payload)] = payload
    return 1 if _put(process, handle, base + first, bytes(buf)) else None


def _color_hex_to_rgbf(hexstr):
    try:
        h = str(hexstr).lstrip("#")
        if len(h) == 3:
            h = h[0] * 2 + h[1] * 2 + h[2] * 2
        r = int(h[0:2], 16) / 255.0
        g = int(h[2:4], 16) / 255.0
        b = int(h[4:6], 16) / 255.0
        return r, g, b
    except Exception:
        return 1.0, 0.0, 0.0


def _health_color(hp):
    try:
        hp = max(0, min(100, int(hp)))
    except Exception:
        hp = 100
    if hp > 50:
        r = (100 - hp) / 50.0
        g = 1.0
        b = 0.0
    else:
        r = 1.0
        g = hp / 50.0
        b = 0.0
    return r, g, b


def _glow_color(mode, hp, team, is_enemy, c_enemy, c_ally):
    """Цвет для режима.

    ВАЖНО про режим Team: цвет выбирается ЖЁСТКО по номеру команды
    (Т=2 -> оранжевый, КТ=3 -> синий), а НЕ по «враг/союзник». Прошлая
    версия брала оранжевый для врага и синий для союзника, поэтому у
    играющего за Т цвета менялись местами."""
    if mode == "Health":
        return _health_color(hp)
    if mode == "Custom":
        return _color_hex_to_rgbf(c_enemy if is_enemy else c_ally)
    if team == TEAM_CT:
        return _color_hex_to_rgbf(CT_COLOR)
    if team == TEAM_T:
        return _color_hex_to_rgbf(T_COLOR)
    return _color_hex_to_rgbf(T_COLOR if is_enemy else CT_COLOR)


def _rgba_u32(r, g, b, a=1.0):
    """Source-2 Color: в памяти байты [R, G, B, A], т.е. u32 = A<<24|B<<16|G<<8|R."""
    try:
        r = max(0, min(255, int(round(float(r) * 255))))
        g = max(0, min(255, int(round(float(g) * 255))))
        b = max(0, min(255, int(round(float(b) * 255))))
        a = max(0, min(255, int(round(float(a) * 255))))
        return (a << 24) | (b << 16) | (g << 8) | r
    except Exception:
        return 0xFF0000FF


def _find_dump_dir():
    """Папка с client_dll.json: как в triggerbot/nosmoke (output -> repo -> ext)."""
    base = os.path.dirname(os.path.abspath(__file__))
    for c in (os.path.join(_REPO, "output"), _REPO, os.path.join(_REPO, "ext"), base):
        if os.path.exists(os.path.join(c, "client_dll.json")):
            return c
    return None


def _load_glow_offsets():
    """(m_Glow, {поле CGlowProperty: относительный оффсет})."""
    d = _find_dump_dir()
    if not d:
        return 0, {}
    try:
        with open(os.path.join(d, "client_dll.json"), "r", encoding="utf-8") as f:
            jd = json.load(f)
        classes = jd.get("client.dll", {}).get("classes", {})
        m_glow = int(((classes.get("C_BaseModelEntity", {}).get("fields") or {})
                      .get("m_Glow")) or 0)
        props = (classes.get("CGlowProperty", {}).get("fields") or {})
        return m_glow, {str(k): int(v) for k, v in props.items()}
    except Exception:
        return 0, {}


def _load_weapon_offsets():
    """Оффсеты обводки оружия на земле из дампа client_dll.json.

    Нужны:
      * m_pGameSceneNode + CGameSceneNode.m_vecAbsOrigin - позиция оружия;
      * C_BaseEntity.m_hOwnerEntity - у лежащего оружия владельца нет (0);
      * C_CSWeaponBase.m_bWasActiveWeaponWhenDropped - флаг "было в руках,
        сейчас лежит" (ставит игра при дропе; у оружия на земле с начала
        раунда/из buy-зоны тоже лежит на земле - флаг не обязателен);
      * CEntityIdentity.m_designerName - класс оружия (фильтр от гранат,
        бомбы и прочего мусора на земле).

    Возвращает dict; пустой dict = под-фича не включается."""
    d = _find_dump_dir()
    if not d:
        return {}
    try:
        with open(os.path.join(d, "client_dll.json"), "r", encoding="utf-8") as f:
            jd = json.load(f)
        classes = jd.get("client.dll", {}).get("classes", {})

        def _f(cls, field):
            return int(((classes.get(cls, {}) or {}).get("fields") or {})
                       .get(field) or 0)

        o = {
            "o_scene": _f("C_BaseEntity", "m_pGameSceneNode"),
            "o_abs": _f("CGameSceneNode", "m_vecAbsOrigin"),
            "o_owner": _f("C_BaseEntity", "m_hOwnerEntity"),
            "o_dropped": _f("C_CSWeaponBase",
                            "m_bWasActiveWeaponWhenDropped"),
            "o_name": _f("CEntityIdentity", "m_designerName"),
        }
    except Exception:
        return {}
    if not o["o_scene"] or not o["o_abs"]:
        return {}
    return o


def _read_vec3(process, address):
    """Позиция (x, y, z) или None. ReadVec отдаёт Vector3 при сбое нулями -
    нулевая позиция для дистанции бесполезна, поэтому None."""
    if not _valid_ptr(address):
        return None
    try:
        v = memfuncs.ProcMemHandler.ReadVec(process, address)
        x, y, z = float(v.x), float(v.y), float(v.z)
    except Exception:
        return None
    if x == 0.0 and y == 0.0 and z == 0.0:
        return None
    return x, y, z


def _pawn_origin(process, pawn, o_scene, o_abs, o_old):
    """Позиция павна: scene_node + m_vecAbsOrigin, фоллбэк m_vOldOrigin
    (та же логика, что esp/core._read_origin)."""
    if o_scene and o_abs:
        scene = _read_ptr(process, pawn + o_scene)
        if scene:
            o = _read_vec3(process, scene + o_abs)
            if o is not None:
                return o
    if o_old:
        return _read_vec3(process, pawn + o_old)
    return None


def _is_weapon_class(name):
    """Похоже ли имя класса на оружие/нож/Зевс.

    m_designerName в CS2 - сетевое имя класса: 'weapon_ak47', 'C_WeaponAK47'
    и т.п. Гранаты и бомба тоже похожи на оружие, поэтому отсекаем явные
    исключения (projectile/grenade/c4/item). Нож и Зевс оставляем."""
    if not name:
        return False
    low = name.lower()
    if ("grenade" in low or "projectile" in low or "c4" in low
            or low in ("c_item", "c_econentity", "c_baseentity")):
        return False
    return ("weapon" in low or "knife" in low or "taser" in low
            or "bayonet" in low)


def _iter_weapons(process, entity_list, o_m_glow, local_origin, max_dist,
                  o_scene=0, o_abs=0, o_owner=0, o_name=0, o_team=0,
                  max_index=0, lane=None):
    """[(weapon_ent, glow_base, idx, team)] - оружие, ЛЕЖАЩЕЕ НА ЗЕМЛЕ, в
    радиусе max_dist от локального игрока.

    Скан entity-листа по индексам (как nosmoke): у оружия на земле нет
    владельца (m_hOwnerEntity == 0), поэтому путь через weapon services
    павна не работает - оружие уже ничьё. Позиция - m_pGameSceneNode ->
    m_vecAbsOrigin (m_vecOrigin в дампе отсутствует).

    `lane` - паритет индекса слота (i & 1), как у павнов: каждый воркер
    сканирует свою половину списка и пишет свою половину оружия, чтобы оба
    не дублировали один и тот же проход. `idx` нужен как anchor перед
    записью (слот мог переиспользоваться). Ошибка чтения - пропуск."""
    out = []
    if local_origin is None or not o_m_glow or not o_scene or not o_abs:
        return out
    lx, ly, lz = local_origin
    md2 = max_dist * max_dist
    le_cache = {}
    # Паритет индексов как у павнов (lane = i & 1): lane 0 - чётные,
    # lane 1 - нечётные. Два воркера не дублируют один и тот же скан.
    if lane is None:
        start, step = 1, 1
    elif int(lane) == 0:
        start, step = 2, 2
    else:
        start, step = 1, 2
    for i in range(start, max(1, int(max_index)) + 1, step):
        try:
            bucket = i >> 9
            le = le_cache.get(bucket, 0)
            if not le:
                le = _read_ptr(process,
                               entity_list + ENT_BUCKET_STEP * bucket + ENT_IDENTITY)
                le_cache[bucket] = le or 0
            if not le:
                continue
            ent = _read_ptr(process, le + ENT_STRIDE * (i & HANDLE_IDX_MASK))
            if not ent:
                continue
            # Владелец есть -> оружие в руках (или чужой entity с owner).
            # Пишем ТОЛЬКО оружие на земле: m_hOwnerEntity == 0.
            if o_owner and _read_int(process, ent + o_owner, 0) not in (0, -1):
                continue
            if o_name and not _is_weapon_class(
                    _get_class_name(process, ent, o_name)):
                continue
            o = _pawn_origin(process, ent, o_scene, o_abs, 0)
            if o is None:
                continue
            dx, dy, dz = o[0] - lx, o[1] - ly, o[2] - lz
            if (dx * dx + dy * dy + dz * dz) > md2:
                continue
            base = ent + o_m_glow
            if not _valid_ptr(base):
                continue
            team = _read_int(process, ent + o_team, 0) if o_team else 0
            out.append((ent, base, i, team))
        except Exception:
            continue
    return out


def _iter_pawns(process, entity_list, local_pawn, o_m_glow, o_h_player_pawn,
                o_life=0, o_scene=0, o_health=0, lane=None):
    """[(pawn, glow_base, slot_addr)] по списку контроллеров - тот же проход,
    что в ESP.

    Павн ВАЛИДИРУЕТСЯ до попадания в список (life_state==0, m_pGameSceneNode,
    m_iHealth>0) - писать в освобождённый/переиспользованный слот нельзя.
    `lane` - фильтр (i & 1) == lane, где i - индекс слота контроллера (1..127):
    два воркера (lane 0/1) пишут павны чередующихся слотов по отдельности,
    чтобы "тёмное окно" глобального сброса игры (m_iGlowType=0) не накрывало
    ВСЕХ павнов на одном темпе. (НЕ pawn & 1: указатели 64-битной хипы
    выровнены >= 8 и тот бит всегда 0 - lane=1 ничего не брал.)
    `slot_addr` - адрес ячейки списка, где лежит сам павн: перед записью
    перечитываем этот адрес (anchor) и пишем только если там всё ещё наш павн.
    Вынесено на уровень модуля - проверяется пробой без игры (фейк-память)."""
    out = []
    list_entry = _read_ptr(process, entity_list + ENT_IDENTITY)
    if not list_entry:
        return out
    le_cache = {}
    for i in range(1, SCAN_MAX):
        controller = _read_ptr(process, list_entry + ENT_STRIDE * i)
        if not controller:
            continue
        handle = _read_int(process, controller + o_h_player_pawn, 0)
        if handle <= 0 or handle == 0xFFFFFFFF:
            continue
        idx = handle & HANDLE_SER_MASK
        if idx <= 0:
            continue
        bucket = idx >> 9
        le2 = le_cache.get(bucket, 0)
        if not le2:
            le2 = _read_ptr(process, entity_list + ENT_BUCKET_STEP * bucket + ENT_IDENTITY)
            le_cache[bucket] = le2 or 0
        if not le2:
            continue
        slot = le2 + ENT_STRIDE * (idx & HANDLE_IDX_MASK)
        pawn = _read_ptr(process, slot)
        if not pawn or pawn == local_pawn:
            continue
        # Тела не светятся: m_iHealth<=0 или m_lifeState!=0 (байт) - мимо.
        if o_life and _life_state_byte(process, pawn + o_life) != LIFESTATE_ALIVE:
            continue
        if o_health and _read_int_stable(process, pawn + o_health, 0) <= 0:
            continue
        if o_scene and not _read_ptr(process, pawn + o_scene):
            continue
        # ЛАЙН-СПЛИТ по слоту контроллера (i & 1), НЕ по pawn.
        if lane is not None and (i & 1) != lane:
            continue
        base = pawn + o_m_glow
        if not _valid_ptr(base):
            continue
        out.append((pawn, base, slot))
    return out


def _clear_glow_full(process, base, rel, anchor=None):
    """Снять свечение ПОЛНОСТЬЮ (все поля, включая color-override) - используется
    при выключении фичи и на телах. Пишем m_iGlowType=0, m_bGlowing=0,
    m_glowColorOverride=0: игра может сама поднять m_bGlowing (например,
    "эффект засвета" в конце раунда), а у нас override записан - обводка
    "залипает" до конца раунда. Сброс всех трёх = полное отключение.

    `anchor` - та же защита от переиспользованного слота, что в _sync_glow.
    Возвращает False, если проверка не прошла."""
    if anchor is not None and _read_ptr(process, anchor[0]) != anchor[1]:
        return False

    def w(off, raw):
        if off is not None and off >= 0:
            _write(process, base + off, raw)

    w(rel.get("m_bGlowing", -1), b"\x00")
    w(rel.get("m_iGlowType", -1), struct.pack("<i", 0))
    # ВАЖНО: m_glowColorOverride - флаг "цвет задаёт пользователь"; если оставить его 1 при снятии
    # обводки, игра сама может поднять m_bGlowing (e.g., effectOfKill), и павн засветится…
    w(rel.get("m_glowColorOverride", -1), struct.pack("<I", 0))
    return True




def clear_all_glow_on_exit(process, client, o_m_glow, o_ent, o_lp, o_hpp,
                           o_life=0, o_scene=0, o_health=0, props=None,
                           o_hi=0):
    """Публичный API для main.py::_restore_game_state при ВЫХОДЕ из чита.

    Glow-воркеры к этому моменту уже terminate()-ты, но их последние
    WPM-записи "glow ON" (m_bGlowing=1, m_iGlowType=3, m_glowColorOverride=1)
    остались на каждом павне - игра продолжала бы светить после закрытия
    чита. Снимаем ВСЕ поля свечения со ВСЕХ павнов (БЕЗ corpse-фильтра и
    БЕЗ lane-фильтра: и трупы, и павны обоих lane-списков). Два прохода
    с паузой - игра отрисует "между ними" (та же логика, что disable-ветка
    внутри воркера, но извне). Без anchor (slot_addr, pawn): павны к концу
    сессии стабильны. Возвращает число павнов, на которых снято."""
    # Auto-load only when the caller did NOT provide the data. (main.py passes o_m_glow=0, props=None
    # - auto-load is correct.
    if o_m_glow == 0 or props is None:
        _m, _props = _load_glow_offsets()
        o_m_glow = o_m_glow or _m
        if props is None:
            props = _props
    if o_m_glow == 0:
        # Can't target the glow property without its absolute offset.
        return 0
    local_pawn = _read_ptr(process, client + o_lp) if o_lp else 0
    entity_list = _read_ptr(process, client + o_ent) if o_ent else 0
    if not local_pawn or not entity_list:
        return 0
    # Оружие на земле: тоже снимаем (оно могло светиться на момент выхода).
    _wo = _load_weapon_offsets()
    _w_hi = int(o_hi or 0)
    total = 0
    for pass_n in (1, 2):
        allp = _iter_pawns(process, entity_list, local_pawn, o_m_glow,
                           o_hpp, o_life=0, o_scene=0, o_health=0,
                           lane=None)
        for _pawn, base, slot in allp:
            if _clear_glow_full(process, base, props, (slot, _pawn)):
                total += 1
        if _wo and _w_hi:
            try:
                _lp_origin = _pawn_origin(process, local_pawn, _wo["o_scene"],
                                          _wo["o_abs"], 0)
                if _lp_origin is not None:
                    # Радиус "всё на карте": снимаем без дистанционных
                    # ограничений, max_dist заведомо больше карты.
                    _maxi = min(_read_int(process, entity_list + _w_hi, 0) + 1,
                                2048)
                    for _we, _wb, _idx, _t in _iter_weapons(
                            process, entity_list, o_m_glow, _lp_origin,
                            1e9, o_scene=_wo["o_scene"], o_abs=_wo["o_abs"],
                            o_owner=_wo["o_owner"], o_name=_wo["o_name"],
                            max_index=_maxi):
                        if _clear_glow_full(process, _wb, props):
                            total += 1
            except Exception:
                pass
        if pass_n == 1:
            time.sleep(CLEAR_PASS_PAUSE)
    return total


def GlowThreadFunction(Options, Offsets, lane: int = 0):
    """Один из двух писателей обводки (lane = слот контроллера i & 1). Два
    процесса (lane 0 и
    lane 1) запущены main.py: каждый пишет свою половину павнов, дробя
    "тёмное окно" глобального сброса на два независимых темпа. При выключении
    фичи ОБА процесса выполняют полный проход снятия со ВСЕХ павнов (в т.ч.
    тела), каждый за два прохода с паузой, чтобы игра отрисовала "между ними"."""
    connector = ProcessConnector("cs2.exe", modules=["client.dll"])
    off = Offsets.offset

    def _need(n):
        try:
            return int(getattr(off, n, 0) or 0)
        except Exception:
            return 0

    o_entity_list = _need("dwEntityList")
    o_local_pawn = _need("dwLocalPlayerPawn")
    o_team = _need("m_iTeamNum")
    o_health = _need("m_iHealth")
    o_h_player_pawn = _need("m_hPlayerPawn")
    o_life = _need("m_lifeState")
    o_scene = _need("m_pGameSceneNode")
    o_abs_origin = _need("m_vecAbsOrigin")
    o_old_origin = _need("m_vOldOrigin")
    wo = _load_weapon_offsets()
    o_w_hi = _need("dwGameEntitySystem_highestEntityIndex")

    o_m_glow, props = _load_glow_offsets()
    R_FGC = props.get("m_fGlowColor", -1)
    R_GOV = props.get("m_glowColorOverride", -1)
    R_IGT = props.get("m_iGlowTeam", -1)
    R_IGL = props.get("m_iGlowType", -1)
    R_BGL = props.get("m_bGlowing", -1)

    _sizes = {"m_fGlowColor": 12, "m_glowColorOverride": 4, "m_iGlowTeam": 4,
              "m_iGlowType": 4, "m_bGlowing": 1}
    _span = [(props[n], _sizes[n]) for n in _sizes if n in props]
    R_LO = min(o for o, _ in _span) if _span else 0
    R_HI = max(o + s for o, s in _span) if _span else 0
    R_SPAN = R_HI - R_LO

    core_missing = [
        n for n, v in (
            ("dwEntityList", o_entity_list),
            ("dwLocalPlayerPawn", o_local_pawn),
            ("m_iTeamNum", o_team),
            ("m_iHealth", o_health),
            ("m_hPlayerPawn", o_h_player_pawn),
            ("m_lifeState", o_life),
            ("m_pGameSceneNode", o_scene),
            ("m_Glow (C_BaseModelEntity)", o_m_glow),
        ) if not v
    ]
    if R_IGL < 0 or R_BGL < 0:
        core_missing.append("CGlowProperty (m_iGlowType/m_bGlowing)")
    if R_SPAN <= 0 or R_SPAN > _WBUF_SIZE:
        core_missing.append("CGlowProperty (диапазон полей)")
    if core_missing:
        msg = ("[glow lane%d] OFF - нет оффсетов: " % lane +
               ", ".join(core_missing) +
               ". Запусти CS2, потом 'cs2-dumper -f json' в папке чита, "
               "перезапусти чит.")
        print(msg)
        logutil.debug(msg)
        while True:
            time.sleep(5)

    opt_enabled = False
    opt_mode = "Team"
    opt_show_en = True
    opt_show_al = True
    opt_c_enemy = "#FF5555"
    opt_c_ally = "#55AAFF"
    opt_weapons = False
    opt_weapon_dist = WEAPON_DIST_DEFAULT
    opts_ts = 0.0

    was_enabled = False
    was_weapons = False
    want_cache = {}            # упакованный цвет -> готовый {оффсет: байты}
    pawn_info = {}             # pawn -> [ts, hp, team, life, shown]
    pawns = []                 # кэш [(pawn, glow_base, slot_addr)] нашего lane
    pawns_ts = 0.0
    weapons = []               # кэш [(weapon_ent, glow_base, owner, handle)]
    weapons_ts = 0.0
    weapon_shown = {}          # weapon_ent -> [glow_base, shown]
    local_team = 0
    # Разовый "полный проход снятия при выключении" отработал -
    # не повторяем, пока фича не включится снова.
    cleared_since_disable = False
    weapons_cleared = False

    last_exc_ts = 0.0
    # Самопроверка раскладки CGlowProperty (см. _check_glow_layout) - ЛОКАЛЬНАЯ переменная воркера.
    layout_ok = False
    layout_err_ts = 0.0

    while True:
        try:
            now = time.time()
            if now - opts_ts >= OPTS_REFRESH:
                try:
                    opt_enabled = bool(Options.get("EnableGlow", False))
                    opt_mode = str(Options.get("GlowMode", "Team") or "Team")
                    opt_show_en = bool(Options.get("GlowShowEnemies", True))
                    opt_show_al = bool(Options.get("GlowShowAllies", True))
                    opt_c_enemy = Options.get("GlowEnemyColor", "#FF5555") or "#FF5555"
                    opt_c_ally = Options.get("GlowAllyColor", "#55AAFF") or "#55AAFF"
                    opt_weapons = bool(Options.get("EnableGlowWeapons", False))
                    try:
                        _wd = float(Options.get("GlowWeaponDistance",
                                                WEAPON_DIST_DEFAULT)
                                    or WEAPON_DIST_DEFAULT)
                    except Exception:
                        _wd = WEAPON_DIST_DEFAULT
                    opt_weapon_dist = max(WEAPON_DIST_MIN,
                                          min(WEAPON_DIST_MAX, _wd))
                except Exception:
                    pass
                opts_ts = now

            process = connector.ensure_process()
            client = connector.ensure_module("client.dll")
            # Проверка сборки: оффсеты меняются от версии к версии. Если дамп не от этой сборки игры - писать
            # в память НЕЛЬЗЯ (удар в чужие поля -> порча игровых структур -> краш клиента).
            if not buildcheck.guard(connector, "glow", Offsets.offset):
                time.sleep(1.0)
                continue
            if not process or not client:
                time.sleep(0.5)
                continue

            # Заставка завершения матча: свечение снимаем тем же разовым "полным проходом", что и при
            # выключении фичи (ниже), и не пишем новых, пока матч не начнётся снова.
            try:
                _rest = game_state.in_rest(game_state.refresh(
                    process, client, off, max_age=0.25))
            except Exception:
                _rest = False
            _act_enabled = opt_enabled and not _rest
            _act_weapons = opt_weapons and not _rest

            # Выключено и чистить нечего - не читаем память зря.
            if (not _act_enabled and not was_enabled and cleared_since_disable
                    and not _act_weapons and not was_weapons and weapons_cleared):
                time.sleep(0.1)
                continue

            local_pawn = _read_ptr(process, client + o_local_pawn)
            entity_list = _read_ptr(process, client + o_entity_list)
            if not local_pawn or not entity_list:
                was_enabled = _act_enabled
                was_weapons = _act_weapons
                time.sleep(0.05)
                continue

            if not _act_enabled:
                # --------- ВЫКЛЮЧЕНИЕ: разово снимаем свечение СО ВСЕХ павнов, в т.ч. тела (фильтры жизни/HP не
                # накручены, lane-фильтр тоже не накручен - снимаем полностью, чтобы "частично" не…
                if was_enabled or not cleared_since_disable:
                    for pass_n in (1, 2):
                        allpawns = _iter_pawns(process, entity_list, local_pawn,
                                                o_m_glow, o_h_player_pawn,
                                                o_life=0, o_scene=0, o_health=0,
                                                lane=None)
                        for _pawn, base, _slot in allpawns:
                            _clear_glow_full(process, base, props, (_slot, _pawn))
                        if pass_n == 1:
                            time.sleep(CLEAR_PASS_PAUSE)
                    pawn_info.clear()
                was_enabled = False
                cleared_since_disable = True
            else:
                # Фича включена: сброс "чистого выключения" (можно снова
                # отработывать полное снятие при выключении).
                cleared_since_disable = False
                was_enabled = True

            # --- ВЫКЛЮЧЕНИЕ обводки оружия: снимаем разово ---
            if not _act_weapons:
                if weapon_shown and (was_weapons or not weapons_cleared):
                    for _we, (_wb, _wshown) in list(weapon_shown.items()):
                        if _wshown:
                            _clear_glow_full(process, _wb, props)
                    weapon_shown.clear()
                weapons = []
                weapons_ts = 0.0
                weapons_cleared = True
                was_weapons = False
                if not _act_enabled:
                    time.sleep(0.05)
                    continue
            else:
                weapons_cleared = False
                was_weapons = True

            # Список нашего lane пересобираем/перевалидируем раз в REPAWN_REFRESH (не каждый кадр - обход ~150
            # чтений). Новые павны всё равно ловятся дедлайном.
            prev_pawn_set = set(p for p, _, _ in pawns)
            if pawns_ts == 0.0:
                pawns_ts = now + REPAWN_PHASE * lane
            if now >= pawns_ts:
                pawns = _iter_pawns(process, entity_list, local_pawn,
                                     o_m_glow, o_h_player_pawn,
                                     o_life, o_scene, o_health, lane=lane)
                pawns_ts = now + REPAWN_REFRESH
            new_pawn_set = set(p for p, _, _ in pawns)
            # Тела/покинувшие-мир павны, которых мы ещё светили, - разово снимаем и выбрасываем из кэша
            # (корпус остался светиться, а entry по чужому указателю копится на каждый…
            for gone in (prev_pawn_set - new_pawn_set):
                info = pawn_info.pop(gone, None)
                if info and info[4]:
                    _clear_glow_full(process, info[5], props, (info[6], gone))
            _t = _read_int(process, local_pawn + o_team, 0)
            if _t:
                local_team = _t
            if not pawns and not _act_weapons:
                # Павнов своего lane нет (смерть всех/лобби/нет противников нужного паритета) и обводка оружия
                # выключена: короткий сон, без полного обхода каждый кадр.
                time.sleep(0.05)
                continue

            handle = getattr(process, "process_handle", None)

            bad = []
            # Запись самих павнов - только при включённой обводке игроков. Список `pawns` собирается и при
            # включённой обводке оружия (владельцы оружия), но светить павны в этом случае нельзя.
            for pawn, base, slot_addr in (pawns if _act_enabled else ()):
                info = pawn_info.get(pawn)
                if info is None:
                    info = [0.0, 0, 0, LIFESTATE_ALIVE, False, base, slot_addr]
                    pawn_info[pawn] = info
                # base/slot могут измениться при пересборке - обновляем
                if info[5] != base or info[6] != slot_addr:
                    info[5] = base
                    info[6] = slot_addr
                if (now - info[0]) > HP_REFRESH:
                    info[0] = now
                    info[1] = _read_int_stable(process, pawn + o_health, 0, suspect=(0,))
                    info[2] = _read_int_stable(process, pawn + o_team, 0, suspect=(0,))
                    info[3] = _life_state_byte(process, pawn + o_life)
                hp, team, life, shown = info[1], info[2], info[3], info[4]

                if hp <= 0 or life != LIFESTATE_ALIVE:
                    # Труп: снять обводку разово и выбросить из списка.
                    if shown:
                        _clear_glow_full(process, base, props, (slot_addr, pawn))
                        info[4] = False
                    bad.append(pawn)
                    continue

                is_enemy = (team != 0 and local_team != 0 and team != local_team)
                if not (opt_show_en if is_enemy else opt_show_al):
                    if shown:
                        _clear_glow_full(process, base, props, (slot_addr, pawn))
                        info[4] = False
                    continue

                r, g, b = _glow_color(opt_mode, hp, team, is_enemy,
                                      opt_c_enemy, opt_c_ally)
                if opt_mode == "Player":
                    # Режим "цвет игрока в игре": у каждого игрока в CS2 свой цвет из палитры 5 цветов
                    # (m_iCompTeammateColor) - он же виден в игре на миникарте и в табло.
                    try:
                        _rgb = _pc.rgb_for_pawn(process, entity_list, pawn, off)
                        if _rgb:
                            r, g, b = _rgb
                    except Exception:
                        pass
                sig = _rgba_u32(r, g, b)
                want = want_cache.get(sig)
                if want is None:
                    if len(want_cache) > 512:
                        # столько уникальных цветов в реальности не бывает (палитра игрока/HP/настройки) - если случилось,
                        # вытесняем одну старейшую запись, а не весь кэш.
                        want_cache.pop(next(iter(want_cache)))
                    want = _desired_map(r, g, b, props)
                    want_cache[sig] = want

                raw = _read_bytes(process, base + R_LO, R_SPAN)
                # Одноразовая самопроверка раскладки CGlowProperty (см.
                # _check_glow_layout): при чужой сборке писать нельзя.
                if not layout_ok:
                    if _check_glow_layout(raw, R_LO, props):
                        layout_ok = True
                    else:
                        if now - layout_err_ts >= 2.0:
                            layout_err_ts = now
                            logutil.error(
                                "[glow] раскладка CGlowProperty не похожа на "
                                "ожидаемую (m_bGlowing/m_iGlowType): запись "
                                "отключена, чтобы не портить структуры игры")
                        continue
                if len(raw) != R_SPAN:
                    info[4] = False
                    bad.append(pawn)
                    continue
                if _sync_glow(process, handle, base, R_LO, raw, want,
                              anchor=(slot_addr, pawn)) is None:
                    info[4] = False
                    bad.append(pawn)
                    continue
                info[4] = True

            if bad:
                _dead = set(bad)
                pawns = [(p, b, s) for p, b, s in pawns if p not in _dead]
                for _p in _dead:
                    pawn_info.pop(_p, None)

            # --- обводка ОРУЖИЯ НА ЗЕМЛЕ ---
            # Оружие, лежащее на земле (m_hOwnerEntity == 0), в радиусе GlowWeaponDistance от локального
            # игрока.
            if _act_weapons:
                if now >= weapons_ts:
                    weapons_ts = now + WEAPON_REFRESH
                    _lorigin = _pawn_origin(process, local_pawn, o_scene,
                                            o_abs_origin, o_old_origin)
                    _maxi = 0
                    if o_w_hi:
                        _maxi = min(_read_int(process, entity_list + o_w_hi, 0) + 1,
                                    2048)
                    weapons = _iter_weapons(
                        process, entity_list, o_m_glow, _lorigin,
                        opt_weapon_dist,
                        o_scene=wo.get("o_scene", 0),
                        o_abs=wo.get("o_abs", 0),
                        o_owner=wo.get("o_owner", 0),
                        o_name=wo.get("o_name", 0),
                        o_team=o_team,
                        max_index=_maxi, lane=lane) if wo and _maxi else []
                    _new_w = set(w for w, _b, _i, _t in weapons)
                    # Выпало из списка (подобрали, уехали, вышли из
                    # радиуса) - разово снимаем, иначе залипнет навсегда.
                    for _gone in (set(weapon_shown) - _new_w):
                        _g = weapon_shown.pop(_gone, None)
                        if _g and _g[1]:
                            _clear_glow_full(process, _g[0], props)

                for _we, _wb, _wid, _wteam in weapons:
                    _st = weapon_shown.get(_we)
                    if _st is None:
                        _st = [_wb, False]
                        weapon_shown[_we] = _st
                    else:
                        _st[0] = _wb
                    # Цвет - по команде самого оружия (m_iTeamNum уроненного
                    # ствола): у лежащего оружия "владельца" уже нет.
                    _enemy = (_wteam != 0 and local_team != 0
                              and _wteam != local_team)
                    if not (opt_show_en if _enemy else opt_show_al):
                        if _st[1]:
                            _clear_glow_full(process, _wb, props)
                            _st[1] = False
                        continue
                    _wr, _wg, _wbl = _glow_color(opt_mode, 100, _wteam,
                                                 _enemy, opt_c_enemy,
                                                 opt_c_ally)
                    # Режим "Player" у лежащего оружия вырождается в цвет
                    # команды: владельца у него уже нет (m_hOwnerEntity=0).
                    _wsig = _rgba_u32(_wr, _wg, _wbl)
                    _wwant = want_cache.get(_wsig)
                    if _wwant is None:
                        if len(want_cache) > 512:
                            want_cache.pop(next(iter(want_cache)))
                        _wwant = _desired_map(_wr, _wg, _wbl, props)
                        want_cache[_wsig] = _wwant
                    # anchor: слот по индексу должен всё ещё отдавать то же оружие. Иначе слот переиспользован и
                    # запись уйдёт в чужую структуру.
                    if _read_ptr(process, _slot_by_index(
                            process, entity_list, _wid)) != _we:
                        weapon_shown.pop(_we, None)
                        continue
                    _wraw = _read_bytes(process, _wb + R_LO, R_SPAN)
                    if len(_wraw) != R_SPAN:
                        weapon_shown.pop(_we, None)
                        continue
                    # Самопроверка раскладки CGlowProperty: цикл павнов её не сделает, если обводка игроков выключена.
                    # При чужой сборке не пишем в структуры игры.
                    if not layout_ok:
                        if _check_glow_layout(_wraw, R_LO, props):
                            layout_ok = True
                        else:
                            if now - layout_err_ts >= 2.0:
                                layout_err_ts = now
                                logutil.error(
                                    "[glow] раскладка CGlowProperty не похожа "
                                    "на ожидаемую: запись обводки оружия "
                                    "отключена")
                            continue
                    if _sync_glow(process, handle, _wb, R_LO, _wraw,
                                  _wwant) is None:
                        weapon_shown.pop(_we, None)
                        continue
                    _st[1] = True

            # Сна нет сознательно (гонка с игрой): чем чаще перезапись, тем выше шанс попасть в окно «игра
            # погасила -> отрисовала». Цена - загрузка одного ядра на процесс.
            time.sleep(0)

        except Exception as exc:
            now = time.time()
            if now - last_exc_ts >= 1.0:
                try:
                    logutil.debug(f"[glow lane{lane}] loop exception: {exc}")
                except Exception:
                    pass
                try:
                    connector.invalidate()
                except Exception:
                    pass
                last_exc_ts = now
            time.sleep(0.3)


def GlowLanesProcess(Options, Offsets):
    """Оба lane в одном процессе: те же циклы, но два потока.

    Поведение lane не меняется (та же противофаза и частота перезаписи),
    экономится только второй процесс: память, хэндл, импорт модулей.
    """
    threads = [
        threading.Thread(target=GlowThreadFunction,
                         args=(Options, Offsets, lane),
                         name="glow-lane-%d" % lane, daemon=True)
        for lane in (0, 1)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
