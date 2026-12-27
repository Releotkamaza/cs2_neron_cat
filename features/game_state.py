"""Общий пул состояния матча (game phase).

Один источник истины для всех фич процесса: фаза игры читается из
`C_CSGameRules::m_gamePhase`, кладётся в модульный кэш-пул и раздаётся
тем, кому нужно (автопринятие, в перспективе - гейтинг всех пишущих фич
в лобби/по окончании матча). Аналог общих пулов BVH (`features/bvh`) и
активного оружия: логика чтения не дублируется по фичам.

Оффсеты НЕ хардкодятся:
  * база  - `Offsets.offset.dwGameRules` (output/offsets.json);
  * поле  - `Offsets.offset.m_gamePhase` (output/client_dll.json,
            C_CSGameRules; значение берётся из дампа, не хардкодится).

Пул потокобезопасен и живёт в пределах процесса: разные воркеры читают
фазу каждый сам (RPM дешёвый), но код чтения/трактовки один.
"""

import threading
import time

from functions import memfuncs

# --- GamePhase (C_CSGameRules::m_gamePhase) ---
PHASE_INIT = 0            # лобби/инициализация, матча нет
PHASE_PREGAME = 1         # pregame / warmup
PHASE_START_GAME = 2      # начало игры (раунд/матч стартовал)
PHASE_TEAM_SIDE_SWITCH = 3  # смена сторон / pre-round
PHASE_HALF_ENDED = 4      # половина матча завершена
PHASE_GAME_ENDED = 5      # матч завершён / рестарт
PHASE_STALEMATE = 6       # ничья
PHASE_GAME_OVER = 7       # игра окончена

PHASE_NAMES = {
    PHASE_INIT: "init",
    PHASE_PREGAME: "pregame",
    PHASE_START_GAME: "start_game",
    PHASE_TEAM_SIDE_SWITCH: "team_side_switch",
    PHASE_HALF_ENDED: "half_ended",
    PHASE_GAME_ENDED: "game_ended",
    PHASE_STALEMATE: "stalemate",
    PHASE_GAME_OVER: "game_over",
}

# В матче (хоть что-то уже идёт): всё, кроме init.
MATCH_PHASES = frozenset(
    (PHASE_PREGAME, PHASE_START_GAME, PHASE_TEAM_SIDE_SWITCH,
     PHASE_HALF_ENDED, PHASE_GAME_ENDED, PHASE_STALEMATE, PHASE_GAME_OVER)
)

# Игра идёт прямо сейчас (раунд/перемирие перед раундом).
LIVE_MATCH_PHASES = frozenset((PHASE_START_GAME, PHASE_TEAM_SIDE_SWITCH))

# Фазы завершения матча (заставки итогов половины/матча и овертайма).
REST_PHASES = frozenset((PHASE_HALF_ENDED, PHASE_GAME_ENDED,
                         PHASE_STALEMATE, PHASE_GAME_OVER))

# Пул: один на процесс. Ключ - pid игры, чтобы после рестарта CS2 не
# отдавать фазу старого процесса.
_LOCK = threading.Lock()
_POOL = {
    "pid": 0,
    "phase": None,     # фаза 0..7 или None (лобби/нет GameRules)
    "round": None,     # m_nRoundStartCount последнего валидного чтения
    "ts": 0.0,         # time.time() последнего валидного чтения
    "rules": 0,        # адрес C_CSGameRules (для диагностики)
    "read_ts": 0.0,    # последняя попытка чтения (в т.ч. неудачная)
}


def phase_name(phase):
    """Человеческое имя фазы (для логов)."""
    return PHASE_NAMES.get(phase, "unknown" if phase is not None else "none")


def in_match(phase):
    """True = матч уже идёт (что угодно, кроме лобби)."""
    return phase in MATCH_PHASES


def in_live_match(phase):
    """True = прямо сейчас идёт раунд/перерыв (фазы 2-3). В pregame и на
    экране конца матча False: там автоприём обязан работать."""
    return phase in LIVE_MATCH_PHASES


def in_rest(phase):
    """True = матч на заставке завершения (фазы 4-7): писатели в память
    возвращают дефолтные значения и молчат до следующего матча/раунда."""
    return phase in REST_PHASES


def in_lobby(phase):
    """True = init/лобби (или фазу прочитать не удалось - игра в меню, без
    загруженной карты, dwGameRules = 0)."""
    return phase is None or phase == PHASE_INIT


