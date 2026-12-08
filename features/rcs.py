from ext.datatypes import *
from functions import memfuncs, gameinput
from functions import logutil
import globals
import win32gui

oldPunch_x = 0.0
oldPunch_y = 0.0

def RecoilControl_Update(processHandle, clientBaseAddress, Offsets, Options):
	global oldPunch_x, oldPunch_y

	try:
		if win32gui.GetWindowText(win32gui.GetForegroundWindow()) != "Counter-Strike 2":
			return
		
		if not Options["EnableRecoilControl"]:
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

		sensitivityBase = memfuncs.ProcMemHandler.ReadPointer(processHandle, clientBaseAddress + Offsets.offset.dwSensitivity)
		sensitivity = 0.0
		if sensitivityBase and sensitivityBase >= 0x10000:
			sensitivity = memfuncs.ProcMemHandler.ReadFloat(processHandle, sensitivityBase + Offsets.offset.dwSensitivity_sensitivity)
		# Neutral unit-gain fallback when c_sens is unreadable (stale/zero
		# dwSensitivity on this build).  Keeps RCS functional instead of
		# failing closed; a valid c_sens, when readable, overrides it.
		# c_sens plausibility window [0.05, 100]; a stale/zero/garbage read
		# falls back to the neutral unit gain instead of mis-scaling aim.
		if (not sensitivity or sensitivity < 0.05 or sensitivity > 100.0):
			logutil.error(
				"rcs: c_sens %s not in plausible window [0.05, 100];"
				" using user-tunable fallback gain (stale/zero dwSensitivity?)", sensitivity)
			sensitivity = float(Options.get("RecoilSensitivity", 1.0) or 1.0)


		if 1 < shotsFired < 999999 and not globals.RCS_CTRL_BY_AIMBOT:
			deltaX = (aimPunch_x - oldPunch_x) * -1.0
			deltaY = (aimPunch_y - oldPunch_y) * -1.0

			moveX = (deltaY * 2.0 / sensitivity) / -0.022
			moveY = (deltaX * 2.0 / sensitivity) / 0.022

			currentMouse = gameinput.getCurrentMousePosition()
			targetMouse = Vector2(currentMouse.x + moveX, currentMouse.y + moveY)

			smoothFactor = max(1.0, min(float(Options["RecoilControlSmoothing"]), 3.0))
			delta = Vector2(targetMouse.x - currentMouse.x, targetMouse.y - currentMouse.y)

			smoothedMove = Vector2(delta.x / smoothFactor, delta.y / smoothFactor)
			nextMouse = Vector2(currentMouse.x + smoothedMove.x, currentMouse.y + smoothedMove.y)

			gameinput.moveMouseToLocation(nextMouse)

			oldPunch_x = aimPunch_x
			oldPunch_y = aimPunch_y
		else:
			oldPunch_x = 0.0
			oldPunch_y = 0.0

	except Exception as e:
		logutil.debug(f"RCS error: {e}")
