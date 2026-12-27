# -*- coding: utf-8 -*-
"""BVH-геометрия: нахождение VPK карты -> извлечение world_physics.vmdl_c ->
бинарный KV3 -> треугольники -> BVH.

Ключевые отличия от старой версии:
  * VPK-чтение через новый features/bvh/vpk.py (фикс смещения встроенных данных
    для однофайловых .vpk) - прежний код давал 0 треугольников.
  * geometry извлекается бинарным KV3 v5 (ZSTD) через features/bvh/kv3_binary.py;
  * Ит.42: workshop-карты (steamapps/workshop/content/730) - bounded
    индекс по содержимому VPK (веста locate_map_vpk parity); без него
    workshop-карта молча осталась бы без геометрии (fail-open).
    текстовый путь - только legacy-фоллбек (см. parser_vmdl).
  * Тяжёлая работа (VPK-чтение + KV3-декод + BVH-построение, ~10 c на 139k
    треугольников) идёт в ФОНОВОМ потоке: main.py зовёт ensure_map_loaded()
    каждые 5 с в цикле оверлея, и залипать оверлей на 10 секунд при смене
    карты нельзя. load_map() сразу возвращает "доступную" BVH (может быть
    None/старая) и запускает фоновую сборку. Кэш pickle сохраняется.
"""
from __future__ import annotations

import os
import re
import json
import time
import pickle
import threading
from array import array
from typing import Optional

from .vpk import VPKFile
from .bvh import BVH
from .math3 import Vec3
from .parser_vmdl import parse_world_physics

# Версия geometry-кэша: при смене формата (tree -> grid) старые кэши нельзя
# грузить - ray_trace_bvh упадёт и молча даст "стен нет". Отбраковываются.
CACHE_VERSION = 6  # v6: сетка extent/512 (было /256) + int-ключи ячеек вместо
                   # tuple (gx,gy,gz). Замер: трасса в 3-4x быстрее при +20-40
                   # МБ RSS (таблица в features/bvh/bvh.py, _CELL_DIVISOR).
                   # Формат payload тот же, но старые кэши несовместимы: в них
                   # tuple-ключи и грубая сетка -> пересобираются.

# Kэш храним ZSTD-сжатым: построенный grid-BVH (de_inferno ~421 МБ pickle)
# очень сжимаем (много мелких int-индексов) -> кратно меньше на диске и
# быстрее I/O. В RAM остаётся тот же объём (нужен для быстрого трейса).
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"

# Негативный мемоар: для безисточниковых карт
# (нет ни VPK, ни кэша) не спамим потом сборки на
# каждом ensure_map_loaded. Пере-обнаруживаем через
# этот интервал: если Steam докачает VPK, геометрия
# вернётся без перезапуска.
_NO_SOURCE_RETRY_SECS = 30.0


def _normalize_map_name(value):
    """Имя карты из global vars -> чистое имя ("de_overpass").

    В памяти игры строка может лежать как "maps/de_overpass.vpk" (путь к
    VPK) или как "de_overpass". Для кэша геометрии и поиска VPK нужен
    чистый basename без расширения.
    """
    try:
        v = str(value or "").replace("\\", "/").rsplit("/", 1)[-1].strip()
        if v.lower().endswith(".vpk"):
            v = v[:-4]
        return v
    except Exception:
        return ""


def _cache_bvh_valid(obj) -> bool:
    """Быстрая проверка, что загруженный объект - кэш v6 (flat + int-key grid)."""
    if obj is None or not isinstance(obj, dict):
        return False
    flat = obj.get("flat")
    grid = obj.get("grid")
    if not isinstance(flat, (array, bytes, bytearray)) or len(flat) % 9 != 0:
        return False
    if not isinstance(grid, dict) or not grid:
        return False
    # v6: ключи ячеек - int, а cmin/cmax задают раскладку (nyz/nz) при трейсе.
    # Без них ray_trace_bvh не сможет найти ни одной ячейки -> молча "стен
    # нет" (регрессия триггера), поэтому отсутствие = кэш невалиден.
    cmin = obj.get("cmin")
    cmax = obj.get("cmax")
    if cmin is None or cmax is None or len(cmin) != 3 or len(cmax) != 3:
        return False
    origin = obj.get("origin")
    if not origin or len(origin) != 3:
        return False
    try:
        return float(obj.get("cell_size") or 0.0) > 0.0
    except Exception:
        return False


def _cache_compress(payload: bytes) -> bytes:
    """ZSTD-сжатие кэша; при отсутствии zstandard - как есть (компрессия
    опциональна, корректность не зависит от неё)."""
    try:
        import zstandard
        return _ZSTD_MAGIC + zstandard.ZstdCompressor().compress(payload)
    except Exception:
        return payload


def _cache_decompress(raw: bytes) -> bytes:
    """Обратное раскодирование: ZSTD (магический заголовок) или обычный pickle."""
    if raw[:4] == _ZSTD_MAGIC:
        try:
            import zstandard
            return zstandard.ZstdDecompressor().decompress(raw[4:])
        except Exception:
            # zstandard пропал/сломался - пробуем как-нить; ниже pickle упадёт
            # и _load_cache вернёт None (пересборка), корректность сохраняется.
            raise
    return raw


