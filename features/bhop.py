from functions import memfuncs
from functions import logutil
from functions.process_watcher import ProcessConnector
import win32api
import win32gui
import time
import random
import math
import ctypes

VK_A = 0x41
VK_D = 0x44
VK_SPACE = 0x20
KEYEVENTF_KEYUP = 0x0002

AIRACCEL = 12.0          # sv_airaccelerate
TICK = 1.0 / 64.0        # тик сервера
STRAFE_INVERT_KEYS = False  # True, если разгонит назад/вбок (зеркалит пару)

# Значения кнопки прыжка. Игра видит прыжок как ПЕРЕХОД 256 -> 65537 между
# соседними usercmd (edge), постоянное значение эджей не даёт.
JUMP_PRESS = 65537
JUMP_IDLE = 256

# ==================== ТАЙМИНГ ПРЫЖКА ====================
# Схема взята у VESTA (features/misc/bhop.cpp) и адаптирована под наш канал
# (запись ButtonJump в память, а не инжект клавиши):
#
#  * жмём ОДИН раз за игровой тик - на смене m_flSimulationTime. Повторный
#    пресс внутри того же тика CS2 считает спамом и «съедает» прыжок;
#  * пресс держим РОВНО ОДИН тик (17 мс): за это время хотя бы одна сборка
#    usercmd гарантированно видит кнопку нажатой. Держать дольше нельзя:
#    на перепаде высоты полёт короче hold, кнопка остаётся зажатой в момент
#    приземления -> перехода 256->65537 нет -> прыжок не срабатывает, скорость
#    сбивает трение (симптом: на ступеньках/перепадах ~190 вместо ~300);
#  * если за HOLD_MAX игра так и не отпустила землю - прыжок не засчитан:
#    снимаем пресс (256), выжидаем больше тика и пробуем ещё раз. Это
#    единственный повтор, непрерывной волны 65537/256 больше нет;
#  * момент нажатия после приземления слегка размазан (humanize) в пределах
#    BhopPressSpreadMs, по умолчанию 0..2 мс - окно сохранения скорости узкое.
FL_ONGROUND = 1
GROUND_ENTITY_NONE = -1       # handle 0xFFFFFFFF, прочитанный как int

JUMP_HOLD_MIN = 0.016         # пресс обязан накрыть хотя бы один тик
JUMP_HOLD_MAX = 0.017         # ровно один тик: дольше = кнопка зажата при приземлении
JUMP_RELEASE_GAP = 0.017      # > тика: игра обязана увидеть 256 до новой попытки
PRESS_SPREAD_MS = 2.0         # humanize: разброс нажатия после приземления, мс
# Пока НАШ пресс ещё не выставлен, кратковременное «моргание» флага земли
# (склоны, ступеньки, край платформы) не считаем воздухом. Даём 2 тика.
GROUND_GRACE = 0.030


# Структурные константы entity-листа (в дампах их нет по определению)
ENT_BUCKET_STEP = 0x8
ENT_IDENTITY = 0x10
ENT_STRIDE = 112
HANDLE_SER_MASK = 0x7FFF
HANDLE_IDX_MASK = 0x1FF

DEG_PER_COUNT = 0.022     # градусов поворота на один каунт мыши

# IPC-копия настроек раз в 25 мс (сталл IPC не должен ронять окно прыжка)
OPTS_REFRESH = 0.025

# Кэш фокуса: GetForegroundWindow/GetWindowText на 1 кГц = ~1000 Win-вызовов/с
# (конвенция "вин-вызовы - кэш 0.25 с", триггер-прецедент). Смена окна
# символов не печатает - 250 мс задержки безопасны. Курсор-гейт НЕ кэшируется:
# он защищает ввод (стрейф-клавиши в чате), ему нужна нулевая задержка.
FOCUS_REFRESH = 0.25
_fg_cache_title = ""
_fg_cache_ts = 0.0

CURSOR_SHOWING = 0x0001
CURSOR_SUPPRESSED = 0x0002


class _POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]


class _CURSORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("hCursor", ctypes.c_void_p),
        ("ptScreenPos", _POINT),
    ]


