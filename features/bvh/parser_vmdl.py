# -*- coding: utf-8 -*-
"""geometry: world_physics.vmdl_c -> list of Triangle.

Два пути (автоматический выбор):
  * бинарный KV3 v4/v5 (актуальные CS2-карты): kv3_binary.decode + обход
    m_parts[*].m_rnShape.{m_meshes,m_hulls} - port append_mesh/append_hull
    из reference vesta (map_collision.cpp). Вершины/индексы - из blob-ов
    m_Mesh.m_Vertices / m_Triangles, hull-ы - AABB из m_Hull.m_Bounds.
  * текстовый KV3 (legacy): прежний latin-1/regex-путь (parser_vmdl старый).

Фильтр collision-атрибутов (ит.41, авторитетный референс vesta
map_collision.cpp attribute_is_excluded): включаем ВСЕ меши и юлы, кроме
исключаемых атрибутов - группы "sky" и чисто nav-клик поверхностей
(m_InteractAsStrings все из {playerclip,npcclip,sky} и без csgo_grenadeclip).
Это ИСКЛЮЧЕНИЕ (а не it.38/39 "только default"): на картах, где твёрдая
группа не называется "default", не теряем реальные стены. Без таблицы
m_collisionAttributes -> ничего не исключаем (безопасно: не даём 0 геометрии).
"""
from __future__ import annotations

import struct
from typing import List

from .math3 import Vec3
from .bvh import Triangle
from . import kv3_binary


# ==================== AABB -> 12 треугольников (как в старом парсере) ====================
def _aabb_triangles(mn: Vec3, mx: Vec3) -> List[Triangle]:
    v = [
        Vec3(mn.x, mn.y, mn.z), Vec3(mx.x, mn.y, mn.z),
        Vec3(mx.x, mx.y, mn.z), Vec3(mn.x, mx.y, mn.z),
        Vec3(mn.x, mn.y, mx.z), Vec3(mx.x, mn.y, mx.z),
        Vec3(mx.x, mx.y, mx.z), Vec3(mn.x, mx.y, mx.z),
    ]
    faces = [(0, 1, 2), (0, 2, 3), (4, 5, 6), (4, 6, 7),
             (0, 1, 5), (0, 5, 4), (3, 2, 6), (3, 6, 7),
             (0, 3, 7), (0, 7, 4), (1, 2, 6), (1, 6, 5)]
    return [Triangle(v[a], v[b], v[c]) for a, b, c in faces]


def _is_bytes(v) -> bool:
    return isinstance(v, (bytes, bytearray))
def _attribute_is_excluded(attr) -> bool:
    """Ит.41 (порт vesta map_collision.cpp attribute_is_excluded): True, если
    атрибут надо ИСКЛЮЧИТЬ из геометрии (это не стена). Исключаем только:
      * группа "sky"; ЛИБО
      * чисто nav-клик: m_InteractAsStrings непустая, все элементы из
        {playerclip, npcclip, sky} И среди них нет csgo_grenadeclip.
    Нет данных / нет interact-флагов / есть любой физичный флаг -> НЕ
    исключаем (твёрдая поверхность). Безопасно: не бросаем легитимную
    геометрию - только явно нетвёрдое (небо / nav-клик)."""
    if not isinstance(attr, dict):
        return False
    grp = attr.get("m_CollisionGroupString")
    if isinstance(grp, str) and grp.lower() == "sky":
        return True
    interact = attr.get("m_InteractAsStrings")
    if not isinstance(interact, (list, tuple)) or not interact:
        return False
    flags = []
    for x in interact:
        if isinstance(x, (bytes, bytearray)):
            x = x.decode("latin-1", "ignore")
        flags.append(str(x).lower())
    has_grenade = any(f == "csgo_grenadeclip" for f in flags)
    for f in flags:
        if f not in ("playerclip", "npcclip", "sky"):
            return False
    return not has_grenade


def _excluded_collision_indices(doc) -> set:
    """Ит.41: множество индексов m_collisionAttributes, которые ИСКЛЮЧАЕМ
    (attribute_is_excluded). Нет таблицы / нет исключаемых -> пустое
    множество = включить ВСЕ меши и юлы (безопасный фоллбек, никогда не
    даём 0 геометрии). Используется и бинарным, и текстовым путём."""
    table = doc.get("m_collisionAttributes")
    if not isinstance(table, (list, tuple)):
        return set()
    return {i for i, attr in enumerate(table)
            if _attribute_is_excluded(attr)}




