
"""Статичный слой рендера: элементы, чьи данные НЕ критичны к частоте
кадров и обновляются редко (по таймеру), а не опрашиваются каждый кадр.

  * Панель зрителей: список перечитывается раз в 0.2 c (SharedRuntime),
    рисование - по кэшу (спектатор-воркер всё равно пишет раз в 0.5 c).
  * Кастомный прицел: геометрия (длина/цвет/обводка/стиль/толщина/зазор/
    прозрачность) читается ТОЛЬКО пока открыто окно чита (NERON) - вне
    него эти значения физически не могут измениться. Наличие прицела
    (enabled) и флаги координации с точкой ноускопа перечитываются по
    таймеру 0.2 c: их могут дёргать хоткеи вне GUI.

Живые гейты отрисовки прицела (зум/алив) остаются покадровыми - это
игровое состояние, а не настройки; при входе в зум прицел обязан
исчезать сразу. Динамический слой (ESP-примитивы, точка ноускопа, крест
NoScope, бомб-кард, смоки) живёт в core.py.
"""

import time

import win32gui

import globals
from features import spectator
from features import active_list
from features import customcrosshair
from features import noscopedot
from features import votes
from .fonts import _ensure_raylib_font

# ==================== Тайминги обновления ====================
SPEC_UPDATE_SEC = 0.2         # список зрителей: раз в 0.2 c
CROSS_FLAGS_SEC = 0.2         # наличие прицела + геометрия (по тому же таймеру,
                              # но геометрия читается только при открытом GUI)
GUI_VISIBLE_CHECK_SEC = 0.25  # кэш проверки видимости окна чита (WinAPI не спамим)

# ==================== Кэш зрителей ====================
_spec_cache = []
_spec_last_read = 0.0
_spec_enabled = True
_spec_pos_x = 98   # X в % (0=левый край, 100=правый), ключ SpectatorPosX
_spec_pos_y = 50   # Y в % (0=верх, 100=низ), ключ SpectatorPosY
_spec_bg_op = 92
_spec_txt_op = 100
_spec_always = False  # SpectatorAlways: панель видна и при пустом списке


def render_spectators(pme, Options, SharedRuntime=None, preview=False):
    """Панель зрителей. Список и флаг читаются раз в SPEC_UPDATE_SEC,
    дальше рисуем по кэшу. Шапка/тексты панели - render_spectator_block.

    preview=True - предпоказ (окно настроек в фокусе): имена-плейсхолдеры
    из core.PREVIEW_SPECTATORS, живые данные не читаются и кэш не портят."""
    global _spec_cache, _spec_last_read, _spec_enabled, _spec_pos_x, _spec_pos_y
    global _spec_bg_op, _spec_txt_op, _spec_always
    now = time.monotonic()
    spec_list = _spec_cache
    if now - _spec_last_read >= SPEC_UPDATE_SEC:
        if not preview:
            # Предпоказ не двигает таймер живого чтения: иначе после
            # предпоказа до 0.2 с показывался бы старый кэш без обновления.
            _spec_last_read = now
        try:
            _spec_enabled = bool(Options.get("EnableShowSpectators", True))
        except Exception:
            _spec_enabled = True
        # Позиция панели (ползунки вкладки «Прочее»): X в % от свободного
        # места по ширине, Y - верхний край в % высоты экрана (растёт вниз).
        try:
            _spec_pos_x = Options.get("SpectatorPosX", 98)
        except Exception:
            _spec_pos_x = 98
        try:
            _spec_pos_y = Options.get("SpectatorPosY", 50)
        except Exception:
            _spec_pos_y = 50
        try:
            _spec_always = bool(Options.get("SpectatorAlways", False))
        except Exception:
            _spec_always = False
        try:
            _spec_bg_op = int(Options.get("OverlayBgOpacity", 92) or 0)
            _spec_txt_op = int(Options.get("OverlayTextOpacity", 100) or 0)
        except Exception:
            _spec_bg_op, _spec_txt_op = 92, 100
        if not preview:
            try:
                _spec_cache = list(SharedRuntime.spectators) if SharedRuntime is not None else []
            except Exception:
                _spec_cache = []
            spec_list = _spec_cache
    if preview:
        # Имена-плейсхолдеры: предпоказ не зависит от воркера наблюдателей.
        spec_list = [{"name": n} for n in _preview_names()]
    try:
        spectator.render_spectator_block(
            pme,
            spec_list,
            enabled=_spec_enabled,
            screen_size=(globals.SCREEN_WIDTH, globals.SCREEN_HEIGHT),
            pos_x_pct=_spec_pos_x,
            pos_y_pct=_spec_pos_y,
            font_id=_ensure_raylib_font(),
            font_size=16,
            bg_opacity=_spec_bg_op,
            text_opacity=_spec_txt_op,
            always=_spec_always,
        )
    except Exception:
        pass


