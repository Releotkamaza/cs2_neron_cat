"""Помощник гранат: физика полёта с отскоками и детонацией по типу гранаты.

Что делает
----------
* Предпросмотр (в руках): дуга будущего броска от глаз игрока с учётом
  силы броска (m_flThrowStrength/m_bPinPulled), скорости оружия
  (CCSWeaponBaseVData::m_flThrowVelocity) и скорости движения игрока.
* Свои брошенные гранаты: траектория по фактическим сетевым
  m_vInitialPosition/m_vInitialVelocity (m_hThrower == локальный pawn).
* Чужие гранаты на сервере: то же для всех остальных m_hThrower.

Физика сверена с референсами (vesta simulation/grenade.cpp,
features/visuals/grenade_prediction.cpp):
  * шаг 1/64 с, гравитация sv_gravity * 0.4 (800 -> 320 u/s^2);
  * отскок: отражение от нормали * 0.45, доп. множитель при большой
    скорости и нормали вверх, остановка при малой скорости, максимум
    20 отскоков;
  * флешка/HE: таймер ~1.625-1.64 с (тик 105) даже в воздухе;
  * молотов/зажигательная: детонация при касании поверхности с
    нормалью z >= cos(30 град), либо по таймеру 2 с;
  * смок/декой: детонация при остановке (горизонтальная скорость
    < 0.1 / 0.2, проверка каждые 0.2 с) либо по таймеру 2 с.

Только чтение памяти: ничего в игру не пишется. Все оффсеты - из дампа
output/client_dll.json (ext/offsets.py), никакого хардкода оффсетов.

Настройки (globals.CHEAT_SETTINGS / settings.json):
    EnableGrenadeHelper        - включение (есть тоггл-хоткей)
    GrenadeHelperShowPreview   - показывать будущий бросок (граната в руках)
    GrenadeHelperShowOwn       - показывать свои брошенные гранаты
    GrenadeHelperShowOthers    - показывать чужие гранаты на сервере
    GrenadeHelperShowBounces   - метки отскоков
    GrenadeHelperShowLanding   - конечная точка: иконка гранаты (метка, если иконки нет)
    GrenadeHelper_color        - цвет траектории своих гранат (предпросмотр и свои)
    GrenadeHelperMarkerColor   - цвет меток отскоков своих гранат
    GrenadeHelperGrenadeColor  - цвет иконки своей гранаты в точке падения
    GrenadeHelperOtherColor    - цвет траектории чужих гранат
    GrenadeHelperOtherMarkerColor - цвет меток отскоков чужих гранат
    GrenadeHelperOtherGrenadeColor - цвет иконки чужой гранаты в точке падения
    GrenadeHelperThickness     - толщина линии дуги (1..5)

Размер иконки в точке падения не настраивается: он задаётся мировым
размером (LANDING_ICON_WORLD) и проецируется через view matrix, поэтому
ближе - крупнее, дальше - мельче (с клампами MIN/MAX_PX).
"""

import json
import math
import os
import time

import globals as _globals

from ext.datatypes import Vector3
from functions import calculations
from functions import logutil
from functions import memfuncs
from functions.process_watcher import ProcessConnector

# --- Игровые константы физики (не оффсеты) ---
SV_GRAVITY = 800.0
GRAVITY_SCALE = 0.4
BOUNCE_ELASTICITY = 0.45
SIM_DT = 1.0 / 64.0
SIM_MAX_TICKS = 1024
CONTACT_SKIN = 1.0 / 32.0
HIGH_SPEED_SQR = 96000.0
STOP_SPEED = 20.0
STOP_SPEED_SQR = 400.0
MAX_BOUNCES = 20
MAX_CONTACTS_PER_TICK = 4
FUSE_FLASH_HE = 1.5  # задержка: (tick - 8) * dt > 1.5 => тик 105 ~1.625 с.
FUSE_DELAYED_TICKS = 8
FUSE_OTHER = 2.0
MOLOTOV_MAX_DETONATE_SLOPE_DEG = 30.0
REST_CHECK_TICKS = int(0.2 / SIM_DT)  # 12 тиков = 0.2 с.
THROW_VELOCITY_DEFAULT = 750.0
THROW_VELOCITY_MIN = 15.0
THROW_VELOCITY_MAX = 750.0
# Бросок в прыжке: игра запоминает позу (углы, глаз, скорость) через 0.1 с после прыжка и берёт
# именно её для броска, выпущенного в окне -0.12..+0.19 с от прыжка (memorin.app…
JUMP_LATCH_DELAY = 0.10
JUMP_LATCH_VZ = 218.86838
JUMP_LATCH_WINDOW = 0.19
PITCH_CORRECTION_DIV = 9.0
PAWN_VELOCITY_SCALE = 1.25
LIFESTATE_ALIVE = 0   # m_lifeState живого игрока: 1 байт (852), жив = 0
FL_ONGROUND = 1

# --- Иконка точки падения ---
# Мировой размер иконки (ед.
LANDING_ICON_WORLD = 28.0
LANDING_ICON_MIN_PX = 12.0
LANDING_ICON_MAX_PX = 64.0
LANDING_ICON_DEFAULT_PX = 28.0

# --- Периодика/кэши (не оффсеты) ---
# 20 Гц: один пересчёт - до 3 мс (смок на большой карте).
PREVIEW_INTERVAL = 0.05
RUNTIME_TTL = 0.10           # снимок списка гранат из SharedRuntime
SCAN_INTERVAL_SEC = 0.15     # скан entity-list воркером трекинга
OPTS_REFRESH = 0.5
MAX_ENTITIES_CAP = 2048
FALLBACK_MAX_INDEX = 1024

# --- Структурные константы entity-листа ---
ENT_BUCKET_STEP = 0x8
ENT_IDENTITY = 0x10
ENT_STRIDE = 112
HANDLE_SER_MASK = 0x7FFF
HANDLE_IDX_MASK = 0x1FF
MASK64 = 0xFFFFFFFFFFFFFFFF
USER_LOW = 0x0000000000100000
USER_HIGH = 0x00007FFFFFFFFFFF

# --- Типы гранат ---
# m_iItemDefinitionIndex -> внутренний тип.
ITEM_KINDS = {
    43: "flash",
    44: "he",
    45: "smoke",
    46: "molotov",
    47: "decoy",
    48: "inc",
}

# CEntityIdentity::m_designerName -> тип.
PROJECTILE_KINDS = {
    "hegrenade_projectile": "he",
    "flashbang_projectile": "flash",
    "smokegrenade_projectile": "smoke",
    "molotov_projectile": "molotov",
    "incendiarygrenade_projectile": "inc",
    "decoy_projectile": "decoy",
}

