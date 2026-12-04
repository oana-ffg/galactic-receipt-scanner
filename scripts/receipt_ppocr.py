"""Prepared local PP-OCRv6 backend and invisible search-layer adapter. No downloads."""
import argparse
import atexit
from contextlib import redirect_stdout
import base64
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import queue
import threading
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from receipt_api import ClientError, write_new_file, artifact_directory
from receipt_runtime_versions import require_pillow_version

# Model output can include recognized receipt text, so worker logs stay in ignored local state.
LOG_DIRECTORY = Path(__file__).resolve().parent.parent / '.local' / 'receipt-ppocr'


class PPBackend:
    engine = "PP-OCRv6"

    def __init__(self, profile_path, settings):
        self.profile = str(Path(profile_path).resolve(strict=True))
        self.python = Path(settings['python'])
        if (not self.python.is_absolute() or not self.python.is_file() or
                self.python.is_symlink() or self.python.is_junction() or self.python.name.lower() not in {'python', 'python.exe', 'python3'}):
            raise ClientError('PP OCR needs a prepared absolute Python executable.')
        self.script = str(Path(__file__).resolve())
        self.timeout = settings.get('timeout_seconds', 600)
        if type(self.timeout) is not int or not 60 <= self.timeout <= 7200:
            raise ClientError('PP timeout_seconds must be an integer from 60 to 7200.')
        self.log_directory = LOG_DIRECTORY
        # Each shutdown wait (exit, then exit after kill, then reply reader) is bounded.
        self.shutdown_seconds = 5
        self.process = None
        self.responses = None
        self.reader = None
        self.log = None
        self.request_id = 0
        self.lock = threading.RLock()

    def __enter__(self):
        return self

    def __exit__(self, exception_type, error, traceback):
        """Close after normal use; an interrupted or failed run keeps its diagnostics."""
        if error is None:
            self.close()
        else:
            self._abort(error)
        return False

    def _start(self, timeout):
        if self.process is not None:
            # Only _stop closes stdin, so a closed stdin marks an unfinished earlier stop.
            if self.process.poll() is None and not self.process.stdin.closed:
                return
            # The resident worker died between requests, or an earlier stop did not
            # finish; keep its diagnostics and finish stopping it before a fresh start.
            self._stop(failed=True)
        # Paddle may print recognized source text; only protocol replies use stdout.
        artifact_directory(self.log_directory)
        self.log = self.log_directory / ('worker-' + os.urandom(8).hex() + '.log')
        with self.log.open('xb') as diagnostics:
            self.process = subprocess.Popen(
                [str(self.python), '-X', 'utf8', '-B', '-I', self.script,
                 '--profile', self.profile, '--serve'],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=diagnostics,
                text=True, encoding='utf-8', bufsize=1,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
            )
            # Track the child before any later startup step can fail, so cleanup finds it.
            atexit.register(self.close)
        try:
            self.responses = queue.Queue(maxsize=2)
            reader = threading.Thread(target=read_responses,
                                      args=(self.process.stdout, self.responses), daemon=True)
            reader.start()
            # Only a started reader is joined; until then stopping closes stdout directly.
            self.reader = reader
            if self._response(timeout) != {'ready': True}:
                raise ClientError(f'Prepared PP OCR returned an invalid startup reply; diagnostics at {self.log}.')
        except BaseException as error:
            self._abort(error)
            raise

    def _response(self, timeout):
        try:
            line = self.responses.get(timeout=timeout)
        except queue.Empty:
            raise ClientError(f'Prepared PP OCR timed out after {timeout} seconds; diagnostics at {self.log}.') from None
        if line is None:
            raise ClientError(f'Prepared PP OCR worker stopped; diagnostics at {self.log}.')
        try:
            value = json.loads(line)
        except (TypeError, ValueError):
            raise ClientError(f'Prepared PP OCR returned an invalid reply; diagnostics at {self.log}.') from None
        return value

    def preflight(self):
        """Load the prepared runtime once; an unclean worker shutdown fails the check."""
        with self.lock:
            # A failed start already stops its worker without replacing the startup error.
            self._start(120)
            self.close()

    def run(self, manifest, output):
        with self.lock:
            try:
                self._start(self.timeout)
                self.request_id += 1
                request = dict(id=self.request_id, source=str(manifest), output=str(output))
                line = json.dumps(request) + '\n'
                if len(line) > 4096:
                    raise ClientError('PP worker request exceeds 4096 characters.')
                self.process.stdin.write(line)
                self.process.stdin.flush()
                response = self._response(self.timeout)
                if response != {'id': self.request_id, 'ok': True}:
                    raise ClientError(f'Prepared PP OCR failed or returned a mismatched reply; diagnostics at {self.log}.')
            except BaseException as error:
                self._abort(error)
                raise

    def close(self):
        """Release the resident model after normal use.

        Raises ClientError, keeping the worker log, when shutdown times out, exits
        non-zero or cannot be confirmed.
        """
        self._stop(failed=False)

    def _abort(self, error):
        """Stop after ERROR without replacing it; a cleanup failure is attached as a note."""
        try:
            self._stop(failed=True)
        except Exception as cleanup:
            error.add_note(f'Stopping the PP OCR worker also failed: {cleanup}')

    def _stop(self, failed):
        """Stop the worker, including a stalled or crashed child.

        Tracking and the atexit hook remain until the child's exit is confirmed and its
        reply pipe is released, so a later close() can finish an interrupted stop. The
        private log is deleted only after a clean shutdown. An unclean shutdown raises
        ClientError, unless FAILED says the caller is already reporting a failure and the
        worker was nevertheless confirmed stopped.
        """
        with self.lock:
            process, log = self.process, self.log
            if process is None:
                return
            failure_reported = failed
            # An earlier stop that could not finish has already failed.
            failed = failed or process.stdin.closed
            problem = cause = None
            try:
                problem = self._terminate(process)
            except (OSError, subprocess.SubprocessError) as error:
                problem, cause = f'shutdown failed with {type(error).__name__}', error
            finally:
                # Also runs for KeyboardInterrupt, so the reply pipe is never abandoned.
                released = self._release_replies(process)
            finished = released and process.poll() is not None
            if not finished:
                problem = problem or 'could not be confirmed stopped'
            elif problem is None and process.returncode != 0:
                problem = f'exited with status {process.returncode}'
            if finished:
                self.process = self.reader = self.responses = self.log = None
                atexit.unregister(self.close)
            if problem is None and not failed:
                # The child has exited, so Windows no longer holds the inherited log handle.
                log.unlink()
            if problem is not None and (not failure_reported or not finished):
                raise ClientError(f'Prepared PP OCR worker {problem}; diagnostics at {log}.') from cause

    def _terminate(self, process):
        """End the request stream and wait, killing a worker that does not exit promptly."""
        try:
            process.stdin.close()
        except OSError:
            # The child already exited and closed its end; its exit status reports why.
            pass
        try:
            process.wait(timeout=self.shutdown_seconds)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=self.shutdown_seconds)
            return f'did not exit within {self.shutdown_seconds} seconds and was killed'
        return None

    def _release_replies(self, process):
        """Close the reply pipe once its reader has finished; report whether it was closed."""
        if self.reader is not None:
            self.reader.join(timeout=self.shutdown_seconds)
            if self.reader.is_alive():
                # Closing now would block on the reader's buffer lock until the child exits.
                return False
        process.stdout.close()
        return True


