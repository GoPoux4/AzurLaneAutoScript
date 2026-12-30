import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import psutil

from alas import AzurLaneAutoScript
from module.config.config import TaskEnd
from module.device.connection import AdbDeviceWithStatus, Connection
from module.device.platform.platform_windows import PlatformWindows
from module.device.platform.emulator_windows import EmulatorInstance
from module.exception import GameNotRunningError, RequestHumanTakeover, ScriptError
from module.map.map_grids import SelectedGrids


class EmulatorRecoveryTest(unittest.TestCase):
    def setUp(self):
        self.log_patch = patch('alas.logger')
        self.log_patch.start()
        self.addCleanup(self.log_patch.stop)
        self.notify_patch = patch('alas.handle_notify')
        self.notify = self.notify_patch.start()
        self.addCleanup(self.notify_patch.stop)
        self.wait_patch = patch('alas.wait_for_recovery', return_value=True)
        self.wait = self.wait_patch.start()
        self.addCleanup(self.wait_patch.stop)
        self.runner = AzurLaneAutoScript()
        self.runner.config = SimpleNamespace(
            Error_HandleError=True, Error_OnePushConfig='', task_call=Mock())
        self.device = Mock()
        self.device.emulator_start.return_value = True
        self.device.emulator_is_running.return_value = True
        self.device.emulator_instance.serial = '127.0.0.1:5555'
        self.runner.device = self.device
        self.runner.start = Mock()
        self.runner.save_error_log = Mock()
        self.runner.work = Mock()

    def test_disconnected_screenshot_restarts_logs_in_and_retries_task(self):
        self.device.screenshot.side_effect = [RequestHumanTakeover(), None]
        self.assertTrue(self.runner.run('work'))
        self.device.emulator_start.assert_called_once_with(max_attempts=1)
        self.device.adb_reconnect.assert_called_once_with()
        self.device.release_resource.assert_called_once_with()
        self.runner.start.assert_called_once_with()
        self.runner.work.assert_called_once_with()
        self.notify.assert_not_called()

    def test_repeated_failure_stops_after_one_restart(self):
        self.device.screenshot.side_effect = RequestHumanTakeover()
        with self.assertRaises(SystemExit):
            self.runner.run('work')
        self.device.emulator_start.assert_called_once_with(max_attempts=1)
        self.assertEqual(self.device.screenshot.call_count, 2)
        self.notify.assert_called_once()

    def test_unexpected_task_exception_retries_once(self):
        self.runner.work.side_effect = [RuntimeError('lost connection'), None]
        self.assertTrue(self.runner.run('work'))
        self.assertEqual(self.runner.work.call_count, 2)
        self.device.emulator_start.assert_called_once_with(max_attempts=1)

    def test_restart_failure_does_not_retry_task(self):
        self.device.screenshot.side_effect = RequestHumanTakeover()
        self.device.emulator_start.return_value = False
        self.device.adb_reconnect.side_effect = RequestHumanTakeover()
        with self.assertRaises(SystemExit):
            self.runner.run('work')
        self.assertEqual(self.device.emulator_start.call_count, 3)
        self.runner.start.assert_not_called()
        self.assertEqual(self.device.screenshot.call_count, 1)
        self.assertEqual(self.wait.call_count, 2)
        self.device.adb_reconnect.assert_not_called()

    def test_startup_timeout_relaunches_on_next_attempt(self):
        self.device.emulator_start.side_effect = [False, True]
        self.device.serial = 'emulator-5554'
        self.device.screenshot.side_effect = [RequestHumanTakeover(), None]
        self.assertTrue(self.runner.run('work'))
        self.assertEqual(self.device.emulator_start.call_count, 2)
        self.device.adb_start_server.assert_not_called()
        self.wait.assert_called_once_with(None)
        self.assertEqual(self.device.serial, '127.0.0.1:5555')

    def test_player_exiting_after_startup_is_relaunched(self):
        self.runner.start.side_effect = [RequestHumanTakeover(), None]
        self.device.emulator_is_running.return_value = False
        self.assertTrue(self.runner._recover_emulator())
        self.assertEqual(self.device.emulator_start.call_count, 2)
        self.wait.assert_called_once_with(None)

    def test_startup_exception_is_retried(self):
        self.device.emulator_start.side_effect = [RuntimeError('process still exiting'), True]
        self.assertTrue(self.runner._recover_emulator())
        self.assertEqual(self.device.emulator_start.call_count, 2)

    def test_stop_during_retry_delay_cancels_reconnection(self):
        self.device.emulator_start.return_value = False
        self.device.screenshot.side_effect = RequestHumanTakeover()
        self.wait.return_value = False
        with self.assertRaises(SystemExit):
            self.runner.run('work')
        self.device.adb_start_server.assert_not_called()

    def test_login_failure_does_not_restart_again(self):
        self.device.screenshot.side_effect = RequestHumanTakeover()
        self.runner.start.side_effect = RequestHumanTakeover()
        with self.assertRaises(SystemExit):
            self.runner.run('work')
        self.device.emulator_start.assert_called_once_with(max_attempts=1)

    def test_third_login_attempt_can_succeed(self):
        self.runner.start.side_effect = [RequestHumanTakeover(), RequestHumanTakeover(), None]
        self.device.screenshot.side_effect = [RequestHumanTakeover(), None]
        self.assertTrue(self.runner.run('work'))
        self.assertEqual(self.runner.start.call_count, 3)
        self.assertEqual(self.wait.call_count, 2)
        self.device.emulator_start.assert_called_once_with(max_attempts=1)

    def test_disabled_error_handling_does_not_restart(self):
        self.runner.config.Error_HandleError = False
        self.device.screenshot.side_effect = RequestHumanTakeover()
        with self.assertRaises(SystemExit):
            self.runner.run('work')
        self.device.emulator_start.assert_not_called()

    def test_stop_request_does_not_restart(self):
        self.runner.stop_event = threading.Event()
        self.runner.stop_event.set()
        self.device.screenshot.side_effect = RequestHumanTakeover()
        with self.assertRaises(SystemExit):
            self.runner.run('work')
        self.device.emulator_start.assert_not_called()

    def test_missing_emulator_does_not_restart(self):
        self.device.emulator_instance = None
        self.device.screenshot.side_effect = RequestHumanTakeover()
        with self.assertRaises(SystemExit):
            self.runner.run('work')
        self.device.emulator_start.assert_not_called()

    def test_game_restart_does_not_replenish_recovery_budget(self):
        self.runner._emulator_recovery_used = True
        self.runner.restart = Mock(side_effect=TaskEnd())
        self.assertTrue(self.runner.run('restart'))
        self.device.screenshot.side_effect = RequestHumanTakeover()
        with self.assertRaises(SystemExit):
            self.runner.run('work')
        self.device.emulator_start.assert_not_called()

    def test_successful_task_allows_recovery_of_a_later_crash(self):
        self.device.screenshot.side_effect = [RequestHumanTakeover(), None,
                                              RequestHumanTakeover(), None]
        self.runner.work.side_effect = [TaskEnd(), None]
        self.assertTrue(self.runner.run('work'))
        self.assertTrue(self.runner.run('work'))
        self.assertEqual(self.device.emulator_start.call_count, 2)

    def test_game_only_crash_keeps_existing_app_restart(self):
        self.runner.work.side_effect = GameNotRunningError()
        self.assertFalse(self.runner.run('work'))
        self.runner.config.task_call.assert_called_once_with('Restart')
        self.device.emulator_start.assert_not_called()

    def test_script_error_keeps_existing_stop_behavior(self):
        self.runner.work.side_effect = ScriptError()
        with self.assertRaises(SystemExit):
            self.runner.run('work')
        self.device.emulator_start.assert_not_called()

    def test_memory_error_is_left_for_parent_supervisor(self):
        self.runner.work.side_effect = MemoryError()
        with self.assertRaises(MemoryError):
            self.runner.run('work')
        self.device.emulator_start.assert_not_called()
        self.runner.save_error_log.assert_not_called()

    def test_windows_start_timeout_does_not_launch_three_times(self):
        platform = Mock()
        platform._emulator_function_wrapper.return_value = True
        platform.emulator_start_watch.return_value = False
        self.assertFalse(PlatformWindows.emulator_start(platform, max_attempts=1))
        self.assertEqual(platform._emulator_function_wrapper.call_count, 2)
        platform.emulator_start_watch.assert_called_once_with()


