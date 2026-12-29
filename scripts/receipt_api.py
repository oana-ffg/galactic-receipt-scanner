#!/usr/bin/env python3
"""Private scanner API client. No model calls; credentials never enter command arguments."""
import argparse
from datetime import datetime, timezone
import hashlib
from http.client import HTTPException, IncompleteRead
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import traceback
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}\Z")
SHA = re.compile(r"[0-9a-f]{64}\Z")
LIMIT = 32 * 1024 * 1024
AUTO_CROP = object()
CREDENTIAL_PROVIDER_TIMEOUT = 30
# Cloudflare in front of ChatGPT Sites rejects authenticated requests carrying
# urllib's default "Python-urllib/3.x" agent (Error 1010), so identify explicitly.
USER_AGENT = "Galactic-Receipt-Scanner-Client/1"
# Credentials only: scanner tokens, bearer values and values of *token fields. IDs,
# hashes and paths stay readable because diagnosing a failure depends on them.
SECRETS = (
    (re.compile(r"rsc_[A-Za-z0-9_-]+"), "[redacted]"),
    (re.compile(r"(?i)(bearer\s+)\S+"), r"\1[redacted]"),
    (re.compile(r"""(?i)(["']?[a-z_]*token["']?\s*[:=]\s*["']?)[^\s"',}]+"""), r"\1[redacted]"),
)


def redact_secrets(text):
    for pattern, replacement in SECRETS:
        text = pattern.sub(replacement, text)
    return text


class ClientError(Exception):
    pass


class ScannerConnectionError(ClientError):
    """The request outcome is unknown because the scanner connection failed."""


class ScannerHTTPError(ClientError):
    """The scanner answered with an HTTP error status."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class OCRRequired(ClientError):
    """No saved PP artifact matches the verified source and requested layout."""

    def __init__(self, origin, source):
        super().__init__('Matching saved PP OCR is required.')
        self.request = dict(origin=origin, capture_id=source['capture_id'],
                            source_sha256=source['sha256'], crop=source['crop'], rotation=source['rotation'])


class SavedPPArtifacts:
    """Match stored PP-OCRv6 artifacts without providing an inference runtime."""

    engine = "PP-OCRv6"


def scanner_error_detail(response):
    """Return the scanner Worker's own error message, never a proxy page or payload."""
    content_type = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if content_type != "application/json":
        return ""
    try:
        body = json.loads(response.read(16384))
    except (OSError, HTTPException, ValueError, UnicodeError):
        return ""
    finally:
        response.close()
    detail = body.get("detail") if isinstance(body, dict) else None
    return diagnostic_text(detail, 300) if isinstance(detail, str) else ""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ClientError("Redirect refused; check the Site address and credentials.")


def artifact_directory(path):
    """Keep the prepared workspace ACL on Windows; restrict POSIX caches to the owner."""
    # On Windows, 0700 replaces inherited ACLs and excludes the sandbox image viewer.
    # Artifact parents must already be private, authorized workspace directories.
    # Credentials use separate storage and must not use this helper.
    Path(path).mkdir(parents=True, exist_ok=True, mode=0o777 if os.name == "nt" else 0o700)


def write_new_file(target, body):
    """Publish verified bytes atomically without replacing any existing file."""
    fd, temporary = tempfile.mkstemp(prefix=".download-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(body)
        os.link(temporary, target)
    finally:
        os.unlink(temporary)


def diagnostic_text(value, limit=600):
    """Bound external diagnostic text for reports, with credentials removed."""
    if isinstance(value, bytes):
        value = value[-4 * limit:].decode("utf-8", "replace")
    return " ".join(redact_secrets(value).split())[-limit:]


def failure_report(error, directory, label):
    """Describe a failure completely enough to fix it without reproducing it.

    The report states the actual exception message, with only credentials removed.
    The full traceback is written to a diagnostic file in DIRECTORY, an ignored `.local/`
    location owned by the caller, to keep reports short; the report names that file.
    """
    directory = Path(directory)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    target = directory / f"{stamp}-{label}-{os.urandom(4).hex()}.json"
    message = diagnostic_text(str(error)) or type(error).__name__
    report = {"error": message, "error_type": type(error).__name__}
    evidence = {
        "recorded_at": datetime.now(timezone.utc).isoformat(),
        "label": label,
        **report,
        "traceback": redact_secrets("".join(
            traceback.format_exception(type(error), error, error.__traceback__))),
    }
    try:
        artifact_directory(directory)
        write_new_file(target, json.dumps(evidence, indent=2).encode())
    except OSError as failure:
        # Report the lost traceback alongside the original failure instead of replacing it.
        return {**report, "diagnostic_unavailable": f"{type(failure).__name__}: {failure}"}
    return {**report, "diagnostic_file": str(target)}


def provider_credentials(command):
    """Run a secret-manager command and explain exactly why it failed.

    Only the provider's stdout carries the secret and it never appears in an error.
    Its stderr is diagnostic output, reported bounded with credentials removed.
    """
    name = Path(command[0]).name
    try:
        result = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, timeout=CREDENTIAL_PROVIDER_TIMEOUT, check=False)
    except FileNotFoundError:
        raise ClientError(f"Credential provider executable was not found: {command[0]}. Configure its absolute "
                          "path; scheduled tasks often run without the login shell's PATH.") from None
    except subprocess.TimeoutExpired as error:
        stderr = diagnostic_text(error.stderr or b"")
        raise ClientError(f"Credential provider {name} did not finish within {CREDENTIAL_PROVIDER_TIMEOUT} seconds; "
                          "it may be waiting for an interactive passphrase or unlock prompt."
                          + (f" Its error output: {stderr}" if stderr else "")) from None
    except OSError as error:
        raise ClientError(f"Credential provider {name} could not start: "
                          f"{error.strerror or type(error).__name__} (errno {error.errno}).") from None
    stderr = diagnostic_text(result.stderr)
    if result.returncode:
        raise ClientError(f"Credential provider {name} exited with status {result.returncode}: "
                          + (stderr or "it wrote no error output."))
    if not result.stdout.strip():
        raise ClientError(f"Credential provider {name} returned no secret."
                          + (f" Its error output: {stderr}" if stderr else ""))
    if len(result.stdout) > 16384:
        raise ClientError(f"Credential provider {name} returned {len(result.stdout)} bytes; "
                          "the credential bundle must be at most 16384 bytes.")
    try:
        text = result.stdout.decode("utf-8")
    except UnicodeDecodeError:
        raise ClientError(f"Credential provider {name} returned output that is not UTF-8 text.") from None
    try:
        value = json.loads(text)
    except ValueError as error:
        # JSONDecodeError positions identify the problem without quoting the secret.
        raise ClientError(f"Credential provider {name} returned output that is not JSON "
                          f"({error.msg} at line {error.lineno}, column {error.colno}). It must print "
                          "the complete stored JSON bundle unchanged.") from None
    if not isinstance(value, dict):
        raise ClientError(f"Credential provider {name} returned a JSON {type(value).__name__}; "
                          "the credential bundle must be a JSON object.")
    return value


