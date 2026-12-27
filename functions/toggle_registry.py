
import time
import win32api

from functions import sys_hotkeys as _sys_hotkeys


# (config-ключ настройки, подпись в GUI-попапе) Мультипозиционные тумблеры (см.
TOGGLE_FEATURES = [
    ("EnableESP", "ESP"),
    ("TriggerbotMode", "Triggerbot"),
    ("EnableAimbot", "Aimbot"),
    ("EnableRecoilControl", "Контроль отдачи"),
    ("EnableBhop", "Бхоп"),
    ("EnableAntiFlashbang", "Антифлеш"),
    ("EnableAutoAccept", "Автопринятие"),
    ("EnableFovChanger", "FOV Changer"),
    ("EnableNoSmoke", "Удаление смоков"),
    ("EnableNoScopeOverlay", "Удаление чёрноты скопа"),
    ("NoScopeCrosshairMode", "Noscope прицел"),
    ("EnableESPBombTimer", "Таймер бомбы"),
    ("EnableShowSpectators", "Наблюдатели"),
    ("EnableVotePanel", "Голосования"),
    ("EnableGlow", "Обводка игроков"),
    ("EnableGlowWeapons", "Обводка оружия"),
    ("EnableRadar", "Радар"),
    ("EnableGrenadeHelper", "Помощник гранат"),
]

# Мультипозиционные тогглы: хоткей переключает между "Выкл" (первое значение списка) и последним
# активным режимом, который юзер выбирал последним (из движка или в GUI).
TOGGLE_CYCLE = {
    "TriggerbotMode": ["Выкл", "SadraKhorami", "Releotkamaza", "Mixed", "BVH"],
    "NoScopeCrosshairMode": ["Выкл", "Кастомный", "Точка"],
}

# Человекочитаемые подписи режимов триггера.
TRIGGERBOT_MODE_LABELS = {
    "Выкл": "Выкл - триггер выключен",
    "SadraKhorami": "SadraKhorami - классика: цель из-под перекрестья",
    "Releotkamaza": "Releotkamaza - автоволл: скан врагов по углам, выстрел в голову",
    "Mixed": "Mixed - классика + автоволл как страховка",
    "BVH": "BVH - классика + обязательная проверка видимости по геометрии карты (стены)",
}

# Описания для hover-попапа (ключ настройки -> текст). Показываются под заголовком.
DESCRIPTIONS = {
    "EnableESP": "Мастер-ключ: включает всю вкладку ESP целиком.",
    "TriggerbotMode": "SadraKhorami - классический тригер, не стреляет через стены, Releotkamaza - авол тригер, Mixed - оба режима сразу (сработал любой - стреляем), BVH - видимость по геометрии карты (стены)",
    "EnableAimbot": "Наведение на противника по выбранной позиции.",
    "EnableRecoilControl": "Компенсация вертикальной отдачи при стрельбе.",
    "EnableBhop": "Автоматический прыжок при удержании пробела.",
    "EnableAntiFlashbang": "Антифлеш полностью гасит эффект ослепления флешбенга.",
    "EnableAutoAccept": "Автоматическое принятие готовности матча.",
    "EnableFovChanger": "Изменение угла обзора",
    "EnableNoSmoke": "Удаление дымов на карте.",
    "EnableNoScopeOverlay": "Удаляет скоп, заменяя его на кастомный, без черноты",
    "NoScopeWideFirstZoom": "При зуме снайперки (1-й уровень) FOV остаётся обычным, как без прицеливания: кастомный из FOV Changer или дефолтный, без круга-границы - только перекрестие. Работает только при включённом удалении чёрноты скопа; 2-й уровень зума - как обычно.",
    "NoScopeCrosshairMode": "Настраиваемый прицел для ноускопов (AWP/SSG/SCAR-20/G3SG1)",
    "EnableESPBombTimer": "Таймер до взрыва бомбы, а также процесс её разминирования (дефьюза).",
    "EnableShowSpectators": "Список игроков, наблюдающих за вами в матче.",
    "EnableVotePanel": "Результаты активного голосования по вариантам, включая голосования чужой команды.",
    "EnableGlow": "Обводка игроков сквозь стены (видна через любую геометрию).",
    "EnableGlowWeapons": "Обводка оружия, лежащего на земле, в радиусе 500 юнитов. Оружие в руках не подсвечивается.",
    "GlowMode": "«По командам» - цвет команды; «По здоровью» - цвет по количеству здоровья; «Цвет в команде» - свой цвет внутри команды.",
    # --- пояснения, перенесённые из карточек GUI в hover-попап ---
    "EnableOverlayPreview": "Пока окно настроек активно, панели оверлея показываются на демо-данных: видно позиции и размеры без запуска игры.",
    "EnableAutoFocusCS": "На старте каждого раунда окно CS2 переводится на передний план, если фокус не на нём.",
    "ESP_MaxFps": "Ограничение fps оверлея. 0 = авто (по частоте монитора).",
    "OverlayOpacity": "Общая прозрачность окон оверлея (кроме радара): таймер бомбы, наблюдатели, голосования, диагностика.",
    "RadarColorTeammates": "Враги цветные всегда; галочка красит так же союзников.",
    "EnableGrenadeHelper": "Показывает дугу полёта гранаты и точку приземления. Работает только на чтении памяти; для точки приземления нужна геометрия карты (кэш BVH).",
    "BvhCache": "Кэш геометрии карт строится при первом входе на карту (5-15 с), дальше загружается с диска.",
    "OverlayDiagVisible": "Панель плавности оверлея: кадры/с, время кадра и рывки. Позиция - в % экрана, как у остальных панелей.",
    "EnableActiveList": "Окно со списком включённых функций, показывается в игре поверх CS2.",
    "ActiveListPos": "Позиция окна в % от краёв монитора: 0 = левый верх, 100 = правый низ.",
    "Profiles": "Профиль сохраняет все текущие настройки. Загрузка применяет их мгновенно.",
    # --- настройки без хоткея (только описание) ---
    "EnableCustomCrosshair": "Кастомный прицел, стандартный прицел кс2 можно отключить через консольную команду crosshair 0",
    "Crosshair_Outline": "Обводка вокруг кастомного прицела",
    "TriggerbotRequireGround": "При включении triggerbot отключается в полёте",
    "EnableTriggerbotTeamCheck": "Не стрелять по тиммейтам: цель и кандидаты автоволл-скана отсеиваются по команде.",
    "EnableTriggerbotCrosshairTeamCheck": "Не стрелять, если под перекрестьем тиммейт (сверка m_iIDEntIndex, когда цель выбрана по углам). Работает только при включённой проверке на тиммейта.",
}


