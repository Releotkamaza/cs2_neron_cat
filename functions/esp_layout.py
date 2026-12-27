# -*- coding: utf-8 -*-
"""Раскладка элементов ESP (редактор положения).

Чистый stdlib: модуль используют и главный процесс (отрисовка ESP в
features/esp/core.py), и GUI-процесс (модальное окно «Редактор
положения ESP» в GUI/gui_mainloop.py). Поэтому он лежит в functions/,
а не в features/esp/: импорт features.esp тянет pyMeow/globals, которых
в GUI-процессе быть не должно.

Модель:
  * у каждого элемента есть сторона (top/bottom/left/right) и порядок
    внутри стороны (0 = ближе к «верху» списка, читаем сверху вниз);
  * раскладка хранится в конфиге строкой JSON:
        {"name": ["right", 0], "weapon": ["right", 1], ...}
    (пусто/битое значение -> дефолт, новые элементы дописываются сами);
  * ESP_LayoutGap (px): расстояние между соседними элементами одной стороны
    (зазор между полосами, между текстами/иконками), 0..16;
  * ESP_LayoutOffset (px): расстояние от бокса (агента) до первого элемента
    стороны - первой полосы или первого текста/иконки, 0..32;
  * ESP_LayoutSize: масштаб текста и иконок элементов у бокса (0.7..1.6);
    полосы не масштабируются (у них своя толщина);
  * реестр ELEMENTS расширяемый: будущие слоты (в прицеле, патроны,
    ослеплён, закладка) уже в реестре с available=False - GUI показывает
    их неактивными, план их не рисует.

Оптимизация: план (какие элементы на какой стороне и в каком порядке)
строится один раз на кадр до цикла по сущностям и кэшируется по
(строка раскладки, маска включённых элементов). В цикле по сущностям -
только арифметика resolve_positions по заранее готовому плану.
"""
import json

SIDES = ("top", "bottom", "left", "right")
SIDE_LABELS = {
    "top": "Сверху",
    "bottom": "Снизу",
    "left": "Слева",
    "right": "Справа",
}

DEFAULT_GAP = 6
GAP_MIN = 0
GAP_MAX = 16

# Отступ от бокса (агента) до первого элемента стороны, px.
DEFAULT_OFFSET = 6
OFFSET_MIN = 0
OFFSET_MAX = 32

# Масштаб текста и иконок элементов у бокса (1.0 - прежний вид).
DEFAULT_SIZE = 1.0
SIZE_MIN = 0.7
SIZE_MAX = 1.6

TEXT_SIZE = 12
TEXT_ROW_H = 14
TEXT_CHAR_K = 0.62          # ширина символа как в draw_shadowed_label (plate)
ICON_H = 20.0               # высота иконки оружия (WEAPON_ICON_HEIGHT)
ICON_W = 26.7  # ширина слота иконки (прежняя 4:3 64x48 под высоту 20); силуэты вписываются в слот с…

# Реестр элементов в порядке отображения в GUI/нормализации.
ELEMENT_ORDER = (
    "name", "weapon", "distance", "health_text", "health_bar",
    "armor_text", "armor_bar", "ammo", "ammo_bar", "bomb",
    "scoped", "flashed", "defusing",
)