def read_responses(stream, responses):
    """Drain only small protocol replies; native/model diagnostics use a private log."""
    try:
        while True:
            line = stream.readline(4097)
            if not line:
                break
            if len(line) > 4096 or not line.endswith('\n'):
                break
            try:
                responses.put_nowait(line)
            except queue.Full:
                break
    finally:
        try:
            responses.put_nowait(None)
        except queue.Full:
            pass


def original_point(x, y, width, height, rotation):
    if rotation == 90:
        return y, height - x
    if rotation == 180:
        return width - x, height - y
    if rotation == 270:
        return width - y, x
    return x, y


def artifact(source, image_size, rotation, result, provenance):
    """Map rotated rectified OCR to the canonical receipt canvas and searchable PDF layer."""
    import pymupdf
    width, height = image_size
    rotated_size = (height, width) if rotation in (90, 270) else (width, height)
    text_pdf = pymupdf.open()
    page = text_pdf.new_page(width=rotated_size[0], height=rotated_size[1])
    font = pymupdf.Font('cjk')
    page.insert_font(fontname='ocr', fontbuffer=font.buffer)
    lines = []
    for text, score, polygon in zip(result['rec_texts'], result['rec_scores'], result['rec_polys'], strict=True):
        points = [(float(x), float(y)) for x, y in polygon]
        x0, y0 = min(x for x, y in points), min(y for x, y in points)
        x1, y1 = max(x for x, y in points), max(y for x, y in points)
        if not text.strip() or x1 <= x0 or y1 <= y0:
            continue
        size = min((y1-y0)*0.8, (x1-x0)/max(font.text_length(text, fontsize=1), 0.01))
        page.insert_text((x0, y1-(y1-y0)*0.15), text, fontsize=max(0.1, size),
                         fontname='ocr', render_mode=3)
        mapped = [original_point(x, y, width, height, rotation) for x, y in points]
        box = dict(x0=min(x for x,y in mapped), y0=min(y for x,y in mapped),
                   x1=max(x for x,y in mapped), y1=max(y for x,y in mapped))
        lines.append(dict(text=text, confidence=float(score)*100, box=box, words=[],
                          polygon=mapped))
    full = pymupdf.open()
    target = full.new_page(width=image_size[0], height=image_size[1])
    if lines:
        target.show_pdf_page(pymupdf.Rect(0, 0, width, height), text_pdf, 0, rotate=rotation)
    # A blank OCR result is preserved as empty search text, never fabricated content.
    full.subset_fonts()
    pdf_bytes = full.tobytes(garbage=4, deflate=True)
    full.close()
    text_pdf.close()
    return dict(schemaVersion=2, verified=False, text='\n'.join(line['text'] for line in lines),
        language=['da', 'en'], source=dict(captureId=source['capture_id'], sha256=source['sha256'],
        pixels=list(image_size), sourcePixels=source['sourcePixels'],
        sourceCrop=source['crop'],
        coordinates='rectified receipt pixels; top-left origin',
        region=dict(left=0,top=0,width=width,height=height), rotation=rotation,
        geometryVersion=1, rectification=source.get('geometry')),
        provenance=provenance, confidence=sum(line['confidence'] for line in lines)/max(1,len(lines)),
        lines=lines, text_only_pdf_layers=[dict(base64=base64.b64encode(pdf_bytes).decode(),
        sha256=hashlib.sha256(pdf_bytes).hexdigest())], uncertainties=[line for line in lines if line['confidence']<85],
        handwriting=dict(status='unchecked',method='requires visual inspection'),
        review=dict(required=True,notes=['OCR is unverified evidence and search text. Original pixels decide.']))


