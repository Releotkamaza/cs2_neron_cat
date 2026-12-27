import math
import time
from array import array

from functions import calculations as _calculations

try:
    from features.bvh.math3 import Vec3
    # Импорт API BVH один раз на модуль: раньше bvh_line_of_sight делал
    # `from features.bvh import trace_ray, get_collision` на КАЖДЫЙ луч
    # (full-тир - 16-18 лучей на цель, десятки импортов за скан).
    from features.bvh import trace_ray as _trace_ray, get_collision as _get_collision
    _BVH_OK = True
except Exception:
    Vec3 = None
    _trace_ray = None
    _get_collision = None
    _BVH_OK = False

# ==================== Удержание видимости (hold) ====================
# Сглаживание «видим -> невидим» у стены: цель, которая была видна по BVH,
# остаётся «видимой» ещё VISIBLE_HOLD_SEC после пропадания прямой видимости.
# Дым НЕ перекрывается hold: _apply_visibility проверяет smoke_blocks
# отдельно и при дыме сбрасывает видимость безусловно.
VISIBLE_HOLD_SEC = 0.75
VISIBLE_HOLD_CLEAN_SEC = 0.5
_visible_hold_cache = {}   # pawn_addr -> timestamp последнего visible=True
_visible_hold_clean_ts = 0.0


def touch_visible_hold(pawn_addr: int, now: float | None = None) -> None:
    global _visible_hold_clean_ts
    if now is None:
        now = time.monotonic()
    _visible_hold_cache[int(pawn_addr)] = now
    # Чистка - не чаще раза в VISIBLE_HOLD_CLEAN_SEC: раньше на каждый
    # видимый таргет строился список ключей всего dict.
    if now - _visible_hold_clean_ts >= VISIBLE_HOLD_CLEAN_SEC:
        _visible_hold_clean_ts = now
        cutoff = now - VISIBLE_HOLD_SEC
        for k in [k for k, v in _visible_hold_cache.items() if v < cutoff]:
            try:
                del _visible_hold_cache[k]
            except Exception:
                pass


def bvh_available() -> bool:
    """Есть ли геометрия карты (BVH) для проверки видимости.

    False - карты нет в кэше (кастомные/workshop-карты в новом формате
    физики CS2 их не читает). Тогда геометрическая проверка fail-open
    (цель считается видимой), но дым всё равно учитывается в
    get_visibility/smoke_blocks.
    """
    try:
        if not _BVH_OK or Vec3 is None:
            return False
        from features.bvh import get_collision
        return bool(get_collision().valid())
    except Exception:
        return False


class _Pt3:
    """Минимальный носитель .x/.y/.z для smoke_blocks_segment."""
    __slots__ = ("x", "y", "z")

    def __init__(self, x, y, z):
        self.x = x
        self.y = y
        self.z = z


def _xyz(p):
    """(x, y, z) из Vector3/кортежа/любого объекта с полями."""
    try:
        return (float(p.x), float(p.y), float(p.z))
    except Exception:
        return (float(p[0]), float(p[1]), float(p[2]))


def bvh_line_of_sight(eye, target, tol: float = 1.5) -> bool:
    """Проверка прямой видимости по BVH-геометрии карты.

    Возвращает True, если между eye и target нет геометрии.
    Учитывает стены; стёкла/кусты не фильтруются (нет данных о материалах
    в текущем парсере) — это ограничение."""
    try:
        if not _BVH_OK or Vec3 is None or _trace_ray is None or _get_collision is None:
            return True
        if not _get_collision().valid():
            return True
        ex, ey, ez = _xyz(eye)
        tx, ty, tz = _xyz(target)
        res = _trace_ray((ex, ey, ez), (tx, ty, tz))
        if res is None:
            return True
        # res содержит dist до первого попадания
        dx = tx - ex
        dy = ty - ey
        dz = tz - ez
        total = math.sqrt(dx*dx + dy*dy + dz*dz)
        hit = float(res.get("dist", total))
        # Ит.37 (паритет с референсом bvh/VisCheckCS2-main/VisCheck.cpp):
        # их RayIntersectsTriangle требует t > EPSILON (1e-7) - треугольник
        # в начале рейки НЕ считается оклюдером (self-occlusion guard).
        # Мы стреляем из local_origin+view_offset: origin может касаться
        # геометрии карты (состояние спавна, hull на краю карты, контакт с
        # wall-геометрией) - дегенеративный хит t~0 ложно блокировал бы
        # видимость ВСЕХ целей.
        # Порог поднят 0.001 -> 1.0: камера вплотную к стене/углу может
        # оказаться ВНУТРИ геометрии (выступающий пиксель браша) и получать
        # хит в 0.1-0.9 unit на КАЖДОМ луче - это и давало ложные «невидим»
        # у цели в упор. Метр (1 unit) от глаза оклюдером не считается:
        # реальная стена между глазом и целью в этой точке неразличима
        # (цель вплотную за ней всё равно не видна на экране).
        if hit < 1.0:
            return True
        # Допуск 1.5 unit (было 5): стена вплотную к цели - это уже «цель у
        # стены», а не «видно». 5 unit давали ложное «видно» у стен.
        return hit >= total - tol
    except Exception:
        return True


