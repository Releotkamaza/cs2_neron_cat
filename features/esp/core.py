from ext.datatypes import *
from functions import memfuncs
from functions import calculations
from functions import logutil
from functions import esp_layout as _esp_layout
from functions import esp_palette as _esp_palette
import globals
import pyMeow as pme
from features import nosmoke as _ns_mod
from features import noscopedot
try:
    from features import playercolor as _playercolor
except Exception:
    _playercolor = None
from . import static as static_layer   # v5.9: статичный слой (зрители, прицел)
from .draw import (draw_box, draw_skeleton, draw_distance, draw_health_text,
                   draw_armor_text, draw_ammo_text,
                   draw_name, draw_health_bar_rect,
                   draw_stat_bar_rect,
                   draw_weapon, draw_weapon_icon, draw_scoped_icon,
                   WEAPON_ICON_HEIGHT,
                   draw_bomb_status_card,
                   draw_panel_text)
from .colors import resolve_color, health_color_hex
from .visibility import (touch_visible_hold, visible_hold_active,
                        angle_to_point, get_visibility, smoke_blocks,
                        get_visibility_batch, VIEW_SKIP_DEG)
import threading
import time
import struct
import win32api, win32gui, win32process, win32con, os
from collections import namedtuple
import math as _m

# ==================== Кэши цветов ====================
# Парсинг hex убран из покадровых вызовов
_col_cache = {}
_health_hex_cache = {}
_health_col_cache = {}


def _col(hexstr):
    c = _col_cache.get(hexstr)
    if c is None:
        c = resolve_color(hexstr)
        _col_cache[hexstr] = c
    return c


def _health_hex(hp):
    h = _health_hex_cache.get(hp)
    if h is None:
        h = health_color_hex(hp)
        _health_hex_cache[hp] = h
    return h


def _health_col(hp):
    c = _health_col_cache.get(hp)
    if c is None:
        c = _col(_health_hex(hp))
        _health_col_cache[hp] = c
    return c


# pawn/scene_node - адреса для перечитки свежих данных прямо в кадре
# рендера (снапшот стареет на время скана - на быстрых целях скелеты
# отставали от моделек).
CachedEntity = namedtuple('CachedEntity',
                          ['team', 'is_enemy', 'health', 'origin', 'head', 'bones',
                           'pelvis', 'name', 'visible', 'dist', 'weapon',
                           'pawn', 'scene_node', 'yaw', 'pcolor', 'bone_vis',
                           'armor', 'ammo_clip', 'ammo_max', 'ammo_reserve',
                           'has_bomb', 'is_scoped'],
                          defaults=(0.0, -1, None, 0, -1, 0, 0, False, False))
# pcolor - индекс "цвета игрока" в игре (0..4, -1 = нет):
# CCSPlayerController::m_iCompTeammateColor. Радар красит игрока этим
# цветом (см. features/playercolor.py).

# ==================== Структурные константы ====================
# В дампах cs2-dumper их нет по определению (дамп отдаёт только поля схем
# и кнопки). Те же значения использует вся кодовая база
# (aimbot/triggerbot/nosmoke/bhop); после обновления игры правятся здесь.
ENT_BUCKET_STEP = 0x8      # шаг бакетов entity list
ENT_IDENTITY = 0x10        # смещение CEntityIdentity в слоте
ENT_STRIDE = 112           # stride слота (контроллеры и павны)
ENT_DESIGNER_NAME = 0x20   # CEntityIdentity.m_designerName (имя класса, C-строка)
HANDLE_SER_MASK = 0x7FFF   # серийно-индексные биты handle
HANDLE_IDX_MASK = 0x1FF    # индекс внутри бакета
BONE_STRIDE = 32           # размер записи кости в boneMatrix
BONE_ARRAY_OFF = 0x80      # boneArray внутри model state
BONE_SPAN = 27             # старший используемый индекс кости (eye_R=26) + 1
LIFESTATE_ALIVE = 256
BOX_TOP_OFFSET = 70.0      # верх коробки над origin
MIN_TARGET_DIST = 35.0     # отсечка по дистанции до локального игрока
TRACER_BONE_INDEX = 0      # кость 0: таз, низ-центр модели - крепление трейсеров

# Позиция камеры, восстановленная из world-to-screen матрицы, считается
# достоверной после успешной самопроверки на живом игроке (см. блок радара
# в ESP_Update). Флаг "липкий" на сессию: подтвердили один раз - доверяем
# и после смерти, когда павн стоит в точке смерти, а камера смотрит на
# наблюдаемого игрока.
_cam_origin_ok = False

# Опорные кости bulk-ридера: eye/neck деривятся из PLAYER_BONES (единый
# источник индексов - ext/datatypes, смена там подхватывается здесь
# автоматически). Fallback-кость головы - отдельная калибровочная
# константа (кросс-ссылки в PLAYER_BONES нет).
BONE_EYE_L = PLAYER_BONES.get("eye_L", 25)
BONE_EYE_R = PLAYER_BONES.get("eye_R", 26)
BONE_NECK = PLAYER_BONES.get("neck", 6)
BONE_HEAD_FALLBACK = 7

# Окно кластера полей: если поля сидят ближе этого разброса - одно bulk
# чтение вместо чтения на каждое поле. НЕ оффсет, порог эвристики.
CLUSTER_MAX_SPREAD = 1024

# TTL перечитки КОСТЕЙ: игра обновляет анимацию со своей частотой, кости
# дорогие (bulk). Позиция (origin) в кэш не попадает - читается каждый
# кадр синхронно с view matrix (см. _fresh_draw_data). v6.2: 0.007 -> 0.005
# - голова/скелет свежее, меньше визуальное отставание от модели.
FRESH_TTL_SEC = 0.012

_fresh_cache = {}   # pawn -> (origin, head, bones, pelvis, ts)

# Кэш полей контроллера (pawn_handle + team) по УКАЗАТЕЛЮ на контроллер.
# На скан приходилось 64 чтения кластера (по одному на каждый слот 1..63),
# хотя реальных игроков 10: поля контроллера меняются редко (смена павна -
# респавн). TTL 150 мс - задержка появления игрока после респавна не
# заметна, а чтений становится в разы меньше.
CTRL_FIELD_TTL = 0.15
_ctrl_field_cache = {}   # controller -> (pawn_handle, team, ts)


def _vec3_zero(v):
    """Сигнатура сбоя чтения при семантике memfuncs v2.1 (ноль вместо
    ошибки). Реальный игрок в точном (0,0,0) карты не стоит."""
    return v.x == 0.0 and v.y == 0.0 and v.z == 0.0


# ==================== Кэш имён ====================
# Валидное имя кэшируется на NAME_TTL_OK, неудачное ("?") перечитывается
# каждые NAME_TTL_RETRY секунд.
NAME_TTL_OK = 10.0
NAME_TTL_RETRY = 1.5

_ELLIPSE_STEPS = 14
_ELLIPSE_UNIT = [
    (_m.cos(2.0 * _m.pi * k / _ELLIPSE_STEPS), _m.sin(2.0 * _m.pi * k / _ELLIPSE_STEPS))
    for k in range(_ELLIPSE_STEPS)
]
# Единичная окружность 64 сегментов для колец NoScope/FOV аима: раньше
# 64 cos/sin пересчитывались в каждом кадре для каждого кольца.
_CIRCLE_SEGMENTS_64 = 64
_CIRCLE_UNIT_64 = [
    (_m.cos(2.0 * _m.pi * k / _CIRCLE_SEGMENTS_64),
     _m.sin(2.0 * _m.pi * k / _CIRCLE_SEGMENTS_64))
    for k in range(_CIRCLE_SEGMENTS_64)
]

boneConnections = [
    ('neck', 'head'),
    ('neck', 'chest'),
    ('chest', 'pelvis'),
    ('chest', 'arm_upper_L'), ('arm_upper_L', 'arm_lower_L'), ('arm_lower_L', 'hand_L'),
    ('chest', 'arm_upper_R'), ('arm_upper_R', 'arm_lower_R'), ('arm_lower_R', 'hand_R'),
    ('pelvis', 'leg_upper_L'), ('leg_upper_L', 'leg_lower_L'), ('leg_lower_L', 'ankle_L'),
    ('pelvis', 'leg_upper_R'), ('leg_upper_R', 'leg_lower_R'), ('leg_lower_R', 'ankle_R'),
]

# Только кости, реально участвующие в отрисовке скелета: всё остальное из
# PLAYER_BONES (spine/lower_spine/clavicle_*) не распаковывается в словарь
# bones и не идёт дальше (фильтр в _read_bones_bulk). Само чтение памяти -
# единый сплошной блок 27*32 байт одной операцией ReadBytes (дешевле, чем
# читать по одной кости; неиспользуемые индексы сидят внутри блока между
# используемыми и их выкинуть из чтения физически нельзя).
_CONNECTED_BONES = {n for pair in boneConnections for n in pair}


def _head_from(eye_l, eye_r, neck, fallback):
    """Центр головы из костей - чистая математика, без чтений памяти."""
    if eye_l and eye_r and neck:
        mx = (eye_l.x + eye_r.x) / 2.0
        my = (eye_l.y + eye_r.y) / 2.0
        mz = (eye_l.z + eye_r.z) / 2.0
        vx = mx - neck.x
        vy = my - neck.y
        vz = mz - neck.z
        length = (vx * vx + vy * vy + vz * vz) ** 0.5
        if length > 0.01:
            return Vector3(mx - (vx / length) * 4.0,
                           my - (vy / length) * 4.0,
                           mz - (vz / length) * 4.0 + 3.0)
        if fallback:
            return fallback
        return Vector3(mx, my, mz + 5.0)
    if fallback:
        return fallback
    if neck:
        return neck
    return Vector3(0.0, 0.0, 0.0)


def _read_bones_bulk(processHandle, bone_matrix, want_bones=True):
    """Атомарный слепок костей: ОДНО чтение BONE_SPAN*32 байт вместо ~21
    ReadVec. Кость 0 (таз) возвращается третьим значением - крепление
    трейсеров, нужна даже при выключенном скелете.

    want_bones=False - словарь костей не распаковывается (нужны только
    голова и таз): 15 Vector3 + dict на цель на скан не создаются."""
    span = BONE_SPAN * BONE_STRIDE
    try:
        buf = memfuncs.ProcMemHandler.ReadBytes(processHandle, bone_matrix, span)
    except Exception:
        return None, None, None
    if not buf or len(buf) < span:
        return None, None, None

    def bone(i):
        x, y, z = struct.unpack_from('<3f', buf, i * BONE_STRIDE)
        return Vector3(x, y, z)

    eye_l = bone(BONE_EYE_L)
    eye_r = bone(BONE_EYE_R)
    neck = bone(BONE_NECK)
    fb = bone(BONE_HEAD_FALLBACK)
    head = _head_from(eye_l, eye_r, neck, fb)
    pelvis = bone(TRACER_BONE_INDEX)
    if not want_bones:
        return head, None, pelvis
    bones = {}
    for bname, bidx in PLAYER_BONES.items():
        if bname == "eye_L" or bname == "eye_R":
            continue
        if bname not in _CONNECTED_BONES:
            # неиспользуемые кости скелета (spine/lower_spine/clavicle_*)
            # не распаковываем - не идут в отрисовку и в кэш
            continue
        bones[bname] = bone(bidx)
    return head, bones, pelvis


def _filter_skeleton(bones, origin, head, shift=None):
    """Отсев мусорных костей (далеко от origin - разъехавшаяся анимация)
    + подмена head. >= 2 валидных костей, иначе None.
    bones/head могут быть сырыми (без сдвига сглаживания), origin - уже
    сдвинутым: тогда shift - тот самый сдвиг (сравниваем в одной системе)."""
    if not bones:
        return None
    if shift is not None:
        sx, sy, sz = shift.x, shift.y, shift.z
    else:
        sx = sy = sz = 0.0
    ox, oy, oz = origin.x, origin.y, origin.z
    filtered = {}
    for bname, wp in bones.items():
        if (abs(wp.x + sx - ox) > 200 or abs(wp.y + sy - oy) > 200
                or abs(wp.z + sz - oz) > 200):
            continue
        filtered[bname] = wp
    if len(filtered) >= 2:
        filtered["head"] = head
        return filtered
    return None


def _read_origin(processHandle, pawn, scene_node, o):
    """Позиция для отрисовки: интерполированная клиентом m_vecAbsOrigin
    (scene_node) - совпадает с моделью в кадре, а не с сырым тиком
    сервера. Фоллбэк на m_vOldOrigin (сырая серверная позиция) при
    нуле/сбое: энтити не мигает, отставание не растёт."""
    if scene_node and o.m_vecAbsOrigin:
        try:
            origin = memfuncs.ProcMemHandler.ReadVec(processHandle, scene_node + o.m_vecAbsOrigin)
            if origin is not None and not _vec3_zero(origin):
                return origin
        except Exception:
            pass
    try:
        origin = memfuncs.ProcMemHandler.ReadVec(processHandle, pawn + o.m_vOldOrigin)
        if origin is not None and not _vec3_zero(origin):
            return origin
    except Exception:
        pass
    return None


# Сглаживание рисуемой позиции.
#
# Факт (замер 2026-12-05, проба чтения памяти в матче): позиция врага в
# памяти (и m_vecAbsOrigin сцены, и m_vOldOrigin) обновляется ТИКАМИ
# сервера ~64 Гц (медиана интервала 15.3 мс) и обе величины совпадают
# до 0.00 юнита - интерполяции движка в памяти нет, её делает рендер.
# Оверлей же рисует 163 кадра/с, поэтому бокс/скелет двигались ступеньками
# по 15.6 мс («как будто 40 fps») и между тиками стояли на месте.
#
# Решение: держим для каждого pawn сглаженную позицию, которую тянем к
# свежему значению с постоянной SMOOTH_TAU, а на время между тиками
# дорисовываем её вперёд по оценённой скорости (lead). Скорость считается
# по самим положениям (без лишних чтений памяти) и затухает, когда цель
# остановилась, - иначе бокс уезжал бы вперёд у стоящего игрока.
# lead берётся из слайдера «Экстраполяция ESP (мс)», но ограничен
# SMOOTH_LEAD_MAX_MS: 60-80 мс давали перелёт в упоре (см. историю v6.5).
SMOOTH_TAU = 0.010          # сглаживание позиции, с (~1.6 кадра)
SMOOTH_LEAD_MAX_MS = 30     # потолок подтяжки вперёд
SMOOTH_SNAP_DIST = 120.0    # рывок больше - снап (телепорт/подмена pawn)
SMOOTH_IDLE_SEC = 0.5       # пауза дольше - снап (alt-tab, смерть)
SMOOTH_VEL_ALPHA = 0.35     # EMA скорости по обновлениям позиции
SMOOTH_VEL_DECAY = 0.020    # с; скорость гаснет, если тиков нет
_EXTRAPOLATE_MS = 0         # текущее значение слайдера (кадр)
_smooth_cache = {}          # pawn -> dict(px,py,pz,t, rx,ry,rz,rt, vx,vy,vz)


def _smooth_shift(pawn, origin, now):
    """Сдвиг (Vector3 или None) от сырой позиции к сглаженной.

    Применяется ко ВСЕМ точкам геометрии цели (origin/кости/голова/таз),
    чтобы бокс и скелет не разъезжались. None - рисовать как есть.
    """
    if not pawn:
        return None
    try:
        ox, oy, oz = float(origin.x), float(origin.y), float(origin.z)
    except Exception:
        return None
    if len(_smooth_cache) > 256:
        _smooth_cache.clear()
    st = _smooth_cache.get(pawn)
    if st is None:
        _smooth_cache[pawn] = {
            "px": ox, "py": oy, "pz": oz, "t": now,
            "rx": ox, "ry": oy, "rz": oz, "rt": now,
            "vx": 0.0, "vy": 0.0, "vz": 0.0,
        }
        return None
    dt = now - st["t"]
    if dt <= 0.0 or dt > SMOOTH_IDLE_SEC:
        st.update(px=ox, py=oy, pz=oz, t=now, rx=ox, ry=oy, rz=oz, rt=now,
                  vx=0.0, vy=0.0, vz=0.0)
        return None
    # Новое сырое значение = шаг тика: мгновенная скорость -> EMA.
    if (ox, oy, oz) != (st["rx"], st["ry"], st["rz"]):
        rdt = now - st["rt"]
        if rdt > 0.0005:
            a = SMOOTH_VEL_ALPHA
            st["vx"] += ((ox - st["rx"]) / rdt - st["vx"]) * a
            st["vy"] += ((oy - st["ry"]) / rdt - st["vy"]) * a
            st["vz"] += ((oz - st["rz"]) / rdt - st["vz"]) * a
        st["rx"], st["ry"], st["rz"] = ox, oy, oz
        st["rt"] = now
    else:
        # Позиция не менялась: между тиками скорость гасим, иначе подтяжка
        # утащила бы бокс вперёд у стоящей цели.
        quiet = now - st["rt"]
        if quiet > SMOOTH_VEL_DECAY:
            k = _m.exp(-dt / SMOOTH_VEL_DECAY)
            st["vx"] *= k
            st["vy"] *= k
            st["vz"] *= k
    lead = max(0, min(int(_EXTRAPOLATE_MS or 0), SMOOTH_LEAD_MAX_MS)) / 1000.0
    tx = ox + st["vx"] * lead
    ty = oy + st["vy"] * lead
    tz = oz + st["vz"] * lead
    dx, dy, dz = tx - st["px"], ty - st["py"], tz - st["pz"]
    if dx * dx + dy * dy + dz * dz > SMOOTH_SNAP_DIST * SMOOTH_SNAP_DIST:
        st["px"], st["py"], st["pz"] = tx, ty, tz
    else:
        alpha = 1.0 - _m.exp(-dt / SMOOTH_TAU)
        st["px"] += dx * alpha
        st["py"] += dy * alpha
        st["pz"] += dz * alpha
    st["t"] = now
    return Vector3(st["px"] - ox, st["py"] - oy, st["pz"] - oz)