def toggle_key_name(config_key):
    """Имя config-ключа с клавишей тоггла для данной фичи."""
    return "ToggleKey_" + config_key


def active_feature_labels(Options):
    """Список подписей АКТИВНЫХ функций (панель "Активные функции").
    Общий источник для GUI-панели и оверлея (features/active_list.py):
    bool-ключи активны при True; мультипозиционные (TOGGLE_CYCLE) - когда
    режим != "Выкл" (дефолт цикла - первое значение списка). Не показываются
    функции с ListShow_<ключ>=False (чекбоксы вкладки GUI)."""
    items = []
    for key, label in TOGGLE_FEATURES:
        try:
            shown = bool(Options.get("ListShow_" + key, True))
        except Exception:
            shown = True
        if not shown:
            continue
        cycle = TOGGLE_CYCLE.get(key)
        if cycle:
            try:
                active = str(Options.get(key, cycle[0]) or cycle[0]) != cycle[0]
            except Exception:
                active = False
        else:
            try:
                active = bool(Options.get(key, False))
            except Exception:
                active = False
        if active:
            items.append(label)
    return items


def displayed_feature_labels(Options):
    """ВСЕ строки, которые пользователь разрешил показывать в панели
    "Активные функции" (ListShow_<ключ> != False), независимо от того,
    включена функция сейчас или нет. Нужны предпоказу оверлея: в окне
    настроек список должен показывать полный вид панели, а не только то,
    что случайно включено в данный момент."""
    items = []
    for key, label in TOGGLE_FEATURES:
        try:
            shown = bool(Options.get("ListShow_" + key, True))
        except Exception:
            shown = True
        if shown:
            items.append(label)
    return items


