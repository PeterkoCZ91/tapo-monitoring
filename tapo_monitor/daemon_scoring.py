"""Scorer calls, the score-result cache and the scorer watchdogs split out of daemon.py.

Re-exported from :mod:`tapo_monitor.daemon`, so ``daemon.<name>`` keeps working.
"""

from __future__ import annotations

import collections
import os
import threading
import time as _time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

from . import (
    health,
    notify,
    scorer,
    snapshot,
)
from .config import (
    CameraConfig,
)
from .daemon_night import (  # noqa: F401
    FIRMWARE_CHANGE_WINDOW,
    IR_NIGHT_VISION,
    RECALL_REPEAT_SECONDS,
    SMART_NIGHT_VISION,
    _digest_firmware,
    _night_at,
    effective_night,
    expected_night_vision_mode,
    plan_night_vision_mode,
    recall_failure_repeat,
    update_outage,
)
from .daemon_state import log

# A single transient scorer timeout would otherwise flip the whole frame to passthrough
# (unfiltered spam). Retry once after this delay before degrading.
SCORER_RETRY_DELAY = 0.5


# Frames of one extracted sequence scored at once. Scoring a remote site's frames is
# bound by its uplink (six 1280 px frames took 5.9 s one by one, 3.5 s together, with
# identical scores); downscaling instead is not an option — it moved gray-band scores by
# up to 0.45. The scoring service is threaded, so a few concurrent requests are cheap.
SCORE_PARALLEL = 4


def holds_unscored(cfg: CameraConfig, astronomical_night: bool) -> bool:
    """Whether an unscored frame of this camera is held now (``unscored_at_night: hold``
    during the camera's :func:`effective_night`) instead of passed through."""
    return (cfg.scorer.unscored_at_night == "hold"
            and effective_night(cfg, astronomical_night))


def scorer_threshold(cfg: CameraConfig, astronomical_night: bool) -> float:
    """The scorer threshold this camera applies now: ``night_threshold`` during its night.

    The camera's night is :func:`effective_night` — the astral night with its ``schedule``
    applied, the same night that picks its IR plan — so an ``always_night`` camera uses
    ``night_threshold`` around the clock. Unset, ``threshold`` holds day and night.
    """
    night_threshold = cfg.scorer.night_threshold
    if night_threshold is not None and effective_night(cfg, astronomical_night):
        return night_threshold
    return cfg.scorer.threshold


def score_for(cfg: CameraConfig):
    """Build score(image_path) -> float|None for a camera, or None if no scorer configured."""
    if not cfg.scorer.url:
        return None
    source_id = scorer.source_id_for_camera(cfg.name)

    def score_remote(image_path):
        return scorer.score(cfg.scorer, image_path, timeout=cfg.scorer.timeout,
                                  tiles=cfg.scorer.tiles, source_id=source_id,
                                  ignore_zones=scorer.zones_for_lens(
                                      cfg.scorer, snapshot.frame_lens(image_path)),
                                  max_person_box=cfg.scorer.max_person_box,
                                  ignore_boxes=cfg.scorer.ignore_boxes,
                                  ignore_boxes_mode=cfg.scorer.ignore_boxes_mode,
                                  alert_zones=cfg.scorer.alert_zones,
                                  alert_zones_mode=cfg.scorer.alert_zones_mode,
                                  faces=cfg.sd_prefer_face)

    def score(image_path):
        started = _time.monotonic()
        result = score_remote(image_path)
        if result is None:
            elapsed = _time.monotonic() - started
            if elapsed >= cfg.scorer.timeout:
                # The service hung rather than refused: a retry costs another full timeout
                # for every scored frame of every tick, which stalls the whole pass. Give
                # up now and let the caller degrade to passthrough.
                log.warning("scorer for %s hung (%.1fs); skipping retry", cfg.name, elapsed)
                return None
            # A fast failure is a blip (connection refused, restart) — one retry keeps a
            # whole burst from being spammed through passthrough.
            log.info("scorer retry for %s after %.2fs failure", cfg.name, elapsed)
            _time.sleep(SCORER_RETRY_DELAY)
            result = score_remote(image_path)
        if result is not None:
            _remember_score_result(cfg.name, image_path, result)
            boxes[image_path] = scorer.subject_box(result)
            heights[image_path] = result.get("h")
            face_boxes[image_path] = scorer.frame_faces(result)
        return (None if result is None
                else scorer.subject_score(result, threshold=cfg.scorer.threshold))

    boxes: dict = {}   # frame path -> subject box; lets sharpness be judged on the subject
    face_boxes: dict = {}   # frame path -> face boxes (None = unknown), for sd_prefer_face
    heights: dict = {}   # frame path -> frame height in px from the scorer answer
    score.boxes = boxes  # type: ignore[attr-defined]
    score.heights = heights  # type: ignore[attr-defined]
    score.faces = face_boxes  # type: ignore[attr-defined]
    return score


