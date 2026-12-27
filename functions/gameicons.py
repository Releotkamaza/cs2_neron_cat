# -*- coding: utf-8 -*-
"""Одноцветные иконки оружия и гранат CS2 в локальном кэше
`cache/icons/icons.bin`.

Зачем кэш: иконки лежат внутри `pak01_dir.vpk` как SVG-ресурсы
(`panorama/images/icons/equipment/*.vsvg_c`). Растеризация SVG (cairosvg)
на каждый запуск панели дорога, поэтому игру читаем ОДИН раз и складываем
готовые RGBA рядом с остальным кэшем проекта.

Правило: кэш пересобирается только если файла нет, его версия не совпала или
сменился номер билда игры (тогда Valve могла перерисовать иконки). Иначе это
просто чтение файла (~10 мс) без обращения к VPK.

Игра при этом не запускается и не требуется: VPK только читается с диска.

API для фич (ESP, хелпер гранат):
    from functions import gameicons
    icon = gameicons.get("ak47")   # (w, h, rgba) либо None
    # первый вызов после старта: если кэша нет - сборка уходит в фон,
    # get() сразу вернёт None, иконки появятся через пару секунд.

CLI:
    python -X utf8 -m functions.gameicons            # проверить/собрать
    python -X utf8 -m functions.gameicons --rebuild  # пересобрать принудительно
    python -X utf8 -m functions.gameicons --dump ak47 cache/preview.png
"""
from __future__ import annotations

import json
import os
import re
import struct
import sys
import tempfile
import threading
import time
import zlib
from operator import mul
from typing import Dict, Optional, Tuple

_BASE = os.path.dirname(os.path.abspath(__file__))
_PROJECT = os.path.dirname(_BASE)

CACHE_DIR = os.path.join(_PROJECT, "cache", "icons")
CACHE_FILE = os.path.join(CACHE_DIR, "icons.bin")

CACHE_MAGIC = b"NERONIC1"
CACHE_VERSION = 4

# Высота иконки в кэше (ширина - по пропорции SVG; ~9-72 px при высоте 48). Панорамные иконки
# высокого разрешения; для ESP/хелпера (рисуются ~20-28 px) этого хватает с запасом.
ICON_W, ICON_H = 64, 48

EQUIP_DIR = "panorama/images/icons/equipment/"
# Одноцветные (SVG) иконки - те же, что в киллфиде/HUD: и оружие, и гранаты. В кэше лежат под
# своими именами из equipment/ без префикса weapon_ (ak47, deagle, hegrenade...).
EQUIP_NAMES = (
    # пистолеты / ПП
    "deagle", "elite", "fiveseven", "glock", "tec9", "p2000", "p250",
    "cz75a", "revolver", "mac10", "mp7", "mp9", "p90", "mp5sd", "ump45",
    "bizon", "usp_silencer",
    # винтовки / дробовики / пулемёты
    "ak47", "aug", "awp", "famas", "g3sg1", "galilar", "m249", "m4a1",
    "m4a1_silencer", "sg556", "ssg08", "scar20", "xm1014", "mag7",
    "sawedoff", "nova", "negev",
    # ножи / снаряжение
    "knife", "taser", "c4",
    # гранаты
    "hegrenade", "flashbang", "smokegrenade", "molotov", "incgrenade",
    "decoy",
)

# Путь старых цветных миниатюр (нужен только functions/extract_game_icons.py).
WEAPON_DIR = "panorama/images/econ/weapons/base_weapons/"

# VTexFormat (ValveResourceFormat/Resource/Enums/VTexFormat.cs)
FMT_DXT1 = 1
FMT_DXT5 = 2
FMT_RGBA8888 = 4
FMT_BGRA8888 = 28

MIP_LZ4 = 1

_lock = threading.Lock()
_icons: Dict[str, Tuple[int, int, bytes]] = {}
_state = "idle"           # idle | building | ready | failed
_failed_ts = 0.0


# --------------------------------------------------------------- путь к игре
def _steam_libraries() -> list:
    libs = []
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Valve\Steam") as key:
            libs.append(winreg.QueryValueEx(key, "SteamPath")[0])
    except OSError:
        pass

    vdf = os.path.join(libs[0], "steamapps", "libraryfolders.vdf") if libs else ""
    if vdf and os.path.isfile(vdf):
        with open(vdf, "r", encoding="utf-8", errors="replace") as fh:
            for path in re.findall(r'"path"\s+"([^"]+)"', fh.read()):
                libs.append(path.replace("\\\\", "\\"))
    return libs


