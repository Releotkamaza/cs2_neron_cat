import os
import hashlib
import tempfile
import threading
import time
from functions import fontpaths
from functions import logutil

_CACHE = {}
_FAIL_CACHE = {}
_FAIL_RETRY_SEC = 5.0
_TMPDIR = os.path.join(tempfile.gettempdir(), "neron_unicode_text")
_CAPABLE = None
_PRINTED = set()   # чтобы не спамить одинаковыми ошибками

# Посимвольный подбор шрифта (font fallback).

_WIN_FONTS_DIR = None

def _win_fonts_dir():
    global _WIN_FONTS_DIR
    if _WIN_FONTS_DIR is None:
        windir = os.environ.get("WINDIR") or os.environ.get("SystemRoot")
        _WIN_FONTS_DIR = os.path.join(windir, "Fonts") if windir else ""
    return _WIN_FONTS_DIR

# Системные кандидаты по приоритету (специализированные раньше).
_SYSTEM_CANDIDATES = (
    "seguisym.ttf",  # Segoe UI Symbol: ♡ ❄  ⌈ ⌋ и тысячи символов
    "seguiemj.ttf",  # Segoe UI Emoji: эмодзи-наборы
    "seguihis.ttf",  # Segoe UI Historic: 𓆩 𓆪 египетские иероглифы, древние письмена
    "msyh.ttc",      # Microsoft YaHei: CJK (仁 廾 ...)
    "simsun.ttc",    # SimSun: CJK запасной
    "leelawui.ttf",  # Leelawadee UI: тайский (ภ ...)
    "tahoma.ttf",    # Tahoma: широкая_coverage старых Windows
    "segoeui.ttf",   # Segoe UI: расширенная латиница, диакритика
    "arial.ttf",     # последний системный фолбэк
)

_CHAIN = None
_FONT_OBJ_CACHE = {}
_PROBE_CH = "\uFFFE"  # гарантированный non-character: всегда .notdef

def _err(tag, e):
    key = (tag, str(e))
    if key not in _PRINTED:
        _PRINTED.add(key)
        print(f"[textrender] {tag}: {type(e).__name__}: {e}", flush=True)
        logutil.debug(f"[textrender] {tag}: {type(e).__name__}: {e}")

def _probe(pme):
    global _CAPABLE
    if _CAPABLE is not None:
        return _CAPABLE
    ok = False
    try:
        import PIL  # noqa
        ok = hasattr(pme, "load_texture") and hasattr(pme, "draw_texture")
        if not ok:
            _err("probe", Exception("no load_texture/draw_texture in pyMeow"))
    except Exception as e:
        _err("probe", e)
        ok = False
    _CAPABLE = ok
    return ok

def _font_path():
    base = os.path.dirname(os.path.abspath(__file__))
    repo = os.path.abspath(os.path.join(base, ".."))
    p = fontpaths.locate_font(anchors=[base, repo])
    if p:
        return p
    wd = _win_fonts_dir()
    if wd:
        for fname in ("segoeui.ttf", "arial.ttf", "verdana.ttf"):
            cand = os.path.join(wd, fname)
            if os.path.exists(cand):
                return cand
    return None

def _user_fonts():
    """Все ttf/otf/ttc из папки fonts/ проекта (drag&drop-расширяемость)."""
    out = []
    base = os.path.dirname(os.path.abspath(__file__))
    repo = os.path.abspath(os.path.join(base, ".."))
    for anchor in (base, repo):
        d = os.path.join(anchor, "fonts")
        if not os.path.isdir(d):
            continue
        try:
            for fn in sorted(os.listdir(d)):
                if fn.lower().endswith((".ttf", ".otf", ".ttc")):
                    p = os.path.join(d, fn)
                    if p not in out:
                        out.append(p)
        except Exception:
            pass
    return out

def _build_chain():
    chain = []
    primary = _font_path()
    if primary:
        chain.append(primary)
    for p in _user_fonts():
        if p not in chain:
            chain.append(p)
    wd = _win_fonts_dir()
    if wd:
        for fn in _SYSTEM_CANDIDATES:
            p = os.path.join(wd, fn)
            if os.path.exists(p) and p not in chain:
                chain.append(p)
    return chain

def _chain():
    global _CHAIN
    if _CHAIN is None:
        _CHAIN = _build_chain()
    return _CHAIN