class HotkeyEngine:
    """Общий движок тоггл-хоткеев. Заменяет пер-фичевые опросы, которые
    жили в main-лупе (ESP) и в воркере триггера. Фронт нажатия
    (переход отпущена->нажата) переключает значение фичи в Options:
    для bool-тогглов инвертирует, для мультипозиционных (TOGGLE_CYCLE)
    переключает между "Выкл" и последним активным режимом. Клавиши
    читаются из local_opts (кэш главного цикла, свежесть ~100 мс),
    запись идёт сквозь в Options (Manager + дебаунс сохранения) с
    зеркалированием в local_opts, чтобы следующее нажатие переключало
    актуальное значение, а не устаревшее."""

    def __init__(self):
        self._prev = {}
        self._last_active = {}   # TOGGLE_CYCLE: режим до переключения в "Выкл"
        # Окно бинда: по временным меткам из Flags (см. functions/sys_hotkeys.py). Булев флаг "capture"
        # залипал (окно закрыли во время бинда) - и тумблеры переставали работать совсем.
        self._guard = _sys_hotkeys.CaptureGuard()

    def _capture_flag(self, Flags, now):
        """Идёт ли бинд (по временной метке capture_ts).

        Метку capture_ts GUI обновляет каждый кадр, пока идёт захват
        клавиши, поэтому окно всегда свежее; если GUI умрёт - окно истечёт
        само (старый булев флаг "capture" залипал и глушил тумблеры
        навсегда - "хоткеи перестали работать")."""
        self._guard.update(Flags, now)
        return self._guard.muted(now)

    def _next_value(self, key, Options, local_opts):
        """Новое значение фичи при фронте нажатия хоткея.

        TOGGLE_CYCLE: не цикл по списку, а простое "вкл/выкл" -
        между "Выкл" и последним активным режимом (его юзер выбирал
        последним, неважно - хоткеем или в GUI). Переход из активного
        режима в "Выкл" запоминает этот режим как last_active; переход
        из "Выкл" возвращает его. Если активного ещё не было - первый
        не-"Выкл" режим из списка."""
        cycle = TOGGLE_CYCLE.get(key)
        if cycle:
            try:
                cur = str(Options.get(key, cycle[0]) or cycle[0])
            except Exception:
                cur = cycle[0]
            off = cycle[0]
            if cur == off:
                return self._last_active.get(key, cycle[1])
            self._last_active[key] = cur
            return off
        # База инверсии - актуальное значение из Options, а не из local_opts (тот свежее ~100 мс): хоткей
        # сразу после клика в GUI не должен инвертировать устаревшее и затирать клик.
        try:
            return not bool(Options.get(key, False))
        except Exception:
            try:
                return not bool(local_opts.get(key, False))
            except Exception:
                return True

    def poll(self, local_opts, Options, Flags=None):
        now = time.time()
        if self._capture_flag(Flags, now):
            # Во время захвата клавиши бинда тоглы молчат. Фиксируем текущее
            # состояние клавиш (а не clear()), чтобы удержание не дало фронт.
            for key, _label in TOGGLE_FEATURES:
                try:
                    code = int(local_opts.get(toggle_key_name(key), 0) or 0)
                except Exception:
                    code = 0
                try:
                    self._prev[key] = (code > 0 and
                                       bool(win32api.GetAsyncKeyState(code) & 0x8000))
                except Exception:
                    self._prev[key] = False
            return
        for key, _label in TOGGLE_FEATURES:
            try:
                code = int(local_opts.get(toggle_key_name(key), 0) or 0)
            except Exception:
                code = 0
            if code <= 0:
                self._prev[key] = False
                continue
            try:
                pressed = bool(win32api.GetAsyncKeyState(code) & 0x8000)
            except Exception:
                pressed = False
            was = self._prev.get(key, False)
            self._prev[key] = pressed
            if pressed and not was:
                new_val = self._next_value(key, Options, local_opts)
                try:
                    Options[key] = new_val
                except Exception:
                    pass
                local_opts[key] = new_val
        # Мастер-ключ панели активных функций (features/active_list.py): не тумблер фичи, а переключение
        # видимости окна списка.
        try:
            # local_opts - снимок 10 Гц, флаг меняется только из GUI/хоткея; Options.get здесь был бы IPC в
            # Manager на каждый кадр.
            al_enabled = bool(local_opts.get("EnableActiveList", False))
        except Exception:
            al_enabled = False
        try:
            al_code = int(local_opts.get(toggle_key_name("EnableActiveList"), 0) or 0)
        except Exception:
            al_code = 0
        if not al_enabled or al_code <= 0:
            self._prev["__active_list"] = False
        else:
            try:
                al_pressed = bool(win32api.GetAsyncKeyState(al_code) & 0x8000)
            except Exception:
                al_pressed = False
            al_was = self._prev.get("__active_list", False)
            self._prev["__active_list"] = al_pressed
            if al_pressed and not al_was:
                try:
                    al_new = not bool(Options.get("ActiveListVisible", False))
                except Exception:
                    al_new = True
                try:
                    Options["ActiveListVisible"] = al_new
                except Exception:
                    pass
                try:
                    local_opts["ActiveListVisible"] = al_new
                except Exception:
                    pass
