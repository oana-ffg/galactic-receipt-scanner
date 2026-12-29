import hashlib
import json
import io
import os
import subprocess
from pathlib import Path
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from http.client import HTTPResponse
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import Mock, patch, call
from urllib.error import HTTPError, URLError
from urllib.request import BaseHandler, ProxyHandler, Request, build_opener
from receipt_api import USER_AGENT, ScannerClient, ScannerConnectionError, ScannerHTTPError, ClientError, OCRRequired, NoRedirect, credentials, failure_report, main, run_jev_completeness


def http_response(body):
    """A real parsed response, as urllib returns it, without a network connection."""
    raw = b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body
    response = HTTPResponse(Mock(makefile=Mock(return_value=io.BytesIO(raw))))
    response.begin()
    return response


class ClientTests(unittest.TestCase):
    def test_session_config_is_nonsecret_and_sent_on_each_request(self):
        session = "11111111-1111-4111-8111-111111111111"
        secret = {"origin": "https://scanner.example.test", "sites_token": "synthetic-sites",
                  "processing_token": "rsc_" + "s" * 43}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({"origin": secret["origin"], "credential_command": ["secret-tool"],
                                        "processing_session": session}))
            path.chmod(0o600)
            with patch("receipt_api.provider_credentials", return_value=secret):
                value = credentials(path)
            self.assertNotIn("processing_session", secret)
            client = ScannerClient(value)
            with patch.object(client, "opener") as opener:
                opener.open.return_value = http_response(b"{}")
                client.request("/api/processing/access")
                self.assertEqual(opener.open.call_args.args[0].get_header("X-processing-session"), session)
        with self.assertRaisesRegex(ClientError, "session must be a UUID"):
            ScannerClient({**secret, "processing_session": "invalid"})

    def test_private_provider_config_loads_secret_without_a_credential_file(self):
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "provider.json"
            config_path.write_text(json.dumps({"origin": "https://scanner.example.test",
                                               "credential_command": ["secret-tool", "read", "scanner"]}))
            config_path.chmod(0o600)
            secret = {"origin": "https://scanner.example.test", "sites_token": "synthetic-sites",
                      "processing_token": "rsc_" + "s" * 43}
            response = subprocess.CompletedProcess([], 0, json.dumps(secret).encode(), b"")
            with patch("receipt_api.subprocess.run", return_value=response) as run:
                self.assertEqual(credentials(config_path), secret)
            self.assertEqual(run.call_args.args[0], ["secret-tool", "read", "scanner"])
            self.assertNotIn("credential_file", json.loads(config_path.read_text()))
            with patch("receipt_api.subprocess.run", return_value=subprocess.CompletedProcess(
                    [], 0, json.dumps({**secret, "origin": "https://other.example"}).encode(), b"")):
                with self.assertRaisesRegex(ClientError, "'https://other.example' differs from the configured Site"):
                    credentials(config_path)

    def test_credential_provider_failures_state_their_cause_without_the_secret(self):
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "provider.json"
            config_path.write_text(json.dumps({"origin": "https://scanner.example.test",
                                               "credential_command": ["/opt/tools/gopass", "show", "scanner"]}))
            config_path.chmod(0o600)
            token = "rsc_" + "s" * 43

            def failing(**result):
                return patch("receipt_api.subprocess.run", **result)

            cases = [
                (dict(side_effect=FileNotFoundError(2, "No such file")),
                 r"executable was not found: /opt/tools/gopass\. Configure its absolute path"),
                (dict(side_effect=subprocess.TimeoutExpired(["gopass"], 30, stderr=b"pinentry: waiting")),
                 r"did not finish within 30 seconds.*passphrase.*pinentry: waiting"),
                (dict(side_effect=PermissionError(13, "Permission denied")),
                 r"gopass could not start: Permission denied \(errno 13\)"),
                (dict(return_value=subprocess.CompletedProcess(
                    [], 2, token.encode(), b"gpg: decryption failed: No secret key " + token.encode())),
                 r"exited with status 2: gpg: decryption failed: No secret key \[redacted\]$"),
                (dict(return_value=subprocess.CompletedProcess([], 1, b"", b"")),
                 r"exited with status 1: it wrote no error output"),
                (dict(return_value=subprocess.CompletedProcess([], 0, b"\n", b"entry is empty")),
                 r"returned no secret\. Its error output: entry is empty"),
                (dict(return_value=subprocess.CompletedProcess([], 0, b"x" * 16385, b"")),
                 r"returned 16385 bytes"),
                (dict(return_value=subprocess.CompletedProcess([], 0, b"\xff" + token.encode(), b"")),
                 r"not UTF-8 text"),
                (dict(return_value=subprocess.CompletedProcess([], 0, b"Password: " + token.encode(), b"")),
                 r"not JSON \(Expecting value at line 1, column 1\)"),
                (dict(return_value=subprocess.CompletedProcess([], 0, b"[]", b"")),
                 r"returned a JSON list"),
            ]
            for result, expected in cases:
                with self.subTest(expected=expected), failing(**result):
                    with self.assertRaisesRegex(ClientError, expected) as failure:
                        credentials(config_path)
                    self.assertNotIn(token, str(failure.exception))

    def test_failure_report_states_the_error_and_keeps_the_traceback_privately(self):
        with tempfile.TemporaryDirectory() as directory:
            repository = Path(directory)
            token = "rsc_" + "t" * 43
            try:
                raise KeyError(f"phase missing for capture {self.id} near {token}")
            except KeyError as error:
                report = failure_report(error, repository / "diagnostics", "synthetic")
            self.assertEqual(report["error_type"], "KeyError")
            self.assertIn(f"phase missing for capture {self.id} near [redacted]", report["error"])
            path = Path(report["diagnostic_file"])
            self.assertEqual(path.parent, repository / "diagnostics")
            self.assertRegex(path.name, r"^\d{8}T\d{6}\d+Z-synthetic-[0-9a-f]{8}\.json$")
            evidence = json.loads(path.read_text())
            self.assertIn("test_failure_report_states_the_error", evidence["traceback"])
            self.assertNotIn(token, path.read_text())
            if os.name != "nt":
                self.assertEqual(path.stat().st_mode & 0o077, 0)
                self.assertEqual(path.parent.stat().st_mode & 0o077, 0)

    def test_failure_report_names_a_lost_diagnostic_instead_of_masking_the_error(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch("receipt_api.write_new_file", side_effect=OSError(28, "No space left on device")):
                report = failure_report(ValueError("bad revision"), Path(directory), "synthetic")
        self.assertEqual(report["error"], "bad revision")
        self.assertEqual(report["diagnostic_unavailable"], "OSError: [Errno 28] No space left on device")
        self.assertNotIn("diagnostic_file", report)

    def test_completeness_race_does_not_count_an_unready_receipt_as_not_receipt(self):
        document = {"id": self.id, "kind": "receipt", "jevRole": "purchase_document",
                    "completenessAudit": None}
        self.client.get = Mock(return_value={"documents": [document], "next": None})
        self.client.request = Mock(return_value=json.dumps(
            {"assessed": False, "result": "not_ready"}).encode())
        result = run_jev_completeness(self.client)
        self.assertEqual(result["counts"]["not_ready"], 1)
        self.assertEqual(result["counts"]["not_receipt"], 0)
        self.assertEqual(result["needs_human_document_ids"], [])

    def test_completeness_retries_a_temporary_server_failure(self):
        document = {"id": self.id, "kind": "receipt", "jevRole": "purchase_document",
                    "completenessAudit": None}
        self.client.get = Mock(return_value={"documents": [document], "next": None})
        self.client.request = Mock(side_effect=[ScannerHTTPError(503, "Scanner returned HTTP 503"),
                                                json.dumps({"assessed": True, "result": "yes",
                                                            "confidence": 0.9}).encode()])
        sleep = Mock()
        result = run_jev_completeness(self.client, sleep=sleep)
        self.assertEqual(result["counts"]["yes"], 1)
        self.assertEqual(self.client.request.call_count, 2)
        sleep.assert_called_once_with(1)

    def test_completeness_retries_a_lost_connection_but_not_forever(self):
        document = {"id": self.id, "kind": "receipt", "jevRole": "purchase_document",
                    "completenessAudit": None}
        self.client.get = Mock(return_value={"documents": [document], "next": None})
        lost = ScannerConnectionError("Scanner connection failed; verify the write outcome before retrying (timed out).")
        assessed = json.dumps({"assessed": True, "result": "yes", "confidence": 0.9}).encode()
        self.client.request = Mock(side_effect=[lost, lost, assessed])
        sleep = Mock()
        result = run_jev_completeness(self.client, sleep=sleep)
        self.assertEqual(result["counts"]["yes"], 1)
        self.assertEqual([call.args for call in sleep.call_args_list], [(1,), (2,)])

        self.client.request = Mock(side_effect=lost)
        with self.assertRaises(ScannerConnectionError):
            run_jev_completeness(self.client, sleep=Mock())
        self.assertEqual(self.client.request.call_count, 3)

    def test_completeness_skips_explicit_non_receipt_kind(self):
        document = {"id": self.id, "kind": "payment-slip", "jevRole": "purchase_document",
                    "completenessAudit": None}
        self.client.get = Mock(return_value={"documents": [document], "next": None})
        self.client.request = Mock()
        result = run_jev_completeness(self.client)
        self.assertEqual(result["counts"]["not_purchase"], 1)
        self.client.request.assert_not_called()

    def test_completeness_reads_summaries_and_reuses_only_current_assessments(self):
        document = {'id': self.id, 'kind': 'receipt', 'jevRole': 'purchase_document',
                    'completenessAudit': {'result': 'yes', 'confidence': 0.6}}
        duplicate = {**document, 'duplicateOf': 'synthetic-target'}
        self.client.get = Mock(return_value={'documents': [document, duplicate], 'next': None})
        self.client.request = Mock()
        progress = Mock()
        result = run_jev_completeness(self.client, emit=progress)
        self.client.get.assert_called_once_with('/api/documents?summary=1&limit=100')
        self.client.request.assert_not_called()
        self.assertTrue(result['complete'])
        self.assertEqual(result['counts']['already_assessed'], 1)
        self.assertEqual(result['counts']['low_confidence_yes'], 1)
        self.assertEqual(result['needs_human_document_ids'], [self.id])
        progress.assert_called_once()

    def test_completeness_pending_classification_is_incomplete(self):
        self.client.get = Mock(return_value={'documents': [
            {'id': self.id, 'kind': 'receipt', 'jevRole': None}], 'next': None})
        self.client.request = Mock(return_value=json.dumps(
            {'assessed': False, 'result': 'not_ready'}).encode())
        result = run_jev_completeness(self.client)
        self.assertFalse(result['complete'])
        self.assertEqual(result['counts']['not_ready'], 1)
        self.client.request.assert_called_once()

    def test_completeness_assesses_unknown_summary_role_when_server_evidence_is_ready(self):
        self.client.get = Mock(return_value={'documents': [
            {'id': self.id, 'kind': 'receipt', 'jevRole': None}], 'next': None})
        self.client.request = Mock(return_value=json.dumps(
            {'assessed': True, 'result': 'yes', 'confidence': 0.9}).encode())
        result = run_jev_completeness(self.client)
        self.assertTrue(result['complete'])
        self.assertEqual(result['counts']['yes'], 1)
        self.assertEqual(result['counts']['assessed_via_endpoint'], 1)
        self.client.request.assert_called_once()

    def test_completeness_reused_negative_verdict_stays_visible_in_counts(self):
        self.client.get = Mock(return_value={'documents': [
            {'id': self.id, 'kind': 'receipt', 'jevRole': 'purchase_document',
             'completenessAudit': {'result': 'no', 'confidence': 1}}], 'next': None})
        self.client.request = Mock()
        result = run_jev_completeness(self.client)
        self.assertTrue(result['complete'])
        self.assertEqual(result['counts']['no'], 1)
        self.assertEqual(result['counts']['already_assessed'], 1)
        self.assertEqual(result['counts']['assessed_via_endpoint'], 0)
        self.assertEqual(result['needs_human_document_ids'], [self.id])
        self.client.request.assert_not_called()

    def test_completeness_cli_exits_unsuccessfully_when_evidence_is_not_ready(self):
        with patch('sys.argv', ['receipt_api.py', 'jev-completeness']), \
                patch('receipt_api.credentials', return_value={}), \
                patch('receipt_api.ScannerClient', return_value=self.client), \
                patch('receipt_api.run_jev_completeness', return_value={'complete': False, 'counts': {'not_ready': 1}}), \
                redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as exit_status:
            main()
        self.assertEqual(exit_status.exception.code, 1)

    def test_completeness_repeated_cursor_fails_instead_of_claiming_completion(self):
        self.client.get = Mock(return_value={'documents': [], 'next': 'synthetic-cursor'})
        with self.assertRaisesRegex(ClientError, 'Repeated document cursor'):
            run_jev_completeness(self.client)

    def test_pp_profile_binds_matching_destination_and_runtimes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            node = root / "node.exe"
            node.write_bytes(b"synthetic executable; never run")
            profile = root / "profile.json"
            settings = {"origin": self.client.origin, "repository": str(Path(__file__).resolve().parent.parent),
                        "node": str(node), "ppocr": {"python": "unused in mocked backend"}}
            profile.write_text(json.dumps(settings))
            with patch("receipt_ppocr.PPBackend") as backend:
                self.client.configure_ppocr(profile)
                backend.assert_called_once_with(profile, settings["ppocr"])
                self.assertEqual(self.client.node, str(node))
                self.assertIs(self.client.ocr_backend, backend.return_value)
                for field, bad in [("origin", "https://other.example.test"), ("repository", ""),
                                   ("repository", None), ("repository", "."), ("node", None),
                                   ("node", str(profile)), ("ppocr", None)]:
                    with self.subTest(field=field, bad=bad):
                        profile.write_text(json.dumps({**settings, field: bad}))
                        with self.assertRaises(ClientError): self.client.configure_ppocr(profile)
                profile.write_text(json.dumps(settings))
                with patch.object(Path, "is_junction", return_value=True):
                    with self.assertRaises(ClientError): self.client.configure_ppocr(profile)

    def test_saved_pp_profile_binds_without_an_inference_runtime(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            node = root / "node.exe"
            node.write_bytes(b"synthetic executable; never run")
            profile = root / "profile.json"
            settings = {"origin": self.client.origin,
                        "repository": str(Path(__file__).resolve().parent.parent),
                        "node": str(node), "confirmation_provider": "ppocr"}
            profile.write_text(json.dumps(settings))
            self.client.configure_saved_ppocr(profile)
            self.assertEqual(self.client.ocr_backend.engine, "PP-OCRv6")
            self.assertFalse(hasattr(self.client.ocr_backend, "run"))
            self.assertEqual(self.client.node, str(node))
            self.client.original = Mock(return_value={"capture_id": self.id, "path": "/synthetic/source.jpg", "sha256": self.sha})
            self.client.get = Mock(return_value={"artifacts": []})
            with self.assertRaisesRegex(ClientError, "saved scan crop"):
                self.client.prepare(self.id, root / "work", crop=[1, 2, 90, 180])
            for bad in ({**settings, "confirmation_provider": "qwen"},
                        {**settings, "ppocr": {"python": "must-not-be-present"}}):
                profile.write_text(json.dumps(bad))
                with self.assertRaisesRegex(ClientError, "contain no OCR runtime"):
                    self.client.configure_saved_ppocr(profile)

    def setUp(self):
        self.client = ScannerClient({"origin": "https://scanner.example.test", "sites_token": "synthetic-sites", "processing_token": "rsc_" + "s" * 43})
        self.client.source_region = Mock(return_value=[0,0,100,200])
        self.client.source_layout = Mock(side_effect=lambda source, _directory: {
            "pixels": [100, 200],
            "crop": source.get("crop", self.client.source_region.return_value),
            "rectification": None,
        })
        self.client.ocr_backend = Mock(engine="PP-OCRv6")
        self.id = "00000000-0000-4000-8000-000000000001"
        self.body = b"\xff\xd8\xffsynthetic"
        self.sha = hashlib.sha256(self.body).hexdigest()
        self.meta = {"id": self.id, "sha256": self.sha, "bytes": len(self.body), "content_type": "image/jpeg", "created_at": "2026-01-01T00:00:00Z"}

    def test_download_verifies_and_resumes_without_redownloading(self):
        self.client.get = Mock(return_value=self.meta)
        self.client.request = Mock(return_value=self.body)
        with tempfile.TemporaryDirectory() as directory:
            first = self.client.original(self.id, directory)
            self.assertFalse(first["cached"])
            self.assertEqual(Path(first["path"]).read_bytes(), self.body)
            if os.name != "nt":
                self.assertEqual(Path(first["path"]).stat().st_mode & 0o777, 0o600)
            self.assertTrue(self.client.original(self.id, directory)["cached"])
            self.client.request.assert_called_once()
            Path(first["path"]).write_bytes(b"corrupted")
            with self.assertRaisesRegex(ClientError, "hash/size"):
                self.client.original(self.id, directory)
            self.assertEqual(Path(first["path"]).read_bytes(), b"corrupted")

    def test_bad_download_is_not_saved(self):
        self.client.get = Mock(return_value=self.meta)
        self.client.request = Mock(return_value=b"wrong")
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ClientError, "hash/size"):
                self.client.original(self.id, directory)
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_new_original_directory_preserves_platform_access_contract(self):
        self.client.get = Mock(return_value=self.meta)
        self.client.request = Mock(return_value=self.body)
        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory) / "originals"
            result = self.client.original(self.id, cache)
            self.assertEqual(Path(result["path"]).read_bytes(), self.body)
            if os.name == "nt":
                # A protected child DACL is the regression: it removes permissions
                # the authorized workspace has granted to the image-viewing tool.
                import ctypes
                from ctypes import wintypes
                security = ctypes.WinDLL("advapi32", use_last_error=True)
                kernel = ctypes.WinDLL("kernel32", use_last_error=True)
                pointer = ctypes.c_void_p
                security.GetNamedSecurityInfoW.argtypes = [wintypes.LPWSTR, wintypes.DWORD,
                    wintypes.DWORD, pointer, pointer, pointer, pointer, ctypes.POINTER(pointer)]
                security.GetNamedSecurityInfoW.restype = wintypes.DWORD
                security.GetSecurityDescriptorControl.argtypes = [pointer,
                    ctypes.POINTER(wintypes.WORD), ctypes.POINTER(wintypes.DWORD)]
                security.GetSecurityDescriptorControl.restype = wintypes.BOOL
                kernel.LocalFree.argtypes = [pointer]
                kernel.LocalFree.restype = pointer
                descriptor = pointer()
                self.assertEqual(security.GetNamedSecurityInfoW(str(cache), 1, 4,
                    None, None, None, None, ctypes.byref(descriptor)), 0)
                try:
                    control, revision = wintypes.WORD(), wintypes.DWORD()
                    self.assertTrue(security.GetSecurityDescriptorControl(descriptor,
                        ctypes.byref(control), ctypes.byref(revision)))
                    self.assertFalse(control.value & 0x1000)  # SE_DACL_PROTECTED
                finally:
                    kernel.LocalFree(descriptor)
            else:
                self.assertEqual(cache.stat().st_mode & 0o777, 0o700)

    def test_status_identifies_actual_destination_without_credentials(self):
        output = io.StringIO()
        with patch("receipt_api.credentials", return_value={}), \
                patch("receipt_api.ScannerClient", return_value=self.client), \
                patch.object(self.client, "get", return_value={"version": 2, "origin": "untrusted-server-field"}), \
                patch("sys.argv", ["receipt_api.py", "status"]), redirect_stdout(output):
            main()
        self.assertEqual(json.loads(output.getvalue()), {"version": 2, "origin": self.client.origin})
        self.assertNotIn(self.client.sites_token, output.getvalue())
        self.assertNotIn(self.client.processing_token, output.getvalue())

    def test_post_accepts_exact_document_route_but_rejects_other_document_paths(self):
        self.client.request = Mock(return_value=b'{"saved":[]}')
        with tempfile.TemporaryDirectory() as directory:
            payload = Path(directory) / "edit.json"
            payload.write_bytes(b'{"documents":[]}')
            with patch("receipt_api.credentials", return_value={}), \
                    patch("receipt_api.ScannerClient", return_value=self.client), \
                    patch("sys.argv", ["receipt_api.py", "post", "/api/documents", str(payload)]), \
                    redirect_stdout(io.StringIO()):
                main()
            self.client.request.assert_called_once_with(
                "/api/documents", payload.read_bytes(), "application/json")
            with patch("receipt_api.credentials", return_value={}), \
                    patch("receipt_api.ScannerClient", return_value=self.client), \
                    patch("sys.argv", ["receipt_api.py", "post", "/api/documents/other", str(payload)]):
                with self.assertRaisesRegex(ClientError, "allowed processing or document"):
                    main()
            self.client.request.assert_called_once()

    def test_jev_backfill_runs_one_retryable_job_per_request_until_complete(self):
        output = io.StringIO()
        self.client.request = Mock(side_effect=[
            json.dumps({"result": {"status": "complete"}, "remaining": 1, "blocked": 0}).encode(),
            json.dumps({"result": {"status": "complete"}, "remaining": 0, "blocked": 0}).encode(),
            json.dumps({"result": None, "remaining": 0, "blocked": 0}).encode(),
        ])
        with patch("receipt_api.credentials", return_value={}), \
                patch("receipt_api.ScannerClient", return_value=self.client), \
                patch("sys.argv", ["receipt_api.py", "jev-backfill"]), redirect_stdout(output):
            main()
        self.assertEqual(json.loads(output.getvalue())["processed"], 2)
        self.assertEqual(self.client.request.call_args_list, [
            call("/api/jev/backfill", b"{}"),
            call("/api/jev/backfill", b"{}"),
            call("/api/jev/backfill", b"{}"),
        ])

    def test_jev_backfill_reports_intentional_busy_state_as_deferred(self):
        output = io.StringIO()
        self.client.request = Mock(return_value=json.dumps({
            "result": None, "phase": "dates", "remaining": 1,
            "busy": True, "blocked": 0,
        }).encode())
        with patch("receipt_api.credentials", return_value={}), \
                patch("receipt_api.ScannerClient", return_value=self.client), \
                patch("sys.argv", ["receipt_api.py", "jev-backfill"]), redirect_stdout(output):
            main()
        self.assertEqual(json.loads(output.getvalue()), {
            "complete": False,
            "deferred": True,
            "processed": 0,
            "remaining": 1,
            "phase": "dates",
            "blocked": 0,
            "last": {
                "result": None,
                "phase": "dates",
                "remaining": 1,
                "busy": True,
                "blocked": 0,
            },
        })
        self.client.request.assert_called_once_with("/api/jev/backfill", b"{}")

    def test_jev_backfill_preserves_waiting_for_ocr_as_incomplete(self):
        output = io.StringIO()
        waiting = {
            "result": {"status": "waiting-for-ocr"},
            "phase": "complete",
            "remaining": 0,
            "waiting": True,
            "settling_jobs": 2,
            "busy": False,
            "blocked": 0,
        }
        self.client.request = Mock(return_value=json.dumps(waiting).encode())
        with patch("receipt_api.credentials", return_value={}), \
                patch("receipt_api.ScannerClient", return_value=self.client), \
                patch("sys.argv", ["receipt_api.py", "jev-backfill"]), redirect_stdout(output):
            main()
        self.assertEqual(json.loads(output.getvalue()), {
            "complete": False,
            "waiting": True,
            "settling_jobs": 2,
            "processed": 1,
            "remaining": 0,
            "phase": "complete",
            "blocked": 0,
            "last": waiting,
        })
        self.client.request.assert_called_once_with("/api/jev/backfill", b"{}")

    def test_jev_backfill_fails_closed_when_jobs_are_blocked(self):
        self.client.request = Mock(return_value=json.dumps({
            "result": None, "remaining": 0, "blocked": 2
        }).encode())
        with patch("receipt_api.credentials", return_value={}), \
                patch("receipt_api.ScannerClient", return_value=self.client), \
                patch("sys.argv", ["receipt_api.py", "jev-backfill"]):
            with self.assertRaisesRegex(ClientError, "2 blocked"):
                main()

    def test_jev_backfill_rejects_a_non_object_response(self):
        self.client.request = Mock(return_value=b"[]")
        with patch("receipt_api.credentials", return_value={}), \
                patch("receipt_api.ScannerClient", return_value=self.client), \
                patch("sys.argv", ["receipt_api.py", "jev-backfill"]):
            with self.assertRaisesRegex(ClientError, "invalid response"):
                main()

    def test_snapshot_metadata_avoids_per_image_lookup_but_still_verifies_bytes(self):
        self.client.get = Mock(side_effect=AssertionError('Unexpected metadata request'))
        self.client.request = Mock(return_value=self.body)
        with tempfile.TemporaryDirectory() as directory:
            result = self.client.original(self.id, directory, metadata=self.meta)
            self.assertEqual(Path(result['path']).read_bytes(), self.body)
            self.assertTrue(self.client.original(self.id, directory, metadata=self.meta)['cached'])
            self.client.get.assert_not_called()
            self.client.request.assert_called_once()

    def test_pinned_artifact_is_verified_and_never_overwrites_existing_data(self):
        self.client.request = Mock(return_value=self.body)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "document.pdf"
            self.assertFalse(self.client.file("/api/documents/" + self.id + "/pdf", self.sha, path)["cached"])
            self.assertTrue(self.client.file("/api/documents/" + self.id + "/pdf", self.sha, path)["cached"])
            self.client.request.assert_called_once()
            path.write_bytes(b"different artifact")
            with self.assertRaisesRegex(ClientError, "hash verification"):
                self.client.file("/api/documents/" + self.id + "/pdf", self.sha, path)
            self.assertEqual(path.read_bytes(), b"different artifact")

    def test_redirects_and_unsafe_destinations_fail_closed(self):
        with self.assertRaisesRegex(ClientError, "Redirect refused"):
            NoRedirect().redirect_request(Request("https://scanner.example.test/api/captures"), None, 302, "", {}, "https://attacker.example")
        for path in ["https://attacker.example", "//attacker.example/api/captures", "/camera", "/api/captures\r\n"]:
            with self.assertRaises(ClientError):
                self.client.request(path)
        for origin in ["http://scanner.example", "https://user:pass@scanner.example", "https://scanner.example/api", "https://scanner.example?next=bad"]:
            with self.assertRaises(ClientError):
                ScannerClient({"origin": origin})

    def test_connection_failure_has_a_distinct_retryable_type(self):
        self.client.opener.open = Mock(side_effect=URLError("synthetic outage"))
        with self.assertRaises(ScannerConnectionError):
            self.client.request("/api/processing/claim", b"{}")

    def test_request_identifies_with_explicit_user_agent(self):
        sent = []

        class Capture(BaseHandler):
            handler_order = 100  # Answer locally after urllib applies its default headers.

            def https_open(self, req):
                sent.append(req)
                return http_response(b"{}")

        self.client.opener = build_opener(NoRedirect(), Capture())
        self.assertEqual(self.client.request("/api/issues"), b"{}")
        agents = [value for name, value in sent[0].header_items() if name.lower() == "user-agent"]
        self.assertEqual(agents, [USER_AGENT])
        self.assertNotIn("Python-urllib", USER_AGENT)

    def test_read_retries_transient_server_error_without_replaying_writes(self):
        error = lambda code: HTTPError(self.client.origin + "/api/captures", code,
                                       "synthetic gateway error", {}, io.BytesIO(b"private response"))
        self.client.opener.open = Mock(side_effect=[error(500), error(503), http_response(b'{"ok":true}')])
        with patch("receipt_api.time.sleep") as sleep:
            self.assertEqual(self.client.request("/api/captures"), b'{"ok":true}')
        self.assertEqual(self.client.opener.open.call_count, 3)
        self.assertEqual([entry.args[0] for entry in sleep.call_args_list], [0.25, 0.5])

        self.client.opener.open = Mock(side_effect=error(500))
        with patch("receipt_api.time.sleep") as sleep:
            with self.assertRaisesRegex(ClientError, "HTTP 500"):
                self.client.request("/api/processing/claim", b"{}")
        self.client.opener.open.assert_called_once()
        sleep.assert_not_called()

        ray_error = HTTPError(self.client.origin + "/api/processing/claim", 503,
                              "synthetic gateway error", {"cf-ray": "1234567890abcdef-CPH"},
                              io.BytesIO(b"private response"))
        self.client.opener.open = Mock(side_effect=ray_error)
        with self.assertRaisesRegex(ClientError, r"HTTP 503 \(Ray 1234567890abcdef-CPH\)"):
            self.client.request("/api/processing/claim", b"{}")

        self.client.opener.open = Mock(side_effect=[error(500), error(500), error(500)])
        with patch("receipt_api.time.sleep") as sleep:
            with self.assertRaisesRegex(ClientError, "HTTP 500"):
                self.client.request("/api/captures")
        self.assertEqual(self.client.opener.open.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

        self.client.opener.open = Mock(side_effect=error(403))
        with patch("receipt_api.time.sleep") as sleep:
            with self.assertRaisesRegex(ClientError, "HTTP 403"):
                self.client.request("/api/captures")
        self.client.opener.open.assert_called_once()
        sleep.assert_not_called()

    def test_read_connection_recovery_is_bounded(self):
        self.client.opener.open = Mock(side_effect=[URLError("synthetic outage"), http_response(b"recovered")])
        with patch("receipt_api.time.sleep") as sleep:
            self.assertEqual(self.client.request("/api/captures"), b"recovered")
        self.assertEqual(self.client.opener.open.call_count, 2)
        sleep.assert_called_once_with(0.25)

        self.client.opener.open = Mock(side_effect=URLError("synthetic outage"))
        with patch("receipt_api.time.sleep") as sleep:
            with self.assertRaisesRegex(ScannerConnectionError, r"^Scanner connection failed;.*\(synthetic outage\)\.$"):
                self.client.request("/api/captures")
        self.assertEqual(self.client.opener.open.call_count, 3)
        self.assertEqual(sleep.call_count, 2)

    def test_http_errors_carry_status_and_the_scanner_reason_but_never_proxy_pages(self):
        def error(code, content_type, body):
            return HTTPError(self.client.origin + "/api/processing/claim", code, "synthetic",
                             {"Content-Type": content_type}, io.BytesIO(body))

        self.client.opener.open = Mock(side_effect=error(
            409, "application/json; charset=utf-8", b'{"detail":"Claim expired; reread the assignment."}'))
        with self.assertRaisesRegex(ScannerHTTPError, r"HTTP 409: Claim expired; reread the assignment\.;") as failure:
            self.client.request("/api/processing/claim", b"{}")
        self.assertEqual(failure.exception.status, 409)

        for content_type, body in (("text/html", b"<html>SENTINEL proxy page</html>"),
                                   ("application/json", b"SENTINEL not json"),
                                   ("application/json", b'{"detail": ["SENTINEL"]}')):
            self.client.opener.open = Mock(side_effect=error(403, content_type, body))
            with self.subTest(content_type=content_type, body=body):
                with self.assertRaisesRegex(ScannerHTTPError, r"^Scanner returned HTTP 403; 401/403") as failure:
                    self.client.request("/api/processing/claim", b"{}")
                self.assertNotIn("SENTINEL", str(failure.exception))

    def test_metadata_identity_and_symlinks_are_checked(self):
        self.client.get = Mock(return_value={**self.meta, "id": "wrong"})
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ClientError, "metadata"):
                self.client.original(self.id, directory)
            self.client.get = Mock(return_value=self.meta)
            link = Path(directory) / (self.id + "-" + self.sha + ".jpg")
            try:
                link.symlink_to(Path(directory) / "unrelated")
            except OSError as error:
                if os.name == "nt" and error.winerror == 1314:
                    self.skipTest("Windows symlink creation privilege is unavailable to this test process")
                raise
            with self.assertRaisesRegex(ClientError, "symlink"):
                self.client.original(self.id, directory)


    def ocr_fixture(self):
        return {"text": "Synthetic shop 12,34", "source": {"captureId": self.id, "sha256": self.sha, "pixels": [100,200], "sourcePixels": [100,200], "sourceCrop": [0,0,100,200], "geometryVersion": 1, "rectification": None, "region": dict(left=0,top=0,width=100,height=200), "rotation": 0},
                "provenance": {"engine": "PP-OCRv6"},
                "text_only_pdf_layers": [{"base64": "c3ludGhldGlj", "sha256": "f" * 64}]}

    def test_saved_ocr_skips_malformed_artifacts_without_images_or_inference(self):
        good = json.dumps(self.ocr_fixture()).encode()
        bodies = {hashlib.sha256(body).hexdigest(): body for body in (b'not JSON', b'\xff', good)}
        self.client.get = Mock(return_value={**self.meta, 'artifacts': [dict(kind='ocr', sha256=sha) for sha in bodies]})
        self.client.request = Mock(side_effect=lambda path: bodies[path.split('version=')[1]])
        self.client.original = Mock(side_effect=AssertionError('Saved OCR must not fetch pixels'))
        geometry = Mock(returncode=0, stdout=json.dumps(dict(pixels=[100, 200], crop=[0, 0, 100, 200])))
        with tempfile.TemporaryDirectory() as directory, patch('receipt_api.subprocess.run', return_value=geometry):
            result = self.client.saved_ocr(self.id, directory)
            self.assertEqual(result['ocr_sha256'], hashlib.sha256(good).hexdigest())
            self.assertNotIn('path', result)
        self.client.ocr_backend.run.assert_not_called()
        self.client.ocr_backend.preflight.assert_not_called()

    def test_saved_ocr_reuses_a_region_covering_the_scan_crop(self):
        body = json.dumps(self.ocr_fixture()).encode()
        sha = hashlib.sha256(body).hexdigest()
        self.client.get = Mock(return_value={**self.meta, 'artifacts': [dict(kind='ocr', sha256=sha)]})
        self.client.request = Mock(return_value=body)
        self.client.original = Mock(return_value=dict(capture_id=self.id, sha256=self.sha))
        geometry = Mock(returncode=0, stdout=json.dumps(dict(pixels=[100, 200], crop=[0, 0, 100, 200], rectification=None)))
        with tempfile.TemporaryDirectory() as directory, patch('receipt_api.subprocess.run', return_value=geometry):
            with self.assertRaisesRegex(ClientError, 'saved scan crop'):
                self.client.saved_ocr(self.id, directory, crop=[2, 2, 90, 180])
            self.assertEqual(self.client.saved_ocr(self.id, directory)['ocr_sha256'], sha)
        self.client.ocr_backend.run.assert_not_called()

    def test_saved_ocr_reconstructs_original_dimensions_from_rectification(self):
        rectification = dict(version=1, sourcePixels=[100, 200], outputPixels=[80, 160],
                             marginPixels=4, quad=[[10, 20], [90, 20], [90, 180], [10, 180]])
        value = self.ocr_fixture()
        value['source'].update(pixels=[80, 160], sourcePixels=[100, 200], sourceCrop=[0, 10, 100, 190], rectification=rectification,
                               region=dict(left=0, top=0, width=80, height=160))
        body = json.dumps(value).encode()
        sha = hashlib.sha256(body).hexdigest()
        self.client.get = Mock(return_value={**self.meta, 'manual_outline': None,
            'metadata': {'quality': {'quad': [[.1, .1], [.9, .1], [.9, .9], [.1, .9]]}},
            'artifacts': [dict(kind='ocr', sha256=sha)]})
        self.client.request = Mock(return_value=body)
        self.client.original = Mock(side_effect=AssertionError('Matching saved OCR must not fetch pixels'))
        layout = dict(pixels=[100, 200], crop=[0, 10, 100, 190], rectification=rectification)
        with tempfile.TemporaryDirectory() as directory, patch('receipt_api.subprocess.run',
                return_value=Mock(returncode=0, stdout=json.dumps(layout))) as run:
            result = self.client.saved_ocr(self.id, directory)
        self.assertEqual(result['ocr_sha256'], sha)
        self.assertEqual(json.loads(run.call_args.kwargs['input'])['pixels'], [100, 200])

    def test_saved_ocr_reuses_cropped_artifact_when_rectification_is_unavailable(self):
        value = self.ocr_fixture()
        value['source'].update(pixels=[820, 340], sourcePixels=[1000, 1600], sourceCrop=[90, 630, 910, 970],
                               region=dict(left=0, top=0, width=820, height=340))
        body = json.dumps(value).encode()
        sha = hashlib.sha256(body).hexdigest()
        quad = [[.1, .4], [.9, .4], [.4, .6], [.3, .6]]
        meta = {**self.meta, 'manual_outline': None,
                'metadata': {'sourcePixels': [1000, 1600], 'quality': {'quad': quad}},
                'artifacts': [dict(kind='ocr', sha256=sha)]}
        self.client.get = Mock(return_value=meta)
        self.client.request = Mock(return_value=body)
        layout = dict(pixels=[1000, 1600], crop=[90, 630, 910, 970], rectification=None)
        with tempfile.TemporaryDirectory() as directory, patch('receipt_api.subprocess.run',
                return_value=Mock(returncode=0, stdout=json.dumps(layout))) as run:
            result = self.client.saved_ocr(self.id, directory)
        self.assertEqual(result['ocr_sha256'], sha)
        self.assertEqual(json.loads(run.call_args.kwargs['input'])['pixels'], [1000, 1600])

    def test_saved_ocr_rejects_same_size_shifted_fallback_crop(self):
        value = self.ocr_fixture()
        value['source'].update(pixels=[820, 340], sourcePixels=[1000, 1600],
                               sourceCrop=[90, 630, 910, 970],
                               region=dict(left=0, top=0, width=820, height=340))
        body = json.dumps(value).encode()
        sha = hashlib.sha256(body).hexdigest()
        quad = [[.1, .4], [.9, .4], [.4, .6], [.3, .6]]
        meta = {**self.meta, 'manual_outline': None,
                'metadata': {'sourcePixels': [1000, 1600], 'quality': {'quad': quad}},
                'artifacts': [dict(kind='ocr', sha256=sha)]}
        self.client.get = Mock(return_value=meta)
        self.client.request = Mock(return_value=body)
        self.client.original = Mock(return_value={"capture_id": self.id, "path": "/synthetic/source.jpg", "sha256": self.sha})
        layout = dict(pixels=[1000, 1600], crop=[90, 646, 910, 986], rectification=None)
        with tempfile.TemporaryDirectory() as directory, patch('receipt_api.subprocess.run',
                return_value=Mock(returncode=0, stdout=json.dumps(layout))):
            self.client.source_layout = Mock(return_value=layout)
            with self.assertRaises(OCRRequired):
                self.client.saved_ocr(self.id, directory)

    def test_prepare_reuses_only_source_matched_ocr_and_skips_malformed_candidates(self):
        good = json.dumps(self.ocr_fixture()).encode()
        wrong = json.dumps({**self.ocr_fixture(), "source": {"captureId": self.id, "sha256": "0" * 64}}).encode()
        malformed = json.dumps({**self.ocr_fixture(), "text_only_pdf_layers": [1]}).encode()
        missing_text = self.ocr_fixture()
        del missing_text["text"]
        bodies = [b"broken JSON", b'{"source":null}', wrong, malformed, json.dumps(missing_text).encode(), good]
        hashed = {hashlib.sha256(body).hexdigest(): body for body in bodies}
        self.client.original = Mock(return_value={"capture_id": self.id, "path": "/synthetic/source.jpg", "sha256": self.sha})
        self.client.get = Mock(return_value={"artifacts": [{"kind": "ocr", "sha256": sha} for sha in hashed]})
        self.client.request = Mock(side_effect=lambda path: hashed[path.split("version=")[1]])
        with tempfile.TemporaryDirectory() as directory, patch("receipt_api.subprocess.run") as run:
            result = self.client.prepare(self.id, directory, allow_inference=False)
            self.assertEqual(Path(result["ocr_path"]).read_bytes(), good)
            self.assertEqual(result["ocr_sha256"], hashlib.sha256(good).hexdigest())
            run.assert_not_called()

    def test_prepare_reuses_inspected_original_without_another_download_or_write(self):
        ocr = json.dumps(self.ocr_fixture()).encode()
        sha = hashlib.sha256(ocr).hexdigest()
        self.client.get = Mock(return_value={**self.meta, 'artifacts': [dict(kind='ocr', sha256=sha)]})
        self.client.request = Mock(side_effect=lambda path: self.body if '/raw?' in path else ocr)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = self.client.original(self.id, root / 'originals')
            result = self.client.prepare(self.id, root / 'ocr', allow_inference=False,
                                         originals_directory=root / 'originals')
            self.assertTrue(result['cached'])
            self.assertEqual(result['path'], source['path'])
            self.assertEqual(len(list(root.rglob('*.jpg'))), 1)
            raw_requests = [item for item in self.client.request.call_args_list if '/raw?' in item.args[0]]
            self.assertEqual(len(raw_requests), 1)
            self.client.ocr_backend.run.assert_not_called()
            # Reuse must verify the stored bytes, never hide a corrupted original
            # by downloading a replacement or creating another cache entry.
            Path(source['path']).write_bytes(b'corrupted synthetic original')
            calls = self.client.request.call_count
            with self.assertRaisesRegex(ClientError, 'Original hash/size verification failed'):
                self.client.prepare(self.id, root / 'ocr', allow_inference=False,
                                    originals_directory=root / 'originals')
            self.assertEqual(self.client.request.call_count, calls)

    def test_prepare_generates_uploads_and_returns_the_verified_pinned_path(self):
        data = json.dumps(self.ocr_fixture()).encode()
        sha = hashlib.sha256(data).hexdigest()
        self.client.original = Mock(return_value={"capture_id": self.id, "path": "/synthetic/source.jpg", "sha256": self.sha})
        self.client.get = Mock(return_value={"artifacts": []})
        self.client.request = Mock(side_effect=lambda path, body=None: json.dumps({"sha256": sha}).encode() if body is not None else data)
        self.client.ocr_backend.run.side_effect = lambda manifest, output: Path(output).write_bytes(data)
        with tempfile.TemporaryDirectory() as directory, patch("receipt_api.subprocess.run", side_effect=AssertionError("No Tesseract fallback")):
            result = self.client.prepare(self.id, directory)
            self.assertEqual(Path(result["ocr_path"]).name, self.id + "-" + sha + ".ocr.json")
            self.assertEqual(Path(result["ocr_path"]).read_bytes(), data)
            self.assertEqual(self.client.request.call_count, 2)

    def test_missing_saved_ocr_requests_the_scan_crop_without_inference_or_upload(self):
        self.client.original = Mock(return_value={'capture_id': self.id, 'path': '/synthetic/source.jpg', 'sha256': self.sha})
        self.client.get = Mock(return_value={'artifacts': []})
        self.client.request = Mock()
        self.client.source_region.return_value = [1, 2, 90, 180]
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(OCRRequired) as raised:
                self.client.prepare(self.id, directory, crop=[1, 2, 90, 180], rotation=90, allow_inference=False)
        self.assertEqual(raised.exception.request, dict(origin=self.client.origin, capture_id=self.id,
            source_sha256=self.sha, crop=[1, 2, 90, 180], rotation=90))
        self.client.ocr_backend.run.assert_not_called()
        self.client.request.assert_not_called()

    def test_prepare_reruns_ocr_when_old_region_misses_part_of_scan_crop(self):
        old = self.ocr_fixture()
        old["source"].pop("geometryVersion")
        old["source"].pop("rectification")
        old["source"]["region"] = dict(left=20, top=20, width=60, height=150)
        new = self.ocr_fixture()
        new["source"]["pixels"] = [70, 150]
        new["source"]["sourceCrop"] = [10, 20, 80, 170]
        new["source"]["region"] = dict(left=0, top=0, width=70, height=150)
        old_bytes, new_bytes = json.dumps(old).encode(), json.dumps(new).encode()
        old_sha, new_sha = hashlib.sha256(old_bytes).hexdigest(), hashlib.sha256(new_bytes).hexdigest()
        self.client.original = Mock(return_value={"capture_id": self.id, "path": "/synthetic/source.jpg", "sha256": self.sha})
        self.client.source_region.return_value = [10, 20, 80, 170]
        self.client.get = Mock(return_value={"artifacts": [{"kind": "ocr", "sha256": old_sha}]})
        def request(path, body=None):
            return json.dumps({"sha256": new_sha}).encode() if body is not None else (old_bytes if old_sha in path else new_bytes)
        self.client.request = Mock(side_effect=request)
        def generate(manifest_path, output):
            manifest = json.loads(Path(manifest_path).read_text())
            self.assertEqual(manifest["crop"], [10,20,80,170])
            Path(output).write_bytes(new_bytes)
        self.client.ocr_backend.run.side_effect = generate
        with tempfile.TemporaryDirectory() as directory, patch("receipt_api.subprocess.run", side_effect=AssertionError("No Tesseract fallback")):
            result = self.client.prepare(self.id, directory, crop=[10,20,80,170])
            self.assertEqual(result["ocr_sha256"], new_sha)
            self.client.ocr_backend.run.assert_called_once()

    def test_prepare_requires_pp_before_reading_or_writing_receipts(self):
        self.client.ocr_backend = None
        self.client.get = Mock()
        with self.assertRaisesRegex(ClientError, "Tesseract is not a fallback"):
            self.client.prepare(self.id)
        self.client.get.assert_not_called()

    def test_tesseract_artifact_is_not_reused_for_pp(self):
        old = self.ocr_fixture()
        old["provenance"]["engine"] = "tesseract.js synthetic"
        data = json.dumps(self.ocr_fixture()).encode()
        legacy = json.dumps(old).encode()
        sha, old_sha = hashlib.sha256(data).hexdigest(), hashlib.sha256(legacy).hexdigest()
        self.client.original = Mock(return_value={"capture_id": self.id, "path": "/synthetic/source.jpg", "sha256": self.sha})
        self.client.get = Mock(return_value={"artifacts": [{"kind": "ocr", "sha256": old_sha}]})
        self.client.request = Mock(side_effect=lambda path, body=None: json.dumps({"sha256": sha}).encode() if body is not None else (legacy if old_sha in path else data))
        self.client.ocr_backend.run.side_effect = lambda manifest, output: Path(output).write_bytes(data)
        with tempfile.TemporaryDirectory() as directory:
            result = self.client.prepare(self.id, directory)
            self.assertEqual(result["ocr_sha256"], sha)
            self.client.ocr_backend.run.assert_called_once()

    def test_pdf_reused_sources_create_output_directory_without_preparing_again(self):
        page = dict(captureId=self.id, sha256=self.sha, rotation=0)
        quad = [[0.2, 0.1], [0.9, 0.2], [0.8, 0.9], [0.1, 0.8]]
        self.client.get = Mock(return_value={"document": dict(id=self.id, revision=3,
            filename="2026-01-01_synthetic.pdf", pages=[page])})
        self.client.prepare = Mock(side_effect=AssertionError("Reuse prepared sources"))
        self.client.original = Mock(return_value=dict(capture_id=self.id, sha256=self.sha, quad=quad))
        data = b"%PDF-synthetic-test-only"
        sha = hashlib.sha256(data).hexdigest()
        self.client.request = Mock(return_value=json.dumps(dict(sha256=sha, revision=3)).encode())
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source, ocr = root / "source.jpg", root / "ocr.json"
            source.write_bytes(b"synthetic source")
            ocr.write_bytes(b"{}")
            prepared = {self.id: dict(path=str(source), ocr_path=str(ocr), sha256=self.sha,
                ocr_sha256=hashlib.sha256(ocr.read_bytes()).hexdigest(), crop=[0,0,100,200], rotation=0)}
            def generate(args, **kwargs):
                manifest = json.loads(Path(args[-2]).read_text())
                self.assertEqual(manifest["pages"], [{**page, "crop": [0,0,100,200], "quad": quad,
                                                    "path": str(source), "ocr_path": str(ocr)}])
                Path(args[-1]).write_bytes(data)
                return Mock(returncode=0, stdout=json.dumps(dict(sha256=sha, pages=1,
                    layouts=[{**page, "pixels": [10, 20], "crop": [0,0,100,200]}])))
            with patch("receipt_api.subprocess.run", side_effect=generate):
                result = self.client.pdf(self.id, root / "new" / "pdf", prepared=prepared)
            self.assertEqual(Path(result["path"]).read_bytes(), data)
            self.client.prepare.assert_not_called()
            self.client.request.assert_called_once_with(f"/api/documents/{self.id}/pdf?revision=3", data, "application/pdf")

    def test_pdf_verifies_upload_without_redownloading_and_preserves_errors(self):
        self.client.get = Mock(return_value={"document": {"id": self.id, "revision": 3, "filename": "2026-01-01_synthetic.pdf", "pages": [{"captureId": self.id, "sha256": self.sha, "rotation": 0}]}})
        self.client.original = Mock(return_value=dict(capture_id=self.id, sha256=self.sha))
        self.client.prepare = Mock(return_value={"path": "/synthetic/source.jpg", "ocr_path": "/synthetic/ocr.json", "sha256": self.sha})
        data = b"%PDF-synthetic-test-only"
        sha = hashlib.sha256(data).hexdigest()
        def generate(args, **kwargs):
            Path(args[-1]).write_bytes(data)
            return Mock(returncode=0, stdout=json.dumps(dict(sha256=sha, pages=1,
                layouts=[dict(captureId=self.id, sha256=self.sha, pixels=[10, 20], crop=[0,0,100,200], rotation=0)])))
        self.client.request = Mock(side_effect=lambda path, body=None, content_type=None: json.dumps({"sha256": sha, "revision": 3, "filename": "2026-01-01_synthetic.pdf"}).encode() if body is not None else data)
        with tempfile.TemporaryDirectory() as directory, patch("receipt_api.subprocess.run", side_effect=generate):
            result = self.client.pdf(self.id, directory)
            self.assertEqual(Path(result["path"]).read_bytes(), data)
            self.assertEqual(result["sha256"], sha)
            self.assertIn("revision=3", self.client.request.call_args_list[0].args[0])
            self.client.request.assert_called_once_with(
                f"/api/documents/{self.id}/pdf?revision=3", data, "application/pdf")
            self.assertTrue(Path(result["path"]).is_absolute())
            for response, message in [
                    ({"sha256": "0" * 64, "revision": 3}, "checksum"),
                    ({"sha256": sha, "revision": 4}, "revision"),
                    ({"revision": 3}, "checksum"),
                    ({"sha256": sha}, "revision")]:
                with self.subTest(response=response):
                    self.client.request = Mock(return_value=json.dumps(response).encode())
                    before = set(Path(directory).glob("*.pdf"))
                    with self.assertRaisesRegex(ClientError, message):
                        self.client.pdf(self.id, directory)
                    self.client.request.assert_called_once()
                    retained = set(Path(directory).glob("*.pdf")) - before
                    self.assertEqual(len(retained), 1)
                    self.assertEqual(next(iter(retained)).read_bytes(), data)
            self.client.request = Mock(side_effect=ClientError("Scanner returned HTTP 409; reread revision."))
            intent = Mock()
            with self.assertRaisesRegex(ClientError, "409"):
                self.client.pdf(self.id, directory, before_upload=intent)
            intent.assert_called_once()
            self.assertEqual(intent.call_args.args[0]["sha256"], sha)
            self.assertEqual(Path(intent.call_args.args[0]["path"]).read_bytes(), data)
            self.client.request.reset_mock()
            with self.assertRaisesRegex(OSError, "journal unavailable"):
                self.client.pdf(self.id, directory, before_upload=Mock(side_effect=OSError("journal unavailable")))
            self.client.request.assert_not_called()