def load_runtime(profile):
    """Hash prepared models and load their engine once per worker."""
    # Check the actual interpreter on every invocation, including preflight and
    # the persistent worker. This runs before models load or receipt bytes are opened.
    from PIL import __version__ as pillow_version
    require_pillow_version(pillow_version)
    settings = json.loads(Path(profile).read_text(encoding='utf-8'))['ppocr']
    models = Path(settings['models'])
    if not models.is_absolute() or models.is_symlink() or models.is_junction():
        raise ClientError('Use a prepared regular PP model directory.')
    hashes = {}
    for kind in ('det','rec'):
        directory = models / f'PP-OCRv6_medium_{kind}_infer'
        for name in ('inference.json','inference.pdiparams'):
            path = directory/name
            if not path.is_file() or path.is_symlink():
                raise ClientError('PP model files are missing; no downloads attempted.')
            hashes[f'{kind}/{name}'] = hashlib.sha256(path.read_bytes()).hexdigest()
    device = settings['device']
    if device not in ('cpu','gpu:0'):
        raise ClientError('Use the prepared CPU or first GPU device.')
    os.environ['PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK'] = 'True'
    os.environ['HF_HUB_DISABLE_TELEMETRY'] = '1'
    from paddleocr import PaddleOCR
    import paddle
    if device == 'gpu:0' and (not paddle.is_compiled_with_cuda() or paddle.device.cuda.device_count()<1):
        raise ClientError('Configured PP GPU runtime is unavailable; no CPU fallback attempted.')
    engine = PaddleOCR(text_detection_model_name='PP-OCRv6_medium_det',
        text_recognition_model_name='PP-OCRv6_medium_rec',
        text_detection_model_dir=str(models/'PP-OCRv6_medium_det_infer'),
        text_recognition_model_dir=str(models/'PP-OCRv6_medium_rec_infer'),
        use_doc_orientation_classify=False, use_doc_unwarping=False,
        use_textline_orientation=False, device=device, cpu_threads=4, enable_mkldnn=False)
    import importlib.metadata
    provenance = dict(engine="PP-OCRv6", models=hashes, device=device,
        paddleVersion=paddle.__version__, paddleocrVersion=importlib.metadata.version("paddleocr"))
    return engine, provenance


