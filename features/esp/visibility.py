import math
import time

from functions import calculations as _calculations

try:
    from features.bvh.math3 import Vec3
    _BVH_OK = True
except Exception:
    Vec3 = None
    _BVH_OK = False

# ==================== Удержание видимости (hold) ====================
# Сглаживание «видим -> невидим» у стены: цель, которая была видна по BVH,
# остаётся «видимой» ещё VISIBLE_HOLD_SEC после пропадания прямой видимости.
# Дым НЕ перекрывается hold: _apply_visibility проверяет smoke_blocks
# отдельно и при дыме сбрасывает видимость безусловно.
VISIBLE_HOLD_SEC = 0.75
_visible_hold_cache = {}   # pawn_addr -> timestamp последнего visible=True


def touch_visible_hold(pawn_addr: int, now: float | None = None) -> None:
    if now is None:
        now = time.time()
    _visible_hold_cache[int(pawn_addr)] = now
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
        if not _BVH_OK or Vec3 is None:
            return True
        from features.bvh import trace_ray, get_collision
        if not get_collision().valid():
            return True
        ex, ey, ez = _xyz(eye)
        tx, ty, tz = _xyz(target)
        res = trace_ray((ex, ey, ez), (tx, ty, tz))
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
    """
    try:
        if not bvh_available():
            return True
        pts = [p for p in (points or []) if p is not None]
        if not pts:
            return True
        for p in pts:
            if bvh_line_of_sight(eye, p):
                return True
        return False
    except Exception:
        return True


def visible_hold_active(pawn_addr: int, now: float | None = None) -> bool:
    if now is None:
        now = time.time()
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
    bone_vis = {
        "head": bool(head_v),
        "neck": bool(head_v or chest_any),
        "chest": chest_any,
        "arm_upper_L": bool(chest_any or chest_l),
        "arm_lower_L": bool(chest_any or chest_l),
        "hand_L": bool(chest_any or chest_l),
        "arm_upper_R": bool(chest_any or chest_r),
        "arm_lower_R": bool(chest_any or chest_r),
        "hand_R": bool(chest_any or chest_r),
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
    """(visible, bone_vis) для цели. bone_vis=None - кости не считались."""
    if not bvh_available():
        return True, None
    if not bones:
        pts = body_visibility_points(eye, head, pelvis)
        return bvh_points_visible(eye, pts), None
    if tier == "full":
        bvis = _full_bone_visibility(eye, bones, head)
        return (any(bvis.values()) if bvis else True), bvis
    return _simple_bone_visibility(eye, bones, head, pelvis)


def smoke_blocks(eye, target, smokes, now=None) -> bool:
    """Перекрывает ли дым отрезок глаз->цель.

    Единственная точка проверки дыма для всего функционала: ESP, аим и
    триггер считают цель за смоком невидимой ВСЕГДА, независимо от
    EnableNoSmoke (дым визуально убран, но физически цель за ним не видна).
    """
    if not smokes or target is None:
        return False
    try:
        return bool(_calculations.smoke_blocks_segment(
            eye, target, smokes, _calculations.SMOKE_RADIUS, now=now))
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
    if cached is not None and (now - cached[1]) < VIS_INTERVAL_SEC:
        c_tier, _c_ts, c_vis, c_bvis = cached
        # full точнее simple: simple-запрос довольствуется full.
        if c_tier == "full" or tier == "simple":
            return c_vis, c_bvis

    try:
        visible, bone_vis = compute_visibility(eye, bones, head, pelvis, tier)
    except Exception:
        visible, bone_vis = True, None
    _vis_cache[key] = (tier, now, visible, bone_vis)
    if len(_vis_cache) > 64:
        cutoff = now - 5.0
        for k in [k for k, v in _vis_cache.items() if v[1] < cutoff]:
            _vis_cache.pop(k, None)
        if len(_vis_cache) > 64:
            oldest = sorted(_vis_cache.items(), key=lambda kv: kv[1][1])
            for k, _v in oldest[:len(_vis_cache) - 64]:
                _vis_cache.pop(k, None)
    return visible, bone_vis