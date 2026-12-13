"""Shadow detector: configuration, the bounded worker queue and disagreement/missed-frame archiving."""

import hashlib
import json
import logging
import os
import queue
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from . import scorer
from .scorer_service_auth import _load_secret
from .scorer_service_inference import _env_setting, load_threads, open_image
from .scorer_service_metrics import JOURNAL_STAMP

log = logging.getLogger("tapo_monitor.scorer_service")


SHADOW_QUEUE_SIZE = 8
SHADOW_TIMEOUT = 8.0
SHADOW_DISAGREE_MAX = 300
SHADOW_LOG_BOXES = 10   # person boxes per model kept in a shadow log row
SHADOW_HIGH = 0.45
SHADOW_LOW = 0.25
SHADOW_MISSED_PRIMARY = 0.10   # primary this blind + shadow >= SHADOW_LOW -> kept in missed/
SHADOW_MISSED_MAX = 1500
SHADOW_MISSED_GAP = 30.0       # at most one missed/ image per source per this many seconds
SHADOW_WARN_SECONDS = 60.0
MISSED_SOURCES_MAX = 256       # per-source rate-limit entries kept; the oldest go first


@dataclass
class ShadowConfig:
    """Second detector run on a copy of every scored frame; never part of the reply."""

    url: str
    log_path: str
    token: str | None = None
    disagree_dir: str | None = None
    disagree_max: int = SHADOW_DISAGREE_MAX
    missed_max: int = SHADOW_MISSED_MAX   # own cap for disagree_dir/missed/, so it cannot flush the rest
    timeout: float = SHADOW_TIMEOUT
    queue_size: int = SHADOW_QUEUE_SIZE
    name: str | None = None   # set only for the extra shadows; written to their log rows
    tiles: int | None = None  # force this tile grid for the target; None keeps the caller's
    min_interval: float = 0.0  # seconds between frames sent to the target; 0 sends every frame


# Faces (``?faces=1``): only worth running on a frame that has a person at all, and the
# detector costs ~40-60 ms of CPU per 1280x720 frame.
FACE_PERSON_FLOOR = 0.2


def _face_worthy(person):
    """Whether a frame's person score is high enough to look for faces. Pure."""
    try:
        return float(person) >= FACE_PERSON_FLOOR
    except (TypeError, ValueError):
        return False


def load_face_fn(env=None):
    """``face_fn(jpeg_bytes) -> [[x1, y1, x2, y2, score], ...]`` from the environment, or None.

    ``TAPO_SCORER_FACE_MODEL`` is the YuNet ONNX path (unset = faces off);
    ``TAPO_SCORER_FACE_MIN_SCORE`` / ``TAPO_SCORER_FACE_MIN_SIZE`` override the defaults of
    :mod:`tapo_monitor.faces`. A bad number is a config error (``ValueError``).
    """
    env = os.environ if env is None else env
    path = (env.get("TAPO_SCORER_FACE_MODEL") or "").strip()
    if not path:
        return None
    from . import faces
    min_score = float(env.get("TAPO_SCORER_FACE_MIN_SCORE") or faces.DEFAULT_MIN_SCORE)
    min_size = float(env.get("TAPO_SCORER_FACE_MIN_SIZE") or faces.DEFAULT_MIN_SIZE)
    if not (0 < min_score <= 1) or min_size < 0:
        raise ValueError("TAPO_SCORER_FACE_MIN_SCORE must be in (0, 1], "
                         "TAPO_SCORER_FACE_MIN_SIZE >= 0")
    detector = faces.FaceDetector(path, min_score=min_score, min_size=min_size,
                                  threads=load_threads(env))

    def face_fn(jpeg_bytes):

        return detector.detect(open_image(jpeg_bytes))

    return face_fn


