import ctypes
# ОБЯЗАТЕЛЬНО явно: ctypes.wintypes не подгружается сам с ctypes - раньше работало только…
import ctypes.wintypes
import win32gui, win32con

from functions import logutil

user32 = ctypes.WinDLL('user32', use_last_error=True)
SetWindowDisplayAffinity = user32.SetWindowDisplayAffinity
SetWindowDisplayAffinity.argtypes = ctypes.wintypes.HWND, ctypes.wintypes.DWORD
SetWindowDisplayAffinity.restype = ctypes.wintypes.BOOL
WDA_EXCLUDEFROMCAPTURE = 0x00000011
WDA_NONE = 0x00000000

HIDDEN = False
STREAMPROOF = False

def toggle_dpg():
    """Показать окно настроек, если оно скрыто; спрятать, если открыто.

    Окно скрыто из панели задач (WS_EX_TOOLWINDOW), поэтому и открыть, и
    спрятать его можно только хоткеем (Hotkey_OpenMenu). Вызывается из
    главного процесса (окно живёт в процессе GUI) - ShowWindow/
    SetForegroundWindow работают между процессами.
    True - окно открыто."""
    global HIDDEN
    global STREAMPROOF
    hwnd = win32gui.FindWindow(None, "NERON")
    if not hwnd:
        return False
    try:
        visible = bool(win32gui.IsWindowVisible(hwnd))
    except Exception:
        visible = False
    if visible:
        try:
            win32gui.ShowWindow(hwnd, win32con.SW_HIDE)
        except Exception:
            pass
        HIDDEN = True
        return False
    try:
        win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
    except Exception:
        pass
    if STREAMPROOF:
        try:
            SetWindowDisplayAffinity(hwnd, WDA_NONE)
            SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
        except Exception:
            pass
    HIDDEN = False
    try:
        win32gui.SetForegroundWindow(hwnd)
    except Exception:
        pass
    return True


def streamproof_toggle():
    global STREAMPROOF
    hwnd1 = win32gui.FindWindow(None, "NERON")
    hwnd2 = win32gui.FindWindow(None, "ESP-Overlay")
    # Окно может быть не создано/уже закрыто (хоткей до старта или после
    # выхода): без guard'а pywintypes.error летел в поток keyboard.
    if not hwnd1 and not hwnd2:
        return
    if STREAMPROOF:
        logutil.info("STREAMPROOF OFF")
        # SetWindowDisplayAffinity через ctypes возвращает 0 при ошибке, но оборачиваем вызовы на случай
        # исключения (хоткей идёт из потока keyboard - необработанное исключение там…
        for h in (hwnd1, hwnd2):
            if not h:
                continue
            try:
                SetWindowDisplayAffinity(h, WDA_NONE)
            except Exception as e:
                logutil.debug(f"[streamproof] OFF hwnd={h}: {e}")
        STREAMPROOF = False
    elif not STREAMPROOF:
        logutil.info("STREAMPROOF ON")
        for h in (hwnd1, hwnd2):
            if not h:
                continue
            try:
                SetWindowDisplayAffinity(h, WDA_EXCLUDEFROMCAPTURE)
            except Exception as e:
                logutil.debug(f"[streamproof] ON hwnd={h}: {e}")
        STREAMPROOF = True