def _preview_names():
    """Имена зрителей для предпоказа (см. core.PREVIEW_SPECTATORS).

    Локальный импорт: esp/__init__ тянет core, core тянет static - импорт
    на уровне модуля дал бы цикл (тот же приём, что у draw_text ниже)."""
    try:
        from .core import PREVIEW_SPECTATORS
        return PREVIEW_SPECTATORS
    except Exception:
        return ("Kovak", "Rispy", "Shr1", "Ботинок")


# ==================== Кэш панели голосований ====================
_vote_cache = None
_vote_last_read = 0.0
_vote_enabled = True
_vote_pos_x = 98   # X в % (0=левый край, 100=правый), ключ VotePosX
_vote_pos_y = 70   # Y в % (0=верх, 100=низ), ключ VotePosY
_vote_bg_op = 92
_vote_txt_op = 100
_vote_ts = 0.0
_vote_always = False  # VoteAlways: панель видна и без активного голосования
# Если воркер голосований умер, последний счёт не должен висеть на экране
# вечно: старше VOTE_STALE_SEC снимок считаем недействительным.
VOTE_STALE_SEC = 1.5


def _preview_vote():
    """Демо-снимок голосования для предпоказа (см. core.PREVIEW_VOTE).
    Локальный импорт — тот же приём, что у _preview_names."""
    try:
        from .core import PREVIEW_VOTE
        return dict(PREVIEW_VOTE)
    except Exception:
        return {"issue": 1, "counts": [3, 1, 0, 0, 0], "potential": 10,
                "only_team": 0, "yes_no": True, "local_team": 0,
                "question": "Выгнать игрока …?",
                "question_key": "#SFUI_vote_kick_player_other"}


def render_votes(pme, Options, SharedRuntime=None, preview=False):
    """Панель активного голосования (агрегаты по вариантам). Снимок и
    настройки читаются раз в SPEC_UPDATE_SEC, рисуем по кэшу.

    preview=True — предпоказ (окно настроек в фокусе): рисуем демо-снимок
    `core.PREVIEW_VOTE`, живые данные (SharedRuntime) не читаются."""
    global _vote_cache, _vote_last_read, _vote_enabled
    global _vote_pos_x, _vote_pos_y, _vote_bg_op, _vote_txt_op, _vote_ts
    global _vote_always
    if SharedRuntime is None and not preview:
        return
    now = time.monotonic()
    if now - _vote_last_read >= SPEC_UPDATE_SEC:
        if not preview:
            # См. render_spectators: предпоказ не сдвигает живой кэш.
            _vote_last_read = now
        try:
            _vote_enabled = bool(Options.get("EnableVotePanel", True))
        except Exception:
            _vote_enabled = True
        try:
            _vote_pos_x = Options.get("VotePosX", 98)
        except Exception:
            _vote_pos_x = 98
        try:
            _vote_pos_y = Options.get("VotePosY", 70)
        except Exception:
            _vote_pos_y = 70
        try:
            _vote_always = bool(Options.get("VoteAlways", False))
        except Exception:
            _vote_always = False
        try:
            _vote_bg_op = int(Options.get("OverlayBgOpacity", 92) or 0)
            _vote_txt_op = int(Options.get("OverlayTextOpacity", 100) or 0)
        except Exception:
            _vote_bg_op, _vote_txt_op = 92, 100
        if not preview:
            try:
                _vote_cache = dict(SharedRuntime.votes) or None
            except Exception:
                _vote_cache = None
            try:
                _vote_ts = float(SharedRuntime.votesTs or 0.0)
            except Exception:
                _vote_ts = 0.0
    if preview:
        vote_snapshot = _preview_vote()
    else:
        # Снимок от воркера, который давно молчит, не показываем (см.
        # VOTE_STALE_SEC).
        vote_snapshot = _vote_cache
        if vote_snapshot and time.time() - _vote_ts > VOTE_STALE_SEC:
            vote_snapshot = None
    try:
        votes.render_vote_block(
            pme,
            vote_snapshot,
            enabled=_vote_enabled,
            screen_size=(globals.SCREEN_WIDTH, globals.SCREEN_HEIGHT),
            pos_x_pct=_vote_pos_x,
            pos_y_pct=_vote_pos_y,
            font_size=16,
            bg_opacity=_vote_bg_op,
            text_opacity=_vote_txt_op,
            always=_vote_always,
        )
    except Exception:
        pass