def game_dir() -> Optional[str]:
    """Каталог установленной игры (там, где `game/csgo/pak01_dir.vpk`)."""
    if sys.platform != "win32":
        return None
    candidates = []
    env = os.environ.get("NERON_CS2_DIR")
    if env:
        candidates.append(env)
    candidates += [os.path.join(lib, "steamapps", "common",
                                "Counter-Strike Global Offensive")
                   for lib in _steam_libraries()]
    for cand in candidates:
        if os.path.isfile(os.path.join(cand, "game", "csgo", "pak01_dir.vpk")):
            return cand
    return None


def dump_build() -> int:
    """`build_number` нашего дампа (`output/info.json`) - ключ инвалидации."""
    try:
        with open(os.path.join(_PROJECT, "output", "info.json"), "r",
                  encoding="utf-8") as fh:
            return int(json.load(fh).get("build_number", 0) or 0)
    except (OSError, ValueError, json.JSONDecodeError):
        return 0


# ------------------------------------------------------ разбор ресурса Source 2
def _blocks(blob: bytes) -> Dict[str, Tuple[int, int]]:
    """Блоки ресурса: имя -> (смещение, размер)."""
    block_offset, block_count = struct.unpack_from("<II", blob, 8)
    pos = 8 + block_offset
    out = {}
    for _ in range(block_count):
        name = blob[pos:pos + 4].decode("latin-1")
        offset = pos + 4 + struct.unpack_from("<I", blob, pos + 4)[0]
        size = struct.unpack_from("<I", blob, pos + 8)[0]
        out[name] = (offset, size)
        pos += 12
    return out


class Vtex:
    """Метаданные текстуры (DATA-блок, version 1)."""

    def __init__(self, blob: bytes):
        data = _blocks(blob).get("DATA")
        if data is None:
            raise ValueError("нет DATA-блока")
        off, size = data
        version = struct.unpack_from("<H", blob, off)[0]
        if version != 1:
            raise ValueError("неизвестная версия vtex: %d" % version)
        self.width, self.height = struct.unpack_from("<HH", blob, off + 20)
        self.format, self.mips = struct.unpack_from("<BB", blob, off + 26)

        self.extra = {}
        ex_off, ex_count = struct.unpack_from("<II", blob, off + 32)
        pos = off + 32 + ex_off
        for _ in range(ex_count):
            etype, eoff, esize = struct.unpack_from("<III", blob, pos)
            self.extra[etype] = (pos + 4 + eoff, esize)
            pos += 12

        self.pixels_at = off + size
        self.compression = 0
        self.mip_sizes = None
        if 4 in self.extra:            # COMPRESSED_MIP_SIZE
            cpos, _ = self.extra[4]
            method, moff, mcount = struct.unpack_from("<III", blob, cpos)
            self.compression = method
            self.mip_sizes = list(struct.unpack_from(
                "<%dI" % mcount, blob, cpos + 4 + moff))

    def mip_offset(self, level: int) -> int:
        """Мипы лежат от меньшего к большему, сумму считаем с конца."""
        offset = self.pixels_at
        if not self.mip_sizes:
            return offset
        for current in range(len(self.mip_sizes) - 1, -1, -1):
            if current == level:
                return offset
            offset += self.mip_sizes[current]
        return offset


