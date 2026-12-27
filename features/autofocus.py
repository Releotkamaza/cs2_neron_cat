"""Фокус окна CS2: поиск окна игры и перевод его на передний план.

Вынесено из автоприёма (`features/autoaccept.py`), чтобы одной и той же
функцией пользовались и автоприём, и автофокус при старте раунда
(`main.py` + общий пул `features/game_state.py`).

## Почему одного SetForegroundWindow мало

Windows запрещает фоновому процессу забирать фокус: `SetForegroundWindow`
возвращает True, но фокус не меняется. Раньше это лечилось только
Alt-трюком, и автофокус на старте раунда молча не срабатывал (живой
баг 2026-12-11: автоприём ожил, фокус - нет).

Теперь три уровня, от мягкого к жёсткому:
  1. Alt-трюк + BringWindowToTop + SetForegroundWindow;
  2. AttachThreadInput к потоку текущего foreground-окна: пока потоки
     связаны, ограничение на смену фокуса не действует;
  3. SwitchToThisWindow (как Alt+Tab) - работает, даже когда оба способа
     выше проигнорированы.
Каждый шаг проверяется по `GetForegroundWindow`.

Журнал попыток: только при FILE_LOGS (globals.log_path), иначе файлов нет.
"""

import ctypes
import os
import time
from ctypes import wintypes

import win32api
import win32con
import win32gui

CS2_TITLE = "Counter-Strike 2"
CS2_CLASS = "SDL_app"

_LOG_NAME = "neron_autofocus.log"
_LOG_MAX = 256 * 1024

_user32 = ctypes.windll.user32
_user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND,
                                             ctypes.POINTER(wintypes.DWORD)]
_user32.GetWindowThreadProcessId.restype = wintypes.DWORD
_user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD,
                                      wintypes.BOOL]
_user32.AttachThreadInput.restype = wintypes.BOOL
_user32.SetForegroundWindow.argtypes = [wintypes.HWND]
_user32.SetForegroundWindow.restype = wintypes.BOOL
_user32.BringWindowToTop.argtypes = [wintypes.HWND]
_user32.BringWindowToTop.restype = wintypes.BOOL
_user32.SetFocus.argtypes = [wintypes.HWND]
_user32.SetFocus.restype = wintypes.HWND
_user32.SwitchToThisWindow.argtypes = [wintypes.HWND, wintypes.BOOL]
_user32.SwitchToThisWindow.restype = None
_user32.IsIconic.argtypes = [wintypes.HWND]
_user32.IsIconic.restype = wintypes.BOOL
_user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
_user32.ShowWindow.restype = wintypes.BOOL
_user32.GetForegroundWindow.restype = wintypes.HWND


def log_event(msg):
    """Строка диагностики автофокуса в runtime-лог (только при FILE_LOGS).

    Никогда не бросает: диагностика не должна ломать фокус."""
    try:
        import globals as _g
        path = _g.log_path(_LOG_NAME)
        if not path:
            return
        try:
            if os.path.getsize(path) > _LOG_MAX:
                os.remove(path)
        except Exception:
            pass
        with open(path, "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def find_cs2_window():
    """HWND окна CS2 или 0. Заголовок, затем класс SDL (окно игры без
    заголовка при загрузке)."""
    try:
        return (win32gui.FindWindow(None, CS2_TITLE)
                or win32gui.FindWindow(CS2_CLASS, None) or 0)
    except Exception:
        return 0


def _foreground():
    try:
        return int(win32gui.GetForegroundWindow() or 0)
    except Exception:
        return 0


def _thread_of(hwnd):
    try:
        return int(_user32.GetWindowThreadProcessId(int(hwnd), None) or 0)
    except Exception:
        return 0


def _is_foreground(hwnd, wait=0.0):
    """Ждать до `wait` секунд, пока фокус окажется на hwnd."""
    deadline = time.time() + max(0.0, wait)
    while True:
        if _foreground() == int(hwnd):
            return True
        if time.time() >= deadline:
            return False
        time.sleep(0.05)


def force_foreground(hwnd):
    """Перевести окно на передний план. True = фокус на нём."""
    if not hwnd:
        return False
    hwnd = int(hwnd)
    try:
        if _user32.IsIconic(hwnd):
            _user32.ShowWindow(hwnd, win32con.SW_RESTORE)
    except Exception:
        pass
    if _is_foreground(hwnd):
        return True

    fg_before = _foreground()
    our_tid = int(win32api.GetCurrentThreadId() or 0)

    # --- 1-2. Alt-трюк и связка потоков ---
    fg_tid = _thread_of(fg_before) if fg_before else 0
    attached = False
    try:
        if fg_tid and fg_tid != our_tid:
            attached = bool(_user32.AttachThreadInput(our_tid, fg_tid, True))
        win32api.keybd_event(0x12, 0, 0, 0)
        win32api.keybd_event(0x12, 0, 2, 0)
        _user32.BringWindowToTop(hwnd)
        try:
            win32gui.SetForegroundWindow(hwnd)
        except Exception:
            pass
        try:
            _user32.SetFocus(hwnd)
        except Exception:
            pass
        if _is_foreground(hwnd, wait=0.5):
            log_event("focus ok (attach=%s) fg %s -> %s"
                      % (attached, fg_before, hwnd))
            return True
    except Exception as e:
        log_event("focus step1 ex: %r" % (e,))
    finally:
        if attached and fg_tid:
            try:
                _user32.AttachThreadInput(our_tid, fg_tid, False)
            except Exception:
                pass

    # --- 3. SwitchToThisWindow (аналог Alt+Tab) ---
    try:
        _user32.SwitchToThisWindow(hwnd, True)
        if _is_foreground(hwnd, wait=0.5):
            log_event("focus ok (switch) fg %s -> %s" % (fg_before, hwnd))
            return True
    except Exception as e:
        log_event("focus step2 ex: %r" % (e,))

    # --- 4. Последняя попытка: minimize/restore снимает блокировку ---
    try:
        _user32.ShowWindow(hwnd, win32con.SW_MINIMIZE)
        time.sleep(0.05)
        _user32.ShowWindow(hwnd, win32con.SW_RESTORE)
        win32gui.SetForegroundWindow(hwnd)
        if _is_foreground(hwnd, wait=0.7):
            log_event("focus ok (restore) fg %s -> %s" % (fg_before, hwnd))
            return True
    except Exception as e:
        log_event("focus step3 ex: %r" % (e,))

    log_event("focus FAILED: fg=%s target=%s now=%s"
              % (fg_before, hwnd, _foreground()))
    return False


def focus_cs2():
    """Найти окно CS2 и сфокусировать. True = фокус на игре."""
    return force_foreground(find_cs2_window())


def cs2_focused():
    """CS2 сейчас в фокусе?"""
    try:
        hwnd = find_cs2_window()
        return bool(hwnd) and _foreground() == int(hwnd)
    except Exception:
        return False
