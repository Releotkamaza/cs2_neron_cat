import math
import os
import time
import threading
import weakref

from features import spectator as _spec
from features.bvh.map_loader import LOADER


# Кэш карты (конвексная оболочка геометрии + границы). Считается один раз на конкретный BVH; при
# смене карты (новый LOADER.bvh) пересчитывается.

# Цвета по командам (как в игре): CT - синий, T - оранжевый.
_TEAM_COLORS = {
    3: "#00AAFF",   # Counter-Terrorists
    2: "#FF6A1A",   # Terrorists
}
_LOCAL_COLOR = "#9D5CFF"
_TEAMMATE_COLOR = "#FFFFFF"   # тиммейты - белым (по требованию пользователя)
_ENEMY_FALLBACK = "#FF5A5A"
_VIEW_RADIUS_UNITS = 900.0   # базовый радиус обзорного радара при zoom=1

# Повторный discovery (поиск имени карты из процесса + VPK) при отсутствующем BVH: не каждый кадр
# рендер-потока, а не чаще раза в 2 c. main.py тикает ensure_map_loaded() сам раз в 5…
_DISCOVERY_RETRY_SECS = 2.0
_last_discovery_probe = 0.0


def _try_load_bvh():
    global _last_discovery_probe
    try:
        if getattr(LOADER, "bvh", None) is not None:
            return LOADER.bvh
        # Без BVH: повторный discovery — не чаще раза в _DISCOVERY_RETRY_SECS (самовостановление после
        # смены карты / докачки контента), а не каждый кадр рендера.
        now = time.time()
        if now - _last_discovery_probe < _DISCOVERY_RETRY_SECS:
            return None
        _last_discovery_probe = now
        try:
            from features import bvh as bvh_mod
            if hasattr(bvh_mod, "ensure_map_loaded"):
                try:
                    bvh_mod.ensure_map_loaded()
                except Exception:
                    pass
        except Exception:
            pass
        try:
            # Только имя карты. БЕЗ load_map(): распаковка BVH-pickle (11-45 МБ) держит GIL на секунды -
            # оверлей встаёт, а выход приложения задерживается на 10-30 c.
            LOADER.get_map_name_from_process()
        except Exception:
            pass
        return getattr(LOADER, "bvh", None)
    except Exception:
        return None


