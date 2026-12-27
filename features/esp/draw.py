import math
import time

import pyMeow as pme
import globals
from features import spectator  # panel_pos: общая семантика позиций панелей
from .colors import clamp, resolve_color
from .fonts import draw_text as _draw_text
try:
    from functions import textrender as _textrender
except Exception:
    _textrender = None


def _label_width(text, size):
    """Ширина плашки под текст: реальные метрики шрифта (textrender,
    кэш по (text,size)), фоллбэк - прежняя оценка len*size*0.62."""
    if _textrender is not None:
        try:
            w = _textrender.text_width(text, size)
            if w and w > 0.0:
                return int(w) + 4
        except Exception:
            pass
    return int(len(text) * size * 0.62) + 4

# Режим обводки текста:
#   "shadow4" - 4 тени + текст (5 вызовов draw_text, максимальная обводка)
#   "shadow1" - одна тень +1,+1 (2 вызова; на 12-15px выглядит как обводка)
#   "plate"   - тёмная полупрозрачная подложка (2 вызова; максимальная читаемость)
TEXT_OUTLINE_MODE = "plate"

_SHADOW_COLOR = None
_PLATE_COLOR = None

# Кэш pme.get_color: парсинг hex убран из покадровых вызовов
_pme_col_cache = {}

# Кэш pme.fade_color для карточки бомбы: ~10 fade_color на кадр при
# неизменных настройках/состоянии (ключ - pme + hex + альфа).
_fade_cache = {}


def _fade_cached(hexstr, alpha):
    try:
        a = float(alpha)
    except Exception:
        a = 0.0
    key = (id(pme), hexstr, round(a, 4))
    c = _fade_cache.get(key)
    if c is None:
        c = pme.fade_color(_pcol(hexstr), a)
        if len(_fade_cache) > 256:
            _fade_cache.clear()
        _fade_cache[key] = c
    return c


def _pcol(hexstr):
    c = _pme_col_cache.get(hexstr)
    if c is None:
        c = pme.get_color(hexstr)
        _pme_col_cache[hexstr] = c
    return c


def _bar_col(color, fallback="#22C55E"):
    """Цвет заполнения полосы: pme.get_color возвращает dict {r,g,b,a}
    (не tuple/list), поэтому старую проверку isinstance((tuple, list))
    dict не проходил и все полосы красились запасным зелёным."""
    if color is None:
        return _pcol(fallback)
    return _rcol(color)


# Кэш resolve_color ТОЛЬКО для хэшируемых входов (константные hex-строки
# из core). Уже-резолвнутые объекты идут напрямую, без кэша: попытка
# использовать их ключом = TypeError (нехэшируемое), регресс v3 -
# исключение на каждой энтити глоталось per-entity except, живы были
# только трейсеры. v2-поведение для них сохранено 1:1.
_rcol_cache = {}


def _rcol(color):
    try:
        c = _rcol_cache.get(color)
    except TypeError:
        return resolve_color(color)
    if c is None:
        c = resolve_color(color)
        try:
            _rcol_cache[color] = c
        except TypeError:
            pass
    return c


def draw_shadowed_label(text, x, y, size=12, color="#FFFFFF"):
    global _SHADOW_COLOR, _PLATE_COLOR
    base = _rcol(color)

    if TEXT_OUTLINE_MODE == "shadow4":
        if _SHADOW_COLOR is None:
            _SHADOW_COLOR = pme.fade_color(resolve_color("#000000"), 0.65)
        for ox, oy in ((-1, 0), (1, 0), (0, 1), (0, -1)):
            _draw_text(text, x + ox, y + oy, size=size, color=_SHADOW_COLOR)
        _draw_text(text, x, y, size=size, color=base)
        return

    if TEXT_OUTLINE_MODE == "plate":
        if _PLATE_COLOR is None:
            _PLATE_COLOR = pme.fade_color(resolve_color("#000000"), 0.55)
        w = _label_width(text, size)
        h = size + 4
        pme.draw_rectangle(int(x) - 2, int(y) - 2, w, h, color=_PLATE_COLOR)
        _draw_text(text, x, y, size=size, color=base)
        return

    # shadow1 (по умолчанию)
    if _SHADOW_COLOR is None:
        _SHADOW_COLOR = pme.fade_color(resolve_color("#000000"), 0.8)
    _draw_text(text, x + 1, y + 1, size=size, color=_SHADOW_COLOR)
    _draw_text(text, x, y, size=size, color=base)


