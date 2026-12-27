import sys
import traceback


def _fatal_to_console(exc_type, exc, tb):
    """Фатальная ошибка запуска - ТОЛЬКО в консоль, без лишних файлов.

    Пишем и в ИСХОДНЫЙ stderr (sys.__stderr__), и в текущий: при pythonw
    консоли нет вообще (оба None) и писать некуда - это штатно для запуска
    через start_nw.bat. Для start_fw.bat traceback виден в окне консоли."""
    text = "".join(traceback.format_exception(exc_type, exc, tb))
    for stream in (sys.__stderr__, sys.stderr):
        try:
            if stream is not None:
                stream.write("\n[neron_cat] ОШИБКА ЗАПУСКА:\n" + text + "\n")
                stream.flush()
        except Exception:
            pass


sys.excepthook = _fatal_to_console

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
from features import votes
from features import nosmoke    
from features import grenade_helper
from features import glow
from features import bvh
from features import game_state
from features import autofocus
from features import monitors
from GUI import gui_mainloop
from GUI import esp_layout_editor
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

# Окно консоли (при запуске без сокрытия) убираем ИЗ ПАНЕЛИ ЗАДАЧ, но оставляем видимым: в консоли
# должен быть только приветственный баннер и ссылка, весь остальной вывод - в…
try:
    from functions import taskbar as _taskbar_mod
    _taskbar_mod.hide_console_from_taskbar()
except Exception:
    pass

# Хоткеи open/close настраиваются в GUI и опрашиваются в главном цикле.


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


# --- Сохранение конфига с дебаунсом ---
# Было: json.dump на КАЖДОЕ изменение галочки/слайдера - перетаскивание слайдера давало сотни
# записей файла в секунду через IPC.
_SAVE_MIN_INTERVAL = 0.5
_last_save_ts = 0.0
_save_pending = None