def _cursor_visible():
    """True, если системный курсор ВИДЕН (чат/консоль/меню CS2).
    Любой сбой чтения = False: сбой никогда не блокирует бхоп."""
    ci = _CURSORINFO()
    ci.cbSize = ctypes.sizeof(_CURSORINFO)
    try:
        if not ctypes.windll.user32.GetCursorInfo(ctypes.byref(ci)):
            return False
    except Exception:
        return False
    if ci.flags & CURSOR_SUPPRESSED:
        return False
    return bool(ci.flags & CURSOR_SHOWING)


def _move_mouse(dx):
    if dx != 0:
        ctypes.windll.user32.mouse_event(0x0001, int(dx), 0, 0, 0)


def _bezier_emit(counts, intensity):
    """Дробит поворот на подшаги вдоль квадратичной Безье во времени.
    P0=(0,0), P2=(1,1), P1=(c,c): c=0.5 -> тождественно линейно,
    intensity 0..1 -> c 0.5..1.0 -> всё более выраженная S-кривая."""
    counts = int(counts)
    if counts == 0:
        return
    intensity = max(0.0, min(1.0, float(intensity)))
    if intensity <= 0.02:
        _move_mouse(counts)
        return
    steps = 4
    c = 0.5 + 0.5 * intensity
    emitted = 0
    for i in range(1, steps + 1):
        t = i / steps
        y = 2.0 * t * (1.0 - t) * c + t * t
        target = int(round(counts * y))
        d = target - emitted
        if d:
            _move_mouse(d)
            emitted += d
        if i < steps:
            time.sleep(0.001)
    if emitted != counts:
        _move_mouse(counts - emitted)


def _key_down(vk):
    win32api.keybd_event(vk, win32api.MapVirtualKey(vk, 0), 0, 0)


def _key_up(vk):
    win32api.keybd_event(vk, win32api.MapVirtualKey(vk, 0), KEYEVENTF_KEYUP, 0)


def _norm_angle(a):
    while a > 180.0:
        a -= 360.0
    while a < -180.0:
        a += 360.0
    return a


class StrafeEngine:
    def __init__(self):
        self.side = 1
        self.key_vk = 0
        self.state = "idle"      # idle | hold
        self.release_time = 0.0

    def reset(self):
        if self.key_vk:
            _key_up(self.key_vk)
            self.key_vk = 0
        self.state = "idle"

    def update(self, opts, now, vel, view_yaw, sens):
        """Один вызов = один шаг. Возвращает каунты мыши для этого шага."""
        speed = math.hypot(vel.x, vel.y)

        # Слишком медленно или камера смотрит не туда, куда летим - не стрейфим
        if speed < 50.0:
            self.reset()
            return 0
        vel_yaw = math.degrees(math.atan2(vel.y, vel.x))
        if abs(_norm_angle(vel_yaw - view_yaw)) > 60.0:
            self.reset()
            return 0

        if self.state == "hold":
            if now >= self.release_time:
                if self.key_vk:
                    _key_up(self.key_vk)
                    self.key_vk = 0
                self.state = "idle"
            return 0

        # --- новый стрейф-тик ---
        self.side = -self.side
        s = self.side * (-1 if STRAFE_INVERT_KEYS else 1)

        # идеальный угол: окно, где Source даёт ускорение
        a = AIRACCEL * 30.0 * TICK
        ratio = min(1.0, a / max(speed, 1.0))
        theta = math.degrees(math.asin(ratio))
        theta = max(0.5, min(theta, float(opts.get("BhopStrafeMaxAngle", 4.0))))
        # лёгкий человеческий шум: ползунок Безье управляет формой хода мыши
        # микро-джиттер для снижения периодичности (безопасен)
        theta += random.uniform(-0.10, 0.10) * theta

        # камера на theta впереди вектора скорости со стороны стрейфа
        desired = _norm_angle(vel_yaw - s * theta)
        delta_yaw = _norm_angle(view_yaw - desired)
        delta_yaw = max(-3.0, min(3.0, delta_yaw))   # защита от снапов
        counts = int(round(delta_yaw / (DEG_PER_COUNT * sens)))

        vk = VK_D if s == 1 else VK_A
        _key_down(vk)
        self.key_vk = vk

        speed_mult = max(0.3, min(3.0, float(opts.get("BhopStrafeSpeed", 1.0))))
        hold = (TICK / speed_mult)
        hold += random.uniform(-0.0005, 0.0005)  # ±0.5мс микро-джиттер
        if hold < 0.012:
            hold = 0.012
        self.release_time = now + hold
        self.state = "hold"
        return counts


