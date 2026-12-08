import logging
import math
import pymem
import win32api
from ext.datatypes import *
from functions import memfuncs, calculations, gameinput
from features.esp.visibility import get_visibility
import globals
import time
import random
import os


# ==================== Диагностика (aim_dbg.log) ====================
# Цель: понять случай "с Deagle при зажатой клавише аима не стреляет, с AK
# стреляет". Аим кликов не делает вообще (только движение мыши), поэтому
# важно знать две вещи: видит ли Windows физическое нажатие ЛКМ, пока зажата
# клавиша аима, и сколько движения мыши аим успевает вставить между кадрами.
# Лог маленький: смена состояния ЛКМ + сводка раз в секунду.
_AIM_DBG = {
    "lmb_prev": 0,
    "presses": 0,
    "releases": 0,
    "press_while_aim": 0,
    "moves": 0,
    "move_px": 0.0,
    "frames": 0,
    "target_frames": 0,
    "ts": 0.0,
    "last_press_ts": 0.0,
}


def _aim_dbg_path():
    try:
        # globals - корневой модуль (functions.globals не существует;
        # прежний импорт молча падал и лог не создавался даже при FILE_LOGS).
        p = globals.log_path("aim_dbg.log")
        if p:
            return p
        if not getattr(globals, "FILE_LOGS", False):
            return None
    except Exception:
        return None
    try:
        return os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "aim_dbg.log")
    except Exception:
        return None