ELEMENTS = {
    "name": {
        "label": "Имя", "key": "EnableESPNameText", "kind": "text",
        "side": "right", "order": 0, "available": True,
    },
    "weapon": {
        "label": "Оружие", "key": "EnableESPWeaponText", "kind": "icon",
        "side": "right", "order": 1, "available": True,
    },
    "distance": {
        "label": "Дистанция", "key": "EnableESPDistanceText", "kind": "text",
        "side": "right", "order": 2, "available": True,
    },
    "health_text": {
        "label": "Текст HP", "key": "EnableESPHealthText", "kind": "text",
        "side": "right", "order": 3, "available": True,
    },
    "health_bar": {
        "label": "Полоса HP", "key": "EnableESPHealthBarRendering", "kind": "bar",
        "side": "left", "order": 0, "available": True,
    },
    "armor_text": {
        "label": "Текст брони", "key": "EnableESPArmorText", "kind": "text",
        "side": "right", "order": 4, "available": True,
    },
    "armor_bar": {
        "label": "Полоса брони", "key": "EnableESPArmorBarRendering", "kind": "bar",
        "side": "left", "order": 1, "available": True,
    },
    "ammo": {
        "label": "Патроны", "key": "EnableESPAmmoText", "kind": "text",
        "side": "right", "order": 5, "available": True,
    },
    "ammo_bar": {
        "label": "Полоса патронов", "key": "EnableESPAmmoBarRendering", "kind": "bar",
        "side": "left", "order": 2, "available": True,
    },
    "bomb": {
        "label": "Бомба", "key": "EnableESPBombCarrier", "kind": "icon",
        "side": "right", "order": 6, "available": True,
    },
    # Иконка «в прицеле»: круг с перекрестием (kind=icon, слот ICON_W/ICON_H).
    "scoped": {
        "label": "В прицеле", "key": "EnableESPScoped", "kind": "icon",
        "side": "right", "order": 7, "available": True,
    },
    # Будущие слоты: уже занимают место в раскладке/реестре, но не
    # рисуются, пока нет источника данных. В GUI - неактивны «(скоро)».
    "flashed": {
        "label": "Ослеплён", "key": None, "kind": "text",
        "side": "right", "order": 8, "available": False,
    },
    "defusing": {
        "label": "Закладка/дефьюз", "key": None, "kind": "text",
        "side": "right", "order": 9, "available": False,
    },
    # NB: C4 на земле (EnableESPBombGround) сюда НЕ входит: в ESP это
    # мировая иконка по проекции сущности C4, а не слот у бокса игрока.
}

# Бит элемента в маске включённых (для кэша плана).
BIT = {eid: (1 << i) for i, eid in enumerate(ELEMENT_ORDER)}

_ORDER_INDEX = {eid: i for i, eid in enumerate(ELEMENT_ORDER)}


class Plan(object):
    """Готовый план раскладки на кадр (кэшируется)."""
    __slots__ = ("order", "side", "active", "bars", "nonbars")

    def __init__(self, order, side, active):
        self.order = order      # сторона -> tuple(eid) в порядке отрисовки
        self.side = side        # eid -> сторона
        self.active = active    # tuple(eid) нарисованных элементов
        # Предвычисленные группы по kind: resolve_positions зовётся на
        # каждую сущность каждый кадр, лишние comprehension/closure убраны.
        self.bars = {s: tuple(e for e in order.get(s, ())
                              if ELEMENTS.get(e, {}).get("kind") == "bar")
                     for s in SIDES}
        self.nonbars = {s: tuple(e for e in order.get(s, ())
                                 if ELEMENTS.get(e, {}).get("kind") != "bar")
                        for s in SIDES}


_EMPTY_PLAN = Plan({s: () for s in SIDES}, {}, ())

_plan_cache = {}
_PLAN_CACHE_MAX = 64


def _clamp(v, lo, hi):
    if v < lo:
        return lo
    if v > hi:
        return hi
    return v


def clamp_gap(v):
    """Зазор между соседними элементами стороны, px (GAP_MIN..GAP_MAX)."""
    try:
        v = int(v)
    except (TypeError, ValueError, OverflowError):
        v = DEFAULT_GAP
    return _clamp(v, GAP_MIN, GAP_MAX)


def clamp_offset(v):
    """Отступ от бокса до первого элемента стороны, px (OFFSET_MIN..MAX)."""
    try:
        v = int(v)
    except (TypeError, ValueError, OverflowError):
        v = DEFAULT_OFFSET
    return _clamp(v, OFFSET_MIN, OFFSET_MAX)


