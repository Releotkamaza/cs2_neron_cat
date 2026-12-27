import time
from functions import memfuncs
from functions import logutil
from functions.process_watcher import ProcessConnector

_SPEC_LOG_LEVEL = 0

def set_spec_log_level(level: int):
    global _SPEC_LOG_LEVEL
    try:
        _SPEC_LOG_LEVEL = max(0, min(2, int(level)))
    except Exception:
        _SPEC_LOG_LEVEL = 0
    if logutil.is_debug_enabled():
        _SPEC_LOG_LEVEL = 2

def _log(level: int, msg: str):
    if _SPEC_LOG_LEVEL >= level:
        logutil.debug(msg)

# Кэш цветов панели по (фон, текст): ползунки общие для всех панелей, значения меняются вручную,
# поэтому кэш маленький и чистится при переполнении.
_PANEL_CACHE = {}

def _panel_colors(pme, bg_opacity=92, text_opacity=100):
    key = (int(bg_opacity), int(text_opacity))
    cols = _PANEL_CACHE.get(key)
    if cols is not None:
        return cols
    try:
        bg_a = max(0.0, min(1.0, float(bg_opacity) / 100.0))
        txt_a = max(0.0, min(1.0, float(text_opacity) / 100.0))
    except Exception:
        # Битое значение непрозрачности -> фон непрозрачный: панель с
        # случайной прозрачностью поверх игры читалась бы хуже, чем чёрная.
        bg_a, txt_a = 1.0, 1.0
    cols = {
        # bg_a - ИТОГОВАЯ непрозрачность фона: 100% = непрозрачный.
        "border": pme.fade_color(pme.get_color("#965CFF"),
                                 min(1.0, 0.45 + 0.55 * bg_a)),
        "bg":     pme.fade_color(pme.get_color("#150B1A"), bg_a),
        "accent": pme.fade_color(pme.get_color("#965CFF"),
                                 min(1.0, 0.85 * bg_a + 0.15)),
        "title":  pme.fade_color(pme.get_color("#F5F2FC"), txt_a),
        "name":   pme.fade_color(pme.get_color("#E4DDF2"), txt_a),
    }
    if len(_PANEL_CACHE) > 32:
        _PANEL_CACHE.clear()
    _PANEL_CACHE[key] = cols
    return cols

OBS_MODE_NONE      = 0
OBS_MODE_DEATHCAM  = 1
OBS_MODE_FREEZECAM = 2
OBS_MODE_FIXED     = 3
OBS_MODE_IN_EYE    = 4
OBS_MODE_CHASE     = 5
OBS_MODE_ROAMING   = 6

MODE_NAMES = {
    OBS_MODE_NONE:      "NONE",
    OBS_MODE_DEATHCAM:  "DEATHCAM",
    OBS_MODE_FREEZECAM: "FREEZECAM",
    OBS_MODE_FIXED:     "FIXED",
    OBS_MODE_IN_EYE:    "IN_EYE",
    OBS_MODE_CHASE:     "CHASE",
    OBS_MODE_ROAMING:   "ROAMING",
}

SCAN_INTERVAL_SEC = 0.50
MAX_ENTITIES      = 128
MASK64   = 0xFFFFFFFFFFFFFFFF
USER_LOW  = 0x0000000000100000
USER_HIGH = 0x00007FFFFFFFFFFF

# --- Структурные константы entity-листа ---
# Те же значения, что во всей кодовой базе (esp/core, nosmoke, aimbot, triggerbot, bhop); в дампах
# их нет по определению.
ENT_BUCKET_STEP = 0x8      # шаг бакетов entity list
ENT_IDENTITY = 0x10        # смещение CEntityIdentity в слоте
ENT_STRIDE = 112           # канонический stride слота
LIFESTATE_ALIVE = 0   # младший байт m_lifeState (поле 1 байт, 852); жив = 0
HANDLE_SER_MASK = 0x7FFF   # серийно-индексные биты handle
HANDLE_IDX_MASK = 0x1FF    # индекс внутри бакета