# Пары (класс, поле) из output/client_dll.json.
_SCHEMA_NEEDS = (
    ("CEntityIdentity", "m_designerName"),
    ("CGameSceneNode", "m_vecAbsOrigin"),
    ("C_BaseEntity", "m_vecAbsVelocity"),
    ("C_BaseEntity", "m_nSubclassID"),
    ("C_BaseCSGrenadeProjectile", "m_vInitialPosition"),
    ("C_BaseCSGrenadeProjectile", "m_vInitialVelocity"),
    ("C_BaseCSGrenadeProjectile", "m_nBounces"),
    ("C_BaseCSGrenadeProjectile", "m_flSpawnTime"),
    ("C_BaseCSGrenadeProjectile", "m_nExplodeEffectTickBegin"),
    ("C_BaseGrenade", "m_hThrower"),
    ("C_BaseGrenade", "m_flDetonateTime"),
    ("C_SmokeGrenadeProjectile", "m_nSmokeEffectTickBegin"),
    ("C_SmokeGrenadeProjectile", "m_bDidSmokeEffect"),
    ("C_DecoyProjectile", "m_nDecoyShotTick"),
    ("C_MolotovProjectile", "m_bIsIncGrenade"),
    ("C_BaseCSGrenade", "m_bPinPulled"),
    ("C_BaseCSGrenade", "m_flThrowStrength"),
    ("CCSWeaponBaseVData", "m_flThrowVelocity"),
    ("C_BasePlayerPawn", "m_pWeaponServices"),
    ("CPlayer_WeaponServices", "m_hActiveWeapon"),
    ("C_EconEntity", "m_AttributeManager"),
    ("C_AttributeContainer", "m_Item"),
    ("C_EconItemView", "m_iItemDefinitionIndex"),
)

_REPO = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
_schema = None

# ---- Диагностика в файл (только при FILE_LOGS + NERON_LOG_DIR).
_DIAG_PATH = None
_diag_last = {}


def _diag_file():
    """Путь runtime-лога либо None (файловые логи выключены)."""
    global _DIAG_PATH
    if _DIAG_PATH:
        return _DIAG_PATH
    try:
        import globals as _g
        p = _g.log_path("grenade_diag.log")
        if p:
            _DIAG_PATH = p
        return p
    except Exception:
        return None


def _diag(msg, key=None, interval=1.0):
    try:
        now = time.time()
        if key is not None:
            if now - _diag_last.get(key, 0.0) < interval:
                return
            _diag_last[key] = now
        path = _diag_file()
        if not path:
            return
        with open(path, "a", encoding="utf-8") as f:
            f.write("%.3f %s\n" % (now, msg))
    except Exception:
        pass


def _get_schema():
    """Словарь поле -> оффсет, каждое поле из своего класса (один раз)."""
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


# --- Чтение памяти ---
def _to_u64(x):
    try:
        return int(x) & MASK64
    except Exception:
        return 0


def _valid_ptr(p):
    p = _to_u64(p)
    return USER_LOW <= p <= USER_HIGH


def _rp(h, addr):
    try:
        p = _to_u64(memfuncs.ProcMemHandler.ReadPointer(h, addr))
        return p if _valid_ptr(p) else 0
    except Exception:
        return 0


def _rb(h, addr):
    try:
        return bool(memfuncs.ProcMemHandler.ReadBool(h, addr))
    except Exception:
        return False


def _rint(h, addr):
    try:
        return int(memfuncs.ProcMemHandler.ReadInt(h, addr))
    except Exception:
        return 0


def _ruint(h, addr):
    try:
        return int(memfuncs.ProcMemHandler.ReadUInt(h, addr)) & 0xFFFFFFFF
    except Exception:
        try:
            return _rint(h, addr) & 0xFFFFFFFF
        except Exception:
            return 0


def _ru16(h, addr):
    try:
        return int(memfuncs.ProcMemHandler.ReadUShort(h, addr))
    except Exception:
        try:
            return _rint(h, addr) & 0xFFFF
        except Exception:
            return 0


def _rfloat(h, addr):
    try:
        v = float(memfuncs.ProcMemHandler.ReadFloat(h, addr))
        return v if math.isfinite(v) else 0.0
    except Exception:
        return 0.0


def _rvec(h, addr):
    try:
        return memfuncs.ProcMemHandler.ReadVec(h, addr)
    except Exception:
        return None


def _rbytes(h, addr, n):
    try:
        return memfuncs.ProcMemHandler.ReadBytes(h, addr, n)
    except Exception:
        return b""


def _rcstr(h, addr, maxlen=48):
    if not addr:
        return ""
    bs = _rbytes(h, addr, maxlen)
    if not bs:
        return ""
    try:
        return bs.split(b"\x00", 1)[0].decode("utf-8", errors="ignore")
    except Exception:
        return ""


def _finite_vec(v, min_len_sqr=0.0):
    try:
        if v is None:
            return False
        x, y, z = float(v.x), float(v.y), float(v.z)
        if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
            return False
        if abs(x) > 32768.0 or abs(y) > 32768.0 or abs(z) > 32768.0:
            return False
        return (x * x + y * y + z * z) >= min_len_sqr
    except Exception:
        return False


def _ent_by_index(h, entlist_ptr, i):
    """Entity по индексу слота: bucket по (i >> 9), слот по страйду 112."""
    entry2 = _rp(h, entlist_ptr + ENT_BUCKET_STEP * (i >> 9) + ENT_IDENTITY)
    if not entry2:
        return 0
    e = _rp(h, entry2 + ENT_STRIDE * (i & HANDLE_IDX_MASK))
    return e if _valid_ptr(e) else 0


def _class_name(h, entity, name_off):
    if not name_off or not entity:
        return ""
    ident = _rp(h, entity + ENT_IDENTITY)
    if not ident:
        return ""
    name_ptr = _rp(h, ident + name_off)
    if not name_ptr:
        return ""
    return _rcstr(h, name_ptr, 48)