# Полуширина боковых точек выборки тела (юниты). Модель игрока - hull
# 32x32; плечи/бёдра заметно шире головы, поэтому голова +-3, корпус +-8.
HEAD_SAMPLE_HALF_WIDTH = 3.0
BODY_SAMPLE_HALF_WIDTH = 8.0


def body_visibility_points(eye, head, pelvis) -> list:
    """Точки тела для BVH-LOS: центр + бока головы, груди и таза.

    Раньше проверялись только три точки по осевой линии (голова, середина,
    таз). Когда цель видна боком из-за угла/ящика, все три могут попасть в
    препятствие, хотя плечо и бедро открыты - ложное «невидим». Боковые
    точки смещены по экранной горизонтали (перпендикуляр к линии
    глаз->цель) и лежат ВНУТРИ силуэта тела.

    Возвращает список (x, y, z): до 9 точек. Пустой список - нет данных.
    """
    try:
        hx, hy, hz = _xyz(head)
    except Exception:
        return []
    head_p = (hx, hy, hz)
    if pelvis is None:
        return [head_p,
                (hx + HEAD_SAMPLE_HALF_WIDTH, hy, hz),
                (hx - HEAD_SAMPLE_HALF_WIDTH, hy, hz)]
    try:
        px, py, pz = _xyz(pelvis)
    except Exception:
        return [head_p]
    if px * px + py * py + pz * pz < 1.0:
        # ReadBytes вернул нули (сбой RPM) - таза нет.
        return [head_p]
    chest_p = ((hx + px) * 0.5, (hy + py) * 0.5, (hz + pz) * 0.5)
    pelvis_p = (px, py, pz)
    pts = [head_p, chest_p, pelvis_p]
    # Экранная горизонталь: перпендикуляр к линии глаз->цель в плоскости XY.
    try:
        ex, ey, _ez = _xyz(eye)
        dx, dy = chest_p[0] - ex, chest_p[1] - ey
        d = math.hypot(dx, dy)
    except Exception:
        d = 0.0
    if d < 1e-3:
        # Цель точно над/под глазом - бока считаем по мировой оси X.
        rx, ry = 1.0, 0.0
    else:
        rx, ry = -dy / d, dx / d
    for base, half in ((head_p, HEAD_SAMPLE_HALF_WIDTH),
                       (chest_p, BODY_SAMPLE_HALF_WIDTH),
                       (pelvis_p, BODY_SAMPLE_HALF_WIDTH * 0.85)):
        bx, by, bz = base
        pts.append((bx + rx * half, by + ry * half, bz))
        pts.append((bx - rx * half, by - ry * half, bz))
    return pts


def bvh_points_visible(eye, points) -> bool:
    """True - цель видна, если ВИДНА ХОТЯ БЫ ОДНА точка её тела.

    Точки готовит body_visibility_points (центр + бока). Любой чистый луч
    означает, что какая-то часть тела открыта - цель видима.
    Трассировка - одним батчем (`_trace_points_visibility`), как в
    compute_visibility.
    """
    try:
        if not bvh_available():
            return True
        pts = [p for p in (points or []) if p is not None]
        if not pts:
            return True
        return any(_trace_points_visibility(eye, pts))
    except Exception:
        return True