def to_u64(x):
    try:
        return int(x) & MASK64
    except Exception:
        return 0

def is_valid_ptr(p):
    p = to_u64(p)
    return USER_LOW <= p <= USER_HIGH

def rd_ptr(h, addr):
    try:
        p = memfuncs.ProcMemHandler.ReadPointer(h, addr)
        p = to_u64(p)
        return p if is_valid_ptr(p) else 0
    except Exception:
        return 0

def rd_int(h, addr):
    try:
        return memfuncs.ProcMemHandler.ReadInt(h, addr) & 0xFFFFFFFF
    except Exception:
        return 0

def rd_bool(h, addr):
    try:
        return bool(memfuncs.ProcMemHandler.ReadBool(h, addr))
    except Exception:
        return False

def rd_bytes(h, addr, n):
    try:
        return memfuncs.ProcMemHandler.ReadBytes(h, addr, n)
    except Exception:
        return b""

def read_cstr_utf8(h, addr, maxlen=64):
    if not addr:
        return ""
    bs = rd_bytes(h, addr, maxlen)
    if not bs:
        return ""
    try:
        return bs.split(b"\x00", 1)[0].decode("utf-8", errors="ignore")
    except Exception:
        return ""

def read_controller_name(h, ctrl, off):
    p = rd_ptr(h, ctrl + off.m_sSanitizedPlayerName)
    s = read_cstr_utf8(h, p, 64) if p else ""
    if s:
        return s
    return read_cstr_utf8(h, ctrl + off.m_sSanitizedPlayerName, 64) or "UNKNOWN"

def ent_by_index_112(h, entlist_ptr, i):
    entry2 = rd_ptr(h, entlist_ptr + ENT_BUCKET_STEP * (i >> 9) + ENT_IDENTITY)
    if not entry2:
        return 0
    e = rd_ptr(h, entry2 + ENT_STRIDE * (i & HANDLE_IDX_MASK))
    return e if is_valid_ptr(e) else 0

def handle_to_ent_stride(h, entlist_ptr, handle, stride):
    h32 = handle & 0xFFFFFFFF
    if h32 == 0 or h32 == 0xFFFFFFFF:
        return 0
    bucket = (h32 & HANDLE_SER_MASK) >> 9
    idx    = (h32 & HANDLE_IDX_MASK)
    entry2 = rd_ptr(h, entlist_ptr + ENT_BUCKET_STEP * bucket + ENT_IDENTITY)
    if not entry2:
        return 0
    e = rd_ptr(h, entry2 + stride * idx)
    return e if is_valid_ptr(e) else 0

def handle_to_ent_adaptive(h, entlist_ptr, handle):
    # Канон - 112. Ветка 120 - рудимент адаптации к прошлой смене stride,
    # на актуальной игре мертва; оставлена до отдельного решения о сносе.
    e = handle_to_ent_stride(h, entlist_ptr, handle, 112)
    if e:
        return e, 112
    e = handle_to_ent_stride(h, entlist_ptr, handle, 120)
    if e:
        return e, 120
    return 0, 0

def is_dead(h, pawn, off):
    """Мёртв ли игрок. m_lifeState - один байт, жив = 0 (не 4-байтовый int)."""
    if not pawn:
        return False
    hp_off = getattr(off, "m_iHealth", 0)
    if hp_off:
        hp = rd_int(h, pawn + hp_off)
        if hp <= 0:
            return True
    life_off = getattr(off, "m_lifeState", 0)
    if life_off:
        raw = rd_bytes(h, pawn + life_off, 1)
        # как и раньше: если байт не прочитался - считаем мёртвым.
        if not raw or raw[0] != LIFESTATE_ALIVE:
            return True
    return False

def resolve_local_pawn(h, client, off, entlist_ptr):
    local_ctrl = rd_ptr(h, client + off.dwLocalPlayerController)
    if local_ctrl:
        hLocalPawn = rd_int(h, local_ctrl + off.m_hPlayerPawn)
        lp1, s1 = handle_to_ent_adaptive(h, entlist_ptr, hLocalPawn)
        if is_valid_ptr(lp1):
            return lp1, "A"
    lp2 = rd_ptr(h, client + off.dwLocalPlayerPawn)
    if is_valid_ptr(lp2):
        return lp2, "B(ptr)"
    return 0, "FAIL"