def draw_panel_text(text, x, y, size=12, color="#FFFFFF", shadow_alpha=0.7):
    """Текст без подложки-плашки (только мягкая тень).

    Для панелей/диагностики: в отличие от draw_shadowed_label не рисует
    прямоугольник под строкой, даже когда общий режим TEXT_OUTLINE_MODE
    равен "plate".
    """
    base = _rcol(color)
    try:
        shade = pme.fade_color(resolve_color("#000000"), float(shadow_alpha))
    except Exception:
        shade = resolve_color("#000000")
    _draw_text(text, x + 1, y + 1, size=size, color=shade)
    _draw_text(text, x, y, size=size, color=base)


def draw_name(player_name, x, y, color="#FFFFFF", font_size=12):
    if player_name:
        draw_shadowed_label(player_name, x, y, size=font_size, color=color)


def draw_weapon(weapon_name, x, y, color="#D9C9FF", font_size=12):
    """Название активного оружия - тот же путь рендера, что Имя/Дистанция.

    Осталось фолбэком на первые секунды, пока кэш иконок ещё собирается.
    """
    if weapon_name:
        draw_shadowed_label(weapon_name, x, y, size=font_size, color=color)


# ==================== Иконки активного оружия ====================
# Текстуры pyMeow грузятся лениво, по одной на имя иконки, из PNG, который
# functions/gameicons.py кладёт в %TEMP%\neron_icons (кэш RGBA уже готов).
# Одноцветные силуэты (equipment/*.svg) высотой 48, ширина по пропорции:
# вписываются в слот 26.7x20 (см. draw_weapon_icon), чтобы AWP не был
# шириной в пол-игрока.
WEAPON_ICON_HEIGHT = 20.0
WEAPON_ICON_GAP = 4
_WEAPON_ICON_RETRY_SEC = 2.0
_weapon_tex = {}      # имя -> (текстура, w, h) | False (кэша иконок ещё нет)
_weapon_tex_retry = {}  # имя -> время последней неудачной попытки


def _weapon_texture(name):
    got = _weapon_tex.get(name)
    if got is not None:
        if got is not False:
            return got
        if time.monotonic() - _weapon_tex_retry.get(name, 0.0) < _WEAPON_ICON_RETRY_SEC:
            return None
    tex = None
    try:
        from functions import gameicons
        path, w, h = gameicons.png_file(name)
        if path:
            loaded = pme.load_texture(path)
            if loaded is not None:
                tex = (loaded, w, h)
    except Exception:
        tex = None
    if tex is None:
        _weapon_tex[name] = False
        _weapon_tex_retry[name] = time.monotonic()
        return None
    _weapon_tex[name] = tex
    return tex


def draw_weapon_icon(weapon_icon, x, y, height=WEAPON_ICON_HEIGHT,
                     tint="#FFFFFF", width=None):
    """Иконка активного оружия по имени из кэша gameicons.

    Силуэты из equipment/ разной ширины (AWP 164x48, smoke 22x48), поэтому
    иконка вписывается в слот width x height (если width задан) с сохранением
    пропорций и центрируется в нём. Без width - только по высоте.

    True - нарисована. False - кэш иконок ещё собирается / текстура не
    загрузилась: вызывающий код может показать текст-фолбэк.
    """
    if not weapon_icon:
        return False
    ic = _weapon_texture(weapon_icon)
    if ic is None:
        return False
    tex, w, h = ic
    if w <= 0 or h <= 0:
        return False
    scale = float(height) / float(h)
    if width is not None and float(width) > 0 and w * scale > float(width):
        scale = float(width) / float(w)
    dw = float(w) * scale
    dh = float(h) * scale
    if width is not None and float(width) > 0:
        dx = float(x) + (float(width) - dw) * 0.5
    else:
        dx = float(x)
    dy = float(y) + (float(height) - dh) * 0.5
    try:
        # сигнатура pyMeow: (tex, x, y, tint, rotation, scale), см. radar.py
        pme.draw_texture(tex, dx, dy, _rcol(tint), 0.0, scale)
        return True
    except Exception:
        return False


# Иконка «в прицеле»: круг с перекрестием (силуэта в кэше equipment/ нет —
# рисуем процедурно). Слот тот же, что у иконок оружия/C4: ICON_W x ICON_H.
SCOPED_ICON_SEGMENTS = 20
SCOPED_ICON_THICKNESS = 1.5
# Единичная окружность для иконки «в прицеле» (прекомпилирована: раньше
# 20 cos/sin считались на каждый вызов/кадр).
_SCOPED_UNIT = [
    (math.cos(2.0 * math.pi * i / SCOPED_ICON_SEGMENTS),
     math.sin(2.0 * math.pi * i / SCOPED_ICON_SEGMENTS))
    for i in range(SCOPED_ICON_SEGMENTS)
]


