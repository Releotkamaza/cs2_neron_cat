import ctypes
import time
import random
import win32api
from ext.datatypes import *
from globals import *

# МОДУЛЬ ИМПУТОВ (только ввод в игру) Здесь только низкоуровневые вводы: ЛКМ и перемещение
# курсора.

# Время удержания ЛКМ (нажатие -> отпускание), мс, случайно. 2026-12-03: было 8-30 мс.
CLICK_HOLD_MIN_MS = 18.0
CLICK_HOLD_MAX_MS = 40.0

# Единая обёртка mouse_event с явными типами (без lookup/маршалинга на
# каждый вызов в горячем цикле кликов/движения).
_mouse_event = ctypes.windll.user32.mouse_event
_mouse_event.argtypes = (ctypes.c_uint, ctypes.c_uint, ctypes.c_uint,
                         ctypes.c_uint, ctypes.c_void_p)
_mouse_event.restype = None

# Наш LEFTDOWN отправлен, но LEFTUP ещё нет (клик прервался исключением или LEFTUP потерялся).
_injected_down = False


def LeftClick(delay_ms=0.0):
    """Клик ЛКМ: пауза delay_ms -> LEFTDOWN -> удержание -> LEFTUP.

    delay_ms - ГОТОВОЕ время в мс (снимает features/triggerbot.py по
    конфигу). None/мусор -> клик без паузы.
    """
    global _injected_down
    try:
        pause_ms = float(delay_ms)
    except (TypeError, ValueError):
        pause_ms = 0.0
    if pause_ms > 0.0:
        time.sleep(pause_ms / 1000.0)
    # Отпускание перед нажатием нужно полуавтомату (ему важен фронт), но только если залипло НАШЕ
    # нажатие.
    if _injected_down:
        try:
            _mouse_event(0x0004, 0, 0, 0, 0)   # LEFTUP
            time.sleep(0.004)
        except Exception:
            pass
        _injected_down = False
    _mouse_event(0x0002, 0, 0, 0, 0)   # LEFTDOWN
    _injected_down = True
    # момент. Попади он в удержание - LEFTUP не уйдёт, и у игрока залипнет стрельба после закрытия
    # чита.
    try:
        time.sleep(random.uniform(CLICK_HOLD_MIN_MS, CLICK_HOLD_MAX_MS) / 1000.0)
    finally:
        try:
            _mouse_event(0x0004, 0, 0, 0, 0)   # LEFTUP
        finally:
            _injected_down = False


_delta_residual = [0.0, 0.0]   # меньше тика, копится между вызовами


def moveMouseDelta(dx, dy):
    """Сдвинуть курсор на относительную дельту (в «тиках» мыши).

    Ровно один MOUSEEVENTF_MOVE. Дробные значения не выбрасываются, а
    копятся в остатке: иначе при маленьком гейне (высокая чувствительность
    или дробный пересчёт) каждый шаг округлялся бы в 0 и прицел бы «стоял».
    Нулевой итоговый сдвиг не отправляем.
    """
    try:
        fx = float(dx) + _delta_residual[0]
        fy = float(dy) + _delta_residual[1]
    except Exception:
        return
    ix = int(round(fx))
    iy = int(round(fy))
    _delta_residual[0] = fx - ix
    _delta_residual[1] = fy - iy
    if ix == 0 and iy == 0:
        return
    _mouse_event(0x0001, ix, iy, 0, 0)


def moveMouseToLocation(pos: Vector2):
    """Переместить курсор В экранную точку pos (абсолютные координаты).

    Дельта считается от ТЕКУЩЕЙ позиции курсора, а не от центра экрана:
    mouse_event(MOUSEEVENTF_MOVE) двигает курсор относительно того места,
    где он уже стоит. Прежний расчёт (pos - центр экрана) корректен только
    когда курсор ровно в центре; после первого же шага он уезжал, и каждый
    следующий вызов добавлял ошибку — нарастающий дрейф мимо цели (аим/RCS).
    """
    if pos.x < 0.0 or pos.y < 0.0:
        return
    cur = getCurrentMousePosition()
    moveMouseDelta(pos.x - cur.x, pos.y - cur.y)


def getCurrentMousePosition():
    """Текущая позиция курсора."""
    pos = win32api.GetCursorPos()
    if pos:
        return Vector2(pos[0], pos[1])
    return Vector2(0, 0)


def release_injected_input():
    """Отпустить кнопки, которые мог оставить воркер, убитый terminate()/kill().

    TerminateProcess не выполняет finally в чужом процессе: LEFTDOWN из triggerbot /
    autoaccept или keybd_event(A/D) из bhop могут «залипнуть». Шлём только UP-события;
    вызывать в главном процессе ПОСЛЕ остановки воркеров (main._shutdown).
    """
    try:
        _mouse_event(0x0004, 0, 0, 0, 0)   # LEFTUP
    except Exception:
        pass
    for _vk in (0x41, 0x44):               # A, D (автострейф bhop)
        try:
            win32api.keybd_event(_vk, win32api.MapVirtualKey(_vk, 0), 0x0002, 0)
        except Exception:
            pass
