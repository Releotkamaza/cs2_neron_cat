import sys


import globals
import random
from functions import memfuncs
from functions import logutil
from functions import toggle_registry
from functions import config_manager
from features import aimbot
from features import rcs
from features import esp
from features import bombtimer
from features import fovchanger
from features import antiflash
from features import autoaccept
from features import triggerbot
from features import bhop
from features import spectator
from features import nosmoke
from features import glow
from features import bvh
from GUI import gui_mainloop
from GUI import gui_util
from types import SimpleNamespace
import multiprocessing
import atexit
import time
import win32api
import keyboard, os, json
import gc
from functions.process_watcher import ProcessConnector
from functions import sys_hotkeys as _sys_hotkeys_mod
from functions import proc_guard

# Окно консоли (при запуске без сокрытия) убираем ИЗ ПАНЕЛИ ЗАДАЧ,
# но оставляем видимым: в консоли должен быть только приветственный
# баннер и ссылка, весь остальной вывод - в runtime-лог (globals).
try:
    from functions import taskbar as _taskbar_mod
    _taskbar_mod.hide_console_from_taskbar()
except Exception:
    pass

# Хоткеи чита ("открыть окно"/"закрыть чита") НЕ висят здесь намертво:
# они настраиваются в GUI (Hotkey_OpenMenu / Hotkey_CloseCheat) и
# опрашиваются в главном цикле - см. _sys_hotkeys().
# Streamproof (скриншот-защита) оставлен на Home, как и раньше, но
# регистрируется в блоке __main__: этот модуль реимпортируется процессом GUI
# (multiprocessing spawn), и хоткей на уровне модуля сработал бы дважды -
# одно нажатие Home давало бы два переключения, то есть ноль.


class ManagedConfig:
    def __init__(self, managed_dict, save_function):
        self._dict = managed_dict
        self._save_function = save_function

    def update(self, *args, **kwargs):
        self._dict.update(*args, **kwargs)
        self._save_function(self._dict)

    def __setitem__(self, key, value):
        self._dict[key] = value
        self._save_function(self._dict)

    def __getitem__(self, key): return self._dict[key]

    def __delitem__(self, key):
        del self._dict[key]
        self._save_function(self._dict)

    def __contains__(self, key): return key in self._dict

    def get(self, key, default=None): return self._dict.get(key, default)

    def items(self): return self._dict.items()

    def keys(self): return self._dict.keys()

    def values(self): return self._dict.values()

    def __repr__(self): return repr(self._dict)

    def _flush(self):
        """Дописать отложенное сохранение (SaveConfig держит паузу 0.5 с).

        Нужно процессу GUI: у него своя копия _save_pending (multiprocessing
        spawn реимпортирует main), и главный цикл родителя её не сбрасывает -
        последняя правка, сделанная в окне меньше 0.5 с назад, терялась при
        выходе. Ищем FlushPendingSave в модуле save-функции (в GUI это
        __main__ = реимпортированный main)."""
        try:
            fn = getattr(self._save_function, "__module__", None)
            mod = sys.modules.get(fn) if fn else None
            flush = getattr(mod, "FlushPendingSave", None)
            if flush is not None:
                flush()
        except Exception:
            pass


# ---------- Сохранение конфига с дебаунсом ----------
# Было: json.dump на КАЖДОЕ изменение галочки/слайдера - перетаскивание
# слайдера давало сотни записей файла в секунду через IPC.
_SAVE_MIN_INTERVAL = 0.5
_last_save_ts = 0.0
_save_pending = None


def _do_save(options):
    """Атомарно записать настройки.

    Раньше было `open(SAVE_FILE, 'w')` + json.dump: если процесс убивали
    (или вылетал) в момент записи - файл оставался ОБРЕЗАННЫМ, и при
    следующем старте LoadConfig читал его как пустой dict -> все настройки
    слетали на дефолты. Теперь: пишем во временный файл, откладываем
    flush+fsync, переименовываем через os.replace (атомарно). Никаких
    .bak: os.replace не оставляет полузаписанного файла, копия не нужна.

    Кодировка - ВСЕГДА utf-8 (и при чтении, и при записи): в файле есть
    не-ASCII значения ("Точка" и т.п.), и чтение без кодировки на Windows
    брало cp1251 -> в значения попадал МУСОР, который потом записывался
    обратно. Именно так настройки и слетели."""
    # Имя tmp своё у каждого процесса: settings.json пишут и главный процесс,
    # и GUI (он получает ManagedConfig с этой же save-функцией). С общим
    # именем один процесс переименовывал файл, который другой ещё дописывал.
    tmp = globals.SAVE_FILE + ".%d.tmp" % os.getpid()
    try:
        with open(tmp, 'w', encoding='utf-8') as fp:
            json.dump(dict(options), fp, indent=4, ensure_ascii=False)
            fp.flush()
            try:
                os.fsync(fp.fileno())
            except Exception:
                pass
        # предыдущая версия больше не копируется в .bak: запись атомарная
        os.replace(tmp, globals.SAVE_FILE)
    except Exception as e:
        logutil.debug("[main] save settings failed: %r" % (e,))
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass


def SaveConfig(options):
    """Не чаще раза в _SAVE_MIN_INTERVAL; промежуточное значение ждёт
    в _save_pending и сбрасывается главным циклом / _clean_exit."""
    global _last_save_ts, _save_pending
    now = time.time()
    if now - _last_save_ts >= _SAVE_MIN_INTERVAL:
        _do_save(options)
        _last_save_ts = now
        _save_pending = None
    else:
        _save_pending = dict(options)


def FlushPendingSave():
    global _save_pending, _last_save_ts
    if _save_pending is not None:
        _do_save(_save_pending)
        _save_pending = None
        _last_save_ts = time.time()


def _read_settings_file(path):
    """Прочитать settings.json (utf-8; при ошибке - cp1251/latin-1).

    Файл может остаться в кодировке от старой версии - тогда читаем
    латиницей, иначе значения с не-ASCII (например "Точка") превратятся
    в мусор, который потом запишется обратно и настройки "слетят"."""
    for enc in ("utf-8", "cp1251", "latin-1"):
        try:
            with open(path, "r", encoding=enc) as fp:
                data = json.load(fp)
            return data
        except UnicodeDecodeError:
            continue
        except Exception:
            return None
    return None


def LoadConfig():
    if not os.path.exists(globals.SAVE_FILE):
        try:
            with open(globals.SAVE_FILE, "w", encoding="utf-8") as fp:
                json.dump(globals.CHEAT_SETTINGS, fp, indent=4, ensure_ascii=False)
        except Exception:
            pass
    else:
        loaded = _read_settings_file(globals.SAVE_FILE)
        if not isinstance(loaded, dict):
            # Файл бит/пуст - молча работаем на дефолтах (резервных копий
            # больше не держим: запись атомарная, полуфайлов не бывает).
            loaded = {}
        # Мерж с дефолтами: сохранённое поверх, недостающие ключи добираются.
        # settings.json от старой версии больше не даёт KeyError в воркерах.
        merged = dict(globals.CHEAT_SETTINGS)
        merged.update(loaded)
        # Однократная миграция: клавиша старого ESP-тогла переезжает
        # в общий движок. Новые бинды её перезаписывают, ключ-источник мёртв.
        if not merged.get("ToggleKey_EnableESP", 0) and merged.get("ESPMasterKey", 0):
            merged["ToggleKey_EnableESP"] = merged["ESPMasterKey"]
        # Миграция мультипозиционных тумблеров (v7): старые bool-галочки ->
        # строковый режим. Присутствие ключа проверяем в loaded, а не в
        # merged (иначе дефолт из CHEAT_SETTINGS маскирует старый конфиг).
        if "NoScopeCrosshairMode" not in loaded:
            if loaded.get("EnableNoScopeDot"):
                merged["NoScopeCrosshairMode"] = "Точка"
            elif loaded.get("EnableNoScopeDotSeparate"):
                merged["NoScopeCrosshairMode"] = "Кастомный"
        if "TriggerbotMode" not in loaded:
            if loaded.get("EnableTriggerbot", globals.CHEAT_SETTINGS.get("EnableTriggerbot", True)):
                merged["TriggerbotMode"] = ("Releotkamaza" if loaded.get("TriggerbotWallbang")
                                            else "SadraKhorami")
            else:
                merged["TriggerbotMode"] = "Выкл"
        # Хоткей-клавиши тогглов переносятся на новые ключи режимов.
        if not merged.get("ToggleKey_TriggerbotMode") and merged.get("ToggleKey_EnableTriggerbot"):
            merged["ToggleKey_TriggerbotMode"] = merged["ToggleKey_EnableTriggerbot"]
        if not merged.get("ToggleKey_NoScopeCrosshairMode") and merged.get("ToggleKey_EnableNoScopeDot"):
            merged["ToggleKey_NoScopeCrosshairMode"] = merged["ToggleKey_EnableNoScopeDot"]
        # v8.4.3: мастер-ключ панели "Активные функции" переименован
        # (ActiveListKey -> ToggleKey_EnableActiveList, бинд в hover-попапе).
        if not merged.get("ToggleKey_EnableActiveList") and merged.get("ActiveListKey"):
            merged["ToggleKey_EnableActiveList"] = merged["ActiveListKey"]
        # Производные bool-ключи: держим согласованными с режимами.
        _nsm = merged.get("NoScopeCrosshairMode", "Выкл")
        merged["EnableNoScopeDot"] = (_nsm == "Точка")
        merged["EnableNoScopeDotSeparate"] = _nsm in ("Кастомный", "Точка")
        _tbm = merged.get("TriggerbotMode", "SadraKhorami")
        merged["EnableTriggerbot"] = _tbm != "Выкл"
        merged["TriggerbotWallbang"] = _tbm == "Releotkamaza"
        merged["TriggerbotMixed"] = _tbm == "Mixed"
        # AimPosition: в старых конфигах мог лежать int-слот (0..3 =
        # Head/Neck/Torso/Leg, см. aimbot._AIM_LEGACY_INT_TO_NAME). GUI
        # работает со строковыми id; иначе показывал бы "Голова", а аим
        # целился бы в другую точку.
        _ap = merged.get("AimPosition", "Head")
        if isinstance(_ap, int) and not isinstance(_ap, bool):
            merged["AimPosition"] = (
                ("Head", "Neck", "Torso", "Leg")[_ap]
                if 0 <= _ap < 4 else "Head")
        globals.CHEAT_SETTINGS = merged