def _convex_hull(points):
    pts = sorted(set(points))
    if len(pts) <= 1:
        return pts
    lower = []
    for p in pts:
        while len(lower) >= 2 and (lower[-1][0] - lower[-2][0]) * (p[1] - lower[-2][1]) - \
                (lower[-1][1] - lower[-2][1]) * (p[0] - lower[-2][0]) <= 0:
            lower.pop()
        lower.append(p)
    upper = []
    for p in reversed(pts):
        while len(upper) >= 2 and (upper[-1][0] - upper[-2][0]) * (p[1] - upper[-2][1]) - \
                (upper[-1][1] - upper[-2][1]) * (p[0] - upper[-2][0]) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def _map_hull_and_bounds():
    bvh = _try_load_bvh()
    if bvh is None:
        return None, None
    # Кэш НА ОБЪЕКТЕ BVH (движется вместе с ним, GC-ится вместе, нет
    # id(bvh)-reuse, нет неограниченного роста модульного dict).
    hull = getattr(bvh, "_radar_hull", None)
    bounds = getattr(bvh, "_radar_bounds", None)
    if hull is not None or bounds is not None:
        return hull, bounds

    tris = getattr(bvh, "triangles", [])
    n = len(tris)

    # Ограниченная (bounded) выборка треугольников -> O(MAX_HULL_TRIS) независимо от размера карты:
    # оверлей-поток больше НЕ блокируется на ~секунды при смене карты (старый код проходил…
    MAX_HULL_TRIS = 12000
    step = max(1, n // MAX_HULL_TRIS) if n else 1
    pts = []
    minx = miny = 10 ** 12
    maxx = maxy = -10 ** 12
    try:
        for i in range(0, n, step):
            t = tris[i]
            for v in (t.v0, t.v1, t.v2):
                x = float(v.x)
                y = float(v.y)
                pts.append((x, y))
                if x < minx: minx = x
                if y < miny: miny = y
                if x > maxx: maxx = x
                if y > maxy: maxy = y
    except Exception:
        hull, bounds = None, None
        try:
            bvh._radar_hull = hull
            bvh._radar_bounds = bounds
        except Exception:
            pass
        return hull, bounds

    if not pts or minx > maxx or miny > maxy:
        hull, bounds = None, None
    else:
        try:
            hull = _convex_hull(pts)
        except Exception:
            hull = None
        bounds = (minx, miny, maxx, maxy)

    try:
        bvh._radar_hull = hull
        bvh._radar_bounds = bounds
    except Exception:
        pass
    return hull, bounds


# --- ЦВЕТ: как у glow (те же цвета, что в игре) ---
def _rgb_to_hex(r, g, b):
    """(0..1, 0..1, 0..1) -> '#RRGGBB'."""
    try:
        return "#%02X%02X%02X" % (max(0, min(255, int(r * 255))),
                                   max(0, min(255, int(g * 255))),
                                   max(0, min(255, int(b * 255))))
    except Exception:
        return "#FF5A5A"


def _player_color(ent):
    """HEX-цвет игрока "как в игре" (палитра из 5 цветов) или None.

    В CS2 у каждого игрока в команде свой цвет (голубой/зелёный/жёлтый/
    оранжевый/фиолетовый) - он хранится в контроллере игрока
    (m_iCompTeammateColor) и виден в игре на миникарте и в табло.
    Источник: features/playercolor.py."""
    try:
        from features import playercolor as _pc
        idx = int(getattr(ent, "pcolor", -1))
        return _pc.color_hex(idx)
    except Exception:
        return None


def _entity_color(Options, ent, is_enemy):
    """HEX-цвет точки на радаре.

    Приоритет:
      1) цвет игрока в игре (палитра 5 цветов, m_iCompTeammateColor) -
         именно его игрок видит в игре на этом игроке;
      2) если цвета в игре нет - логика glow (Team / Health / Custom)
         с настройками GlowEnemyColor / GlowAllyColor.

    Возвращаем строку '#RRGGBB', а НЕ кортеж: цвет для отрисовки должен
    браться через pme.get_color() (как все остальные цвета панели). 'Сырой'
    кортеж (r,g,b,a) pyMeow конвертирует неверно - линия выходила невидимой
    (враги 'пропадали')."""
    pc = _player_color(ent)
    if pc:
        return pc
    try:
        from features.glow import _glow_color
        mode = str(Options.get("GlowMode", "Team") or "Team")
        c_enemy = str(Options.get("GlowEnemyColor", "#5AFF55") or "#5AFF55")
        c_ally = str(Options.get("GlowAllyColor", "#FF5555") or "#FF5555")
        hp = int(getattr(ent, "health", 100) or 100)
        team = int(getattr(ent, "team", 0) or 0)
        r, g, b = _glow_color(mode, hp, team, is_enemy, c_enemy, c_ally)
        return _rgb_to_hex(r, g, b)
    except Exception:
        try:
            return _team_color(int(getattr(ent, "team", 0) or 0))
        except Exception:
            return None


def _flip_frame(Options, x, y, yaw):
    """Отразить точку и угол в системе карты (калибровка под игру).

    Отражение по X переворачивает и направление: угол θ -> 180-θ,
    по Y: θ -> -θ. Применяется ко ВСЕМУ (карта, точки, стрелки, игрок),
    поэтому карта и маркеры остаются согласованы."""
    try:
        fx = -1.0 if bool(Options.get("RadarFlipX", False)) else 1.0
        fy = -1.0 if bool(Options.get("RadarFlipY", False)) else 1.0
        if fx < 0.0:
            yaw = 180.0 - yaw
        if fy < 0.0:
            yaw = -yaw
        return x * fx, y * fy, yaw
    except Exception:
        return x, y, yaw


def _facing_dir(yaw, player_yaw=0.0, rotate=False):
    """Направление взгляда сущности в экранных координатах панели.

    В СИСТЕМЕ КАРТЫ: если карта повёрнута вместе с игроком (RadarRotate),
    угол берём относительный (entity_yaw - player_yaw), иначе - абсолютный.
    Иначе стрелка «смотрит» в другую сторону, чем нарисованная карта."""
    try:
        a = math.radians(float(yaw) - (float(player_yaw) if rotate else 0.0))
        if rotate:
            # Карта повёрнута вместе с игроком: "вперёд" = вверх панели.
            return math.sin(a), -math.cos(a)
        # Север вверх: world +X -> вправо, world +Y -> вверх.
        return math.cos(a), -math.sin(a)
    except Exception:
        return 0.0, -1.0


def _valid_yaw(yaw):
    """Корректный угол взгляда? (NaN/inf/мусор -> нет)."""
    try:
        v = float(yaw)
        if not math.isfinite(v):
            return False
        if abs(v) > 1000.0:
            return False
        return True
    except Exception:
        return False


def _draw_arrow(pme, x, y, dx, dy, col, length=10.0, half=4.0):
    """Равнобедренный треугольник-стрелка: вершина - направление взгляда,
    основание - сзади (широкой стороной к игроку).

    Рисуется ТРЕМЯ ЛИНИЯМИ: pme.draw_triangle в этой сборке pyMeow не
    рисует (вызов проходит без ошибки, но на экране ничего нет) - проверено
    на живом оверлее. Контур треугольника из draw_line рисуется всегда."""
    try:
        # Центрируем треугольник на (x, y): раньше основание было в позиции, а остриё на length впереди -
        # маркер уезжал вперёд от фактической точки.
        hx, hy = dx * length * 0.5, dy * length * 0.5
        ex = x + hx
        ey = y + hy
        bx = x - hx
        by = y - hy
        px, py = -dy, dx            # перпендикуляр к направлению
        a1x, a1y = bx + px * half, by + py * half
        a2x, a2y = bx - px * half, by - py * half
        pme.draw_line(int(ex), int(ey), int(a1x), int(a1y), col, thick=1)
        pme.draw_line(int(a1x), int(a1y), int(a2x), int(a2y), col, thick=1)
        pme.draw_line(int(a2x), int(a2y), int(ex), int(ey), col, thick=1)
    except Exception:
        try:
            pme.draw_line(int(x), int(y), int(x + dx * length),
                          int(y + dy * length), col, thick=1)
        except Exception:
            pass


def _clip_seg(x1, y1, x2, y2, xmin, ymin, xmax, ymax):
    """Отсечение отрезка по прямоугольнику (Cohen-Sutherland).

    Без этого линии карты вылезают за пределы панели радара.

    Коды концов считаются ВСТРОЕННО, без вложенной функции: раньше на каждый
    отрезок кадра создавался новый объект функции-замыкания `_code` (сотни
    штук за кадр), что давало лишние аллокации и паузы сборщика мусора."""
    try:
        c1 = 0
        if x1 < xmin:
            c1 |= 1
        elif x1 > xmax:
            c1 |= 2
        if y1 < ymin:
            c1 |= 4
        elif y1 > ymax:
            c1 |= 8
        c2 = 0
        if x2 < xmin:
            c2 |= 1
        elif x2 > xmax:
            c2 |= 2
        if y2 < ymin:
            c2 |= 4
        elif y2 > ymax:
            c2 |= 8
        for _ in range(16):
            if not (c1 | c2):
                return (x1, y1, x2, y2)
            if c1 & c2:
                return None
            c = c1 or c2
            if c & 8:
                x = x1 + (x2 - x1) * (ymax - y1) / (y2 - y1)
                y = ymax
            elif c & 4:
                x = x1 + (x2 - x1) * (ymin - y1) / (y2 - y1)
                y = ymin
            elif c & 2:
                y = y1 + (y2 - y1) * (xmax - x1) / (x2 - x1)
                x = xmax
            else:
                y = y1 + (y2 - y1) * (xmin - x1) / (x2 - x1)
                x = xmin
            if c == c1:
                x1, y1 = x, y
                c1 = 0
                if x1 < xmin:
                    c1 |= 1
                elif x1 > xmax:
                    c1 |= 2
                if y1 < ymin:
                    c1 |= 4
                elif y1 > ymax:
                    c1 |= 8
            else:
                x2, y2 = x, y
                c2 = 0
                if x2 < xmin:
                    c2 |= 1
                elif x2 > xmax:
                    c2 |= 2
                if y2 < ymin:
                    c2 |= 4
                elif y2 > ymax:
                    c2 |= 8
        return None
    except Exception:
        return None

def _team_color(team):
    try:
        return _TEAM_COLORS.get(int(team))
    except Exception:
        return None


# КАРТА: контур геометрии BVH ("чертёж" карты) -> отрезки в мировых координатах Зачем: выпуклая
# оболочка (hull) - просто многоугольник вокруг геометрии, карту по нему не узнать.
_MAP_PICTURE_PX = 384
_MAP_PICTURE_PX_COARSE = 128
_MAP_PICTURE_MAX_TRIS = 800000     # потолок растеризации (шаг по треугольникам)
_MAP_WALL_MIN_ZSPAN = 16.0         # мин. разброс по Z, чтобы считать геометрию стеной
_MAP_INDEX_CELL = 256.0            # размер ячейки пространственного индекса
_picture_threads = {}


def _raster_boundary(img, minx, miny, sx, sy, mask=None):
    """Граничные рёбра occupancy-растра -> отрезки в мировых координатах.

    Растр: img[y][x] != 0 - занято. Ребро между соседними клетками есть
    там, где одна занята, а другая нет. Горизонтальные и вертикальные
    прогоны объединяются в один отрезок (иначе на каждый пиксель - свой
    draw_line, и кадр дорожает).
    """
    try:
        px = img.load()
        n = img.size[0]
        mpx = None
        if mask is not None:
            try:
                mpx = mask.load()
            except Exception:
                mpx = None

        def _reachable(mx, my):
            """Точка рядом с достижимой (проходимой) областью?"""
            if mpx is None:
                return True
            try:
                ix = int((mx - minx) / sx)
                iy = int(n - (my - miny) / sy)
                for dy in (-1, 0, 1):
                    for dx in (-1, 0, 1):
                        jx, jy = ix + dx, iy + dy
                        if 0 <= jx < n and 0 <= jy < n and mpx[jx, jy]:
                            return True
                return False
            except Exception:
                return True

        segs = []
        # горизонтальные рёбра: между строками y и y+1
        for y in range(n - 1):
            start = None
            for x in range(n):
                edge = (px[x, y] > 0) != (px[x, y + 1] > 0)
                if edge and start is None:
                    start = x
                elif not edge and start is not None:
                    _mx = minx + (start + x) * 0.5 * sx
                    _my = miny + (n - y) * sy
                    if _reachable(_mx, _my):
                        segs.append((minx + start * sx, miny + (n - y) * sy,
                                      minx + x * sx, miny + (n - y) * sy))
                    start = None
            if start is not None:
                _mx = minx + (start + n) * 0.5 * sx
                _my = miny + (n - y) * sy
                if _reachable(_mx, _my):
                    segs.append((minx + start * sx, miny + (n - y) * sy,
                                 minx + n * sx, miny + (n - y) * sy))
        # вертикальные рёбра: между столбцами x и x+1
        for x in range(n - 1):
            start = None
            for y in range(n):
                edge = (px[x, y] > 0) != (px[x + 1, y] > 0)
                if edge and start is None:
                    start = y
                elif not edge and start is not None:
                    _mx = minx + (x + 1) * sx
                    _my = miny + (n - (start + y) * 0.5) * sy
                    if _reachable(_mx, _my):
                        segs.append((minx + (x + 1) * sx, miny + (n - start) * sy,
                                      minx + (x + 1) * sx, miny + (n - y) * sy))
                    start = None
            if start is not None:
                _mx = minx + (x + 1) * sx
                _my = miny + (n - (start + n) * 0.5) * sy
                if _reachable(_mx, _my):
                    segs.append((minx + (x + 1) * sx, miny + (n - start) * sy,
                                 minx + (x + 1) * sx, miny))
        return segs
    except Exception:
        return []


def _build_map_picture(bvh):
    """Построить 'чертёж' карты из геометрии BVH (в фоновом потоке)."""
    try:
        from PIL import Image, ImageDraw
    except Exception:
        return None
    try:
        tris = getattr(bvh, "triangles", [])
        o = getattr(bvh, "origin", None)
        cmin = getattr(bvh, "cmin", None)
        cmax = getattr(bvh, "cmax", None)
        cell = float(getattr(bvh, "cell_size", 32.0) or 32.0)
        if not tris or o is None or cmin is None or cmax is None:
            return None
        minx = o.x + cmin[0] * cell
        maxx = o.x + (cmax[0] + 1) * cell
        miny = o.y + cmin[1] * cell
        maxy = o.y + (cmax[1] + 1) * cell
        if not (maxx > minx and maxy > miny):
            return None
        n = _MAP_PICTURE_PX
        sx = (maxx - minx) / n
        sy = (maxy - miny) / n
        img = Image.new("L", (n, n), 0)
        draw = ImageDraw.Draw(img)
        # Маска ДОСТИЖИМОЙ области: плоская геометрия (полы/потолки, разброс по Z ~0) - её проекция =
        # footprint проходимой части карты.
        floor_img = Image.new("L", (n, n), 0)
        floor_draw = ImageDraw.Draw(floor_img)
        step = max(1, len(tris) // _MAP_PICTURE_MAX_TRIS)
        _chunk = 0
        # Индексный проход, а не tris[::step]: для flat-кэша срез материализовал бы все ~1.15M
        # Triangle-объектов разом (GIL-пик), а так они создаются порциями между sleep'ами.
        flat = getattr(bvh, "_flat", None)
        for _ti in range(0, len(tris), step):
            try:
                if flat is not None:
                    k = _ti * 9
                    ax, ay, az = flat[k], flat[k + 1], flat[k + 2]
                    bx, by, bz = flat[k + 3], flat[k + 4], flat[k + 5]
                    cx, cy, cz = flat[k + 6], flat[k + 7], flat[k + 8]
                else:
                    t = tris[_ti]
                    ax, ay, az = t.v0.x, t.v0.y, t.v0.z
                    bx, by, bz = t.v1.x, t.v1.y, t.v1.z
                    cx, cy, cz = t.v2.x, t.v2.y, t.v2.z
                # Только ВЕРТИКАЛЬНАЯ геометрия (стены): у полов/потолков разброс по Z ~0, и их проекция заливала
                # бы карту сплошным прямоугольником (видно было только внешний контур).
                zs = (az, bz, cz)
                pts = [
                    ((ax - minx) / sx, n - (ay - miny) / sy),
                    ((bx - minx) / sx, n - (by - miny) / sy),
                    ((cx - minx) / sx, n - (cy - miny) / sy),
                ]
                if (max(zs) - min(zs)) < _MAP_WALL_MIN_ZSPAN:
                    try:
                        floor_draw.polygon(pts, fill=255)
                    except Exception:
                        pass
                    continue
                draw.polygon(pts, fill=255)
            except Exception:
                pass
            # Пауза каждые ~15 тыс. треугольников: отдаём GIL рендер-потоку, иначе оверлей встаёт на всё время
            # сборки (и выход приложения ждёт завершения потока).
            _chunk += 1
            if _chunk >= 15000:
                _chunk = 0
                time.sleep(0.004)
        segs = _raster_boundary(img, minx, miny, sx, sy, mask=floor_img)
        if not segs:
            return None
        # грубая версия ( downsample растра ) - для режима "вся карта".
        nc = _MAP_PICTURE_PX_COARSE
        try:
            small = img.resize((nc, nc), Image.BOX)
            sxc = (maxx - minx) / nc
            syc = (maxy - miny) / nc
            coarse = _raster_boundary(small, minx, miny, sxc, syc)
        except Exception:
            coarse = segs
        # пространственный индекс по сегментам (для отсева по кадру)
        index = {}
        for i, s in enumerate(segs):
            cx = int(math.floor(((s[0] + s[2]) * 0.5) / _MAP_INDEX_CELL))
            cy = int(math.floor(((s[1] + s[3]) * 0.5) / _MAP_INDEX_CELL))
            index.setdefault((cx, cy), []).append(i)
        return {
            "segs": segs,
            "coarse": coarse,
            "index": index,
            "cell": _MAP_INDEX_CELL,
            "bounds": (minx, miny, maxx, maxy),
        }
    except Exception:
        return None


# --- кэш картинки карты (лёгкий, без BVH) ---
# Распаковка BVH-pickle (11-45 МБ) держит GIL на 2-15 c и вешает ВЕСЬ оверлей. Радару BVH не нужен
# - нужны только отрезки карты.
_PICTURE_CACHE_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "cache", "geometry"))
_map_name_cache = {"name": None, "ts": 0.0}
_picture_mem = {"name": None, "pic": None}
_picture_geo_check = {"name": None, "ts": 0.0, "stamp": None}
# Кэш экранных отрезков карты (после аффинного перехода и отсечения по панели).
_seg_cache = {"key": None, "segs": ()}
# Существование файла лёгкого кэша проверяем при смене карты, а не каждый кадр: раньше это был
# лишний syscall (os.path.exists) в горячем пути радара.
_pic_file_ok = {"name": None, "ok": False}
_radar_dbg = {"segs": 0, "cache": 0,          # ESP-LAG-DBG
              "py_sum": 0.0, "py_max": 0.0,   # ESP-LAG-DBG
              "drw_sum": 0.0, "drw_max": 0.0,  # ESP-LAG-DBG
              "pic_sum": 0.0, "pic_max": 0.0,  # ESP-LAG-DBG
              "rebuilds": 0, "frames": 0, "tex": 0}  # ESP-LAG-DBG