# --- Воркер трекинга гранат на сервере ---
def GrenadeTrackThreadFunction(Options, Offsets, Runtime=None):
    """Отдельный воркер: скан entity-list, сбор летящих гранат всех игроков.

    Пишет в SharedRuntime.grenade_projectiles список словарей:
      entity, kind, own, x,y,z, vx,vy,vz, ix,iy,iz, ivx,ivy,ivz, bounces,
      spawn, detonated.
    Работает только когда помощник включён и нужен хотя бы один из режимов
    своих/чужих брошенных гранат (предпросмотру трекинг не нужен).
    """
    connector = ProcessConnector("cs2.exe", modules=["client.dll"])
    off = Offsets.offset
    sch = _get_schema()

    name_off = sch.get("m_designerName", 0)
    o_scene_origin = int(getattr(off, "m_vecAbsOrigin", 0) or sch.get("m_vecAbsOrigin", 0))
    o_scene_ptr = int(getattr(off, "m_pGameSceneNode", 0) or 0)
    o_vel = sch.get("m_vecAbsVelocity", 0)
    o_init_pos = sch.get("m_vInitialPosition", 0)
    o_init_vel = sch.get("m_vInitialVelocity", 0)
    o_bounces = sch.get("m_nBounces", 0)
    o_spawn = sch.get("m_flSpawnTime", 0)
    o_explode_tick = sch.get("m_nExplodeEffectTickBegin", 0)
    o_thrower = sch.get("m_hThrower", 0)
    o_smoke_tick = sch.get("m_nSmokeEffectTickBegin", 0)
    o_did_smoke = sch.get("m_bDidSmokeEffect", 0)
    o_decoy_tick = sch.get("m_nDecoyShotTick", 0)
    o_is_inc = sch.get("m_bIsIncGrenade", 0)
    o_local_pawn_handle = int(getattr(off, "m_hPlayerPawn", 0) or 0)
    o_ctrl = int(getattr(off, "dwLocalPlayerController", 0) or 0)
    o_entlist = int(getattr(off, "dwEntityList", 0) or 0)
    o_highest = int(getattr(off, "dwGameEntitySystem_highestEntityIndex", 0) or 0)

    def _clear():
        if Runtime is not None:
            try:
                Runtime.grenade_projectiles = []
            except Exception:
                pass

    if not (name_off and o_scene_origin and o_scene_ptr and o_init_pos and o_init_vel):
        _clear()
        return

    enabled = False
    need_track = False
    opts_ts = 0.0

    while True:
        try:
            now = time.time()
            if now - opts_ts >= OPTS_REFRESH:
                opts_ts = now
                enabled = bool(Options.get("EnableGrenadeHelper", False))
                need_track = (bool(Options.get("GrenadeHelperShowOwn", True))
                              or bool(Options.get("GrenadeHelperShowOthers", True)))
            if not enabled or not need_track:
                _clear()
                _diag("worker idle enabled=%s need=%s" % (enabled, need_track),
                      "widle", 5.0)
                time.sleep(0.25)
                continue

            hproc = connector.ensure_process()
            client = connector.ensure_module("client.dll")
            if not (hproc and client and o_entlist):
                _clear()
                time.sleep(SCAN_INTERVAL_SEC)
                continue

            entlist_ptr = _rp(hproc, client + o_entlist)
            if not entlist_ptr:
                _clear()
                time.sleep(SCAN_INTERVAL_SEC)
                continue

            highest = _rint(hproc, entlist_ptr + o_highest) if o_highest else 0
            if highest < 64:
                highest = FALLBACK_MAX_INDEX
            max_idx = min(highest + 1, MAX_ENTITIES_CAP)

            local_handle = 0
            if o_ctrl and o_local_pawn_handle:
                ctrl = _rp(hproc, client + o_ctrl)
                if ctrl:
                    local_handle = _ruint(hproc, ctrl + o_local_pawn_handle)

            out = []
            seen = set()
            for i in range(1, max_idx):
                ent = _ent_by_index(hproc, entlist_ptr, i)
                if not ent:
                    continue
                cname = _class_name(hproc, ent, name_off)
                if cname:
                    seen.add(cname)
                kind = PROJECTILE_KINDS.get(cname)
                if kind is None:
                    continue

                scene = _rp(hproc, ent + o_scene_ptr)
                if not scene:
                    continue
                origin = _rvec(hproc, scene + o_scene_origin)
                if not _finite_vec(origin):
                    continue

                detonated = False
                if kind == "smoke":
                    if o_smoke_tick and _rint(hproc, ent + o_smoke_tick) > 0:
                        detonated = True
                    elif o_did_smoke and _rb(hproc, ent + o_did_smoke):
                        detonated = True
                elif kind == "decoy":
                    if o_decoy_tick and _rint(hproc, ent + o_decoy_tick) > 0:
                        detonated = True
                elif kind in ("he", "flash"):
                    if o_explode_tick and _rint(hproc, ent + o_explode_tick) > 0:
                        detonated = True
                elif kind in ("molotov", "inc"):
                    if o_is_inc and _rb(hproc, ent + o_is_inc):
                        kind = "inc"

                vel = _rvec(hproc, ent + o_vel) if o_vel else None
                if not _finite_vec(vel):
                    vel = Vector3(0.0, 0.0, 0.0)
                ipos = _rvec(hproc, ent + o_init_pos)
                ivel = _rvec(hproc, ent + o_init_vel)
                if not _finite_vec(ipos):
                    ipos = Vector3(0.0, 0.0, 0.0)
                if not _finite_vec(ivel):
                    ivel = Vector3(0.0, 0.0, 0.0)
                thrower = _ruint(hproc, ent + o_thrower) if o_thrower else 0
                bounces = _rint(hproc, ent + o_bounces) if o_bounces else 0
                spawn = _rfloat(hproc, ent + o_spawn) if o_spawn else 0.0

                out.append({
                    "entity": int(ent),
                    "kind": kind,
                    "own": bool(local_handle and thrower == local_handle),
                    "x": float(origin.x), "y": float(origin.y), "z": float(origin.z),
                    "vx": float(vel.x), "vy": float(vel.y), "vz": float(vel.z),
                    "ix": float(ipos.x), "iy": float(ipos.y), "iz": float(ipos.z),
                    "ivx": float(ivel.x), "ivy": float(ivel.y), "ivz": float(ivel.z),
                    "bounces": int(bounces),
                    "spawn": float(spawn),
                    "detonated": bool(detonated),
                })

            if Runtime is not None:
                try:
                    Runtime.grenade_projectiles = out
                except Exception:
                    pass
            _diag("worker highest=%d max=%d found=%d names=%s"
                  % (highest, max_idx, len(out),
                     ",".join(sorted(seen)[:8])), "worker", 2.0)
        except Exception as e:
            _diag("worker FAIL %r" % (e,), "werr", 5.0)
            try:
                time.sleep(0.05)
            except Exception:
                pass
        try:
            time.sleep(SCAN_INTERVAL_SEC)
        except Exception:
            return


# --- Коллизия: BVH с нормалью / плоский пол ---
_native_warned = False


def _trace_normal(bvh, ox, oy, oz, ex, ey, ez):
    """Луч по BVH: (dist, x, y, z, nx, ny, nz) ближайшего попадания или None.

    Считает native-трассировщик (features/bvh/native_src/bvh_native.c):
    тот же 3D-DDA + Moller-Trumbore, что раньше был здесь на Python (~215
    строк второй копии), но в 8 раз быстрее и сразу с нормалью треугольника
    попадания, развёрнутой против луча (годится для отскока).

    Без DLL (native.available() = False) попаданий нет: отскоки не считаются,
    дуга летит прямо. Это не тишина в никуда - первый случай пишется в лог,
    чинится сборкой native_src/build_native.bat.
    """
    if bvh is None:
        return None
    try:
        from features.bvh import native as _native
    except Exception:
        return None
    if not _native.available():
        global _native_warned
        if not _native_warned:
            _native_warned = True
            logutil.debug("grenade_helper: native BVH нет, отскоки отключены")
        return None
    res = _native.trace_hit(bvh, ox, oy, oz, ex, ey, ez, build=False)
    if res is None:
        return None
    dist, nx, ny, nz = res
    dx = ex - ox
    dy = ey - oy
    dz = ez - oz
    length = math.sqrt(dx * dx + dy * dy + dz * dz)
    if not math.isfinite(length) or length < 1e-9:
        return None
    inv = 1.0 / length
    return (dist,
            ox + dx * inv * dist,
            oy + dy * inv * dist,
            oz + dz * inv * dist,
            nx, ny, nz)


