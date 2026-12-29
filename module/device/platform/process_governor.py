"""Per-process Windows commit limit for the BlueStacks instance used by Alas.

To opt in, create config/process_governor.yaml with an absolute executable path.
For example, set `Executable: 'C:/Tools/procgov.exe'`.
"""
import os
import subprocess
from contextlib import closing
from pathlib import Path
from typing import Optional

import pywintypes
import win32api
import win32con
import win32event
import win32job
import winerror
import yaml

from module.logger import logger

ENABLED = True
MEMORY_LIMIT_GB = 24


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
                current = get_memory_limit(handle, job_name)
                if current == expected:
                    logger.info(f'Process Governor verified existing {MEMORY_LIMIT_GB} GiB limit for {job_name}')
                    return

                apply_memory_limit(pid, job_name, executable)
                actual = get_memory_limit(handle, job_name)
                if actual != expected:
                    raise RuntimeError(f'{job_name} expected {expected} bytes, got {actual}')
                logger.info(f'Process Governor applied and verified {MEMORY_LIMIT_GB} GiB limit for {job_name}')
        finally:
            win32event.ReleaseMutex(mutex)