def _do_save(options):
    """Атомарно записать настройки (utf-8, без .bak).

    tmp + fsync + os.replace: обрыв записи не оставит обрезанный файл.
    tmp-имя своё у каждого процесса - settings.json пишут и main, и GUI."""
    tmp = globals.SAVE_FILE + ".%d.tmp" % os.getpid()
    try:
        with open(tmp, 'w', encoding='utf-8') as fp:
            json.dump(dict(options), fp, indent=4, ensure_ascii=False)
            fp.flush()
            try:
                os.fsync(fp.fileno())
            except Exception:
                pass
        # атомарный replace: .bak больше не нужен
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
    в _save_pending и сбрасывается главным циклом / _clean_exit.

    В _save_pending кладём ССЫЛКУ на общий Manager-словарь, а не копию:
    копия, снятая в момент изменения, при отложенном сбросе (в GUI он
    бывает только при закрытии окна - через минуты) затирала settings.json
    более старым состоянием, чем текущее. Именно из-за этого после
    перезапуска "подгружался не тот конфиг"."""
    global _last_save_ts, _save_pending
    now = time.time()
    if now - _last_save_ts >= _SAVE_MIN_INTERVAL:
        _do_save(options)
        _last_save_ts = now
        _save_pending = None
    else:
        _save_pending = options


def FlushPendingSave():
    global _save_pending, _last_save_ts
    if _save_pending is not None:
        _do_save(_save_pending)
        _save_pending = None
        _last_save_ts = time.time()


def _target_fps_for(fps, maxfps, use_vsync):
    """Целевой FPS оверлея. vsync - авто; maxfps=0 - авто (частота
    монитора + 1, не ниже 120); maxfps>0 - пользовательский лимит (любое
    значение 1..480, в т.ч. меньше 60; раньше 1..59 молча игнорировалось)."""
    try:
        hz = int(fps or 0)
    except Exception:
        hz = 0
    if hz <= 0:
        return 240
    if use_vsync:
        return min(max(hz * 2 + 30, 144), 360)
    try:
        mf = int(maxfps or 0)
    except Exception:
        mf = 0
    if mf > 0:
        return min(mf, 480)
    return max(120, hz + 1)


def _read_settings_file(path):
    """Прочитать settings.json (utf-8, в т.ч. с BOM; при ошибке - cp1251/latin-1).

    Файл может остаться в кодировке от старой версии - тогда читаем
    латиницей, иначе значения с не-ASCII (например "Точка") превратятся
    в мусор, который потом запишется обратно и настройки "слетят".
    utf-8-sig первым: Блокнот сохраняет JSON с BOM, а обычный utf-8 на BOM
    падал JSONDecodeError и конфиг молча сбрасывался на дефолты."""
    for enc in ("utf-8-sig", "cp1251", "latin-1"):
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
            # Файл бит/пуст - молча работаем на дефолтах. Копию битого файла оставляем рядом (*.bad), чтобы
            # настройки не пропали безвозвратно при следующей перезаписи settings.json.
            try:
                import shutil as _shutil
                _shutil.copy2(globals.SAVE_FILE, globals.SAVE_FILE + ".bad")
            except Exception:
                pass
            loaded = {}
        # Мерж с дефолтами: сохранённое поверх, недостающие ключи добираются. settings.json от старой
        # версии больше не даёт KeyError в воркерах.
        merged = dict(globals.CHEAT_SETTINGS)
        merged.update(loaded)
        # Однократная миграция: клавиша старого ESP-тогла переезжает
        # в общий движок. Новые бинды её перезаписывают, ключ-источник мёртв.
        if not merged.get("ToggleKey_EnableESP", 0) and merged.get("ESPMasterKey", 0):
            merged["ToggleKey_EnableESP"] = merged["ESPMasterKey"]
        # Миграция мультипозиционных тумблеров (v7): старые bool-галочки -> строковый режим.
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
        # v8.4.3: мастер-ключ панели "Активные функции" переименован (ActiveListKey ->
        # ToggleKey_EnableActiveList, бинд в hover-попапе).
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
        # AimPosition: в старых конфигах мог лежать int-слот (0..3 = Head/Neck/Torso/Leg, см.
        # aimbot._AIM_LEGACY_INT_TO_NAME).
        _ap = merged.get("AimPosition", "Head")
        if isinstance(_ap, int) and not isinstance(_ap, bool):
            merged["AimPosition"] = (
                ("Head", "Neck", "Torso", "Leg")[_ap]
                if 0 <= _ap < 4 else "Head")
        # Прозрачности окон стали общими (OverlayBgOpacity/OverlayTextOpacity):
        # старые ключи только диагностики больше не используются.
        merged.pop("OverlayDiagBgOpacity", None)
        merged.pop("OverlayDiagTextOpacity", None)
        # Служебные флаги fovchanger (не настройки): autosave settings.json пишет весь SharedOptions,
        # поэтому True из прошлого сеанса вернулось бы с загрузкой и оверлей/фича стартовали бы в…
        merged["NoScopeActive"] = False
        merged["NoScopeWideZoom"] = False
        globals.CHEAT_SETTINGS = merged


def _warn_if_not_admin():
    """Предупредить, если чит запущен без прав администратора.

    Elevated Steam/CS2 не даст OpenProcess/WPM; проверка не блокирует
    запуск (fail-open при ошибке)."""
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

    # GC: оверлей создаёт много короткоживущих кортежей/объектов за кадр.
    try:
        gc.set_threshold(3000, 20, 20)
    except Exception:
        pass

    # Streamproof по Home - только в главном процессе (см. комментарий выше).
    try:
        keyboard.add_hotkey("home",
                            callback=lambda: gui_util.streamproof_toggle())
    except Exception as _e:
        logutil.debug("[main] streamproof hotkey: %r" % (_e,))

    # Job Object kill-on-close - ДО Manager и воркеров: все spawn-дети наследуют членство в job, и при
    # смерти главного процесса (в т.ч. os._exit из watchdog, TerminateProcess, нативное…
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

    # Process: запуск не ждёт CS2.
    connector = ProcessConnector("cs2.exe", modules=["client.dll"])

    # Иконки оружия/гранат: есть кэш - просто читаем (пара мс), нет - сборка
    # из VPK уходит в фоновый поток, панель не ждёт (functions/gameicons.py).
    try:
        from functions import gameicons
        gameicons.ensure()
    except Exception:
        pass

    def _restore_game_state():
        """Вернуть игре её значения: наш FOV -> 90, яркость вспышки -> 255.

        Вызывать ТОЛЬКО после остановки воркеров: fovchanger и antiflash
        крутятся в отдельных процессах и иначе снова перезапишут поля."""
        try:
            off = globals.GAME_OFFSETS.offset
            # Неблокирующее подключение: при закрытой игре выход не должен
            # висеть в ожидании процесса (иначе остаётся процесс-зомби).
            p = connector.ensure_process(timeout=0.0)
            if not p:
                return
            c = connector.ensure_module("client.dll", timeout=0.0)
            if not c:
                return
            lp = memfuncs.ProcMemHandler.ReadPointer(p, c + off.dwLocalPlayerPawn)
            if not lp:
                return
            # ПАВН ДОЛЖЕН БЫТЬ ЖИВЫМ: в момент выхода павн может быть уже освобождён (смерть/смена карты) ->
            # запись в освобождённую память кучи игры = отложенный краш клиента (write-after-free).
            try:
                # m_lifeState - один байт (852, дальше m_bTakesDamage 853):
                # ReadInt давал 0x100 при соседнем байте 1 - жив, если байт 0.
                _life_raw = memfuncs.ProcMemHandler.ReadBytes(
                    p, lp + off.m_lifeState, 1)
                _life = _life_raw[0] if _life_raw else 255
                _hp = memfuncs.ProcMemHandler.ReadInt(p, lp + off.m_iHealth)
            except Exception:
                return
            _alive = (0 < _hp <= 100) and (_life == 0)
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
                # bhop пишет ButtonJump=65537; если воркер убили посреди пресса, вернуть покой.
                try:
                    _ob = int(getattr(off, "ButtonJump", 0) or 0)
                    if _ob:
                        memfuncs.ProcMemHandler.WriteInt(p, c + _ob, 256)
                except Exception:
                    pass
            # Glow: воркеры terminate()-ты выше, но их последние WPM "glow ON" остались на каждом павне -
            # оставляем игру чистой (цель #3 "не должна частично оставаться" при выходе).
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
                        o_health=int(getattr(off, "m_iHealth", 0) or 0),
                        o_hi=int(getattr(
                            off, "dwGameEntitySystem_highestEntityIndex", 0) or 0))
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
        # Дождаться реальной смерти: terminate() асинхронен, а следующий шаг (_restore_game_state) должен
        # идти после последних записей воркеров.
        _deadline = time.time() + 1.0
        while time.time() < _deadline:
            if not any(_p.is_alive() for _p in _children):
                break
            time.sleep(0.05)
        for _p in _children:
            try:
                if _p.is_alive():
                    _p.kill()
            except Exception:
                pass
        _kill_deadline = time.time() + 1.0
        for _p in _children:
            _left = _kill_deadline - time.time()
            if _left <= 0.0:
                break
            try:
                if _p.is_alive():
                    _p.join(min(0.2, _left))
            except Exception:
                pass
        # terminate/kill не исполняет finally в дочернем процессе: могли остаться
        # LEFTDOWN (triggerbot/autoaccept) и A/D (bhop). Отпускаем из главного.
        try:
            from functions import gameinput as _ginput
            _ginput.release_injected_input()
        except Exception:
            pass
        # Дать terminate()-тым glow-воркерам дописать in-flight WPM (до ~1 мс на запись), чтобы наш
        # glow-clear ниже не был перезаписан их последней "glow ON" записью (гонка на terminate).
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
        # Страховка: если _shutdown залипнет (Manager.shutdown, чтение игры, fsync диска), процесс всё
        # равно обязан умереть - иначе он остаётся в фоне (pythonw без окна) и держит FOV/glow.
        try:
            import threading as _th

            def _force_exit():
                time.sleep(8.0)
                os._exit(0)

            _th.Thread(target=_force_exit, daemon=True,
                       name="exit-watchdog").start()
        except Exception:
            pass
        _shutdown()
        os._exit(0)

    # Выход по хоткею теперь настраиваемый (Hotkey_CloseCheat) и обрабатывается в главном цикле - см.
    # _sys_hotkeys().
    atexit.register(_clean_exit)

    # Config
    LoadConfig()
    # Лог источника оффсетов: какой сборке соответствует дамп и когда он обновлён.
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
    try:
        if bool(SharedOptions_M.get("EnableActiveList", False)):
            SharedOptions_M["ActiveListVisible"] = True
    except Exception:
        pass
    SharedOptions = ManagedConfig(SharedOptions_M, save_function=SaveConfig)

    # Служебные флаги процессов (не конфиг, в settings.json не пишется): "capture" - GUI ставит на
    # время захвата клавиши бинда, движки молчат; "config_ts"- метка применения профиля…
    SharedFlags = Manager.dict()

    # Профили конфигов: cfg/ + бинды переключения
    cfgmgr = config_manager.ConfigManager()
    cfg_engine = config_manager.ConfigHotkeyEngine(cfgmgr, SharedFlags)

    # Offsets: обычный объект вместо Manager.Namespace. Прокси давал IPC round-trip на КАЖДОЕ чтение
    # .offset.* - в bhop это ~8 IPC каждую миллисекунду, в ESP - несколько за кадр.
    SharedOffsets = SimpleNamespace(offset=globals.GAME_OFFSETS)

    SharedRuntime = Manager.Namespace()
    SharedRuntime.spectators = []
    SharedRuntime.votes = {}
    SharedRuntime.votesTs = 0.0
    SharedRuntime.grenade_projectiles = []
    # (строка SharedOptions["EnableShowSpectators"] = True убрана: она
    # затирала сохранённую галочку при каждом запуске; дефолт и так True)

    # Общий движок тоггл-хоткеев: реестр и логика в functions/toggle_registry.py. Тоглы работают и при
    # закрытой игре.
    hotkey_engine = toggle_registry.HotkeyEngine()

    GUI_proc = multiprocessing.Process(target=gui_mainloop.run_gui, args=(SharedOptions, SharedRuntime, SharedFlags,))
    # daemon=True: GUI - окно, а не самостоятельный сервис.
    GUI_proc.daemon = True
    GUI_proc.start()

    # Редактор положения ESP - отдельное OS-окно (отдельный процесс со своим DPG-контекстом: DPG 2.3.1
    # держит один viewport на процесс).
    _ed_proc = None
    _ed_req_done = 0.0
    _ed_alive_written = 0

    # минуя наш _clean_exit (воркеры/FOV/glow остаются). 0xFFFF вне диапазона raylib-клавиш, поэтому
    # IsKeyPressed всегда false.
    esp.pme.overlay_init(title="ESP-Overlay", exitKey=0xFFFF)
    # WS_EX_TOOLWINDOW: оверлея нет в панели задач/Alt+Tab.
    try:
        from functions import taskbar
        # успевает нарисовать кнопку ESP-Overlay. Смена стиля + короткий hide/show заставляют панель задач
        # пересоздать кнопку без окна.
        taskbar.hide_from_taskbar("ESP-Overlay", hard=True)
    except Exception as e:
        # Импорт/вызов taskbar падал молча (был баг ctypes.c_void) - окно оставалось в панели задач с
        # иконкой питона. Теперь пишем в лог.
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
    # vsync: авто; без vsync: 0 = авто (частота монитора + 1, не ниже 120),
    # 1..480 = пользовательский лимит из вкладки «Разное» (в т.ч. < 60).
    target_fps = _target_fps_for(fps, _maxfps, _use_vsync)
    esp.pme.set_fps(target_fps)
    _fps_applied = target_fps

    # vsync оверлея: FLAG_VSYNC_HINT=0x40 (raylib -> glfwSwapInterval(1)). По умолчанию vsync НЕ
    # ставим.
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
    SharedBombState.bombPlanting = False
    SharedBombState.bombPlantTimeLeft = -1.0
    SharedBombState.bombPlantTimeTotal = 3.0
    SharedBombState.bombWorkerTs = 0.0
    SharedBombState.bombTimerText = ""

    # No Smoke (separate worker)
    NoSmoke_proc = multiprocessing.Process(
        target=nosmoke.NoSmokeThreadFunction,
        args=(SharedOptions, SharedOffsets, SharedRuntime,)
    )
    NoSmoke_proc.daemon = True
    NoSmoke_proc.start()
    logutil.debug("[main] nosmoke worker: started")

    # Трекинг летящих гранат (свои/чужие) для помощника гранат
    GrenadeTrack_proc = multiprocessing.Process(
        target=grenade_helper.GrenadeTrackThreadFunction,
        args=(SharedOptions, SharedOffsets, SharedRuntime,),
        name="grenade-track"
    )
    GrenadeTrack_proc.daemon = True
    GrenadeTrack_proc.start()
    logutil.debug("[main] grenade track worker: started")

    # Glow: два писателя с паритетом по индексу слота (i & 1) - два темпа дробят тёмное окно
    # глобального сброса m_iGlowType=0.
    Glow_proc = multiprocessing.Process(
        target=glow.GlowLanesProcess,
        args=(SharedOptions, SharedOffsets),
        name="glow-lanes"
    )
    Glow_proc.daemon = True
    Glow_proc.start()
    logutil.debug("[main] glow workers: started (lane 0 + lane 1, one process)")

    # Спектаторы + голосования + таймер бомбы: три лёгких монитора в ОДНОМ процессе (три потока, см.
    # features/monitors.py).
    Monitor_proc = multiprocessing.Process(
        target=monitors.MonitorWorker,
        args=(SharedOptions, SharedOffsets, SharedRuntime, SharedBombState),
        name="monitors"
    )
    Monitor_proc.daemon = True
    Monitor_proc.start()
    logutil.debug("[main] monitors (spectator+votes+bomb): one process started")

    overlay_logged_once = False
    _gc_counter = 0
    _gc_last_time = time.time()
    _opts_ts = 0.0
    _esp_err_ts = 0.0
    _awaiting_game = False
    _last_round = None
    _was_live = None
    _map_ts = 0.0
    _fov_restart_ts = 0.0
    _fov_restart_streak = 0
    _trig_restart_streak = 0
    _bomb_restart_streak = 0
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
            # ensure: ждёт окно и проверяет, что иконка реально встала (WM_SETICON мог не сработать - тогда
            # повторяем на следующем круге, а не молча оставляем окно с иконкой питона).…
            taskbar.ensure("ESP-Overlay", timeout=0.0)
        except Exception:
            pass

    # --- хоткеи чита: открыть/скрыть окно настроек / закрыть чита ---
    # Клавиши настраиваются в GUI (Hotkey_OpenMenu / Hotkey_CloseCheat), опрашиваются по фронту
    # нажатия. Пока GUI биндит клавишу - молчим, иначе бинд сработал бы как нажатие.
    sys_hotkeys = _sys_hotkeys_mod.SysHotkeyEngine()

    def _sys_hotkeys(local_opts, Flags=None):
        try:
            for act in sys_hotkeys.poll(local_opts, Flags):
                if act == "open":
                    # Окно настроек скрыто из панели задач - открыть его можно только отсюда (из процесса GUI не
                    # дойти). Если окно уже открыто - прячем его (иначе его нечем будет убрать с экрана).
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

        # gc: только молодое поколение и реже. Полная сборка (collect()) морозила рендер на 5-20 мс каждые
        # 3 секунды - это были периодические фризы оверлея.
        _gc_counter += 1
        if _gc_counter >= 120 or (_gc_now - _gc_last_time) >= 5.0:
            gc.collect(0)
            _gc_counter = 0
            _gc_last_time = _gc_now

        # Сброс отложенного сохранения конфига
        if _save_pending is not None and (_gc_now - _last_save_ts) >= _SAVE_MIN_INTERVAL:
            FlushPendingSave()

        # Локальная копия настроек раз в 100 мс (была каждый кадр - IPC round-trip).
        if _gc_now - _opts_ts >= 0.1:
            local_opts = dict(SharedOptions.items())
            _opts_ts = _gc_now
            # Лимит fps оверлея из вкладки «Разное» - применяем на лету.
            if not _use_vsync:
                try:
                    _mf = int(local_opts.get("ESP_MaxFps", 0) or 0)
                except Exception:
                    _mf = 0
                _want = _target_fps_for(fps, _mf, False)
                if _want != _fps_applied:
                    esp.pme.set_fps(_want)
                    _fps_applied = _want

        # Движки хоткеев: тогглы функций + переключение профилей конфигов. До ensure_process: работают и
        # при закрытой/перезапускаемой игре.
        _apply_taskbar_helpers()
        try:
            hotkey_engine.poll(local_opts, SharedOptions, SharedFlags)
        except Exception:
            pass
        try:
            _sys_hotkeys(local_opts, SharedFlags)
        except Exception:
            pass
        # Выход: кнопка «Выход» или закрытие окна (gui_closed_ts). Плюс страховка: GUI-процесс завершился
        # (падение в render или End task).
        if _gc_now - _exit_check_ts >= 0.25:
            _exit_check_ts = _gc_now
            try:
                if not GUI_proc.is_alive() and GUI_proc.exitcode is not None:
                    logutil.debug("[main] GUI process died - exit")
                    _clean_exit()
                _exit_req = float(SharedFlags.get("exit_request_ts", 0.0) or 0.0)
                _gui_gone = float(SharedFlags.get("gui_closed_ts", 0.0) or 0.0)
                if _exit_req > 0.0 or _gui_gone > 0.0:
                    _clean_exit()
            except Exception:
                pass
            # Редактор положения ESP: запрос «открыть» (esp_editor_req) -> спавн процесса редактора (если ещё
            # не запущен) + фокус; esp_editor_alive отражает, открыто ли окно редактора.
            try:
                _ed_req = float(SharedFlags.get("esp_editor_req", 0.0) or 0.0)
                if _ed_req > _ed_req_done:
                    _ed_req_done = _ed_req
                    if _ed_proc is None or not _ed_proc.is_alive():
                        if _ed_proc is not None:
                            try:
                                _ed_proc.join(0.0)
                                _ed_proc.close()
                            except Exception:
                                pass
                        _ed_proc = multiprocessing.Process(
                            target=esp_layout_editor.run_esp_layout_editor,
                            args=(SharedOptions, SharedFlags))
                        _ed_proc.daemon = True
                        _ed_proc.start()
                    SharedFlags["esp_editor_focus"] = time.time()
                _ed_alive = 1 if (_ed_proc is not None
                                  and _ed_proc.is_alive()) else 0
                if _ed_alive != _ed_alive_written:
                    _ed_alive_written = _ed_alive
                    SharedFlags["esp_editor_alive"] = _ed_alive
            except Exception as _ed_err:
                logutil.debug(f"[main] esp editor: {_ed_err}")
        try:
            cfg_engine.poll(local_opts, SharedOptions)
        except Exception:
            pass

        # Неблокирующее подключение к CS2: если игра не запущена или перезапускается,
        # ensure_process(timeout=0) сразу вернёт None, а цикл продолжит крутиться (пустой кадр/предпоказ,
        # хоткеи…
        ProcessObject = None
        ClientModuleAddress = None
        try:
            ProcessObject = connector.ensure_process(timeout=0.0)
            if ProcessObject is not None:
                ClientModuleAddress = connector.ensure_module(
                    "client.dll", timeout=0.0)
        except Exception:
            connector.invalidate()
            ProcessObject = None
            ClientModuleAddress = None
        if ProcessObject is None or not ClientModuleAddress:
            # Игра закрыта/перезапускается: живой рендер невозможен.
            if not _awaiting_game:
                _awaiting_game = True
                # В pythonw консоли нет - print_console молча ничего не делает.
                globals.print_console("[neron_cat] Ожидание запуска CS2...")
            try:
                esp.render_preview(local_opts)
            except Exception:
                pass
            time.sleep(0.25)
            continue
        _awaiting_game = False

        # --- Автофокус CS2 на старте раунда (общий пул) ---
        # Единственный сигнал - рост C_CSGameRules::m_nRoundStartCount: счётчик растёт ровно в НАЧАЛЕ
        # ЗАКУПА (проверено round_timing.py: 20:13:10 round 21 freeze=1).
        try:
            _phase = game_state.refresh(ProcessObject, ClientModuleAddress,
                                        globals.GAME_OFFSETS, max_age=0.25)
            _round = game_state.round_start(ProcessObject, ClientModuleAddress,
                                            globals.GAME_OFFSETS, max_age=0.25)
            _live = game_state.in_live_match(_phase)
            _new_round = (_live and _round is not None
                          and _last_round is not None and _round != _last_round)
            _focus_on = bool(local_opts.get("EnableAutoFocusCS", False))
            # Диагностика (пишется только при включённой галочке и только на
            # изменениях фазы/раунда): видно, доходят ли сигналы до main.
            if _focus_on and (_live != _was_live or _round != _last_round):
                autofocus.log_event(
                    "pool: phase=%r(%s) round=%r live=%s was_live=%r"
                    % (_phase, game_state.phase_name(_phase), _round,
                       _live, _was_live))
            if _focus_on and _new_round:
                if autofocus.cs2_focused():
                    autofocus.log_event("trigger r=%r: CS2 already focused"
                                        % (_round,))
                elif autofocus.focus_cs2():
                    logutil.debug("[main] auto-focus CS2: round {}".format(_round))
                    autofocus.log_event("trigger r=%r: focus ok" % (_round,))
                else:
                    autofocus.log_event("trigger r=%r: focus FAILED" % (_round,))
            _last_round = _round
            _was_live = _live
        except Exception as e:
            try:
                autofocus.log_event("block ex: %r" % (e,))
            except Exception:
                pass

        if not overlay_logged_once:
            logutil.debug("[main] overlay loop entered; Spec List will be drawn from features/esp/static.py.")
            logutil.debug("[main] rendering Spec List on the game frame (inside ESP begin/end drawing)")
            overlay_logged_once = True

        try:
            if _gc_now - _map_ts >= 5.0:
                try:
                    # Аим использует ту же проверку видимости: его заявка не должна зависеть от ESP (иначе при
                    # выключенном ESP BVH не поднимается и проверка аима fail-open).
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
                # Супервизор FOV-воркера: раньше процесс запускался один раз, и падение в прологе (до цикла с
                # try/except) навсегда оставляло FOV/NoScope выключенными до перезапуска чита.
                try:
                    if FOV_proc.is_alive():
                        _fov_restart_streak = 0
                    elif (_fov_restart_streak < 5
                          and (_gc_now - _fov_restart_ts) >= 3.0):
                        _fov_restart_ts = _gc_now
                        logutil.debug("[main] fov worker died - restarting")
                        try:
                            FOV_proc.join(0.0)
                            FOV_proc.close()
                        except Exception:
                            pass
                        FOV_proc = multiprocessing.Process(
                            target=fovchanger.FovChangerThreadFunction,
                            args=(SharedOptions, SharedOffsets,))
                        FOV_proc.daemon = True
                        FOV_proc.start()
                        _fov_restart_streak += 1
                        if _fov_restart_streak == 5:
                            msg = ("[main] fov worker падает повторно - "
                                   "рестарт остановлен, смотри консоль/оффсеты")
                            print(msg, flush=True)
                            try:
                                globals.print_console(msg)
                            except Exception:
                                pass
                except Exception:
                    pass
                # Супервизор триггер-воркера: у него не было watchdog'а, и падение в прологе (подключение к игре,
                # оффсеты) навсегда оставляло триггер мёртвым до перезапуска чита.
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
                # Супервизор мониторов (спектаторы + голосования + бомба): при падении процесса
                # SharedBombState/Runtime.spectators навсегда замирают на значениях прошлого раунда (карточка
                # врёт…
                try:
                    if Monitor_proc.is_alive():
                        _bomb_restart_streak = 0
                    elif _bomb_restart_streak < 5:
                        logutil.debug("[main] monitors died - restarting")
                        try:
                            Monitor_proc.join(0.0)
                            Monitor_proc.close()
                        except Exception:
                            pass
                        # Сброс перед рестартом: не показывать старое, пока новые потоки не вышли на первый тик.
                        try:
                            SharedBombState.bombPlanted = False
                            SharedBombState.bombPlanting = False
                            SharedBombState.bombTimeLeft = -1.0
                            SharedBombState.bombTimeTotal = 40.0
                            SharedBombState.bombBeingDefused = False
                            SharedBombState.bombDefuseLeft = None
                            SharedBombState.bombDefuseTotal = None
                            SharedBombState.bombDefuseImpossible = False
                            SharedBombState.bombWorkerTs = 0.0
                            SharedRuntime.spectators = []
                            SharedRuntime.votes = {}
                        except Exception:
                            pass
                        Monitor_proc = multiprocessing.Process(
                            target=monitors.MonitorWorker,
                            args=(SharedOptions, SharedOffsets, SharedRuntime,
                                  SharedBombState),
                            name="monitors")
                        Monitor_proc.daemon = True
                        Monitor_proc.start()
                        _bomb_restart_streak += 1
                        if _bomb_restart_streak == 5:
                            msg = ("[main] мониторы падают повторно - "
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
            # Не спамим в консоль на каждый кадр: устойчивая ошибка ESP иначе забьёт вывод сотнями строк в
            # секунду. Строка - не чаще 1 раза в 2 с, полные детали - в debug (NERON_DEBUG=1).
            if _gc_now - _esp_err_ts >= 2.0:
                _esp_err_ts = _gc_now
                print("[MAIN] ESP/Aimbot error:", repr(_e), flush=True)
            logutil.debug(f"[MAIN] ESP/Aimbot error: {_e!r}")
            connector.invalidate()
            continue

    # Окно оверлея закрыто (крестик/Alt+F4/штатное закрытие GLFW): выходим через _clean_exit, а не
    # "просто return".
    _clean_exit()