def clamp_size(v):
    """Масштаб текста и иконок (SIZE_MIN..SIZE_MAX)."""
    try:
        v = float(v)
    except (TypeError, ValueError, OverflowError):
        v = DEFAULT_SIZE
    if v != v:      # NaN
        v = DEFAULT_SIZE
    return _clamp(v, SIZE_MIN, SIZE_MAX)


def font_px(size_scale=1.0, base=TEXT_SIZE):
    """Кегль текста ESP (px) при масштабе size_scale. 1.0 -> TEXT_SIZE."""
    try:
        s = clamp_size(size_scale)
    except Exception:
        s = 1.0
    return max(8, int(round(float(base) * s)))


def text_row_h(font_size=TEXT_SIZE):
    """Высота строки текста (слот в раскладке): кегль + 4 - высота плашки
    draw_shadowed_label (size+4), чтобы соседние плашки не наезжали."""
    try:
        fs = float(font_size)
    except (TypeError, ValueError):
        fs = float(TEXT_SIZE)
    if fs != fs:
        fs = float(TEXT_SIZE)
    return int(round(fs + 4.0))


def icon_size(size_scale=1.0):
    """Размер слота иконки (оружие/C4/прицел) при масштабе size_scale.
    1.0 -> (ICON_W, ICON_H)."""
    try:
        s = clamp_size(size_scale)
    except Exception:
        s = 1.0
    return (ICON_W * s, ICON_H * s)


_TEXTRENDER = None


def text_width(text, size=TEXT_SIZE):
    """Ширина строки ESP: реальные метрики шрифта textrender (как
    _label_width в features/esp/draw.py, кэш по (text,size)); фоллбэк -
    прежняя оценка len*size*0.62+4, если textrender/PIL недоступны."""
    global _TEXTRENDER
    s = text or ""
    if s:
        if _TEXTRENDER is None:
            try:
                from functions import textrender as _tr
                _TEXTRENDER = _tr
            except Exception:
                _TEXTRENDER = False
        if _TEXTRENDER:
            try:
                w = _TEXTRENDER.text_width(s, size)
                if w and w > 0.0:
                    return int(w) + 4
            except Exception:
                pass
    return int(len(s) * size * TEXT_CHAR_K) + 4


def bar_thickness(box_h, thickness_scale=1.0):
    """Толщина полосы HP: как в прежнем draw_health_bar, но без привязки
    к стороне бокса (горизонтальная полоса - та же толщина)."""
    try:
        bw = _clamp(float(box_h) * 0.02, 2.0, 6.0)
    except Exception:
        bw = 4.0
    try:
        bw *= float(thickness_scale or 1.0)
    except Exception:
        pass
    return _clamp(bw, 1.0, 8.0)


def bar_size(side, box_w, box_h, thickness):
    """Размер слота HP-бара на стороне: слева/справа - вертикальная
    полоса на всю высоту бокса, сверху/снизу - горизонтальная на всю
    ширину бокса."""
    if side in ("top", "bottom"):
        return (float(box_w), float(thickness))
    return (float(thickness), float(box_h))


def default_layout():
    """Дефолтная раскладка - прежний жёсткий вид ESP: имя/оружие/
    дистанция/HP-текст справа, HP-бар слева."""
    return normalize({})


