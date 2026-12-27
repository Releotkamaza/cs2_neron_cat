# -*- coding: utf-8 -*-
"""Окна чита: убрать из панели задач и из Alt+Tab.

WS_EX_TOOLWINDOW вместо WS_EX_APPWINDOW: окно перестаёт отображаться в
панели задач и в Alt+Tab, но продолжает работать (оверлей рисуется, GUI
кликабелен). Функционал не теряется - меняется только видимость в списке
окон.

Иконку окна ставить нечем: Windows 11 рисует в панели задач иконку
приложения (exe), а не WM_SETICON окна, - поэтому своей иконки в панели
задач не добиться (и не нужно: окна оттуда убраны, а окно настроек
открывается хоткеем).
"""
from __future__ import annotations

import ctypes
import os
import time
import uuid

GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000

_user32 = ctypes.windll.user32

# --- сигнатуры (иначе 64-битные HANDLE не преобразуются) ---
_user32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
_user32.FindWindowW.restype = ctypes.c_void_p
_user32.GetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int]
_user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
_user32.SetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
_user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
_shell32 = ctypes.windll.shell32
_shell32.SHChangeNotify.argtypes = [ctypes.c_long, ctypes.c_uint, ctypes.c_void_p,
                                    ctypes.c_void_p]
_shell32.SHChangeNotify.restype = None
_kernel32 = ctypes.windll.kernel32
_kernel32.GetConsoleWindow.restype = ctypes.c_void_p
_user32.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
_user32.ShowWindow.restype = ctypes.c_bool
_user32.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                                 ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                 ctypes.c_int, ctypes.c_uint]
_user32.SetWindowPos.restype = ctypes.c_bool

SW_HIDE = 0
SW_SHOWNOACTIVATE = 4

# SetWindowPos: не двигать/не менять размер/не менять z-order, но применить
# новый ex-style (без FRAMECHANGED Explorer не пересчитывает кнопку).
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020

# SHChangeNotify(SHCNE_ASSOCCHANGED) - Explorer пересчитывает кнопки панели задач.
SHCNE_ASSOCCHANGED = 0x08000000
SHCNF_IDLIST = 0x0000
_last_poke = 0.0
POKE_INTERVAL = 10.0


def _poke_taskbar(force=False):
    """Попросить Explorer пересчитать кнопки панели задач (троттлинг)."""
    global _last_poke
    now = time.time()
    if not force and now - _last_poke < POKE_INTERVAL:
        return
    _last_poke = now
    try:
        _shell32.SHChangeNotify(SHCNE_ASSOCCHANGED, SHCNF_IDLIST, None, None)
    except Exception:
        pass

_log_path = None
_log_checked = False


def _log(msg):
    """Диагностика в runtime-логе (вне дерева проекта)."""
    global _log_path, _log_checked
    try:
        if not _log_checked:
            _log_checked = True
            try:
                import globals as _globals
                _log_path = _globals.log_path("taskbar_state.log")
            except Exception:
                _log_path = None
        if not _log_path:
            return
        with open(_log_path, "a", encoding="utf-8") as f:
            f.write("t=%.1f %s\n" % (time.time(), msg))
    except Exception:
        pass


def _find_window(title):
    try:
        hwnd = _user32.FindWindowW(None, title)
        return int(hwnd) if hwnd else 0
    except Exception:
        return 0


# --- ITaskbarList::DeleteTab ---
# WS_EX_TOOLWINDOW прячет кнопку не всегда: Explorer создаёт её по факту показа окна, и смена
# стиля после этого кнопку не убирает.
class _GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_ulong),
                ("Data2", ctypes.c_ushort),
                ("Data3", ctypes.c_ushort),
                ("Data4", ctypes.c_ubyte * 8)]


def _guid(s):
    u = uuid.UUID(s)
    g = _GUID()
    ctypes.memmove(ctypes.byref(g), u.bytes_le, 16)
    return g


_CLSID_TASKBAR_LIST = _guid("56FDF344-FD6D-11d0-958A-006097C9A090")
_IID_ITASKBAR_LIST = _guid("56FDF342-FD6D-11d0-958A-006097C9A090")


def _delete_tab(hwnd):
    """ITaskbarList::DeleteTab(hwnd) - убрать кнопку окна из панели задач.

    Возвращает строку с HRESULT-ами для лога (или None, если COM не дал
    объект). Ошибки не пробрасываются: это косметика."""
    _ole32 = None
    hr_ci = -1
    try:
        ole32 = ctypes.WinDLL("ole32")
        _ole32 = ole32
        hr_ci = ole32.CoInitializeEx(None, 0x2)  # STA; RPC_E_CHANGED_MODE ок
        p = ctypes.c_void_p()
        hr = ole32.CoCreateInstance(ctypes.byref(_CLSID_TASKBAR_LIST), None, 1,
                                    ctypes.byref(_IID_ITASKBAR_LIST),
                                    ctypes.byref(p))
        if hr != 0 or not p:
            return "CoCreateInstance hr=%#x" % (hr & 0xFFFFFFFF)
        vt = ctypes.cast(p, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
        proto = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)
        hr_init = proto(vt[3])(p)
        hr_del = 0
        if hr_init == 0:
            hr_del = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p,
                                        ctypes.c_void_p)(vt[5])(p, hwnd)
        proto(vt[2])(p)  # Release
        return ("HrInit=%#x DeleteTab=%#x"
                % (hr_init & 0xFFFFFFFF, hr_del & 0xFFFFFFFF))
    except Exception as e:
        return "DeleteTab FAILED: %r" % (e,)
    finally:
        # CoInitializeEx вернул S_OK (0) или S_FALSE (1) - балансный
        # CoUninitialize обязателен (иначе копим COM-апартамент на потоках).
        if _ole32 is not None and hr_ci in (0, 1):
            try:
                _ole32.CoUninitialize()
            except Exception:
                pass


