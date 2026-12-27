# -*- coding: utf-8 -*-
"""Нативный ускоритель трассировки BVH (C DLL + cffi ABI).

bvh.py остаётся эталоном и fallback'ом. Здесь:
  * NativeIndex - плоская хеш-таблица сетки (key -> off,cnt в refs), строится
    один раз на BVH и кэшируется на объекте bvh (bvh._native_index);
  * trace_batch(bvh, rays) - пакет лучей [ox,oy,oz,ex,ey,ez]*n одним вызовом C;
  * trace_ray(bvh, origin, end) - тот же контракт, что ray_trace_bvh
    ({"dist","end"} или None), но без Python-цикла DDA;
  * trace_hit(bvh, ox,oy,oz, ex,ey,ez) - (dist, nx,ny,nz) ближайшего
    попадания: нормаль треугольника, развёрнутая против луча (отскоки).

Если DLL нет/не загрузилась - available() = False, все вызовы возвращают
None, вызывающий код откатывается на чистый Python.
"""
from __future__ import annotations

import os
import threading
from array import array

_LOCK = threading.Lock()
_FFI = None
_LIB = None

try:
    from cffi import FFI as _FFI_CLS
    _f = _FFI_CLS()
    _f.cdef("""
        void *bvh_index_create(const float *tris, int32_t n_tris,
                               const int32_t *keys, const int32_t *offs,
                               const int32_t *refs, int32_t n_cells,
                               double cell, double ox, double oy, double oz,
                               int32_t gx0, int32_t gy0, int32_t gz0,
                               int32_t gx1, int32_t gy1, int32_t gz1);
        void bvh_index_destroy(void *handle);
        void bvh_trace_batch(void *handle, const double *rays, int32_t n,
                             double *out);
        void bvh_trace_batch_norm(void *handle, const double *rays, int32_t n,
                                  double *out_dist, double *out_norm);
    """)
    _DLL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "_bvh_native.dll")
    if os.path.isfile(_DLL_PATH):
        _LIB = _f.dlopen(_DLL_PATH)
        _FFI = _f
except Exception:
    _FFI = None
    _LIB = None


def available() -> bool:
    return _LIB is not None and _FFI is not None


class NativeIndex:
    __slots__ = ("lib", "handle", "bvh", "_tris", "_keys", "_offs", "_refs",
                 "_tri_buf", "_keys_buf", "_offs_buf", "_refs_buf")

    def __init__(self, lib, handle, bvh, tris, keys, offs, refs,
                 tri_buf, keys_buf, offs_buf, refs_buf):
        self.lib = lib
        self.handle = handle
        self.bvh = bvh
        # Держим Python-буферы живыми: C использует указатели на них.
        self._tris = tris
        self._keys = keys
        self._offs = offs
        self._refs = refs
        self._tri_buf = tri_buf
        self._keys_buf = keys_buf
        self._offs_buf = offs_buf
        self._refs_buf = refs_buf

    def __del__(self):
        try:
            h = getattr(self, "handle", None)
            if h is not None and self.lib is not None:
                self.lib.bvh_index_destroy(h)
                self.handle = None
        except Exception:
            pass


def get_index_cached(bvh):
    """Уже собранный NativeIndex или None (НИЧЕГО не строит)."""
    try:
        idx = getattr(bvh, "_native_index", None)
        if idx is not None and idx.bvh is bvh:
            return idx
    except Exception:
        pass
    return None