def load_shadow(env=None):
    """Shadow settings from ``TAPO_SCORER_SHADOW_*``; ``None`` (feature off) unless both
    ``..._URL`` and ``..._LOG`` are set (``..._LOG`` may be left out when
    ``TAPO_SCORER_ENSEMBLE`` is on; nothing is then logged). Token handling is the same as ``load_token``."""
    env = os.environ if env is None else env
    url = (env.get("TAPO_SCORER_SHADOW_URL") or "").strip()
    log_path = (env.get("TAPO_SCORER_SHADOW_LOG") or "").strip()
    ensemble_on = bool((env.get("TAPO_SCORER_ENSEMBLE") or "").strip())
    if not url or (not log_path and not ensemble_on):
        return None
    return ShadowConfig(
        url=url,
        log_path=log_path,
        token=_load_secret(env, "TAPO_SCORER_SHADOW_TOKEN_FILE", "TAPO_SCORER_SHADOW_TOKEN"),
        disagree_dir=(env.get("TAPO_SCORER_SHADOW_DISAGREE_DIR") or "").strip() or None,
        disagree_max=max(1, _env_setting(env, "TAPO_SCORER_SHADOW_DISAGREE_MAX", int,
                                         SHADOW_DISAGREE_MAX)),
        missed_max=max(1, _env_setting(env, "TAPO_SCORER_SHADOW_MISSED_MAX", int,
                                       SHADOW_MISSED_MAX)),
        timeout=_env_setting(env, "TAPO_SCORER_SHADOW_TIMEOUT", float, SHADOW_TIMEOUT),
        queue_size=max(1, _env_setting(env, "TAPO_SCORER_SHADOW_QUEUE", int,
                                       SHADOW_QUEUE_SIZE)),
        min_interval=max(0.0, _env_setting(env, "TAPO_SCORER_SHADOW_MIN_INTERVAL", float, 0.0)),
    )


SHADOW2_NAME = "shadow2"
SHADOW3_NAME = "shadow3"
SHADOW4_NAME = "shadow4"


def _load_named_shadow(env, prefix, default_name):
    env = os.environ if env is None else env
    url = (env.get(f"{prefix}_URL") or "").strip()
    log_path = (env.get(f"{prefix}_LOG") or "").strip()
    if not url or not log_path:
        return None
    return ShadowConfig(
        url=url,
        log_path=log_path,
        token=_load_secret(env, f"{prefix}_TOKEN_FILE", f"{prefix}_TOKEN"),
        disagree_dir=(env.get(f"{prefix}_DISAGREE_DIR") or "").strip() or None,
        disagree_max=max(1, _env_setting(env, f"{prefix}_DISAGREE_MAX", int,
                                         SHADOW_DISAGREE_MAX)),
        missed_max=max(1, _env_setting(env, f"{prefix}_MISSED_MAX", int, SHADOW_MISSED_MAX)),
        timeout=_env_setting(env, f"{prefix}_TIMEOUT", float, SHADOW_TIMEOUT),
        queue_size=max(1, _env_setting(env, f"{prefix}_QUEUE", int, SHADOW_QUEUE_SIZE)),
        name=(env.get(f"{prefix}_NAME") or "").strip() or default_name,
        tiles=_env_setting(env, f"{prefix}_TILES", int, None),
        min_interval=max(0.0, _env_setting(env, f"{prefix}_MIN_INTERVAL", float, 0.0)),
    )


def load_shadow2(env=None):
    """Optional second, independent shadow target from ``TAPO_SCORER_SHADOW2_*``.

    Same variables as the first shadow (``URL``, ``LOG``, ``TOKEN_FILE``/``TOKEN``,
    ``DISAGREE_DIR``, ``DISAGREE_MAX``, ``QUEUE``, ``TIMEOUT``) plus ``NAME`` (default
    ``shadow2``), which is written to every log row as ``shadow_name``. ``None`` (off) unless
    both ``..._URL`` and ``..._LOG`` are set; it never takes part in the ensemble.
    """
    return _load_named_shadow(env, "TAPO_SCORER_SHADOW2", SHADOW2_NAME)


def load_shadow3(env=None):
    """Optional third shadow target from ``TAPO_SCORER_SHADOW3_*``; same rules as
    :func:`load_shadow2` (default name ``shadow3``)."""
    return _load_named_shadow(env, "TAPO_SCORER_SHADOW3", SHADOW3_NAME)


def load_shadow4(env=None):
    """Optional fourth shadow target from ``TAPO_SCORER_SHADOW4_*``; same rules as
    :func:`load_shadow2` (default name ``shadow4``)."""
    return _load_named_shadow(env, "TAPO_SCORER_SHADOW4", SHADOW4_NAME)