def _get_exstyle(hwnd):
    try:
        return int(_user32.GetWindowLongPtrW(ctypes.c_void_p(hwnd), GWL_EXSTYLE))
    except Exception:
        return 0


def _apply_exstyle(hwnd, hard=False):
    """Снять APPWINDOW, поставить TOOLWINDOW и заставить Explorer это
    увидеть.

    Одного SetWindowLongPtr недостаточно: окно raylib/GLFW создаётся
    видимым с WS_EX_APPWINDOW, Explorer успевает создать кнопку, а после
    смены стиля «призрачная» кнопка ESP-Overlay остаётся висеть (жалоба
    18.11). Поэтому:
      * SetWindowPos(SWP_FRAMECHANGED) - применить стиль;
      * hard: короткий hide/show - заставить панель задач пересоздать
        кнопку уже без APPWINDOW.
    Окно прозрачное и ничего не рисует до первого кадра, мигание
    незаметно."""
    ex = _get_exstyle(hwnd)
    new = (ex | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW
    if new != ex:
        _user32.SetWindowLongPtrW(ctypes.c_void_p(hwnd), GWL_EXSTYLE, new)
    _user32.SetWindowPos(ctypes.c_void_p(hwnd), None, 0, 0, 0, 0,
                         SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER |
                         SWP_NOACTIVATE | SWP_FRAMECHANGED)
    if hard:
        _user32.ShowWindow(ctypes.c_void_p(hwnd), SW_HIDE)
        _user32.ShowWindow(ctypes.c_void_p(hwnd), SW_SHOWNOACTIVATE)
    ok = bool(_get_exstyle(hwnd) & WS_EX_TOOLWINDOW)
    return ok


def hide_from_taskbar(title, hard=False):
    """Скрыть окно с указанным заголовком из панели задач/Alt+Tab.

    hard=True - дополнительно hide/show, чтобы убрать уже созданную
    кнопку (окно успело показаться до смены стиля).
    True - окно найдено и переведено в режим tool-окна."""
    hwnd = _find_window(title)
    if not hwnd:
        return False
    try:
        ex = _get_exstyle(hwnd)
        already = bool(ex & WS_EX_TOOLWINDOW) and not (ex & WS_EX_APPWINDOW)
        if already and not hard:
            # Уже tool-окно: не дёргаем SetWindowPos/COM и не пишем в лог
            # на каждый вызов ensure() (лог рос от периодических проверок).
            return True
        ok = _apply_exstyle(hwnd, hard=hard)
        dt = _delete_tab(hwnd)
        _log("hide %r hwnd=%#x ex=%#x already=%s ok=%s dt=%s"
             % (title, hwnd, ex, already, ok, dt))
        if ok and (not already or hard):
            _poke_taskbar(force=hard)
        return ok
    except Exception as e:
        _log("hide %r FAILED: %r" % (title, e))
        return False


def ensure(title, timeout=15.0, interval=1.0, hard=False):
    """Дождаться окна и скрыть его из панели задач.

    Нужно там, где окно появляется позже вызова: у GUI окно настроек
    создаётся dearpyg'ом, и если не поймать его сразу - кнопка в панели
    задач успевает появиться (и иногда остаётся там навсегда).

    True - окно найдено и скрыто."""
    deadline = time.time() + max(0.0, float(timeout))
    while True:
        if hide_from_taskbar(title, hard=hard):
            return True
        if time.time() >= deadline:
            _log("ensure %r: окно не появилось за %.1f c" % (title, timeout))
            return False
        time.sleep(max(0.05, float(interval)))


def hide_console_from_taskbar():
    """Убрать окно консоли из панели задач, но ОСТАВИТЬ его видимым.

    Релизное требование: при запуске без сокрытия консоли в консоли видно
    только приветственную надпись и ссылку - значит, окно консоли должно
    остаться на экране. Но его кнопка в панели задач (иконка питона) не
    нужна -> убираем только из панели задач (WS_EX_TOOLWINDOW)."""
    try:
        hwnd = int(_kernel32.GetConsoleWindow() or 0)
        if not hwnd:
            return False
        ex = _get_exstyle(hwnd)
        new = (ex | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW
        if new != ex:
            _user32.SetWindowLongPtrW(ctypes.c_void_p(hwnd), GWL_EXSTYLE, new)
        dt = _delete_tab(hwnd)
        _log("console out of taskbar hwnd=%#x ex=%#x -> %#x dt=%s"
             % (hwnd, ex, new, dt))
        return True
    except Exception as e:
        _log("hide_console_from_taskbar FAILED: %r" % (e,))
    return False