# Alias so passes can accept a ``score_for`` collaborator without losing the default.
_default_score_for = score_for


_SCORE_RESULTS: collections.OrderedDict = collections.OrderedDict()


_SCORE_RESULTS_MAX = 64


_SCORE_RESULTS_LOCK = threading.Lock()


def _score_key(camera, path):
    try:
        return (camera, str(path), os.stat(path).st_mtime_ns)
    except OSError:
        return None


def _remember_score_result(camera, path, result):
    """Keep the scorer answer for a frame so a later subject crop need not ask again."""
    key = _score_key(camera, path)
    if key is None:
        return
    with _SCORE_RESULTS_LOCK:
        _SCORE_RESULTS[key] = result
        while len(_SCORE_RESULTS) > _SCORE_RESULTS_MAX:
            _SCORE_RESULTS.popitem(last=False)


def _recall_score_result(camera, path):
    """The answer remembered for this exact file (same name and mtime), else None."""
    key = _score_key(camera, path)
    if key is None:
        return None
    with _SCORE_RESULTS_LOCK:
        return _SCORE_RESULTS.get(key)


def _entry_score(entry):
    """An outbox entry's stored score as the SubjectScore the send path expects."""
    if not entry.score:
        return None
    return scorer.SubjectScore(entry.score.get("person", 0.0), entry.score.get("animal", 0.0),
                               entry.score.get("persons"))


def _score_all(score, frames, parallel=SCORE_PARALLEL):
    """Scores of ``frames`` in order, with at most ``parallel`` requests in flight.

    Same answers as scoring one by one; only the wall time changes. A single frame is
    scored inline, without a thread.
    """
    frames = list(frames)
    if len(frames) < 2 or parallel == 1:
        return [score(f) for f in frames]
    with ThreadPoolExecutor(max_workers=min(parallel, len(frames))) as pool:
        return list(pool.map(score, frames))


def _fetch_scorer_metrics(url, timeout=5.0, token=None):
    """GET the shared scorer's /metrics as a dict (bearer ``token`` if given). Raises on failure."""
    import json as _json
    import urllib.request
    request = urllib.request.Request(url, headers=scorer.auth_headers(token))
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return _json.loads(response.read().decode("utf-8"))


def apply_active_scorers(cameras, state):
    """Restore the persisted active scorer URL of each candidate list, if still valid."""
    scorer.restore_active([cfg.scorer for cfg in cameras], state.active_scorers)


def watch_scorer_switches(state):
    """Record every scorer failover/return in ``state`` and save it with the health file."""
    def on_switch(primary, index):
        if index:
            state.active_scorers[primary] = index
        else:
            state.active_scorers.pop(primary, None)
        if state.health_path:
            health.save_state(state.health_path, state, logger=log)
    scorer.add_switch_listener(on_switch)


# A scorer that is down this long is worth a notice; a shorter blip is only logged.
SCORER_DOWN_NOTICE_AFTER = 600


def _scorer_label(url):
    """``host:port`` of a scorer URL for an operator message, never its userinfo or path."""
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname or "unknown"
    if ":" in host:  # keep an IPv6 literal unambiguous next to the port
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError:
        port = None
    return f"{host}:{port}" if port is not None else host


def watch_scorer_health(app, secrets, notice_after=None):
    """Probe the scorers outside of scoring and tell the operator when one stays down.

    A candidate must be down for ``notice_after`` seconds before the operator hears of it,
    and the "answers again" notice follows only an announced outage, so a flapping link
    produces nothing instead of a down/up pair per blip. Every transition is still logged.
    """
    delay = SCORER_DOWN_NOTICE_AFTER if notice_after is None else notice_after
    lock = threading.Lock()
    pending = {}      # url -> timer of a down notice not yet sent
    announced = set()  # urls whose down notice went out

    def send(text):
        notify.send_operational(secrets["telegram_token"], secrets["telegram_chat"], text)

    def announce_down(url):
        host = _scorer_label(url)
        with lock:
            if pending.pop(url, None) is None:
                return
            announced.add(url)
        send(f"🟠 Scorer {host} is not answering /health; scoring uses another candidate")

    def on_health(url, healthy):
        host = _scorer_label(url)
        with lock:
            timer = pending.pop(url, None)
            if timer is not None:
                timer.cancel()
            was_announced = url in announced
            if healthy:
                announced.discard(url)
            elif not was_announced:
                timer = threading.Timer(delay, announce_down, args=(url,))
                timer.daemon = True
                pending[url] = timer
                timer.start()
        if healthy and was_announced:
            send(f"🟢 Scorer {host} answers again")
    scorer.add_health_listener(on_health)
    scorer.start_probes([cfg.scorer for cfg in app.cameras])
