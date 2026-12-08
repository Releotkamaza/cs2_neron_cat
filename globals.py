import os
import sys


# --- Runtime-логи: ТОЛЬКО вне дерева проекта ------------------------------
# Главный выключатель файловых логов - FILE_LOGS ниже. При False не
# создаётся ни один .log, и NERON_LOG_DIR игнорируется.
LOG_DIR = None

# Файловые логи. False - ни один .log не создаётся: log_path() всегда
# возвращает None, а локальные "запасные" пути рядом с проектом
# (esp_lag, trig_vis, aim_dbg, fov_reload) проверяют этот же флаг.
# Консольный вывод (print/logutil) не затрагивается. Чтобы снова включить
# диагностику: FILE_LOGS = True и (по желанию) NERON_LOG_DIR - каталог
# логов вне дерева проекта.
FILE_LOGS = False


def _resolve_log_dir():
    """Каталог runtime-логов (вне дерева проекта).

    Работает только при FILE_LOGS = True и заданной NERON_LOG_DIR
    (каталог должен существовать). Иначе логов нет вообще: ничего не
    создаётся, ничего не пишется.
    """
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


# Оригинальные потоки вывода (до перенаправления). Нужны для приветственной
# надписи: её пользователь должен видеть В КОНСОЛИ, а всё остальное -
# только в runtime-лог (или никуда, если логов нет).
ORIG_STDOUT = sys.stdout
ORIG_STDERR = sys.stderr


def print_console(text):
    """Вывести текст прямо в исходную консоль (мимо перенаправления).

    Консоль может быть в cp1251 - тогда пишем как есть (кириллица
    проходит), а при UnicodeEncodeError (эмодзи и т.п.) заменяем
    несовместимые символы на '?', чтобы надпись выводилась всегда."""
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
    """Вывод программы - ТОЛЬКО в runtime-лог (вне дерева проекта).

    Требование релиза: в консоли видно только приветственную надпись и
    ссылку (печатаются напрямую в ORIG_STDOUT), весь остальной вывод -
    в лог. Если каталога логов нет (релизная копия) - вывод уходит в
    devnull: логов не создаётся, но print() не роняет процесс.

    Вызывается в globals, т.к. модуль импортируется ВСЕМИ процессами
    (включая multiprocessing-воркеры) - иначе воркер падал бы на первом
    print()."""
    try:
        _p = log_path("neron_cat.log")
        if _p:
            _f = open(_p, "a", encoding="utf-8", buffering=1)
        else:
            _f = open(os.devnull, "w", encoding="utf-8")
        if sys.stdout is None or sys.stderr is None:
            if sys.stdout is None:
                sys.stdout = _f
            if sys.stderr is None:
                sys.stderr = _f
        else:
            # Консоль есть (запуск без сокрытия) - весь print() уводим в лог,
            # в консоли остаётся только надпись (через print_console).
            sys.stdout = _f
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

