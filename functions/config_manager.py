import json
import os
import re
import threading
import time

import win32api

from functions import logutil
from functions import sys_hotkeys as _sys_hotkeys

# Папка профилей: корень репо (functions/..), рядом со settings.json
_REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CFG_DIR = os.path.join(_REPO_DIR, "cfg")

BINDS_POLL_INTERVAL = 1.0     # перечитывание файла биндов движком

# Служебные ключи, не попадающие в снапшот профиля
NO_SNAPSHOT_EXCLUDE = {"NoScopeActive", "NoScopeWideZoom"}

_NAME_RE = re.compile(r"[^\w\-\ ]", re.UNICODE)
_NAME_MAX = 32


def _atomic_write_json(path, obj, indent=2):
    """Атомарная запись JSON: tmp в том же каталоге + os.replace.
    Обрыв/падение посреди записи не оставит обрезанный файл."""
    d = os.path.dirname(path) or "."
    os.makedirs(d, exist_ok=True)
    tmp = "%s.%d.%d.tmp" % (path, os.getpid(), threading.get_ident())
    try:
        with open(tmp, "w", encoding="utf-8") as fp:
            json.dump(obj, fp, indent=indent, ensure_ascii=False)
            fp.flush()
            try:
                os.fsync(fp.fileno())
            except OSError:
                pass
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def sanitize_name(raw):
    """Имя профиля: только буквы/цифры/_/пробел/дефис, без ведущего '_'.
    None - если имя невалидно."""
    if not isinstance(raw, str):
        return None
    name = _NAME_RE.sub("_", raw.strip())
    if not name or name.startswith("_") or len(name) > _NAME_MAX:
        return None
    return name


class ConfigManager:
    """Файловые операции с профилями cfg/*.json и биндами cfg/_binds.json."""

    def __init__(self, cfg_dir=CFG_DIR):
        self.cfg_dir = cfg_dir
        self._binds_path = os.path.join(cfg_dir, "_binds.json")

    def list(self):
        """Имена профилей (отсортированные), служебные файлы исключены."""
        try:
            names = []
            for fn in os.listdir(self.cfg_dir):
                if fn.endswith(".json") and not fn.startswith("_"):
                    names.append(fn[:-5])
            return sorted(names)
        except Exception:
            return []

    def _path(self, name):
        return os.path.join(self.cfg_dir, name + ".json")

    def save(self, name, settings):
        """Сохранить снапшот настроек как профиль. False - имя невалидно."""
        name = sanitize_name(name)
        if not name or not isinstance(settings, dict):
            return False
        try:
            data = {k: v for k, v in settings.items()
                    if k not in NO_SNAPSHOT_EXCLUDE and not k.startswith("__")}
            _atomic_write_json(self._path(name), data)
            return True
        except Exception as e:
            logutil.debug(f"[config] save '{name}' failed: {e}")
            return False

    def load(self, name):
        """Профиль как dict, None при отсутствии/битом файле."""
        name = sanitize_name(name)
        if not name:
            return None
        try:
            with open(self._path(name), "r", encoding="utf-8-sig") as fp:
                data = json.load(fp)
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def delete(self, name):
        """Удалить профиль и его бинд. False - имя невалидно/файл не удалён."""
        name = sanitize_name(name)
        if not name:
            return False
        try:
            os.remove(self._path(name))
        except FileNotFoundError:
            pass
        except Exception as e:
            logutil.debug(f"[config] delete '{name}' failed: {e}")
            return False
        self.set_bind(name, 0)
        return True

    # --- Бинды переключения ---

    def _read_binds(self):
        """dict биндов; {} если файла нет; None если файл битый/нечитаемый
        (тогда set_bind не перезапишет его пустым словарём)."""
        try:
            with open(self._binds_path, "r", encoding="utf-8-sig") as fp:
                data = json.load(fp)
        except FileNotFoundError:
            return {}
        except Exception:
            return None
        binds = data.get("binds") if isinstance(data, dict) else None
        return binds if isinstance(binds, dict) else None

    def set_bind(self, name, vk):
        """vk=0 снимает бинд. False - имя невалидно/файл биндов битый."""
        name = sanitize_name(name)
        if not name:
            return False
        try:
            os.makedirs(self.cfg_dir, exist_ok=True)
            binds = self._read_binds()
            if binds is None:
                logutil.debug(f"[config] set_bind '{name}': _binds.json битый, не перезаписываю")
                return False
            try:
                vk = int(vk or 0)
            except Exception:
                vk = 0
            if vk > 0:
                binds[name] = vk
            else:
                binds.pop(name, None)
            _atomic_write_json(self._binds_path, {"binds": binds})
            return True
        except Exception as e:
            logutil.debug(f"[config] set_bind '{name}' failed: {e}")
            return False

    def all_binds(self):
        binds = self._read_binds() or {}
        out = {}
        for k, v in binds.items():
            try:
                out[str(k)] = int(v or 0)
            except Exception:
                continue
        return out


