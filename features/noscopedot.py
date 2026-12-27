import os
import json
import time

from functions import memfuncs
from functions import calculations

# Диагностика точки ноускопа (runtime-лог вне дерева проекта).
_state_ts = 0.0

# Кэш ЖИВОГО состояния (зум/живь/оружие). Эти данные меняются редко (смена оружия, вход/выход из
# зума), а читались каждый кадр: 7+ чтений памяти на КАДР (~2000/с впустую).
LIVE_TTL = 0.04
_live_cache = {"ts": 0.0, "lp": 0, "el": 0, "zoomed": False,
               "alive": False, "widx": -1, "zl": -1}

try:
    from features.esp.colors import resolve_color
except Exception:
    resolve_color = None

# Definition index'ы снайперских винтовок
SNIPER_ITEM_IDS = frozenset({9, 40, 38, 11})   # AWP, SSG08, SCAR-20, G3SG1

# Границы клампа настроек (слайдеры в GUI имеют те же диапазоны)
RADIUS_MIN, RADIUS_MAX = 1.0, 12.0
OPACITY_MIN, OPACITY_MAX = 10, 100

# --- Структурные константы entity-листа ---
ENT_BUCKET_STEP = 0x8
ENT_IDENTITY = 0x10
ENT_STRIDE = 112
HANDLE_SER_MASK = 0x7FFF
HANDLE_IDX_MASK = 0x1FF

# Поля схемы: каждое ИЗ СВОЕГО КЛАССА
_SCHEMA_NEEDS = (
    ("C_BasePlayerPawn", "m_pWeaponServices"),
    ("CPlayer_WeaponServices", "m_hActiveWeapon"),
    ("C_EconEntity", "m_AttributeManager"),
    ("C_AttributeContainer", "m_Item"),
    ("C_EconItemView", "m_iItemDefinitionIndex"),
    ("C_CSWeaponBaseGun", "m_zoomLevel"),
    # ESP: патроны (магазин/запас) и носитель бомбы.
    ("C_BaseEntity", "m_nSubclassID"),
    ("CBasePlayerWeaponVData", "m_iMaxClip1"),
    ("C_BasePlayerWeapon", "m_iClip1"),
    ("C_BasePlayerWeapon", "m_pReserveAmmo"),
    ("C_BaseEntity", "m_hOwnerEntity"),
    ("CPlayer_WeaponServices", "m_hMyWeapons"),
)

_REPO = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

_schema = None
_col_cache = {}
_wpn_cache = {"h": -1, "idx": -1, "zl": -1, "ent": 0}


def _get_schema():
    """Словарь поле -> оффсет, каждое поле из своего класса. Один раз
    за жизнь процесса."""
    global _schema
    if _schema is not None:
        return _schema
    data = {}
    try:
        with open(os.path.join(_REPO, "output", "client_dll.json"), "r", encoding="utf-8") as f:
            jd = json.load(f)
        classes = jd.get("client.dll", {}).get("classes", {})
        for cname, fname in _SCHEMA_NEEDS:
            cdata = classes.get(cname)
            if not cdata:
                continue
            val = (cdata.get("fields") or {}).get(fname)
            if val is not None:
                data[fname] = int(val)
    except Exception:
        pass
    _schema = data
    return data


def _dot_color(hexstr):
    """Цвет точки: resolve_color - путь всего рендера проекта. Кэш по
    входной строке."""
    c = _col_cache.get(hexstr)
    if c is not None:
        return c
    try:
        h = (hexstr or "FFFFFF").lstrip("#").strip()
        h = h[:6].upper() if len(h) >= 6 else "FFFFFF"
    except Exception:
        h = "FFFFFF"
    result = "#" + h
    if resolve_color is not None:
        try:
            result = resolve_color("#" + h)
        except Exception:
            result = "#" + h
    _col_cache[hexstr] = result
    return result