def _trace_hit(bvh, px, py, pz, mx, my, mz, floor_z):
    """Попадание движения (px,py,pz)->(+mx,+my,+mz): (x,y,z,nx,ny,nz,frac)."""
    total = math.sqrt(mx * mx + my * my + mz * mz)
    if total <= 1e-9:
        return None
    if bvh is not None:
        res = _trace_normal(bvh, px, py, pz, px + mx, py + my, pz + mz)
        if res is None:
            return None
        dist, hx, hy, hz, nx, ny, nz = res
        frac = dist / total
        return (hx, hy, hz, nx, ny, nz, max(0.0, min(1.0, frac)))
    # Нет геометрии карты - плоский пол на уровне ног (fallback как раньше).
    if floor_z is None:
        return None
    if mz < -1e-9:
        if pz <= floor_z:
            return (px, py, floor_z, 0.0, 0.0, 1.0, 0.0)
        t = (pz - floor_z) / (-mz)
        if 0.0 <= t <= 1.0:
            return (px + mx * t, py + my * t, floor_z, 0.0, 0.0, 1.0, t)
    return None


def _reflect(v, nx, ny, nz):
    dot = v[0] * nx + v[1] * ny + v[2] * nz
    return [(v[0] - nx * dot * 2.0) * BOUNCE_ELASTICITY,
            (v[1] - ny * dot * 2.0) * BOUNCE_ELASTICITY,
            (v[2] - nz * dot * 2.0) * BOUNCE_ELASTICITY]


def _advance(pos, vel, gravity, bvh, floor_z):
    """Один шаг 1/64 с с трапецией по z и до 4 контактами за тик."""
    vx, vy, vz = vel[0], vel[1], vel[2]
    next_vz = vz - gravity * SIM_DT
    dx = vx * SIM_DT
    dy = vy * SIM_DT
    dz = (vz + next_vz) * 0.5 * SIM_DT
    nvel = [vx, vy, next_vz]
    px, py, pz = pos[0], pos[1], pos[2]
    collided = False
    cnormal = None
    remaining = 1.0
    mx, my, mz = dx, dy, dz
    for _ in range(MAX_CONTACTS_PER_TICK):
        if mx * mx + my * my + mz * mz <= 1e-8:
            break
        hit = _trace_hit(bvh, px, py, pz, mx, my, mz, floor_z)
        if hit is None:
            px += mx
            py += my
            pz += mz
            break
        hx, hy, hz, nx, ny, nz, frac = hit
        px = hx + nx * CONTACT_SKIN
        py = hy + ny * CONTACT_SKIN
        pz = hz + nz * CONTACT_SKIN
        collided = True
        cnormal = (nx, ny, nz)
        nvel = _reflect(nvel, nx, ny, nz)
        if nz > 0.7:
            vx, vy, vz = nvel[0], nvel[1], nvel[2]
            speed_sq = vx * vx + vy * vy + vz * vz
            if speed_sq > HIGH_SPEED_SQR:
                alignment = (vx * nx + vy * ny + vz * nz) / math.sqrt(speed_sq)
                if alignment > 0.5:
                    mult = 1.5 - alignment
                    vx *= mult
                    vy *= mult
                    vz *= mult
                    speed_sq = vx * vx + vy * vy + vz * vz
                    nvel = [vx, vy, vz]
            if speed_sq < STOP_SPEED_SQR:
                nvel = [0.0, 0.0, 0.0]
                break
        remaining *= max(0.0, min(1.0, 1.0 - frac))
        if remaining <= 1e-4:
            break
        mx = nvel[0] * (remaining * SIM_DT)
        my = nvel[1] * (remaining * SIM_DT)
        mz = nvel[2] * (remaining * SIM_DT)
    return (px, py, pz), (nvel[0], nvel[1], nvel[2]), collided, cnormal


def _profile(kind):
    if kind in ("molotov", "inc"):
        return {
            "delayed_fuse": False,
            "fuse_seconds": FUSE_OTHER,
            "floor_detonates": True,
            "floor_normal_z": math.cos(math.radians(MOLOTOV_MAX_DETONATE_SLOPE_DEG)),
            "rest_detonates": False,
            "rest_speed": 0.0,
        }
    if kind in ("smoke", "decoy"):
        return {
            "delayed_fuse": False,
            "fuse_seconds": FUSE_OTHER,
            "floor_detonates": False,
            "floor_normal_z": 1.0,
            "rest_detonates": True,
            "rest_speed": 0.2 if kind == "decoy" else 0.1,
        }
    # flash / he (и неизвестный тип - как флешка)
    return {
        "delayed_fuse": True,
        "fuse_seconds": FUSE_FLASH_HE,
        "floor_detonates": False,
        "floor_normal_z": 1.0,
        "rest_detonates": False,
        "rest_speed": 0.0,
    }


def _fuse_complete(profile, vel, tick):
    if profile["rest_detonates"]:
        hspeed = math.hypot(vel[0], vel[1])
        return hspeed < profile["rest_speed"] and (tick % REST_CHECK_TICKS) == 0
    elapsed = tick * SIM_DT
    if profile["delayed_fuse"]:
        return (tick - FUSE_DELAYED_TICKS) * SIM_DT > profile["fuse_seconds"]
    return elapsed > profile["fuse_seconds"]


def _predict(kind, origin, velocity, bvh=None, floor_z=None):
    """Симуляция полёта: points, bounces, end_pos, duration, end_tick."""
    prof = _profile(kind)
    gravity = SV_GRAVITY * GRAVITY_SCALE
    pos = (float(origin[0]), float(origin[1]), float(origin[2]))
    vel = (float(velocity[0]), float(velocity[1]), float(velocity[2]))
    points = []
    bounces = []
    collisions = 0
    end_tick = -1

    for tick in range(SIM_MAX_TICKS):
        points.append(pos)
        pos, vel, collided, cnormal = _advance(pos, vel, gravity, bvh, floor_z)
        if collided:
            collisions += 1
            bounces.append(pos)
            if (prof["floor_detonates"] and cnormal is not None
                    and cnormal[2] >= prof["floor_normal_z"]):
                end_tick = tick
                break
        speed_sq = vel[0] * vel[0] + vel[1] * vel[1] + vel[2] * vel[2]
        stopped = (abs(vel[0]) < STOP_SPEED and abs(vel[1]) < STOP_SPEED
                   and speed_sq < STOP_SPEED_SQR)
        if _fuse_complete(prof, vel, tick) or collisions > MAX_BOUNCES or stopped:
            end_tick = tick
            break

    if end_tick < 0:
        end_tick = SIM_MAX_TICKS - 1
    end_pos = pos
    if not points:
        points.append(pos)
    else:
        lx, ly, lz = points[-1]
        ddx = pos[0] - lx
        ddy = pos[1] - ly
        ddz = pos[2] - lz
        if ddx * ddx + ddy * ddy + ddz * ddz > 1.0:
            points.append(end_pos)
    return {
        "points": points,
        "bounces": bounces,
        "end_pos": end_pos,
        "duration": end_tick * SIM_DT,
        "end_tick": end_tick,
        "valid": True,
    }


