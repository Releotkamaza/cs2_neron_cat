# -*- coding: utf-8 -*-
"""Windows Job Object: гарантированное убийство дочерних процессов.

Зачем: чит — дерево процессов (Manager + GUI + ~10 воркеров). Штатный
`_shutdown` гасит их terminate(), но если главный процесс умер жёстко
(os._exit из watchdog, TerminateProcess, падение нативного кода), atexit
не выполняется, и воркеры остаются сиротами в диспетчере задач (висят
pythonw без окон, жрут память; автопринятие продолжает работать после
выхода чита).

Решение: JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE. Главный процесс вступает в
job; все spawn-дети наследуют членство. Как только закрывается последний
хэндл job (в т.ч. ядром при смерти главного процесса), Windows убивает
ВСЕХ процессов в job. Ничего вызывать не нужно — это страховка на уровне
ядра.

Хэндл держим глобально: если его закрыть, дети умрут немедленно.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes

JobObjectExtendedLimitInformation = 9
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


_job_handle = None
_last_error = None


def install_kill_on_close_job():
    """Поместить текущий процесс в job с kill-on-close.

    True — job создан и процесс в нём (дети будут умирать автоматически).
    False — не удалось (уже в несовместимом job / старая ОС); вызывающий
    продолжает работать со штатным _shutdown, ничего не ломается.
    """
    global _job_handle, _last_error
    if _job_handle:
        return True
    k32 = None
    job = None
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateJobObjectW.restype = wintypes.HANDLE
        k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k32.SetInformationJobObject.restype = wintypes.BOOL
        k32.SetInformationJobObject.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k32.AssignProcessToJobObject.restype = wintypes.BOOL
        k32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.CloseHandle.argtypes = [wintypes.HANDLE]

        job = k32.CreateJobObjectW(None, None)
        if not job:
            _last_error = "CreateJobObjectW err=%d" % ctypes.get_last_error()
            return False
        info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not k32.SetInformationJobObject(
                job, JobObjectExtendedLimitInformation,
                ctypes.byref(info), ctypes.sizeof(info)):
            _last_error = "SetInformationJobObject err=%d" % ctypes.get_last_error()
            k32.CloseHandle(job)
            return False
        if not k32.AssignProcessToJobObject(job, k32.GetCurrentProcess()):
            # Процесс уже в другом job, который запрещает вложенность.
            _last_error = "AssignProcessToJobObject err=%d" % ctypes.get_last_error()
            k32.CloseHandle(job)
            return False
        _job_handle = job
        return True
    except Exception as e:                     # noqa: BLE001 - не валим запуск
        if job and k32 is not None:
            try:
                k32.CloseHandle(job)
            except Exception:
                pass
        _last_error = repr(e)
        return False


def last_error():
    return _last_error
