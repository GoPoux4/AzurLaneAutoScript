import json
import multiprocessing
import os
import queue
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, mock_open, patch

from module.webui import process_manager as pm

# ProcessManager uses a GUI-only PIL placeholder; these tests also import the worker.
pm.remove_fake_pil_module()


CONFIG = {'Alas': {'Error': {'HandleError': True}, 'EmulatorInfo': {
    'Emulator': 'BlueStacks5', 'path': 'C:/Program Files/BlueStacks_nxt_cn/HD-Player.exe',
    'name': 'Pie64'}}}


class ProcessSupervisorTest(unittest.TestCase):
    def setUp(self):
        for target, value in [('State.manager', SimpleNamespace(Queue=queue.Queue)),
                              ('logger', Mock())]:
            context = patch('module.webui.process_manager.' + target, value)
            context.start()
            self.addCleanup(context.stop)
        self.file_patch = patch('builtins.open', mock_open(read_data=json.dumps(CONFIG)))
        self.file_patch.start()
        self.addCleanup(self.file_patch.stop)
        self.wait_patch = patch.object(pm, 'wait_for_recovery', return_value=True)
        self.wait = self.wait_patch.start()
        self.addCleanup(self.wait_patch.stop)
        self.manager = pm.ProcessManager()
        self.manager._worker_func = 'alas'
        self.manager._process = Mock(exitcode=7)
        self.manager._process.is_alive.return_value = False
        self.manager._exit_intent = SimpleNamespace(value=0)
        self.manager._stop_crashed_emulator = Mock(return_value=True)
        self.manager._spawn_process = Mock()

    def recover(self):
        return self.manager._recover_worker(self.manager._stop_requested)

    def test_unexpected_exit_cleans_emulator_before_spawning(self):
        order = Mock()
        order.attach_mock(self.manager._stop_crashed_emulator, 'cleanup')
        order.attach_mock(self.manager._spawn_process, 'spawn')
        self.assertTrue(self.recover())
        self.assertEqual([call[0] for call in order.mock_calls], ['cleanup', 'spawn'])
        self.manager._spawn_process.assert_called_once_with(recovered=True)

    def test_three_recoveries_then_stop(self):
        self.assertTrue(self.recover())
        self.assertTrue(self.recover())
        self.assertTrue(self.recover())
        self.assertFalse(self.recover())
        self.assertEqual(self.manager._spawn_process.call_count, 3)
        self.assertEqual(self.wait.call_count, 2)
        self.assertEqual(self.manager.state, 3)

    def test_stop_during_delay_cancels_next_process_recovery(self):
        self.assertTrue(self.recover())
        self.wait.return_value = False
        self.assertFalse(self.recover())
        self.manager._spawn_process.assert_called_once()

    def test_zero_exit_without_completion_marker_is_still_unexpected(self):
        self.manager._process.exitcode = 0
        self.assertTrue(self.recover())

    def test_deliberate_error_or_normal_completion_does_not_restart(self):
        for intent in (1, 2):
            self.manager._exit_intent.value = intent
            self.assertFalse(self.recover())
        self.manager._spawn_process.assert_not_called()

    def test_manual_stop_does_not_restart(self):
        self.manager.stop()
        self.assertFalse(self.recover())
        self.assertEqual(self.manager.state, 2)

    def test_update_does_not_restart(self):
        self.manager._worker_event = threading.Event()
        self.manager._worker_event.set()
        self.assertFalse(self.recover())
        self.assertEqual(self.manager.state, 4)

    def test_stop_during_cleanup_cancels_spawn(self):
        def cleanup(*args):
            self.manager._stop_requested.set()
            return True
        self.manager._stop_crashed_emulator.side_effect = cleanup
        self.assertFalse(self.recover())
        self.manager._spawn_process.assert_not_called()

    def test_cleanup_failure_does_not_launch_another_worker(self):
        self.manager._stop_crashed_emulator.side_effect = PermissionError()
        self.assertFalse(self.recover())
        self.manager._spawn_process.assert_not_called()
        self.assertFalse(self.manager._recovering)

    def test_disabled_error_handling(self):
        config = json.loads(json.dumps(CONFIG))
        config['Alas']['Error']['HandleError'] = False
        with patch('builtins.open', mock_open(read_data=json.dumps(config))):
            self.assertFalse(self.recover())
        self.manager._stop_crashed_emulator.assert_not_called()

    def test_tools_and_other_emulators_are_not_restarted(self):
        self.manager._worker_func = 'Benchmark'
        self.assertFalse(self.recover())
        self.manager._worker_func = 'alas'
        config = json.loads(json.dumps(CONFIG))
        config['Alas']['EmulatorInfo']['Emulator'] = 'auto'
        with patch('builtins.open', mock_open(read_data=json.dumps(config))):
            self.assertFalse(self.recover())
        self.manager._stop_crashed_emulator.assert_not_called()

    def test_previous_monitor_cannot_restart_a_new_session(self):
        self.assertFalse(self.manager._recover_worker(threading.Event()))
        self.manager._spawn_process.assert_not_called()

    def test_process_still_running_is_not_restarted(self):
        self.manager._process.is_alive.return_value = True
        self.assertFalse(self.recover())

    def test_actual_hard_exit_is_detected_without_browser_polling(self):
        # Real OS process termination bypasses all Python exception/finally handlers.
        process = multiprocessing.Process(target=os._exit, args=(7,))
        # Windows spawn opens its bootstrap pipe; do not mock that file operation.
        self.file_patch.stop()
        try:
            process.start()
            process.join(timeout=15)
        finally:
            self.file_patch.start()
        self.addCleanup(process.close)
        if process.is_alive():
            process.kill()
            process.join()
            self.fail('Test worker did not exit')
        self.assertEqual(process.exitcode, 7)
        self.manager._process = process
        self.manager._spawn_process.side_effect = lambda **kwargs: self.manager._stop_requested.set()
        self.manager._thread_log_queue_handler(self.manager._stop_requested)
        self.manager._spawn_process.assert_called_once_with(recovered=True)

    def test_cleanup_only_kills_matching_executable_and_instance(self):
        def process(path, instance):
            result = Mock(info={'name': 'HD-Player.exe'})
            result.exe.return_value = path
            result.cmdline.return_value = [path, '--instance', instance]
            return result
        path = CONFIG['Alas']['EmulatorInfo']['path']
        target = process(path, 'Pie64')
        other_instance = process(path, 'Pie64_1')
        other_install = process('D:/Other/HD-Player.exe', 'Pie64')
        with patch('psutil.process_iter', return_value=[target, other_instance, other_install]), \
                patch('psutil.wait_procs', return_value=([target], [])):
            self.assertTrue(pm.ProcessManager._stop_crashed_emulator(
                CONFIG['Alas']['EmulatorInfo'], threading.Event()))
        target.kill.assert_called_once()
        other_instance.kill.assert_not_called()
        other_install.kill.assert_not_called()



class WorkerExitIntentTest(unittest.TestCase):
    def test_worker_reports_completion_deliberate_error_and_unhandled_failure(self):
        for error, intent in [(None, 2), (SystemExit(1), 1),
                              (MemoryError(), 0), (RuntimeError('crash'), 0)]:
            with self.subTest(error=error):
                status = SimpleNamespace(value=0)
                with patch('sys.argv', ['gui.py']), \
                        patch.object(pm, 'set_file_logger'), patch.object(pm, 'set_func_logger'), \
                        patch.object(pm, 'logger'), patch('alas.AzurLaneAutoScript') as runner:
                    runner.return_value.loop.side_effect = error
                    if error is None:
                        pm.ProcessManager.run_process('alas', 'alas', queue.Queue(), exit_intent=status)
                    else:
                        with self.assertRaises(type(error)):
                            pm.ProcessManager.run_process('alas', 'alas', queue.Queue(), exit_intent=status)
                    self.assertEqual(status.value, intent)


if __name__ == '__main__':
    unittest.main()