def visible_hold_active(pawn_addr: int, now: float | None = None) -> bool:
    if now is None:
        now = time.monotonic()
    ts = _visible_hold_cache.get(int(pawn_addr))
    return ts is not None and (now - ts) <= VISIBLE_HOLD_SEC


# ==================== Зональная видимость и окрас по костям ====================
# Трассировка - самая дорогая часть проверки (~60-90 мкс/луч). Схема:
#   * за пределами +-VIEW_SKIP_DEG от центра взгляда цель гарантированно
#     за кадром - лучи не нужны вовсе;
#   * ближайший к прицелу враг получает полный расчёт по костям (точный
#     частичный окрас скелета);
#   * остальные в передней полусфере - 5 точек (голова, грудь, таз и
#     плечи) с региональным окрасом;
#   * результат кэшируется на VIS_INTERVAL_SEC (~14 Гц вместо 60-80 Гц).
VIEW_SKIP_DEG = 90.0
VIS_INTERVAL_SEC = 0.07
SIMPLE_CHEST_HALF_WIDTH = 8.0

# pawn -> (tier, timestamp, visible, bone_vis)
_vis_cache = {}


def angle_to_point(eye, forward, point) -> float | None:
    """Угол (градусы) между направлением взгляда и точкой. None - нет данных."""
    try:
        ex, ey, ez = _xyz(eye)
        px, py, pz = _xyz(point)
        fx, fy, fz = forward
        dx, dy, dz = px - ex, py - ey, pz - ez
        d = math.sqrt(dx * dx + dy * dy + dz * dz)
        if d < 1e-6:
            return 0.0
        fl = math.sqrt(fx * fx + fy * fy + fz * fz)
        if fl < 1e-9:
            return None
        c = (dx * fx + dy * fy + dz * fz) / (d * fl)
        return math.degrees(math.acos(max(-1.0, min(1.0, c))))
    except Exception:
        return None


def _full_bone_visibility(eye, bones, head):
    """Видимость каждой кости отдельным лучом (ближайший к прицелу)."""
    bvis = {}
    for name, wp in bones.items():
        if name == "head" and head is not None:
            wp = head
        try:
            bvis[name] = bvh_line_of_sight(eye, wp)
        except Exception:
            bvis[name] = True
    if "head" not in bvis and head is not None:
        try:
            bvis["head"] = bvh_line_of_sight(eye, head)
        except Exception:
            bvis["head"] = True
    return bvis