# ==================== Кэш кастомного прицела ====================
_gui_checked_ts = 0.0
_gui_visible = False

_cross_cfg = None
_cross_cfg_ts = 0.0


def _gui_is_visible():
    """Окно чита (NERON) видимо сейчас? Кэш GUI_VISIBLE_CHECK_SEC.
    Геометрия прицела меняется только из этого окна: скрыто - не читаем."""
    global _gui_checked_ts, _gui_visible
    now = time.monotonic()
    if now - _gui_checked_ts < GUI_VISIBLE_CHECK_SEC:
        return _gui_visible
    _gui_checked_ts = now
    try:
        hwnd = win32gui.FindWindow(None, "NERON")
        # IsWindowVisible true и у свёрнутого окна; свёрнутый NERON
        # настройки не меняет - считаем GUI скрытым (refresh_flags).
        _gui_visible = (bool(hwnd)
                        and bool(win32gui.IsWindowVisible(hwnd))
                        and not bool(win32gui.IsIconic(hwnd)))
    except Exception:
        _gui_visible = False
    return _gui_visible


def render_crosshair(pme, processHandle, clientBaseAddress, Offsets, Options):
    """Кастомный прицел. Геометрия кэшируется и перечитывается только при
    открытом GUI; наличие/флаги - по таймеру CROSS_FLAGS_SEC (хоткеи).
    Живые гейты зум/алив и самое рисование - draw_cfg в customcrosshair."""
    global _cross_cfg, _cross_cfg_ts
    now = time.monotonic()
    if _cross_cfg is None:
        # Первый кадр: читаем всё, даже если GUI скрыт (кэша ещё нет)
        _cross_cfg = customcrosshair.build_cfg(Options)
        _cross_cfg_ts = now
    elif now - _cross_cfg_ts >= CROSS_FLAGS_SEC:
        _cross_cfg_ts = now
        if _gui_is_visible():
            _cross_cfg = customcrosshair.build_cfg(Options)
        else:
            customcrosshair.refresh_flags(_cross_cfg, Options)
    try:
        customcrosshair.draw_cfg(pme, processHandle, clientBaseAddress, Offsets,
                                 _cross_cfg, Options)
    except Exception:
        pass


# ==================== Кэш точки ноускопа ====================
_dot_cfg = None
_dot_cfg_ts = 0.0


def render_noscopedot(pme, processHandle, clientBaseAddress, Offsets, Options):
    """Точка ноускопа: параметры (цвет/радиус/прозрачность) кэшируются и
    перечитываются только при открытом GUI (те же гейты, что у прицела);
    наличие (enabled) - по таймеру (хоткеи). Живые гейты зум/жив/оружие
    и самое рисование - draw_cfg в noscopedot."""
    global _dot_cfg, _dot_cfg_ts
    now = time.monotonic()
    if _dot_cfg is None:
        # Первый кадр: читаем всё, даже если GUI скрыт (кэша ещё нет)
        _dot_cfg = noscopedot.build_cfg(Options)
        _dot_cfg_ts = now
    elif now - _dot_cfg_ts >= CROSS_FLAGS_SEC:
        _dot_cfg_ts = now
        if _gui_is_visible():
            _dot_cfg = noscopedot.build_cfg(Options)
        else:
            noscopedot.refresh_flags(_dot_cfg, Options)
    noscopedot.draw_cfg(pme, processHandle, clientBaseAddress, Offsets,
                        _dot_cfg, Options)


def render_active_list(pme, Options, screen_size=None, preview=False):
    """Панель "Активные функции" (v8.4): делегирует features/active_list.
    core.py зовёт через static_layer (тот же паттерн, что у зрителей).

    preview=True — предпоказ (окно настроек в фокусе): показываются ВСЕ
    включённые пользователем строки (ListShow_*), даже если сама функция
    сейчас выключена, и панель не зависит от хоткей-видимости."""
    if screen_size is None:
        try:
            screen_size = (globals.SCREEN_WIDTH, globals.SCREEN_HEIGHT)
        except Exception:
            screen_size = None
    active_list.render_active_list(pme, Options, screen_size=screen_size,
                                   preview=preview)