# --- Состояние игрока/оружия ---
def _read_state(proc, client, off):
    """(pawn, eye_pos, angles, vel, feet_z, ground) или None (мёртв/не в игре)."""
    lp = _rp(proc, client + off.dwLocalPlayerPawn)
    if not lp:
        return None
    try:
        if memfuncs.ProcMemHandler.ReadBytes(proc, lp + off.m_lifeState, 1)[0] != LIFESTATE_ALIVE:
            return None
        if memfuncs.ProcMemHandler.ReadInt(proc, lp + off.m_iHealth) <= 0:
            return None
    except Exception:
        return None

    scene = _rp(proc, lp + off.m_pGameSceneNode)
    origin = _rvec(proc, scene + off.m_vecAbsOrigin) if scene else None
    if not _finite_vec(origin):
        origin = _rvec(proc, lp + off.m_vOldOrigin)
    if not _finite_vec(origin):
        return None

    eye = _rvec(proc, lp + off.m_vecViewOffset)
    if _finite_vec(eye):
        eye_pos = Vector3(origin.x + eye.x, origin.y + eye.y, origin.z + eye.z)
    else:
        eye_pos = Vector3(origin.x, origin.y, origin.z + 64.0)

    angles = _rvec(proc, client + off.dwViewAngles)
    if angles is None or not (math.isfinite(angles.x) and math.isfinite(angles.y)):
        return None

    # Скорость движения игрока: vesta берёт m_vecAbsVelocity (1016), а не
    # m_vecVelocity (1072); фоллбек - старый m_vecVelocity из Offset.
    vel = None
    abs_vel_off = _get_schema().get("m_vecAbsVelocity", 0)
    if abs_vel_off:
        vel = _rvec(proc, lp + abs_vel_off)
    if not _finite_vec(vel):
        vel = _rvec(proc, lp + off.m_vecVelocity)
    if not _finite_vec(vel):
        vel = Vector3(0.0, 0.0, 0.0)

    # На земле ли: нужно, чтобы ловить момент прыжка (см. _jump_throw_pose).
    ground = True
    try:
        if off.m_fFlags:
            ground = bool(_ruint(proc, lp + off.m_fFlags) & FL_ONGROUND)
    except Exception:
        ground = True

    return lp, eye_pos, angles, vel, float(origin.z), ground


def _read_held_grenade(proc, client, pawn, off, sch):
    """(weapon_entity, item_def_idx, kind) активной гранаты в руках или None."""
    ws_off = sch.get("m_pWeaponServices", 0)
    aw_off = sch.get("m_hActiveWeapon", 0)
    am_off = sch.get("m_AttributeManager", 0)
    item_off = sch.get("m_Item", 0)
    idx_off = sch.get("m_iItemDefinitionIndex", 0)
    if not (ws_off and aw_off and am_off and item_off and idx_off):
        return None
    ws = _rp(proc, pawn + ws_off)
    if not ws:
        return None
    handle = _ruint(proc, ws + aw_off)
    if not handle or handle == 0xFFFFFFFF:
        return None
    el = _rp(proc, client + off.dwEntityList)
    if not el:
        return None
    index = handle & HANDLE_SER_MASK
    le = _rp(proc, el + ENT_BUCKET_STEP * (index >> 9) + ENT_IDENTITY)
    if not le:
        return None
    ent = _rp(proc, le + ENT_STRIDE * (index & HANDLE_IDX_MASK))
    if not ent:
        return None
    idx = _ru16(proc, ent + am_off + item_off + idx_off)
    kind = ITEM_KINDS.get(idx)
    if not kind:
        return None
    return ent, idx, kind


def _throw_params(proc, weapon, sch):
    """(pin_pulled, strength, base_speed) как в vesta sample_throw."""
    pin_off = sch.get("m_bPinPulled", 0)
    str_off = sch.get("m_flThrowStrength", 0)
    pin_pulled = _rb(proc, weapon + pin_off) if pin_off else False
    strength = 1.0
    if pin_pulled and str_off:
        strength = max(0.0, min(1.0, _rfloat(proc, weapon + str_off)))
        if abs(strength - 0.5) <= 0.1:
            strength = 0.5

    tv = 0.0
    sub_off = sch.get("m_nSubclassID", 0)
    tv_off = sch.get("m_flThrowVelocity", 0)
    if sub_off and tv_off:
        vdata = _rp(proc, weapon + sub_off + 8)
        if vdata:
            tv = _rfloat(proc, vdata + tv_off)
    if not math.isfinite(tv) or tv <= 1.0:
        tv = THROW_VELOCITY_DEFAULT
    tv = max(1.0, min(10000.0, tv))
    base_speed = max(THROW_VELOCITY_MIN, min(THROW_VELOCITY_MAX, tv * 0.9))
    return pin_pulled, strength, base_speed


_jump_track = {"ground": None, "t_jump": None}


def _track_jump(ground, vel, now):
    """Время последнего прыжка (отрыв от земли вверх) или None.

    m_fFlags на склонах "моргает", поэтому переход в воздух считается
    прыжком только при положительной вертикальной скорости.
    """
    tr = _jump_track
    prev = tr["ground"]
    tr["ground"] = bool(ground)
    if prev is True and not ground and float(vel.z) > 50.0:
        tr["t_jump"] = now
    t = tr["t_jump"]
    if t is not None and now - t > 2.0:
        tr["t_jump"] = t = None
    return t


def _jump_throw_pose(eye, angles, vel, now, jump_t):
    """Поза броска в прыжке: снимок через 0.1 с после прыжка, а не текущий.

    CS2 откладывает создание гранаты на 7 тиков после отпускания кнопки и
    для броска в прыжке берёт запомненную позу - углы, положение глаз и
    скорость на момент "прыжок + 0.1 с". Вертикальная скорость в снимке
    поэтому всегда одна и та же: 298.87 - 800*0.1 = 218.87, где бы в прыжке
    ни был отпущен бросок. Текущая скорость подходит только как исключение:
    на старте прыжка она даёт +375 вверх, в апексе ~0 - отсюда и "дуга в
    прыжке совсем не та".
    """
    if jump_t is None:
        return eye, angles, vel
    dt_jump = now - jump_t
    if dt_jump <= -JUMP_LATCH_DELAY or dt_jump > JUMP_LATCH_WINDOW:
        return eye, angles, vel
    # насколько поза "сейчас" отстоит от запомненной (jump_t + 0.1).
    dt = (jump_t + JUMP_LATCH_DELAY) - now
    dt = max(-0.25, min(0.25, dt))
    vx, vy = float(vel.x), float(vel.y)
    latched = Vector3(eye.x + vx * dt,
                      eye.y + vy * dt,
                      eye.z + float(vel.z) * dt - 0.5 * SV_GRAVITY * dt * dt)
    return latched, angles, Vector3(vx, vy, JUMP_LATCH_VZ)


