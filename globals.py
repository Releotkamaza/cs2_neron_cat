import os
import sys


# Файловые логи: False - ни один .log не создаётся, NERON_LOG_DIR игнорируется.
# Для диагностики: True + NERON_LOG_DIR (существующий каталог вне проекта).
LOG_DIR = None
FILE_LOGS = False


def _resolve_log_dir():
    """Каталог runtime-логов; None - логов нет."""
    global LOG_DIR
    env = os.environ.get("NERON_LOG_DIR")
    if env:
        try:
            if os.path.isdir(env):
                d = os.path.join(env, "runtime")
                os.makedirs(d, exist_ok=True)
                LOG_DIR = d
                return d
        except Exception:
            pass
    LOG_DIR = None
    return None


def log_path(name):
    """Путь runtime-лога. None - логи выключены (нет каталога логов)."""
    if not FILE_LOGS or not LOG_DIR:
        return None
    try:
        return os.path.join(LOG_DIR, name)
    except Exception:
        return None


_resolve_log_dir()


# Оригинальные потоки: приветствие печатается в консоль, всё остальное - в лог.
ORIG_STDOUT = sys.stdout
ORIG_STDERR = sys.stderr


def print_console(text):
    """Вывести прямо в исходную консоль (мимо перенаправления).

    В cp1251-консоли несовместимые символы заменяются на '?', чтобы
    приветствие выводилось всегда."""
    try:
        if ORIG_STDOUT is None:
            return
        try:
            ORIG_STDOUT.write(text + "\n")
        except UnicodeEncodeError:
            ORIG_STDOUT.write(text.encode("cp1251", "replace").decode("cp1251") + "\n")
        ORIG_STDOUT.flush()
    except Exception:
        pass


def _ensure_stdout():
    """Консоль есть - НЕ ТРОГАЕМ. Иначе traceback фатальной ошибки уходит в
    никуда: именно так выглядело "main не запускается, в консоли пусто" -
    ошибка загрузки оффсетов печаталась в devnull.

    Консоли нет (pythonw.exe) - подменяем отсутствующие потоки на лог-файл
    либо devnull, чтобы print() не падал на None.

    Вызывается при импорте: globals импортируют все multiprocessing-воркеры."""
    try:
        if sys.stdout is not None and sys.stderr is not None:
            return
        _p = log_path("neron_cat.log")
        if _p:
            _f = open(_p, "a", encoding="utf-8", buffering=1)
        else:
            _f = open(os.devnull, "w", encoding="utf-8")
        if sys.stdout is None:
            sys.stdout = _f
        if sys.stderr is None:
            sys.stderr = _f
    except Exception:
        pass


_ensure_stdout()

import win32api

from ext import offsets

# Разрешение экрана для world_to_screen и оверлея
SCREEN_WIDTH = win32api.GetSystemMetrics(0)
SCREEN_HEIGHT = win32api.GetSystemMetrics(1)

# Оффсеты грузятся ОДИН раз при импорте: local output/ -> URL-фоллбек.
GAME_OFFSETS = offsets.get_offsets()

# Путь от файла модуля, не от cwd: запуск "python C:\neron_cat\main.py"
# из другой директории больше не уводит settings.json в сторону
SAVE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "settings.json")