def _read_sensitivity(processHandle, clientBaseAddress, Offsets):
    try:
        sens_ptr = memfuncs.ProcMemHandler.ReadPointer(
            processHandle, clientBaseAddress + Offsets.offset.dwSensitivity)
        if sens_ptr:
            val = memfuncs.ProcMemHandler.ReadFloat(
                processHandle, sens_ptr + Offsets.offset.dwSensitivity_sensitivity)
            if 0.05 <= val <= 10.0:
                return val
    except Exception:
        pass
    return 1.0


class JumpTiming:
    """Прыжок «тапом» на приземлении, не чаще одного раза за игровой тик.

    Схема (по мотивам VESTA): пресс привязан к смене m_flSimulationTime, а не
    к свободному таймеру; держим его до выхода в воздух, но не дольше
    JUMP_HOLD_MAX. Если прыжок не засчитан - снимаем, выжидаем больше тика и
    пробуем ещё раз. Никакой непрерывной волны 65537/256, как в старой версии.
    """

    def __init__(self):
        self.was_ground = False
        self.ground_ts = 0.0        # когда последний раз видели «стоим на чём-то»
        self.mode = "idle"
        self.prev_mode = ""
        self.down = False           # наш пресс сейчас в памяти
        self.down_ts = 0.0
        self.arm_at = None          # когда разрешено нажать (None = не взведено)
        self.tap_sim = None         # тик, в котором уже был тап (сбрасывается только reset)
        # Счётчики только для дебага
        self.cnt_edge = 0
        self.cnt_reedge = 0
        self.cnt_air = 0

    def reset(self, processHandle, jump_addr):
        self.was_ground = False
        self.ground_ts = 0.0
        self.mode = "idle"
        self.down = False
        self.arm_at = None
        self.tap_sim = None
        try:
            memfuncs.ProcMemHandler.WriteInt(processHandle, jump_addr, JUMP_IDLE)
        except Exception:
            pass

    def update(self, processHandle, jump_addr, space_held, on_ground,
               sim_time, now, spread_ms):
        """Возвращает записанное значение; mode - для дебага.

        on_ground - сырое «стоим на чём-то» (m_fFlags | m_hGroundEntity).
        sim_time - m_flSimulationTime локального павна (None, если оффсета
        нет): меняется раз в игровой тик, по нему и считаем «новый тик».
        spread_ms - humanize: задержка нажатия после приземления, 0..spread.
        """
        self.prev_mode = self.mode

        # 1. Клавиша отпущена: всё в покой, пресс снять (256 нужен, чтобы
        #    следующее нажатие снова дало эдж).
        if not space_held:
            if self.down:
                self.down = False
                memfuncs.ProcMemHandler.WriteInt(processHandle, jump_addr,
                                                 JUMP_IDLE)
            self.was_ground = False
            self.ground_ts = 0.0
            self.arm_at = None
            self.tap_sim = None
            self.mode = "idle"
            return JUMP_IDLE

        if on_ground:
            self.ground_ts = now
        else:
            in_air = (self.ground_ts == 0.0 or
                      (now - self.ground_ts) >= GROUND_GRACE)
            if in_air:
                # Настоящий воздух: свой пресс снимаем (он уже сработал или
                # уже бесполезен), эдж следующего прыжка будет новым.
                if self.down:
                    self.down = False
                    memfuncs.ProcMemHandler.WriteInt(processHandle, jump_addr,
                                                     JUMP_IDLE)
                if self.was_ground or self.mode != "air":
                    self.cnt_air += 1
                self.was_ground = False
                self.arm_at = None
                self.mode = "air"
                return JUMP_IDLE
            # «Моргание» флага земли: новый прыжок не начинаем, но уже
            # нажатый держим дальше - иначе в памяти появится лишний эдж.
            if self.down:
                if (now - self.down_ts) < JUMP_HOLD_MAX:
                    memfuncs.ProcMemHandler.WriteInt(processHandle, jump_addr,
                                                     JUMP_PRESS)
                    self.mode = "press"
                    return JUMP_PRESS
                self.down = False
                memfuncs.ProcMemHandler.WriteInt(processHandle, jump_addr,
                                                 JUMP_IDLE)
                # Возврат земли после снятия = новое приземление (короткий
                # полёт на перепаде высоты). Без сброса фронта прыжок ждал бы
                # arm_at и терял ещё один-два тика на трение.
                self.was_ground = False
                self.arm_at = now + JUMP_RELEASE_GAP
                self.tap_sim = None
            self.mode = "wait_ground"
            return JUMP_IDLE

        # 2. Фронт приземления: взводим нажатие с небольшим разбросом.
        if not self.was_ground:
            self.was_ground = True
            try:
                spread = max(0.0, float(spread_ms)) / 1000.0
            except (TypeError, ValueError):
                spread = 0.0
            self.arm_at = now + random.uniform(0.0, spread)

        # 3. Держим пресс. Пишем каждый проход цикла: игра может обновлять
        #    свою кнопку из реального ввода, и одна запись «испарится».
        if self.down:
            if (now - self.down_ts) < JUMP_HOLD_MAX:
                memfuncs.ProcMemHandler.WriteInt(processHandle, jump_addr,
                                                 JUMP_PRESS)
                self.mode = "press"
                return JUMP_PRESS
            # Прыжок не засчитан (всё ещё на земле): снять и повторить позже.
            self.down = False
            memfuncs.ProcMemHandler.WriteInt(processHandle, jump_addr, JUMP_IDLE)
            self.arm_at = now + JUMP_RELEASE_GAP
            self.tap_sim = None
            self.cnt_reedge += 1
            self.mode = "retry"
            return JUMP_IDLE

        # 4. Нажатие: один тап в игровой тик.
        if self.arm_at is not None and now >= self.arm_at:
            if sim_time is None or sim_time != self.tap_sim:
                memfuncs.ProcMemHandler.WriteInt(processHandle, jump_addr,
                                                 JUMP_PRESS)
                self.down = True
                self.down_ts = now
                self.tap_sim = sim_time
                self.arm_at = None
                self.cnt_edge += 1
                self.mode = "edge"
                return JUMP_PRESS
            # Тик ещё не сменился - ждём его, иначе будет спам в одном тике.
            self.mode = "wait_tick"
            return JUMP_IDLE

        self.mode = "armed"
        return JUMP_IDLE