class ConnectionCacheTest(unittest.TestCase):
    def setUp(self):
        # Exercise the real cached properties without connecting to a running emulator.
        self.device = object.__new__(Connection)
        self.device.serial = '127.0.0.1:5555'
        self.device.config = SimpleNamespace(
            DEVICE_OVER_HTTP=False, Emulator_AdbRestart=False, Emulator_Serial=self.device.serial)
        self.device.adb_client = Mock()
        self.device.adb_client.disconnect.return_value = ''
        connect = patch('module.device.connection_attr.u2.connect_usb',
                        side_effect=lambda serial: Mock(serial=serial))
        self.connect_usb = connect.start()
        self.addCleanup(connect.stop)

    def test_release_drops_both_devices_without_reconnecting(self):
        adb, u2 = self.device.adb, self.device.u2
        self.device.release_resource()
        self.device.release_resource()
        self.assertNotIn('adb', vars(self.device))
        self.assertNotIn('u2', vars(self.device))
        self.connect_usb.assert_called_once_with(self.device.serial)
        self.assertIsNot(self.device.adb, adb)
        self.assertIsNot(self.device.u2, u2)

    def test_reconnect_rebinds_both_devices_to_detected_serial(self):
        device = self.device
        device.serial = 'emulator-5554'
        self.assertEqual(device.adb.serial, 'emulator-5554')
        self.assertEqual(device.u2.serial, 'emulator-5554')
        online = AdbDeviceWithStatus(device.adb_client, '127.0.0.1:5555', 'device')
        device.list_device = Mock(return_value=SelectedGrids([online]))
        device.adb_connect = Mock()
        device.adb_reconnect()
        self.assertEqual(device.serial, online.serial)
        self.assertEqual(device.adb.serial, online.serial)
        self.assertEqual(device.u2.serial, online.serial)

    @patch('module.device.connection_attr.AdbClient')
    def test_adb_restart_rebuilds_devices_even_with_same_serial(self, client):
        device = self.device
        old_adb, old_u2 = device.adb, device.u2
        device.adb_restart()
        self.assertIs(device.adb_client, client.return_value)
        self.assertIsNot(device.adb, old_adb)
        new_u2 = device.u2
        self.assertIsNot(new_u2, old_u2)
        self.assertIs(device.u2, new_u2)
        self.assertEqual(self.connect_usb.call_count, 2)

    @patch('alas.wait_for_recovery', return_value=True)
    def test_login_retry_discards_failed_session_without_restarting_player(self, wait):
        device = self.device
        device.emulator_instance = SimpleNamespace(serial=device.serial)
        device.emulator_start = Mock(return_value=True)
        device.emulator_is_running = Mock(return_value=True)
        device.adb_start_server = Mock()
        device.adb_reconnect = Mock()
        device.stuck_record_clear = Mock()
        device.click_record_clear = Mock()
        device.serial = 'emulator-5554'
        old_u2 = device.u2
        sessions = []

        def login():
            sessions.append(device.u2)
            if len(sessions) == 1:
                raise RequestHumanTakeover()

        runner = AzurLaneAutoScript()
        runner.config = SimpleNamespace(Error_HandleError=True)
        runner.device = device
        runner.start = login
        self.assertTrue(runner._recover_emulator())
        self.assertIsNot(sessions[0], old_u2)
        self.assertIsNot(sessions[1], sessions[0])
        self.assertEqual([s.serial for s in sessions], ['127.0.0.1:5555'] * 2)
        wait.assert_called_once_with(None)
        device.emulator_start.assert_called_once_with(max_attempts=1)