def _weapon_index(proc, client_base, local_pawn, o, sch):
    """(idx, zl) активного оружия. ent по handle-пути (конвенция
    ESP-сканера), индекс - uint16 по каноничной вложенной композиции
    (ent + AM + Item + idx). uint16 ОБЯЗАТЕЛЬНО: int32 затягивает
    соседнее m_iEntityQuality в старшую половину (0x40000-мусор).
    Кэш по handle + сверка сущности: handle в CS2 ПЕРЕИСПОЛЬЗУЕТСЯ, без
    сверки кэш отдаёт индекс ПРЕДЫДУЩЕГО оружия (точка ноускопа "умирала"
    после смены оружия - тот же баг, что был в ESP и фовченджере)."""
    ws_off = sch.get("m_pWeaponServices", 0)
    aw_off = sch.get("m_hActiveWeapon", 0)
    am_off = sch.get("m_AttributeManager", 0)
    item_off = sch.get("m_Item", 0)
    idx_off = sch.get("m_iItemDefinitionIndex", 0)
    zl_off = sch.get("m_zoomLevel", 0)
    if not (ws_off and aw_off and am_off and item_off and idx_off):
        return None
    try:
        ws = memfuncs.ProcMemHandler.ReadPointer(proc, local_pawn + ws_off)
        if not ws:
            return None
        try:
            handle = int(memfuncs.ProcMemHandler.ReadUInt(proc, ws + aw_off))
        except Exception:
            handle = int(memfuncs.ProcMemHandler.ReadInt(proc, ws + aw_off)) & 0xFFFFFFFF
        if not handle:
            # Нет оружия (смерть/межраунд) - кэш сбрасываем
            _wpn_cache.update(h=-1, idx=-1, zl=-1, ent=0)
            return None
        index = handle & HANDLE_SER_MASK
        el = memfuncs.ProcMemHandler.ReadPointer(proc, client_base + o.dwEntityList)
        if not el:
            return None
        le = memfuncs.ProcMemHandler.ReadPointer(
            proc, el + ENT_BUCKET_STEP * (index >> 9) + ENT_IDENTITY)
        if not le:
            return None
        ent = memfuncs.ProcMemHandler.ReadPointer(
            proc, le + ENT_STRIDE * (index & HANDLE_IDX_MASK))
        if not ent:
            return None
        # Кэш валиден только если в слоте всё ещё та же сущность. m_zoomLevel НЕ кэшируем: он меняется по
        # ПКМ при том же оружии (первое нажатие/второй зум/выход), и старое значение врало бы…
        if handle == _wpn_cache["h"] and ent == _wpn_cache["ent"]:
            _wpn_cache["zl"] = _read_zl(proc, ent, zl_off)
            return (_wpn_cache["idx"], _wpn_cache["zl"])
        # Индекс: uint16 по вложенной композиции атрибутов (калибровка)
        widx = int(memfuncs.ProcMemHandler.ReadUShort(proc, ent + am_off + item_off + idx_off))
        zl = -1
        if zl_off:
            try:
                zl = int(memfuncs.ProcMemHandler.ReadInt(proc, ent + zl_off))
            except Exception:
                pass
        _wpn_cache.update(h=handle, idx=widx, zl=zl, ent=ent)
        return (widx, zl)
    except Exception:
        return None


def _read_zl(proc, ent, zl_off):
    """m_zoomLevel оружия: 0 = вне прицела, 1/2 = уровень зума, -1 = не прочитан."""
    if not zl_off:
        return -1
    try:
        return int(memfuncs.ProcMemHandler.ReadInt(proc, ent + zl_off))
    except Exception:
        return -1


def _game_shows_scope(proc, lp, o):
    """Игра САМА показывает скоп: `m_bIsScoped == 1` либо нативный зум-FOV
    (`0 < m_iFOV < 89`). Это то, что видно на экране, независимо от наших
    записей."""
    try:
        if hasattr(o, 'm_bIsScoped') and getattr(o, 'm_bIsScoped'):
            try:
                if memfuncs.ProcMemHandler.ReadInt(proc, lp + o.m_bIsScoped) == 1:
                    return True
            except Exception:
                pass
    except Exception:
        pass
    try:
        if hasattr(o, 'm_pCameraServices') and hasattr(o, 'm_iFOV'):
            cam = memfuncs.ProcMemHandler.ReadPointer(proc, lp + o.m_pCameraServices)
            if cam:
                cf = memfuncs.ProcMemHandler.ReadInt(proc, cam + o.m_iFOV)
                if 0 < cf < 89:
                    return True
    except Exception:
        pass
    return False


def _scope_held(Options):
    """fovchanger снял чёрноту и держит скоп прямо сейчас (NoScopeActive) либо
    держит широкий FOV 1-го зума (NoScopeWideZoom). В этом состоянии игра
    скоп НЕ показывает (m_bIsScoped=0, FOV широкий), но игрок в прицеле -
    флаги ведёт fovchanger, здесь только чтение."""
    if Options is None:
        return False
    try:
        return bool(Options.get("NoScopeActive", False)
                    or Options.get("NoScopeWideZoom", False))
    except Exception:
        return False


