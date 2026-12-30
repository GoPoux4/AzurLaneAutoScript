import subprocess
import sys
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, mock_open, patch

if sys.platform == 'win32':
    import psutil
    import pywintypes

    from module.device.connection import Connection
    from module.device.device import Device
    from module.device.platform import platform_windows, process_governor as gov
    from module.device.platform.emulator_windows import Emulator, EmulatorInstance


class WindowsTest(unittest.TestCase):
    def mock(self, owner, attr, **kwargs):
        context = patch.object(owner, attr, **kwargs)
        self.addCleanup(context.stop)
        return context.start()


@unittest.skipUnless(sys.platform == 'win32', 'Windows job objects')
class ProcessGovernorTest(WindowsTest):
    def setUp(self):
        self.process = Mock(pid=1234)
        self.process.create_time.return_value = 1234567890.5
        self.process.is_running.return_value = True
        self.job_name = 'Alas-BlueStacks-1234-1234567890'
        self.limit = 32 * 1024 ** 3
        self.hard_ws = (204800, 16 * 1024 ** 3, 0x6)
        self.default_ws = (204800, 1413120, 0xa)
        self.executable = 'C:/Program Files/Process Governor/procgov.exe'
        self.config = self.mock(gov, 'open', create=True, new=mock_open(
            read_data=f"Executable: '{self.executable}'\n"))
        self.log = self.mock(gov, 'logger')
        self.open_process = self.mock(gov.win32api, 'OpenProcess')
        self.handle = self.open_process.return_value
        self.read_ws = self.mock(gov, 'get_working_set', return_value=self.hard_ws)
        self.set_ws = self.mock(gov, '_set_working_set', return_value=True)
        self.open_job = self.mock(gov.win32job, 'OpenJobObject')
        self.member = self.mock(gov.win32job, 'IsProcessInJob', return_value=True)
        self.query = self.mock(gov.win32job, 'QueryInformationJobObject')
        self.query.return_value = self.limits(self.limit)
        self.isfile = self.mock(gov.os.path, 'isfile', return_value=True)
        self.run = self.mock(gov.subprocess, 'run')

    @staticmethod
    def limits(value, enabled=True):
        flags = gov.win32job.JOB_OBJECT_LIMIT_PROCESS_MEMORY if enabled else 0
        return {'BasicLimitInformation': {'LimitFlags': flags}, 'ProcessMemoryLimit': value}

    def test_missing_job_is_created_and_verified_without_pipes(self):
        self.open_job.side_effect = [pywintypes.error(2, 'OpenJobObject', 'missing'), self.open_job.return_value]
        gov.ensure_memory_limit(self.process)
        self.run.assert_called_once_with(
            [self.executable, '--job-name', self.job_name, '--maxmem', '32G', '--nowait', '--nogui', '--pid', '1234'],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW, timeout=5, check=True,
        )
        self.member.assert_called_once_with(self.handle, self.open_job.return_value)
        self.query.assert_called_once()
        self.open_job.return_value.close.assert_called_once()
        self.handle.close.assert_called_once()
        self.read_ws.assert_called_once_with(self.handle)

    def test_missing_local_config_leaves_player_alone(self):
        self.config.side_effect = FileNotFoundError()
        gov.ensure_memory_limit(self.process)
        self.open_job.assert_not_called()
        self.run.assert_not_called()
        self.read_ws.assert_not_called()
        self.set_ws.assert_not_called()

    def test_relative_executable_is_rejected(self):
        with patch.object(gov, 'open', mock_open(read_data='Executable: procgov.exe')):
            with self.assertRaises(ValueError):
                gov.ensure_memory_limit(self.process)
        self.run.assert_not_called()

    def test_reconnection_rechecks_the_job_without_reapplying(self):
        gov.ensure_memory_limit(self.process)
        gov.ensure_memory_limit(self.process)
        self.assertEqual(self.query.call_count, 2)
        self.assertEqual(self.read_ws.call_count, 2)
        self.run.assert_not_called()
        self.set_ws.assert_not_called()

    def test_upgrade_old_job_and_preserve_working_set_minimum(self):
        quota = MagicMock()
        quota.__int__.return_value = 577
        self.open_process.side_effect = [self.handle, quota]
        self.query.side_effect = [self.limits(24 * 1024 ** 3), self.limits(self.limit)]
        self.read_ws.side_effect = [self.default_ws, self.hard_ws]
        gov.ensure_memory_limit(self.process)
        self.run.assert_called_once()
        self.open_process.assert_called_with(gov.win32con.PROCESS_SET_QUOTA, False, self.process.pid)
        self.set_ws.assert_called_once_with(577, 204800, 16 * 1024 ** 3, 0x4)
        quota.close.assert_called_once()
        self.assertEqual(self.read_ws.call_count, 2)

    def test_repair_soft_or_wrong_working_set_without_touching_the_job(self):
        for old in [(204800, 16 * 1024 ** 3, 0xa), (204800, 8 * 1024 ** 3, 0x6)]:
            self.read_ws.side_effect = [old, self.hard_ws]
            gov.ensure_memory_limit(self.process)
        self.assertEqual(self.set_ws.call_count, 2)
        self.run.assert_not_called()

    def test_set_success_without_verified_hard_maximum_is_rejected(self):
        for actual in [(204800, 16 * 1024 ** 3, 0xa), (204800, 8 * 1024 ** 3, 0x6)]:
            self.read_ws.side_effect = [self.default_ws, actual]
            with self.assertRaisesRegex(RuntimeError, 'hard working set'):
                gov.ensure_memory_limit(self.process)
        self.assertEqual(self.set_ws.call_count, 2)

    def test_quota_denied_after_commit_limit_is_installed(self):
        self.query.side_effect = [self.limits(0), self.limits(self.limit)]
        self.read_ws.return_value = self.default_ws
        self.open_process.side_effect = [self.handle, pywintypes.error(5, 'OpenProcess', 'access denied')]
        with self.assertRaises(pywintypes.error):
            gov.ensure_memory_limit(self.process)
        self.run.assert_called_once()
        self.assertEqual(self.query.call_count, 2)
        self.set_ws.assert_not_called()
        self.handle.close.assert_called_once()

    def test_working_set_failure_is_reported_and_retried_on_reconnect(self):
        self.read_ws.side_effect = [self.default_ws, self.default_ws, self.hard_ws]
        self.set_ws.side_effect = [False, True]
        with patch.object(gov.ctypes, 'get_last_error', return_value=5):
            with self.assertRaises(OSError) as error:
                gov.ensure_memory_limit(self.process)
        self.assertEqual(error.exception.winerror, 5)
        gov.ensure_memory_limit(self.process)
        self.assertEqual(self.set_ws.call_count, 2)
        self.run.assert_not_called()

    def test_player_replaced_before_quota_change_is_not_modified(self):
        self.read_ws.return_value = self.default_ws
        self.process.is_running.side_effect = [True, False]
        with self.assertRaises(ProcessLookupError):
            gov.ensure_memory_limit(self.process)
        self.set_ws.assert_not_called()
        self.run.assert_not_called()

    def test_reused_pid_uses_a_new_job_name(self):
        gov.ensure_memory_limit(self.process)
        self.process.create_time.return_value += 100
        gov.ensure_memory_limit(self.process)
        self.assertNotEqual(self.open_job.call_args_list[0], self.open_job.call_args_list[1])

    def test_changed_or_disabled_limit_is_corrected_and_read_back(self):
        for old in [self.limits(self.limit // 2), self.limits(self.limit, enabled=False)]:
            self.query.side_effect = [old, self.limits(self.limit)]
            gov.ensure_memory_limit(self.process)
        self.assertEqual(self.run.call_count, 2)
        self.assertEqual(self.query.call_count, 4)

    def test_successful_exit_code_is_not_proof_of_a_limit(self):
        self.query.return_value = self.limits(0)
        with self.assertRaises(RuntimeError):
            gov.ensure_memory_limit(self.process)
        self.run.assert_called_once()
        self.log.info.assert_not_called()
        self.read_ws.assert_not_called()

    def test_inaccessible_job_is_not_treated_as_absent(self):
        self.open_job.side_effect = pywintypes.error(5, 'OpenJobObject', 'access denied')
        with self.assertRaises(pywintypes.error):
            gov.ensure_memory_limit(self.process)
        self.run.assert_not_called()

    def test_foreign_job_is_never_modified(self):
        self.member.return_value = False
        with self.assertRaises(RuntimeError):
            gov.ensure_memory_limit(self.process)
        self.run.assert_not_called()
        self.open_job.return_value.close.assert_called_once()
        self.set_ws.assert_not_called()

    def test_exited_player_is_skipped(self):
        self.process.is_running.return_value = False
        with self.assertRaises(ProcessLookupError):
            gov.ensure_memory_limit(self.process)
        self.run.assert_not_called()

    def test_concurrent_check_does_not_block_reconnection(self):
        self.mock(gov.win32event, 'WaitForSingleObject', return_value=gov.win32event.WAIT_TIMEOUT)
        gov.ensure_memory_limit(self.process)
        self.open_job.assert_not_called()
        self.run.assert_not_called()

    def test_missing_governor_does_not_spawn_a_process(self):
        self.isfile.return_value = False
        self.query.return_value = self.limits(0)
        with self.assertRaises(FileNotFoundError):
            gov.ensure_memory_limit(self.process)
        self.run.assert_not_called()


@unittest.skipUnless(sys.platform == 'win32', 'BlueStacks for Windows')
class BlueStacksLimitTest(WindowsTest):
    def setUp(self):
        self.instance = EmulatorInstance(
            '127.0.0.1:5555', 'Pie64', 'C:/Program Files/BlueStacks_nxt_cn/HD-Player.exe')
        self.device = object.__new__(Device)
        self.device.serial = self.instance.serial
        self.device.config = SimpleNamespace(
            EmulatorInfo_Emulator=Emulator.BlueStacks5, EmulatorInfo_name=self.instance.name,
            EmulatorInfo_path=self.instance.path, is_template_config=True, is_actual_task=False)
        self.log = self.mock(platform_windows, 'logger')
        self.instances = self.mock(Emulator, 'iter_instances', return_value=[self.instance])
        self.player = self.player_process()
        self.processes = self.mock(psutil, 'process_iter', return_value=[self.player])
        self.ensure = self.mock(gov, 'ensure_memory_limit')

    def player_process(self, name='Pie64', path=None):
        player = Mock(info={'name': 'HD-Player.exe'})
        player.exe.return_value = path or self.instance.path
        player.cmdline.return_value = [player.exe.return_value, '--instance', name]
        return player

    def test_device_init_selects_only_the_connected_player(self):
        self.processes.return_value += [self.player_process('Pie64_1'), self.player_process(path='D:/HD-Player.exe')]
        self.mock(Connection, '__init__', return_value=None)
        self.mock(self.device, 'screenshot_interval_set')
        self.mock(self.device, 'method_check')
        self.device.__init__(self.device.config)
        self.ensure.assert_called_once_with(self.player)

    def test_auto_detection_finishes_before_limit_check(self):
        self.device.config.EmulatorInfo_Emulator = 'auto'
        self.device.config.EmulatorInfo_name = ''
        self.device.config.EmulatorInfo_path = ''
        self.device.config.multi_set = nullcontext
        self.mock(Connection, '__init__', return_value=None)
        self.mock(self.device, 'find_emulator_instance', return_value=self.instance)
        self.mock(self.device, 'screenshot_interval_set')
        self.mock(self.device, 'method_check')
        self.device.__init__(self.device.config)
        self.ensure.assert_called_once_with(self.player)

    def test_successful_restart_checks_only_after_start_watch(self):
        self.mock(self.device, '_emulator_function_wrapper', return_value=True)
        self.mock(self.device, 'emulator_start_watch', side_effect=[False, True])
        self.assertFalse(self.device.emulator_start(max_attempts=1))
        self.ensure.assert_not_called()
        self.ensure.side_effect = subprocess.TimeoutExpired('procgov', 5)
        self.assertTrue(self.device.emulator_start(max_attempts=1))
        self.ensure.assert_called_once_with(self.player)
        self.log.warning.assert_called_once()

    def test_reconnect_handles_serial_alias_and_player_replacement(self):
        self.device.serial = 'emulator-5554'
        self.mock(Connection, 'adb_reconnect', return_value=None)
        self.device.adb_reconnect()
        new_player = self.player_process()
        self.processes.return_value = [new_player]
        self.device.adb_reconnect()
        self.assertEqual([args[0][0] for args in self.ensure.call_args_list], [self.player, new_player])

    def test_failed_adb_reconnect_is_not_swallowed(self):
        self.mock(Connection, 'adb_reconnect', side_effect=[False, ConnectionError('offline')])
        self.assertIs(self.device.adb_reconnect(), False)
        with self.assertRaises(ConnectionError):
            self.device.adb_reconnect()
        self.ensure.assert_not_called()

    def test_governor_errors_do_not_fail_reconnection(self):
        self.mock(Connection, 'adb_reconnect', return_value=True)
        self.ensure.side_effect = [FileNotFoundError(), subprocess.CalledProcessError(1, 'procgov'),
                                   RuntimeError('wrong limit'), PermissionError()]
        for _ in range(4):
            self.assertTrue(self.device.adb_reconnect())
        self.assertEqual(self.log.warning.call_count, 4)
        self.player.kill.assert_not_called()

    def test_memory_error_still_reaches_supervisor(self):
        self.ensure.side_effect = MemoryError
        with self.assertRaises(MemoryError):
            self.device._ensure_bluestacks_memory_limit()

    def test_mismatched_serial_or_unconfirmed_process_is_skipped(self):
        self.device.serial = '127.0.0.1:5557'
        self.device._ensure_bluestacks_memory_limit()
        self.processes.assert_not_called()
        self.device.serial = self.instance.serial
        self.processes.return_value = []
        self.device._ensure_bluestacks_memory_limit()
        self.processes.return_value = [self.player, self.player_process()]
        self.device._ensure_bluestacks_memory_limit()
        self.player.cmdline.side_effect = psutil.AccessDenied(1234)
        self.device._ensure_bluestacks_memory_limit()
        self.ensure.assert_not_called()
        self.assertEqual(self.log.warning.call_count, 4)

    def test_disabled_http_and_other_emulators_do_not_inspect_processes(self):
        with patch.object(gov, 'ENABLED', False):
            self.device._ensure_bluestacks_memory_limit()
        self.device.config.EmulatorInfo_Emulator = Emulator.MuMuPlayer12
        self.device._ensure_bluestacks_memory_limit()
        self.device.config.EmulatorInfo_Emulator = Emulator.BlueStacks5
        self.device.is_over_http = True
        self.device._ensure_bluestacks_memory_limit()
        self.instances.assert_not_called()
        self.processes.assert_not_called()
        self.ensure.assert_not_called()


if __name__ == '__main__':
    unittest.main()
