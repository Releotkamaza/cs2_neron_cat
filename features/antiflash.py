from functions import memfuncs
from functions import logutil
from functions.process_watcher import ProcessConnector
import time

from functions import buildcheck
from features import game_state

# Максимальная яркость вспышки: 255 = как обычно, 0 = вспышка не видна.
# Игровые константы, не оффсеты.
FLASH_ALPHA_NORMAL = 255.0
FLASH_ALPHA_BLOCKED = 0.0

# Период основного цикла: 5 мс = 200 Гц. Игра каждый тик (64 Гц) пытается
# вернуть 255, поэтому держать 0 нужно чаще тика.
LOOP_SLEEP = 0.005
# Пауза, когда антифлеш выключен и яркость уже нормализована: нет смысла
# 200 раз в секунду читать павн ради "ничего не делать"
IDLE_SLEEP = 0.05
# Период локального кэша тоггла: Options - Manager-прокси, .get() в цикле на 200 Гц давал ~200
# IPC/с (нарушение конвенции "Manager-IPC в мс-циклах запрещён", триггер-прецедент).
OPTS_REFRESH = 0.1


def AntiFlashThreadFunction(Options, Offsets):
    connector = ProcessConnector("cs2.exe", modules=["client.dll"])
    # Помним предыдущее состояние, чтобы один раз вернуть яркость при выключении
    last_enabled = None

    # Оффсеты статичны после старта (SimpleNamespace из main) - hoist
    off = Offsets.offset

    enable_local = bool(Options.get("EnableAntiFlashbang", False))
    opts_ts = time.time()

    while True:
        try:
            now = time.time()
            if now - opts_ts >= OPTS_REFRESH:
                enable_local = bool(Options.get("EnableAntiFlashbang", False))
                opts_ts = now

            process = connector.ensure_process()
            client = connector.ensure_module("client.dll")
            # Проверка сборки: оффсеты меняются от версии к версии. Если дамп не от этой сборки игры - писать
            # в память НЕЛЬЗЯ (удар в чужие поля -> порча игровых структур -> краш клиента).
            if not buildcheck.guard(connector, "antiflash", Offsets.offset):
                time.sleep(1.0)
                continue

            # Заставка завершения матча (game_state.in_rest): игру нельзя держать с выключенной вспышкой на
            # финализации - возвращаем норму (255) и молчим, пока не начнётся новый матч/раунд.
            try:
                _rest = game_state.in_rest(game_state.refresh(
                    process, client, off, max_age=0.25))
            except Exception:
                _rest = False
            block_flash = enable_local and not _rest

            # Быстрый путь: выключено и нормализовано - спим дольше без чтений памяти
            if not block_flash and last_enabled is False:
                time.sleep(IDLE_SLEEP)
                continue

            local_pawn = memfuncs.ProcMemHandler.ReadPointer(
                process, client + off.dwLocalPlayerPawn
            )
            if not local_pawn:
                last_enabled = None
                time.sleep(0.01)
                continue

            addr = local_pawn + off.m_flFlashMaxAlpha

            # Перепроверка павна ПЕРЕД записью: между чтением и записью павн может освободиться
            # (смерть/загрузка карты/конец матча), запись тогда попадает в переиспользованную память.
            def _pawn_alive():
                try:
                    if memfuncs.ProcMemHandler.ReadPointer(
                            process, client + off.dwLocalPlayerPawn) != local_pawn:
                        return False
                    if getattr(off, 'm_lifeState', 0):
                        _ls = int(memfuncs.ProcMemHandler.ReadBytes(
                            process, local_pawn + off.m_lifeState, 1)[0])
                        if _ls != 0:      # 0 = жив
                            return False
                    if getattr(off, 'm_iHealth', 0):
                        _hp = int(memfuncs.ProcMemHandler.ReadInt(
                            process, local_pawn + off.m_iHealth))
                        if not (0 < _hp <= 100):
                            return False
                    return True
                except Exception:
                    return False

            if block_flash:
                # Постоянно держим 0: игра каждый тик пытается вернуть 255,
                # поэтому разовая запись не работает.
                if _pawn_alive():
                    try:
                        memfuncs.ProcMemHandler.WriteFloat(process, addr, FLASH_ALPHA_BLOCKED)
                    except Exception:
                        pass
                last_enabled = True
            else:
                # После выключения один раз возвращаем нормальную яркость
                if last_enabled is not False:
                    if _pawn_alive():
                        try:
                            memfuncs.ProcMemHandler.WriteFloat(process, addr, FLASH_ALPHA_NORMAL)
                        except Exception:
                            pass
                    last_enabled = False

            time.sleep(LOOP_SLEEP)

        except Exception as exc:
            logutil.debug(f"[antiflash] loop exception: {exc}")
            connector.invalidate()
            time.sleep(0.01)