def _warn_if_not_admin():
    """Предупредить, если чит запущен без прав администратора.

    Проверка нужна потому, что при elevated Steam/CS2 OpenProcess и запись
    в память падают с AccessDenied - без админа не работают ESP/glow/FOV,
    dumper не снимает output/. Ошибку мы глотаем (её не видно), поэтому
    хотя бы на старте честно скажем, в чём может быть дело.
    """
    try:
        import ctypes
        if ctypes.windll.shell32.IsUserAnAdmin():
            return True
    except Exception:
        # Проверка не удалась - считаем права нормальными (fail-open).
        return True
    try:
        globals.print_console(
            "[neron_cat] запуск БЕЗ прав администратора. Если Steam/CS2 "
            "запущены от администратора, чтение памяти и запись работать "
            "не будут - запусти чит тоже от администратора."
        )
    except Exception:
        pass
    try:
        logutil.error("[main] not running as administrator")
    except Exception:
        pass
    return False


if __name__ == "__main__":
    kaomojis = [
        "(=^･ω･^=)",
        "(=^･^=)",
        "≽^•⩊•^≼",
        "(=^-ω-^=)",
        "(=˃ᆺ˂=)",
        "^._.^",
        "^>⩊<^",
        "(=^･ｪ･^=)",
        "≽^• ˕ •^≼",
        "ᓚ₍ ^. ̫ .^₎"
    ]

    # Приветствие печатаем ПРЯМО в исходную консоль (в обход перенаправления
    # stdout в runtime-лог): в консоли должно быть только это и ссылка.
    globals.print_console(
          "       ::::    ::: :::::::::: :::::::::   ::::::::  ::::    :::            ::::::::      ::: ::::::::::: \n "
          "     :+:+:   :+: :+:        :+:    :+: :+:    :+: :+:+:   :+:           :+:    :+:   :+: :+:   :+:      \n "
          "    :+:+:+  +:+ +:+        +:+    +:+ +:+    +:+ :+:+:+  +:+           +:+         +:+   +:+  +:+       \n "
          "   +#+ +:+ +#+ +#++:++#   +#++:++#:  +#+    +:+ +#+ +:+ +#+           +#+        +#++:++#++: +#+        \n "
          "  +#+  +#+#+# +#+        +#+    +#+ +#+    +:+ +#+  +#+#+#           +#+        +#+     +#+ +#+         \n "
          " #+#   #+#+# #+#        #+#    #+# #+#    #+# #+#   #+#+#           #+#    #+# #+#     #+# #+#          \n "
          "###    #### ########## ###    ###  ########  ###    #### ########## ########  ###     ### ###           \n "

          "\n  "
          "             - NERON v0.10.10\n  "
          "             - https://github.com/Releotkamaza/cs2_neron_cat\n  "
          f"             - {random.choice(kaomojis)}  ")

    _warn_if_not_admin()

    # SetPriorityClass(HIGH_PRIORITY_CLASS) убран: чит отъедал приоритет у CS2
    # и давал фреймтайм-спайки в игре. Если нужен - верни вызов.

    multiprocessing.freeze_support()

    # Streamproof по Home - только в главном процессе (см. комментарий выше).
    try:
        keyboard.add_hotkey("home",
                            callback=lambda: gui_util.streamproof_toggle())
    except Exception as _e:
        logutil.debug("[main] streamproof hotkey: %r" % (_e,))

    # Job Object kill-on-close - ДО Manager и воркеров: все spawn-дети
    # наследуют членство в job, и при смерти главного процесса (в т.ч.
    # os._exit из watchdog, TerminateProcess, нативное падение) ядро само
    # убивает всё дерево. Это лечит сирот pythonw, которые оставались
    # после End: os._exit не выполняет atexit, и _shutdown не успевал.
    try:
        _job_ok = proc_guard.install_kill_on_close_job()
        logutil.debug("[main] proc_guard job: ok=%s err=%s"
                      % (_job_ok, proc_guard.last_error()))
    except Exception:
        pass

    # Дефолты клавиш тогглов из реестра - ДО LoadConfig, чтобы merge
    # видел их и свежий settings.json содержал все ключи.
    for _k, _lbl in toggle_registry.TOGGLE_FEATURES:
        globals.CHEAT_SETTINGS.setdefault(toggle_registry.toggle_key_name(_k), 0)

    # Process & module
    connector = ProcessConnector("cs2.exe", modules=["client.dll"])
    ProcessObject = connector.ensure_process()
    ClientModuleAddress = connector.ensure_module("client.dll")

    def _restore_game_state():
        """Вернуть игре её значения: наш FOV -> 90, яркость вспышки -> 255.

        Вызывать ТОЛЬКО после остановки воркеров: fovchanger и antiflash
        крутятся в отдельных процессах и иначе снова перезапишут поля."""
        try:
            off = globals.GAME_OFFSETS.offset
            p = connector.ensure_process()
            c = connector.ensure_module("client.dll")
            if not (p and c):
                return
            lp = memfuncs.ProcMemHandler.ReadPointer(p, c + off.dwLocalPlayerPawn)
            if not lp:
                return
            # ПАВН ДОЛЖЕН БЫТЬ ЖИВЫМ: в момент выхода павн может быть уже
            # освобождён (смерть/смена карты) -> запись в освобождённую память
            # кучи игры = отложенный краш клиента (write-after-free).
            # Поэтому: сверяем lifeState/hp и только потом пишем.
            try:
                _life = memfuncs.ProcMemHandler.ReadInt(p, lp + off.m_lifeState)
                _hp = memfuncs.ProcMemHandler.ReadInt(p, lp + off.m_iHealth)
            except Exception:
                return
            _alive = (0 < _hp <= 100) and (_life == 256)
            if not _alive:
                # Павн мёртв/не наш - в него НЕ пишем. Восстановление FOV и
                # вспышки пропускаем: они относятся к живому игроку.
                pass
            else:
                try:
                    cam = memfuncs.ProcMemHandler.ReadPointer(p, lp + off.m_pCameraServices)
                    if cam:
                        memfuncs.ProcMemHandler.WriteInt(p, cam + off.m_iFOV, 90)
                except Exception:
                    pass
                try:
                    ctrl = memfuncs.ProcMemHandler.ReadPointer(p, c + off.dwLocalPlayerController)
                    if ctrl:
                        memfuncs.ProcMemHandler.WriteInt(p, ctrl + off.m_iDesiredFOV, 90)
                except Exception:
                    pass
                try:
                    memfuncs.ProcMemHandler.WriteFloat(p, lp + off.m_flFlashMaxAlpha, 255.0)
                except Exception:
                    pass
            # Glow: воркеры terminate()-ты выше, но их последние WPM
            # "glow ON" остались на каждом павне - оставляем игру чистой
            # (цель #3 "не должна частично оставаться" при выходе). Снимаем
            # ВСЕ поля свечения со ВСЕХ павнов одним обходом (трупы тоже).
            try:
                from features import glow as _glowmod
                _o_ent = int(getattr(off, "dwEntityList", 0) or 0)
                _o_lp = int(getattr(off, "dwLocalPlayerPawn", 0) or 0)
                _o_hpp = int(getattr(off, "m_hPlayerPawn", 0) or 0)
                if _o_ent and _o_lp and _o_hpp:
                    _glowmod.clear_all_glow_on_exit(
                        p, c, 0, _o_ent, _o_lp, _o_hpp,
                        o_life=int(getattr(off, "m_lifeState", 0) or 0),
                        o_scene=int(getattr(off, "m_pGameSceneNode", 0) or 0),
                        o_health=int(getattr(off, "m_iHealth", 0) or 0))
            except Exception:
                pass

        except Exception:
            pass

    def _shutdown():
        """Остановить воркеры, вернуть память игры, сохранить конфиг.

        Порядок важен: сначала гасим воркеры (иначе они снова запишут FOV/
        вспышку), затем восстанавливаем поля, затем сохраняем и гасим
        Manager. Без этой очистки os._exit оставлял процессы-сироты, а игра
        оставалась с нашим FOV и выключенной вспышкой."""
        try:
            mgr_proc = getattr(Manager, "_process", None)
        except Exception:
            mgr_proc = None
        try:
            _children = [p for p in multiprocessing.active_children()
                         if p is not mgr_proc]
        except Exception:
            _children = []
        for _p in _children:
            try:
                _p.terminate()
            except Exception:
                pass
        # Дождаться реальной смерти: terminate() асинхронен, а следующий шаг
        # (_restore_game_state) должен идти после последних записей воркеров.
        # Ждём СУММАРНО до 1 c (не по 0.4 на каждого - иначе 11 воркеров
        # растянули бы выход на 4+ c и сработал бы watchdog), затем kill().
        _deadline = time.time() + 1.0
        while time.time() < _deadline:
            if not any(_p.is_alive() for _p in _children):
                break
            time.sleep(0.05)
        for _p in _children:
            try:
                if _p.is_alive():
                    _p.kill()
                    _p.join(0.2)
            except Exception:
                pass
        # Дать terminate()-тым glow-воркерам дописать in-flight WPM
        # (до ~1 мс на запись), чтобы наш glow-clear ниже не был
        # перезаписан их последней "glow ON" записью (гонка на terminate).
        time.sleep(0.2)
        _restore_game_state()
        try:
            FlushPendingSave()
            # Просто пишем текущие настройки при закрытии (атомарно, без .bak).
            _do_save(dict(SharedOptions))
        except Exception:
            pass
        try:
            Manager.shutdown()
        except Exception:
            pass

    def _clean_exit():
        # Страховка: если _shutdown залипнет (Manager.shutdown, чтение игры,
        # fsync диска), процесс всё равно обязан умереть - иначе он остаётся
        # в фоне (pythonw без окна) и держит FOV/glow. Три секунды - с запасом
        # больше штатного времени (terminate воркеров до 1 c + glow-clear +
        # сохранение).
        try:
            import threading as _th

            def _force_exit():
                time.sleep(3.0)
                os._exit(0)

            _th.Thread(target=_force_exit, daemon=True,
                       name="exit-watchdog").start()
        except Exception:
            pass
        _shutdown()
        os._exit(0)

    # Выход по хоткею теперь настраиваемый (Hotkey_CloseCheat) и
    # обрабатывается в главном цикле - см. _sys_hotkeys().
    # Нормальный выход (закрытие окна оверлея, Ctrl+C, исключение) тоже
    # обязан вернуть FOV/вспышку и сохранить конфиг. os._exit эту регистрацию
    # не запускает, поэтому _clean_exit зовёт _shutdown() сам.
    atexit.register(_shutdown)

    # Config
    LoadConfig()
    # Лог источника оффсетов: какой сборке соответствует дамп и когда он
    # обновлён. Без этого после инцидента нельзя понять, какими оффсетами
    # шла сессия (output/ перезаписывается при каждом старте).
    try:
        from functions import buildcheck as _bc
        _info = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "output", "info.json")
        _mt = ""
        try:
            _mt = time.strftime("%Y-%m-%d %H:%M:%S",
                                time.localtime(os.path.getmtime(_info)))
        except Exception:
            pass
        _line = "[neron_cat] dump build=%s (info.json mtime %s) %s\n" % (
            _bc.dump_build_number(), _mt, _bc.describe())
        _lp = globals.log_path("offsets_info.log")
        if _lp:
            try:
                with open(_lp, "a", encoding="utf-8") as _f:
                    _f.write(_line)
            except Exception:
                pass
        print(_line.strip(), flush=True)
    except Exception:
        pass
    Manager = multiprocessing.Manager()
    SharedOptions_M = Manager.dict(globals.CHEAT_SETTINGS)
    # Панель «Активные функции»: включённая галочка = видимая панель при старте.
    # Колбэк галочки при старте не вызывается, поэтому застрявший
    # ActiveListVisible=False (спрятано мастер-хоткеем - у юзера это Ctrl,
    # а Ctrl в CS2 = присед!) выглядел как «список перестал работать».
    # Пишем в память (Manager.dict), settings.json не трогаем.
    try:
        if bool(SharedOptions_M.get("EnableActiveList", False)):
            SharedOptions_M["ActiveListVisible"] = True
    except Exception:
        pass
    SharedOptions = ManagedConfig(SharedOptions_M, save_function=SaveConfig)

    # Служебные флаги процессов (не конфиг, в settings.json не пишется):
    # "capture"  - GUI ставит на время захвата клавиши бинда, движки молчат;
    # "config_ts"- метка применения профиля (main при хоткее, GUI при кнопке),
    #              GUI перерисовывает ВСЕ виджеты при смене значения.
    SharedFlags = Manager.dict()

    # Профили конфигов: cfg/ + бинды переключения
    cfgmgr = config_manager.ConfigManager()
    cfg_engine = config_manager.ConfigHotkeyEngine(cfgmgr, SharedFlags)

    # Offsets: обычный объект вместо Manager.Namespace. Прокси давал IPC
    # round-trip на КАЖДОЕ чтение .offset.* - в bhop это ~8 IPC каждую
    # миллисекунду, в ESP - несколько за кадр. Объект пиклится в воркеры
    # один раз, дальше все чтения локальные. Оффсеты статичны после старта.
    SharedOffsets = SimpleNamespace(offset=globals.GAME_OFFSETS)

    SharedRuntime = Manager.Namespace()
    SharedRuntime.spectators = []
    # (строка SharedOptions["EnableShowSpectators"] = True убрана: она
    #  затирала сохранённую галочку при каждом запуске; дефолт и так True)

    # Общий движок тоггл-хоткеев: реестр и логика в functions/toggle_registry.py.
    # Поглотил пер-фичевые опросы ESP (был здесь, в лупе) и триггера (был
    # в воркере). Тоглы работают и при закрытой игре.
    hotkey_engine = toggle_registry.HotkeyEngine()

    GUI_proc = multiprocessing.Process(target=gui_mainloop.run_gui, args=(SharedOptions, SharedRuntime, SharedFlags,))
    # daemon=True: GUI - окно, а не самостоятельный сервис. Без этого
    # multiprocessing._exit_function при завершении главного потока
    # НАВСЕГДА join-ит живой GUI (он не daemon) - главный процесс висит
    # с окном настроек, воркеры уже убиты, FOV не восстановлен.
    GUI_proc.daemon = True
    GUI_proc.start()

    # Overlay
    # exitKey=0xFFFF: у pyMeow по умолчанию exitKey=0x23 (VK_END) - его
    # overlayLoop САМ закрывает окно по End, минуя наш SysHotkeyEngine.
    # Тогда главный цикл заканчивался, а _clean_exit не вызывался: воркеры
    # умирали как daemon, GUI оставался, FOV/glow не восстанавливались.
    # 0xFFFF ВНЕ диапазона raylib-клавиш -> IsKeyPressed всегда false;
    # End теперь обрабатывает чит (проверено: 0 закрывает окно сразу,
    # потому что raylib считает KEY_NULL=0 нажатой).
    esp.pme.overlay_init(title="ESP-Overlay", exitKey=0xFFFF)
    # Оверлей не должен висеть отдельным окном в панели задач/Alt+Tab.
    # WS_EX_TOOLWINDOW: окно работает как раньше, просто не отображается
    # в списке окон.
    try:
        from functions import taskbar
        # hard=True: окно GLFW создаётся видимым с WS_EX_APPWINDOW, Explorer
        # успевает нарисовать кнопку ESP-Overlay. Смена стиля + короткий
        # hide/show заставляют панель задач пересоздать кнопку без окна.
        taskbar.hide_from_taskbar("ESP-Overlay", hard=True)
    except Exception as e:
        # Импорт/вызов taskbar падал молча (был баг ctypes.c_void) - окно
        # оставалось в панели задач с иконкой питона. Теперь пишем в лог.
        try:
            _lp = globals.log_path("taskbar_state.log")
            if _lp:
                with open(_lp, "a", encoding="utf-8") as _f:
                    _f.write("t=%.1f taskbar import/call failed: %r\n"
                             % (time.time(), e))
        except Exception:
            pass
    fps = esp.pme.get_monitor_refresh_rate()
    _vsync_flag = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "esp_vsync.on")
    _use_vsync = os.path.exists(_vsync_flag)
    try:
        _maxfps = int(SharedOptions.get("ESP_MaxFps", 0) or 0)
    except Exception:
        _maxfps = 0
    try:
        if _use_vsync:
            target_fps = min(max(int(fps) * 2 + 30, 144), 360)
        elif _maxfps >= 60:
            # Пользовательский лимит из вкладки «Разное».
            target_fps = min(_maxfps, 480)
        else:
            # Без vsync: ограничение частотой монитора, чтобы оверлей не жёг
            # GPU и не отнимал кадры у игры.
            target_fps = max(120, int(fps) + 1)
    except Exception:
        target_fps = 240
    esp.pme.set_fps(target_fps)
    _fps_applied = target_fps

    # vsync оверлея: FLAG_VSYNC_HINT=0x40 (raylib -> glfwSwapInterval(1)).
    # Замеры на de_ancient: с vsync present ждёт 5-12 мс и оверлей падает до
    # 70-110 fps; без него - 1.1 мс и 208 fps. По умолчанию vsync НЕ ставим.
    # Файл esp_vsync.on рядом с main.py возвращает прежний режим.
    if _use_vsync:
        esp.pme.set_window_flag(0x40)

    # FOV changer
    FOV_proc = multiprocessing.Process(target=fovchanger.FovChangerThreadFunction, args=(SharedOptions, SharedOffsets,))
    FOV_proc.daemon = True
    FOV_proc.start()

    # Anti-Flash (separate worker)
    AntiFlash_proc = multiprocessing.Process(target=antiflash.AntiFlashThreadFunction, args=(SharedOptions, SharedOffsets,))
    AntiFlash_proc.daemon = True
    AntiFlash_proc.start()

    # Автопринятие матча (отдельный воркер)
    AutoAccept_proc = multiprocessing.Process(target=autoaccept.AutoAcceptThreadFunction, args=(SharedOptions, SharedOffsets,))
    AutoAccept_proc.daemon = True
    AutoAccept_proc.start()

    # Triggerbot (separate worker)
    Trigger_proc = multiprocessing.Process(target=triggerbot.TriggerbotThreadFunction, args=(SharedOptions, SharedOffsets, SharedRuntime,))
    Trigger_proc.daemon = True
    Trigger_proc.start()

    # Bhop
    Bhop_proc = multiprocessing.Process(target=bhop.BhopThreadFunction, args=(SharedOptions, SharedOffsets,))
    Bhop_proc.daemon = True
    Bhop_proc.start()

    # Bomb timer
    SharedBombState = Manager.Namespace()
    SharedBombState.bombPlanted = False
    SharedBombState.bombTimeLeft = -1.0
    SharedBombState.bombTimeTotal = 40.0
    SharedBombState.bombBeingDefused = False
    SharedBombState.bombDefuseImpossible = False
    SharedBombState.bombTimerText = ""
    Bomb_proc = multiprocessing.Process(target=bombtimer.BombTimerThread, args=(SharedBombState, SharedOffsets,))
    Bomb_proc.daemon = True
    Bomb_proc.start()

    # No Smoke (separate worker)
    NoSmoke_proc = multiprocessing.Process(
        target=nosmoke.NoSmokeThreadFunction,
        args=(SharedOptions, SharedOffsets, SharedRuntime,)
    )
    NoSmoke_proc.daemon = True
    NoSmoke_proc.start()
    logutil.debug("[main] nosmoke worker: started")

    # Glow: два писателя (lane 0 / lane 1). Каждый пишет павны со своим
    # паритетом по ИНДЕКСУ СЛОТА контроллера (i & 1), два независимых
    # темпа дробят "тёмное окно"
    # глобального сброса m_iGlowType=0 на два параллельных цикла -
    # остаточное мерцание стремится к нулю. При выключении фичи ОБА
    # процесса делают полный проход снятия со ВСЕХ павнов (в т.ч. трупов).
    Glow_proc_0 = multiprocessing.Process(
        target=glow.GlowThreadFunction,
        args=(SharedOptions, SharedOffsets, 0),
        name="glow-lane-0"
    )
    Glow_proc_0.daemon = True
    Glow_proc_0.start()
    Glow_proc_1 = multiprocessing.Process(
        target=glow.GlowThreadFunction,
        args=(SharedOptions, SharedOffsets, 1),
        name="glow-lane-1"
    )
    Glow_proc_1.daemon = True
    Glow_proc_1.start()
    logutil.debug("[main] glow workers: started (lane 0 + lane 1)")

    # Spectator monitor
    Spectator_proc = multiprocessing.Process(
        target=spectator.SpectatorThreadFunction,
        args=(SharedOptions, SharedOffsets, SharedRuntime,)
    )
    Spectator_proc.daemon = True
    Spectator_proc.start()
    logutil.debug("[main] spectator monitor: started")

    overlay_logged_once = False
    _gc_counter = 0
    _gc_last_time = time.time()
    _opts_ts = 0.0
    _esp_err_ts = 0.0
    _proc_fail_streak = 0
    _map_ts = 0.0
    _fov_restart_ts = 0.0
    _trig_restart_streak = 0
    _exit_check_ts = 0.0
    # Оверлей/GUI: убрать из панели задач + своя иконка (если .ico есть).
    # Окно оверлея создаётся асинхронно, поэтому повторяем попытку из цикла.
    _taskbar_ts = 0.0

    def _apply_taskbar_helpers():
        global _taskbar_ts
        now = time.time()
        if now - _taskbar_ts < 3.0:
            return
        _taskbar_ts = now
        try:
            from functions import taskbar
            # ensure: ждёт окно и проверяет, что иконка реально встала
            # (WM_SETICON мог не сработать - тогда повторяем на следующем
            # круге, а не молча оставляем окно с иконкой питона).
            # hard=False: окно уже скрыто жёстко при старте; повторный
            # hide/show каждые 3 с дал бы мигание оверлея.
            taskbar.ensure("ESP-Overlay", timeout=0.0)
        except Exception:
            pass

    # --- хоткеи чита: открыть/скрыть окно настроек / закрыть чита -------
    # Клавиши настраиваются в GUI (Hotkey_OpenMenu / Hotkey_CloseCheat),
    # опрашиваются по фронту нажатия. Пока GUI биндит клавишу - молчим,
    # иначе бинд сработал бы как нажатие.
    sys_hotkeys = _sys_hotkeys_mod.SysHotkeyEngine()

    def _sys_hotkeys(local_opts, Flags=None):
        try:
            for act in sys_hotkeys.poll(local_opts, Flags):
                if act == "open":
                    # Окно настроек скрыто из панели задач - открыть его
                    # можно только отсюда (из процесса GUI не дойти).
                    # Если окно уже открыто - прячем его (иначе его нечем
                    # будет убрать с экрана).
                    try:
                        gui_util.toggle_dpg()
                    except Exception:
                        pass
                elif act == "close":
                    _clean_exit()
                    return
        except Exception:
            pass

    local_opts = dict(SharedOptions.items())

    while esp.pme.overlay_loop():
        _gc_now = time.time()

        # gc: только молодое поколение и реже. Полная сборка (collect())
        # морозила рендер на 5-20 мс каждые 3 секунды - это были периодические
        # фризы оверлея. Пороговые сборки старших поколений python делает сам.
        _gc_counter += 1
        if _gc_counter >= 120 or (_gc_now - _gc_last_time) >= 5.0:
            gc.collect(0)
            _gc_counter = 0
            _gc_last_time = _gc_now

        # Сброс отложенного сохранения конфига
        if _save_pending is not None and (_gc_now - _last_save_ts) >= _SAVE_MIN_INTERVAL:
            FlushPendingSave()

        # Локальная копия настроек раз в 100 мс (была каждый кадр - IPC round-trip)
        if _gc_now - _opts_ts >= 0.1:
            local_opts = dict(SharedOptions.items())
            _opts_ts = _gc_now
            # Лимит fps оверлея из вкладки «Разное» - применяем на лету.
            if not _use_vsync:
                try:
                    _mf = int(local_opts.get("ESP_MaxFps", 0) or 0)
                except Exception:
                    _mf = 0
                _want = min(_mf, 480) if _mf >= 60 else max(120, int(fps) + 1)
                if _want != _fps_applied:
                    esp.pme.set_fps(_want)
                    _fps_applied = _want

        # Движки хоткеев: тогглы функций + переключение профилей конфигов.
        # До ensure_process: работают и при закрытой/перезапускаемой игре.
        # Хоткей-движок и конфиг-движок - ВНЕ try: падение в них убивало
        # главный процесс, а падение = atexit = восстановление состояния
        # игры (запись в память) в произвольный момент. Ловим здесь.
        _apply_taskbar_helpers()
        try:
            hotkey_engine.poll(local_opts, SharedOptions, SharedFlags)
        except Exception:
            pass
        try:
            _sys_hotkeys(local_opts, SharedFlags)
        except Exception:
            pass
        # Выход из GUI: кнопка «Выход» (exit_request_ts) или закрытие окна
        # настроек (gui_closed_ts, ставит сам GUI после destroy_context).
        # Без этой проверки закрытое окно оставляло главный процесс и все
        # воркеры висеть в фоне без единого видимого окна.
        # Раз в 0.25 c: SharedFlags - Manager-прокси, IPC на каждый кадр
        # (240 Гц) не нужен.
        if _gc_now - _exit_check_ts >= 0.25:
            _exit_check_ts = _gc_now
            try:
                _exit_req = float(SharedFlags.get("exit_request_ts", 0.0) or 0.0)
                _gui_gone = float(SharedFlags.get("gui_closed_ts", 0.0) or 0.0)
                if _exit_req > 0.0 or _gui_gone > 0.0:
                    _clean_exit()
            except Exception:
                pass
        try:
            cfg_engine.poll(local_opts, SharedOptions)
        except Exception:
            pass

        try:
            ProcessObject = connector.ensure_process()
            ClientModuleAddress = connector.ensure_module("client.dll")
            _proc_fail_streak = 0
        except Exception:
            _proc_fail_streak += 1
            connector.invalidate()
            # Одиночный сбой чтения процесса - не повод гасить кадр и спать
            # полсекунды: раньше один промах гасил оверлей (и ESP, и радар -
            # они рисуются одним кадром) ровно на 0.5 c, отсюда жалоба
            # "противники пропадают на полсекунды". Гасим только устойчивый
            # сбой (игра закрыта/перезапускается), а первый - переживаем.
            if _proc_fail_streak >= 2:
                # Игра закрыта/перезапускается -> рисовать нечем. Гасим
                # оверлей пустым кадром, иначе topmost-окно держит последний
                # кадр на экране (артефакт поверх чужих окон, v8.5).
                try:
                    esp.clear_overlay()
                except Exception:
                    pass
                time.sleep(0.5)
            else:
                time.sleep(0.01)
            continue

        if not overlay_logged_once:
            logutil.debug("[main] overlay loop entered; Spec List will be drawn from features/esp/static.py.")
            logutil.debug("[main] rendering Spec List on the game frame (inside ESP begin/end drawing)")
            overlay_logged_once = True

        try:
            if _gc_now - _map_ts >= 5.0:
                try:
                    # Аим использует ту же проверку видимости: его заявка не
                    # должна зависеть от ESP (иначе при выключенном ESP BVH не
                    # поднимается и проверка аима fail-open).
                    try:
                        from features.bvh.map_loader import LOADER as _LD
                        _LD.set_needed(
                            bool(local_opts.get("EnableAimbotVisibilityCheck", False)),
                            owner="aimbot")
                    except Exception:
                        pass
                    bvh.ensure_map_loaded()
                except Exception:
                    pass
                # Супервизор FOV-воркера: раньше процесс запускался один раз,
                # и падение в прологе (до цикла с try/except) навсегда
                # оставляло FOV/NoScope выключенными до перезапуска чита.
                try:
                    if not FOV_proc.is_alive() and (_gc_now - _fov_restart_ts) >= 3.0:
                        _fov_restart_ts = _gc_now
                        logutil.debug("[main] fov worker died - restarting")
                        FOV_proc = multiprocessing.Process(
                            target=fovchanger.FovChangerThreadFunction,
                            args=(SharedOptions, SharedOffsets,))
                        FOV_proc.daemon = True
                        FOV_proc.start()
                except Exception:
                    pass
                # Супервизор триггер-воркера: у него не было watchdog'а, и
                # падение в прологе (подключение к игре, оффсеты) навсегда
                # оставляло триггер мёртвым до перезапуска чита. Ограничиваем
                # число рестартов подряд: детерминированное падение иначе
                # крутило бы процесс каждые 5 с бесконечно.
                try:
                    if Trigger_proc.is_alive():
                        _trig_restart_streak = 0
                    elif _trig_restart_streak < 5:
                        logutil.debug("[main] trigger worker died - restarting")
                        try:
                            Trigger_proc.join(0.0)
                            Trigger_proc.close()
                        except Exception:
                            pass
                        Trigger_proc = multiprocessing.Process(
                            target=triggerbot.TriggerbotThreadFunction,
                            args=(SharedOptions, SharedOffsets, SharedRuntime,))
                        Trigger_proc.daemon = True
                        Trigger_proc.start()
                        _trig_restart_streak += 1
                        if _trig_restart_streak == 5:
                            msg = ("[main] trigger worker падает повторно - "
                                   "рестарт остановлен, смотри консоль/оффсеты")
                            print(msg, flush=True)
                            try:
                                globals.print_console(msg)
                            except Exception:
                                pass
                except Exception:
                    pass
                _map_ts = _gc_now
            esp.ESP_Update(ProcessObject, ClientModuleAddress, local_opts, SharedOffsets, SharedBombState, SharedRuntime)
            aimbot_key = int(local_opts.get("AimbotKey", 6) or 0)
            if local_opts.get("EnableAimbot", False) and aimbot_key > 0 and win32api.GetAsyncKeyState(aimbot_key) & 0x8000:
                aimbot.Aimbot_Update(ProcessObject, ClientModuleAddress, SharedOffsets, local_opts, SharedRuntime)
            rcs.RecoilControl_Update(ProcessObject, ClientModuleAddress, SharedOffsets, local_opts)
        except Exception as _e:
            # Не спамим в консоль на каждый кадр: устойчивая ошибка ESP иначе
            # забьёт вывод сотнями строк в секунду. Строка - не чаще 1 раза в
            # 2 с, полные детали - в debug (NERON_DEBUG=1).
            if _gc_now - _esp_err_ts >= 2.0:
                _esp_err_ts = _gc_now
                print("[MAIN] ESP/Aimbot error:", repr(_e), flush=True)
            logutil.debug(f"[MAIN] ESP/Aimbot error: {_e!r}")
            connector.invalidate()
            continue

    # Окно оверлея закрыто (крестик/Alt+F4/штатное закрытие GLFW):
    # выходим через _clean_exit, а не "просто return". Иначе atexit-порядок
    # multiprocessing.join-ит не-daemon детей (GUI) и процесс висит вечно,
    # а FOV/вспышка/glow остаются в игре. End сюда не доходит: exitKey=0
    # у pyMeow, End обрабатывает SysHotkeyEngine.
    _clean_exit()