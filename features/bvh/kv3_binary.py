# -*- coding: utf-8 -*-
"""Бинарный KV3 (v4/v5) - чистый Python-декодер.

Порт battle-tested реализации vesta (reference/vesta-main/src/assets/kv3.cpp).
Нужен для BVH-geometry: world_physics.vmdl_c в актуальном CS2 - бинарный KV3 v5
(ZSTD), старый текстовый путь (parser_vmdl, latin-1) по нему даёт 0 треугольников.

VMDL-обёртка (world_physics.vmdl_c):
    u32 file_size, u16 header_version(=12), u16 version,
    u32 block_offset (относительно СЕБЯ), u32 block_count
    таблица: [4cc u32][rel_offset u32 (относительно СЕБЯ)][size u32]
    absolute = entry_pos + 4 + rel_offset
    Блоки: "PHYS" (геометрия = бинарный KV3), "CTRL", "RED2", "DATA".

Сжатие KV3-документа: method 0 = raw, 1 = LZ4-блоки (чистый Python / пакет lz4),
2 = ZSTD (пакет zstandard - обязателен для актуальных карт).

Контракт decode():
    object -> dict, array -> list, string -> str, number -> int/float,
    bool -> bool, null -> None, binary blob -> bytes.
"""
from __future__ import annotations

import struct
from typing import Any, Dict, List, Optional

__all__ = ["KV3Error", "decode", "is_kv3_binary", "unwrap_vmdl"]


class KV3Error(ValueError):
    """Некорректный/несовместимый KV3-блок."""


_KV3_PREFIX = 0x4B563300           # (magic & 0xFFFFFF00) == KV3 binary
_KV3_LEGACY_TEXT = 0x03564B56      # text-wrapped (MAGIC0) - не читается здесь
_TRAILER = 0xFFEEDD00

# node_type (enum node_type из kv3.cpp)
N_NULL = 1
N_BOOL = 2
N_I64 = 3
N_U64 = 4
N_DOUBLE = 5
N_STRING = 6
N_BLOB = 7
N_ARRAY = 8
N_OBJECT = 9
N_ARRAY_TYPED = 10
N_I32 = 11
N_U32 = 12
N_BOOL_T = 13
N_BOOL_F = 14
N_I64_0 = 15
N_I64_1 = 16
N_DBL_0 = 17
N_DBL_1 = 18
N_FLOAT = 19
N_I16 = 20
N_U16 = 21
N_I8 = 22
N_U8 = 23
N_ARRAY_BYTELEN = 24
N_ARRAY_AUX = 25
# Новые компактные скаляры (cs2 18.11.2026, de_cbble): int32 0/1 без
# данных в пулах - сериализатор пишет их вместо int64_zero/one.
N_I32_0 = 26
N_I32_1 = 27


def is_kv3_binary(data: bytes) -> bool:
    if len(data) < 4:
        return False
    magic = struct.unpack_from("<I", data, 0)[0]
    if magic == _KV3_LEGACY_TEXT:
        return False
    return (magic & 0xFFFFFF00) == _KV3_PREFIX


def unwrap_vmdl(data: bytes) -> Optional[bytes]:
    """PHYS-блок из VMDL-обёртки; None, если data не VMDL-обёртка."""
    if len(data) < 16:
        return None
    _fsz, hver, _ver, boff, bcnt = struct.unpack_from("<IHHII", data, 0)
    # Ит.55 (vesta resource.cpp::parse parity): block_count capped at 256 (vesta rejects > 256; a real CS2 world_physics.vmdl_c has 2-4 blocks: PHYS/CTRL/RED2/DATA). Was 512. Tightening to the reference bound rejects a corrupt header claiming block_count in (256, 512] up front instead of entering the per-block loop; no effect on real files.
    if hver != 12 or not (1 <= bcnt <= 256):
        return None
    table = 8 + boff
    for i in range(bcnt):
        e = table + i * 12
        if e + 12 > len(data):
            return None
        if data[e:e + 4] == b"PHYS":
            roff, size = struct.unpack_from("<II", data, e + 4)
            ab = e + 4 + roff
            if ab + size > len(data):
                return None
            return data[ab:ab + size]
    return None


