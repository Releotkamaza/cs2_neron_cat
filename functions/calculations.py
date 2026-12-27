import math
import time

import win32gui

from ext.datatypes import Vector2, Vector3, Matrix
from globals import SCREEN_WIDTH, SCREEN_HEIGHT

def distance_vec3(v: Vector3, other: Vector3) -> float:
    dx = float(v.x) - float(other.x)
    dy = float(v.y) - float(other.y)
    dz = float(v.z) - float(other.z)
    return math.sqrt(dx * dx + dy * dy + dz * dz)

def distance_vec2(v: Vector2, other: Vector2) -> float:
    dx = float(v.x) - float(other.x)
    dy = float(v.y) - float(other.y)
    return math.sqrt(dx * dx + dy * dy)


# Зона купола дыма в юнитах CS2 (эллипсоид, а не шар).
SMOKE_RADIUS = 187.0
SMOKE_HEIGHT = 145.0


def smoke_blocks_segment(eye, target, smokes, radius=SMOKE_RADIUS, now=None,
                         height=SMOKE_HEIGHT) -> bool:
    """True, если отрезок eye->target пересекает зону любого смока.

    smokes - список вида [x, y, z, marker_t_end, det_time] или расширенный
    [x, y, z, marker_t_end, det_time, vis_end] (см. features/nosmoke.py).
    Если передан now: смок, который ещё летит (det_time > now), и смок,
    который уже рассеялся (vis_end/det_time < now), пропускаются - иначе
    несформированный/мёртвый купол ложно перекрывал бы обзор.

    Геометрия: купол - ВЫТЯНУТЫЙ ПО ГОРИЗОНТАЛИ эллипсоид (радиус radius
    по x/y, полувысота height по z), центр - точка детонации. Расстояние
    берётся до отрезка (не до прямой) и считается в нормированных
    координатах: ось z сжимается в radius/height раз, после чего проверяется
    обычная сфера радиуса radius. Это даёт горизонтальную полуось 187 и
    вертикальную 145 юнитов (раньше был шар 128 - только центр купола).
    Чистая функция без чтений памяти: её зовут и ESP-сканер (в отдельном
    потоке), и аимбот (в кадре рендера)."""
    if not smokes or eye is None or target is None:
        return False
    try:
        ex, ey, ez = float(eye.x), float(eye.y), float(eye.z)
        tx, ty, tz = float(target.x), float(target.y), float(target.z)
    except Exception:
        return False
    dx = tx - ex
    dy = ty - ey
    dz = tz - ez
    seg_len2 = dx * dx + dy * dy + dz * dz
    if not math.isfinite(seg_len2) or seg_len2 <= 1e-6:
        return False
    r = float(radius)
    r2 = r * r
    try:
        z_scale = r / float(height) if height else 1.0
    except Exception:
        z_scale = 1.0
    for s in smokes:
        try:
            cx = float(s[0]); cy = float(s[1]); cz = float(s[2])
        except Exception:
            continue
        if now is not None:
            try:
                if len(s) >= 6:
                    # [.., marker_t_end, det_time, vis_end]: блокирует от
                    # детонации до полного рассеивания (визуальный купол).
                    start_t, end_t = float(s[4]), float(s[5])
                elif len(s) >= 5:
                    start_t, end_t = float(s[4]), float(s[3])
                else:
                    start_t = end_t = None
                if start_t is not None and start_t > float(now):
                    continue
                if end_t is not None and end_t < float(now):
                    continue
            except Exception:
                pass
        # Нормированные координаты эллипсоида: z-ось сжата в radius/height.
        ax, ay, az = ex - cx, ey - cy, (ez - cz) * z_scale
        bx, by, bz = dx, dy, dz * z_scale
        blen2 = bx * bx + by * by + bz * bz
        if blen2 <= 1e-9:
            t = 0.0
        else:
            t = -(ax * bx + ay * by + az * bz) / blen2
            if t < 0.0:
                t = 0.0
            elif t > 1.0:
                t = 1.0
        px = ax + bx * t
        py = ay + by * t
        pz = az + bz * t
        if px * px + py * py + pz * pz <= r2:
            return True
    return False