def _aim_dbg_write(line):
    p = _aim_dbg_path()
    if not p:
        return
    try:
        with open(p, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def _aim_dbg_tick(has_target, moved_px):
    """Смена состояния ЛКМ + сводка раз в секунду. Никогда не бросает."""
    if not getattr(globals, "FILE_LOGS", False):
        return
    try:
        d = _AIM_DBG
        now = time.time()
        lmb = 1 if (win32api.GetAsyncKeyState(0x01) & 0x8000) else 0
        if lmb != d["lmb_prev"]:
            if lmb:
                d["presses"] += 1
                d["press_while_aim"] += 1
                d["last_press_ts"] = now
                _aim_dbg_write(
                    "t=%.3f LMB_DOWN while_aim presses=%d moves_since=%d"
                    % (now, d["presses"], d["moves"]))
            else:
                d["releases"] += 1
                _aim_dbg_write("t=%.3f LMB_UP presses=%d releases=%d"
                               % (now, d["presses"], d["releases"]))
            d["lmb_prev"] = lmb
        d["frames"] += 1
        if has_target:
            d["target_frames"] += 1
        d["moves"] += 1
        d["move_px"] += float(moved_px or 0.0)
        if d["ts"] == 0.0:
            d["ts"] = now
            return
        win = now - d["ts"]
        if win < 1.0:
            return
        n = max(1, d["frames"])
        _aim_dbg_write(
            "t=%.1f aim frames=%d target=%d moves=%d avg_px=%.2f"
            " lmb_now=%d presses=%d releases=%d stale=%.3f"
            % (now, d["frames"], d["target_frames"], d["moves"],
               d["move_px"] / max(1, d["moves"]), d["lmb_prev"],
               d["presses"], d["releases"],
               (now - d["last_press_ts"]) if d["last_press_ts"] else -1.0))
        for k in ("frames", "target_frames", "moves", "presses",
                  "releases"):
            d[k] = 0
        d["move_px"] = 0.0
        d["ts"] = now
    except Exception:
        pass


def is_valid_address(address):
	return address is not None and 0x10000 < address < 0x7FFFFFFFFFFF

# GUI sends the label "Head"/"Neck"/"Torso"/"Leg" (case-insensitive) or a
# legacy int slot 0..3. Map to a valid skeleton index read via BONE_ARRAY_OFF
# (0x80), 32-byte records. "Head" is the single head bone: index 7 ==
# BONE_HEAD_FALLBACK (features/esp/core.py; same fallback as
# triggerbot.read_head_center). The old code referenced
# PLAYER_BONES["head"] / ["seck_0"] / ["spine_2"] which DO NOT EXIST in
# PLAYER_BONES -> KeyError on every call -> the whole Aimbot_Update fell into
# except and aim never worked.
_AIM_BONE_BY_NAME = {
    "head":  7,
    "neck":  PLAYER_BONES["neck"],        # 6
    "torso": PLAYER_BONES["chest"],       # 5
    "leg":   PLAYER_BONES["leg_lower_L"],  # 18
}
_AIM_LEGACY_INT_TO_NAME = ("Head", "Neck", "Torso", "Leg")


def ResolveBoneToID(selectedIndex):
    """Accept a GUI label or legacy int slot and return a valid bone index.
    Never raises: unknown label -> head (7)."""
    key = selectedIndex
    if isinstance(key, int):
        key = _AIM_LEGACY_INT_TO_NAME[key] if 0 <= key < len(_AIM_LEGACY_INT_TO_NAME) else "Head"
    try:
        norm = str(key).strip().lower()
    except Exception:
        norm = "head"
    if norm in _AIM_BONE_BY_NAME:
        return _AIM_BONE_BY_NAME[norm]
    return _AIM_BONE_BY_NAME["head"]



_last_update_time = time.perf_counter()
def Aimbot_Update(processHandle, clientBaseAddress, Offsets, Options, Runtime=None):
	m_flIntervalPerTick = 0.015625
	global _last_update_time
	try:

		current_time = time.perf_counter()
		frame_time = current_time - _last_update_time
		_last_update_time = current_time

		localPawn = memfuncs.ProcMemHandler.ReadPointer(processHandle, clientBaseAddress + Offsets.offset.dwLocalPlayerPawn)
		localController = memfuncs.ProcMemHandler.ReadPointer(processHandle, clientBaseAddress + Offsets.offset.dwLocalPlayerController)
		localTeam = memfuncs.ProcMemHandler.ReadInt(processHandle, localPawn + Offsets.offset.m_iTeamNum)
		localOrigin = memfuncs.ProcMemHandler.ReadVec(processHandle, localPawn + Offsets.offset.m_vOldOrigin)
		localView = memfuncs.ProcMemHandler.ReadVec(processHandle, localPawn + Offsets.offset.m_vecViewOffset)
		viewMatrix = memfuncs.ProcMemHandler.ReadMatrix(processHandle, clientBaseAddress + Offsets.offset.dwViewMatrix)
		entityList = memfuncs.ProcMemHandler.ReadPointer(processHandle, clientBaseAddress + Offsets.offset.dwEntityList)

		AimBoneID = ResolveBoneToID(Options["AimPosition"])
		bestEntity2D = None
		bestEntity3D = None
		bestMetric = float("inf")

		for i in range(64):
			try:
				listEntry = memfuncs.ProcMemHandler.ReadPointer(processHandle, entityList + 8 * ((i & 0x7FFF) >> 9) + 16)
				if not is_valid_address(listEntry):
					continue

				controller = memfuncs.ProcMemHandler.ReadPointer(processHandle, listEntry + 112 * (i & 0x1FF))
				if not is_valid_address(controller):
					continue

				pawnHandle = memfuncs.ProcMemHandler.ReadInt(processHandle, controller + Offsets.offset.m_hPlayerPawn)
				if pawnHandle == 0:
					continue

				listEntry2 = memfuncs.ProcMemHandler.ReadPointer(processHandle, entityList + 0x8 * ((pawnHandle & 0x7FFF) >> 9) + 0x10)
				if not is_valid_address(listEntry2):
					continue

				pawn = memfuncs.ProcMemHandler.ReadPointer(processHandle, listEntry2 + 0x70 * (pawnHandle & 0x1FF))
				if not is_valid_address(pawn):
					continue

				if pawn == localPawn:
					continue

				lifestate = memfuncs.ProcMemHandler.ReadInt(processHandle, pawn + Offsets.offset.m_lifeState)
				if lifestate != 256:
					continue

				team = memfuncs.ProcMemHandler.ReadInt(processHandle, pawn + Offsets.offset.m_iTeamNum)
				if Options["EnableAimbotTeamCheck"] and team == localTeam:
					continue

				sceneNode = memfuncs.ProcMemHandler.ReadPointer(processHandle, pawn + Offsets.offset.m_pGameSceneNode)
				boneMatrix = memfuncs.ProcMemHandler.ReadPointer(processHandle, sceneNode + Offsets.offset.m_modelState + 0x80)
				headPos = memfuncs.ProcMemHandler.ReadVec(processHandle, boneMatrix + (AimBoneID * 32))
				origin = memfuncs.ProcMemHandler.ReadVec(processHandle, pawn + Offsets.offset.m_vOldOrigin)

				# Единая проверка видимости (та же, что у ESP и триггера):
				# дым — всегда, BVH — по геометрии карты с общим кэшем по
				# павну. Маска засвета больше не используется.
				if Options["EnableAimbotVisibilityCheck"]:
					try:
						_eye = Vector3(localOrigin.x + localView.x,
						               localOrigin.y + localView.y,
						               localOrigin.z + localView.z)
						_smokes = None
						if Runtime is not None:
							_smokes = getattr(Runtime, "smokes", None)
						_vis, _ = get_visibility(
							pawn, _eye, None, headPos, None,
							tier="simple", smokes=_smokes, now=time.time())
						if not _vis:
							continue
					except Exception:
						pass

				if Options["EnableAimbotPrediction"]:
					ticks_passed = frame_time / m_flIntervalPerTick
					base_ticks_to_predict = 3.55
					ticks_to_predict = base_ticks_to_predict + max(0.0, ticks_passed)
					
					prediction_time = m_flIntervalPerTick * ticks_to_predict
					target_vel = memfuncs.ProcMemHandler.ReadVec(processHandle, pawn + Offsets.offset.m_vecVelocity)
					local_vel = memfuncs.ProcMemHandler.ReadVec(processHandle, localPawn + Offsets.offset.m_vecVelocity)
					relative_vel = Vector3(
						target_vel.x - local_vel.x,
						target_vel.y - local_vel.y,
						target_vel.z - local_vel.z
					)
					headPos = Vector3(
						headPos.x + relative_vel.x * prediction_time,
						headPos.y + relative_vel.y * prediction_time,
						headPos.z + relative_vel.z * prediction_time
					)

				head2d = calculations.world_to_screen(viewMatrix, headPos)
				if head2d is None:
					continue

				screenCenter = Vector2(globals.SCREEN_WIDTH / 2, globals.SCREEN_HEIGHT / 2)
				pixelDist = calculations.distance_vec2(head2d, screenCenter)
				if pixelDist >= Options["AimbotFOV"]:
					continue

				entityDist = calculations.distance_vec3(origin, localOrigin)
				totalMetric = pixelDist + entityDist

				if totalMetric < bestMetric:
					bestMetric = totalMetric
					bestEntity2D = head2d
					bestEntity3D = headPos

			except Exception as e:
				logging.debug(f"[Entity {i}] Read failed: {e}")
				continue

		if bestEntity2D is not None and bestEntity3D is not None:
			cameraOrigin = localOrigin + localView
			newAngles = calculations.calculate_angles(cameraOrigin, bestEntity3D)

			shotsFired = memfuncs.ProcMemHandler.ReadInt(processHandle, localPawn + Offsets.offset.m_iShotsFired)
			if shotsFired > 1 and Options["EnableRecoilControl"]:
				globals.RCS_CTRL_BY_AIMBOT = True
				punchSvc = memfuncs.ProcMemHandler.ReadPointer(processHandle, localPawn + Offsets.offset.m_pAimPunchServices)
				punch = memfuncs.ProcMemHandler.ReadVec(processHandle, punchSvc + Offsets.offset.m_predictableBaseAngle) if punchSvc else Vector3(0.0, 0.0, 0.0)
				punchX = punch.x * 12.0
				punchY = punch.y * 12.0
				recoilSmooth = max(1.0, min(float(Options["RecoilControlSmoothing"]), 3.0))
				punchX /= recoilSmooth
				punchY /= recoilSmooth

				bestEntity2D.y -= punchX
				bestEntity2D.x += punchY

			crosshairX = globals.SCREEN_WIDTH / 2.0
			crosshairY = globals.SCREEN_HEIGHT / 2.0

			sensitivityBase = memfuncs.ProcMemHandler.ReadPointer(processHandle, clientBaseAddress + Offsets.offset.dwSensitivity)
			sensitivity = 0.0
			if sensitivityBase and sensitivityBase >= 0x10000:
				sensitivity = memfuncs.ProcMemHandler.ReadFloat(processHandle, sensitivityBase + Offsets.offset.dwSensitivity_sensitivity)
			sens_ok = True
			if (not sensitivity or sensitivity < 0.05 or sensitivity > 100.0):
				logging.warning(
					"aimbot: c_sens %s not in plausible window [0.05, 100];"
					" using user-tunable fallback gain (stale/zero dwSensitivity?)", sensitivity)
				sensitivity = float(Options.get("AimbotSensitivity", 1.0) or 1.0)
				sens_ok = False

			# Пересчёт в «тики» мыши делается в самом конце (gain), поэтому
			# здесь работаем только в экранных пикселях.

			# Хуманизация движения прицела (всегда активна): экспоненциальное
			# доведение + ветер/overshoot/тремор — см. _human_aim_move.
			# Скорость задаётся AimbotSmoothing (1..10): чем выше — медленнее.
			nextPos = _human_aim_move(
				Vector2(crosshairX, crosshairY),
				Vector2(bestEntity2D.x, bestEntity2D.y),
				Options,
			)

			# Экранные пиксели -> «тики» мыши. Игра крутит вид на
			# m_yaw(=0.022°)*sensitivity за тик, а угол на пиксель экрана =
			# fov_гориз / ширина. Без этого перевода шаг аима был не в тех
			# единицах: при sens>1 прицел перелетал, при sens<1 не доводил —
			# тот самый промах на 20-30°. Считаем от ПЕРЕКРЕСТЬЯ (центр
			# экрана): bestEntity2D посчитан текущей view-matrix.
			gain = _screen_px_to_mouse_gain(sensitivity)
			if not sens_ok:
				# Чувствительность не прочиталась: точный перевод пиксель->
				# тик посчитать нельзя, а завышенный гейн дал бы перелёт
				# (фракция*гейн > 1 - колебания вокруг цели). Ограничиваем
				# шаг до «1 тик на пиксель» - тогда недоводка, но не промах.
				gain = min(gain, 1.0)
			gameinput.moveMouseDelta(
				(nextPos.x - crosshairX) * gain,
				(nextPos.y - crosshairY) * gain,
			)
			_aim_dbg_tick(True, math.hypot(nextPos.x - crosshairX,
			                               nextPos.y - crosshairY))
		else:
			_aim_dbg_tick(False, 0.0)
		globals.RCS_CTRL_BY_AIMBOT = False

	except pymem.exception.MemoryReadError as e:
		logging.debug(f"Aimbot Loop MemoryReadError: {e}")
	except Exception as e:
		logging.error(f"Aimbot Loop Exception: {e}")


_aimbot_prev_target = None          # (screen_x, screen_y) последней цели
_aimbot_wind_mouse = {              # состояние WindMouse между кадрами
    "vx": 0.0, "vy": 0.0,
    "wind_x": 0.0, "wind_y": 0.0,
    "prev_x": 0.0, "prev_y": 0.0,
    "active": False,
}

# ==================== Хуманизация движения прицела ====================
# Параметры (все из Options, с разумными дефолтами). Хуманизация всегда
# активна; отключение не требуется — дефолты мягкие, движение близко к
# линейному smoothing при малых значениях ветра/тремора.
_AIM_OVERSHOOT_DEFAULT = 0.12   # доля пути для промаха/доводки
_AIM_TREMOR_DEFAULT = 0.06      # амплитуда микродрожания (пиксели)
_AIM_WIND_DEFAULT = 0.35        # сила случайного ветра WindMouse
_AIM_GRAVITY_DEFAULT = 0.85     # коэффициент притяжения к цели
_AIM_FRICTION_DEFAULT = 0.88    # трение (замедление в конце)

# Источниковский yaw: сколько ГРАДУСОВ поворота даёт один «тик» мыши при
# sensitivity = 1 (m_yaw=0.022 в CS2). Дальше градусы умножаются на c_sens.
_CS2_YAW_DEG_PER_COUNT = 0.022
# Горизонтальный FOV Counter-Strike 2: 90° на 4:3, шире на широком экране.
_CS2_BASE_FOV_H_43 = 90.0
_fov_h_cache = {"key": None, "fov": _CS2_BASE_FOV_H_43}


def _screen_fov_h():
	"""Горизонтальный FOV (градусы) для текущего разрешения.

	CS2 фиксирует вертикальный FOV (73.74°, т.е. 90° по горизонтали на 4:3)
	и расширяет горизонтальный на широких экранах: 106.26° на 16:9.
	"""
	try:
		w = float(globals.SCREEN_WIDTH) or 1920.0
		h = float(globals.SCREEN_HEIGHT) or 1080.0
	except Exception:
		w, h = 1920.0, 1080.0
	key = (round(w, 1), round(h, 1))
	if _fov_h_cache["key"] == key:
		return _fov_h_cache["fov"]
	aspect = max(0.25, min(4.0, w / max(h, 1.0)))
	# tan(45°) = 1 — вертикальная половина угла для 4:3 при 90° горизонтали.
	fov_v_half = math.atan((1.0 / (4.0 / 3.0)))
	fov_h = 2.0 * math.degrees(math.atan(aspect * math.tan(fov_v_half)))
	_fov_h_cache["key"] = key
	_fov_h_cache["fov"] = fov_h
	return fov_h


def _screen_px_to_mouse_gain(sensitivity):
	"""Множитель «экранный пиксель -> тик мыши» для текущего разрешения и sens.

	Один тик поворачивает вид на `_CS2_YAW_DEG_PER_COUNT * sensitivity`
	градусов; один экранный пиксель — на `fov_h / ширина` градусов.
	"""
	try:
		w = float(globals.SCREEN_WIDTH) or 1920.0
		sens = float(sensitivity)
	except Exception:
		w, sens = 1920.0, 1.0
	if w <= 1.0:
		return 1.0
	sens = max(0.01, min(100.0, sens))
	deg_per_px = _screen_fov_h() / w
	gain = deg_per_px / (_CS2_YAW_DEG_PER_COUNT * sens)
	# Страховка от битого c_sens: слишком большой гейн -> колебания вокруг
	# цели вместо доводки.
	return max(0.01, min(12.0, gain))


def _human_aim_move(current, target, opts):
    """Человечное движение курсора к цели (всегда активно).

    База — экспоненциальное доведение: за вызов проходится доля остатка
    (`gravity / AimbotSmoothing`), т.е. быстрый флик и плавное замедление в
    конце. Прежняя WindMouse-физика с ПОСТОЯННЫМ ускорением давала ~2 px за
    вызов (терминальная скорость pull/(1-friction)): при 200-240 вызовах/с
    это 0.5-0.7 c на 300 px — аим физически не успевал за целью ("недоводка",
    промахи в 20-30°).

    Поверх базы:
      * ветер — боковое смещение с инерцией (дуга траектории), гаснет у цели;
      * overshoot — редкий вынос ЗА цель на 0..10% пути с доводкой на
        следующем вызове;
      * микродрожание — гауссов шум у цели (эффект "липкости").

    current, target — Vector2. `current` — ПЕРЕКРЕСТЬЕ (центр экрана):
    target в экранных координатах посчитан текущей view-matrix, то есть
    относительно центра. Сходимость даёт сама игра — поворот вида двигает
    проекцию цели к центру, поэтому доля остатка за кадр = экспонента.
    Возвращает Vector2 (следующая точка прицела в экранных координатах).
    """
    # ВАЖНО: без этого объявления присваивание ниже делало имя локальным и
    # первое же чтение падало с UnboundLocalError -> Aimbot_Update уходил в
    # except, прицел не двигался вовсе.
    global _aimbot_prev_target
    overshoot_chance = float(opts.get("AimbotOvershootChance", _AIM_OVERSHOOT_DEFAULT))
    tremor = float(opts.get("AimbotTremor", _AIM_TREMOR_DEFAULT))
    wind = float(opts.get("AimbotWind", _AIM_WIND_DEFAULT))
    gravity = float(opts.get("AimbotGravity", _AIM_GRAVITY_DEFAULT))
    friction = float(opts.get("AimbotFriction", _AIM_FRICTION_DEFAULT))
    smoothing = float(opts.get("AimbotSmoothing", 4.0))
    # Слайдер 1..10: 1 - мгновенно, 10 - очень плавно.
    smoothing = max(1.0, min(20.0, smoothing))

    tx, ty = float(target.x), float(target.y)
    cx, cy = float(current.x), float(current.y)

    dx = tx - cx
    dy = ty - cy
    dist = (dx * dx + dy * dy) ** 0.5

    # Цель изменилась — сбрасываем состояние ветра.
    if _aimbot_prev_target is None or \
            abs(tx - _aimbot_prev_target[0]) > 2.0 or \
            abs(ty - _aimbot_prev_target[1]) > 2.0:
        _aimbot_prev_target = (tx, ty)
        _aimbot_wind_mouse["vx"] = 0.0
        _aimbot_wind_mouse["vy"] = 0.0
        _aimbot_wind_mouse["wind_x"] = 0.0
        _aimbot_wind_mouse["wind_y"] = 0.0
        _aimbot_wind_mouse["prev_x"] = cx
        _aimbot_wind_mouse["prev_y"] = cy
        _aimbot_wind_mouse["active"] = True

    wm = _aimbot_wind_mouse

    # Цель достигнута — сбрасываем состояние, возвращаем точную позицию.
    if dist < 1.5:
        wm["active"] = False
        wm["vx"] = 0.0
        wm["vy"] = 0.0
        wm["wind_x"] = 0.0
        wm["wind_y"] = 0.0
        return Vector2(tx, ty)

    # --- Overshoot: вынос за цель (не более 10% пути) с доводкой ---
    aim_tx, aim_ty = tx, ty
    if random.random() < overshoot_chance and dist > 8.0:
        factor = random.uniform(1.0, 1.10)
        aim_tx = cx + dx * factor
        aim_ty = cy + dy * factor

    # --- База: доля оставшегося пути за вызов ---
    frac = gravity / smoothing
    step_x = (aim_tx - cx) * frac
    step_y = (aim_ty - cy) * frac

    # --- Ветер: боковое смещение с инерцией, у цели гаснет ---
    wm["wind_x"] = wm["wind_x"] * friction + random.uniform(-wind, wind)
    wm["wind_y"] = wm["wind_y"] * friction + random.uniform(-wind, wind)
    wobble = min(1.0, dist / 60.0)
    step_x += wm["wind_x"] * wobble
    step_y += wm["wind_y"] * wobble

    # Шаг не больше остатка до цели: без пролёта мимо (overshoot - отдельно,
    # он задан в aim_tx/aim_ty и тоже ограничен долей пути).
    step_len = (step_x * step_x + step_y * step_y) ** 0.5
    max_step = max(1.0, dist)
    if step_len > max_step:
        scale = max_step / max(step_len, 1e-6)
        step_x *= scale
        step_y *= scale

    nx = cx + step_x
    ny = cy + step_y

    # --- Микродрожание (тремор) у цели ---
    if dist < 24.0 and tremor > 0.0:
        t = max(0.0, 1.0 - dist / 24.0)
        nx += random.gauss(0.0, tremor * t * 1.5)
        ny += random.gauss(0.0, tremor * t * 1.5)

    # Доводка на последнем отрезке: остаток меньше пары пикселей - берём
    # цель точно (иначе на медленном smoothing прицел "висит" рядом).
    fin_dx = tx - nx
    fin_dy = ty - ny
    fin_dist = (fin_dx * fin_dx + fin_dy * fin_dy) ** 0.5
    if fin_dist <= 2.0:
        nx, ny = tx, ty

    return Vector2(nx, ny)
