# -*- coding: utf-8 -*-
# Обводка персонажей (glow) в CS2: внешняя запись в CGlowProperty павна.
#
# Оффсеты берутся из дампа (output/client_dll.json, фоллбек: repo, ext):
#   * m_Glow        -> класс C_BaseModelEntity: АБСОЛЮТНЫЙ оффсет
#                      glow-структуры внутри павна;
#   * поля свечения -> класс CGlowProperty: оффсеты ОТНОСИТЕЛЬНО начала
#                      glow-структуры (m_fGlowColor=8, m_iGlowType=48,
#                      m_bGlowing=81 и т.д.). Плоского "имя -> оффсет" тут
#                      быть не может: у C_CSPlayerPawn этих полей нет.
#
# Пишем ТОЧЕЧНО (не блоком 128 байт, как было в первой версии: блок
# read-modify-write затирал соседние поля, которые игра переписывает сама):
#   m_iGlowType = 3 (светится постоянно), m_bGlowing = 1, m_iGlowTeam = 0,
#   m_glowColorOverride + m_fGlowColor = цвет.
#
# v9 (двойная обводка): два воркера (lane 0/1) пишут разнородные по
# слоту контроллера (i & 1) павны ПАРALLELNO. CS2 глобально сбрасывает
# m_iGlowType/m_bGlowing
# ~5 раз/с "одновременно для всех"; с одним писателем до ближайшей
# перезаписи каждого павна = длина "тёмного окна", которое игра успевает
# отрисовать (остаточное мерцание, см. glow.md v8.7/v8.8). Два писателя,
# работающие с собственными темпами, гасят общее тёмное окно в 2 раза
# (шанс, что и первый, и второй писатель окажутся в своём темпе в
# интервале ~1 кадр, стремится к нулю).
#
# Тела (корпуса) не светятся: павны с m_iHealth<=0 или m_lifeState!=256
# исключаются из списка. При смене карты/раунда освобождаются слоты
# с телами, которые ещё светились - при пересборке списка "пропавшие из
# списка" павны с показываемой обводкой разово снимаются (_iter_pawns diff).
#
# При ВЫКЛЮЧЕНИИ обводки снимается ВСЯ обводка, включая трупы: полный
# проход по списку контроллеров БЕЗ фильтров жизни/HP (корпуса тоже были
# залиты, и их слоты сейчас освобождаются - без якорного чтения они
# ушли бы в чужую память). Два прохода с паузой 0.15 c между ними: игра
# может отрисовать один сброс ещё до нашего второго. Пишутся ВСЕ
# glow-поля (m_iGlowType, m_bGlowing, m_glowColorOverride, m_fGlowColor).
import ctypes
import json
import os
import math
import struct
import time

from functions import buildcheck
import threading

from functions import logutil
from functions import memfuncs
from functions.process_watcher import ProcessConnector

# ===== структурные константы (синхронно с features/esp/core.py) =====
ENT_BUCKET_STEP = 0x8      # шаг бакетов entity list
ENT_IDENTITY = 0x10        # смещение CEntityIdentity в слоте
ENT_STRIDE = 112           # stride слота (контроллеры и павны)
HANDLE_SER_MASK = 0x7FFF   # серийно-индексные биты handle
HANDLE_IDX_MASK = 0x1FF    # индекс внутри бакета
SCAN_MAX = 128             # столько же слотов контроллеров сканирует ESP

MIN_VALID_PTR = 0x10000
MAX_VALID_PTR = 0x7FFFFFFFFFFF

GLOW_TYPE = 3              # CS2: 3 = светится ПОСТОЯННО (0=никогда, 1=когда
                           # используется, 2=когда на него смотрят)
LIFESTATE_ALIVE = 256      # m_lifeState живого павна (константа из esp/core.py)
REPAWN_REFRESH = 0.25      # пересбор/перевалидация списка павнов (обход ~150
                           # чтений): заодно ловит переиспользованные слоты
# ANTI-PHASE: два воркера (lane 0/1) делают полный обход в РАЗНЫХ фазах
# (REPAWN_PHASE = полпериода), чтобы их ~2ms read-проходы не совпали.
# Глобальный сброс свечения игры касается ВСЕХ павнов; если оба обхода
# идут одновременно, все павны темнеют ~2ms. С разницей в фазе тёмное
# окно в худшем случае накрывает только ОДИН lane - "полное отсутствие
# мигания". Период у обоих остаётся REPAWN_REFRESH.
REPAWN_PHASE = REPAWN_REFRESH / 2.0
HP_REFRESH = 0.15          # кэш hp/team/lifeState на павна
TEAM_T = 2                 # m_iTeamNum: Т
TEAM_CT = 3                # m_iTeamNum: КТ
T_COLOR = "#FF6A1A"        # режим Team: Т - оранжевый
CT_COLOR = "#4DA2FF"       # режим Team: КТ - синий
OPTS_REFRESH = 0.1         # кэш настроек: Manager-IPC в мс-цикле запрещён

CLEAR_PASS_PAUSE = 0.15    # пауза между двумя проходами снятия при выключении
                           # обводки: даём игре отрисовать "между ними"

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


