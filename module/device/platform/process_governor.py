"""Per-process Windows commit and working set limits for the BlueStacks instance used by Alas.

To opt in, create config/process_governor.yaml with an absolute executable path.
For example, set `Executable: 'C:/Tools/procgov.exe'`.
"""
import ctypes
import os
import subprocess
from contextlib import closing
from ctypes import wintypes
from pathlib import Path
from typing import Optional, Tuple

import pywintypes
import win32api
import win32con
import win32event
import win32job
import winerror
import yaml

from module.logger import logger

ENABLED = True
MEMORY_LIMIT_GB = 32
WORKING_SET_LIMIT_GB = 16

# Use SIZE_T for both bounds so limits above 4 GiB survive the Win32 call.
QUOTA_LIMITS_HARDWS_MAX_ENABLE = 0x00000004
_kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
_get_working_set = _kernel32.GetProcessWorkingSetSizeEx
_get_working_set.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_size_t),
                             ctypes.POINTER(ctypes.c_size_t), ctypes.POINTER(wintypes.DWORD)]
_get_working_set.restype = wintypes.BOOL
_set_working_set = _kernel32.SetProcessWorkingSetSizeEx
_set_working_set.argtypes = [wintypes.HANDLE, ctypes.c_size_t, ctypes.c_size_t, wintypes.DWORD]
_set_working_set.restype = wintypes.BOOL


def get_executable() -> Optional[str]:
    """Read the machine-specific path without searching the current directory or PATH."""
    try:
        with open('config/process_governor.yaml', encoding='utf-8-sig') as stream:
            settings = yaml.safe_load(stream)
    except FileNotFoundError:
        return None
    path = settings.get('Executable') if isinstance(settings, dict) else None
    if not isinstance(path, str) or not Path(path).is_absolute():
        raise ValueError('Set Executable to an absolute path in config/process_governor.yaml')
    return path


def get_memory_limit(handle, job_name: str) -> Optional[int]:
    """Return bytes, zero for an unset limit, or None for a missing job only."""
    try:
        job = win32job.OpenJobObject(win32job.JOB_OBJECT_QUERY, False, job_name)
    except pywintypes.error as exc:
        if exc.winerror == winerror.ERROR_FILE_NOT_FOUND:
            return None
        raise

    with closing(job):
        if not win32job.IsProcessInJob(handle, job):
            raise RuntimeError(f'Target process is outside job {job_name}')
        limits = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
        if limits['BasicLimitInformation']['LimitFlags'] & win32job.JOB_OBJECT_LIMIT_PROCESS_MEMORY:
            return limits['ProcessMemoryLimit']
        return 0


def apply_memory_limit(pid: int, job_name: str, executable: str):
    if not os.path.isfile(executable):
        raise FileNotFoundError(executable)
    # The monitor can inherit stdout/stderr and keep PIPE open for the player's lifetime.
    subprocess.run(
        [executable, '--job-name', job_name, '--maxmem', f'{MEMORY_LIMIT_GB}G',
         '--nowait', '--nogui', '--pid', str(pid)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=subprocess.CREATE_NO_WINDOW, timeout=5, check=True,
    )


def get_working_set(handle) -> Tuple[int, int, int]:
    """Return the minimum and maximum in bytes, and the hard-limit flags."""
    minimum = ctypes.c_size_t()
    maximum = ctypes.c_size_t()
    flags = wintypes.DWORD()
    if not _get_working_set(int(handle), ctypes.byref(minimum), ctypes.byref(maximum), ctypes.byref(flags)):
        raise ctypes.WinError(ctypes.get_last_error())
    return minimum.value, maximum.value, flags.value


def ensure_working_set_limit(process, handle):
    """Set the hard maximum directly on the player, preserving its minimum."""
    expected = WORKING_SET_LIMIT_GB * 1024 ** 3
    minimum, maximum, flags = get_working_set(handle)
    if maximum == expected and flags & QUOTA_LIMITS_HARDWS_MAX_ENABLE:
        logger.info(f'Verified existing {WORKING_SET_LIMIT_GB} GiB hard working set limit for PID {process.pid}')
        return

    # Request quota rights only for the change. A denial must leave the commit limit in place.
    with closing(win32api.OpenProcess(win32con.PROCESS_SET_QUOTA, False, process.pid)) as quota:
        if not process.is_running():
            raise ProcessLookupError(f'BlueStacks PID {process.pid} exited or was reused')
        if not _set_working_set(int(quota), minimum, expected, QUOTA_LIMITS_HARDWS_MAX_ENABLE):
            raise ctypes.WinError(ctypes.get_last_error())

    _, maximum, flags = get_working_set(handle)
    if maximum != expected or not flags & QUOTA_LIMITS_HARDWS_MAX_ENABLE:
        raise RuntimeError(f'PID {process.pid} expected hard working set limit {expected} bytes, '
                           f'got {maximum} bytes with flags {flags:#x}')
    logger.info(f'Applied and verified {WORKING_SET_LIMIT_GB} GiB hard working set limit for PID {process.pid}')


def ensure_memory_limit(process):
    """Reuse a verified job across Alas workers, but never across player restarts."""
    executable = get_executable()
    if not executable:
        return
    pid = process.pid
    job_name = f'Alas-BlueStacks-{pid}-{int(process.create_time())}'
    expected = MEMORY_LIMIT_GB * 1024 ** 3

    # Several workers can reconnect to the same player at the same time.
    with closing(win32event.CreateMutex(None, False, job_name + '-lock')) as mutex:
        if win32event.WaitForSingleObject(mutex, 0) == win32event.WAIT_TIMEOUT:
            logger.info(f'Process Governor check already in progress for {job_name}')
            return
        try:
            with closing(win32api.OpenProcess(win32con.PROCESS_QUERY_INFORMATION, False, pid)) as handle:
                if not process.is_running():
                    raise ProcessLookupError(f'BlueStacks PID {pid} exited or was reused')
                action = 'verified existing'
                if get_memory_limit(handle, job_name) != expected:
                    apply_memory_limit(pid, job_name, executable)
                    actual = get_memory_limit(handle, job_name)
                    if actual != expected:
                        raise RuntimeError(f'{job_name} expected {expected} bytes, got {actual}')
                    action = 'applied and verified'
                logger.info(f'Process Governor {action} {MEMORY_LIMIT_GB} GiB commit limit for {job_name}')

                # Recheck independently because the player can change this after startup.
                ensure_working_set_limit(process, handle)
        finally:
            win32event.ReleaseMutex(mutex)
