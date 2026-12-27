from functions import memfuncs
from functions import logutil
from features import noscopedot
from features import game_state
from functions.process_watcher import ProcessConnector
import json
import os
import time

from functions import buildcheck
import globals as _glog

DEFAULT_FOV = 90
SCOPE_FOV_MAX = 89

# Сколько максимум ждём до снятия скопа, если интерполяция FOV так и не встала (страховка от
# залипания).
SCOPE_ENTER_CAP_SEC = 0.60

# Сколько FOV должен простоять неизменным, чтобы считать вход в зум
# завершённым (дальше игра свои m_bIsScoped/m_bResumeZoom уже не пишет).
FOV_STABLE_SEC = 0.02

# Защита от раннего снятия: у части оружия (SSG08) m_iFOV ПРЫГАЕТ к зумному значению сразу, а
# картинка ещё 0.1-0.2 с доезжает анимацией - её ведёт m_flFOVRate.
SCOPE_SETTLE_MIN_SEC = 0.04
SCOPE_RATE_IGNORE_SEC = 0.35
# Нижняя граница ожидания входа в зум для режима "обычный FOV при скопе": у SSG08 m_iFOV прыгает
# одним кадром и m_flFOVRate может уже быть нулём, пока игра ещё проигрывает картинку…
WIDE_SETTLE_MIN_SEC = 0.10

# Сколько защёлка "игра сама вышла из скопа" (выстрел AWP/SSG08) держится до первых сигналов игры.
LATCH_MIN_HOLD = 0.20

# Предохранитель: если игра так и не подтвердила скоп (m_bIsScoped=1) и не отпустила зум, защёлка
# всё равно снимается - иначе один сбой чтения держал бы крест выключенным до конца…
LATCH_MAX_HOLD = 2.00

# Сколько подряд игра должна показывать m_bIsScoped=1, чтобы считать, что скоп снова реальный (в
# промежутке "выстрел -> анзум -> возврат в скоп" флаг у игры 0, поэтому разовый 1 в…
LATCH_CONFIRM_SEC = 0.10

# Сколько после начала снятия скопа держим «спиннер» флага (см. _ScopeFlagSpinner). Спиннер пишет
# в тугом цикле и выигрывает эти кадры.
SCOPE_FLAG_BURST_SEC = 1.50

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

# m_zoomLevel оружия (0 = вне зума, 1/2 = в зуме) - ПЕРВИЧНЫЙ сигнал: его пишет только игра
# (нажатие/отпускание ПКМ и m_bUnzoomsAfterShot), наши записи в него не попадают.
ZOOM_LEVEL_BRIDGE = 0.10

# Период чтения m_zoomLevel.
ZOOM_POLL_SEC = 0.02

# --- «Игра САМА вышла из скопа» (авто-анзум AWP после выстрела) ---
# В режиме «обычный FOV при скопе» мы держим desired_fov (>= 90), поэтому замеченный FOV >=
# SCOPE_FOV_MAX и != desired - это ЗАПИСЬ ИГРЫ, а не наша: игра пишет свой дефолт 90 вместо…
WIDE_ARM_DELAY_SEC = 0.20

# TTL решения "в руках снайперка": адрес энтити оружия переиспользуется,
# поэтому одного сравнения ent мало (4 чтения индекса в секунду - мизер).
WEAPON_KIND_TTL = 0.25

# Сколько времени считаем, что FOV всё ещё уходит в зум
ZOOM_IN_BRIDGE = 0.12

# Сколько ждать перед первым (мягким) вмешательством в "залипший" скуп. v11.1: 0.8 -> 1.5.
ZOOM_LOST_TIMEOUT = 1.5

# Последний рубеж: если FOV так и не тронулся, спустя этот срок - хард-форс m_iFOV и выход из
# состояния скоупа (старое поведение).
ZOOM_LOST_HARD_AFTER = 5.0

FOV_RATE_EPS = 0.001

# Пауза записей после смены игрового контекста (павн/контроллер).
CONTEXT_FREEZE_SEC = 0.5

# Перезарядка (m_bInReload активного оружия). Во время перезарядки CS2 анимирует FOV (m_flFOVRate
# != 0).
RELOAD_POLL_SEC = 0.05

# Пока FOV едет / скоп / зум / FOV не на цели - флаг перезарядки читается чаще: 4 мс (не реже
# периода горячего цикла).
RELOAD_FAST_POLL_SEC = 0.004

# --- FOV-RELOAD-LOCK START ---
# Почему нужен отдельный «спиннер»: игра пишет m_iFOV не только в момент SetFOV, а и по ходу
# перезарядки, причём в СВОЁМ такте (64-240 Гц).
import threading as _fov_threading


