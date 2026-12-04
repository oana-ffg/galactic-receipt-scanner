"""Exercise the real isolated worker transport with synthetic local subprocesses."""
import io
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from receipt_api import ClientError
from receipt_ppocr import PPBackend, read_responses

SCRIPTS = Path(__file__).resolve().parent


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        profile = self.root / 'profile.json'
        profile.write_text('{}')
        self.backend = PPBackend(profile, {'python': sys.executable})
        self.logs = self.root / 'logs'
        self.backend.log_directory = self.logs
        self.addCleanup(self.backend.close)
        self.worker = self.root / 'worker.py'
        sibling = str(Path(__file__).resolve().parent)
        self.worker.write_text(f'''
import json, os, sys, time
from pathlib import Path
sys.path.insert(0, {sibling!r})
import receipt_ppocr as pp
def load(profile):
    print('Synthetic Python model diagnostic', flush=True)
    os.write(1, b'Synthetic native model diagnostic\\n')
    return object(), {{'engine': 'synthetic'}}
def process(engine, provenance, source, output):
    action = Path(source).read_text()
    if action == 'fail':
        raise ValueError('Synthetic private failure')
    if action == 'crash':
        os._exit(7)
    if action == 'wait':
        time.sleep(30)
    Path(output).write_text(json.dumps({{'pid': os.getpid(), 'action': action}}))
pp.load_runtime = load
pp.process_source = process
pp.main()
''')
        self.backend.script = str(self.worker)
        self.manifest = self.root / 'source.json'
        self.manifest.write_text('ok')

    def run_scan(self, name):
        output = self.root / name
        self.backend.run(self.manifest, output)
        return json.loads(output.read_text())

    def test_reuses_one_process_and_keeps_native_and_python_diagnostics_private(self):
        first = self.run_scan('first.json')
        process, reader = self.backend.process, self.backend.reader
        second = self.run_scan('second.json')
        self.assertEqual(first['pid'], second['pid'])
        self.assertIs(process, self.backend.process)
        diagnostics = self.backend.log.read_text()
        self.assertEqual(diagnostics.count('Synthetic Python'), 1)
        self.assertEqual(diagnostics.count('Synthetic native'), 1)
        self.backend.close()
        self.assertEqual(process.poll(), 0)
        self.assertFalse(reader.is_alive())
        self.backend.close()

    def test_clean_exit_removes_log_and_failures_keep_it(self):
        self.run_scan('clean.json')
        self.assertEqual(len(list(self.logs.iterdir())), 1)
        self.backend.close()
        self.assertEqual(list(self.logs.iterdir()), [])
        self.backend.preflight()
        self.assertEqual(list(self.logs.iterdir()), [])
        for action in ('fail', 'crash', 'wait'):
            with self.subTest(action=action):
                self.manifest.write_text('ok')
                self.run_scan(action + '-warm.json')
                self.backend.timeout = 0.05 if action == 'wait' else 10
                self.manifest.write_text(action)
                with self.assertRaises(ClientError) as error:
                    self.run_scan(action + '.json')
                retained = Path(str(error.exception).rsplit('diagnostics at ', 1)[1].rstrip('.'))
                self.assertEqual(retained.parent, self.logs)
                self.assertIn('Synthetic Python', retained.read_text())
                if action == 'fail':
                    self.assertIn('Synthetic private failure', retained.read_text())
        self.assertEqual(len(list(self.logs.iterdir())), 3)

    def test_failed_scan_or_crash_is_reported_and_next_scan_restarts(self):
        for action in ('fail', 'crash'):
            with self.subTest(action=action):
                self.manifest.write_text(action)
                with self.assertRaises(ClientError) as error:
                    self.run_scan(action + '.json')
                self.assertNotIn('Synthetic private failure', str(error.exception))
                self.assertIsNone(self.backend.process)
                self.assertFalse((self.root / (action + '.json')).exists())
                self.manifest.write_text('ok')
                self.assertEqual(self.run_scan(action + '-retry.json')['action'], 'ok')
                self.backend.close()

    def test_timed_out_request_is_reaped_and_retry_starts_fresh(self):
        self.backend.preflight()
        self.assertIsNone(self.backend.process)
        self.run_scan('initial.json')
        process, reader = self.backend.process, self.backend.reader
        self.backend.timeout = 0.05
        self.manifest.write_text('wait')
        with self.assertRaisesRegex(ClientError, 'timed out'):
            self.run_scan('timeout.json')
        self.assertIsNotNone(process.poll())
        self.assertFalse(reader.is_alive())
        self.backend.timeout = 10
        self.manifest.write_text('ok')
        self.run_scan('retry.json')

    def test_invalid_startup_or_request_reply_is_rejected(self):
        for startup, reply in [('not-json', ''), ('{}', ''), ('{"ready":true}', '{"id":999,"ok":true}')]:
            with self.subTest(startup=startup, reply=reply):
                self.worker.write_text(f'''
import sys
print({startup!r}, flush=True)
for line in sys.stdin:
    print({reply!r}, flush=True)
''')
                with self.assertRaises(ClientError):
                    self.run_scan('invalid.json')
                self.assertIsNone(self.backend.process)

    def test_interruption_closes_the_worker(self):
        self.run_scan('initial.json')
        process = self.backend.process
        with patch.object(self.backend, '_response', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_scan('interrupted.json')
        self.assertIsNotNone(process.poll())
        self.assertIsNone(self.backend.process)

    def use_ready_worker(self, after_eof):
        """A worker that starts cleanly, then runs AFTER_EOF once its requests end."""
        self.worker.write_text(f'''
import sys, time
print('{{"ready": true}}', flush=True)
print('Synthetic shutdown diagnostic', file=sys.stderr, flush=True)
sys.stdin.read()
{after_eof}
''')

    def retained_log(self, error):
        log = Path(str(error.exception).rsplit('diagnostics at ', 1)[1].rstrip('.'))
        self.assertEqual(log.parent, self.logs)
        self.assertIn('Synthetic shutdown diagnostic', log.read_text())
        return log

    def test_non_zero_exit_on_shutdown_fails_preflight_and_close(self):
        self.use_ready_worker('sys.exit(7)')
        with self.assertRaisesRegex(ClientError, 'exited with status 7') as error:
            self.backend.preflight()
        self.retained_log(error)
        self.assertIsNone(self.backend.process)
        self.backend._start(10)
        process = self.backend.process
        with self.assertRaisesRegex(ClientError, 'exited with status 7') as error:
            self.backend.close()
        self.retained_log(error)
        self.assertIsNone(self.backend.process)
        self.assertTrue(process.stdout.closed)
        self.backend.close()
        self.assertEqual(len(list(self.logs.iterdir())), 2)

    def test_shutdown_timeout_kills_worker_and_fails_close(self):
        self.use_ready_worker('time.sleep(30)')
        self.backend.shutdown_seconds = 0.5
        self.backend._start(10)
        process = self.backend.process
        with self.assertRaisesRegex(ClientError, 'did not exit within 0.5 seconds and was killed') as error:
            self.backend.close()
        self.retained_log(error)
        self.assertIsNotNone(process.poll())
        self.assertTrue(process.stdout.closed)
        self.assertIsNone(self.backend.process)

    def test_failed_wait_after_kill_still_closes_pipes_and_reports(self):
        self.use_ready_worker('time.sleep(30)')
        self.backend.shutdown_seconds = 0.5
        self.backend._start(10)
        process, reader = self.backend.process, self.backend.reader
        real_wait = process.wait
        waits = []

        def wait(timeout):
            waits.append(timeout)
            if len(waits) == 2:
                # The kill took effect, but confirming it through wait() failed.
                real_wait(10)
                raise subprocess.TimeoutExpired('synthetic worker', timeout)
            return real_wait(timeout)

        with patch.object(process, 'wait', side_effect=wait), \
                self.assertRaisesRegex(ClientError, 'shutdown failed with TimeoutExpired') as error:
            self.backend.close()
        self.assertIsInstance(error.exception.__cause__, subprocess.TimeoutExpired)
        self.retained_log(error)
        self.assertEqual(len(waits), 2)
        self.assertFalse(reader.is_alive())
        self.assertTrue(process.stdout.closed)
        # poll() confirmed the exit, so tracking is released only now.
        self.assertIsNotNone(process.poll())
        self.assertIsNone(self.backend.process)

    def test_unconfirmed_stop_keeps_tracking_until_a_later_close_finishes(self):
        self.use_ready_worker('time.sleep(30)')
        self.backend.shutdown_seconds = 0.5
        self.backend._start(10)
        process, reader = self.backend.process, self.backend.reader
        with patch('receipt_ppocr.atexit') as exit_hooks:
            # A kill that has no effect makes the second wait() really time out.
            with patch.object(process, 'kill') as kill, \
                    self.assertRaisesRegex(ClientError, 'shutdown failed with TimeoutExpired') as error:
                self.backend.close()
            kill.assert_called_once()
            log = self.retained_log(error)
            # The child is still running, so its tracking and exit hook are retained.
            self.assertIsNone(process.poll())
            self.assertIs(self.backend.process, process)
            self.assertEqual(self.backend.log, log)
            self.assertTrue(process.stdin.closed)
            # Its reader is still blocked; closing stdout now would hang until the child exits.
            self.assertTrue(reader.is_alive())
            self.assertFalse(process.stdout.closed)
            exit_hooks.unregister.assert_not_called()
            with self.assertRaisesRegex(ClientError, 'was killed'):
                self.backend.close()
            exit_hooks.unregister.assert_called_once_with(self.backend.close)
        self.assertIsNotNone(process.poll())
        self.assertTrue(process.stdout.closed)
        self.assertIsNone(self.backend.process)
        self.assertTrue(log.exists())
        self.backend.close()

    def test_interrupted_context_keeps_log_and_the_interrupt(self):
        self.manifest.write_text('ok')
        with patch.object(Path, 'unlink', side_effect=PermissionError('synthetic unlink failure')) as unlink:
            with self.assertRaises(KeyboardInterrupt):
                with self.backend:
                    self.run_scan('interrupted.json')
                    process, log = self.backend.process, self.backend.log
                    raise KeyboardInterrupt
        unlink.assert_not_called()
        self.assertEqual(process.poll(), 0)
        self.assertTrue(log.exists())
        self.assertIsNone(self.backend.process)

    def test_cleanup_failure_during_interrupt_is_attached_to_the_interrupt(self):
        self.use_ready_worker('time.sleep(30)')
        self.backend.shutdown_seconds = 0.5
        self.backend._start(10)
        process = self.backend.process
        with patch.object(process, 'kill', side_effect=PermissionError('synthetic kill failure')), \
                self.assertRaises(KeyboardInterrupt) as interrupted:
            with self.backend:
                raise KeyboardInterrupt
        notes = getattr(interrupted.exception, '__notes__', [])
        self.assertEqual(len(notes), 1)
        self.assertIn('shutdown failed with PermissionError', notes[0])
        self.assertIs(self.backend.process, process)
        with self.assertRaisesRegex(ClientError, 'was killed'):
            self.backend.close()
        self.assertIsNone(self.backend.process)

    def test_reader_start_failure_stops_the_worker_and_later_close_succeeds(self):
        real_popen = subprocess.Popen
        steps = (('run', lambda: self.run_scan('unstarted.json')), ('preflight', self.backend.preflight))
        for step, call in steps:
            with self.subTest(step=step):
                started = []

                def popen(*args, **kwargs):
                    started.append(real_popen(*args, **kwargs))
                    return started[-1]

                logs_before = set(self.logs.iterdir()) if self.logs.exists() else set()
                with patch('receipt_ppocr.subprocess.Popen', side_effect=popen), \
                        patch.object(threading.Thread, 'start', side_effect=RuntimeError("can't start new thread")), \
                        patch('receipt_ppocr.atexit') as exit_hooks, \
                        self.assertRaisesRegex(RuntimeError, "can't start new thread") as error:
                    call()
                # Stopping succeeded, so nothing is attached to the startup error.
                self.assertEqual(getattr(error.exception, '__notes__', []), [])
                (process,) = started
                self.assertIsNotNone(process.poll())
                self.assertTrue(process.stdin.closed)
                self.assertTrue(process.stdout.closed)
                self.assertIsNone(self.backend.process)
                self.assertIsNone(self.backend.reader)
                exit_hooks.register.assert_called_once_with(self.backend.close)
                exit_hooks.unregister.assert_called_once_with(self.backend.close)
                (log,) = set(self.logs.iterdir()) - logs_before
                self.assertIn('Synthetic Python', log.read_text())
                self.backend.close()
                self.assertEqual(self.run_scan(step + '-retry.json')['action'], 'ok')
                self.backend.close()

    def test_clean_context_exit_closes_and_removes_log(self):
        with self.backend:
            self.run_scan('clean.json')
            process = self.backend.process
        self.assertEqual(process.poll(), 0)
        self.assertEqual(list(self.logs.iterdir()), [])

    def test_reply_reader_bounds_lines_and_queue(self):
        for content in ('x' * 4097 + '\n', '{"ready":true}'):
            replies = queue.Queue(maxsize=2)
            read_responses(io.StringIO(content), replies)
            self.assertIsNone(replies.get_nowait())
        replies = queue.Queue(maxsize=2)
        read_responses(io.StringIO('{}\n' * 100), replies)
        self.assertEqual(replies.qsize(), 2)


class CommandTestCase(unittest.TestCase):
    """Run the receipt_api CLI as a real process, with synthetic profile and credentials."""

    origin = 'https://scanner.example.test'

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.profile = self.root / 'profile.json'

    def write_profile(self, ppocr_python):
        node = self.root / 'node.exe'
        node.write_bytes(b'synthetic executable; never run')
        self.profile.write_text(json.dumps(dict(
            origin=self.origin, repository=str(SCRIPTS.parent), node=str(node),
            ppocr=dict(python=ppocr_python))))

    def python(self, arguments, cwd, stdin=''):
        # No inherited PYTHONPATH: each launch mode must resolve imports on its own.
        environment = {key: value for key, value in os.environ.items() if key != 'PYTHONPATH'}
        return subprocess.run(
            [sys.executable, *arguments], input=stdin, capture_output=True, text=True,
            encoding='utf-8', cwd=cwd, env=environment, timeout=60)

    def run_prepare(self, launch, cwd):
        secret = dict(origin=self.origin, sites_token='synthetic-sites', processing_token='rsc_' + 's' * 43)
        capture_id = '00000000-0000-4000-8000-000000000001'
        return self.python(
            [*launch, '--credentials-stdin', '--worker-profile', str(self.profile), 'prepare', capture_id],
            cwd, json.dumps(secret))


class EntryPointTests(CommandTestCase):
    """Launch the CLI without pre-importing it or adding `scripts/` to sys.path."""

    def test_help_runs_when_scripts_directory_is_not_importable(self):
        for launch in (['-I', str(SCRIPTS / 'receipt_api.py')], ['-m', 'scripts.receipt_api']):
            with self.subTest(launch=launch[0]):
                result = self.python([*launch, '--help'], SCRIPTS.parent)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn('prepare', result.stdout)

    def test_sibling_module_errors_are_handled_by_the_running_command(self):
        # receipt_ppocr rejects this profile with its imported ClientError, before any
        # network use. It must be the class the running command handles.
        self.write_profile('relative-python')
        for launch, cwd in (([str(SCRIPTS / 'receipt_api.py')], self.root), (['-m', 'receipt_api'], SCRIPTS)):
            with self.subTest(launch=launch[0]):
                result = self.run_prepare(launch, cwd)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, '')
                self.assertEqual(result.stderr, 'PP OCR needs a prepared absolute Python executable.\n')