class LostConnectionTests(unittest.TestCase):
    """Uses a real local server: urllib raises several unrelated types for a lost response."""

    CONNECTION_LOST = b""
    OK = b"HTTP/1.1 200 OK\r\nContent-Length: 12\r\n\r\n{\"ok\": true}"
    LOST_RESPONSES = {
        "closed before responding": CONNECTION_LOST,
        "garbled status line": b"private-proxy-response\r\n\r\n",
        "unsupported protocol": b"HTTP/2.0-private-proxy-response 200 OK\r\n\r\n",
        "oversized status line": b"x" * 65537 + b"\r\n\r\n",
        "too many headers": b"HTTP/1.1 200 OK\r\n" + b"X-Test: a\r\n" * 101 + b"\r\n",
        "sized body cut short": b"HTTP/1.1 200 OK\r\nContent-Length: 12\r\n\r\n{\"ok\"",
        "chunked body cut short": b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nc\r\n{\"ok\"",
    }

    def serve(self, *replies):
        """Answer each request with the next raw reply, then close its connection."""
        remaining, received = list(replies), []

        class Handler(BaseHTTPRequestHandler):
            def reply(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                received.append(self.command)
                self.wfile.write(remaining.pop(0))
                self.close_connection = True

            do_GET = do_POST = reply

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        client = ScannerClient({"origin": "https://scanner.example.test", "sites_token": "synthetic-sites",
                                "processing_token": "rsc_" + "s" * 43})
        client.origin = f"http://127.0.0.1:{server.server_port}"
        client.opener = build_opener(ProxyHandler({}), NoRedirect())
        return client, received

    def test_reads_recover_from_a_lost_or_truncated_response(self):
        for name, lost in self.LOST_RESPONSES.items():
            with self.subTest(name), patch("receipt_api.time.sleep"):
                client, received = self.serve(lost, self.OK)
                self.assertEqual(client.get("/api/captures"), {"ok": True})
                self.assertEqual(received, ["GET", "GET"])

    def test_exhausted_reads_report_the_failure_without_response_text(self):
        for name, lost in self.LOST_RESPONSES.items():
            with self.subTest(name), patch("receipt_api.time.sleep"):
                client, received = self.serve(lost, lost, lost)
                with self.assertRaises(ScannerConnectionError) as failure:
                    client.get("/api/captures")
                self.assertNotIn("private-proxy-response", str(failure.exception))
                self.assertEqual(received, ["GET"] * 3)

    def test_a_lost_write_response_is_reported_as_unknown_and_never_replayed(self):
        for name, lost in self.LOST_RESPONSES.items():
            with self.subTest(name):
                client, received = self.serve(lost, self.OK)
                with self.assertRaises(ScannerConnectionError) as failure:
                    client.request("/api/processing/claim", b"{}")
                self.assertNotIn("private-proxy-response", str(failure.exception))
                self.assertEqual(received, ["POST"])

    def test_an_http_error_keeps_its_status_when_its_explanation_is_cut_short(self):
        client, _ = self.serve(b"HTTP/1.1 409 Conflict\r\nContent-Type: application/json\r\n"
                               b"Transfer-Encoding: chunked\r\n\r\nff\r\n{\"detail\"")
        with self.assertRaises(ScannerHTTPError) as failure:
            client.request("/api/processing/claim", b"{}")
        self.assertEqual(failure.exception.status, 409)


if __name__ == "__main__":
    unittest.main()
