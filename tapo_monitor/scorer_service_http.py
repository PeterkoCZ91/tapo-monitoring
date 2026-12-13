"""HTTP front end of the scoring service: request handler and server construction."""

import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .scorer_service_auth import _authorized
from .scorer_service_ensemble import EnsembleConfigError, EnsembleGate
from .scorer_service_inference import (
    ImageTooLarge,
    artifact_filter_enabled,
    artifact_result,
    is_decode_artifact,
    open_image,
)
from .scorer_service_metrics import (
    METRICS_MAX_JOURNAL_BYTES,
    ScorerMetrics,
    _normalize_source_id,
    _safe_exc_text,
)
from .scorer_service_shadow import ShadowRunner, _face_worthy

log = logging.getLogger("tapo_monitor.scorer_service")


MAX_TILES = 4                  # ceiling for the ``tiles`` query parameter (grid is tiles x tiles)
MAX_BODY_BYTES = 32 * 1024 * 1024


REQUEST_TIMEOUT = 30.0         # socket timeout per request: stalled uploads are dropped


def make_server(score_fn, port=8765, metrics_file=None, metrics_persist_seconds=60,
                metrics_retention_days=7, metrics_retention_files=8,
                metrics_max_journal_bytes=METRICS_MAX_JOURNAL_BYTES, arch=None, token=None,
                shadow=None, ensemble=None, artifact_filter=None, shadow2=None,
                shadow3=None, shadow4=None, face_fn=None):
    """HTTP server: POST /score (JPEG body) -> JSON scores; GET /health -> ok.

    With a ``face_fn`` (:func:`load_face_fn`) a request with ``?faces=1`` whose frame has a
    person (``person >= FACE_PERSON_FLOOR``) also gets ``faces`` — face boxes with scores in
    original pixels, ``[]`` when none was found, ``null`` when the detector failed. Without
    the query parameter, or without a ``face_fn``, the reply is exactly as before.

    ``arch`` (the detector family name, never the model path) is reported by /health and
    /metrics; ``None`` leaves both replies exactly as they were.

    With a ``token``, /score and /metrics need ``Authorization: Bearer <token>`` and answer
    401 without detail otherwise; /health stays open (failover checks, systemd) and carries
    nothing sensitive. ``None`` leaves every endpoint open, as before.

    With a ``shadow`` (``ShadowConfig``) every scored frame is also handed, after the reply
    has been written, to a bounded background queue that sends it to a second scorer
    service and logs both scores; the reply itself is never delayed or changed.

    With ``shadow2`` (``ShadowConfig`` with a ``name``) a second, fully independent shadow
    target gets its own queue, worker thread, log and ``/metrics`` block (``shadow2``); it
    never takes part in the ensemble and a slow or dead target cannot delay the first shadow
    or any reply. ``shadow3`` and ``shadow4`` are further targets with the same rules
    (``/metrics`` blocks ``shadow3``/``shadow4``).

    With an ``ensemble`` (``EnsembleConfig``, needs the ``shadow`` for the second service's
    URL and token) the second service is instead called in parallel with the primary
    inference and the reply carries one combined person score; the reply waits for it at most
    ``ensemble.timeout`` seconds, after which the primary reply goes out unchanged.

    With ``artifact_filter`` (default: on unless ``TAPO_SCORER_ARTIFACT_FILTER=0``) a
    partially decoded video frame (see :func:`is_decode_artifact`) is answered with zero
    scores, empty boxes and ``"artifact": true`` without running any inference, and counted
    in /metrics as ``artifact``.

    Threaded so /health, /metrics and slow clients never queue behind a long
    inference (a 4K tiled request can hold the CPU for seconds). Inference itself
    stays serialized behind one lock: parallel CPU runs would just slow each other
    down past the callers' timeouts.
    """
    metrics = ScorerMetrics(
        metrics_file=metrics_file,
        persist_seconds=metrics_persist_seconds,
        retention_days=metrics_retention_days,
        retention_files=metrics_retention_files,
        max_journal_bytes=metrics_max_journal_bytes,
    )
    metrics.arch = arch or getattr(score_fn, "arch", None)
    if artifact_filter is None:
        artifact_filter = artifact_filter_enabled()
    inference_lock = threading.Lock()
    runner = ShadowRunner(shadow) if shadow is not None else None
    runner2 = ShadowRunner(shadow2) if shadow2 is not None else None
    runner3 = ShadowRunner(shadow3) if shadow3 is not None else None
    runner4 = ShadowRunner(shadow4) if shadow4 is not None else None
    if ensemble is not None and shadow is None:
        raise EnsembleConfigError("ensemble mode needs a shadow service")
    gate = EnsembleGate(ensemble, shadow) if ensemble is not None else None

    class Handler(BaseHTTPRequestHandler):
        timeout = REQUEST_TIMEOUT   # a stalled upload must not pin a handler thread forever

        def _reply(self, code, payload):
            body = json.dumps(payload).encode()
            try:
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                # The client gave up and closed the socket; there is nobody left
                # to reply to, and writing an error into the same dead socket
                # would only crash the handler a second time.
                log.debug("client closed the connection before the reply")

        def _deny(self):
            """Answer 401 (and True) when a token is required and not presented."""
            if token is None or _authorized(self.headers.get("Authorization"), token):
                return False
            self._reply(401, {"error": "unauthorized"})
            return True

        def do_GET(self):
            if self.path == "/health":
                self._reply(200, {"ok": True, "arch": metrics.arch} if metrics.arch
                            else {"ok": True})
            elif self.path == "/metrics":
                if not self._deny():
                    snap = metrics.snapshot()
                    if runner is not None:
                        snap["shadow"] = runner.snapshot()
                    if runner2 is not None:
                        snap["shadow2"] = runner2.snapshot()
                    if runner3 is not None:
                        snap["shadow3"] = runner3.snapshot()
                    if runner4 is not None:
                        snap["shadow4"] = runner4.snapshot()
                    if gate is not None:
                        snap["ensemble"] = gate.snapshot()
                    self._reply(200, snap)
            else:
                self._reply(404, {"error": "not found"})

        def do_POST(self):
            from urllib.parse import parse_qs, urlparse

            parsed = urlparse(self.path)
            if parsed.path != "/score":
                self._reply(404, {"error": "not found"})
                return
            if self._deny():
                return
            query = parse_qs(parsed.query)
            try:
                tiles = min(MAX_TILES, max(1, int(query.get("tiles", ["1"])[0])))
            except (TypeError, ValueError):
                tiles = 1
            want_faces = face_fn is not None and query.get("faces", ["0"])[0] == "1"
            source_id = _normalize_source_id(self.headers.get("X-Tapo-Source-ID"))
            # Start the clock and the counters before the upload is read, so a slow
            # or stalled upload shows up in the latency metrics.
            metrics.begin(tiles, source_id)
            request_started = time.monotonic()
            # metrics.finish() must run exactly once whatever happens while the body is read.
            try:
                length = int(self.headers.get("Content-Length", 0))
            except (TypeError, ValueError):
                length = -1
            if length < 0 or length > MAX_BODY_BYTES:
                code, reason = (413, "body_too_large") if length > 0 else (400, "bad_length")
                try:
                    self._reply(code, {"error": reason.replace("_", " ")})
                finally:
                    metrics.finish(time.monotonic() - request_started, 0.0, False,
                                   failure_reason=reason, source_id=source_id)
                return
            try:
                body = self.rfile.read(length)
            except OSError:         # reset or timed-out upload: same as a short one
                body = b""
            except BaseException:
                metrics.finish(time.monotonic() - request_started, 0.0, False,
                               failure_reason="body_read_error", source_id=source_id)
                raise
            if len(body) != length:
                log.warning("scoring failed: short_body (got=%d, content_length=%d, source=%s)",
                            len(body), length, source_id or "-")
                try:
                    self._reply(400, {"error": "short body"})
                finally:
                    now = time.monotonic()
                    metrics.finish(now - request_started, 0.0, False,
                                   failure_reason="short_body", source_id=source_id)
                return
            try:
                open_image(body)
            except ImageTooLarge:
                try:
                    self._reply(413, {"error": "image too large"})
                finally:
                    metrics.finish(time.monotonic() - request_started, 0.0, False,
                                   failure_reason="image_too_large", source_id=source_id)
                return
            except Exception:  # noqa: BLE001 - undecodable bodies keep their usual path
                pass
            score_started = time.monotonic()
            ok = False
            result = None
            failure_reason = None
            artifact = artifact_filter and is_decode_artifact(body)
            handle = gate.start(body, tiles) if gate is not None and not artifact else None
            outcome = None
            try:
                if artifact:
                    result = artifact_result()
                else:
                    with inference_lock:
                        result = score_fn(body, tiles)
                        if (want_faces and isinstance(result, dict)
                                and _face_worthy(result.get("person"))):
                            try:
                                result["faces"] = face_fn(body)
                            except Exception as exc:  # noqa: BLE001 - faces are optional
                                log.warning("face detection failed (%s, source=%s)",
                                            type(exc).__name__, source_id or "-")
                                result["faces"] = None
                ok = True
            except Exception as exc:  # noqa: BLE001 - report, don't kill the server
                failure_reason = "inference_error"
                # Class name and normalized source only: no traceback (paths) and nothing
                # from the frame or the raw header value.
                log.warning("scoring failed: inference_error (%s, source=%s, body=%d, "
                            "content_length=%d, soi=%s, msg=%s)",
                            type(exc).__name__, source_id or "-", len(body), length,
                            body[:2] == b"\xff\xd8", _safe_exc_text(exc))
                self._reply(500, {"error": "scoring failed"})
            else:
                reply = result
                if handle is not None:
                    reply, shadow_person, error, shadow_seconds, shadow_payload = (
                        gate.finish(handle, result))
                    outcome = (shadow_person, error, shadow_seconds, shadow_payload)
                self._reply(200, reply)
            finally:
                score_seconds = time.monotonic() - score_started
                metrics.finish(time.monotonic() - request_started, score_seconds, ok,
                               result=result, failure_reason=failure_reason, source_id=source_id)
                if runner is not None and ok and not artifact and isinstance(result, dict):
                    runner.submit(body, tiles, source_id, result,
                                  time.monotonic() - request_started, outcome)
                if runner2 is not None and ok and not artifact and isinstance(result, dict):
                    runner2.submit(body, tiles, source_id, result,
                                   time.monotonic() - request_started)
                if runner3 is not None and ok and not artifact and isinstance(result, dict):
                    runner3.submit(body, tiles, source_id, result,
                                   time.monotonic() - request_started)
                if runner4 is not None and ok and not artifact and isinstance(result, dict):
                    runner4.submit(body, tiles, source_id, result,
                                   time.monotonic() - request_started)

        def log_message(self, fmt, *args):  # route http.server chatter to logging
            log.debug(fmt, *args)

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    server.daemon_threads = True
    server.metrics = metrics
    server.shadow = runner
    server.shadow2 = runner2
    server.shadow3 = runner3
    server.shadow4 = runner4
    return server