def Bhop_Update(processHandle, clientBaseAddress, Offsets, opts, engine,
                timing, dbg):
    global _fg_cache_title, _fg_cache_ts
    try:
        now_fc = time.perf_counter()
        if now_fc - _fg_cache_ts >= FOCUS_REFRESH:
            try:
                hwnd = win32gui.GetForegroundWindow()
                _fg_cache_title = win32gui.GetWindowText(hwnd)
            except Exception:
                _fg_cache_title = ""
            _fg_cache_ts = now_fc
        title = _fg_cache_title

        dbg["fg"] = title

        if title != "Counter-Strike 2":
            engine.reset()
            return

        # Чат/консоль/меню: курсор виден - идёт ввод текста, пробел это
        # пробел. До любых записей в кнопку прыжка. Fail-open.
        if _cursor_visible():
            engine.reset()
            timing.reset(processHandle, clientBaseAddress + Offsets.offset.ButtonJump)
            dbg["blocked"] = "cursor"
            return

        jump_addr = clientBaseAddress + Offsets.offset.ButtonJump

        localPlayer = memfuncs.ProcMemHandler.ReadPointer(
            processHandle,
            clientBaseAddress + Offsets.offset.dwLocalPlayerController)
        if not localPlayer:
            # Сброс перед выходом: иначе зажатые A/D (keybd_event) и
            # ButtonJump=65537 остаются висеть до следующего удачного кадра,
            # а при повторяющемся сбое чтения - навсегда.
            engine.reset()
            timing.reset(processHandle, clientBaseAddress + Offsets.offset.ButtonJump)
            return

        localPawn = memfuncs.ProcMemHandler.ReadInt(
            processHandle, localPlayer + Offsets.offset.m_hPlayerPawn)
        if not localPawn:
            engine.reset()
            timing.reset(processHandle, clientBaseAddress + Offsets.offset.ButtonJump)
            return

        entityList = memfuncs.ProcMemHandler.ReadPointer(
            processHandle, clientBaseAddress + Offsets.offset.dwEntityList)
        listEntry = memfuncs.ProcMemHandler.ReadPointer(
            processHandle,
            entityList + (ENT_BUCKET_STEP * ((localPawn & HANDLE_SER_MASK) >> 9) + ENT_IDENTITY))
        localPawn = memfuncs.ProcMemHandler.ReadPointer(
            processHandle, listEntry + (ENT_STRIDE * (localPawn & HANDLE_IDX_MASK)))
        if not localPawn:
            engine.reset()
            timing.reset(processHandle, clientBaseAddress + Offsets.offset.ButtonJump)
            return

        flags = memfuncs.ProcMemHandler.ReadInt(
            processHandle, localPawn + Offsets.offset.m_fFlags)
        ground_flags = bool(flags & FL_ONGROUND)

        # m_hGroundEntity - вторая опора: на склонах, ступеньках и краях
        # m_fFlags «моргает», из-за чего пресс уходил в воздух и прыжок
        # съедался. Handle 0xFFFFFFFF (в int = -1) = под ногами ничего.
        ground_ent = False
        o_hground = int(getattr(Offsets.offset, "m_hGroundEntity", 0) or 0)
        if o_hground:
            try:
                hg = memfuncs.ProcMemHandler.ReadInt(
                    processHandle, localPawn + o_hground)
                ground_ent = hg not in (0, GROUND_ENTITY_NONE)
            except Exception:
                ground_ent = False
        on_ground = ground_flags or ground_ent

        # m_flSimulationTime меняется раз в игровой тик - по нему жать не чаще
        # одного раза за тик (VESTA). Нет оффсета - работаем без привязки.
        sim_time = None
        o_sim = int(getattr(Offsets.offset, "m_flSimulationTime", 0) or 0)
        if o_sim:
            try:
                sim_time = memfuncs.ProcMemHandler.ReadFloat(
                    processHandle, localPawn + o_sim)
            except Exception:
                sim_time = None

        space_held = bool(win32api.GetAsyncKeyState(VK_SPACE) & 0x8000)

        dbg["space"] = int(space_held)
        dbg["ground"] = int(on_ground)
        dbg["flags"] = int(ground_flags)
        dbg["gent"] = int(ground_ent)

        # === БХОП: тап на приземлении, один за игровой тик ===
        w = timing.update(processHandle, jump_addr, space_held, on_ground,
                          sim_time, time.perf_counter(),
                          opts.get("BhopPressSpreadMs", PRESS_SPREAD_MS))

        dbg["w"] = w
        dbg["mode"] = timing.mode
        dbg["mode_changed"] = timing.mode != timing.prev_mode
        dbg["cnt_e"] = timing.cnt_edge
        dbg["cnt_r"] = timing.cnt_reedge

        # === АВТОСТРЕЙФ ===
        if not opts.get("EnableBhopAutoStrafe", False):
            engine.reset()
            return

        # Автострейф - как раньше: ориентир именно m_fFlags. m_hGroundEntity
        # на склонах держится дольше и сбрасывал бы стрейф на каждом прыжке.
        if not space_held or ground_flags:
            engine.reset()
            return

        vel = memfuncs.ProcMemHandler.ReadVec(
            processHandle, localPawn + Offsets.offset.m_vecVelocity)
        view_yaw = memfuncs.ProcMemHandler.ReadFloat(
            processHandle,
            clientBaseAddress + Offsets.offset.dwViewAngles + 4)
        sens = _read_sensitivity(processHandle, clientBaseAddress, Offsets)

        counts = engine.update(opts, time.perf_counter(), vel, view_yaw, sens)
        if counts:
            _bezier_emit(counts, opts.get("BhopBezierIntensity", 0.5))

    except Exception as e:
        dbg["err"] = repr(e)
        logutil.debug(f"Bhop error: {e}")