def lz4_block_decompress(src: bytes, expected: int) -> bytes:
    """LZ4-block (не frame): та же распаковка, что LZ4_decompress_safe."""
    if expected < 0:
        raise ValueError("битый LZ4-блок: отрицательный размер")
    dst = bytearray(expected)
    di = si = 0
    n = len(src)
    cap = expected
    while si < n:
        token = src[si]
        si += 1

        literals = token >> 4
        if literals == 15:
            while True:
                if si >= n:
                    raise ValueError("битый LZ4-блок: усечённые литералы")
                value = src[si]
                si += 1
                literals += value
                if value != 255:
                    break
        if literals:
            if si + literals > n or di + literals > cap:
                raise ValueError("битый LZ4-блок: выход за границы литералов")
            dst[di:di + literals] = src[si:si + literals]
            di += literals
            si += literals
        if si >= n:
            break

        if si + 2 > n:
            raise ValueError("битый LZ4-блок: усечённое смещение")
        offset = src[si] | (src[si + 1] << 8)
        si += 2
        if offset == 0:
            raise ValueError("битый LZ4-блок: нулевое смещение")
        length = (token & 0x0F) + 4
        if (token & 0x0F) == 15:
            while True:
                if si >= n:
                    raise ValueError("битый LZ4-блок: усечённая длина")
                value = src[si]
                si += 1
                length += value
                if value != 255:
                    break

        start = di - offset
        if start < 0:
            raise ValueError("битый LZ4-блок: отрицательное смещение")
        if di + length > cap:
            raise ValueError("битый LZ4-блок: выход за границы вывода")
        if offset >= length:
            dst[di:di + length] = dst[start:start + length]
            di += length
        else:
            for _ in range(length):
                dst[di] = dst[start]
                di += 1
                start += 1

    return bytes(dst[:di])