def apply_profile(name, cfgmgr, Options, SharedFlags=None, local_opts=None):
    """Загрузка профиля в Options (ManagedConfig -> автосейв settings.json).
    Единый путь для кнопки GUI и хоткея движка. Возвращает True при успехе."""
    data = cfgmgr.load(name)
    if data is None:
        print(f"[config] профиль '{name}' не найден или битый - загрузка пропущена")
        logutil.debug(f"[config] apply '{name}': missing/corrupt")
        return False
    data = {k: v for k, v in data.items()
            if k not in NO_SNAPSHOT_EXCLUDE and not k.startswith("__")}
    try:
        Options.update(data)
    except Exception as e:
        logutil.debug(f"[config] apply '{name}' options update failed: {e}")
        return False
    # v7: старые bool-ключи профиля -> мультипозиционные режимы и обратная
    # синхронизация производных, чтобы режим и bool-ключи не расходились.
    try:
        if "NoScopeCrosshairMode" not in data and ("EnableNoScopeDot" in data or "EnableNoScopeDotSeparate" in data):
            if data.get("EnableNoScopeDot"):
                Options["NoScopeCrosshairMode"] = "Точка"
            elif data.get("EnableNoScopeDotSeparate"):
                Options["NoScopeCrosshairMode"] = "Кастомный"
            else:
                Options["NoScopeCrosshairMode"] = "Выкл"
        if "TriggerbotMode" not in data and "EnableTriggerbot" in data:
            Options["TriggerbotMode"] = ("Releotkamaza" if data.get("TriggerbotWallbang")
                                         else "SadraKhorami") if data.get("EnableTriggerbot") else "Выкл"
        _nsm = str(Options.get("NoScopeCrosshairMode", "Выкл") or "Выкл")
        Options["EnableNoScopeDot"] = (_nsm == "Точка")
        Options["EnableNoScopeDotSeparate"] = _nsm in ("Кастомный", "Точка")
        _tbm = str(Options.get("TriggerbotMode", "SadraKhorami") or "SadraKhorami")
        Options["EnableTriggerbot"] = _tbm != "Выкл"
        Options["TriggerbotWallbang"] = _tbm == "Releotkamaza"
        Options["TriggerbotMixed"] = _tbm == "Mixed"
    except Exception:
        pass
    if local_opts is not None:
        try:
            local_data = dict(data)
            # Производные ключи синхронизируем и в локальный снимок, иначе
            # до следующего обновления (<=100 мс) он расходится с Options.
            for _k in ("NoScopeCrosshairMode", "EnableNoScopeDot",
                       "EnableNoScopeDotSeparate", "TriggerbotMode",
                       "EnableTriggerbot", "TriggerbotWallbang",
                       "TriggerbotMixed"):
                try:
                    local_data[_k] = Options[_k]
                except Exception:
                    pass
            local_opts.update(local_data)
        except Exception:
            pass
    if SharedFlags is not None:
        try:
            SharedFlags["config_ts"] = time.time()
        except Exception:
            pass
    return True


class ConfigHotkeyEngine:
    """Хоткеи переключения профилей. Бинды - в cfg/_binds.json (вне настроек:
    загрузка профиля не стирала бинды). Файл перечитывается раз в
    BINDS_POLL_INTERVAL. Во время захвата клавиши GUI (capture_ts/bind_ts из
    Flags) молчит, prev-состояния синхронизируются - отпускание биндимой
    клавиши не даёт фронт."""

    def __init__(self, cfgmgr, SharedFlags=None):
        self.cfgmgr = cfgmgr
        self.flags = SharedFlags
        self._binds = {}
        self._binds_ts = 0.0
        self._poll_ts = 0.0
        self._prev = {}
        # Временные метки capture_ts/bind_ts (см. functions/sys_hotkeys.py):
        # булев флаг capture залипал и давал ложное эхо бинда.
        self._guard = _sys_hotkeys.CaptureGuard()

    def _refresh_binds(self, now):
        if now - self._binds_ts >= BINDS_POLL_INTERVAL:
            self._binds_ts = now
            self._binds = self.cfgmgr.all_binds()

    @staticmethod
    def _pressed(code):
        try:
            return bool(win32api.GetAsyncKeyState(int(code)) & 0x8000)
        except Exception:
            return False

    def _sync_prev(self):
        for name, code in self._binds.items():
            try:
                c = int(code)
            except Exception:
                c = 0
            self._prev[name] = self._pressed(c) if c > 0 else False

    def poll(self, local_opts, Options):
        now = time.time()
        # Не чаще 100 Гц: бинд - это человеческое нажатие (десятки мс),
        # а кадров бывает 240+; 10 мс задержки незаметны.
        if now - self._poll_ts < 0.01:
            return
        self._poll_ts = now
        self._refresh_binds(now)
        self._guard.update(self.flags, now)
        if self._guard.muted(now):
            # Не clear(): фиксируем текущее состояние клавиш, чтобы после
            # окна бинда удержание не дало ложный фронт.
            self._sync_prev()
            return
        for name, code in self._binds.items():
            try:
                c = int(code)
            except Exception:
                c = 0
            if c <= 0:
                self._prev[name] = False
                continue
            pressed = self._pressed(c)
            was = self._prev.get(name, False)
            self._prev[name] = pressed
            if pressed and not was:
                if self._guard.skip_key(c, now):
                    continue
                apply_profile(name, self.cfgmgr, Options, self.flags, local_opts)