def BhopThreadFunction(Options, Offsets):
    connector = ProcessConnector("cs2.exe", modules=["client.dll"])
    engine = StrafeEngine()
    timing = JumpTiming()

    # ButtonJump - статический оффсет кнопки прыжка в client.dll и
    # ЕДИНСТВЕННАЯ цель записи в bhop. Если его нет в дампе, jump_addr
    # выродился бы в clientBaseAddress+0 (заголовок образа client.dll) -
    # запись туда повредила бы модуль и уронила игру. Лучше не работать.
    if not int(getattr(Offsets.offset, "ButtonJump", 0) or 0):
        print("[bhop] нет оффсета ButtonJump в дампе - модуль отключён. "
              "Обнови output/ (запусти CS2, потом cs2-dumper -f json)", flush=True)
        while True:
            time.sleep(5)
        return

    # ButtonJump - глобал client.dll, его RVA меняется между сборками.
    # Если дамп не от текущей сборки - запись уйдёт в чужой глобал движка.
    try:
        from functions import buildcheck
        _proc0 = connector.ensure_process()
        _eng0 = connector.ensure_module("engine2.dll")
        if not buildcheck.builds_match(_proc0, _eng0):
            print("[bhop] OFF - дамп оффсетов не совпадает со сборкой игры "
                  "(ButtonJump указывал бы в чужой глобал). Перегенерируй output/.",
                  flush=True)
            while True:
                time.sleep(5)
    except Exception:
        pass

    local_opts = dict(Options.items())
    opts_ts = time.time()

    dbg = {}
    dbg_ts = 0.0

    while True:
        try:
            now = time.time()
            if now - opts_ts >= OPTS_REFRESH:
                local_opts = dict(Options.items())
                opts_ts = now

            if not local_opts.get("EnableBhop", False):
                engine.reset()
                time.sleep(0.01)
                continue

            h = connector.ensure_process()
            client = connector.ensure_module("client.dll")

            dbg.clear()
            Bhop_Update(h, client, Offsets, local_opts, engine, timing, dbg)

            if local_opts.get("BhopDebug", False):
                now2 = time.time()
                active = dbg.get("space") == 1 or dbg.get("mode") in ("edge", "press", "retry")

                # Пока прыгаем: печать на каждую смену режима (реальная
                # хронология тайминга) и не реже раза в 100 мс.
                # Вне прыжков - раз в секунду (пульс).
                if active:
                    if dbg.get("mode_changed") or (now2 - dbg_ts) >= 0.1:
                        dbg_ts = now2
                        print(
                            f"[bhop] space={dbg.get('space','-')} ground={dbg.get('ground','-')} "
                            f"flags={dbg.get('flags','-')} gent={dbg.get('gent','-')} "
                            f"w={dbg.get('w','-')} mode={dbg.get('mode','-')} "
                            f"taps={dbg.get('cnt_e',0)}/retry={dbg.get('cnt_r',0)}",
                            flush=True,
                        )
                elif (now2 - dbg_ts) >= 1.0:
                    dbg_ts = now2
                    fg = dbg.get("fg", "?")
                    fg_short = fg if len(fg) <= 24 else fg[:21] + "..."
                    print(
                        f"[bhop] fg='{fg_short}' blocked={dbg.get('blocked','-')} "
                        f"space={dbg.get('space','-')} ground={dbg.get('ground','-')}",
                        flush=True,
                    )

            time.sleep(0.001)
        except Exception as exc:
            logutil.debug(f"Bhop thread exception: {exc}")
            # Снять зажатые клавиши и вернуть ButtonJump в покой: иначе
            # исключение посреди стрейфа/прыжка оставляет их в игре.
            try:
                engine.reset()
                _h = connector.ensure_process()
                _c = connector.ensure_module("client.dll")
                timing.reset(_h, _c + Offsets.offset.ButtonJump)
            except Exception:
                pass
            connector.invalidate()
            time.sleep(0.01)