def credentials(config_path, from_stdin=False):
    if from_stdin:
        value = json.loads(sys.stdin.read(16384))
    else:
        config_path = Path(config_path)
        if (config_path.is_symlink() or not config_path.is_file()
                or (os.name != 'nt' and config_path.stat().st_mode & 0o077)):
            raise ClientError("Credential configuration must be a private regular file.")
        config = json.loads(config_path.read_text())
        filename = config.get("credential_file")
        command = config.get("credential_command")
        if isinstance(filename, str) and command is None:
            if not Path(filename).is_absolute():
                raise ClientError("Credential file must be absolute.")
            credential_path = Path(filename)
            if (credential_path.is_symlink() or not credential_path.is_file()
                    or (os.name != 'nt' and credential_path.stat().st_mode & 0o077)):
                raise ClientError("Credentials must be stored in a private regular file.")
            value = json.loads(credential_path.read_text())
        elif filename is None and isinstance(command, list) and 1 <= len(command) <= 16 \
                and all(isinstance(part, str) and part and "\x00" not in part for part in command):
            value = provider_credentials(command)
        else:
            raise ClientError("Configure exactly one private credential file or credential provider command.")
        if not isinstance(value, dict):
            raise ClientError("Credential file must contain a JSON object.")
        if value.get("origin") != config.get("origin"):
            raise ClientError(f"Credential origin {value.get('origin')!r} differs from the configured Site "
                              f"{config.get('origin')!r}.")
        if "processing_session" in config:
            value = {**value, "processing_session": config["processing_session"]}
    return value


def matches_ocr(value, capture_id, source_sha):
    if not isinstance(value, dict):
        return False
    source, provenance = value.get("source"), value.get("provenance")
    return (isinstance(source, dict) and isinstance(provenance, dict)
            and source.get("captureId") == capture_id and source.get("sha256") == source_sha
            and isinstance(provenance.get("engine"), str) and
                (provenance["engine"].startswith("tesseract.js") or provenance["engine"] == "PP-OCRv6")
            and isinstance(value.get("text"), str)
            and isinstance(value.get("text_only_pdf_layers"), list) and bool(value["text_only_pdf_layers"])
            and all(isinstance(layer, dict) and isinstance(layer.get("base64"), str) and bool(layer["base64"])
                    and isinstance(layer.get("sha256"), str) and SHA.fullmatch(layer["sha256"])
                    for layer in value["text_only_pdf_layers"]))


def matches_prepared_ocr(value, capture_id, source_sha, layout, backend, rotation):
    if not matches_ocr(value, capture_id, source_sha):
        return False
    engine = value["provenance"]["engine"]
    source = value["source"]
    expected = (layout.get("rectification") or {}).get("outputPixels")
    if expected is None:
        crop = layout["crop"]
        expected = [crop[2] - crop[0], crop[3] - crop[1]]
    region = source.get("region") or {}
    return (backend is not None and engine == backend.engine
            and source.get("geometryVersion") == 1
            and source.get("sourcePixels") == layout.get("pixels")
            and source.get("sourceCrop") == layout.get("crop")
            and source.get("rectification") == layout.get("rectification")
            and source.get("rotation") == rotation
            and source.get("pixels") == expected
            and region == {"left": 0, "top": 0, "width": expected[0], "height": expected[1]})


