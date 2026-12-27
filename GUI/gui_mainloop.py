import dearpygui.dearpygui as dpg
from functions import logutil
from functions import toggle_registry
from functions.config_manager import ConfigManager, apply_profile, sanitize_name
import threading
import time
import ctypes
from contextlib import contextmanager
from ctypes import wintypes
import win32api
import os
from functions import fontpaths
from functions import esp_layout

# Ключи галочек элементов ESP (реестр functions/esp_layout.py): их меняет редактор положения ESP в
# своём процессе - основной GUI подтягивает значения в _sync_external.
_ESP_SYNC_KEYS = tuple(
    esp_layout.ELEMENTS[eid]["key"] for eid in esp_layout.ELEMENT_ORDER
    if esp_layout.ELEMENTS[eid].get("key"))

# Win32: HWND окна проекта и его экранный прямоугольник (для драга окна).
# FindWindowW принимает заголовок viewport'а ("NERON", см. init_context).
_user32 = ctypes.windll.user32
_user32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
_user32.FindWindowW.restype = ctypes.c_void_p
_user32.GetWindowRect.argtypes = [ctypes.c_void_p,
                                  ctypes.POINTER(wintypes.RECT)]
_user32.GetWindowRect.restype = ctypes.c_bool
_user32.IsWindowVisible.argtypes = [ctypes.c_void_p]
_user32.IsWindowVisible.restype = ctypes.c_bool
_user32.GetForegroundWindow.restype = ctypes.c_void_p

ROOT_TAG = "neron_root_window"


def _clamp255(v):
    """Округление до байта с ограничением 0..255 (для текстур фона)."""
    if v <= 0:
        return 0
    if v >= 255:
        return 255
    return int(v + 0.5)


# Пороги Байера 8x8 в диапазоне (-0.5, 0.5), с центровкой ПО СТРОКЕ: из (value + 0.5)/64 - 0.5
# вычитается среднее этой строки, поэтому сумма 8 порогов строки = 0.
_BAYER8 = (
    (0, 32, 8, 40, 2, 34, 10, 42),
    (48, 16, 56, 24, 50, 18, 58, 26),
    (12, 44, 4, 36, 14, 46, 6, 38),
    (60, 28, 52, 20, 62, 30, 54, 22),
    (3, 35, 11, 43, 1, 33, 9, 41),
    (51, 19, 59, 27, 49, 17, 57, 25),
    (15, 47, 7, 39, 13, 45, 5, 37),
    (63, 31, 55, 23, 61, 29, 53, 21),
)
_BAYER_THR = tuple(
    tuple(v - sum(row) / 8.0 for v in row)
    for row in [[(c + 0.5) / 64.0 - 0.5 for c in r] for r in _BAYER8]
)

# Triggerbot: внутренние id режима задержки срабатывания (в конфиг пишет выпадающий список через
# _config_combo_map, в списке - русские подписи).
DELAY_MODE_STATIC = "static"
DELAY_MODE_RANGE = "range"
DELAY_MODE_DISTANCE = "distance"
DELAY_MODE_ITEMS = [
    ("Статическая", DELAY_MODE_STATIC),
    ("Рандомная из промежутка", DELAY_MODE_RANGE),
    ("Рандомная от расстояния", DELAY_MODE_DISTANCE),
]
# Пределы полей задержки (мс) и дистанции (юниты) в таблице задержек.
DELAY_MS_MIN = 0.0
DELAY_MS_MAX = 500.0
DELAY_DIST_MAX = 100000.0
# Дефолт таблицы задержек - копия globals.CHEAT_SETTINGS["TriggerbotDelayTable"]
# (GUI не импортирует globals: его импорт тянет ext/offsets с сетью).
DELAY_TABLE_DEFAULT = [
    [0.0, 250.0, 20.0, 30.0],
    [250.0, 500.0, 15.0, 25.0],
    [500.0, 800.0, 10.0, 20.0],
    [800.0, 1200.0, 6.0, 10.0],
    [1200.0, 2000.0, 4.0, 8.0],
    [2000.0, 100000.0, 2.0, 6.0],
]

KeyNames = [
    "OFF  ",  "VK_LBUTTON  ",  "VK_RBUTTON  ",  "VK_CANCEL  ",  "VK_MBUTTON  ",  "VK_XBUTTON1  ",  "VK_XBUTTON2  ",  "Unknown  ",
    "VK_BACK  ",  "VK_TAB  ",  "Unknown  ",  "Unknown  ",  "VK_CLEAR  ",  "VK_RETURN  ",  "Unknown  ",  "Unknown  ",  "VK_SHIFT  ",  "VK_CONTROL  ",  "VK_MENU  ",
    "VK_PAUSE  ",  "VK_CAPITAL  ",  "VK_KANA  ",  "Unknown  ",  "VK_JUNJA  ",  "VK_FINAL  ",  "VK_KANJI  ",  "Unknown  ",  "VK_ESCAPE  ",  "VK_CONVERT  ",
    "VK_NONCONVERT  ",  "VK_ACCEPT  ",  "VK_MODECHANGE  ",  "VK_SPACE  ",  "VK_PRIOR  ",  "VK_NEXT  ",  "VK_END  ",  "VK_HOME  ",  "VK_LEFT  ",  "VK_UP  ",
    "VK_RIGHT  ",  "VK_DOWN  ",  "VK_SELECT  ",  "VK_PRINT  ",  "VK_EXECUTE  ",  "VK_SNAPSHOT  ",  "VK_INSERT  ",  "VK_DELETE  ",  "VK_HELP  ",
    "0  ",  "1  ",  "2  ",  "3  ",  "4  ",  "5  ",  "6  ",  "7  ",  "8  ",  "9  ",
    "Unknown  ",  "Unknown  ",  "Unknown  ",  "Unknown  ",  "Unknown  ",  "Unknown  ",  "Unknown  ",
    "A  ",  "B  ",  "C  ",  "D  ",  "E  ",  "F  ",  "G  ",  "H  ",  "I  ",  "J  ",  "K  ",  "L  ",  "M  ",  "N  ",  "O  ",  "P  ",  "Q  ",  "R  ",  "S  ",  "T  ",  "U  ",  "V  ",  "W  ",  "X  ",  "Y  ",  "Z  ",
    "VK_LWIN  ",  "VK_RWIN  ",  "VK_APPS  ",  "Unknown  ",  "VK_SLEEP  ",
    "VK_NUMPAD0  ",  "VK_NUMPAD1  ",  "VK_NUMPAD2  ",  "VK_NUMPAD3  ",  "VK_NUMPAD4  ",  "VK_NUMPAD5  ",  "VK_NUMPAD6  ",  "VK_NUMPAD7  ",  "VK_NUMPAD8  ",  "VK_NUMPAD9  ",
    "VK_MULTIPLY  ",  "VK_ADD  ",  "VK_SEPARATOR  ",  "VK_SUBTRACT  ",  "VK_DECIMAL  ",  "VK_DIVIDE  ",
    "VK_F1  ",  "VK_F2  ",  "VK_F3  ",  "VK_F4  ",  "VK_F5  ",  "VK_F6  ",  "VK_F7  ",  "VK_F8  ",  "VK_F9  ",  "VK_F10  ",  "VK_F11  ",  "VK_F12  ",
    "VK_F13  ",  "VK_F14  ",  "VK_F15  ",  "VK_F16  ",  "VK_F17  ",  "VK_F18  ",  "VK_F19  ",  "VK_F20  ",  "VK_F21  ",  "VK_F22  ",  "VK_F23  ",  "VK_F24  ",
    "Unknown  ",  "Unknown  ",  "Unknown  ",  "Unknown  ",  "Unknown  ",  "Unknown  ",  "Unknown  ",  "Unknown  ",
    "VK_NUMLOCK  ",  "VK_SCROLL  ",
    "VK_OEM_NEC_EQUAL  ",  "VK_OEM_FJ_MASSHOU  ",  "VK_OEM_FJ_TOUROKU  ",  "VK_OEM_FJ_LOYA  ",  "VK_OEM_FJ_ROYA  ",
    "Unknown  ",  "Unknown  ",  "Unknown  ",  "Unknown  ",  "Unknown  ",  "Unknown  ",  "Unknown  ",  "Unknown  ",  "Unknown  ",
    "VK_LSHIFT  ",  "VK_RSHIFT  ",  "VK_LCONTROL  ",  "VK_RCONTROL  ",  "VK_LMENU  ",  "VK_RMENU  "
]


