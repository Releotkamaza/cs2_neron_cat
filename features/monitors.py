# -*- coding: utf-8 -*-
"""Один процесс на три лёгких монитора: спектаторы, голосования, таймер бомбы.

Раньше это были три отдельных процесса (1 main + 12 воркеров = 13 процессов).
Каждый из них раз в 0.2-0.5 с делает всего несколько чтений памяти, но стоит
полноценного процесса Python (~30-40 МБ). Здесь те же функции крутятся тремя
потоками внутри одного процесса.

Почему потоки безопасны: функции (SpectatorThreadFunction / VoteThreadFunction /
BombTimerThread) не делят никакого состояния между собой - каждая держит свой
ProcessConnector (свой handle на cs2.exe) и пишет в свой Manager-объект
(Runtime.spectators / Runtime.votes / SharedBombState). GIL отпускается на
sleep и на вызовах ReadProcessMemory, так что сканы не мешают друг другу.

Падение одного потока не убивает остальные: каждая функция внутри своего
while True ловит исключения. Если всё же умрёт весь процесс - основной цикл
main.py перезапускает его (см. супервизор Monitor_proc).
"""
import threading
import traceback

from functions import logutil
from features import bombtimer as _bombtimer
from features import spectator as _spectator
from features import votes as _votes


def MonitorWorker(Options, Offsets, Runtime, BombState):
    """Три монитора в одном процессе. Не возвращается, пока жив процесс."""
    jobs = (
        ("spectator", _spectator.SpectatorThreadFunction,
         (Options, Offsets, Runtime)),
        ("votes", _votes.VoteThreadFunction, (Options, Offsets, Runtime)),
        ("bombtimer", _bombtimer.BombTimerThread, (BombState, Offsets)),
    )

    def _run(name, fn, args):
        while True:
            try:
                fn(*args)
                # Штатного выхода у этих функций нет (внутри вечный цикл);
                # если вернулись - считаем это падением и перезапускаем.
                logutil.debug(f"[monitors] {name} returned - restarting")
            except Exception:
                # KeyboardInterrupt/SystemExit не глотаем (это не смерть
                # воркера, а остановка процесса) - иначе поток не завершить.
                logutil.debug(f"[monitors] {name} died:\n{traceback.format_exc()}")
            threading.Event().wait(1.0)

    threads = []
    for name, fn, args in jobs:
        t = threading.Thread(target=_run, args=(name, fn, args),
                             name=f"mon-{name}", daemon=True)
        t.start()
        threads.append(t)
    logutil.debug("[monitors] spectator + votes + bombtimer: started (one process)")
    for t in threads:
        t.join()