class _ReloadFovLock(_fov_threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self._wake = _fov_threading.Event()
        # Один кортеж на всю заявку: (proc, address, fov, deadline). Присваивание атрибута атомарно, лока
        # на горячем пути нет - иначе 100 тысяч записей в секунду упирались бы в мьютекс.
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
# --- FOV-RELOAD-LOCK END ---


# --- SCOPE-FLAG-LOCK START ---
# Снятие чёрной рамки скопа = запись `m_bIsScoped=0` каждый проход цикла. Цикл пишет ~500 раз/с и
# этой гонки не выигрывает.
class _ScopeFlagSpinner(_fov_threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self._wake = _fov_threading.Event()
        # (proc, (адреса...), deadline). Присваивание кортежа атомарно.
        self._snap = (None, (), 0.0)
        self.writes = 0

    def arm(self, proc, addresses, ttl=0.02):
        self._snap = (proc, tuple(addresses), time.perf_counter() + ttl)
        self._wake.set()

    def run(self):
        wb = memfuncs.ProcMemHandler.WriteBytes
        writes = 0
        zero = b"\x00"
        while True:
            proc, addrs, deadline = self._snap
            if proc is None or not addrs or time.perf_counter() >= deadline:
                self.writes = writes
                self._wake.wait(0.002)
                self._wake.clear()
                continue
            try:
                for _addr in addrs:
                    wb(proc, _addr, zero)
                writes += 1
            except Exception:
                self.writes = writes
                self._wake.wait(0.002)
                self._wake.clear()


_scope_spin = None


def _scope_flag_arm(proc, addresses):
    """Взвести спиннер флага скопа на 20 мс (вызывается каждый проход)."""
    global _scope_spin
    spin = _scope_spin
    if spin is None:
        spin = _ScopeFlagSpinner()
        spin.start()
        _scope_spin = spin
    spin.arm(proc, addresses)
# --- SCOPE-FLAG-LOCK END ---


def _scope_enter_settled(zoom_level, current_fov, fov_rate, entered_age,
                         fov_stable_age):
    """Вход в зум завершён - можно снимать скоп.

    Отдельной функцией, чтобы условие проверялось оффлайн-тестом (живой
    тест дорогой: нужен матч и снайперка).

    Признаки (все обязательны, кроме одного из двух последних):
      zoom_level > 0            - оружие в зуме (первичный сигнал игры);
      current_fov < SCOPE_FOV_MAX - FOV уже зумный;
      entered_age >= SCOPE_SETTLE_MIN_SEC - первая ступень анимации позади;
      fov_stable_age >= FOV_STABLE_SEC - FOV не едет 20 мс;
      |fov_rate| <= FOV_RATE_EPS ИЛИ entered_age >= SCOPE_RATE_IGNORE_SEC
                                - анимация встала; если m_flFOVRate залип
                                  ненулевым, через 0.35 с верим стабильности.
    """
    if zoom_level <= 0:
        return False
    if not (0 < current_fov < SCOPE_FOV_MAX):
        return False
    if entered_age < SCOPE_SETTLE_MIN_SEC:
        return False
    if fov_stable_age < FOV_STABLE_SEC:
        return False
    if abs(fov_rate) <= FOV_RATE_EPS:
        return True
    return entered_age >= SCOPE_RATE_IGNORE_SEC


def _wide_enter_settled(zoom_level, fov_rate, entered_age):
    """Вход в зум завершён для режима "обычный FOV при скопе".

    Отличия от `_scope_enter_settled`: нет проверки `current_fov < 89` и
    стабильности FOV - в этом режиме FOV сразу после снятия скопа равен
    нашему широкому (105/90), поэтому "FOV уже зумный" не наступает никогда
    (из-за этого 16.12 режим ждал только CAP 0.6 с). Признак конца анимации
    здесь - сама игра: `m_zoomLevel > 0` (зум поставлен) + анимация
    `m_flFOVRate` встала, либо прошло 0.35 с.

    Зачем ждать: снятие скопа (`m_bIsScoped=0` + широкий `m_iFOV`) во время
    анимации входа - гонка записей с игрой (она пишет 1/зумный FOV) и
    мерцание чёрной рамки скопа (жалоба 17.12).
    """
    if zoom_level <= 0:
        return False
    if entered_age < WIDE_SETTLE_MIN_SEC:
        return False
    if abs(fov_rate) <= FOV_RATE_EPS:
        return True
    return entered_age >= SCOPE_RATE_IGNORE_SEC
# --- FOV-RELOAD-LOCK END ---

# Запись FOV вне анимации: сначала только цель интерполяции (дёшево и без конфликта с логикой
# игры), и лишь если значение не поехало - FOV_SOFT_FIX_AFTER с; затем жёсткий форс.
FOV_SOFT_FIX_AFTER = 0.04
FOV_HARD_FIX_AFTER = 0.20

# Логирование fovchanger отключено в релизной версии.

# --- Структурные константы entity-листа ---
# Единая конвенция проекта - та же, что в шапке features/noscopedot.py.
ENT_BUCKET_STEP = 0x8      # шаг бакетов entity list
ENT_IDENTITY = 0x10        # смещение CEntityIdentity в слоте
ENT_STRIDE = 112           # stride слота (контроллеры и павны)
HANDLE_SER_MASK = 0x7FFF   # серийно-индексные биты handle
HANDLE_IDX_MASK = 0x1FF    # индекс внутри бакета

# Границы валидности указателей (как в spectator/nosmoke)
MASK64    = 0xFFFFFFFFFFFFFFFF
USER_LOW  = 0x0000000000100000
USER_HIGH = 0x00007FFFFFFFFFFF

# Период локального кэша настроек: Options - Manager-прокси, цикл ~1 кГц, чтения .get() на каждой
# итерации давали ~3000-4000 IPC/с (конвенция "Manager-IPC в мс-циклах запрещён"…
OPTS_REFRESH = 0.1

# --- Оффсеты ---
# Ноль числовых констант. Ядро (dw*-оффсеты, m_pCameraServices, m_lifeState, m_iFOV, m_bIsScoped)
# - из dataclass ext/offsets.py (он сам умеет фоллбек на дамп/URL).

_json_cache = {}


def _find_dump_dir():
    base = os.path.dirname(os.path.abspath(__file__))
    repo = os.path.abspath(os.path.join(base, ".."))
    # ТОЛЬКО output/ (свежий дамп той же сборки, что запущена).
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
    # Гейт "в матче": FOV-чанжер молчит до начала матча.
    o_game_rules = _dc("dwGameRules")
    # ВАЖНО (канонично features/autoaccept._resolve_has_match_started): поле читается КОНКРЕТНО из
    # класса C_CSGameRules (оно от указателя C_CSGameRules), а не из плоского _SCHEMA по…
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
    # Выстрелы павна: CCSPlayerPawn.m_iShotsFired.
    o_shots = _schema("m_iShotsFired")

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
        "m_iShotsFired": o_shots,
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
        # Сравнение с кэшем вместо живого Options.get: воркер - единственный писатель этого ключа, запись
        # происходит один раз на смену состояния; после собственной записи окно кэша (<=…
        try:
            if bool(opts_cache.get("NoScopeActive", False)) != v:
                Options["NoScopeActive"] = v
        except Exception:
            pass

    def _set_noscope_wide(v):
        """Флаг "1-й зум без чёрноты, FOV широкий" для оверлея.

        По нему features/esp/core.py рисует только крест, без круга-границы
        скопа: в этом режиме FOV уже не скопный, обычные признаки "в зуме"
        (m_bIsScoped / низкий m_iFOV) молчат. Кэш обновляем сразу, иначе
        сравнение со старым снимком гнало бы запись каждый проход."""
        v = bool(v)
        try:
            if bool(opts_cache.get("NoScopeWideZoom", False)) != v:
                opts_cache["NoScopeWideZoom"] = v
                Options["NoScopeWideZoom"] = v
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
                # Кэш валиден только если в слоте всё ещё ТА ЖЕ сущность: handle в CS2 переиспользуется (после
                # смены оружия в слоте может лежать другая сущность) - без сверки читался бы m_zoomLevel…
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

    # Снайперка ли в руках - из ТОЙ ЖЕ сущности оружия, у которой читается m_zoomLevel.
    _wpn_kind = {"ent": 0, "sniper": False, "ts": 0.0}

    def _read_zoom_state(proc, client_base, local_pawn):
        """(m_zoomLevel, в руках ли снайперка). -1 = зум/оружие не прочитаны."""
        nonlocal _last_widx
        if not o_zoom_level:
            return -1, False
        try:
            ent = _get_active_weapon(proc, client_base, local_pawn)
            if not ent:
                return -1, False

            zl = int(memfuncs.ProcMemHandler.ReadInt(proc, ent + o_zoom_level))
            if not (0 <= zl <= 2):
                return -1, False

            if not gate_ok:
                return zl, False

            # Индекс оружия постоянен для сущности - перечитываем при смене сущности и раз в WEAPON_KIND_TTL:
            # адрес энтити переиспользуется аллокатором, один ent недостаточен для "то же оружие".
            now = time.time()
            if (ent != _wpn_kind["ent"]
                    or (now - _wpn_kind["ts"]) >= WEAPON_KIND_TTL):
                idx = int(memfuncs.ProcMemHandler.ReadUShort(
                    proc, ent + g_am + g_item + g_idx))
                if idx <= 0:
                    return -1, False
                _wpn_kind["ent"] = ent
                _wpn_kind["sniper"] = idx in _sniper_ids
                _wpn_kind["ts"] = now
                _last_widx = idx
            return zl, bool(_wpn_kind["sniper"])
        except Exception:
            return -1, False

    def _read_in_reload(proc, client_base, local_pawn):
        """m_bInReload активного оружия: True/False, None - прочитать не удалось.

        Принимаем ТОЛЬКО строго 0/1: у ножей и гранат этого поля нет, и любой
        ненулевой байт по смещению - не перезарядка (иначе гейт FOV ложно
        открывался бы навсегда). None (нет оружия / сбой ReadProcessMemory)
        отличается от False: кэш не обновляется, чтение повторяется следующим
        проходом - иначе один транзиентный сбой прятал начало перезарядки
        на RELOAD_POLL_SEC."""
        if not o_in_reload:
            return False
        try:
            ent = _get_active_weapon(proc, client_base, local_pawn)
            if not ent:
                return None
            raw = memfuncs.ProcMemHandler.ReadBytes(proc, ent + o_in_reload, 1)
            if len(raw) != 1:
                return None
            return raw[0] == 1
        except Exception:
            return None

    # --- Гейт снайперок: снятие скоупа только со снайперок в руках ---
    # Схема - единый источник noscopedot._get_schema() (классоспецифичная, калиброванная). Список
    # индексов - noscopedot.SNIPER_ITEM_IDS: один список на проект, ноль копипасты.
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
    # Оружие, которое после выстрела САМО выходит из зума (m_bUnzoomsAfterShot): AWP (9) и SSG08 (40).
    _unzoom_after_shot_ids = frozenset((9, 40))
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
            # Кэш по handle, но handle ПЕРЕИСПОЛЬЗУЕТСЯ: сверяем, что в слоте всё ещё та же сущность, иначе
            # кэш отдал бы решение ПРЕДЫДУЩЕГО оружия (смена оружия -> снятие скоупа не…
            if handle == gate_cache["h"] and ent == gate_cache["ent"]:
                try:
                    _w = int(memfuncs.ProcMemHandler.ReadUShort(
                        proc, ent + g_am + g_item + g_idx))
                    _last_widx = _w
                except Exception:
                    pass
                return gate_cache["sniper"]
            # Индекс: uint16 по вложенной композиции атрибутов (та же калибровка, что в noscopedot; int32
            # затягивает соседнее m_iEntityQuality в старшую половину - мусор 0x4000X).
            widx = int(memfuncs.ProcMemHandler.ReadUShort(proc, ent + g_am + g_item + g_idx))
            if widx <= 0:
                # RPM при сбое возвращает нули, а не исключение. Кэшировать "0 = не снайперка" нельзя: одно
                # транзиентное чтение выключило бы снятие скоупа до смены оружия.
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
    # Когда скоп начали снимать: от этого момента первые SCOPE_FLAG_BURST_SEC
    # флаг держит спиннер (мерцание чёрной рамки на входе в зум).
    _removed_ts = 0.0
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
    # Первичный сигнал "в скопе" - m_zoomLevel оружия (его пишет только игра).
    last_zoom_level_time = 0.0
    # Кэш чтения m_zoomLevel: 50 Гц на кГц-цикле (поле меняется только по ПКМ).
    _zoom_poll_ts = 0.0
    _zoom_level_val = -1
    _zoom_sniper_val = False
    # Стабильность FOV: признак завершённой анимации входа в зум.
    _prev_fov = -1
    _fov_change_ts = 0.0

    prev_zoom_button_down = False
    zoom_enter_press_at = 0.0

    # Состояние режима "обычный FOV при скопе" (NoScopeWideFirstZoom): последнее
    # опубликованное значение - по его смене пишем строку в fov_state.log.
    _wide_prev = False
    # Диагностика чёрноты скопа: сколько раз за интервал трейса мы записали.
    _sc_writes = 0
    _sc_restored = 0
    # Диагностика мерцания: сколько раз за интервал трейса состояние скоупа сбрасывалось (каждый сброс
    # = возможный кадр с чёрной рамкой).
    _sc_cycles = 0
    # Удержание ПКМ: с какого момента кнопка зажата непрерывно (0 = отпущена) и видели ли в этом
    # скоупе настоящее удержание.
    _btn_down_since = 0.0
    _btn_hold_seen = False
    # Запомненный уровень зума (1 - первый, 2 - второй): игра может обнулить
    # m_zoomLevel после нашего снятия скопа, а режим должен жить до выхода.
    _scope_zl = 0
    # Когда режим «обычный FOV при скопе» включился (0 = выключен). Нужно,
    # чтобы не принять анимацию входа (проходит через 89..40) за анзум игры.
    _wide_on_since = 0.0
    # «Игра сама вышла из скопа»: авто-анзум после выстрела AWP (и конец части анимаций).
    _unzoom_latched = False
    # Момент постановки защёлки: снятие её сигналами игры разрешаем только через LATCH_MIN_HOLD.
    _latch_ts = 0.0
    # С какого момента игра непрерывно показывает m_bIsScoped=1 при защёлке.
    _latch_raw_since = 0.0
    # Последнее прочитанное m_iShotsFired (павн): растёт на каждый выстрел.
    # -1 = ещё не читали (первый проход не считается выстрелом).
    _last_shots_fired = -1
    # Трейс режима: раз в 0.1 с в файл (только пока настройка включена).
    _wide_trace_ts = 0.0
    _wide_trace_file = None
    _wide_trace_started = False

    # Кэш флага перезарядки (m_bInReload): опрос раз в RELOAD_POLL_SEC, пока
    # включён FOV-чанжер (иначе начало анимации можно пропустить).
    _reload_ts = 0.0
    _reload_val = False

    # Кнопка zoom: чтение памяти раз в ZOOM_POLL_SEC (20 мс), а не каждый
    # проход горячего цикла (~1 кГц).
    _btn_poll_ts = 0.0
    zoom_button_down = False

    # С какого момента m_iFOV не совпадает с целью (для ступенчатого форса: сначала мягко, потом
    # жёстко). 0.0 = совпадает.
    _fov_mismatch_since = 0.0

    # Гейт "живого контекста": последние увиденные павн/контроллер и время,
    # до которого записи заморожены после их смены (защита вход/выход матча).
    _prev_pawn = 0
    _prev_ctrl = 0
    _writes_frozen_until = 0.0
    _fov_writes = 0            # счётчик фактических записей FOV (диагностика)

    # Кэш гейта "в матче" (5 Гц + сброс по смене павна): _gate_ts - время последнего чтения,
    # _gate_pawn - павн, на котором читали, _gate_val - последнее значение гейта.
    _gate_ts = 0.0
    _gate_pawn = 0
    _gate_val = True
    _gate_off = not (o_game_rules and o_match_started)

    # До какого времени крутить цикл после выключения фич: нужно, чтобы FOV
    # успел вернуться к дефолту. Дальше - сон 50 мс без чтений памяти.
    _active_until = 0.0

    # Возврат дефолтного FOV на заставке завершения матча - один раз за
    # фазу (см. game_state.in_rest). В остальное время False.
    _rest_done = False

    while True:
        try:
            now0 = time.time()
            if now0 - opts_ts >= OPTS_REFRESH:
                opts_cache = dict(Options.items())
                opts_ts = now0

            # Обе фичи выключены: после 2 c (на возврат FOV) цикл спит 50 мс и не трогает ни процесс, ни
            # память.
            if (opts_cache.get("EnableFovChanger") or
                    opts_cache.get("EnableNoScopeOverlay")):
                _active_until = now0 + 2.0
            if now0 > _active_until:
                # Ни FOV-ченджер, ни снятие скопа не активны: если широкий 1-й зум остался висеть (фичу выключили
                # хоткеем/галочкой), гасим флаг оверлея - иначе крест без круга живёт сам по себе.
                _set_noscope_wide(False)
                time.sleep(0.05)
                continue

            process = connector.ensure_process()
            client = connector.ensure_module("client.dll")
            # Проверка сборки: оффсеты меняются от версии к версии. Если дамп не от этой сборки игры - писать
            # в память НЕЛЬЗЯ (удар в чужие поля -> порча игровых структур -> краш клиента).
            if not buildcheck.guard(connector, "fovchanger", Offsets.offset):
                _set_noscope_wide(False)
                time.sleep(1.0)
                continue

            local_pawn = memfuncs.ProcMemHandler.ReadPointer(process, client + o_local_pawn) if o_local_pawn else 0
            if not local_pawn:
                _set_noscope_wide(False)
                time.sleep(0.01)
                continue

            # --- Завершение матча: вернуть дефолт и НЕ писать ---
            # Заставки итогов половины/матча и овертайма (game_state.in_rest, фазы 4-7): клиент финализирует
            # матч/грузит следующую карту.
            _rest = False
            try:
                _rest = game_state.in_rest(game_state.refresh(
                    process, client, Offsets.offset, max_age=0.25))
            except Exception:
                _rest = False
            if _rest:
                if in_scope or bool(opts_cache.get("NoScopeActive", False)):
                    _set_noscope_active(False)
                    _set_noscope_wide(False)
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
                if not _rest_done:
                    _rest_done = True
                    try:
                        _cam = memfuncs.ProcMemHandler.ReadPointer(
                            process, local_pawn + o_camera_services)
                        if _cam:
                            if o_fov_start:
                                memfuncs.ProcMemHandler.WriteInt(
                                    process, _cam + o_fov_start, DEFAULT_FOV)
                            if o_fov:
                                memfuncs.ProcMemHandler.WriteInt(
                                    process, _cam + o_fov, DEFAULT_FOV)
                            if o_fov_rate:
                                memfuncs.ProcMemHandler.WriteFloat(
                                    process, _cam + o_fov_rate, 0.0)
                        _ctrl = 0
                        if o_local_controller:
                            try:
                                _ctrl = memfuncs.ProcMemHandler.ReadPointer(
                                    process, client + o_local_controller)
                            except Exception:
                                _ctrl = 0
                        if _ctrl and o_desired_fov:
                            memfuncs.ProcMemHandler.WriteInt(
                                process, _ctrl + o_desired_fov, DEFAULT_FOV)
                    except Exception:
                        pass
                time.sleep(0.05)
                continue
            _rest_done = False

            # --- Гейт "в матче": FOV-чанжер молчит вне начавшегося матча ---
            # В лобби/наблюдателе нет своего павна с камерой: любое вмешательство в m_iFOV/скоуп бьёт в
            # не-игровые структуры.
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
                            # Fail-open: транзиентный сбой чтения НЕ обязан переключить гейт в "вне матча" (ветка сбрасывает
                            # in_scope/noscope и гасит NoScopeActive посреди живого матча).
                            in_match = _gate_val
                    else:
                        in_match = False
                    _gate_val = in_match
                else:
                    in_match = _gate_val
            if not in_match:
                # Fail-open: часть серверов/режимов (community, workshop, deathmatch) не выставляет
                # m_bHasMatchStarted, и жёсткий гейт молча выключал FOV/NoScope на весь матч.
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
                    # Вне матча: сбрасываем состояние скоупа, не трогаем память (ни FOV, ни m_bIsScoped, ни desired).
                    # Разовый NoScopeActive гасим, чтобы GUI-отрисовка круга не висела.
                    if in_scope or bool(opts_cache.get("NoScopeActive", False)):
                        _set_noscope_active(False)
                        _set_noscope_wide(False)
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
                _set_noscope_wide(False)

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
                # Смерть: защёлка "игра вышла из скопа" относилась к прошлой
                # жизни - на респавне она глушила бы крест до LATCH_MAX_HOLD.
                _unzoom_latched = False
                _latch_raw_since = 0.0

                time.sleep(0.02)
                continue

            camera_services = memfuncs.ProcMemHandler.ReadPointer(process, local_pawn + o_camera_services)
            if not camera_services:
                # Без camera_services зуму не подтвердить: широкий 1-й зум
                # (флаг оверлея) держать не на чем.
                _set_noscope_wide(False)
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
            # Диагностика чёрноты: игра САМА вернула m_bIsScoped=1, пока мы
            # держали 0 (мы проиграли гонку записей - тогда чёрнота от игры).
            if noscope_removed and raw_scoped:
                _sc_restored += 1

            try:
                current_fov = int(memfuncs.ProcMemHandler.ReadInt(process, camera_services + o_fov))
            except Exception:
                current_fov = DEFAULT_FOV

            # --- Выстрел: игра САМА выходит из скопа ---
            # У снайперок m_bUnzoomsAfterShot=true: после выстрела игра делает анзум.
            if o_shots and local_pawn and noscope_enabled:
                try:
                    _shots_now = int(memfuncs.ProcMemHandler.ReadInt(
                        process, local_pawn + o_shots))
                except Exception:
                    _shots_now = -1
                if _shots_now >= 0:
                    if (_last_shots_fired >= 0
                            and _shots_now > _last_shots_fired
                            and _last_widx in _unzoom_after_shot_ids
                            and (in_scope or raw_scoped)):
                        _unzoom_latched = True
                        _latch_ts = time.time()
                        _latch_raw_since = 0.0
                        # Оверлей снимаем СРАЗУ: игра уже выходит из скопа, и до повторного входа (0.2-0.5 с) крест/круг
                        # висеть не должны (жалоба 17.12).
                        noscope_removed = False
                        _set_noscope_active(False)
                        _set_noscope_wide(False)
                    _last_shots_fired = _shots_now

            # Когда FOV последний раз менялся (для "вход в зум завершён"). m_flFOVRate обнуляется не всеми
            # анимациями, а стабильность самого значения - прямой факт: FOV перестал ехать.
            if current_fov != _prev_fov:
                _prev_fov = current_fov
                _fov_change_ts = time.time()

            fov_rate = _read_fov_rate(process, camera_services)
            fov_moving = abs(fov_rate) > FOV_RATE_EPS

            zoom_level = -1
            # m_zoomLevel - первичный сигнал, поэтому читаем его регулярно (50 Гц: поле меняется только по
            # ПКМ, а состояние скоупа и так проходит дебаунс).
            _need_zoom_level = (
                (o_zoom_level and fov_enabled) or noscope_enabled or in_scope
                or raw_scoped or (0 < current_fov < SCOPE_FOV_MAX)
            )
            _now_zl = time.time()
            if _need_zoom_level and (_now_zl - _zoom_poll_ts) >= ZOOM_POLL_SEC:
                _zoom_poll_ts = _now_zl
                # Оба значения из одной сущности оружия: "в зуме" и "это
                # снайперка" не могут разъехаться между собой.
                _zoom_level_val, _zoom_sniper_val = _read_zoom_state(
                    process, client, local_pawn)
            zoom_level = _zoom_level_val if _need_zoom_level else -1
            zoom_sniper_ok = _zoom_sniper_val if _need_zoom_level else False

            now = time.time()

            # --- Перезарядка (m_bInReload) ---
            # В покое флаг читается раз в RELOAD_POLL_SEC (он не меняется).
            in_reload = False
            if o_in_reload and fov_enabled:
                # current_fov != desired_fov: у части анимаций перезарядки m_flFOVRate остаётся нулём, и
                # единственный след старта - уже уехавший m_iFOV.
                _busy_reload = bool(fov_moving or in_scope or raw_scoped
                                    or zoom_level > 0 or _reload_val
                                    or current_fov != desired_fov)
                _reload_due = (
                    (now - _reload_ts) >= (RELOAD_FAST_POLL_SEC if _busy_reload
                                           else RELOAD_POLL_SEC))
                if _reload_due:
                    _fresh_reload = _read_in_reload(process, client, local_pawn)
                    # None = чтение не удалось (сбой RPM/нет оружия): кэш НЕ обновляем и пробуем снова следующим
                    # проходом.
                    if _fresh_reload is not None:
                        _reload_ts = now
                        _reload_val = _fresh_reload
                in_reload = _reload_val
            else:
                _reload_val = False

            # --- 1-й зум без чёрноты: обычный FOV (NoScopeWideFirstZoom) ---
            # Только со снятием скопа и снайперкой в руках, и только на 1-м уровне зума: на 2-м фича молчит
            # (штатный узкий FOV + круг).
            if now - _btn_poll_ts >= ZOOM_POLL_SEC:
                _btn_poll_ts = now
                zoom_button_down = _read_zoom_button_down(process, client)

            _btn_held = bool(zoom_button_down)
            if not _btn_held:
                _btn_down_since = 0.0
            elif _btn_down_since <= 0.0:
                _btn_down_since = now
            if (_btn_down_since > 0.0
                    and (now - _btn_down_since) >= ZOOM_PRESS_GRACE):
                _btn_hold_seen = True
            _a_btn_ok = _btn_held or not _btn_hold_seen

            # Уровень зума запоминаем, пока игра его показывает: после нашего снятия скопа (m_bIsScoped=0)
            # сама игра может обнулить m_zoomLevel, и тогда "zoom_level == 1" перестаёт выполняться…
            if zoom_level in (1, 2):
                _scope_zl = zoom_level

            # Защёлка "игра сама вышла из скопа" (выстрел AWP/SSG08). Первые LATCH_MIN_HOLD секунд сигналы
            # игры игнорируем (в момент выстрела она ещё показывает скоп), дальше - по факту.
            if _unzoom_latched and not noscope_enabled:
                # Под-фичу выключили - защёлка не должна жить: она глушит
                # весь оверлей нонскопа, а это уже не про выстрел.
                _unzoom_latched = False

            if _unzoom_latched and (now - _latch_ts) >= LATCH_MIN_HOLD:
                # Один кадр игрового 1 ничего не доказывает (в момент выстрела он ещё может быть выставлен),
                # поэтому требуем подтверждения непрерывно LATCH_CONFIRM_SEC: за это время игра уже точно…
                if raw_scoped:
                    if _latch_raw_since <= 0.0:
                        _latch_raw_since = now
                    elif (now - _latch_raw_since) >= LATCH_CONFIRM_SEC:
                        _unzoom_latched = False
                        _latch_raw_since = 0.0
                else:
                    _latch_raw_since = 0.0
                if (_unzoom_latched
                        and (now - _latch_ts) >= LATCH_MAX_HOLD):
                    # Игра так и не подтвердила скоп (сбой чтения, выход из матча, отпущенная ПКМ) - предохранитель,
                    # чтобы крест не остался выключенным до конца матча.
                    _unzoom_latched = False

            # Новый вход в зум ПОДРЯД (quick-scope): in_scope ещё держится дебаунсом (0.12 с) и мостами,
            # поэтому noscope_removed остался True от прошлого раза - и мы писали m_bIsScoped=0 прямо…
            if (zoom_button_down and not prev_zoom_button_down and in_scope
                    and noscope_enabled
                    and opts_cache.get("NoScopeWideFirstZoom", False)):
                # Это же покрывает переход 1-й -> 2-й зум: уровень сброшен, пока игра его не покажет, режим молчит
                # и с анимацией смены уровня не конкурирует (раньше для этого был отдельный…
                scope_entered_at = now
                noscope_removed = False
                _scope_zl = 0

            wide_first = bool(
                opts_cache.get("NoScopeWideFirstZoom", False)
                and noscope_enabled
                and scope_is_sniper
                and in_scope
                and not in_reload
                and not _unzoom_latched
                and _scope_zl == 1
                and _a_btn_ok
            )

            if zoom_button_down and not prev_zoom_button_down and not in_scope:
                zoom_enter_press_at = now

            # Свежее нажатие ПКМ - намерение нового скоупа: защёлка "игра вышла из скопа" снимается (иначе
            # toggle/quick-scope не смог бы войти снова, пока игра не перепишет свой зумный FOV).
            if zoom_button_down and not prev_zoom_button_down:
                _unzoom_latched = False
                _latch_raw_since = 0.0

            prev_zoom_button_down = zoom_button_down
            _set_noscope_wide(wide_first)

            # Время включения режима: гейт "анимация входа != анзум игры".
            if wide_first:
                if _wide_on_since <= 0.0:
                    _wide_on_since = now
            else:
                _wide_on_since = 0.0

            # Трейс режима: факты для следующего живого теста.
            if (_glog.FILE_LOGS
                    and (opts_cache.get("NoScopeWideFirstZoom", False)
                         or opts_cache.get("EnableNoScopeOverlay", False))):
                if now - _wide_trace_ts >= 0.1:
                    _wide_trace_ts = now
                    try:
                        _trace_dir = _glog.log_path("fov_state.log")
                        if _trace_dir:
                            _wide_trace_file = os.path.join(
                                os.path.dirname(_trace_dir), "neron_fov_trace.log")
                        else:
                            _wide_trace_file = None
                        if not _wide_trace_file:
                            raise RuntimeError("file logs disabled")
                        _tmode = "a" if _wide_trace_started else "w"
                        _wide_trace_started = True
                        with open(_wide_trace_file, _tmode,
                                  encoding="utf-8") as _tf:
                            _spin_w = 0
                            if _scope_spin is not None:
                                _spin_w = _scope_spin.writes
                                _scope_spin.writes = 0
                            _tf.write(
                                "t=%.3f WIDE=%d set=%d fov=%s want=%s rate=%.4f "
                                "zl=%s btn=%s hold=%d in_scope=%d removed=%d "
                                "sniper=%d wid=%s act=%d raw=%d reload=%d latch=%d "
                                "shots=%s writes=%s w0=%d rst=%d cyc=%d "
                                "spr=%d\n" % (
                                    now, int(wide_first),
                                    int(bool(_btn_held)),
                                    current_fov, desired_fov, fov_rate,
                                    zoom_level, int(bool(zoom_button_down)),
                                    int(bool(_btn_hold_seen)),
                                    int(bool(in_scope)),
                                    int(bool(noscope_removed)),
                                    int(bool(scope_is_sniper)), _last_widx,
                                    int(0 < current_fov < SCOPE_FOV_MAX),
                                    int(bool(raw_scoped)),
                                    int(bool(in_reload)),
                                    int(bool(_unzoom_latched)),
                                    _last_shots_fired, _fov_writes,
                                    _sc_writes, _sc_restored, _sc_cycles,
                                    _spin_w))
                        _sc_writes = 0
                        _sc_restored = 0
                        _sc_cycles = 0
                    except Exception:
                        pass

            # Диагностика режима "обычный FOV при скопе": строку пишем ТОЛЬКО на смену состояния - по ней
            # видно, какие сигналы были в момент включения/выключения (жалобы "фов стал обычным"…
            if wide_first != _wide_prev:
                _wide_prev = wide_first
                try:
                    _wmsg = (
                        "t=%.1f WIDE=%d fov=%s want=%s rate=%.3f zl=%s "
                        "btn=%s in_scope=%s removed=%s sniper=%s reload=%s" % (
                            time.time(), int(wide_first), current_fov,
                            desired_fov, fov_rate, zoom_level,
                            int(bool(zoom_button_down)),
                            int(bool(in_scope)), int(bool(noscope_removed)),
                            int(bool(scope_is_sniper)),
                            int(bool(in_reload))))
                    # Файл - только при включённых файловых логах (FILE_LOGS + NERON_LOG_DIR); иначе строка уходит в
                    # консоль при.
                    _lp = _glog.log_path("fov_state.log")
                    if _lp:
                        with open(_lp, "a", encoding="utf-8") as _fw:
                            _fw.write(_wmsg + "\n")
                    logutil.info(_wmsg)
                except Exception:
                    pass

            # Реальный зум определяем по FOV.
            actual_zoom = 0 < current_fov < SCOPE_FOV_MAX

            if actual_zoom:
                last_actual_zoom_time = now
                # Защёлку здесь НЕ снимаем: сюда попадает и анимация выхода после выстрела (FOV ещё 40-80) -
                # именно тот промежуток, где оверлей висел.

            # Игра САМА анзумится: после выстрела AWP (авто-анзум) она пишет свой FOV - дефолт 90 - вместо
            # зумного 40.
            if (wide_first and not _unzoom_latched
                    and _wide_on_since > 0.0
                    and (now - _wide_on_since) >= WIDE_ARM_DELAY_SEC
                    and SCOPE_FOV_MAX <= current_fov < 180
                    and abs(current_fov - desired_fov) > 1):
                _unzoom_latched = True
                _latch_ts = now
                _latch_raw_since = 0.0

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

            # --- Первичный сигнал: m_zoomLevel оружия ---
            # Пишет только игра (ПКМ + m_bUnzoomsAfterShot), мы в него не лезем. 0 = вне зума, 1/2 = в зуме,
            # -1 = оружие не резолвится.
            zoom_level_valid = bool(zoom_sniper_ok) and zoom_level >= 0
            level_zoom_now = zoom_level_valid and zoom_level > 0
            if level_zoom_now:
                last_zoom_level_time = now
            level_zoom_recent = (
                last_zoom_level_time > 0.0
                and (now - last_zoom_level_time) <= ZOOM_LEVEL_BRIDGE
            )

            raw_signal = (
                actual_zoom
                or recent_actual_zoom
                or raw_scope_allowed
                or recent_zoom_press
                or recent_zooming_in
            )

            # Первичный сигнал сильнее FOV: оружие в zoom (или было в zoom только что) - это точно скоп, даже
            # если FOV ещё/уже не в диапазоне (мы сами пишем m_iFOV, поэтому по нему одному…
            if _unzoom_latched:
                raw_signal = False
            elif level_zoom_now or level_zoom_recent:
                raw_signal = True
            elif zoom_level_valid and zoom_level == 0:
                raw_signal = False

            # --- Перезарядка: скоп и FOV-анимация игры ---
            # CS2 при перезарядке сбрасывает скоп и коротко анимирует FOV к дефолту (m_flFOVRate != 0).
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
                    _set_noscope_wide(False)
                last_scope_signal_time = 0.0
                last_actual_zoom_time = 0.0
                last_zoom_in_time = 0.0
                raw_scoped_true_since = 0.0
                zoom_enter_press_at = 0.0
                stuck_low_fov_since = 0.0

                # Держим FOV нашим значением всю перезарядку.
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

                # Диагностика перезарядки: без этой строки reload=1 не попадает в fov_state.log, т.к. свой проход
                # уходит в continue раньше общего логгера. Раз в секунду, как и остальной лог.
                if now0 - _state_log_ts >= 1.0:
                    _state_log_ts = now0
                    try:
                        _lp = _glog.log_path("fov_state.log")
                        if not _lp and getattr(_glog, "FILE_LOGS", False):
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
                    # Новый скоуп: "видели удержание ПКМ" решаем заново -
                    # иначе toggle-скоп унаследует hold-логику прошлого входа.
                    _btn_hold_seen = False
                    _btn_down_since = 0.0
                    _scope_zl = 0
                    # Гейт снайперок: решение принимается один раз на входе в зум. AUG/SG553 не пройдут - их нативный
                    # скоуп остаётся нетронутым, крест в core.py по той же схеме не рисуется.
                    scope_is_sniper = _sniper_in_hands(process, client, local_pawn)
            # Решение на входе могло не прочитаться (павн/оружие ещё не готовы, транзиентный нулевой RPM).
            # Смена оружия в зуме невозможна - безопасно перепроверяем, пока стоим в скоупе.
            if (in_scope and not scope_is_sniper and noscope_enabled
                    and (now - scope_sniper_retry_ts) >= 0.15):
                scope_sniper_retry_ts = now
                scope_is_sniper = _sniper_in_hands(process, client, local_pawn)
            # Диагностика NoScope: раз в секунду пишем состояние гейтов,
            # чтобы следующая жалоба разбиралась по фактам, а не по догадкам.
            if now0 - _state_log_ts >= 1.0:
                _state_log_ts = now0
                try:
                    # Часть признаков вычисляется ПОСЛЕ этого места - берём из locals (иначе NameError). None = "ещё
                    # не считали".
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
                    # Детали контекста: гейт "живого игрового контекста" (перед ЛЮБОЙ записью) блокирует записи
                    # целиком, если павн/контроллер/health/pawn-alive не подтверждены.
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
                    _lp = _glog.log_path("fov_state.log")
                    if not _lp:
                        _lp = os.devnull
                    with open(_lp, "a", encoding="utf-8") as _f:
                        _f.write(
                            "t=%.1f in_match=%s in_scope=%s raw_scoped=%s fov=%s "
                            "zoom=%s zoom_btn=%s actual_zoom=%s sniper=%s noscope_on=%s "
                            "reload=%s widx=%s | want_fov=%s fov_on=%s live=%s moving=%s "
                            "force=%s allow=%s writes=%s frozen=%s wide=%s\n" % (
                                now0, int(bool(in_match)), int(bool(in_scope)),
                                int(bool(raw_scoped)), current_fov,
                                zoom_level,
                                int(bool(zoom_button_down)), int(bool(actual_zoom)),
                                int(bool(scope_is_sniper)), int(bool(noscope_enabled)),
                                int(bool(in_reload)),
                                _last_widx, desired_fov, int(bool(fov_enabled)),
                                liv, mov, force, allow, _fov_writes,
                                frz, int(bool(wide_first))))
                        _f.write("        ctx: %s\n" % (ctx,))
                except Exception:
                    pass

            # Выход из скоупа. Теперь это отдельное условие.
            if (not raw_signal) and (now - last_scope_signal_time >= SCOPE_STATE_DEBOUNCE):
                if in_scope:
                    _sc_cycles += 1
                in_scope = False
                noscope_removed = False
                locked_scope_fov = 0
                zoom_lost_since = 0.0
                stuck_low_fov_since = 0.0
                scope_is_sniper = False
                scope_sniper_retry_ts = 0.0
                _set_noscope_active(False)
                _set_noscope_wide(False)

            if in_scope and actual_zoom:
                locked_scope_fov = current_fov

            # --- Гейт "живого игрового контекста" перед ЛЮБОЙ записью ниже ---
            # При входе/выходе из матча мир CS2 пересоздаётся: павн, camera_services и контроллер
            # освобождаются и создаются заново.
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
                # Новый павн/мир: и защёлка анзума, и счётчик выстрелов относятся к прежнему павну.
                _unzoom_latched = False
                _last_shots_fired = -1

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
                # Контекст не подтверждён (переход матча, освобождённый павн) - записи кадра пропускаем и
                # сбрасываем состояние скоупа (как в ветке мёртвого павна выше).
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
                _unzoom_latched = False
                _last_shots_fired = -1
                time.sleep(0.005)
                continue

            if in_scope:
                # Абсолютный предохранитель от залипшего низкого FOV. recent_actual_zoom ИСТИНЕН ровно потому, что
                # FOV низкий, поэтому living_zoom ниже блокировал recovery навсегда: m_iFOV…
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
                        _set_noscope_wide(False)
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

                # Гейт: снятие - только когда noscope включен И в руках снайперка. Не-снайперка -> else-ветка, там
                # noscope_removed всегда False -> нативное поведение без единой записи.
                if noscope_enabled and scope_is_sniper and not _unzoom_latched:
                    if not noscope_removed:
                        # Вход в зум завершён? Тогда игра уже не переписывает m_bIsScoped/m_bResumeZoom и наша запись 0
                        # держится.
                        zoom_settled = _scope_enter_settled(
                            zoom_level, current_fov, fov_rate,
                            now - scope_entered_at, now - _fov_change_ts)
                        # wide_first: ждать узкий FOV бессмысленно (наш FOV и есть широкий, settle `current_fov < 89` не
                        # наступит), но и снимать скоп прямо в анимации нельзя - гонка с записями игры даёт…
                        if wide_first:
                            zoom_settled = _wide_enter_settled(
                                zoom_level, fov_rate,
                                now - scope_entered_at)
                        if (zoom_settled
                                or (now - scope_entered_at) >= SCOPE_ENTER_CAP_SEC):
                            noscope_removed = True
                            _removed_ts = now
                            zoom_lost_since = 0.0
                            # После выстрела игра анзумится, и пока она не покажет зум снова - крест в оверлее не держим
                            # (иначе он висит до выхода из скопа: жалоба 16.12).
                            _set_noscope_active(not _unzoom_latched)
                    else:
                        _set_noscope_active(not _unzoom_latched)

                        # Снимаем скоуп нативным bool-ом
                        if o_scoped:
                            _write_bool(process, local_pawn + o_scoped, False)
                            _sc_writes += 1

                        # Гасим то, что может заставлять игру возвращать zoom/scope
                        if o_resume_zoom:
                            _write_bool(process, local_pawn + o_resume_zoom, False)

                        if o_old_scoped:
                            _write_bool(process, local_pawn + o_old_scoped, False)

                        # Вход в зум: игра переписывает m_bIsScoped=1 десятки раз в секунду, и между записями цикла видна
                        # её чёрная рамка (мерцание, жалоба 17.12).
                        if (o_scoped
                                and (now - _removed_ts) <= SCOPE_FLAG_BURST_SEC):
                            _addrs = [local_pawn + o_scoped]
                            if o_resume_zoom:
                                _addrs.append(local_pawn + o_resume_zoom)
                            if o_old_scoped:
                                _addrs.append(local_pawn + o_old_scoped)
                            _scope_flag_arm(process, _addrs)

                        # 1-й зум при включённой фиче: вместо удержания зум-FOV держим желаемый (кастом FovChanger или
                        # дефолт игры).
                        if wide_first:
                            # Спиннер (тот же, что при перезарядке): игрок в зуме, игра каждый такт тянет FOV к своему 40 -
                            # цикл 500 записей/с проигрывает гонку, и FOV видимо "скидывается и применяется"…
                            if o_fov:
                                _fov_lock_arm(process, camera_services + o_fov,
                                              desired_fov)
                            if current_fov != desired_fov:
                                try:
                                    if o_fov_rate:
                                        memfuncs.ProcMemHandler.WriteFloat(
                                            process, camera_services + o_fov_rate, 0.0)
                                    if o_fov_start:
                                        memfuncs.ProcMemHandler.WriteInt(
                                            process, camera_services + o_fov_start,
                                            desired_fov)
                                    memfuncs.ProcMemHandler.WriteInt(
                                        process, camera_services + o_fov, desired_fov)
                                    _fov_writes += 1
                                except Exception:
                                    pass
                        # Игра пытается вытащить FOV из зума, а оружие всё ещё реально в zoom - удерживаем зум-FOV. v11.2:
                        # только пока игрок держит кнопку zoom.
                        elif (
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
                                # m_iDesiredFOV НЕ трогаем: protect писал туда 40, и после выхода из зума игра честно
                                # интерполировала к 40 - FOV залипал ниже 89 (actual_zoom=True -> in_scope навсегда, секция…
                            except Exception:
                                pass

                        # Мягкий unstick (v11.1): условие залипа - оружие уже точно не в zoom, флага скоупа нет, FOV
                        # низкий и не двигается.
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
                                # Мягкое подталкивание: только желаемая цель интерполяции, текущий m_iFOV и состояние скоупа не
                                # трогаем. Перезапускаем таймер, чтобы не спамить каждый цикл.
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

            # Быстрый добор вне зума: скоупа нет ни по кнопке, ни по свежим сигналам, FOV при этом уехал от
            # желаемого.
            _stale_out = (
                fov_enabled
                and not in_scope
                and not raw_signal
                and not zoom_button_down
                and not recent_zoom_press
                and not recent_zooming_in
                and not recent_actual_zoom
                and time_since_scope >= 0.25
                and abs(current_fov - desired_fov) >= 2
            )
            if _stale_out:
                allow_direct_fov = True
                allow_desired = True

            if allow_desired:
                try:
                    if local_controller and o_desired_fov:
                        try:
                            cur_desired = int(memfuncs.ProcMemHandler.ReadInt(process, local_controller + o_desired_fov))
                        except Exception:
                            cur_desired = -1

                        # Пишем только при отличии: значение цели то же самое, повторная запись ничего не меняет, а вне
                        # скоупа hard_force_fov истинен всегда - прежнее условие гнало запись на каждом проходе…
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

                        # Ступень 2: анимации нет или она не сходится - жёсткий форс (rate=0 останавливает застрявшую
                        # интерполяцию).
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

            # Период опроса: 1 мс только когда что-то реально происходит (скоуп/зум/перезарядка/расхождение
            # FOV).
            _busy = (raw_scoped or in_scope or zoom_level > 0 or fov_moving or
                     in_reload or current_fov != desired_fov)
            time.sleep(0.001 if _busy else 0.004)

        except Exception as exc:
            logutil.debug(f"[fovchanger] loop exception: {exc}")
            connector.invalidate()
            time.sleep(0.01)