def _preview_throw(state, weapon, kind, proc, sch, Options, bvh, now=0.0, jump_t=None):
    """(origin, velocity) пробного броска из рук."""
    _pawn, eye, angles, vel, _feet_z, _ground = state
    eye, angles, vel = _jump_throw_pose(eye, angles, vel, now, jump_t)
    _pin, strength, base_speed = _throw_params(proc, weapon, sch)

    pitch = float(angles.x)
    if pitch > 90.0:
        pitch -= 360.0
    elif pitch < -90.0:
        pitch += 360.0
    pitch -= (90.0 - abs(pitch)) / PITCH_CORRECTION_DIV
    pitch_r = math.radians(pitch)
    yaw_r = math.radians(float(angles.y))
    cp = math.cos(pitch_r)
    fx = cp * math.cos(yaw_r)
    fy = cp * math.sin(yaw_r)
    fz = -math.sin(pitch_r)

    ox = float(eye.x)
    oy = float(eye.y)
    oz = float(eye.z) + strength * 12.0 - 12.0

    hit = None
    if bvh is not None:
        hit = _trace_normal(bvh, ox, oy, oz, ox + fx * 22.0, oy + fy * 22.0, oz + fz * 22.0)
    if hit is not None:
        origin = (hit[1] - fx * 6.0, hit[2] - fy * 6.0, hit[3] - fz * 6.0)
    else:
        origin = (ox + fx * 16.0, oy + fy * 16.0, oz + fz * 16.0)

    speed = (strength * 0.7 + 0.3) * base_speed
    # Скорость игрока добавляется всегда, как в самой игре: без неё дуга врёт при беге/прыжке. k=1.25
    # - серверная константа (замер memo: остаток на движущихся бросках минимален именно…
    k = PAWN_VELOCITY_SCALE
    velocity = (fx * speed + float(vel.x) * k,
                fy * speed + float(vel.y) * k,
                fz * speed + float(vel.z) * k)
    return origin, velocity


# --- Отрисовка ---
_col_cache = {}


def _col(hexstr, default="#9D5CFF"):
    """Цвет в формате pyMeow.

    pyMeow ждёт dict {'r','g','b','a'} (см. pyMeow.get_color). Кортеж
    (r,g,b,255) он принимает без ошибки, но линия/круг выходят прозрачными -
    именно из-за этого помощник "рисовал" и ничего не было видно.
    """
    try:
        return _col_cache[hexstr]
    except Exception:
        pass
    hx = str(hexstr or default).lstrip("#").strip()
    if len(hx) < 6:
        hx = default.lstrip("#")
    try:
        r = int(hx[0:2], 16)
        g = int(hx[2:4], 16)
        b = int(hx[4:6], 16)
    except Exception:
        r, g, b = 157, 92, 255
    try:
        import pyMeow as _pm
        c = _pm.get_color("#%02X%02X%02X" % (r, g, b))
    except Exception:
        c = {"r": r, "g": g, "b": b, "a": 255}
    _col_cache[hexstr] = c
    return c


def _opt_color(Options, key, default):
    try:
        return _col(Options.get(key, default) or default, default)
    except Exception:
        return _col(default, default)


# --- Иконки гранат в точке падения ---
# Имя иконки в кэше functions/gameicons.py для каждого типа гранаты.
_ICON_NAMES = {
    "he": "hegrenade",
    "flash": "flashbang",
    "smoke": "smokegrenade",
    "molotov": "molotov",
    "inc": "incgrenade",
    "decoy": "decoy",
}
# имя -> (текстура, w, h) | False (кэша иконок ещё нет, повтор через 2 с)
_icon_tex = {}
_icon_retry = {}


def _icon_texture(pme, kind):
    """Текстура иконки гранаты в оверлее (лениво, по одной на тип).

    gameicons.get() отдаёт готовые RGBA из своего кэша, pyMeow умеет грузить
    только файл, поэтому PNG кладём в %TEMP%\\neron_icons (gameicons.png_file).
    """
    name = _ICON_NAMES.get(kind or "he", "hegrenade")
    got = _icon_tex.get(name)
    if got is not None:
        if got is not False:
            return got
        if time.time() - _icon_retry.get(name, 0.0) < 2.0:
            return None
    tex = None
    try:
        from functions import gameicons
        path, w, h = gameicons.png_file(name)
        if path:
            tex = (pme.load_texture(path), w, h)
    except Exception:
        tex = None
    if tex is None:
        _icon_tex[name] = False
        _icon_retry[name] = time.time()
        return None
    _icon_tex[name] = tex
    return tex


def _draw_icon(pme, kind, x, y, size_px, tint=None):
    """Иконка гранаты вместо метки падения. False - иконки нет, рисуем метку."""
    ic = _icon_texture(pme, kind)
    if ic is None:
        return False
    tex, w, h = ic
    ih = max(8.0, min(96.0, float(size_px)))
    scale = ih / float(h)
    try:
        # сигнатура pyMeow: (tex, x, y, tint, rotation, scale), см. radar.py.
        pme.draw_texture(tex, float(x) - w * scale * 0.5, float(y) - ih * 0.5,
                         tint or _col("#FFFFFF"), 0.0, scale)
        _draw_fail["ok"] += 1
        return True
    except Exception as e:
        _draw_fail["count"] += 1
        _draw_fail["err"] = repr(e)
        return False


def _landing_icon_height(vm, end):
    """Высота иконки в px через проекцию мирового размера в точке падения.

    Экранная производная: 0.5 * screen_h * |row1| * WORLD / w, где row1 -
    верхняя ось view matrix, w - глубина точки (та же, что в projector).
    Никаких хардкодов FOV/разрешения: при смене разрешения размер остаётся
    пропорционально таким же, а с расстоянием уменьшается сам.
    """
    try:
        mat = vm.matrix
        row = mat[1]
        up_len = math.sqrt(float(row[0]) ** 2 + float(row[1]) ** 2
                           + float(row[2]) ** 2)
        w = (float(mat[3][0]) * float(end[0])
             + float(mat[3][1]) * float(end[1])
             + float(mat[3][2]) * float(end[2])
             + float(mat[3][3]))
        sh = float(getattr(_globals, "SCREEN_HEIGHT", 1080) or 1080)
        if up_len > 1e-6 and w > 0.01 and math.isfinite(up_len) and math.isfinite(w):
            px = 0.5 * sh * up_len * LANDING_ICON_WORLD / w
            if math.isfinite(px):
                return max(LANDING_ICON_MIN_PX, min(LANDING_ICON_MAX_PX, px))
    except Exception:
        pass
    return LANDING_ICON_DEFAULT_PX



def _project(vm, pts, max_pts=256):
    """3D-точки -> экранные пиксели (None = разрыв, точка за камерой).

    Длинные пути (смок: до 1025 точек) прореживаются до max_pts: полная
    проекция - 1.2 мкс x 1000+ вызовов на кадр, а форма дуги от этого не
    страдает. Проектор make_projector в 3 раза быстрее world_to_screen.
    """
    n = len(pts)
    if n > max_pts:
        step = int(math.ceil(n / float(max_pts)))
        pts = list(pts)[::step]
    try:
        proj = calculations.make_projector(vm)
    except Exception:
        proj = None
    out = []
    for (x, y, z) in pts:
        p = None
        try:
            if proj is not None:
                p = proj(x, y, z)
            else:
                sp = calculations.world_to_screen(vm, Vector3(x, y, z))
                p = None if sp is None else (sp.x, sp.y)
        except Exception:
            p = None
        if p is None:
            if out and out[-1] is not None:
                out.append(None)
            continue
        if not (math.isfinite(p[0]) and math.isfinite(p[1])):
            continue
        out.append((float(p[0]), float(p[1])))
    return out