# --- Дефолтные настройки ---
# Цвета: кастомный цвет фичи, если включён; иначе команда/HP (esp/core.py).
CHEAT_SETTINGS = {
    "EnableAntiFlashbang": False,
    "EnableAutoAccept": False,
    "EnableFovChanger": False,
    "FovChangeSize": 90,

    "EnableAimbot": True,
    "EnableAimbotPrediction": True,
    "EnableAimbotTeamCheck": False,
    "EnableAimbotVisibilityCheck": False,
    "AimbotFOV": 75,
    "EnableAimFovCircle": False,  # круг-визуализация зоны аима (вкладка Aim)
    "AimbotSmoothing": 4,
    "AimbotSensitivity": 1.0,
    "AimPosition": "Head",
    "AimbotKey": 6,

    # Хуманизация аима (всегда активна; скорость - AimbotSmoothing). Автострельбы в аиме НЕТ: стрельба
    # вынесена в отдельную вкладку Triggerbot, ключи AimbotAutoFire* удалены.
    "AimbotOvershootChance": 0.15,
    "AimbotTremor": 0.06,
    "AimbotWind": 0.35,

    "EnableRecoilControl": False,
    "RecoilControlSmoothing": 1.0,
    "RecoilSensitivity": 1.0,

    # TriggerbotMode - только для GUI/конфига; воркер читает производные bool-ключи ниже: "Выкл" |
    # "SadraKhorami" (под прицелом) | "Releotkamaza" (автоволл) | "Mixed" (оба).
    "TriggerbotMode": "SadraKhorami",
    "EnableTriggerbot": True,
    "TriggerbotSpeedThreshold": 5.0,
    "TriggerbotRequireGround": True,
    "TriggerbotWallbang": False,
    "TriggerbotMixed": False,
    # Две независимые тим-проверки: отсев тиммейтов в цели/скане и
    # отдельно "в прицеле тиммейт" (вторая гаснет вместе с первой).
    "EnableTriggerbotTeamCheck": True,
    "EnableTriggerbotCrosshairTeamCheck": True,
    # Проверка видимости (учитывает дым); по умолчанию выкл.
    "EnableTriggerbotVisibilityCheck": False,

    # Задержка перед выстрелом (features/triggerbot.py::resolve_trigger_delay): "static"
    # (TriggerbotDelayStatic) | "range" (Min..Max) | "distance" (таблица [от, до, задержка_от…
    "TriggerbotDelayMode": "distance",   # "static" | "range" | "distance"
    "TriggerbotDelayStatic": 50.0,       # мс, 0..500
    "TriggerbotDelayMin": 10.0,          # мс, 0..500
    "TriggerbotDelayMax": 30.0,          # мс, 0..500
    "TriggerbotDelayTable": [
        [0.0, 250.0, 20.0, 30.0],
        [250.0, 500.0, 15.0, 25.0],
        [500.0, 800.0, 10.0, 20.0],
        [800.0, 1200.0, 6.0, 10.0],
        [1200.0, 2000.0, 4.0, 8.0],
        [2000.0, 100000.0, 2.0, 6.0],
    ],
    # Минимальный интервал между выстрелами (мс), ползунок 0..5000.
    "TriggerbotShotDelayMs": 400.0,

    # Обводка игроков (glow): запись в CGlowProperty павнов
    "EnableGlow": False,
    "ToggleKey_EnableGlow": 0,
    "GlowMode": "Team",  # "Team" | "Health" | "Custom" | "Player"
    "GlowShowEnemies": True,
    "GlowShowAllies": True,
    "GlowEnemyColor": "#FF5555",
    "GlowAllyColor": "#55AAFF",
    # Обводка оружия: активное оружие игроков в радиусе N юнитов
    # от локального игрока (владелец в радиусе -> его оружие светится).
    "EnableGlowWeapons": False,
    "ToggleKey_EnableGlowWeapons": 0,
    "GlowWeaponDistance": 500.0,

    "EnableESP": True,
    "EnableESPTeamCheck": False,
    "EnableESPSkeletonRendering": True,
    "EnableESPBoxRendering": False,
    "EnableESPTracerRendering": False,
    "EnableESPNameText": False,
    "EnableESPWeaponText": False,
    "EnableESPHealthBarRendering": True,
    "EnableESPHealthText": False,
    "EnableESPDistanceText": False,
    # ESP: броня/патроны (текст и полосы) и иконка носителя C4.
    "EnableESPArmorText": False,
    "EnableESPArmorBarRendering": False,
    "EnableESPAmmoText": False,
    "EnableESPAmmoBarRendering": False,
    "EnableESPBombCarrier": False,
    "EnableESPScoped": False,
    "EnableESPBombGround": False,

    # Редактор положения ESP (модальное окно из вкладки «ESP & Visuals»).
    "ESP_Layout": "",
    # Зазор между соседними элементами одной стороны, px (0..16).
    "ESP_LayoutGap": 6,
    # Расстояние от бокса (агента) до первого элемента стороны, px (0..32).
    "ESP_LayoutOffset": 6,
    # Масштаб текста и иконок элементов у бокса (0.7..1.6; 1.0 - прежний).
    "ESP_LayoutSize": 1.0,

    "EnableESPBombTimer": False,

    # Цвета: базовая окраска по отношению к локальному игроку
    "Enemy_color": "#FF6A5A",
    "Teammate_color": "#4DA2FF",
    # Per-element кастом (галочка "Свой цвет" + пикер во вкладке "Цвета")
    "EnableBoxCustomColor": False,
    "Box_color": "#FF6A5A",
    "EnableTracerCustomColor": False,
    "Tracer_color": "#FFD24D",
    "EnableHPBarCustomColor": False,
    "HPBar_color": "#FF6A5A",
    # Толщина трейсеров (слайдер в "Визуал и толщина").
    "ESP_TracerThickness": 1.5,
    # Компенсация отставания ESP вперёд по скорости (мс; слайдер там же). Аимка (пинг ~0): ~50
    # достаточно.
    "ESP_ExtrapolateMs": 15,

    # Верхний предел fps оверлея (вкладка «Прочее»). 0 = авто: частота
    # монитора + 1. Читается в main.py перед set_fps.
    "ESP_MaxFps": 0,

    # Панель диагностики оверлея (вкладка «Оверлей»): видимость, что показывать, позиция в % экрана
    # (как у таймера бомбы/наблюдателей), масштаб и длина графика.
    "OverlayDiagVisible": False,
    "OverlayDiagShowFps": True,
    "OverlayDiagShowTimings": True,
    "OverlayDiagShowGraph": True,
    "OverlayDiagPosX": 2,
    "OverlayDiagPosY": 33,
    "OverlayDiagScale": 100,
    "OverlayDiagGraphSec": 8,
    # Общие прозрачности накладываемых окон, % (100 = непрозрачно). Действуют на таймер бомбы,
    # активные функции, зрителей и диагностику.
    "OverlayBgOpacity": 92,
    "OverlayTextOpacity": 100,
    # Режим предпоказа оверлея: пока активно окно настроек, панели рисуются на демо-данных
    # (features/esp/core.py::render_preview).
    "EnableOverlayPreview": True,
    # Автофокус окна CS2 при старте матча (переход game phase в START_GAME,
    # см. features/game_state.py и main.py).
    "EnableAutoFocusCS": False,

    "FOV_color": "#FFFFFF",            # GUI-ONLY: цвет круга аим FOV (вкладка «Цвета» -> «Круг аим FOV»)

    # Точка-прицел при ноускопе (weapons, скрывающие встроенный прицел):
    # читает features/noscopedot.py.
    "EnableNoScopeDot": False,
    "NoScopeDot_color": "#FFFFFF",
    "NoScopeDot_radius": 5.0,          # радиус в px (1-12), слайдер во вкладке "Прицел"
    "NoScopeDot_opacity": 80,          # непрозрачность в % (10-100), слайдер во вкладке "Прицел"

    # Кастомный прицел (features/customcrosshair.py, вкладка "Прицел")
    "EnableCustomCrosshair": False,
    # Мультипозиционный ноускоп-прицел: "Выкл" | "Кастомный" | "Точка". Заменяет пару bool-галочек.
    "NoScopeCrosshairMode": "Выкл",
    "EnableNoScopeDotSeparate": False,  # производный: mode in ("Кастомный", "Точка")
    "Crosshair_Style": "Обычный",       # "Обычный" | "T-образный"
    "Crosshair_color": "#00FF00",
    "Crosshair_Opacity": 100,           # % (10-100)
    "Crosshair_Thickness": 2.0,         # px (1-10)
    "Crosshair_Length": 8.0,            # px (1-30)
    "Crosshair_Gap": 4.0,               # px (0-20)
    "Crosshair_Outline": True,

    "EnableBhop": False,
    "EnableBhopAutoStrafe": False,
    "BhopStrafeMaxAngle": 4.0,
    "BhopStrafeMinAngle": 1.0,         # GUI-ONLY: StrafeEngine не читает
    "BhopBezierIntensity": 0.5,
    "BhopStrafeSpeed": 1.0,
    "BhopMinAngleThreshold": 1.5,      # GUI-ONLY: StrafeEngine не читает
    "BhopMinAngleCorrection": 3.0,     # GUI-ONLY: StrafeEngine не читает
    "BhopRandomDelayMin": 2,           # GUI-ONLY: рандомизация живёт в gameinput
    "BhopRandomDelayMax": 8,           # GUI-ONLY: рандомизация живёт в gameinput
    # Humanize прыжка: нажатие жать не в тот же кадр, а с разбросом 0..N мс
    # после приземления (features/bhop.py, JumpTiming.update).
    "BhopPressSpreadMs": 2.0,

    "EnableShowSpectators": True,
    # Панель активного голосования (features/votes.py): агрегированные счётчики по вариантам, в т.ч.
    # для голосования чужой команды. Кто именно голосовал - сервер не транслирует клиенту.
    "EnableVotePanel": True,
    "VotePosX": 98,
    "VotePosY": 70,
    "EnableNoSmoke": False,

    # Радар (features/radar.py). Позиции - в % от краёв монитора (0 = левый верх, 100 = правый низ).
    "EnableRadar": True,
    "RadarSyncCS2": True,
    "RadarMode": "fullmap",
    "RadarPosX": 85,
    "RadarPosY": 15,
    "RadarSize": 240,
    # Поворот карты за игроком: по умолчанию ВЫКЛ - иначе при повороте камеры "едет" вся карта и все
    # точки (жалоба пользователя).
    "RadarRotate": False,
    # Центрировать радар на игроке: True - обзорный вид вокруг игрока (как
    # сейчас), False - вся карта целиком (игрок и точки на ней).
    "RadarCenterOnPlayer": True,
    # Калибровка ориентации радара относительно игры: отразить карту по X/Y
    # (нужно, если радар "зеркалит" относительно радара CS2).
    "RadarFlipX": False,
    "RadarFlipY": False,
    "RadarRotateSync": True,
    "RadarZoom": 1.0,
    "RadarBgOpacity": 92,             # %: прозрачность фона радара
    # Тиммейты на радаре: по умолчанию белые (их видно сразу). True - красить их индивидуальным цветом
    # из игры (палитра 5 цветов, m_iCompTeammateColor), как на миникарте CS2.
    "RadarColorTeammates": False,

    # Помощник гранат (features/grenade_helper.py): физика отскоков и детонации по типу гранаты; три
    # режима показа - будущий бросок в руках, свои брошенные, чужие на сервере.
    "EnableGrenadeHelper": False,
    "GrenadeHelperShowPreview": True,
    "GrenadeHelperShowOwn": True,
    "GrenadeHelperShowOthers": True,
    "GrenadeHelperShowBounces": True,
    "GrenadeHelperShowLanding": True,
    "GrenadeHelper_color": "#9D5CFF",         # цвет траектории своих (предпросмотр)
    "GrenadeHelperMarkerColor": "#FFD166",    # цвет меток отскоков своих
    "GrenadeHelperGrenadeColor": "#FFD166",   # цвет иконки своей гранаты (падение)
    "GrenadeHelperOtherColor": "#FF5C5C",     # цвет траектории чужих
    "GrenadeHelperOtherMarkerColor": "#FF9C9C",  # цвет меток отскоков чужих
    "GrenadeHelperOtherGrenadeColor": "#FF9C9C",  # цвет иконки чужой гранаты (падение)
    "GrenadeHelperThickness": 2.0,

    "EnableNoScopeOverlay": False,
    # служебный флаг fovchanger, не настройка 1-й уровень зума снайперки при снятой чёрноте…
    "NoScopeActive": False,
    # (FovChangeSize или дефолт игры) и без круга-границы. Работает только
    # вместе со снятием чёрноты; 2-й зум - штатно (узкий FOV + круг).
    "NoScopeWideFirstZoom": False,
    "NoScopeWideZoom": False,          # служебный флаг fovchanger, не настройка
    "EnableNoScopeCustomColor": False, # свой цвет креста+круга скопа (вкл -> чёрный)
    "NoScope_color": "#000000",        # общий цвет креста и круга-границы скопа
    "NoScopeThickness": 1.0,  # общая толщина линий креста и круга (1.0-5.0).

    "ESP_HealthSyncSkeleton": True,
    "ESP_HealthSyncBar": True,
    "ESP_ArmorSyncBar": True,          # полоса брони: градиент по броне
    "ESP_AmmoSyncBar": True,           # полоса патронов: градиент по боезапасу
    "ESP_SkeletonThicknessScale": 1.0,
    "ESP_BoxThicknessScale": 1.0,
    "ESP_HealthBarThicknessScale": 1.0,

    "ESP_VisibleCheckBox": False,
    # Цвет костей скелета, закрытых геометрией (частичный окрас). Пикер -
    # во вкладке "Цвета"; работает при включённой проверке видимости.
    "ESP_InvisibleBoneColor": "#6E7681",

    # Хоткеи чита (VK-коды, 0 = не назначен); окно скрыто из панели задач,
    # поэтому открыть его можно только хоткеем.
    "Hotkey_OpenMenu": 45,     # VK_INSERT
    "Hotkey_CloseCheat": 35,   # VK_END

    # Панель "Активные функции" (вкладка GUI, оверлей features/active_list.py)
    "EnableActiveList": True,         # мастер-галочка: панель работает/выключена
    "ToggleKey_EnableActiveList": 0,  # мастер-ключ показа/скрытия (0 = выкл)
    "ActiveListPosX": 70,         # позиция окна X, % ширины экрана
    "ActiveListPosY": 4,          # позиция окна Y, % высоты экрана
    "ActiveListVisible": False,   # видимость окна (переключает мастер-ключ)
    "ListShow_EnableESP": True,
    "ListShow_TriggerbotMode": True,
    "ListShow_EnableAimbot": True,
    "ListShow_EnableRecoilControl": True,
    "ListShow_EnableBhop": True,
    "ListShow_EnableAntiFlashbang": True,
    "ListShow_EnableAutoAccept": True,
    "ListShow_EnableFovChanger": True,
    "ListShow_EnableNoSmoke": True,
    "ListShow_EnableNoScopeOverlay": True,
    "ListShow_NoScopeCrosshairMode": True,
    "ListShow_EnableESPBombTimer": True,
    "ListShow_EnableShowSpectators": True,
    "ListShow_EnableVotePanel": True,
    "ListShow_EnableGlow": True,
    "ListShow_EnableGlowWeapons": True,
    "ListShow_EnableRadar": True,
    "ListShow_EnableGrenadeHelper": True,

    # Позиции панелей оверлея (вкладка GUI «Прочее»), семантика как у ActiveListPosX/Y: X в % от
    # свободного места по ширине, Y - ВЕРХНИЙ край панели в % высоты экрана (0 = верх, 100 =…
    "BombTimerPosX": 2,  # было x=28 при 1920 (карточка 236).
    "BombTimerPosY": 33,  # было y=(H-card_h)/3.
    "SpectatorPosX": 98,  # было x=W-block_w-24 (правый край).
    "SpectatorPosY": 50,  # было по центру по вертикали.

    # Пассивное отображение панелей оверлея: True - панель висит на экране постоянно (даже без
    # события/данных), False - только по событию.
    "BombTimerAlways": True,      # False: карточка скрыта, пока нет закладки/дефьюза
    "SpectatorAlways": False,     # True: панель видна и при пустом списке
    "VoteAlways": False,          # True: панель видна и без активного голосования
    "ActiveListAlways": True,     # False: панель активных функций скрыта, пока ничего не активно
}

# Мост "аимбот контролирует отдачу" - читается rcs.py на каждом такте. НЕ УДАЛЯТЬ, пока живёт
# текущий aimbot.py (он этот глобал ставит).
RCS_CTRL_BY_AIMBOT = False