def _in_scope(proc, lp, o, widx=-1, zl=-1, Options=None):
    """В прицеле ли игрок. ЕДИНЫЙ эталон для точки ноускопа, кастомного
    прицела и оверлея (крест/круг).

    Первичный признак - `m_zoomLevel` (1/2 = в прицеле), как в fovchanger
    (правка 2026-12-11): FOV пишем МЫ САМИ (снятие чёрноты скопа, FovChanger),
    поэтому он только фоллбэк - и только для не-снайперок: поле
    `m_zoomLevel` есть лишь у `C_CSWeaponBaseGun`, у ножей/гранат по этому
    смещению лежит мусор.

    НО `m_zoomLevel` одного НЕ ХВАТАЕТ: после выстрела AWP игра делает
    авто-анзум, а zl остаётся 1 (факт из трейса 16.12: до 14 с подряд), потому
    что мы же держим `m_bIsScoped=0` и её стейт-машина не завершает выход.
    Поэтому zl>0 подтверждается тем, что скоп чем-то виден: игра показывает
    скоп (`_game_shows_scope`) или fovchanger держит снятую чёрноту
    (`_scope_held`). Иначе оверлей/точка висят после выстрела.
    """
    if widx in SNIPER_ITEM_IDS and zl >= 0:
        if zl <= 0:
            return False
        return bool(_game_shows_scope(proc, lp, o) or _scope_held(Options))
    # zl нет (не-снайперка или не прочитан): игра показывает скоп или
    # fovchanger держит снятый скоп снайперки.
    if _game_shows_scope(proc, lp, o):
        return True
    return bool(_scope_held(Options) and widx in SNIPER_ITEM_IDS)


def _noscope_dot_enabled(Options):
    """Точка рисуется только в режиме "Точка" (мультипозиционный тумблер
    NoScopeCrosshairMode). Фоллбек на старый bool EnableNoScopeDot, если
    режим ещё не мигрирован."""
    try:
        mode = Options.get("NoScopeCrosshairMode")
    except Exception:
        mode = None
    if mode is None:
        try:
            return bool(Options.get("EnableNoScopeDot", False))
        except Exception:
            return False
    return str(mode or "Выкл") == "Точка"


def build_cfg(Options):
    """Кэшируемые параметры точки (цвет/прозрачность/радиус/наличие).
    Как и у кастомного прицела: эти значения меняются ТОЛЬКО из окна чита,
    поэтому читаются редко (static.py) — не каждый кадр. Наличие может
    дёргаться хоткеем вне GUI — оно обновляется по таймеру отдельно."""
    try:
        radius = float(Options.get("NoScopeDot_radius", 5.0))
    except Exception:
        radius = 5.0
    radius = max(RADIUS_MIN, min(RADIUS_MAX, radius))
    try:
        opacity = int(Options.get("NoScopeDot_opacity", 80))
    except Exception:
        opacity = 80
    opacity = max(OPACITY_MIN, min(OPACITY_MAX, opacity)) / 100.0
    try:
        color = Options.get("NoScopeDot_color", "#FFFFFF") or "#FFFFFF"
    except Exception:
        color = "#FFFFFF"
    return {
        "enabled": _noscope_dot_enabled(Options),
        "radius": radius,
        "opacity": opacity,
        "color": _dot_color(color),
    }


def refresh_flags(cfg, Options):
    """Обновить в cfg только наличие (enabled) — его могут дёргать хоткеи
    вне GUI. Геометрия (цвет/радиус/прозрачность) не трогается: вне
    открытого окна она не меняется."""
    try:
        cfg["enabled"] = _noscope_dot_enabled(Options)
    except Exception:
        pass
    return cfg


def draw(processHandle, clientBaseAddress, Offsets, Options, pme):
    """Обратная совместимость: чтение настроек каждый кадр + рисование.
    Рендер-цикл больше не зовёт (статичный слой кэширует через
    build_cfg/refresh_flags/draw_cfg); сохранено для внешних вызовов."""
    draw_cfg(pme, processHandle, clientBaseAddress, Offsets,
             build_cfg(Options), Options)


