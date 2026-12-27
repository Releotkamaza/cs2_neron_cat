# -*- coding: utf-8 -*-
"""Проверка, что дамп оффсетов соответствует запущенной CS2.

Оффсеты едут от сборки к сборке (m_bIsScoped 7840->7888, buttons.jump
35873760->35806736). Запись по старому дампу попадает в чужие поля и
роняет клиент, поэтому все ПИШУЩИЕ фичи (fovchanger, antiflash, bhop,
glow, nosmoke) перед записью зовут guard()/builds_match().

Сравниваем output/info.json:build_number со значением по RVA
engine2.dll!dwBuildNumber из живой игры, плюс правдоподобность раскладки.
RVA поля - это АДРЕС, сравнивать его со значением нельзя (был такой баг).
"""
from __future__ import annotations

import json
import os
import time

_BASE = os.path.dirname(os.path.abspath(__file__))
_INFO_FILE = os.path.join(_BASE, "..", "output", "info.json")
_OFFSETS_FILE = os.path.join(_BASE, "..", "output", "offsets.json")

_cache = {}

# Отрицательный результат перепроверяем раз в _GUARD_RETRY_SEC: guard() вызывается на старте
# воркера, когда игра может быть ещё в меню/загрузке (dwEntityList == 0), и вечный кэш…
_GUARD_RETRY_SEC = 2.0
_guard_fail_ts = {}


def _load_json_file(path):
    """JSON по пути с кэшем по mtime: обновление дампа подхватывается без
    перезапуска, а отсутствие/битый файл не цементируется навсегда."""
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        _cache.pop(("json", path), None)
        return None
    cached = _cache.get(("json", path))
    if cached is not None and cached[0] == mtime:
        return cached[1]
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        data = None
    _cache[("json", path)] = (mtime, data)
    return data


def dump_build_number():
    """build_number клиента из output/info.json (только для лога)."""
    data = _load_json_file(_INFO_FILE)
    if not isinstance(data, dict):
        return None
    try:
        return int(data.get("build_number", 0)) or None
    except Exception:
        return None


def build_offset():
    """RVA dwBuildNumber в engine2.dll (из output/offsets.json)."""
    data = _load_json_file(_OFFSETS_FILE)
    if not isinstance(data, dict):
        return 0
    try:
        return int(data["engine2.dll"]["dwBuildNumber"]) or 0
    except Exception:
        return 0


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