def process_source(engine, provenance, manifest, output):
    """Verify each source and preserve the existing rectification/artifact contract."""
    import numpy as np
    from PIL import Image
    source = json.loads(Path(manifest).read_text(encoding='utf-8'))
    raw = Path(source['path']).read_bytes()
    if hashlib.sha256(raw).hexdigest() != source['sha256']:
        raise ClientError('Original checksum mismatch.')
    with Image.open(source['path']) as image:
        image = image.convert('RGB')
        pixels = image.size
        crop = source.get('crop') or [0,0,*pixels]
        rotation = source.get('rotation',0)
        if (rotation not in (0,90,180,270) or len(crop)!=4 or
            any(type(v) is not int for v in crop) or not
            (0<=crop[0]<crop[2]<=pixels[0] and 0<=crop[1]<crop[3]<=pixels[1])):
            raise ClientError('Invalid source crop or rotation.')
        geometry = source.get('geometry')
        if geometry:
            if (geometry.get('version') != 1 or geometry.get('sourcePixels') != list(pixels)
                    or len(geometry.get('quad', [])) != 4):
                raise ClientError('Invalid saved perspective geometry.')
            import cv2
            points = np.float32(geometry['quad'])
            out_width, out_height = geometry['outputPixels']
            margin = geometry['marginPixels']
            target = np.float32([[margin, margin], [out_width-1-margin, margin],
                                 [out_width-1-margin, out_height-1-margin],
                                 [margin, out_height-1-margin]])
            matrix = cv2.getPerspectiveTransform(points, target)
            warped = cv2.warpPerspective(np.asarray(image), matrix, (out_width, out_height),
                flags=cv2.INTER_CUBIC, borderMode=cv2.BORDER_REPLICATE)
            image = Image.fromarray(warped)
        else:
            image = image.crop(crop)
        rectified_size = image.size
        selected = image.rotate(-rotation,expand=True)
        started = time.monotonic()
        results = list(engine.predict(np.asarray(selected)[:,:,::-1].copy()))
    if len(results)!=1:
        raise ClientError('Expected one PP OCR page result.')
    result = results[0].json
    result = result.get('res',result)
    provenance = dict(provenance, elapsedSeconds=time.monotonic()-started,
        createdAt=datetime.now(timezone.utc).isoformat())
    value = artifact(source,rectified_size,rotation,result,provenance)
    write_new_file(Path(output),json.dumps(value,ensure_ascii=False).encode('utf-8'))


def serve(profile, requests, replies):
    """One serialized model owner; replies never carry OCR text or raw exceptions."""
    import traceback
    engine, provenance = load_runtime(profile)
    replies.write(json.dumps({'ready': True}) + '\n')
    replies.flush()
    while True:
        line = requests.readline(4097)
        if not line:
            return
        if len(line) > 4096 or not line.endswith('\n'):
            raise ClientError('Invalid PP worker request size.')
        request = json.loads(line)
        if (not isinstance(request, dict) or set(request) != {'id', 'source', 'output'}
                or type(request['id']) is not int or request['id'] < 1
                or not all(isinstance(request[key], str) and request[key] for key in ('source', 'output'))):
            raise ClientError('Invalid PP worker request.')
        try:
            process_source(engine, provenance, request['source'], request['output'])
        except Exception:
            traceback.print_exc(file=sys.stderr)
            replies.write(json.dumps({'id': request['id'], 'ok': False}) + '\n')
            replies.flush()
            # A failed GPU operation may leave the engine unusable. The next scan gets a new worker.
            return
        replies.write(json.dumps({'id': request['id'], 'ok': True}) + '\n')
        replies.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--profile', required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--check', action='store_true')
    mode.add_argument('--serve', action='store_true')
    parser.add_argument('--source')
    parser.add_argument('--output')
    args = parser.parse_args()
    if args.serve:
        if args.source or args.output:
            parser.error('--serve reads source/output requests from stdin')
        # Duplicate the protocol descriptor before redirecting native and Python stdout.
        # Paddle/CUDA libraries can write directly to fd 1, bypassing redirect_stdout.
        with os.fdopen(os.dup(sys.stdout.fileno()), 'w', encoding='utf-8', buffering=1) as replies:
            os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
            with redirect_stdout(sys.stderr):
                serve(args.profile, sys.stdin, replies)
        return
    engine, provenance = load_runtime(args.profile)
    if args.check:
        return
    if not args.source or not args.output:
        raise ClientError('Provide a source and new output artifact.')
    process_source(engine, provenance, args.source, args.output)


if __name__ == '__main__':
    # Isolated invocation still imports only this checkout's sibling client.
    main()