# ==================== бинарный KV3 -> geometry ====================
def _parse_from_kv3(phys: bytes) -> List[Triangle]:
    """phys - сырые байты PHYS-блока (бинарный KV3). Возвращает Triangle.

    Ит.41: меши и юлы фильтруются ИСКЛЮЧЕНИЕМ по vesta attribute_is_excluded
    (группа "sky" + чисто nav-клик поверхности, без csgo_grenadeclip) -
    авторитетный референс map_collision.cpp, которому этот парсер является
    портом. Ит.38/39 "только default" (inclusion) некорректны для карт, где
    твёрдая группа не называется "default" - терялись реальные стены.
    БЕЗОПАСНЫЙ ФОЛЛБЭК: нет таблицы m_collisionAttributes -> ничего не
    исключаем -> ВСЕ меши и юлы (никогда не даём 0 геометрии)."""
    doc = kv3_binary.decode(phys)
    if not isinstance(doc, dict):
        return []

    tris: List[Triangle] = []
    parts = doc.get("m_parts") or []
    excluded = _excluded_collision_indices(doc)
    for part in parts:
        if not isinstance(part, dict):
            continue
        shape = part.get("m_rnShape")
        if not isinstance(shape, dict):
            continue

        # ----- mesh-ы (все) -----
        for m in (shape.get("m_meshes") or []):
            if not isinstance(m, dict):
                continue
            # Ит.41: vesta exclusion (mesh). ca=-1 (нет атрибута) или нет
            # таблицы -> ca not in excluded -> включаем (безопасно).
            ca = m.get("m_nCollisionAttributeIndex")
            ca = int(ca) if isinstance(ca, int) else -1
            if ca in excluded:
                continue
            mesh = m.get("m_Mesh")
            if not isinstance(mesh, dict):
                continue
            verts_blob = mesh.get("m_Vertices")
            tris_blob = mesh.get("m_Triangles")
            if not _is_bytes(verts_blob) or not _is_bytes(tris_blob):
                continue
            nverts = len(verts_blob) // 12
            ntris = len(tris_blob) // 12
            if nverts == 0 or ntris == 0:
                continue
            # 1 float3 на вершину, 1 int3 на индекс
            vx = struct.unpack("<%df" % (3 * nverts), bytes(verts_blob))
            for i in range(ntris):
                a, b, c = struct.unpack_from("<iii", tris_blob, i * 12)
                if a < 0 or b < 0 or c < 0 or a >= nverts or b >= nverts or c >= nverts:
                    continue
                tris.append(Triangle(
                    Vec3(vx[3 * a], vx[3 * a + 1], vx[3 * a + 2]),
                    Vec3(vx[3 * b], vx[3 * b + 1], vx[3 * b + 2]),
                    Vec3(vx[3 * c], vx[3 * c + 1], vx[3 * c + 2]),
                ))

        # ----- hull-ы. Ит.41: та же vesta exclusion и для hull (vesta
        # applies attribute_is_excluded to meshes AND hulls). Точная
        # half-edge триангуляция (порт vesta append_hull); AABB из m_Bounds
        # - фоллбек, если hull-блобов нет.
        for h in (shape.get("m_hulls") or []):
            if not isinstance(h, dict):
                continue
            ca = h.get("m_nCollisionAttributeIndex")
            ca = int(ca) if isinstance(ca, int) else -1
            if ca in excluded:
                continue
            hull = h.get("m_Hull")
            if not isinstance(hull, dict):
                continue
            tris.extend(_hull_triangles(hull))

    return tris