def SpectatorThreadFunction(Options, Offsets, Runtime):
    connector = ProcessConnector("cs2.exe", modules=["client.dll"])
    try:
        set_spec_log_level(int(Options.get("SpectatorLogLevel", 0)))
    except Exception:
        set_spec_log_level(0)

    off = Offsets.offset
    _log(1, "[spectator] thread started.")

    ALLOWED_MODES_BASE = {OBS_MODE_IN_EYE, OBS_MODE_CHASE, OBS_MODE_FREEZECAM}
    last_sig = None

    while True:
        try:
            hproc = connector.ensure_process()
            client = connector.ensure_module("client.dll")

            # Раз в проход (0.5 с): EnableShowSpectators и SpectatorAllowFixed - живые настройки, применяются
            # без рестарта воркера.
            try:
                if not bool(Options.get("EnableShowSpectators", False)):
                    Runtime.spectators = []
                    time.sleep(SCAN_INTERVAL_SEC)
                    continue
            except Exception:
                pass
            try:
                allow_fixed = bool(Options.get("SpectatorAllowFixed", True))
            except Exception:
                allow_fixed = True
            ALLOWED_MODES = ALLOWED_MODES_BASE | ({OBS_MODE_FIXED} if allow_fixed else set())

            entlist_ptr = rd_ptr(hproc, client + off.dwEntityList)
            if not entlist_ptr:
                Runtime.spectators = []
                time.sleep(SCAN_INTERVAL_SEC)
                continue

            game_rules = rd_ptr(hproc, client + getattr(off, "dwGameRules", 0))
            if game_rules:
                mw = rd_bool(hproc, game_rules + getattr(off, "m_bMatchWaitingForResume", 0)) if getattr(off, "m_bMatchWaitingForResume", 0) else False
                mr = rd_bool(hproc, game_rules + getattr(off, "m_bGameRestart", 0)) if getattr(off, "m_bGameRestart", 0) else False
                if mw or mr:
                    Runtime.spectators = []
                    time.sleep(SCAN_INTERVAL_SEC)
                    continue

            local_pawn, route = resolve_local_pawn(hproc, client, off, entlist_ptr)
            local_ctrl_ptr = rd_ptr(hproc, client + off.dwLocalPlayerController)
            local_hpawn_handle = rd_int(hproc, local_ctrl_ptr + off.m_hPlayerPawn) if local_ctrl_ptr else 0
            local_handle_idx = (local_hpawn_handle & HANDLE_SER_MASK) if local_hpawn_handle not in (0, 0xFFFFFFFF) else 0

            local_ctrl_idx = 0
            if local_ctrl_ptr:
                for i2 in range(1, MAX_ENTITIES):
                    if ent_by_index_112(hproc, entlist_ptr, i2) == local_ctrl_ptr:
                        local_ctrl_idx = i2
                        break

            if not is_valid_ptr(local_pawn):
                Runtime.spectators = []
                time.sleep(SCAN_INTERVAL_SEC)
                continue

            spectators = []
            for i in range(1, MAX_ENTITIES):
                ctrl = ent_by_index_112(hproc, entlist_ptr, i)
                if not ctrl:
                    continue
                if ctrl == local_ctrl_ptr:
                    continue

                name     = read_controller_name(hproc, ctrl, off)
                hObsPawn = rd_int(hproc, ctrl + off.m_hObserverPawn)
                hPawn    = rd_int(hproc, ctrl + off.m_hPlayerPawn)
                has_obs  = hObsPawn not in (0, 0xFFFFFFFF)
                has_pawn = hPawn not in (0, 0xFFFFFFFF)

                if not has_obs and not has_pawn:
                    continue

                player_pawn = 0
                if has_pawn:
                    player_pawn, _ = handle_to_ent_adaptive(hproc, entlist_ptr, hPawn)

                # Живой игрок никогда не наблюдатель (чинит "висящих" после респауна)
                if player_pawn and not is_dead(hproc, player_pawn, off):
                    continue

                observer_pawn = 0
                if has_obs:
                    observer_pawn, _ = handle_to_ent_adaptive(hproc, entlist_ptr, hObsPawn)

                if not observer_pawn:
                    if not player_pawn or not is_dead(hproc, player_pawn, off):
                        continue
                    observer_pawn = player_pawn

                obs_services = rd_ptr(hproc, observer_pawn + off.m_pObserverServices)
                if not obs_services and player_pawn and player_pawn != observer_pawn:
                    obs_services = rd_ptr(hproc, player_pawn + off.m_pObserverServices)

                mode = rd_int(hproc, obs_services + off.m_iObserverMode) if obs_services else 0

                hTarget = 0
                target_ent = 0
                target_idx = 0

                if obs_services:
                    hTarget = rd_int(hproc, obs_services + off.m_hObserverTarget)
                    if hTarget not in (0, 0xFFFFFFFF):
                        target_ent, _ = handle_to_ent_adaptive(hproc, entlist_ptr, hTarget)
                        target_idx = hTarget & HANDLE_SER_MASK

                view_entity = 0
                view_idx = 0

                if not target_ent and observer_pawn:
                    cam = rd_ptr(hproc, observer_pawn + off.m_pCameraServices)
                    if cam:
                        hView = rd_int(hproc, cam + off.m_hViewEntity)
                        if hView not in (0, 0xFFFFFFFF):
                            view_entity, _ = handle_to_ent_adaptive(hproc, entlist_ptr, hView)
                            view_idx = hView & HANDLE_SER_MASK

                match = bool(
                    (target_ent and (target_ent == local_pawn or target_ent == local_ctrl_ptr)) or
                    (view_entity and (view_entity == local_pawn or view_entity == local_ctrl_ptr)) or
                    (target_idx and (target_idx == local_handle_idx or target_idx == local_ctrl_idx)) or
                    (view_idx and (view_idx == local_handle_idx or view_idx == local_ctrl_idx))
                )

                if match and (mode in ALLOWED_MODES):
                    spectators.append({
                        "pawn": observer_pawn,
                        "mode": mode,
                        "mode_name": MODE_NAMES.get(mode, f"MODE_{mode}"),
                        "name": name or "UNKNOWN",
                    })

            Runtime.spectators = spectators
            sig = tuple(sorted((s["name"], s["pawn"], s["mode"]) for s in spectators))

            if sig != last_sig:
                if _SPEC_LOG_LEVEL >= 1:
                    if spectators:
                        names = ", ".join(s.get("name", "UNKNOWN") for s in spectators)
                        _log(1, f"[spectator] {len(spectators)} spectator(s): {names}")
                    else:
                        _log(1, "[spectator] no spectators")
                last_sig = sig

            time.sleep(SCAN_INTERVAL_SEC)

        except Exception as e:
            try:
                Runtime.spectators = []
            except Exception:
                pass
            logutil.debug(f"[spectator] exception: {e}")
            connector.invalidate()
            time.sleep(0.5)