# Панель диагностики оверлея. Включается и настраивается в GUI
# (вкладка «Оверлей») -> ключи OverlayDiag*. Показывает простым языком:
# сколько кадров даёт оверлей, сколько длится кадр, какой был худший кадр
# (рывки), сколько занял расчёт и сколько - ожидание композитора, плюс
# график плавности за последние секунды.
_diag_n = 0
_diag_t0 = 0.0
_diag_prev_ts = 0.0
_diag_max_period = 0.0
_diag_lines = []
_diag_upd_ms = 0.0
_diag_pres_ms = 0.0
_diag_sum_code = 0.0
_diag_sum_pres = 0.0
_diag_fps = 0.0
_diag_period = 0.0
_diag_worst = 0.0
_diag_code = 0.0
_diag_pres = 0.0
_diag_hist = []
_diag_hist_ts = 0.0
_diag_cfg = {
    "visible": False,
    "show_fps": True,
    "show_timings": True,
    "show_graph": True,
    "pos_x": 2,
    "pos_y": 33,
    "scale": 100,
    "graph_sec": 8,
    "bg_alpha": 92,
    "text_alpha": 100,
}


def _diag_read_cfg(Options):
    """Настройки панели из Options (вызывается раз в кадр, это просто dict).
    Скрытая панель (дефолт) читает только OverlayDiagVisible - остальные
    10 ключей пересобираются лишь когда панель реально показана."""
    global _diag_cfg
    try:
        if not bool(Options.get("OverlayDiagVisible", False)):
            if _diag_cfg.get("visible"):
                _diag_cfg["visible"] = False
            return
        _diag_cfg = {
            "visible": True,
            "show_fps": bool(Options.get("OverlayDiagShowFps", True)),
            "show_timings": bool(Options.get("OverlayDiagShowTimings", True)),
            "show_graph": bool(Options.get("OverlayDiagShowGraph", True)),
            "pos_x": int(Options.get("OverlayDiagPosX", 2) or 0),
            "pos_y": int(Options.get("OverlayDiagPosY", 33) or 0),
            "scale": int(Options.get("OverlayDiagScale", 100) or 100),
            "graph_sec": int(Options.get("OverlayDiagGraphSec", 8) or 8),
            "bg_alpha": int(Options.get("OverlayBgOpacity",
                                        Options.get("OverlayDiagBgOpacity", 92)) or 0),
            "text_alpha": int(Options.get("OverlayTextOpacity",
                                          Options.get("OverlayDiagTextOpacity", 100)) or 0),
        }
    except Exception:
        pass


def _draw_diag():
    global _diag_n, _diag_t0
    global _diag_sum_code, _diag_sum_pres, _diag_upd_ms, _diag_pres_ms
    global _diag_prev_ts, _diag_max_period, _diag_lines
    global _diag_fps, _diag_period, _diag_worst, _diag_code, _diag_pres
    global _diag_hist, _diag_hist_ts
    try:
        if not _diag_cfg.get("visible"):
            return
        now = time.perf_counter()

        # Средние за окно ~1 с: fps, период кадра, наш код, ожидание.
        if _diag_t0 <= 0.0:
            _diag_t0 = now
        _diag_sum_code += _diag_upd_ms
        _diag_sum_pres += _diag_pres_ms
        _diag_n += 1
        if _diag_prev_ts > 0.0:
            _p = now - _diag_prev_ts
            if 0.0 < _p < 1.0 and _p > _diag_max_period:
                _diag_max_period = _p
            # История для графика: мгновенный fps ~20 раз в секунду.
            if now - _diag_hist_ts >= 0.05:
                _diag_hist_ts = now
                _diag_hist.append(1.0 / max(0.0005, _p))
                _maxlen = max(60, int(_diag_cfg["graph_sec"]) * 20)
                if len(_diag_hist) > _maxlen:
                    del _diag_hist[:len(_diag_hist) - _maxlen]
        _diag_prev_ts = now

        span = now - _diag_t0
        if span >= 1.0:
            _n = max(1, _diag_n)
            _diag_fps = _diag_n / span
            _diag_period = 1000.0 * span / _n
            _diag_code = _diag_sum_code / _n
            _diag_pres = _diag_sum_pres / _n
            _diag_worst = 1000.0 * _diag_max_period
            lines = []
            if _diag_cfg.get("show_fps"):
                lines.append("Оверлей: %d кадров/с" % int(round(_diag_fps)))
            if _diag_cfg.get("show_timings"):
                lines.append("Кадр: %.1f мс · худший: %.1f мс"
                             % (_diag_period, _diag_worst))
                lines.append("Расчёт: %.1f мс · ожидание: %.1f мс"
                             % (_diag_code, _diag_pres))
            _diag_lines = lines
            _diag_sum_code = 0.0
            _diag_sum_pres = 0.0
            _diag_max_period = 0.0
            _diag_n = 0
            _diag_t0 = now

        if not _diag_lines and not _diag_cfg.get("show_graph"):
            return

        # Панель: фон + строки + график, позиция в % экрана как у остальных
        # накладываемых окон (таймер бомбы, наблюдатели, радар).
        scale = max(0.5, min(2.5, _diag_cfg.get("scale", 100) / 100.0))
        fs = max(10, int(round(15 * scale)))
        pad = max(4, int(round(8 * scale)))
        line_h = fs + 6
        graph_h = int(round(46 * scale)) if _diag_cfg.get("show_graph") else 0
        graph_title = "Плавность, кадров/с" if graph_h else ""
        text_w = 0
        for s in _diag_lines:
            text_w = max(text_w, int(len(s) * fs * 0.60))
        if graph_h:
            text_w = max(text_w, int(len(graph_title) * fs * 0.60))
        block_w = text_w + 2 * pad
        block_h = (len(_diag_lines) * line_h + graph_h
                   + (line_h if graph_h else 0) + 2 * pad)
        if block_w <= 0 or block_h <= 0:
            return
        try:
            from features import spectator as _spec
            x, y = _spec.panel_pos(
                globals.SCREEN_WIDTH, globals.SCREEN_HEIGHT,
                block_w, block_h, _diag_cfg.get("pos_x"),
                _diag_cfg.get("pos_y"), 12, 120)
        except Exception:
            x, y = 12, 120

        # Общий стиль панелей чита (как у наблюдателей/радара): фиолетовая
        # подложка #150B1A, рамка и акцентная полоса #965CFF.
        bg_a = max(0, min(100, _diag_cfg.get("bg_alpha", 55))) / 100.0
        txt_a = max(0, min(100, _diag_cfg.get("text_alpha", 100))) / 100.0
        bg = pme.fade_color(_col("#150B1A"), bg_a)
        border = pme.fade_color(_col("#965CFF"), min(1.0, bg_a + 0.15))
        accent = pme.fade_color(_col("#965CFF"), min(1.0, bg_a + 0.35))
        text_col = pme.fade_color(_col("#FFFFFF"), txt_a)
        sub_col = pme.fade_color(_col("#C9A8FF"), txt_a)
        line_col = pme.fade_color(_col("#965CFF"), txt_a)
        pme.draw_rectangle(x, y, block_w, block_h, color=bg)
        try:
            pme.draw_rectangle_lines(x, y, block_w, block_h, color=border,
                                     lineThick=1)
        except Exception:
            pme.draw_rectangle(x - 1, y - 1, block_w + 2, block_h + 2,
                               color=border)
            pme.draw_rectangle(x, y, block_w, block_h, color=bg)
        pme.draw_rectangle(x, y, 3, block_h, color=accent)

        ty = y + pad
        for s in _diag_lines:
            draw_panel_text(s, x + pad, ty, size=fs, color=text_col)
            ty += line_h

        if graph_h:
            draw_panel_text(graph_title, x + pad, ty,
                            size=max(10, fs - 2), color=sub_col)
            gy = ty + line_h
            gx, gw = x + pad, max(10, block_w - 2 * pad)
            pme.draw_rectangle(gx, gy, gw, graph_h,
                               color=pme.fade_color(_col("#0E0712"), bg_a))
            if len(_diag_hist) > 1:
                top = max(60.0, max(_diag_hist))
                n = len(_diag_hist)
                prev = None
                for i, v in enumerate(_diag_hist):
                    px = gx + int(gw * i / max(1, n - 1))
                    py = gy + graph_h - int(graph_h * min(v, top) / top)
                    if prev is not None:
                        pme.draw_line(prev[0], prev[1], px, py,
                                      color=line_col, thick=1.0)
                    prev = (px, py)
    except Exception:
        pass


def _shift_pt(pt, shift):
    if pt is None or shift is None:
        return pt
    return pt + shift


def _fresh_draw_data(processHandle, ent, o, want_bones):
    """Свежие origin/кости ПРЯМО в кадре рендера. origin читается КАЖДЫЙ
    кадр (одно дешёвое чтение, кэш ему только мешал бы), дорогие кости -
    по TTL-кэшу (рендер не чаще игры перечитывает анимацию). Сбой
    чтения -> None-поля: рисуем по снапшоту, энтити не мигает.
    want_bones=False - только origin (кости не рисуем).
    Возвращает (origin, head, bones, pelvis, shift): origin уже сдвинут,
    head/bones/pelvis - СЫРЫЕ (shift применяется при проекции, без копий
    dict/Vector3 на каждом кадре)."""
    now = time.monotonic()
    origin = _read_origin(processHandle, ent.pawn, ent.scene_node, o)
    if origin is None:
        return None, None, None, None, None
    raw_origin = origin
    # Сглаживание ступенек тика 64 Гц + подтяжка по скорости (lead).
    shift = _smooth_shift(ent.pawn, origin, now)
    origin = _shift_pt(origin, shift)
    if not want_bones or not ent.scene_node:
        return origin, None, None, None, None
    cached = _fresh_cache.get(ent.pawn)
    if cached is not None:
        c_origin, c_head, c_bones, c_pelvis, ts = cached
        if now - ts < FRESH_TTL_SEC:
            return origin, c_head, c_bones, c_pelvis, shift
    try:
        bm = memfuncs.ProcMemHandler.ReadPointer(
            processHandle, ent.scene_node + o.m_modelState + BONE_ARRAY_OFF)
        if not bm:
            return origin, None, None, None, None
        head, bones, pelvis = _read_bones_bulk(processHandle, bm)
        if len(_fresh_cache) > 128:
            _fresh_cache.clear()
        # Кэш храним СЫРЫМ (без сдвига): сдвиг зависит от текущей скорости
        # кадра, а не от момента чтения костей.
        _fresh_cache[ent.pawn] = (raw_origin, head, bones, pelvis, now)
        return origin, head, bones, pelvis, shift
    except Exception:
        return origin, None, None, None, None

_last_focus_check = 0.0
_last_focus_result = False
# Вид фокуса на момент последней проверки: "gui" | "cs2" | None.
# Нужен ESP_Update: при фокусе на окне настроек рисуется предпоказ.
_last_focus_kind = None
# Сколько подряд неудачных проверок фокуса нужно, чтобы погасить оверлей.
# 3 x 0.2 c = ~0.6 c: короткий блип фокуса переживаем (иначе ESP и радар
# "пропадают на полсекунды"), alt-tab всё равно гасит кадр.
_FOCUS_BLANK_STRIKES = 3
_focus_strikes = 0

# Счётчик чтений памяти в секунду (для замера оптимизаций).
_read_stat_ts = 0.0
_read_stat_prev = 0

# TTL-кэш позиции камеры/угла для блока радара. Игра обновляет их
# 64 раза в секунду (тик 15.6 мс), а оверлей рисует 240 FPS - читать
# эти данные каждый кадр = ~12 лишних чтений памяти на КАДР ради
# данных, которые меняются медленнее кадра. 4 мс - точнее тика игры,
# на глаз незаметно.
_LIVE_TTL = 0.04          # TTL кэша живого состояния (павн/зум/оружие)
_ns_live_cache = {"ts": 0.0, "lp": 0, "zoomed": False, "widx": None}

# 8 мс: позиция/угол взгляда читаются ~с частотой кадров (при 144 fps раз
# в 1-2 кадра). Было 50 мс (20 Гц) - стрелка и вращение карты на повороте
# мышки заметно "ступенились" (радар ощущался как 20-40 FPS), хотя рендер
# шёл на полной частоте.
_RADAR_POS_TTL = 0.008
_radar_pos_cache = {"ts": 0.0, "origin": None, "yaw": 0.0}

# Свежесть воркера бомбы: бомба умирает редко, а читать Manager-proxy каждый
# кадр (IPC) незачем - кэшируем проверку на 0.25 с при пороге 2 с.
_BOMB_FRESH_TTL = 0.25
_bomb_fresh_cache = {"ts": 0.0, "fresh": False}

# ===================== ESP-LAG-DBG START =====================
# ВРЕМЕННАЯ отладка лагов ESP. Влияет только на время (perf_counter) и на
# запись esp_lag.log (если задан NERON_LOG_DIR). Никакой логики не меняет.
# Удаление: `findstr /n ESP-LAG-DBG features\esp\core.py` и вырезать все
# строки с этой меткой (включая этот блок от START до END).
_ESP_DBG = {
    "window_start": 0.0, "frames": 0, "frame_sum": 0.0, "frame_max": 0.0,
    "sec_sum": {}, "sec_max": {},
    "scan_sum": 0.0, "scan_n": 0, "scan_max": 0.0,
    "gap_sum": 0.0, "gap_n": 0, "gap_max": 0.0,
    "age_sum": 0.0, "age_n": 0, "age_max": 0.0,
    "lock_sum": 0.0, "lock_max": 0.0,
}
_esp_dbg_snapshot_mono = 0.0     # ESP-LAG-DBG: когда снапшот опубликован
# Отладка выключена по умолчанию (perf_counter/dict-секции/лог каждый кадр
# стоили заметно на ровном месте). Включается переменной окружения.
_ESP_DBG_ON = os.environ.get("NERON_ESP_DBG", "").strip().lower() not in (
    "", "0", "false", "no", "off")


def _esp_dbg_t():
    if not _ESP_DBG_ON:
        return 0.0
    return time.perf_counter()   # ESP-LAG-DBG


def _esp_dbg_section(name, t_start):
    # ESP-LAG-DBG: накопить длительность секции кадра (мс)
    if not _ESP_DBG_ON:
        return
    try:
        ms = (time.perf_counter() - t_start) * 1000.0
    except Exception:
        return
    d = _ESP_DBG
    d["sec_sum"][name] = d["sec_sum"].get(name, 0.0) + ms
    if ms > d["sec_max"].get(name, 0.0):
        d["sec_max"][name] = ms


def _esp_dbg_after_lock(t_lock):
    # ESP-LAG-DBG: ожидание лока + возраст снапшота на начало кадра
    if not _ESP_DBG_ON:
        return
    try:
        now_pc = time.perf_counter()
        d = _ESP_DBG
        _lm = (now_pc - t_lock) * 1000.0
        d["lock_sum"] += _lm
        if _lm > d["lock_max"]:
            d["lock_max"] = _lm
        if _esp_dbg_snapshot_mono > 0.0:
            _am = (now_pc - _esp_dbg_snapshot_mono) * 1000.0
            d["age_sum"] += _am
            d["age_n"] += 1
            if _am > d["age_max"]:
                d["age_max"] = _am
    except Exception:
        pass


def _esp_dbg_scan(t_scan):
    # ESP-LAG-DBG: длительность скана и пауза между публикациями снапшота
    if not _ESP_DBG_ON:
        return
    try:
        now_pc = time.perf_counter()
        ms = (now_pc - t_scan) * 1000.0
        d = _ESP_DBG
        d["scan_sum"] += ms
        d["scan_n"] += 1
        if ms > d["scan_max"]:
            d["scan_max"] = ms
        if _esp_dbg_snapshot_mono > 0.0:
            gap_ms = (now_pc - _esp_dbg_snapshot_mono) * 1000.0
            d["gap_sum"] += gap_ms
            d["gap_n"] += 1
            if gap_ms > d["gap_max"]:
                d["gap_max"] = gap_ms
    except Exception:
        pass


def _esp_dbg_frame_end(t_frame0, t_end0):
    # ESP-LAG-DBG: конец кадра - секция end, итог кадра, сброс окна в лог
    if not _ESP_DBG_ON:
        return
    try:
        _esp_dbg_section("end", t_end0)
        _esp_dbg_frame((time.perf_counter() - t_frame0) * 1000.0)
        _esp_dbg_flush(time.time())
    except Exception:
        pass


def _esp_dbg_frame(ms):
    # ESP-LAG-DBG: накопить длительность кадра (мс)
    if not _ESP_DBG_ON:
        return
    d = _ESP_DBG
    d["frames"] += 1
    d["frame_sum"] += ms
    if ms > d["frame_max"]:
        d["frame_max"] = ms


