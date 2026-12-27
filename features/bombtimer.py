from functions import memfuncs
from functions import logutil
from functions.process_watcher import ProcessConnector
import json
import os
import time

# --- Игровые константы (не оффсеты) ---
FALLBACK_BOMB_TIME = 40.0   # стандартный таймер C4; реальное значение читаем из m_flTimerLength
DEFUSE_EPS = 0.05           # допуск в сравнении "дефьюз дольше бомбы"
SCAN_INTERVAL = 0.05        # период воркера
PLANT_DURATION = 3.0        # длительность установки C4, с (игровая константа)
PLANT_TOTAL_RANGE = (1.0, 10.0)  # правдоподобная измеренная длительность установки
ARM_TIME_MIN = 10.0         # m_fArmedTime меньше -> это не абсолютное игровое время
C4_ITEM_DEF_INDEX = 49      # m_iItemDefinitionIndex у C4 (weapon_c4)
LIFESTATE_ALIVE = 0  # m_lifeState (1 байт, 852): жив = 0; ранее Int==256 зависел от соседнего байта…

# --- Структурные константы entity-листа ---
# Те же значения, что в noscopedot.py (проверены там): список сущностей - массив бакетов по 0x8, в
# бакете указатель на identity (+0x10), шаг слота 112, из handle берём 15 бит…
ENT_BUCKET_STEP = 0x8
ENT_IDENTITY = 0x10
ENT_STRIDE = 112
HANDLE_SER_MASK = 0x7FFF
HANDLE_IDX_MASK = 0x1FF

# --- Структурные константы ---
# CGlobalVarsBase::curtime - не schema-класс, в дампы cs2-dumper не попадает. Найденный кандидат
# фиксируется до конца процесса (см. curtime_off в BombTimerThread).
CURTIME_CANDIDATES = (0x30, 0x2C, 0x10, 0x14)

# Границы санити-гейтов (игровые величины, не оффсеты)
BLOW_IS_ABSOLUTE_MIN = 50.0   # m_flC4Blow больше этого -> абсолютное время, иначе остаток
LEFT_MAX = 50.0               # максимум правдоподобного остатка бомбы
TIMER_LEN_RANGE = (10.0, 120.0)
DEFUSE_LEN_RANGE = (1.0, 30.0)

# Защита от залипшего состояния бомбы.
PLANT_INVALID_GRACE = 1.5
PLANT_FROZEN_LIMIT = 2.5
FROZEN_EPS = 0.02

# --- Оффсеты из дампа (хардкода нет) ---
# dwGlobalVars / dwPlantedC4 - из output/offsets.json Поля C_PlantedC4 - из output/client_dll.json
# ПРИМЕЧАНИЕ ПО КОНВЕНЦИИ (зеркально nosmoke): _field над плоским _SCHEMA - "первое…

_json_cache = {}


def _find_dump_dir():
    base = os.path.dirname(os.path.abspath(__file__))
    repo = os.path.abspath(os.path.join(base, ".."))
    for c in (os.path.join(repo, "output"), repo, os.path.join(repo, "ext"), base):
        if os.path.exists(os.path.join(c, "client_dll.json")):
            return c
    return None


_DUMP_DIR = _find_dump_dir()