# ------------------------------------------------------- распаковка пикселей
def _bc1_colors(c0: int, c1: int, force4: bool = False):
    def expand(value):
        r = (value >> 11) & 0x1F
        g = (value >> 5) & 0x3F
        b = value & 0x1F
        return (r << 3 | r >> 2, g << 2 | g >> 4, b << 3 | b >> 2)

    a = expand(c0)
    b = expand(c1)
    # BC3 (DXT5) всегда 4-цветный, независимо от порядка c0/c1.
    if force4 or c0 > c1:
        return (a, b,
                tuple((2 * x + y) // 3 for x, y in zip(a, b)),
                tuple((x + 2 * y) // 3 for x, y in zip(a, b)))
    return (a, b, tuple((x + y) // 2 for x, y in zip(a, b)), (0, 0, 0))


def _decode_bc(block: bytes, bc1: bool) -> list:
    """4x4 блок DXT1/DXT5 -> 16 пикселей RGBA."""
    pixels = []
    if bc1:
        c0, c1, bits = struct.unpack_from("<HHI", block, 0)
        colors = _bc1_colors(c0, c1)
        alpha = None
        transparent3 = (c0 <= c1)   # DXT1 3-цветный режим
    else:
        a0, a1 = block[0], block[1]
        abits = int.from_bytes(block[2:8], "little")
        if a0 > a1:
            alphas = [a0, a1] + [((7 - i) * a0 + i * a1) // 7 for i in range(1, 7)]
        else:
            alphas = ([a0, a1] + [((5 - i) * a0 + i * a1) // 5 for i in range(1, 5)]
                      + [0, 255])
        alpha = [alphas[(abits >> (3 * i)) & 0x7] for i in range(16)]
        c0, c1, bits = struct.unpack_from("<HHI", block, 8)
        colors = _bc1_colors(c0, c1, force4=True)
        transparent3 = False
    for i in range(16):
        idx = (bits >> (2 * i)) & 0x3
        if transparent3 and idx == 3:
            pixels.append((0, 0, 0, 0))
            continue
        r, g, b = colors[idx]
        pixels.append((r, g, b, 255 if alpha is None else alpha[i]))
    return pixels


def _read_mip(blob: bytes, vtex: Vtex, level: int, expected: int) -> bytes:
    offset = vtex.mip_offset(level)
    size = vtex.mip_sizes[level] if vtex.mip_sizes else expected
    data = blob[offset:offset + size]
    if vtex.compression == MIP_LZ4:
        if size >= expected:          # несжатый мип Valve хранит как есть
            return data[:expected]
        return lz4_block_decompress(data, expected)
    if vtex.compression:
        raise ValueError("неизвестное сжатие мипов: %d" % vtex.compression)
    return data[:expected]


def decode_rgba(vtex: Vtex, blob: bytes) -> bytes:
    """Мип 0 -> RGBA8888, строка за строкой, без паддинга."""
    width, height = vtex.width, vtex.height

    if vtex.format in (FMT_BGRA8888, FMT_RGBA8888):
        raw = _read_mip(blob, vtex, 0, width * height * 4)
        if vtex.format == FMT_RGBA8888:
            return raw
        out = bytearray(raw)
        out[0::4] = raw[2::4]
        out[2::4] = raw[0::4]
        return bytes(out)

    if vtex.format in (FMT_DXT1, FMT_DXT5):
        block = 8 if vtex.format == FMT_DXT1 else 16
        blocks_x = (width + 3) // 4
        blocks_y = (height + 3) // 4
        raw = _read_mip(blob, vtex, 0, blocks_x * blocks_y * block)
        out = bytearray(width * height * 4)
        bc1 = vtex.format == FMT_DXT1
        for by in range(blocks_y):
            for bx in range(blocks_x):
                src = (by * blocks_x + bx) * block
                pixels = _decode_bc(raw[src:src + block], bc1)
                for py in range(4):
                    y = by * 4 + py
                    if y >= height:
                        break
                    for px in range(4):
                        x = bx * 4 + px
                        if x >= width:
                            break
                        dst = (y * width + x) * 4
                        out[dst:dst + 4] = bytes(pixels[py * 4 + px])
        return bytes(out)

    raise ValueError("формат текстуры не поддерживается: %d" % vtex.format)


def downscale(rgba: bytes, width: int, height: int,
              out_w: int = ICON_W, out_h: int = ICON_H) -> bytes:
    """Box-фильтр (среднее по блоку), без внешних библиотек.

    Цвет усредняется с весом по альфе (как premultiplied): иначе прозрачные
    пиксели (RGB=0) подмешивают чёрный и вокруг иконки появляется тёмная кайма.
    """
    step_x = width // out_w
    step_y = height // out_h
    row = width * 4
    block = step_x * 4
    count = step_x * step_y
    out = bytearray(out_w * out_h * 4)
    for oy in range(out_h):
        y0 = oy * step_y
        for ox in range(out_w):
            x0 = ox * block
            sa = sr = sg = sb = 0
            for sy in range(step_y):
                start = (y0 + sy) * row + x0
                part = rgba[start:start + block]
                alphas = part[3::4]
                if not any(alphas):
                    continue
                sa += sum(alphas)
                sr += sum(map(mul, part[0::4], alphas))
                sg += sum(map(mul, part[1::4], alphas))
                sb += sum(map(mul, part[2::4], alphas))
            pos = (oy * out_w + ox) * 4
            if sa:
                out[pos] = sr // sa
                out[pos + 1] = sg // sa
                out[pos + 2] = sb // sa
                out[pos + 3] = sa // count
    return bytes(out)


# ------------------------------------------------------------------- PNG (для CLI)
def write_png(path: str, width: int, height: int, rgba: bytes) -> None:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return (struct.pack(">I", len(data)) + tag + data
                + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    stride = width * 4
    raw = bytearray()
    for y in range(height):
        raw.append(0)
        raw += rgba[y * stride:(y + 1) * stride]
    with open(path, "wb") as fh:
        fh.write(b"\x89PNG\r\n\x1a\n"
                 + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height,
                                              8, 6, 0, 0, 0))
                 + chunk(b"IDAT", zlib.compress(bytes(raw), 9))
                 + chunk(b"IEND", b""))


# ---------------------------------------------------- одноцветные SVG-иконки
def extract_svg(blob: bytes) -> Optional[bytes]:
    """Из .vsvg_c достать сам SVG: текст лежит как есть, без сжатия."""
    if not blob:
        return None
    start = blob.find(b"<svg")
    if start < 0:
        return None
    end = blob.find(b"</svg>", start)
    if end < 0:
        return None
    return blob[start:end + len(b"</svg>")]


def rasterize_svg(svg: bytes, height: int = ICON_H
                  ) -> Optional[Tuple[int, int, bytes]]:
    """SVG -> (w, h, RGBA) высотой height; ширина по пропорции.

    Силуэты белые на прозрачном фоне, поэтому tint при отрисовке красит их
    в любой цвет. Основной растеризатор - resvg_py (самодостаточный wheel,
    без системного libcairo); cairosvg - запасной, если установлен. Нужен
    ещё Pillow. Импорт ленивый: без них кэш собирается без SVG-иконок,
    фичи просто остаются на запасной метке.
    """
    try:
        import io
        from PIL import Image
        png = None
        try:
            import resvg_py
            text = svg.decode("utf-8") if isinstance(svg, (bytes, bytearray)) else str(svg)
            png = resvg_py.svg_to_bytes(svg_string=text, height=int(height))
        except Exception:
            png = None
        if not png:
            import cairosvg
            png = cairosvg.svg2png(bytestring=svg, output_height=int(height))
        im = Image.open(io.BytesIO(png)).convert("RGBA")
        w, h = im.size
        if w <= 0 or h <= 0:
            return None
        return int(w), int(h), im.tobytes()
    except Exception:                    # noqa: BLE001
        return None


# ---------------------------------------------------------------- файл кэша
def _write_cache(icons: Dict[str, Tuple[int, int, bytes]], build: int) -> None:
    body = bytearray()
    for name in sorted(icons):
        width, height, data = icons[name]
        raw = name.encode("utf-8")
        body += struct.pack("<H", len(raw)) + raw
        body += struct.pack("<HHI", width, height, len(data)) + data
    payload = (CACHE_MAGIC + struct.pack("<III", CACHE_VERSION, build, len(icons))
               + zlib.compress(bytes(body), 6))
    os.makedirs(CACHE_DIR, exist_ok=True)
    tmp = "%s.%d.%d.tmp" % (CACHE_FILE, os.getpid(), threading.get_ident())
    try:
        with open(tmp, "wb") as fh:
            fh.write(payload)
        os.replace(tmp, CACHE_FILE)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _read_cache(build: int) -> Optional[Dict[str, Tuple[int, int, bytes]]]:
    """Прочитать кэш; None - файла нет/битый/устарел."""
    try:
        with open(CACHE_FILE, "rb") as fh:
            blob = fh.read()
    except OSError:
        return None
    if len(blob) < 20 or blob[:8] != CACHE_MAGIC:
        return None
    version, cached_build, count = struct.unpack_from("<III", blob, 8)

    # build == 0 у кэша значит "номер билда был неизвестен" - не пересобираем.
    if version != CACHE_VERSION:
        return None
    if build and cached_build and cached_build != build:
        return None

    try:
        body = zlib.decompress(blob[20:])
    except zlib.error:
        return None

    icons = {}
    pos = 0
    blen = len(body)
    try:
        for _ in range(count):
            if pos + 2 > blen:
                return None
            (name_len,) = struct.unpack_from("<H", body, pos)
            pos += 2
            if pos + name_len + 8 > blen:
                return None
            name = body[pos:pos + name_len].decode("utf-8")
            pos += name_len
            width, height, size = struct.unpack_from("<HHI", body, pos)
            pos += 8
            if pos + size > blen or not (0 < width <= 4096) or not (0 < height <= 4096):
                return None
            icons[name] = (width, height, body[pos:pos + size])
            pos += size
    except (struct.error, UnicodeDecodeError, ValueError):
        return None
    return icons


# ------------------------------------------------------------------- сборка
def build() -> bool:
    """Собрать кэш из VPK. True - готово."""
    global _state, _failed_ts

    game = game_dir()
    if not game:
        _state = "failed"
        _failed_ts = time.time()
        return False

    vpk = None
    try:
        from features.bvh.vpk import VPKFile
        vpk = VPKFile(os.path.join(game, "game", "csgo", "pak01_dir.vpk"))
        all_files = set(vpk.list_files())
        icons = {}
        # Одноцветные SVG-силуэты (killfeed/HUD) под именами без weapon_.
        try:
            for name in EQUIP_NAMES:
                try:
                    path = EQUIP_DIR + name + ".vsvg_c"
                    svg = extract_svg(vpk.get_file_data(path)) \
                        if path in all_files else None
                    if not svg:
                        local = os.path.join(CACHE_DIR, "png", "equipment",
                                             name + ".svg")
                        if os.path.isfile(local):
                            with open(local, "rb") as fh:
                                svg = fh.read()
                    got = rasterize_svg(svg) if svg else None
                    if got is not None:
                        icons[name] = got
                except Exception:  # noqa: BLE001 - без SVG работаем
                    continue
        finally:
            try:
                vpk.close()
            except Exception:
                pass
            vpk = None
        if not icons:
            raise ValueError("в VPK не нашлось ни одной иконки")
        _write_cache(icons, dump_build())
    except Exception:  # noqa: BLE001 - панель не роняем
        if vpk is not None:
            try:
                vpk.close()
            except Exception:
                pass
        _state = "failed"
        _failed_ts = time.time()
        return False

    with _lock:
        _icons.clear()
        _icons.update(icons)
        _state = "ready"
    return True


def ensure(background: bool = True) -> bool:
    """Гарантировать кэш: прочитать с диска, собрать (в фоне), либо ничего.

    Возвращает True, если иконки уже в памяти.
    """
    global _state, _failed_ts

    with _lock:
        if _state == "ready":
            return True
        if _state == "building":
            return False
        if _state == "failed" and (time.time() - _failed_ts) < 120.0:
            return False

    build_number = dump_build()
    icons = _read_cache(build_number)
    if icons:
        with _lock:
            _icons.clear()
            _icons.update(icons)
            _state = "ready"
        return True

    if not background:
        return build()

    with _lock:
        # Повторная проверка под локом: пока читали кэш с диска, другой поток
        # мог уже собрать/загрузить иконки - второй сборки/билда не надо.
        if _state == "ready":
            return True
        if _state == "building":
            return False
        _state = "building"

    def worker():
        build()

    threading.Thread(target=worker, name="gameicons-build", daemon=True).start()
    return False


def ready() -> bool:
    return _state == "ready"


def names() -> list:
    return sorted(_icons)


def get(name: str) -> Optional[Tuple[int, int, bytes]]:
    """Иконка по имени: (ширина, высота, RGBA) либо None, пока кэша нет."""
    if _state != "ready":
        ensure()
    icon = _icons.get(name)
    return icon


_TEMP_DIR = os.path.join(tempfile.gettempdir(), "neron_icons")
_PNG_BUILD_TAG = None


def png_file(name: str) -> Tuple[Optional[str], int, int]:
    """PNG иконки во временной папке: (путь, ширина, высота) либо (None, 0, 0).

    pyMeow умеет грузить текстуру только из файла, поэтому готовые RGBA из
    кэша один раз сохраняются PNG в `%TEMP%\\neron_icons`. Имя содержит
    версию кэша, так что после её смены старые PNG не подсунуть. Запись
    атомарная (tmp + os.replace) - читатель не увидит недописанный файл.
    """
    icon = get(name)
    if icon is None:
        return None, 0, 0
    width, height, rgba = icon
    # Билд дампа в имени: после обновления игры старые PNG не подсунутся.
    global _PNG_BUILD_TAG
    if _PNG_BUILD_TAG is None:
        _PNG_BUILD_TAG = dump_build()
    path = os.path.join(_TEMP_DIR, "%s_v%d_b%d.png"
                        % (name, CACHE_VERSION, _PNG_BUILD_TAG))
    if not os.path.exists(path):
        os.makedirs(_TEMP_DIR, exist_ok=True)
        tmp = "%s.%d.tmp" % (path, threading.get_ident())
        write_png(tmp, width, height, rgba)
        os.replace(tmp, path)
    return path, width, height


def main(argv: list) -> int:
    rebuild = "--rebuild" in argv
    if rebuild:
        started = time.perf_counter()
        ok = build()
        print("сборка: %s, %.1f с" % ("OK" if ok else "не удалось",
                                      time.perf_counter() - started))
    else:
        started = time.perf_counter()
        ok = ensure(background=False)
        print("кэш: %s, %.0f мс" % ("OK" if ok else "нет/сборка не удалась",
                                    (time.perf_counter() - started) * 1e3))

    print("файл:", CACHE_FILE,
          "(%d КБ)" % (os.path.getsize(CACHE_FILE) // 1024)
          if os.path.isfile(CACHE_FILE) else "(нет)")
    print("иконок в памяти: %d, билд %d" % (len(_icons), dump_build()))

    if ok and "--dump" in argv:
        idx = argv.index("--dump")
        if idx + 2 >= len(argv):
            print("использование: --dump <имя_иконки> <файл.png>")
            return 2
        name = argv[idx + 1]
        dst = argv[idx + 2]
        icon = get(name)
        if not icon:
            print("нет иконки:", name)
            return 1
        width, height, rgba = icon
        os.makedirs(os.path.dirname(os.path.abspath(dst)), exist_ok=True)
        write_png(dst, width, height, rgba)
        print("записано:", dst)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