def draw_cfg(pme, processHandle, clientBaseAddress, Offsets, cfg,
             Options=None):
    """Точка ноускопа по КЭШИРОВАННОЙ конфигурации (cfg). Живые гейты
    (зум/жив/оружие) проверяются здесь каждый кадр: это игровое состояние,
    а не настройки. Выключен -> нулевая цена (один выход).

    Options (необязательно): нужен для флага NoScopeWideZoom - режима "обычный
    FOV при скопе". Там m_bIsScoped=0 и FOV=105, поэтому обычные признаки
    зума молчат, а точка ноускопа считала себя "вне прицела" и рисовалась
    прямо в первом зуме (жалоба 16.12)."""
    try:
        if not cfg.get("enabled"):
            return
        o = Offsets.offset
        # Режим "обычный FOV при скопе": fovchanger снял чёрноту и держит
        # широкий FOV. Игрок В ПРИЦЕЛЕ, точка ноускопа не нужна.
        try:
            wide_zoom = bool(Options.get("NoScopeWideZoom", False)) \
                if Options is not None else False
        except Exception:
            wide_zoom = False

        # Локальный павн + кэш живого состояния (зум/живь/оружие).
        _now = time.time()
        c = _live_cache
        if (_now - c["ts"]) >= LIVE_TTL:
            c["ts"] = _now
            lp = 0
            try:
                lp = memfuncs.ProcMemHandler.ReadPointer(
                    processHandle, clientBaseAddress + o.dwLocalPlayerPawn)
            except Exception:
                pass
            c["lp"] = lp
            c["el"] = 0
            try:
                c["el"] = memfuncs.ProcMemHandler.ReadPointer(
                    processHandle, clientBaseAddress + o.dwEntityList) or 0
            except Exception:
                c["el"] = 0
            # Оружие первым: m_zoomLevel - первичный признак "в прицеле".
            c["widx"] = -1
            c["zl"] = -1
            if lp and c["el"]:
                try:
                    _res = _weapon_index(processHandle, clientBaseAddress, lp, o,
                                         _get_schema())
                    if _res is not None:
                        c["widx"] = _res[0]
                        c["zl"] = _res[1]
                except Exception:
                    c["widx"] = -1
                    c["zl"] = -1
            # Зум: m_zoomLevel снайперки (1/2), фоллбэк - m_bIsScoped/низкий FOV.
            c["zoomed"] = _in_scope(processHandle, lp, o, c["widx"], c["zl"],
                                    Options) if lp else False
            # Жив? (байт, 0 = жив)
            alive = False
            if lp:
                try:
                    alive = int(memfuncs.ProcMemHandler.ReadBytes(
                        processHandle, lp + o.m_lifeState, 1)[0]) == 0
                except Exception:
                    pass
            c["alive"] = alive
        lp = c["lp"]
        zoomed = c["zoomed"]
        alive = c["alive"]
        widx = c["widx"]


        if lp and not zoomed and not wide_zoom and alive:
            if widx >= 0:
                if widx in SNIPER_ITEM_IDS:
                    try:
                        col = pme.fade_color(cfg["color"], cfg["opacity"])
                    except Exception:
                        col = cfg["color"]
                    _ncx, _ncy = calculations.native_crosshair_center()
                    pme.draw_circle(int(_ncx), int(_ncy),
                                    int(round(cfg["radius"])), color=col)
                    _log_state(cfg, True, zoomed, alive, widx)
                else:
                    _log_state(cfg, False, zoomed, alive, widx)
            else:
                _log_state(cfg, False, zoomed, alive, -1)
        else:
            _log_state(cfg, False, zoomed or wide_zoom, alive, -1)

    except Exception:
        # Фича подтверждена: молча не рвём кадр оверлея
        pass


def _log_state(cfg, drawn, zoomed, alive, widx):
    """Диагностика точки ноускопа: строка раз в секунду в runtime-лог
    (вне дерева проекта, см. globals.log_path). Помогает разобрать, почему
    точка не рисуется (гейт зума/жизни/оружия), без гадания."""
    global _state_ts
    now = time.time()
    if now - _state_ts < 1.0:
        return
    _state_ts = now
    try:
        import globals as _globals
        _lp = _globals.log_path("noscope_state.log")
        if not _lp:
            return
        with open(_lp, "a", encoding="utf-8") as _f:
            try:
                from features.esp.core import WEAPON_NAMES as _WN
                _wn = _WN.get(widx, "?")
            except Exception:
                _wn = "?"
            _f.write("t=%.1f enabled=%s drawn=%s zoomed=%s alive=%s widx=%s(%s) sniper=%s\n"
                     % (now, int(bool(cfg.get("enabled"))), int(bool(drawn)),
                        int(bool(zoomed)), int(bool(alive)), widx, _wn,
                        int(widx in SNIPER_ITEM_IDS)))
    except Exception:
        pass