class BlueStacksProcessTest(unittest.TestCase):
    def setUp(self):
        self.instance = EmulatorInstance(
            '127.0.0.1:5555', 'Pie64', 'C:/Program Files/BlueStacks_nxt_cn/HD-Player.exe')
        self.platform = object.__new__(PlatformWindows)
        self.platform.emulator_instance = self.instance

    def process(self, name='Pie64', path=None):
        proc = Mock()
        proc.info = {'name': 'HD-Player.exe'}
        proc.exe.return_value = path or self.instance.path
        proc.cmdline.return_value = [proc.exe.return_value, '--instance', name]
        return proc

    def test_only_exact_installation_and_instance_are_stopped(self):
        target = self.process()
        other_instance = self.process(name='Pie64_1')
        other_install = self.process(path='D:/Other/HD-Player.exe')
        with patch('psutil.process_iter', return_value=[target, other_instance, other_install]), \
                patch('psutil.wait_procs', return_value=([target], [])) as wait:
            self.platform._emulator_stop(self.instance)
        target.kill.assert_called_once_with()
        other_instance.kill.assert_not_called()
        other_install.kill.assert_not_called()
        wait.assert_called_once_with([target], timeout=10)

    def test_wait_for_old_player_precedes_launch(self):
        target = self.process()
        events = []
        target.kill.side_effect = lambda: events.append('kill')
        def wait(*args, **kwargs):
            events.append('exit')
            return [target], []
        with patch('psutil.process_iter', return_value=[target]), \
                patch('psutil.wait_procs', side_effect=wait), \
                patch.object(self.platform, 'execute', side_effect=lambda cmd: events.append('launch')), \
                patch.object(self.platform, 'emulator_start_watch', return_value=True):
            self.assertTrue(self.platform.emulator_start(max_attempts=1))
        self.assertEqual(events, ['kill', 'exit', 'launch'])

    def test_old_player_not_exiting_prevents_launch(self):
        target = self.process()
        with patch('psutil.process_iter', return_value=[target]), \
                patch('psutil.wait_procs', return_value=([], [target])), \
                patch.object(self.platform, 'execute') as execute:
            self.assertFalse(self.platform.emulator_start(max_attempts=1))
        execute.assert_not_called()

    def test_process_disappearing_during_inspection_is_ignored(self):
        target = self.process()
        target.exe.side_effect = psutil.NoSuchProcess(123)
        with patch('psutil.process_iter', return_value=[target]):
            self.assertFalse(self.platform.emulator_is_running())

    def test_access_denied_prevents_launch(self):
        target = self.process()
        target.kill.side_effect = psutil.AccessDenied(123)
        with patch('psutil.process_iter', return_value=[target]), \
                patch.object(self.platform, 'execute') as execute:
            self.assertFalse(self.platform.emulator_start(max_attempts=1))
        execute.assert_not_called()


if __name__ == '__main__':
    unittest.main()