def normalize(layout):
    """Привести раскладку к полному каноническому виду.

    Принимает dict (или его JSON-строку), заполняет пропущенные элементы
    дефолтами реестра, отбрасывает неизвестные стороны/мусор, перенумеровывает
    порядок внутри каждой стороны в 0..n-1 (стабильно по order, затем по
    порядку реестра). Возвращает {eid: [side, order]} - новый dict.
    """
    if isinstance(layout, (str, bytes, bytearray)):
        layout = _loads(layout)
    if not isinstance(layout, dict):
        layout = {}
    out = {}
    for eid in ELEMENT_ORDER:
        meta = ELEMENTS[eid]
        side = meta["side"]
        order = meta["order"]
        ent = layout.get(eid)
        if isinstance(ent, (list, tuple)) and len(ent) >= 2:
            s = ent[0]
            if isinstance(s, str) and s in SIDES:
                side = s
            try:
                order = int(ent[1])
            except Exception:
                pass
        elif isinstance(ent, dict):
            s = ent.get("side")
            if isinstance(s, str) and s in SIDES:
                side = s
            try:
                order = int(ent.get("order", order))
            except Exception:
                pass
        out[eid] = [side, order]
    # Перенумерация по каждой стороне: стабильная сортировка по (order, позиция в реестре).
    # Недоступные (будущие) слоты всегда в хвосте стороны.
    for side in SIDES:
        ids = [eid for eid in ELEMENT_ORDER if out[eid][0] == side]
        avail = [eid for eid in ids if ELEMENTS[eid]["available"]]
        future = [eid for eid in ids if not ELEMENTS[eid]["available"]]
        avail.sort(key=lambda e: (0 if ELEMENTS[e]["kind"] == "bar" else 1,
                                  out[e][1], _ORDER_INDEX[e]))
        future.sort(key=lambda e: (out[e][1], _ORDER_INDEX[e]))
        for i, eid in enumerate(avail + future):
            out[eid][1] = i
    return out


def _loads(raw):
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def parse_layout(raw):
    """Раскладка из значения конфига (JSON-строка/dict/None) -> канонический
    dict. Никогда не бросает: битое значение = дефолт."""
    return normalize(raw)


def serialize_layout(layout):
    """Канонический dict -> компактная JSON-строка для конфига."""
    norm = normalize(layout)
    ordered = {eid: [norm[eid][0], norm[eid][1]] for eid in ELEMENT_ORDER}
    return json.dumps(ordered, ensure_ascii=False, separators=(",", ":"))


def set_side(layout, eid, side):
    """Перенести элемент на другую сторону (в конец её стека)."""
    norm = normalize(layout)
    if eid not in ELEMENTS or side not in SIDES:
        return norm
    if norm[eid][0] == side:
        return norm
    tail = 0
    for other in ELEMENT_ORDER:
        if other != eid and norm[other][0] == side:
            if norm[other][1] >= tail:
                tail = norm[other][1] + 1
    norm[eid] = [side, tail]
    return normalize(norm)


def place_before(layout, eid, side, before_eid=None):
    """Перенести элемент на сторону side и поставить ПЕРЕД before_eid
    (before_eid=None или не с этой стороны - в конец стека, перед
    будущими недоступными слотами).

    Нужно drag-and-drop в редакторе: позиция вставки задаётся якорем
    (видимым элементом этой стороны), а не сырым индексом - скрытые
    (выключенные) элементы стека не сбивают порядок видимых.
    """
    norm = normalize(layout)
    if eid not in ELEMENTS or side not in SIDES:
        return norm
    ids = [e for e in ELEMENT_ORDER
           if e != eid and norm[e][0] == side]
    ids.sort(key=lambda e: (norm[e][1], _ORDER_INDEX[e]))
    if before_eid in ids:
        pos = ids.index(before_eid)
    else:
        pos = len(ids)
    ids.insert(pos, eid)
    for i, e in enumerate(ids):
        norm[e][0] = side
        norm[e][1] = i
    return normalize(norm)


def side_for_point(mx, my, bx, by, bw, bh):
    """Сторона ESP-бокса для точки (mx, my) при перетаскивании.

    Вне бокса - сторона с максимальным выступом за кромку (диагонали
    делят углы пополам); внутри бокса - ближайшая кромка. Чистая
    функция: юнит-тесты без DPG.
    """
    dl = bx - mx
    dr = mx - (bx + bw)
    dt = by - my
    db = my - (by + bh)
    best = max(dl, dr, dt, db)
    if best > 0.0:
        if best == dt:
            return "top"
        if best == db:
            return "bottom"
        if best == dl:
            return "left"
        return "right"
    d = {
        "left": mx - bx,
        "right": (bx + bw) - mx,
        "top": my - by,
        "bottom": (by + bh) - my,
    }
    return min(("top", "bottom", "left", "right"), key=lambda s: d[s])


