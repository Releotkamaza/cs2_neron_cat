from ext.datatypes import *
from functions import memfuncs, gameinput
from functions import logutil
import globals
import time
import win32gui

oldPunch_x = 0.0
oldPunch_y = 0.0
_sens_warn_next = 0.0

# Кэш фокуса окна CS2: GetForegroundWindow/GetWindowText дёргались на каждом вызове (~1 кГц).
_FOCUS_TTL = 0.05
_focus_cache = {"ts": 0.0, "ok": False}


def _cs2_focused(now):
    if (now - _focus_cache["ts"]) >= _FOCUS_TTL:
        _focus_cache["ts"] = now
        try:
            _title = (win32gui.GetWindowText(
                win32gui.GetForegroundWindow()) or "").lower()
            _focus_cache["ok"] = "counter-strike" in _title
        except Exception:
            _focus_cache["ok"] = False
    return _focus_cache["ok"]


def RecoilControl_Update(processHandle, clientBaseAddress, Offsets, Options):
	global oldPunch_x, oldPunch_y

	try:
  # Сначала дешёвая проверка из локального снимка настроек: при
  # выключенном RCS не трогаем ни окно, ни память.
		if not Options.get("EnableRecoilControl"):
			return

		if not _cs2_focused(time.monotonic()):
			return

		localPlayer = memfuncs.ProcMemHandler.ReadPointer(processHandle, clientBaseAddress + Offsets.offset.dwLocalPlayerPawn)
		if not localPlayer:
			return

		shotsFired = memfuncs.ProcMemHandler.ReadInt(processHandle, localPlayer + Offsets.offset.m_iShotsFired)
  # Читаем указатель на службы отдачи
		aimPunchServicesPtr = memfuncs.ProcMemHandler.ReadPointer(processHandle, localPlayer + Offsets.offset.m_pAimPunchServices)

		if aimPunchServicesPtr:
			aimPunch_x = memfuncs.ProcMemHandler.ReadFloat(processHandle, aimPunchServicesPtr + Offsets.offset.m_predictableBaseAngle)
			aimPunch_y = memfuncs.ProcMemHandler.ReadFloat(processHandle, aimPunchServicesPtr + Offsets.offset.m_predictableBaseAngle + 0x4)
		else:
			aimPunch_x, aimPunch_y = 0.0, 0.0

  # dwSensitivity в свежих дампах cs2-dumper отсутствует (_safe_offset > 0): читать по clientBase+0
  # бессмысленно (MZ-заголовок как указатель), а предупреждение раньше печаталось…
		global _sens_warn_next
		sensitivity = 0.0
		_sens_off = int(getattr(Offsets.offset, "dwSensitivity", 0) or 0)
		_sens_fld = int(getattr(Offsets.offset, "dwSensitivity_sensitivity", 0) or 0)
		if _sens_off and _sens_fld:
			sensitivityBase = memfuncs.ProcMemHandler.ReadPointer(processHandle, clientBaseAddress + _sens_off)
			if sensitivityBase and sensitivityBase >= 0x10000:
				sensitivity = memfuncs.ProcMemHandler.ReadFloat(processHandle, sensitivityBase + _sens_fld)
  # Neutral unit-gain fallback when c_sens is unreadable (stale/zero dwSensitivity on this build).
		if (not sensitivity or sensitivity < 0.05 or sensitivity > 100.0):
			_now = time.monotonic()
			if _now >= _sens_warn_next:
				_sens_warn_next = _now + 60.0
				logutil.error(
					"rcs: c_sens %s not in plausible window [0.05, 100];"
					" using user-tunable fallback gain (stale/zero dwSensitivity?)", sensitivity)
			try:
				sensitivity = float(Options.get("RecoilSensitivity", 1.0) or 1.0)
			except (TypeError, ValueError):
				sensitivity = 1.0
   # Кламп в тот же правдоподобный диапазон [0.05, 100]: отрицательное или почти нулевое значение
   # переворачивало знак / взрывало moveX.
			if sensitivity < 0.05:
				sensitivity = 0.05
			elif sensitivity > 100.0:
				sensitivity = 100.0


		if 1 < shotsFired < 999999 and not globals.RCS_CTRL_BY_AIMBOT:
			deltaX = (aimPunch_x - oldPunch_x) * -1.0
			deltaY = (aimPunch_y - oldPunch_y) * -1.0

			moveX = (deltaY * 2.0 / sensitivity) / -0.022
			moveY = (deltaX * 2.0 / sensitivity) / 0.022

			try:
				smoothFactor = max(1.0, min(float(Options.get("RecoilControlSmoothing", 1.0) or 1.0), 3.0))
			except (TypeError, ValueError):
				smoothFactor = 1.0
			# Относительная дельта: moveMouseToLocation делал лишний GetCursorPos (hot path RCS до ~1 кГц).
			gameinput.moveMouseDelta(moveX / smoothFactor, moveY / smoothFactor)

			oldPunch_x = aimPunch_x
			oldPunch_y = aimPunch_y
		else:
			oldPunch_x = 0.0
			oldPunch_y = 0.0

	except Exception as e:
		logutil.debug(f"RCS error: {e}")