def _write(process, address, raw):
    if not _valid_ptr(address):
        return False
    try:
        memfuncs.ProcMemHandler.WriteBytes(process, address, raw)
        return True
    except Exception:
        return False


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


# Быстрая запись через WriteProcessMemory напрямую - самый частый вызов в
# воркере. Один буфер на ПОТОК (thread-local): с v9 в системе до 2 воркеров
# (lane 0/1), и на каждый свой _WBUF - иначе два потока затёрли бы друг
# друга в одном куч-буфере.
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


def _iter_pawns(process, entity_list, local_pawn, o_m_glow, o_h_player_pawn,
                o_life=0, o_scene=0, o_health=0, lane=None):
    """[(pawn, glow_base, slot_addr)] по списку контроллеров - тот же проход,
    что в ESP.

    Павн ВАЛИДИРУЕТСЯ до попадания в список (life_state==256, m_pGameSceneNode,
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
        # Тела не светятся: m_iHealth<=0 или m_lifeState!=256 - мимо.
        if o_life and _read_int_stable(process, pawn + o_life, -1) != LIFESTATE_ALIVE:
            continue
        if o_health and _read_int_stable(process, pawn + o_health, 0) <= 0:
            continue
        if o_scene and not _read_ptr(process, pawn + o_scene):
            continue
        # ЛАЙН-СПЛИТ по слоту контроллера (i & 1), НЕ по pawn. Указатель
        # pawn в 64-битной хипе выровнен >= 8, поэтому (pawn & 1) ВСЕГДА 0 и
        # lane=1 павнов не брал вовсе - два воркера схлопывались в одного
        # писателя и "тёмное окно" не дробилось. Индекс слота i (1..SCAN_MAX)
        # детерминирован, ~50/50 и стабилен при пересборке (pawn может
        # смениться, слот - нет).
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
    # ВАЖНО: m_glowColorOverride - флаг "цвет задаёт пользователь"; если
    # оставить его 1 при снятии обводки, игра сама может поднять m_bGlowing
    # (e.g., effectOfKill), и павн засветится нашим записанным цветом -
    # "обводка не выключается полностью". Сбрасываем в 0.
    w(rel.get("m_glowColorOverride", -1), struct.pack("<I", 0))
    return True




def clear_all_glow_on_exit(process, client, o_m_glow, o_ent, o_lp, o_hpp,
                           o_life=0, o_scene=0, o_health=0, props=None):
    """Публичный API для main.py::_restore_game_state при ВЫХОДЕ из чита.

    Glow-воркеры к этому моменту уже terminate()-ты, но их последние
    WPM-записи "glow ON" (m_bGlowing=1, m_iGlowType=3, m_glowColorOverride=1)
    остались на каждом павне - игра продолжала бы светить после закрытия
    чита. Снимаем ВСЕ поля свечения со ВСЕХ павнов (БЕЗ corpse-фильтра и
    БЕЗ lane-фильтра: и трупы, и павны обоих lane-списков). Два прохода
    с паузой - игра отрисует "между ними" (та же логика, что disable-ветка
    внутри воркера, но извне). Без anchor (slot_addr, pawn): павны к концу
    сессии стабильны. Возвращает число павнов, на которых снято."""
    # Auto-load only when the caller did NOT provide the data.
    # (main.py passes o_m_glow=0, props=None - auto-load is correct.
    # A unit test or future caller may pass explicit props - trust them.)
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
    total = 0
    for pass_n in (1, 2):
        allp = _iter_pawns(process, entity_list, local_pawn, o_m_glow,
                           o_hpp, o_life=0, o_scene=0, o_health=0,
                           lane=None)
        for _pawn, base, slot in allp:
            if _clear_glow_full(process, base, props, (slot, _pawn)):
                total += 1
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
    opts_ts = 0.0

    was_enabled = False
    want_cache = {}            # упакованный цвет -> готовый {оффсет: байты}
    pawn_info = {}             # pawn -> [ts, hp, team, life, shown]
    pawns = []                 # кэш [(pawn, glow_base, slot_addr)] нашего lane
    pawns_ts = 0.0
    local_team = 0
    # Разовый "полный проход снятия при выключении" отработал -
    # не повторяем, пока фича не включится снова.
    cleared_since_disable = False

    last_exc_ts = 0.0
    # Самопроверка раскладки CGlowProperty (см. _check_glow_layout) - ЛОКАЛЬНАЯ
    # переменная воркера. Раньше это был модульный флаг `_layout_checked` без
    # `global` в функции: присваивание делало имя локальным, чтение на первом
    # павне падало с UnboundLocalError, исключение ловил общий except - и
    # обводка не работала ВООБЩЕ (ноль записей), хотя остальные фичи жили.
    # Проверка латчится только УСПЕХом: одиночное мусорное чтение (павн ещё
    # не инициализирован) не выключает фичу до перезапуска.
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
                except Exception:
                    pass
                opts_ts = now

            process = connector.ensure_process()
            client = connector.ensure_module("client.dll")
            # Проверка сборки: оффсеты меняются от версии к версии. Если
            # дамп не от этой сборки игры - писать в память НЕЛЬЗЯ (удар в
            # чужие поля -> порча игровых структур -> краш клиента).
            if not buildcheck.guard(connector, "glow", Offsets.offset):
                time.sleep(1.0)
                continue
            if not process or not client:
                time.sleep(0.5)
                continue

            # Выключено и чистить нечего - не читаем память зря.
            if not opt_enabled and not was_enabled and cleared_since_disable:
                time.sleep(0.1)
                continue

            local_pawn = _read_ptr(process, client + o_local_pawn)
            entity_list = _read_ptr(process, client + o_entity_list)
            if not local_pawn or not entity_list:
                was_enabled = opt_enabled
                time.sleep(0.05)
                continue

            if not opt_enabled:
                # ---------- ВЫКЛЮЧЕНИЕ: разово снимаем свечение СО ВСЕХ павнов,
                # в т.ч. тела (фильтры жизни/HP не накручены, lane-фильтр
                # тоже не накручен - снимаем полностью, чтобы "частично" не
                # осталась обводка). Два прохода с паузой между: игра может
                # отрисовать один сброс "между ними". Пишут ОБА процесса
                # (lane 0 и 1), т.е. фактически 4 прохода - полное покрытие
                # даже при глобальном сбросе игры между нашими записями. ----------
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
                pawns = []
                pawns_ts = 0.0
                was_enabled = False
                cleared_since_disable = True
                time.sleep(0.05)
                continue

            # Фича включена: сброс "чистого выключения" (можно снова
            # отработывать полное снятие при выключении).
            cleared_since_disable = False
            was_enabled = True

            # Список нашего lane пересобираем/перевалидируем раз в
            # REPAWN_REFRESH (не каждый кадр - обход ~150 чтений). Обход
            # лимитирован по СРОЧНОСТИ (pawns_ts - дедлайн следующего
            # обхода), а не по "not pawns or ..." - старое короткое
            # замыкание делало полный обход ~20 раз/с, пока lane без
            # павнов (два воркера = ~5000 RPM/с). Новые павны всё равно
            # ловятся дедлайном.
            # ANTI-PHASE: lane 1 стартует на REPAWN_PHASE позже - два
            # процесса делают свой ~2ms read-проход в разных фазах, и
            # глобальный сброс свечения не накрывает ВСЕХ павнов
            # одновременно (см. REPAWN_PHASE выше).
            prev_pawn_set = set(p for p, _, _ in pawns)
            if pawns_ts == 0.0:
                pawns_ts = now + REPAWN_PHASE * lane
            if now >= pawns_ts:
                pawns = _iter_pawns(process, entity_list, local_pawn,
                                     o_m_glow, o_h_player_pawn,
                                     o_life, o_scene, o_health, lane=lane)
                pawns_ts = now + REPAWN_REFRESH
            new_pawn_set = set(p for p, _, _ in pawns)
            # Тела/покинувшие-мир павны, которых мы ещё светили, -
            # разово снимаем и выбрасываем из кэша (корпус остался
            # светиться, а entry по чужому указателю копится на
            # каждый уникально-виденный павн - за часы игры это
            # неограниченный рост). `pawn_info` остаётся O(размер
            # pawns) ~ 2*SCAN_MAX/2 = ~128 на lane.
            for gone in (prev_pawn_set - new_pawn_set):
                info = pawn_info.pop(gone, None)
                if info and info[4]:
                    _clear_glow_full(process, info[5], props, (info[6], gone))
            _t = _read_int(process, local_pawn + o_team, 0)
            if _t:
                local_team = _t
            if not pawns:
                # Павнов своего lane нет (смерть всех/лобби/нет противников
                # нужного паритета): короткий сон, без полного обхода каждый
                # кадр. Пересборка сама пойдёт на REPAWN_REFRESH.
                time.sleep(0.05)
                continue

            handle = getattr(process, "process_handle", None)

            bad = []
            for pawn, base, slot_addr in pawns:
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
                    info[3] = _read_int_stable(process, pawn + o_life, LIFESTATE_ALIVE, suspect=(0, -1))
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
                    # Режим "цвет игрока в игре": у каждого игрока в CS2 свой
                    # цвет из палитры 5 цветов (m_iCompTeammateColor) - он же
                    # виден в игре на миникарте и в табло. Если цвет прочитать
                    # не удалось - остаётся базовый цвет режима.
                    try:
                        from features import playercolor as _pc
                        _rgb = _pc.rgb_for_pawn(process, entity_list, pawn, off)
                        if _rgb:
                            r, g, b = _rgb
                    except Exception:
                        pass
                sig = _rgba_u32(r, g, b)
                want = want_cache.get(sig)
                if want is None:
                    if len(want_cache) > 512:
                        want_cache.clear()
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

            # Сна нет сознательно (гонка с игрой): чем чаще перезапись, тем
            # выше шанс попасть в окно «игра погасила -> отрисовала». Цена -
            # загрузка одного ядра на процесс. Два процесса (lane 0/1) -
            # два ядра.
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