def draw_scoped_icon(x, y, width=26.7, height=20.0, color="#FFFFFF",
                     thickness=SCOPED_ICON_THICKNESS):
    """Круг с перекрестием, вписанный в слот width x height.

    Замкнутая ломаная из pme.draw_line: у raylib circle_lines нет толщины.
    Перекрестие — горизонтальная и вертикальная линии через центр до краёв
    круга (как прицел оптики)."""
    try:
        w = float(width)
        h = float(height)
        cx = float(x) + w * 0.5
        cy = float(y) + h * 0.5
        r = min(w, h) * 0.5 - 0.8
        if r <= 1.0:
            return False
        col = _rcol(color)
        n = SCOPED_ICON_SEGMENTS
        px = [cx + r * ux for ux, uy in _SCOPED_UNIT]
        py = [cy + r * uy for ux, uy in _SCOPED_UNIT]
        for i in range(n):
            j = (i + 1) % n
            pme.draw_line(px[i], py[i], px[j], py[j], color=col,
                          thick=thickness)
        pme.draw_line(cx - r, cy, cx + r, cy, color=col, thick=thickness)
        pme.draw_line(cx, cy - r, cx, cy + r, color=col, thick=thickness)
        return True
    except Exception:
        return False


def draw_distance(x, y, distance, color="#FFFFFF", font_size=12, text=None):
    draw_shadowed_label(text if text is not None else f"{distance:.1f}m",
                        x, y, size=font_size, color=color)


def draw_health_text(x, y, health, color="#FFFFFF", font_size=12, text=None):
    draw_shadowed_label(text if text is not None else f"HP: {int(health)}",
                        x, y, size=font_size, color=color)


def draw_armor_text(x, y, armor, color="#8FD3FF", font_size=12, text=None):
    draw_shadowed_label(text if text is not None else f"AR: {int(armor)}",
                        x, y, size=font_size, color=color)


# Формат текста патронов - единый с GUI/esp_layout_editor.py (DEMO_TEXT).
def draw_ammo_text(x, y, clip, reserve, color="#FFD98A", font_size=12, text=None):
    draw_shadowed_label(text if text is not None else
                        f"AMMO: {int(clip)} / {int(reserve)}",
                        x, y, size=font_size, color=color)


def draw_health_bar_rect(health, x, y, w, h, vertical=True,
                         use_health_color=True, team_color=None,
                         color_from_hex=None, font_size=12):
    """HP-бар в явно заданном слоте раскладки ESP (редактор положения).

    vertical=True - полоса w x h, заполнение снизу вверх (стороны
    left/right); vertical=False - заполнение слева направо (top/bottom).
    Толщина уже заложена в w/h (functions/esp_layout.py::bar_size).
    font_size оставлен для совместимости сигнатуры: цифры на полосах не
    рисуются (они дублируются отдельным выводом HP/брони/патронов).
    """
    hp = int(max(0, min(100, health or 0)))
    x = int(round(x))
    y = int(round(y))
    w = int(round(w))
    h = int(round(h))
    if w <= 0 or h <= 0:
        return
    col_bg = _pcol("#111418")
    col_border = _pcol("#3A4652")
    if use_health_color and color_from_hex:
        col_fill = _pcol(color_from_hex)
    else:
        col_fill = _bar_col(team_color)
    pme.draw_rectangle(x - 1, y - 1, w + 2, h + 2, color=col_border)
    pme.draw_rectangle(x, y, w, h, color=col_bg)
    if vertical:
        filled = int(round(h * hp / 100.0))
        if filled > 0:
            pme.draw_rectangle(x, y + (h - filled), w, filled, color=col_fill)
    else:
        filled = int(round(w * hp / 100.0))
        if filled > 0:
            pme.draw_rectangle(x, y, filled, h, color=col_fill)