class ScannerClient:
    def __init__(self, value):
        self.origin = value.get("origin", "")
        url = urlsplit(self.origin)
        if (url.scheme != "https" or not url.hostname or url.username or url.password
                or url.path or url.query or url.fragment):
            raise ClientError("Credentials require an exact HTTPS origin without a trailing slash.")
        self.sites_token = value.get("sites_token", "")
        self.processing_token = value.get("processing_token", "")
        if (not isinstance(self.sites_token, str) or not self.sites_token
                or any(c.isspace() for c in self.sites_token)
                or not re.fullmatch(r"rsc_[A-Za-z0-9_-]{43}", self.processing_token)):
            raise ClientError("Invalid scanner credential format.")
        self.processing_session = value.get("processing_session")
        if self.processing_session is not None and (not isinstance(self.processing_session, str) or not UUID.fullmatch(self.processing_session)):
            raise ClientError("Processing session must be a UUID.")
        self.opener = build_opener(NoRedirect())
        self.ocr_backend = None
        self.node = "node"

    def configure_ppocr(self, profile_path):
        """Bind prepared PP and Node runtimes to this client's existing destination."""
        profile_path = Path(profile_path)
        if not profile_path.is_absolute() or profile_path.is_symlink() or profile_path.is_junction() or not profile_path.is_file():
            raise ClientError("Use a prepared regular PP worker profile.")
        profile = json.loads(profile_path.read_text(encoding="utf-8"))
        repo = Path(__file__).resolve().parent.parent
        if not isinstance(profile, dict):
            raise ClientError("Use a prepared PP worker profile object.")
        repository = profile.get("repository")
        if (profile.get("origin") != self.origin or not isinstance(repository, str)
                or not Path(repository).is_absolute() or Path(repository).resolve() != repo
                or Path(repository).is_symlink() or Path(repository).is_junction()):
            raise ClientError("PP profile must match the configured scanner and checkout.")
        if not isinstance(profile.get("node"), str):
            raise ClientError("PP profile needs the prepared absolute Node executable.")
        node = Path(profile["node"])
        if (not node.is_absolute() or not node.is_file() or node.is_symlink() or node.is_junction()
                or node.name.lower() not in {"node", "node.exe"}):
            raise ClientError("PP profile needs the prepared absolute Node executable.")
        if not isinstance(profile.get("ppocr"), dict):
            raise ClientError("Configure PP-OCRv6 before processing; Tesseract is not a fallback.")
        from receipt_ppocr import PPBackend
        self.ocr_backend = PPBackend(profile_path, profile["ppocr"])
        self.node = str(node)

    def configure_saved_ppocr(self, profile_path):
        """Bind a saved-PP consumer profile that can never run OCR inference."""
        profile_path = Path(profile_path)
        if (not profile_path.is_absolute() or profile_path.is_symlink()
                or profile_path.is_junction() or not profile_path.is_file()):
            raise ClientError("Use a prepared regular saved-PP worker profile.")
        profile = json.loads(profile_path.read_text(encoding="utf-8"))
        repo = Path(__file__).resolve().parent.parent
        if not isinstance(profile, dict):
            raise ClientError("Use a prepared saved-PP worker profile object.")
        repository = profile.get("repository")
        if (profile.get("origin") != self.origin or not isinstance(repository, str)
                or not Path(repository).is_absolute() or Path(repository).resolve() != repo
                or Path(repository).is_symlink() or Path(repository).is_junction()
                or profile.get("confirmation_provider") != "ppocr"
                or "ppocr" in profile):
            raise ClientError("Saved-PP profile must match this scanner and contain no OCR runtime.")
        node_value = profile.get("node")
        if not isinstance(node_value, str):
            raise ClientError("Saved-PP profile needs the prepared absolute Node executable.")
        node = Path(node_value)
        if (not node.is_absolute() or not node.is_file() or node.is_symlink()
                or node.is_junction() or node.name.lower() not in {"node", "node.exe"}):
            raise ClientError("Saved-PP profile needs the prepared absolute Node executable.")
        self.ocr_backend = SavedPPArtifacts()
        self.node = str(node)

    def request(self, path, data=None, content_type="application/json"):
        if (not path.startswith("/api/") or urlsplit(path).netloc or "#" in path
                or "\\" in path or any(c in path for c in "\r\n")):
            raise ClientError("Expected a relative scanner API path.")
        headers = {
            "OAI-Sites-Authorization": "Bearer " + self.sites_token,
            "Authorization": "Bearer " + self.processing_token,
            "Cache-Control": "no-store",
            "Content-Type": content_type,
            "User-Agent": USER_AGENT,
        }
        if self.processing_session is not None:
            headers["X-Processing-Session"] = self.processing_session
        req = Request(self.origin + path, data=data, headers=headers)
        # Reads can safely recover from a brief gateway failure. Never replay a
        # write here: its outcome may be unknown and the caller owns recovery.
        attempts = 3 if data is None else 1
        for attempt in range(attempts):
            try:
                with self.opener.open(req, timeout=90) as response:
                    body = response.read(LIMIT + 1)
                    if len(body) > LIMIT:
                        raise ClientError("Response exceeds the client size limit.")
                    if response.length:  # A bounded read does not report a body that ended early.
                        raise IncompleteRead(body, response.length)
                    return body
            except HTTPError as exc:
                if data is None and exc.code in {500, 502, 503, 504} and attempt < attempts - 1:
                    exc.close()
                    time.sleep(0.25 * (2 ** attempt))
                    continue
                # Do not echo proxy HTML, URLs, request headers, or financial payloads.
                ray = exc.headers.get("cf-ray", "")
                reference = f" (Ray {ray})" if re.fullmatch(r"[0-9a-f]{16}(?:-[A-Z]{3})?", ray) else ""
                detail = scanner_error_detail(exc)
                raise ScannerHTTPError(exc.code, f"Scanner returned HTTP {exc.code}{reference}"
                                  + (f": {detail}" if detail else "")
                                  + "; 401/403 means access denied, 409 requires rereading the current revision.") from None
            except (OSError, HTTPException) as exc:
                # urllib wraps only failures to send in URLError. A connection lost while
                # waiting for or reading the response arrives as one of the other types.
                if data is None and attempt < attempts - 1:
                    time.sleep(0.25 * (2 ** attempt))
                    continue
                cause = exc.reason if isinstance(exc, URLError) else exc
                # HTTP parser exceptions can include raw response text.
                reason = type(cause).__name__ if isinstance(cause, HTTPException) else diagnostic_text(str(cause), 200)
                advice = "check connectivity and retry" if data is None else "verify the write outcome before retrying"
                raise ScannerConnectionError(f"Scanner connection failed; {advice} ({reason or type(exc).__name__}).") from None

    def get(self, path):
        try:
            return json.loads(self.request(path))
        except (ValueError, UnicodeError):
            raise ClientError("Expected scanner JSON; verify authentication and endpoint.") from None

    def file(self, path, sha, destination):
        if not SHA.fullmatch(sha):
            raise ClientError("An expected artifact SHA-256 is required.")
        target = Path(destination)
        if target.is_symlink():
            raise ClientError("Artifact destination must not be a symlink.")
        cached = target.exists()
        body = target.read_bytes() if cached else self.request(path)
        if hashlib.sha256(body).hexdigest() != sha:
            raise ClientError("Artifact hash verification failed; existing files were preserved.")
        artifact_directory(target.parent)
        if not cached:
            write_new_file(target, body)
        return {"path": str(target.absolute()), "sha256": sha, "bytes": len(body), "cached": cached}

    def original(self, capture_id, directory, metadata=None):
        if not UUID.fullmatch(capture_id):
            raise ClientError("Invalid capture ID.")
        meta = metadata if metadata is not None else self.get("/api/captures/" + capture_id)
        sha = meta.get("sha256", "")
        size = meta.get("bytes")
        if (meta.get("id") != capture_id or not SHA.fullmatch(sha)
                or not isinstance(size, int) or isinstance(size, bool) or not 0 < size <= LIMIT):
            raise ClientError("Invalid source metadata.")
        suffix = {"image/jpeg": ".jpg", "image/png": ".png"}.get(meta.get("content_type"))
        if not suffix:
            raise ClientError("Unsupported original image type.")
        directory = Path(directory)
        if directory.is_symlink():
            raise ClientError("Image cache must not be a symlink.")
        artifact_directory(directory)
        target = directory / (capture_id + "-" + sha + suffix)
        if target.is_symlink():
            raise ClientError("Cached original must not be a symlink.")
        cached = target.exists()
        body = target.read_bytes() if cached else self.request(f"/api/files/{capture_id}/raw?version={sha}")
        if len(body) != size or hashlib.sha256(body).hexdigest() != sha:
            raise ClientError("Original hash/size verification failed; existing files were preserved.")
        if not cached:
            write_new_file(target, body)
        outline = meta.get("manual_outline")
        if outline and outline.get("source_sha256") != sha:
            raise ClientError("Manual outline does not match the original checksum.")
        return {"capture_id": capture_id, "path": str(target.absolute()), "sha256": sha,
                "bytes": size, "scanned_at": meta.get("created_at"), "cached": cached,
                "quad": outline["quad"] if outline else ((meta.get("metadata") or {}).get("quality") or {}).get("quad")}


    def image_pdf(self, pages, directory):
        """Build a private pixel-only document preview with the production PDF layout."""
        root = Path(directory)
        artifact_directory(root)
        stem = root / ("preview-" + os.urandom(8).hex())
        manifest, output = stem.with_suffix(".pages.json"), stem.with_suffix(".pdf")
        write_new_file(manifest, json.dumps({"mode": "image-only", "pages": pages}).encode("utf-8"))
        result = subprocess.run([self.node, "scripts/receipt_pdf.mjs", str(manifest), str(output)],
                                capture_output=True, timeout=180)
        if result.returncode:
            raise ClientError("Pixel-only PDF preview failed; preserve the source layout.")
        value = json.loads(result.stdout)
        if value["sha256"] != hashlib.sha256(output.read_bytes()).hexdigest() or value["pages"] != len(pages):
            raise ClientError("Pixel-only PDF preview does not match the requested pages.")
        return value

    def source_region(self, source, directory):
        """Resolve default OCR bounds through the shared detector geometry, without OCR."""
        return self.source_layout(source, directory)["crop"]

    def source_layout(self, source, directory):
        """Resolve crop and versioned perspective geometry through the shared JS implementation."""
        stem = Path(directory) / ("source-layout-" + os.urandom(8).hex())
        manifest, output = stem.with_suffix(".source.json"), stem.with_suffix(".json")
        write_new_file(manifest, json.dumps(source).encode("utf-8"))
        result = subprocess.run([self.node, "scripts/receipt_ocr.mjs", str(manifest), str(output), "--layout-only"],
                                capture_output=True, timeout=60)
        if result.returncode:
            raise ClientError("Could not resolve source dimensions and detected OCR region.")
        return json.loads(output.read_text(encoding="utf-8"))

    def saved_ocr(self, capture_id, directory, *, crop=AUTO_CROP, rotation=0):
        """Read source/layout-pinned saved PP without image retrieval or model startup."""
        if not UUID.fullmatch(capture_id) or rotation not in (0, 90, 180, 270):
            raise ClientError("Invalid OCR source or rotation.")
        meta = self.get("/api/captures/" + capture_id)
        sha = meta.get("sha256", "")
        if meta.get("id") != capture_id or not SHA.fullmatch(sha):
            raise ClientError("Invalid OCR source metadata.")
        outline = meta.get("manual_outline")
        if outline and outline.get("source_sha256") != sha:
            raise ClientError("Manual outline does not match the source checksum.")
        quad = outline["quad"] if outline else ((meta.get("metadata") or {}).get("quality") or {}).get("quad")
        root = Path(directory)
        artifact_directory(root)
        for artifact in meta.get("artifacts", []):
            digest = artifact.get("sha256", "")
            if artifact.get("kind") != "ocr" or not SHA.fullmatch(digest):
                continue
            pinned = self.file(f"/api/files/{capture_id}/ocr?version={digest}", digest, root / (capture_id + "-" + digest + ".ocr.json"))
            try:
                value = json.loads(Path(pinned["path"]).read_text(encoding="utf-8"))
            except (ValueError, UnicodeError):
                continue
            if not matches_ocr(value, capture_id, sha):
                continue
            source = value["source"]
            rectification = source.get("rectification") or {}
            metadata_pixels = (meta.get("metadata") or {}).get("sourcePixels")
            source_pixels = (metadata_pixels or source.get("sourcePixels")
                             or rectification.get("sourcePixels") or source.get("pixels"))
            if (source.get("sourcePixels") is not None and metadata_pixels is not None
                    and source.get("sourcePixels") != metadata_pixels):
                continue
            geometry = dict(pixels=source_pixels, quad=quad)
            result = subprocess.run([self.node, "scripts/receipt_layout.mjs"], input=json.dumps(geometry),
                                    text=True, encoding="utf-8", capture_output=True, timeout=30)
            if result.returncode:
                raise ClientError("Saved OCR has invalid source dimensions or crop.")
            layout = json.loads(result.stdout)
            if crop is not AUTO_CROP and crop != layout["crop"]:
                raise ClientError("OCR crop must equal the saved scan crop.")
            if matches_prepared_ocr(
                    value, capture_id, sha, layout, self.ocr_backend, rotation):
                return dict(capture_id=capture_id, sha256=sha, crop=layout["crop"], pixels=layout["pixels"],
                            rotation=rotation, ocr_path=pinned["path"], ocr_sha256=digest)
        # A missing artifact needs a precise source/layout request for the OCR job.
        source = self.original(capture_id, root / "originals", metadata=meta)
        layout = self.source_layout(source, root)
        source["sourcePixels"] = layout["pixels"]
        source["crop"] = layout["crop"]
        source["geometry"] = layout.get("rectification")
        if crop is not AUTO_CROP and crop != source["crop"]:
            raise ClientError("OCR crop must equal the saved scan crop.")
        source["rotation"] = rotation
        raise OCRRequired(self.origin, source)

    def prepare(self, capture_id, directory=".local/receipt-api", *, crop=AUTO_CROP, rotation=0, allow_inference=True,
                originals_directory=None):
        """Verify an original and reuse or run prepared PP OCR, returning references."""
        if self.ocr_backend is None or self.ocr_backend.engine != "PP-OCRv6":
            raise ClientError("Configure PP-OCRv6 before processing; Tesseract is not a fallback.")
        if not UUID.fullmatch(capture_id):
            raise ClientError("Invalid capture ID.")
        root = Path(directory)
        meta = self.get("/api/captures/" + capture_id)
        # Callers that already inspected the pixels can share that cache. original()
        # still verifies fresh metadata, byte length and SHA-256 on every reuse.
        original = self.original(capture_id, originals_directory if originals_directory is not None else root / "originals",
                                 metadata=meta)
        artifact_directory(root)
        layout = self.source_layout(original, root)
        if crop is not AUTO_CROP and crop != layout["crop"]:
            raise ClientError("OCR crop must equal the saved scan crop.")
        original["sourcePixels"] = layout["pixels"]
        original["crop"] = layout["crop"]
        original["geometry"] = layout.get("rectification")
        if rotation not in (0, 90, 180, 270):
            raise ClientError("Invalid OCR rotation.")
        original["rotation"] = rotation
        for artifact in meta.get("artifacts", []):
            if artifact.get("kind") != "ocr":
                continue
            sha = artifact.get("sha256", "")
            if not SHA.fullmatch(sha):
                continue
            destination = root / (capture_id + "-" + sha + ".ocr.json")
            self.file(f"/api/files/{capture_id}/ocr?version={sha}", sha, destination)
            try:
                value = json.loads(destination.read_text())
            except (ValueError, UnicodeError):
                continue
            if matches_prepared_ocr(value, capture_id, original["sha256"], layout, self.ocr_backend, rotation):
                return {**original, "ocr_path": str(destination.absolute()), "ocr_sha256": sha}
        if not allow_inference or not hasattr(self.ocr_backend, "run"):
            raise OCRRequired(self.origin, original)
        run = root / (capture_id + "-" + os.urandom(8).hex())
        manifest = run.with_suffix(".source.json")
        output = run.with_suffix(".ocr.json")
        write_new_file(manifest, json.dumps(original).encode())
        self.ocr_backend.run(manifest, output)
        data = output.read_bytes()
        if not matches_prepared_ocr(json.loads(data), capture_id, original["sha256"], layout, self.ocr_backend, rotation):
            raise ClientError("Generated OCR does not match the verified source.")
        if len(data) > 1024 * 1024:
            raise ClientError("OCR artifact exceeds 1 MB; preserve the local result for review.")
        result = json.loads(self.request(f"/api/captures/{capture_id}/artifacts/ocr", data))
        sha = hashlib.sha256(data).hexdigest()
        if result.get("sha256") != sha:
            raise ClientError("Stored OCR checksum mismatch.")
        pinned = self.file(f"/api/files/{capture_id}/ocr?version={sha}", sha, root / (capture_id + "-" + sha + ".ocr.json"))
        return {**original, "ocr_path": pinned["path"], "ocr_sha256": sha}

    def pdf(self, document_id, directory=".local/receipt-api", before_upload=None, *, prepared=None,
            allow_inference=False):
        if not UUID.fullmatch(document_id):
            raise ClientError("Invalid document ID.")
        document = self.get("/api/documents/" + document_id)["document"]
        if not document.get("filename") or document.get("mergedInto") or document.get("duplicateOf"):
            raise ClientError("This document needs a supported date/vendor and retained pages before PDF export.")
        root = Path(directory)
        pages = []
        for page in document["pages"]:
            original = self.original(page["captureId"], root / "originals")
            if original["sha256"] != page["sha256"]:
                raise ClientError("Document source hash mismatch.")
            crop = self.source_region(original, root)
            source = (prepared or {}).get(page["captureId"])
            if source is None:
                source = self.prepare(page["captureId"], directory, crop=crop,
                                      rotation=page["rotation"], allow_inference=allow_inference)
            elif (source.get("crop") != crop or source.get("rotation") != page["rotation"]
                  or hashlib.sha256(Path(source["ocr_path"]).read_bytes()).hexdigest() != source["ocr_sha256"]):
                raise ClientError("Prepared OCR differs from the frozen source/layout.")
            pages.append({**page, "crop": crop, "quad": original.get("quad"),
                          "path": source["path"], "ocr_path": source["ocr_path"]})
        artifact_directory(root)
        run = root / (document_id + "-" + str(document["revision"]) + "-" + os.urandom(8).hex())
        manifest, output = run.with_suffix(".pages.json"), run.with_suffix(".pdf")
        write_new_file(manifest, json.dumps({"pages": pages}).encode())
        process = subprocess.run([self.node, "scripts/receipt_pdf.mjs", str(manifest), str(output)], capture_output=True, timeout=180)
        if process.returncode:
            raise ClientError("Searchable PDF generation failed; retain its sources and inspect the local layout/runtime.")
        data = output.read_bytes()
        sha = hashlib.sha256(data).hexdigest()
        generated = json.loads(process.stdout)
        if (generated["sha256"] != sha or generated["pages"] != len(pages)
                or generated["layouts"] != [{"captureId": p["captureId"], "sha256": p["sha256"],
                    "pixels": generated["layouts"][i]["pixels"], "crop": p["crop"], "rotation": p["rotation"]}
                    for i, p in enumerate(pages)]):
            raise ClientError("Generated PDF differs from the saved ordered source layout.")
        if before_upload is not None:
            before_upload({"path": str(output.absolute()), "sha256": sha, "revision": document["revision"],
                           "filename": document["filename"], "pages": len(pages), "searchable": True})
        result = json.loads(self.request(f"/api/documents/{document_id}/pdf?revision={document['revision']}", data, "application/pdf"))
        if result.get("sha256") != sha:
            raise ClientError("PDF upload checksum mismatch.")
        if result.get("revision") != document["revision"]:
            raise ClientError("PDF upload revision mismatch.")
        # The server hashes the received bytes and acknowledges only after storage
        # and metadata persistence. Inspect these identical local bytes; reserve a
        # pinned download through file() for explicit retrieval-path verification.
        return {**result, "path": str(output.absolute()), "pages": len(pages), "searchable": True}


