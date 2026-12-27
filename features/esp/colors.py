import pyMeow as pme

# ==================== Контракт resolve_color (важно) ====================
# pme.get_color возвращает dict {'r','g','b','a'} (факт установленного
# pyMeow: НЕ список и не кортеж — из-за старой версии комментария в
# draw.py проверка isinstance((tuple, list)) отбрасывала его и полосы
# красились запасным зелёным). Семантика: строки (hex) - парсятся и
# кэшируются здесь с лимитом 1000 (вытеснение самой старой записи);
# кортежи/списки/dict и прочие не-строки - проход насквозь без кэша.
# Функция детерминирована (тот же вход - тот же выход): кэширование НАД
# ней безопасно, если ключ хэшируемый.

# Ограниченный кэш цветов (максимум 1000 записей)
_COLOR_CACHE = {}
_COLOR_CACHE_MAX = 1000

def resolve_color(color):
    if isinstance(color, (tuple, list)):
        return color
    if not isinstance(color, str):
        return color
    
    cached = _COLOR_CACHE.get(color)
    if cached is not None:
        return cached
    
    try:
        resolved = pme.get_color(color)
    except Exception:
        resolved = pme.get_color("#FFFFFF")
    else:
        # pme.get_color не бросает на битом hex - молча возвращает чёрный.
        # Валидируем сами, чтобы фоллбэк на белый был достижим.
        if not _valid_hex(color):
            resolved = pme.get_color("#FFFFFF")
    
    # Ограничиваем размер кэша
    if len(_COLOR_CACHE) >= _COLOR_CACHE_MAX:
        # Удаляем oldest (первый добавленный)
        try:
            _COLOR_CACHE.pop(next(iter(_COLOR_CACHE)))
        except Exception:
            pass
    
    _COLOR_CACHE[color] = resolved
    return resolved

def _valid_hex(color):
    if not isinstance(color, str) or len(color) != 7 or color[0] != "#":
        return False
    try:
        int(color[1:], 16)
        return True
    except ValueError:
        return False


def clamp(v, lo, hi):
    try:
        f = float(v)
        if f != f:  # NaN: не даём max(lo, min(hi, nan)) вернуть hi
            return lo
        return max(lo, min(hi, f))
    except Exception:
        return lo

def lerp(a, b, t):
    return a + (b - a) * t

def lerp_color_hex(hex_a: str, hex_b: str, t: float) -> str:
    def to_rgb(h):
        h = h.lstrip('#')
        return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    def to_hex(rgb):
        r, g, b = [int(clamp(x, 0, 255)) for x in rgb]
        return f"#{r:02X}{g:02X}{b:02X}"

    ra, ga, ba = to_rgb(hex_a)
    rb, gb, bb = to_rgb(hex_b)

    r = lerp(ra, rb, t)
    g = lerp(ga, gb, t)
    b = lerp(ba, bb, t)

    return to_hex((r, g, b))

def health_color_hex(health: int) -> str:
    h = int(clamp(health, 0, 100))
    if h <= 50:
        t = h / 50.0
        return lerp_color_hex("#FF3B30", "#F59E0B", t)
    else:
        t = (h - 50) / 50.0
        return lerp_color_hex("#F59E0B", "#22C55E", t)