def draw_stat_bar_rect(value, max_value, x, y, w, h, vertical=True,
                       fill_color=None, label=None, font_size=12):
    """Полоса брони/патронов в явно заданном слоте раскладки ESP.

    Геометрия и оформление - как у draw_health_bar_rect (фон/рамка), но
    заполнение - по произвольному максимуму (броня 100, магазин оружия)
    и своим цветом. label/font_size оставлены для совместимости сигнатуры:
    цифры на полосах не рисуются (отдельный вывод брони/патронов).
    """
    try:
        mx = float(max_value)
    except Exception:
        mx = 0.0
    if mx <= 0.0:
        mx = 1.0
    try:
        frac = clamp(float(value or 0) / mx, 0.0, 1.0)
    except Exception:
        frac = 0.0
    x = int(round(x))
    y = int(round(y))
    w = int(round(w))
    h = int(round(h))
    if w <= 0 or h <= 0:
        return
    col_bg = _pcol("#111418")
    col_border = _pcol("#3A4652")
    col_fill = _bar_col(fill_color)
    pme.draw_rectangle(x - 1, y - 1, w + 2, h + 2, color=col_border)
    pme.draw_rectangle(x, y, w, h, color=col_bg)
    if vertical:
        filled = int(round(h * frac))
        if filled > 0:
            pme.draw_rectangle(x, y + (h - filled), w, filled, color=col_fill)
    else:
        filled = int(round(w * frac))
        if filled > 0:
            pme.draw_rectangle(x, y, filled, h, color=col_fill)


def draw_box(rect_left, rect_top, rect_width, rect_height, color, thickness_scale=1.0):
    base = _rcol(color)
    x1, y1 = int(rect_left), int(rect_top)
    x2, y2 = int(rect_left + rect_width), int(rect_top + rect_height)
    size = max(1.0, float(min(rect_width, rect_height)))
    L = int(max(4.0, min(24.0, size * 0.22)))
    T = max(1.3, min(2.6, size * 0.018))
    try:
        T *= float(thickness_scale or 1.0)
    except Exception:
        pass
    T = max(0.8, min(3.2, T))
    fade = max(0.65, min(1.0, size / 120.0))
    col = pme.fade_color(base, 0.9 * fade + 0.1)
    pme.draw_line(x1, y1, x1 + L, y1, color=col, thick=T)
    pme.draw_line(x1, y1, x1, y1 + L, color=col, thick=T)
    pme.draw_line(x2, y1, x2 - L, y1, color=col, thick=T)
    pme.draw_line(x2, y1, x2, y1 + L, color=col, thick=T)
    pme.draw_line(x1, y2, x1 + L, y2, color=col, thick=T)
    pme.draw_line(x1, y2, x1, y2 - L, color=col, thick=T)
    pme.draw_line(x2, y2, x2 - L, y2, color=col, thick=T)
    pme.draw_line(x2, y2, x2, y2 - L, color=col, thick=T)


_conn_set_cache = {}
_MISSING = object()

# Минимальный размер скелета на экране (px), при котором рисуются кружки
# суставов. Мельче - только линии: кружки на 1-2px сливаются в кашу и жрут
# draw-call'ы на каждый кадр.
JOINT_MIN_SCREEN_SIZE = 48.0


def _pt_xy(pt):
    """(x, y) из кортежа/списка или объекта с .x/.y."""
    try:
        return pt[0], pt[1]
    except Exception:
        return pt.x, pt.y


def _conn_set(bone_connections):
    """Множество имён костей, участвующих в связях, с кешем по объекту списка.

    Список связей — модульная константа, а draw_skeleton зовётся каждый кадр
    на каждого игрока: раньше set() собирался заново ~10 раз за кадр.
    """
    key = id(bone_connections)
    hit = _conn_set_cache.get(key)
    if hit is not None and hit[0] is bone_connections:
        return hit[1]
    names = set()
    for s_name, e_name in bone_connections:
        names.add(s_name)
        names.add(e_name)
    _conn_set_cache[key] = (bone_connections, names)
    return names