def _isfinite_matrix(mat):
    try:
        for r in mat:
            for v in r:
                if not math.isfinite(v):
                    return False
        return True
    except Exception:
        return False


def make_projector(view_matrix, screen_width=None, screen_height=None):
    """Быстрый проектор на кадр: proj(x, y, z) -> (px, py) или None.

    Матрица и её конечность проверяются ОДИН раз на кадр (а не на каждую
    точку, как в world_to_screen), результат - кортеж без создания Vector2.
    Формулы и отсечки 1:1 с world_to_screen (w < 0.01, NaN/inf -> None).
    """
    try:
        if not view_matrix or not getattr(view_matrix, "matrix", None):
            return None
        mat = view_matrix.matrix
        m0, m1, m3 = mat[0], mat[1], mat[3]
        m00 = float(m0[0]); m01 = float(m0[1]); m02 = float(m0[2]); m03 = float(m0[3])
        m10 = float(m1[0]); m11 = float(m1[1]); m12 = float(m1[2]); m13 = float(m1[3])
        m30 = float(m3[0]); m31 = float(m3[1]); m32 = float(m3[2]); m33 = float(m3[3])
        if not _isfinite_matrix(mat):
            return None
    except Exception:
        return None
    sw = float(SCREEN_WIDTH if screen_width is None else screen_width)
    sh = float(SCREEN_HEIGHT if screen_height is None else screen_height)
    half_w = sw * 0.5
    half_h = sh * 0.5
    INF = float("inf")

    def _project(x, y, z):
        # -INF < v < INF ложно для NaN и ±inf (и быстрее math.isfinite).
        if not (-INF < x < INF and -INF < y < INF and -INF < z < INF):
            return None
        w = m30 * x + m31 * y + m32 * z + m33
        if not (0.01 <= w < INF):
            return None
        invw = 1.0 / w
        sx = (m00 * x + m01 * y + m02 * z + m03) * invw
        sy = (m10 * x + m11 * y + m12 * z + m13) * invw
        return (half_w + 0.5 * sx * sw + 0.5,
                half_h - 0.5 * sy * sh + 0.5)

    return _project

def world_to_screen(view_matrix: Matrix, position: Vector3):
    """Мировые координаты -> экран. Возвращает None, если точка за камерой
    (w < 0.01); раньше за-камерой и любой краевой случай возвращали (-1, -1),
    что ложилось на границу фильтра 'x <= -1' у потребителя."""
    try:
        if not view_matrix or not getattr(view_matrix, "matrix", None):
            return None
        mat = view_matrix.matrix
        if not _isfinite_matrix(mat):
            return None
    except Exception:
        return None
    x = position.x
    y = position.y
    z = position.z
    try:
        if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
            return None
    except Exception:
        return None
    screen_x = mat[0][0] * x + mat[0][1] * y + mat[0][2] * z + mat[0][3]
    screen_y = mat[1][0] * x + mat[1][1] * y + mat[1][2] * z + mat[1][3]
    w = mat[3][0] * x + mat[3][1] * y + mat[3][2] * z + mat[3][3]
    if not math.isfinite(w) or w < 0.01:
        return None
    invw = 1.0 / w
    screen_x *= invw
    screen_y *= invw
    width_float = float(SCREEN_WIDTH)
    height_float = float(SCREEN_HEIGHT)
    px = (width_float / 2.0) + (0.5 * screen_x * width_float) + 0.5
    py = (height_float / 2.0) - (0.5 * screen_y * height_float) + 0.5
    return Vector2(px, py)