def _simple_bone_visibility(eye, bones, head, pelvis):
    """5 лучей (голова, грудь, таз, плечи) -> региональная видимость костей.

    Дешевле полного расчёта в ~3 раза. Точность ниже (рука/нога получают
    видимость своего региона), зато окрас остаётся частичным и стабильным.
    """
    try:
        hx, hy, hz = _xyz(head)
    except Exception:
        return True, None
    head_p = (hx, hy, hz)

    has_pelvis = False
    try:
        px, py, pz = _xyz(pelvis)
        if px * px + py * py + pz * pz >= 1.0:
            has_pelvis = True
    except Exception:
        has_pelvis = False
    if not has_pelvis:
        px, py, pz = hx, hy, hz

    cx, cy, cz = (hx + px) * 0.5, (hy + py) * 0.5, (hz + pz) * 0.5

    # Экранная горизонталь: перпендикуляр к линии глаз->грудь в плоскости XY.
    try:
        ex, ey, _ez = _xyz(eye)
        dx, dy = cx - ex, cy - ey
        d = math.hypot(dx, dy)
    except Exception:
        d = 0.0
    if d < 1e-3:
        rx, ry = 1.0, 0.0
    else:
        rx, ry = -dy / d, dx / d

    try:
        head_v = bvh_line_of_sight(eye, head_p)
        chest_v = bvh_line_of_sight(eye, (cx, cy, cz))
        chest_l = bvh_line_of_sight(
            eye, (cx + rx * SIMPLE_CHEST_HALF_WIDTH,
                  cy + ry * SIMPLE_CHEST_HALF_WIDTH, cz))
        chest_r = bvh_line_of_sight(
            eye, (cx - rx * SIMPLE_CHEST_HALF_WIDTH,
                  cy - ry * SIMPLE_CHEST_HALF_WIDTH, cz))
        pelvis_v = bvh_line_of_sight(eye, (px, py, pz)) if has_pelvis else False
    except Exception:
        return True, None

    chest_any = bool(chest_v or chest_l or chest_r)
    # Нет данных таза - не гасим ноги: регион наследует видимость груди.
    pelvis_any = bool(pelvis_v) if has_pelvis else chest_any
    # Боковые лучи различают руки: раньше здесь стоял chest_any, который
    # уже включает оба бока, - arm_L/arm_R были тождественны chest_any.
    arm_l = bool(chest_v or chest_l)
    arm_r = bool(chest_v or chest_r)
    bone_vis = {
        "head": bool(head_v),
        "neck": bool(head_v or chest_any),
        "chest": chest_any,
        "arm_upper_L": arm_l,
        "arm_lower_L": arm_l,
        "hand_L": arm_l,
        "arm_upper_R": arm_r,
        "arm_lower_R": arm_r,
        "hand_R": arm_r,
        "pelvis": pelvis_any,
        "leg_upper_L": pelvis_any,
        "leg_lower_L": pelvis_any,
        "ankle_L": pelvis_any,
        "leg_upper_R": pelvis_any,
        "leg_lower_R": pelvis_any,
        "ankle_R": pelvis_any,
    }
    return bool(head_v or chest_any or pelvis_any), bone_vis


def compute_visibility(eye, bones, head, pelvis, tier="simple"):
    """(visible, bone_vis) для цели. bone_vis=None - кости не считались.

    Одиночная проверка (аимбот/триггер) идёт через общий батч-трассировщик
    `_trace_points_visibility` (один cffi-вызов native.trace_batch на цель
    вместо луча на точку), логика подготовки/сборки - та же, что у
    get_visibility_batch."""
    if not bvh_available():
        return True, None
    try:
        pts, kind, meta = _prepare_vis_rays(eye, bones, head, pelvis, tier)
    except Exception:
        return True, None
    if pts is None:
        # Готовая ветка (например, нет головы в simple).
        return kind
    if not pts:
        return True, None
    try:
        flags = _trace_points_visibility(eye, pts)
    except Exception:
        return True, None
    try:
        return _finish_vis_rays(flags, kind, meta)
    except Exception:
        return True, None


def smoke_blocks(eye, target, smokes, now=None) -> bool:
    """Перекрывает ли дым отрезок глаз->цель.

    Единственная точка проверки дыма для всего функционала: ESP, аим и
    триггер считают цель за смоком невидимой ВСЕГДА, независимо от
    EnableNoSmoke (дым визуально убран, но физически цель за ним не видна).
    """
    if not smokes or eye is None or target is None:
        return False
    try:
        # smoke_blocks_segment читает eye.x/target.x: кортежи (например,
        # из батч-вызова) молча давали False - нормализуем через _xyz.
        ex, ey, ez = _xyz(eye)
        tx, ty, tz = _xyz(target)
        eye_p = _Pt3(ex, ey, ez)
        tgt_p = _Pt3(tx, ty, tz)
        return bool(_calculations.smoke_blocks_segment(
            eye_p, tgt_p, smokes, _calculations.SMOKE_RADIUS, now=now))
    except Exception:
        return False


def _false_bone_vis(bones):
    """Все кости невидимы (для дыма). None - если костей нет."""
    if not bones:
        return None
    try:
        return {k: False for k in bones}
    except Exception:
        return None