class PrepareCommandTests(CommandTestCase):
    """Run `receipt_api.py prepare` as a real process so its exit status is observed."""

    def setUp(self):
        super().setUp()
        self.logs = self.root / 'logs'
        self.write_profile(sys.executable)
        self.worker = self.root / 'worker.py'
        # Only prepare's network steps are replaced; the CLI entry point, the real
        # backend lifecycle and the interpreter's own exit status are exercised.
        # Replacing them needs receipt_api imported first, so the script run by runpy
        # delegates to that module. EntryPointTests covers launches without that.
        self.driver = self.root / 'driver.py'
        self.driver.write_text(f'''
import runpy, sys
from pathlib import Path
sys.path.insert(0, {str(SCRIPTS)!r})
import receipt_api, receipt_ppocr
class SyntheticBackend(receipt_ppocr.PPBackend):
    def __init__(self, profile_path, settings):
        super().__init__(profile_path, settings)
        self.script, self.log_directory = {str(self.worker)!r}, Path({str(self.logs)!r})
def prepare(self, capture_id):
    manifest = Path({str(self.root)!r}) / 'source.json'
    manifest.write_text('synthetic')
    self.ocr_backend.run(manifest, manifest.with_name('output.json'))
    return dict(capture_id=capture_id, prepared=True)
receipt_ppocr.PPBackend = SyntheticBackend
receipt_api.ScannerClient.prepare = prepare
runpy.run_path({str(SCRIPTS / 'receipt_api.py')!r}, run_name='__main__')
''')

    def prepare(self, shutdown_status):
        self.worker.write_text(f'''
import json, sys
print('{{"ready": true}}', flush=True)
print('Synthetic shutdown diagnostic', file=sys.stderr, flush=True)
for line in sys.stdin:
    print(json.dumps(dict(id=json.loads(line)['id'], ok=True)), flush=True)
sys.exit({shutdown_status})
''')
        return self.run_prepare([str(self.driver)], self.root)

    def test_clean_shutdown_reports_success(self):
        result = self.prepare(0)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['prepared'], True)
        self.assertEqual(result.stderr, '')
        self.assertEqual(list(self.logs.iterdir()), [])

    def test_failed_shutdown_fails_the_command_without_a_success_result(self):
        result = self.prepare(7)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, '')
        # The worker's ClientError is handled by the CLI, not escaped as a traceback.
        self.assertNotIn('Traceback', result.stderr)
        self.assertRegex(result.stderr, r'\APrepared PP OCR worker exited with status 7; diagnostics at .+\.\n\Z')
        (log,) = self.logs.iterdir()
        self.assertIn('Synthetic shutdown diagnostic', log.read_text())


if __name__ == '__main__':
    unittest.main()