# ------------------- LZ4 raw block (чистый Python) -------------------
def _lz4_block_decompress(src: bytes, dst_len: int, prior: bytes = b"") -> bytes:
    """Ит.40 (партитет с vesta decode_blobs/lz4_chain_decode): `prior` - окно
    последних <=65535 байт предшествующего выхода (LZ4 sliding window для
    chained-декода, LZ4_decompress_safe_continue в C++ референсе). Без
    prior (по умолчанию) - самодостаточный блок, поведение прежнее.
    Возвращает ТОЛЬКО новый вывод чанка (len == dst_len)."""
    out = bytearray(prior)
    base0 = len(out)
    i, n = 0, len(src)
    while i < n:
        token = src[i]; i += 1
        lit = token >> 4
        if lit == 15:
            while True:
                b = src[i]; i += 1
                lit += b
                if b != 255:
                    break
        if i + lit > n:
            raise KV3Error("lz4: literal overrun")
        out += src[i:i + lit]
        i += lit
        if i >= n:
            break
        ml = (token & 0x0F) + 4
        if (token & 0x0F) == 15:
            while True:
                b = src[i]; i += 1
                ml += b
                if b != 255:
                    break
        if i + 2 > n:
            raise KV3Error("lz4: truncated offset")
        off = src[i] | (src[i + 1] << 8); i += 2
        base = len(out)
        # Ит.40: off отсчитывается от текущего конца (включая prior-окно);
        # off > base = ссылка в несуществующее прошлое (невалидно и в
        # блоке, и в chain). Python-скобок out[base-off+k] при off>base
        # заворачивался бы в отрицательный индекс -> тише-коррупция; guard.
        if off == 0 or off > base:
            raise KV3Error("lz4: bad back-reference")
        for k in range(ml):
            out.append(out[base - off + k])
    new_out = out[base0:]
    if len(new_out) != dst_len:
        raise KV3Error("lz4: size mismatch (%d != %d)" % (len(new_out), dst_len))
    return bytes(new_out)


def _decompress_frame(method: int, comp: bytes, uncomp: int, chunk_start: int = 0) -> bytes:
    if method == 0:
        raw = bytes(comp[:uncomp])
        if len(raw) != uncomp:
            raise KV3Error("raw frame: size mismatch")
        return raw
    if method == 1:
        try:
            import lz4.block  # type: ignore
            return lz4.block.decompress(comp, uncompressed_size=uncomp)
        except ImportError:
            return _lz4_block_decompress(comp, uncomp)
        except Exception as e:
            # Ит.46: повреждённый LZ4-чанк = typed KV3Error (не struct/error
            # из-под lz4), чтобы corrupt world_physics деградировал в [] через
            # единственный `except KV3Error` в parse_world_physics.
            raise KV3Error("LZ4 frame decompress failed: %s" % e) from e
    if method == 2:
        try:
            import zstandard  # type: ignore
        except ImportError as e:
            raise KV3Error(
                "KV3 v5 использует ZSTD, но пакет 'zstandard' не установлен. "
                "Установите: pip install zstandard") from e
        try:
            return zstandard.ZstdDecompressor().decompress(comp, max_output_size=uncomp)
        except Exception as e:
            # Ит.46: повреждённый ZSTD-фрейм -> typed KV3Error (см. above).
            raise KV3Error("ZSTD frame decompress failed: %s" % e) from e
    raise KV3Error("неизвестный метод сжатия KV3: %d" % method)