def camera_from_view_matrix(mat):
    """(позиция камеры, направление взгляда) из world-to-screen матрицы CS2.

    Канон Valve (Source/CS2): матрица - преобразование world->view в
    row-vector соглашении; строки 0 и 1 - оси right/up, строка 3 - forward
    (её же использует world_to_screen как глубину), в 4-м элементе каждой
    строки - "-dot(ось, позиция камеры)".

    ВАЖНО: оси в матрице НЕ единичные - они умножены на проекционные
    множители (в проде: |right| = 0.5755, |up| = 1.0230, |forward| = 1.0).
    Поэтому наивная формула "-сумма(ось_i * перенос_i)" даёт неверную
    позицию (на реальной матрице - ошибка ~530 юнитов, радар уезжал).
    Правильно: привести каждую ось к единичной и поделить её перенос на
    тот же масштаб:
        cam = sum( unit_i * (-t_i / |axis_i|) )

    Зачем: после смерти локальный павн остаётся в точке смерти, а камера
    уезжает к наблюдаемому игроку (spectate). Оверлеи, которые строятся
    "от игрока" (радар), должны следовать за камерой, а не за трупом.

    Если матрица не похожа на канон (вырожденная ось) - None, вызывающий
    код остаётся на прежнем поведении.

    Возвращает (Vector3 origin, (fx, fy, fz) forward) или None.
    """
    try:
        rows = [list(r) for r in mat]
        if len(rows) != 4:
            return None
        cam = [0.0, 0.0, 0.0]
        fwd = None
        for idx in (0, 1, 3):
            r = rows[idx]
            k = math.sqrt(r[0] * r[0] + r[1] * r[1] + r[2] * r[2])
            if k < 1e-6:
                return None
            s = -r[3] / k
            for c in range(3):
                cam[c] += (r[c] / k) * s
            if idx == 3:
                fwd = (r[0] / k, r[1] / k, r[2] / k)
        x, y, z = cam
        if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
            return None
        # Санити: мировые координаты CS2 - тысячи юнитов, z - сотни.
        if abs(x) > 100000.0 or abs(y) > 100000.0:
            return None
        if z < -20000.0 or z > 50000.0:
            return None
        if fwd is None:
            return None
        return Vector3(x, y, z), fwd
    except Exception:
        return None


def calculate_angles(from_: Vector3, to: Vector3) -> Vector2:
    deltaX = to.x - from_.x
    deltaY = to.y - from_.y
    deltaZ = to.z - from_.z
    yaw = math.atan2(deltaY, deltaX) * 180.0 / math.pi
    distance = math.sqrt(deltaX * deltaX + deltaY * deltaY)
    pitch = -(math.atan2(deltaZ, distance) * 180.0 / math.pi)
    return Vector2(yaw, pitch)

_CS2_WINDOW_TITLE = "Counter-Strike 2"      # канон rcs.py GetWindowText
_OVERLAY_WINDOW_TITLE = "ESP-Overlay"       # title из esp.pme.overlay_init (main.py)
_CENTER_TTL = 0.25
_center_cache = {"ts": 0.0, "x": 0, "y": 0}


def native_crosshair_center():
    """(cx, cy) - куда рисовать прицел, чтобы совпасть с нативным крестом,
    в координатах draw-слоя оверлея."""
    now = time.time()
    c = _center_cache
    if now - c["ts"] < _CENTER_TTL:
        return c["x"], c["y"]
    c["ts"] = now

    # Цель: центр клиентской области окна игры, экранные координаты
    x = int(SCREEN_WIDTH // 2)
    y = int(SCREEN_HEIGHT // 2)
    try:
        hwnd = win32gui.FindWindow(None, _CS2_WINDOW_TITLE)
        if hwnd:
            l, t, r, b = win32gui.GetClientRect(hwnd)
            sx, sy = win32gui.ClientToScreen(hwnd, (0, 0))
            w = int(r) - int(l)
            h = int(b) - int(t)
            if w > 0 and h > 0:
                x = int(sx) + w // 2
                y = int(sy) + h // 2
    except Exception:
        pass

    # Компенсация оверлея: минус экранный origin его клиентской области
    try:
        ohwnd = win32gui.FindWindow(None, _OVERLAY_WINDOW_TITLE)
        if ohwnd:
            osx, osy = win32gui.ClientToScreen(ohwnd, (0, 0))
            x -= int(osx)
            y -= int(osy)
    except Exception:
        pass

    c["x"], c["y"] = x, y
    return x, y