def reset():
    """Сбросить пул (смена процесса/выход из игры)."""
    with _LOCK:
        _POOL["pid"] = 0
        _POOL["phase"] = None
        _POOL["round"] = None
        _POOL["ts"] = 0.0
        _POOL["rules"] = 0
        _POOL["read_ts"] = 0.0


def pool():
    """Снимок пула (диагностика)."""
    with _LOCK:
        return dict(_POOL)


def _pid_of(process):
    try:
        return int(getattr(process, "process_id", 0)
                   or getattr(process, "pid", 0) or 0)
    except Exception:
        return 0


def _read_state(process, client, o_gamerules, o_phase, o_round):
    """Сырое чтение C_CSGameRules: (rules, phase, round, read_ok).

    read_ok=False - чтение не удалось (игра закрыта/перезапуск): пул
    сохраняет последнее значение. read_ok=True и rules=0 - ИГРА В МЕНЮ
    (GameRules нет): это состояние «лобби», а НЕ ошибка - иначе пул
    навсегда залипал бы в фазе последнего матча (автоприём умирал после
    первой игры, автофокус не срабатывал)."""
    if not o_gamerules or not o_phase:
        return 0, None, None, False
    try:
        rules = int(memfuncs.ProcMemHandler.ReadPointer(process,
                                                        client + o_gamerules))
        if not rules:
            return 0, None, None, True
        raw = int(memfuncs.ProcMemHandler.ReadInt(process, rules + o_phase))
        rnd = None
        if o_round:
            try:
                rnd = int(memfuncs.ProcMemHandler.ReadInt(process,
                                                          rules + o_round))
                if rnd < 0:
                    rnd = None
            except Exception:
                rnd = None
        if raw not in PHASE_NAMES:
            # Мусор в поле: чтение недостоверно, держим последнее значение.
            return rules, None, rnd, False
        return rules, raw, rnd, True
    except Exception:
        return 0, None, None, False


def _refresh(process, client, offsets, max_age):
    """Одно чтение на max_age для фазы и счётчика раундов; возвращает
    снимок пула (dict)."""
    try:
        o_gamerules = int(getattr(offsets, "dwGameRules", 0) or 0)
        o_phase = int(getattr(offsets, "m_gamePhase", 0) or 0)
        o_round = int(getattr(offsets, "m_nRoundStartCount", 0) or 0)
    except Exception:
        return dict(_POOL)
    pid = _pid_of(process)
    now = time.time()
    with _LOCK:
        if _POOL["pid"] != pid:
            _POOL["pid"] = pid
            _POOL["phase"] = None
            _POOL["round"] = None
            _POOL["ts"] = 0.0
            _POOL["rules"] = 0
            _POOL["read_ts"] = 0.0
        if _POOL["read_ts"] and (now - _POOL["read_ts"]) < max_age:
            return dict(_POOL)
    # Чтение вне лока: RPM не держит пул, параллельные читатели получат
    # последнее известное состояние.
    rules, phase, rnd, ok = _read_state(process, client, o_gamerules,
                                        o_phase, o_round)
    with _LOCK:
        _POOL["read_ts"] = now
        if ok:
            _POOL["ts"] = now
            _POOL["rules"] = rules
            _POOL["phase"] = phase
            if rnd is not None:
                _POOL["round"] = rnd
            if not rules:
                _POOL["round"] = None
        return dict(_POOL)


def refresh(process, client, offsets, max_age=0.1):
    """Фаза игры из пула; чтение памяти - не чаще max_age секунд.

    offsets - объект Offsets (SimpleNamespace.offset / dataclass Offset):
    берём `dwGameRules` и `m_gamePhase`. Возвращает int 0..7 или None
    (лобби/нет карты)."""
    return _refresh(process, client, offsets, max_age).get("phase")


def round_start(process, client, offsets, max_age=0.1):
    """C_CSGameRules::m_nRoundStartCount из того же пула: растёт на старте
    каждого раунда. None - счётчик недоступен (меню/нет поля в дампе)."""
    return _refresh(process, client, offsets, max_age).get("round")


def get(process, client, offsets, max_age=0.1):
    """Псевдоним refresh (читаемее в местах вызова)."""
    return refresh(process, client, offsets, max_age=max_age)