def draw_skeleton(bones, bone_connections, color, thickness=None, joint_radius=None,
                  bone_visible=None, dim_color=None, skeleton_size=None):
    """Скелет с частичным окрасом.

    Точки bones - кортежи (x, y) или объекты с .x/.y (совместимость).
    bone_visible: {имя_кости: bool} - результат проверки видимости. None -
    проверка не считалась, всё рисуется базовым цветом. Сегмент, у которого
    виден только один конец, делится пополам: видимая половина - базовым
    цветом, скрытая - dim_color.

    Кружки суставов рисуются только для костей, участвующих в связях
    (bone_connections), и только если скелет на экране не мельче
    JOINT_MIN_SCREEN_SIZE px (skeleton_size можно передать готовым).
    """
    col = _rcol(color)
    dim = _rcol(dim_color) if dim_color is not None else pme.fade_color(col, 0.35)
    # Без замыкания _vis: раньше создавалось на каждый вызов (каждая
    # цель/кадр). bv is None - проверка видимости не считалась (всё видно).
    bv = bone_visible or None

    if (thickness is None or joint_radius is None) or skeleton_size is None:
        try:
            xs = []
            ys = []
            for pt in bones.values():
                px, py = _pt_xy(pt)
                if px >= 0 and py >= 0:
                    xs.append(px)
                    ys.append(py)
            scale = max(max(xs) - min(xs), max(ys) - min(ys)) if xs and ys else 50.0
        except Exception:
            scale = 50.0
        if thickness is None:
            thickness = clamp(scale * 0.02, 1.0, 2.2)
        if joint_radius is None:
            joint_radius = int(round(clamp(scale * 0.03, 1.0, 3.0)))
        if skeleton_size is None:
            skeleton_size = scale
    _MISS = _MISSING
    for s_name, e_name in bone_connections:
        spt = bones.get(s_name, _MISS)
        if spt is _MISS:
            continue
        ept = bones.get(e_name, _MISS)
        if ept is _MISS:
            continue
        sx, sy = _pt_xy(spt)
        ex, ey = _pt_xy(ept)
        if sx < 0 or sy < 0 or ex < 0 or ey < 0:
            continue
        vs = True if bv is None else bool(bv.get(s_name, True))
        ve = True if bv is None else bool(bv.get(e_name, True))
        if vs and ve:
            pme.draw_line(sx, sy, ex, ey, color=col, thick=thickness)
        elif not vs and not ve:
            pme.draw_line(sx, sy, ex, ey, color=dim, thick=thickness)
        else:
            mx, my = (sx + ex) * 0.5, (sy + ey) * 0.5
            if vs:
                pme.draw_line(sx, sy, mx, my, color=col, thick=thickness)
                pme.draw_line(mx, my, ex, ey, color=dim, thick=thickness)
            else:
                pme.draw_line(sx, sy, mx, my, color=dim, thick=thickness)
                pme.draw_line(mx, my, ex, ey, color=col, thick=thickness)
    if skeleton_size < JOINT_MIN_SCREEN_SIZE:
        return
    try:
        conn_bones = _conn_set(bone_connections)
        for bname, pt in bones.items():
            if bname in conn_bones:
                px, py = _pt_xy(pt)
                if px >= 0 and py >= 0:
                    vis = True if bv is None else bool(bv.get(bname, True))
                    pme.draw_circle(int(px), int(py), int(joint_radius),
                                    color=col if vis else dim)
    except Exception:
        pass


