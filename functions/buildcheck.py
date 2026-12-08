# -*- coding: utf-8 -*-
"""Проверка, что дамп оффсетов соответствует запущенной CS2.

Зачем: оффсеты меняются от сборки к сборке. Проверено по краш-дампам CS2
( animationsystem.dll +0x390B8x падал 07.10, 13.10, 18.10, 11.11 ):
  m_bIsScoped      7840 -> 7888
  m_bOldIsScoped   7900 -> 7952
  buttons.jump  35873760 -> 35806736
Если CS2 обновилась, а дамп старый, запись в память попадёт в ЧУЖИЕ поля -
это порча игровых структур и краш клиента.

ЧТО СРАВНИВАЕМ:
  * output/info.json:build_number (= 14197) и значение по RVA
    engine2.dll!dwBuildNumber из output/offsets.json, прочитанное в
    работающей игре. Это ОДНО И ТО ЖЕ число (проверено на живой CS2:
    в дампе 14197 -> в игре по этому RVA тоже 14197).
    ВАЖНО: RVA поля (7023896) - это АДРЕС, его нельзя сравнивать со
    значением: так проверка всегда давала "не совпадает" и выключала все
    пишущие фичи (bhop/fovchanger/antiflash/glow/nosmoke).
  * раскладка: dwLocalPlayerPawn / dwEntityList / m_iTeamNum дают разумные
    значения - значит базовые оффсеты те же.

Все ПИШУЩИЕ фичи (fovchanger, antiflash, bhop, glow, nosmoke) обязаны
проверить сборку перед первой записью и отключиться при несовпадении.
"""
from __future__ import annotations

import json
import os
import time

_BASE = os.path.dirname(os.path.abspath(__file__))
_INFO_FILE = os.path.join(_BASE, "..", "output", "info.json")
_OFFSETS_FILE = os.path.join(_BASE, "..", "output", "offsets.json")

_cache = {}

# Повторная проверка после НЕГАТИВНОГО результата. guard() вызывается на
# старте воркера, когда игра может быть ещё в меню/грузит карту: тогда
# dwEntityList == 0 и layout_sane() возвращает False, хотя оффсеты целы.
# Старый код кэшировал False НАВСЕГДА - писающие фичи (fovchanger и др.)
# молчали до перезапуска чита. Положительный результат кэшируем на процесс,
# отрицательный - перепроверяем раз в _GUARD_RETRY_SEC.
_GUARD_RETRY_SEC = 2.0
_guard_fail_ts = {}

# ВАЖНО: положительный кэш привязан к PID игры. После рестарта CS2 (новый
# PID, возможно новая сборка) старый True недействителен: оффсеты могли
# устареть, а записи по ним бьют в чужие поля. Раньше True жил до конца
# процесса чита - FOV/anti-flash молчали или портили память после
# перезапуска игры/обновления.


def dump_build_number():
    """build_number клиента из output/info.json (только для лога)."""
    if "dump" in _cache:
        return _cache["dump"]
    val = None
    try:
        with open(_INFO_FILE, "r", encoding="utf-8") as f:
            val = int(json.load(f).get("build_number", 0)) or None
    except Exception:
        val = None
    _cache["dump"] = val
    return val


def build_offset():
    """RVA dwBuildNumber в engine2.dll (из output/offsets.json)."""
    if "off" in _cache:
        return _cache["off"]
    off = 0
    try:
        with open(_OFFSETS_FILE, "r", encoding="utf-8") as f:
            off = int(json.load(f)["engine2.dll"]["dwBuildNumber"]) or 0
    except Exception:
        off = 0
    _cache["off"] = off
    return off


def dump_engine_build():
    """Номер сборки ИЗ ДАМПА (output/info.json:build_number).

    Именно это число лежит по RVA engine2.dll!dwBuildNumber в работающей
    игре (проверено на живой CS2: в дампе 14197 -> в игре по этому RVA
    тоже 14197). НЕ путать с RVA самого поля (7023896) - это адрес, а не
    значение."""
    return dump_build_number()


def game_engine_build(proc, engine2_base):
    """dwBuildNumber работающей игры (из engine2.dll) или None."""
    off = build_offset()
    if not off or not engine2_base:
        return None
    try:
        from functions import memfuncs
        v = memfuncs.ProcMemHandler.ReadInt(proc, engine2_base + off)
        return int(v) if v else None
    except Exception:
        return None


def layout_sane(proc, client_base, offsets):
    """Базовые оффсеты выглядят правдоподобно?

    Проверяем, что dwLocalPlayerPawn ведёт в объект с разумным m_iTeamNum
    (0..3) и что dwEntityList - ненулевой указатель. Если оффсеты съехали
    (другая сборка), значения будут мусорными."""
    try:
        from functions import memfuncs
        if not client_base or not offsets:
            return True
        lp = memfuncs.ProcMemHandler.ReadPointer(
            proc, client_base + int(offsets.dwLocalPlayerPawn))
        el = memfuncs.ProcMemHandler.ReadPointer(
            proc, client_base + int(offsets.dwEntityList))
        if not el:
            return False
        if lp:
            team = memfuncs.ProcMemHandler.ReadInt(
                proc, lp + int(offsets.m_iTeamNum))
            if team < 0 or team > 3:
                return False
        return True
    except Exception:
        return True


def builds_match(proc, engine2_base, client_base=None, offsets=None):
    """True - дамп соответствует запущенной сборке.

    Если определить не удалось (нет файла/оффсета/процесса) - считаем, что
    совпадает: лучше работать с возможно старым дампом, чем отключить все
    фичи из-за технической неисправности проверки."""
    try:
        dump = dump_build_number()                     # 14197 (НЕ RVA поля!)
        game = game_engine_build(proc, engine2_base)    # то же число из живой игры
        if dump and game and int(dump) != int(game):
            return False
        if client_base is not None and offsets is not None:
            if not layout_sane(proc, client_base, offsets):
                return False
        return True
    except Exception:
        return True


def guard(connector, tag, offsets=None):
    """Проверка для пишущей фичи (True - писать можно).

    Положительный результат кэшируется на процесс: сборка/оффсеты за
    сессию не меняются. Отрицательный - только на _GUARD_RETRY_SEC:
    первый вызов может попасть на загрузку/menu (dwEntityList == 0),
    и старый вечный кэш False выключал фичу до перезапуска чита.
    """
    key = "guard:" + str(tag)
    try:
        proc = connector.ensure_process()
        pid = int(getattr(proc, "process_id", 0) or 0)
    except Exception:
        proc = None
        pid = 0
    cached = _cache.get(key)
    if cached is not None:
        c_pid, c_dump = cached
        if pid and c_pid == pid and c_dump == dump_build_number():
            return True
        # Игра перезапустилась (новый PID) или дамп обновился -> старый
        # положительный результат недействителен, проверяем заново.
        _cache.pop(key, None)
    now = time.time()
    last_fail = _guard_fail_ts.get(key)
    if last_fail is not None and (now - last_fail) < _GUARD_RETRY_SEC:
        return False
    try:
        eng = connector.ensure_module("engine2.dll")
        client = connector.ensure_module("client.dll")
        ok = bool(builds_match(proc, eng, client, offsets))
    except Exception:
        ok = True
    if ok:
        _cache[key] = (pid, dump_build_number())
        _guard_fail_ts.pop(key, None)
    else:
        _guard_fail_ts[key] = now
    return ok


def describe():
    """Строка для лога."""
    try:
        return ("build=%s (output/info.json) engine2!dwBuildNumber RVA=%s" % (
            dump_build_number(), build_offset()))
    except Exception:
        return "build check unavailable"
