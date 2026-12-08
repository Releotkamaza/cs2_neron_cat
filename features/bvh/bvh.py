# -*- coding: utf-8 -*-
"""BVH: пространственная сетка (spatial-hash grid) + точная triangle-интерсекция.

Почему grid, а не tree: рекурсивное построение tree-BVH - O(n log^2 n) и на
крупных картах (de_inferno ~2.4M треугольников) строилось >5 минут в фоновом
потоке. Пока сборка не готова LOADER.bvh остаётся None, и
collision.trace_ray -> None -> bvh_line_of_sight считает "стены нет" и
триггер стрелял через стены. Grid строится за O(n) - секунды на любой карте
(стабильность; reference VisCheckCS2 "OptimizedGeometry" тоже grid-based).

Публичный интерфейс сохранён:
    BVH(triangles)              -> объект (.triangles/.grid/.cell_size)
    ray_trace_bvh(bvh, o, end) -> {"dist","end"} ближайшего попадания или None
    Triangle(v0, v1, v2)
Ключ ячейки сетки - один int, а не tuple (см. комментарий в __init__).
Старые tree-атрибуты (.nodes/.root/.indices) оставлены пустыми - старые
коды/логи, их выводившие, не сломляются.

Стабильность:
  * клетка = extent/256 (min 16): число занятых ячеек ограничено картой;
  * размах треугольника в сетке клампится (_MAX_SPAN_CELLS=256/ось +
    _MAX_CELLS_PER_TRI=32768 суммарно) - дегенеративный юлл на весь мир
    не затапливает сетку, но реальная геометрия карт (<=15K ячеек на
    треугольник) покрывается полностью - без дыр в occlusion;
  * guard на шаги DDA и выход за границы ячеек - цикл не зацикливается;
  * все построение O(n), память = занятые ячейки + ссылки на индексы.
"""
from __future__ import annotations

import gc
import math
from array import array
from dataclasses import dataclass
from itertools import chain
from typing import List, Optional

from .math3 import Vec3

_EPS = 1e-8  # допуск детерминанта Möller–Trumbore (det ~ 0 = луч в плоскости)

# Границы occupancy-клампа для AABB треугольника/юла.
#
# Важно (исправлено grind-ит. 12): старый кламп в 8 ЯЧЕЕК/ОСЬ молча срезал
# покрытие длинных тонких поверхностей реальных карт - по измерению на
# ZSTD-кэшах де_Mirage 1.75%, cs_Italy 0.18%, de_inferno 0.09% треугольников
# (до 129 ячеек/ось ~6144 юнитов - тонкие листы/юлы пола) теряли occupancy
# на дальних ячейках = дыра в occlusion ("триггер стрелял сквозь эту стену").
#
# Реальная геометрия CS2: максимум 14964 ячеек на треугольник
# (mirage, span 129x116x1). Поэтому:
#   * по оси - щедрые 256 ячеек (запас >x2 над реальным максимумом);
#   * суммарно на треугольник - бюджет 32768 ссылок (halve самого большого
#     спана, пока продукт входит) - даже дегенеративный "весь мир в одном
#     юлле" не создаст (extent/cell)^3 ячеек, а реальная геометрия
#     (<=15K) покрывается полностью.
_MAX_SPAN_CELLS = 256
_MAX_CELLS_PER_TRI = 32768

# Бюджет занятых ячеек сетки. Одна ячейка стоит ~330 Б (int-ключ в dict +
# array('i')-корзина) плюс ~4 Б на ссылку; на большой карте (de_eldorado:
# 5.76M ячеек / 70M ссылок) это 2.3 ГБ RSS и 13 c на распаковку кэша - фриз
# оверлея. Такие карты огрубляются автоматически (см. цикл в __init__):
# ячеек на ~1/cell^2, поэтому cell домножается на sqrt(превышение).
# Обычные карты не задеваются: dust2 0.80M, inferno 0.92M, mirage 0.54M.
_MAX_GRID_CELLS = 1200000