def _dump_json(filename):
    if filename in _json_cache:
        return _json_cache[filename]
    data = {}
    if _DUMP_DIR:
        try:
            with open(os.path.join(_DUMP_DIR, filename), "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = {}
    _json_cache[filename] = data or {}
    return _json_cache[filename]


_SCHEMA = {}
_jd = _dump_json("client_dll.json")
try:
    for _cdata in _jd.get("client.dll", {}).get("classes", {}).values():
        for _fname, _fval in (_cdata.get("fields") or {}).items():
            _SCHEMA.setdefault(str(_fname).strip(), int(_fval))
except Exception:
    pass

_CLASSES = {}
try:
    _CLASSES = _jd.get("client.dll", {}).get("classes", {}) or {}
except Exception:
    _CLASSES = {}


def _class_field(cls, field):
    """Оффсет поля из КОНКРЕТНОГО класса. _field/_SCHEMA тут не годятся:
    имена полей дублируются между классами (m_AttributeManager есть у
    C_Chicken=5320, C_EconEntity=4752 и C_PlantedC4=4840, а setdefault
    отдаёт первое вхождение - для оружия это мусорный оффсет)."""
    try:
        return int((_CLASSES.get(cls, {}).get("fields") or {}).get(field) or 0)
    except Exception:
        return 0

_OFFSETS = {}
try:
    _OFFSETS = _dump_json("offsets.json").get("client.dll", {}) or {}
except Exception:
    _OFFSETS = {}

# CI-дампы обновляются чаще локального cs2-dumper 0.1.3 (он перестал находить dwPlantedC4).
UPSTREAM_OFFSETS_URLS = (
    "https://raw.githubusercontent.com/Menalix/CS2-OFFSETS/main/offsets.json",
    "https://raw.githubusercontent.com/a2x/cs2-dumper/main/output/offsets.json",
)
# Если эти оффсеты совпали - upstream-дамп от того же билда игры.
OFFSET_FINGERPRINT_KEYS = ("dwEntityList", "dwGameRules", "dwGlobalVars",
                           "dwWeaponC4")


def _field(*names):
    """Первое существующее поле из списка кандидатов; 0 если ничего нет."""
    for n in names:
        v = _SCHEMA.get(n, 0)
        if v:
            return v
    return 0


def _reset_state(s):
    s.bombPlanted = False
    s.bombTimeLeft = -1
    s.bombTimeTotal = FALLBACK_BOMB_TIME
    s.bombBeingDefused = False
    s.bombDefuseLeft = None
    s.bombDefuseTotal = None
    s.bombDefuseImpossible = False
    s.bombPlanting = False
    s.bombPlantTimeLeft = -1.0
    s.bombPlantTimeTotal = PLANT_DURATION


def _merge_missing_offsets(local):
    """Дозаполнить недостающие оффсеты из CI-дампа a2x (main).

    Локальный cs2-dumper 0.1.3 перестал находить dwPlantedC4 на билде 14199,
    а CI-дамп того же билда его содержит. Берём оттуда ТОЛЬКО отсутствующие
    ключи и только если опорные оффсеты совпали (тот же билд игры).
    """
    if local.get("dwPlantedC4"):
        return local
    try:
        import requests
    except Exception as exc:
        logutil.debug(f"[bombtimer] нет requests для upstream offsets: {exc}")
        return local
    for url in UPSTREAM_OFFSETS_URLS:
        try:
            up = requests.get(url, timeout=4).json().get("client.dll", {})
        except Exception as exc:
            logutil.debug(f"[bombtimer] upstream offsets недоступны ({url}): {exc}")
            continue
        for k in OFFSET_FINGERPRINT_KEYS:
            if local.get(k) and up.get(k) != local.get(k):
                logutil.debug(f"[bombtimer] upstream offsets от другого билда "
                              f"({url}: {k}: {up.get(k)} != {local.get(k)}) - пропуск")
                up = {}
                break
        if not up or not up.get("dwPlantedC4"):
            continue
        merged = dict(local)
        for k, v in up.items():
            merged.setdefault(k, v)
        logutil.debug("[bombtimer] dwPlantedC4 взят из upstream (%s): %s"
                      % (url, merged.get("dwPlantedC4")))
        return merged
    return local


def _armed_elapsed(proc, client, o_gv, armed_time, curtime_off):
    """Сколько секунд прошло с m_fArmedTime по игровому curtime.

    m_fArmedTime - абсолютное игровое время старта установки. curtime в
    дампах схемы отсутствует, поэтому берём уже откалиброванное смещение
    или перебираем кандидаты (как для m_flC4Blow). Возвращает
    (elapsed, curtime_off); elapsed < 0 - определить не удалось."""
    if not o_gv:
        return -1.0, curtime_off
    try:
        gv = memfuncs.ProcMemHandler.ReadPointer(proc, client + o_gv) or 0
    except Exception:
        gv = 0
    if not gv:
        return -1.0, curtime_off
    if curtime_off:
        # Смещение уже откалибровано по m_flC4Blow - не перебираем другие, чтобы случайно не заменить
        # проверенное значение.
        try:
            t = float(memfuncs.ProcMemHandler.ReadFloat(proc, gv + curtime_off))
            elapsed = t - armed_time
            if 0.0 <= elapsed <= PLANT_DURATION + 2.0:
                return elapsed, curtime_off
        except Exception:
            pass
        return -1.0, curtime_off
    for cand in CURTIME_CANDIDATES:
        try:
            t = float(memfuncs.ProcMemHandler.ReadFloat(proc, gv + cand))
        except Exception:
            continue
        elapsed = t - armed_time
        if 0.0 <= elapsed <= PLANT_DURATION + 2.0:
            return elapsed, cand
    return -1.0, curtime_off


def _active_weapon_entity(proc, client, local_pawn, o_el, o_ws, o_aw):
    """Адрес сущности активного оружия локального игрока (0 - нет).

    Тот же путь, что в noscopedot: m_pWeaponServices -> m_hActiveWeapon
    (handle) -> entity list. Нужен, чтобы m_bStartedArming/dwWeaponC4
    читались только у оружия, которое игрок ДЕЙСТВИТЕЛЬНО держит.
    """
    if not (o_el and o_ws and o_aw and local_pawn):
        return 0
    try:
        ws = memfuncs.ProcMemHandler.ReadPointer(proc, local_pawn + o_ws)
        if not ws:
            return 0
        try:
            handle = int(memfuncs.ProcMemHandler.ReadUInt(proc, ws + o_aw))
        except Exception:
            handle = int(memfuncs.ProcMemHandler.ReadInt(proc, ws + o_aw)) & 0xFFFFFFFF
        idx = handle & HANDLE_SER_MASK
        if not idx:
            return 0
        el = memfuncs.ProcMemHandler.ReadPointer(proc, client + o_el)
        if not el:
            return 0
        le = memfuncs.ProcMemHandler.ReadPointer(
            proc, el + ENT_BUCKET_STEP * (idx >> 9) + ENT_IDENTITY)
        if not le:
            return 0
        return memfuncs.ProcMemHandler.ReadPointer(
            proc, le + ENT_STRIDE * (idx & HANDLE_IDX_MASK)) or 0
    except Exception:
        return 0


def _is_held_c4(proc, weapon_ent, o_attr_mgr, o_item, o_item_idx):
    """Активное оружие - это C4? Проверка по m_iItemDefinitionIndex (49).

    m_AttributeManager и m_Item - встроенные структуры (не указатели),
    поэтому все три смещения складываются: как в esp._read_active_weapon_idx.
    """
    if not (weapon_ent and o_attr_mgr and o_item and o_item_idx):
        return False
    try:
        idx = memfuncs.ProcMemHandler.ReadUShort(
            proc, weapon_ent + o_attr_mgr + o_item + o_item_idx)
        return int(idx) == C4_ITEM_DEF_INDEX
    except Exception:
        return False


def _c4_arming(proc, client, o_weapon_c4, o_started_arming, o_armed_time,
               o_gv, curtime_off, active_weapon=0, held_c4=False,
               o_attr_mgr=0, o_item=0, o_item_idx=0):
    """Найти C_C4, если прямо сейчас идёт установка.

    Кандидаты: указатель из dwWeaponC4 (в части билдов он двойной),
    разыменованный указатель и активное оружие игрока. Каждый кандидат
    проверяется по m_iItemDefinitionIndex==49 (встроенная цепочка
    m_AttributeManager+m_Item+m_iItemDefinitionIndex): так отсекаются
    посторонние сущности, у которых байт +m_bStartedArming ненулевой
    (раньше это давало вечную "Закладку" с 0.0 сек в лобби).

    Возвращает (entity, elapsed, curtime_off); entity=0 - установки нет.
    elapsed=-1.0 - время старта не прочиталось (считать по локальным часам).
    """
    try:
        p = memfuncs.ProcMemHandler.ReadPointer(proc, client + o_weapon_c4) or 0
    except Exception:
        p = 0
    cands = []
    if p:
        cands.append(p)
        try:
            p2 = memfuncs.ProcMemHandler.ReadPointer(proc, p) or 0
        except Exception:
            p2 = 0
        if p2 and p2 != p:
            cands.append(p2)
    if active_weapon and active_weapon not in cands:
        cands.append(active_weapon)
    if not cands:
        return 0, -1.0, curtime_off
    for ent in cands:
        if not _is_held_c4(proc, ent, o_attr_mgr, o_item, o_item_idx):
            continue
        try:
            started = bool(memfuncs.ProcMemHandler.ReadBool(
                proc, ent + o_started_arming))
        except Exception:
            continue
        if not started:
            continue
        elapsed = -1.0
        valid = False
        if o_armed_time and o_gv:
            try:
                armed = float(memfuncs.ProcMemHandler.ReadFloat(
                    proc, ent + o_armed_time))
            except Exception:
                armed = 0.0
            if armed > ARM_TIME_MIN:
                elapsed, curtime_off = _armed_elapsed(
                    proc, client, o_gv, armed, curtime_off)
                valid = elapsed >= 0.0
        # Сущность подтверждена как C4 (itemdef 49) и флаг арминга стоит.
        # Без валидного elapsed доверяем только той, что реально в руках.
        if not valid and not (ent == active_weapon or held_c4):
            continue
        return ent, elapsed, curtime_off
    return 0, -1.0, curtime_off


def BombTimerThread(SharedBombState, SharedOffsets):
    connector = ProcessConnector("cs2.exe", modules=["client.dll"])
    off = SharedOffsets.offset

    # --- Разрешение оффсетов из дампа ---
    offsets = _merge_missing_offsets(dict(_OFFSETS))
    o_c4_blow = _field("m_flC4Blow")
    o_timer_len = _field("m_flTimerLength")
    o_being_defused = _field("m_bBeingDefused")
    o_defuse_len = _field("m_flDefuseLength")
    o_defuse_cd = _field("m_flDefuseCountDown")
    # Жив ли таймер заложенной бомбы. m_bBombPlanted у C_CSGameRules на время взрыва/конца раунда ещё
    # true, а m_bBombTicking у C_PlantedC4 уже false - без этой проверки карточка…
    o_ticking = _field("m_bBombTicking")
    o_exploded = _field("m_bHasExploded")
    o_gv = int(offsets.get("dwGlobalVars", 0) or 0)
    o_c4 = int(offsets.get("dwPlantedC4", 0) or 0)
    # Установка C4: глобальный указатель на C_C4 + поля старта арминга.
    # Имена полей уникальны в client_dll.json (только C_C4).
    o_weapon_c4 = int(offsets.get("dwWeaponC4", 0) or 0)
    o_started_arming = _field("m_bStartedArming")
    o_armed_time = _field("m_fArmedTime")
    # Проверка "C4 действительно в руках": entity list + weapon services.
    o_el = int(offsets.get("dwEntityList", 0) or 0)
    o_ws = _field("m_pWeaponServices")
    o_aw = _field("m_hActiveWeapon")
    # Опознание "в руках именно C4" (для установки): поля только из своих
    # классов - m_AttributeManager дублируется в C_Chicken/C_PlantedC4.
    o_attr_mgr = _class_field("C_EconEntity", "m_AttributeManager")
    o_item = _class_field("C_AttributeContainer", "m_Item")
    o_item_idx = _class_field("C_EconItemView", "m_iItemDefinitionIndex")
    o_lp = int(offsets.get("dwLocalPlayerPawn", 0) or 0)
    plant_ok = bool(o_weapon_c4 and o_started_arming
                    and o_el and o_ws and o_aw and o_lp
                    and o_attr_mgr and o_item and o_item_idx)

    real_ok = bool(o_gv and o_c4_blow and o_c4)
    defuse_ok = real_ok and bool(o_being_defused and o_defuse_cd and o_defuse_len)
    # Единственный легальный консольный вывод - деградация (не штатный режим).
    if not real_ok:
        print("[bombtimer] нет dwGlobalVars/dwPlantedC4/m_flC4Blow в дампе - "
              "запасной счётчик по секундам, дефьюз скрыт. Обнови output/",
              flush=True)
    elif not defuse_ok:
        print("[bombtimer] поля дефюза отсутствуют в дампе - таймер бомбы точный, "
              "дефьюз скрыт. Обнови output/", flush=True)

    # Состояние семантики/калибровки (живёт между раундами)
    curtime_off = 0  # найденное смещение curtime; 0 = не найдено / не нужно.
    blow_is_absolute = None
    planted_at = 0.0           # время закладки (для секундного счётчика)
    last_real_ts = 0.0         # когда реальный таймер дал валидное время
    arm_started_at = 0.0       # локальное время первого тика с m_bStartedArming
    _plant_dbg_ts = 0.0        # троттлинг диагностики установки (NERON_DEBUG)
    was_planting = False  # прошлый тик был "идёт установка".
    plant_total_est = PLANT_DURATION  # измеренная длительность установки
    _last_exc_ts = 0.0         # троттлинг лога исключений (локальная, не глобаль)
    last_left = -1.0           # последнее опубликованное время до взрыва
    left_changed_ts = 0.0      # когда last_left последний раз менялся
    invalid_since = 0.0        # когда таймер перестал читаться (0 = читается)

    while True:
        # Отметка живости: карточка не показывает состояния, которым больше 2 с (воркер умер/завис) -
        # иначе на экране висит закладка прошлого раунда. Пишется до любых чтений памяти.
        try:
            SharedBombState.bombWorkerTs = time.time()
        except Exception:
            pass
        try:
            proc = connector.ensure_process()
            client = connector.ensure_module("client.dll")

            game_rule = memfuncs.ProcMemHandler.ReadPointer(proc, client + off.dwGameRules)
            planted = bool(game_rule) and bool(
                memfuncs.ProcMemHandler.ReadBool(proc, game_rule + off.m_bBombPlanted))
            if not planted:
                # --- Идёт установка? C_C4::m_bStartedArming ---
                # Только у ЖИВОГО игрока и только у оружия, которое он держит: dwWeaponC4 в лобби/между раундами
                # может указывать на постороннюю сущность с ненулевым байтом "арминг", что давало…
                planting = False
                elapsed = -1.0
                if plant_ok:
                    _lp = 0
                    try:
                        _lp = memfuncs.ProcMemHandler.ReadPointer(
                            proc, client + o_lp) or 0
                    except Exception:
                        _lp = 0
                    _alive = False
                    if _lp:
                        try:
                            _alive = (memfuncs.ProcMemHandler.ReadBytes(
                                proc, _lp + off.m_lifeState, 1)[0]
                                == LIFESTATE_ALIVE)
                        except Exception:
                            _alive = False
                    if _alive:
                        _aw_ent = _active_weapon_entity(
                            proc, client, _lp, o_el, o_ws, o_aw)
                        if _aw_ent:
                            _held = _is_held_c4(proc, _aw_ent, o_attr_mgr,
                                                o_item, o_item_idx)
                            _c4w, elapsed, curtime_off = _c4_arming(
                                proc, client, o_weapon_c4, o_started_arming,
                                o_armed_time, o_gv, curtime_off, _aw_ent, _held,
                                o_attr_mgr, o_item, o_item_idx)
                            planting = bool(_c4w)
                            # Диагностика установки (NERON_DEBUG=1): без неё видно только "нет Закладки", а не на каком шаге
                            # отвалилось (dwWeaponC4 / активное оружие / C4 в руках / флаг арминга).
                            if logutil.is_debug_enabled():
                                _dbg_now = time.time()
                                if _dbg_now - _plant_dbg_ts >= 1.0:
                                    _plant_dbg_ts = _dbg_now
                                    try:
                                        _raw_c4 = memfuncs.ProcMemHandler.ReadPointer(
                                            proc, client + o_weapon_c4) or 0
                                    except Exception:
                                        _raw_c4 = 0
                                    logutil.debug(
                                        "[bombtimer] plant: dwWeaponC4=%s"
                                        " aw=%s held=%s ent=%s elapsed=%.2f"
                                        % (_raw_c4, _aw_ent, _held, _c4w,
                                           float(elapsed)))
                if planting:
                    if elapsed < 0.0:
                        if not arm_started_at:
                            arm_started_at = time.time()
                        elapsed = time.time() - arm_started_at
                    else:
                        # Точный старт из m_fArmedTime: выравниваем локальные часы, чтобы измеренная длительность
                        # установки была без задержки первого обнаружения.
                        arm_started_at = time.time() - elapsed
                    if elapsed > plant_total_est + 2.0:
                        # Реальная установка столько не длится: флаг залип (сущность переиспользована) - гасим, иначе
                        # карточка навсегда остаётся "Закладка 0.0 сек".
                        planting = False
                    else:
                        left = max(0.0, plant_total_est - elapsed)
                if planting:
                    SharedBombState.bombPlanting = True
                    SharedBombState.bombPlantTimeLeft = left
                    SharedBombState.bombPlantTimeTotal = plant_total_est
                    was_planting = True
                    time.sleep(SCAN_INTERVAL)
                    continue

                # Установка не идёт: состояние сбрасываем (и снимаем флаг, если прошлый тик был установкой -
                # отмена/смерть плантера).
                _reset_state(SharedBombState)
                arm_started_at = 0.0
                was_planting = False
                planted_at = 0.0
                last_real_ts = 0.0
                last_left = -1.0
                left_changed_ts = 0.0
                invalid_since = 0.0
                time.sleep(0.1)
                continue

            # Бомба заложена - сообщаем об этом НЕМЕДЛЕННО. Точное время
            # доедет следующими тактами, карточка покажет "Syncing timer..."
            SharedBombState.bombPlanted = True
            if was_planting:
                # Локальная оценка длительности установки: от первого тика с m_bStartedArming до перехода
                # m_bBombPlanted. Позволяет не зависеть от константы, если режим её поменяет.
                dur = time.time() - arm_started_at if arm_started_at else 0.0
                if PLANT_TOTAL_RANGE[0] <= dur <= PLANT_TOTAL_RANGE[1]:
                    plant_total_est = dur
                SharedBombState.bombPlanting = False
                SharedBombState.bombPlantTimeLeft = -1.0
                was_planting = False
                arm_started_at = 0.0
            if not planted_at:
                planted_at = time.time()
                last_real_ts = 0.0
                last_left = -1.0
                left_changed_ts = 0.0
                invalid_since = 0.0

            if not real_ok:
                # Запасной путь: прежний счётчик по секундам.
                SharedBombState.bombTimeTotal = FALLBACK_BOMB_TIME
                for elapsed in range(int(FALLBACK_BOMB_TIME)):
                    try:
                        gr = memfuncs.ProcMemHandler.ReadPointer(proc, client + off.dwGameRules)
                        if not gr or not memfuncs.ProcMemHandler.ReadBool(proc, gr + off.m_bBombPlanted):
                            break
                    except Exception:
                        break
                    SharedBombState.bombTimeLeft = FALLBACK_BOMB_TIME - elapsed
                    try:
                        SharedBombState.bombWorkerTs = time.time()
                    except Exception:
                        pass
                    time.sleep(1)
                _reset_state(SharedBombState)
                continue

            # --- Адрес C_PlantedC4 (штатный глобал из оффсетов) ---
            c4 = 0
            if o_c4:
                try:
                    c4 = memfuncs.ProcMemHandler.ReadPointer(proc, client + o_c4) or 0
                except Exception:
                    c4 = 0
            if not c4:
                # Указатель на заложенную бомбу пуст. "Синхронизация" допустима только короткое время: залипший
                # m_bBombPlanted (взрыв/конец раунда) не должен держать карточку вечно.
                _now_i = time.time()
                if not invalid_since:
                    invalid_since = _now_i
                if _now_i - invalid_since > PLANT_INVALID_GRACE:
                    _reset_state(SharedBombState)
                    planted_at = 0.0
                    last_real_ts = 0.0
                    invalid_since = 0.0
                    last_left = -1.0
                    left_changed_ts = 0.0
                else:
                    SharedBombState.bombTimeLeft = -1.0
                time.sleep(SCAN_INTERVAL)
                continue

            # --- Время взрыва ---
            # Сначала проверяем, что бомба ещё "тикает": после взрыва/дефьюза m_bBombTicking = false, а
            # m_bBombPlanted и указатель могут оставаться валидными ещё несколько секунд.
            if o_ticking:
                try:
                    ticking = bool(memfuncs.ProcMemHandler.ReadBool(
                        proc, c4 + o_ticking))
                except Exception:
                    ticking = True
                exploded = False
                if o_exploded:
                    try:
                        exploded = bool(memfuncs.ProcMemHandler.ReadBool(
                            proc, c4 + o_exploded))
                    except Exception:
                        exploded = False
                if not ticking or exploded:
                    _reset_state(SharedBombState)
                    planted_at = 0.0
                    last_real_ts = 0.0
                    last_left = -1.0
                    left_changed_ts = 0.0
                    invalid_since = 0.0
                    time.sleep(SCAN_INTERVAL)
                    continue
            try:
                blow = float(memfuncs.ProcMemHandler.ReadFloat(proc, c4 + o_c4_blow))
            except Exception:
                blow = 0.0
            if blow <= 0.0:
                _now_i = time.time()
                if not invalid_since:
                    invalid_since = _now_i
                if _now_i - invalid_since > PLANT_INVALID_GRACE:
                    _reset_state(SharedBombState)
                    planted_at = 0.0
                    last_real_ts = 0.0
                    invalid_since = 0.0
                    last_left = -1.0
                    left_changed_ts = 0.0
                else:
                    SharedBombState.bombTimeLeft = -1.0
                time.sleep(SCAN_INTERVAL)
                continue

            # --- Семантика m_flC4Blow и калибровка curtime ---
            left = -1.0
            curtime = 0.0

            if blow_is_absolute is None:
                # Первая встреча с заложенной бомбой: определяем семантику поля
                blow_is_absolute = blow > BLOW_IS_ABSOLUTE_MIN

            if not blow_is_absolute:
                # Поле хранит остаток напрямую
                left = blow if blow <= LEFT_MAX else -1.0
            else:
                # Абсолютное время: нужен curtime
                if curtime_off:
                    try:
                        gv = memfuncs.ProcMemHandler.ReadPointer(proc, client + o_gv)
                        if gv:
                            curtime = float(memfuncs.ProcMemHandler.ReadFloat(proc, gv + curtime_off))
                    except Exception:
                        curtime = 0.0
                else:
                    # Калибровка: первое смещение, при котором blow - t даёт
                    # правдоподобный остаток. Неудача - только в debug-лог.
                    gv = 0
                    try:
                        gv = memfuncs.ProcMemHandler.ReadPointer(proc, client + o_gv)
                    except Exception:
                        gv = 0
                    if gv:
                        for cand in CURTIME_CANDIDATES:
                            try:
                                t = float(memfuncs.ProcMemHandler.ReadFloat(proc, gv + cand))
                            except Exception:
                                t = 0.0
                            rem = blow - t
                            if 0.0 <= rem <= LEFT_MAX:
                                curtime_off = cand
                                curtime = t
                                logutil.debug(f"[bombtimer] curtime calibrated: "
                                              f"offset=0x{cand:X} left={rem:.2f}")
                                break
                    if not curtime_off:
                        logutil.debug(f"[bombtimer] curtime calibration failed, blow={blow:.2f}")

                if curtime > 0.0:
                    rem = blow - curtime
                    if 0.0 <= rem <= LEFT_MAX:
                        left = rem
                    elif -1.0 <= rem < 0.0:
                        # чуть за гранью - бомба уже взорвалась/уходит
                        left = 0.0

            total = FALLBACK_BOMB_TIME
            if o_timer_len:
                try:
                    t = float(memfuncs.ProcMemHandler.ReadFloat(proc, c4 + o_timer_len))
                    if TIMER_LEN_RANGE[0] <= t <= TIMER_LEN_RANGE[1]:
                        total = t
                except Exception:
                    pass

            if left < 0.0:
                # Точное время пока не считается - карточка покажет
                # PLANTED + "Syncing timer...", но не дольше грейса.
                _now_i = time.time()
                if not invalid_since:
                    invalid_since = _now_i
                if _now_i - invalid_since > PLANT_INVALID_GRACE:
                    _reset_state(SharedBombState)
                    planted_at = 0.0
                    last_real_ts = 0.0
                    invalid_since = 0.0
                    last_left = -1.0
                    left_changed_ts = 0.0
                else:
                    SharedBombState.bombTimeLeft = -1.0
                time.sleep(SCAN_INTERVAL)
                continue
            if left > total + 1.0:
                left = total
            left = max(0.0, left)
            invalid_since = 0.0

            # Антизалипание: реальный таймер всегда убывает. Если значение держится одинаковым дольше
            # PLANT_FROZEN_LIMIT (взрыв, конец раунда, переиспользованный указатель) - бомбы уже нет.
            _now_l = time.time()
            if last_left >= 0.0 and abs(left - last_left) <= FROZEN_EPS:
                if (_now_l - left_changed_ts) > PLANT_FROZEN_LIMIT:
                    _reset_state(SharedBombState)
                    planted_at = 0.0
                    last_real_ts = 0.0
                    last_left = -1.0
                    left_changed_ts = 0.0
                    time.sleep(SCAN_INTERVAL)
                    continue
            else:
                last_left = left
                left_changed_ts = _now_l

            last_real_ts = time.time()
            SharedBombState.bombTimeTotal = total
            SharedBombState.bombTimeLeft = left

            # --- Дефьюз: m_flDefuseCountDown - та же семантика, что и blow;
            # m_flDefuseLength уже учитывает наличие кита у дефьюзера ---
            defusing = False
            defuse_left = None
            defuse_total = None
            impossible = False
            if defuse_ok:
                try:
                    if memfuncs.ProcMemHandler.ReadBool(proc, c4 + o_being_defused):
                        d_total = float(memfuncs.ProcMemHandler.ReadFloat(proc, c4 + o_defuse_len))
                        if DEFUSE_LEN_RANGE[0] <= d_total <= DEFUSE_LEN_RANGE[1]:
                            cd = float(memfuncs.ProcMemHandler.ReadFloat(proc, c4 + o_defuse_cd))
                            dl = None
                            if blow_is_absolute and curtime > 0.0:
                                cand = cd - curtime
                                if 0.0 <= cand <= d_total + 1.0:
                                    dl = cand
                            elif cd <= d_total + 1.0:
                                # поле хранит остаток
                                dl = cd
                            if dl is not None:
                                defusing = True
                                defuse_left = max(0.0, dl)
                                defuse_total = d_total
                                impossible = defuse_left > (left + DEFUSE_EPS)
                except Exception:
                    pass

            SharedBombState.bombBeingDefused = defusing
            SharedBombState.bombDefuseLeft = defuse_left
            SharedBombState.bombDefuseTotal = defuse_total
            SharedBombState.bombDefuseImpossible = impossible

            time.sleep(SCAN_INTERVAL)

        except Exception as exc:
            # Сбой чтения (игра закрылась/перезапуск, битый указатель) не должен замораживать состояние:
            # карточка иначе навсегда показывает значения прошлого раунда.
            try:
                _reset_state(SharedBombState)
                connector.invalidate()
                arm_started_at = 0.0
                was_planting = False
                planted_at = 0.0
                last_real_ts = 0.0
            except Exception:
                pass
            try:
                if time.time() - _last_exc_ts >= 1.0:
                    _last_exc_ts = time.time()
                    logutil.debug(f"[bombtimer] loop exception: {exc!r}")
            except Exception:
                pass
            time.sleep(1)