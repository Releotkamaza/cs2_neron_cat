# -*- coding: utf-8 -*-
"""Хоткеи чита: открыть/скрыть окно настроек и закрыть чита.

Клавиши настраиваются в GUI (Hotkey_OpenMenu / Hotkey_CloseCheat) и
опрашиваются по фронту нажатия (GetAsyncKeyState) - так же, как остальные
тумблеры в functions/toggle_registry.py.

Отдельно от тумблеров функций, потому что:
  * "открыть окно" - действие, а не переключение настроек;
  * "закрыть чита" - выход из процесса (FOV/вспышка/glow возвращаются в
    игру, конфиг сохраняется, все процессы гасятся).

## Окно бинда (CaptureGuard)

Пока GUI назначает клавишу, нажатия НЕ должны ничего выполнять. Раньше это
делал булев флаг `capture`, но он залипал (если GUI не успел снять флаг -
например, окно закрыли прямо во время бинда), и тогда хоткеи чита не
работали ВООБЩЕ ("чит игнорирует оба бинда").

Поэтому окно бинда задаётся ВРЕМЕННЫМИ МЕТКАМИ в SharedFlags:
  * `capture_ts` - GUI обновляет его каждый кадр, пока идёт захват клавиши;
  * `bind_ts` + `bind_key` - GUI пишет после назначения (кто и когда).

Движок глушит действия, пока метка свежая, и игнорирует фронт только что
назначенной клавиши. Если GUI умер/завис - метки перестают обновляться, окно
бинда истекает само, хоткеи снова работают.
"""
import time

import win32api

KEY_OPEN_MENU = "Hotkey_OpenMenu"
KEY_CLOSE_CHEAT = "Hotkey_CloseCheat"

CAPTURE_WINDOW = 1.0     # столько секунд после последнего capture_ts всё глушится
BIND_WINDOW = 0.8        # столько секунд после бинда игнорируем фронт назначенной клавиши
FLAGS_REFRESH = 0.05     # как часто читаем метки из Flags (SharedFlags)


class CaptureGuard:
    """Состояние «идёт бинд» по временным меткам из Flags."""

    def __init__(self, window=CAPTURE_WINDOW, bind_window=BIND_WINDOW):
        self._window = window
        self._bind_window = bind_window
        self._capture_ts = 0.0
        self._bind_ts = 0.0
        self._bind_key = 0
        self._ts = 0.0

    def update(self, Flags, now=None):
        """Подтянуть метки из Flags (дёшево: обновляем не чаще 50 мс)."""
        if Flags is None:
            return
        now = time.time() if now is None else now
        if now - self._ts < FLAGS_REFRESH:
            return
        self._ts = now
        try:
            cap_ts = float(Flags.get("capture_ts", 0) or 0)
        except Exception:
            cap_ts = 0.0
        if cap_ts > self._capture_ts:
            self._capture_ts = cap_ts
        try:
            bts = float(Flags.get("bind_ts", 0) or 0)
            bkey = int(Flags.get("bind_key", 0) or 0)
        except Exception:
            bts, bkey = 0.0, 0
        if bts > self._bind_ts and bkey:
            self._bind_ts = bts
            self._bind_key = bkey

    def muted(self, now=None):
        """True - сейчас идёт бинд, действия выполнять нельзя."""
        now = time.time() if now is None else now
        return (now - self._capture_ts) < self._window

    def skip_key(self, code, now=None):
        """True - этот фронт эхо только что назначенной клавиши."""
        now = time.time() if now is None else now
        return (bool(self._bind_key) and code == self._bind_key
                and (now - self._bind_ts) < self._bind_window)


class SysHotkeyEngine:
    """Фронт нажатия по VK-кодам из настроек.

    poll() возвращает список сработавших действий: "open" / "close".
    """

    def __init__(self, keys=None, guard=None):
        self._keys = list(keys or ((KEY_OPEN_MENU, "open"),
                                    (KEY_CLOSE_CHEAT, "close")))
        self._prev = {}
        self._guard = guard or CaptureGuard()

    @staticmethod
    def _pressed(code):
        try:
            return bool(win32api.GetAsyncKeyState(int(code)) & 0x8000)
        except Exception:
            return False

    def poll(self, local_opts, Flags=None):
        now = time.time()
        self._guard.update(Flags, now)
        if self._guard.muted(now):
            # Идёт бинд: фиксируем текущее состояние клавиш (а не clear()),
            # чтобы удержание после бинда не дало ложный фронт.
            for key, _action in self._keys:
                try:
                    code = int(local_opts.get(key, 0) or 0)
                except Exception:
                    code = 0
                self._prev[key] = self._pressed(code) if code > 0 else False
            return []
        fired = []
        for key, action in self._keys:
            try:
                code = int(local_opts.get(key, 0) or 0)
            except Exception:
                code = 0
            pressed = self._pressed(code) if code > 0 else False
            was = self._prev.get(key, False)
            self._prev[key] = pressed
            if pressed and not was:
                if self._guard.skip_key(code, now):
                    continue      # это клавиша, которую только что назначили
                fired.append(action)
        return fired