# ------------------- курсор -------------------
class _R:
    __slots__ = ("d", "p", "n")

    def __init__(self, data: bytes, start: int, end: int):
        self.d = data
        self.p = start
        self.n = end

    def remaining(self) -> int:
        return self.n - self.p

    def read(self, k: int) -> bytes:
        if self.p + k > self.n:
            raise KV3Error("truncated read")
        b = self.d[self.p:self.p + k]
        self.p += k
        return b

    def _need(self, k: int) -> None:
        # Ит.46 (партитет с vesta cursor::read): выход за конец буфера =
        # "truncated read" -> typed KV3Error, а не struct.error/IndexError
        # (сырой struct.unpack_from на коротком буфере). Без этой защиты
        # коррумпированный KV3 с валидным magic+version но ложным/обрезанным
        # хедером срывал декодер НЕтипизированным исключением, которое
        # parse_world_physics (ловит только KV3Error) не перехватывало.
        if self.p + k > self.n:
            raise KV3Error("truncated KV3 buffer (%d bytes left)" % (self.n - self.p))

    def u8(self) -> int:
        self._need(1)
        v = self.d[self.p]; self.p += 1
        return v

    def u16(self) -> int:
        self._need(2)
        v = struct.unpack_from("<H", self.d, self.p)[0]; self.p += 2
        return v

    def i16(self) -> int:
        self._need(2)
        v = struct.unpack_from("<h", self.d, self.p)[0]; self.p += 2
        return v

    def u32(self) -> int:
        self._need(4)
        v = struct.unpack_from("<I", self.d, self.p)[0]; self.p += 4
        return v

    def i32(self) -> int:
        self._need(4)
        v = struct.unpack_from("<i", self.d, self.p)[0]; self.p += 4
        return v

    def u64(self) -> int:
        self._need(8)
        v = struct.unpack_from("<Q", self.d, self.p)[0]; self.p += 8
        return v

    def i64(self) -> int:
        self._need(8)
        v = struct.unpack_from("<q", self.d, self.p)[0]; self.p += 8
        return v

    def f32(self) -> float:
        self._need(4)
        v = struct.unpack_from("<f", self.d, self.p)[0]; self.p += 4
        return v

    def f64(self) -> float:
        self._need(8)
        v = struct.unpack_from("<d", self.d, self.p)[0]; self.p += 8
        return v


def _align_up(off: int, align: int) -> int:
    return (off + align - 1) & ~(align - 1)


class _Pools:
    __slots__ = ("b1", "b2", "b4", "b8")

    def __init__(self, storage: bytes, off1: int, n1: int, off2: int, n2: int,
                 off4: int, n4: int, off8: int, n8: int):
        self.b1 = _R(storage, off1, off1 + n1)
        self.b2 = _R(storage, off2, off2 + n2)
        self.b4 = _R(storage, off4, off4 + n4)
        self.b8 = _R(storage, off8, off8 + n8)


def _layout_pools(storage: bytes, off: int, n1: int, n2: int, n4: int, n8: int,
                  version: int):
    """Раскладка пулов: n1/n2/n4/n8 - ЧИСЛО ЭЛЕМЕНТОВ (не байты), как в
    заголовке KV3. Байтовый размер пула = элементов * размер элемента."""
    o1 = off
    b1 = n1 * 1
    o2 = _align_up(o1 + b1, 2)
    b2 = n2 * 2
    o4 = _align_up(o2 + b2, 4)
    b4 = n4 * 4
    o8 = _align_up(o4 + b4, 8)
    b8 = n8 * 8
    p = _Pools(storage, o1, b1, o2, b2, o4, b4, o8, b8)
    end = o8 + b8
    if n8 == 0 and version < 5:
        end = _align_up(end, 8)
    return p, end


def _read_null_term(buf: bytes, cur: _R) -> str:
    start = cur.p
    end = buf.find(b"\x00", start)
    if end < 0 or end > cur.n:
        raise KV3Error("unterminated KV3 string")
    s = buf[start:end].decode("utf-8", "replace")
    cur.p = end + 1
    return s


class _Ctx:
    __slots__ = ("version", "types", "object_lengths", "blob_lengths",
                 "blobs", "strings", "main", "aux")

    def __init__(self, version: int):
        self.version = version
        self.types = _R(b"", 0, 0)
        self.object_lengths = _R(b"", 0, 0)
        self.blob_lengths = _R(b"", 0, 0)
        self.blobs = _R(b"", 0, 0)
        self.strings: List[str] = []
        self.main = None
        self.aux = None

    def read_type(self) -> int:
        db = self.types.u8()
        if self.version >= 3:
            if db & 0x80:
                self.types.u8()
            if db & 0x40:
                self.types.u8()
            return db & 0x3F
        if db & 0x80:
            self.types.u8()
        return db & 0x7F

    def string_at(self, sid: int) -> str:
        s = self.strings
        if 0 <= sid < len(s):
            return s[sid]
        return ""