def get_visibility(pawn_addr, eye, bones, head, pelvis, tier="simple",
                   smokes=None, forward=None, now=None):
    """Единая проверка видимости цели (ESP / аим / триггер).

    Возвращает (visible, bone_vis).

      * За пределами ±VIEW_SKIP_DEG от forward — visible=False без лучей
        (цель гарантированно за кадром).
      * Дым проверяется ВСЕГДА до кэша BVH: если цель за смоком — visible=False,
        все кости невидимы. Дым не перекрывается hold-логикой.
      * BVH-лучи кэшируются по адресу павна на VIS_INTERVAL_SEC. Full
        приоритетнее simple: если закэширован full, simple-запрос получает
        full без пересчёта. Если закэширован simple, а запрошен full —
        пересчитываем (full точнее).

    Потребители в одном процессе (ESP + аим) делят этот кэш и не считают
    BVH для одной цели дважды. Триггер живёт в отдельном процессе — у него
    своя копия модуля и свой кэш (ограничение multiprocessing).
    """
    if now is None:
        now = time.time()
    # Кэш BVH живёт на monotonic: перевод системных часов назад не
    # «замораживает» его. `now` (wall) нужен только дыму - timestamps смоков
    # приходят из другого процесса в стенном времени.
    mono = time.monotonic()

    # 1. Зона: за пределами ±90° лучи не нужны.
    if forward is not None and head is not None:
        try:
            a = angle_to_point(eye, forward, head)
        except Exception:
            a = None
        if a is not None and a > VIEW_SKIP_DEG:
            return False, None

    # 2. Дым — всегда, до кэша BVH.
    if smoke_blocks(eye, head, smokes, now=now):
        return False, _false_bone_vis(bones)

    # 3. BVH — кэш по павну.
    key = int(pawn_addr)
    cached = _vis_cache.get(key)
    if cached is not None and (mono - cached[1]) < VIS_INTERVAL_SEC:
        c_tier, _c_ts, c_vis, c_bvis = cached
        # full точнее simple: simple-запрос довольствуется full.
        if c_tier == "full" or tier == "simple":
            return c_vis, c_bvis

    try:
        visible, bone_vis = compute_visibility(eye, bones, head, pelvis, tier)
    except Exception:
        visible, bone_vis = True, None
    _store_vis(key, tier, mono, visible, bone_vis)
    return visible, bone_vis


def _store_vis(key, tier, now, visible, bone_vis):
    """Положить результат в общий кэш видимости с той же чисткой, что и раньше."""
    _vis_cache[key] = (tier, now, visible, bone_vis)
    if len(_vis_cache) > 64:
        cutoff = now - 5.0
        for k in [k for k, v in _vis_cache.items() if v[1] < cutoff]:
            _vis_cache.pop(k, None)
        if len(_vis_cache) > 64:
            oldest = sorted(_vis_cache.items(), key=lambda kv: kv[1][1])
            for k, _v in oldest[:len(_vis_cache) - 64]:
                _vis_cache.pop(k, None)


# ==================== Батч-видимость (нативный BVH) ====================
# Один вызов C-трассировщика на все лучи кадра сканера: вместо 30-70
# питоновских DDA-циклов под GIL (0.8-2.8 мс одним куском -> микрофриз
# рендера) - десятки микросекунд. Логика (зоны, дым, кэш, тиры) 1:1 с
# get_visibility/compute_visibility, чтобы ESP/триггер/аим видели одно и то же.

def _trace_points_visibility(eye, points):
    """Видимость списка точек одним батчем лучей: list[bool] той же длины.

    Семантика 1:1 с bvh_line_of_sight: нет BVH/нет попадания/хит ближе 1.0 ->
    True; хит до цели ближе (total - 1.5) -> False (стена).
    """
    n = len(points)
    if n == 0:
        return []
    try:
        if _get_collision is None:
            return [True] * n
        col = _get_collision()
        if not col.valid():
            return [True] * n
        bvh = col._current()
        ex, ey, ez = _xyz(eye)
    except Exception:
        return [True] * n

    try:
        from features.bvh import native
        use_native = native.available()
    except Exception:
        native = None
        use_native = False

    if not use_native:
        try:
            return [bvh_line_of_sight(eye, p) for p in points]
        except Exception:
            return [True] * n

    rays = array("d")
    ext = rays.extend
    totals = []
    t_append = totals.append
    for p in points:
        try:
            tx, ty, tz = _xyz(p)
        except Exception:
            tx = ty = tz = float("nan")
        dx = tx - ex
        dy = ty - ey
        dz = tz - ez
        t_append(math.sqrt(dx * dx + dy * dy + dz * dz))
        ext((ex, ey, ez, tx, ty, tz))
    try:
        dists = native.trace_batch(bvh, rays, n)
    except Exception:
        dists = None
    if dists is None:
        try:
            return [bvh_line_of_sight(eye, p) for p in points]
        except Exception:
            return [True] * n

    out = []
    o_append = out.append
    for d, total in zip(dists, totals):
        if d < 0.0:
            o_append(True)
        elif not math.isfinite(total):
            o_append(True)
        elif d < 1.0:
            o_append(True)
        elif d >= total - 1.5:
            o_append(True)
        else:
            o_append(False)
    return out