def _checked_jev_blocked(response):
    blocked = response.get("blocked", 0)
    if not isinstance(blocked, int) or blocked < 0:
        raise ClientError("Jev backfill returned an invalid blocked count.")
    return blocked


def run_jev_backfill(client, *, sleep=time.sleep):
    """Advance the serialized Jev pipeline until two stable zero-work responses."""
    processed = 0
    last = None
    stable_complete = False
    while True:
        try:
            last = json.loads(client.request("/api/jev/backfill", b"{}"))
        except (ValueError, TypeError) as error:
            raise ClientError("Jev backfill returned invalid JSON.") from error
        if not isinstance(last, dict):
            raise ClientError("Jev backfill returned an invalid response.")
        if last.get("result") is not None:
            processed += 1
        if last.get("waiting") is True:
            remaining = last.get("remaining")
            if remaining != 0:
                raise ClientError("Jev backfill returned an invalid waiting response.")
            settling = last.get("settling_jobs", 0)
            if not isinstance(settling, int) or settling < 0:
                raise ClientError("Jev backfill returned an invalid settling count.")
            return {
                "complete": False,
                "waiting": True,
                "settling_jobs": settling,
                "processed": processed,
                "remaining": 0,
                "phase": last.get("phase"),
                "blocked": _checked_jev_blocked(last),
                "last": last,
            }
        if last.get("busy"):
            remaining = last.get("remaining")
            if not isinstance(remaining, int) or remaining <= 0:
                raise ClientError("Jev backfill returned an invalid busy response.")
            return {
                "complete": False,
                "deferred": True,
                "processed": processed,
                "remaining": remaining,
                "phase": last.get("phase"),
                "blocked": _checked_jev_blocked(last),
                "last": last,
            }
        remaining = last.get("remaining")
        if remaining == 0:
            if stable_complete:
                break
            stable_complete = True
            continue
        stable_complete = False
        if not isinstance(remaining, int) or remaining < 0:
            raise ClientError("Jev backfill returned an invalid remaining count.")
        if last.get("result") is None:
            sleep(0.25)
    blocked = _checked_jev_blocked(last)
    if blocked:
        raise ClientError(f"Jev backfill left {blocked} blocked job(s); inspect status before retrying.")
    return {
        "complete": True,
        "processed": processed,
        "remaining": 0,
        "blocked": 0,
        "last": last,
    }


