import ctypes
import time
import random
import win32api
from ext.datatypes import *
from globals import *

# Время удержания ЛКМ (нажатие -> отпускание), мс, случайно.
# 2026-12-03: было 8-30 мс. При кадрах игры 20-30 мс (в логе ESP frame_max
# доходил до 30 мс) такое нажатие могло попасть МЕЖДУ опросами ввода: игра
# видела "нажато", но не видела "отпущено". Для автоматического оружия (AK)
# это незаметно - оно стреляет, пока кнопка зажата, а полуавтомат (Deagle)
# требует именно отпускания: пока игра считает ЛКМ зажатой, следующий выстрел
# не происходит вообще. Отсюда "с AK работает, с диглом стрелять нельзя".
CLICK_HOLD_MIN_MS = 18.0
CLICK_HOLD_MAX_MS = 40.0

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
    # Отпускание перед нажатием нужно полуавтомату (ему важен фронт), но
    # только если залипло НАШЕ нажатие
    if _injected_down:
        try:
            ctypes.windll.user32.mouse_event(0x0004, 0, 0, 0, 0)   # LEFTUP
            time.sleep(0.004)
        except Exception:
            pass
        _injected_down = False
    ctypes.windll.user32.mouse_event(0x0002, 0, 0, 0, 0)   # LEFTDOWN
    _injected_down = True
    # try/finally: main._shutdown убивает воркеры terminate()/kill() в любой
    # момент. Попади он в удержание - LEFTUP не уйдёт, и у игрока залипнет
    # стрельба после закрытия чита.
    try:
        time.sleep(random.uniform(CLICK_HOLD_MIN_MS, CLICK_HOLD_MAX_MS) / 1000.0)
    finally:
        try:
            ctypes.windll.user32.mouse_event(0x0004, 0, 0, 0, 0)   # LEFTUP
        finally:
            _injected_down = False


_delta_residual = [0.0, 0.0]   # меньше тика, копится между вызовами


def moveMouseDelta(dx, dy):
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
    ctypes.windll.user32.mouse_event(0x0001, ix, iy, 0, 0)


def moveMouseToLocation(pos: Vector2):
    if pos.x < 0.0 and pos.y < 0.0:
        return
    cur = getCurrentMousePosition()
    moveMouseDelta(pos.x - cur.x, pos.y - cur.y)


def getCurrentMousePosition():
    """Текущая позиция курсора."""
    pos = win32api.GetCursorPos()
    if pos:
        return Vector2(pos[0], pos[1])
    return Vector2(0, 0)