CAT_MATRIX = (
    "................................",
    "................................",
    "................................",
    "................................",
    "................................",
    "................................",
    "................................",
    "................................",
    ".......#..........#.............",
    ".......##........##.............",
    ".......###......###.............",
    ".......############.............",
    ".......############.............",
    ".......############.............",
    "......####.####.####............",
    "......####.####.####............",
    "......#############.............",
    ".......############.............",
    ".......###########..............",
    "........#########......##.......",
    "........#########.....###.......",
    "........##########....###.......",
    "........##########....###.......",
    ".......###########....##........",
    ".......############..###........",
    ".......############..##.........",
    ".......############.###.........",
    ".......###############..........",
    ".......##############...........",
    ".......#############............",
    "........###########.............",
    "........##########..............",
)
class NERON_GUI:
    def __init__(self, config, runtime, flags=None):
        self.runtime = runtime
        self.flags = flags
        self.n = 0
        # Драг окна: polling по физическому курсору (см. _poll_drag).
        self._drag_active = False
        self._drag_anchor = None
        self._drag_vp = None
        self._hwnd = None
        self.viewport_width = 900
        self.viewport_height = 780
        self.root_window = None
        self._esp_master_cb = None
        self._trigger_enable_cb = None
        self.sep_theme = None
        self.bg_dl = None
        self.corners_dl = None
        self.frames_dl = None
        self._frame_items = []      # (item, tab) - рамка принадлежит вкладке
        self._frame_sig = None
        self._tab_tags = set()
        self._tab_by_label = {}
        self._active_tab = None
        self._cur_tab = None
        # Дизайн v9: субвкладки живут в боковой панели под своей категорией (горизонтального таб-бара
        # нет). _cat_subs: категория -> группа, куда складываются кнопки субвкладок…
        self._cat_subs = {}
        self._sub_buttons = {}
        self._sub_on_theme = None
        self._sub_off_theme = None
        # Тогглы: реестр -> hover-попапы и sync галочек с хоткеями движка
        self._toggle_labels = dict(toggle_registry.TOGGLE_FEATURES)
        self._hover_rows = []       # (item_id, config_key, label, bindable)
        self._sync_tags = {}        # config_key -> checkbox item_id (bool-тоггл)
        self._sync_mode_tags = {}   # config_key -> combo item_id (мультипозиционный)
        self._hover_popup = None
        self._hover_open_key = None
        self._hover_current_key = None
        self._hover_linger = 0.0
        self._hover_show_at = 0.0
        self._hover_target_rect = None
        self._hover_clicked_close = False
        # Захват клавиши бинда: поток только фиксирует код, DPG трогает только GUI-цикл
        # (_process_capture). Вызовы DPG из потока в ручном цикле рендера не применялись - бинд терялся.
        self._capture_sender = None
        self._capture_key_id = None
        self._capture_done = None
        self._capture_busy = False
        # Троттлинг _sync_external: IPC-чтения из Manager не чаще 10 раз/сек,
        # а не на каждый кадр (тот же урок, что с Manager.Namespace в воркерах)
        self._sync_interval = 0.1
        self._sync_last_ts = 0.0
        # Профили конфигов: менеджер файлов cfg/ внутри GUI-процесса
        self.cfgmgr = ConfigManager()
        self._cfg_tab = None
        self._cfg_name_input = None
        self._cfg_status = None
        self._cfg_list_group = None
        self._cfg_list_sig = None
        self._cfg_list_ts = 0.0
        self._force_cfg_refresh = False
        # Реестр config-виджетов: item -> (key, type, default, extra).
        self._widget_reg = {}
        self._hotkey_btns = {}          # button item -> config key
        self._color_element_pickers = {}  # picker item -> (cb_key, color_key, default_hex)
        self._last_config_ts = 0.0
        # Вкладка "Прицел": drawlist'ы превью (создаются в _build_tab_crosshair)
        self._xc_preview_dl = None
        self._dot_preview_dl = None
        self._xc_noscope_panel = None   # группа "Точка ноускопа" (видимость по режиму)
        # Редактор положения ESP - отдельное OS-окно (свой процесс, см.
        # GUI/esp_layout_editor.py); здесь только кнопка запуска.
        self._esp_editor_btn = None
        self._esp_sync_tags = {}           # ключ EnableESP* -> галочка
        self._glow_custom_panel = None  # группа цветов обводки (видимость по режиму)
        # Triggerbot, задержка: три группы-панели (видимость по режиму) и динамическая таблица "дистанция
        # -> задержка". _delay_rows - список записей {row, cells, btn} в том же порядке, что…
        self._delay_panel_static = None
        self._delay_panel_range = None
        self._delay_panel_table = None
        self._delay_table_id = None
        self._delay_table_id = None
        self._delay_table_theme = None
        self._delay_rows = []
        # Triggerbot, тиммейт-проверки: чекбоксы «не стрелять по тиммейтам» и «не стрелять, если в прицеле
        # тиммейт» (вторая вкл. только при первой; см. _update_trigger_team_panels).
        self._trigger_team_cb = None
        self._trigger_crosshair_team_cb = None
        # Чёрная панель категорий слева (дизайн v8.1): sidebar_w - ширина панели, content_w - ширина
        # контента вкладок правее неё.
        self.sidebar_w = 160
        self.content_w = self.viewport_width - self.sidebar_w
        # Категории -> субвкладки таб-бара.
        self._sidebar = None
        self._cat_buttons = {}
        self._cat_tabs = {}
        self._cat_last = {}
        self._active_cat = "Стрельба"
        self.sidebar_theme = None
        self.cat_on_theme = None
        self.cat_off_theme = None
        self._cat_tex_tag = None
        self._cat_tex_data = None
        # Спейсер перед котом и геометрия сайдбара: высота спейсера пересчитывается под число раскрытых
        # субвкладок (_apply_category), чтобы кот не прыгал при смене категории.
        self._cat_spacer = None
        self._cat_area_h = 0
        self._cat_head_h = 0
        self._cat_w = 144
        self._cat_h = 144
        self.config = config
        self.control_width = 250
        self.card_padding = 3
        self.palette = {
            # Фон окна почти чёрный (был мутный градиент чёрный->фиолетовый). Сверху еле заметный холодный
            # оттенок, чтобы окно не выглядело плоской заливкой; основная площадь - чёрный.
            "bg_top": (10, 7, 13),
            "bg_bottom": (0, 0, 0),
            "panel": (21, 15, 37, 255),
            "frame": (32, 24, 54, 255),
            "frame_hover": (76, 48, 132, 170),
            "frame_active": (150, 40, 62, 255),
            "accent": (150, 92, 255, 255),
            "accent_hover": (176, 126, 255, 255),
            "accent_soft": (88, 56, 150, 210),
            "accent_red": (210, 52, 74, 255),
            "card_title": (236, 64, 88, 255),
            "red_border": (236, 64, 88, 255),
            "red_sep": (150, 44, 64, 150),
            "separator": (52, 40, 88, 200),
            "text_muted": (176, 164, 208, 255),
            "text_subtle": (128, 118, 158, 255),
        }
        self.init_context()
        self.create_theme()
        self.load_ui_font()
        self.build_ui()
        self.add_event_handlers()

    def hex_to_rgb(self, hex_code):
        # Битое значение цвета (из профиля/settings) не должно ронять GUI: раньше
        # AttributeError/ValueError улетали из конструкторов вкладок.
        try:
            hex_code = str(hex_code).strip().lstrip('#')
            if len(hex_code) == 3:
                hex_code = ''.join(ch * 2 for ch in hex_code)
            if len(hex_code) < 6:
                raise ValueError(hex_code)
            return tuple(int(hex_code[i:i+2], 16) for i in (0, 2, 4))
        except (TypeError, ValueError) as e:
            logutil.debug(f"[gui] bad color {hex_code!r}: {e}")
            return (255, 255, 255)

    def rgb_to_hex(self, rgb):
        r, g, b = [int(round(x)) for x in rgb[:3]]
        r = max(0, min(255, r))
        g = max(0, min(255, g))
        b = max(0, min(255, b))
        return '#{:02X}{:02X}{:02X}'.format(r, g, b)

    def _color_value_to_hex(self, value):
        if not isinstance(value, (list, tuple)) or len(value) < 3:
            return None
        try:
            rgb = [float(v) for v in value[:3]]
        except (TypeError, ValueError):
            return None
        return self.rgb_to_hex(rgb)

    def init_context(self):
        dpg.create_context()
        # create_viewport() в этой версии ничего не возвращает: главный viewport всегда один (тег 0),
        # позиция - через set_viewport_pos.
        dpg.create_viewport(
            title="NERON",
            width=self.viewport_width,
            height=self.viewport_height,
            vsync=True,
            decorated=False,
            resizable=False,
            max_width=self.viewport_width,
            max_height=self.viewport_height
        )
        dpg.setup_dearpygui()
        # Окно NERON создаётся только в show_viewport(): ensure() здесь ждал 2 с впустую
        # (taskbar_state.log: «окно не появилось за 2.0 c»). Скрытие - в run() после показа.

    @staticmethod
    def _font_has_cyrillic(path):
        """Есть ли в TTF символы U+0400-U+04FF (кириллица).

        Разбираем таблицу cmap (формат 4, Windows/Unicode BMP): без
        кириллицы весь русский текст интерфейса рисуется как "???".
        Любая ошибка чтения -> True: лучше попробовать загрузить, чем
        отбросить рабочий шрифт из-за необычного формата.
        """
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

    def load_ui_font(self, path=None, size=16):
        """Load and bind the custom UI font. Tries multiple fallback paths."""
        self.ui_font = None
        candidates = []
        if path:
            candidates.append(path)
        base_dir = os.path.dirname(__file__)
        repo_dir = os.path.abspath(os.path.join(base_dir, ".."))
        font_name = "inter-semibold.ttf"
        candidates.extend(
            fontpaths.font_candidates(
                font_filename=font_name,
                anchors=[base_dir, repo_dir],
            )
        )
        seen = set()
        candidates = [c for c in candidates if not (c in seen or seen.add(c))]
        try:
            with dpg.font_registry():
                for cand in candidates:
                    try:
                        if os.path.exists(cand):
                            # Шрифт без кириллицы = весь русский текст в "???" (дефолтный шрифт DearPyGui - только латиница).
                            # Проверяем файл ДО загрузки и берём следующий.
                            if not self._font_has_cyrillic(cand):
                                logutil.debug(
                                    f"[gui] font без кириллицы, пропуск: {cand}")
                                continue
                            self.ui_font = dpg.add_font(cand, size)
                            logutil.debug(f"[gui] UI font loaded: {cand} (size={size})")
                            break
                    except Exception as e:
                        logutil.debug(f"[gui] font load failed for {cand}: {e}")
                        continue
        except Exception as e:
            logutil.debug(f"[gui] font registry error: {e}")
            self.ui_font = None

        if self.ui_font:
            try:
                dpg.bind_font(self.ui_font)
            except Exception as e:
                logutil.debug(f"[gui] bind_font failed: {e}")
        else:
            logutil.debug("[gui] No custom font found; using DearPyGui default font.")

    def keybind_use(self, sender, app_data, user_data):
        # Один захват за раз; повторный клик по любой кнопке-бинду игнор.
        # user_data: строка-ключ (в настройки) или ("cfgbind", имя) (в _binds.json).
        if self._capture_busy:
            return
        key_id = user_data
        if not key_id:
            return
        self._capture_busy = True
        self._capture_sender = sender
        self._capture_key_id = key_id
        try:
            dpg.set_item_label(sender, "...")
        except Exception:
            pass
        # Флаг для движков: биндимая клавиша не дёргает фичу/профиль. capture_ts - временная метка: по ней
        # главный процесс понимает, что идёт бинд (булев флаг залипал - и хоткеи чита не…
        try:
            self.flags["capture"] = True
            self.flags["capture_ts"] = time.time()
        except Exception:
            pass

        def capture_key():
            code = 0
            try:
                time.sleep(0.2)  # ждём отпускания ЛКМ от клика по кнопке
                while True:
                    for i in range(1, 256):
                        if win32api.GetAsyncKeyState(i) & 0x8000:
                            code = i
                            break
                    if code:
                        break
                    time.sleep(0.01)
            finally:
                self._capture_done = (key_id, code)

        threading.Thread(target=capture_key, daemon=True).start()

    def _process_capture(self):
        """Завершение захвата клавиши - ТОЛЬКО в GUI-потоке: лейбл и запись
        в конфиг/_binds.json. Поток захвата результат только фиксирует,
        DPG не трогает."""
        if self._capture_busy:
            # Пока идёт захват - подтверждаем окно бинда (главный процесс не должен реагировать на нажатия).
            # Метка обновляется, пока идёт захват; если GUI умрёт/зависнет - окно истечёт само.
            _now = time.time()
            if _now - getattr(self, "_capture_ts_written", 0.0) >= 0.03:
                self._capture_ts_written = _now
                try:
                    self.flags["capture_ts"] = _now
                except Exception:
                    pass
        if self._capture_done is None:
            return
        key_id, code = self._capture_done
        self._capture_done = None
        try:
            self.flags["capture"] = False
            # Метка назначения: главный процесс игнорирует фронт только что назначенной клавиши (иначе бинд
            # сам же и выполнил бы действие - например, "закрыть чита" закрывал бы чита).
            self.flags["bind_ts"] = time.time()
            self.flags["bind_key"] = int(code or 0)
        except Exception:
            pass
        if isinstance(key_id, tuple) and len(key_id) == 2 and key_id[0] == "cfgbind":
            cfg_name = key_id[1]
            vk = code if code > 0 else 0
            try:
                self.cfgmgr.set_bind(cfg_name, vk)
                # Дубликаты: одна клавиша - один профиль.
                if vk > 0:
                    for other, ovk in self.cfgmgr.all_binds().items():
                        if other != cfg_name and ovk == vk:
                            self.cfgmgr.set_bind(other, 0)
            except Exception as e:
                logutil.debug(f"[gui] cfg bind '{cfg_name}' failed: {e}")
            label = self._key_label(vk) if vk > 0 else self._key_label(0)
            self._cfg_set_status(f"Бинд: {cfg_name} -> {label.strip() if vk > 0 else 'OFF'}")
            self._force_cfg_refresh = True
        else:
            if code > 0:
                self._config_set(key_id, code)
                label = self._key_label(code)
            else:
                label = self._key_label(self._config_get(key_id, 0))
        try:
            dpg.set_item_label(self._capture_sender, label)
        except Exception:
            pass
        self._capture_sender = None
        self._capture_key_id = None
        self._capture_busy = False

    def _key_label(self, key_code):
        if 0 <= key_code < len(KeyNames):
            return KeyNames[key_code]
        return f"Unknown({key_code})"

    def _config_get(self, key, default=None):
        try:
            return self.config[key]
        except KeyError:
            pass
        except Exception:
            pass
        try:
            return self.config.get(key, default)
        except Exception:
            return default

    def _config_set(self, key, value):
        try:
            self.config.update({key: value})
        except Exception:
            try:
                self.config[key] = value
            except Exception as e:
                logutil.debug(f"[gui] config set failed for {key}: {e}")

    def create_theme(self):
        with dpg.theme() as theme:
            with dpg.theme_component(dpg.mvAll):
                dpg.add_theme_color(dpg.mvThemeCol_Text, (245, 242, 252, 255))
                dpg.add_theme_color(dpg.mvThemeCol_TextDisabled, self.palette["text_subtle"])
                dpg.add_theme_color(dpg.mvThemeCol_WindowBg, (0, 0, 0, 0))
                dpg.add_theme_color(dpg.mvThemeCol_ChildBg, (0, 0, 0, 0))
                dpg.add_theme_color(dpg.mvThemeCol_PopupBg, self.palette["panel"])
                dpg.add_theme_color(dpg.mvThemeCol_Border, self.palette["separator"])
                dpg.add_theme_color(dpg.mvThemeCol_BorderShadow, (0, 0, 0, 0))
                dpg.add_theme_color(dpg.mvThemeCol_FrameBg, (38, 28, 62, 255))
                dpg.add_theme_color(dpg.mvThemeCol_FrameBgHovered, self.palette["frame_hover"])
                dpg.add_theme_color(dpg.mvThemeCol_FrameBgActive, self.palette["frame_active"])
                dpg.add_theme_color(dpg.mvThemeCol_TitleBg, (18, 12, 32, 255))
                dpg.add_theme_color(dpg.mvThemeCol_TitleBgActive, (26, 17, 46, 255))
                dpg.add_theme_color(dpg.mvThemeCol_TitleBgCollapsed, (18, 12, 32, 255))
                dpg.add_theme_color(dpg.mvThemeCol_CheckMark, self.palette["accent"])
                # Ползунки: ручка ярче фона и крупнее (GrabMinSize), иначе сливались с тёмной карточкой и их было
                # не за что взяться.
                dpg.add_theme_color(dpg.mvThemeCol_SliderGrab, (178, 128, 255, 255))
                dpg.add_theme_color(dpg.mvThemeCol_SliderGrabActive, (232, 84, 108, 255))
                dpg.add_theme_color(dpg.mvThemeCol_Button, self.palette["frame"])
                dpg.add_theme_color(dpg.mvThemeCol_ButtonHovered, self.palette["accent_soft"])
                dpg.add_theme_color(dpg.mvThemeCol_ButtonActive, self.palette["accent"])
                dpg.add_theme_color(dpg.mvThemeCol_Header, (21, 15, 37, 200))
                dpg.add_theme_color(dpg.mvThemeCol_HeaderHovered, self.palette["accent_soft"])
                dpg.add_theme_color(dpg.mvThemeCol_HeaderActive, self.palette["accent"])
                dpg.add_theme_color(dpg.mvThemeCol_Separator, self.palette["separator"])
                dpg.add_theme_color(dpg.mvThemeCol_Tab, (21, 15, 37, 255))
                dpg.add_theme_color(dpg.mvThemeCol_TabHovered, self.palette["accent_soft"])
                dpg.add_theme_color(dpg.mvThemeCol_TabActive, self.palette["accent"])
                dpg.add_theme_color(dpg.mvThemeCol_TabUnfocused, (21, 15, 37, 255))
                dpg.add_theme_color(dpg.mvThemeCol_TabUnfocusedActive, (32, 24, 54, 255))
                dpg.add_theme_color(dpg.mvThemeCol_ScrollbarBg, (10, 7, 18, 220))
                dpg.add_theme_color(dpg.mvThemeCol_ScrollbarGrab, self.palette["frame"])
                dpg.add_theme_color(dpg.mvThemeCol_ScrollbarGrabHovered, self.palette["accent_soft"])
                dpg.add_theme_color(dpg.mvThemeCol_ScrollbarGrabActive, self.palette["accent_red"])

                dpg.add_theme_style(dpg.mvStyleVar_WindowPadding, 16, 16)
                dpg.add_theme_style(dpg.mvStyleVar_FramePadding, 12, 6)
                # Вертикальный зазор 12 (было 10, до этого 8): в плотных карточках чекбоксы функций визуально
                # наезжали друг на друга.
                dpg.add_theme_style(dpg.mvStyleVar_ItemSpacing, 10, 12)
                dpg.add_theme_style(dpg.mvStyleVar_WindowRounding, 0)
                dpg.add_theme_style(dpg.mvStyleVar_FrameRounding, 6)
                dpg.add_theme_style(dpg.mvStyleVar_ChildRounding, 6)
                dpg.add_theme_style(dpg.mvStyleVar_GrabRounding, 8)
                dpg.add_theme_style(dpg.mvStyleVar_GrabMinSize, 12)
                dpg.add_theme_style(dpg.mvStyleVar_WindowBorderSize, 1)
                dpg.add_theme_style(dpg.mvStyleVar_FrameBorderSize, 1)
                dpg.add_theme_style(dpg.mvStyleVar_TabRounding, 6)
                dpg.add_theme_style(dpg.mvStyleVar_ChildBorderSize, 1)
        dpg.bind_theme(theme)

        with dpg.theme() as stheme:
            with dpg.theme_component(dpg.mvAll):
                dpg.add_theme_color(dpg.mvThemeCol_Separator, self.palette["red_sep"])
        self.sep_theme = stheme

        # Тема hover-попапа: глобальная тема делает WindowBg прозрачным
        # (под ним градиент) - попапу нужен собственный непрозрачный фон.
        with dpg.theme() as ptheme:
            with dpg.theme_component(dpg.mvAll):
                dpg.add_theme_color(dpg.mvThemeCol_WindowBg, self.palette["panel"])
                dpg.add_theme_color(dpg.mvThemeCol_Border, self.palette["separator"])
                dpg.add_theme_color(dpg.mvThemeCol_TitleBg, self.palette["panel"])
                dpg.add_theme_color(dpg.mvThemeCol_TitleBgActive, self.palette["panel"])
                dpg.add_theme_style(dpg.mvStyleVar_WindowPadding, 10, 10)
                dpg.add_theme_style(dpg.mvStyleVar_ItemSpacing, 6, 6)
                dpg.add_theme_style(dpg.mvStyleVar_WindowBorderSize, 1)
                dpg.add_theme_style(dpg.mvStyleVar_WindowRounding, 6)
        self.popup_theme = ptheme
        # Тема чекбоксов: вертикальный FramePadding 5 (штатный 6, прошлый пакет ставил 4) - рамка галочки
        # 26 px: заметно крупнее прежней узкой, но не слипается с соседней.
        with dpg.theme() as cbtheme:
            with dpg.theme_component(dpg.mvCheckbox):
                dpg.add_theme_style(dpg.mvStyleVar_FramePadding, 12, 5)
                dpg.add_theme_style(dpg.mvStyleVar_FrameRounding, 5)
        self.cb_theme = cbtheme
        # Та же логика для ползунков (14.12): их рамки в списке тоже слипались в одну полосу. Высота та же
        # 24 + 4.
        with dpg.theme() as rtheme_rows:
            for comp in (dpg.mvSliderInt, dpg.mvSliderFloat):
                with dpg.theme_component(comp):
                    dpg.add_theme_style(dpg.mvStyleVar_FramePadding, 12, 4)
                    dpg.add_theme_style(dpg.mvStyleVar_FrameRounding, 5)
        self.row_theme = rtheme_rows
        # Чёрная панель категорий (дизайн v8.1): непрозрачный чёрный фон, без бордера, без скругления.
        with dpg.theme() as sbtheme:
            with dpg.theme_component(dpg.mvAll):
                dpg.add_theme_color(dpg.mvThemeCol_ChildBg, (0, 0, 0, 255))
                dpg.add_theme_color(dpg.mvThemeCol_Border, (0, 0, 0, 0))
                dpg.add_theme_style(dpg.mvStyleVar_ChildRounding, 0)
                dpg.add_theme_style(dpg.mvStyleVar_ChildBorderSize, 0)
                dpg.add_theme_style(dpg.mvStyleVar_WindowPadding, 12, 14)
                dpg.add_theme_style(dpg.mvStyleVar_ItemSpacing, 8, 8)
        self.sidebar_theme = sbtheme

        # Тема root-окна: паддинг по X = 0 - чёрная панель категорий упирается в левый край окна (раньше
        # WindowPadding 16 оставлял чёрную полосу между панелью и краем, потом под артом…
        with dpg.theme() as rtheme:
            with dpg.theme_component(dpg.mvAll):
                # Вертикальный паддинг 13 (было 16): корневое окно ужато на 3 px сверху (CORNER_INSET - уголки
                # снаружи окна), и без компенсации самая длинная вкладка получала 1 px прокрутки.
                dpg.add_theme_style(dpg.mvStyleVar_WindowPadding, 0, 13)
                dpg.add_theme_style(dpg.mvStyleVar_WindowBorderSize, 0)
                dpg.add_theme_style(dpg.mvStyleVar_ItemSpacing, 0, 0)
        self.root_theme = rtheme

        # Кнопки категорий: активная (accent-заливка) и неактивная (прозрачная)
        with dpg.theme() as caton:
            with dpg.theme_component(dpg.mvAll):
                dpg.add_theme_color(dpg.mvThemeCol_Button, self.palette["accent"])
                dpg.add_theme_color(dpg.mvThemeCol_ButtonHovered, self.palette["accent_hover"])
                dpg.add_theme_color(dpg.mvThemeCol_ButtonActive, self.palette["accent"])
                dpg.add_theme_color(dpg.mvThemeCol_Text, (16, 10, 36, 255))
        self.cat_on_theme = caton

        with dpg.theme() as catoff:
            with dpg.theme_component(dpg.mvAll):
                dpg.add_theme_color(dpg.mvThemeCol_Button, (0, 0, 0, 0))
                dpg.add_theme_color(dpg.mvThemeCol_ButtonHovered, self.palette["frame_hover"])
                dpg.add_theme_color(dpg.mvThemeCol_ButtonActive, self.palette["frame_active"])
                dpg.add_theme_color(dpg.mvThemeCol_Text, self.palette["text_muted"])
        self.cat_off_theme = catoff

        # Субвкладки (v9): плоские кнопки под активной категорией.
        with dpg.theme() as subon:
            with dpg.theme_component(dpg.mvAll):
                dpg.add_theme_color(dpg.mvThemeCol_Button, self.palette["accent_soft"])
                dpg.add_theme_color(dpg.mvThemeCol_ButtonHovered, self.palette["accent_soft"])
                dpg.add_theme_color(dpg.mvThemeCol_ButtonActive, self.palette["accent_soft"])
                dpg.add_theme_color(dpg.mvThemeCol_Text, (245, 242, 252, 255))
                dpg.add_theme_style(dpg.mvStyleVar_FrameBorderSize, 0)
                dpg.add_theme_style(dpg.mvStyleVar_FramePadding, 12, 4)
        self.sub_on_theme = subon

        with dpg.theme() as suboff:
            with dpg.theme_component(dpg.mvAll):
                dpg.add_theme_color(dpg.mvThemeCol_Button, (0, 0, 0, 0))
                dpg.add_theme_color(dpg.mvThemeCol_ButtonHovered, self.palette["frame_hover"])
                dpg.add_theme_color(dpg.mvThemeCol_ButtonActive, self.palette["frame_active"])
                dpg.add_theme_color(dpg.mvThemeCol_Text, self.palette["text_subtle"])
                dpg.add_theme_style(dpg.mvStyleVar_FrameBorderSize, 0)
                dpg.add_theme_style(dpg.mvStyleVar_FramePadding, 12, 4)
        self.sub_off_theme = suboff

    def lerp(self, a, b, t): return a + (b - a) * t

    # Высота полосы-титлбара корневого окна в пикселях ЭКРАНА. Шапку рисует сам ImGui: 28 px (16 шрифт
    # + 2*6 FramePadding), контент начинается с y=44 (замер gui_probe_geom).
    DRAG_TOP_PX = 32.0
    # Правый верхний угол - крестик закрытия: оттуда окно не тащим.
    DRAG_EXCLUDE_RIGHT = 48.0
    # Зазор между кромкой вьюпорта и корневым окном (см. _build_corners):
    # красные уголки рисуются в этом зазоре снаружи окна.
    CORNER_INSET = 3

    def _window_hwnd(self):
        """HWND окна проекта (кэшируется; при потере - переискивается)."""
        if self._hwnd:
            return self._hwnd
        try:
            self._hwnd = _user32.FindWindowW(None, "NERON") or None
        except Exception:
            self._hwnd = None
        return self._hwnd

    def _window_rect(self):
        hwnd = self._window_hwnd()
        if not hwnd:
            return None
        r = wintypes.RECT()
        try:
            if not _user32.GetWindowRect(hwnd, ctypes.byref(r)):
                self._hwnd = None
                return None
        except Exception:
            self._hwnd = None
            return None
        return r

    def _poll_drag(self):
        """Перетаскивание окна за верхнюю полосу (вызывается каждый кадр).

        Почему polling, а не mouse-drag handler: ImGui считает накопленную
        drag-дельту от координат курсора ОТНОСИТЕЛЬНО ОКНА. Как только окно
        сдвигается, эти координаты меняются на величину сдвига, дельта
        «отпрыгивает» назад - окно дёргается на месте и не едет. Здесь
        смещение считается по ФИЗИЧЕСКИМ экранным координатам курсора
        (GetCursorPos): они от перемещения окна не зависят.

        Проверено оффлайн (drag_probe2): глобальные mouse-хендлеры DPG
        срабатывают, но двигать окно из них нельзя; polling по GetCursorPos +
        set_viewport_pos двигает реальное OS-окно (GetWindowRect).

        Hit-test тоже по физике: курсор (GetCursorPos) минус GetWindowRect.
        Локальные координаты DPG для этого не годятся - в этой сборке они
        не совпадают с координатами отрисовки (окно ехало не за шапку, а
        ниже, и не по всей ширине - живой отзыв 2026-12-11).
        """
        try:
            down = bool(win32api.GetKeyState(0x01) & 0x8000)
        except Exception:
            down = False

        if not down:
            self._drag_active = False
            return

        # СКРЫТОЕ окно не тащим. GetWindowRect у скрытого окна продолжает отдавать старые координаты,
        # поэтому одной проверки видимости достаточно.
        hwnd = self._window_hwnd()
        if not hwnd:
            self._drag_active = False
            return
        try:
            if not _user32.IsWindowVisible(hwnd):
                self._drag_active = False
                return
        except Exception:
            pass
        # Тянуть основное окно можно только когда оно в фокусе: иначе перетаскивание в окне редактора ESP,
        # лежащем поверх шапки NERON, одновременно тащило бы и основное окно.
        try:
            if _user32.GetForegroundWindow() != hwnd:
                self._drag_active = False
                return
        except Exception:
            pass

        if not self._drag_active:
            rect = self._window_rect()
            if rect is None:
                return
            try:
                cx, cy = win32api.GetCursorPos()
            except Exception:
                return
            rx = cx - rect.left
            ry = cy - rect.top
            w = rect.right - rect.left
            # Только верхняя полоса шапки, только внутри окна, мимо крестика.
            if ry < 0 or ry > self.DRAG_TOP_PX:
                return
            if rx < 0 or rx >= w - self.DRAG_EXCLUDE_RIGHT:
                return
            self._drag_anchor = (cx, cy)
            # Позиция окна = левый верхний угол GetWindowRect: set_viewport_pos двигает именно его (проверено
            # move_probe).
            self._drag_vp = (rect.left, rect.top)
            self._drag_active = True
            return

        try:
            cx, cy = win32api.GetCursorPos()
            ax, ay = self._drag_anchor
            vx, vy = self._drag_vp
            dpg.set_viewport_pos([vx + (cx - ax), vy + (cy - ay)])
        except Exception:
            pass

    def add_event_handlers(self):
        dpg.set_viewport_always_top(True)

    def run(self):
        # Ручной цикл рендера: sync галочек, захват бинда, hover-попапы,
        # рамки, список конфигов - каждый кадр в GUI-потоке.
        dpg.show_viewport()
        # Окно настроек: убрать из панели задач + наша иконка. Теперь применяем после показа и повторяем в
        # фоне.
        try:
            from functions import taskbar as _tb
            _tb.ensure("NERON", timeout=5.0)

            def _tb_worker():
                for _ in range(30):
                    try:
                        _tb.ensure("NERON", timeout=1.0, interval=0.5)
                    except Exception:
                        pass
                    time.sleep(2.0)
            import threading as _threading
            _threading.Thread(target=_tb_worker, daemon=True).start()
        except Exception:
            pass
        while dpg.is_dearpygui_running():
            now = time.time()
            # Драг окна - каждый кадр, до отрисовки (см. _poll_drag).
            try:
                self._poll_drag()
            except Exception as e:
                logutil.debug(f"[gui] drag error: {e}")
            if now - self._sync_last_ts >= self._sync_interval:
                self._sync_last_ts = now
                self._check_config_ts()
                self._sync_external()
            self._process_capture()
            try:
                self._update_cache_status()
            except Exception as e:
                logutil.debug(f"[gui] cache status error: {e}")
            try:
                self._update_grenade_status()
            except Exception as e:
                logutil.debug(f"[gui] grenade status error: {e}")
            try:
                self._update_hover_popup()
            except Exception as e:
                logutil.debug(f"[gui] hover popup error: {e}")
            try:
                self._update_frames()
            except Exception as e:
                logutil.debug(f"[gui] frames update error: {e}")
            try:
                active = self._active_tab_resolved()
            except Exception:
                active = None
            if active == self._cfg_tab and self._cfg_tab is not None:
                if self._force_cfg_refresh or (now - self._cfg_list_ts) >= 1.0:
                    self._cfg_list_ts = now
                    self._force_cfg_refresh = False
                    try:
                        self._refresh_cfg_list()
                    except Exception as e:
                        logutil.debug(f"[gui] cfg list refresh failed: {e}")
            try:
                dpg.render_dearpygui_frame()
            except Exception as e:
                # Окно закрыли посреди кадра (WM_CLOSE/hover-попап) - кадр
                # может бросить. Не даём этому убить GUI до флага ниже.
                logutil.debug(f"[gui] render error: {e}")
        # Последняя правка из окна могла ещё висеть в отложенном сохранении главного модуля этого процесса
        # - записываем до закрытия.
        try:
            self.config._flush()
        except Exception:
            pass
        # Окно настроек закрыто (Alt+F4/крестик WM_CLOSE) - сообщаем главному процессу ДО destroy_context:
        # он может бросить, а без флага main.py оставался жить в фоне вечно (сиротские…
        try:
            if self.flags is not None:
                self.flags["gui_closed_ts"] = time.time()
        except Exception:
            pass
        try:
            dpg.destroy_context()
        except Exception as e:
            logutil.debug(f"[gui] destroy_context error: {e}")

    def _sync_external(self):
        """Подтягивает в галочки значения, изменённые вне GUI (общий движок
        тогглов). Один снапшот .items() на тик вместо RPC на каждый тоггл."""
        try:
            snap = dict(self.config.items())
        except Exception:
            return
        for key, _label in toggle_registry.TOGGLE_FEATURES:
            tag = self._sync_tags.get(key)
            if not tag:
                continue
            try:
                want = bool(snap.get(key, False))
                if bool(dpg.get_value(tag)) != want:
                    dpg.set_value(tag, want)
            except Exception:
                pass
        # Редактор положения ESP: галочки элементов, изменённые в его окне
        # (отдельный процесс), подтягиваем из того же снапшота.
        if not self._esp_sync_tags:
            for item, reg in list(self._widget_reg.items()):
                if reg[1] is bool and reg[0] in _ESP_SYNC_KEYS:
                    self._esp_sync_tags[reg[0]] = item
        for key, tag in list(self._esp_sync_tags.items()):
            try:
                want = bool(snap.get(key, False))
                if bool(dpg.get_value(tag)) != want:
                    dpg.set_value(tag, want)
            except Exception:
                pass
        # Мультипозиционные тогглы (хоткей перебирает строковое значение)
        for key, tag in list(self._sync_mode_tags.items()):
            try:
                cycle = toggle_registry.TOGGLE_CYCLE.get(key) or []
                want = str(snap.get(key, cycle[0] if cycle else "") or "")
                if str(dpg.get_value(tag)) != want:
                    dpg.set_value(tag, want)
            except Exception:
                pass
        if self._sync_mode_tags:
            self._update_noscope_panel()
        # Галочка "широкий FOV на 1-м зуме" зависит от снятия чёрноты скопа,
        # которое может переключить хоткей (без вызова из _on_widget_change).
        self._update_wide_zoom_panel()

    def _check_config_ts(self):
        """Смена config_ts (профиль применён кнопкой или хоткеем) ->
        полная перерисовка config-виджетов. Чтение flags - раз в
        _sync_interval, не каждый кадр (Manager.dict = IPC)."""
        if self.flags is None:
            return
        try:
            ts = float(self.flags.get("config_ts", 0.0) or 0.0)
        except Exception:
            return
        if ts != self._last_config_ts:
            self._last_config_ts = ts
            self._sync_all_widgets()
            self._force_cfg_refresh = True

    def _sync_all_widgets(self):
        """Полная перезаливка значений из конфига во ВСЕ зарегистрированные
        виджеты: галочки, слайдеры, комбо, пикеры цвета, лейблы хоткей-
        кнопок. Вызывается при применении профиля (config_ts)."""
        for item, reg in list(self._widget_reg.items()):
            key, vtype, default, extra = reg
            try:
                val = self._config_get(key, default)
                if vtype is bool:
                    dpg.set_value(item, bool(val))
                elif vtype is int:
                    v = int(val)
                    if extra:
                        v = max(extra[0], min(extra[1], v))
                    dpg.set_value(item, v)
                elif vtype is float:
                    v = float(val)
                    if extra:
                        v = max(extra[0], min(extra[1], v))
                    dpg.set_value(item, v)
                elif vtype == "combo":
                    items = extra or []
                    if val not in items:
                        val = default
                    dpg.set_value(item, val)
                elif vtype == "combo_map":
                    # В списке - подпись, в конфиге - внутренний id
                    # (см. _config_combo_map): показываем подпись по id.
                    labels, values = extra
                    if val not in values:
                        val = default
                    dpg.set_value(item, labels[values.index(val)])
                elif vtype == "color":
                    hexv = val or default or "#FFFFFF"
                    dpg.set_value(item, self.hex_to_rgb(hexv))
            except Exception:
                continue
        # Пикеры элементов: значение + enabled по галочке "Свой цвет"
        for pk, (cb_key, color_key, def_hex) in list(self._color_element_pickers.items()):
            try:
                hexv = self._config_get(color_key, def_hex) or def_hex
                dpg.set_value(pk, self.hex_to_rgb(hexv))
                dpg.configure_item(pk, enabled=bool(self._config_get(cb_key, False)))
            except Exception:
                continue
        # Лейблы хоткей-кнопок (AimbotKey и т.п.)
        for btn, key in list(self._hotkey_btns.items()):
            try:
                dpg.configure_item(btn, label=self._key_label(self._config_get(key, 0)))
            except Exception:
                continue
        # Превью вкладки "Прицел" (если вкладка уже собрана)
        self._redraw_crosshair_preview()
        # Видимость подвкладки "Точка ноускопа" по режиму
        self._update_noscope_panel()
        # Видимость галочки "широкий FOV на 1-м зуме" по снятию чёрноты
        self._update_wide_zoom_panel()
        # ...и блока пользовательских цветов обводки (режим "Пользовательские")
        self._update_glow_panel()
        # Задержка триггера: блоки по режиму + перестройка таблицы "дистанция -> задержка" из профиля
        # (строки таблицы - динамические, в _widget_reg их нет).
        self._update_trigger_delay_panels()
        self._rebuild_delay_rows(self._delay_rows_from_config())
        # Тиммейт-галочки триггера: активность/сброс по профилю
        self._update_trigger_team_panels()

    def _on_toggle_spectators(self, sender, value, user_data=None):
        self._config_set("EnableShowSpectators", bool(value))

    def _on_toggle_active_list(self, sender, value):
        """Мастер-галочка панели "Активные функции". Включение галочкой
        СРАЗУ показывает панель (не ждём мастер-хоткей), выключение прячет.
        Доступ (EnableActiveList) и видимость (ActiveListVisible) - два
        отдельных ключа: хоткей ToggleKey_EnableActiveList (биндится во
        всплывающем попапе галочки, как у остальных функций) переключает
        только видимость.
        """
        on = bool(value)
        self._config_set("EnableActiveList", on)
        self._config_set("ActiveListVisible", on)

    def _on_exit_clicked(self, sender=None, app_data=None, user_data=None):
        """Крестик в заголовке окна: просим главный процесс погасить чит.

        Главный процесс возвращает в игру FOV/вспышку/glow, сохраняет
        конфиг и завершает воркеры (main.py::_clean_exit), затем умирает
        вместе с этим окном. Флаг - через SharedFlags, чтобы не убивать
        Manager-процесс из GUI.
        """
        try:
            if self.flags is not None:
                self.flags["exit_request_ts"] = time.time()
        except Exception as e:
            logutil.debug(f"[gui] exit request failed: {e}")

    def _build_corners(self):
        """Красные уголки-скобки по четырём углам окна проекта.

        Рисуются на ОТДЕЛЬНОМ фронт-слое: фон/титлбар/чёрная панель
        закрывают back-слой, поэтому уголки обязаны быть поверх окна.
        Слой статичный - заполняется один раз, кадры его не пересоздают."""
        if self.corners_dl is None:
            return
        W, H = self.viewport_width, self.viewport_height
        col = self.palette["red_border"]
        faint = (236, 64, 88, 90)
        L = 26
        gap = 5
        # Уголки - СНАРУЖИ окна: само окно ужато на 3 px с каждой стороны (см. build_ui, CORNER_INSET), и
        # его кромка проходит по x/y = 3 и W-3/H-3.
        for (x, y, dx, dy) in ((1, 1, 1, 1),
                               (W - 2, 1, -1, 1),
                               (1, H - 2, 1, -1),
                               (W - 2, H - 2, -1, -1)):
            # Основная Г-скобка (толстая) + тонкая внутренняя параллель:
            # уголок читается на почти чёрном фоне и не выглядит обрезком.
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

    def _build_background(self):
        """Фон вьюпорта: почти чёрный градиент + акцентная линия под титлбаром.

        Рисуется ОДНОЙ текстурой на весь вьюпорт (viewport_drawlist(front=False):
        без клиппинга, в layout окна не участвует). Раньше градиент собирался
        из H полос draw_rectangle по 1px, а линия - из 24 прямоугольников: в
        8-битном цвете шаги квантования образовывали отчётливые полосы, которые
        пользователь видел как "переходы между оттенками" (13.12).
        В текстуре цвет каждого пикселя смешан ordered-дизерингом (64 страты,
        порядок по строкам - латинский квадрат, амплитуда ±0.5 LSB): ступени
        квантования превращаются в мягкий переход, а не в зерно (случайный
        шум ±2/±1 убирали в v8.4.2/v8.4.3 именно за зернистость)."""
        with dpg.viewport_drawlist(front=False) as dl:
            self.bg_dl = dl
            W, H = self.viewport_width, self.viewport_height
            try:
                tag = self._bg_texture(W, H)
                dpg.draw_image(tag, (0, 0), (W, H))
                return
            except Exception as e:
                # Фолбэк: сплошная заливка и линия полосами (без дизеринга),
                # чтобы окно не осталось без фона при сбое текстуры.
                try:
                    logutil.debug(f"[gui] bg texture failed: {e}")
                except Exception:
                    pass
            top = self.palette["bg_top"]
            mid = ((top[0] + 1) // 2, (top[1] + 1) // 2, (top[2] + 1) // 2)
            dpg.draw_rectangle((0, 0), (W, H), color=(0, 0, 0, 0),
                               fill=mid + (255,), thickness=0.0)
            x0, x1, y = 16, W - 16, 36
            lc = self.palette["accent"][:3]
            rc = self.palette["accent_red"][:3]
            for i in range(24):
                t = i / 23.0
                col = (int(round(self.lerp(lc[0], rc[0], t))),
                       int(round(self.lerp(lc[1], rc[1], t))),
                       int(round(self.lerp(lc[2], rc[2], t))), 255)
                dpg.draw_rectangle(
                    (x0 + i * (x1 - x0) / 24.0, y),
                    (x0 + (i + 1) * (x1 - x0) / 24.0 + 1, y + 2),
                    color=(0, 0, 0, 0), fill=col, thickness=0.0)

    def _bg_texture(self, W, H):
        """Текстура фона WxH (RGBA, 0-255) с ordered-дизерингом.

        Цвет пикселя = линейный градиент bg_top->bg_bottom по Y плюс порог
        строки из _dither_row(y) в диапазоне (-0.5, 0.5): при шаге квантования
        1/255 соседние значения перемешиваются в долях, пропорциональных
        дробной части, - граница полосы размывается вместо резкой ступени.

        Акцентная линия под титлбаром (y=36, 2px) запекается в ту же текстуру:
        один draw_image вместо 24 прямоугольников с шагом ~7 единиц цвета.
        Текстура 1:1 с вьюпортом: растяжение фильтровало бы дизеринг.
        """
        top = self.palette["bg_top"]
        bot = self.palette["bg_bottom"]
        acc = self.palette["accent"][:3]
        acc_red = self.palette["accent_red"][:3]
        line_y, line_h = 36, 2
        x0, x1 = 16, W - 16
        clamp = _clamp255

        data = []
        for y in range(H):
            row_thr = _BAYER_THR[y % 8]
            if line_y <= y < line_y + line_h:
                for x in range(W):
                    if not (x0 <= x < x1):
                        data.extend((0, 0, 0, 255))
                        continue
                    t = (x - x0) / float(max(1, x1 - x0 - 1))
                    d = row_thr[x % 8]
                    data.extend((
                        clamp(acc[0] + (acc_red[0] - acc[0]) * t + d),
                        clamp(acc[1] + (acc_red[1] - acc[1]) * t + d),
                        clamp(acc[2] + (acc_red[2] - acc[2]) * t + d),
                        255,
                    ))
                continue
            t = y / float(H - 1)
            rb = top[0] + (bot[0] - top[0]) * t
            gb = top[1] + (bot[1] - top[1]) * t
            bb = top[2] + (bot[2] - top[2]) * t
            # В строке цвет зависит только от x % 8 (сдвиг порога), поэтому
            # считаем 8 вариантов и тайлим их по всей ширине.
            lut = [(clamp(rb + row_thr[c]), clamp(gb + row_thr[c]),
                    clamp(bb + row_thr[c]), 255) for c in range(8)]
            pattern = [lut[x % 8] for x in range(W)]
            for px in pattern:
                data.extend(px)

        tag = dpg.generate_uuid()
        # DPG ждёт НОРМАЛИЗОВАННЫЕ float 0..1 (не байты 0..255): при 0..255 каждое значение > 1 зажималось
        # в 1.0 и вся текстура выходила белой.
        with dpg.texture_registry(show=False):
            dpg.add_static_texture(width=W, height=H,
                                   default_value=[v / 255.0 for v in data],
                                   tag=tag)
        return tag

    def _bind_tab(self, tab, label):
        """Регистрирует вкладку: привязка рамок + карта для колбэка."""
        self._cur_tab = tab
        self._tab_tags.add(tab)
        self._tab_by_label[label] = tab
        if self._active_tab is None:
            self._active_tab = tab
        if self._active_tab is None:
            self._active_tab = tab

    @contextmanager
    def _tab_page(self, label):
        """Страница субвкладки (дизайн v9). Замена dpg.tab: скрытый
        child_window в правой области, видимостью управляет сайдбар.
        Внутри - обычные карточки _tab_card; высота -1 и скролл дают
        поведение прежней вкладки таб-бара."""
        with dpg.child_window(width=-1, height=-1, border=False,
                              show=False) as page:
            self._bind_tab(page, label)
            yield page

    def _setup_categories(self):
        """Группировка вкладок по категориям левой панели. Порядок списка
        задаёт порядок кнопок субвкладок под категорией (дизайн v9)."""
        L = self._tab_by_label.get
        self._cat_tabs = {
            "Стрельба":     [L("Aimbot"), L("Контроль отдачи"), L("Triggerbot")],
            "Визуал":       [L("ESP & Visuals"), L("Цвета"), L("Обводка"),
                             L("Кастомный прицел"), L("Помощник гранат")],
            "Прочее":       [L("Прочее"), L("Бхоп"), L("Оверлей"), L("Активные функции")],
            "Конфигурации": [L("Конфигурации")],
        }
        self._cat_tabs = {c: [t for t in ts if t is not None]
                          for c, ts in self._cat_tabs.items()}
        for cat, tabs in self._cat_tabs.items():
            if tabs and cat not in self._cat_last:
                self._cat_last[cat] = tabs[0]
        self._build_subtab_buttons()

    def _build_subtab_buttons(self):
        """Создать кнопки субвкладок внутри группы своей категории.

        Вызывается один раз после построения всех страниц: страницы уже
        зарегистрированы в _tab_by_label, а группы в сайдбаре - в _cat_subs.
        """
        labels = {tag: label for label, tag in self._tab_by_label.items()}
        for cat, tabs in self._cat_tabs.items():
            container = self._cat_subs.get(cat)
            if container is None:
                continue
            for tab in tabs:
                try:
                    btn = dpg.add_button(
                        label=labels.get(tab, "?"), width=-1, parent=container,
                        callback=self._on_subtab, user_data=(cat, tab))
                except Exception as e:
                    logutil.debug(f"[gui] subtab button failed for {cat}: {e}")
                    continue
                self._sub_buttons[tab] = btn
                if self.sub_off_theme is not None:
                    try:
                        dpg.bind_item_theme(btn, self.sub_off_theme)
                    except Exception:
                        pass
            # Низ группы субвкладок: только здесь нужен визуальный край - ниже пойдёт кнопка следующей
            # категории, и без линии список субвкладок читался как её продолжение.
            try:
                # Расстояние до линии задаёт ItemSpacing темы сайдбара
                # (8 px сверху и снизу) - спейсеры здесь только добавляли.
                dpg.add_separator(parent=container)
            except Exception:
                pass

    def _on_category(self, sender, app_data, user_data):
        self._apply_category(user_data)

    def _on_subtab(self, sender, app_data, user_data):
        """Клик по субвкладке в сайдбаре: показать её страницу."""
        try:
            cat, tab = user_data
        except Exception:
            return
        self._set_active_tab(tab, cat)

    def _set_active_tab(self, tab, cat=None):
        """Показать одну страницу, скрыть остальные, подсветить её кнопку."""
        if tab not in self._tab_tags:
            return
        for t in self._tab_tags:
            try:
                dpg.configure_item(t, show=(t == tab))
            except Exception:
                pass
        for t, btn in self._sub_buttons.items():
            try:
                dpg.bind_item_theme(
                    btn, self.sub_on_theme if t == tab else self.sub_off_theme)
            except Exception:
                pass
        if cat is None:
            for c, tabs in self._cat_tabs.items():
                if tab in tabs:
                    cat = c
                    break
        if cat is not None:
            self._cat_last[cat] = tab
        if tab != self._active_tab:
            self._active_tab = tab
            self._frame_sig = None  # принудительная перерисовка рамок

    def _cat_spacer_h(self, n_subs):
        """Высота спейсера между субвкладками и котом.

        Считается по фактическому числу раскрытых субвкладок (шаг 32px -
        измеренная разница между кнопками), поэтому кот стоит на одном
        месте при любой категории. При n=5 (самая длинная, «Визуал»)
        результат совпадает с прежней формулой «резерв под 5 кнопок»."""
        cat_h = self._cat_h or 144
        # 39: запас под линию внизу суб-группы (расстояния вокруг неё даёт
        # ItemSpacing темы) и нижний отступ.
        subs = 39 + 32 * int(n_subs)
        return max(12, int(self._cat_area_h - self._cat_head_h
                           - subs - cat_h - 24))

    def _apply_category(self, cat):
        """Раскрывает субвкладки категории под её кнопкой, скрывает
        остальные группы, активирует последнюю выбранную в этой категории
        страницу (при старте - первую)."""
        if cat not in self._cat_tabs:
            return
        self._active_cat = cat
        if self._cat_spacer is not None:
            try:
                dpg.configure_item(
                    self._cat_spacer,
                    height=self._cat_spacer_h(len(self._cat_tabs.get(cat, []))))
            except Exception:
                pass
        for c, subs in self._cat_subs.items():
            try:
                dpg.configure_item(subs, show=(c == cat))
            except Exception:
                pass
        for c in self._cat_tabs:
            btn = self._cat_buttons.get(c)
            if btn is not None:
                try:
                    dpg.bind_item_theme(
                        btn, self.cat_on_theme if c == cat else self.cat_off_theme)
                except Exception:
                    pass
        want = self._cat_last.get(cat) or self._cat_tabs[cat][0]
        self._set_active_tab(want, cat)

    def _active_tab_resolved(self):
        """Активная страница (дизайн v9: без таб-бара - значение ведёт
        навигация сайдбара, отдельного опроса виджета нет)."""
        return self._active_tab

    def _register_frame(self, item):
        self._frame_items.append((item, self._cur_tab))

    def _rect_sane(self, rect):
        """Отсекает мусорную геометрию: вырожденную и за пределами вьюпорта."""
        (x0, y0), (x1, y1) = rect
        if (x1 - x0) < 4 or (y1 - y0) < 4:
            return False
        W, H = self.viewport_width, self.viewport_height
        if x1 < -20 or y1 < -20 or x0 > W + 20 or y0 > H + 20:
            return False
        return True

    def _item_rect(self, item):
        """rect карточки (min, max). Два способа: item_state и pos+size."""
        try:
            st = dpg.get_item_state(item)
            mn = st.get("rect_min")
            mx = st.get("rect_max")
            if mn and mx:
                w = mx[0] - mn[0]
                h = mx[1] - mn[1]
                if w > 4 and h > 4:
                    rect = (tuple(mn), tuple(mx))
                    if self._rect_sane(rect):
                        return rect
        except Exception:
            pass
        try:
            pos = dpg.get_item_pos(item)
            size = dpg.get_item_rect_size(item)
            if pos and size and size[0] > 4 and size[1] > 4:
                rect = ((pos[0], pos[1]), (pos[0] + size[0], pos[1] + size[1]))
                if self._rect_sane(rect):
                    return rect
        except Exception:
            pass
        return None

    def _update_cache_status(self):
        """Обновить индикатор кэша карт (раз в 2 с).

        Показывает, сколько карт уже в кэше - на чистой машине это видно
        сразу после первого входа на карту (проверка для пользователей без
        доступа к логам)."""
        if getattr(self, "_cache_status_text", None) is None:
            return
        now = time.time()
        if now - getattr(self, "_cache_status_ts", 0.0) < 2.0:
            return
        self._cache_status_ts = now
        try:
            from features import radar as _radar_mod
            n, cur, cur_ok = _radar_mod.cache_status()
            _txt = "Карт в кэше: %d" % n
            if cur:
                _txt += " | %s: %s" % (cur, "есть" if cur_ok else "строится")
            dpg.set_value(self._cache_status_text, _txt)
        except Exception:
            pass

    def _update_grenade_status(self):
        """Индикатор помощника гранат: есть ли геометрия карты (раз в 2 с).

        Без BVH дуга рисуется, но точки приземления нет - так и пишем,
        чтобы отсутствие метки не выглядело поломкой."""
        if getattr(self, "_grenade_cache_text", None) is None:
            return
        now = time.time()
        if now - getattr(self, "_grenade_status_ts", 0.0) < 2.0:
            return
        self._grenade_status_ts = now
        try:
            from features.bvh.map_loader import LOADER
            bvh = LOADER.current_bvh()
            name = getattr(LOADER, "map_name", None)
        except Exception:
            bvh, name = None, None
        if bvh is not None:
            txt = "загружена%s - отскоки и детонация считаются" % (
                (" (%s)" % name) if name else "")
        else:
            txt = "нет кэша карты - только плоский пол (без стен и отскоков)"
        try:
            dpg.set_value(self._grenade_cache_text, txt)
        except Exception:
            pass

    def _update_frames(self):
        """Красные рамки карточек АКТИВНОЙ вкладки. frames_dl - фронт-слой.
        Только активная вкладка, дедуп совпадающих rect, принудительная
        перерисовка при смене вкладки."""
        if self.frames_dl is None:
            return
        active = self._active_tab_resolved()
        if active != self._active_tab:
            self._active_tab = active
            self._frame_sig = None
        items = [it for (it, tab) in self._frame_items if tab == active]
        sig = []
        for it in items:
            r = self._item_rect(it)
            if r is not None and r not in sig:
                sig.append(r)
        if sig == self._frame_sig:
            return
        self._frame_sig = sig
        try:
            dpg.delete_item(self.frames_dl, children_only=True)
        except Exception as e:
            # Неудаённое удаление = накопление прямоугольников: пропуск цикла
            logutil.debug(f"[gui] frames clear failed: {e}")
            return
        # Смещение рамок на позицию правой области (таб-бар): локальные rect карточек считаются от неё, на
        # фронт-слое вьюпорта без поправки рамки рисовались прижатыми к левому краю окна…
        try:
            ra_pos = dpg.get_item_pos(getattr(self, "_right_area", None))
        except Exception:
            ra_pos = (0, 0)
        # v9: карточки теперь лежат в child_window страницы субвкладки (раньше - прямо в табе). Позиция
        # страницы тоже относительная, добавляем её, иначе рамки съезжают на отступ страницы.
        try:
            pg = dpg.get_item_pos(active)
            ra_pos = (ra_pos[0] + pg[0], ra_pos[1] + pg[1])
        except Exception:
            pass
        try:
            rp = dpg.get_item_pos(ROOT_TAG)
            ra_pos = (ra_pos[0] + rp[0], ra_pos[1] + rp[1])
        except Exception:
            pass
        for (x0, y0), (x1, y1) in sig:
            dpg.draw_rectangle(
                (x0 + ra_pos[0], y0 + ra_pos[1]), (x1 + ra_pos[0], y1 + ra_pos[1]),
                color=self.palette["red_border"],
                thickness=1.0,
                parent=self.frames_dl,
            )

    # --- Hover-попап тоггл-хоткеев ---
    # Наведение на галочку зарегистрированной функции -> маленькое окно справа от курсора: подпись
    # функции, кнопка-бинд (пишет ToggleKey_<фича>), сброс. Позиция от координат мыши.

    def _build_hover_popup(self):
        with dpg.window(
            autosize=True,
            no_move=True,
            no_resize=True,
            no_title_bar=True,
            no_close=True,
            no_collapse=True,
            no_saved_settings=True,
            show=False,
        ) as popup:
            self._hover_title = dpg.add_text("", color=self.palette["text_muted"])
            self._hover_desc = dpg.add_text(
                "", color=self.palette["text_subtle"], wrap=250, show=False)
            self._hover_spacer = dpg.add_spacer(height=2)
            self._hover_bind_btn = dpg.add_button(
                label=self._key_label(0),
                width=190,
                callback=self.keybind_use,
            )
            self._hover_reset_btn = dpg.add_button(
                label="Сброс",
                width=190,
                callback=self._hover_reset,
            )
        try:
            dpg.bind_item_theme(popup, self.popup_theme)
        except Exception:
            pass
        self._hover_popup = popup

    def _hover_reset(self, sender=None, app_data=None, user_data=None):
        key = self._hover_current_key
        if not key:
            return
        kname = toggle_registry.toggle_key_name(key)
        self._config_set(kname, 0)
        try:
            dpg.configure_item(self._hover_bind_btn, label=self._key_label(0))
        except Exception:
            pass

    def _update_hover_popup(self):
        if self._hover_popup is None or not self._hover_rows:
            return
        now = time.time()
        try:
            mx, my = dpg.get_mouse_pos(local=False)
        except Exception:
            return

        # Зажатая кнопка мыши: попап полностью замирает.
        try:
            if dpg.is_mouse_button_down(0):
                if self._hover_open_key is not None:
                    self._hover_linger = now + 0.35
                return
        except Exception:
            pass

        hovered = None
        for row in self._hover_rows:
            try:
                st = dpg.get_item_state(row[0])
                if st and st.get("hovered"):
                    hovered = row
                    break
            except Exception:
                continue

        inside_popup = False
        if self._hover_open_key is not None:
            try:
                if dpg.is_item_shown(self._hover_popup):
                    w, h = dpg.get_item_rect_size(self._hover_popup)
                    px, py = dpg.get_item_pos(self._hover_popup)
                    inside_popup = (px <= mx < px + max(w, 10)) and (py <= my < py + max(h, 10))
            except Exception:
                pass

        if now > self._hover_linger:
            self._hover_clicked_close = False

        if hovered is not None:
            _item, key, label, bindable = hovered
            self._hover_target_rect = self._item_rect(_item)
            if self._hover_open_key != key:
                self._hover_open_key = key
                self._hover_current_key = key if bindable else None
                self._hover_show_at = now + 1.0
                desc = toggle_registry.DESCRIPTIONS.get(key, "")
                # Пояснения живут в попапе у курсора, а не в карточке: раньше для строк с биндом описание
                # скрывалось, теперь показывается всегда - интерфейс настроек остаётся чистым.
                show_desc = bool(desc)
                try:
                    dpg.set_value(self._hover_title, label)
                    dpg.set_value(self._hover_desc, desc)
                    dpg.configure_item(self._hover_desc, show=show_desc)
                    dpg.configure_item(self._hover_spacer, show=bindable)
                    dpg.configure_item(self._hover_bind_btn, show=bindable)
                    dpg.configure_item(self._hover_reset_btn, show=bindable)
                    if bindable:
                        kname = toggle_registry.toggle_key_name(key)
                        dpg.configure_item(
                            self._hover_bind_btn,
                            user_data=kname,
                            label=self._key_label(self._config_get(kname, 0)),
                        )
                except Exception:
                    pass
            self._hover_linger = now + 0.35
        elif inside_popup:
            self._hover_linger = now + 0.35
        elif now > self._hover_linger and self._hover_open_key is not None:
            self._hover_open_key = None
            self._hover_current_key = None
            self._hover_show_at = 0.0
            self._hover_target_rect = None
            self._hover_clicked_close = False
            try:
                dpg.configure_item(self._hover_popup, show=False)
            except Exception:
                pass

        if self._hover_open_key is not None and not inside_popup:
            if self._hover_show_at > 0.0 and now >= self._hover_show_at:
                if not dpg.is_item_shown(self._hover_popup):
                    try:
                        r = self._hover_target_rect
                        if r is not None:
                            (x0, y0), (x1, y1) = r
                            px = min(x1 + 8, self.viewport_width - self.CORNER_INSET - 272)
                            py = max(4, min(y0, self.viewport_height - 240))
                            dpg.set_item_pos(self._hover_popup, (px, py))
                        else:
                            px = min(mx + 14, self.viewport_width - self.CORNER_INSET - 272)
                            py = max(4, min(my - 10, self.viewport_height - 240))
                            dpg.set_item_pos(self._hover_popup, (px, py))
                        dpg.configure_item(self._hover_popup, show=True)
                        # Не фокусим попап, чтобы текст функций не оказывался сверху при клике по чекбоксу
                    except Exception:
                        pass

    def _cat_texture_build(self):
        """Белый пиксельный кот: CAT_MATRIX (W x H символов) -> RGBA-текстура
        W*scale x H*scale в ближайшем соседе (без сглаживания пикселей).
        scale подбирается так, чтобы ширина не вылезала за контент панели.
        Возвращает (data, tag, w_px, h_px)."""
        try:
            n = len(CAT_MATRIX)                       # высота в "пикселях"
            w = max(len(r) for r in CAT_MATRIX)       # ширина в "пикселях"
            rows = [r.ljust(w, ".")[:w] for r in CAT_MATRIX]
            scale = max(3, min(9, (self.sidebar_w - 24) // w))
            data = []
            for y in range(n * scale):
                ry = y // scale
                row = rows[ry]
                for x in range(w * scale):
                    rx = x // scale
                    on = rx < len(row) and row[rx] == "#"
                    # Важно: плоский список чисел, а НЕ список кортежей: список кортежей в этой сборке DPG роняет
                    # рендер на уровне C (ACCESS_VIOLATION). int 0..255 - работает.
                    data.extend((255, 255, 255, 255) if on else (0, 0, 0, 0))
            tag = dpg.generate_uuid()
            with dpg.texture_registry(show=False):
                dpg.add_static_texture(
                    width=w * scale, height=n * scale,
                    default_value=data, tag=tag)
            return data, tag, w * scale, n * scale
        except Exception:
            return None, None, 0, 0

    def build_ui(self):
        self._build_background()
        with dpg.viewport_drawlist(front=True) as fdl:
            self.frames_dl = fdl
        # Уголки окна - отдельный статичный фронт-слой (см. _build_corners).
        with dpg.viewport_drawlist(front=True) as cdl:
            self.corners_dl = cdl
        self._build_corners()

        # Текстура пиксельного кота (белый, без сглаживания - ближайший
        # сосед: масштаб подбирается в _cat_texture_build)
        self._cat_tex_data, self._cat_tex_tag, self._cat_w, self._cat_h = \
            self._cat_texture_build()

        with dpg.window(
            label="NERON_CAT - developed by Releotkamaza",
            pos=(self.CORNER_INSET, self.CORNER_INSET),
            width=self.viewport_width - 2 * self.CORNER_INSET,
            height=self.viewport_height - 2 * self.CORNER_INSET,
            no_move=True,
            no_resize=True,
            no_close=False,
            no_collapse=True,
            # no_bring_to_front_on_focus: клик по любому элементу окна (чекбокс, ползунок) НЕ поднимает
            # главное окно над hover-попапом.
            no_bring_to_front_on_focus=True,
            tag=ROOT_TAG,
            on_close=self._on_exit_clicked,
        ) as root:
            self.root_window = root
            try:
                dpg.bind_item_theme(root, self.root_theme)
            except Exception:
                pass

            with dpg.group(horizontal=True, horizontal_spacing=0):
                # --- Чёрная панель категорий слева ---
                with dpg.child_window(
                    width=self.sidebar_w,
                    height=-1,
                    border=False,
                    no_scrollbar=True,
                ) as sb:
                    self._sidebar = sb
                    dpg.bind_item_theme(sb, self.sidebar_theme)
                    with dpg.group():
                        for cat in ("Стрельба", "Визуал", "Прочее", "Конфигурации"):
                            b = dpg.add_button(
                                label=cat, width=-1,
                                callback=self._on_category, user_data=cat)
                            self._cat_buttons[cat] = b
                            if self.cat_off_theme is not None:
                                dpg.bind_item_theme(b, self.cat_off_theme)
                            # Группа субвкладок ЭТОЙ категории: кнопки в неё добавит _build_subtab_buttons, видимость - только
                            # у раскрытой категории (_apply_category).
                            with dpg.group(indent=14) as subg:
                                self._cat_subs[cat] = subg
                    # Кот прижат к низу панели: панель фиксированной высоты, категории - сверху, между ними spacer.
                    # Вправо на 16px: (ширина панели 160 - кот 128) / 2 - кот по центру.
                    pad = 14
                    cat_h = self._cat_h or 144
                    head = 4 * 34 + 3 * 8 + pad          # 4 кнопки + спейсинги
                    # Резерв под раскрытые субвкладки считается не «по самой длинной категории», а по фактическому
                    # числу кнопок активной категории: иначе кот уезжал вверх/вниз на 32px за каждую…
                    self._cat_head_h = head
                    self._cat_area_h = self.viewport_height - 61
                    self._cat_spacer = dpg.add_spacer(
                        height=self._cat_spacer_h(
                            len(self._cat_tabs.get(self._active_cat, []))))
                    if self._cat_tex_tag is not None:
                        with dpg.group(horizontal=True):
                            dpg.add_spacer(width=16)
                            dpg.add_image(self._cat_tex_tag,
                                          width=self._cat_w, height=self._cat_h)

                # --- Правая область: страница активной субвкладки ---
                with dpg.child_window(
                    width=-1,
                    height=-1,
                    border=False,
                ) as right_area:
                    self._right_area = right_area
                    # Порядок построения = порядок субвкладок внутри категорий (см. _setup_categories). Каждая
                    # страница - скрытый child_window; горизонтального таб-бара нет.
                    self._build_tab_aimbot()
                    self._build_tab_recoil()
                    self._build_tab_triggerbot()
                    self._build_tab_visuals()
                    self._build_tab_colors()
                    self._build_tab_glow()
                    self._build_tab_crosshair()
                    self._build_tab_grenade()
                    self._build_tab_misc()
                    self._build_tab_bhop()
                    self._build_tab_overlay()
                    self._build_tab_active_list()
                    self._build_tab_configs()

        self._setup_categories()
        self._apply_category(self._active_cat)
        self._build_hover_popup()

    def _tab_card(self, title, subtitle=None):
        with dpg.child_window(
            width=-1,
            autosize_y=True,
            no_scrollbar=True,
            border=True
        ) as container:
            try:
                dpg.bind_item_theme(container, self.sep_theme)
            except Exception:
                pass
            self._register_frame(container)
            with dpg.group(horizontal=True, parent=container) as _rowhdr:
                dpg.add_spacer(width=12)
                header = dpg.add_group()
                dpg.add_text(title, color=self.palette["card_title"], parent=header)
                if subtitle:
                    dpg.add_text(
                        subtitle,
                        color=self.palette["text_subtle"],
                        parent=header
                    )
            dpg.add_separator(parent=container)
            dpg.add_spacer(height=10, parent=container)
            with dpg.group(horizontal=True, parent=container) as _rowbody:
                dpg.add_spacer(width=12)
                content = dpg.add_group()
        return content

    def _build_tab_aimbot(self):
        with self._tab_page("Aimbot") as tab:
            self._bind_tab(tab, "Aimbot")
            card = self._tab_card("Настройки Aimbot'а", "Облегчение наведения на противников.")
            self._config_checkbox("Включение Aimbot'а", "EnableAimbot", parent=card)
            self._config_hotkey("Aimbot Hotkey", "AimbotKey", parent=card)
            dpg.add_spacer(height=6, parent=card)
            dpg.add_separator(parent=card)
            dpg.add_spacer(height=6, parent=card)
            self._config_checkbox("Проверка на тиммейта##Aimbot", "EnableAimbotTeamCheck", parent=card)
            self._config_checkbox("Проверка на видимость", "EnableAimbotVisibilityCheck", parent=card)
            self._config_checkbox("Отображение FOV'а aim'а", "EnableAimFovCircle", parent=card)
            self._config_slider_int("Aimbot FOV", "AimbotFOV", 90, 50, 200, parent=card)
            self._config_slider_int("Плавность наведения", "AimbotSmoothing", 4, 1, 10, parent=card)
            self._config_slider_float("Чувствительность мыши (запасная)", "AimbotSensitivity", 1.0, 0.1, 100.0, parent=card, format="%.2f")
            self._config_checkbox("Предсказание (на основе скорости)", "EnableAimbotPrediction", parent=card)
            self._config_combo_map("Позиция Aim'а", "AimPosition",
                                   [("Голова", "Head"), ("Шея", "Neck"),
                                    ("Торс", "Torso"), ("Ноги", "Leg")],
                                   "Head", parent=card)

            dpg.add_spacer(height=6, parent=card)
            dpg.add_separator(parent=card)
            dpg.add_spacer(height=6, parent=card)
            # Хуманизация всегда включена; автострельбы здесь нет - она
            # вынесена в отдельную вкладку Triggerbot.
            dpg.add_text("Хуманизация aim'а", parent=card)
            self._config_slider_float("Шанс промаха/доводки", "AimbotOvershootChance", 0.15, 0.0, 0.5, parent=card, format="%.2f")
            self._config_slider_float("Дрожание aim'а", "AimbotTremor", 0.06, 0.0, 0.5, parent=card, format="%.2f")
            self._config_slider_float("Изгиб траектории («ветер»)", "AimbotWind", 0.35, 0.0, 2.0, parent=card, format="%.2f")

    def _build_tab_visuals(self):
        with self._tab_page("ESP & Visuals") as tab:
            self._bind_tab(tab, "ESP & Visuals")
            card = self._tab_card("ESP & Visuals", "Настройки ESP и вывода информации.")
            with dpg.group(horizontal=True, horizontal_spacing=14,
                           parent=card) as _esp_toprow:
                self._esp_master_cb = self._config_checkbox(
                    "Включение ESP", "EnableESP", default=True,
                    parent=_esp_toprow)
                self._esp_editor_btn = dpg.add_button(
                    label="Редактор положения…",
                    callback=self._open_esp_layout_editor)
            dpg.add_spacer(height=6, parent=card)

            with dpg.group(horizontal=True, horizontal_spacing=18, parent=card):
                # Колонки от content_w (ширина окна минус панель категорий): левая чуть шире самого широкого
                # элемента (189px), правая растягивается на остаток (width=-1).
                left_col = dpg.add_group()
                right_col = dpg.add_group()

                dpg.add_text("Рендер", color=self.palette["text_muted"], parent=left_col)
                # Один вертикальный столбец: child_window клипает лейблы по правой кромке, горизонтальный сплит
                # внутри колонки оставлял правому подстолбцу ~160px - длинные лейблы обрезались.
                self._config_checkbox("Скелет", "EnableESPSkeletonRendering", parent=left_col)
                self._config_checkbox("Рамка", "EnableESPBoxRendering", parent=left_col)
                self._config_checkbox("Проверка на видимость", "ESP_VisibleCheckBox", parent=left_col)
                self._config_checkbox("Трейсеры", "EnableESPTracerRendering", parent=left_col)
                self._config_checkbox("Проверка на тиммейта", "EnableESPTeamCheck", parent=left_col)
                # C4 на земле - мировая иконка по проекции C4, а не слот у
                # бокса игрока: ей место в «Рендере», а не в «Текстах и иконках».
                self._config_checkbox("C4 на земле", "EnableESPBombGround",
                                      parent=left_col)

                dpg.add_text("Элементы", color=self.palette["text_muted"], parent=right_col)

                # Структура (v2.7): слева - тексты/иконки, справа ОТДЕЛЬНЫЙ столбец полос (HP/броня/патроны), а
                # ПОД ними - синхронизация с HP.
                with dpg.group(horizontal=True, horizontal_spacing=24,
                               parent=right_col) as _esp_twocol:
                    with dpg.group() as _esp_labels:
                        dpg.add_text("Тексты и иконки",
                                     color=self.palette["text_muted"])
                        self._config_checkbox("Имя", "EnableESPNameText",
                                              parent=_esp_labels)
                        self._config_checkbox("Оружие", "EnableESPWeaponText",
                                              parent=_esp_labels)
                        self._config_checkbox("Дистанция", "EnableESPDistanceText",
                                              parent=_esp_labels)
                        self._config_checkbox("Вывод HP", "EnableESPHealthText",
                                              parent=_esp_labels)
                        self._config_checkbox("Вывод брони", "EnableESPArmorText",
                                              parent=_esp_labels)
                        self._config_checkbox("Вывод патронов", "EnableESPAmmoText",
                                              parent=_esp_labels)
                        self._config_checkbox("Иконка бомбы", "EnableESPBombCarrier",
                                              parent=_esp_labels)
                        self._config_checkbox("В прицеле", "EnableESPScoped",
                                              parent=_esp_labels)
                    with dpg.group() as _esp_bars_col:
                        dpg.add_text("Полосы", color=self.palette["text_muted"])
                        self._config_checkbox("Полоса HP",
                                              "EnableESPHealthBarRendering",
                                              parent=_esp_bars_col)
                        self._config_checkbox("Полоса брони",
                                              "EnableESPArmorBarRendering",
                                              parent=_esp_bars_col)
                        self._config_checkbox("Полоса патронов",
                                              "EnableESPAmmoBarRendering",
                                              parent=_esp_bars_col)
                        dpg.add_spacer(height=8)
                        dpg.add_text("Синхронизация",
                                     color=self.palette["text_subtle"])
                        self._config_checkbox("Скелет — цвет по HP",
                                              "ESP_HealthSyncSkeleton",
                                              default=True, parent=_esp_bars_col)
                        self._config_checkbox("Полоса HP — цвет по HP",
                                              "ESP_HealthSyncBar",
                                              default=True, parent=_esp_bars_col)
                        self._config_checkbox("Полоса брони — цвет по броне",
                                              "ESP_ArmorSyncBar",
                                              default=True, parent=_esp_bars_col)
                        self._config_checkbox("Полоса патронов — цвет по патронам",
                                              "ESP_AmmoSyncBar",
                                              default=True, parent=_esp_bars_col)

                # Слайдеры толщины вынесены из правой колонки в отдельный блок на всю ширину карточки (дизайн
                # v8.1): в правой колонке им не хватало ширины - слайдер «Экстраполяция ESP (мс)» с…

            # Пункт 2 (13.12): блок «Толщина линий» раньше отделялся spacer(6)+separator+spacer(6) - 16px
            # пустоты ради одной линии.
            dpg.add_spacer(height=4, parent=card)
            dpg.add_separator(parent=card)
            dpg.add_spacer(height=4, parent=card)
            dpg.add_text("Толщина линий", color=self.palette["text_muted"], parent=card)

            s1 = self._config_slider_float("Размер скелета", "ESP_SkeletonThicknessScale", 1.0, 0.6, 2.0, parent=card)
            s2 = self._config_slider_float("Размер рамки", "ESP_BoxThicknessScale", 1.0, 0.6, 2.0, parent=card)
            s3 = self._config_slider_float("Толщина полосы HP", "ESP_HealthBarThicknessScale", 1.0, 0.6, 1.6, parent=card)
            s4 = self._config_slider_float("Толщина трейсеров", "ESP_TracerThickness", 1.5, 0.5, 4.0, parent=card, format="%.1f")
            s5 = self._config_slider_int("Экстраполяция ESP (мс)", "ESP_ExtrapolateMs", 0, 0, 30, parent=card)
            # Бары слайдеров фиксированной ширины: лейбл справа не входит в
            # ширину бара (item rect = width + ~162px для самой широкой).
            for s in (s1, s2, s3, s4, s5):
                try:
                    dpg.configure_item(s, width=250)
                except Exception:
                    pass
            dpg.add_spacer(height=8, parent=card)

    # --- Редактор положения ESP ---
    # Окно редактора - отдельный процесс (GUI/esp_layout_editor.py): DPG 2.3.1 держит один viewport на
    # процесс, а GUI-процесс ещё и daemon (своих детей иметь не может).

    def _open_esp_layout_editor(self, sender=None, app_data=None,
                                user_data=None):
        if self.flags is None:
            return
        try:
            self.flags["esp_editor_req"] = time.time()
        except Exception as e:
            logutil.debug(f"[gui] esp editor req: {e}")

    def _build_tab_triggerbot(self):
        with self._tab_page("Triggerbot") as tab:
            self._bind_tab(tab, "Triggerbot")
            card = self._tab_card("Triggerbot", "Автоматический выстрел при наведении на врага.")
            # Список режимов - единый источник в toggle_registry.TOGGLE_CYCLE
            # (там же логика хоткей-переключения "Выкл" <-> последний режим).
            self._trigger_enable_cb = self._config_combo(
                "Triggerbot", "TriggerbotMode",
                list(toggle_registry.TOGGLE_CYCLE["TriggerbotMode"]), "SadraKhorami",
                parent=card)
            # Режимы названы авторскими мемами - показываем, что каждый делает.
            for _mode in toggle_registry.TOGGLE_CYCLE["TriggerbotMode"]:
                dpg.add_text(toggle_registry.TRIGGERBOT_MODE_LABELS.get(_mode, _mode),
                             color=self.palette["text_subtle"], parent=card)
            dpg.add_spacer(height=6, parent=card)
            dpg.add_separator(parent=card)
            dpg.add_spacer(height=6, parent=card)
            # Тиммейт-проверки триггера (2026-10-19) - ДВЕ независимые галочки, не зависят от режима: "Не
            # стрелять по тиммейтам" - отсев цели/кандидатов по команде (EnableTriggerbotTeamCheck)…
            cb_team = self._config_checkbox(
                "Не стрелять по тиммейтам", "EnableTriggerbotTeamCheck",
                default=True, parent=card)
            self._trigger_team_cb = cb_team
            self._register_hover(cb_team, "EnableTriggerbotTeamCheck",
                                 "Не стрелять по тиммейтам", bindable=False)
            cb_teamx = self._config_checkbox(
                "Не стрелять, если в прицеле тиммейт",
                "EnableTriggerbotCrosshairTeamCheck",
                default=True, parent=card)
            self._trigger_crosshair_team_cb = cb_teamx
            self._register_hover(cb_teamx, "EnableTriggerbotCrosshairTeamCheck",
                                 "Не стрелять, если в прицеле тиммейт",
                                 bindable=False)
            cb_ground = self._config_checkbox("Проверка на полёт", "TriggerbotRequireGround", default=True, parent=card)
            self._register_hover(cb_ground, "TriggerbotRequireGround",
                                 "Проверка на полёт", bindable=False)
            # Проверка на видимость (учитывает дым) — включена по умолчанию.
            # Аналогична ESP_VisibleCheckBox / EnableAimbotVisibilityCheck.
            cb_vis = self._config_checkbox("Проверка на видимость", "EnableTriggerbotVisibilityCheck", default=True, parent=card)
            self._register_hover(cb_vis, "EnableTriggerbotVisibilityCheck",
                                 "Не стрелять в врагов за дымом (серверная маска + локальный расчёт купола)", bindable=False)
            self._config_slider_float("Проверка скорости (стрельба при скорости ниже)", "TriggerbotSpeedThreshold", 5.0, 0.0, 200.0, parent=card, format="%.1f")
            # Задержка между выстрелами (мин. интервал), мс. 2026-10-19: числовое поле ввода вместо ползунка
            # (юзер: «ползунком неудобно, вводом проще»); ключ и диапазон 0..5000 те же.
            self._config_input_float("Задержка между выстрелами, мс", "TriggerbotShotDelayMs",
                                     400.0, 0.0, 5000.0, parent=card, format="%.0f")

            # --- Задержка срабатывания ---
            dpg.add_spacer(height=6, parent=card)
            dpg.add_separator(parent=card)
            dpg.add_spacer(height=6, parent=card)
            dpg.add_text("Задержка срабатывания", color=self.palette["text_muted"], parent=card)
            self._trigger_delay_mode_cb = self._config_combo_map(
                "Режим задержки", "TriggerbotDelayMode", DELAY_MODE_ITEMS,
                DELAY_MODE_DISTANCE, parent=card)

            # Панель "Статическая": один ползунок 0..500 мс.
            with dpg.group(parent=card) as panel_static:
                self._delay_panel_static = panel_static
                self._config_slider_float("Задержка, мс", "TriggerbotDelayStatic",
                                          50.0, DELAY_MS_MIN, DELAY_MS_MAX,
                                          parent=panel_static, format="%.0f")

            # Панель "Рандомная из промежутка": два поля (мин/макс), мс.
            with dpg.group(parent=card) as panel_range:
                self._delay_panel_range = panel_range
                self._config_input_float("Минимальная задержка, мс", "TriggerbotDelayMin",
                                         10.0, DELAY_MS_MIN, DELAY_MS_MAX,
                                         parent=panel_range, format="%.0f")
                self._config_input_float("Максимальная задержка, мс", "TriggerbotDelayMax",
                                         30.0, DELAY_MS_MIN, DELAY_MS_MAX,
                                         parent=panel_range, format="%.0f")

            # Панель "Рандомная от расстояния": таблица диапазонов
            # (дистанция -> задержка) + динамические строки (+/-).
            with dpg.group(parent=card) as panel_table:
                self._delay_panel_table = panel_table
                dpg.add_text("Диапазоны: расстояние (юниты) -> задержка (мс)",
                             color=self.palette["text_subtle"], parent=panel_table)
                self._delay_table_id = dpg.add_table(
                    header_row=True,
                    borders_innerH=True,
                    borders_outerH=True,
                    borders_innerV=True,
                    borders_outerV=True,
                    no_saved_settings=True,
                    parent=panel_table,
                )
                # Колонки: 4 поля + кнопка "-". Ширины подобраны так, чтобы заголовки и значения НЕ обрезались
                # (значения вводятся в поля без кнопок шага, см. _add_delay_row: step=0).
                dpg.add_table_column(label="Расст. от", init_width_or_weight=100,
                                     width_fixed=True, parent=self._delay_table_id)
                dpg.add_table_column(label="Расст. до", init_width_or_weight=100,
                                     width_fixed=True, parent=self._delay_table_id)
                dpg.add_table_column(label="Задержка от, мс", init_width_or_weight=128,
                                     width_fixed=True, parent=self._delay_table_id)
                dpg.add_table_column(label="Задержка до, мс", init_width_or_weight=128,
                                     width_fixed=True, parent=self._delay_table_id)
                dpg.add_table_column(label="", init_width_or_weight=36,
                                     width_fixed=True, parent=self._delay_table_id)
                # Тема таблицы: шапка и сетка в цветах окна (иначе DPG рисует
                # дефолтную серую плашку, чуждую стилю). Дальше по коду - строки.
                with dpg.theme() as self._delay_table_theme:
                    with dpg.theme_component(dpg.mvAll):
                        dpg.add_theme_color(dpg.mvThemeCol_TableHeaderBg,
                                            self.palette["frame"])
                        dpg.add_theme_color(dpg.mvThemeCol_TableBorderStrong,
                                            self.palette["separator"])
                        dpg.add_theme_color(dpg.mvThemeCol_TableBorderLight,
                                            (52, 40, 88, 110))
                        dpg.add_theme_color(dpg.mvThemeCol_TableRowBg, (0, 0, 0, 0))
                        dpg.add_theme_color(dpg.mvThemeCol_TableRowBgAlt, (0, 0, 0, 0))
                        dpg.add_theme_style(dpg.mvStyleVar_CellPadding, 6, 4)
                dpg.bind_item_theme(self._delay_table_id, self._delay_table_theme)
                # Строки таблицы строятся из конфига (ниже), затем кнопка "+"
                # сразу после последнего ряда.
                self._rebuild_delay_rows(self._delay_rows_from_config())
                dpg.add_spacer(height=4, parent=panel_table)
                dpg.add_button(label="+##trigger_delay_row_add",
                               width=140, parent=panel_table,
                               callback=self._on_delay_row_add)
            self._update_trigger_delay_panels()

    # --- Triggerbot: таблица задержек по расстоянию ---

    @staticmethod
    def _delay_rows_from_config_values(raw):
        """Нормализует TriggerbotDelayTable в список [d0, d1, ms0, ms1].
        Строки битые/неполные отбрасываются; границы упорядочиваются."""
        rows = []
        if not isinstance(raw, (list, tuple)):
            return rows
        for item in raw:
            if not isinstance(item, (list, tuple)) or len(item) < 4:
                continue
            try:
                d0 = max(0.0, float(item[0]))
                d1 = max(0.0, float(item[1]))
                ms0 = max(DELAY_MS_MIN, min(DELAY_MS_MAX, float(item[2])))
                ms1 = max(DELAY_MS_MIN, min(DELAY_MS_MAX, float(item[3])))
            except (TypeError, ValueError):
                continue
            if d0 > d1:
                d0, d1 = d1, d0
            if ms0 > ms1:
                ms0, ms1 = ms1, ms0
            rows.append([d0, d1, ms0, ms1])
        return rows

    def _delay_rows_from_config(self):
        raw = self._config_get("TriggerbotDelayTable", None)
        if raw is None:
            # Первый запуск без ключа в конфиге: дефолт таблицы.
            raw = DELAY_TABLE_DEFAULT
        return self._delay_rows_from_config_values(raw)

    def _add_delay_row(self, values, record_to=None):
        """Создаёт строку таблицы задержек. values = [d0, d1, ms0, ms1].
        record_to - если задан, запись строки пишется в этот список (при
        перестройке из конфига); иначе - в self._delay_rows."""
        if self._delay_table_id is None:
            return None
        rec = {"row": None, "cells": []}
        # step=0.0 -> DPG НЕ рисует кнопки "-"/"+" внутри поля (при шаге != 0 они съедали ширину и
        # обрезали число, путая с кнопкой удаления строки).
        cells_spec = (
            (0, DELAY_DIST_MAX, 88.0),   # дистанция от
            (0, DELAY_DIST_MAX, 88.0),   # дистанция до
            (DELAY_MS_MIN, DELAY_MS_MAX, 112.0),  # задержка от
            (DELAY_MS_MIN, DELAY_MS_MAX, 112.0),  # задержка до
        )
        with dpg.table_row(parent=self._delay_table_id) as row_id:
            rec["row"] = row_id
            for i, (lo, hi, col_w) in enumerate(cells_spec):
                cell = dpg.add_input_float(
                    default_value=float(values[i]),
                    min_value=lo, max_value=hi,
                    min_clamped=True, max_clamped=True,
                    step=0.0, format="%.0f", width=col_w,
                    callback=self._on_delay_row_change,
                    user_data=rec,
                )
                rec["cells"].append(cell)
            dpg.add_button(label="-", width=26,
                           callback=self._on_delay_row_delete, user_data=rec)
            rec["btn"] = dpg.get_item_children(row_id, 1)[-1]
        (self._delay_rows if record_to is None else record_to).append(rec)
        return rec

    def _rebuild_delay_rows(self, values):
        """Полная перестройка строк таблицы задержек по значениям из конфига
        (применение профиля). Пользовательские виджеты пересоздаются."""
        if self._delay_table_id is None:
            return
        for rec in list(self._delay_rows):
            try:
                dpg.delete_item(rec["row"])
            except Exception:
                pass
        self._delay_rows = []
        for row in values:
            self._add_delay_row(row)

    def _delay_table_values(self):
        """Текущее содержимое таблицы (порядок строк = визуальный) как
        список [d0, d1, ms0, ms1]."""
        values = []
        for rec in self._delay_rows:
            try:
                vals = [float(dpg.get_value(c)) for c in rec["cells"]]
            except Exception:
                continue
            vals[0] = max(0.0, vals[0])
            vals[1] = max(0.0, vals[1])
            vals[2] = max(DELAY_MS_MIN, min(DELAY_MS_MAX, vals[2]))
            vals[3] = max(DELAY_MS_MIN, min(DELAY_MS_MAX, vals[3]))
            values.append(vals)
        return values

    def _save_delay_table(self):
        self._config_set("TriggerbotDelayTable", self._delay_table_values())

    def _on_delay_row_change(self, sender, app_data, user_data):
        self._save_delay_table()

    def _on_delay_row_delete(self, sender, app_data, user_data):
        rec = user_data
        try:
            self._delay_rows.remove(rec)
        except ValueError:
            pass
        try:
            dpg.delete_item(rec["row"])
        except Exception:
            pass
        self._save_delay_table()

    def _on_delay_row_add(self, sender, app_data, user_data):
        # Новая строка продолжает таблицу: её начало = конец последней.
        if self._delay_rows:
            try:
                last = [float(dpg.get_value(c)) for c in self._delay_rows[-1]["cells"]]
                d0 = max(0.0, last[1])
            except Exception:
                d0 = 0.0
        else:
            d0 = 0.0
        d1 = min(DELAY_DIST_MAX, d0 + 250.0) if d0 < DELAY_DIST_MAX else DELAY_DIST_MAX
        self._add_delay_row([d0, d1, 10.0, 20.0])
        self._save_delay_table()

    def _update_trigger_delay_panels(self):
        """Видимость блоков задержки: ползунок / поля мин-макс / таблица
        по расстоянию. Как _update_noscope_panel/_update_glow_panel."""
        try:
            mode = str(self._config_get("TriggerbotDelayMode", DELAY_MODE_DISTANCE)
                       or DELAY_MODE_DISTANCE)
        except Exception:
            mode = DELAY_MODE_DISTANCE
        panels = (
            (self._delay_panel_static, mode == DELAY_MODE_STATIC),
            (self._delay_panel_range, mode == DELAY_MODE_RANGE),
            (self._delay_panel_table, mode == DELAY_MODE_DISTANCE),
        )
        for panel, on in panels:
            if panel is None:
                continue
            try:
                dpg.configure_item(panel, show=on)
            except Exception:
                pass

    def _update_trigger_team_panels(self):
        """Зависимость тиммейт-галочек триггера: «не стрелять, если в
        прицеле тиммейт» активна только при включённой «не стрелять по
        тиммейтам». При выключении первой вторая гасится (серая) и
        сбрасывается в False, чтобы конфиг не хранил недействующую опцию."""
        cb_main = self._trigger_team_cb
        cb_cross = self._trigger_crosshair_team_cb
        if cb_main is None or cb_cross is None:
            return
        try:
            main_on = bool(self._config_get("EnableTriggerbotTeamCheck", True))
            if not main_on and bool(self._config_get(
                    "EnableTriggerbotCrosshairTeamCheck", False)):
                self._config_set("EnableTriggerbotCrosshairTeamCheck", False)
                dpg.set_value(cb_cross, False)
            dpg.configure_item(cb_cross, enabled=main_on)
        except Exception:
            pass

    def _build_tab_recoil(self):
        with self._tab_page("Контроль отдачи") as tab:
            self._bind_tab(tab, "Контроль отдачи")
            card = self._tab_card("Контроль отдачи", "Контроль отдачи оружия.")
            self._config_checkbox("Включение контроля отдачи", "EnableRecoilControl", parent=card)
            self._config_slider_float("Плавность контроля отдачи", "RecoilControlSmoothing", 1.5, 1.0, 3.0, parent=card, format="%.2f")
            self._config_slider_float("Чувствительность мыши (запасная)", "RecoilSensitivity", 1.0, 0.1, 100.0, parent=card, format="%.2f")

    # --- Вкладка "Прицел" ---
    # Кастомный прицел (features/customcrosshair.py) + перенос точки ноускопа из "Прочее". Колбек
    # _xc_change: запись конфига + живое превью.

    def _xc_change(self, sender, app_data, user_data):
        key, vtype = user_data
        value = app_data
        try:
            if vtype is bool:
                value = bool(app_data)
            elif vtype is int:
                value = int(app_data)
            elif vtype is float:
                value = float(app_data)
            elif vtype == "color":
                hexv = self._color_value_to_hex(app_data)
                if hexv is None:
                    self._redraw_crosshair_preview()
                    return
                value = hexv
            self._config_set(key, value)
            self._apply_derived_modes(key, value)
        except Exception as e:
            logutil.debug(f"[gui] xc change failed for {key}: {e}")
        self._redraw_crosshair_preview()

    def _preview_blend(self, hexstr, op01):
        """Альфа-имитация на белой подложке превью: c*op + 255*(1-op)."""
        r, g, b = self.hex_to_rgb(hexstr)
        return (int(round(r * op01 + 255 * (1.0 - op01))),
                int(round(g * op01 + 255 * (1.0 - op01))),
                int(round(b * op01 + 255 * (1.0 - op01))),
                255)

    def _redraw_crosshair_preview(self):
        """Перерисовка превью прицела и точки. Один bulk-снапшот конфига
        на вызов (IPC-канон). Нет drawlist'ов (вкладка не собрана) - выход."""
        if self._xc_preview_dl is None or self._dot_preview_dl is None:
            return
        try:
            snap = dict(self.config.items())
        except Exception:
            snap = {}
        # --- прицел ---
        try:
            W, H = self._xc_preview_size
            cx, cy = W // 2, H // 2
            dpg.delete_item(self._xc_preview_dl, children_only=True)
            dpg.draw_rectangle((0, 0), (W, H), color=(190, 190, 190, 255),
                               fill=(255, 255, 255, 255), parent=self._xc_preview_dl)
            th = max(1.0, min(10.0, float(snap.get("Crosshair_Thickness", 2.0) or 2.0)))
            ln = max(1.0, min(30.0, float(snap.get("Crosshair_Length", 8.0) or 8.0)))
            gap = max(0.0, min(20.0, float(snap.get("Crosshair_Gap", 4.0) or 4.0)))
            op = max(10, min(100, int(snap.get("Crosshair_Opacity", 100) or 100))) / 100.0
            hexc = snap.get("Crosshair_color", "#00FF00") or "#00FF00"
            outline = bool(snap.get("Crosshair_Outline", True))
            tshape = str(snap.get("Crosshair_Style", "Обычный") or "Обычный") == "T-образный"
            col = self._preview_blend(hexc, op)
            out_col = self._preview_blend("#000000", min(1.0, op + 0.25))
            half = th / 2.0
            segs = [
                (cx - gap - ln, cy - half, ln, th),
                (cx + gap,      cy - half, ln, th),
                (cx - half,     cy + gap,  th, ln),
            ]
            if not tshape:
                segs.append((cx - half, cy - gap - ln, th, ln))
            if outline:
                for (x, y, w, h) in segs:
                    dpg.draw_rectangle((x - 1, y - 1), (x + w + 1, y + h + 1),
                                       color=out_col, fill=out_col, parent=self._xc_preview_dl)
            for (x, y, w, h) in segs:
                dpg.draw_rectangle((x, y), (x + w, y + h),
                                   color=col, fill=col, parent=self._xc_preview_dl)
        except Exception as e:
            logutil.debug(f"[gui] xc preview: {e}")
        # --- точка ноускопа ---
        try:
            W, H = self._dot_preview_size
            cx, cy = W // 2, H // 2
            dpg.delete_item(self._dot_preview_dl, children_only=True)
            dpg.draw_rectangle((0, 0), (W, H), color=(190, 190, 190, 255),
                               fill=(255, 255, 255, 255), parent=self._dot_preview_dl)
            radius = max(1.0, min(12.0, float(snap.get("NoScopeDot_radius", 5.0) or 5.0)))
            op = max(10, min(100, int(snap.get("NoScopeDot_opacity", 80) or 80))) / 100.0
            hexc = snap.get("NoScopeDot_color", "#FFFFFF") or "#FFFFFF"
            col = self._preview_blend(hexc, op)
            dpg.draw_circle((cx, cy), max(1, int(round(radius))),
                            color=col, fill=col, parent=self._dot_preview_dl)
        except Exception as e:
            logutil.debug(f"[gui] dot preview: {e}")

    def _build_tab_crosshair(self):
        with self._tab_page("Кастомный прицел") as tab:
            self._bind_tab(tab, "Кастомный прицел")
            card = self._tab_card("Кастомный прицел", "Свой прицел поверх стандартного.")
            # Ширина ползунков на этой вкладке: обычный control_width (как в остальных вкладках), а не
            # 0.74*content_w.
            sw = self.control_width

            # --- Кастомный прицел (мастер) ---
            cb = dpg.add_checkbox(
                label="Кастомный прицел",
                default_value=bool(self._config_get("EnableCustomCrosshair", False)),
                callback=self._xc_change,
                user_data=("EnableCustomCrosshair", bool),
                parent=card)
            dpg.bind_item_theme(cb, self.cb_theme)
            self._widget_reg[cb] = ("EnableCustomCrosshair", bool, False, None)
            self._register_hover(cb, "EnableCustomCrosshair",
                                 "Кастомный прицел", bindable=False)

            # --- Noscope прицел (мультипозиционный тумблер) ---
            # "Выкл" | "Кастомный" | "Точка". Подвкладка "Точка ноускопа"
            # показывается только в положении "Точка".
            self._config_combo(
                "Noscope прицел", "NoScopeCrosshairMode",
                ["Выкл", "Кастомный", "Точка"], "Выкл",
                parent=card)

            with dpg.group(parent=card) as ns_panel:
                dpg.add_spacer(height=6)
                dpg.add_separator()
                dpg.add_spacer(height=6)
                dpg.add_text("Точка ноускопа", color=self.palette["text_muted"])
                s_dr = dpg.add_slider_float(
                    label="Радиус точки (px)",
                    default_value=float(self._config_get("NoScopeDot_radius", 5.0)),
                    min_value=1.0, max_value=12.0, format="%.1f",
                    callback=self._xc_change,
                    user_data=("NoScopeDot_radius", float),
                    width=sw)
                s_do = dpg.add_slider_int(
                    label="Непрозрачность точки (%)",
                    default_value=int(self._config_get("NoScopeDot_opacity", 80)),
                    min_value=10, max_value=100, format="%d%%",
                    callback=self._xc_change,
                    user_data=("NoScopeDot_opacity", int),
                    width=sw)
            self._xc_noscope_panel = ns_panel
            self._widget_reg[s_dr] = ("NoScopeDot_radius", float, 5.0, (1.0, 12.0))
            self._widget_reg[s_do] = ("NoScopeDot_opacity", int, 80, (10, 100))
            self._update_noscope_panel()

            dpg.add_spacer(height=6, parent=card)
            dpg.add_separator(parent=card)
            dpg.add_spacer(height=6, parent=card)

            # --- Форма и цвет ---
            dpg.add_text("Форма и цвет", color=self.palette["text_muted"], parent=card)
            cur_style = self._config_get("Crosshair_Style", "Обычный")
            if cur_style not in ("Обычный", "T-образный"):
                cur_style = "Обычный"
            cmb = dpg.add_combo(
                label="Тип прицела",
                items=["Обычный", "T-образный"],
                default_value=cur_style,
                callback=self._xc_change,
                user_data=("Crosshair_Style", "combo"),
                parent=card)
            self._widget_reg[cmb] = ("Crosshair_Style", "combo", "Обычный", ["Обычный", "T-образный"])

            hexc = self._config_get("Crosshair_color", "#00FF00") or "#00FF00"
            pk = dpg.add_color_picker(
                label="Цвет прицела",
                default_value=self.hex_to_rgb(hexc),
                no_alpha=True, no_inputs=True, no_side_preview=True, no_small_preview=True,
                width=90, height=90,
                callback=self._xc_change,
                user_data=("Crosshair_color", "color"),
                parent=card)
            self._widget_reg[pk] = ("Crosshair_color", "color", "#00FF00", None)

            s_op = dpg.add_slider_int(
                label="Непрозрачность (%)",
                default_value=int(self._config_get("Crosshair_Opacity", 100)),
                min_value=10, max_value=100, format="%d%%",
                callback=self._xc_change,
                user_data=("Crosshair_Opacity", int),
                parent=card)
            s_th = dpg.add_slider_float(
                label="Толщина (px)",
                default_value=float(self._config_get("Crosshair_Thickness", 2.0)),
                min_value=1.0, max_value=10.0, format="%.1f",
                callback=self._xc_change,
                user_data=("Crosshair_Thickness", float),
                parent=card)
            s_ln = dpg.add_slider_float(
                label="Длина (px)",
                default_value=float(self._config_get("Crosshair_Length", 8.0)),
                min_value=1.0, max_value=30.0, format="%.1f",
                callback=self._xc_change,
                user_data=("Crosshair_Length", float),
                parent=card)
            s_gp = dpg.add_slider_float(
                label="Зазор (px)",
                default_value=float(self._config_get("Crosshair_Gap", 4.0)),
                min_value=0.0, max_value=20.0, format="%.1f",
                callback=self._xc_change,
                user_data=("Crosshair_Gap", float),
                parent=card)
            cb_out = dpg.add_checkbox(
                label="Обводка",
                default_value=bool(self._config_get("Crosshair_Outline", True)),
                callback=self._xc_change,
                user_data=("Crosshair_Outline", bool),
                parent=card)
            dpg.bind_item_theme(cb_out, self.cb_theme)
            self._widget_reg[cb_out] = ("Crosshair_Outline", bool, True, None)
            # Ползунки формы прицела регистрируем в общем реестре: раньше их тут не было, и загрузка профиля
            # не обновляла значения (слайдеры оставались от прошлого профиля до перезапуска GUI).
            self._widget_reg[s_op] = ("Crosshair_Opacity", int, 100, (10, 100))
            self._widget_reg[s_th] = ("Crosshair_Thickness", float, 2.0,
                                      (1.0, 10.0))
            self._widget_reg[s_ln] = ("Crosshair_Length", float, 8.0,
                                      (1.0, 30.0))
            self._widget_reg[s_gp] = ("Crosshair_Gap", float, 4.0, (0.0, 20.0))
            self._register_hover(cb_out, "Crosshair_Outline", "Обводка", bindable=False)
            # Точка ноускопа уже остальных (см. _ns_w) - её ползунки в
            # общий resize не включаем, иначе ширина снова станет общей.
            for s in (s_op, s_th, s_ln, s_gp):
                try:
                    dpg.configure_item(s, width=sw)
                except Exception:
                    pass

            dpg.add_spacer(height=6, parent=card)
            dpg.add_separator(parent=card)
            dpg.add_spacer(height=6, parent=card)

            # --- Предпросмотр: прицел + точка, белая подложка ---
            dpg.add_text("Предпросмотр", color=self.palette["text_muted"], parent=card)
            with dpg.group(horizontal=True, horizontal_spacing=14, parent=card):
                self._xc_preview_size = (300, 130)
                self._dot_preview_size = (150, 130)
                self._xc_preview_dl = dpg.add_drawlist(width=300, height=130)
                self._dot_preview_dl = dpg.add_drawlist(width=150, height=130)
            self._redraw_crosshair_preview()

    def _build_tab_grenade(self):
        with self._tab_page("Помощник гранат") as tab:
            self._bind_tab(tab, "Помощник гранат")
            card = self._tab_card(
                "Помощник гранат",
                "Траектория с отскоками и детонацией по типу гранаты: "
                "предпросмотр броска, свои и чужие гранаты.")
            self._config_checkbox("Включение помощника гранат",
                                  "EnableGrenadeHelper", parent=card)

            dpg.add_text("Что показывать", color=self.palette["text_muted"], parent=card)
            self._config_checkbox("Будущий бросок (граната в руках)",
                                  "GrenadeHelperShowPreview", True, parent=card)
            self._config_checkbox("Свои брошенные гранаты",
                                  "GrenadeHelperShowOwn", True, parent=card)
            self._config_checkbox("Чужие гранаты на сервере",
                                  "GrenadeHelperShowOthers", True, parent=card)
            self._config_checkbox("Метки отскоков",
                                  "GrenadeHelperShowBounces", True, parent=card)
            self._config_checkbox("Показывать конечную точку (приземление/детонация)",
                                  "GrenadeHelperShowLanding", True, parent=card)

            dpg.add_spacer(height=6, parent=card)
            dpg.add_separator(parent=card)
            dpg.add_spacer(height=6, parent=card)

            self._config_slider_float("Толщина линии", "GrenadeHelperThickness",
                                      2.0, 1.0, 5.0, parent=card, format="%.1f")

            dpg.add_spacer(height=8, parent=card)
            dpg.add_text("Цвета", color=self.palette["text_muted"], parent=card)
            dpg.add_spacer(height=4, parent=card)

            def _gh_picker(label, key, default, parent):
                pk = dpg.add_color_picker(
                    label=label,
                    default_value=self.hex_to_rgb(
                        self._config_get(key, default) or default),
                    no_alpha=True,
                    no_inputs=True,
                    no_side_preview=True,
                    no_small_preview=True,
                    width=110,
                    height=110,
                    user_data=(key, "color"),
                    callback=self._on_widget_change,
                    parent=parent,
                )
                self._widget_reg[pk] = (key, "color", default, None)

            with dpg.group(horizontal=True, horizontal_spacing=18, parent=card):
                with dpg.group() as _gh_col_own:
                    _gh_picker("Свои гранаты (траектория)",
                               "GrenadeHelper_color", "#9D5CFF", _gh_col_own)
                    _gh_picker("Метки своих гранат (отскоки)",
                               "GrenadeHelperMarkerColor", "#FFD166", _gh_col_own)
                    _gh_picker("Своя граната (иконка в точке падения)",
                               "GrenadeHelperGrenadeColor", "#FFD166", _gh_col_own)
                    dpg.add_spacer(width=194, height=0, parent=_gh_col_own)
                with dpg.group() as _gh_col_other:
                    _gh_picker("Чужие гранаты (траектория)",
                               "GrenadeHelperOtherColor", "#FF5C5C", _gh_col_other)
                    _gh_picker("Метки чужих гранат (отскоки)",
                               "GrenadeHelperOtherMarkerColor", "#FF9C9C", _gh_col_other)
                    _gh_picker("Чужая граната (иконка в точке падения)",
                               "GrenadeHelperOtherGrenadeColor", "#FF9C9C", _gh_col_other)

            dpg.add_spacer(height=6, parent=card)
            dpg.add_separator(parent=card)
            dpg.add_spacer(height=6, parent=card)
            dpg.add_text("Геометрия карты для траектории и отскоков",
                         color=self.palette["text_muted"], parent=card)
            self._grenade_cache_text = dpg.add_text(
                "проверяется...", color=self.palette["text_subtle"], parent=card)

    def _build_tab_colors(self):
        with self._tab_page("Цвета") as tab:
            self._bind_tab(tab, "Цвета")
            card = self._tab_card("Настройки цвета", "Цвета функций и окраска по командам.")
            enemy_color = self._config_get("Enemy_color", "#FF6A5A") or "#FF6A5A"
            teammate_color = self._config_get("Teammate_color", "#4DA2FF") or "#4DA2FF"
            fov_color = self._config_get("FOV_color", "#FF3F88") or "#FF3F88"
            noscopedot_color = self._config_get("NoScopeDot_color", "#FFFFFF") or "#FFFFFF"

            dpg.add_text("Команды", color=self.palette["text_muted"], parent=card)
            dpg.add_spacer(height=4, parent=card)

            with dpg.group(horizontal=True, horizontal_spacing=18, parent=card):
                with dpg.group() as _team_col1:
                    enemy_pk = dpg.add_color_picker(
                        label="Противники",
                        default_value=self.hex_to_rgb(enemy_color),
                        no_alpha=True,
                        no_inputs=True,
                        no_side_preview=True,
                        no_small_preview=True,
                        width=110,
                        height=110,
                        user_data=("Enemy_color", "color"),
                        callback=self._on_widget_change,
                    )
                    # Общая ширина колонки: правый пикер ряда стоит на той же
                    # вертикали, что и в остальных рядах вкладки (сетка).
                    dpg.add_spacer(width=194, height=0, parent=_team_col1)
                with dpg.group() as _team_col2:
                    teammate_pk = dpg.add_color_picker(
                        label="Тиммейты",
                        default_value=self.hex_to_rgb(teammate_color),
                        no_alpha=True,
                        no_inputs=True,
                        no_side_preview=True,
                        no_small_preview=True,
                        width=110,
                        height=110,
                        user_data=("Teammate_color", "color"),
                        callback=self._on_widget_change,
                    )
                self._widget_reg[enemy_pk] = ("Enemy_color", "color", "#FF6A5A", None)
                self._widget_reg[teammate_pk] = ("Teammate_color", "color", "#4DA2FF", None)

            dpg.add_spacer(height=6, parent=card)
            dpg.add_separator(parent=card)
            dpg.add_spacer(height=6, parent=card)

            dpg.add_text("Элементы", color=self.palette["text_muted"], parent=card)
            dpg.add_spacer(height=4, parent=card)

            # Два ряда по 2 пикера (фикс v8.3): 4 колонки в один ряд на 706px не влезали - лейбл «Скоп
            # (крест+круг)» уезжал за правую кромку окна. HP Bar и Скоп перенесены во второй ряд.
            with dpg.group(horizontal=True, horizontal_spacing=18, parent=card) as elem_row:
                self._config_color_element("Box", "EnableBoxCustomColor", "Box_color", elem_row)
                self._config_color_element("Трейсеры", "EnableTracerCustomColor", "Tracer_color", elem_row)
            with dpg.group(horizontal=True, horizontal_spacing=18, parent=card) as elem_row2:
                # Общий цвет креста и круга-границы скопа (ТЗ 2026-10-08); галочка выкл -> чёрный, как раньше
                # хардкод.
                self._config_color_element("HP Bar", "EnableHPBarCustomColor", "HPBar_color", elem_row2)
                self._config_color_element("Скоп", "EnableNoScopeCustomColor", "NoScope_color", elem_row2)
            with dpg.group(horizontal=True, horizontal_spacing=18, parent=card) as elem_row3:
                # Кости, закрытые геометрией (частичный окрас скелета при включённой проверке видимости). Без
                # галочки "Свой цвет": это не переопределение командной окраски, а отдельный цвет.
                invis_pk = dpg.add_color_picker(
                    label="Невидимые кости",
                    default_value=self.hex_to_rgb(
                        self._config_get("ESP_InvisibleBoneColor", "#6E7681") or "#6E7681"),
                    no_alpha=True,
                    no_inputs=True,
                    no_side_preview=True,
                    no_small_preview=True,
                    width=100,
                    height=100,
                    user_data=("ESP_InvisibleBoneColor", "color"),
                    callback=self._on_widget_change,
                )
                self._widget_reg[invis_pk] = ("ESP_InvisibleBoneColor", "color", "#6E7681", None)

            dpg.add_spacer(height=6, parent=card)
            dpg.add_separator(parent=card)
            dpg.add_spacer(height=6, parent=card)

            dpg.add_text("Misc Colors", color=self.palette["text_muted"], parent=card)
            with dpg.group(horizontal=True, horizontal_spacing=18, parent=card):
                with dpg.group() as _misc_col1:
                    fov_pk = dpg.add_color_picker(
                        label="Круг аим FOV",
                        default_value=self.hex_to_rgb(fov_color),
                        no_alpha=True,
                        no_inputs=True,
                        no_side_preview=True,
                        no_small_preview=True,
                        width=100,
                        height=100,
                        user_data=("FOV_color", "color"),
                        callback=self._on_widget_change,
                    )
                    dpg.add_spacer(width=194, height=0, parent=_misc_col1)
                noscopedot_pk = dpg.add_color_picker(
                    label="Точка",
                    default_value=self.hex_to_rgb(noscopedot_color),
                    no_alpha=True,
                    no_inputs=True,
                    no_side_preview=True,
                    no_small_preview=True,
                    width=100,
                    height=100,
                    user_data=("NoScopeDot_color", "color"),
                    callback=self._on_widget_change,
                )
            self._widget_reg[fov_pk] = ("FOV_color", "color", "#FF3F88", None)
            self._widget_reg[noscopedot_pk] = ("NoScopeDot_color", "color", "#FFFFFF", None)

    def _config_color_element(self, label, cb_key, color_key, parent, size=100):
        """Элемент с кастомным цветом: колонка (пикер + галочка "Свой цвет").
        Галочка выключена -> элемент красится командной окраской, пикер
        задизейблен для наглядности. Включена -> пикер перекрывает.
        Вертикальная группа-обёртка даёт колонку в горизонтальном ряду."""
        default_hex = self._config_get(color_key, "#FF6A5A") or "#FF6A5A"
        with dpg.group(parent=parent):
            pk = dpg.add_color_picker(
                label=label,
                default_value=self.hex_to_rgb(default_hex),
                no_alpha=True,
                no_inputs=True,
                no_side_preview=True,
                no_small_preview=True,
                width=size,
                height=size,
                # Фикс 2026-10-08: у пикера не было callback -> цвет элемента (Box/Tracer/HPBar/Скоп) никогда не
                # сохранялся, в конфиг шёл только дефолт.
                user_data=(color_key, "color"),
                callback=self._on_widget_change,
            )
            cb = dpg.add_checkbox(
                label="Свой цвет",
                default_value=bool(self._config_get(cb_key, False)),
                callback=self._on_custom_color_toggle,
            )
            dpg.bind_item_theme(cb, self.cb_theme)
            # Фиксированная ширина колонки -> второй пикер каждого ряда
            # начинается с одной вертикали (x=224), а не «лестницей».
            dpg.add_spacer(width=194, height=0)
        try:
            dpg.configure_item(cb, user_data=(cb_key, pk))
            dpg.configure_item(pk, enabled=bool(self._config_get(cb_key, False)))
        except Exception as e:
            logutil.debug(f"[gui] color element bind failed for {cb_key}: {e}")
        self._widget_reg[cb] = (cb_key, bool, False, None)
        # Регистрация пикера: _sync_all_widgets подхватывает цвет из профиля
        # (config -> widget), как у остальных color-виджетов.
        self._widget_reg[pk] = (color_key, "color", default_hex, None)
        self._color_element_pickers[pk] = (cb_key, color_key, default_hex)
        return pk

    def _on_custom_color_toggle(self, sender, app_data, user_data):
        cb_key, picker_id = user_data
        self._config_set(cb_key, bool(app_data))
        try:
            dpg.configure_item(picker_id, enabled=bool(app_data))
        except Exception as e:
            logutil.debug(f"[gui] color picker toggle failed for {cb_key}: {e}")
        # Закрываем попап бинда при клике по чекбоксу
        if self._hover_open_key is not None:
            self._hover_clicked_close = True
            try:
                dpg.configure_item(self._hover_popup, show=False)
            except Exception:
                pass
            self._hover_open_key = None
            self._hover_current_key = None
            self._hover_show_at = 0.0
            self._hover_target_rect = None

    def _register_hover(self, item, key, label=None, bindable=None):
        """Регистрирует элемент в hover-попапе. bindable=True - фича с
        хоткеем (кнопка бинда + сброс), False - только заголовок/описание.
        Мультипозиционные тумблеры (TOGGLE_CYCLE) синкаются отдельно."""
        if label is None:
            label = self._toggle_labels.get(key, key)
        if bindable is None:
            bindable = key in self._toggle_labels
        self._hover_rows.append((item, key, label, bool(bindable)))
        if bindable:
            if key in toggle_registry.TOGGLE_CYCLE:
                self._sync_mode_tags[key] = item
            else:
                self._sync_tags[key] = item

    def _apply_derived_modes(self, key, value):
        """Производные ключи мультипозиционных тумблеров + видимость
        подвкладки точки ноускопа. Пишутся в конфиг, чтобы старые bool-
        ключи и профили оставались согласованными с режимом."""
        try:
            if key == "TriggerbotMode":
                mode = str(value or "Выкл")
                self._config_set("EnableTriggerbot", mode != "Выкл")
                self._config_set("TriggerbotWallbang", mode == "Releotkamaza")
                self._config_set("TriggerbotMixed", mode == "Mixed")
            elif key == "EnableTriggerbotTeamCheck":
                # Зависимость двух тиммейт-галочек: без «не стрелять по
                # тиммейтам» проверка перекрестья не имеет смысла.
                self._update_trigger_team_panels()
            elif key == "TriggerbotDelayMode":
                # Видимость блоков задержки (ползунок / мин-макс / таблица)
                self._update_trigger_delay_panels()
            elif key == "EnableNoScopeOverlay":
                self._update_wide_zoom_panel()
            elif key == "NoScopeCrosshairMode":
                mode = str(value or "Выкл")
                self._config_set("EnableNoScopeDot", mode == "Точка")
                self._config_set("EnableNoScopeDotSeparate", mode in ("Кастомный", "Точка"))
                self._update_noscope_panel()
            elif key == "GlowMode":
                # Видимость блока своих цветов обводки (как у точки ноускопа)
                self._update_glow_panel()
        except Exception:
            pass

    def _update_noscope_panel(self):
        """Видимость группы «Точка ноускопа»: только в режиме "Точка"."""
        grp = self._xc_noscope_panel
        if grp is None:
            return
        try:
            mode = str(self._config_get("NoScopeCrosshairMode", "Выкл") or "Выкл")
            dpg.configure_item(grp, show=(mode == "Точка"))
        except Exception:
            pass

    def _update_wide_zoom_panel(self):
        """Видимость галочки «широкий FOV на 1-м зуме»: только при включённом
        удалении чёрноты скопа - без него фича не работает."""
        grp = getattr(self, "_wide_zoom_panel", None)
        if grp is None:
            return
        try:
            dpg.configure_item(
                grp, show=bool(self._config_get("EnableNoScopeOverlay", False)))
        except Exception:
            pass

    def _update_glow_panel(self):
        """Видимость блока пользовательских цветов обводки: только в режиме
        "Custom" (в остальных режимах цвет задаёт игра) - та же логика, что у
        "Точки ноускопа" выше."""
        grp = getattr(self, "_glow_custom_panel", None)
        if grp is None:
            return
        try:
            mode = str(self._config_get("GlowMode", "Team") or "Team")
            dpg.configure_item(grp, show=(mode == "Custom"))
        except Exception:
            pass

    def _row_spacer(self, parent):
        """4px зазор между двумя «рамками» подряд (14.12).

        В root-теме `ItemSpacing` = 0, и рамка чекбокса/ползунка (FrameBg
        высотой ~24) вплотную стыкуется с соседней - визуально они
        сливались в одну полосу. Спейсер ставится только когда
        предыдущий ребёнок того же контейнера - чекбокс или ползунок:
        ряды из текста/подписей не разрежаем."""
        try:
            if parent is None:
                return
            # В горизонтальном ряду спейсер получает ШИРИНУ spacing'а группы и раздвигает колонки (ползунки
            # голосований уезжали за кромку карточки). Там зазор и так даёт horizontal_spacing.
            try:
                if dpg.get_item_configuration(parent).get("horizontal"):
                    return
            except Exception:
                pass
            ch = dpg.get_item_children(parent, 1) or []
            if not ch:
                return
            t = dpg.get_item_type(ch[-1]).rsplit("::", 1)[-1]
            if t in ("mvCheckbox", "mvSliderInt", "mvSliderFloat"):
                dpg.add_spacer(height=4, parent=parent)
        except Exception:
            pass

    def _config_checkbox(self, label, key, default=False, parent=None):
        kwargs = {
            "label": label,
            "default_value": bool(self._config_get(key, default)),
            "user_data": (key, bool),
            "callback": self._on_widget_change,
        }
        if parent is not None:
            kwargs["parent"] = parent
        self._row_spacer(parent)
        cb = dpg.add_checkbox(**kwargs)
        try:
            dpg.bind_item_theme(cb, self.cb_theme)
        except Exception:
            pass
        self._widget_reg[cb] = (key, bool, default, None)
        # Тоггл-фича из реестра: hover-попап бинда + sync галочки с движком
        if key in self._toggle_labels:
            self._register_hover(cb, key)
        # При клике по чекбоксу закрываем попап бинда
        try:
            orig_cb = dpg.get_item_callback(cb)
            def wrapped(sender=cb, app_data=None, user_data=None):
                if self._hover_open_key is not None:
                    self._hover_clicked_close = True
                    try:
                        if self._hover_popup is not None:
                            dpg.configure_item(self._hover_popup, show=False)
                    except Exception:
                        pass
                    self._hover_open_key = None
                    self._hover_current_key = None
                    self._hover_show_at = 0.0
                    self._hover_target_rect = None
                if orig_cb is not None:
                    orig_cb(sender, app_data, user_data)
            dpg.set_item_callback(cb, wrapped)
        except Exception:
            pass
        return cb

    def _config_slider_int(self, label, key, default, min_value, max_value, parent=None,
                           format=None, width=None):
        current = self._config_get(key, default)
        try:
            current = int(current)
        except (TypeError, ValueError):
            current = int(default)
        try:
            current = max(int(min_value), min(int(max_value), current))
        except (TypeError, ValueError):
            pass
        kwargs = {
            "label": label,
            "default_value": int(current),
            "min_value": min_value,
            "max_value": max_value,
            "user_data": (key, int),
            "callback": self._on_widget_change,
            "width": self.control_width if width is None else width,
        }
        if format:
            kwargs["format"] = format
        if parent is not None:
            kwargs["parent"] = parent
        self._row_spacer(parent)
        sl = dpg.add_slider_int(**kwargs)
        try:
            dpg.bind_item_theme(sl, self.row_theme)
        except Exception:
            pass
        self._widget_reg[sl] = (key, int, default, (min_value, max_value))
        return sl

    def _config_slider_float(self, label, key, default, min_value, max_value, parent=None, format="%.2f"):
        current = self._config_get(key, default)
        try:
            current = float(current)
        except (TypeError, ValueError):
            current = float(default)
        if current != current:      # NaN из битого профиля
            current = float(default)
        try:
            current = max(float(min_value), min(float(max_value), current))
        except (TypeError, ValueError):
            pass
        kwargs = {
            "label": label,
            "default_value": float(current),
            "min_value": min_value,
            "max_value": max_value,
            "format": format,
            "user_data": (key, float),
            "callback": self._on_widget_change,
            "width": self.control_width,
        }
        if parent is not None:
            kwargs["parent"] = parent
        self._row_spacer(parent)
        sl = dpg.add_slider_float(**kwargs)
        try:
            dpg.bind_item_theme(sl, self.row_theme)
        except Exception:
            pass
        self._widget_reg[sl] = (key, float, default, (min_value, max_value))
        return sl

    def _config_input_float(self, label, key, default, min_value, max_value, parent=None,
                            format="%.1f", step=0.0, width=None):
        """Числовое поле (add_input_float) для конфига: точный ввод числа,
        в отличие от слайдера. Значение клампится в [min_value, max_value]
        (min_clamped/max_clamped), в _widget_reg пишется как float - значит
        синхронизируется с профилем (config -> widget) как слайдеры.
        step=0.0 по умолчанию: DPG при ненулевом шаге рисует ВНУТРИ поля
        кнопки "-"/"+" (съедают ширину, число обрезается) - нам нужен
        обычный ввод без них."""
        current = self._config_get(key, default)
        try:
            current = float(current)
        except (TypeError, ValueError):
            current = float(default)
        current = max(min_value, min(max_value, current))
        kwargs = {
            "default_value": current,
            "min_value": min_value,
            "max_value": max_value,
            "min_clamped": True,
            "max_clamped": True,
            "step": step,
            "format": format,
            "user_data": (key, float),
            "callback": self._on_widget_change,
            "width": self.control_width if width is None else width,
        }
        if label:
            kwargs["label"] = label
        if parent is not None:
            kwargs["parent"] = parent
        inp = dpg.add_input_float(**kwargs)
        self._widget_reg[inp] = (key, float, default, (min_value, max_value))
        return inp

    def _config_input_int(self, label, key, default, min_value, max_value,
                          parent=None, width=None):
        """Числовое поле (add_input_int) для целых значений.

        Отличие от слайдера: значение вводится с клавиатуры. Диапазон
        клампится в _on_widget_change и при синхронизации профилей.
        """
        current = self._config_get(key, default)
        try:
            current = int(current)
        except (TypeError, ValueError):
            current = int(default)
        lo, hi = int(min_value), int(max_value)
        current = max(lo, min(hi, current))
        kwargs = {
            "default_value": current,
            "min_value": lo,
            "max_value": hi,
            "min_clamped": True,
            "max_clamped": True,
            "step": 1,
            "user_data": (key, int),
            "callback": self._on_widget_change,
            "width": self.control_width if width is None else width,
        }
        if label:
            kwargs["label"] = label
        if parent is not None:
            kwargs["parent"] = parent
        inp = dpg.add_input_int(**kwargs)
        self._widget_reg[inp] = (key, int, default, (lo, hi))
        return inp

    def _config_combo(self, label, key, items, default, parent=None, callback=None):
        current = self._config_get(key, default)
        if current not in items:
            current = default
        kwargs = {
            "label": label,
            "items": items,
            "default_value": current,
            "user_data": (key, "combo"),
            "callback": callback if callback is not None else self._on_widget_change,
            "width": self.control_width,
        }
        if parent is not None:
            kwargs["parent"] = parent
        cmb = dpg.add_combo(**kwargs)
        self._widget_reg[cmb] = (key, "combo", default, list(items))
        # Тоггл-фича из реестра: hover-попап бинда (мультипозиционные
        # тумблеры хоткей перебирает по кругу)
        if key in self._toggle_labels:
            self._register_hover(cmb, key, label=label)
        return cmb

    def _config_combo_map(self, label, key, pairs, default, parent=None):
        """Комбо с раздельными подписью и значением: в списке юзер видит
        pairs[i][0], в конфиг уходит pairs[i][1] (режимы хранятся внутренними
        id: "Team"/"Health"/"Custom"). Виджет, стиль и регистрация - как у
        _config_combo (type "combo_map" в _widget_reg), поэтому профили и
        синхронизация значений идут тем же путём."""
        labels = [p[0] for p in pairs]
        values = [p[1] for p in pairs]
        cur = self._config_get(key, default)
        if cur not in values:
            cur = default
        kwargs = {
            "label": label,
            "items": labels,
            "default_value": labels[values.index(cur)],
            "user_data": (key, "combo_map", (labels, values)),
            "callback": self._on_widget_change,
            "width": self.control_width,
        }
        if parent is not None:
            kwargs["parent"] = parent
        cmb = dpg.add_combo(**kwargs)
        self._widget_reg[cmb] = (key, "combo_map", default, (labels, values))
        if key in self._toggle_labels:
            self._register_hover(cmb, key, label=label)
        return cmb

    def _config_hotkey(self, heading, key, parent=None):
        group_kwargs = {}
        if parent is not None:
            group_kwargs["parent"] = parent
        group_id = dpg.add_group(**group_kwargs)
        dpg.add_text(heading, color=self.palette["text_muted"], parent=group_id)
        btn = dpg.add_button(
            label=self._key_label(self._config_get(key, 0)),
            user_data=key,
            callback=self.keybind_use,
            width=int(self.control_width * 0.66),
            parent=group_id,
        )
        self._hotkey_btns[btn] = key
        return btn

    def _on_widget_change(self, sender, app_data, user_data):
        key = user_data[0]
        value_type = user_data[1]
        extra = user_data[2] if len(user_data) > 2 else None
        if value_type is bool:
            value = bool(app_data)
        elif value_type is int:
            value = int(app_data)
        elif value_type is float:
            value = float(app_data)
        elif value_type == "color":
            hex_value = self._color_value_to_hex(app_data)
            if hex_value is None:
                return
            value = hex_value
        elif value_type == "combo_map":
            # В списке - подпись, в конфиг уходит внутренний id
            # (см. _config_combo_map).
            labels, values = extra
            if app_data not in labels:
                return
            value = values[labels.index(app_data)]
        else:
            value = app_data
        # При изменении из чекбокса (value_type bool) закрываем попап бинда
        if value_type is bool and self._hover_open_key is not None:
            try:
                if self._hover_popup is not None:
                    dpg.configure_item(self._hover_popup, show=False)
            except Exception:
                pass
            self._hover_open_key = None
            self._hover_current_key = None
            self._hover_show_at = 0.0
            self._hover_target_rect = None
            self._hover_clicked_close = True
        # Страховка диапазона: слайдер физически не выпускает значение за min/max, а числовое поле
        # (add_input_float) клампит только при вводе с клавиатуры — программный set_value кламп не…
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            reg = self._widget_reg.get(sender)
            if (reg is not None and reg[1] in (int, float)
                    and isinstance(reg[3], (tuple, list)) and len(reg[3]) == 2):
                try:
                    lo, hi = float(reg[3][0]), float(reg[3][1])
                except (TypeError, ValueError):
                    lo = hi = None
                if lo is not None:
                    clamped = max(lo, min(hi, float(value)))
                    if value_type is int:
                        clamped = int(round(clamped))
                    if clamped != value:
                        value = clamped
                        try:
                            dpg.set_value(sender, value)
                        except Exception:
                            pass
        self._config_set(key, value)
        # Производные ключи мультипозиционных тумблеров
        self._apply_derived_modes(key, value)

    def _build_tab_misc(self):
        with self._tab_page("Прочее") as tab:
            self._bind_tab(tab, "Прочее")
            card = self._tab_card("Прочее", "Прочие различные настройки.")
            self._config_checkbox("Удаление чёрноты скопа", "EnableNoScopeOverlay", parent=card)
            # Общая толщина линий креста и круга-границы скопа (ТЗ 2026-10-08): ползунок стоит прямо под
            # галочкой снятия скопа.
            self._config_slider_float("Толщина линий скопа (крест и круг)", "NoScopeThickness",
                                      1.0, 1.0, 5.0, parent=card, format="%.1f")
            # Микрофича (16.12): 1-й зум снайперки с широким FOV (кастом фовченджера или дефолт) без
            # круга-границы.
            with dpg.group(parent=card) as wz_panel:
                wz_cb = self._config_checkbox(
                    "Обычный FOV при скопе",
                    "NoScopeWideFirstZoom", parent=wz_panel)
            self._wide_zoom_panel = wz_panel
            self._register_hover(wz_cb, "NoScopeWideFirstZoom",
                                 label="Обычный FOV при скопе", bindable=False)
            self._update_wide_zoom_panel()
            self._config_checkbox("Включение Антифлеша", "EnableAntiFlashbang", parent=card)
            self._config_checkbox("Удаление смоков", "EnableNoSmoke", parent=card)
            self._config_checkbox("Включение автопринятия матча", "EnableAutoAccept", parent=card)
            # Режим предпоказа: при активном окне настроек оверлей рисует панели на плейсхолдерах, чтобы
            # позиции/размеры видно было без запуска игры (см. features/esp/core.py::render_preview).
            prev_cb = self._config_checkbox("Режим предпоказа оверлея",
                                            "EnableOverlayPreview",
                                            default=True, parent=card)
            self._register_hover(prev_cb, "EnableOverlayPreview",
                                 "Режим предпоказа оверлея", bindable=False)
            af_cb = self._config_checkbox("Автофокус CS на старте раунда",
                                          "EnableAutoFocusCS", default=False,
                                          parent=card)
            self._register_hover(af_cb, "EnableAutoFocusCS",
                                 "Автофокус CS на старте раунда", bindable=False)
            self._config_checkbox("FOV Changer", "EnableFovChanger", parent=card)
            self._config_slider_int("Угол обзора", "FovChangeSize", 90, 90, 170, parent=card)
            # Верхний предел fps оверлея: 0 = авто (частота монитора + 1).
            # Ограничение не даёт оверлею отнимать кадры у игры.
            fps_inp = self._config_input_int("Макс. FPS оверлея", "ESP_MaxFps",
                                             0, 0, 480, parent=card)
            self._register_hover(fps_inp, "ESP_MaxFps", "Макс. FPS оверлея",
                                 bindable=False)
            dpg.add_spacer(height=8, parent=card)
            dpg.add_separator(parent=card)
            dpg.add_spacer(height=6, parent=card)
            # Хоткеи чита.
            dpg.add_text("Хоткеи чита", color=self.palette["text_muted"], parent=card)
            dpg.add_spacer(height=4, parent=card)
            self._config_hotkey("Открыть/скрыть окно чита", "Hotkey_OpenMenu", parent=card)
            dpg.add_spacer(height=6, parent=card)
            self._config_hotkey("Закрыть чита", "Hotkey_CloseCheat", parent=card)

    def _build_tab_overlay(self):
        """Вкладка «Оверлей» (категория «Прочее»): таймер бомбы, список
        наблюдателей, панель голосований и радар."""
        with self._tab_page("Оверлей") as tab:
            self._bind_tab(tab, "Оверлей")
            card = self._tab_card("Оверлей", "Таймер бомбы, наблюдатели, радар.")
            # Единая сетка: ВСЕ ползунки вкладки - штатной ширины (250), как в остальных вкладках.
            dpg.add_text("Прозрачность окон",
                         color=self.palette["text_muted"], parent=card)
            bg_op = self._config_slider_int(
                "Прозрачность фона, %", "OverlayBgOpacity",
                92, 0, 100, parent=card)
            tx_op = self._config_slider_int(
                "Прозрачность текста, %", "OverlayTextOpacity",
                100, 0, 100, parent=card)
            dpg.add_spacer(height=4, parent=card)
            dpg.add_text("Голосования", color=self.palette["text_subtle"],
                         parent=card)
            # Галочка отдельной строкой (сбоку от ползунков она читалась плохо), сами ползунки - в двух
            # колонках той же сетки, что бомба/наблюдатели и радар: x=175 и x=547.
            with dpg.group(horizontal=True, horizontal_spacing=24, parent=card) as _vote_cb_row:
                self._config_checkbox("Панель голосований", "EnableVotePanel",
                                      parent=_vote_cb_row)
                self._config_checkbox("Всегда", "VoteAlways",
                                      parent=_vote_cb_row, default=False)
            with dpg.group(horizontal=True, horizontal_spacing=32, parent=card) as _vote_row:
                self._config_slider_int("Позиция X, %", "VotePosX",
                                        98, 0, 100, parent=_vote_row)
                self._config_slider_int("Позиция Y, %", "VotePosY",
                                        70, 0, 100, parent=_vote_row)
            self._register_hover(bg_op, "OverlayOpacity", "Прозрачность фона",
                                 bindable=False)
            self._register_hover(tx_op, "OverlayOpacity", "Прозрачность текста",
                                 bindable=False)
            dpg.add_spacer(height=4, parent=card)
            dpg.add_separator(parent=card)
            dpg.add_spacer(height=4, parent=card)
            # Таймер бомбы и наблюдатели в ДВЕ колонки: панели настраиваются независимо, а вертикально вкладка
            # короче.
            with dpg.group(horizontal=True, horizontal_spacing=32, parent=card):
                with dpg.group() as _bomb_col:
                    # "Всегда" - пассивный режим карточки (см. BombTimerAlways).
                    with dpg.group(horizontal=True, horizontal_spacing=16,
                                   parent=_bomb_col) as _bomb_cb_row:
                        self._config_checkbox("Включение таймера бомбы", "EnableESPBombTimer",
                                              parent=_bomb_cb_row)
                        self._config_checkbox("Всегда", "BombTimerAlways",
                                              parent=_bomb_cb_row, default=True)
                    self._config_slider_int("Позиция X, %", "BombTimerPosX", 2, 0, 100,
                                            parent=_bomb_col)
                    self._config_slider_int("Позиция Y, %", "BombTimerPosY", 33, 0, 100,
                                            parent=_bomb_col)
                with dpg.group() as _spec_col:
                    with dpg.group(horizontal=True, horizontal_spacing=16,
                                   parent=_spec_col) as _spec_cb_row:
                        spec_cb = dpg.add_checkbox(
                            label="Список наблюдателей",
                            default_value=self.config.get("EnableShowSpectators", False),
                            callback=self._on_toggle_spectators,
                            parent=_spec_cb_row,
                        )
                        dpg.bind_item_theme(spec_cb, self.cb_theme)
                        # Пассивный режим: панель видна и при пустом списке.
                        self._config_checkbox("Всегда", "SpectatorAlways",
                                              parent=_spec_cb_row, default=False)
                    self._config_slider_int("Позиция X, %", "SpectatorPosX", 98, 0, 100,
                                            parent=_spec_col)
                    self._config_slider_int("Позиция Y, %", "SpectatorPosY", 50, 0, 100,
                                            parent=_spec_col)
            if "EnableShowSpectators" in self._toggle_labels:
                self._register_hover(spec_cb, "EnableShowSpectators")
            try:
                orig_cb = dpg.get_item_callback(spec_cb)
                def wrapped(sender=spec_cb, app_data=None, user_data=None):
                    if self._hover_open_key is not None:
                        self._hover_clicked_close = True
                        try:
                            if self._hover_popup is not None:
                                dpg.configure_item(self._hover_popup, show=False)
                        except Exception:
                            pass
                        self._hover_open_key = None
                        self._hover_current_key = None
                        self._hover_show_at = 0.0
                        self._hover_target_rect = None
                    if orig_cb is not None:
                        orig_cb(sender, app_data, user_data)
                dpg.set_item_callback(spec_cb, wrapped)
            except Exception:
                pass
            dpg.add_spacer(height=4, parent=card)
            dpg.add_separator(parent=card)
            dpg.add_spacer(height=4, parent=card)
            # Радар: слева переключатели, справа его ползунки (компактно).
            with dpg.group(horizontal=True, horizontal_spacing=28, parent=card):
                with dpg.group() as _radar_cb_col:
                    self._config_checkbox("Включить радар", "EnableRadar",
                                          parent=_radar_cb_col)
                    self._config_checkbox("Центрировать на игроке", "RadarCenterOnPlayer",
                                          parent=_radar_cb_col)
                    self._config_checkbox("Радар крутится за игроком", "RadarRotate",
                                          parent=_radar_cb_col)
                    radar_ct_cb = self._config_checkbox("Цвета игроков (как в игре)",
                                                        "RadarColorTeammates",
                                                        parent=_radar_cb_col)
                    self._register_hover(radar_ct_cb, "RadarColorTeammates",
                                         "Цвета игроков (как в игре)", bindable=False)
                    # Состояние кэша карт: на чистой машине кэш строится сам
                    # при первом входе на карту (5-15 с, оверлей подвисает).
                    dpg.add_spacer(height=6, parent=_radar_cb_col)
                    cache_title = dpg.add_text("Кэш карт",
                                               color=self.palette["text_muted"],
                                               parent=_radar_cb_col)
                    self._cache_status_text = dpg.add_text(
                        "", color=self.palette["text_subtle"],
                        parent=_radar_cb_col, wrap=320)
                    self._register_hover(cache_title, "BvhCache", "Кэш карт",
                                         bindable=False)
                    # Фиксированная ширина левой колонки: иначе колонка ползунков радара начиналась левее (x=407), чем
                    # у диагностики (x=447) - «ползунки должны начинаться из одного места». 246 - ширина…
                    dpg.add_spacer(width=246, height=0, parent=_radar_cb_col)
                with dpg.group() as _radar_sl_col:
                    self._config_slider_float("Приближение радара", "RadarZoom", 1.0, 0.25, 4.0,
                                              parent=_radar_sl_col, format="%.2f")
                    self._config_slider_int("Позиция X, %", "RadarPosX", 85, 0, 100,
                                            parent=_radar_sl_col)
                    self._config_slider_int("Позиция Y, %", "RadarPosY", 15, 0, 100,
                                            parent=_radar_sl_col)
                    self._config_slider_int("Размер радара, px", "RadarSize", 240, 100, 400,
                                            parent=_radar_sl_col)
                    self._config_slider_int("Прозрачность фона, %",
                                            "RadarBgOpacity", 92, 0, 100,
                                            parent=_radar_sl_col)

            # --- Панель диагностики оверлея (бывшая «временная линейка») ---
            # Простым языком: сколько кадров даёт оверлей, сколько длится кадр и был ли худший кадр (рывок),
            # сколько занял наш код и ожидание. Слева - что показывать, справа - где и как.
            dpg.add_spacer(height=4, parent=card)
            dpg.add_separator(parent=card)
            dpg.add_spacer(height=4, parent=card)
            dpg.add_text("Диагностика оверлея",
                         color=self.palette["text_muted"], parent=card)
            with dpg.group(horizontal=True, horizontal_spacing=28, parent=card):
                with dpg.group() as _diag_cb_col:
                    diag_cb = self._config_checkbox("Показывать панель диагностики",
                                                    "OverlayDiagVisible",
                                                    parent=_diag_cb_col)
                    self._register_hover(diag_cb, "OverlayDiagVisible",
                                         "Показывать панель диагностики", bindable=False)
                    self._config_checkbox("Показывать кадры/с", "OverlayDiagShowFps",
                                          default=True, parent=_diag_cb_col)
                    self._config_checkbox("Показывать время кадра и рывки",
                                          "OverlayDiagShowTimings", default=True,
                                          parent=_diag_cb_col)
                    self._config_checkbox("Показывать график плавности",
                                          "OverlayDiagShowGraph", default=True,
                                          parent=_diag_cb_col)
                with dpg.group() as _diag_sl_col:
                    self._config_slider_int("Позиция панели X, %", "OverlayDiagPosX",
                                            2, 0, 100, parent=_diag_sl_col)
                    self._config_slider_int("Позиция панели Y, %", "OverlayDiagPosY",
                                            33, 0, 100, parent=_diag_sl_col)
                    self._config_slider_int("Размер текста, %", "OverlayDiagScale",
                                            100, 50, 250, parent=_diag_sl_col)
                    self._config_slider_int("Длина графика, с", "OverlayDiagGraphSec",
                                            8, 3, 30, parent=_diag_sl_col)
                    # Та же фиксированная ширина, что у радара: обе колонки
                    # ползунков начинаются с одной вертикали (x=447).
                    dpg.add_spacer(width=246, height=0, parent=_diag_cb_col)

    def _build_tab_bhop(self):
        with self._tab_page("Бхоп") as tab:
            self._bind_tab(tab, "Бхоп")
            card = self._tab_card("Баннихоп и автострейф", "Настройка бхопа и автострейфа.")

            self._config_checkbox("Включить бхоп", "EnableBhop", parent=card)
            dpg.add_spacer(height=6, parent=card)
            self._config_slider_float(
                "Разброс нажатия (мс)", "BhopPressSpreadMs",
                2.0, 0.0, 8.0, parent=card, format="%.1f"
            )
            dpg.add_spacer(height=6, parent=card)
            dpg.add_separator(parent=card)
            dpg.add_spacer(height=6, parent=card)

            dpg.add_text("Автострейф", color=self.palette["text_muted"], parent=card)
            dpg.add_spacer(height=4, parent=card)

            self._config_checkbox("Включить автострейф", "EnableBhopAutoStrafe", parent=card)
            dpg.add_spacer(height=8, parent=card)

            self._config_slider_float(
                "Макс. угол стрейфа (°)", "BhopStrafeMaxAngle",
                4.0, 1.0, 12.0, parent=card, format="%.1f"
            )
            self._config_slider_float(
                "Мин. угол стрейфа (°)", "BhopStrafeMinAngle",
                1.0, 0.5, 5.0, parent=card, format="%.1f"
            )
            self._config_slider_float(
                "Интенсивность кривой Безье", "BhopBezierIntensity",
                0.5, 0.0, 1.0, parent=card, format="%.2f"
            )
            self._config_slider_float(
                "Скорость автострейфа", "BhopStrafeSpeed",
                1.0, 0.3, 3.0, parent=card, format="%.2f"
            )

            dpg.add_spacer(height=8, parent=card)
            dpg.add_separator(parent=card)
            dpg.add_spacer(height=6, parent=card)

            dpg.add_text("Анти-детект", color=self.palette["text_muted"], parent=card)
            dpg.add_spacer(height=4, parent=card)

            self._config_slider_float(
                "Порог мин. угла (°)", "BhopMinAngleThreshold",
                1.5, 0.5, 4.0, parent=card, format="%.1f"
            )
            self._config_slider_float(
                "Коррекция след. угла (°)", "BhopMinAngleCorrection",
                3.0, 1.0, 8.0, parent=card, format="%.1f"
            )
            self._config_slider_int(
                "Мин. задержка (мс)", "BhopRandomDelayMin",
                2, 1, 20, parent=card
            )
            self._config_slider_int(
                "Макс. задержка (мс)", "BhopRandomDelayMax",
                8, 2, 30, parent=card
            )

    def _build_tab_active_list(self):
        """Вкладка "Активные функции" (категория "Прочее"). Список активных
        функций рисуется ТОЛЬКО в оверлее игры (features/active_list.py,
        паттерн панели зрителей), поверх CS2. В окне настроек панели нет
        (v8.5: превью-окно убрано - мешало и висело на всех вкладках).
        Мастер-хоткей показа/скрытия ставится во всплывающем попапе галочки,
        как у остальных функций: он переключает ActiveListVisible. Позиция
        окна в игре - ползунки X/Y (% от монитора), чекбоксы "показывать ли
        функцию в списке". Колонки - обычные группы (не child_window): child
        в горизонтальной группе растягивается на всю высоту ряда (баг v8.3)."""
        with self._tab_page("Активные функции") as tab:
            self._bind_tab(tab, "Активные функции")
            card = self._tab_card("Активные функции", "Вывод активных функций")
            # Мастер-галочка и «Всегда» - в одном ряду (как на «Оверлее»):
            # отдельная строка выталкивала низ карточки.
            with dpg.group(horizontal=True, horizontal_spacing=16, parent=card):
                al_cb = dpg.add_checkbox(
                    label="Включение активных функций",
                    default_value=bool(self._config_get("EnableActiveList", True)),
                    callback=self._on_toggle_active_list,
                )
                dpg.bind_item_theme(al_cb, self.cb_theme)
                self._widget_reg[al_cb] = ("EnableActiveList", bool, True, None)
                # Пассивный режим: панель видна и когда ни одна функция не активна (дефолт - прежнее поведение).
                # Выкл -> панель исчезает в покое и появляется только при активных функциях.
                self._config_checkbox("Всегда", "ActiveListAlways",
                                      parent=dpg.last_container(), default=True)
            dpg.add_spacer(height=8, parent=card)
            # Хоткей - как у остальных функций: всплывающий попап на галочке
            # (кнопка бинда пишет ToggleKey_EnableActiveList, сброс обнуляет).
            self._register_hover(al_cb, "EnableActiveList",
                                 label="Включение активных функций", bindable=True)
            try:
                orig_cb = dpg.get_item_callback(al_cb)

                def _al_wrapped(sender=al_cb, app_data=None, user_data=None):
                    if self._hover_open_key is not None:
                        self._hover_clicked_close = True
                        try:
                            if self._hover_popup is not None:
                                dpg.configure_item(self._hover_popup, show=False)
                        except Exception:
                            pass
                        self._hover_open_key = None
                        self._hover_current_key = None
                        self._hover_show_at = 0.0
                        self._hover_target_rect = None
                    if orig_cb is not None:
                        orig_cb(sender, app_data)

                dpg.set_item_callback(al_cb, _al_wrapped)
            except Exception:
                pass
            dpg.add_spacer(height=8, parent=card)
            # Ползунки позиции окна в игре (% от монитора).
            al_px = self._config_slider_int("Позиция окна X, %", "ActiveListPosX", 70, 0, 100, parent=card)
            al_py = self._config_slider_int("Позиция окна Y, %", "ActiveListPosY", 4, 0, 100, parent=card)
            self._register_hover(al_px, "ActiveListPos", "Позиция окна X",
                                 bindable=False)
            self._register_hover(al_py, "ActiveListPos", "Позиция окна Y",
                                 bindable=False)
            dpg.add_spacer(height=6, parent=card)
            dpg.add_separator(parent=card)
            dpg.add_spacer(height=6, parent=card)
            dpg.add_text("Отображать в списке:", color=self.palette["text_muted"], parent=card)
            feats = list(toggle_registry.TOGGLE_FEATURES)
            half = (len(feats) + 1) // 2
            with dpg.group(horizontal=True, horizontal_spacing=18, parent=card) as _cols:
                left_col = dpg.add_group()
                right_col = dpg.add_group()
                for key, label in feats[:half]:
                    self._config_checkbox(label, "ListShow_" + key, default=True, parent=left_col)
                for key, label in feats[half:]:
                    self._config_checkbox(label, "ListShow_" + key, default=True, parent=right_col)

    # --- Вкладка "Конфигурации" ---
    # Профили настроек: cfg/<имя>.json + бинды в cfg/_binds.json. Создание - снапшот текущих настроек.

    def _build_tab_configs(self):
        with self._tab_page("Конфигурации") as tab:
            self._bind_tab(tab, "Конфигурации")
            self._cfg_tab = tab
            card = self._tab_card("Конфигурации", "Сохранение и загрузка конфигураций настроек.")
            with dpg.group(horizontal=True, horizontal_spacing=8, parent=card):
                self._cfg_name_input = dpg.add_input_text(
                    hint="Имя конфигурации",
                    width=260,
                )
                dpg.add_button(label="Создать", width=110, callback=self._on_cfg_create)
            self._register_hover(self._cfg_name_input, "Profiles",
                                 "Конфигурации", bindable=False)
            dpg.add_spacer(height=6, parent=card)
            dpg.add_separator(parent=card)
            dpg.add_spacer(height=6, parent=card)
            self._cfg_status = dpg.add_text("", color=self.palette["text_muted"], parent=card)
            dpg.add_spacer(height=4, parent=card)
            self._cfg_list_group = dpg.add_group(parent=card)

    def _cfg_set_status(self, text, ok=True):
        try:
            dpg.configure_item(
                self._cfg_status,
                default_value=text,
                color=self.palette["text_muted"] if ok else self.palette["accent_red"],
            )
        except Exception:
            pass

    def _refresh_cfg_list(self):
        """Перестройка списка профилей при изменении сигнатуры (имена+бинды).
        Удаление детей группы и пересоздание - только в GUI-потоке."""
        if self._cfg_list_group is None:
            return
        names = self.cfgmgr.list()
        try:
            binds = self.cfgmgr.all_binds()
        except Exception:
            binds = {}
        sig = tuple((n, binds.get(n, 0)) for n in names)
        if sig == self._cfg_list_sig:
            return
        self._cfg_list_sig = sig
        try:
            dpg.delete_item(self._cfg_list_group, children_only=True)
        except Exception as e:
            logutil.debug(f"[gui] cfg list clear failed: {e}")
            return
        if not names:
            dpg.add_text(
                "Конфигураций пока нет. Введите имя и нажмите «Создать».",
                color=self.palette["text_subtle"],
                parent=self._cfg_list_group,
            )
            return
        for name in names:
            vk = binds.get(name, 0)
            with dpg.group(horizontal=True, horizontal_spacing=8, parent=self._cfg_list_group):
                dpg.add_text(name, color=self.palette["text_muted"])
                dpg.add_button(label="Загрузить", width=100, user_data=name, callback=self._on_cfg_load)
                dpg.add_button(label="Перезаписать", width=120, user_data=name, callback=self._on_cfg_overwrite)
                dpg.add_button(
                    label=f"Бинд: {self._key_label(vk).strip() if vk > 0 else 'OFF'}",
                    width=110,
                    user_data=("cfgbind", name),
                    callback=self.keybind_use,
                )
                dpg.add_button(label="Удалить", width=85, user_data=name, callback=self._on_cfg_delete)

    def _on_cfg_create(self, sender=None, app_data=None, user_data=None):
        raw = ""
        try:
            raw = dpg.get_value(self._cfg_name_input)
        except Exception:
            pass
        name = sanitize_name(raw)
        if not name:
            self._cfg_set_status("Некорректное имя: буквы/цифры/_/пробел/дефис, до 32 символов, не с '_'", ok=False)
            return
        try:
            snapshot = dict(self.config.items())
        except Exception as e:
            logutil.debug(f"[gui] cfg snapshot failed: {e}")
            self._cfg_set_status(f"Не удалось снять настройки: {e}", ok=False)
            return
        if self.cfgmgr.save(name, snapshot):
            try:
                dpg.set_value(self._cfg_name_input, "")
            except Exception:
                pass
            self._cfg_set_status(f"Создан: {name}")
            self._force_cfg_refresh = True
        else:
            self._cfg_set_status(f"Не удалось сохранить профиль '{name}'", ok=False)

    def _on_cfg_load(self, sender=None, app_data=None, user_data=None):
        name = user_data
        if not name:
            return
        if apply_profile(name, self.cfgmgr, self.config, self.flags):
            self._cfg_set_status(f"Загружен: {name}")
        else:
            self._cfg_set_status(f"Профиль '{name}' не найден или битый", ok=False)

    def _on_cfg_overwrite(self, sender=None, app_data=None, user_data=None):
        name = user_data
        if not name:
            return
        try:
            snapshot = dict(self.config.items())
        except Exception as e:
            logutil.debug(f"[gui] cfg snapshot failed: {e}")
            return
        if self.cfgmgr.save(name, snapshot):
            self._cfg_set_status(f"Перезаписан: {name}")
        else:
            self._cfg_set_status(f"Не удалось перезаписать '{name}'", ok=False)

    def _on_cfg_delete(self, sender=None, app_data=None, user_data=None):
        name = user_data
        if not name:
            return
        if self.cfgmgr.delete(name):
            self._cfg_set_status(f"Удалён: {name}")
            self._force_cfg_refresh = True
        else:
            self._cfg_set_status(f"Не удалось удалить '{name}'", ok=False)

    # --- Вкладка «Обводка» ---
    def _build_tab_glow(self):
        """Обводка игроков и их оружия. Настройки пишутся в общий конфиг
        (self._config_set -> SharedOptions); воркер features/glow.py читает
        их раз в кадр и патчит блок glow у сущности."""
        with self._tab_page("Обводка") as tab:
            self._bind_tab(tab, "Обводка")
            card = self._tab_card("Обводка", "Обводка игроков сквозь стены.")

            self._config_checkbox("Включить обводку игроков", "EnableGlow", parent=card)

            dpg.add_spacer(height=8, parent=card)
            dpg.add_separator(parent=card)
            dpg.add_spacer(height=8, parent=card)

            # Селектор режима - тот же виджет, что у тригера и точки ноускопа (выплывающий список
            # _config_combo_map: подпись в списке, "Team"/ "Health"/"Custom" в конфиге), а не радиокнопки с…
            glow_mode_cb = self._config_combo_map(
                "Режим цвета", "GlowMode",
                [("По командам", "Team"),
                 ("По здоровью", "Health"),
                 ("Пользовательские", "Custom"),
                 ("Цвет в команде", "Player")],
                "Team", parent=card)
            self._register_hover(glow_mode_cb, "GlowMode", "Режим цвета",
                                 bindable=False)
            # Пояснения к режимам обводки - в hover-попапе у комбобокса
            # (DESCRIPTIONS["GlowMode"]), карточка остаётся короткой.
            dpg.add_spacer(height=8, parent=card)
            dpg.add_separator(parent=card)
            dpg.add_spacer(height=8, parent=card)

            self._config_checkbox("Показывать врагов", "GlowShowEnemies", parent=card)
            self._config_checkbox("Показывать союзников", "GlowShowAllies", parent=card)

            dpg.add_spacer(height=8, parent=card)
            dpg.add_separator(parent=card)
            dpg.add_spacer(height=8, parent=card)

            # Обводка оружия: отдельная галочка, работает независимо от обводки игроков (у оружия свой
            # glow-блок в той же структуре C_BaseModelEntity).
            self._config_checkbox("Обводка оружия на земле",
                                  "EnableGlowWeapons", parent=card)

            dpg.add_spacer(height=8, parent=card)
            dpg.add_separator(parent=card)
            dpg.add_spacer(height=8, parent=card)

            # Блок своих цветов живёт только в режиме "Пользовательские" -
            # как подвкладка "Точка ноускопа" у прицела (та же логика показа).
            with dpg.group(parent=card) as glow_cols:
                dpg.add_text("Пользовательские цвета (режим «Пользовательские»)",
                             color=self.palette["text_muted"])
                dpg.add_spacer(height=4)
                with dpg.group(horizontal=True, horizontal_spacing=18):
                    self._glow_color_picker("Противники", "GlowEnemyColor", "#FF5555")
                    self._glow_color_picker("Союзники", "GlowAllyColor", "#55AAFF")
            self._glow_custom_panel = glow_cols
            self._update_glow_panel()

    def _glow_color_picker(self, label, color_key, default_hex):
        """Пикер цвета glow. Пишет hex в конфиг через _on_widget_change
        (тот же путь, что у остальных цветов вкладки «Цвета»)."""
        default_hex = self._config_get(color_key, default_hex) or default_hex
        pk = dpg.add_color_picker(
            label=label,
            default_value=self.hex_to_rgb(default_hex),
            no_alpha=True,
            no_inputs=True,
            no_side_preview=True,
            no_small_preview=True,
            width=100,
            height=100,
            user_data=(color_key, "color"),
            callback=self._on_widget_change,
        )
        self._widget_reg[pk] = (color_key, "color", default_hex, None)
        return pk


def run_gui(Options, Runtime, Flags=None):
    gui = NERON_GUI(Options, Runtime, Flags)
    gui.run()