def get_index(bvh):
    """NativeIndex для bvh (строится лениво и мемоизируется) или None."""
    if _LIB is None or _FFI is None or bvh is None:
        return None
    try:
        idx = getattr(bvh, "_native_index", None)
        if idx is not None and idx.bvh is bvh:
            return idx
    except Exception:
        pass
    grid = getattr(bvh, "grid", None)
    if not grid:
        return None
    with _LOCK:
        try:
            idx = getattr(bvh, "_native_index", None)
            if idx is not None and idx.bvh is bvh:
                return idx
        except Exception:
            pass
        try:
            flat = getattr(bvh, "_flat", None)
            if flat is None:
                flat = bvh.to_flat()
            if not isinstance(flat, array):
                flat = array("f", flat)
            if flat.typecode != "f":
                flat = array("f", flat)
            cmin = bvh.cmin
            cmax = bvh.cmax
            if cmin is None or cmax is None:
                return None
            o = bvh.origin
            keys = array("i")
            offs = array("i", (0,))
            refs = array("i")
            # Локальные ссылки на append/extend ускоряют сборку CSR.
            k_append = keys.append
            r_extend = refs.extend
            o_append = offs.append
            n_refs = 0
            for k, bucket in grid.items():
                if not bucket:
                    continue
                k_append(int(k))
                r_extend(bucket)
                n_refs += len(bucket)
                o_append(n_refs)
            n_cells = len(keys)
            if n_cells == 0:
                return None
            tri_buf = _FFI.from_buffer("const float *", flat)
            keys_buf = _FFI.from_buffer("const int32_t *", keys)
            offs_buf = _FFI.from_buffer("const int32_t *", offs)
            refs_buf = _FFI.from_buffer("const int32_t *", refs)
            n_tris = len(flat) // 9
            handle = _LIB.bvh_index_create(
                tri_buf, n_tris, keys_buf, offs_buf, refs_buf, n_cells,
                float(bvh.cell_size),
                float(o.x), float(o.y), float(o.z),
                int(cmin[0]), int(cmin[1]), int(cmin[2]),
                int(cmax[0]), int(cmax[1]), int(cmax[2]))
            if not handle:
                return None
            idx = NativeIndex(_LIB, handle, bvh, flat, keys, offs, refs,
                              tri_buf, keys_buf, offs_buf, refs_buf)
            try:
                bvh._native_index = idx
            except Exception:
                pass
            return idx
        except Exception:
            return None


def trace_batch(bvh, rays_buf, n):
    """Пакет лучей. rays_buf: array('d')/буфер длины 6*n; n - число лучей.

    Возвращает list[float] длиной n (dist или -1.0) или None, если нативный
    путь недоступен."""
    idx = get_index(bvh)
    if idx is None or not rays_buf or n <= 0:
        return None
    try:
        if not isinstance(rays_buf, array) or rays_buf.typecode != "d":
            rays_buf = array("d", rays_buf)
        in_c = _FFI.from_buffer("const double *", rays_buf)
        out = array("d", bytes(8 * n))
        out_c = _FFI.from_buffer("double *", out)
        _LIB.bvh_trace_batch(idx.handle, in_c, int(n), out_c)
        return out.tolist()
    except Exception:
        return None


def trace_ray(bvh, origin, end):
    """Аналог ray_trace_bvh по контракту: dict {"dist","end"} или None.

    None - гарантированный промах. Исключение (сбой cffi/индекса) не
    глотается: collision.trace_ray ловит его и откатывается на Python.
    """
    idx = get_index(bvh)
    if idx is None:
        return None
    ox = float(origin.x); oy = float(origin.y); oz = float(origin.z)
    ex = float(end.x); ey = float(end.y); ez = float(end.z)
    rays = array("d", (ox, oy, oz, ex, ey, ez))
    in_c = _FFI.from_buffer("const double *", rays)
    out = array("d", (0.0,))
    out_c = _FFI.from_buffer("double *", out)
    _LIB.bvh_trace_batch(idx.handle, in_c, 1, out_c)
    d = out[0]
    if d < 0.0:
        return None
    dx = ex - ox; dy = ey - oy; dz = ez - oz
    length = (dx * dx + dy * dy + dz * dz) ** 0.5
    if length < 1e-9:
        return None
    inv = 1.0 / length
    dx *= inv; dy *= inv; dz *= inv
    from .math3 import Vec3
    return {"dist": float(d),
            "end": Vec3(ox + dx * d, oy + dy * d, oz + dz * d)}


def trace_hit(bvh, ox, oy, oz, ex, ey, ez, build=True):
    """Луч + нормаль попадания: (dist, nx, ny, nz) или None.

    Нормаль нормализована и развёрнута против луча - пригодна для отскока.
    None означает промах ИЛИ недоступность native (DLL нет / индекс не
    собран). build=False не собирает индекс: сборка стоит сотни мс, и её
    нельзя запускать из кадра (греет фоновый воркер).
    """
    idx = get_index(bvh) if build else get_index_cached(bvh)
    if idx is None:
        return None
    try:
        rays = array("d", (ox, oy, oz, ex, ey, ez))
        in_c = _FFI.from_buffer("const double *", rays)
        dist = array("d", (0.0,))
        norm = array("d", (0.0, 0.0, 1.0))
        _LIB.bvh_trace_batch_norm(idx.handle, in_c, 1,
                                  _FFI.from_buffer("double *", dist),
                                  _FFI.from_buffer("double *", norm))
        d = dist[0]
        if d < 0.0:
            return None
        return (float(d), float(norm[0]), float(norm[1]), float(norm[2]))
    except Exception:
        return None