def _get_font(path, size):
    key = (path, int(size))
    f = _FONT_OBJ_CACHE.get(key)
    if f is None:
        from PIL import ImageFont
        f = ImageFont.truetype(path, int(size))
        _FONT_OBJ_CACHE[key] = f
    return f

_SIG_CACHE = {}

def _glyph_sig(f, ch):
    """Сигнатура битмапа глифа: (w, h, md5). Рендерим через ImageDraw —
    это работает на любой версии Pillow, в отличие от getmask().tobytes()."""
    key = (id(f), ch)
    sig = _SIG_CACHE.get(key)
    if sig is None:
        try:
            from PIL import Image, ImageDraw
            asc, desc = f.getmetrics()
            w = max(8, int(f.getlength(ch)) + 4)
            h = max(8, asc + desc + 4)
            img = Image.new("L", (w, h), 0)
            d = ImageDraw.Draw(img)
            d.text((2, asc + 2), ch, font=f, anchor="ls", fill=255)
            sig = (w, h, hashlib.md5(img.tobytes()).digest())
        except Exception:
            sig = (0, 0, None)
        _SIG_CACHE[key] = sig
    return sig

def _font_has_glyph(f, ch):
    """Есть ли в шрифте реальный глиф: битмап отличается от .notdef."""
    try:
        a = _glyph_sig(f, ch)
        if a[2] is None:
            return False
        b = _glyph_sig(f, _PROBE_CH)
        if b[2] is None:
            return True
        if a == b:
            # Совпало с .notdef — глифа нет
            return False
        return True
    except Exception:
        return False

_PICK_CACHE = {}     # (ch, size) -> font или None (посимвольный выбор шрифта)
_ADV_CACHE = {}      # (id(font), ch) -> advance в px
_METRICS_CACHE = {}  # id(font) -> (ascent, descent)

def _pick_font(ch, size):
    key = (ch, size)
    if key in _PICK_CACHE:
        return _PICK_CACHE[key]
    found = None
    for p in _chain():
        try:
            f = _get_font(p, size)
        except Exception:
            continue
        if _font_has_glyph(f, ch):
            found = f
            break
    if found is None:
        try:
            found = _get_font(_chain()[0], size)
        except Exception:
            found = None
    if len(_PICK_CACHE) > 4000:
        _PICK_CACHE.clear()
    _PICK_CACHE[key] = found
    return found

def _layout(text, size):
    """Посимвольная раскладка: [(ch, font, advance)] + метрики и ширина.

    Кэши по символу/метрикам обязательны: FreeTypeFont.getlength на каждый
    вызов стоит ~50-100 мкс, а ESP зовёт text_width каждый кадр."""
    items = []
    asc = desc = 0
    width = 0.0
    for ch in text:
        f = _pick_font(ch, size)
        if f is None:
            return None, 0, 0, 0.0
        fid = id(f)
        m = _METRICS_CACHE.get(fid)
        if m is None:
            m = f.getmetrics()
            _METRICS_CACHE[fid] = m
        a, d = m
        if a > asc:
            asc = a
        if d > desc:
            desc = d
        akey = (fid, ch)
        adv = _ADV_CACHE.get(akey)
        if adv is None:
            adv = f.getlength(ch)
            if len(_ADV_CACHE) > 8000:
                _ADV_CACHE.clear()
            _ADV_CACHE[akey] = adv
        items.append((ch, f, adv))
        width += adv
    return items, asc, desc, width

def _make_texture(pme, text, size):
    try:
        from PIL import Image, ImageDraw
        items, asc, desc, width = _layout(text, size)
        if not items:
            _err("make_texture", Exception("no fonts available at all"))
            return None
        pad = 2
        w = int(width) + pad * 2 + 2
        h = asc + desc + pad * 2
        img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        x = float(pad)
        baseline = pad + asc
        try:
            for ch, f, adv in items:
                d.text((x, baseline), ch, font=f, anchor="ls", fill=(255, 255, 255, 255))
                x += adv
        except Exception:
            # Старый Pillow без anchor: рисуем через bbox каждого глифа
            x = float(pad)
            for ch, f, adv in items:
                l, t, r, b = f.getbbox(ch)
                d.text((x - l, baseline - t), ch, font=f, fill=(255, 255, 255, 255))
                x += adv
        os.makedirs(_TMPDIR, exist_ok=True)
        fname = os.path.join(_TMPDIR, hashlib.md5(f"{text}|{size}".encode("utf-8")).hexdigest() + ".png")
        tmp = "%s.%d.tmp" % (fname, threading.get_ident())
        try:
            img.save(tmp, "PNG")
            os.replace(tmp, fname)
        except Exception:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        tex = pme.load_texture(fname)
        return (tex, -pad, -pad)
    except Exception as e:
        _err("make_texture", e)
        return None