# Разрешение сетки: число ячеек вдоль длиннейшей оси мира (нижняя граница
# размера ячейки - 16 юнитов).
#
# Замер 2026-12-02 на «глазных» лучах (точки над полом +60, пары 30-500u,
# int-ключи, реальные кэши карт; мкс/луч, min из 5 прогонов):
#   карта       было v4(/128)  стало   ячеек   ссылок   RSS      unpickle
#   de_dust2       209.8       30.7    799k    4.31M    +129MB   0.48s
#   de_mirage       55.4       21.7    538k    2.54M     +92MB   0.60s
#   de_inferno     567.1       59.7    918k    9.58M    +163MB   0.66s
#   de_cache       311.4       50.7    519k    5.68M     +93MB   0.52s
# (= x3..x9.5). Расхождений с точным перебором ВСЕХ треугольников: 0 на 460
# лучах (dust2), 0 на 300 загруженных из кэша (mirage).
#
# Почему не грубее: при /256 (предыдущая версия) ячейка 32-65 юнитов копила
# 93 (de_inferno) .. 185 (cs_shelter) треугольников, и каждый зашедший в неё
# луч прогонял ВСЕ их через Möller–Trumbore - это и была стоимость видимости.
# Почему не /768 или /1024: там ещё в 1.5-2x быстрее, но +230-300 МБ RSS и
# 0.6-0.8 c распаковки кэша под GIL (риск фриза оверлея на загрузке карты).
# Диалектика: цифры выше - это уже фактически «ячейка 16», потому что у
# большинства карт extent/512 < 16 и срабатывает нижняя граница. Уменьшать
# нижнюю границу (16) - дешевле, чем увеличивать делитель.
_CELL_DIVISOR = 512
_CELL_MIN = 16.0


@dataclass
class Triangle:
    v0: Vec3
    v1: Vec3
    v2: Vec3
    material_index: int = 0