def _read_value(ctx: _Ctx, t: int, lane: _Pools) -> Any:
    main = ctx.main
    if t == N_NULL:
        return None
    if t == N_BOOL_T:
        return True
    if t == N_BOOL_F:
        return False
    if t == N_I64_0:
        return 0
    if t == N_I64_1:
        return 1
    if t == N_DBL_0:
        return 0.0
    if t == N_DBL_1:
        return 1.0
    if t == N_I32_0:
        return 0
    if t == N_I32_1:
        return 1
    if t == N_BOOL:
        return lane.b1.u8() != 0
    if t == N_I8:
        b = lane.b1.u8()
        return b - 256 if b >= 128 else b
    if t == N_U8:
        return lane.b1.u8()
    if t == N_I16:
        return lane.b2.i16()
    if t == N_U16:
        return lane.b2.u16()
    if t == N_I32:
        return lane.b4.i32()
    if t == N_U32:
        return lane.b4.u32()
    if t == N_FLOAT:
        return lane.b4.f32()
    if t == N_I64:
        return lane.b8.i64()
    if t == N_U64:
        return lane.b8.u64()
    if t == N_DOUBLE:
        return lane.b8.f64()
    if t == N_STRING:
        return ctx.string_at(main.b4.i32())
    if t == N_BLOB:
        if ctx.version < 2:
            length = main.b4.i32()
            if length <= 0:
                return b""
            return bytes(lane.b1.read(length))
        length = ctx.blob_lengths.i32()
        if length <= 0:
            return b""
        return bytes(ctx.blobs.read(length))
    if t == N_ARRAY:
        length = main.b4.i32()
        return [_array_elem(ctx) for _ in range(max(length, 0))]
    if t == N_ARRAY_TYPED:
        length = main.b4.i32()
        sub = ctx.read_type()
        return [_read_value(ctx, sub, lane) for _ in range(max(length, 0))]
    if t == N_ARRAY_BYTELEN:
        # length в 1 байте (b1) - как в vesta
        length = main.b1.u8()
        sub = ctx.read_type()
        return [_read_value(ctx, sub, lane) for _ in range(length)]
    if t == N_ARRAY_AUX:
        # vesta: и для byte_length, и для auxiliary_buffer длина в 1 байте (b1);
        # только array_typed читает её из b4 (4 байта). Элементы - из aux-буфера.
        length = main.b1.u8()
        sub = ctx.read_type()
        return [_read_value(ctx, sub, ctx.aux) for _ in range(length)]
    if t == N_OBJECT:
        if ctx.version >= 5:
            length = ctx.object_lengths.i32()
        else:
            length = main.b4.i32()
        d = {}
        for _ in range(max(length, 0)):
            _object_member(ctx, d)
        return d
    raise KV3Error("unknown KV3 node type %d" % t)


def _object_member(ctx: _Ctx, parent: dict) -> None:
    t = ctx.read_type()
    name = ctx.string_at(ctx.main.b4.i32())
    parent[name] = _read_value(ctx, t, ctx.main)


def _array_elem(ctx: _Ctx) -> Any:
    t = ctx.read_type()
    return _read_value(ctx, t, ctx.main)


# ------------------- header -------------------
def _checked_count_i32(inp: _R, what: str) -> int:
    """Ит.40: партитет с vesta checked_count: отрицательный счётчик
    пула/блобов = невалидный хедер (не молчаливые 4ГБ-байты)."""
    v = inp.i32()
    if v < 0:
        raise KV3Error("kv3: negative " + what)
    return v


def _read_header(inp: _R, version: int) -> Dict[str, Any]:
    h: Dict[str, Any] = {}
    inp.read(16)
    h["method"] = inp.u32()
    if h["method"] > 2:
        raise KV3Error("unknown KV3 compression method %d" % h["method"])
    inp.u16()
    h["frame"] = inp.u16()
    # Ит.40: референс читает как i32 и проверяет >= 0 (checked_count);
    # u32-чтение давало бы 4ГБ-мусор и тайский сбой в slice ниже.
    h["n1"] = _checked_count_i32(inp, "byte pool size")
    h["n4"] = _checked_count_i32(inp, "int pool size")
    h["n8"] = _checked_count_i32(inp, "eight-byte pool size")
    h["types"] = inp.u32()
    inp.u16()
    inp.u16()
    h["uncomp"] = inp.u32()
    h["comp"] = inp.u32()
    h["blobs"] = inp.u32()
    h["blob_bytes"] = inp.u32()
    h["n2"] = _checked_count_i32(inp, "two-byte pool size")
    inp.u32()
    if h["n4"] == 0:
        raise KV3Error("empty int pool (holds the string count)")
    if version >= 5:
        h["bu1"] = inp.u32()
        h["bc1"] = inp.u32()
        h["bu2"] = inp.u32()
        h["bc2"] = inp.u32()
        h["b2_1"] = inp.u32()
        h["b2_2"] = inp.u32()
        h["b2_4"] = inp.u32()
        h["b2_8"] = inp.u32()
        inp.u32()
        h["bu2_objs"] = inp.u32()
        inp.u32()
        inp.u32()
    return h