def _hull_triangles(hull: dict) -> List[Triangle]:
    """Порт vesta append_hull: half-edge (m_VertexPositions/m_Edges/m_Faces).
    Если блобов нет - AABB из m_Bounds (12 треугольников)."""
    pos = hull.get("m_VertexPositions")
    edges = hull.get("m_Edges")
    faces = hull.get("m_Faces")
    if _is_bytes(pos) and _is_bytes(edges) and _is_bytes(faces) and len(pos) >= 12:
        n_vert = len(pos) // 12
        n_edge = len(edges) // 4
        if n_vert > 0 and n_edge > 0:
            def _px(i):
                o = i * 12
                return Vec3(struct.unpack_from("<f", pos, o)[0],
                            struct.unpack_from("<f", pos, o + 4)[0],
                            struct.unpack_from("<f", pos, o + 8)[0])

            def _next(e):
                return edges[e * 4 + 0]

            def _origin(e):
                return edges[e * 4 + 2]

            out: List[Triangle] = []
            for face in faces:          # face - uint8 = start edge
                if face >= n_edge:
                    continue
                e = _next(face)
                guard = 0
                while e != face and guard < 256 and e < n_edge:
                    o0 = _origin(face)
                    o1 = _origin(e)
                    o2 = _origin(_next(e))
                    if o0 < n_vert and o1 < n_vert and o2 < n_vert:
                        out.append(Triangle(_px(o0), _px(o1), _px(o2)))
                    e = _next(e)
                    guard += 1
            if out:
                return out

    # фоллбек: AABB
    bounds = hull.get("m_Bounds")
    if isinstance(bounds, dict):
        vmin = bounds.get("m_vMinBounds")
        vmax = bounds.get("m_vMaxBounds")
        if vmin and vmax and len(vmin) >= 3 and len(vmax) >= 3:
            mn = Vec3(float(vmin[0]), float(vmin[1]), float(vmin[2]))
            mx = Vec3(float(vmax[0]), float(vmax[1]), float(vmax[2]))
            return _aabb_triangles(mn, mx)
    return []


# ==================== legacy текстовый путь ====================
import re  # noqa: E402  (используется только в _parse_text)


