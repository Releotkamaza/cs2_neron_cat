import os
from functions import fontpaths
from functions import logutil
import pyMeow as pme
try:
    from functions import textrender as _textrender
except Exception:
    _textrender = None

_OVERLAY_FONT_PATH = None
_OVERLAY_FONT_PROBED = False

_RAYLIB_FONT_ID = None
_RAYLIB_FONT_ATTEMPTED = False
_RAYLIB_FONT_TARGET_ID = 7

_TR_UPPER = {
    'А': 'A', 'Б': 'B', 'В': 'V', 'Г': 'G', 'Д': 'D', 'Е': 'E', 'Ё': 'Yo',
    'Ж': 'Zh', 'З': 'Z', 'И': 'I', 'Й': 'Y', 'К': 'K', 'Л': 'L', 'М': 'M',
    'Н': 'N', 'О': 'O', 'П': 'P', 'Р': 'R', 'С': 'S', 'Т': 'T', 'У': 'U',
    'Ф': 'F', 'Х': 'H', 'Ц': 'Ts', 'Ч': 'Ch', 'Ш': 'Sh', 'Щ': 'Sch',
    'Ъ': '', 'Ы': 'Y', 'Ь': '', 'Э': 'E', 'Ю': 'Yu', 'Я': 'Ya',
}
_TR_LOWER = {k.lower(): v.lower() for k, v in _TR_UPPER.items()}

def _translit(s: str) -> str:
    out = []
    for ch in s:
        if ch in _TR_UPPER:
            out.append(_TR_UPPER[ch])
        elif ch in _TR_LOWER:
            out.append(_TR_LOWER[ch])
        elif ord(ch) <= 126:
            out.append(ch)
        else:
            out.append('?')
    return "".join(out)

def _find_overlay_font():
    global _OVERLAY_FONT_PATH, _OVERLAY_FONT_PROBED
    if _OVERLAY_FONT_PROBED:
        return _OVERLAY_FONT_PATH
    base_dir = os.path.dirname(__file__)
    repo_dir = os.path.abspath(os.path.join(base_dir, "..", ".."))
    path = fontpaths.locate_font(anchors=[base_dir, repo_dir])
    if not path:
        try:
            windir = os.environ.get("WINDIR") or os.environ.get("SystemRoot")
            if windir:
                fonts_dir = os.path.join(windir, "Fonts")
                for fname in ("segoeui.ttf", "arial.ttf", "verdana.ttf"):
                    cand = os.path.join(fonts_dir, fname)
                    if os.path.exists(cand):
                        path = cand
                        break
        except Exception:
            path = None
    _OVERLAY_FONT_PATH = path
    _OVERLAY_FONT_PROBED = True
    if path:
        logutil.debug(f"[esp] overlay font found: {path}")
    else:
        logutil.debug("[esp] overlay font not found; using default")
    return path

def _ensure_raylib_font():
    global _RAYLIB_FONT_ID, _RAYLIB_FONT_ATTEMPTED
    if _RAYLIB_FONT_ATTEMPTED:
        return _RAYLIB_FONT_ID
    if not (hasattr(pme, "load_font") and hasattr(pme, "draw_font")):
        _RAYLIB_FONT_ATTEMPTED = True
        return None
    font_path = _find_overlay_font()
    if not font_path:
        _RAYLIB_FONT_ATTEMPTED = True
        return None
    try:
        pme.load_font(font_path, _RAYLIB_FONT_TARGET_ID)
        _RAYLIB_FONT_ID = _RAYLIB_FONT_TARGET_ID
        _RAYLIB_FONT_ATTEMPTED = True
        logutil.debug(f"[esp] raylib font loaded: {font_path}")
    except Exception:
        # Осечка load_font - не отключаем шрифт навсегда: флаг ставится
        # только после успеха, следующий вызов попробует ещё раз.
        _RAYLIB_FONT_ID = None
    return _RAYLIB_FONT_ID


def draw_text(text, x, y, *, size, color):
    # Цвет: строки (hex) - парсим (фоллбэк белый: битый hex раньше убивал
    # текст целиком), не-строки - как есть. Резолвнутые цвета из draw.py/
    # colors.py - СПИСКИ (контракт pme, см. colors.py): раньше они шли в
    # pme.get_color и работали ТОЛЬКО через глотаемое исключение на каждом
    # вызове (тысячи/сек на текстовом рендере).
    if isinstance(color, str):
        try:
            col = pme.get_color(color)
        except Exception:
            col = pme.get_color("#FFFFFF")
    else:
        col = color
    xi = int(round(x)); yi = int(round(y)); sz = max(8, int(round(size)))
    s = str(text)
    # Не-ASCII (кириллица): pyMeow грузит raylib-шрифт только с ASCII-набором
    # глифов — без PIL кириллица деградирует в нижние подчёркивания
    # (проверено экспериментом 2025). Поэтому: рисуем текстурой через PIL
    # (он растеризует TTF целиком, со всей кириллицей), и лишь в самом
    # последнем случае — транслит, чтобы имя не пропало совсем.
    if not s.isascii():
        if _textrender is not None:
            try:
                if _textrender.draw_unicode(pme, s, xi, yi, sz, col):
                    return
            except Exception:
                pass
        s = _translit(s)
    font_id = _ensure_raylib_font()
    if font_id is not None:
        try:
            pme.draw_font(fontId=font_id, text=s, posX=xi, posY=yi, fontSize=sz, spacing=0, tint=col)
            return
        except Exception:
            pass
    try:
        pme.draw_text(s, xi, yi, fontSize=sz, color=col)
    except Exception:
        pass