def _expect_trailer(v: int, where: str) -> None:
    if v != _TRAILER:
        raise KV3Error("missing KV3 trailer (%s, got 0x%08X)" % (where, v))


# ------------------- blobs -------------------
def _decode_blobs(inp: _R, h: dict, version: int, ctx: _Ctx,
                  blob_table: _R) -> None:
    bc = h["blobs"]
    lengths_start = blob_table.p
    blob_table.read(bc * 4)
    ctx.blob_lengths = _R(blob_table.d, lengths_start, lengths_start + bc * 4)
    _expect_trailer(blob_table.u32(), "before the binary blobs")
    method = h["method"]
    if method == 0:
        ctx.blobs = _R(bytes(inp.read(h["blob_bytes"])), 0, h["blob_bytes"])
        _expect_trailer(inp.u32(), "after the binary blobs")
        return
    if method == 1:
        # u16-таблица сжатых чанков сразу после trailer в blob_table
        chunk_sizes: List[int] = []
        total = 0
        p = blob_table
        while p.remaining() >= 2:
            cs = p.u16()
            chunk_sizes.append(cs)
            total += cs
        comp = bytes(inp.read(total))
        out = bytearray()
        off = 0
        base = 0
        for bi in range(bc):
            remaining = struct.unpack_from("<i", ctx.blob_lengths.d,
                                           ctx.blob_lengths.p + bi * 4)[0]
            if remaining < 0:
                remaining = 0
            while remaining > 0:
                want = min(h["frame"], remaining) if h["frame"] else remaining
                cs = chunk_sizes[base]
                # Ит.40: LZ4 chain - 64KB скользящее окно: back-ref в
                # этом чанке может дотягиваться до выхода предыдущих
                # (LZ4_decompress_safe_continue в референсе vesta).
                seg = _lz4_block_decompress(
                    comp[off:off + cs], want, prior=bytes(out[-65535:]))
                off += cs
                base += 1
                out += seg
                remaining -= len(seg)
        if len(out) != h["blob_bytes"]:
            raise KV3Error("LZ4 blob stream size mismatch")
        ctx.blobs = _R(bytes(out), 0, len(out))
        _expect_trailer(inp.u32(), "after the binary blobs")
        return
    if method == 2:
        if version < 5:
            return  # v4+zstd: блобы уже расшифрованы вместе с буфером
        frames = h["bc1"] + h["bc2"]
        if frames > h["comp"]:
            raise KV3Error("buffer sizes exceed the compressed total")
        csz = h["comp"] - frames
        raw = _decompress_frame(2, inp.read(csz), h["blob_bytes"])
        ctx.blobs = _R(raw, 0, len(raw))
        _expect_trailer(inp.u32(), "after the binary blobs")
        return
    raise KV3Error("unknown compression")