def _parse_text(phys: bytes) -> List[Triangle]:
    """Старый regex-путь для текстового KV3 (latin-1). Актуальные карты -
    бинарные, поэтому это фоллбек; оставляем для совместимости со старыми vmdl."""
    tris: List[Triangle] = []
    try:
        s = phys.decode("latin-1", errors="ignore")
    except Exception:
        return tris

    def _array(s_, key):
        i = s_.find(key)
        if i == -1:
            return None
        b = s_.find("[", i)
        if b == -1:
            return None
        d = 1
        i = b + 1
        while i < len(s_) and d > 0:
            if s_[i] == "[":
                d += 1
            elif s_[i] == "]":
                d -= 1
            i += 1
        return s_[b + 1:i - 1]

    def _block(s_, start):
        b = s_.find("{", start)
        if b == -1:
            return None
        d = 0
        i = b
        while i < len(s_):
            if s_[i] == "{":
                d += 1
            elif s_[i] == "}":
                d -= 1
                if d == 0:
                    return s_[b:i + 1]
            i += 1
        return None

    def _hex(s_, key):
        i = s_.find(key)
        if i == -1:
            return b""
        h = s_.find("#[", i)
        if h == -1:
            h = s_.find("[", i)
        if h == -1:
            return b""
        # Ит.39b: сравниваем ДВА символа на h ("#["), а не до h
        # (старое s_[h-2:h] = символы до "#" -> никогда не "#[" ->
        # h +1 на "[" -> hex начинался с "[" -> bytes.fromhex бросал
        # -> b"" -> 0 треугольников ИЗ ЛЮБОГО текстового KV3 vmdl).
        h += 2 if s_[h:h + 2] == "#[" else 1
        e = s_.find("]", h)
        if e == -1:
            return b""
        hx = re.sub(r"\s+", "", s_[h:e])
        if len(hx) % 2:
            return b""
        try:
            return bytes.fromhex(hx)
        except Exception:
            return b""

    # Ит.41: меши И юлы фильтруются ИСКЛЮЧЕНИЕМ по vesta
    # attribute_is_excluded (консистентно с бинарным путём). Безопасный
    # фоллбек: нет таблицы m_collisionAttributes -> все меши и юлы
    # (никогда не даём 0 геометрии).

    def _param_int(blk, key):
        i = blk.find(key)
        if i == -1:
            return -1
        eq = blk.find("=", i)
        if eq == -1:
            return -1
        mn = re.search(r"[-+]?\d+", blk[eq + 1:])
        return int(mn.group(0)) if mn else -1

    def _txt_str(blk, key):
        i = blk.find(key)
        if i == -1:
            return None
        eq = blk.find("=", i)
        if eq == -1:
            return None
        q1 = blk.find('"', eq + 1)
        if q1 == -1:
            return None
        q2 = blk.find('"', q1 + 1)
        return blk[q1 + 1:q2] if q2 != -1 else ""

    def _txt_str_list(blk, key):
        i = blk.find(key)
        if i == -1:
            return None
        b = blk.find("[", i)
        if b == -1:
            return None
        e = blk.find("]", b)
        seg = blk[b + 1:(e if e != -1 else len(blk))]
        found = re.findall(r'"([^"]*)"', seg)
        return found or None

    # Ит.41: та же vesta exclusion, что и в бинарном пути.
    excluded = set()
    cattrs = _array(s, "m_collisionAttributes")
    if cattrs:
        for ai, astart in enumerate(re.finditer(r"\{", cattrs)):
            ablk = _block(cattrs, astart.start())
            if not ablk:
                continue
            syn = {}
            grp = _txt_str(ablk, "m_CollisionGroupString")
            if grp is not None:
                syn["m_CollisionGroupString"] = grp
            interact = _txt_str_list(ablk, "m_InteractAsStrings")
            if interact is not None:
                syn["m_InteractAsStrings"] = interact
            if _attribute_is_excluded(syn):
                excluded.add(ai)

    for key, iname in (("m_meshes", "m_Mesh"), ("m_hulls", "m_Hull")):
        arr = _array(s, key)
        if not arr:
            continue
        for mstart in re.finditer(r"\{", arr):
            blk = _block(arr, mstart.start())
            if not blk:
                continue
            inner_i = blk.find(iname)
            if inner_i == -1:
                continue
            inner = _block(blk, inner_i)
            if not inner:
                continue
            # Ит.41: vesta exclusion для mesh И hull (cai=-1/нет таблицы
            # -> cai not in excluded -> включаем, безопасно).
            cai = _param_int(blk, "m_nCollisionAttributeIndex")
            if cai in excluded:
                continue
            if iname == "m_Mesh":
                vb = _hex(inner, "m_Vertices")
                tb = _hex(inner, "m_Triangles")
                if not vb or not tb:
                    continue
                nverts = len(vb) // 12
                ntris = len(tb) // 12
                vx = struct.unpack("<%df" % (3 * nverts), vb) if nverts else ()
                for i in range(ntris):
                    a, b, c = struct.unpack_from("<iii", tb, i * 12)
                    if a < 0 or b < 0 or c < 0 or a >= nverts or b >= nverts or c >= nverts:
                        continue
                    tris.append(Triangle(
                        Vec3(vx[3 * a], vx[3 * a + 1], vx[3 * a + 2]),
                        Vec3(vx[3 * b], vx[3 * b + 1], vx[3 * b + 2]),
                        Vec3(vx[3 * c], vx[3 * c + 1], vx[3 * c + 2]),
                    ))
            else:
                bi = inner.find("m_Bounds")
                if bi == -1:
                    continue
                bnds = _block(inner, bi)
                if not bnds:
                    continue
                mn = _numlist(_array(bnds, "m_vMinBounds"))
                mx = _numlist(_array(bnds, "m_vMaxBounds"))
                if mn and mx and len(mn) >= 3 and len(mx) >= 3:
                    tris.extend(_aabb_triangles(
                        Vec3(mn[0], mn[1], mn[2]), Vec3(mx[0], mx[1], mx[2])))
    return tris


def _numlist(a):
    if not a:
        return None
    vals = []
    for x in re.findall(r"[-+]?[0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?", a):
        try:
            vals.append(float(x))
        except Exception:
            pass
    return vals or None


# ==================== публичное ====================
def parse_world_physics(data: bytes) -> List[Triangle]:
    """data - содержимое world_physics.vmdl_c (VMDL-обёртка или голый KV3).

    1) unwraps VMDL -> PHYS-блок;
    2) если бинарный KV3 - идёт бинарный путь (актуальные карты);
    3) иначе - legacy текстовый путь.
    Возвращает список Triangle (может быть пуст, если geometry не нашлась)."""
    phys = kv3_binary.unwrap_vmdl(data)
    if phys is None:
        phys = data
    if kv3_binary.is_kv3_binary(phys):
        try:
            return _parse_from_kv3(phys)
        except kv3_binary.KV3Error:
            return []
    return _parse_text(phys)
