import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

from query_tool.utils import task_center as tasks


class PlatformSwitchTaskExitTests(unittest.TestCase):
    def setUp(self):
        processes = mock.patch.object(tasks, '_task_processes', {})
        processes.start()
        self.addCleanup(processes.stop)

    def test_failed_stop_preserves_running_task_and_pid(self):
        task = {'task_id': 'stress', 'status': tasks.TASK_STATUS_RUNNING, 'pid': 42}
        with (
            mock.patch.object(tasks, 'list_tasks', return_value=[task]),
            mock.patch.object(tasks, 'load_task', return_value=task),
            mock.patch.object(tasks, '_runner_process_state', return_value=True),
            mock.patch.object(tasks, 'terminate_task_process', return_value=False) as stop,
            mock.patch.object(tasks, 'update_task') as update,
        ):
            self.assertIsNone(tasks.mark_task_paused('stress', stop_process=True))
            self.assertFalse(tasks.cancel_task('stress'))
            self.assertEqual(1, tasks.count_running_tasks())
        self.assertEqual([mock.call(42), mock.call(42)], stop.call_args_list)
        update.assert_not_called()

    def test_reported_completion_still_blocks_while_launcher_is_alive(self):
        task = {'task_id': 'stress', 'status': tasks.TASK_STATUS_COMPLETED, 'pid': 0}
        launcher = mock.Mock(pid=42)
        launcher.poll.side_effect = [None, 0]
        tasks._task_processes['stress'] = launcher
        with mock.patch.object(tasks, 'list_tasks', return_value=[task]):
            self.assertEqual(1, tasks.count_running_tasks())
            self.assertEqual(0, tasks.count_running_tasks())
        self.assertFalse(tasks._task_processes)

    def test_exit_during_count_does_not_overwrite_completed_state(self):
        task = {'task_id': 'stress', 'status': tasks.TASK_STATUS_RUNNING, 'pid': 42}
        completed = dict(task, status=tasks.TASK_STATUS_COMPLETED)
        with (
            mock.patch.object(tasks, 'list_tasks', return_value=[task]),
            mock.patch.object(tasks, 'load_task', return_value=completed),
            mock.patch.object(tasks, '_runner_process_state', return_value=False),
            mock.patch.object(tasks, 'mark_task_failed') as fail,
        ):
            self.assertEqual(0, tasks.count_running_tasks())
        fail.assert_not_called()

    @unittest.skipUnless(os.name == 'nt', 'Windows process-handle verification')
    def test_can_stop_real_pending_launcher_before_runner_registers_pid(self):
        task = {'task_id': 'stress', 'status': tasks.TASK_STATUS_PENDING, 'pid': 0}
        with (
            mock.patch.object(tasks, 'build_internal_command', return_value=[sys.executable, '-c', 'import time; time.sleep(30)']),
            mock.patch.object(tasks, 'load_task', return_value=task),
            mock.patch.object(tasks, 'list_tasks', return_value=[task]),
            mock.patch.object(tasks, 'update_task', side_effect=lambda task_id, **updates: task.update(updates) or task),
        ):
            self.assertTrue(tasks.start_task_process('stress'))
            launcher = tasks._task_processes['stress']
            try:
                self.assertEqual(1, tasks.count_running_tasks())
                self.assertTrue(tasks.process_is_alive(launcher.pid))
                self.assertIsNone(launcher.poll())
                self.assertIsNotNone(tasks.mark_task_paused('stress', stop_process=True))
                self.assertEqual(tasks.TASK_STATUS_PAUSED, task['status'])
                self.assertEqual(0, task['pid'])
                self.assertIsNotNone(launcher.poll())
                self.assertEqual(0, tasks.count_running_tasks())
            finally:
                if launcher.poll() is None:
                    tasks.terminate_task_process(launcher.pid)

    @unittest.skipUnless(os.name == 'nt', 'Windows PID identity verification')
    def test_reused_pid_is_not_terminated(self):
        alive, actual_creation = tasks._windows_process_state(os.getpid())
        self.assertTrue(alive)
        self.assertIsNotNone(actual_creation)
        task = {'task_id': 'stress', 'status': tasks.TASK_STATUS_RUNNING,
                'pid': os.getpid(), 'process_created_at': actual_creation - 1}
        with (
            mock.patch.object(tasks, 'load_task', return_value=task),
            mock.patch.object(tasks, 'terminate_task_process') as stop,
            mock.patch.object(tasks, 'mark_task_canceled', return_value=task),
        ):
            self.assertTrue(tasks.cancel_task('stress'))
        stop.assert_not_called()

    @unittest.skipUnless(os.name == 'nt', 'Windows taskkill return code')
    def test_taskkill_failure_is_not_reported_as_exit(self):
        with (
            mock.patch.object(tasks, 'process_is_alive', return_value=True),
            mock.patch.object(tasks.subprocess, 'run', return_value=SimpleNamespace(returncode=1)),
        ):
            self.assertFalse(tasks.terminate_task_process(42))