def _shadow_call(url, token, body, tiles, timeout):
    """POST ``body`` to a scorer service; ``(payload, None)`` or ``(None, error_class)``.

    The error class is a short fixed word (``timeout``, ``connection``, ``http_<code>``,
    ``bad_response``); the URL and the token never leave this function.
    """
    if tiles > 1:
        url += ("&" if "?" in url else "?") + f"tiles={tiles}"
    headers = {"Content-Type": "image/jpeg"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = scorer.keep_auth_off_redirects(
        urllib.request.Request(url, data=body, headers=headers, method="POST"))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return None, f"http_{exc.code}"
    except ValueError:
        return None, "bad_response"
    except OSError as exc:      # URLError, timeouts, refused connections
        reason = getattr(exc, "reason", exc)
        timed_out = isinstance(exc, TimeoutError) or isinstance(reason, TimeoutError)
        return None, "timeout" if timed_out else "connection"
    value = payload.get("person") if isinstance(payload, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None, "bad_response"
    return payload, None



def _score_or_none(result, key):
    value = result.get(key) if isinstance(result, dict) else None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(float(value), 4)


def _log_boxes(result):
    """Person boxes of a scorer reply for the shadow log, or ``None`` when it carries none.

    ``[[x1, y1, x2, y2, score], ...]`` normalized by the reply's ``w``/``h``, rounded to
    3 decimals, best first, at most ``SHADOW_LOG_BOXES``. A reply without boxes or image
    size (older service) gives ``None``; an empty list means "no person box".
    """
    if not isinstance(result, dict):
        return None
    boxes, scores = result.get("person_boxes"), result.get("person_scores")
    w, h = result.get("w"), result.get("h")
    if not isinstance(boxes, list) or not isinstance(scores, list):
        return None
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0
               for v in (w, h)):
        return None
    out = []
    for box, score in zip(boxes, scores, strict=False):
        try:
            x1, y1, x2, y2 = (float(v) for v in box)
            score = float(score)
        except (TypeError, ValueError):
            continue
        out.append([round(min(max(x1 / w, 0.0), 1.0), 3), round(min(max(y1 / h, 0.0), 1.0), 3),
                    round(min(max(x2 / w, 0.0), 1.0), 3), round(min(max(y2 / h, 0.0), 1.0), 3),
                    round(score, 3)])
    out.sort(key=lambda b: -b[4])
    return out[:SHADOW_LOG_BOXES]


class ShadowRunner:
    """Bounded queue plus one worker thread that sends frames to the shadow service.

    ``submit`` never blocks and never raises: a full queue drops the frame and counts it.
    Everything that goes wrong in the worker is contained there, so the primary reply
    path is untouched. The URL and the token are never logged or written anywhere.
    """

    def __init__(self, config):
        self.config = config
        self._queue = queue.Queue(maxsize=max(1, config.queue_size))
        self._lock = threading.Lock()
        self.counts = {"sent": 0, "failed": 0, "dropped": 0, "disagree": 0}
        self._last_warn = None
        self._missed_last = {}   # source_id -> monotonic time of its last missed/ image
        self._last_accepted = None   # monotonic time of the last frame let through min_interval
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="scorer-" + (config.name or "shadow"), daemon=True)
        self._thread.start()

    def snapshot(self):
        with self._lock:
            return dict(self.counts)

    def _count(self, key):
        with self._lock:
            # "missed" is added on first use so the counts keys stay as before until it fires
            self.counts[key] = self.counts.get(key, 0) + 1

    def submit(self, body, tiles, source_id, result, primary_seconds, outcome=None):
        """Queue a frame. ``outcome`` is ``(shadow_person, error, seconds, payload)`` when the
        shadow was already called for this frame (ensemble mode): it is logged, not sent
        again."""
        # Sampling, not queueing: a frame inside min_interval is skipped outright, so a busy
        # target (a GPU shared with the primary) sees at most one frame per interval. Ensemble
        # outcomes are already paid for and are always logged.
        if self.config.min_interval > 0 and outcome is None:
            now = time.monotonic()
            with self._lock:
                if (self._last_accepted is not None
                        and now - self._last_accepted < self.config.min_interval):
                    self.counts["throttled"] = self.counts.get("throttled", 0) + 1
                    return
                self._last_accepted = now
        try:
            self._queue.put_nowait((body, tiles, source_id, result, primary_seconds, outcome))
        except queue.Full:
            self._count("dropped")

    def close(self):
        self._stop.set()

    def _run(self):
        while not self._stop.is_set():
            try:
                item = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self._process(*item)
            except Exception as exc:  # noqa: BLE001 - the shadow must never raise out
                log.debug("shadow item failed: %s", type(exc).__name__)

    def _process(self, body, tiles, source_id, result, primary_seconds, outcome=None):
        reused = outcome is not None
        if reused:
            shadow_person, error, shadow_seconds, payload = outcome
        else:
            started = time.monotonic()
            payload, error = _shadow_call(self.config.url, self.config.token, body,
                                          self.config.tiles or tiles, self.config.timeout)
            shadow_person = float(payload["person"]) if payload is not None else None
            shadow_seconds = time.monotonic() - started
        self._count("failed" if error else "sent")
        if error and not reused:
            self._warn(error)
        primary_person = _score_or_none(result, "person")
        # Frame fingerprint only when a log is written at all (no hashing otherwise).
        frame = hashlib.sha256(body).hexdigest()[:16] if self.config.log_path else None
        self._write_log(source_id, primary_person, _score_or_none(result, "vehicle"),
                        shadow_person, primary_seconds, shadow_seconds, error,
                        _log_boxes(result), _log_boxes(payload), frame,
                        _score_or_none(payload, "tile_person"))
        if (shadow_person is not None and primary_person is not None
                and self.config.disagree_dir
                and ((primary_person >= SHADOW_HIGH and shadow_person < SHADOW_LOW)
                     or (shadow_person >= SHADOW_HIGH and primary_person < SHADOW_LOW))):
            if self._save_disagreement(body, primary_person, shadow_person):
                self._count("disagree")
        elif (shadow_person is not None and primary_person is not None
                and self.config.disagree_dir
                and shadow_person >= SHADOW_LOW and primary_person < SHADOW_MISSED_PRIMARY):
            # Primary blind, shadow sees a person: very frequent, so rate-limited per source
            # and kept in its own capped subdirectory.
            now = time.monotonic()
            last = self._missed_last.get(source_id)
            if last is None or now - last >= SHADOW_MISSED_GAP:
                if self._save_disagreement(body, primary_person, shadow_person,
                                           "missed", self.config.missed_max):
                    self._missed_last[source_id] = now
                    while len(self._missed_last) > MISSED_SOURCES_MAX:
                        self._missed_last.pop(next(iter(self._missed_last)))
                    self._count("missed")

    def _warn(self, error):
        now = time.monotonic()
        if self._last_warn is None or now - self._last_warn >= SHADOW_WARN_SECONDS:
            self._last_warn = now
            log.warning("%s scoring failed: %s", self.config.name or "shadow", error)

    def _write_log(self, source_id, primary_person, primary_vehicle, shadow_person,
                   primary_seconds, shadow_seconds, error, primary_boxes=None,
                   shadow_boxes=None, frame=None, shadow_tile_person=None):
        row = {
            "ts": time.strftime(JOURNAL_STAMP, time.gmtime()),
            "source_id": source_id,
            "primary_person": primary_person,
            "primary_vehicle": primary_vehicle,
            "shadow_person": shadow_person,
            "primary_seconds": round(primary_seconds, 4),
            "shadow_seconds": round(shadow_seconds, 4),
            "error": error,
        }
        # Person boxes (normalized, see _log_boxes) only when the reply carried them, so old
        # readers and logs of older services stay valid.
        if frame is not None:
            row["frame"] = frame
        if self.config.name:
            row["shadow_name"] = self.config.name
        if primary_boxes is not None:
            row["primary_boxes"] = primary_boxes
        if shadow_boxes is not None:
            row["shadow_boxes"] = shadow_boxes
        if shadow_tile_person is not None:
            row["shadow_tile_person"] = shadow_tile_person
        path = self.config.log_path
        if not path:
            return
        try:
            new = not os.path.exists(path)
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(row) + "\n")
            if new:
                os.chmod(path, 0o600)
        except OSError as exc:
            log.warning("shadow log write failed: %s", type(exc).__name__)

    def _save_disagreement(self, body, primary_person, shadow_person, subdir=None,
                           limit=None):
        directory = self.config.disagree_dir
        limit = limit or self.config.disagree_max
        try:
            os.makedirs(directory, mode=0o700, exist_ok=True)
            os.chmod(directory, 0o700)
            if subdir:
                directory = os.path.join(directory, subdir)
                os.makedirs(directory, mode=0o700, exist_ok=True)
                os.chmod(directory, 0o700)
            now = time.time()
            stem = (time.strftime("%Y%m%dT%H%M%S", time.gmtime(now))
                    + f"{int(now * 1000) % 1000:03d}"
                    + f"_p{primary_person:.2f}_s{shadow_person:.2f}")
            path = os.path.join(directory, stem + ".jpg")
            n = 1
            while os.path.exists(path):
                path = os.path.join(directory, f"{stem}-{n}.jpg")
                n += 1
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(body)
            names = sorted(n for n in os.listdir(directory) if n.endswith(".jpg"))
            for old in names[:-limit]:
                try:
                    os.unlink(os.path.join(directory, old))
                except OSError:
                    pass
            return True
        except OSError as exc:
            log.warning("shadow disagreement save failed: %s", type(exc).__name__)
            return False
