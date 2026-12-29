import argparse
import json
import os
import queue
import threading
from multiprocessing import Process, Value
from typing import Dict, List, Union

import inflection
from rich.console import Console, ConsoleRenderable

# Since this file does not run under the same process or subprocess of app.py
# the following code needs to be repeated
# Import fake module before import pywebio to avoid importing unnecessary module PIL
from module.webui.fake_pil_module import *

import_fake_pil_module()

from module.logger import logger, set_file_logger, set_func_logger
from module.base.recovery import RECOVERY_ATTEMPTS, RECOVERY_INTERVAL, wait_for_recovery
from module.submodule.submodule import load_mod
from module.submodule.utils import get_available_func, get_available_mod, get_available_mod_func, get_config_mod, \
    get_func_mod, list_mod_instance
from module.webui.setting import State


class ProcessManager:
    _processes: Dict[str, "ProcessManager"] = {}

    def __init__(self, config_name: str = "alas") -> None:
        self.config_name = config_name
        self._renderable_queue: queue.Queue[ConsoleRenderable] = State.manager.Queue()
        self.renderables: List[ConsoleRenderable] = []
        self.renderables_max_length = 400
        self.renderables_reduce_length = 80
        self._process: Process = None
        self.thd_log_queue_handler: threading.Thread = None
        self._lifecycle_lock = threading.RLock()
        self._stop_requested = threading.Event()
        self._exit_intent = None
        self._worker_func = None
        self._worker_event = None
        self._restart_attempts = 0
        self._recovering = False

    def start(self, func, ev: threading.Event = None) -> None:
        with self._lifecycle_lock:
            if self.alive:
                return
            if func is None:
                func = get_config_mod(self.config_name)
            self._stop_requested.set()
            self._stop_requested = threading.Event()
            self._worker_func = func
            self._worker_event = ev
            self._restart_attempts = 0
            self._spawn_process()
            self.start_log_queue_handler()

    def _spawn_process(self, recovered=False):
        # A raw shared value cannot retain a lock if the worker is killed by the OS.
        # 0: unexpected exit, 1: deliberate stop/error, 2: normal completion.
        self._exit_intent = Value('i', 0, lock=False)
        self._process = Process(
            target=ProcessManager.run_process,
            args=(self.config_name, self._worker_func, self._renderable_queue,
                  self._worker_event, self._exit_intent, recovered),
        )
        self._process.start()

    def start_log_queue_handler(self):
        self.thd_log_queue_handler = threading.Thread(
            target=self._thread_log_queue_handler,
            args=(self._stop_requested,),
            daemon=True,
        )
        self.thd_log_queue_handler.start()

    def stop(self) -> None:
        # Signal before taking the lock so an in-progress recovery can be cancelled.
        self._stop_requested.set()
        with self._lifecycle_lock:
            if self._process is not None and self._process.is_alive():
                self._process.kill()
                self._process.join(timeout=1)
            self._recovering = False
            self.renderables.append(f"[{self.config_name}] exited. Reason: Manual stop\n")
            log_thread = self.thd_log_queue_handler
        if log_thread is not None:
            log_thread.join(timeout=1)
        logger.info(f"[{self.config_name}] exited")

    def _thread_log_queue_handler(self, stop_requested) -> None:
        while not stop_requested.is_set():
            if not self.alive:
                if not self._recover_worker(stop_requested):
                    break
            try:
                log = self._renderable_queue.get(timeout=1)
            except queue.Empty:
                continue
            self.renderables.append(log)
            if len(self.renderables) > self.renderables_max_length:
                self.renderables = self.renderables[self.renderables_reduce_length :]
        logger.info("End of log queue handler loop")

    def _recover_worker(self, stop_requested):
        """Supervise hard crashes independently of the task process and browser tab."""
        with self._lifecycle_lock:
            if (stop_requested is not self._stop_requested or stop_requested.is_set()
                    or self._restart_attempts >= RECOVERY_ATTEMPTS or self._worker_func != 'alas'
                    or (self._worker_event is not None and self._worker_event.is_set())
                    or self._exit_intent is None or self._exit_intent.value != 0):
                return False
            if self._process is None or self._process.is_alive():
                return False
            # Even os._exit(0) is unexpected without the normal-completion marker.
            exitcode = self._process.exitcode
            self._restart_attempts += 1
            self._recovering = True
            try:
                with open(os.path.join('config', self.config_name + '.json'), encoding='utf-8') as f:
                    config = json.load(f)['Alas']
                if not config['Error']['HandleError']:
                    return False
                info = config['EmulatorInfo']
                # Keep parent-side recovery lightweight and scoped to the configured instance.
                if (os.name != 'nt' or info['Emulator'] != 'BlueStacks5'
                        or not info['path'] or not info['name']):
                    return False
                if self._restart_attempts > 1:
                    message = f'[{self.config_name}] Waiting {RECOVERY_INTERVAL}s before next process recovery'
                    logger.warning(message)
                    self.renderables.append(message)
                    if not wait_for_recovery(stop_requested, self._worker_event):
                        return False
                message = (f'[{self.config_name}] Task process exited unexpectedly ({exitcode}); '
                           f'restarting emulator and task ({self._restart_attempts}/{RECOVERY_ATTEMPTS})')
                logger.warning(message)
                self.renderables.append(message)
                self._process.join(timeout=1)
                if not self._stop_crashed_emulator(info, stop_requested):
                    return False
                if stop_requested.is_set() or (self._worker_event is not None and self._worker_event.is_set()):
                    return False
                self._spawn_process(recovered=True)
                return True
            except Exception as e:
                logger.exception(e)
                self.renderables.append(f'[{self.config_name}] Parent recovery failed; stopped')
                return False
            finally:
                self._recovering = False

    @staticmethod
    def _stop_crashed_emulator(info, stop_requested):
        import psutil

        expected = os.path.normcase(os.path.abspath(info['path']))
        targets = []
        for process in psutil.process_iter(['name']):
            if (process.info.get('name') or '').lower() != 'hd-player.exe':
                continue
            try:
                if os.path.normcase(os.path.abspath(process.exe())) != expected:
                    continue
                args = process.cmdline()
                if '--instance' not in args:
                    continue
                index = args.index('--instance') + 1
                if index >= len(args) or args[index] != info['name']:
                    continue
                targets.append(process)
            except psutil.NoSuchProcess:
                continue
        for process in targets:
            if stop_requested.is_set():
                return False
            try:
                process.kill()
            except psutil.NoSuchProcess:
                pass
        _, remaining = psutil.wait_procs(targets, timeout=10)
        if remaining:
            raise RuntimeError('Configured emulator did not exit; refusing to launch another worker')
        return not stop_requested.is_set()

    @property
    def alive(self) -> bool:
        if self._recovering:
            return True
        if self._process is not None:
            return self._process.is_alive()
        else:
            return False

    @property
    def state(self) -> int:
        if self.alive:
            return 1
        elif self._stop_requested.is_set():
            return 2
        elif self._worker_event is not None and self._worker_event.is_set():
            return 4
        elif self._exit_intent is not None:
            if self._exit_intent.value == 2:
                return 2
            return 3
        elif len(self.renderables) == 0:
            return 2
        else:
            console = Console(no_color=True)
            with console.capture() as capture:
                console.print(self.renderables[-1])
            s = capture.get().strip()
            if s.endswith("Reason: Manual stop"):
                return 2
            elif s.endswith("Reason: Finish"):
                return 2
            elif s.endswith("Reason: Update"):
                return 4
            else:
                return 3

    @classmethod
    def get_manager(cls, config_name: str) -> "ProcessManager":
        """
        Create a new alas if not exists.
        """
        if config_name not in cls._processes:
            cls._processes[config_name] = ProcessManager(config_name)
        return cls._processes[config_name]

    @staticmethod
    def run_process(
        config_name, func: str, q: queue.Queue, e: threading.Event = None,
        exit_intent=None, recovered=False,
    ) -> None:
        parser = argparse.ArgumentParser()
        parser.add_argument(
            "--electron", action="store_true", help="Runs by electron client."
        )
        args, _ = parser.parse_known_args()
        State.electron = args.electron

        # Setup logger
        set_file_logger(name=config_name)
        if State.electron:
            # https://github.com/LmeSzinc/AzurLaneAutoScript/issues/2051
            logger.info("Electron detected, remove log output to stdout")
            from module.logger import console_hdlr
            logger.removeHandler(console_hdlr)
        set_func_logger(func=q.put)

        from module.config.config import AzurLaneConfig

        # Remove fake PIL module, because subprocess will use it
        remove_fake_pil_module()

        AzurLaneConfig.stop_event = e
        try:
            # Run alas
            if func == "alas":
                from alas import AzurLaneAutoScript

                if e is not None:
                    AzurLaneAutoScript.stop_event = e
                runner = AzurLaneAutoScript(config_name=config_name)
                # Parent recovery already consumed the restart for this failure episode.
                runner._emulator_recovery_used = recovered
                runner.loop()
            elif func in get_available_func():
                from alas import AzurLaneAutoScript

                AzurLaneAutoScript(config_name=config_name).run(inflection.underscore(func), skip_first_screenshot=True)
            elif func in get_available_mod():
                mod = load_mod(func)

                if e is not None:
                    mod.set_stop_event(e)
                mod.loop(config_name)
            elif func in get_available_mod_func():
                getattr(load_mod(get_func_mod(func)), inflection.underscore(func))(config_name)
            else:
                logger.critical(f"No function matched: {func}")
            if exit_intent is not None:
                exit_intent.value = 2
            logger.info(f"[{config_name}] exited. Reason: Finish\n")
        except (SystemExit, KeyboardInterrupt):
            if exit_intent is not None:
                exit_intent.value = 1
            raise
        except Exception as e:
            logger.exception(e)
            raise

    @classmethod
    def running_instances(cls) -> List["ProcessManager"]:
        l = []
        for process in cls._processes.values():
            if process.alive:
                l.append(process)
        return l

    @staticmethod
    def restart_processes(
        instances: List[Union["ProcessManager", str]] = None, ev: threading.Event = None
    ):
        """
        After update and reload, or failed to perform an update,
        restart all alas that running before update
        """
        logger.hr("Restart alas")

        # Load MOD_CONFIG_DICT
        list_mod_instance()

        if instances is None:
            instances = []

        _instances = set()

        for instance in instances:
            if isinstance(instance, str):
                _instances.add(ProcessManager.get_manager(instance))
            elif isinstance(instance, ProcessManager):
                _instances.add(instance)

        try:
            with open("./config/reloadalas", mode="r") as f:
                for line in f.readlines():
                    line = line.strip()
                    _instances.add(ProcessManager.get_manager(line))
        except FileNotFoundError:
            pass

        for process in _instances:
            logger.info(f"Starting [{process.config_name}]")
            process.start(func=get_config_mod(process.config_name), ev=ev)

        try:
            os.remove("./config/reloadalas")
        except:
            pass
        logger.info("Start alas complete")