def _draw_path(pme, vm, path, traj_col, marker_col, thick,
               show_landing, show_bounces, kind=None, grenade_col=None):
    if not path or not path.get("valid"):
        return False
    pts = path.get("points") or ()
    if len(pts) < 2:
        return False
    scr = _project(vm, pts)
    prev = None
    for p in scr:
        if p is None:
            prev = None
            continue
        if prev is not None:
            # Отрезки короче 2 px не рисуем: на длинной дуге их сотни, а
            # каждый draw_line - вызов в оверлей. Форма не страдает.
            ddx = p[0] - prev[0]
            ddy = p[1] - prev[1]
            if ddx * ddx + ddy * ddy >= 4.0:
                try:
                    pme.draw_line(prev[0], prev[1], p[0], p[1],
                                  color=traj_col, thick=thick)
                    _draw_fail["ok"] += 1
                except Exception as e:
                    _draw_fail["count"] += 1
                    _draw_fail["err"] = repr(e)
        prev = p

    if show_bounces:
        for b in path.get("bounces") or ():
            try:
                bp = calculations.world_to_screen(vm, Vector3(b[0], b[1], b[2]))
            except Exception:
                bp = None
            if bp is None or not (math.isfinite(bp.x) and math.isfinite(bp.y)):
                continue
            bx, by = int(bp.x), int(bp.y)
            try:
                pme.draw_circle(bx, by, 3, color=marker_col)
            except Exception:
                pass

    if show_landing:
        end = path.get("end_pos")
        if end is not None:
            try:
                ep = calculations.world_to_screen(vm, Vector3(end[0], end[1], end[2]))
            except Exception:
                ep = None
            if ep is not None and math.isfinite(ep.x) and math.isfinite(ep.y):
                x, y = int(ep.x), int(ep.y)
                # Точка падения - иконка самой гранаты; нет иконки (кэш ещё не собран / pyMeow не умеет текстуры)
                # - старая метка.
                gren_col = marker_col if grenade_col is None else grenade_col
                icon_h = _landing_icon_height(vm, end)
                if not _draw_icon(pme, kind, x, y, icon_h, gren_col):
                    r = max(4, min(40, int(round(icon_h * 0.5))))
                    try:
                        pme.draw_circle(x, y, r, color=gren_col)
                        pme.draw_line(x - r - 4, y, x + r + 4, y, color=gren_col, thick=1.0)
                        pme.draw_line(x, y - r - 4, x, y + r + 4, color=gren_col, thick=1.0)
                    except Exception:
                        pass
    return True


# Кэши рендера (процесс оверлея).
_landing_ok = False
_last_log_ts = 0.0
# Счётчики вызовов рисования: доказать, доходят ли линии до оверлея.
_draw_fail = {"ok": 0, "count": 0, "err": None}
# Время render() на кадр (мс): max/avg за окно логирования.
_perf = {"max": 0.0, "sum": 0.0, "n": 0}
_preview_cache = {"key": None, "ts": 0.0, "path": None, "input": None}
# Снимок настроек для render(): Options - Manager-прокси, каждый .get() это IPC.
_RENDER_OPTS_TTL = 0.1
_render_opts = {"ts": 0.0, "snap": {}}


class _OptsFallback:
    """Фоллбэк, если снять снимок Options не удалось: читаем по ключу."""
    __slots__ = ("_o",)

    def __init__(self, o):
        self._o = o

    def get(self, key, default=None):
        try:
            return self._o.get(key, default)
        except Exception:
            return default
_flight_cache = {}          # (entity, spawn) -> {"path", "used_bvh"}
_runtime_cache = {"ts": 0.0, "list": []}


def _runtime_projectiles(Runtime):
    now = time.time()
    if now - _runtime_cache["ts"] < RUNTIME_TTL:
        return _runtime_cache["list"]
    try:
        lst = list(getattr(Runtime, "grenade_projectiles", None) or ())
    except Exception:
        lst = []
    _runtime_cache["ts"] = now
    _runtime_cache["list"] = lst
    return lst


_bvh_state = {"ts": 0.0, "tried": None}


def _load_bvh(proc=None, client=None):
    """BVH текущей карты, БЕЗ зависимости от радара/ESP.

    Раньше геометрию грузил только радар: с выключенным радаром
    LOADER.current_bvh() всегда None, и помощник не мог посчитать отскоки
    и точку приземления. Теперь при отсутствии BVH хелпер сам просит
    LOADER собрать карту (сборка в фоне, кадр не блокируется).
    """
    try:
        from features.bvh.map_loader import LOADER
    except Exception:
        return None
    bvh = LOADER.current_bvh()
    if bvh is not None:
        return bvh
    now = time.time()
    st = _bvh_state
    if now - st["ts"] < 2.0:
        return None
    st["ts"] = now
    try:
        name = LOADER.get_map_name_from_process()
        if name and name != st["tried"]:
            st["tried"] = name
            st["need"] = True
            LOADER.set_needed(True, owner="grenade")
            LOADER.load_map(name)
    except Exception:
        pass
    return LOADER.current_bvh()