# Текстура карты для режима "вся карта" (см. _map_texture).
_tex_cache = {"key": None, "tex": None}
_state_log_ts = 0.0
_radar_stats = {"seen": 0, "drawn": 0}


def _geometry_stamp(map_name):
    """Идентичность BVH-кэша, из которого собран контур карты.

    (mtime_ns, size) файла cache/geometry/<map>.pkl: при пересборке
    геометрии (новая версия карты/workshop-предмета) файл атомарно
    заменяется, поэтому отпечаток меняется. None - кэша на диске нет
    (сверить не с чем)."""
    try:
        p = os.path.join(_PICTURE_CACHE_DIR, "%s.pkl" % str(map_name).lower())
        st = os.stat(p)
        return [int(st.st_mtime_ns), int(st.st_size)]
    except Exception:
        return None


def _picture_geo_ok(pic, map_name):
    """Контур построен из ТОЙ ЖЕ геометрии, что лежит в кэше сейчас?

    Контур - производная BVH: после пересборки геометрии старый
    <map>_radar.pkl показывает другую карту. Старые контуры без поля
    "geo" считаем устаревшими, если геометрия на диске есть: они будут
    перестроены один раз и получат отпечаток.
    """
    if not isinstance(pic, dict):
        return False
    cur = _geometry_stamp(map_name)
    if cur is None:
        return True
    return pic.get("geo") == cur