def _prepare_vis_rays(eye, bones, head, pelvis, tier):
    """Подготовить лучи цели: (points, kind, meta) либо (None, result, None).

    kind: "full" (meta - имена костей), "simple" (meta - has_pelvis),
    "body" (кости не переданы). result - готовый (visible, bone_vis) без лучей.
    """
    if tier == "full" and bones:
        pts = []
        names = []
        p_append = pts.append
        n_append = names.append
        try:
            items = list(bones.items())
        except Exception:
            items = []
        for name, wp in items:
            if name == "head" and head is not None:
                wp = head
            p_append(wp)
            n_append(name)
        if "head" not in names and head is not None:
            p_append(head)
            n_append("head")
        return pts, "full", names

    if bones:
        # Точная копия подготовки _simple_bone_visibility.
        try:
            hx, hy, hz = _xyz(head)
        except Exception:
            return None, (True, None), None
        head_p = (hx, hy, hz)
        has_pelvis = False
        px = py = pz = 0.0
        try:
            px, py, pz = _xyz(pelvis)
            if px * px + py * py + pz * pz >= 1.0:
                has_pelvis = True
        except Exception:
            has_pelvis = False
        if not has_pelvis:
            px, py, pz = hx, hy, hz
        cx, cy, cz = (hx + px) * 0.5, (hy + py) * 0.5, (hz + pz) * 0.5
        try:
            ex, ey, _ez = _xyz(eye)
            dx, dy = cx - ex, cy - ey
            d = math.hypot(dx, dy)
        except Exception:
            d = 0.0
        if d < 1e-3:
            rx, ry = 1.0, 0.0
        else:
            rx, ry = -dy / d, dx / d
        hw = SIMPLE_CHEST_HALF_WIDTH
        pts = [
            head_p,
            (cx, cy, cz),
            (cx + rx * hw, cy + ry * hw, cz),
            (cx - rx * hw, cy - ry * hw, cz),
        ]
        if has_pelvis:
            pts.append((px, py, pz))
        return pts, "simple", has_pelvis

    # Костей нет - как compute_visibility: точки тела (до 9) + any.
    try:
        pts = body_visibility_points(eye, head, pelvis)
    except Exception:
        pts = []
    return pts, "body", None


def _finish_vis_rays(vis, kind, meta):
    """Собрать (visible, bone_vis) из флагов видимости лучей цели."""
    if kind == "full":
        bvis = {name: bool(v) for name, v in zip(meta, vis)}
        return (any(bvis.values()) if bvis else True), bvis
    if kind == "simple":
        if not vis:
            return False, None
        head_v = bool(vis[0])
        chest_v = bool(vis[1]) if len(vis) > 1 else False
        chest_l = bool(vis[2]) if len(vis) > 2 else False
        chest_r = bool(vis[3]) if len(vis) > 3 else False
        has_pelvis = bool(meta)
        pelvis_v = bool(vis[4]) if (has_pelvis and len(vis) > 4) else False
        chest_any = bool(chest_v or chest_l or chest_r)
        pelvis_any = bool(pelvis_v) if has_pelvis else chest_any
        arm_l = bool(chest_v or chest_l)
        arm_r = bool(chest_v or chest_r)
        bone_vis = {
            "head": head_v,
            "neck": bool(head_v or chest_any),
            "chest": chest_any,
            "arm_upper_L": arm_l,
            "arm_lower_L": arm_l,
            "hand_L": arm_l,
            "arm_upper_R": arm_r,
            "arm_lower_R": arm_r,
            "hand_R": arm_r,
            "pelvis": pelvis_any,
            "leg_upper_L": pelvis_any,
            "leg_lower_L": pelvis_any,
            "ankle_L": pelvis_any,
            "leg_upper_R": pelvis_any,
            "leg_lower_R": pelvis_any,
            "ankle_R": pelvis_any,
        }
        return bool(head_v or chest_any or pelvis_any), bone_vis
    # kind == "body"
    visible = any(vis) if vis else True
    return visible, None