def _esp_dbg_flush(now):
    # ESP-LAG-DBG: раз в 2 с сбросить окно замера в esp_lag.log
    if not _ESP_DBG_ON:
        return
    d = _ESP_DBG
    if d["window_start"] == 0.0:
        d["window_start"] = now
        return
    win = now - d["window_start"]
    if win < 2.0:
        return
    try:
        lp = globals.log_path("esp_lag.log")
    except Exception:
        lp = None
    if not lp and getattr(globals, "FILE_LOGS", False):
        # Файловые логи включены, но NERON_LOG_DIR не задан - для этой
        # отладки пишем файл рядом с проектом.
        try:
            lp = os.path.join(
                os.path.dirname(os.path.dirname(os.path.dirname(
                    os.path.abspath(__file__)))), "esp_lag.log")
        except Exception:
            lp = None
    if lp:
        try:
            n = max(1, d["frames"])
            names = ("static", "vis", "pre", "ents", "radar", "end")
            secs = " ".join(
                "%s=%.1f/%.1f" % (k, d["sec_sum"].get(k, 0.0) / n,
                                  d["sec_max"].get(k, 0.0)) for k in names)
            scans = d["scan_n"]
            line = (
                "t=%.1f fps=%.0f frame=%.1f/%.1f %s | "
                "scan=%.2f/%.2f n=%d gap=%.1f/%.1f | "
                "snap_age=%.1f/%.1f lock=%.3f/%.3f" % (
                    now, n / win, d["frame_sum"] / n, d["frame_max"], secs,
                    (d["scan_sum"] / scans if scans else 0.0), d["scan_max"],
                    scans,
                    (d["gap_sum"] / d["gap_n"] if d["gap_n"] else 0.0),
                    d["gap_max"],
                    (d["age_sum"] / d["age_n"] if d["age_n"] else 0.0),
                    d["age_max"],
                    d["lock_sum"] / n, d["lock_max"]))
            # ESP-LAG-DBG: разбивка отрисовки карты радара (подготовка отрезков
            # и сами draw_line). Удаляется вместе с остальной этой меткой.
            try:
                import features.radar as _rm
                (_sg_n, _cache, _py_s, _py_m, _dr_s, _dr_m, _rb, _fr,
                 _tex, _pc_s, _pc_m) = _rm._radar_dbg_take()
                _fr = max(1, _fr)
                line += (" | map segs=%d cache=%d py=%.2f/%.2f drw=%.2f/%.2f "
                         "reb=%d f=%d tex=%d pic=%.2f/%.2f" % (
                             _sg_n, _cache, _py_s / _fr, _py_m,
                             _dr_s / _fr, _dr_m, _rb, _fr, _tex,
                             _pc_s / _fr, _pc_m))
            except Exception:
                pass
            with open(lp, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass
    d["frames"] = 0
    d["frame_sum"] = 0.0
    d["frame_max"] = 0.0
    d["sec_sum"] = {}
    d["sec_max"] = {}
    d["scan_sum"] = 0.0
    d["scan_n"] = 0
    d["scan_max"] = 0.0
    d["gap_sum"] = 0.0
    d["gap_n"] = 0
    d["gap_max"] = 0.0
    d["age_sum"] = 0.0
    d["age_n"] = 0
    d["age_max"] = 0.0
    d["lock_sum"] = 0.0
    d["lock_max"] = 0.0
    d["window_start"] = now
# ====================== ESP-LAG-DBG END ======================


class _SkipRadarCalc(Exception):
    """Внутреннее: позиция радара посчитана недавно (TTL-кэш) - пересчёт
    пропускаем, память не трогаем."""

# Заголовок окна настроек чита (тот же, что ищет static._gui_is_visible).
_GUI_WINDOW_TITLE = "NERON"


def _neron_has_focus():
    """True, если фокус на CS2 ИЛИ на окне настроек чита (NERON).

    v8.5: второе условие добавлено, чтобы панели оверлея были ЖИВЫМИ при
    подстройке ползунков в GUI (окно оверлея topmost и клик-сквозное: оно
    рисуется поверх окна настроек и не мешает тянуть ползунки). Любое
    ДРУГОЕ приложение -> False, оверлей гасится пустым кадром (см.
    clear_overlay) - следов прошлого кадра на экране не остаётся.

    v8.7: результат проверки сохраняется ещё и по ВИДУ фокуса
    (_last_focus_kind: "gui"/"cs2"/None) - по нему ESP_Update выбирает
    живой рендер или предпоказ (см. render_preview).

    Порядок проверок важен: сначала окно настроек, потом CS2 ПО ЗАГОЛОВКУ
    (дёшево, без OpenProcess), и только потом по имени exe. Раньше exe
    проверялся первым, и если CS2 запущен с повышенными правами, то
    OpenProcess(PROCESS_VM_READ) из обычного процесса даёт Access Denied
    -> функция возвращала False -> оверлей ГАС при фокусе на CS2 (жалоба
    пользователя).

    v8.6 (жалоба "ESP и радар пропадают на полсекунды"): гашение теперь с
    задержкой. Одиночный промах проверки (Windows-уведомление, мгновенный
    переход фокуса, окно игры ещё без заголовка при загрузке карты) гасил
    ВЕСЬ оверлей - и боксы, и радар, потому что радар рисуется тем же кадром.
    Теперь оверлей гаснет только после _FOCUS_BLANK_STRIKES подряд неудачных
    проверок (~0.6 c): короткий блип переживаем, alt-tab по-прежнему гасит.
    """
    global _last_focus_check, _last_focus_result, _focus_strikes
    global _last_focus_kind
    now = time.monotonic()
    if now - _last_focus_check < 0.2:
        return _last_focus_result
    _last_focus_check = now
    kind = _focus_kind()
    _last_focus_kind = kind
    if kind:
        _focus_strikes = 0
        _last_focus_result = True
        return True
    _focus_strikes += 1
    if _focus_strikes < _FOCUS_BLANK_STRIKES:
        # Короткая потеря фокуса - не гасим кадр, держим последний результат.
        _last_focus_result = True
        return True
    _last_focus_result = False
    return False


def _focus_mode():
    """Текущий вид фокуса: "gui" | "cs2" | None (см. _neron_has_focus).

    None при потере фокуса, а также на коротком блипе (когда _neron_has_focus
    держит последний кадр, но вид фокуса уже неизвестен)."""
    if not _last_focus_result:
        return None
    return _last_focus_kind


def _focus_kind():
    """Кто в фокусе: "gui" (окно NERON), "cs2" или None. Без сглаживания.

    Разделение нужно предпоказу оверлея: при фокусе на окне настроек
    панели рисуются ПЛЕЙСХОЛДЕРАМИ (живой памяти может вообще не быть -
    игра закрыта), при фокусе на CS2 - живыми данными."""
    try:
        hwnd = win32gui.GetForegroundWindow()
        if not hwnd:
            return None
        # Окно настроек чита? Сверяем заголовок (как static._gui_is_visible).
        try:
            if (win32gui.GetWindowText(hwnd) or "").strip() == _GUI_WINDOW_TITLE:
                return "gui"
        except Exception:
            pass
        # CS2 по заголовку: работает всегда, даже если процесс CS2 запущен
        # с повышенными правами (OpenProcess тогда не даёт PROCESS_VM_READ).
        try:
            title = (win32gui.GetWindowText(hwnd) or "").lower()
        except Exception:
            title = ""
        if "counter-strike" in title:
            return "cs2"
        # Запасной путь - по имени exe.
        try:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            h = win32api.OpenProcess(win32con.PROCESS_QUERY_INFORMATION | win32con.PROCESS_VM_READ, False, pid)
            try:
                exe = win32process.GetModuleFileNameEx(h, 0)
                return "cs2" if os.path.basename(exe).lower() == "cs2.exe" else None
            finally:
                try:
                    win32api.CloseHandle(h)
                except Exception:
                    pass
        except Exception:
            return None
    except Exception:
        return None


def clear_overlay():
    """Погасить оверлей пустым ПРОЗРАЧНЫМ кадром.

    Нужно везде, где рисовать нельзя (нет процесса игры; фокус не на CS2 и
    не на настройках): окно оверлея topmost, и без предъявления нового
    кадра на экране остаётся последний отрисованный (артефакт поверх чужих
    окон). begin+end очищает буфер, как пустой кадр при выключенных фичах."""
    try:
        pme.begin_drawing()
        pme.end_drawing()
    except Exception:
        try:
            pme.end_drawing()
        except Exception:
            pass


# ==================== Предпоказ оверлея (окно настроек в фокусе) ============
# Имена-плейсхолдеры панели наблюдателей: показывают, как панель выглядит,
# когда в игре реально есть зрители. Живая память при предпоказе НЕ
# читается: игра может быть закрыта, а окно настроек - открыто.
PREVIEW_SPECTATORS = ("Kovak", "Rispy", "Shr1", "Ботинок")

# Демо-снимок панели голосований для предпоказа (структура — как у снимка
# воркера голосований: features/votes.py::render_vote_block).
# only_team=3 (CT), local_team=2 (T) - вражеское голосование: предпоказ
# должен выглядеть так же, как живая панель, которая теперь показывает
# только голосования противника (пункт 6, 13.12).
PREVIEW_VOTE = {
    "issue": 0,
    "counts": [3, 1, 0, 0, 0],
    "potential": 10,
    "only_team": 3,
    "yes_no": True,
    "local_team": 2,
    # Пункт 7: вопрос строится по номеру issue (0 = кик) из локализации -
    # видно, как панель выглядит с текстом, не дожидаясь живого голосования.
    "question": "Выгнать игрока …?",
    "question_key": "#SFUI_vote_kick_player_other",
}


def render_preview(Options):
    """Кадр-предпоказ оверлея при активном окне настроек (NERON).

    Рисуются те же статичные панели, что и в бою, но на плейсхолдерных
    данных: так настройки позиций/прозрачностей видно сразу, не запуская
    игру. Живой рендер (ESP, радар) не подменяется - при фокусе на CS2
    работает обычный путь ESP_Update.

    Фокус НЕ на GUI -> пустой кадр (clear_overlay): функция безопасна для
    вызова из main-лупа без проверок (игра закрыта/перезапускается).
    """
    _neron_has_focus()          # обновить вид фокуса (внутри кэш 0.2 c)
    if _focus_mode() != "gui":
        clear_overlay()
        return
    # Режим предпоказа выключен -> при фокусе на настройках кадр пустой.
    try:
        preview_on = bool(Options.get("EnableOverlayPreview", True))
    except Exception:
        preview_on = True
    if not preview_on:
        clear_overlay()
        return
    try:
        pme.begin_drawing()
    except Exception:
        return
    try:
        static_layer.render_spectators(pme, Options, None, preview=True)
    except Exception:
        pass
    try:
        static_layer.render_votes(pme, Options, None, preview=True)
    except Exception:
        pass
    try:
        static_layer.render_active_list(pme, Options, preview=True)
    except Exception:
        pass
    # Карточка бомбы: размер фиксирован (236x82), поэтому смена состояния
    # её не меняет. В предпоказе - "заложена" с таймером: самый
    # информативный вид (статус + прогресс-бар).
    try:
        if Options.get("EnableESPBombTimer", False):
            draw_bomb_status_card(
                planted=True,
                time_left=25.0,
                total_time=40.0,
                pos_x_pct=Options.get("BombTimerPosX", 2),
                pos_y_pct=Options.get("BombTimerPosY", 33),
                bg_opacity=Options.get("OverlayBgOpacity", 92),
                text_opacity=Options.get("OverlayTextOpacity", 100),
            )
    except Exception:
        pass
    try:
        pme.end_drawing()
    except Exception:
        pass


# ==================== Поток-ридер ====================
# Сканер строит снапшот валидности (кто жив/враг/дистанция) + адреса
# pawn/scene_node. Свежую геометрию перечитывает сам рендер-кадр
# (_fresh_draw_data) - скелеты не отстают от моделек. Проход сканера
# ускорен bulk-чтениями: массив контроллеров одним куском + кластеры
# полей (см. _scan_once).

_reader_state = {
    "proc": None,
    "client": 0,
    "offsets": None,      # объект Offsets целиком (нужен .offset и visibility)
    "opts": {},
    # Снапшот Runtime.smokes (координаты куполов дыма) для проверки
    # видимости. Обновляет ESP_Update (Manager-IPC раз в кадр), читает
    # поток сканера - без IPC в горячем цикле.
    "smokes": (),
}
_snapshot = []
_snap_lock = threading.Lock()
_reader_err_logged = 0
_name_cache = {}          # controller addr -> (name, read_ts)
_reader_thread = None


def _get_player_name(proc, controller, o):
    """Имя игрока с TTL-кэшем. '?' и пустые читаются заново каждые
    NAME_TTL_RETRY секунд, валидные держатся NAME_TTL_OK."""
    now = time.monotonic()
    entry = _name_cache.get(controller)
    if entry is not None:
        name, ts = entry
        ttl = NAME_TTL_OK if (name and name != "?") else NAME_TTL_RETRY
        if now - ts < ttl:
            return name
    try:
        addr = memfuncs.ProcMemHandler.ReadPointer(proc, controller + o.m_sSanitizedPlayerName)
        name = memfuncs.ProcMemHandler.ReadString(proc, addr, 64) if addr else "?"
    except Exception:
        name = "?"
    if not name or not name.strip():
        name = "?"
    if len(_name_cache) > 512:
        _name_cache.clear()
    _name_cache[controller] = (name, now)
    return name


# ==================== Оружие в руках (Weapon Icon) ====================
# Индекс активного оружия - по калиброванной композиции noscopedot:
#   pawn + m_pWeaponServices -> ws + m_hActiveWeapon -> entity по handle
#   (конвенция entity-листа) -> ent + m_AttributeManager(C_EconEntity)
#   + m_Item(C_AttributeContainer) + m_iItemDefinitionIndex
#   (C_EconItemView), uint16.
# Схема - единый источник noscopedot._get_schema(): те же (класс, поле)
# из дампа, никакого копипаста пар. Кэш по handle: индекс оружейной
# энтити постоянен, handle меняется только при смене оружия.
_wpn_idx_cache = {}    # weapon handle -> item definition index

# Item definition index -> имя. Игровые константы (не оффсеты, в дампах
# их нет по определению). Нет в таблице -> текст не рисуется.
WEAPON_NAMES = {
    1: "Deagle", 2: "Dualies", 3: "Five-Seven", 4: "Glock-18",
    7: "AK-47", 8: "AUG", 9: "AWP", 10: "FAMAS", 11: "G3SG1",
    13: "Galil AR", 14: "M249", 16: "M4A4", 17: "MAC-10", 19: "P90",
    23: "MP5-SD", 24: "UMP-45", 25: "XM1014", 26: "PP-Bizon",
    27: "MAG-7", 28: "Negev", 29: "Sawed-Off", 30: "Tec-9",
    32: "P2000", 33: "MP7", 34: "MP9", 35: "Nova", 36: "P250",
    38: "SCAR-20", 39: "SG 553", 40: "SSG 08", 42: "Knife", 59: "Knife",
    60: "M4A1-S", 61: "USP-S", 63: "CZ75-Auto", 64: "R8 Revolver",
    43: "Flash", 44: "HE", 45: "Smoke", 46: "Molotov", 47: "Decoy",
    48: "Incendiary", 49: "C4", 68: "Zeus",
}


def _weapon_display_name(idx):
    if idx in WEAPON_NAMES:
        return WEAPON_NAMES[idx]
    if 500 <= idx <= 560:
        return "Knife"   # скиновые ножи, item def range
    return None


# Item definition index -> имя иконки в кэше functions/gameicons.py:
# одноцветный SVG-силуэт из panorama/images/icons/equipment/<имя>.svg
# (как в киллфиде/HUD). Ключи совпадают с WEAPON_NAMES: индекс -> и текст,
# и иконка. Имя "p2000" - это hkp2000/CS2 P2000.
WEAPON_ICONS = {
    1: "deagle", 2: "elite", 3: "fiveseven",
    4: "glock", 7: "ak47", 8: "aug", 9: "awp",
    10: "famas", 11: "g3sg1", 13: "galilar",
    14: "m249", 16: "m4a1", 17: "mac10",
    19: "p90", 23: "mp5sd", 24: "ump45",
    25: "xm1014", 26: "bizon", 27: "mag7",
    28: "negev", 29: "sawedoff", 30: "tec9",
    32: "p2000", 33: "mp7", 34: "mp9",
    35: "nova", 36: "p250", 38: "scar20",
    39: "sg556", 40: "ssg08", 42: "knife",
    59: "knife", 60: "m4a1_silencer", 61: "usp_silencer",
    63: "cz75a", 64: "revolver", 43: "flashbang",
    44: "hegrenade", 45: "smokegrenade", 46: "molotov",
    47: "decoy", 48: "incgrenade", 49: "c4",
    68: "taser",
}

# Текст-фолбэк по имени иконки: пока кэш иконок ещё собирается (самый
# первый запуск, ~5 с), вместо пустого места рисуем прежнее название.
_WEAPON_ICON_TEXT = {icon: WEAPON_NAMES.get(idx, "Knife")
                     for idx, icon in WEAPON_ICONS.items()}


def _weapon_icon_name(idx):
    if idx in WEAPON_ICONS:
        return WEAPON_ICONS[idx]
    if 500 <= idx <= 560:
        return "knife"   # скиновые ножи, item def range
    return None


# Ёмкость магазина по item definition index (игровые константы, не
# оффсеты: в дампах их нет). Нужна для заполнения полосы патронов
# (clip / max_clip). Оружия без магазина (ножи, гранаты, C4) здесь нет -
# у них патроны не показываются.
AMMO_MAX_CLIP = {
    1: 7, 2: 30, 3: 20, 4: 20, 7: 30, 8: 30, 9: 5, 10: 25, 11: 20,
    13: 35, 14: 100, 16: 20, 17: 30, 19: 50, 23: 30, 24: 25, 25: 7,
    26: 64, 27: 5, 28: 150, 29: 7, 30: 18, 32: 13, 33: 30, 34: 30,
    35: 8, 36: 13, 38: 20, 39: 30, 40: 10, 60: 20, 61: 12, 63: 12,
    64: 8, 68: 1,
}

# Носитель бомбы: кэш pawn -> (has_c4, ts). Инвентарь меняется редко,
# перепроверяем раз в BOMB_CARRIER_TTL (подбор/дроп C4 подхватываются
# с задержкой <= TTL).
_bomb_carrier_cache = {}
BOMB_CARRIER_TTL = 0.25


def _handle_to_ent(proc, entity_list, handle):
    """Указатель сущности по handle (конвенция entity-листа CS2)."""
    if not handle:
        return 0
    index = handle & HANDLE_SER_MASK
    try:
        le = memfuncs.ProcMemHandler.ReadPointer(
            proc, entity_list + ENT_BUCKET_STEP * (index >> 9) + ENT_IDENTITY)
        if not le:
            return 0
        return memfuncs.ProcMemHandler.ReadPointer(
            proc, le + ENT_STRIDE * (index & HANDLE_IDX_MASK))
    except Exception:
        return 0


def _active_weapon_ent(proc, entity_list, pawn, sch):
    ws_off = sch.get("m_pWeaponServices", 0)
    aw_off = sch.get("m_hActiveWeapon", 0)
    if not (ws_off and aw_off):
        return 0
    try:
        ws = memfuncs.ProcMemHandler.ReadPointer(proc, pawn + ws_off)
        if not ws:
            return 0
        try:
            handle = int(memfuncs.ProcMemHandler.ReadUInt(proc, ws + aw_off))
        except Exception:
            handle = int(memfuncs.ProcMemHandler.ReadInt(proc, ws + aw_off)) & 0xFFFFFFFF
        return _handle_to_ent(proc, entity_list, handle) if handle else 0
    except Exception:
        return 0


def _read_active_ammo(proc, entity_list, pawn, o, sch, w_ent=None):
    """(clip, reserve) активного оружия.

    m_iClip1 - int32 в C_BasePlayerWeapon; m_pReserveAmmo - int32[2]
    (резерв основного/вторичного слота), берём первый элемент.
    Отрицательный/мусорный clip (ножи, гранаты) -> None: патронов нет.
    """
    clip_off = sch.get("m_iClip1", 0)
    res_off = sch.get("m_pReserveAmmo", 0)
    if not clip_off:
        return None
    if not w_ent:
        w_ent = _active_weapon_ent(proc, entity_list, pawn, sch)
    if not w_ent:
        return None
    try:
        clip = int(memfuncs.ProcMemHandler.ReadInt(proc, w_ent + clip_off))
        reserve = 0
        if res_off:
            reserve = int(memfuncs.ProcMemHandler.ReadInt(proc, w_ent + res_off))
    except Exception:
        return None
    if clip < 0 or clip > 999:
        return None
    if reserve < 0 or reserve > 9999:
        reserve = 0
    return (clip, reserve)


def _pawn_has_c4(proc, entity_list, pawn, o, sch, now):
    """Есть ли C4 (itemdef 49) в инвентаре павна (m_hMyWeapons).
    Кэш по pawn на BOMB_CARRIER_TTL: полный обход инвентаря не каждый скан."""
    c = _bomb_carrier_cache.get(pawn)
    if c is not None and (now - c[1]) < BOMB_CARRIER_TTL:
        return c[0]
    found = False
    ws_off = sch.get("m_pWeaponServices", 0)
    myw_off = sch.get("m_hMyWeapons", 0)
    am_off = sch.get("m_AttributeManager", 0)
    item_off = sch.get("m_Item", 0)
    idx_off = sch.get("m_iItemDefinitionIndex", 0)
    if ws_off and myw_off and am_off and item_off and idx_off:
        try:
            ws = memfuncs.ProcMemHandler.ReadPointer(proc, pawn + ws_off)
            if ws:
                base = ws + myw_off
                cnt = int(memfuncs.ProcMemHandler.ReadInt(proc, base))
                data = memfuncs.ProcMemHandler.ReadPointer(proc, base + 8)
                if 0 < cnt <= 64 and data:
                    raw = memfuncs.ProcMemHandler.ReadBytes(proc, data, cnt * 4)
                    if raw and len(raw) >= cnt * 4:
                        for k in range(0, cnt * 4, 4):
                            h = struct.unpack_from('<I', raw, k)[0]
                            if not h:
                                continue
                            we = _handle_to_ent(proc, entity_list, h)
                            if not we:
                                continue
                            idx = int(memfuncs.ProcMemHandler.ReadUShort(
                                proc, we + am_off + item_off + idx_off))
                            if idx == 49:
                                found = True
                                break
        except Exception:
            found = False
    if len(_bomb_carrier_cache) > 128:
        _bomb_carrier_cache.clear()
    _bomb_carrier_cache[pawn] = (found, now)
    return found


# ==================== C4 на земле / заложенная (иконка в мире) ====================
# Скан entity list по имени класса (как nosmoke/glow): у выпавшей C4
# владелец m_hOwnerEntity == 0, заложенная C4 - отдельная сущность
# planted_c4. Результат кэшируется на GROUND_C4_SCAN_TTL, скан идёт в
# потоке-ридере, рендер только читает кэш и проецирует точку.
GROUND_C4_SCAN_TTL = 0.20
GROUND_C4_MAX_INDEX = 2048
GROUND_C4_FALLBACK_INDEX = 1024
GROUND_C4_ICON_WORLD = 24.0
GROUND_C4_ICON_MIN_PX = 12.0
GROUND_C4_ICON_MAX_PX = 64.0
GROUND_C4_ICON_DEFAULT_PX = 24.0
_ground_c4_cache = {"ts": 0.0, "pos": None, "kind": ""}
# Кэш класса сущности по указателю: ent -> (ident_ptr, kind). Занятые слоты
# entity list каждый скан (0.2 с) заново читали identity ptr, designer name
# ptr и строку класса; класс сущности не меняется, пока тот же identity.
_c4_class_cache = {}


def _c4_kind_from_class(name):
    """'planted_c4' | 'weapon_c4' | '' по m_designerName сущности."""
    low = (name or "").strip().lower()
    if not low or "c4" not in low:
        return ""
    if "planted" in low:
        return "planted_c4"
    if "weapon" in low or low in ("c_c4", "c4"):
        return "weapon_c4"
    return ""


def _class_name_from_ident(proc, ident):
    """Имя класса сущности по уже прочитанному CEntityIdentity."""
    try:
        if not ident:
            return ""
        name_ptr = memfuncs.ProcMemHandler.ReadPointer(
            proc, ident + ENT_DESIGNER_NAME)
        if not name_ptr:
            return ""
        raw = memfuncs.ProcMemHandler.ReadString(proc, name_ptr, 32)
        if not raw or raw == "?":
            return ""
        return raw
    except Exception:
        return ""


def _read_entity_class_name(proc, ent):
    """Имя класса сущности через CEntityIdentity.m_designerName."""
    try:
        ident = memfuncs.ProcMemHandler.ReadPointer(proc, ent + ENT_IDENTITY)
        return _class_name_from_ident(proc, ident)
    except Exception:
        return ""


def _c4_ground_ent_pos(proc, ent, o):
    """Позиция сущности C4: C_BaseEntity.m_pGameSceneNode -> m_vecAbsOrigin."""
    try:
        scene = memfuncs.ProcMemHandler.ReadPointer(proc, ent + o.m_pGameSceneNode)
        if not scene:
            return None
        pos = memfuncs.ProcMemHandler.ReadVec(proc, scene + o.m_vecAbsOrigin)
        if pos is None or _vec3_zero(pos):
            return None
        return (float(pos.x), float(pos.y), float(pos.z))
    except Exception:
        return None


def _scan_ground_c4(proc, entity_list, o, now):
    """Обновить _ground_c4_cache (с TTL). Ищет planted_c4 / лежащую weapon_c4."""
    c = _ground_c4_cache
    if c["ts"] and (now - c["ts"]) < GROUND_C4_SCAN_TTL:
        return
    c["ts"] = now
    c["pos"] = None
    c["kind"] = ""
    if not entity_list:
        return
    scene_off = int(getattr(o, "m_pGameSceneNode", 0) or 0)
    abs_off = int(getattr(o, "m_vecAbsOrigin", 0) or 0)
    if not (scene_off and abs_off):
        return
    owner_off = 0
    try:
        owner_off = int(noscopedot._get_schema().get("m_hOwnerEntity", 0) or 0)
    except Exception:
        owner_off = 0
    hi_off = int(getattr(o, "dwGameEntitySystem_highestEntityIndex", 0) or 0)
    try:
        highest = int(memfuncs.ProcMemHandler.ReadInt(
            proc, entity_list + hi_off)) if hi_off else 0
    except Exception:
        highest = 0
    if highest < 64:
        highest = GROUND_C4_FALLBACK_INDEX
    max_idx = min(highest + 1, GROUND_C4_MAX_INDEX)
    le_cache = {}
    for i in range(1, max_idx):
        try:
            bucket = i >> 9
            le = le_cache.get(bucket, 0)
            if not le:
                le = memfuncs.ProcMemHandler.ReadPointer(
                    proc, entity_list + ENT_BUCKET_STEP * bucket + ENT_IDENTITY)
                le_cache[bucket] = le or 0
            if not le:
                continue
            ent = memfuncs.ProcMemHandler.ReadPointer(
                proc, le + ENT_STRIDE * (i & HANDLE_IDX_MASK))
            if not ent:
                continue
            ident = memfuncs.ProcMemHandler.ReadPointer(proc, ent + ENT_IDENTITY)
            if not ident:
                continue
            cached = _c4_class_cache.get(ent)
            if cached is not None and cached[0] == ident:
                kind = cached[1]
            else:
                kind = _c4_kind_from_class(_class_name_from_ident(proc, ident))
                if len(_c4_class_cache) > 2048:
                    _c4_class_cache.clear()
                _c4_class_cache[ent] = (ident, kind)
            if not kind:
                continue
            if kind == "weapon_c4" and owner_off:
                owner = int(memfuncs.ProcMemHandler.ReadInt(
                    proc, ent + owner_off))
                if owner not in (0, -1):
                    continue  # C4 в руках/инвентаре - не на земле
            pos = _c4_ground_ent_pos(proc, ent, o)
            if pos is None:
                continue
            c["pos"] = pos
            c["kind"] = kind
            if kind == "planted_c4":
                break  # заложенная приоритетнее выпавшей
        except Exception:
            continue


def _world_icon_px(view_matrix, pos, world=GROUND_C4_ICON_WORLD,
                   min_px=GROUND_C4_ICON_MIN_PX,
                   max_px=GROUND_C4_ICON_MAX_PX,
                   default_px=GROUND_C4_ICON_DEFAULT_PX):
    """Высота мировой иконки в px через экранную производную view matrix."""
    try:
        mat = view_matrix.matrix
        row = mat[1]
        up_len = _m.sqrt(float(row[0]) ** 2 + float(row[1]) ** 2
                         + float(row[2]) ** 2)
        w = (float(mat[3][0]) * float(pos[0])
             + float(mat[3][1]) * float(pos[1])
             + float(mat[3][2]) * float(pos[2])
             + float(mat[3][3]))
        sh = float(getattr(globals, "SCREEN_HEIGHT", 1080) or 1080)
        if (up_len > 1e-6 and w > 0.01
                and _m.isfinite(up_len) and _m.isfinite(w)):
            px = 0.5 * sh * up_len * float(world) / w
            if _m.isfinite(px):
                return max(float(min_px), min(float(max_px), px))
    except Exception:
        pass
    return float(default_px)


def _resolve_active_weapon(proc, entity_list, pawn, o, sch):
    """(m_iItemDefinitionIndex, w_ent) активного оружия павна.

    Один резолв weapon services -> handle -> entity на цель: раньше
    _read_active_weapon_idx и _read_active_ammo (через _active_weapon_ent)
    делали эту цепочку дважды. (None, 0) - ошибка/неполная схема.
    """
    ws_off = sch.get("m_pWeaponServices", 0)
    aw_off = sch.get("m_hActiveWeapon", 0)
    am_off = sch.get("m_AttributeManager", 0)
    item_off = sch.get("m_Item", 0)
    idx_off = sch.get("m_iItemDefinitionIndex", 0)
    if not (ws_off and aw_off and am_off and item_off and idx_off):
        return None, 0
    try:
        ws = memfuncs.ProcMemHandler.ReadPointer(proc, pawn + ws_off)
        if not ws:
            return None, 0
        try:
            handle = int(memfuncs.ProcMemHandler.ReadUInt(proc, ws + aw_off))
        except Exception:
            handle = int(memfuncs.ProcMemHandler.ReadInt(proc, ws + aw_off)) & 0xFFFFFFFF
        if not handle:
            return None, 0
        index = handle & HANDLE_SER_MASK
        # Кэш по handle: индекс оружия постоянен, НО handle в CS2
        # ПЕРЕИСПОЛЬЗУЕТСЯ - после смены оружия в слоте может быть другая
        # сущность. Поэтому в кэше лежит ещё и указатель на сущность, и он
        # сверяется перед выдачей (1 чтение). Без этой сверки кэш отдаёт
        # индекс ПРЕДЫДУЩЕГО оружия (гейт "снайпер в руках" врал, ESP
        # показывал чужое оружие).
        cached = _wpn_idx_cache.get(handle)
        if cached is not None:
            ent_c, idx_c = cached
            try:
                le_c = memfuncs.ProcMemHandler.ReadPointer(
                    proc, entity_list + ENT_BUCKET_STEP * (index >> 9) + ENT_IDENTITY)
                ent_now = memfuncs.ProcMemHandler.ReadPointer(
                    proc, le_c + ENT_STRIDE * (index & HANDLE_IDX_MASK)) if le_c else 0
            except Exception:
                ent_now = 0
            if ent_now and ent_now == ent_c:
                return idx_c, ent_c
            _wpn_idx_cache.pop(handle, None)
        le = memfuncs.ProcMemHandler.ReadPointer(
            proc, entity_list + ENT_BUCKET_STEP * (index >> 9) + ENT_IDENTITY)
        if not le:
            return None, 0
        ent = memfuncs.ProcMemHandler.ReadPointer(
            proc, le + ENT_STRIDE * (index & HANDLE_IDX_MASK))
        if not ent:
            return None, 0
        idx = int(memfuncs.ProcMemHandler.ReadUShort(proc, ent + am_off + item_off + idx_off))
        if len(_wpn_idx_cache) > 512:
            _wpn_idx_cache.clear()
        _wpn_idx_cache[handle] = (ent, idx)
        return idx, ent
    except Exception:
        return None, 0


def _read_active_weapon_idx(proc, entity_list, pawn, o, sch):
    """Индекс активного оружия павна. Ошибка чтения / неполная схема -
    None (текст просто не рисуется)."""
    return _resolve_active_weapon(proc, entity_list, pawn, o, sch)[0]


def _apply_visibility(proc, ents, local_eye, local_fwd, smokes, want_bones,
                      only_enemies=False):
    """Второй проход: видимость целей + видимость костей.

    Ближайший к прицелу враг получает полный расчёт по костям, остальные
    в передней полусфере - упрощённый (5 точек). За пределами
    ±VIEW_SKIP_DEG лучи не пускаются: цель гарантированно за кадром.
    Дым учитывается всегда (get_visibility), hold его не перекрывает.

    only_enemies=True (командный фильтр ESP): тиммейты в снапшоте нужны
    только радару, лучи BVH на них не тратятся - visible=False, bone_vis=None."""
    if not ents:
        return ents

    if local_eye is None:
        # Глаза не прочитались - не гасим ESP (fail-open).
        return [e._replace(visible=True, bone_vis=None) for e in ents]

    # Угол до головы каждой цели. Ближайший к прицелу (минимальный угол)
    # получает полный расчёт - он важнее всего для игрока.
    scored = [angle_to_point(local_eye, local_fwd, ent.head) if local_fwd else None
              for ent in ents]
    nearest = -1
    best = None
    # Приоритет врагам: тиммейт у прицела не должен забирать полный расчёт.
    candidates = [i for i, e in enumerate(ents) if e.is_enemy]
    if not candidates:
        candidates = list(range(len(ents)))
    for i in candidates:
        a = scored[i]
        if a is None or a > VIEW_SKIP_DEG:
            continue
        if best is None or a < best:
            best, nearest = a, i

    result = []
    now = time.time()
    # Один пакет лучей BVH на все непокрытые кэшем цели (нативный трассировщик).
    batch_items = []
    batch_pos = []   # индекс в batch_items для каждой цели, -1 зона, -2 тиммейт
    for i, ent in enumerate(ents):
        a = scored[i]
        if a is not None and a > VIEW_SKIP_DEG:
            batch_pos.append(-1)
            continue
        if only_enemies and not ent.is_enemy:
            batch_pos.append(-2)
            continue
        tier = "full" if (i == nearest and want_bones) else "simple"
        batch_pos.append(len(batch_items))
        batch_items.append((ent.pawn, ent.bones, ent.head, ent.pelvis, tier))
    try:
        # Зона ±VIEW_SKIP_DEG уже проверена выше (scored): forward не передаём,
        # чтобы get_visibility_batch не считал angle_to_point повторно.
        batch_res = get_visibility_batch(
            local_eye, batch_items, smokes=smokes, forward=None, now=now)
    except Exception:
        batch_res = [(True, None)] * len(batch_items)
    for i, ent in enumerate(ents):
        a = scored[i]
        if a is not None and a > VIEW_SKIP_DEG:
            # Вне ±90°: ничего не считаем. Кости - базовым цветом.
            result.append(ent._replace(visible=False, bone_vis=None))
            continue
        if batch_pos[i] == -2:
            # Тиммейт под командным фильтром ESP: лучи не тратились.
            result.append(ent._replace(visible=False, bone_vis=None))
            continue
        try:
            vis, bvis = batch_res[batch_pos[i]]
        except Exception:
            vis, bvis = True, None
        if vis:
            try:
                touch_visible_hold(ent.pawn)
            except Exception:
                pass
        else:
            # Дым всегда побеждает: hold не должен возвращать «видно»
            # цели, которая за смоком.
            if smoke_blocks(local_eye, ent.head, smokes, now=now):
                vis = False
                bvis = {k: False for k in ent.bones} if ent.bones else None
            else:
                try:
                    vis = visible_hold_active(ent.pawn)
                except Exception:
                    vis = False
        result.append(ent._replace(visible=bool(vis), bone_vis=bvis))
    return result


def _scan_once(st):
    proc = st["proc"]
    client = st["client"]
    offsets_obj = st["offsets"]
    opts = st["opts"]
    if offsets_obj is None:
        return None
    o = offsets_obj.offset

    opt_team_check = bool(opts.get("EnableESPTeamCheck", False))
    opt_skeleton = bool(opts.get("EnableESPSkeletonRendering", False))
    opt_name = bool(opts.get("EnableESPNameText", False))
    opt_visible = bool(opts.get("ESP_VisibleCheckBox", False))
    opt_weapon = bool(opts.get("EnableESPWeaponText", False))
    opt_armor = bool(opts.get("EnableESPArmorText", False)
                     or opts.get("EnableESPArmorBarRendering", False))
    opt_ammo = bool(opts.get("EnableESPAmmoText", False)
                    or opts.get("EnableESPAmmoBarRendering", False))
    opt_bomb = bool(opts.get("EnableESPBombCarrier", False))
    opt_scoped = bool(opts.get("EnableESPScoped", False))
    opt_ground = bool(opts.get("EnableESPBombGround", False))

    # Снапшот нужен не только ESP: радар (EnableRadar) читает те же позиции
    # из _snapshot. Если отключены все подопции ESP, но включён радар -
    # сканер всё равно должен попапулировать снапшот (иначе на радаре нет
    # ни врагов, ни тиммейтов - исторический баг: окно есть, внутри пусто.
    # ESP должен сканироваться независимо от радара: мастер-чебокс EnableESP
    # достаточно для запуска скана (подопции - только то, что рисуется).
    radar_render = bool(opts.get("EnableRadar", False))
    if not bool(opts.get("EnableESP", True)) and not radar_render:
        return []

    # Видимость нужна только ESP: радар её не использует (цвета - командные/
    # игровые). opt_visible не зависит от подопций ESP: галочка
    # ESP_VisibleCheckBox должна работать даже если в ESP включено только
    # отображение видимости (без боков/скелета). Иначе при выключенном радаре
    # и без подопций ESP visible=False у всех целей - «ESP не работает».
    # Радар сам поднимает BVH через set_needed(True, owner="radar").
    # Дым учитывается всегда (см. visibility.get_visibility): при NoSmoke
    # дым визуально убран, но физически цель за ним не видна.

    # Проверке видимости нужна геометрия карты (BVH): без неё луч не отсекает
    # цели за стенами и все считаются видимыми (fail-open). Заявка по
    # владельцу - радар не должен её гасить, когда картинка карты уже в кэше.
    try:
        from features.bvh.map_loader import LOADER as _LD
        _LD.set_needed(opt_visible, owner="esp")
    except Exception:
        pass

    # Локальные данные:
    #   нет павна (меню/лобби/загрузка) или исключение -> [] - гасим ESP.
    #   Нулевой origin - НЕ сбой: мёртвый/спектирующий павн отдаёт (0,0,0),
    #   скан обязан продолжаться (живые враги видны, умершие исчезают).
    #   Отсечка MIN_TARGET_DIST при нулевом origin самонейтрализуется:
    #   мировые координаты далеки от нуля, dist заведомо > порога.
    #   (История: гейт нулей из v5.7 замораживал снапшот призраками,
    #   затем [] глушил ESP после смерти - оба регресса отсюда.)
    try:
        local_pawn = memfuncs.ProcMemHandler.ReadPointer(proc, client + o.dwLocalPlayerPawn)
        if not local_pawn:
            return []
        local_controller = memfuncs.ProcMemHandler.ReadPointer(proc, client + o.dwLocalPlayerController)
        local_team = memfuncs.ProcMemHandler.ReadInt(proc, local_pawn + o.m_iTeamNum)
        # Та же интерполированная позиция, что у врагов (scene_node
        # m_vecAbsOrigin), фоллбэк - сырой m_vOldOrigin. m_vOldOrigin у
        # локального игрока отстаёт от камеры на тик, и глаз для проверки
        # видимости оказывался на несколько юнитов позади реального.
        local_scene = 0
        try:
            local_scene = memfuncs.ProcMemHandler.ReadPointer(
                proc, local_pawn + o.m_pGameSceneNode)
        except Exception:
            local_scene = 0
        local_origin = _read_origin(proc, local_pawn, local_scene, o)
        if local_origin is None:
            local_origin = memfuncs.ProcMemHandler.ReadVec(
                proc, local_pawn + o.m_vOldOrigin)
        entity_list = memfuncs.ProcMemHandler.ReadPointer(proc, client + o.dwEntityList)
        o_eye = int(getattr(o, "m_angEyeAngles", 0) or 0)
    except Exception:
        return []
    if not entity_list:
        return []

    # Глаз локального игрока для проверки видимости. Основной источник -
    # позиция КАМЕРЫ из world-to-screen матрицы: она верна и в жизни, и
    # после смерти/в спектейте. После смерти локальный павн остаётся
    # трупом в точке смерти, а камера уезжает к наблюдаемому игроку:
    # старый путь (павн + m_vecViewOffset) трассировал лучи из ТРУПА, и
    # видимые на экране враги помечались невидимыми (белыми).
    local_eye = None
    local_fwd = None
    if opt_visible:
        try:
            _vm = memfuncs.ProcMemHandler.ReadMatrix(
                proc, client + o.dwViewMatrix)
            _cam = None
            if _vm is not None and getattr(_vm, "matrix", None):
                _cam = calculations.camera_from_view_matrix(_vm.matrix)
            if _cam is not None:
                _cp = _cam[0]
                _cx, _cy, _cz = float(_cp.x), float(_cp.y), float(_cp.z)
                if (_m.isfinite(_cx) and _m.isfinite(_cy) and _m.isfinite(_cz)
                        and abs(_cx) < 32768.0 and abs(_cy) < 32768.0
                        and abs(_cz) < 32768.0):
                    local_eye = Vector3(_cx, _cy, _cz)
                    # forward камеры - для зонального гейта ±90° (см.
                    # visibility.angle_to_point).
                    _f = _cam[1]
                    if _f and all(_m.isfinite(float(v)) for v in _f):
                        local_fwd = (float(_f[0]), float(_f[1]), float(_f[2]))
        except Exception:
            local_eye = None
            local_fwd = None
        if local_eye is None:
            try:
                _lv = memfuncs.ProcMemHandler.ReadVec(proc, local_pawn + o.m_vecViewOffset)
                # ReadVec при сбое RPM отдаёт (0,0,0), а не исключение. Без
                # проверки глаз оказывался на УРОВНЕ НОГ: луч в голову врага
                # начинался ниже укрытий/ступеней и давал ложные "невидим".
                _l2 = _lv.x * _lv.x + _lv.y * _lv.y + _lv.z * _lv.z
                if not (1.0 <= _l2 <= 10000.0):
                    _lv = Vector3(0.0, 0.0, 64.0)
                local_eye = Vector3(local_origin.x + _lv.x,
                                    local_origin.y + _lv.y,
                                    local_origin.z + _lv.z)
            except Exception:
                local_eye = None

    # Углы взгляда движка (dwViewAngles) больше не нужны: решение о
    # видимости принимает серверная маска + геометрия карты, а не конус
    # обзора (конус шире экрана и давал ложное «видим» у краёв).

    # ---- Кластеры: одно bulk-чтение вместо чтения на каждое поле ----
    # Окно считается из реальных оффсетов датаclass-а, ноль хардкода.
    # Разброс > CLUSTER_MAX_SPREAD или поле недоступно - индивидуальные
    # чтения (старый путь).
    try:
        pawn_lo = min(int(o.m_iHealth), int(o.m_lifeState), int(o.m_pGameSceneNode))
        pawn_hi = max(int(o.m_iHealth), int(o.m_lifeState), int(o.m_pGameSceneNode)) + 8
        pawn_cluster_ok = (pawn_hi - pawn_lo) <= CLUSTER_MAX_SPREAD
        _off_health = int(o.m_iHealth) - pawn_lo
        _off_life = int(o.m_lifeState) - pawn_lo
        _off_gsn = int(o.m_pGameSceneNode) - pawn_lo
    except Exception:
        pawn_cluster_ok = False
        pawn_lo = pawn_hi = 0
        _off_health = _off_life = _off_gsn = 0

    try:
        ctrl_lo = min(int(o.m_hPlayerPawn), int(o.m_iTeamNum))
        ctrl_hi = max(int(o.m_hPlayerPawn), int(o.m_iTeamNum)) + 4
        ctrl_cluster_ok = (ctrl_hi - ctrl_lo) <= CLUSTER_MAX_SPREAD
        _off_hpawn = int(o.m_hPlayerPawn) - ctrl_lo
        _off_team = int(o.m_iTeamNum) - ctrl_lo
    except Exception:
        ctrl_cluster_ok = False
        ctrl_lo = ctrl_hi = 0
        _off_hpawn = _off_team = 0

    # ---- Bulk-подготовка прохода ----
    # Контроллеры слотов 0..63 живут в бакете 0 (i >> 9 == 0 для i < 64):
    # list_entry - 1 чтение за проход вместо 64, массив указателей
    # контроллеров - одним куском 64*112 байт. Сбой/короткое чтение -
    # fallback на поштучные (старый путь).
    list_entry = 0
    ctrl_buf = None
    try:
        list_entry = memfuncs.ProcMemHandler.ReadPointer(proc, entity_list + ENT_IDENTITY)
        if list_entry:
            ctrl_buf = memfuncs.ProcMemHandler.ReadBytes(proc, list_entry, ENT_STRIDE * 64)
            if not ctrl_buf or len(ctrl_buf) < ENT_STRIDE * 64:
                ctrl_buf = None
    except Exception:
        ctrl_buf = None

    # Схема оружия/бомбы одна на проход (раньше noscopedot._get_schema()
    # звалась на каждую сущность внутри цикла).
    sch = noscopedot._get_schema() if (opt_weapon or opt_ammo or opt_bomb) else None

    _now_scan = time.monotonic()

    out = []
    _le2_cache = {}   # бакет -> list_entry павнов, кэш на проход
    # Расширяем скан: до 128 (без фанатизма) + есть bulk 0-63
    # Если bulk-буфер контроллеров прочитан - контроллеры игроков лежат в
    # слотах 0..63 (дальше - пропсы/оружие), и слоты 64..127 можно не
    # обходить: иначе на каждый слот идёт поштучное чтение контроллера
    # (64 лишних чтения за скан, скан идёт десятки раз в секунду).
    scan_max = 64 if ctrl_buf is not None else 128
    for i in range(1, scan_max):
        try:
            # Контроллер: из bulk-массива прохода или поштучно (fallback)
            if ctrl_buf is not None:
                controller = struct.unpack_from('<Q', ctrl_buf, i * ENT_STRIDE)[0]
            else:
                if not list_entry:
                    list_entry = memfuncs.ProcMemHandler.ReadPointer(
                        proc, entity_list + ENT_IDENTITY)
                    if not list_entry:
                        continue
                controller = memfuncs.ProcMemHandler.ReadPointer(
                    proc, list_entry + ENT_STRIDE * i)
            if not controller or controller == local_controller:
                continue

            # pawn_handle + team: кластер одним чтением (с кэшем по
            # указателю контроллера - поля меняются редко).
            _cc = _ctrl_field_cache.get(controller)
            if _cc is not None and (_now_scan - _cc[2]) < CTRL_FIELD_TTL:
                pawn_handle, team = _cc[0], _cc[1]
            else:
                if ctrl_cluster_ok:
                    try:
                        cbuf = memfuncs.ProcMemHandler.ReadBytes(proc, controller + ctrl_lo, ctrl_hi - ctrl_lo)
                        pawn_handle = struct.unpack_from('<I', cbuf, _off_hpawn)[0]
                        team = struct.unpack_from('<i', cbuf, _off_team)[0]
                    except Exception:
                        pawn_handle = memfuncs.ProcMemHandler.ReadInt(proc, controller + o.m_hPlayerPawn)
                        team = memfuncs.ProcMemHandler.ReadInt(proc, controller + o.m_iTeamNum)
                else:
                    pawn_handle = memfuncs.ProcMemHandler.ReadInt(proc, controller + o.m_hPlayerPawn)
                    team = memfuncs.ProcMemHandler.ReadInt(proc, controller + o.m_iTeamNum)
                if len(_ctrl_field_cache) > 256:
                    _ctrl_field_cache.clear()
                _ctrl_field_cache[controller] = (pawn_handle, team, _now_scan)
            if not pawn_handle:
                continue

            # Павн по handle: list_entry бакета кэшируется на проход
            pidx = pawn_handle & HANDLE_SER_MASK
            bucket = pidx >> 9
            le2 = _le2_cache.get(bucket, 0)
            if not le2:
                le2 = memfuncs.ProcMemHandler.ReadPointer(
                    proc, entity_list + ENT_BUCKET_STEP * bucket + ENT_IDENTITY)
                _le2_cache[bucket] = le2 or 0
            if not le2:
                continue
            pawn = memfuncs.ProcMemHandler.ReadPointer(
                proc, le2 + ENT_STRIDE * (pidx & HANDLE_IDX_MASK))
            if not pawn or pawn == local_pawn:
                continue

            # health / lifeState / sceneNode: кластер одним чтением
            if pawn_cluster_ok:
                try:
                    pbuf = memfuncs.ProcMemHandler.ReadBytes(proc, pawn + pawn_lo, pawn_hi - pawn_lo)
                    health = struct.unpack_from('<i', pbuf, _off_health)[0]
                    life_state = struct.unpack_from('<i', pbuf, _off_life)[0]
                    scene_node = struct.unpack_from('<Q', pbuf, _off_gsn)[0]
                except Exception:
                    health = memfuncs.ProcMemHandler.ReadInt(proc, pawn + o.m_iHealth)
                    life_state = memfuncs.ProcMemHandler.ReadInt(proc, pawn + o.m_lifeState)
                    scene_node = memfuncs.ProcMemHandler.ReadPointer(proc, pawn + o.m_pGameSceneNode)
            else:
                health = memfuncs.ProcMemHandler.ReadInt(proc, pawn + o.m_iHealth)
                life_state = memfuncs.ProcMemHandler.ReadInt(proc, pawn + o.m_lifeState)
                scene_node = memfuncs.ProcMemHandler.ReadPointer(proc, pawn + o.m_pGameSceneNode)

            if health <= 0:
                continue
            if life_state != LIFESTATE_ALIVE:
                continue
            # Тиммейты: в снапшот они попадают, когда включён радар (ему
            # нужны свои точки). ESP отфильтрует их сам в рендер-цикле
            # (см. ESP_Update: opt_team_check -> skip не-enemy).
            if opt_team_check and team == local_team and not radar_render:
                continue
            if not scene_node:
                continue

            bone_matrix = memfuncs.ProcMemHandler.ReadPointer(
                proc, scene_node + o.m_modelState + BONE_ARRAY_OFF)
            if not bone_matrix:
                continue

            origin = _read_origin(proc, pawn, scene_node, o)
            if origin is None:
                continue

            dist = calculations.distance_vec3(origin, local_origin)
            if dist < MIN_TARGET_DIST:
                continue

            # Bulk-кости: и head, и скелет, и кость-крепление трейсера - одним чтением.
            # Словарь костей распаковывается только для скелета (want_bones):
            # при выключенном скелете нужны лишь голова и таз.
            head, bones, pelvis = _read_bones_bulk(proc, bone_matrix, opt_skeleton)
            if head is None or _vec3_zero(head):
                continue
            if opt_skeleton:
                bones = _filter_skeleton(bones, origin, head)
            else:
                bones = None

            name = _get_player_name(proc, controller, o) if opt_name else None

            # Активное оружие: только когда иконка/патроны/бомба включены.
            # В поле weapon лежит имя иконки (ak47, hegrenade...) из gameicons.
            weapon = None
            armor = 0
            ammo_clip = -1
            ammo_max = 0
            ammo_reserve = 0
            has_bomb = False
            widx = None
            w_ent = 0
            if opt_weapon or opt_ammo:
                widx, w_ent = _resolve_active_weapon(proc, entity_list, pawn, o, sch)
                if opt_weapon and widx is not None:
                    weapon = _weapon_icon_name(widx)
            if opt_armor:
                try:
                    _av = int(getattr(o, "m_ArmorValue", 0) or 0)
                    if _av:
                        armor = int(memfuncs.ProcMemHandler.ReadInt(proc, pawn + _av))
                except Exception:
                    armor = 0
                if armor < 0:
                    armor = 0
                elif armor > 100:
                    armor = 100
            if opt_ammo:
                try:
                    _am = _read_active_ammo(proc, entity_list, pawn, o, sch, w_ent)
                except Exception:
                    _am = None
                if _am is not None:
                    ammo_clip, ammo_reserve = _am
                    ammo_max = int(AMMO_MAX_CLIP.get(widx, 0) or 0) if widx is not None else 0
                    if ammo_max <= 0:
                        ammo_max = max(ammo_clip, 1)
            if opt_bomb:
                try:
                    has_bomb = _pawn_has_c4(proc, entity_list, pawn, o, sch, _now_scan)
                except Exception:
                    has_bomb = False
            is_scoped = False
            if opt_scoped:
                try:
                    _sc_off = int(getattr(o, "m_bIsScoped", 0) or 0)
                    if _sc_off:
                        is_scoped = bool(memfuncs.ProcMemHandler.ReadBool(
                            proc, pawn + _sc_off))
                except Exception:
                    is_scoped = False

            # Видимость считается ВТОРЫМ проходом после сбора всех целей:
            # для тиров нужен «ближайший к прицелу» (см. _apply_visibility).
            visible = False
            # Углы взгляда игрока (yaw) - для стрелки направления на радаре.
            # Нужны только когда радар включён (ESP их не использует).
            _yaw = 0.0
            if radar_render and o_eye:
                try:
                    _yaw = memfuncs.ProcMemHandler.ReadFloat(
                        proc, pawn + o_eye + 4)
                except Exception:
                    _yaw = 0.0
            # Цвет игрока в игре (палитра из 5 цветов). Читается только когда
            # нужен радару (там им красятся игроки) и кэшируется на секунду.
            _pcolor = -1
            if radar_render and _playercolor is not None:
                try:
                    _pcolor = _playercolor.read_index(proc, entity_list, pawn, o)
                    if _pcolor is None:
                        _pcolor = -1
                except Exception:
                    _pcolor = -1
            out.append(CachedEntity(
                team=team,
                is_enemy=(team != local_team),
                health=health,
                origin=origin,
                head=head,
                bones=bones,
                pelvis=pelvis,
                name=name,
                visible=visible,
                dist=dist,
                weapon=weapon,
                pawn=pawn,
                scene_node=scene_node,
                yaw=_yaw,
                pcolor=_pcolor,
                armor=armor,
                ammo_clip=ammo_clip,
                ammo_max=ammo_max,
                ammo_reserve=ammo_reserve,
                has_bomb=has_bomb,
                is_scoped=is_scoped,
            ))
        except Exception:
            continue

    # Видимость - вторым проходом: нужен «ближайший к прицелу» для тиров.
    # opt_visible (= ESP_VisibleCheckBox) Enough для расчёта: окраска
    # невидимых в белый — отдельная опция opt_visible_box, она не должна
    # быть precondition для самого расчёта. Иначе при выключенном радаре и
    # толькоVisibleCheckBox (без боков/скелета) visible=False у всех целей
    # — «ESP не работает».
    # С выключенной галочкой видимости BVH-проверка не считается: цели
    # остаются visible=False из цикла выше (фактически рисуются как обычно,
    # потому что окраска "невидимых в белый" - только при opt_visible_box,
    # а скелет рисуется базовым цветом при bone_vis=None).
    if opt_visible and out:
        try:
            _dbg_vis0 = _esp_dbg_t()   # [ESP-LAG-DBG]
            out = _apply_visibility(
                proc, out, local_eye, local_fwd, st.get("smokes"),
                bool(opt_skeleton), only_enemies=opt_team_check)
            _esp_dbg_section("vis", _dbg_vis0)   # [ESP-LAG-DBG] BVH-видимость
        except Exception:
            # Fail-open: сбой проверки не должен гасить весь ESP.
            out = [e._replace(visible=True, bone_vis=None) for e in out]
    if opt_ground:
        try:
            _scan_ground_c4(proc, entity_list, o, time.monotonic())
        except Exception:
            pass
    return out


def _reader_loop():
    global _snapshot, _reader_err_logged
    while True:
        st = _reader_state
        if st["proc"] is None or not st["client"] or st["offsets"] is None:
            time.sleep(0.02)
            continue
        _dbg_ts = _esp_dbg_t()   # [ESP-LAG-DBG] начало скана
        try:
            snap = _scan_once(st)
        except Exception as e:
            # Тихий сбой скана = пустой снапшот = «умерли» и ESP, и радар.
            # В релизе (без NERON_DEBUG) ничего не печатается; для отладки
            # первые ошибки видны в консоли/логе.
            snap = None
            if _reader_err_logged < 5:
                _reader_err_logged += 1
                try:
                    logutil.debug("[esp] scan failed: %r" % (e,))
                except Exception:
                    pass
        if snap is not None:
            with _snap_lock:
                _snapshot = snap
                global _esp_dbg_snapshot_mono   # [ESP-LAG-DBG]
                _esp_dbg_snapshot_mono = time.perf_counter()   # [ESP-LAG-DBG]
        _esp_dbg_scan(_dbg_ts)   # [ESP-LAG-DBG] длительность скана и пауза
        time.sleep(0.008)  # rate-limit: ~60-80 Гц (тик игры). Скан стоит ~30 чтений памяти (после кэша контроллеров), чаще делать незачем - данные обновляются с тиком игры, а CS2 не любит лишние ReadProcessMemory.


def _ensure_reader():
    global _reader_thread
    if _reader_thread is None or not _reader_thread.is_alive():
        _reader_thread = threading.Thread(target=_reader_loop, daemon=True)
        _reader_thread.start()


def _draw_center_top(pme, Options, processHandle, clientBaseAddress, Offsets,
                    noscope_col, noscope_thick):
    """Крест NoScope-оверлея + кастомный прицел поверх ESP.
    Вызывается после цикла по целям и бомб-карты, а в ветке
    view_matrix=None - вместо них: цикла нет, но крест/прицел
    обязаны появиться в кадре.
    Снятие скопа - целиком в fovchanger (там же гейт снайперок на снятие).
    «В прицеле» - единый эталон noscopedot._in_scope: первичный признак
    m_zoomLevel снайперки (1/2), FOV/m_bIsScoped только фоллбэк."""
    # ===== NoScope-оверлей (крест при снятом скопе): ТОЛЬКО рисование =====
    try:
        if bool(Options.get("EnableNoScopeOverlay", False)):
            off = Offsets.offset
            # Живое состояние (павн/зум/оружие) - из кэша TTL 40 мс:
            # раньше читалось каждый кадр (~6 чтений на КАДР).
            _now_ns = time.monotonic()
            _c = _ns_live_cache
            if (_now_ns - _c["ts"]) >= _LIVE_TTL:
                _c["ts"] = _now_ns
                _lp = 0
                try:
                    _lp = memfuncs.ProcMemHandler.ReadPointer(
                        processHandle, clientBaseAddress + off.dwLocalPlayerPawn)
                except Exception:
                    _lp = 0
                _w = None
                _zl = -1
                if _lp:
                    try:
                        _res = noscopedot._weapon_index(
                            processHandle, clientBaseAddress, _lp, off,
                            noscopedot._get_schema())
                        if _res is not None:
                            _w, _zl = _res[0], _res[1]
                    except Exception:
                        _w, _zl = None, -1
                # В прицеле - по ЕДИНОМУ эталону (noscopedot._in_scope):
                # первичный признак m_zoomLevel снайперки, FOV/m_bIsScoped
                # только фоллбэк. FOV пишем мы сами, поэтому как первичный
                # признак он врал (жалоба 16.12).
                _z = False
                if _lp:
                    try:
                        _z = noscopedot._in_scope(
                            processHandle, _lp, off,
                            -1 if _w is None else _w, _zl, Options)
                    except Exception:
                        _z = False
                _c["lp"] = _lp
                _c["zoomed"] = _z
                _c["widx"] = _w
            zoomed = bool(_c["zoomed"])
            lp = _c["lp"]

            # 1-й зум при включённой фиче: fovchanger снял чёрноту и
            # выставил широкий FOV - оба обычных признака "в зуме"
            # (m_bIsScoped, низкий m_iFOV) молчат, но игрок в прицеле.
            # Флаг ведёт fovchanger (NoScopeWideZoom), здесь - только
            # отрисовка: крест нужен, круг-граница скопа - нет.
            _wide_zoom = bool(Options.get("NoScopeWideZoom", False))
            if _wide_zoom:
                zoomed = True

            # Гейт снайперок: крест - только с AWP/SSG08/SCAR-20/G3SG1 в
            # руках. AUG/SG553 держат нативный скоуп - крест поверх него
            # не нужен. Схема/список - единые источники (noscopedot), чтение
            # - та же калиброванная композиция, что у Weapon Text. Сбой
            # чтения -> крест off, нативный прицел остаётся чистым.
            if zoomed:
                # Гейт снайперок - индекс оружия уже из кэша.
                _widx = _c["widx"]
                if _widx is None or _widx not in noscopedot.SNIPER_ITEM_IDS:
                    zoomed = False

            if zoomed:
                sw2, sh2 = globals.SCREEN_WIDTH, globals.SCREEN_HEIGHT
                # Центр креста - тот же, что у точки ноускопа и у нативного
                # прицела игры: центр КЛИЕНТСКОЙ области окна CS2 (плюс
                # компенсация origin окна оверлея). Раньше рисовали по
                # SCREEN_WIDTH//2: окно оверлея создаётся в (1,1) и на
                # 1 px меньше экрана, из-за чего крест уезжал на +1/+1 -
                # юзер видел, что он не совпадает с точкой (16.12).
                _ccx, _ccy = calculations.native_crosshair_center()
                _ccx, _ccy = int(_ccx), int(_ccy)
                # Цвет и толщина - общие для креста и круга (ТЗ 2026-10-08):
                # читаются на внешнем уровне ESP_Update (см. noscope_col).
                col = noscope_col
                thick = noscope_thick
                pme.draw_line(_ccx, 0, _ccx, sh2, color=col, thick=thick)
                pme.draw_line(0, _ccy, sw2, _ccy, color=col, thick=thick)
                # Круг - граница чёрного поля нативного скопа (как если бы
                # скоп не отключался). Замер скриншота юзера (1920x1080,
                # 2026-10-08): окно скопа - КРУГ, r = 432px = 0.4 * высота
                # экрана, центр = центр экрана (медианы по четвертям
                # 430-439, симметрия подтверждена). На других разрешениях
                # масштаб по высоте; если не совпадёт - скажет, добавим
                # слайдер радиуса. Замкнутая ломаная из draw_line, как
                # маркер смока в nosmoke: у raylib circle_lines нет thick.
                # 1-й зум с широким FOV: скопа-круга нет, только крест.
                if not _wide_zoom:
                    _r = sh2 * 0.4
                    # Центр - тот же, что у креста (центр клиента игры).
                    _cxx, _cyy = _ccx, _ccy
                    _px = [_cxx + _r * _ux for _ux, _uy in _CIRCLE_UNIT_64]
                    _py = [_cyy + _r * _uy for _ux, _uy in _CIRCLE_UNIT_64]
                    _n = _CIRCLE_SEGMENTS_64
                    for _i in range(_n):
                        _j = (_i + 1) % _n
                        pme.draw_line(int(_px[_i]), int(_py[_i]),
                                      int(_px[_j]), int(_py[_j]),
                                      color=col, thick=thick)
    except Exception:
        pass

    # Круг FOV аима: визуализация зоны аима (радиус = AimbotFOV, цвет = FOV_color).
    # Гейт: EnableAimFovCircle (чекбокс во вкладке Aimbot).
    try:
        if bool(Options.get("EnableAimFovCircle", False)):
            _af_r = int(float(Options.get("AimbotFOV", 75)))
            # Центр - центр прицела игры (тот же, что у креста).
            _af_cx, _af_cy = calculations.native_crosshair_center()
            _af_cx, _af_cy = int(_af_cx), int(_af_cy)
            _af_col = _col(str(Options.get("FOV_color", "#FFFFFF") or "#FFFFFF"))
            _af_px = [_af_cx + _af_r * _ux for _ux, _uy in _CIRCLE_UNIT_64]
            _af_py = [_af_cy + _af_r * _uy for _ux, _uy in _CIRCLE_UNIT_64]
            _af_n = _CIRCLE_SEGMENTS_64
            for _fi in range(_af_n):
                _fj = (_fi + 1) % _af_n
                pme.draw_line(int(_af_px[_fi]), int(_af_py[_fi]),
                              int(_af_px[_fj]), int(_af_py[_fj]),
                              color=_af_col, thick=2.0)
    except Exception:
        pass

    # Кастомный прицел - центр поверх ESP (см. docstring). Оба центровые,
    # состояния почти взаимоисключающие: прицел молчит в живом зуме.
    try:
        static_layer.render_crosshair(pme, processHandle, clientBaseAddress, Offsets, Options)
    except Exception:
        pass



def ESP_Update(processHandle, clientBaseAddress, Options, Offsets, SharedBombState, SharedRuntime=None):
    global _cam_origin_ok
    _ensure_reader()

    if not _neron_has_focus():
        # Нет фокуса ни на CS2, ни на окне настроек чита -> пустой кадр
        # (см. clear_overlay): оверлей гаснет, прошлый кадр не залипает.
        clear_overlay()
        return

    # Фокус на окне настроек -> ЖИВОЙ рендер, как и в бою: окно чита
    # клик-сквозное, оверлей topmost рисуется поверх него, и настройки
    # видно вживую (исходное поведение v8.5).
    # Раньше здесь стоял render_preview + return: при активном окне
    # настроек оверлей целиком подменялся демо-панелями, а при
    # EnableOverlayPreview=False (дефолт settings.json) вообще гас -
    # отсюда жалоба «при активном окне перестал отображаться оверлей».
    # Предпоказ остался только на случай, когда живой рендер невозможен
    # (игра закрыта/не читается): его вызывает main.py в ветке сбоя
    # процесса (esp.render_preview).

    # Обновляем состояние для ридера; смена процесса - сброс кэшей
    # (имена, оружие, кости: после рестарта игры хэндлы переиспользуются).
    if (_reader_state["proc"] is not processHandle
            or _reader_state["client"] != clientBaseAddress):
        _reader_state["proc"] = processHandle
        _reader_state["client"] = clientBaseAddress
        _reader_state["offsets"] = Offsets
        _name_cache.clear()
        _wpn_idx_cache.clear()
        _fresh_cache.clear()
        _ctrl_field_cache.clear()
        _smooth_cache.clear()
        _bomb_carrier_cache.clear()
        _bomb_fresh_cache["ts"] = 0.0
        _bomb_fresh_cache["fresh"] = False
        _radar_pos_cache.update(ts=0.0, origin=None, yaw=0.0)
        _ns_live_cache.update(ts=0.0, lp=0, zoomed=False, widx=None)
        _c4_class_cache.clear()
        _ground_c4_cache["ts"] = 0.0
        _ground_c4_cache["pos"] = None
        _ground_c4_cache["kind"] = ""
        # Новый процесс игры = новая матрица вида: подтверждать позицию
        # камеры заново (иначе осталась бы старая проверка от прошлой сессии).
        _cam_origin_ok = False
    _reader_state["offsets"] = Offsets
    _reader_state["opts"] = Options
    # Снапшот смоков один раз на кадр (Manager-IPC); поток сканера читает
    # его без обращения к Manager.
    # Список смоков обновляется писателем раз в 100 мс, а кадр идёт 7 мс:
    # без кеша это был RPC в процесс-менеджер ~140 раз в секунду.
    try:
        _smk_now = time.perf_counter()
        _smk_c = _reader_state.get("smokes_cache")
        if _smk_c is None or _smk_now - _smk_c[0] >= 0.1:
            _smk_list = list(getattr(SharedRuntime, "smokes", None) or ())
            _smk_c = (_smk_now, _smk_list)
            _reader_state["smokes_cache"] = _smk_c
        _reader_state["smokes"] = _smk_c[1]
    except Exception:
        _reader_state["smokes"] = ()

    opt_box = Options.get("EnableESPBoxRendering", False)
    opt_name = Options.get("EnableESPNameText", False)
    opt_distance = Options.get("EnableESPDistanceText", False)
    opt_health_text = Options.get("EnableESPHealthText", False)
    opt_health_bar = Options.get("EnableESPHealthBarRendering", False)
    opt_armor_text = Options.get("EnableESPArmorText", False)
    opt_armor_bar = Options.get("EnableESPArmorBarRendering", False)
    opt_ammo_text = Options.get("EnableESPAmmoText", False)
    opt_ammo_bar = Options.get("EnableESPAmmoBarRendering", False)
    opt_bomb_icon = Options.get("EnableESPBombCarrier", False)
    opt_scoped = Options.get("EnableESPScoped", False)
    opt_bomb_ground = Options.get("EnableESPBombGround", False)
    opt_tracer = Options.get("EnableESPTracerRendering", False)
    opt_skeleton = Options.get("EnableESPSkeletonRendering", False)
    opt_visible_box = Options.get("ESP_VisibleCheckBox", False)
    opt_weapon = Options.get("EnableESPWeaponText", False)
    # Проверка на тиммейтов: в снапшоте тиммейты остаются (их рисует
    # радар), поэтому ESP отсекает их сам здесь.
    opt_team_check = bool(Options.get("EnableESPTeamCheck", False))

    if not bool(Options.get("EnableESP", True)):
        opt_box = opt_name = opt_distance = opt_health_text = False
        opt_health_bar = opt_tracer = opt_skeleton = opt_visible_box = False
        opt_armor_text = opt_armor_bar = opt_ammo_text = False
        opt_ammo_bar = opt_bomb_icon = False
        opt_scoped = opt_bomb_ground = False
        opt_weapon = False

    # Свежие кости в кадре нужны только когда их реально рисуем
    need_fresh_bones = bool(opt_skeleton or opt_tracer)

    # Есть ли вообще что рисовать по целям. Если нет (например, включён
    # только радар) - цикл по сущностям можно пропустить целиком: он
    # тянет свежие origin/скорость/кости из памяти для каждого игрока
    # КАЖДЫЙ кадр (10 игроков x 240 FPS = тысячи лишних чтений).
    need_any_esp = bool(opt_box or opt_name or opt_distance or opt_health_text
                        or opt_health_bar or opt_armor_text or opt_armor_bar
                        or opt_ammo_text or opt_ammo_bar or opt_bomb_icon
                        or opt_scoped or opt_tracer or opt_skeleton
                        or opt_weapon or opt_visible_box)
    # Трейсер рисуется и для заэкранных противников -> для него отсечка
    # "игрок за кадром" недопустима.
    cull_far = need_any_esp and not opt_tracer
    # Радар рисуется отдельным слоем и читает память сам (позиция камеры,
    # углы). Если радар выключен - этот блок читать нечего.
    radar_enabled = bool(Options.get("EnableRadar", False))

    sync_skel = bool(Options.get("ESP_HealthSyncSkeleton", True))
    sync_bar = bool(Options.get("ESP_HealthSyncBar", True))
    sync_armor = bool(Options.get("ESP_ArmorSyncBar", True))
    sync_ammo = bool(Options.get("ESP_AmmoSyncBar", True))
    skel_scale = float(Options.get("ESP_SkeletonThicknessScale", 1.0) or 1.0)
    box_scale = float(Options.get("ESP_BoxThicknessScale", 1.0) or 1.0)
    bar_scale = float(Options.get("ESP_HealthBarThicknessScale", 1.0) or 1.0)

    # Редактор положения ESP: раскладка, зазор, отступ и размер текста/иконок
    # читаются раз в кадр, план (кэш по строке раскладки и маске включённых)
    # строится до цикла по сущностям - в цикле нет ни Options.get, ни разбора
    # JSON.
    _layout_raw = Options.get("ESP_Layout", "")
    try:
        _layout_gap = float(Options.get("ESP_LayoutGap", _esp_layout.DEFAULT_GAP))
    except Exception:
        _layout_gap = float(_esp_layout.DEFAULT_GAP)
    if _layout_gap != _layout_gap:
        _layout_gap = float(_esp_layout.DEFAULT_GAP)
    _layout_gap = max(float(_esp_layout.GAP_MIN),
                      min(float(_esp_layout.GAP_MAX), _layout_gap))
    _layout_offset = _esp_layout.clamp_offset(
        Options.get("ESP_LayoutOffset", _esp_layout.DEFAULT_OFFSET))
    _layout_size = _esp_layout.clamp_size(
        Options.get("ESP_LayoutSize", _esp_layout.DEFAULT_SIZE))
    _esp_font_px = _esp_layout.font_px(_layout_size)
    _esp_row_h = _esp_layout.text_row_h(_esp_font_px)
    _esp_icon_w, _esp_icon_h = _esp_layout.icon_size(_layout_size)
    _layout_mask = 0
    if opt_name:
        _layout_mask |= _esp_layout.BIT["name"]
    if opt_weapon:
        _layout_mask |= _esp_layout.BIT["weapon"]
    if opt_distance:
        _layout_mask |= _esp_layout.BIT["distance"]
    if opt_health_text:
        _layout_mask |= _esp_layout.BIT["health_text"]
    if opt_health_bar:
        _layout_mask |= _esp_layout.BIT["health_bar"]
    if opt_armor_text:
        _layout_mask |= _esp_layout.BIT["armor_text"]
    if opt_armor_bar:
        _layout_mask |= _esp_layout.BIT["armor_bar"]
    if opt_ammo_text:
        _layout_mask |= _esp_layout.BIT["ammo"]
    if opt_ammo_bar:
        _layout_mask |= _esp_layout.BIT["ammo_bar"]
    if opt_bomb_icon:
        _layout_mask |= _esp_layout.BIT["bomb"]
    if opt_scoped:
        _layout_mask |= _esp_layout.BIT["scoped"]
    _esp_plan = _esp_layout.get_plan(_layout_raw, _layout_mask)

    # Цвета: базовая окраска по отношению к локальному игроку + кастомы
    enemy_col = _col(Options.get("Enemy_color", "#FF6A5A"))
    teammate_col = _col(Options.get("Teammate_color", "#4DA2FF"))
    box_custom = bool(Options.get("EnableBoxCustomColor", False))
    box_custom_col = _col(Options.get("Box_color", "#FF6A5A"))
    tracer_custom = bool(Options.get("EnableTracerCustomColor", False))
    tracer_custom_col = _col(Options.get("Tracer_color", "#FFD24D"))
    hpbar_custom = bool(Options.get("EnableHPBarCustomColor", False))
    hpbar_custom_col = _col(Options.get("HPBar_color", "#FF6A5A"))
    # Полосы брони/патронов и иконка C4: обычные (без синхронизации) цвета
    # фиксированные - синий и белый; с синхронизацией градиент по заполнению
    # (functions/esp_palette.py). Иконка C4: фиксированный янтарный.
    armor_bar_col = _col(_esp_palette.ARMOR_BAR_HEX)
    ammo_bar_col = _col(_esp_palette.AMMO_BAR_HEX)
    bomb_icon_col = "#FFB347"
    # Цвет костей, закрытых геометрией (частичный окрас скелета). Настройка
    # во вкладке "Цвета"; при отсутствии проверки видимости не используется.
    invis_bone_col = _col(Options.get("ESP_InvisibleBoneColor", "#6E7681"))

    # NoScope-оверлей: общий цвет и толщина креста + круга-границы скопа
    # (ТЗ 2026-10-08). "Свой цвет" выкл -> чёрный, как прежний хардкод.
    noscope_custom = bool(Options.get("EnableNoScopeCustomColor", False))
    noscope_col = _col(str(Options.get("NoScope_color", "#000000") or "#000000")) \
        if noscope_custom else _col("#000000")
    try:
        noscope_thick = float(Options.get("NoScopeThickness", 1.0) or 1.0)
    except Exception:
        noscope_thick = 1.0
    noscope_thick = max(1.0, min(5.0, noscope_thick))

    try:
        tracer_thick = float(Options.get("ESP_TracerThickness", 1.5) or 1.5)
    except Exception:
        tracer_thick = 1.5
    tracer_thick = max(0.5, min(4.0, tracer_thick))

    # Подтяжка вперёд (мс) из GUI. Читается _smooth_shift внутри кадра:
    # 0 = только сглаживание ступенек тика, без подтяжки.
    # Больше SMOOTH_LEAD_MAX_MS (30) не имеет смысла: на 60-80 мс бокс
    # перелетал модель в упоре (история v6.3-v6.5).
    global _EXTRAPOLATE_MS, _diag_upd_ms, _diag_pres_ms
    try:
        _EXTRAPOLATE_MS = int(float(Options.get("ESP_ExtrapolateMs", 0) or 0))
    except Exception:
        _EXTRAPOLATE_MS = 0
    _EXTRAPOLATE_MS = max(0, min(SMOOTH_LEAD_MAX_MS, _EXTRAPOLATE_MS))

    # Настройки панели диагностики оверлея (вкладка «Оверлей»).
    _diag_read_cfg(Options)

    # [ESP-LAG-DBG] кадр: начало, ожидание лока со снапшотом, возраст данных
    _dbg_f0 = _esp_dbg_t()                   # [ESP-LAG-DBG]
    _dbg_lock0 = _dbg_f0                     # [ESP-LAG-DBG]
    with _snap_lock:
        ents = _snapshot if _snapshot is not None else []
    _esp_dbg_after_lock(_dbg_lock0)          # [ESP-LAG-DBG]

    try:
        pme.begin_drawing()
    except Exception:
        return

    # ===== Панель зрителей (статично: Runtime читается раз в 0.2 c) =====
    # v5.9: вынесено в features/esp/static.py.
    try:
        static_layer.render_spectators(pme, Options, SharedRuntime)
    except Exception:
        pass

    # ===== Панель голосований (агрегаты, читает отдельный воркер) =====
    try:
        static_layer.render_votes(pme, Options, SharedRuntime)
    except Exception:
        pass

    # ===== Панель активных функций (v8.4) =====
    # Рисуется в том же статичном слое, что и зрители: мастер-хоткей
    # ToggleKey_EnableActiveList в HotkeyEngine.poll переключает
    # ActiveListVisible, здесь - только отрисовка по флагам
    # EnableActiveList/ActiveListVisible.
    try:
        static_layer.render_active_list(pme, Options)
    except Exception:
        pass

    # ===== NoScope-оверлей (крест) + кастомный прицел -> ВЕРХНИЙ слой =====
    # Хелпер _draw_center_top (на уровне модуля) вызывается ПОСЛЕ цикла по
    # целям (см. ниже) и в ветке view_matrix=None: pme.draw_* - immediate
    # mode, рисует тот, кто вызвал позже. Раньше оба вызывались ДО цикла ->
    # ESP (бокс/скелет/надписи) перекрывала центр экрана крестом/прицелом.
    # Точка ноускопа: статичный слой (features/esp/static.py): параметры
    # (цвет/радиус/прозрачность) кэшируются, только наличие по таймеру.
    try:
        static_layer.render_noscopedot(pme, processHandle, clientBaseAddress, Offsets, Options)
    except Exception:
        pass

    # NB: крест NoScope-оверлея и кастомный прицел рисуются хелпером
    # _draw_center_top() ПОСЛЕ цикла по целям (и бомб-карты), т.к. pme.draw_* -
    # immediate mode: последний вызов перекрывает предыдущий. Ранний вызов
    # (этот блок до правки) означал, что ESP перекрывает центр экрана.

    try:
        view_matrix = memfuncs.ProcMemHandler.ReadMatrix(
            processHandle, clientBaseAddress + Offsets.offset.dwViewMatrix)
        # Доп. валидация матрицы
        if view_matrix and getattr(view_matrix, "matrix", None):
            bad = False
            mat = view_matrix.matrix
            for r in mat:
                for v in r:
                    if not _m.isfinite(v):
                        bad = True
                        break
                if bad:
                    break
            if bad:
                view_matrix = None
    except Exception:
        view_matrix = None

    if view_matrix is None:
        # Цикла по целям не будет - центр-оверлеи рисуем здесь (см. NB выше),
        # иначе в этом кадре крест/прицел не появились бы вовсе.
        _draw_center_top(pme, Options, processHandle, clientBaseAddress,
                         Offsets, noscope_col, noscope_thick)
        try:
            pme.end_drawing()
        except Exception:
            pass
        return
        
    screen_w, screen_h = globals.SCREEN_WIDTH, globals.SCREEN_HEIGHT

    # Один проектор на кадр: матрица проверяется раз, точки -> кортежи (px, py)
    # без Vector2 и без повторной валидации 4x4 на каждую точку.
    _proj = calculations.make_projector(view_matrix, screen_w, screen_h)
    if _proj is None:
        # Матрица уже провалидирована выше; сюда попадаем только при
        # неожиданном сбое - тогда ведём себя как при отсутствии матрицы.
        _draw_center_top(pme, Options, processHandle, clientBaseAddress,
                         Offsets, noscope_col, noscope_thick)
        try:
            pme.end_drawing()
        except Exception:
            pass
        return

    try:
        if bool(Options.get("EnableNoSmoke", False)) and SharedRuntime is not None:
            smokes_snapshot = getattr(SharedRuntime, "smokes", None)
            if smokes_snapshot:
                _ns_mod.render_smoke_markers(
                    pme, processHandle, clientBaseAddress, Offsets.offset,
                    list(smokes_snapshot), screen_w, screen_h)
    except Exception:
        pass

    # Замер: скорость чтений памяти (для оценки оптимизаций).
    global _read_stat_ts, _read_stat_prev
    try:
        _now_r = time.monotonic()
        if _now_r - _read_stat_ts >= 5.0:
            _reads_now = int(getattr(memfuncs, "_READ_COUNT", 0))
            _rate = (_reads_now - _read_stat_prev) / max(0.001, _now_r - _read_stat_ts)
            _read_stat_prev = _reads_now
            _read_stat_ts = _now_r
            _lp = globals.log_path("read_rate.log")
            if _lp:
                with open(_lp, "a", encoding="utf-8") as _f:
                    _f.write("t=%.1f reads/s=%.0f\n" % (time.time(), _rate))
    except Exception:
        pass

    o_fresh = Offsets.offset

    _esp_dbg_section("static", _dbg_f0)      # [ESP-LAG-DBG] статика+матрица
    _dbg_ents0 = _esp_dbg_t()                # [ESP-LAG-DBG]

    for ent in (ents if need_any_esp else ()):
        try:
            # Тиммейты в снапшоте есть (их держит радар) - ESP их не рисует,
            # если включена проверка на тиммейтов.
            if opt_team_check and not ent.is_enemy:
                continue
            # Свежие данные прямо в кадре; сбой -> снапшот (не мигаем)
            origin = ent.origin
            head = ent.head
            bones = ent.bones
            pelvis = ent.pelvis
            # БЫСТРАЯ ОТСЕЧКА: по снапшотной голове видно, что игрок явно
            # за кадром - свежие данные (origin + скорость + кости) читать
            # незачем. Экономит по несколько чтений памяти на каждого
            # заэкранного игрока в каждом кадре. Проверка по снапшоту
            # безопасна: снапшот обновляется десятки раз в секунду.
            if cull_far:
                try:
                    _s = _proj(head.x, head.y, head.z)
                except Exception:
                    _s = None
                if (_s is None or _s[0] < -160 or _s[1] < -160
                        or _s[0] > screen_w + 160 or _s[1] > screen_h + 160):
                    continue
            f_origin, f_head, f_bones, f_pelvis, f_shift = _fresh_draw_data(
                processHandle, ent, o_fresh, need_fresh_bones)
            if f_origin is not None:
                origin = f_origin
            if f_head is not None:
                head = f_head
            if f_bones is not None:
                bones = f_bones
            if f_pelvis is not None:
                pelvis = f_pelvis
            # Сдвиг сглаживания применяется при проекции (кости/голова/таз
            # из кэша - сырые; origin уже сдвинут в _fresh_draw_data).
            if f_shift is not None:
                _shx, _shy, _shz = f_shift.x, f_shift.y, f_shift.z
            else:
                _shx = _shy = _shz = 0.0

            try:
                sh = _proj(head.x + _shx, head.y + _shy, head.z + _shz)
                sf = _proj(origin.x, origin.y, origin.z)
                bt = _proj(origin.x, origin.y, origin.z + BOX_TOP_OFFSET)
            except Exception:
                sh = sf = bt = None

            # Базовая окраска: противник/тиммейт (не T/CT)
            color_team = enemy_col if ent.is_enemy else teammate_col

            # Трейсер ДО гейт-проверок границ: линия живёт и у заэкранных
            # противников. Крепление - кость 0 (таз).
            if opt_tracer:
                tracer_w = pelvis if pelvis is not None else origin
                try:
                    tp = _proj(tracer_w.x + _shx, tracer_w.y + _shy,
                              tracer_w.z + _shz)
                except Exception:
                    tp = None
                if tp is not None:
                    tcol = tracer_custom_col if tracer_custom else color_team
                    pme.draw_line(screen_w // 2, screen_h, tp[0], tp[1],
                                  color=tcol, thick=tracer_thick)

            if sh is None or sf is None or bt is None:
                continue
            shx, shy = sh
            sfx, sfy = sf
            btx, bty = bt
            if shx <= -1 or sfy <= -1 or shx >= screen_w or shy >= screen_h:
                continue

            box_h = sfy - bty
            rect_left = sfx - box_h / 4
            rect_top = bty
            rect_w = box_h / 2
            rect_h = box_h
            rect_right = rect_left + rect_w

            # Белая окраска невидимых - только для командного варианта:
            # явно заданный "свой цвет" бокса сильнее.
            if opt_visible_box and not ent.visible:
                color_team = _col("#FFFFFF")

            hp_int = int(ent.health)
            health_col = _health_col(hp_int)
            hp_hex = _health_hex(hp_int)

            if opt_box:
                draw_box(rect_left, rect_top, rect_w, rect_h,
                         color=(box_custom_col if box_custom else color_team),
                         thickness_scale=box_scale)

            # Раскладка ESP (редактор положения): план на кадр готов выше;
            # здесь только размеры строк этой сущности и позиции слотов.
            if _esp_plan.active:
                _elsizes = {}
                _ntxt = ent.name.strip() if (opt_name and ent.name) else ""
                _armor = int(getattr(ent, "armor", 0) or 0)
                _clip = int(getattr(ent, "ammo_clip", -1))
                _amax = int(getattr(ent, "ammo_max", 0) or 0)
                _ares = int(getattr(ent, "ammo_reserve", 0) or 0)
                _has_bomb = bool(getattr(ent, "has_bomb", False))
                _is_scoped = bool(getattr(ent, "is_scoped", False))
                # Строки форматируются один раз на цель/кадр: для ширины
                # слота и для отрисовки (раньше - дважды).
                _dist_txt = ("%.1fm" % ent.dist) if opt_distance else ""
                _hp_txt = ("HP: %d" % hp_int) if opt_health_text else ""
                _armor_txt = ("AR: %d" % _armor) if opt_armor_text else ""
                _ammo_txt = (("AMMO: %d / %d" % (_clip, _ares))
                             if (opt_ammo_text and _clip >= 0) else "")
                if _ntxt:
                    _elsizes["name"] = (
                        _esp_layout.text_width(_ntxt, _esp_font_px),
                        _esp_row_h)
                if opt_weapon and ent.weapon:
                    _elsizes["weapon"] = (_esp_icon_w, _esp_icon_h)
                if opt_distance:
                    _elsizes["distance"] = (
                        _esp_layout.text_width(_dist_txt, _esp_font_px),
                        _esp_row_h)
                if opt_health_text:
                    _elsizes["health_text"] = (
                        _esp_layout.text_width(_hp_txt, _esp_font_px),
                        _esp_row_h)
                if opt_armor_text:
                    _elsizes["armor_text"] = (
                        _esp_layout.text_width(_armor_txt, _esp_font_px),
                        _esp_row_h)
                if opt_ammo_text and _clip >= 0:
                    _elsizes["ammo"] = (
                        _esp_layout.text_width(_ammo_txt, _esp_font_px),
                        _esp_row_h)
                if opt_bomb_icon and _has_bomb:
                    _elsizes["bomb"] = (_esp_icon_w, _esp_icon_h)
                if opt_scoped and _is_scoped:
                    _elsizes["scoped"] = (_esp_icon_w, _esp_icon_h)
                _bt = _esp_layout.bar_thickness(rect_h, bar_scale)
                _bar_on = (
                    ("health_bar", bool(opt_health_bar)),
                    ("armor_bar", bool(opt_armor_bar)),
                    ("ammo_bar", bool(opt_ammo_bar and _clip >= 0)),
                )
                for _bar_id, _on in _bar_on:
                    if _on:
                        _bs = _esp_plan.side.get(_bar_id, "left")
                        _elsizes[_bar_id] = _esp_layout.bar_size(
                            _bs, rect_w, rect_h, _bt)
                _elpos = _esp_layout.resolve_positions(
                    rect_left, rect_top, rect_w, rect_h,
                    _esp_plan, _elsizes, _layout_gap, _layout_offset)

                _p = _elpos.get("name")
                if _p is not None:
                    draw_name(_ntxt, _p[0], _p[1], color="#E8F1FF",
                              font_size=_esp_font_px)

                _p = _elpos.get("weapon")
                if _p is not None:
                    if not draw_weapon_icon(ent.weapon, _p[0], _p[1],
                                            height=_p[3] or _esp_icon_h,
                                            width=_p[2]):
                        # Кэш иконок ещё не готов - прежний текст названия.
                        draw_weapon(_WEAPON_ICON_TEXT.get(ent.weapon, ""),
                                    _p[0], _p[1], color="#D9C9FF",
                                    font_size=_esp_font_px)

                _p = _elpos.get("distance")
                if _p is not None:
                    draw_distance(_p[0], _p[1], ent.dist, color="#A4B0C3",
                                  font_size=_esp_font_px, text=_dist_txt)

                _p = _elpos.get("health_text")
                if _p is not None:
                    draw_health_text(_p[0], _p[1], ent.health,
                                     color="#82FFAE",
                                     font_size=_esp_font_px, text=_hp_txt)

                _p = _elpos.get("armor_text")
                if _p is not None:
                    draw_armor_text(_p[0], _p[1], _armor, color="#8FD3FF",
                                    font_size=_esp_font_px, text=_armor_txt)

                _p = _elpos.get("ammo")
                if _p is not None and _clip >= 0:
                    draw_ammo_text(_p[0], _p[1], _clip, _ares,
                                   color="#FFD98A",
                                   font_size=_esp_font_px, text=_ammo_txt)

                _p = _elpos.get("bomb")
                if _p is not None and _has_bomb:
                    draw_weapon_icon("c4", _p[0], _p[1],
                                     height=_p[3] or _esp_icon_h,
                                     width=_p[2], tint=bomb_icon_col)

                _p = _elpos.get("scoped")
                if _p is not None and _is_scoped:
                    draw_scoped_icon(_p[0], _p[1],
                                     width=_p[2],
                                     height=_p[3] or _esp_icon_h,
                                     color=color_team)

                _p = _elpos.get("health_bar")
                if _p is not None:
                    # Иерархия: sync_bar (по HP) > свой цвет > командная окраска
                    bar_team = (hpbar_custom_col
                                if (hpbar_custom and not sync_bar) else color_team)
                    _hbside = _esp_plan.side.get("health_bar", "left")
                    draw_health_bar_rect(
                        ent.health, _p[0], _p[1], _p[2], _p[3],
                        vertical=(_hbside in ("left", "right")),
                        use_health_color=sync_bar, team_color=bar_team,
                        color_from_hex=hp_hex)

                _p = _elpos.get("armor_bar")
                if _p is not None:
                    _abs = _esp_plan.side.get("armor_bar", "left")
                    # Синхронизация: тёмно-синий -> ярко-голубой по броне
                    # (шаг 1% - кэш цветов ограничен ~101 записью).
                    if sync_armor:
                        _afrac = int(round(max(0.0, min(1.0, _armor / 100.0))
                                           * 100)) / 100.0
                        _ab_fill = _col(_esp_palette.armor_bar_hex(_afrac))
                    else:
                        _ab_fill = armor_bar_col
                    draw_stat_bar_rect(
                        _armor, 100, _p[0], _p[1], _p[2], _p[3],
                        vertical=(_abs in ("left", "right")),
                        fill_color=_ab_fill)

                _p = _elpos.get("ammo_bar")
                if _p is not None and _clip >= 0:
                    _ams = _esp_plan.side.get("ammo_bar", "left")
                    # Синхронизация: тёмно-серый -> белый по боезапасу.
                    _amax_eff = _amax or max(_clip, 1)
                    if sync_ammo:
                        _mfrac = int(round(max(0.0, min(
                            1.0, float(_clip) / float(_amax_eff)))
                            * 100)) / 100.0
                        _am_fill = _col(_esp_palette.ammo_bar_hex(_mfrac))
                    else:
                        _am_fill = ammo_bar_col
                    draw_stat_bar_rect(
                        _clip, _amax_eff,
                        _p[0], _p[1], _p[2], _p[3],
                        vertical=(_ams in ("left", "right")),
                        fill_color=_am_fill)

            if opt_skeleton and bones:
                # Свежие кости проходят тот же фильтр мусора, что и снапшот
                bones = _filter_skeleton(bones, origin, head, f_shift)
                if not bones:
                    continue
                bones2d = {}
                for bn, wp in bones.items():
                    try:
                        b2d = _proj(wp.x + _shx, wp.y + _shy, wp.z + _shz)
                    except Exception:
                        try:
                            b2d = _proj(wp[0] + _shx, wp[1] + _shy,
                                        wp[2] + _shz)
                        except Exception:
                            b2d = None
                    if b2d is None:
                        continue
                    bones2d[bn] = b2d
                if not bones2d:
                    continue
                sk_thick = max(0.9, min(1.8, rect_h * 0.012)) * skel_scale
                sk_radius = int(max(1.0, min(3.0, rect_h * 0.02)))
                skel_col = health_col if sync_skel else color_team
                # Частичный окрас: кости, закрытые геометрией, - отдельным
                # цветом из вкладки "Цвета". None = проверка не считалась.
                bone_vis = getattr(ent, "bone_vis", None)
                draw_skeleton(bones2d, boneConnections, color=skel_col,
                              thickness=sk_thick, joint_radius=sk_radius,
                              bone_visible=bone_vis, dim_color=invis_bone_col,
                              skeleton_size=rect_h)

                if "head" in bones2d:
                    hp2d = bones2d["head"]
                    hp2x, hp2y = hp2d[0], hp2d[1]
                    head_col = skel_col
                    if bone_vis is not None and not bone_vis.get("head", True):
                        head_col = invis_bone_col
                    if hp2x >= 0 and hp2y >= 0:
                        head_r = max(2.0, rect_h * 0.085)
                        hw = head_r * 0.75
                        pts = [(hp2x + cx * hw, hp2y + cy * head_r)
                               for (cx, cy) in _ELLIPSE_UNIT]
                        for k in range(_ELLIPSE_STEPS):
                            a = pts[k]
                            b = pts[(k + 1) % _ELLIPSE_STEPS]
                            pme.draw_line(a[0], a[1], b[0], b[1],
                                          color=head_col, thick=sk_thick)
        except Exception:
            continue

    # C4 на земле / заложенная: иконка в мире по проекции позиции сущности
    # (скан и кэш - в потоке-ридере, см. _scan_ground_c4).
    if opt_bomb_ground:
        try:
            _gc = _ground_c4_cache
            _gc_pos = _gc.get("pos")
            _gc_ts = float(_gc.get("ts") or 0.0)
            if (_gc_pos is not None
                    and (time.monotonic() - _gc_ts) < 1.0):
                _gp = _proj(_gc_pos[0], _gc_pos[1], _gc_pos[2])
                if (_gp is not None
                        and -64 <= _gp[0] <= screen_w + 64
                        and -64 <= _gp[1] <= screen_h + 64):
                    _gh = _world_icon_px(view_matrix, _gc_pos)
                    _gw = _gh * (_esp_layout.ICON_W / _esp_layout.ICON_H)
                    if not draw_weapon_icon(
                            "c4", _gp[0] - _gw * 0.5,
                            _gp[1] - _gh * 0.5,
                            height=_gh, width=_gw,
                            tint=bomb_icon_col):
                        pme.draw_circle(int(_gp[0]), int(_gp[1]), 3,
                                        color=_col(bomb_icon_col))
        except Exception:
            pass

    try:
        if Options.get("EnableESPBombTimer", False) and SharedBombState is not None:
            # Свежесть состояния: воркер бомбы отмечается каждый тик. Если
            # отметки нет дольше 2 с (процесс умер/повис), любые значения в
            # общем состоянии - прошлый раунд; показываем "Безопасно", а не
            # закладку/таймер, которых уже нет.
            _now_bf = time.time()
            try:
                if _now_bf - _bomb_fresh_cache["ts"] >= _BOMB_FRESH_TTL:
                    _bomb_ts = getattr(SharedBombState, "bombWorkerTs", None)
                    _bomb_fresh_cache["ts"] = _now_bf
                    _bomb_fresh_cache["fresh"] = bool(
                        _bomb_ts is not None
                        and (_now_bf - float(_bomb_ts)) < 2.0)
                _bomb_fresh = _bomb_fresh_cache["fresh"]
            except Exception:
                _bomb_fresh = False
            _bomb_planted = bool(getattr(SharedBombState, "bombPlanted", False)) and _bomb_fresh
            _bomb_planting = bool(getattr(SharedBombState, "bombPlanting", False)) and _bomb_fresh
            # Пассивное отображение (галочка "Показывать всегда" во вкладке
            # «Оверлей»): без него карточка в покое скрыта и появляется только
            # по событию - идёт закладка или бомба уже стоит (дефьюз/таймер).
            _bomb_idle_skip = (
                not bool(Options.get("BombTimerAlways", True))
                and not (_bomb_planted or _bomb_planting))
            if not _bomb_idle_skip:
                draw_bomb_status_card(
                    planted=_bomb_planted,
                    time_left=(getattr(SharedBombState, "bombTimeLeft", -1)
                               if _bomb_fresh else -1),
                    total_time=getattr(SharedBombState, "bombTimeTotal", 40) or 40,
                    defusing=bool(getattr(SharedBombState, "bombBeingDefused", False)) and _bomb_fresh,
                    defuse_left=getattr(SharedBombState, "bombDefuseLeft", None),
                    defuse_total=getattr(SharedBombState, "bombDefuseTotal", None),
                    defuse_impossible=bool(getattr(SharedBombState, "bombDefuseImpossible", False)),
                    pos_x_pct=Options.get("BombTimerPosX", 2),
                    pos_y_pct=Options.get("BombTimerPosY", 33),
                    bg_opacity=Options.get("OverlayBgOpacity", 92),
                    text_opacity=Options.get("OverlayTextOpacity", 100),
                    planting=_bomb_planting,
                    plant_left=getattr(SharedBombState, "bombPlantTimeLeft", -1.0),
                    plant_total=getattr(SharedBombState, "bombPlantTimeTotal", 3.0),
                )
    except Exception:
        pass

    _esp_dbg_section("ents", _dbg_ents0)     # [ESP-LAG-DBG] цикл по целям
    _dbg_radar0 = _esp_dbg_t()               # [ESP-LAG-DBG]

    # Блок радара читает память каждый кадр (позиция павна, камера, углы
    # взгляда, состояние зума/оружия - ~12 чтений). Если радар выключен,
    # читать нечего: пропускаем блок целиком.
    if radar_enabled:
          try:
            _radar_local_origin = None
            _radar_local_yaw = 0.0
            _now_cache = time.monotonic()
            _cached_pos = _radar_pos_cache
            if (_now_cache - _cached_pos["ts"]) < _RADAR_POS_TTL:
                # Свежая позиция/угол из кэша - память не трогаем.
                _radar_local_origin = _cached_pos["origin"]
                _radar_local_yaw = _cached_pos["yaw"]
            try:
                if (_now_cache - _cached_pos["ts"]) < _RADAR_POS_TTL:
                    # Кэш свежий - НЕ читаем память заново (иначе кэш только
                    # подставлял значение, а чтения всё равно шли).
                    raise _SkipRadarCalc()
                _off = Offsets.offset
                # Позиция локального павна: фолбэк и точка сверки камеры.
                _pawn_origin = None
                _lp = memfuncs.ProcMemHandler.ReadPointer(
                    processHandle, clientBaseAddress + _off.dwLocalPlayerPawn)
                if _lp:
                    _node = memfuncs.ProcMemHandler.ReadPointer(
                        processHandle, _lp + _off.m_pGameSceneNode)
                    if _node:
                        try:
                            _o = _read_origin(processHandle, _lp, _node, _off)
                            if _o is not None:
                                _pawn_origin = (_o.x, _o.y, _o.z)
                        except Exception:
                            pass
                    if _pawn_origin is None:
                        try:
                            _o2 = memfuncs.ProcMemHandler.ReadVec(
                                processHandle, _lp + _off.m_vOldOrigin)
                            if _o2 is not None and not _vec3_zero(_o2):
                                _pawn_origin = (_o2.x, _o2.y, _o2.z)
                        except Exception:
                            pass
                # Углы взгляда движка (dwViewAngles) - поворот радара.
                _yaw_dw = None
                try:
                    _va = memfuncs.ProcMemHandler.ReadVec(
                        processHandle, clientBaseAddress + _off.dwViewAngles)
                    _yaw_dw = float(getattr(_va, "y", 0.0))
                except Exception:
                    pass
                if _yaw_dw is not None:
                    _radar_local_yaw = _yaw_dw

                # Центр радара = позиция КАМЕРЫ, а не локального павна.
                # После смерти павн остаётся в точке смерти, а камера уезжает к
                # наблюдаемому игроку (spectate): радар должен ехать вместе с
                # камерой, иначе карта рисуется вокруг трупа.
                #
                # Позиция камеры берётся из world-to-screen матрицы (она уже
                # читается для ESP). Чтобы не поверить неверной трактовке
                # матрицы, камера САМОПРОВЕРЯЕТСЯ на живом игроке: позиция
                # должна быть рядом с павном, а yaw - совпадать с dwViewAngles.
                # Проверка проходит один раз за сессию (_cam_origin_ok), дальше
                # камере можно доверять (в т.ч. после смерти).
                _cam = None
                if view_matrix is not None and getattr(view_matrix, "matrix", None):
                    try:
                        _cam = calculations.camera_from_view_matrix(view_matrix.matrix)
                    except Exception:
                        _cam = None
                _cam_yaw = None
                _cam_pos = None
                if _cam is not None:
                    try:
                        _cam_pos, _cam_fwd = _cam
                        _cam_yaw = _m.degrees(_m.atan2(_cam_fwd[1], _cam_fwd[0]))
                    except Exception:
                        _cam_pos = None
                        _cam_yaw = None
                _use_cam = False
                # У трупа позиция и углы замирают в точке смерти, а живой
                # спектатор смотрит иначе. Поэтому lifeState нужен ДО решения
                # о камере, а не только внутри самопроверки.
                _life = 0
                try:
                    if _lp:
                        _life = memfuncs.ProcMemHandler.ReadInt(
                            processHandle, _lp + _off.m_lifeState)
                except Exception:
                    _life = 0
                _dead = bool(_lp) and _life != LIFESTATE_ALIVE
                if _cam_pos is not None:
                    if _cam_origin_ok:
                        _use_cam = True
                    elif _dead:
                        # После смерти камера - единственный источник реального
                        # взгляда (dwViewAngles и павн остаются на моменте
                        # смерти). Сверять не с чем, но мусорную матрицу
                        # отсекаем по правдоподобности позиции.
                        if (abs(_cam_pos.x) + abs(_cam_pos.y)
                                + abs(_cam_pos.z)) > 1.0:
                            _use_cam = True
                    elif _pawn_origin is not None and _yaw_dw is not None:
                        # Сверяем камеру с живым игроком (после смерти павн -
                        # труп, сверять не с чем). Ожидаемая позиция камеры =
                        # позиция павна + m_vecViewOffset (камера на высоте глаз).
                        # Порог 150 юнитов: раньше был 1000 - он пропускал ошибку
                        # в ~530 юнитов (оси матрицы не ортонормированы), и радар
                        # уезжал вместе с "камерой".
                        if not _dead:
                            _exp = list(_pawn_origin)
                            try:
                                _vo0 = memfuncs.ProcMemHandler.ReadVec(
                                    processHandle, _lp + _off.m_vecViewOffset)
                                if _vo0 is not None:
                                    _exp[0] += _vo0.x
                                    _exp[1] += _vo0.y
                                    _exp[2] += _vo0.z
                            except Exception:
                                pass
                            _dx = _cam_pos.x - _exp[0]
                            _dy2 = _cam_pos.y - _exp[1]
                            _dz = _cam_pos.z - _exp[2]
                            _d = _m.sqrt(_dx * _dx + _dy2 * _dy2 + _dz * _dz)
                            _dy = abs(((_cam_yaw - _yaw_dw + 180.0) % 360.0) - 180.0)
                            if _d < 150.0 and _dy < 5.0:
                                _cam_origin_ok = True
                                _use_cam = True
                            else:
                                logutil.debug(
                                    "[radar] camera from view matrix not trusted "
                                    "(dist=%.1f yaw_diff=%.1f) - используется позиция павна"
                                    % (_d, _dy))
                if _use_cam:
                    # Камера стоит на высоте глаз - вычитаем view_offset, чтобы
                    # центр радара совпадал с позицией игрока (ноги), как раньше.
                    try:
                        _vo = memfuncs.ProcMemHandler.ReadVec(
                            processHandle, _lp + _off.m_vecViewOffset)
                        if _vo is not None:
                            _cam_pos = Vector3(_cam_pos.x - _vo.x,
                                               _cam_pos.y - _vo.y,
                                               _cam_pos.z - _vo.z)
                    except Exception:
                        pass
                    _radar_local_origin = (_cam_pos.x, _cam_pos.y, _cam_pos.z)
                    if _cam_yaw is not None:
                        _radar_local_yaw = _cam_yaw
                    _radar_pos_cache["ts"] = _now_cache
                    _radar_pos_cache["origin"] = _radar_local_origin
                    _radar_pos_cache["yaw"] = _radar_local_yaw
                elif _pawn_origin is not None:
                    _radar_local_origin = _pawn_origin
                    _radar_pos_cache["ts"] = _now_cache
                    _radar_pos_cache["origin"] = _radar_local_origin
                    _radar_pos_cache["yaw"] = _radar_local_yaw
            except _SkipRadarCalc:
                pass
            except Exception:
                pass
            import features.radar as _radar_mod
            # Снапшот этого кадра уже в ents (взят под lock в начале кадра);
            # _snapshot заменяется целиком, а не мутируется, поэтому повторный
            # list(_snapshot) под локом не нужен - render_radar сам копирует.
            _radar_ents = ents
            # Радар в лобби выключен. Проверка НЕ по "есть ли пешка" (в лобби пешка
            # есть, с HP и углами) - а по карте: в лобби карта не загружена, значит
            # нет ни картинки карты, ни локальной позиции в её системе координат.
            if _radar_local_origin is not None:
                _radar_mod.render_radar(pme, Options, screen_w, screen_h,
                                        ents=_radar_ents,
                                        local_origin=_radar_local_origin,
                                        local_yaw=_radar_local_yaw)
            # Журнал состояния радара (раз в 5 с): что радар реально видит -
            # чтобы следующая жалоба была с фактами, а не с догадками.
            # Чтения для журнала (lp, camera services, FOV, scoped, entity
            # list, активное оружие) - только в момент записи, не каждый кадр.
            _now = time.monotonic()
            if _now - _radar_mod._state_log_ts > 5.0:
                _radar_mod._state_log_ts = _now
                _ns_state = {}
                try:
                    _off2 = Offsets.offset
                    _lp2 = memfuncs.ProcMemHandler.ReadPointer(
                        processHandle, clientBaseAddress + _off2.dwLocalPlayerPawn)
                    if _lp2:
                        _cam2 = memfuncs.ProcMemHandler.ReadPointer(
                            processHandle, _lp2 + _off2.m_pCameraServices)
                        if _cam2:
                            _ns_state["fov"] = memfuncs.ProcMemHandler.ReadInt(
                                processHandle, _cam2 + _off2.m_iFOV)
                        _ns_state["scoped"] = bool(memfuncs.ProcMemHandler.ReadInt(
                            processHandle, _lp2 + _off2.m_bIsScoped))
                        _el2 = memfuncs.ProcMemHandler.ReadPointer(
                            processHandle, clientBaseAddress + _off2.dwEntityList)
                        if _el2:
                            try:
                                from features import noscopedot as _nsd
                                _ns_state["weapon"] = _read_active_weapon_idx(
                                    processHandle, _el2, _lp2, _off2, _nsd._get_schema())
                            except Exception:
                                pass
                except Exception:
                    pass
                try:
                    import json as _json
                    import os as _os
                    _lp = globals.log_path("radar_state.log")
                    if not _lp:
                        _lp = _os.devnull
                    with open(_lp, "a", encoding="utf-8") as _f:
                        _f.write(_json.dumps({
                            "t": round(_now, 1),
                            "map": _radar_mod._current_map_name(),
                            "pic": bool(_radar_mod._picture_mem.get("pic")),
                            "ents": len(_radar_ents),
                            "seen": _radar_mod._radar_stats.get("seen"),
                            "drawn": _radar_mod._radar_stats.get("drawn"),
                            # Состояние NoScope (крест/точка) - чтобы видеть,
                            # почему они не рисуются: нужен снайпер + скоуп.
                            "noscope_active": bool(getattr(globals, "NoScopeActive", False)),
                            "fov": _ns_state.get("fov"),
                            "scoped": _ns_state.get("scoped"),
                            "weapon_idx": _ns_state.get("weapon"),
                            "origin": _radar_local_origin,
                            "yaw": _radar_local_yaw,
                        }) + "\n")
                except Exception:
                    pass
          except Exception:
            pass

    _esp_dbg_section("radar", _dbg_radar0)   # [ESP-LAG-DBG] блок радара

    # ===== Помощник гранат (v9): дуга броска + точка приземления =====
    # Отдельный модуль, читает память сам; вызывается внутри begin/end_drawing
    # и не зависит от настроек ESP. Ошибки не должны ломать кадр.
    _dbg_grenade0 = _esp_dbg_t()             # [ESP-LAG-DBG]
    try:
        _gh_on = bool(Options.get("EnableGrenadeHelper", False))
    except Exception:
        _gh_on = False
    if _gh_on:
        try:
            import features.grenade_helper as _gh
            _gh._diag("flag=%s" % _gh_on, "flag", 1.0)
            _gh.render(pme, Options, processHandle, clientBaseAddress, Offsets,
                       Runtime=SharedRuntime)
        except Exception as _gh_err:
            try:
                import features.grenade_helper as _gh
                _gh._diag("render FAIL %r" % (_gh_err,), "fail", 1.0)
            except Exception:
                pass
    _esp_dbg_section("grenade", _dbg_grenade0)   # [ESP-LAG-DBG]

    # Центр-оверлеи (крест NoScope + кастомный прицел) - ПОСЛЕДНИМИ:
    # поверх ESP (боксы/скелет/надписи), маркеров смоков и бомб-карты.
    # См. docstring _draw_center_top и NB у чтения view_matrix.
    _draw_center_top(pme, Options, processHandle, clientBaseAddress,
                     Offsets, noscope_col, noscope_thick)

    # Временная диагностика плавности (см. _draw_diag; нужен файл esp_diag.on).
    _draw_diag()

    _dbg_end0 = _esp_dbg_t()                 # [ESP-LAG-DBG]
    _t_pre_end = time.perf_counter()
    try:
        pme.end_drawing()
    except Exception:
        pass
    _t_after_end = time.perf_counter()
    # Разбивка кадра для _draw_diag: сколько занял код до present и сколько
    # сам present (ожидание vsync/DWM). Значения прошлого кадра.
    _diag_upd_ms = (_t_pre_end - _dbg_f0) * 1000.0
    _diag_pres_ms = (_t_after_end - _t_pre_end) * 1000.0
    _esp_dbg_frame_end(_dbg_f0, _dbg_end0)   # [ESP-LAG-DBG]