def _picture_mem_fresh(map_name, pic):
    """Быстрая проверка контура в памяти (stat не чаще раза в секунду)."""
    try:
        now = time.time()
        c = _picture_geo_check
        if c["name"] != map_name or (now - c["ts"]) > 1.0:
            c["name"] = map_name
            c["ts"] = now
            c["stamp"] = _geometry_stamp(map_name)
        cur = c["stamp"]
        if cur is None:
            return True
        return isinstance(pic, dict) and pic.get("geo") == cur
    except Exception:
        return True


def _picture_cache_path(map_name):
    return os.path.join(_PICTURE_CACHE_DIR, "%s_radar.pkl" % str(map_name).lower())


def _load_picture_cache(map_name):
    """Картинка карты из лёгкого кэша (None - нет/битый/устаревший)."""
    try:
        p = _picture_cache_path(map_name)
        if not os.path.exists(p):
            return None
        import pickle
        with open(p, "rb") as f:
            data = pickle.load(f)
        if isinstance(data, dict) and data.get("segs"):
            if not _picture_geo_ok(data, map_name):
                return None
            return data
        return None
    except Exception:
        return None


def _save_picture_cache(map_name, pic):
    try:
        import pickle
        os.makedirs(_PICTURE_CACHE_DIR, exist_ok=True)
        p = _picture_cache_path(map_name)
        tmp = p + ".tmp"
        # "geo" - отпечаток геометрии: контур действителен, пока тот же
        # BVH-кэш. Пишем копию, чтобы не менять объект в памяти.
        payload = dict(pic)
        payload["geo"] = _geometry_stamp(map_name)
        with open(tmp, "wb") as f:
            pickle.dump(payload, f, protocol=4)
        os.replace(tmp, p)
        return True
    except Exception:
        return False


def _picture_cache_path_safe(map_name):
    """Путь к файлу лёгкого кэша (None - карта неизвестна/файла нет)."""
    try:
        if not map_name:
            return None
        p = _picture_cache_path(map_name)
        return p if os.path.exists(p) else None
    except Exception:
        return None


def _ensure_picture_cache_saved(pic):
    """Дописать лёгкий кэш карты, если его нет на диске.

    Нужно для сценария "чистой машины" и для восстановления после удаления
    кэша: BVH уже в памяти, картинка собрана, но файла нет - без этого
    после перезапуска радар снова не поедет (кэш не восстанавливается)."""
    try:
        if pic is None:
            return False
        mn = _current_map_name()
        if not mn:
            return False
        if _picture_cache_path_safe(mn):
            return True
        return _save_picture_cache(mn, pic)
    except Exception:
        return False


def cache_status():
    """Состояние кэша карт: (сколько карт в кэше, кэш текущей карты есть?).

    Для GUI: показывать пользователю, что кэш построен и радар готов."""
    try:
        names = set()
        if os.path.isdir(_PICTURE_CACHE_DIR):
            for f in os.listdir(_PICTURE_CACHE_DIR):
                if f.endswith("_radar.pkl"):
                    names.add(f[:-len("_radar.pkl")])
        cur = None
        try:
            cur = str(_current_map_name() or "").lower()
        except Exception:
            cur = None
        cur_ok = bool(cur) and cur in names
        return len(names), cur, cur_ok
    except Exception:
        return 0, None, False


def current_picture():
    """Картинка карты для ТЕКУЩЕЙ карты (из памяти или лёгкого кэша).

    None - карты нет (лобби: карта не загружена) или картинка не готова.

    ВАЖНО: если лёгкого кэша нет, картинку надо построить - иначе на чистой
    машине радар не поедет никогда (замкнутый круг: картинку строит
    render_radar, а render_radar вызывается только когда картинка уже
    есть). Поэтому здесь поднимаем BVH (неблокирующе, сборка в фоне) и
    просим построить картинку; когда она готова - она уйдёт в кэш."""
    try:
        mn = _current_map_name()
        if not mn:
            return None
        if _picture_mem["name"] == mn and _picture_mem["pic"] is not None:
            pic = _picture_mem["pic"]
            if _picture_mem_fresh(mn, pic):
                return pic
            # Геометрия пересобрана - старый контур больше не про эту
            # карту. Сбрасываем и идём по обычному пути (диск/пересборка).
            _picture_mem["name"] = None
            _picture_mem["pic"] = None
        pic = _load_picture_cache(mn)
        if pic is not None:
            _picture_mem["name"] = mn
            _picture_mem["pic"] = pic
            return pic
        # Кэша нет - строим картинку (в фоне, без блокировки оверлея). Загрузчик поднимает геометрию
        # только когда она помечена как нужная (need_bvh) - иначе BVH так и не появится.
        try:
            from features.bvh.map_loader import LOADER as _LD
            _LD.set_needed(True, owner="radar")
        except Exception:
            pass
        try:
            bvh = _try_load_bvh()
            if bvh is not None:
                _ensure_map_picture(bvh)
        except Exception:
            pass
        return None
    except Exception:
        return None


def _current_map_name(max_age=2.0):
    """Имя текущей карты (из памяти игры) с TTL-кэшем: не дёргаем каждый кадр."""
    now = time.time()
    if _map_name_cache["name"] and (now - _map_name_cache["ts"]) < max_age:
        return _map_name_cache["name"]
    try:
        name = LOADER.get_map_name_from_process()
    except Exception:
        name = None
    if name:
        _map_name_cache["name"] = name
        _map_name_cache["ts"] = now
    return name