def run_jev_completeness(client, *, sleep=time.sleep, emit=None):
    """Screen current Jev purchase documents without changing their grouping or Luna claims."""
    after = None
    seen_cursors = set()
    counts = {"yes": 0, "no": 0, "not_receipt": 0, "already_assessed": 0,
              "assessed_via_endpoint": 0, "low_confidence_yes": 0, "not_purchase": 0, "not_ready": 0}
    needs_human = []
    while True:
        path = "/api/documents?summary=1&limit=100"
        if after:
            path += "&after=" + quote(after, safe="")
        page = client.get(path)
        for document in page["documents"]:
            if document.get("duplicateOf") or document.get("mergedInto"):
                continue
            role = document.get("jevRole")
            # Metadata-only revisions can hide a still-valid role in summaries;
            # the completeness endpoint verifies current Jev/PP readiness itself.
            if ((role and role != "purchase_document")
                    or document["kind"] not in {"unknown", "receipt", "invoice", "credit-note"}):
                counts["not_purchase"] += 1
                continue
            prior = document.get("completenessAudit")
            if prior:
                counts["already_assessed"] += 1
                counts[prior["result"]] += 1
                if prior["result"] == "no" or (prior["result"] == "yes" and prior["confidence"] < 0.75):
                    needs_human.append(document["id"])
                    if prior["result"] == "yes":
                        counts["low_confidence_yes"] += 1
                continue
            payload = json.dumps({"document_id": document["id"]}).encode()
            for attempt in range(3):
                try:
                    result = json.loads(client.request("/api/jev/completeness", payload))
                    break
                except ScannerHTTPError as error:
                    if error.status != 503 or attempt == 2:
                        raise
                except ScannerConnectionError:
                    # Safe to repeat: the server stores one assessment per input and returns the stored one.
                    if attempt == 2:
                        raise
                sleep(2 ** attempt)
            if not result.get("assessed"):
                if result.get("result") == "not_ready":
                    counts["not_ready"] += 1
                elif result.get("result") == "not_purchase":
                    counts["not_purchase"] += 1
                else:
                    raise ClientError("Jev completeness returned an invalid skipped outcome.")
                continue
            outcome = result["result"]
            if outcome not in {"yes", "no", "not_receipt"}:
                raise ClientError("Jev completeness returned an invalid outcome.")
            counts[outcome] += 1
            counts["assessed_via_endpoint"] += 1
            if outcome == "no" or (outcome == "yes" and result["confidence"] < 0.75):
                needs_human.append(document["id"])
                if outcome == "yes":
                    counts["low_confidence_yes"] += 1
        if emit:
            emit({"event": "jev_completeness_progress", "counts": dict(counts)})
        after = page.get("next")
        if not after:
            break
        if after in seen_cursors:
            raise ClientError("Repeated document cursor; Jev completeness inventory is incomplete.")
        seen_cursors.add(after)
    return {"complete": counts["not_ready"] == 0, "counts": counts,
            "needs_human_document_ids": needs_human}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=".local/processing-access.json")
    parser.add_argument("--worker-profile", help="Prepared worker profile; otherwise discover the command-specific local host descriptor")
    parser.add_argument("--credentials-stdin", action="store_true", help="Read credentials from a secure provider pipe, never a command argument")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status")
    commands.add_parser("jev-backfill", help="Run the resumable Jev page, grouping, detached-payment, and final-document pipeline")
    commands.add_parser("jev-completeness", help="Assess current Jev purchase documents for missing source pages, lines, and totals")
    get = commands.add_parser("get", help="Read a relative API path allowed by this connection's scope")
    get.add_argument("path")
    post = commands.add_parser("post", help="Submit a private JSON file to an allowed processing or document endpoint")
    post.add_argument("path")
    post.add_argument("file")
    listing = commands.add_parser("captures", help="One current-take page; follow next using --before")
    listing.add_argument("--before")
    listing.add_argument("--limit", type=int, default=100, choices=range(1, 101))
    prepare = commands.add_parser("prepare", help="Verify an original and run/reuse prepared PP-OCRv6")
    prepare.add_argument("capture_id")
    generate = commands.add_parser("pdf", help="Generate, upload and verify a searchable PDF from saved document pages")
    generate.add_argument("document_id")
    original = commands.add_parser("original", help="Download and verify an immutable original")
    original.add_argument("capture_id")
    original.add_argument("--directory", default=".local/receipt-api/originals")
    artifact = commands.add_parser("file", help="Download a pinned PDF/artifact and verify its expected SHA-256")
    artifact.add_argument("path")
    artifact.add_argument("sha256")
    artifact.add_argument("destination")
    ocr = commands.add_parser("save-ocr", help="Save an immutable ordinary OCR JSON artifact")
    ocr.add_argument("capture_id")
    ocr.add_argument("file")
    pdf = commands.add_parser("save-pdf", help="Upload a PDF for an exact document revision")
    pdf.add_argument("document_id")
    pdf.add_argument("revision", type=int)
    pdf.add_argument("file")
    args = parser.parse_args()
    client = ScannerClient(credentials(args.config, args.credentials_stdin))
    if args.command in {"prepare", "pdf"}:
        profile_path = args.worker_profile
        if not profile_path:
            name = "receipt-ocr-host.json" if args.command == "prepare" else "processing-host.json"
            descriptor = Path(__file__).resolve().parent.parent / ".local" / name
            if descriptor.is_symlink() or descriptor.is_junction() or not descriptor.is_file():
                raise ClientError("Configure the command's dedicated receipt host before continuing.")
            profile_path = json.loads(descriptor.read_text(encoding="utf-8")).get("worker_profile")
        if not isinstance(profile_path, str) or not Path(profile_path).is_absolute():
            raise ClientError("Use a prepared absolute worker profile path.")
        if args.command == "prepare":
            client.configure_ppocr(profile_path)
        else:
            client.configure_saved_ppocr(profile_path)
    if args.command == "status":
        result = {**client.get("/api/processing/access"), "origin": client.origin}
    elif args.command == "jev-backfill":
        result = run_jev_backfill(client)
    elif args.command == "jev-completeness":
        result = run_jev_completeness(client, emit=lambda value: print(json.dumps(value), flush=True))
    elif args.command == "get":
        result = client.get(args.path)
    elif args.command == "captures":
        query = {"limit": args.limit, "current": 1}
        if args.before:
            query["before"] = args.before
        result = client.get("/api/captures?" + urlencode(query))
    elif args.command == "prepare":
        # Stop the resident worker before reporting success: a failed shutdown must
        # fail the command, and an atexit hook cannot change the exit status.
        with client.ocr_backend:
            result = client.prepare(args.capture_id)
    elif args.command == "pdf":
        result = client.pdf(args.document_id, allow_inference=False)
    elif args.command == "original":
        result = client.original(args.capture_id, args.directory)
    elif args.command == "file":
        result = client.file(args.path, args.sha256, args.destination)
    else:
        data = Path(args.file).read_bytes()
        if len(data) > LIMIT:
            raise ClientError("Upload exceeds the client size limit.")
        content_type = "application/json"
        if args.command == "post":
            if args.path != "/api/documents" and not args.path.startswith("/api/processing/"):
                raise ClientError("Use post only for allowed processing or document endpoints.")
            path = args.path
        elif args.command == "save-ocr":
            if not UUID.fullmatch(args.capture_id):
                raise ClientError("Invalid capture ID.")
            if len(data) > 1024 * 1024:
                raise ClientError("Extraction artifact exceeds 1 MB.")
            path = f"/api/captures/{args.capture_id}/artifacts/ocr"
        else:
            if not UUID.fullmatch(args.document_id) or args.revision < 1:
                raise ClientError("Invalid document ID or revision.")
            path = f"/api/documents/{args.document_id}/pdf?revision={args.revision}"
            content_type = "application/pdf"
        if content_type == "application/json":
            json.loads(data)
        result = json.loads(client.request(path, data, content_type))
    print(json.dumps(result, ensure_ascii=False))
    if args.command == "jev-completeness" and not result["complete"]:
        sys.exit(1)


def run_cli():
    """Run the command, reporting expected failures without private input."""
    try:
        main()
    except (ClientError, OSError, ValueError, TypeError, subprocess.TimeoutExpired) as error:
        # Parser/OS messages can contain private input; keep these generic.
        print(str(error) if isinstance(error, ClientError) else "Cannot read valid private configuration/input; check paths and credential storage.", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    # Sibling modules such as receipt_ppocr import this file as `receipt_api`. Their
    # ClientError must be the one run_cli() handles, not a duplicate class that would
    # escape as a raw traceback. Run an already imported module, or register this one
    # under that name: importing it here fails when scripts/ is not on sys.path.
    if "receipt_api" in sys.modules:
        sys.modules["receipt_api"].run_cli()
    else:
        sys.modules["receipt_api"] = sys.modules[__name__]
        run_cli()