_DRAW_VARIANT = None


def _draw_variant_args(i, tex, x, y, color):
    # 0 - реальная сигнатура pyMeow draw_texture(tex,x,y,tint,rotation,scale);
    # остальные - совместимые варианты для других сборок/обёрток.
    if i == 0:
        return (tex, x, y, color, 0.0, 1.0)
    if i == 1:
        return (tex, x, y, 0.0, 1.0, color)
    if i == 2:
        return (tex, int(x), int(y), 0.0, 1.0, color)
    if i == 3:
        return (tex, x, y, 0.0, color, 1.0)
    return (tex, x, y, color)


def _draw(pme, tex, x, y, color):
    global _DRAW_VARIANT
    x = float(x); y = float(y)
    if _DRAW_VARIANT is not None:
        try:
            pme.draw_texture(*_draw_variant_args(_DRAW_VARIANT, tex, x, y, color))
            return True
        except Exception:
            _DRAW_VARIANT = None
    for i in range(5):
        try:
            pme.draw_texture(*_draw_variant_args(i, tex, x, y, color))
            _DRAW_VARIANT = i
            return True
        except TypeError:
            continue
        except Exception as e:
            _err("draw_texture", e)
            return False
    # Ни один вариант не подошёл - печатаем реальную сигнатуру для диагностики
    try:
        _err("draw_texture_sig", Exception(str(getattr(pme.draw_texture, "__doc__", "no doc"))))
    except Exception:
        pass
    return False

_WIDTH_CACHE = {}


def text_width(text, size):
    """Ширина строки в px тем же шрифтом, что и draw_unicode.

    Нужна панелям для расчёта рамки: прежняя оценка «8 px на символ»
    занижала кириллицу (шрифт 15 px даёт ~8.5-9.5 px на символ), и
    заглушка «Нет активных голосований» упиралась в правую рамку.
    """
    s = str(text or "")
    if not s:
        return 0.0
    try:
        size = max(6, int(round(float(size))))
    except Exception:
        size = 12
    key = (s, size)
    cached = _WIDTH_CACHE.get(key)
    if cached is not None:
        return cached
    try:
        items, _asc, _desc, width = _layout(s, size)
        w = float(width) if items else len(s) * float(size) * 0.55
    except Exception:
        w = len(s) * float(size) * 0.55
    if len(_WIDTH_CACHE) > 1000:
        # Не clear(): обнуление всего кэша заставляло заново пересчитывать
        # горячие строки (имена, HP, ammo) на каждом кадре.
        for old_key in list(_WIDTH_CACHE.keys())[:500]:
            _WIDTH_CACHE.pop(old_key, None)
    _WIDTH_CACHE[key] = w
    return w


def draw_unicode(pme, text, x, y, size, color):
    """Рисует текст с любыми символами текстурой. True = успели, False = фолбэк."""
    if not _probe(pme):
        return False
    try:
        size = max(6, int(round(float(size))))
    except Exception:
        size = 12
    key = (text, size)
    entry = _CACHE.get(key)
    if entry is None:
        fail_ts = _FAIL_CACHE.get(key)
        if fail_ts is not None and (time.monotonic() - fail_ts) < _FAIL_RETRY_SEC:
            return False
        entry = _make_texture(pme, text, size)
        if entry is None:
            if len(_FAIL_CACHE) > 200:
                _FAIL_CACHE.clear()
            _FAIL_CACHE[key] = time.monotonic()
            return False
        _FAIL_CACHE.pop(key, None)
        if len(_CACHE) > 200:
            for old_key, old_entry in list(_CACHE.items())[:64]:
                try:
                    pme.unload_texture(old_entry[0])
                except Exception:
                    pass
                _CACHE.pop(old_key, None)
        _CACHE[key] = entry
    tex, ox, oy = entry
    return _draw(pme, tex, int(x) + ox, int(y) + oy, color)