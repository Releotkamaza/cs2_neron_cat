from functions import memfuncs
from functions import logutil
from features import noscopedot
from functions.process_watcher import ProcessConnector
import json
import os
import time

from functions import buildcheck

DEFAULT_FOV = 90
SCOPE_FOV_MAX = 89

# Сколько держим трубу перед снятием
SCOPE_ENTER_GRACE_SEC = 0.2

# Сколько после выхода из скоупа не форсим FOV напрямую (гасит одиночный передёрг)
SCOPE_EXIT_GRACE_SEC = 0.40

# Дебаунс состояния скоупа
SCOPE_STATE_DEBOUNCE = 0.12

# Когда уже можно писать m_iDesiredFOV после выхода из скоупа
SCOPE_DESIRED_DELAY = 0.05

# Если FOV сам не вернулся, форсим его через этот таймаут
SCOPE_FORCE_FOV_AFTER = 0.75

# Сколько долго сырой флаг m_bIsScoped можно считать началом скоупа,
# даже если FOV ещё не начал падать
RAW_SCOPE_ONLY_GRACE = 0.25

# Мостик, чтобы не терять скоуп на единичных пропаданиях сигнала
ACTUAL_ZOOM_BRIDGE = 0.12

# Сколько времени после нажатия кнопки zoom считаем, что начался вход в скоуп
ZOOM_PRESS_GRACE = 0.35

# Сколько времени считаем, что FOV всё ещё уходит в зум
ZOOM_IN_BRIDGE = 0.12

# Сколько ждать перед первым (мягким) вмешательством в "залипший" скуп.
# v11.1: 0.8 -> 1.5. Мягкий unstick пишет только m_iDesiredFOV и не
# выбивает in_scope - окно нужно, чтобы штатная интерполяция выхода
# сама доехала до 90 (раньше жёсткий форс m_iFOV резал анимацию -
# "фов передёргивается" после выстрела).
ZOOM_LOST_TIMEOUT = 1.5

# Последний рубеж: если FOV так и не тронулся, спустя этот срок -
# хард-форс m_iFOV и выход из состояния скоупа (старое поведение).
ZOOM_LOST_HARD_AFTER = 5.0

FOV_RATE_EPS = 0.001

# Пауза записей после смены игрового контекста (павн/контроллер). При входе
# и выходе из матча (а также при респауне) мир CS2 пересоздаётся: объекты
# освобождаются и аллоцируются заново. Пока контекст не устаканится, писать в
# память опасно - см. гейт "живого контекста" в цикле ниже.
CONTEXT_FREEZE_SEC = 0.5

# Перезарядка (m_bInReload активного оружия). Во время перезарядки CS2
# анимирует FOV (m_flFOVRate != 0). Гейт `not fov_moving` гасил наши записи до
# конца перезарядки: FOV пропадал на всё время анимации, а на оружиях с
# короткими повторными анимациями - метался между дефолтным и нашим.
#
# Решение: флаг перезарядки читаем ВСЕГДА (пока включён FOV-чанжер) раз в
# RELOAD_POLL_SEC - иначе первый проход анимации проходил до обнаружения, и
# перезаход в скоп успевал испортить состояние. Пока идёт перезарядка держим
# ЦЕЛЬ интерполяции (m_iDesiredFOV), а сам m_iFOV трогаем только когда
# анимация встала (см. блок in_reload): война записей 1 к 1 с игрой каждый
# кадр и была причиной "метания".
RELOAD_POLL_SEC = 0.05

# ==================== FOV-RELOAD-LOCK START ====================
# Почему нужен отдельный «спиннер»: игра пишет m_iFOV не только в момент
# SetFOV, а и по ходу перезарядки, причём в СВОЁМ такте (64-240 Гц). Наши
# записи из основного цикла (такт 1 мс) проигрывают гонку в той части
# кадров, где запись игры оказывается последней перед рендером - снаружи это
# и есть «скачет между ванильным и нашим». Пока идёт перезарядка держим
# значение отдельным потоком без пауз: тогда вероятность «последней записи
# игры» - доли микросекунды на кадр, мерцание не видно.
#
# Безопасность: поток пишет только по «взведённому» адресу, и заявка живёт
# 50 мс. Воркер взводит её на каждом проходе (~1 мс), пока перезарядка реальна
# и павн тот же. Как только он перестал взводить (смерть, конец перезарядки,
# смена павна, выход из функции) - поток сам перестаёт писать, не позже чем
# через 50 мс. Вне перезарядки поток спит.
import threading as _fov_threading