# ------------------- document -------------------
def _decode_document(data: bytes, version: int) -> Any:
    inp = _R(data, 4, len(data))
    h = _read_header(inp, version)
    ctx = _Ctx(version)

    if version >= 5:
        buf1 = _decompress_frame(h["method"], inp.read(h["bc1"]), h["bu1"])
        pools1, _ = _layout_pools(buf1, 0, h["n1"], h["n2"], h["n4"], h["n8"], version)
        sc = pools1.b4.i32()
        if sc < 0:
            raise KV3Error("negative string count")
        ctx.strings = [""] * sc
        for i in range(sc):
            ctx.strings[i] = _read_null_term(buf1, pools1.b1)

        buf2 = _decompress_frame(h["method"], inp.read(h["bc2"]), h["bu2"])
        ctx.aux = pools1
        ctx.object_lengths = _R(buf2, 0, h["bu2_objs"] * 4)
        pools2, off2 = _layout_pools(buf2, h["bu2_objs"] * 4, h["b2_1"], h["b2_2"],
                                     h["b2_4"], h["b2_8"], version)
        ctx.main = pools2
        ctx.types = _R(buf2, off2, off2 + h["types"])
        off2 += h["types"]
        if h["blobs"] == 0:
            _expect_trailer(struct.unpack_from("<I", buf2, off2)[0],
                           "after the v5 type stream")
        else:
            blob_table = _R(buf2, off2, len(buf2))
            _decode_blobs(inp, h, version, ctx, blob_table)
    else:
        # v4: один буфер; для ZSTD буфер и блобы ДВУМЯ кадрами в одном
        # сжатом потоке (порт vesta decode_v4_buffer: "the buffer and the
        # blob stream are two consecutive frames counted together").
        # .decompress(max_output_size) отдаст только ПЕРВЫЙ кадр, поэтому
        # читаем потоково (stream_reader) до конца.
        if h["method"] == 2:
            import io
            try:
                import zstandard  # type: ignore
            except ImportError as e:
                raise KV3Error(
                    "KV3 v4 использует ZSTD, но пакет 'zstandard' не "
                    "установлен. Установите: pip install zstandard") from e
            try:
                raw = zstandard.ZstdDecompressor().stream_reader(
                    io.BytesIO(inp.read(h["comp"]))).read()
            except Exception as e:
                # Ит.46: повреждённый ZSTD-поток v4 -> typed KV3Error.
                raise KV3Error("ZSTD v4 stream decompress failed: %s" % e) from e
            if len(raw) < h["uncomp"] + (h["blob_bytes"] if h["blobs"] else 0):
                raise KV3Error("zstd stream shorter than header total")
            buf = raw[:h["uncomp"]]
            blobs_raw = raw[h["uncomp"]:h["uncomp"] + h["blob_bytes"]] if h["blobs"] else b""
        else:
            buf = _decompress_frame(h["method"], inp.read(h["comp"]), h["uncomp"])
            blobs_raw = None
        pools1, region_start = _layout_pools(buf, 0, h["n1"], h["n2"], h["n4"],
                                              h["n8"], version)
        ctx.main = pools1
        ctx.aux = pools1
        sc = pools1.b4.i32()
        if sc < 0:
            raise KV3Error("negative string count")
        ctx.strings = [""] * sc
        # v4-специфика (порт vesta decode_v4_buffer): таблица строк лежит в
        # НАЧАЛЕ типового региона [region_start, region_start+types), type-
        # stream продолжается сразу после последней строки (НЕ в b1-пуле,
        # как в v5).
        region = _R(buf, region_start, region_start + h["types"])
        for i in range(sc):
            ctx.strings[i] = _read_null_term(buf, region)
        if blobs_raw is not None:
            ctx.blobs = _R(blobs_raw, 0, len(blobs_raw))
        region_end = region_start + h["types"]
        ctx.types = _R(buf, region.p, region_end)
        if h["blobs"] == 0:
            _expect_trailer(struct.unpack_from("<I", buf, region_end)[0],
                           "after the v4 type stream")
        else:
            blob_table = _R(buf, region_end, len(buf))
            _decode_blobs(inp, h, version, ctx, blob_table)

    root_type = ctx.read_type()
    return _read_value(ctx, root_type, ctx.main)


def decode(data: bytes) -> Any:
    """Декодировать бинарный KV3-документ (v4/v5). Кидает KV3Error."""
    if len(data) < 4:
        raise KV3Error("block too small")
    magic = struct.unpack_from("<I", data, 0)[0]
    if magic == _KV3_LEGACY_TEXT:
        raise KV3Error("legacy text-wrapped KV3 не поддерживается здесь")
    if (magic & 0xFFFFFF00) != _KV3_PREFIX:
        raise KV3Error("not a KV3 binary block")
    version = magic & 0xFF
    if version not in (4, 5):
        raise KV3Error("unsupported KV3 version %d (only v4/v5)" % version)
    return _decode_document(data, version)