def drop_before_ids(order_ids, slot_rects, my):
    """Якорь вставки для сброса на сторону: id видимого слота, ПЕРЕД
    которым встаёт перетаскиваемый элемент (None - в конец стека).

    order_ids - eid'ы стороны в порядке отображения (без dragged);
    slot_rects - {eid: (x, y, w, h)}; my - координата курсора. Индекс
    вставки = сколько центров слотов выше курсора.
    """
    visible = []
    k = 0
    for eid in order_ids:
        r = slot_rects.get(eid)
        if r is None:
            continue
        visible.append(eid)
        cy = r[1] + r[3] * 0.5
        if cy < my:
            k += 1
    if 0 <= k < len(visible):
        return visible[k]
    return None


def move(layout, eid, delta):
    """Передвинуть элемент внутри своей стороны на delta позиций
    (-1 вверх, +1 вниз). За краем стека - без изменений."""
    norm = normalize(layout)
    if eid not in ELEMENTS or not delta:
        return norm
    side = norm[eid][0]
    is_bar = ELEMENTS[eid]["kind"] == "bar"
    # Двигаем только внутри своей группы (bar / не-bar): normalize всегда ставит
    # полосы первыми, поэтому обмен через границу групп был no-op.
    ids = [e for e in ELEMENT_ORDER
           if norm[e][0] == side and (ELEMENTS[e]["kind"] == "bar") == is_bar]
    ids.sort(key=lambda e: norm[e][1])
    try:
        idx = ids.index(eid)
    except ValueError:
        return norm
    j = idx + int(delta)
    if j < 0 or j >= len(ids):
        return norm
    ids[idx], ids[j] = ids[j], ids[idx]
    for i, e in enumerate(ids):
        norm[e][1] = i
    return normalize(norm)


def _raw_key(raw):
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, dict):
        return serialize_layout(raw)
    return ""


def get_plan(raw_layout, mask):
    """План раскладки по значению конфига и битовой маске включённых
    элементов. Кэш по (строка раскладки, маска): в кадре разбора JSON и
    нормализации нет, пока настройки не менялись."""
    key = (_raw_key(raw_layout), int(mask))
    plan = _plan_cache.get(key)
    if plan is not None:
        return plan
    if not key[1]:
        plan = _EMPTY_PLAN
    else:
        norm = normalize(raw_layout)
        order = {}
        side_of = {}
        active = []
        for side in SIDES:
            ids = [eid for eid in ELEMENT_ORDER if norm[eid][0] == side]
            ids.sort(key=lambda e: (norm[e][1], _ORDER_INDEX[e]))
            kept = []
            for eid in ids:
                if not ELEMENTS[eid]["available"]:
                    continue
                if not (key[1] & BIT[eid]):
                    continue
                kept.append(eid)
                side_of[eid] = side
                active.append(eid)
            order[side] = tuple(kept)
        plan = Plan(order, side_of, tuple(active))
    if len(_plan_cache) >= _PLAN_CACHE_MAX:
        _plan_cache.clear()
    _plan_cache[key] = plan
    return plan