def panel_pos(sw, sh, block_w, block_h, pos_x_pct, pos_y_pct, default_x, default_y):
    """Позиция панели оверлея. X - в % от свободного места по ширине,
    Y - в % ОТ ВЕРХНЕГО КРАЯ экрана: 0 = верх, 100 = низ (с зажимом, чтобы
    панель целиком влезала). None/недоступное значение -> легаси-позиция
    (default_x/default_y - прежний жёсткий вид панели). Результат зажат в
    экран (страховка при неточном block_w/block_h).

    Y привязан к верхнему краю намеренно: раньше он считался от свободного
    места (sh - block_h), и панель, у которой стало больше строк, уезжала
    вверх ровно на прирост высоты - визуально "росла в обе стороны" от
    центра. Теперь верхняя кромка стоит на месте, высота растёт только вниз."""
    def _axis(v, free, default):
        if v is None:
            return int(default)
        try:
            p = int(v)
        except Exception:
            return int(default)
        p = max(0, min(100, p))
        return int(free * p / 100.0)

    x = _axis(pos_x_pct, int(sw) - int(block_w), default_x)
    # Свободное место по Y здесь - высота экрана: точка отсчёта - верх панели.
    y = _axis(pos_y_pct, int(sh), default_y)
    x = max(0, min(x, max(0, int(sw) - int(block_w))))
    y = max(0, min(y, max(0, int(sh) - int(block_h))))
    return x, y