class MapBVHLoader:
    def __init__(self):
        self.bvh = None
        self.map_name = None
        self.tri_count = 0
        self._map_slot_offset = 0
        # BVH нужен только когда реально используется (триггер: режим BVH или
        # проверка видимости по геометрии). Иначе не поднимаем тяжёлый pickle -
        # его распаковка держит GIL и вешает оверлей на секунды.
        self.need_bvh = False
        # Заявки на BVH по владельцам (radar/esp/triggerbot/...): один общий
        # bool приводил к гонке - радар выключал сборку, когда картинка карты
        # уже в кэше, и ESP-проверка видимости оставалась без геометрии.
        self._needed = {}
        self._need_lock = threading.Lock()
        self._last_probe = 0.0
        # Кэш баз модулей игры по хэндлу процесса: module_from_name
        # перечисляет ВСЕ модули (дорого), а базы за жизнь процесса не меняются.
        self._mod_bases = {"handle": None, "bases": {}}

        # фоновая сборка
        self._lock = threading.Lock()
        self._build_thread: Optional[threading.Thread] = None
        self._building_map: Optional[str] = None
        self._building_key: Optional[tuple] = None   # (map, force)
        self._last_error: str = ""
        self._no_source: dict = {}          # map -> ts последнего безисточникового сбоя
        self._no_source_logged: set = set()
        # Ит.42: workshop-индекс (веста locate_map_vpk parity)
        # _workshop_index_cache - dict map_name -> [(vpk, entry)];
        # ИМЯ ОТЛИЧНО ОТ МЕТОДА _workshop_index() (не затенять).
        self._workshop_index_cache: dict = {}
        self._workshop_index_ts: float = 0.0
        self._workshop_nested_index_cache: dict = {}
        self._workshop_nested_index_ts: float = 0.0

    # ==================== имя карты из процесса ====================
    def _game_reader(self):
        """Кэшированный Pymem-редаер cs2.exe (фикс утечки хэндлов).

        Старая версия создавала `pymem.Pymem("cs2.exe")` на КАЖДЫЙ вызов
        (main.py зовёт get_map_name каждые 5 c) и не закрывала - за часы
        работы чит копил сотни открытых process/module-хэндлов и кэшей
        pymem и упирался в лимит. Теперь редаер один и пересоздаётся:
          * при смерти процесса (PID больше не находит) или
          * при ПЕРЕЗАПУСКЕ игры (PID сменился - старый handle на труп
            процесса; без детекта имя новой карты не обнаруживался бы
            до перезапуска чита).
        PID-сверка - одна enum-операция на вызов (main-loop зовёт раз в
        5 c + 1-с лимит уже стоит в get_map_name), не в мс-цикле."""
        from pymem import process as pmproc
        try:
            pid = pmproc.process_from_name("cs2.exe")
        except Exception:
            pid = None
        cached = getattr(self, "_proc", None)
        cached_pid = getattr(self, "_proc_pid", None)
        if cached is not None and pid is not None and cached_pid == pid:
            return cached
        if cached is not None and pid is not None and cached_pid is not None and cached_pid != pid:
            # перезапуск игры: старый handle теперь на труп PID. Pymem 1.14 не
            # имеет close(); старый process_handle (int) просто отбрасывается
            # вместе с кэшем - единоразовая утечка одного handle на рестарт
            # игры, допустимо (против старой версии - сотни/час).
            pass
        if pid is None:
            self._proc = None
            self._proc_pid = None
            return None
        try:
            import pymem
            proc = pymem.Pymem("cs2.exe")
        except Exception:
            self._proc = None
            self._proc_pid = None
            return None
        self._proc = proc
        self._proc_pid = pid
        return proc

    def get_map_name_from_process(self):
        # (логика обнаружения сохранена; Pymem-редаер кэшируется - _game_reader,
        # фикс утечки хэндлов)
        try:
            from pymem.process import module_from_name
            import time
            proc = self._game_reader()
            if proc is None:
                return None
            handle = proc.process_handle
            try:
                import globals as G
                gv_off = G.GAME_OFFSETS.dwGlobalVars
            except Exception:
                gv_off = 0
            if not gv_off:
                try:
                    with open(os.path.join(os.path.dirname(__file__), "..", "..", "output", "offsets.json")) as f:
                        gv_off = json.load(f).get("client.dll", {}).get("dwGlobalVars", 0)
                except Exception:
                    gv_off = 0
            if not gv_off:
                return None
            # ВАЖНО: dwGlobalVars - оффсет client.dll (в дампе он лежит в
            # секции "client.dll"), а читать его от базы engine2.dll бессмысленно
            # (там по этому адресу мусор -> указатель 0 -> имя карты не
            # определялось -> BVH не грузился -> на радаре не было карты).
            # Пробуем client.dll, на старых сборках - engine2.dll.
            #
            # Базы модулей кэшируются по хэндлу процесса: module_from_name
            # перечисляет ВСЕ модули процесса (EnumProcessModulesEx +
            # GetModuleInformation на каждый) - это заметная пауза в кадре,
            # а имя карты перепроверяется раз в 2 с (radar._current_map_name).
            # База модуля не меняется за жизнь процесса, поэтому достаём её
            # один раз; при нулевом global_vars сбрасываем кэш и пробуем снова.
            _mb = self._mod_bases
            if _mb.get("handle") != handle:
                _mb["handle"] = handle
                _mb["bases"] = {}
            bases = _mb["bases"]
            if not bases:
                for mod_name in ("client.dll", "engine2.dll"):
                    try:
                        mod = module_from_name(handle, mod_name)
                    except Exception:
                        mod = None
                    if mod:
                        try:
                            bases[mod_name] = int(mod.lpBaseOfDll)
                        except Exception:
                            pass
            global_vars = 0
            for mod_name in ("client.dll", "engine2.dll"):
                base = bases.get(mod_name, 0)
                if not base:
                    continue
                try:
                    gv = proc.read_ulonglong(base + gv_off)
                except Exception:
                    gv = 0
                if gv and gv >= 0x10000:
                    global_vars = gv
                    break
            if not global_vars:
                # Кэш мог устареть (перезапуск игры с тем же хэндлом) -
                # обнуляем, следующий вызов перечислит модули заново.
                bases.clear()
                return None

            def try_read(addr):
                try:
                    ptr = proc.read_ulonglong(addr)
                except Exception:
                    return ""
                if not ptr or ptr < 0x10000:
                    return ""
                try:
                    raw = proc.read_bytes(ptr, 64)
                except Exception:
                    return ""
                nul = raw.find(b"\x00")
                if nul >= 0:
                    raw = raw[:nul]
                value = raw.decode("ascii", errors="ignore")
                if " " in value:
                    value = value.split(" ", 1)[0]
                if len(value) < 3:
                    return ""
                if not all((c.isalnum() or c in "_-./\\") for c in value):
                    return ""
                if "_" not in value and "/" not in value and "\\" not in value:
                    return ""
                return _normalize_map_name(value)

            now = time.time()
            if self._map_slot_offset:
                v = try_read(global_vars + self._map_slot_offset)
                if v:
                    return v
                self._map_slot_offset = 0
            if now - self._last_probe < 1.0:
                return None
            self._last_probe = now
            for off in range(0x150, 0x1f1, 8):
                v = try_read(global_vars + off)
                if v:
                    self._map_slot_offset = off
                    return v
            return None
        except Exception:
            return None

    # ==================== поиск VPK ====================
    def _find_steam_libs(self):
        libs = []
        vdf_paths = [
            r"C:\Program Files (x86)\Steam\steamapps\libraryfolders.vdf",
            r"C:\Program Files\Steam\steamapps\libraryfolders.vdf",
        ]
        for vdf in vdf_paths:
            if os.path.exists(vdf):
                try:
                    with open(vdf, "r", encoding="utf-8", errors="ignore") as f:
                        txt = f.read()
                    for m in re.findall(r'"path"\s+"([^"]+)"', txt):
                        libs.append(m.replace("\\\\", "\\"))
                except Exception:
                    pass
        # фоллбек: типовые каталоги (диски D/E/F - частая раскладка)
        # ВАЖНО: `os.path.join("F:", "SteamLibrary")` даёт `F:SteamLibrary`
        # - РЕЛЯТИВНЫЙ путь на F: (Windows-синтаксис), который не резолвится
        # в реальный Steam-каталог и молча не давал VPK. Корневой раздел -
        # `F:\` (осевая после двоеточия), только так путь абсолютный.
        for drive in ("C:", "D:", "E:", "F:"):
            root = drive + os.sep
            libs.append(os.path.join(root, "SteamLibrary"))
            libs.append(os.path.join(root, "steamapps"))
        # нормализуем: библиотека содержит steamapps\common\...
        norm = []
        for l in libs:
            l = l.replace("\\\\", "\\").strip().rstrip("\\")
            norm.append(l)
        libs = list(dict.fromkeys(norm))
        return libs

    def _csgo_map_dirs(self):
        out = []
        for lib in self._find_steam_libs():
            for base in (
                os.path.join(lib, "steamapps", "common", "Counter-Strike Global Offensive", "game", "csgo"),
                os.path.join(lib, "common", "Counter-Strike Global Offensive", "game", "csgo"),
            ):
                if os.path.isdir(base):
                    out.append(base)
        return list(dict.fromkeys(out))

    # ---------------- modern layout (Source 2) discovery ----------------
    # Референс cs2-vpk-game-extractor ищет VPK обходом всего дерева установки
    # (любой .vpk под корнем), а не только legacy game/csgo/maps. Современный
    # CS2 держит контент в content/ (maps/*.vpk, pak01_dir.vpk) и записывает
    # InstallPath в HKLM\Software\Valve\CS2. Без этого канала раскладка
    # с контентом в content/ (или кастомным install path) находила 0 VPK.
    _PRUNE_DIR_NAMES = {"replays", "particles", "cfg", "_iconcache",
                        "panorama", "materials", "sound", "bin",
                        "shadercache", "cache", "tmp", "particles"}
    _MAX_VPK_SCAN_FILES = 512      # bound: установка CS2 ~100-300 vpk-файлов
    _VPK_SCAN_DEPTH = 4           # content/maps/x.vpk = depth 2; запас есть
    # Ит.42: workshop VPK (steamapps/workshop/content/730/<id>/...)
    # названы по ID workshop-предмета, не по карте - нужен bounded
    # индекс по содержимому (веста workshop_map_index).
    _WORKSHOP_MAX_ARCHIVES = 128
    _WORKSHOP_INDEX_TTL = 600.0  # пустой индекс пере-сканируется раз в 10 min

    def _csgo_install_roots(self):
        r"""Корни установки CS2: Steam-библиотеки (оба layout'а) + InstallPath
        из реестра (современный CS2: HKLM\Software\Valve\CS2, обе view'ы)."""
        roots = []
        for lib in self._find_steam_libs():
            for base in (
                os.path.join(lib, "steamapps", "common", "Counter-Strike Global Offensive"),
                os.path.join(lib, "common", "Counter-Strike Global Offensive"),
            ):
                roots.append(base)
        try:
            import winreg
            for views in (winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
                          winreg.KEY_READ | winreg.KEY_WOW64_32KEY):
                try:
                    with winreg.OpenKeyEx(winreg.HKEY_LOCAL_MACHINE,
                                          r"Software\Valve\CS2", 0, views) as k:
                        val, _ = winreg.QueryValueEx(k, "InstallPath")
                        if val:
                            roots.append(str(val))
                except OSError:
                    pass
        except Exception:
            pass
        norm = []
        for r in roots:
            # Registry/VDF values may carry double-backslashes: unescape,
            # matching the steam-libs handling, then strip trailing seps.
            r = str(r).replace('\\\\', '\\').strip()
            while r.endswith(os.sep):
                r = r[:-1]
            if r:
                norm.append(r)
        return list(dict.fromkeys(norm))


    def _scan_vpk_files(self, root):
        """Bounded pruned walk (semantics of the reference extractor): find any
        .vpk under the install root - legacy game/csgo/pak01_dir.vpk, modern
        content/pak01_dir.vpk, content/maps/<map>_dir.vpk, single-file maps.
        Skip user-data dirs (replays/cfg/...), cap depth and file count. The
        per-root result is cached: a NON-empty scan is stable for the
        session (the VPK set will not change mid-session), while an EMPTY
        scan expires after _NO_SOURCE_RETRY_SECS - so Steam re-downloading
        content heals the index without a restart."""
        key = os.path.normcase(os.path.abspath(root))
        cache = getattr(self, "_vpk_scan_cache", None)
        if cache is None:
            self._vpk_scan_cache = cache = {}
        cached = cache.get(key)
        if cached is not None:
            found_c, ts_c = cached
            # Пустой скан живёт _NO_SOURCE_RETRY_SECS: если Steam докачает
            # контент, он будет подхвачен без перезапуска. Непустой -
            # стабилен на сессию (пересканировать не нужно).
            if found_c or (time.time() - ts_c) < _NO_SOURCE_RETRY_SECS:
                return found_c
        found = []
        try:
            for dp, dn, fn in os.walk(root):
                rel = os.path.relpath(dp, root)
                depth = 0 if rel == "." else rel.count(os.sep) + 1
                if depth >= self._VPK_SCAN_DEPTH:
                    dn[:] = []
                    continue
                dn[:] = [d for d in dn
                         if d.lower() not in self._PRUNE_DIR_NAMES]
                for n in fn:
                    if n.lower().endswith(".vpk"):
                        found.append(os.path.join(dp, n))
                        if len(found) >= self._MAX_VPK_SCAN_FILES:
                            break
                if len(found) >= self._MAX_VPK_SCAN_FILES:
                    break
        except Exception:
            found = found
        cache[key] = (found, time.time())
        return found

    def _vpk_index(self):
        """All install .vpk files (union over roots). While non-empty the list
        is stable for the session; when EMPTY it re-scans no more often than
        the no-source retry window (Steam can redownload the content, and the
        geometry must self-heal without a restart)."""
        if getattr(self, "_vpk_list_valid", False):
            if self._vpk_list:
                return self._vpk_list
            ts = getattr(self, "_vpk_list_ts", 0.0)
            if time.time() - ts < _NO_SOURCE_RETRY_SECS:
                return self._vpk_list
        self._vpk_list = []
        for root in self._csgo_install_roots():
            if os.path.isdir(root):
                self._vpk_list.extend(self._scan_vpk_files(root))
        self._vpk_list = list(dict.fromkeys(self._vpk_list))
        self._vpk_list_valid = True
        self._vpk_list_ts = time.time()
        return self._vpk_list

    def _workshop_index(self):
        """Ит.42 (веста locate_map_vpk parity): bounded-индекс workshop VPK.

        steamapps/workshop/content/730/<id>/*.vpk названы по ID workshop-
        предмета, а не по карте - имя карты лежит во ВНУТРЕННЕМ entry
        (maps/<name>/world_physics.vmdl_c). Скан: вложенный слой items/<id>/,
        cap на _WORKSHOP_MAX_ARCHIVES, каждый VPK - parse_directory +
        list_files, исключение = пропустить архив. Сессия: непустой индекс
        стабилен; пустой - TTL _WORKSHOP_INDEX_TTL (Steam может докачать
        workshop-контент без рестарта чита)."""
        now = time.time()
        idx = self._workshop_index_cache
        ts = self._workshop_index_ts
        if idx:
            return idx
        if ts > 0.0 and (now - ts) < self._WORKSHOP_INDEX_TTL:
            return idx
        found = {}
        try:
            for lib in self._find_steam_libs():
                # У основного инсталла workshop/ прямо под Steam/, у
                # дополнительных либул - steamapps/workshop/; проверяем оба.
                for root in (
                    os.path.join(lib, "workshop", "content", "730"),
                    os.path.join(lib, "steamapps", "workshop", "content", "730"),
                ):
                    if not os.path.isdir(root):
                        continue
                    count = 0
                    for item in sorted(os.listdir(root)):
                        item_dir = os.path.join(root, item)
                        if not os.path.isdir(item_dir):
                            continue
                        for f in sorted(os.listdir(item_dir)):
                            if not f.endswith(".vpk"):
                                continue
                            # numbered-файл x_NNN.vpk, у которого есть
                            # x_dir.vpk, не индексировать дублем: данные
                            # читаются через _dir (VPKFile сам резолвит
                            # sibling), entry виден и оттуда.
                            _mm = re.match(r"^(.+)_\d{3}\.vpk$", f)
                            if _mm and os.path.exists(
                                    os.path.join(item_dir, _mm.group(1) + "_dir.vpk")):
                                continue
                            p = os.path.join(item_dir, f)
                            count += 1
                            if count > self._WORKSHOP_MAX_ARCHIVES:
                                break
                            try:
                                vpk = VPKFile(p, auto_parse=False)
                                vpk.parse_directory()
                                for e in vpk.list_files():
                                    low = e.lower().replace("\\", "/")
                                    if not (low.endswith("/world_physics.vmdl_c")
                                            or low.endswith("/world_physics.vmdl")):
                                        continue
                                    # имя карты = последний несущий сегмент
                                    # родительского пути (кроме maps/content).
                                    parent = low.rsplit("/", 1)[0]
                                    segs = [s for s in parent.split("/") if s]
                                    mapname = None
                                    for s in reversed(segs):
                                        if s not in ("maps", "content"):
                                            mapname = s
                                            break
                                    if mapname:
                                        found.setdefault(mapname, []).append((p, e))
                                vpk.close()
                            except Exception:
                                pass
        except Exception:
            pass
        found = {k: list(dict.fromkeys(v)) for k, v in found.items()}
        self._workshop_index_cache = found
        self._workshop_index_ts = now
        return found

    def _workshop_nested_index(self):
        """it.51 (vesta open_embedded parity): workshop shape-(b) -
        an item archive that stores its map as a whole nested VPK entry
        maps/<name>.vpk (a self-contained archive inside the item). Index
        nested .vpk entries so _extract_world_physics can pull the blob
        and open it in memory (VPKFile.from_bytes). Bounded + TTL like
        _workshop_index; fail-open on corrupt VPK.
        """
        now = time.time()
        idx = self._workshop_nested_index_cache
        ts = self._workshop_nested_index_ts
        if idx:
            return idx
        if ts > 0.0 and (now - ts) < self._WORKSHOP_INDEX_TTL:
            return idx
        found = {}
        try:
            for lib in self._find_steam_libs():
                for root in (
                    os.path.join(lib, "workshop", "content", "730"),
                    os.path.join(lib, "steamapps", "workshop", "content", "730"),
                ):
                    if not os.path.isdir(root):
                        continue
                    count = 0
                    for item in sorted(os.listdir(root)):
                        item_dir = os.path.join(root, item)
                        if not os.path.isdir(item_dir):
                            continue
                        for f in sorted(os.listdir(item_dir)):
                            if not f.endswith(".vpk"):
                                continue
                            _mm = re.match(r"^(.+)_\d{3}\.vpk$", f)
                            if _mm and os.path.exists(
                                    os.path.join(item_dir, _mm.group(1) + "_dir.vpk")):
                                continue
                            p = os.path.join(item_dir, f)
                            count += 1
                            if count > self._WORKSHOP_MAX_ARCHIVES:
                                break
                            try:
                                vpk = VPKFile(p, auto_parse=False)
                                vpk.parse_directory()
                                for e in vpk.list_files():
                                    low = e.lower().replace("\\", "/")
                                    if not low.endswith(".vpk"):
                                        continue
                                    # nested whole-map VPK: maps/<name>.vpk
                                    segs = [x for x in low.split("/") if x]
                                    if len(segs) < 2:
                                        continue
                                    mapname = segs[-1][: -len(".vpk")]
                                    if mapname:
                                        found.setdefault(mapname, []).append((p, e))
                                vpk.close()
                            except Exception:
                                pass
        except Exception:
            pass
        found = {k: list(dict.fromkeys(v)) for k, v in found.items()}
        self._workshop_nested_index_cache = found
        self._workshop_nested_index_ts = now
        return found

    def _find_map_vpk(self, map_name: str):
        name = map_name.lower()
        # 1) fast path: legacy layout (game/csgo/maps)
        for csgo in self._csgo_map_dirs():
            p = os.path.join(csgo, "maps", f"{name}.vpk")
            if os.path.exists(p):
                return p
            pdir = os.path.join(csgo, "maps", f"{name}_dir.vpk")
            if os.path.exists(pdir):
                return pdir
        # 2) any layout (modern content/, custom install path): bounded index
        idx = self._vpk_index()
        for p in idx:                       # _dir (multi-file) first
            if os.path.basename(p).lower() == f"{name}_dir.vpk":
                return p
        for p in idx:
            if os.path.basename(p).lower() == f"{name}.vpk":
                return p
        return None

    def _find_pak01(self):
        for csgo in self._csgo_map_dirs():
            for cand in ("pak01_dir.vpk", "csgo_pak01_dir.vpk",
                         os.path.join("..", "pak01_dir.vpk")):
                p = os.path.join(csgo, cand)
                if os.path.exists(p):
                    return p
        # modern layout: content/pak01_dir.vpk via the bounded index
        for p in self._vpk_index():
            if os.path.basename(p).lower() == "pak01_dir.vpk":
                return p
        return None

    # ==================== извлечение world_physics ====================
    def _read_direct_world_physics(self, vpk_path: str, entry: str) -> Optional[bytes]:
        """Прочитать entry из VPK на диске (None - нет записи/ошибка)."""
        vpk = None
        try:
            vpk = VPKFile(vpk_path, auto_parse=False)
            vpk.parse_directory()
            return vpk.get_file_data(entry)
        except Exception:
            return None
        finally:
            if vpk is not None:
                try:
                    vpk.close()
                except Exception:
                    pass

    def _read_nested_world_physics(self, map_name: str, vpk_path: str,
                                   entry: str) -> Optional[bytes]:
        """Workshop shape-(b): whole-map VPK лежит entry внутри item-VPK."""
        outer = None
        try:
            outer = VPKFile(vpk_path, auto_parse=False)
            outer.parse_directory()
            nested_bytes = outer.get_file_data(entry)
            if not nested_bytes:
                return None
            inner = VPKFile.from_bytes(nested_bytes, entry)
            if inner is None:
                return None
            name = map_name.lower()
            for cand in (f"maps/{name}/world_physics.vmdl_c",
                         f"maps/{name}/world_physics.vmdl"):
                data = inner.get_file_data(cand)
                if data:
                    return data
            for cand in inner.list_files():
                low = cand.lower().replace("\\", "/")
                if not (low.endswith("/world_physics.vmdl_c")
                        or low.endswith("/world_physics.vmdl")):
                    continue
                data = inner.get_file_data(cand)
                if data:
                    return data
        except Exception:
            return None
        finally:
            if outer is not None:
                try:
                    outer.close()
                except Exception:
                    pass
        return None

    def _source_fingerprint(self, vpk_path: str, entry: str):
        """Отпечаток источника geometry для проверки актуальности кэша.

        Храним mtime/size самого VPK (быстрый путь без разбора дерева) и
        CRC32/size конкретной записи world_physics из VPK-дерева. CRC32
        контентный: меняется только при изменении файла, поэтому подходит
        как "версия карты" (отдельной версии карты CS2 не отдаёт).
        """
        try:
            st = os.stat(vpk_path)
            fp = {
                "vpk": os.path.abspath(vpk_path),
                "entry": str(entry),
                "mtime_ns": int(st.st_mtime_ns),
                "vpk_size": int(st.st_size),
                "crc": None,
                "entry_size": None,
            }
            vpk = None
            try:
                vpk = VPKFile(vpk_path, auto_parse=False)
                vpk.parse_directory()
                info = vpk.get_entry_info(entry)
            finally:
                if vpk is not None:
                    try:
                        vpk.close()
                    except Exception:
                        pass
            if info is None:
                return None
            fp["crc"] = int(info[0])
            fp["entry_size"] = int(info[1])
            return fp
        except Exception:
            return None

    def _cache_source_fresh(self, stored) -> bool:
        """Кэш собран из актуального источника?

        Быстрый путь: mtime+size VPK не менялись - источник тот же, VPK
        повторно не разбираем. Если менялись (Steam verify/обновление) -
        сверяем CRC32/size записи world_physics: контент тот же -> кэш
        актуален (обновление VPK не затронуло карту).
        """
        if not isinstance(stored, dict):
            return False
        path = stored.get("vpk")
        entry = stored.get("entry")
        if not path or not entry:
            return False
        try:
            st = os.stat(path)
        except Exception:
            return False
        try:
            if (int(st.st_mtime_ns) == int(stored.get("mtime_ns", -1))
                    and int(st.st_size) == int(stored.get("vpk_size", -1))):
                return True
        except Exception:
            pass
        fp = self._source_fingerprint(path, entry)
        if fp is None:
            return False
        return (fp.get("crc") is not None
                and fp.get("crc") == stored.get("crc")
                and fp.get("entry_size") == stored.get("entry_size"))

    def _extract_world_physics(self, map_name: str):
        """(сырые байты world_physics.vmdl_c, отпечаток источника).

        Порядок: мап-специфичный .vpk (точный путь -> generic entry) ->
        общий pak01_dir.vpk -> workshop (обычный и вложенный whole-map VPK).
        Возврат (None, None), если источник не найден.
        """
        name = map_name.lower()
        # 1) мап-специфичный vpk
        map_vpk = self._find_map_vpk(map_name)
        if map_vpk:
            for cand in (f"maps/{name}/world_physics.vmdl_c",
                         f"maps/{name}/world_physics.vmdl"):
                data = self._read_direct_world_physics(map_vpk, cand)
                if data:
                    return data, self._source_fingerprint(map_vpk, cand)
        # 1.5) generic entry-name match (modern content/ layouts may
        # store the entry under a different prefix): bounded list_files
        # + match by basename inside a segment equal to the map name.
        if map_vpk:
            vpk = None
            try:
                vpk = VPKFile(map_vpk, auto_parse=False)
                vpk.parse_directory()
                hits = [e for e in vpk.list_files()
                        if e.lower().endswith(
                            "/world_physics.vmdl_c") or
                        e.lower().endswith(
                            "/world_physics.vmdl")]
                for cand in hits[:32]:
                    parts = cand.lower().replace("\\", "/").split("/")
                    if name not in parts:
                        continue
                    data = vpk.get_file_data(cand)
                    if data:
                        return data, self._source_fingerprint(map_vpk, cand)
            except Exception:
                pass
            finally:
                if vpk is not None:
                    try:
                        vpk.close()
                    except Exception:
                        pass

        # 2) общий pak01 (world physics иногда в shared-архиве)
        pak = self._find_pak01()
        if pak:
            cand = f"maps/{name}/world_physics.vmdl_c"
            data = self._read_direct_world_physics(pak, cand)
            if data:
                return data, self._source_fingerprint(pak, cand)
        # 3) Ит.42: workshop-карты (веста locate_map_vpk parity):
        # архив назван по ID workshop-предмета, имя карты - во
        # ВНУТРЕННЕМ entry; bounded-индекс по содержимому.
        for cand_vpk, cand_entry in self._workshop_index().get(name, []):
            data = self._read_direct_world_physics(cand_vpk, cand_entry)
            if data:
                return data, self._source_fingerprint(cand_vpk, cand_entry)
        # step-3b) it.51: vesta workshop shape-(b) - a whole-map VPK stored
        # as a nested contiguous entry maps/<name>.vpk, opened in memory
        # (open_embedded parity). Fail-open: corrupt blob / inner VPK -> None.
        for cand_vpk, cand_entry in self._workshop_nested_index().get(name, []):
            data = self._read_nested_world_physics(map_name, cand_vpk, cand_entry)
            if data:
                return data, self._source_fingerprint(cand_vpk, cand_entry)
        return None, None

    # ==================== кэш ====================
    def _cache_path(self, map_name: str):
        p = os.path.join(os.path.dirname(__file__), "..", "..", "cache", "geometry",
                        f"{map_name.lower()}.pkl")
        return os.path.abspath(p)

    def _load_cache(self, map_name: str, max_bytes: int):
        """Прочитать pickle-кэш v4 -> (BVH, source) или (None, None).

        `source` - отпечаток источника geometry, из которого собран кэш
        (см. `_source_fingerprint`). У старых кэшей его нет -> (BVH, None):
        кэш рабочий, но актуальность проверить нельзя, поэтому _build_worker
        один раз пересоберёт карту и запишет отпечаток.

        `max_bytes` - порог размера файла: крупные кэши не читаем (вернём
        None и пустим фоновую сборку). Версионность обязательна: старый/не
        flat-кэш молча отбрасывается и пересобирается. Файл может быть
        ZSTD-сжатым (новое) или обычным pickle (старое) - _cache_decompress
        разбирает оба."""
        cache_path = self._cache_path(map_name)
        try:
            if not os.path.exists(cache_path):
                return None, None
            if os.path.getsize(cache_path) > max_bytes:
                return None, None
            with open(cache_path, "rb") as f:
                data = pickle.loads(_cache_decompress(f.read()))
            if not isinstance(data, dict) or data.get("cache_version") != CACHE_VERSION:
                return None, None
            if not _cache_bvh_valid(data):
                return None, None
            bvh = BVH.from_flat(
                data["flat"], data["grid"], data["cell_size"],
                data["origin"], data.get("cmin"), data.get("cmax"),
                count=data.get("count"),
            )
            return bvh, data.get("source")
        except Exception:
            return None, None

    # ==================== публичное: неблокирующее ====================
    def load_map(self, map_name: str, force: bool = False):
        """Вернуть ТЕКУЩЕЕ доступное BVH и (если нужно) запустить фоновую сборку.

        НЕ блокируется на тяжёлом построении: при смене карты/force возвращает
        доступное (или None) и пушит сборку в поток. Готовый результат
        подставляется атомарно; collision читает LOADER.current_bvh() "на
        лету". При смене мира старая BVH СБРАСЫВАЕТСЯ в None: трассировать
        рейки по геометрии чужой карты нельзя (триггер/аим/видимость).

        Кэш: только фон (см. ниже) - синхронное чтение фризит оверлей."""
        if self.bvh is not None and self.map_name == map_name and not force:
            return self.bvh
        # Кэш читаем ТОЛЬКО в фоне: распаковка pickle (11-45 МБ -> 2-15 c)
        # синхронно фризит поток оверлея, а оверлей - это и радар, и ESP:
        # на секунды "пропадает" всё (жалоба: "на радаре ничего не видно").
        # Другой мир, чем загруженная BVH: инвалидируем старую, пока
        # фоновая сборка нового не готова.
        if self.map_name != map_name or self.bvh is not None:
            with self._lock:
                self.bvh = None
                self.tri_count = 0
        # фоновая сборка (она сама проверит крупный кэш, см. _build_worker)
        self._spawn_build(map_name, force)
        return None

    def set_needed(self, flag: bool, owner: str = "default"):
        """Заявка на BVH от конкретной фичи.

        need_bvh True, пока хотя бы один владелец просит геометрию. Раньше
        флаг был один: радар, получив картинку из кэша, гасил его и тем самым
        отключал BVH у проверки видимости ESP (fail-open - все "видимы").
        """
        try:
            with self._need_lock:
                self._needed[owner] = bool(flag)
                self.need_bvh = any(self._needed.values())
        except Exception:
            pass

    def current_bvh(self):
        """Неблокирующий peek "готовой ли уже сборка" (для collision.trace_ray)."""
        return self.bvh

    def forget_map(self, map_name: str):
        """Сменить имя мира, выбросив геометрию прошлой карты (без сборки).

        Ветка ensure_map_loaded "BVH сейчас не нужен" раньше только писала
        имя карты в CollisionWorld, а LOADER оставался со старой BVH. После
        включения проверки видимости current_bvh() был не None -> сборка
        новой карты не запускалась, и лучи трассировались по геометрии
        ПРОШЛОЙ карты: ложные "видно"/"не видно" до перезапуска чита.
        """
        try:
            with self._lock:
                if self.map_name == map_name:
                    return
                self.bvh = None
                self.tri_count = 0
                self.map_name = map_name
                # Недостроенная сборка прошлой карты не должна опубликоваться
                # (её _publish/_finally сверяют _building_key).
                self._building_key = None
                self._building_map = None
        except Exception:
            pass

    def is_ready(self, map_name: Optional[str] = None) -> bool:
        target = map_name or self.map_name
        return self.bvh is not None and (not target or self.map_name == target)

    # ==================== фоновая сборка ====================
    def _spawn_build(self, map_name: str, force: bool):
        key = (map_name, force)
        # Негативный мемоар: для безисточниковой карты
        # не поднимаем поток сборки каждые 5 с;
        # пере-обнаружение — через _NO_SOURCE_RETRY_SECS.
        now = time.time()
        ts = self._no_source.get(map_name)
        if not force and ts is not None and (now - ts) < _NO_SOURCE_RETRY_SECS:
            return
        with self._lock:
            if self._build_thread is not None and self._build_thread.is_alive() \
                    and self._building_key == key:
                return
            t = threading.Thread(target=self._build_worker, args=(map_name, force),
                                 name=f"bvh-build-{map_name}", daemon=True)
            self._build_thread = t
            self._building_map = map_name
            self._building_key = key
        t.start()

    def _publish(self, bvh, tris_count, map_name, force):
        """Атомарно подставить готовый результат (только если сборка ещё наша).

        Перед публикацией собираем нативный индекс под DLL (CSR + хеш-таблица,
        ~0.3 с). Это обязательно: `native.trace_hit` работает только по
        индексу, и без него помощник гранат "пролетал сквозь пол" (в процессе
        оверлея индекс никто не строил - воркер трекинга живёт отдельным
        процессом). Сборка идёт в этом же фоновом потоке, не в кадре.
        """
        try:
            from . import native as _native
            if _native.available():
                _native.get_index(bvh)
        except Exception:
            pass
        with self._lock:
            if self._building_key == (map_name, force):
                self.bvh = bvh
                self.map_name = map_name
                self.tri_count = tris_count
                self._building_map = None
                self._building_key = None
                # источник появился / кэш собран: сбрасываем негативный мемоар
                self._no_source.pop(map_name, None)

    def _mark_no_source(self, map_name: str, reason=None):
        """Запомнить, что для карты нет источника геометрии, и один раз
        пояснить пользователю почему.

        Мемо (map -> ts) глушит поток сборки на каждом ensure_map_loaded
        (~каждые 5 с): без источника/кэша/VPK, 0 треугольников или сбой
        сборки не плодим зомби-поток. Пере-поиск через _NO_SOURCE_RETRY_SECS
        (самовосстановление: докачка VPK / замена повреждённого файла).
        force=True всегда обходит мемо (явный повтор сборки).
        Лог - однократный на карту (по первому сбою), с причиной."""
        self._no_source[map_name] = time.time()
        key = map_name.lower()
        if key in self._no_source_logged:
            return
        self._no_source_logged.add(key)
        why = reason or "нет ни кэша, ни VPK (world_physics не найден)"
        msg = ("[bvh] %s: геометрии нет (%s). Трейсы отключены "
               "(bvh_line_of_sight fail-open). Повторный поиск через %d c."
               % (map_name, why, int(_NO_SOURCE_RETRY_SECS)))
        try:
            from functions import logutil
            logutil.info(msg)
        except Exception:
            pass

    def _build_worker(self, map_name: str, force: bool):
        try:
            self._last_error = ""
            cached_bvh = None
            cached_src = None
            # Крупный кэш: main-поток его не читает (load_map), читаем мы.
            if not force:
                cached_bvh, cached_src = self._load_cache(
                    map_name, max_bytes=(1 << 60))  # без порога
            if cached_bvh is not None:
                if cached_src is not None and self._cache_source_fresh(cached_src):
                    # Источник не менялся - геометрию не пересобираем.
                    self._publish(cached_bvh, len(cached_bvh.triangles),
                                  map_name, force)
                    try:
                        from functions import logutil
                        logutil.debug(f"[bvh] {map_name}: кэш актуален")
                    except Exception:
                        pass
                    return
                try:
                    from functions import logutil
                    if cached_src is None:
                        logutil.info(f"[bvh] {map_name}: кэш без отпечатка "
                                     f"источника, разовая пересборка")
                    else:
                        logutil.info(f"[bvh] {map_name}: источник изменился, "
                                     f"пересборка кэша")
                except Exception:
                    pass

            phys, source_fp = self._extract_world_physics(map_name)
            if not phys:
                self._last_error = f"world_physics.vmdl_c не найден для {map_name}"
                if cached_bvh is not None:
                    # Источник недоступен (карта удалена/VPK не читается), но
                    # старый кэш есть: геометрия лучше, чем fail-open. При
                    # следующем заходе попробуем пересобрать снова.
                    self._publish(cached_bvh, len(cached_bvh.triangles),
                                  map_name, force)
                    try:
                        from functions import logutil
                        logutil.info(f"[bvh] {map_name}: источник не найден, "
                                     f"использую прежний кэш")
                    except Exception:
                        pass
                    return
                self._mark_no_source(map_name)
                return
            tris = parse_world_physics(phys)
            if not tris:
                self._last_error = f"0 треугольников для {map_name}"
                if cached_bvh is not None:
                    self._publish(cached_bvh, len(cached_bvh.triangles),
                                  map_name, force)
                    return
                self._mark_no_source(map_name, reason="0 треугольников в world_physics")
                return
            bvh = BVH(tris)
            # кэш: версионный, ZSTD-сжатый, атомарный (tmp + os.replace).
            # Треугольники пишем плоским float32-буфером (v4): разбор такого
            # кэша - доли секунды вместо 10-16 c на списке Triangle+Vec3.
            # "source" - отпечаток VPK-записи world_physics: при следующем
            # заходе на карту кэш переиспользуется только если источник тот же.
            try:
                cache_path = self._cache_path(map_name)
                os.makedirs(os.path.dirname(cache_path), exist_ok=True)
                tmp = cache_path + ".tmp"
                payload = pickle.dumps(
                    {"cache_version": CACHE_VERSION,
                     "count": len(tris),
                     "flat": bvh.to_flat(),
                     "grid": bvh.grid,
                     "cell_size": bvh.cell_size,
                     "origin": (bvh.origin.x, bvh.origin.y, bvh.origin.z),
                     "cmin": bvh.cmin,
                     "cmax": bvh.cmax,
                     "source": source_fp},
                    protocol=pickle.HIGHEST_PROTOCOL)
                with open(tmp, "wb") as f:
                    f.write(_cache_compress(payload))
                os.replace(tmp, cache_path)
            except Exception:
                pass
            # объекты Triangle больше не нужны: дальше трейс идёт по flat-
            # буферу (быстрее и в разы меньше RAM)
            try:
                bvh.shrink()
            except Exception:
                pass
            self._publish(bvh, len(tris), map_name, force)
            try:
                from functions import logutil
                logutil.info(f"[bvh] {map_name}: {len(tris)} треугольников, "
                             f"{bvh.node_count} ячеек сетки")
            except Exception:
                pass
        except Exception as e:
            self._last_error = f"{e!r}"
            # Исключение (повреждённый VPK, ошибка парсинга KV3, OOM):
            # мемоизируем сбой, чтобы поток не повторялся каждые 5 с;
            # пере-поиск через _NO_SOURCE_RETRY_SECS (файл можно докачать).
            self._mark_no_source(map_name, reason="сбой сборки: %s" % type(e).__name__)
            try:
                from functions import logutil
                logutil.error(f"[bvh] сборка {map_name} не удалась: {e!r}")
            except Exception:
                pass
        finally:
            with self._lock:
                if self._building_key == (map_name, force):
                    self._building_map = None
                    self._building_key = None


LOADER = MapBVHLoader()