def draw_bomb_status_card(*, planted, time_left, total_time=40.0,
                          defusing=False, defuse_left=None, defuse_total=None,
                          defuse_impossible=False, pos_x_pct=None, pos_y_pct=None,
                          bg_opacity=92, text_opacity=100,
                          planting=False, plant_left=None, plant_total=3.0):
    try:
        screen_w = globals.SCREEN_WIDTH
        screen_h = globals.SCREEN_HEIGHT
        card_w = 236
        show_defuse = bool(planted and defusing and defuse_left is not None)
        card_h = 82
        pad_x = 16
        pad_y = 12
        status_size = 16
        detail_size = 13
        # Прозрачности общие для всех накладываемых окон (вкладка «Оверлей»).
        try:
            bg_a = max(0.0, min(1.0, float(bg_opacity) / 100.0))
            txt_a = max(0.0, min(1.0, float(text_opacity) / 100.0))
        except Exception:
            # Битое значение -> непрозрачный фон (см. spectator._panel_colors).
            bg_a, txt_a = 1.0, 1.0
        # Позиция: ползунки BombTimerPosX/Y (%, 0 = левый/верхний край,
        # 100 = правый/нижний; окно ЦЕЛИКОМ). Дефолт - прежний жёсткий вид:
        # x=28, y=(H-card_h)//3. Семантика общая с панелью активных функций.
        x, y = spectator.panel_pos(screen_w, screen_h, card_w, card_h,
                                   pos_x_pct, pos_y_pct, 28, (screen_h - card_h) // 3)
        # Цвет статуса: установка - янтарный, заложена - красный, покой - зелёный.
        if planting and not planted:
            status_hex = "#FFB020"
        else:
            status_hex = "#ec4058" if planted else "#34d399"
        col_shadow = _fade_cached("#000000", 0.28 * bg_a)
        col_border = _fade_cached("#965CFF", min(1.0, 0.48 + 0.52 * bg_a))
        # bg_a - итоговая непрозрачность фона (100% = полностью непрозрачный).
        col_bg = _fade_cached("#150B1A", bg_a)
        col_muted = _fade_cached("#B0A4D0", min(1.0, 0.9 * txt_a + 0.1))
        col_bar_bg = _fade_cached("#1A0F2E", bg_a)
        pme.draw_rectangle(x + 3, y + 5, card_w, card_h, col_shadow)
        pme.draw_rectangle(x, y, card_w, card_h, col_border)
        inner_x = x + 1
        inner_y = y + 1
        inner_w = card_w - 2
        inner_h = card_h - 2
        pme.draw_rectangle(inner_x, inner_y, inner_w, inner_h, col_bg)
        pme.draw_rectangle(inner_x, inner_y, 3, inner_h,
                           _fade_cached("#965CFF", bg_a))
        # Расчёт y-позиций: обе строки сверху, над прогресс-баром.
        bar_height = 12
        bar_bottom_reserve = pad_y + bar_height  # 24 px: bar + его отступ снизу
        free_top = inner_y + pad_y

        show_progress = False
        remaining = 0.0
        bar_total = max(0.01, float(total_time or 40.0))
        main_text = ""
        sub_text = ""
        if planted:
            if show_defuse:
                d_left = max(0.0, float(defuse_left))
                verdict = "Не успевает" if defuse_impossible else "Успевает"
                status_hex = "#ec4058" if defuse_impossible else "#34d399"
                # Две строки: вердикт и таймер дефьюза. Одной строкой текст
                # не влезал по ширине карточки (236 px при 16 px шрифте) —
                # фраза вылезала за рамку.
                main_text = verdict
                sub_text = f"Дефюз: {d_left:.1f} сек"
                remaining = d_left
                bar_total = max(0.01, float(defuse_total) if defuse_total else 5.0)
                show_progress = True
            elif time_left < 0:
                main_text = "Установлена"
                sub_text = "Синхронизация таймера..."
                show_progress = False
                remaining = 0.0
            else:
                main_text = "Установлена"
                sub_text = f"До взрыва: {int(round(max(0.0, float(time_left))))} сек"
                remaining = max(0.0, float(time_left))
                show_progress = True
        elif planting:
            # Идёт установка C4 (m_bStartedArming): обратный отсчёт до
            # появления заложенной бомбы. plant_left < 0 - точное время
            # ещё не посчитано, показываем процесс без цифры.
            main_text = "Закладка"
            if plant_left is not None and plant_left >= 0:
                sub_text = f"До установки: {float(plant_left):.1f} сек"
                remaining = max(0.0, float(plant_left))
                bar_total = max(0.01, float(plant_total or 3.0))
                show_progress = True
            else:
                sub_text = "Устанавливает бомбу..."
                show_progress = False
                remaining = 0.0
        else:
            main_text = "Безопасно"
            sub_text = "Бомба не обнаружена"
            show_progress = False
            remaining = 0.0

        # Две строки: вердикт/статус сверху, деталь ниже (дефьюз тоже две
        # строки - одной фразой текст вылезал за границы карточки).
        status_y = free_top
        detail_y = status_y + status_size + 4
        _draw_text(main_text, inner_x + pad_x, status_y, size=status_size,
                   color=_fade_cached(status_hex, txt_a))
        if sub_text:
            _draw_text(sub_text, inner_x + pad_x, detail_y, size=detail_size, color=col_muted)

        if show_progress:
            total = bar_total
            ratio = max(0.0, min(1.0, remaining / total))
            bar_width = inner_w - pad_x * 2
            bar_x = inner_x + pad_x
            bar_y = inner_y + inner_h - bar_bottom_reserve
            pme.draw_rectangle(bar_x, bar_y, bar_width, bar_height, col_bar_bg)
            fill_width = int(round(bar_width * ratio))
            if fill_width > 0:
                pme.draw_rectangle(bar_x, bar_y, fill_width, bar_height,
                                   _fade_cached(status_hex, 0.82))
            pme.draw_rectangle_lines(bar_x, bar_y, bar_width, bar_height,
                                     _fade_cached(status_hex, 0.65),
                                     lineThick=1.0)
    except Exception:
        # Фича подтверждена: молча не рвём кадр оверлея
        pass