def resolve_positions(rect_left, rect_top, rect_w, rect_h, plan, sizes, gap,
                      offset=None):
    """Позиции элементов относительно ESP-бокса.

    rect_* - бокс игрока на экране; plan - из get_plan; sizes - {eid: (w,h)}
    для этой сущности (элемента без размера в кадре нет - пропускается);
    gap - зазор МЕЖДУ соседними элементами одной стороны (px); offset -
    расстояние от бокса до первого элемента стороны (px; None -> равен
    gap, для совместимости с прежним вызовом). Возвращает {eid: (x, y, w, h)}
    (x,y - левый верхний угол слота).

    Правила:
      * полосы (kind=="bar": HP, броня, патроны) на своей стороне ВСЕГДА
        идут первыми - ближе к боксу (на расстоянии offset), на всю его
        длину (слева/справа - вертикальные полосы, сверху/снизу -
        горизонтальные), стопкой наружу в порядке плана (order 0 - ближе
        всех к боксу), между полосами gap;
      * остальные элементы стороны стоят рядом со всей стопкой полос (если
        они есть на этой стороне), дальше от бокса на сумму толщин полос +
        gap между ними + gap; поэтому текст не уезжает вниз, а стоит на
        уровне верха бокса; без полос - на расстоянии offset;
      * справа - левый край стека на rect_right+offset (+ полосы),
        выравнивание по левому краю, порядок сверху вниз;
      * слева - правый край стека на rect_left-offset (- полосы),
        выравнивание по правому краю, порядок сверху вниз;
      * сверху - стек над боксом/полосами (порядок 0 = самый верхний), по
        центру X; снизу - под боксом/полосами (порядок 0 = ближе к боксу).
    """
    out = {}
    if not plan.active:
        return out
    gap = float(gap)
    offset = gap if offset is None else float(offset)
    cx = rect_left + rect_w * 0.5
    rect_right = rect_left + rect_w
    rect_bottom = rect_top + rect_h

    # Полосы на каждой стороне: стопка наружу от бокса. Первая полоса -
    # на расстоянии offset от бокса, каждая следующая - через gap.
    bar_span = {"left": 0.0, "right": 0.0, "top": 0.0, "bottom": 0.0}
    for side in SIDES:
        off = 0.0
        for eid in plan.bars[side]:
            sz = sizes.get(eid)
            if sz is None:
                continue
            w, h = float(sz[0]), float(sz[1])
            if side == "right":
                out[eid] = (rect_right + offset + off, rect_top, w, rect_h)
                off += w + gap
            elif side == "left":
                out[eid] = (rect_left - offset - off - w, rect_top, w, rect_h)
                off += w + gap
            elif side == "top":
                out[eid] = (rect_left, rect_top - offset - off - h, rect_w, h)
                off += h + gap
            else:
                out[eid] = (rect_left, rect_bottom + offset + off, rect_w, h)
                off += h + gap
        bar_span[side] = off

    for side in ("left", "right"):
        ids = plan.nonbars[side]
        if not ids:
            continue
        # Полосы на этой стороне сдвигают тексты/иконки наружу.
        shift = bar_span[side]
        y = rect_top
        if side == "right":
            xbase = rect_right + offset + shift
            for eid in ids:
                sz = sizes.get(eid)
                if sz is None:
                    continue
                w, h = sz
                out[eid] = (xbase, y, w, h)
                y += h + gap
        else:
            xright = rect_left - offset - shift
            for eid in ids:
                sz = sizes.get(eid)
                if sz is None:
                    continue
                w, h = sz
                out[eid] = (xright - w, y, w, h)
                y += h + gap

    for side in ("top", "bottom"):
        ids = plan.nonbars[side]
        if not ids:
            continue
        total = 0.0
        count = 0
        for eid in ids:
            sz = sizes.get(eid)
            if sz is None:
                continue
            total += sz[1]
            count += 1
        if not count:
            continue
        total += gap * (count - 1)
        shift = bar_span[side]
        if side == "top":
            y = rect_top - offset - shift - total
        else:
            y = rect_bottom + offset + shift
        for eid in ids:
            sz = sizes.get(eid)
            if sz is None:
                continue
            w, h = sz
            out[eid] = (cx - w * 0.5, y, w, h)
            y += h + gap

    return out