# ==================== Дефолтные настройки ====================
# Иерархия цветов рендера (features/esp/core.py):
#   Box:     EnableBoxCustomColor -> Box_color; иначе team (visible-white);
#   Tracer:  EnableTracerCustomColor -> Tracer_color; иначе team;
#   HP Bar:  ESP_HealthSyncBar -> по HP; иначе EnableHPBarCustomColor ->
#            HPBar_color; иначе team;
#   Skeleton: ESP_HealthSyncSkeleton -> по HP; иначе team.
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

    # Хуманизация аима (всегда активна; скорость - AimbotSmoothing).
    # Автострельбы в аиме НЕТ: стрельба вынесена в отдельную вкладку
    # Triggerbot, ключи AimbotAutoFire* удалены.
    "AimbotOvershootChance": 0.15,
    "AimbotTremor": 0.06,
    "AimbotWind": 0.35,

    "EnableRecoilControl": False,
    "RecoilControlSmoothing": 1.0,
    "RecoilSensitivity": 1.0,

    # Triggerbot: мультипозиционный режим. Сам TriggerbotMode воркер не
    # читает - он работает по производным bool-ключам, которые пишут GUI
    # и main/config_manager: EnableTriggerbot, TriggerbotWallbang,
    # TriggerbotMixed.
    #   "Выкл"         - триггер выключен;
    #   "SadraKhorami" - классика: цель = сущность под перекрестьем
    #                    (m_iIDEntIndex);
    #   "Releotkamaza" - автоволл: скан врагов по углам + луч в голову;
    #   "Mixed"        - оба пути сразу: классика в приоритете, скан по
    #                    углам берётся, если классика цели не дала
    #                    (2026-10-19).
    "TriggerbotMode": "SadraKhorami",
    "EnableTriggerbot": True,
    "TriggerbotSpeedThreshold": 5.0,
    "TriggerbotRequireGround": True,
    "TriggerbotWallbang": False,
    "TriggerbotMixed": False,
    # Тиммейт-проверки триггера - ДВЕ независимые галочки (2026-10-19):
    #   EnableTriggerbotTeamCheck          - "не стрелять по тиммейтам":
    #         отсев цели и кандидатов автоволл-скана по команде;
    #   EnableTriggerbotCrosshairTeamCheck - "не стрелять, если в прицеле
    #         тиммейт": когда цель выбрана сканом по углам, сверить
    #         m_iIDEntIndex (в классике цель и так из-под перекрестья).
    #         Имеет смысл только при включённой первой галочке - в GUI
    #         гаснет и сбрасывается вместе с ней.
    "EnableTriggerbotTeamCheck": True,
    "EnableTriggerbotCrosshairTeamCheck": True,
    # Проверка видимости для триггербота (учитывает дым).
    # По умолчанию выкл — чтобы не ломать стрельбу до первой настройки.
    "EnableTriggerbotVisibilityCheck": False,

    # Triggerbot: задержка (реакция) перед выстрелом. Читает
    # features/triggerbot.py -> resolve_trigger_delay() (в том же файле).
    # TriggerbotDelayMode:
    #   "static"   - фиксированная TriggerbotDelayStatic, мс (ползунок 0..500);
    #   "range"    - случайная в [TriggerbotDelayMin, TriggerbotDelayMax], мс;
    #   "distance" - по таблице TriggerbotDelayTable: строка
    #                [дист_от, дист_до, задержка_от_мс, задержка_до_мс];
    #                задержка выбирается случайно внутри строки. Дефолт
    #                повторяет прежнюю жёсткую кривую gameinput
    #                (TRIGGER_DELAY_STEPS), поведение триггера не меняется.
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

    # Glow (обводка персонажей, так называемый glow)
    "EnableGlow": False,
    "ToggleKey_EnableGlow": 0,
    "GlowMode": "Team",  # "Team" | "Health" | "Custom" | "Player"
    "GlowShowEnemies": True,
    "GlowShowAllies": True,
    "GlowEnemyColor": "#FF5555",
    "GlowAllyColor": "#55AAFF",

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
    # Толщина трейсеров (слайдер в "Визуал и толщина")
    "ESP_TracerThickness": 1.5,
    # Компенсация отставания ESP вперёд по скорости (мс; слайдер там же).
    # Аимка (пинг ~0): ~50 достаточно. Отстаёт бокс в матче - поднять до
    # 100-150; "перелетает" впереди модели - снизить до 0-30.
    "ESP_ExtrapolateMs": 15,

    # Верхний предел fps оверлея (вкладка «Прочее»). 0 = авто: частота
    # монитора + 1. Читается в main.py перед set_fps.
    "ESP_MaxFps": 0,

    # Панель диагностики оверлея (вкладка «Оверлей»): видимость, что
    # показывать, позиция в % экрана (как у таймера бомбы/наблюдателей),
    # масштаб и длина графика. Читается в features/esp/core.py.
    "OverlayDiagVisible": False,
    "OverlayDiagShowFps": True,
    "OverlayDiagShowTimings": True,
    "OverlayDiagShowGraph": True,
    "OverlayDiagPosX": 2,
    "OverlayDiagPosY": 33,
    "OverlayDiagScale": 100,
    "OverlayDiagGraphSec": 8,
    # Прозрачность панели и текста, % (100 = непрозрачно).
    "OverlayDiagBgOpacity": 55,
    "OverlayDiagTextOpacity": 100,

    "FOV_color": "#FFFFFF",            # GUI-ONLY: цвет круга аим FOV (вкладка «Цвета» -> «Круг аим FOV»)

    # Точка-прицел при ноускопе (weapons, скрывающие встроенный прицел):
    # читает features/noscopedot.py.
    "EnableNoScopeDot": False,
    "NoScopeDot_color": "#FFFFFF",
    "NoScopeDot_radius": 5.0,          # радиус в px (1-12), слайдер во вкладке "Прицел"
    "NoScopeDot_opacity": 80,          # непрозрачность в % (10-100), слайдер во вкладке "Прицел"

    # Кастомный прицел (features/customcrosshair.py, вкладка "Прицел")
    "EnableCustomCrosshair": False,
    # Мультипозиционный ноускоп-прицел: "Выкл" | "Кастомный" | "Точка".
    # Заменяет пару bool-галочек. EnableNoScopeDot/EnableNoScopeDotSeparate
    # остаются производными (синхронизирует GUI) ради старых конфигов.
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
    "EnableNoSmoke": False,

    # Радар (features/radar.py). Позиции - в % от краёв монитора
    # (0 = левый верх, 100 = правый низ). Дефолт 85/15 - справа сверху:
    # радар не пересекается с active_list (ActiveListPosX=2) и списком
    # наблюдателей. GUI-ползунки используют те же значения.
    "EnableRadar": True,
    "RadarSyncCS2": True,
    "RadarMode": "fullmap",
    "RadarPosX": 85,
    "RadarPosY": 15,
    "RadarSize": 240,
    # Поворот карты за игроком: по умолчанию ВЫКЛ - иначе при повороте
    # камеры "едет" вся карта и все точки (жалоба пользователя). В этом
    # режиме карта север-вверх, центр - на игроке, стрелки взглядов
    # показывают настоящее направление.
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
    # Тиммейты на радаре: по умолчанию белые (их видно сразу). True - красить
    # их индивидуальным цветом из игры (палитра 5 цветов, m_iCompTeammateColor),
    # как на миникарте CS2. Враги всегда красятся своим цветом из игры.
    "RadarColorTeammates": False,

    "EnableNoScopeOverlay": False,
    "NoScopeActive": False,            # служебный флаг fovchanger, не настройка
    "EnableNoScopeCustomColor": False, # свой цвет креста+круга скопа (вкл -> чёрный)
    "NoScope_color": "#000000",        # общий цвет креста и круга-границы скопа
    "NoScopeThickness": 1.0,           # общая толщина линий креста и круга (1.0-5.0)

    "ESP_HealthSyncSkeleton": True,
    "ESP_HealthSyncBar": True,
    "ESP_SkeletonThicknessScale": 1.0,
    "ESP_BoxThicknessScale": 1.0,
    "ESP_HealthBarThicknessScale": 1.0,

    "ESP_VisibleCheckBox": False,
    # Цвет костей скелета, закрытых геометрией (частичный окрас). Пикер -
    # во вкладке "Цвета"; работает при включённой проверке видимости.
    "ESP_InvisibleBoneColor": "#6E7681",

    # Хоткеи чита (VK-коды, 0 = не назначен):
    #   Hotkey_OpenMenu    - открыть/показать окно настроек ("NERON").
    #                        Окно скрыто из панели задач (WS_EX_TOOLWINDOW),
    #                        поэтому открыть его можно только хоткеем.
    #   Hotkey_CloseCheat  - закрыть чита (восстановление FOV/вспышки/glow,
    #                        сохранение конфига, выход из всех процессов).
    # По умолчанию - как раньше жёстко в коде: Insert и End.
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

    # Позиции панелей оверлея (вкладка GUI «Прочее»), та же семантика, что у
    # ActiveListPosX/Y: X/Y в % — окно ЦЕЛИКОМ (0 = левый/верхний край,
    # 100 = правый/нижний). Дефолты повторяют прежние жёсткие позиции.
    "BombTimerPosX": 2,           # было x=28 при 1920 (карточка 236)
    "BombTimerPosY": 33,          # было y=(H-card_h)/3
    "SpectatorPosX": 98,          # было x=W-block_w-24 (правый край)
    "SpectatorPosY": 50,          # было по центру по вертикали
}

# Мост "аимбот контролирует отдачу" - читается rcs.py на каждом такте.
# НЕ УДАЛЯТЬ, пока живёт текущий aimbot.py (он этот глобал ставит).
# Уйдёт вместе с перезаписью аимбота.
RCS_CTRL_BY_AIMBOT = False