def render(pme, Options, processHandle, clientBaseAddress, Offsets, Runtime=None):
    """Отрисовка помощника. Вызывается из ESP_Update внутри begin/end_drawing."""
    global _landing_ok, _last_log_ts
    now = time.time()
    if (now - _render_opts["ts"]) >= _RENDER_OPTS_TTL or not _render_opts["snap"]:
        try:
            _render_opts["snap"] = dict(Options.items())
        except Exception:
            if not _render_opts["snap"]:
                _render_opts["snap"] = _OptsFallback(Options)
        _render_opts["ts"] = now
    opts = _render_opts["snap"]
    if not bool(opts.get("EnableGrenadeHelper", False)):
        _landing_ok = False
        _flight_cache.clear()
        _preview_cache["key"] = None
        _preview_cache["path"] = None
        _jump_track["ground"] = None
        _jump_track["t_jump"] = None
        if _bvh_state.get("need"):
            _bvh_state["need"] = False
            try:
                from features.bvh.map_loader import LOADER
                LOADER.set_needed(False, owner="grenade")
            except Exception:
                pass
        return

    off = Offsets.offset
    proc = processHandle
    client = clientBaseAddress
    sch = _get_schema()
    t_frame = time.perf_counter()

    try:
        vm = memfuncs.ProcMemHandler.ReadMatrix(proc, client + off.dwViewMatrix)
    except Exception:
        vm = None
    if vm is None or not getattr(vm, "matrix", None):
        _diag("vm none", "vm", 2.0)
        return
    _diag("vm ok", "vm", 5.0)

    show_preview = bool(opts.get("GrenadeHelperShowPreview", True))
    show_own = bool(opts.get("GrenadeHelperShowOwn", True))
    show_others = bool(opts.get("GrenadeHelperShowOthers", True))
    show_landing = bool(opts.get("GrenadeHelperShowLanding", True))
    show_bounces = bool(opts.get("GrenadeHelperShowBounces", True))
    try:
        thick = max(1.0, min(5.0, float(opts.get("GrenadeHelperThickness", 2.0) or 2.0)))
    except Exception:
        thick = 2.0
    # Свои гранаты (предпросмотр и свои брошенные) и чужие - разные цвета.
    # Иконка гранаты в точке падения красится отдельно от меток отскоков.
    own_traj = _opt_color(opts, "GrenadeHelper_color", "#9D5CFF")
    own_mark = _opt_color(opts, "GrenadeHelperMarkerColor", "#FFD166")
    own_gren = _opt_color(opts, "GrenadeHelperGrenadeColor", "#FFD166")
    other_traj = _opt_color(opts, "GrenadeHelperOtherColor", "#FF5C5C")
    other_mark = _opt_color(opts, "GrenadeHelperOtherMarkerColor", "#FF9C9C")
    other_gren = _opt_color(opts, "GrenadeHelperOtherGrenadeColor", "#FF9C9C")

    bvh = _load_bvh()

    state = None
    try:
        state = _read_state(proc, client, off)
    except Exception:
        state = None
    feet_z = state[4] if state is not None else None
    jump_t = _track_jump(state[5], state[3], now) if state is not None else None
    _diag("state=%s" % (state is not None,), "state", 2.0)

    drawn = 0

    # --- 1. Предпросмотр будущего броска (граната в руках) ---
    preview_path = None
    kind = None
    if show_preview and state is not None:
        try:
            held = _read_held_grenade(proc, client, state[0], off, sch)
        except Exception:
            held = None
        if held is not None:
            weapon, _idx, kind = held
            _diag("held kind=%s" % (kind,), "held", 2.0)
            try:
                origin, velocity = _preview_throw(state, weapon, kind, proc, sch,
                                                  Options, bvh, now, jump_t)
            except Exception:
                origin = velocity = None
            if origin is not None:
                key = (kind,
                       round(origin[0], 1), round(origin[1], 1), round(origin[2], 1),
                       round(velocity[0], 1), round(velocity[1], 1), round(velocity[2], 1),
                       bvh is not None, None if feet_z is None else round(feet_z, 1))
                cache = _preview_cache
                if cache["path"] is not None and (cache["key"] == key
                        or (now - cache["ts"]) < PREVIEW_INTERVAL):
                    # геометрия не изменилась (или ещё не прошёл интервал) -
                    # не гоняем симуляцию полёта заново
                    preview_path = cache["path"]
                else:
                    preview_path = _predict(kind, origin, velocity, bvh, feet_z)
                    cache["key"] = key
                    cache["ts"] = now
                    cache["path"] = preview_path
        else:
            # гранаты в руках нет - старый кэш больше не актуален
            _preview_cache["key"] = None
            _preview_cache["path"] = None

    if preview_path is not None and _draw_path(
            pme, vm, preview_path, own_traj, own_mark, thick,
            show_landing, show_bounces, kind, own_gren):
        drawn += 1
    _diag("preview=%s" % (None if preview_path is None
                          else len(preview_path.get("points") or ())),
          "preview", 2.0)
    _landing_ok = drawn > 0

    # --- 2/3. Живые гранаты на сервере (свои / чужие) ---
    if Runtime is not None and (show_own or show_others):
        projectiles = _runtime_projectiles(Runtime)
        _diag("props=%d" % len(projectiles), "props", 2.0)
        live_keys = set()
        for p in projectiles:
            try:
                if p.get("detonated"):
                    continue
                own = bool(p.get("own"))
                if own and not show_own:
                    continue
                if (not own) and not show_others:
                    continue
                ent = int(p.get("entity", 0) or 0)
                spawn = float(p.get("spawn", 0.0) or 0.0)
                if not ent:
                    continue
                key = (ent, spawn)
                live_keys.add(key)

                cx, cy, cz = float(p["x"]), float(p["y"]), float(p["z"])
                cvx, cvy, cvz = float(p["vx"]), float(p["vy"]), float(p["vz"])
                ix, iy, iz = float(p["ix"]), float(p["iy"]), float(p["iz"])
                ivx, ivy, ivz = float(p["ivx"]), float(p["ivy"]), float(p["ivz"])
                if (math.isfinite(ix) and math.isfinite(iy) and math.isfinite(iz)
                        and math.isfinite(ivx) and math.isfinite(ivy) and math.isfinite(ivz)
                        and (ix * ix + iy * iy + iz * iz) > 1.0
                        and (ivx * ivx + ivy * ivy + ivz * ivz) > 25.0):
                    origin = (ix, iy, iz)
                    velocity = (ivx, ivy, ivz)
                else:
                    origin = (cx, cy, cz)
                    velocity = (cvx, cvy, cvz)

                cached = _flight_cache.get(key)
                used_bvh = bvh is not None
                if (cached is None or (not cached.get("used_bvh") and used_bvh)
                        or cached.get("kind") != p.get("kind")):
                    path = _predict(p.get("kind", "he"), origin, velocity, bvh, feet_z)
                    cached = {"path": path, "used_bvh": used_bvh, "kind": p.get("kind")}
                    _flight_cache[key] = cached

                if _draw_path(pme, vm, cached["path"],
                              own_traj if own else other_traj,
                              own_mark if own else other_mark, thick,
                              show_landing, show_bounces,
                              p.get("kind"),
                              own_gren if own else other_gren):
                    drawn += 1
            except Exception:
                continue
        # забыть гранаты, которых уже нет на сервере
        if _flight_cache:
            for k in list(_flight_cache.keys()):
                if k not in live_keys:
                    _flight_cache.pop(k, None)
        _landing_ok = _landing_ok or drawn > 0

    dt_ms = (time.perf_counter() - t_frame) * 1000.0
    pf = _perf
    pf["sum"] += dt_ms
    pf["n"] += 1
    if dt_ms > pf["max"]:
        pf["max"] = dt_ms

    if now - _last_log_ts > 5.0:
        _last_log_ts = now
        try:
            logutil.debug("[grenade] отрисовано траекторий=%d, bvh=%s"
                          % (drawn, bvh is not None))
        except Exception:
            pass
        _diag("drawn=%d bvh=%s" % (drawn, bvh is not None), "drawn", 2.0)
        pf = _perf
        if pf["n"]:
            _diag("ms max=%.1f avg=%.2f n=%d"
                  % (pf["max"], pf["sum"] / pf["n"], pf["n"]), "ms", 2.0)
            pf["max"] = 0.0
            pf["sum"] = 0.0
            pf["n"] = 0
        _diag("draw ok=%d fail=%d err=%s"
              % (_draw_fail["ok"], _draw_fail["count"], _draw_fail["err"]),
              "drawcnt", 2.0)