def _ensure_map_picture(bvh):
    """Картинка карты: кэш на объекте BVH, сборка - в фоновом потоке.

    Сборка занимает ~1-3 c (растеризация геометрии), поэтому в рендер-потоке
    она недопустима: запускаем поток и возвращаем None, пока готово не выйдет.
    Ключ кэша потоков - id(bvh) (сам BVH в dict не держим - это сотни МБ RAM),
    но через weakref проверяем, что запись ещё про тот же объект: id может
    переиспользоваться после смены карты.
    """
    try:
        pic = getattr(bvh, "_radar_picture", None)
        if pic is not None:
            # Картинка уже собрана в памяти - но файла кэша на диске может не быть (его удалили, или чистая
            # машина): дописываем, иначе после перезапуска радар снова не поедет.
            try:
                _ensure_picture_cache_saved(pic)
            except Exception:
                pass
            return pic
        key = id(bvh)
        prev = _picture_threads.get(key)
        if prev is not None:
            _thread, ref = prev
            if ref() is bvh and _thread.is_alive():
                return None        # уже собираем для этого BVH
            _picture_threads.pop(key, None)
        # Отрицательный мемоар: сборка не удалась — не плодим потоки каждый
        # кадр, повторяем не чаще раза в 30 с.
        failed_ts = getattr(bvh, "_radar_picture_failed_ts", 0.0)
        if failed_ts and (time.time() - failed_ts) < 30.0:
            return None

        def _worker():
            try:
                pic = _build_map_picture(bvh)
                if pic:
                    bvh._radar_picture = pic
                    try:
                        _mn = _current_map_name()
                        if _mn:
                            _save_picture_cache(_mn, pic)
                            _picture_mem["name"] = _mn
                            _picture_mem["pic"] = pic
                    except Exception:
                        pass
                else:
                    bvh._radar_picture_failed_ts = time.time()
            except Exception:
                try:
                    bvh._radar_picture_failed_ts = time.time()
                except Exception:
                    pass
            finally:
                cur = _picture_threads.get(key)
                if cur is not None and cur[0] is threading.current_thread():
                    _picture_threads.pop(key, None)
        t = threading.Thread(target=_worker, name="radar-picture", daemon=True)
        _picture_threads[key] = (t, weakref.ref(bvh))
        t.start()
        return None
    except Exception:
        return None


def _picture_segments(pic, wx0, wy0, wx1, wy1, coarse=False, min_len=0.0):
    """Отрезки карты, попавшие в мировой прямоугольник (wx0..wx1, wy0..wy1).

    min_len - отбрасывать короткие отрезки (мелкие детали карты, которые
    засоряют панель и мешают читать обстановку)."""
    try:
        segs = pic["coarse"] if coarse else pic["segs"]
        if coarse:
            # грубая версия без индекса - отсев построчно.
            out = []
            for s in segs:
                if (s[0] < wx1 and s[2] > wx0 and s[1] < wy1 and s[3] > wy0):
                    out.append(s)
            return out
        cell = pic["cell"]
        idx = pic["index"]
        out = []
        cx0 = int(math.floor(wx0 / cell))
        cx1 = int(math.floor(wx1 / cell))
        cy0 = int(math.floor(wy0 / cell))
        cy1 = int(math.floor(wy1 / cell))
        for cx in range(cx0, cx1 + 1):
            for cy in range(cy0, cy1 + 1):
                for i in idx.get((cx, cy), ()):
                    out.append(segs[i])
        if min_len > 0.0:
            out = [sg for sg in out
                   if (sg[2] - sg[0]) ** 2 + (sg[3] - sg[1]) ** 2 >= min_len * min_len]
        return out
    except Exception:
        return []


def _map_texture(pme, pic, size, fx=1.0, fy=1.0):
    """Карта как ОДНА текстура панели (режим "вся карта").

    В режиме "вся карта" переход мир->экран постоянен, поэтому чертёж можно
    отрисовать в пиксельный растр панели один раз: кадр получает один
    draw_texture вместо ~1400 draw_line (это ~1.8 мс и ~1400 вызовов Python
    в кадре). Размер текстуры равен размеру панели, масштаб 1:1, поэтому
    растр рисуется без интерполяции - картинка не мылится.

    None - текстуру сделать не удалось (нет PIL/pyMeow) - тогда радар
    рисует карту отрезками, как раньше.
    """
    try:
        _b = pic["bounds"]
        key = (id(pic), int(size), float(fx), float(fy), _b)
        if _tex_cache["key"] == key:
            return _tex_cache["tex"]
    except Exception:
        return None
    tex = None
    try:
        from PIL import Image, ImageDraw
        minx, miny, maxx, maxy = _b
        size = int(size)
        scale = (size - 16.0) / max(1.0, max(maxx - minx, maxy - miny))
        refx = (minx + maxx) / 2.0
        refy = (miny + maxy) / 2.0
        cx = cy = size // 2
        # Тот же отсев мелких отрезков, что и в векторном пути.
        _cell = max(maxx - minx, maxy - miny) / float(_MAP_PICTURE_PX)
        _min2 = (_cell * 4.5) ** 2
        # Тот же аффинный переход, что и для draw_line (см. render_radar).
        _a = scale * fx
        _c = cx - scale * refx
        _e = -scale * fy
        _f = cy + scale * refy
        px0, py0, px1, py1 = 1.0, 1.0, size - 1.0, size - 1.0
        img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        drw = ImageDraw.Draw(img)
        fill = (255, 255, 255, 255)
        for s in pic["coarse"]:
            if _min2 > 0.0 and ((s[2] - s[0]) ** 2 + (s[3] - s[1]) ** 2) < _min2:
                continue
            _cl = _clip_seg(_a * s[0] + _c, _e * s[1] + _f,
                            _a * s[2] + _c, _e * s[3] + _f,
                            px0, py0, px1, py1)
            if _cl is None:
                continue
            drw.line([(int(_cl[0]), int(_cl[1])), (int(_cl[2]), int(_cl[3]))],
                     fill=fill, width=1)
        # Имя файла включает карту и флипы: раньше все карты писали в один _map_tex_<size>.png и
        # перетирали текстуру друг друга при смене карты.
        _mn = str(_current_map_name() or "map").lower()
        _mn = "".join(ch for ch in _mn if ch.isalnum() or ch in "_-") or "map"
        path = os.path.join(
            _PICTURE_CACHE_DIR,
            "_map_tex_%s_%d_%d%d.png" % (
                _mn, size, int(fx < 0.0), int(fy < 0.0)))
        img.save(path, "PNG")
        tex = pme.load_texture(path)
    except Exception:
        tex = None
    old = _tex_cache.get("tex")
    if tex is not None and old is not None and old is not tex:
        try:
            pme.unload_texture(old)
        except Exception:
            pass
    _tex_cache["key"] = key if tex is not None else None
    _tex_cache["tex"] = tex
    return tex


def _radar_dbg_take():
    """ESP-LAG-DBG: забрать и обнулить окно замеров отрисовки карты радара."""
    d = _radar_dbg
    try:
        out = (int(d.get("segs", 0)), int(d.get("cache", 0)),
               float(d.get("py_sum", 0.0)), float(d.get("py_max", 0.0)),
               float(d.get("drw_sum", 0.0)), float(d.get("drw_max", 0.0)),
               int(d.get("rebuilds", 0)), int(d.get("frames", 0)),
               int(d.get("tex", 0)),
               float(d.get("pic_sum", 0.0)), float(d.get("pic_max", 0.0)))
    except Exception:
        out = (0, 0, 0.0, 0.0, 0.0, 0.0, 0, 0, 0, 0.0, 0.0)
    d["pic_sum"] = 0.0
    d["pic_max"] = 0.0
    d["py_sum"] = 0.0
    d["py_max"] = 0.0
    d["drw_sum"] = 0.0
    d["drw_max"] = 0.0
    d["rebuilds"] = 0
    d["frames"] = 0
    return out


def _is_alive_ent(ent):
    try:
        if getattr(ent, "health", 100) <= 0:
            return False
    except Exception:
        pass
    try:
        life = getattr(ent, "life_state", None)
        # совместимо и с байтом (0=жив), и со старым int==256 (0x100): жив,
        # если младший байт нулевой
        if life is not None and (int(life) & 0xFF) != 0:
            return False
    except Exception:
        pass
    return True