def render_spectator_block(
    pme,
    spectators,
    enabled=True,
    screen_size=None,
    pos_x_pct=None,   # X в % (0=левый край, 100=правый); None = легаси-вид
    pos_y_pct=None,   # Y в % (0=верх, 100=низ); None = легаси (по центру)
    # мёртв (тело использует _fd/font_id); оставлен для совместимости вызова из esp/core - снос…
    font_path=None,
    font_handle=None, # мёртв по той же причине
    font_size=16,
    font_id=None,
    bg_opacity=92,
    text_opacity=100,
    always=False,     # True: панель видна и при пустом списке (пассивный режим)
):
    try:
        if not enabled:
            return
        if not spectators and not always:
            return

        sw = sh = 0
        if isinstance(screen_size, (tuple, list)) and len(screen_size) >= 2:
            sw, sh = int(screen_size[0]), int(screen_size[1])
        else:
            try:
                sw, sh = pme.get_screen_size()
            except Exception:
                sw, sh = 1920, 1080

        names = []
        for s in spectators:
            names.append((s.get("name") or "UNKNOWN").strip())

        if not names:
            if not always:
                return
            names = ["Нет зрителей"]

        # Счётчик - по реальным зрителям: заглушка пустого списка не должна
        # превращаться в "Наблюдатели (1)".
        count = len(spectators) if spectators else 0
        title = "Наблюдатели ({}):".format(count)
        cols = _panel_colors(pme, bg_opacity, text_opacity)

        pad_x = 14
        pad_y = 10
        title_size = 16
        name_size = 15
        line_height = name_size + 6

        max_chars = max([len(title)] + [len(n) for n in names])
        block_w = max(220, pad_x * 2 + max_chars * 8)
        block_h = pad_y * 2 + title_size + 6 + (len(names) * line_height)

        x, y = panel_pos(sw, sh, block_w, block_h, pos_x_pct, pos_y_pct,
                         sw - block_w - 24, sh // 2 - block_h // 2)

        pme.draw_rectangle(x, y, block_w, block_h, cols["bg"])
        pme.draw_rectangle_lines(x, y, block_w, block_h, cols["border"], lineThick=1)
        pme.draw_rectangle(x, y, 3, block_h, cols["accent"])

        try:
            # Локальный импорт - НЕ поднимать на уровень модуля: esp/__init__ тянет core, core тянет spectator
            # - верхнеуровневый импорт даёт цикл.
            from features.esp.fonts import draw_text as _fd
            _fd(title, x + pad_x, y + pad_y, size=title_size, color=cols["title"])

            current_y = y + pad_y + title_size + 6
            for name in names:
                _fd(name, x + pad_x, current_y, size=name_size, color=cols["name"])
                current_y += line_height

        except Exception:
            if font_id is not None and hasattr(pme, "draw_font"):
                pme.draw_font(fontId=font_id, text=title, posX=x + pad_x, posY=y + pad_y,
                              fontSize=title_size, spacing=0, tint=cols["title"])

                current_y = y + pad_y + title_size + 6
                for name in names:
                    pme.draw_font(fontId=font_id, text=name, posX=x + pad_x, posY=current_y,
                                  fontSize=name_size, spacing=0, tint=cols["name"])
                    current_y += line_height

    except Exception as e:
        try:
            _log(1, f"[overlay/spec] draw error: {e}")
        except Exception:
            pass