class _ReloadFovLock(_fov_threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self._wake = _fov_threading.Event()
        # Один кортеж на всю заявку: (proc, address, fov, deadline). Присваивание
        # атрибута атомарно, лока на горячем пути нет - иначе 100 тысяч записей
        # в секунду упирались бы в мьютекс.
        self._snap = (None, 0, 0, 0.0)
        self.writes = 0

    def arm(self, proc, address, fov, ttl=0.05):
        self._snap = (proc, address, fov, time.perf_counter() + ttl)
        self._wake.set()

    def run(self):
        wt = memfuncs.ProcMemHandler.WriteInt
        writes = 0
        while True:
            proc, address, fov, deadline = self._snap
            if proc is None or not address or time.perf_counter() >= deadline:
                self.writes = writes
                self._wake.wait(0.002)
                self._wake.clear()
                continue
            try:
                wt(proc, address, fov)
                writes += 1
            except Exception:
                self.writes = writes
                self._wake.wait(0.002)
                self._wake.clear()


_fov_lock = None


def _fov_lock_arm(proc, address, fov):
    """Взвести спиннер на 50 мс (вызывается каждый проход перезарядки)."""
    global _fov_lock
    lock = _fov_lock
    if lock is None:
        lock = _ReloadFovLock()
        lock.start()
        _fov_lock = lock
    lock.arm(proc, address, fov)
# ===================== FOV-RELOAD-LOCK END =====================

# Запись FOV вне анимации: сначала только цель интерполяции (дёшево и без
# конфликта с логикой игры), и лишь если значение не поехало -
# FOV_SOFT_FIX_AFTER с; затем жёсткий форс. Раньше m_iFOV+rate+start писались
# на каждом проходе цикла (~1 кГц) даже когда всё уже стояло на месте.
FOV_SOFT_FIX_AFTER = 0.04
FOV_HARD_FIX_AFTER = 0.20

# Логирование fovchanger отключено в релизной версии

# ==================== Структурные константы entity-листа ====================
# Единая конвенция проекта - та же, что в шапке features/noscopedot.py.
# Используется ТОЛЬКО гейтом снайперок; оригинальный резолв zoom_level
# (_entity_from_handle) не тронут - его судьба отдельный долг.
ENT_BUCKET_STEP = 0x8      # шаг бакетов entity list
ENT_IDENTITY = 0x10        # смещение CEntityIdentity в слоте
ENT_STRIDE = 112           # stride слота (контроллеры и павны)
HANDLE_SER_MASK = 0x7FFF   # серийно-индексные биты handle
HANDLE_IDX_MASK = 0x1FF    # индекс внутри бакета

# Границы валидности указателей (как в spectator/nosmoke)
MASK64    = 0xFFFFFFFFFFFFFFFF
USER_LOW  = 0x0000000000100000
USER_HIGH = 0x00007FFFFFFFFFFF

# Период локального кэша настроек: Options - Manager-прокси, цикл ~1 кГц,
# чтения .get() на каждой итерации давали ~3000-4000 IPC/с (конвенция
# "Manager-IPC в мс-циклах запрещён", триггер/антифлеш-прецедент).
OPTS_REFRESH = 0.1

# ==================== Оффсеты ====================
# Ноль числовых констант. Ядро (dw*-оффсеты, m_pCameraServices, m_lifeState,
# m_iFOV, m_bIsScoped) - из dataclass ext/offsets.py (он сам умеет фоллбек
# на дамп/URL). Схемные поля и кнопка zoom - из output/*.json (cs2-dumper),
# батник регенерит их при каждом запуске.
# Чего в дампе нет - соответствующая под-фича отключается, никаких fallback-чисел.
# ГЕЙТ СНАЙПЕРОК: снятие скоупа - только с AWP/SSG08/SCAR-20/G3SG1 в руках.
# AUG/SG553 поднимают нативный скоуп (свой прицел) - снятие ломало их
# визуал. Список индексов и схема композиции - единые источники из
# features/noscopedot.py (SNIPER_ITEM_IDS, _get_schema()); плоская _SCHEMA
# ниже для m_AttributeManager не годится (C_Chicken-ловушка).

_json_cache = {}


def _find_dump_dir():
    base = os.path.dirname(os.path.abspath(__file__))
    repo = os.path.abspath(os.path.join(base, ".."))
    # ТОЛЬКО output/ (свежий дамп той же сборки, что запущена). Раньше тут
    # был и fallback на ext/ - там лежит дамп client_dll.json от 12.10 (сборка
    # 14192), из-за чего m_bOldIsScoped/m_bResumeZoom брались из ЧУЖЕЙ сборки
    # (7900 вместо 7952) и запись bool'а уезжала в float-поле.
    for c in (os.path.join(repo, "output"),):
        if os.path.exists(os.path.join(c, "client_dll.json")) or os.path.exists(os.path.join(c, "buttons.json")):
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


# Плоский словарь "имя поля -> оффсет" по всем классам client_dll.json
_SCHEMA = {}
_jd = _dump_json("client_dll.json")
try:
    for _cdata in _jd.get("client.dll", {}).get("classes", {}).values():
        for _fname, _fval in (_cdata.get("fields") or {}).items():
            _SCHEMA.setdefault(str(_fname).strip(), int(_fval))
except Exception:
    pass


def _button_off(name):
    jd = _dump_json("buttons.json")
    try:
        return int(jd["client.dll"][name])
    except Exception:
        return 0


def FovChangerThreadFunction(Options, Offsets):
    connector = ProcessConnector("cs2.exe", modules=["client.dll"])

    # --- Ядро: только dataclass, без них модуль неработоспособен ---
    def _dc(name):
        try:
            return int(getattr(Offsets.offset, name, 0) or 0)
        except Exception:
            return 0

    o_local_pawn = _dc("dwLocalPlayerPawn")
    o_local_controller = _dc("dwLocalPlayerController")
    o_entity_list = _dc("dwEntityList")
    o_camera_services = _dc("m_pCameraServices")
    o_life_state = _dc("m_lifeState")
    o_fov = _dc("m_iFOV")
    o_scoped = _dc("m_bIsScoped")
    # Гейт "в матче": FOV-чанжер молчит до начала матча. Каноничная
    # реализация - в features/autoaccept.py: C_CSGameRules - УКАЗАТЕЛЬ
    # (ReadPointer(client + dwGameRules)), m_bHasMatchStarted от него.
    # Повторяем здесь локально (fovchanger не должен импортировать
    # autoaccept ради гейта). Нет dwGameRules или оффсета в дампе ->
    # гейт open (поведение до правки).
    o_game_rules = _dc("dwGameRules")
    # ВАЖНО (канонично features/autoaccept._resolve_has_match_started): поле
    # читается КОНКРЕТНО из класса C_CSGameRules (оно от указателя
    # C_CSGameRules), а не из плоского _SCHEMA по всем классам - там
    # setdefault first-wins и при появлении одноимённого поля в другом
    # классе гейт читал бы чужой байт -> ложный "в матче" в лобби.
    # Платный фоллбек только если C_CSGameRules в дампе отсутствует.
    _match_started = 0
    try:
        _jd2 = _dump_json("client_dll.json")
        _gfields = (_jd2.get("client.dll", {}).get("classes", {})
                    .get("C_CSGameRules", {}).get("fields") or {})
        _v = _gfields.get("m_bHasMatchStarted")
        _match_started = int(_v) if _v else 0
    except Exception:
        _match_started = 0
    o_match_started = _match_started or _SCHEMA.get("m_bHasMatchStarted", 0)

    _required = {
        "dwLocalPlayerPawn": o_local_pawn,
        "dwLocalPlayerController": o_local_controller,
        "dwEntityList": o_entity_list,
        "m_pCameraServices": o_camera_services,
        "m_lifeState": o_life_state,
        "m_iFOV": o_fov,
        "m_bIsScoped": o_scoped,
    }
    _missing = [k for k, v in _required.items() if not v]
    if _missing:
        # flush обязателен: воркер живёт в дочернем процессе multiprocessing
        print("[fovchanger] OFF - нет оффсетов: " + ", ".join(_missing), flush=True)
        while True:
            time.sleep(5)
        return

    # --- Схемные поля: dataclass -> дамп. Нет ни там, ни там - 0. ---
    def _schema(name):
        v = _dc(name)
        if v:
            return v
        return _SCHEMA.get(name, 0)

    o_weapon_services = _schema("m_pWeaponServices")
    o_fov_start = _schema("m_iFOVStart")
    o_fov_rate = _schema("m_flFOVRate")
    o_desired_fov = _schema("m_iDesiredFOV")
    o_resume_zoom = _schema("m_bResumeZoom")
    o_old_scoped = _schema("m_bOldIsScoped")
    o_active_weapon = _schema("m_hActiveWeapon")
    o_zoom_level = _schema("m_zoomLevel")
    # Перезарядка: C_CSWeaponBase.m_bInReload (в дампе 6780 на build 14201).
    o_in_reload = _schema("m_bInReload")

    # Признаки "живого" игрового контекста (гейт перед записями). Нет в дампе
    # (0) - соответствующая часть гейта просто не проверяется.
    o_health = _schema("m_iHealth")
    o_pawn_alive = _schema("m_bPawnIsAlive")   # CCSPlayerController.m_bPawnIsAlive

    o_zoom_button = _button_off("zoom")

    # Разовая строка о деградации, если дамп неполный (в норме молчит)
    _schema_map = {
        "m_pWeaponServices": o_weapon_services,
        "m_hActiveWeapon": o_active_weapon,
        "m_iFOVStart": o_fov_start,
        "m_flFOVRate": o_fov_rate,
        "m_iDesiredFOV": o_desired_fov,
        "m_bResumeZoom": o_resume_zoom,
        "m_bOldIsScoped": o_old_scoped,
        "m_zoomLevel": o_zoom_level,
        "m_bInReload": o_in_reload,
        "button:zoom": o_zoom_button,
    }
    _gone = [k for k, v in _schema_map.items() if not v]
    if _gone:
        print("[fovchanger] деградация, нет в дампе: " + ", ".join(_gone), flush=True)

    def _clamp(v, lo, hi):
        try:
            return max(lo, min(hi, int(v)))
        except Exception:
            return lo

    # Локальный снимок настроек, 10 Гц. Единственный источник чтений
    # в цикле (fov_enabled/noscope_enabled/desired_fov/NoScopeActive).
    opts_cache = dict(Options.items())
    opts_ts = time.time()

    def _set_noscope_active(v):
        # Сравнение с кэшем вместо живого Options.get: воркер - единственный
        # писатель этого ключа, запись происходит один раз на смену
        # состояния; после собственной записи окно кэша (<= OPTS_REFRESH)
        # может дать несколько избыточных записей - самогасится.
        try:
            if bool(opts_cache.get("NoScopeActive", False)) != v:
                Options["NoScopeActive"] = v
        except Exception:
            pass

    def _read_bool(proc, addr):
        try:
            return bool(memfuncs.ProcMemHandler.ReadBool(proc, addr))
        except Exception:
            try:
                return bool(memfuncs.ProcMemHandler.ReadBytes(proc, addr, 1)[0])
            except Exception:
                return False

    def _write_bool(proc, addr, val):
        try:
            memfuncs.ProcMemHandler.WriteBool(proc, addr, bool(val))
            return True
        except Exception:
            try:
                memfuncs.ProcMemHandler.WriteBytes(proc, addr, b"\x01" if val else b"\x00")
                return True
            except Exception:
                return False

    def _read_fov_rate(proc, camera_services):
        if not o_fov_rate:
            return 0.0
        try:
            return float(memfuncs.ProcMemHandler.ReadFloat(proc, camera_services + o_fov_rate))
        except Exception:
            return 0.0

    def _read_zoom_button_down(proc, client_base):
        """
        Читает кнопку zoom из buttons.json.
        Принимаются только маленькие/похожие на состояние значения,
        чтобы не словить ложный скоуп, если там указатель или мусор.
        """
        if not o_zoom_button:
            return False
        try:
            val = int(memfuncs.ProcMemHandler.ReadInt(proc, client_base + o_zoom_button))

            # Самый частый вариант состояния кнопки - маленькое число.
            if 0 <= val <= 32:
                return val != 0

            # На всякий случай допускаем младший байт как битовую маску.
            if 0 <= val <= 0xFF:
                return (val & 1) != 0

            return False
        except Exception:
            return False

    weapon_cache = {"handle": -1, "entity": 0}

    def _entity_from_handle(proc, client_base, handle):
        """Энтить оружия по handle. Тот же бакетный канон, что в
        _sniper_in_hands/spectator (ENT_STRIDE=112). Раньше здесь был
        мёртвый формат (0x1FFF / 0x78) - мусорный указатель превращался
        в "легальный" zoom_level=0 и разблокировал unstick-ветку, которая
        ложно сбрасывала зум с FOV. Валидность адреса обязательна."""
        try:
            handle = int(handle)
            if handle == 0:
                return 0

            index = handle & HANDLE_SER_MASK
            if index == 0:
                return 0
            entity_list = memfuncs.ProcMemHandler.ReadPointer(proc, client_base + o_entity_list)
            if not entity_list:
                return 0

            list_entry = memfuncs.ProcMemHandler.ReadPointer(
                proc, entity_list + ENT_BUCKET_STEP * (index >> 9) + ENT_IDENTITY)
            if not list_entry:
                return 0

            entity = memfuncs.ProcMemHandler.ReadPointer(
                proc, list_entry + ENT_STRIDE * (index & HANDLE_IDX_MASK))
            entity = int(entity or 0) & MASK64
            if USER_LOW <= entity <= USER_HIGH:
                return entity
            return 0
        except Exception:
            return 0

    def _get_active_weapon(proc, client_base, local_pawn):
        try:
            if not o_weapon_services or not o_active_weapon:
                return 0

            weapon_services = memfuncs.ProcMemHandler.ReadPointer(proc, local_pawn + o_weapon_services)
            if not weapon_services:
                return 0

            try:
                handle = int(memfuncs.ProcMemHandler.ReadUInt(proc, weapon_services + o_active_weapon))
            except Exception:
                handle = int(memfuncs.ProcMemHandler.ReadInt(proc, weapon_services + o_active_weapon)) & 0xFFFFFFFF

            if handle == weapon_cache["handle"]:
                # Кэш валиден только если в слоте всё ещё ТА ЖЕ сущность:
                # handle в CS2 переиспользуется (после смены оружия в слоте
                # может лежать другая сущность) - без сверки читался бы
                # m_zoomLevel чужого оружия, и гейт зума/снайпера врал.
                ent_now = _entity_from_handle(proc, client_base, handle)
                if ent_now and ent_now == weapon_cache["entity"]:
                    return ent_now
                weapon_cache.pop("handle", None)

            ent = _entity_from_handle(proc, client_base, handle)
            weapon_cache["handle"] = handle
            weapon_cache["entity"] = ent
            return ent
        except Exception:
            return 0

    def _read_zoom_level(proc, client_base, local_pawn):
        if not o_zoom_level:
            return -1
        try:
            ent = _get_active_weapon(proc, client_base, local_pawn)
            if not ent:
                return -1

            zl = int(memfuncs.ProcMemHandler.ReadInt(proc, ent + o_zoom_level))
            if 0 <= zl <= 2:
                return zl

            return -1
        except Exception:
            return -1

    def _read_in_reload(proc, client_base, local_pawn):
        """m_bInReload активного оружия. Принимаем ТОЛЬКО строго 0/1: у ножей
        и гранат этого поля нет, и любой ненулевой байт по смещению - не
        перезарядка (иначе гейт FOV ложно открывался бы навсегда)."""
        if not o_in_reload:
            return False
        try:
            ent = _get_active_weapon(proc, client_base, local_pawn)
            if not ent:
                return False
            raw = memfuncs.ProcMemHandler.ReadBytes(proc, ent + o_in_reload, 1)
            return len(raw) == 1 and raw[0] == 1
        except Exception:
            return False

    # --- Гейт снайперок: снятие скоупа только со снайперок в руках ---
    # Схема - единый источник noscopedot._get_schema() (классоспецифичная,
    # калиброванная). Список индексов - noscopedot.SNIPER_ITEM_IDS: один
    # список на проект, ноль копипасты. Нет схемы -> гейт закрывает снятие
    # целиком (правило "нет поля - под-фича off"). Сбой чтения в момент
    # входа в зум - "не снайперка", нативное поведение.
    _gsch = noscopedot._get_schema()
    g_ws = _gsch.get("m_pWeaponServices", 0)
    g_aw = _gsch.get("m_hActiveWeapon", 0)
    g_am = _gsch.get("m_AttributeManager", 0)
    g_item = _gsch.get("m_Item", 0)
    g_idx = _gsch.get("m_iItemDefinitionIndex", 0)
    gate_ok = bool(g_ws and g_aw and g_am and g_item and g_idx)
    if not gate_ok:
        print("[fovchanger] гейт снайперок: нет схемы - снятие скоупа отключено", flush=True)

    _sniper_ids = frozenset(noscopedot.SNIPER_ITEM_IDS)
    gate_cache = {"h": -1, "ent": 0, "sniper": False}
    _state_log_ts = 0.0
    _last_widx = -1

    def _sniper_in_hands(proc, client_base, local_pawn):
        nonlocal _last_widx
        """True - в руках AWP/SSG08/SCAR-20/G3SG1. False - другое оружие
        или сбой чтения. Кэш по handle: индекс оружейной энтити постоянен,
        handle меняется только при смене оружия."""
        if not gate_ok:
            return False
        try:
            ws = memfuncs.ProcMemHandler.ReadPointer(proc, local_pawn + g_ws)
            if not ws:
                return False
            try:
                handle = int(memfuncs.ProcMemHandler.ReadUInt(proc, ws + g_aw))
            except Exception:
                handle = int(memfuncs.ProcMemHandler.ReadInt(proc, ws + g_aw)) & 0xFFFFFFFF
            if not handle:
                return False
            index = handle & HANDLE_SER_MASK
            el = memfuncs.ProcMemHandler.ReadPointer(proc, client_base + o_entity_list)
            if not el:
                return False
            le = memfuncs.ProcMemHandler.ReadPointer(
                proc, el + ENT_BUCKET_STEP * (index >> 9) + ENT_IDENTITY)
            if not le:
                return False
            ent = memfuncs.ProcMemHandler.ReadPointer(
                proc, le + ENT_STRIDE * (index & HANDLE_IDX_MASK))
            if not ent:
                return False
            # Кэш по handle, но handle ПЕРЕИСПОЛЬЗУЕТСЯ: сверяем, что в
            # слоте всё ещё та же сущность, иначе кэш отдал бы решение
            # ПРЕДЫДУЩЕГО оружия (смена оружия -> снятие скоупа не срабатывало).
            if handle == gate_cache["h"] and ent == gate_cache["ent"]:
                try:
                    _w = int(memfuncs.ProcMemHandler.ReadUShort(
                        proc, ent + g_am + g_item + g_idx))
                    _last_widx = _w
                except Exception:
                    pass
                return gate_cache["sniper"]
            # Индекс: uint16 по вложенной композиции атрибутов (та же
            # калибровка, что в noscopedot; int32 затягивает соседнее
            # m_iEntityQuality в старшую половину - мусор 0x4000X)
            widx = int(memfuncs.ProcMemHandler.ReadUShort(proc, ent + g_am + g_item + g_idx))
            if widx <= 0:
                # RPM при сбое возвращает нули, а не исключение. Кэшировать
                # "0 = не снайперка" нельзя: одно транзиентное чтение
                # выключило бы снятие скоупа до смены оружия.
                return False
            is_sniper = widx in _sniper_ids
            try:
                _last_widx = widx
            except Exception:
                pass
            gate_cache["h"] = handle
            gate_cache["ent"] = ent
            gate_cache["sniper"] = is_sniper
            return is_sniper
        except Exception:
            return False

    in_scope = False
    scope_entered_at = 0.0
    last_scope_signal_time = 0.0

    noscope_removed = False
    locked_scope_fov = 0
    zoom_lost_since = 0.0
    stuck_low_fov_since = 0.0

    # Гейт снайперок: фиксируется ОДИН раз на входе в зум (смена оружия
    # в зуме невозможна), сбрасывается при выходе/смерти.
    scope_is_sniper = False
    # Повторная проверка снайперки, если решение на входе не прочиталось
    # (павн/оружие ещё не готовы, транзиентный сбой RPM).
    scope_sniper_retry_ts = 0.0

    prev_raw_scoped = False
    raw_scoped_true_since = 0.0

    last_actual_zoom_time = 0.0
    last_zoom_in_time = 0.0

    prev_zoom_button_down = False
    zoom_enter_press_at = 0.0

    # Кэш флага перезарядки (m_bInReload): опрос раз в RELOAD_POLL_SEC, пока
    # включён FOV-чанжер (иначе начало анимации можно пропустить).
    _reload_ts = 0.0
    _reload_val = False

    # С какого момента m_iFOV не совпадает с целью (для ступенчатого форса:
    # сначала мягко, потом жёстко). 0.0 = совпадает.
    _fov_mismatch_since = 0.0

    # Гейт "живого контекста": последние увиденные павн/контроллер и время,
    # до которого записи заморожены после их смены (защита вход/выход матча).
    _prev_pawn = 0
    _prev_ctrl = 0
    _writes_frozen_until = 0.0
    _fov_writes = 0            # счётчик фактических записей FOV (диагностика)

    # Кэш гейта "в матче" (5 Гц + сброс по смене павна): _gate_ts - время
    # последнего чтения, _gate_pawn - павн, на котором читали, _gate_val -
    # последнее значение гейта. Без гейта в дампе (_gate_off) кэш не нужен.
    _gate_ts = 0.0
    _gate_pawn = 0
    _gate_val = True
    _gate_off = not (o_game_rules and o_match_started)

    while True:
        try:
            now0 = time.time()
            if now0 - opts_ts >= OPTS_REFRESH:
                opts_cache = dict(Options.items())
                opts_ts = now0

            process = connector.ensure_process()
            client = connector.ensure_module("client.dll")
            # Проверка сборки: оффсеты меняются от версии к версии. Если
            # дамп не от этой сборки игры - писать в память НЕЛЬЗЯ (удар в
            # чужие поля -> порча игровых структур -> краш клиента).
            if not buildcheck.guard(connector, "fovchanger", Offsets.offset):
                time.sleep(1.0)
                continue

            local_pawn = memfuncs.ProcMemHandler.ReadPointer(process, client + o_local_pawn) if o_local_pawn else 0
            if not local_pawn:
                time.sleep(0.01)
                continue

            # ---- Гейт "в матче": FOV-чанжер молчит вне начавшегося матча ----
            # В лобби/наблюдателе нет своего павна с камерой: любое
            # вмешательство в m_iFOV/скоуп бьёт в не-игровые структуры.
            # Читаем указатель C_CSGameRules по client + dwGameRules, затем
            # m_bHasMatchStarted от него (канонично: features/autoaccept.py).
            # Нет гейта в дампе -> поведение как до правки.
            # Кэш 5 Гц + сброс по смене павна: цикл ~1 кГц, 2 RPM на
            # итерацию = до 2000 RPM/с - конвенция "Manager-IPC/RPM в
            # кГц-циклах запрещён" (триггер/антифлеш-прецедент).
            in_match = True
            if not _gate_off:
                need_gate = (
                    (now0 - _gate_ts >= 0.2) or (_gate_pawn != local_pawn)
                )
                if need_gate:
                    _gate_pawn = local_pawn
                    _gate_ts = now0
                    gr = 0
                    try:
                        gr = memfuncs.ProcMemHandler.ReadPointer(
                            process, client + o_game_rules)
                    except Exception:
                        gr = 0
                    if gr:
                        try:
                            in_match = bool(
                                memfuncs.ProcMemHandler.ReadBytes(
                                    process, gr + o_match_started, 1)[0])
                        except Exception:
                            # Fail-open: транзиентный сбой чтения НЕ обязан
                            # переключить гейт в "вне матча" (ветка сбрасывает
                            # in_scope/noscope и гасит NoScopeActive посреди
                            # живого матча). Держим последнее успешное значение
                            # (начальное True) и перечитаем через 0.2 c.
                            in_match = _gate_val
                    else:
                        in_match = False
                    _gate_val = in_match
                else:
                    in_match = _gate_val
            if not in_match:
                # Fail-open: часть серверов/режимов (community, workshop,
                # deathmatch) не выставляет m_bHasMatchStarted, и жёсткий
                # гейт молча выключал FOV/NoScope на весь матч. Если павн
                # подтверждённо жив (lifeState==0, health>0), работаем как в
                # матче; в лобби/наблюдателе павна нет или он мёртв.
                _live_pawn = False
                try:
                    _ls = int(memfuncs.ProcMemHandler.ReadBytes(
                        process, local_pawn + o_life_state, 1)[0])
                    _hp0 = int(memfuncs.ProcMemHandler.ReadInt(
                        process, local_pawn + o_health)) if o_health else 100
                    _live_pawn = (_ls == 0) and (0 < _hp0 <= 100)
                except Exception:
                    _live_pawn = False
                if not _live_pawn:
                    # Вне матча: сбрасываем состояние скоупа, не трогаем память
                    # (ни FOV, ни m_bIsScoped, ни desired). Разовый NoScopeActive
                    # гасим, чтобы GUI-отрисовка круга не висела.
                    if in_scope or bool(opts_cache.get("NoScopeActive", False)):
                        _set_noscope_active(False)
                        in_scope = False
                        noscope_removed = False
                        locked_scope_fov = 0
                        zoom_lost_since = 0.0
                        last_scope_signal_time = 0.0
                        last_actual_zoom_time = 0.0
                        last_zoom_in_time = 0.0
                        raw_scoped_true_since = 0.0
                        prev_raw_scoped = False
                        prev_zoom_button_down = False
                        zoom_enter_press_at = 0.0
                        scope_is_sniper = False
                    time.sleep(0.05)
                    continue

            # lifeState: 0 = жив
            try:
                life_state = int(memfuncs.ProcMemHandler.ReadBytes(process, local_pawn + o_life_state, 1)[0])
            except Exception:
                life_state = 0

            if life_state != 0:
                if in_scope or bool(opts_cache.get("NoScopeActive", False)):
                    _set_noscope_active(False)

                in_scope = False
                noscope_removed = False
                locked_scope_fov = 0
                zoom_lost_since = 0.0
                last_scope_signal_time = 0.0
                last_actual_zoom_time = 0.0
                last_zoom_in_time = 0.0
                raw_scoped_true_since = 0.0
                prev_raw_scoped = False
                prev_zoom_button_down = False
                zoom_enter_press_at = 0.0
                scope_is_sniper = False

                time.sleep(0.02)
                continue

            camera_services = memfuncs.ProcMemHandler.ReadPointer(process, local_pawn + o_camera_services)
            if not camera_services:
                time.sleep(0.005)
                continue

            local_controller = 0
            if o_local_controller:
                try:
                    local_controller = memfuncs.ProcMemHandler.ReadPointer(process, client + o_local_controller)
                except Exception:
                    local_controller = 0

            fov_enabled = bool(opts_cache.get("EnableFovChanger", False))
            noscope_enabled = bool(opts_cache.get("EnableNoScopeOverlay", False))

            desired_fov = _clamp(opts_cache.get("FovChangeSize", 90), 90, 170) if fov_enabled else DEFAULT_FOV

            raw_scoped = _read_bool(process, local_pawn + o_scoped) if o_scoped else False

            try:
                current_fov = int(memfuncs.ProcMemHandler.ReadInt(process, camera_services + o_fov))
            except Exception:
                current_fov = DEFAULT_FOV

            fov_rate = _read_fov_rate(process, camera_services)
            fov_moving = abs(fov_rate) > FOV_RATE_EPS

            zoom_level = -1
            if noscope_enabled or in_scope or raw_scoped or (0 < current_fov < SCOPE_FOV_MAX):
                zoom_level = _read_zoom_level(process, client, local_pawn)

            now = time.time()

            # --- Перезарядка (m_bInReload) ---
            # Читаем флаг всегда, пока включён FOV-чанжер: опрос раз в
            # RELOAD_POLL_SEC - это один байт, дешевле, чем пропущенное
            # начало анимации (раньше чтение гейтилось `fov_moving`, то есть
            # включалось уже после того, как FOV успевал уехать).
            in_reload = False
            if o_in_reload and fov_enabled:
                if (now - _reload_ts) >= RELOAD_POLL_SEC:
                    _reload_ts = now
                    _reload_val = _read_in_reload(process, client, local_pawn)
                in_reload = _reload_val
            else:
                _reload_val = False

            # Кнопка zoom - только ранний сигнал входа.
            zoom_button_down = _read_zoom_button_down(process, client)

            if zoom_button_down and not prev_zoom_button_down and not in_scope:
                zoom_enter_press_at = now

            prev_zoom_button_down = zoom_button_down

            # Реальный зум определяем по FOV.
            actual_zoom = 0 < current_fov < SCOPE_FOV_MAX

            if actual_zoom:
                last_actual_zoom_time = now

            # Если FOV начал падать вниз, это тоже признак входа в зум.
            zooming_in = (fov_rate < -FOV_RATE_EPS) and (current_fov <= desired_fov)

            if zooming_in:
                last_zoom_in_time = now

            # Отслеживаем момент, когда m_bIsScoped только что стал true.
            if raw_scoped and not prev_raw_scoped:
                raw_scoped_true_since = now

            prev_raw_scoped = bool(raw_scoped)

            # Сырой флаг скоупа - сигнал входа только короткое время.
            raw_scope_allowed = (
                bool(raw_scoped)
                and raw_scoped_true_since > 0.0
                and (now - raw_scoped_true_since) <= RAW_SCOPE_ONLY_GRACE
            )

            recent_actual_zoom = (
                last_actual_zoom_time > 0.0
                and (now - last_actual_zoom_time) <= ACTUAL_ZOOM_BRIDGE
            )

            recent_zoom_press = (
                zoom_enter_press_at > 0.0
                and (now - zoom_enter_press_at) <= ZOOM_PRESS_GRACE
            )

            recent_zooming_in = (
                last_zoom_in_time > 0.0
                and (now - last_zoom_in_time) <= ZOOM_IN_BRIDGE
            )

            raw_signal = (
                actual_zoom
                or recent_actual_zoom
                or raw_scope_allowed
                or recent_zoom_press
                or recent_zooming_in
            )

            # --- Перезарядка: скоп и FOV-анимация игры ---
            # CS2 при перезарядке сбрасывает скоп и коротко анимирует FOV к
            # дефолту (m_flFOVRate != 0). Пока идёт перезарядка:
            #   * сигналы зума игнорируем (иначе in_scope немедленно
            #     перезаходит и ветка записи FOV становится недостижимой до
            #     конца перезарядки - "FOV пропадает");
            #   * состояние скоупа снимаем;
            #   * держим m_iDesiredFOV и форсим m_iFOV только когда анимация
            #     встала (см. ниже) - постоянная война записей и давала
            #     "метание" между дефолтным и нашим FOV.
            if in_reload:
                raw_signal = False
                if in_scope:
                    in_scope = False
                    noscope_removed = False
                    locked_scope_fov = 0
                    zoom_lost_since = 0.0
                    scope_is_sniper = False
                    scope_sniper_retry_ts = 0.0
                    _set_noscope_active(False)
                last_scope_signal_time = 0.0
                last_actual_zoom_time = 0.0
                last_zoom_in_time = 0.0
                raw_scoped_true_since = 0.0
                zoom_enter_press_at = 0.0
                stuck_low_fov_since = 0.0

                # Держим FOV нашим значением всю перезарядку. Механика: гасим
                # собственную интерполяцию игры (m_flFOVRate = 0), выставляем
                # её начало/цель в наше значение и поправляем m_iFOV, только
                # если он уехал. Плюс взводим спиннер (см. FOV-RELOAD-LOCK):
                # гонку с тактом игры выигрывает только поток без пауз.
                if o_fov:
                    _fov_lock_arm(process, camera_services + o_fov, desired_fov)
                try:
                    if local_controller and o_desired_fov:
                        try:
                            cur_desired = int(memfuncs.ProcMemHandler.ReadInt(
                                process, local_controller + o_desired_fov))
                        except Exception:
                            cur_desired = -1
                        if cur_desired != desired_fov:
                            memfuncs.ProcMemHandler.WriteInt(
                                process, local_controller + o_desired_fov, desired_fov)

                    if fov_moving or fov_rate != 0.0:
                        # Анимация перезарядки: сначала обнуляем её скорость,
                        # иначе игра каждый кадр пересчитывает m_iFOV мимо нас.
                        if o_fov_rate:
                            memfuncs.ProcMemHandler.WriteFloat(
                                process, camera_services + o_fov_rate, 0.0)

                    if o_fov_start:
                        try:
                            cur_start = int(memfuncs.ProcMemHandler.ReadInt(
                                process, camera_services + o_fov_start))
                        except Exception:
                            cur_start = -1
                        if cur_start != desired_fov:
                            memfuncs.ProcMemHandler.WriteInt(
                                process, camera_services + o_fov_start, desired_fov)

                    if current_fov != desired_fov:
                        memfuncs.ProcMemHandler.WriteInt(
                            process, camera_services + o_fov, desired_fov)
                        _fov_writes += 1
                except Exception:
                    pass

                # Диагностика перезарядки: без этой строки reload=1 не попадает
                # в fov_state.log, т.к. свой проход уходит в continue раньше
                # общего логгера. Раз в секунду, как и остальной лог.
                # Если логи выключены (нет NERON_LOG_DIR) - пишем отдельный
                # маленький файл рядом с проектом (только строки перезарядки).
                if now0 - _state_log_ts >= 1.0:
                    _state_log_ts = now0
                    try:
                        import globals as _globals
                        _lp = _globals.log_path("fov_state.log")
                        if not _lp and getattr(_globals, "FILE_LOGS", False):
                            _lp = os.path.abspath(os.path.join(
                                os.path.dirname(__file__), "..", "fov_reload.log"))
                        if _lp:
                            with open(_lp, "a", encoding="utf-8") as _f:
                                _f.write(
                                    "t=%.1f reload=1 fov=%s want_fov=%s fov_on=%s "
                                    "moving=%s rate=%.3f writes=%s spin=%s\n" % (
                                        now0, current_fov, desired_fov,
                                        int(bool(fov_enabled)),
                                        int(bool(fov_moving)), fov_rate, _fov_writes,
                                        getattr(_fov_lock, "writes", 0) if _fov_lock else 0))
                    except Exception:
                        pass

                # Свой проход: общая ветка "вне скоупа" ниже не должна
                # вторгаться в FOV во время перезарядки.
                time.sleep(0.001)
                continue

            if raw_signal:
                last_scope_signal_time = now

            # Вход/выход из состояния скоупа
            if not in_scope:
                if raw_signal:
                    in_scope = True
                    scope_entered_at = now
                    noscope_removed = False
                    locked_scope_fov = 0
                    zoom_lost_since = 0.0
                    stuck_low_fov_since = 0.0
                    # Гейт снайперок: решение принимается один раз на входе
                    # в зум. AUG/SG553 не пройдут - их нативный скоуп остаётся
                    # нетронутым, крест в core.py по той же схеме не рисуется.
                    scope_is_sniper = _sniper_in_hands(process, client, local_pawn)
            # Решение на входе могло не прочитаться (павн/оружие ещё не
            # готовы, транзиентный нулевой RPM). Смена оружия в зуме
            # невозможна - безопасно перепроверяем, пока стоим в скоупе.
            if (in_scope and not scope_is_sniper and noscope_enabled
                    and (now - scope_sniper_retry_ts) >= 0.15):
                scope_sniper_retry_ts = now
                scope_is_sniper = _sniper_in_hands(process, client, local_pawn)
            # Диагностика NoScope: раз в секунду пишем состояние гейтов,
            # чтобы следующая жалоба разбиралась по фактам, а не по догадкам.
            if now0 - _state_log_ts >= 1.0:
                _state_log_ts = now0
                try:
                    # Часть признаков вычисляется ПОСЛЕ этого места -
                    # берём из locals (иначе NameError). None = "ещё не считали".
                    # Часть признаков вычисляется ПОСЛЕ этого места -
                    # берём из снимка locals (иначе NameError). "-" = "ещё не считали".
                    _scope = locals()

                    def _sv(name):
                        v = _scope.get(name)
                        return "-" if v is None else int(bool(v))
                    liv = _sv("_live")
                    mov = _sv("fov_moving")
                    force = _sv("hard_force_fov")
                    allow = _sv("allow_direct_fov")
                    _fz = _scope.get("_writes_frozen_until")
                    frz = "-" if _fz is None else round(max(0.0, _fz - now0), 2)
                    # Детали контекста: гейт "живого игрового контекста"
                    # (перед ЛЮБОЙ записью) блокирует записи целиком, если
                    # павн/контроллер/health/pawn-alive не подтверждены.
                    ctx = "?"
                    try:
                        _pn = memfuncs.ProcMemHandler.ReadPointer(
                            process, client + o_local_pawn)
                        _cn = 0
                        if o_local_controller:
                            _cn = memfuncs.ProcMemHandler.ReadPointer(
                                process, client + o_local_controller)
                        _same = bool(_pn) and _pn == local_pawn and _cn == local_controller
                        _hpv = -1
                        _al = -1
                        if _same and o_health:
                            try:
                                _hpv = int(memfuncs.ProcMemHandler.ReadInt(
                                    process, _pn + o_health))
                            except Exception:
                                _hpv = -1
                        if _same and o_pawn_alive and _cn:
                            try:
                                _al = int(memfuncs.ProcMemHandler.ReadBytes(
                                    process, _cn + o_pawn_alive, 1)[0])
                            except Exception:
                                _al = -1
                        ctx = "same=%s hp=%s alive=%s" % (
                            int(bool(_same)), _hpv, _al)
                    except Exception as _e:
                        ctx = "err=%s" % (type(_e).__name__,)
                    import globals as _globals
                    _lp = _globals.log_path("fov_state.log")
                    if not _lp:
                        _lp = os.devnull
                    with open(_lp, "a", encoding="utf-8") as _f:
                        _f.write(
                            "t=%.1f in_match=%s in_scope=%s raw_scoped=%s fov=%s "
                            "zoom=%s zoom_btn=%s actual_zoom=%s sniper=%s noscope_on=%s "
                            "reload=%s widx=%s | want_fov=%s fov_on=%s live=%s moving=%s "
                            "force=%s allow=%s writes=%s frozen=%s\n" % (
                                now0, int(bool(in_match)), int(bool(in_scope)),
                                int(bool(raw_scoped)), current_fov,
                                zoom_level,
                                int(bool(zoom_button_down)), int(bool(actual_zoom)),
                                int(bool(scope_is_sniper)), int(bool(noscope_enabled)),
                                int(bool(in_reload)),
                                _last_widx, desired_fov, int(bool(fov_enabled)),
                                liv, mov, force, allow, _fov_writes,
                                frz))
                        _f.write("        ctx: %s\n" % (ctx,))
                except Exception:
                    pass

            # Выход из скоупа. Раньше этот блок был `else` к логгеру, т.е.
            # срабатывал только на тиках БЕЗ записи в лог, а на каждом
            # лог-тике (раз в секунду) выход пропускался. Теперь это
            # отдельное условие.
            if (not raw_signal) and (now - last_scope_signal_time >= SCOPE_STATE_DEBOUNCE):
                in_scope = False
                noscope_removed = False
                locked_scope_fov = 0
                zoom_lost_since = 0.0
                stuck_low_fov_since = 0.0
                scope_is_sniper = False
                scope_sniper_retry_ts = 0.0
                _set_noscope_active(False)

            if in_scope and actual_zoom:
                locked_scope_fov = current_fov

            # --- Гейт "живого игрового контекста" перед ЛЮБОЙ записью ниже ---
            # При входе/выходе из матча мир CS2 пересоздаётся: павн,
            # camera_services и контроллер освобождаются и создаются заново.
            # Запись по устаревшему указателю бьёт в освобождённую (или уже
            # чужую) память, портит кучу - игра падает при выходе из матча.
            # Поэтому перед записью подтверждаем контекст:
            #   1) dwLocalPlayerPawn/dwLocalPlayerController не изменились;
            #   2) контроллер сообщает живого павна (m_bPawnIsAlive);
            #   3) m_iHealth павна в осмысленном диапазоне.
            # Плюс после смены павна/контроллера записи заморожены на
            # CONTEXT_FREEZE_SEC - пока новый мир не устаканится.
            try:
                _pawn_now = memfuncs.ProcMemHandler.ReadPointer(process, client + o_local_pawn)
            except Exception:
                _pawn_now = 0
            _ctrl_now = 0
            if o_local_controller:
                try:
                    _ctrl_now = memfuncs.ProcMemHandler.ReadPointer(process, client + o_local_controller)
                except Exception:
                    _ctrl_now = 0

            if _pawn_now != _prev_pawn or _ctrl_now != _prev_ctrl:
                _prev_pawn = _pawn_now
                _prev_ctrl = _ctrl_now
                _writes_frozen_until = now + CONTEXT_FREEZE_SEC
                # Кэши оружия привязаны к старым сущностям: после смены
                # матча/павна handle может указывать на чужую entity.
                weapon_cache["handle"] = -1
                weapon_cache["entity"] = 0
                gate_cache["h"] = -1
                gate_cache["ent"] = 0
                gate_cache["sniper"] = False

            _live = bool(_pawn_now) and _pawn_now == local_pawn and _ctrl_now == local_controller
            if _live and o_health:
                try:
                    _hp = int(memfuncs.ProcMemHandler.ReadInt(process, _pawn_now + o_health))
                except Exception:
                    _hp = -1
                _live = 0 < _hp <= 100
            if _live and o_pawn_alive:
                try:
                    _live = bool(memfuncs.ProcMemHandler.ReadBytes(process, _ctrl_now + o_pawn_alive, 1)[0])
                except Exception:
                    _live = False

            if (not _live) or now < _writes_frozen_until:
                # Контекст не подтверждён (переход матча, освобождённый павн) -
                # записи кадра пропускаем и сбрасываем состояние скоупа (как в
                # ветке мёртвого павна выше). Та же идея, что _pawn_alive в
                # antiflash, но с подтверждением живого контроллера.
                in_scope = False
                noscope_removed = False
                locked_scope_fov = 0
                zoom_lost_since = 0.0
                last_scope_signal_time = 0.0
                scope_is_sniper = False
                prev_raw_scoped = False
                raw_scoped_true_since = 0.0
                prev_zoom_button_down = False
                zoom_enter_press_at = 0.0
                _set_noscope_active(False)
                time.sleep(0.005)
                continue

            if in_scope:
                # Абсолютный предохранитель от залипшего низкого FOV.
                # recent_actual_zoom ИСТИНЕН ровно потому, что FOV низкий,
                # поэтому living_zoom ниже блокировал recovery навсегда:
                # m_iFOV оставался 40-88 до перезапуска чита. Здесь таймер
                # не зависит ни от living_zoom, ни от разрешимости оружия
                # (zoom_level == -1, пока entity list не готов после смены
                # карты/матча).
                if (actual_zoom and not raw_scoped and not zoom_button_down
                        and abs(fov_rate) <= FOV_RATE_EPS):
                    if stuck_low_fov_since == 0.0:
                        stuck_low_fov_since = now
                    elif now - stuck_low_fov_since >= ZOOM_LOST_HARD_AFTER:
                        stuck_low_fov_since = 0.0
                        in_scope = False
                        noscope_removed = False
                        scope_is_sniper = False
                        scope_sniper_retry_ts = 0.0
                        last_scope_signal_time = 0.0
                        last_actual_zoom_time = 0.0
                        last_zoom_in_time = 0.0
                        raw_scoped_true_since = 0.0
                        _set_noscope_active(False)
                        try:
                            if local_controller and o_desired_fov:
                                memfuncs.ProcMemHandler.WriteInt(
                                    process, local_controller + o_desired_fov,
                                    desired_fov)
                            if o_fov_rate:
                                memfuncs.ProcMemHandler.WriteFloat(
                                    process, camera_services + o_fov_rate, 0.0)
                            if o_fov_start:
                                memfuncs.ProcMemHandler.WriteInt(
                                    process, camera_services + o_fov_start,
                                    desired_fov)
                            memfuncs.ProcMemHandler.WriteInt(
                                process, camera_services + o_fov, desired_fov)
                        except Exception:
                            pass
                        time.sleep(0.001)
                        continue
                else:
                    stuck_low_fov_since = 0.0

                # Гейт: снятие - только когда noscope включен И в руках
                # снайперка. Не-снайперка -> else-ветка, там noscope_removed
                # всегда False -> нативное поведение без единой записи.
                if noscope_enabled and scope_is_sniper:
                    if not noscope_removed:
                        if (now - scope_entered_at) >= SCOPE_ENTER_GRACE_SEC:
                            noscope_removed = True
                            zoom_lost_since = 0.0
                            _set_noscope_active(True)
                    else:
                        _set_noscope_active(True)

                        # Снимаем скоуп нативным bool-ом
                        if o_scoped:
                            _write_bool(process, local_pawn + o_scoped, False)

                        # Гасим то, что может заставлять игру возвращать zoom/scope
                        if o_resume_zoom:
                            _write_bool(process, local_pawn + o_resume_zoom, False)

                        if o_old_scoped:
                            _write_bool(process, local_pawn + o_old_scoped, False)

                        # Игра пытается вытащить FOV из зума, а оружие всё ещё
                        # реально в zoom - удерживаем зум-FOV. v11.2: только
                        # пока игрок держит кнопку zoom. После выстрела при
                        # отпущенной ПКМ m_zoomLevel может ещё какое-то время
                        # оставаться 1, и старый protect жёстко сбрасывал FOV
                        # обратно в 40 на полпути к 90 - "фов передёргивается".
                        if (
                            zoom_level > 0
                            and locked_scope_fov > 0
                            and current_fov > SCOPE_FOV_MAX
                            and zoom_button_down
                        ):
                            protect_fov = locked_scope_fov
                            pass # trace disabled
                            try:
                                memfuncs.ProcMemHandler.WriteInt(process, camera_services + o_fov, protect_fov)
                                if o_fov_start:
                                    memfuncs.ProcMemHandler.WriteInt(process, camera_services + o_fov_start, protect_fov)
                                # m_iDesiredFOV НЕ трогаем: protect писал туда
                                # 40, и после выхода из зума игра честно
                                # интерполировала к 40 - FOV залипал ниже 89
                                # (actual_zoom=True -> in_scope навсегда,
                                # секция записи FOV недостижима). Игра сама
                                # держит desired=90+ во время зума.
                            except Exception:
                                pass

                        # Мягкий unstick (v11.1): условие залипа - оружие уже
                        # точно не в zoom, флага скоупа нет, FOV низкий и не
                        # двигается. Раньше здесь был жёсткий форс m_iFOV +
                        # снос in_scope - теперь это "передёргивание" FOV при
                        # выходе из прицеливания / отдаче после выстрела.
                        # Ступень 1 (мягкая): только m_iDesiredFOV - игре
                        # задаём цель, сама интерполяция не режется, состояние
                        # скоупа не трогаем (живой зум с транзиентным
                        # zoom_level==0 на кадре отдачи не сбивается).
                        # Ступень 2 (хард): FOV реально залип надолго -
                        # тогда хард-форс и выход из скоупа.
                        # v11.3: НЕ вмешиваемся в живой зум. living_zoom:
                        # кнопка зажата, недавнее нажатие, недавний вход
                        # (fov_rate<0) или недавний реальный зум. Отдача и
                        # перезарядка зума после выстрела могут транзиентно
                        # давать zoom_level==0 при живом зуме - без этого
                        # гейта мягкая ступень (desired=90) дралась бы с
                        # protect за FOV: "фов передёргивается".
                        living_zoom = (
                            zoom_button_down
                            or recent_zoom_press
                            or recent_zooming_in
                            or recent_actual_zoom
                        )
                        if (
                            zoom_level == 0
                            and not raw_scoped
                            and current_fov < SCOPE_FOV_MAX
                            and abs(fov_rate) <= FOV_RATE_EPS
                            and not living_zoom
                        ):
                            if zoom_lost_since == 0.0:
                                zoom_lost_since = now
                                pass # trace disabled
                            elif now - zoom_lost_since >= ZOOM_LOST_HARD_AFTER:
                                pass # trace disabled
                                in_scope = False
                                noscope_removed = False
                                scope_is_sniper = False
                                _set_noscope_active(False)
                                last_scope_signal_time = now
                                zoom_lost_since = 0.0

                                # Последний рубеж: принудительно вытаскиваем
                                # FOV из по-настоящему застрявшего зума
                                try:
                                    if local_controller and o_desired_fov:
                                        memfuncs.ProcMemHandler.WriteInt(process, local_controller + o_desired_fov, desired_fov)

                                    if o_fov_rate:
                                        memfuncs.ProcMemHandler.WriteFloat(process, camera_services + o_fov_rate, 0.0)

                                    if o_fov_start:
                                        memfuncs.ProcMemHandler.WriteInt(process, camera_services + o_fov_start, desired_fov)

                                    memfuncs.ProcMemHandler.WriteInt(process, camera_services + o_fov, desired_fov)
                                except Exception:
                                    pass

                                time.sleep(0.001)
                                continue
                            elif now - zoom_lost_since > ZOOM_LOST_TIMEOUT:
                                # Мягкое подталкивание: только желаемая цель
                                # интерполяции, текущий m_iFOV и состояние
                                # скоупа не трогаем. Перезапускаем таймер,
                                # чтобы не спамить каждый цикл.
                                pass # trace disabled
                                zoom_lost_since = now
                                try:
                                    if local_controller and o_desired_fov:
                                        memfuncs.ProcMemHandler.WriteInt(process, local_controller + o_desired_fov, desired_fov)
                                except Exception:
                                    pass
                        else:
                            zoom_lost_since = 0.0
                else:
                    # Если NoScope выключили прямо во время скоупа, возвращаем нормальное поведение
                    if noscope_removed:
                        if o_scoped:
                            _write_bool(process, local_pawn + o_scoped, True)

                        if o_resume_zoom:
                            _write_bool(process, local_pawn + o_resume_zoom, True)

                        if o_old_scoped:
                            _write_bool(process, local_pawn + o_old_scoped, False)

                        noscope_removed = False
                        zoom_lost_since = 0.0
                        _set_noscope_active(False)

                time.sleep(0.001)
                continue

            # Вне скоупа
            time_since_scope = (now - last_scope_signal_time) if last_scope_signal_time > 0.0 else 9999.0
            hard_force_fov = time_since_scope >= SCOPE_FORCE_FOV_AFTER

            # desired FOV пишем быстро
            allow_desired = (
                time_since_scope >= SCOPE_DESIRED_DELAY
                and ((not fov_moving) or hard_force_fov)
            )

            # Прямой форс текущего FOV - после короткого хвоста анимации
            allow_direct_fov = (
                time_since_scope >= SCOPE_EXIT_GRACE_SEC
                and ((not fov_moving) or hard_force_fov)
            )

            if allow_desired:
                try:
                    if local_controller and o_desired_fov:
                        try:
                            cur_desired = int(memfuncs.ProcMemHandler.ReadInt(process, local_controller + o_desired_fov))
                        except Exception:
                            cur_desired = -1

                        # Пишем только при отличии: значение цели то же самое,
                        # повторная запись ничего не меняет, а вне скоупа
                        # hard_force_fov истинен всегда - прежнее условие гнало
                        # запись на каждом проходе цикла (~1 кГц) без пользы.
                        if cur_desired != desired_fov:
                            memfuncs.ProcMemHandler.WriteInt(process, local_controller + o_desired_fov, desired_fov)
                except Exception:
                    pass

            if allow_direct_fov:
                try:
                    if current_fov == desired_fov:
                        _fov_mismatch_since = 0.0
                    else:
                        if _fov_mismatch_since == 0.0:
                            _fov_mismatch_since = now
                        mismatch_age = now - _fov_mismatch_since

                        # Ступень 1: анимация идёт, но цель у неё своя -
                        # подставляем НАЧАЛО интерполяции, игру не ломаем.
                        if mismatch_age >= FOV_SOFT_FIX_AFTER and fov_moving:
                            if o_fov_start:
                                memfuncs.ProcMemHandler.WriteInt(
                                    process, camera_services + o_fov_start, desired_fov)

                        # Ступень 2: анимации нет или она не сходится -
                        # жёсткий форс (rate=0 останавливает застрявшую
                        # интерполяцию). В покое current_fov==desired, так что
                        # этот блок не выполняется и лишних записей нет.
                        if (not fov_moving) or mismatch_age >= FOV_HARD_FIX_AFTER:
                            if o_fov_rate:
                                memfuncs.ProcMemHandler.WriteFloat(
                                    process, camera_services + o_fov_rate, 0.0)
                            if o_fov_start:
                                memfuncs.ProcMemHandler.WriteInt(
                                    process, camera_services + o_fov_start, desired_fov)
                            memfuncs.ProcMemHandler.WriteInt(
                                process, camera_services + o_fov, desired_fov)
                            _fov_writes += 1
                            _fov_mismatch_since = now
                except Exception:
                    pass

            time.sleep(0.001)

        except Exception as exc:
            logutil.debug(f"[fovchanger] loop exception: {exc}")
            connector.invalidate()
            time.sleep(0.01)