class TriangleList:
    """Read-only список треугольников поверх плоского float32-буфера.

    Зачем: pickle-кэш со списком Triangle+Vec3 (de_cbble: 1.15M треугольников,
    171 МБ) разбирался 10-16 c и на всё это время держал GIL - оверлей
    подвисал на 5-10 c (симптом: "включил ESP - картинка замерла"). Тот же
    объём в array('f') - 41 МБ, разбирается memcpy за доли секунды. Объекты
    создаются на лету только там, где нужен Triangle (радар, ограниченные
    выборки), а горячий трассировщик читает буфер напрямую.
    """

    __slots__ = ("_buf", "_n")

    def __init__(self, buf, n=None):
        self._buf = buf
        self._n = int(n if n is not None else len(buf) // 9)

    def __len__(self):
        return self._n

    def __getitem__(self, i):
        b = self._buf
        if isinstance(i, slice):
            return [self[j] for j in range(*i.indices(self._n))]
        i = int(i)
        if i < 0:
            i += self._n
        if i < 0 or i >= self._n:
            raise IndexError(i)
        k = i * 9
        return Triangle(Vec3(b[k], b[k + 1], b[k + 2]),
                        Vec3(b[k + 3], b[k + 4], b[k + 5]),
                        Vec3(b[k + 6], b[k + 7], b[k + 8]))

    def __iter__(self):
        for i in range(self._n):
            yield self[i]


class BVH:
    def __init__(self, triangles: List[Triangle], cell: Optional[float] = None):
        self.triangles = list(triangles)
        # Плоский float32-буфер (9 чисел на треугольник) - компактная форма
        # для кэша и быстрого трейсинга. None = работаем по объектам Triangle.
        self._flat = None
        self.grid: dict = {}
        # Старые tree-атрибуты (.nodes/.root/.indices) не нужны: grid не
        # имеет дерева, и потребителей tree-полей в проекте нет (проверено
        # grep'ом). node_count (число ячеек) - единственный "компат" атрибут.
        n = len(self.triangles)
        self.cell_size = 32.0
        self.cmin = self.cmax = None
        if n == 0:
            return

        # границы мира
        minx = miny = minz = float("inf")
        maxx = maxy = maxz = float("-inf")
        for t in self.triangles:
            for v in (t.v0, t.v1, t.v2):
                if v.x < minx:
                    minx = v.x
                if v.x > maxx:
                    maxx = v.x
                if v.y < miny:
                    miny = v.y
                if v.y > maxy:
                    maxy = v.y
                if v.z < minz:
                    minz = v.z
                if v.z > maxz:
                    maxz = v.z
        self.origin = Vec3(minx, miny, minz)
        extent = max(maxx - minx, maxy - miny, maxz - minz, 1.0)
        # Разрешение сетки - см. _CELL_DIVISOR/_CELL_MIN выше (замеры и цена).
        # История: /128 копила до 17K треугольников в ячейке (cs_shelter avg
        # 185, de_inferno avg 93), и каждый зашедший в неё луч прогонял все
        # Möller–Trumbore - отсюда лаги видимости ESP.
        if cell:
            self.cell_size = float(cell)
        else:
            self.cell_size = max(_CELL_MIN, extent / _CELL_DIVISOR)
        o = self.origin
        for _attempt in range(6):
            inv = 1.0 / self.cell_size
            # Границы сетки в индексах ячеек. origin = мировой минимум, поэтому
            # индексы неотрицательны, а верхняя граница <= _CELL_DIVISOR. Эти
            # границы и есть cmin/cmax: они уже хранятся в кэше, и из них при
            # загрузке восстанавливается раскладка int-ключей (nyz/nz), так что
            # в payload ничего нового не добавляется.
            cx1 = int(math.floor((maxx - minx) * inv))
            cy1 = int(math.floor((maxy - miny) * inv))
            cz1 = int(math.floor((maxz - minz) * inv))
            nz = cz1 + 1
            nyz = (cy1 + 1) * nz

            # Ключ ячейки - ОДИН int ((gx*ny)+gy)*nz+gz, а не tuple (gx,gy,gz):
            # на каждый шаг DDA tuple надо создать и захешировать три int'а,
            # int-ключ хешируется по значению. Замер: +2..27% к трассе при той же
            # памяти (сетка /256), поэтому взято сразу.
            grid = {}
            for i, t in enumerate(self.triangles):
                xs = (t.v0.x, t.v1.x, t.v2.x)
                ys = (t.v0.y, t.v1.y, t.v2.y)
                zs = (t.v0.z, t.v1.z, t.v2.z)
                ax = int(math.floor((min(xs) - o.x) * inv))
                ay = int(math.floor((min(ys) - o.y) * inv))
                az = int(math.floor((min(zs) - o.z) * inv))
                bx = int(math.floor((max(xs) - o.x) * inv))
                by = int(math.floor((max(ys) - o.y) * inv))
                bz = int(math.floor((max(zs) - o.z) * inv))
                sx = bx - ax + 1
                sy = by - ay + 1
                sz = bz - az + 1
                # кламп размаха: по оси <= _MAX_SPAN_CELLS ячеек
                if sx > _MAX_SPAN_CELLS:
                    sx = _MAX_SPAN_CELLS
                if sy > _MAX_SPAN_CELLS:
                    sy = _MAX_SPAN_CELLS
                if sz > _MAX_SPAN_CELLS:
                    sz = _MAX_SPAN_CELLS
                # суммарный бюджет: halve самого большого спана, пока продукт
                # <= _MAX_CELLS_PER_TRI (защита от дегенеративного юла;
                # реальная геометрия ~15K клеток проходит без потерь)
                while sx * sy * sz > _MAX_CELLS_PER_TRI and max(sx, sy, sz) > 1:
                    if sx >= sy and sx >= sz:
                        sx = max(1, sx // 2)
                    elif sy >= sz:
                        sy = max(1, sy // 2)
                    else:
                        sz = max(1, sz // 2)
                for gx in range(ax, ax + sx):
                    row = gx * nyz
                    for gy in range(ay, ay + sy):
                        base = row + gy * nz
                        for gz in range(az, az + sz):
                            key = base + gz
                            bucket = grid.get(key)
                            if bucket is None:
                                # array('i'), а не list: миллионы Python-int в
                                # корзинах - это ~200 МБ RAM и +0.2-0.6 c к
                                # разбору кэша (создание int-объектов держит GIL).
                                grid[key] = array("i", (i,))
                            else:
                                bucket.append(i)
            # Предохранитель памяти: ячейка стоит ~330 Б (dict-int-ключ + array)
            # и ~4 Б на ссылку. Без него большая карта (de_eldorado: 5.76M
            # ячеек / 70M ссылок) занимала 2.3 ГБ и 13 c на распаковку кэша -
            # это фриз оверлея. Огрубляем сетку до бюджета: число занятых
            # ячеек ~ 1/cell^2, поэтому делим на sqrt(превышение). Явно
            # заданный cell не трогаем (его выбрал вызывающий).
            if cell or len(grid) <= _MAX_GRID_CELLS:
                break
            new_cell = self.cell_size * math.sqrt(len(grid) / float(_MAX_GRID_CELLS))
            if new_cell <= self.cell_size * 1.02:
                # превышение мизерное: огрубление не оправдано, оставляем как есть
                break
            del grid
            gc.collect()
            self.cell_size = new_cell
        self.grid = grid
        self.cmin = (0, 0, 0)
        self.cmax = (cx1, cy1, cz1)

    @property
    def node_count(self) -> int:
        """Совместимость: 'сколько узлов' - для сетки = число ячеек."""
        return len(self.grid)

    # ---------- плоская форма (кэш / быстрый трейс) ----------
    def to_flat(self):
        """Плоский массив float32 [v0x,v0y,v0z, v1..., v2...] * n (мемоизируется)."""
        flat = getattr(self, "_flat", None)
        if flat is None:
            flat = array("f", chain.from_iterable(
                (t.v0.x, t.v0.y, t.v0.z,
                 t.v1.x, t.v1.y, t.v1.z,
                 t.v2.x, t.v2.y, t.v2.z) for t in self.triangles))
            self._flat = flat
        return flat

    def shrink(self):
        """Перейти на плоский буфер и отпустить объекты Triangle+Vec3.

        Для de_inferno/de_cbble это единицы/десятки МБ вместо сотен; трейс
        после shrink идёт по быстрому пути (без создания Vec3 на каждый луч).
        """
        flat = self.to_flat()
        self.triangles = TriangleList(flat)
        return self

    @classmethod
    def from_flat(cls, flat, grid, cell_size, origin, cmin=None, cmax=None,
                  count=None):
        """Собрать BVH из плоского буфера + готовой сетки (без объектов)."""
        b = cls.__new__(cls)
        b._flat = flat
        b.triangles = TriangleList(flat, count)
        b.grid = grid
        b.cell_size = float(cell_size)
        b.origin = origin if isinstance(origin, Vec3) else Vec3(*origin)
        b.cmin = tuple(cmin) if cmin is not None else None
        b.cmax = tuple(cmax) if cmax is not None else None
        return b


# ---------- intersect ----------
def intersect_ray_triangle(origin: Vec3, direction: Vec3, t: Triangle):
    """Möller–Trumbore. direction НОРМИРОВАННЫЙ. Возвращает дистанцию (t вдоль
    луча) или None."""
    eps = 1e-8
    e1 = t.v1 - t.v0
    e2 = t.v2 - t.v0
    p = direction.cross(e2)
    det = e1.dot(p)
    if abs(det) < eps:
        return None
    inv_det = 1.0 / det
    tv = origin - t.v0
    u = tv.dot(p) * inv_det
    if u < 0.0 or u > 1.0:
        return None
    q = tv.cross(e1)
    v = direction.dot(q) * inv_det
    if v < 0.0 or u + v > 1.0:
        return None
    dist = e2.dot(q) * inv_det
    if dist < 0.0:
        return None
    return dist


def ray_trace_bvh(bvh: BVH, origin: Vec3, end: Vec3):
    """3D-DDA (Amanatides & Woo) по сетке + точные треугольники.

    Возвращает {"dist": d, "end": origin + dir*d} ближайшего попадания в
    (0, |end-origin|], или None."""
    direction = end - origin
    length = direction.length()
    # Ит.50: не-конечные координаты (NaN/inf) -> None, а не краш. eye/target
    # читаются из памяти процесса (bvh_line_of_sight / triggerbot); транзиентный
    # сбой чтения может отдать NaN/inf. Старый guard `length < 1e-9` их НЕ
    # ловил (сравнение с NaN/inf всегда False), и int(math.floor(NaN)) ->
    # ValueError, int(inf*3) -> OverflowError. Теперь: не-конечная/нулевая
    # длина или пустая сетка -> None (попаданий нет), публичная функция
    # fail-safe. Конечный положительный случай не тронут.
    if not math.isfinite(length) or length < 1e-9 or not bvh.grid or bvh.cmin is None:
        return None
    direction = direction / length

    cell = bvh.cell_size
    inv_cell = 1.0 / cell
    o = bvh.origin
    dx = direction.x
    dy = direction.y
    dz = direction.z

    # стартовая ячейка (floor: координаты могут быть отрицательными/вне карты)
    fx = (origin.x - o.x) * inv_cell
    fy = (origin.y - o.y) * inv_cell
    fz = (origin.z - o.z) * inv_cell
    ix = int(math.floor(fx))
    iy = int(math.floor(fy))
    iz = int(math.floor(fz))

    # шаг по каждой оси
    sx = 1 if dx > 0 else (-1 if dx < 0 else 0)
    sy = 1 if dy > 0 else (-1 if dy < 0 else 0)
    sz = 1 if dz > 0 else (-1 if dz < 0 else 0)

    INF = float("inf")

    # Дистанция (в параметре луча) до первой границы ячейки по каждой оси.
    # Инлайн вместо вложенной функции _init(): экономия 3× call overhead
    # (~150-300 нс суммарно на луч, мелочь но бесплатно).
    if sx > 0:
        tx = (math.floor(fx) + 1.0 - fx) * cell / abs(dx)
    elif sx < 0:
        tx = (fx - math.floor(fx)) * cell / abs(dx)
    else:
        tx = INF

    if sy > 0:
        ty = (math.floor(fy) + 1.0 - fy) * cell / abs(dy)
    elif sy < 0:
        ty = (fy - math.floor(fy)) * cell / abs(dy)
    else:
        ty = INF

    if sz > 0:
        tz = (math.floor(fz) + 1.0 - fz) * cell / abs(dz)
    elif sz < 0:
        tz = (fz - math.floor(fz)) * cell / abs(dz)
    else:
        tz = INF

    tdx = cell / abs(dx) if sx else INF
    tdy = cell / abs(dy) if sy else INF
    tdz = cell / abs(dz) if sz else INF

    grid = bvh.grid
    tris = bvh.triangles
    flat = getattr(bvh, "_flat", None)
    cmin = bvh.cmin
    cmax = bvh.cmax

    ox = origin.x
    oy = origin.y
    oz = origin.z

    # Раскладка int-ключей ячейки: key = (gx-gx0)*nyz + (gy-gy0)*nz + (gz-gz0).
    # Восстанавливается из cmin/cmax (они лежат в кэше), поэтому в payload
    # сетки ничего лишнего. Выход за границы бокса отсекается сравнениями:
    # без них отрицательный индекс по одной оси складывался бы с соседней
    # строкой и давал ложные попадания.
    gx0, gy0, gz0 = cmin
    gx1, gy1, gz1 = cmax
    nz = gz1 - gz0 + 1
    nyz = (gy1 - gy0 + 1) * nz

    closest_dist = length

    # guard: максимум шагов - обход длины луча по сетке с запасом
    max_steps = int((length / cell) * 3.0) + 64
    guard = 0
    while guard <= max_steps:
        guard += 1
        # NOTE: НЕ ломаем цикл по выходу за occupied-область: рейка может
        # НАЧАТЬСЯ снаружи блока (з-высота игрока/камеры) и войти в него
        # позже - ложный early-break давал 0 попаданий на длинных рейках.
        # Обход ограничен max_steps (length/cell*3+64) и обрывом по
        # closest_dist: пусто-ячейки дёшевы (dict-miss).
        if gx0 <= ix <= gx1 and gy0 <= iy <= gy1 and gz0 <= iz <= gz1:
            bucket = grid.get((ix - gx0) * nyz + (iy - gy0) * nz + (iz - gz0))
            if bucket:
                if flat is None:
                    for ti in bucket:
                        d = intersect_ray_triangle(origin, direction, tris[ti])
                        if d is not None and d < closest_dist:
                            closest_dist = d
                else:
                    # Быстрый путь: Möller–Trumbore по float32-буферу, без
                    # создания Vec3/Triangle на каждый треугольник.
                    for ti in bucket:
                        k = ti * 9
                        ax = flat[k]
                        ay = flat[k + 1]
                        az = flat[k + 2]
                        e1x = flat[k + 3] - ax
                        e1y = flat[k + 4] - ay
                        e1z = flat[k + 5] - az
                        e2x = flat[k + 6] - ax
                        e2y = flat[k + 7] - ay
                        e2z = flat[k + 8] - az
                        px = dy * e2z - dz * e2y
                        py = dz * e2x - dx * e2z
                        pz = dx * e2y - dy * e2x
                        det = e1x * px + e1y * py + e1z * pz
                        if -_EPS < det < _EPS:
                            continue
                        inv = 1.0 / det
                        tvx = ox - ax
                        tvy = oy - ay
                        tvz = oz - az
                        u = (tvx * px + tvy * py + tvz * pz) * inv
                        if u < 0.0 or u > 1.0:
                            continue
                        qx = tvy * e1z - tvz * e1y
                        qy = tvz * e1x - tvx * e1z
                        qz = tvx * e1y - tvy * e1x
                        v = (dx * qx + dy * qy + dz * qz) * inv
                        if v < 0.0 or u + v > 1.0:
                            continue
                        dist = (e2x * qx + e2y * qy + e2z * qz) * inv
                        if dist < 0.0 or dist >= closest_dist:
                            continue
                        closest_dist = dist

        # шаг в следующую ячейку по оси с минимальной t
        if tx <= ty and tx <= tz:
            if tx >= closest_dist:
                break
            ix += sx
            tx += tdx
        elif ty <= tz:
            if ty >= closest_dist:
                break
            iy += sy
            ty += tdy
        else:
            if tz >= closest_dist:
                break
            iz += sz
            tz += tdz

    if closest_dist < length:
        # best_end вычисляется ОДИН раз после цикла, а не при каждом
        # обновлении closest_dist внутри hot loop (-2 аллокации Vec3
        # на каждое промежуточное попадание).
        return {"dist": closest_dist,
                "end": Vec3(ox + dx * closest_dist,
                            oy + dy * closest_dist,
                            oz + dz * closest_dist)}
    return None
