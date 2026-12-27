# -*- coding: utf-8 -*-
"""Редактор положения ESP - отдельное OS-окно (отдельный процесс).

Почему отдельный процесс: DPG 2.3.1 поддерживает только один viewport на
процесс/контекст (create_viewport() второй раз возвращает None,
destroy_viewport отсутствует). Поэтому редактор - свой процесс со своим
DPG-контекстом и отдельным окном: без OS-декора (decorated=False), с
собственной ImGui-шапкой (заголовок + крестик справа сверху), как у
основного окна NERON. Окно не привязано к viewport основного GUI и не
пропадает при его перетаскивании.

Спавнит редактор главный процесс (main.py) по флагу
SharedFlags["esp_editor_req"], который ставит кнопка «Редактор
положения…» в основном GUI (GUI-процесс - daemon, своих детей иметь не
может). Настройки - общий SharedOptions (Manager.dict): редактор пишет
ESP_Layout / ESP_LayoutGap / ESP_LayoutOffset / ESP_LayoutSize напрямую,
поэтому ESP (main) видит изменения сразу. Галочки включения элементов (EnableESP*) редактор
не трогает (только читает: превью показывает лишь включённые элементы,
как реальный ESP) - он только про положение. Редактор сам опрашивает
Options ~10 Гц (изменения раскладки и галочек из основного окна/профиля).

Флаги (SharedFlags):
  esp_editor_req   - метка запроса «открыть» (ставит GUI);
  esp_editor_focus - метка запроса фокуса (ставит main на новый запрос);
  esp_editor_alive - 1, пока окно редактора открыто (0 - закрыто).

Модель раскладки и геометрия - functions/esp_layout.py (общие с
отрисовкой ESP в features/esp/core.py), поэтому превью показывает ровно
те же слоты: те же стороны, порядок, зазор и размеры.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import os
import time

import dearpygui.dearpygui as dpg
import win32api

from functions import esp_layout
from functions import esp_palette
from functions import fontpaths
from functions import logutil

# Заголовок только ASCII: DPG на Windows отдаёт не-ASCII заголовок viewport в cp1251-кракозябрах,
# и FindWindowW(None, TITLE) окно не находит (проверено: 'NERON - Р°РµРґ...' вместо…
TITLE = "NERON - ESP Layout Editor"
RU_TITLE = "NERON - Редактор положения ESP"
ROOT_TAG = "esp_ed_root"
MAIN_TITLE = "NERON"

VIEW_W, VIEW_H = 780, 700
PV_W, PV_H = 400, 500           # область превью (drawlist, узкая)
BOX_W, BOX_H = 104.0, 258.0     # демо-ESP-бокс в превью (по центру)
CHAR_W, CHAR_H = 96, 250        # силуэт игрока (RGBA-текстура) в боксе
DEMO_HP = 76

HINT_IDLE = ""

PALETTE = {
    "bg": (12, 9, 20, 255),
    "panel": (21, 15, 37, 255),
    "frame": (32, 24, 54, 255),
    "frame_hover": (76, 48, 132, 170),
    "frame_active": (150, 40, 62, 255),
    "accent": (150, 92, 255, 255),
    "accent_hover": (176, 126, 255, 255),
    "accent_soft": (88, 56, 150, 210),
    "separator": (52, 40, 88, 200),
    "text": (245, 242, 252, 255),
    "text_muted": (176, 164, 208, 255),
    "text_subtle": (128, 118, 158, 255),
    "card_title": (236, 64, 88, 255),
    "red_border": (236, 64, 88, 255),
}

# Рабочие элементы (есть галочка и слот в превью).
WORKING = tuple(
    eid for eid in esp_layout.ELEMENT_ORDER
    if esp_layout.ELEMENTS[eid]["available"]
    and esp_layout.ELEMENTS[eid].get("key")
)

DEMO_TEXT = {
    "name": ("Kovak", (232, 241, 255)),
    "distance": ("14.2m", (164, 176, 195)),
    "health_text": ("HP: 76", (130, 255, 174)),
    "armor_text": ("AR: 74", (143, 211, 255)),
    "ammo": ("AMMO: 30 / 90", (255, 217, 138)),
}

# Демо-значения полос (kind=="bar"): (значение, максимум, цвет).
DEMO_BAR = {
    "health_bar": (DEMO_HP, 100, (130, 255, 174)),
    "armor_bar": (74, 100, (110, 186, 255)),
    "ammo_bar": (30, 90, (255, 190, 96)),
}
DEMO_BAR_DEFAULT = (50, 100, (130, 255, 174))
# Иконки-слоты (kind=="icon"): имя иконки в кэше gameicons.
DEMO_ICONS = {"weapon": "ak47", "bomb": "c4"}

_user32 = ctypes.windll.user32
_user32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
_user32.FindWindowW.restype = ctypes.c_void_p
_user32.GetWindowRect.argtypes = [ctypes.c_void_p,
                                  ctypes.POINTER(wintypes.RECT)]
_user32.GetWindowRect.restype = ctypes.c_bool
_user32.ClientToScreen.argtypes = [ctypes.c_void_p,
                                   ctypes.POINTER(wintypes.POINT)]
_user32.ClientToScreen.restype = ctypes.c_bool
_user32.IsWindow.argtypes = [ctypes.c_void_p]
_user32.IsWindow.restype = ctypes.c_bool
_user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
_user32.IsWindowVisible.restype = ctypes.c_bool
_user32.GetForegroundWindow.restype = ctypes.c_void_p
_user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
_user32.SetForegroundWindow.argtypes = [ctypes.c_void_p]
_user32.BringWindowToTop.argtypes = [ctypes.c_void_p]


def _side_from_label(label):
    for s in esp_layout.SIDES:
        if esp_layout.SIDE_LABELS[s] == label:
            return s
    return None


def _clamp_int(v, lo, hi, default):
    try:
        v = int(v)
    except (TypeError, ValueError):
        v = default
    return max(lo, min(hi, v))


def _clamp_gap(v):
    return _clamp_int(v, esp_layout.GAP_MIN, esp_layout.GAP_MAX,
                      esp_layout.DEFAULT_GAP)


def _clamp_offset(v):
    return esp_layout.clamp_offset(v)


def _clamp_size(v):
    return esp_layout.clamp_size(v)


# --- Текстуры превью (Pillow, 4x суперсэмплинг) ---

def _tex_floats(data):
    """Байты RGBA 0..255 -> плоский список float 0..1 для DPG static_texture.
    (DPG принимает только нормализованные float; int 0..255 зажимается в
    1.0 и текстура становится белой. Плоский список, не список кортежей -
    кортежи в этой сборке DPG роняют рендер.)"""
    k = 1.0 / 255.0
    return [v * k for v in data]


def _preview_bg_texture(w=PV_W, h=PV_H):
    """Фон превью: тёмный градиент, сетка, мягкое свечение, рамка.
    Возвращает плоский список RGBA-байтов 0..255 (в DPG - через
    _tex_floats)."""
    from PIL import Image, ImageDraw, ImageFilter
    top, bot = (20, 15, 33), (7, 6, 13)
    grad = Image.new("RGB", (1, h))
    gp = grad.load()
    for y in range(h):
        t = y / float(max(1, h - 1))
        gp[0, y] = (int(top[0] + (bot[0] - top[0]) * t),
                    int(top[1] + (bot[1] - top[1]) * t),
                    int(top[2] + (bot[2] - top[2]) * t))
    base = grad.resize((w, h), Image.BILINEAR).convert("RGBA")
    grid = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    gd = ImageDraw.Draw(grid)
    for x in range(26, w, 26):
        gd.line([(x, 0), (x, h)], fill=(122, 98, 196, 18), width=1)
    for y in range(26, h, 26):
        gd.line([(0, y), (w, y)], fill=(122, 98, 196, 18), width=1)
    base = Image.alpha_composite(base, grid)
    glow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    cx, cy = w // 2, h // 2
    for r, a in ((236, 26), (170, 36), (112, 48), (64, 58)):
        gd.ellipse((cx - r, cy - int(r * 1.1), cx + r, cy + int(r * 1.1)),
                   fill=(86, 64, 158, a))
    glow = glow.filter(ImageFilter.GaussianBlur(radius=26))
    base = Image.alpha_composite(base, glow)
    frame = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    fd = ImageDraw.Draw(frame)
    fd.rectangle((0, 0, w - 1, h - 1), outline=(92, 70, 156, 255), width=1)
    fd.rectangle((1, 1, w - 2, h - 2), outline=(38, 29, 66, 255), width=1)
    base = Image.alpha_composite(base, frame)
    return base.tobytes()


_CHAR_CACHE = {}

# Боец в превью рисуется векторно (скелет ESP по реальным пропорциям костей), без спрайта из игры:
# char_sas.png был офлайн-рендером модели agents/models/ctm_sas, в рантайме из VPK…

# Доли суставов модели SAS в нормализованных координатах превью (0..1).
_SAS_BONES = {
    "head": (0.4555, 0.1407),
    "neck": (0.5573, 0.1885),
    "chest": (0.6150, 0.2621),        # spine_3
    "pelvis": (0.6503, 0.4633),
    "arm_upper_L": (0.7293, 0.2402),
    "arm_lower_L": (0.6902, 0.2989),
    "hand_L": (0.4133, 0.2199),
    "arm_upper_R": (0.3589, 0.2082),
    "arm_lower_R": (0.1073, 0.3110),
    "hand_R": (0.2953, 0.2444),
    "leg_upper_L": (0.7293, 0.5086),
    "leg_lower_L": (0.6903, 0.6888),
    "ankle_L": (0.8061, 0.8998),
    "leg_upper_R": (0.5314, 0.5119),
    "leg_lower_R": (0.2582, 0.7142),
    "ankle_R": (0.3884, 0.8994),
}

# Те же связи, что boneConnections в features/esp/core.py.
_BONE_CONNS = (
    ("neck", "head"), ("neck", "chest"), ("chest", "pelvis"),
    ("chest", "arm_upper_L"), ("arm_upper_L", "arm_lower_L"),
    ("arm_lower_L", "hand_L"),
    ("chest", "arm_upper_R"), ("arm_upper_R", "arm_lower_R"),
    ("arm_lower_R", "hand_R"),
    ("pelvis", "leg_upper_L"), ("leg_upper_L", "leg_lower_L"),
    ("leg_lower_L", "ankle_L"),
    ("pelvis", "leg_upper_R"), ("leg_upper_R", "leg_lower_R"),
    ("leg_lower_R", "ankle_R"),
)


def _character_texture(w=CHAR_W, h=CHAR_H, scale=4):
    """Боец в превью: векторный скелет ESP по реальным пропорциям костей
    на прозрачном фоне. Раньше поверх рисовался спрайт SAS из
    cache/char_sas.png, но он был офлайн-рендером модели ctm_sas и в
    рантайме из VPK не создаётся - убран. Связи - те же, что
    boneConnections в features/esp/core.py; цвет запечён как при
    ESP_HealthSyncSkeleton (DEMO_HP=76 -> health_color_hex(76)=#87B236).
    Рисуется в 4x и уменьшается LANCZOS; кэшируется в памяти процесса."""
    key = (w, h, scale)
    cached = _CHAR_CACHE.get(key)
    if cached is not None:
        return cached
    from PIL import Image, ImageDraw
    S = scale
    W, H = w * S, h * S
    base = Image.new("RGBA", (w, h), (0, 0, 0, 0))

    pts = {k: (v[0] * W, v[1] * H) for k, v in _SAS_BONES.items()}
    u = W / float(CHAR_W)             # 1 px итога в пикселях холста W
    skel = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    sd = ImageDraw.Draw(skel)
    sk = (135, 178, 54, 255)
    sk_out = (6, 8, 12, 210)
    th = 1.8                          # как sk_thick в ESP (box 258 px)
    jr = 2.6
    w_out = max(1, int(round((th + 2.0) * u)))
    w_in = max(1, int(round(th * u)))
    for a, b in _BONE_CONNS:
        sd.line([pts[a], pts[b]], fill=sk_out, width=w_out)
    for a, b in _BONE_CONNS:
        sd.line([pts[a], pts[b]], fill=sk, width=w_in)
    r1 = jr * u
    r2 = (jr - 0.95) * u
    for (x, y) in pts.values():
        sd.ellipse((x - r1, y - r1, x + r1, y + r1), fill=sk_out)
    for (x, y) in pts.values():
        sd.ellipse((x - r2, y - r2, x + r2, y + r2), fill=sk)
    skel = skel.resize((w, h), Image.LANCZOS)
    out = Image.alpha_composite(base, skel)
    data = out.tobytes()
    _CHAR_CACHE[key] = data
    return data


def _weapon_texture(name="ak47"):
    """RGBA иконки оружия из кэша gameicons: (data, w, h) или None.
    Берём готовые RGBA из памяти кэша (без промежуточного PNG во временной
    папке) и НЕ запускаем синхронную сборку иконок (VPK+SVG) в процессе
    редактора: если кэш ещё не готов - фоновая загрузка и текстовый
    фолбэк, окно редактора открывается сразу."""
    try:
        from functions import gameicons
        if not gameicons.ready():
            # ensure() читает готовый кэш с диска синхронно (быстро) и возвращает True; если кэша нет -
            # запускает фоновую сборку и сразу False: редактор не ждёт VPK+SVG.
            if not gameicons.ensure():
                return None
        icon = gameicons.get(name)
        if not icon:
            return None
        w, h, rgba = icon
        return rgba, w, h
    except Exception as e:
        logutil.debug(f"[esp_editor] weapon texture: {e}")
        return None


def _font_has_cyrillic(path):
    """Есть ли в TTF кириллица (U+0410..U+04FF) - копия проверки из
    gui_mainloop: без неё русский текст рисуется как '???'."""
    import struct
    try:
        with open(path, "rb") as f:
            data = f.read()
        if len(data) < 12:
            return True
        num_tables = struct.unpack_from(">H", data, 4)[0]
        cmap_off = None
        for i in range(num_tables):
            off = 12 + 16 * i
            if len(data) < off + 16:
                return True
            if data[off:off + 4] == b"cmap":
                cmap_off = struct.unpack_from(">I", data, off + 8)[0]
                break
        if cmap_off is None or len(data) < cmap_off + 4:
            return True
        n_sub = struct.unpack_from(">H", data, cmap_off + 2)[0]
        for i in range(n_sub):
            rec = cmap_off + 4 + 8 * i
            if len(data) < rec + 8:
                break
            sub = cmap_off + struct.unpack_from(">I", data, rec + 4)[0]
            if len(data) < sub + 14:
                continue
            if struct.unpack_from(">H", data, sub)[0] != 4:
                continue
            seg = struct.unpack_from(">H", data, sub + 6)[0] // 2
            if seg <= 0 or len(data) < sub + 16 + 2 * seg * 2:
                continue
            starts_at = sub + 16 + 2 * seg
            for j in range(seg):
                a = struct.unpack_from(">H", data, starts_at + 2 * j)[0]
                b = struct.unpack_from(">H", data, sub + 14 + 2 * j)[0]
                if b >= 0x0410 and a <= 0x04FF:
                    return True
        return False
    except Exception:
        return True


def _initial_pos(w, h):
    """Позиция окна редактора: справа от основного окна NERON (или слева,
    если справа не влезает), чтобы окна не перекрывались."""
    try:
        main_hwnd = _user32.FindWindowW(None, MAIN_TITLE)
        if main_hwnd:
            r = wintypes.RECT()
            if _user32.GetWindowRect(main_hwnd, ctypes.byref(r)):
                sw = int(win32api.GetSystemMetrics(0))
                sh = int(win32api.GetSystemMetrics(1))
                x = int(r.right) + 12
                if x + w > sw - 8:
                    x = int(r.left) - w - 12
                if x < 8:
                    x = max(8, (sw - w) // 2)
                y = max(8, min(int(r.top), sh - h - 48))
                return [x, y]
    except Exception:
        pass
    return [120, 80]


class EspLayoutEditor:
    def __init__(self, config, flags=None):
        self.config = config
        self.flags = flags
        self.root = None
        self.dl = None
        self.ui_font = None
        self.theme = None
        self._hwnd = None
        self.tex_bg = None
        self.tex_char = None
        self.tex_weapon = None
        self.tex_bomb = None
        self._bomb_wh = None
        self.dl_dyn = None
        self._static_built = False

        # Модель (синхронизируется с SharedOptions ~10 Гц).
        self.layout = esp_layout.default_layout()
        self._layout_json = esp_layout.serialize_layout(self.layout)
        self.gap = esp_layout.DEFAULT_GAP
        self.offset = esp_layout.DEFAULT_OFFSET
        self.size = esp_layout.DEFAULT_SIZE
        self.bar_scale = 1.0
        self.sync_armor = True
        self.sync_ammo = True

        # Геометрия последнего кадра превью (для хит-теста drag).
        self._slots = {}
        self._sizes = {}
        self._weapon_wh = None
        self.pv_font = None
        self._cursor_local = None
        self._move_enabled = {}
        # Маска реально включённых в Options элементов (превью = как ESP:
        # выключенные в основном окне не рисуются и не перетаскиваются).
        self._enabled_mask = 0

        # Виджеты правой колонки.
        self.combos = {}
        self.move_btns = {}
        self.row_labels = {}
        self._label_cols = {}
        self.gap_slider = None
        self.gap_value_text = None
        self.offset_slider = None
        self.offset_value_text = None
        self.size_slider = None
        self.size_value_text = None
        self.always_top_cb = None
        self.status_text = None
        self._status_msg = ""
        self.corners_dl = None

        # Драг окна за ImGui-шапку (polling по физическому курсору, как
        # _poll_drag основного окна).
        self._drag_active = False
        self._drag_anchor = None
        self._drag_vp = None

        # Drag-and-drop в превью.
        self.drag_eid = None
        self.drag_grab = (0.0, 0.0)
        self.drag_pos = None
        self.drag_target = None      # (side, before_eid)
        self.hover_eid = None
        self.prev_down = False
        self._dirty = True

        self._last_pull = 0.0
        self._last_flags = 0.0
        self._last_focus = 0.0
        self._fail_count = 0
        self._flags_alive_written = False

    # --- DPG контекст/тема/шрифт ---
    def init_context(self):
        dpg.create_context()
        pos = _initial_pos(VIEW_W, VIEW_H)
        # Без OS-декора: шапку (заголовок + крестик) рисует ImGui, как у
        # основного окна NERON. Размер фиксированный (resizable=False).
        dpg.create_viewport(title=TITLE, width=VIEW_W, height=VIEW_H,
                            resizable=False, decorated=False, vsync=True,
                            max_width=VIEW_W, max_height=VIEW_H)
        dpg.setup_dearpygui()
        try:
            dpg.set_viewport_pos(pos)
        except Exception:
            pass

    def _create_theme(self):
        p = PALETTE
        with dpg.theme() as theme:
            with dpg.theme_component(dpg.mvAll):
                dpg.add_theme_color(dpg.mvThemeCol_Text, p["text"])
                dpg.add_theme_color(dpg.mvThemeCol_TextDisabled, p["text_subtle"])
                dpg.add_theme_color(dpg.mvThemeCol_WindowBg, p["bg"])
                dpg.add_theme_color(dpg.mvThemeCol_ChildBg, (0, 0, 0, 0))
                dpg.add_theme_color(dpg.mvThemeCol_PopupBg, p["panel"])
                dpg.add_theme_color(dpg.mvThemeCol_Border, p["separator"])
                dpg.add_theme_color(dpg.mvThemeCol_BorderShadow, (0, 0, 0, 0))
                dpg.add_theme_color(dpg.mvThemeCol_FrameBg, (38, 28, 62, 255))
                dpg.add_theme_color(dpg.mvThemeCol_FrameBgHovered, p["frame_hover"])
                dpg.add_theme_color(dpg.mvThemeCol_FrameBgActive, p["frame_active"])
                dpg.add_theme_color(dpg.mvThemeCol_TitleBg, (18, 12, 32, 255))
                dpg.add_theme_color(dpg.mvThemeCol_TitleBgActive, (26, 17, 46, 255))
                dpg.add_theme_color(dpg.mvThemeCol_TitleBgCollapsed, (18, 12, 32, 255))
                dpg.add_theme_color(dpg.mvThemeCol_CheckMark, p["accent"])
                dpg.add_theme_color(dpg.mvThemeCol_SliderGrab, (178, 128, 255, 255))
                dpg.add_theme_color(dpg.mvThemeCol_SliderGrabActive, (232, 84, 108, 255))
                dpg.add_theme_color(dpg.mvThemeCol_Button, p["frame"])
                dpg.add_theme_color(dpg.mvThemeCol_ButtonHovered, p["accent_soft"])
                dpg.add_theme_color(dpg.mvThemeCol_ButtonActive, p["accent"])
                dpg.add_theme_color(dpg.mvThemeCol_Header, (21, 15, 37, 200))
                dpg.add_theme_color(dpg.mvThemeCol_HeaderHovered, p["accent_soft"])
                dpg.add_theme_color(dpg.mvThemeCol_HeaderActive, p["accent"])
                dpg.add_theme_color(dpg.mvThemeCol_Separator, p["separator"])
                dpg.add_theme_style(dpg.mvStyleVar_WindowPadding, 14, 12)
                dpg.add_theme_style(dpg.mvStyleVar_FramePadding, 10, 5)
                dpg.add_theme_style(dpg.mvStyleVar_ItemSpacing, 8, 8)
                dpg.add_theme_style(dpg.mvStyleVar_WindowRounding, 0)
                dpg.add_theme_style(dpg.mvStyleVar_FrameRounding, 6)
                dpg.add_theme_style(dpg.mvStyleVar_ChildRounding, 6)
                dpg.add_theme_style(dpg.mvStyleVar_GrabRounding, 8)
                dpg.add_theme_style(dpg.mvStyleVar_GrabMinSize, 12)
                dpg.add_theme_style(dpg.mvStyleVar_WindowBorderSize, 0)
                dpg.add_theme_style(dpg.mvStyleVar_FrameBorderSize, 1)
        self.theme = theme
        try:
            dpg.bind_theme(theme)
        except Exception:
            pass

    def load_font(self, size=16):
        self.ui_font = None
        self.pv_fonts = {}
        try:
            base_dir = os.path.dirname(os.path.abspath(__file__))
            repo_dir = os.path.abspath(os.path.join(base_dir, ".."))
            candidates = fontpaths.font_candidates(
                font_filename="inter-semibold.ttf",
                anchors=[base_dir, repo_dir])
        except Exception:
            candidates = []
        try:
            with dpg.font_registry():
                for cand in candidates:
                    try:
                        if not os.path.exists(cand):
                            continue
                        if not _font_has_cyrillic(cand):
                            logutil.debug(f"[esp_editor] font без кириллицы: {cand}")
                            continue
                        self.ui_font = dpg.add_font(cand, size)
                        # Шрифты превью под масштаб «Размеры» (0.7..1.6 => кегль 8..19): каждый draw_text получает свой
                        # размер.
                        for _px in range(8, 21):
                            try:
                                self.pv_fonts[_px] = dpg.add_font(cand, _px)
                            except Exception:
                                pass
                        self.pv_font = self.pv_fonts.get(13)
                        break
                    except Exception as e:
                        logutil.debug(f"[esp_editor] font load failed {cand}: {e}")
        except Exception as e:
            logutil.debug(f"[esp_editor] font registry error: {e}")
            self.ui_font = None
        if self.ui_font:
            try:
                dpg.bind_font(self.ui_font)
            except Exception as e:
                logutil.debug(f"[esp_editor] bind_font: {e}")

    # --- UI ---
    def _build_textures(self):
        # ВАЖНО: DPG ждёт НОРМАЛИЗОВАННЫЕ float 0..1, а не байты 0..255.
        with dpg.texture_registry(show=False):
            self.tex_bg = dpg.generate_uuid()
            dpg.add_static_texture(
                PV_W, PV_H, _tex_floats(_preview_bg_texture()),
                tag=self.tex_bg)
        try:
            with dpg.texture_registry(show=False):
                self.tex_char = dpg.generate_uuid()
                dpg.add_static_texture(
                    CHAR_W, CHAR_H, _tex_floats(_character_texture()),
                    tag=self.tex_char)
        except Exception as e:
            logutil.debug(f"[esp_editor] char texture: {e}")
            self.tex_char = None
        wt = _weapon_texture()
        if wt is not None:
            data, w, h = wt
            self._weapon_wh = (int(w), int(h))
            try:
                with dpg.texture_registry(show=False):
                    self.tex_weapon = dpg.generate_uuid()
                    dpg.add_static_texture(w, h, _tex_floats(data),
                                           tag=self.tex_weapon)
            except Exception as e:
                logutil.debug(f"[esp_editor] weapon texture add: {e}")
                self.tex_weapon = None
        bt = _weapon_texture(DEMO_ICONS.get("bomb", "c4"))
        if bt is not None:
            data, w, h = bt
            self._bomb_wh = (int(w), int(h))
            try:
                with dpg.texture_registry(show=False):
                    self.tex_bomb = dpg.generate_uuid()
                    dpg.add_static_texture(w, h, _tex_floats(data),
                                           tag=self.tex_bomb)
            except Exception as e:
                logutil.debug(f"[esp_editor] bomb texture add: {e}")
                self.tex_bomb = None

    def _build_rows_table(self):
        with dpg.table(header_row=False, no_saved_settings=True,
                       borders_innerH=False, borders_outerH=False,
                       borders_innerV=False, borders_outerV=False,
                       pad_outerX=False) as tbl:
            dpg.add_table_column(init_width_or_weight=136)
            dpg.add_table_column(init_width_or_weight=106)
            dpg.add_table_column(init_width_or_weight=34)
            dpg.add_table_column(init_width_or_weight=34)
            # Только рабочие элементы: редактор - чисто про положение.
            for eid in WORKING:
                meta = esp_layout.ELEMENTS[eid]
                with dpg.table_row(parent=tbl):
                    lab = dpg.add_text(
                        meta["label"],
                        color=(PALETTE["text"]
                               if (self._enabled_mask & esp_layout.BIT[eid])
                               else PALETTE["text_subtle"]))
                    self.row_labels[eid] = lab
                    combo = dpg.add_combo(
                        items=[esp_layout.SIDE_LABELS[s]
                               for s in esp_layout.SIDES],
                        default_value=esp_layout.SIDE_LABELS[
                            self.layout[eid][0]],
                        width=102, callback=self._on_side, user_data=eid)
                    self.combos[eid] = combo
                    up = dpg.add_button(
                        label="↑", width=30, callback=self._on_move,
                        user_data=(eid, -1))
                    down = dpg.add_button(
                        label="↓", width=30, callback=self._on_move,
                        user_data=(eid, 1))
                    self.move_btns[(eid, -1)] = up
                    self.move_btns[(eid, 1)] = down

    CORNER_INSET = 3
    # Шапка ImGui (титлбар ~26px: 16px шрифт + 2*5 FramePadding); тащим
    # окно только за неё и мимо крестика справа сверху - как основное окно.
    DRAG_TOP_PX = 32.0
    DRAG_EXCLUDE_RIGHT = 48.0

    def _build_corners(self):
        """Красные Г-скобки в зазоре вокруг окна (как у основного NERON)."""
        if self.corners_dl is None:
            return
        W, H = VIEW_W, VIEW_H
        col = PALETTE["red_border"]
        faint = (236, 64, 88, 90)
        L = 26
        gap = 5
        for (x, y, dx, dy) in ((1, 1, 1, 1),
                               (W - 2, 1, -1, 1),
                               (1, H - 2, 1, -1),
                               (W - 2, H - 2, -1, -1)):
            dpg.draw_line((x, y), (x + dx * L, y), color=col, thickness=3.0,
                          parent=self.corners_dl)
            dpg.draw_line((x, y), (x, y + dy * L), color=col, thickness=3.0,
                          parent=self.corners_dl)
            dpg.draw_line((x + dx * gap, y + dy * gap),
                          (x + dx * (L + gap), y + dy * gap),
                          color=faint, thickness=1.0,
                          parent=self.corners_dl)
            dpg.draw_line((x + dx * gap, y + dy * gap),
                          (x + dx * gap, y + dy * (L + gap)),
                          color=faint, thickness=1.0,
                          parent=self.corners_dl)

    def _build_ui(self):
        self._build_textures()
        p = PALETTE
        with dpg.viewport_drawlist(front=True) as cdl:
            self.corners_dl = cdl
        self._build_corners()
        # Обычное (не primary) окно: primary DPG принудительно лишает титлбара. Шапка ImGui с заголовком и
        # крестиком закрытия (on_close) как у основного окна NERON.
        with dpg.window(
                tag=ROOT_TAG,
                label=RU_TITLE,
                pos=(self.CORNER_INSET, self.CORNER_INSET),
                width=VIEW_W - 2 * self.CORNER_INSET,
                height=VIEW_H - 2 * self.CORNER_INSET,
                no_title_bar=False,
                no_collapse=True,
                no_move=True,
                no_resize=True,
                no_close=False,
                no_scrollbar=True,
                no_scroll_with_mouse=True,
                on_close=self._on_close) as root:
            self.root = root
            with dpg.group(horizontal=True, horizontal_spacing=14):
                with dpg.group():
                    self.dl = dpg.add_drawlist(width=PV_W, height=PV_H)
                    # Динамический узел (слоты, ghost) создаётся в _draw_preview ПОСЛЕ статики: DPG рисует детей
                    # drawlist в порядке создания, и узел, созданный раньше фоновой картинки, оказывался под…
                    self.dl_dyn = None
                    if self.pv_font:
                        try:
                            dpg.bind_item_font(self.dl, self.pv_font)
                        except Exception:
                            pass
                    dpg.add_spacer(height=6)
                    self.status_text = dpg.add_text(
                        self._idle_hint(), color=p["text_subtle"], wrap=PV_W)
                with dpg.group():
                    self._build_rows_table()
                    dpg.add_spacer(height=6)
                    dpg.add_separator()
                    dpg.add_spacer(height=6)
                    with dpg.group(horizontal=True, horizontal_spacing=10):
                        self.gap_slider = dpg.add_slider_int(
                            label="Зазор (px)",
                            default_value=int(self.gap),
                            min_value=esp_layout.GAP_MIN,
                            max_value=esp_layout.GAP_MAX,
                            width=190, callback=self._on_gap)
                        self.gap_value_text = dpg.add_text(
                            f"{int(self.gap)} px", color=p["text"])
                    with dpg.group(horizontal=True, horizontal_spacing=10):
                        self.offset_slider = dpg.add_slider_int(
                            label="Отступ (px)",
                            default_value=int(self.offset),
                            min_value=esp_layout.OFFSET_MIN,
                            max_value=esp_layout.OFFSET_MAX,
                            width=190, callback=self._on_offset)
                        self.offset_value_text = dpg.add_text(
                            f"{int(self.offset)} px", color=p["text"])
                    with dpg.group(horizontal=True, horizontal_spacing=10):
                        self.size_slider = dpg.add_slider_float(
                            label="Размеры",
                            default_value=float(self.size),
                            min_value=esp_layout.SIZE_MIN,
                            max_value=esp_layout.SIZE_MAX,
                            format="%.2f",
                            width=190, callback=self._on_size)
                        self.size_value_text = dpg.add_text(
                            f"{self.size:.2f}", color=p["text"])
                    dpg.add_spacer(height=6)
                    self.always_top_cb = dpg.add_checkbox(
                        label="Поверх всех окон", default_value=True,
                        callback=self._on_always_top)


    # --- состояние / SharedOptions ---
    def _snapshot(self):
        try:
            return dict(self.config.items())
        except Exception as e:
            logutil.debug(f"[esp_editor] snapshot: {e}")
            return None

    def _save(self, kv):
        try:
            self.config.update(kv)
        except Exception:
            for k, v in kv.items():
                try:
                    self.config[k] = v
                except Exception as e:
                    logutil.debug(f"[esp_editor] save {k}: {e}")

    def _flush(self):
        fn = getattr(self.config, "_flush", None)
        if fn is not None:
            try:
                fn()
            except Exception:
                pass

    def _pull_state(self, initial=False):
        """Подтянуть Options (после старта и ~10 Гц): внешние изменения
        (основное окно, профиль) и собственные записи. Раскладку во время
        перетаскивания снапшотом не затираем."""
        snap = self._snapshot()
        if snap is None:
            self._fail_count += 1
            return False
        self._fail_count = 0
        changed = bool(initial)
        new_mask = self._enabled_mask_for(snap)
        if new_mask != self._enabled_mask:
            self._enabled_mask = new_mask
            changed = True
        new_layout = esp_layout.parse_layout(snap.get("ESP_Layout", ""))
        if self.drag_eid is None and new_layout != self.layout:
            self.layout = new_layout
            self._layout_json = esp_layout.serialize_layout(new_layout)
            changed = True
        new_gap = _clamp_gap(snap.get("ESP_LayoutGap",
                                      esp_layout.DEFAULT_GAP))
        if new_gap != self.gap:
            self.gap = new_gap
            changed = True
        new_offset = _clamp_offset(snap.get("ESP_LayoutOffset",
                                            esp_layout.DEFAULT_OFFSET))
        if new_offset != self.offset:
            self.offset = new_offset
            changed = True
        new_size = _clamp_size(snap.get("ESP_LayoutSize",
                                        esp_layout.DEFAULT_SIZE))
        if new_size != self.size:
            self.size = new_size
            changed = True
        try:
            bscale = float(snap.get("ESP_HealthBarThicknessScale", 1.0) or 1.0)
        except (TypeError, ValueError):
            bscale = 1.0
        if bscale != bscale:      # NaN (как clamp_size): иначе bar_thickness -> NaN
            bscale = 1.0
        if bscale != self.bar_scale:
            self.bar_scale = bscale
            changed = True
        new_sa = bool(snap.get("ESP_ArmorSyncBar", True))
        if new_sa != self.sync_armor:
            self.sync_armor = new_sa
            changed = True
        new_sm = bool(snap.get("ESP_AmmoSyncBar", True))
        if new_sm != self.sync_ammo:
            self.sync_ammo = new_sm
            changed = True
        if changed:
            self._dirty = True
        return changed

    def _set_layout(self, new_layout):
        """Применить раскладку (drag/комбо/стрелки/сброс) и сразу записать
        её в SharedOptions - ESP и основное окно видят изменение живьём."""
        new_layout = esp_layout.normalize(new_layout)
        if new_layout == self.layout:
            return False
        self.layout = new_layout
        self._layout_json = esp_layout.serialize_layout(new_layout)
        self._save({"ESP_Layout": self._layout_json})
        self._dirty = True
        return True

    def _mask(self, without=None):
        # Превью показывает ТОЛЬКО включённые в основном окне элементы (как реальный ESP); выключенные в
        # превью не рисуются.
        bit = esp_layout.BIT.get(without)
        if bit:
            return self._enabled_mask & ~bit
        return self._enabled_mask

    def _enabled_mask_for(self, snap):
        """Маска элементов, включённых в Options (индивидуальные ключи из
        реестра esp_layout: EnableESP*). Мастер-выключатель EnableESP не
        учитывается: он гасит ESP целиком, но не отдельные элементы, и
        редактор при выключенном ESP не должен оставаться пустым."""
        mask = 0
        for eid in WORKING:
            key = (esp_layout.ELEMENTS.get(eid) or {}).get("key")
            if not key:
                continue
            try:
                if bool(snap.get(key, False)):
                    mask |= esp_layout.BIT[eid]
            except Exception:
                pass
        return mask

    def _idle_hint(self):
        if not self._enabled_mask:
            return ("В основном окне не включено ни одного элемента ESP — "
                    "включите нужные галочки на вкладке ESP.")
        return HINT_IDLE

    # --- синхронизация виджетов ---
    def _sync_widgets(self):
        for eid, lab in self.row_labels.items():
            col = (PALETTE["text"]
                   if (self._enabled_mask & esp_layout.BIT[eid])
                   else PALETTE["text_subtle"])
            if self._label_cols.get(eid) != col:
                try:
                    dpg.configure_item(lab, color=col)
                    self._label_cols[eid] = col
                except Exception:
                    pass
        for eid, combo in self.combos.items():
            label = esp_layout.SIDE_LABELS[self.layout[eid][0]]
            try:
                if dpg.get_value(combo) != label:
                    dpg.set_value(combo, label)
            except Exception:
                pass
        # Кнопки ↑/↓ активны, только когда есть куда двигать. HP-бар
        # всегда первый на стороне - его стрелки всегда выключены.
        for side in esp_layout.SIDES:
            ids = [e for e in WORKING
                   if self.layout[e][0] == side]
            ids.sort(key=lambda e: (0 if self._is_bar(e) else 1,
                                    self.layout[e][1]))
            for i, e in enumerate(ids):
                # Полосы сортируются только между собой (всегда первые у
                # бокса), тексты/иконки - между собой.
                grp = [x for x in ids if self._is_bar(x) == self._is_bar(e)]
                j = grp.index(e)
                opts = ((-1, j > 0), (1, j < len(grp) - 1))
                for delta, ok in opts:
                    btn = self.move_btns.get((e, delta))
                    if btn is None:
                        continue
                    if self._move_enabled.get((e, delta)) != ok:
                        try:
                            dpg.configure_item(btn, enabled=ok)
                            self._move_enabled[(e, delta)] = ok
                        except Exception:
                            pass
        if self.gap_slider is not None:
            try:
                if int(dpg.get_value(self.gap_slider)) != int(self.gap):
                    dpg.set_value(self.gap_slider, int(self.gap))
            except Exception:
                pass
        if self.gap_value_text is not None:
            txt = f"{int(self.gap)} px"
            try:
                if dpg.get_value(self.gap_value_text) != txt:
                    dpg.set_value(self.gap_value_text, txt)
            except Exception:
                pass
        if self.offset_slider is not None:
            try:
                if int(dpg.get_value(self.offset_slider)) != int(self.offset):
                    dpg.set_value(self.offset_slider, int(self.offset))
            except Exception:
                pass
        if self.offset_value_text is not None:
            txt = f"{int(self.offset)} px"
            try:
                if dpg.get_value(self.offset_value_text) != txt:
                    dpg.set_value(self.offset_value_text, txt)
            except Exception:
                pass
        if self.size_slider is not None:
            try:
                if abs(float(dpg.get_value(self.size_slider))
                       - float(self.size)) > 1e-6:
                    dpg.set_value(self.size_slider, float(self.size))
            except Exception:
                pass
        if self.size_value_text is not None:
            txt = f"{self.size:.2f}"
            try:
                if dpg.get_value(self.size_value_text) != txt:
                    dpg.set_value(self.size_value_text, txt)
            except Exception:
                pass

    def _set_status(self, text):
        if text == self._status_msg:
            return
        self._status_msg = text
        if self.status_text is not None:
            try:
                dpg.set_value(self.status_text, text)
            except Exception:
                pass

    # --- колбэки панели ---
    def _on_side(self, sender, app_data, user_data):
        eid = user_data
        side = None
        if isinstance(app_data, str):
            side = _side_from_label(app_data)
        elif isinstance(app_data, int) and 0 <= app_data < len(
                esp_layout.SIDES):
            side = esp_layout.SIDES[app_data]
        if not side:
            self._sync_widgets()
            return
        if self.layout[eid][0] != side:
            self._set_layout(esp_layout.set_side(self.layout, eid, side))
        self._sync_widgets()

    def _on_move(self, sender, app_data, user_data):
        try:
            eid, delta = user_data
        except Exception:
            return
        self._set_layout(esp_layout.move(self.layout, eid, int(delta)))
        self._sync_widgets()

    def _on_gap(self, sender, app_data):
        v = _clamp_gap(app_data)
        if v != self.gap:
            self.gap = v
            self._save({"ESP_LayoutGap": v})
            self._dirty = True
        if self.gap_value_text is not None:
            try:
                dpg.set_value(self.gap_value_text, f"{v} px")
            except Exception:
                pass

    def _on_offset(self, sender, app_data):
        v = _clamp_offset(app_data)
        if v != self.offset:
            self.offset = v
            self._save({"ESP_LayoutOffset": v})
            self._dirty = True
        if self.offset_value_text is not None:
            try:
                dpg.set_value(self.offset_value_text, f"{v} px")
            except Exception:
                pass

    def _on_size(self, sender, app_data):
        v = _clamp_size(app_data)
        if abs(v - self.size) > 1e-9:
            self.size = v
            self._save({"ESP_LayoutSize": v})
            self._dirty = True
        if self.size_value_text is not None:
            try:
                dpg.set_value(self.size_value_text, f"{v:.2f}")
            except Exception:
                pass

    def _on_always_top(self, sender, app_data):
        try:
            dpg.set_viewport_always_top(bool(app_data))
        except Exception:
            pass

    def _on_close(self, sender=None, app_data=None, user_data=None):
        self._flush()
        try:
            dpg.stop_dearpygui()
        except Exception:
            pass


    # --- геометрия превью ---
    def _is_bar(self, eid):
        meta = esp_layout.ELEMENTS.get(eid)
        return bool(meta) and meta.get("kind") == "bar"

    def _base_size(self, eid):
        meta = esp_layout.ELEMENTS.get(eid) or {}
        kind = meta.get("kind")
        if kind == "bar":
            return None        # размер полосы зависит от стороны (_sizes_for)
        if kind == "icon":
            # Как в ESP: слот масштабируется «Размерами» от ICON_W x ICON_H,
            # силуэт вписывается и центрируется в нём (_draw_slot).
            return esp_layout.icon_size(self.size)
        text = DEMO_TEXT.get(eid, ("", None))[0]
        fs = esp_layout.font_px(self.size)
        return (float(esp_layout.text_width(text, fs)),
                float(esp_layout.text_row_h(fs)))

    def _sizes_for(self, plan):
        sizes = {}
        for eid in WORKING:
            if self._is_bar(eid):
                bside = plan.side.get(eid) or self.layout[eid][0]
                bw = esp_layout.bar_thickness(BOX_H, self.bar_scale)
                sizes[eid] = esp_layout.bar_size(bside, BOX_W, BOX_H, bw)
            else:
                sz = self._base_size(eid)
                if sz is not None:
                    sizes[eid] = sz
        return sizes

    def _ghost_size(self, eid):
        if self._is_bar(eid):
            side = self.drag_target[0] if self.drag_target else \
                self.layout[eid][0]
            bw = esp_layout.bar_thickness(BOX_H, self.bar_scale)
            return esp_layout.bar_size(side, BOX_W, BOX_H, bw)
        return self._base_size(eid) or (12.0, 14.0)

    # --- отрисовка превью ---
    def _dyn_parent(self):
        return self.dl_dyn if self.dl_dyn is not None else self.dl

    def _pv_font_for(self, size_px):
        fonts = getattr(self, "pv_fonts", None) or {}
        if not fonts:
            return None
        try:
            px = int(round(size_px))
        except Exception:
            px = 13
        best = min(fonts, key=lambda k: abs(k - px))
        return fonts.get(best)

    def _draw_text(self, text, x, y, color, shadow=True, size=None):
        par = self._dyn_parent()
        if size is None:
            size = esp_layout.font_px(self.size)
        try:
            px = int(round(float(size)))
        except Exception:
            px = esp_layout.TEXT_SIZE
        # mvDrawText::draw -> drawlist->AddText(fontptr, (float)_size, ...): кегль задаётся параметром
        # size у draw_text (по умолчанию DPG ставит 10.0 и текст не масштабируется).
        px = max(8, min(20, px))
        font = self._pv_font_for(px)

        def _add(ox, oy, col):
            item = dpg.draw_text([ox, oy], text, color=col,
                                 size=float(px), parent=par)
            if font is not None:
                try:
                    dpg.bind_item_font(item, font)
                except Exception:
                    pass
            return item

        if shadow:
            _add(x + 1.0, y + 1.0, (0, 0, 0, 170))
        _add(x, y, (color[0], color[1], color[2], 255))

    def _draw_box_corners(self, bx, by, bw, bh):
        L = 24.0
        T = 2.5
        col = (226, 64, 90, 255)
        x1, y1 = bx, by
        x2, y2 = bx + bw, by + bh
        segs = (
            ((x1, y1), (x1 + L, y1)), ((x1, y1), (x1, y1 + L)),
            ((x2, y1), (x2 - L, y1)), ((x2, y1), (x2, y1 + L)),
            ((x1, y2), (x1 + L, y2)), ((x1, y2), (x1, y2 - L)),
            ((x2, y2), (x2 - L, y2)), ((x2, y2), (x2, y2 - L)),
        )
        for a, b in segs:
            dpg.draw_line([a[0], a[1]], [b[0], b[1]], color=col,
                          thickness=T, parent=self.dl)

    def _draw_bar(self, x, y, w, h, vertical, ghost=False, eid="health_bar"):
        a = 190 if ghost else 255

        def c(rgb):
            return (rgb[0], rgb[1], rgb[2], a)

        par = self._dyn_parent()
        dpg.draw_rectangle([x - 1, y - 1], [x + w + 1, y + h + 1],
                           color=c((58, 70, 82)), fill=c((58, 70, 82)),
                           parent=par)
        dpg.draw_rectangle([x, y], [x + w, y + h],
                           color=c((17, 20, 24)), fill=c((17, 20, 24)),
                           parent=par)
        val, mx, fillc = DEMO_BAR.get(eid, DEMO_BAR_DEFAULT)
        frac = max(0.0, min(1.0, float(val) / float(mx or 1)))
        # Цвета полос брони/патронов - как в ESP: обычный цвет или градиент
        # по заполнению при включённой синхронизации (functions/esp_palette.py).
        if eid == "armor_bar":
            fillc = esp_palette.armor_color(frac, self.sync_armor)
        elif eid == "ammo_bar":
            fillc = esp_palette.ammo_color(frac, self.sync_ammo)
        # Цифры на полосах не рисуются (v3.0): только фон/рамка/заполнение.
        if vertical:
            fh = h * frac
            if fh > 0:
                dpg.draw_rectangle([x, y + h - fh], [x + w, y + h],
                                   color=c(fillc), fill=c(fillc),
                                   parent=par)
        else:
            fw = w * frac
            if fw > 0:
                dpg.draw_rectangle([x, y], [x + fw, y + h],
                                   color=c(fillc), fill=c(fillc),
                                   parent=par)

    def _draw_icon(self, tex, wh, x, y, w, h, fallback):
        if tex is not None and wh:
            iw, ih = wh
            if iw > 0 and ih > 0:
                sc = float(h) / float(ih)
                if iw * sc > float(w):
                    sc = float(w) / float(iw)
                dw, dh = iw * sc, ih * sc
                dx = x + (w - dw) * 0.5
                dy = y + (h - dh) * 0.5
                dpg.draw_image(tex, [dx, dy], [dx + dw, dy + dh],
                               parent=self._dyn_parent())
                return
        self._draw_text(fallback, x, y, (217, 201, 255))

    def _draw_scope_icon(self, x, y, w, h):
        """Превью иконки «в прицеле»: круг с перекрестием (как в ESP)."""
        par = self._dyn_parent()
        col = (232, 241, 255, 235)
        cx = x + w * 0.5
        cy = y + h * 0.5
        r = min(w, h) * 0.5 - 0.8
        if r <= 1.0:
            return
        try:
            dpg.draw_circle([cx, cy], r, color=col, thickness=1.5,
                            parent=par)
            dpg.draw_line([cx - r, cy], [cx + r, cy], color=col,
                          thickness=1.5, parent=par)
            dpg.draw_line([cx, cy - r], [cx, cy + r], color=col,
                          thickness=1.5, parent=par)
        except Exception:
            self._draw_text("O", x, y, (232, 241, 255))

    def _draw_slot(self, eid, x, y, w, h, side=None, ghost=False):
        meta = esp_layout.ELEMENTS.get(eid) or {}
        kind = meta.get("kind")
        if kind == "bar":
            side = side or self.layout[eid][0]
            self._draw_bar(x, y, w, h, vertical=(side in ("left", "right")),
                           ghost=ghost, eid=eid)
        elif kind == "icon":
            if eid == "weapon":
                self._draw_icon(self.tex_weapon, self._weapon_wh, x, y, w, h,
                                "AK-47")
            elif eid == "bomb":
                self._draw_icon(self.tex_bomb, self._bomb_wh, x, y, w, h,
                                "C4")
            elif eid == "scoped":
                self._draw_scope_icon(x, y, w, h)
            else:
                self._draw_text(eid, x, y, (217, 201, 255))
        else:
            text, col = DEMO_TEXT.get(eid, ("", (245, 242, 252)))
            if text:
                self._draw_text(text, x, y, col)

    def _draw_preview(self):
        if self.dl is None:
            return
        bx, by = _box_origin()
        # Фон, боец со скелетом и углы бокса статичны - создаём один раз; при drag-перетаскивании
        # пересоздаются только слоты/ghost.
        if not self._static_built:
            self._static_built = True
            if self.tex_bg is not None:
                dpg.draw_image(self.tex_bg, [0.0, 0.0],
                               [float(PV_W), float(PV_H)], parent=self.dl)
            if self.tex_char is not None:
                cx = bx + (BOX_W - CHAR_W) * 0.5
                cy = by + (BOX_H - CHAR_H) * 0.5
                dpg.draw_image(self.tex_char, [cx, cy],
                               [cx + CHAR_W, cy + CHAR_H], parent=self.dl)
            self._draw_box_corners(bx, by, BOX_W, BOX_H)
            if self.dl_dyn is not None:
                try:
                    dpg.delete_item(self.dl_dyn)
                except Exception:
                    pass
            self.dl_dyn = dpg.add_draw_node(parent=self.dl)
        if self.dl_dyn is not None:
            try:
                dpg.delete_item(self.dl_dyn, children_only=True)
            except Exception as e:
                logutil.debug(f"[esp_editor] clear dyn: {e}")
        par = self._dyn_parent()

        drag = self.drag_eid
        mask = self._mask(without=drag)
        plan = esp_layout.get_plan(self._layout_json, mask)
        sizes = self._sizes_for(plan)
        pos = esp_layout.resolve_positions(bx, by, BOX_W, BOX_H, plan, sizes,
                                           self.gap, self.offset)
        self._slots = dict(pos)
        self._sizes = sizes
        for eid in plan.active:
            r = pos.get(eid)
            if r is None:
                continue
            self._draw_slot(eid, r[0], r[1], r[2], r[3], side=plan.side.get(eid))

        if drag is not None and self.drag_pos is not None:
            gw, gh = self._ghost_size(drag)
            gx = self.drag_pos[0] - self.drag_grab[0]
            gy = self.drag_pos[1] - self.drag_grab[1]
            gx = max(2.0, min(PV_W - gw - 2.0, gx))
            gy = max(2.0, min(PV_H - gh - 2.0, gy))
            dpg.draw_rectangle([gx - 3, gy - 3], [gx + gw + 3, gy + gh + 3],
                               color=(150, 92, 255, 230),
                               fill=(150, 92, 255, 38), thickness=1.5,
                               parent=par)
            side = self.drag_target[0] if self.drag_target else None
            self._draw_slot(drag, gx, gy, gw, gh, side=side, ghost=True)
        elif self.hover_eid is None:
            # пустая подсказка или «включите галочки», если маска пуста
            self._set_status(self._idle_hint())

    # --- мышь / drag-and-drop ---
    def _hit_test(self, mx, my):
        best = None
        best_key = None
        for eid, r in self._slots.items():
            pad = 7.0 if self._is_bar(eid) else 3.0
            x, y, w, h = r
            if not (x - pad <= mx <= x + w + pad
                    and y - pad <= my <= y + h + pad):
                continue
            dx = mx - (x + w * 0.5)
            dy = my - (y + h * 0.5)
            key = (dx * dx + dy * dy, (w + 2 * pad) * (h + 2 * pad))
            if best_key is None or key < best_key:
                best_key = key
                best = eid
        return best

    def _cursor_in_dl(self, hwnd):
        try:
            cx, cy = win32api.GetCursorPos()
            p = wintypes.POINT(0, 0)
            if not _user32.ClientToScreen(hwnd, ctypes.byref(p)):
                return None
            rmin = dpg.get_item_rect_min(self.dl)
            return (float(cx - p.x - rmin[0]), float(cy - p.y - rmin[1]))
        except Exception:
            return None

    def _drag_geometry(self, mx, my):
        eid = self.drag_eid
        bx, by = _box_origin()
        mask = self._mask(without=eid)
        plan = esp_layout.get_plan(self._layout_json, mask)
        sizes = self._sizes_for(plan)
        pos = esp_layout.resolve_positions(bx, by, BOX_W, BOX_H, plan, sizes,
                                           self.gap, self.offset)
        side = esp_layout.side_for_point(mx, my, bx, by, BOX_W, BOX_H)
        drag_is_bar = self._is_bar(eid)
        # Полосы (HP/броня/патроны) упорядочиваются ТОЛЬКО между собой и всегда стоят первыми вплотную к
        # боксу (стопкой наружу); тексты и иконки - между собой, за полосами.
        order_ids = [e for e in plan.order[side]
                     if self._is_bar(e) == drag_is_bar]
        visible = [e for e in order_ids if pos.get(e) is not None]
        k = 0
        for other in visible:
            rr = pos[other]
            if rr[1] + rr[3] * 0.5 < my:
                k += 1
        before = visible[k] if 0 <= k < len(visible) else None
        return side, before, k

    def _update_drag(self, mx, my):
        eid = self.drag_eid
        if eid is None:
            return
        side, before, k = self._drag_geometry(mx, my)
        self.drag_target = (side, before)
        new = esp_layout.place_before(self.layout, eid, side, before)
        if new != self.layout:
            self._set_layout(new)
        label = esp_layout.ELEMENTS[eid]["label"]
        self._set_status(
            f"Перенос: {label} → {esp_layout.SIDE_LABELS[side]} "
            f"(место {k + 1})")

    def _poll_mouse(self):
        hwnd = self._hwnd
        if not hwnd or not _user32.IsWindow(hwnd):
            hwnd = _find_window(TITLE)
            self._hwnd = hwnd
        if not hwnd:
            self.prev_down = False
            return
        try:
            down = bool(win32api.GetAsyncKeyState(0x01) & 0x8000)
        except Exception:
            down = False
        local = self._cursor_in_dl(hwnd)
        fg = (_user32.GetForegroundWindow() == hwnd)

        if down and not self.prev_down and fg and local is not None:
            if 0.0 <= local[0] <= PV_W and 0.0 <= local[1] <= PV_H:
                eid = self._hit_test(local[0], local[1])
                r = self._slots.get(eid) if eid is not None else None
                if eid is not None and r is not None:
                    self.drag_eid = eid
                    self.drag_grab = (local[0] - r[0], local[1] - r[1])
                    self.drag_pos = local
                    self.drag_target = None
                    self.hover_eid = None
                    self._update_drag(local[0], local[1])
                    self._dirty = True

        if self.drag_eid is not None and down and local is not None:
            self._cursor_local = local
            self.drag_pos = local
            self._update_drag(local[0], local[1])
            self._dirty = True

        if self.drag_eid is not None and not down:
            self.drag_eid = None
            self.drag_target = None
            self.drag_pos = None
            self._flush()
            self._set_status(self._idle_hint())
            self._dirty = True

        if self.drag_eid is None and not down:
            hover = None
            if fg and local is not None and \
                    0.0 <= local[0] <= PV_W and 0.0 <= local[1] <= PV_H:
                hover = self._hit_test(local[0], local[1])
            if hover != self.hover_eid:
                self.hover_eid = hover
                if hover is None:
                    self._set_status(self._idle_hint())
                else:
                    meta = esp_layout.ELEMENTS[hover]
                    side = self.layout[hover][0]
                    self._set_status(
                        f"{meta['label']}: "
                        f"{esp_layout.SIDE_LABELS[side]}. Тяните мышью в "
                        "превью, чтобы перенести.")
        self.prev_down = down

    # --- флаги / цикл ---
    def _poll_window_drag(self):
        """Перетаскивание окна за ImGui-шапку (как _poll_drag основного
        окна): polling по физическому курсору (GetCursorPos) + GetWindowRect
        + set_viewport_pos. ImGui drag-обработчик не годится - дельта
        считается относительно окна и окно дёргается на месте."""
        try:
            down = bool(win32api.GetKeyState(0x01) & 0x8000)
        except Exception:
            down = False
        if not down:
            self._drag_active = False
            return
        hwnd = self._hwnd
        if not hwnd or not _user32.IsWindow(hwnd):
            hwnd = _find_window(TITLE)
            self._hwnd = hwnd
        if not hwnd:
            self._drag_active = False
            return
        try:
            if not _user32.IsWindowVisible(hwnd):
                self._drag_active = False
                return
            # Тащим только окно в фокусе (не чужое под тем же курсором).
            if _user32.GetForegroundWindow() != hwnd:
                self._drag_active = False
                return
        except Exception:
            pass
        if not self._drag_active:
            r = wintypes.RECT()
            if not _user32.GetWindowRect(hwnd, ctypes.byref(r)):
                return
            try:
                cx, cy = win32api.GetCursorPos()
            except Exception:
                return
            rx = cx - r.left
            ry = cy - r.top
            w = r.right - r.left
            # Только верхняя полоса шапки, внутри окна, мимо крестика.
            if ry < 0 or ry > self.DRAG_TOP_PX:
                return
            if rx < 0 or rx >= w - self.DRAG_EXCLUDE_RIGHT:
                return
            self._drag_anchor = (cx, cy)
            self._drag_vp = (r.left, r.top)
            self._drag_active = True
            return
        try:
            cx, cy = win32api.GetCursorPos()
            ax, ay = self._drag_anchor
            vx, vy = self._drag_vp
            dpg.set_viewport_pos([vx + (cx - ax), vy + (cy - ay)])
        except Exception:
            pass

    def _poll_flags(self):
        if self.flags is None:
            return
        now = time.time()
        if now - self._last_flags < 0.15:
            return
        self._last_flags = now
        try:
            focus = float(self.flags.get("esp_editor_focus", 0) or 0)
        except Exception:
            focus = 0.0
        if focus > self._last_focus:
            self._last_focus = focus
            hwnd = self._hwnd if (self._hwnd and _user32.IsWindow(self._hwnd)) \
                else _find_window(TITLE)
            if hwnd:
                self._hwnd = hwnd
                try:
                    _user32.ShowWindow(hwnd, 9)
                    _user32.BringWindowToTop(hwnd)
                    _user32.SetForegroundWindow(hwnd)
                except Exception:
                    pass

    def tick(self):
        now = time.time()
        if now - self._last_pull >= 0.1:
            self._last_pull = now
            self._pull_state()
            if self._fail_count > 30:
                try:
                    dpg.stop_dearpygui()
                except Exception:
                    pass
                return
            self._sync_widgets()
        self._poll_window_drag()
        self._poll_flags()
        self._poll_mouse()
        if self._dirty:
            self._dirty = False
            self._draw_preview()


def _box_origin():
    return ((PV_W - BOX_W) * 0.5, (PV_H - BOX_H) * 0.5)


def _find_window(title):
    try:
        hwnd = _user32.FindWindowW(None, title) or None
        if hwnd:
            return hwnd
        if title == TITLE:
            return _user32.FindWindowW(None, RU_TITLE) or None
        return None
    except Exception:
        return None


def run_esp_layout_editor(Options=None, Flags=None):
    """Точка входа процесса редактора (spawn из main.py)."""
    editor = None
    try:
        editor = EspLayoutEditor(Options, Flags)
        editor.init_context()
        editor._create_theme()
        editor.load_font(16)
        editor._pull_state(initial=True)
        editor._build_ui()
        editor._sync_widgets()
        editor._draw_preview()
        dpg.show_viewport()
        try:
            dpg.set_viewport_always_top(True)
        except Exception:
            pass
        editor._hwnd = _find_window(TITLE)
        # Окно редактора убрать из панели задач и Alt+Tab (tool-окно, как основной GUI): только после
        # show_viewport - до показа HWND ещё нет. hard=True: убрать уже созданную кнопку, затем…
        try:
            from functions import taskbar as _tb
            _tb.hide_from_taskbar(TITLE, hard=True)
            try:
                dpg.set_viewport_always_top(True)
            except Exception:
                pass

            def _tb_worker():
                for _ in range(10):
                    try:
                        _tb.hide_from_taskbar(TITLE, hard=False)
                    except Exception:
                        pass
                    time.sleep(1.0)
            import threading as _threading
            _threading.Thread(target=_tb_worker, daemon=True).start()
        except Exception as e:
            logutil.debug(f"[esp_editor] taskbar: {e}")
        # _last_focus = 0.0 (из __init__): первый esp_editor_focus от main (ставится сразу после spawn)
        # должен примениться - окно получает фокус только через него.
        if Flags is not None:
            try:
                Flags["esp_editor_alive"] = 1
            except Exception:
                pass
        while dpg.is_dearpygui_running():
            try:
                editor.tick()
            except Exception as e:
                logutil.debug(f"[esp_editor] tick: {e}")
            dpg.render_dearpygui_frame()
    except Exception as e:
        logutil.debug(f"[esp_editor] fatal: {e}")
    finally:
        try:
            if editor is not None:
                editor._flush()
        except Exception:
            pass
        try:
            if Flags is not None:
                Flags["esp_editor_alive"] = 0
        except Exception:
            pass
        try:
            dpg.destroy_context()
        except Exception:
            pass