def render_radar(pme, Options, screen_w, screen_h, ents=None, local_origin=None, local_yaw=0.0):
    """Оверлей-радар в стиле остальных панелей (активные функции / бомба).

    - локальный игрок - фиолетовый маркер + стрелка направления взгляда;
    - тиммейты - зелёные;
    - враги - цветом своей команды (CT=синий, T=оранжевый, т.е. "как в игре");
    - карта (конвексная оболочка геометрии, если BVH загружен) с клиппингом к панели.

    Режимы:
    - RadarRotate=True (по умолчанию) - обзорный радар: игрок в центре, мир
      вращается так, что взгляд смотрит вверх; радиус просмотра по RadarZoom.
    - RadarRotate=False - "карта целиком": границы карты вписаны в панель,
      север - вверх, игрок позиционируется на ней, стрелка - направление взгляда.
    """
    try:
        if not bool(Options.get("EnableRadar", False)):
            return
    except Exception:
        return
    _t_pic = time.perf_counter()   # ESP-LAG-DBG
    try:
        ents = [] if ents is None else list(ents)
    except Exception:
        ents = []

    # --- панель: размер и позиция (в % экрана, окно целиком - как у active_list) ---
    try:
        size = int(Options.get("RadarSize", 240) or 240)
    except Exception:
        size = 240
    size = max(150, min(520, size))
    try:
        px_opt = Options.get("RadarPosX", 85)
        py_opt = Options.get("RadarPosY", 15)
    except Exception:
        px_opt, py_opt = 85, 15
    x, y = _spec.panel_pos(screen_w, screen_h, size, size, px_opt, py_opt,
                           int(screen_w * 0.02), int(screen_h * 0.01))
    cx = x + size // 2
    cy = y + size // 2
    panel = (x, y, x + size, y + size)

    # У радара своя прозрачность фона (RadarBgOpacity), общий ползунок
    # OverlayBgOpacity на него не действует.
    try:
        _radar_bg = int(Options.get("RadarBgOpacity", 92) or 0)
    except Exception:
        _radar_bg = 92
    cols = _spec._panel_colors(pme, _radar_bg, 100)
    bg, border, accent = cols["bg"], cols["border"], cols["accent"]
    # Тиммейтов по умолчанию рисуем белыми; "RadarColorTeammates" включает
    # их индивидуальные цвета из игры (как на миникарте CS2).
    try:
        _tm_player_colors = bool(Options.get("RadarColorTeammates", False))
    except Exception:
        _tm_player_colors = False
    try:
        grid = pme.fade_color(pme.get_color("#FFFFFF"), 0.12)
        map_col = pme.fade_color(pme.get_color("#FFFFFF"), 0.20)
        local_col = pme.get_color(_LOCAL_COLOR)
        tm_col = pme.get_color(_TEAMMATE_COLOR)
    except Exception:
        grid = (255, 255, 255, 30)
        map_col = (255, 255, 255, 51)
        local_col = (157, 92, 255, 255)
        tm_col = (255, 255, 255, 255)

    # --- локальная позиция и угол взгляда ---
    lox = loy = 0.0
    has_local = False
    try:
        if local_origin is not None:
            lox = float(local_origin[0])
            loy = float(local_origin[1])
            has_local = (lox, loy) != (0.0, 0.0)
    except Exception:
        has_local = False
    if not has_local:
        for ent in ents:
            try:
                if not _is_alive_ent(ent):
                    continue
                o = getattr(ent, "origin", None)
                if o is None:
                    continue
                lox = float(getattr(o, "x", 0.0))
                loy = float(getattr(o, "y", 0.0))
                has_local = True
                break
            except Exception:
                continue

    try:
        yaw_deg = float(local_yaw or 0.0)
    except Exception:
        yaw_deg = 0.0
    # Отражаем систему координат под игру (калибровка): игрок и его взгляд.
    try:
        lox, loy, yaw_deg = _flip_frame(Options, lox, loy, yaw_deg)
    except Exception:
        pass
    try:
        yaw = math.radians(yaw_deg)
    except Exception:
        yaw = 0.0

    try:
        zoom = float(Options.get("RadarZoom", 1.0) or 1.0)
    except Exception:
        zoom = 1.0
    zoom = max(0.25, min(4.0, zoom))

    # hull больше не нужен: карту рисует картинка (pic). Считать hull - значит
    # дёргать загрузчик BVH (тяжёлая распаковка держит GIL).
    hull = None
    bounds = None
    # "Чертёж" карты из геометрии (узнаваемый силуэт вместо выпуклой
    # оболочки). Строится в фоновом потоке, кэш - на объекте BVH.
    pic = current_picture()
    if pic is not None:
        # Границы карты берём ИЗ КАРТИНКИ: BVH может быть не загружен (он тяжёлый и радару не нужен), а
        # без bounds не включается режим "вся карта" и карта не рисуется.
        try:
            bounds = pic["bounds"]
        except Exception:
            pass
    _bvh = None
    if pic is None:
        # Картинки нет (новая карта) - разрешаем загрузчику поднять BVH
        # (фон) и строим картинку, когда BVH готов; она уйдёт в лёгкий кэш.
        try:
            from features.bvh.map_loader import LOADER as _LD
            _LD.set_needed(True, owner="radar")
        except Exception:
            pass
        _bvh = _try_load_bvh()
        pic = _ensure_map_picture(_bvh) if _bvh is not None else None
        if pic is not None:
            # Картинка готова - сохраняем лёгкий кэш, если его нет (например, его удалили, а BVH уже в памяти:
            # без этого кэш на диске больше не восстановится и после перезапуска радар снова не…
            _ensure_picture_cache_saved(pic)
    else:
        # Картинка есть - тяжёлая геометрия не нужна (экономим GIL-фриз).
        try:
            from features.bvh.map_loader import LOADER as _LD
            _LD.set_needed(False, owner="radar")
        except Exception:
            pass
        _mn_now = _current_map_name()
        if _pic_file_ok["name"] != _mn_now:
            # Проверяем наличие файла кэша при смене карты, а не каждый кадр.
            _pic_file_ok["name"] = _mn_now
            _pic_file_ok["ok"] = bool(_picture_cache_path_safe(_mn_now))
        if not _pic_file_ok["ok"]:
            # Файл кэша на диске отсутствует (удалён/чистая установка) -
            # дописываем его из уже готовой картинки.
            _ensure_picture_cache_saved(pic)
            _pic_file_ok["ok"] = bool(_picture_cache_path_safe(_mn_now))
    if pic is not None:
        try:
            bounds = pic["bounds"]
        except Exception:
            pass
    _rdb = _radar_dbg                                     # ESP-LAG-DBG
    _pic_ms = (time.perf_counter() - _t_pic) * 1000.0     # ESP-LAG-DBG
    _rdb["pic_sum"] += _pic_ms                            # ESP-LAG-DBG
    if _pic_ms > _rdb["pic_max"]:                         # ESP-LAG-DBG
        _rdb["pic_max"] = _pic_ms                         # ESP-LAG-DBG

    # --- режим и трансформация (раздельные случаи, без общих формул) ---
    # "Центрировать на игроке" (RadarCenterOnPlayer) - САМОСТОЯТЕЛЬНЫЙ режим: True - вид вокруг игрока
    # радиусом _VIEW_RADIUS_UNITS/zoom; False - вся карта целиком, игрок и точки просто…
    center_on_player = bool(Options.get("RadarCenterOnPlayer", True))
    rotate = (bool(Options.get("RadarRotate", True)) and has_local
              and center_on_player)
    centered = has_local and center_on_player
    whole_map = (not centered) and bounds is not None

    if rotate:
        view_radius = _VIEW_RADIUS_UNITS / zoom
        scale = (size / 2.0 - 10.0) / view_radius if view_radius > 0 else 0.0
        # ВАЖНО: имена _rc/_rs, а не c/s: ниже цикл отрисовки карты использует переменную s, и она
        # затирала sin(yaw) в замыкании _to_px -> TypeError -> на радаре не рисовалось НИЧЕГО (ни…
        _rc, _rs = math.cos(yaw), math.sin(yaw)

        def _to_px(wx, wy):
            dx = wx - lox
            dy = wy - loy
            # f - вдоль взгляда (forward = (cos, sin)), r - вправо от взгляда.
            # Экран: +X вправо, +Y вниз; взгляд = вверх.
            f = dx * _rc + dy * _rs
            r = dx * _rs - dy * _rc
            return cx + r * scale, cy - f * scale

        arrow = (0.0, -12.0)          # взгляд всегда вверх

    elif centered:
        # Вид вокруг игрока, север вверху (галочка "Центрировать на игроке" без "Радар крутится за
        # игроком").
        view_radius = _VIEW_RADIUS_UNITS / zoom
        scale = (size / 2.0 - 10.0) / view_radius if view_radius > 0 else 0.0
        refx, refy = lox, loy

        def _to_px(wx, wy):
            return cx + (wx - refx) * scale, cy - (wy - refy) * scale

        arrow = (math.cos(yaw) * 12.0, -math.sin(yaw) * 12.0)

    elif bounds is not None:
        minx, miny, maxx, maxy = bounds
        refx = (minx + maxx) / 2.0
        refy = (miny + maxy) / 2.0
        scale = (size - 16.0) / max(1.0, max(maxx - minx, maxy - miny))

        def _to_px(wx, wy):
            # север - вверх: world +X -> вправо, world +Y -> вверх
            return cx + (wx - refx) * scale, cy - (wy - refy) * scale

        arrow = (math.cos(yaw) * 12.0, -math.sin(yaw) * 12.0)   # forward в мирах север-вверх

    else:
        view_radius = _VIEW_RADIUS_UNITS / zoom
        scale = (size / 2.0 - 10.0) / view_radius if view_radius > 0 else 0.0
        if has_local:
            refx, refy = lox, loy
        else:
            refx, refy = 0.0, 0.0

        def _to_px(wx, wy):
            return cx + (wx - refx) * scale, cy - (wy - refy) * scale

        arrow = (math.cos(yaw) * 12.0, -math.sin(yaw) * 12.0)

    def _in_panel(px, py, pad=0):
        return (panel[0] - pad) <= px <= (panel[2] + pad) and (panel[1] - pad) <= py <= (panel[3] + pad)

    # --- фон и рамка панели (стиль как у active_list / spectator) ---
    pme.draw_rectangle(x, y, size, size, bg)
    pme.draw_rectangle_lines(x, y, size, size, border, lineThick=1)
    pme.draw_rectangle(x, y, 3, size, accent)

    # --- карта: "чертёж" из геометрии (узнаваемый силуэт карты) ---
    if pic is not None:
        try:
            _t_seg = time.perf_counter()   # ESP-LAG-DBG
            # Мелкие детали (короткие отрезки) засоряют панель и мешают читать обстановку - режем их.
            _cell = 0.0
            try:
                _b = pic["bounds"]
                _cell = max(_b[2] - _b[0], _b[3] - _b[1]) / float(_MAP_PICTURE_PX)
            except Exception:
                _cell = 0.0
            _min_len = _cell * 4.5
            # Переход мир -> экран панели - ОДИН аффинный переход на кадр.
            try:
                _fx = -1.0 if bool(Options.get("RadarFlipX", False)) else 1.0
                _fy = -1.0 if bool(Options.get("RadarFlipY", False)) else 1.0
            except Exception:
                _fx = _fy = 1.0
            if rotate:
                _R = view_radius + 64.0
                wx0, wy0 = lox - _R, loy - _R
                wx1, wy1 = lox + _R, loy + _R
                _a = scale * _fx * _rs
                _b = -scale * _fy * _rc
                _c = cx - scale * (lox * _rs - loy * _rc)
                _d = -scale * _fx * _rc
                _e = -scale * _fy * _rs
                _f = cy + scale * (lox * _rc + loy * _rs)
                segs = _picture_segments(pic, wx0, wy0, wx1, wy1, coarse=False,
                                         min_len=_min_len)
            else:
                # Флип применяется к точке, а центр (refx/refy) берётся как есть - как было в прежнем _to_px
                # (поведение не меняем).
                _a = scale * _fx
                _b = 0.0
                _c = cx - scale * refx
                _d = 0.0
                _e = -scale * _fy
                _f = cy + scale * refy
                if centered:
                    # Вид вокруг игрока: берём только видимую область по
                    # индексу (как в режиме вращения), а не всю карту.
                    _R = view_radius + 64.0
                    _cxw = refx if _fx > 0 else -refx
                    _cyw = refy if _fy > 0 else -refy
                    segs = _picture_segments(pic, _cxw - _R, _cyw - _R,
                                             _cxw + _R, _cyw + _R,
                                             coarse=False, min_len=_min_len)
                else:
                    # Отрезки нужны, только если текстура недоступна.
                    segs = None
            # Линии карты отсекаем по панели - без этого они вылезают за
            # её пределы (особенно в режиме вращения).
            _px0, _py0 = panel[0] + 1, panel[1] + 1
            _px1, _py1 = panel[2] - 1, panel[3] - 1
            # Режим "вся карта": переход постоянен, поэтому карта - ОДНА текстура размером с панель и один
            # draw_texture в кадре вместо ~1400 draw_line.
            _tex = None
            if whole_map:
                _tex = _map_texture(pme, pic, size, _fx, _fy)
            if _tex is not None:
                try:
                    pme.draw_texture(_tex, float(x), float(y), map_col, 0.0, 1.0)
                    _radar_dbg["tex"] = 1                     # ESP-LAG-DBG
                    _radar_dbg["segs"] = len(pic["coarse"])   # ESP-LAG-DBG
                    _radar_dbg["frames"] += 1                 # ESP-LAG-DBG
                    _radar_dbg["py_sum"] += (time.perf_counter() - _t_seg) * 1000.0  # ESP-LAG-DBG
                except Exception:
                    _tex = None
            if _tex is None:
                _radar_dbg["tex"] = 0        # ESP-LAG-DBG
                if segs is None:
                    _bb = pic["bounds"]
                    segs = _picture_segments(pic, _bb[0], _bb[1], _bb[2],
                                             _bb[3], coarse=True,
                                             min_len=_min_len)
                # В режиме "вся карта" переход постоянен: отсечение считается один раз, в кадре остаются только
                # вызовы draw_line. В режиме вращения ключ меняется каждый кадр - тогда считаем заново.
                _key = (_a, _b, _c, _d, _e, _f, _px0, _py0, _px1, _py1, id(pic))
                if _seg_cache["key"] != _key:
                    _out = []
                    for _sg in segs:
                        _cl = _clip_seg(_a * _sg[0] + _b * _sg[1] + _c,
                                        _d * _sg[0] + _e * _sg[1] + _f,
                                        _a * _sg[2] + _b * _sg[3] + _c,
                                        _d * _sg[2] + _e * _sg[3] + _f,
                                        _px0, _py0, _px1, _py1)
                        if _cl is not None:
                            _out.append((int(_cl[0]), int(_cl[1]),
                                         int(_cl[2]), int(_cl[3])))
                    _seg_cache["key"] = _key
                    _seg_cache["segs"] = _out
                    _radar_dbg["cache"] = 0        # ESP-LAG-DBG
                    _radar_dbg["rebuilds"] = _radar_dbg["rebuilds"] + 1  # ESP-LAG-DBG
                else:
                    _radar_dbg["cache"] = 1        # ESP-LAG-DBG
                _radar_dbg["segs"] = len(_seg_cache["segs"])   # ESP-LAG-DBG
                _py_ms = (time.perf_counter() - _t_seg) * 1000.0   # ESP-LAG-DBG
                _t_drw = time.perf_counter()   # ESP-LAG-DBG
                _dl = pme.draw_line
                for _s in _seg_cache["segs"]:
                    _dl(_s[0], _s[1], _s[2], _s[3], map_col, thick=1)
                _drw_ms = (time.perf_counter() - _t_drw) * 1000.0  # ESP-LAG-DBG
                _rdb = _radar_dbg                                  # ESP-LAG-DBG
                _rdb["py_sum"] += _py_ms                           # ESP-LAG-DBG
                _rdb["drw_sum"] += _drw_ms                         # ESP-LAG-DBG
                _rdb["frames"] += 1                                # ESP-LAG-DBG
                if _py_ms > _rdb["py_max"]:                        # ESP-LAG-DBG
                    _rdb["py_max"] = _py_ms                        # ESP-LAG-DBG
                if _drw_ms > _rdb["drw_max"]:                      # ESP-LAG-DBG
                    _rdb["drw_max"] = _drw_ms                      # ESP-LAG-DBG
        except Exception:
            pass
    elif hull:
        # фолбэк: выпуклая оболочка (картинка карты ещё строится)
        try:
            hx = [_to_px(wx, wy) for (wx, wy) in hull]
            n = len(hx)
            if n > 1:
                for i in range(n):
                    x1, y1 = hx[i]
                    x2, y2 = hx[(i + 1) % n]
                    if _in_panel(x1, y1, 4) or _in_panel(x2, y2, 4):
                        pme.draw_line(int(x1), int(y1), int(x2), int(y2), map_col, thick=1)
        except Exception:
            pass

    # --- индикатор загрузки геометрии карты ---
    # Пока BVH/картинка не готовы, панель пустая - показываем, что это не
    # поломка, а ожидание (кэш геометрии читается в фоне: 2-15 c).
    if pic is None:
        try:
            from features.esp.fonts import draw_text as _fd
            _hint = ("загрузка карты..." if _bvh is not None
                     else "карта недоступна")
            _fd(_hint, cx - 42, cy + 12, size=10, color=grid)
        except Exception:
            pass

    # --- ориентир: крест + север (без вращения) ---
    try:
        pme.draw_line(x + 2, cy, x + size - 2, cy, grid, thick=1)
        pme.draw_line(cx, y + 2, cx, y + size - 2, grid, thick=1)
        if not rotate:
            from features.esp.fonts import draw_text as _fd
            _fd("N", cx - 3, y + 4, size=10, color=grid)
    except Exception:
        pass

    # --- сущности: тиммейты и враги ---
    _n_seen = 0
    _n_drawn = 0
    for ent in ents:
        try:
            if not _is_alive_ent(ent):
                continue
            o = getattr(ent, "origin", None)
            if o is None:
                continue
            ex = float(getattr(o, "x", 0.0))
            ey = float(getattr(o, "y", 0.0))
            _eyaw = float(getattr(ent, "yaw", 0.0) or 0.0)
            try:
                ex, ey, _eyaw = _flip_frame(Options, ex, ey, _eyaw)
            except Exception:
                pass
            # Локальный игрок в снапшоте ОТСУТСТВУЕТ (скан его пропускает), поэтому по позиции ничего не
            # отсекаем: иначе в fallback-режиме (локальной позиции нет - берём первую сущность за…
            _n_seen += 1
            px, py = _to_px(ex, ey)
            if not _in_panel(px, py, 2):
                continue
            if ent.is_enemy:
                # Цвет как в игре: сначала индивидуальный цвет игрока (палитра из 5 цветов), иначе - цвет по
                # логике glow. Любая ошибка здесь не должна убирать сущность с радара.
                col = None
                try:
                    hexcol = _entity_color(Options, ent, True)
                    if hexcol:
                        col = pme.get_color(hexcol)
                except Exception:
                    col = None
                if col is None:
                    try:
                        hexcol = _team_color(getattr(ent, "team", 0)) or _ENEMY_FALLBACK
                        col = pme.get_color(hexcol)
                    except Exception:
                        col = None
            else:
                # Тиммейты: по умолчанию белые (так их видно сразу), но если включён "RadarColorTeammates" -
                # красим их тоже их индивидуальным цветом из игры (как на миникарте CS2).
                col = tm_col
                if _tm_player_colors:
                    try:
                        hexcol = _player_color(ent)
                        if hexcol:
                            col = pme.get_color(hexcol)
                    except Exception:
                        col = tm_col
            # Стрелка (треугольник) направления взгляда. Ошибка отрисовки
            # стрелки не должна убирать сущность - рисуем кружок.
            try:
                _yaw = _eyaw
                if _valid_yaw(_yaw):
                    _dx, _dy = _facing_dir(_yaw, yaw_deg, rotate)
                    _draw_arrow(pme, px, py, _dx, _dy, col)
                    if ent.is_enemy:
                        # Точка РОВНО в мировой позиции врага: стрелка центрирована на этой же точке (см. _draw_arrow),
                        # т.е. точка - в центре стрелки. draw_pixel, а не круг: draw_circle при малом радиусе…
                        try:
                            pme.draw_pixel(int(px), int(py), col)
                        except Exception:
                            pme.draw_circle(int(px), int(py), 1, col)
                else:
                    if ent.is_enemy:
                        pme.draw_pixel(int(px), int(py), col)
                    else:
                        pme.draw_circle(int(px), int(py), 3, col)
                _n_drawn += 1
            except Exception:
                try:
                    pme.draw_circle(int(px), int(py), 2, col)
                except Exception:
                    pass
        except Exception:
            continue

    _radar_stats["seen"] = _n_seen
    _radar_stats["drawn"] = _n_drawn

    # --- локальный игрок: стрелка + луч направления на 500 юнитов ---
    if has_local:
        try:
            lp = _to_px(lox, loy)
            lx, ly = int(lp[0]), int(lp[1])
            _dx, _dy = _facing_dir(yaw_deg, yaw_deg, rotate)
            # Стрелка центрирована на позиции (остриё на +length/2).
            _draw_arrow(pme, lx, ly, _dx, _dy, local_col, length=13.0, half=5.0)
            # Луч 500 юнитов - ОТ ОСТРИЯ стрелки, а не от центра: раньше он начинался в центре и закрашивался
            # стрелкой; при малом масштабе (RadarZoom<1 или режим "вся карта") от 500 юнитов…
            try:
                if scale > 0.0:
                    _ahead = 13.0 * 0.5 + 1.0
                    _sx = lx + _dx * _ahead
                    _sy = ly + _dy * _ahead
                    _ray = 500.0 * float(scale)
                    _seg = _clip_seg(_sx, _sy,
                                     _sx + _dx * _ray, _sy + _dy * _ray,
                                     panel[0] + 2, panel[1] + 2,
                                     panel[2] - 2, panel[3] - 2)
                    if _seg is not None:
                        pme.draw_line(int(_seg[0]), int(_seg[1]),
                                      int(_seg[2]), int(_seg[3]),
                                      local_col, thick=1)
            except Exception:
                pass
        except Exception:
            pass