def get_visibility_batch(eye, items, smokes=None, forward=None, now=None):
    """Единая батч-проверка видимости целей (ESP/сканер за один вызов).

    items: последовательность (pawn_addr, bones, head, pelvis, tier).
    Возвращает list[(visible, bone_vis)] в том же порядке.

    Логика 1:1 с get_visibility: зона ±90° -> дым (всегда) -> общий кэш
    _vis_cache по павну -> один пакет BVH-лучей на все непокрытые кэшем цели.
    """
    if now is None:
        now = time.time()
    mono = time.monotonic()   # TTL _vis_cache (см. get_visibility)
    n = len(items)
    results = [None] * n
    pending = []   # (idx, key, bones, head, pelvis, tier)

    for i, item in enumerate(items):
        try:
            pawn_addr, bones, head, pelvis, tier = item
        except Exception:
            results[i] = (True, None)
            continue
        # 1. Зона: за ±VIEW_SKIP_DEG лучи не нужны.
        if forward is not None and head is not None:
            try:
                a = angle_to_point(eye, forward, head)
            except Exception:
                a = None
            if a is not None and a > VIEW_SKIP_DEG:
                results[i] = (False, None)
                continue
        # 2. Дым - всегда, до кэша BVH.
        try:
            if smoke_blocks(eye, head, smokes, now=now):
                results[i] = (False, _false_bone_vis(bones))
                continue
        except Exception:
            pass
        # 3. Общий кэш по павну.
        key = int(pawn_addr)
        cached = _vis_cache.get(key)
        if cached is not None and (mono - cached[1]) < VIS_INTERVAL_SEC:
            c_tier, _c_ts, c_vis, c_bvis = cached
            if c_tier == "full" or tier == "simple":
                results[i] = (c_vis, c_bvis)
                continue
        pending.append((i, key, bones, head, pelvis, tier))

    if not pending:
        return results

    try:
        ok_bvh = bvh_available()
    except Exception:
        ok_bvh = False
    if not ok_bvh:
        for idx, key, _bones, _head, _pelvis, tier in pending:
            try:
                _store_vis(key, tier, mono, True, None)
            except Exception:
                pass
            results[idx] = (True, None)
        return results

    # Подготовка лучей всех непокрытых целей в один плоский список.
    all_pts = []
    specs = []      # (idx, key, tier, kind, meta, start, count)
    for idx, key, bones, head, pelvis, tier in pending:
        try:
            pts, kind_or_res, meta = _prepare_vis_rays(
                eye, bones, head, pelvis, tier)
        except Exception:
            pts, kind_or_res, meta = None, (True, None), None
        if pts is None:
            # Готовая ветка (например, нет головы в simple).
            vis_res = kind_or_res
            try:
                _store_vis(key, tier, mono, vis_res[0], vis_res[1])
            except Exception:
                pass
            results[idx] = vis_res
            continue
        start = len(all_pts)
        if pts:
            all_pts.extend(pts)
        specs.append((idx, key, tier, kind_or_res, meta, start, len(pts)))

    if specs:
        try:
            flags = _trace_points_visibility(eye, all_pts)
        except Exception:
            flags = [True] * len(all_pts)
        for idx, key, tier, kind, meta, start, count in specs:
            try:
                vis_res = _finish_vis_rays(flags[start:start + count], kind, meta)
            except Exception:
                vis_res = (True, None)
            try:
                _store_vis(key, tier, mono, vis_res[0], vis_res[1])
            except Exception:
                pass
            results[idx] = vis_res

    for i in range(n):
        if results[i] is None:
            results[i] = (True, None)
    return results