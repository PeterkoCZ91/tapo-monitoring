"""Hub polling, the hub clip queue and pending-hub delivery split out of daemon.py.

Re-exported from :mod:`tapo_monitor.daemon`, so ``daemon.<name>`` keeps working.
"""

from __future__ import annotations

import functools
import json
import math
import os
import shutil
from dataclasses import dataclass
from typing import TYPE_CHECKING

from . import (
    detection,
    health,
    hubclient,
    incident,
    monitor,
    notify,
    runtime_state,
    sdworker,
    sentlog,
    snapshot,
)
from .atomicjson import write_json_atomic
from .config import (
    AppConfig,
    CameraConfig,
    resolve_hub_credentials,
)
from .daemon_alert import (  # noqa: F401
    PERSON_PHOTO,
    _app_silenced,
    _archive_copy,
    _clips,
    _default_time_str,
    _deliver_alert_photo,
    _discard_job_frame,
    _drop_job_dirs,
    _note_outbox,
    _review_log_configured,
    _select_recording_frame,
    alert_gate,
    camera_muted,
    configure_outbox,
    outbox_default_dir,
    outbox_pass,
    photo_had_person,
    resolve_outbox,
    send_alert_photo,
)
from .daemon_imaging import _caption_describe, _safe_unlink
from .daemon_scoring import _default_score_for, holds_unscored
from .daemon_state import PENDING_MAX_AGE, log  # noqa: E402

if TYPE_CHECKING:
    from .daemon import MonitorState


# hubpoll delivery retry: a failed Telegram send of a hub alert is retried this many
# times in total (first attempt included), one HUB_RETRY_DELAY apart, and dropped once
# the entry is older than HUB_PENDING_TTL. Bounded like pending_sd: never a black hole.
HUB_RETRY_MAX_ATTEMPTS = 4


HUB_RETRY_DELAY = 60


HUB_PENDING_TTL = PENDING_MAX_AGE


# ``hub_clip_worker``: a clip job that has not come back this long after it was handed to
# the worker is given up on and the alert is built from a live frame instead. The download
# and the decoder have their own, shorter timeouts; this bounds a stuck thread.
HUB_CLIP_JOB_TIMEOUT = 150


# A queued clip whose deciding step raised on the loop is tried this many times in all.
HUB_CLIP_FINISH_ATTEMPTS = 2


# A persisted hub cursor older than this is clamped forward on restore, so a long outage
# costs at most this much replayed history rather than a flood of stale alerts.
HUB_CURSOR_MAX_AGE = 4 * 3600


# Hub inactivity watchdog: the clip index answers windows up to ~90 days and times out
# beyond that; one query per camera per day, a failed one is retried after an hour.
HUB_INACTIVITY_WINDOW = 90 * 86400


HUB_INACTIVITY_CHECK_EVERY = 86400


HUB_INACTIVITY_RETRY = 3600


def _default_hub_frame(cfg: CameraConfig):
    """Build grab() -> image path|None for one hubpoll camera, via the go2rtc sidecar."""
    def grab():
        return snapshot.capture_go2rtc(cfg.go2rtc_src, timeout=cfg.rtsp_timeout)
    return grab


def _default_hub_client(cfg: CameraConfig, state: MonitorState, now):  # pragma: no cover
    """Return the held :class:`hubclient.HubClient` for this camera's hub, creating it once.

    Keyed by hub host: cameras sharing a hub share the one session that hub tolerates.
    """
    client = state.hub_clients.get(cfg.hub_host)
    if client is None:
        email, password = resolve_hub_credentials(cfg)
        client = hubclient.HubClient(
            lambda: hubclient.kasa_session(cfg.hub_host, email, password))
        state.hub_clients[cfg.hub_host] = client
    return client


def fetch_hub_clip_frames(cfg, device, clip, password, *, download=None, extract=None,
                          tmp=None):
    """Download one hub clip and cut its frame(s) into a pid-named job dir.

    Clip and frames share one ``sdjob_<pid>_*`` dir, so a daemon killed mid-job leaves
    something :func:`sdworker.clean_orphan_job_dirs` clears at the next start. The clip
    is always removed; the dir goes too unless frames came out (the caller owns those and
    :func:`_deliver_hub_frames` drops the dir with the last one). Returns one path, a
    list, or an empty result.
    """
    download = download or hubclient.download_clip
    end = clip.get("end_time") or clip["start_time"] + 15
    job = sdworker.job_dir(tmp)
    keep = False
    try:
        clip_path = os.path.join(job, "clip.ts")
        got = download(cfg.hub_host, password, device["device_id"], device["mac"],
                       clip["start_time"], end, clip_path)
        if not got:
            return []
        if extract is not None:
            result = extract(got, job, end - clip["start_time"])
        elif not cfg.scorer.url:
            result = snapshot.frame_from_clip(got, out_dir=job, rotate=cfg.rotate)
        else:
            result = snapshot.frames_from_clip(
                got, duration=end - clip["start_time"], out_dir=job, rotate=cfg.rotate)
        keep = bool(result)
        return result
    finally:
        if keep:
            _safe_unlink(os.path.join(job, "clip.ts"))
        else:
            shutil.rmtree(job, ignore_errors=True)


def _default_clip_frame(cfg: CameraConfig, device):  # pragma: no cover
    """Download once and extract candidates spanning the recorded event."""
    _, password = resolve_hub_credentials(cfg)

    def fetch(clip):
        return fetch_hub_clip_frames(cfg, device, clip, password)
    return fetch


def close_hub_clients(state: MonitorState):
    """Release every held hub session. Never raises.

    A hub of this class tolerates one session at a time, so a session left dangling by a
    stopped daemon keeps the slot until the hub times it out — and the next start is then
    accepted and dropped again. Closing on the way out is what keeps a restart cheap.
    """
    for host, client in list(state.hub_clients.items()):
        try:
            client.close()
        except Exception:  # noqa: BLE001 - shutdown must not fail on a dead session
            log.debug("closing the hub session for %s failed", host, exc_info=True)
    state.hub_clients.clear()


def hubpoll_decoder_warning(app: AppConfig, available):
    """The warning a hubpoll site needs at startup, or None. Pure.

    A hub clip is only an alert once a decoder turns it into a frame, and that decoder is
    looked up at the moment of an event — so a missing one shows up as "no frame" hours
    later, per event, and looks like a camera or network fault. Said once at startup, it
    is a two-line fix instead of a day of chasing the hub.
    """
    if available:
        return None
    names = [cfg.name for cfg in app.cameras if "hubpoll" in cfg.detection.sources]
    if not names:
        return None
    return (f"{snapshot.DECODER} is not on PATH: hubpoll camera(s) "
            f"{', '.join(names)} can download clips but not turn them into frames, "
            f"so every event will be dropped as no_frame")


def hub_cursor_default_path(env=None, home=None):
    """Sibling of the health state file (same XDG rules, TAPO_HUB_CURSOR_FILE override)."""
    env = os.environ if env is None else env
    override = env.get("TAPO_HUB_CURSOR_FILE")
    if override:
        return os.path.expanduser(override)
    return os.path.join(os.path.dirname(health.default_state_path(env, home)),
                        "hub_cursor.json")


def hub_inactivity_default_path(env=None, home=None):
    """``hub_inactivity.json`` next to the hub cursor file."""
    return os.path.join(os.path.dirname(hub_cursor_default_path(env, home)),
                        "hub_inactivity.json")


def save_hub_cursor(path, cursor, logger=None):
    """Atomically persist the per-camera hub cursor (mode 0600). Returns success."""
    return write_json_atomic(path, lambda: {"version": 1, "cursor": cursor},
                             prefix=".hubcursor-", logger=logger,
                             failure="hub cursor save failed", sort_keys=True)


def load_hub_cursor(path, now, logger=None, max_age=HUB_CURSOR_MAX_AGE):
    """Load the persisted cursor, clamped to ``now - max_age``; {} when absent/invalid."""
    try:
        with open(path, encoding="utf-8") as fh:
            payload = json.load(fh)
        raw = payload["cursor"]
        if payload.get("version") != 1 or not isinstance(raw, dict):
            raise ValueError("unsupported hub cursor file")
        out = {}
        for name, value in raw.items():
            if (not isinstance(name, str) or isinstance(value, bool)
                    or not isinstance(value, (int, float)) or not math.isfinite(value)):
                raise ValueError("bad hub cursor entry")
            out[name] = min(max(float(value), now - max_age), now)
        return out
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, TypeError, KeyError) as exc:
        if logger is not None:
            logger.warning("hub cursor load failed: %s", exc)
        return {}


def _hub_clip_audit(clip):
    """Optional audit fields describing one hub clip: its ``video_type`` and length. Pure."""
    length = None
    try:
        length = round(float(clip["end_time"]) - float(clip["start_time"]), 1)
    except (KeyError, TypeError, ValueError):
        pass
    return {"video_type": clip.get("video_type"), "clip_s": length}


def process_pending_hub(app, state, *, now, secrets):
    """Retry hub alerts whose Telegram delivery failed; bounded by attempts and TTL."""
    cfg_by_name = {c.name: c for c in app.cameras}
    remaining = []
    for entry in state.pending_hub:
        cfg = cfg_by_name.get(entry["camera"])
        event = {"start_time": entry["start_time"]}
        if cfg is None or now - entry["queued_at"] > HUB_PENDING_TTL:
            log.info("drop hub alert for %s: too old or camera gone (age=%ds)",
                     entry["camera"], int(now - entry["queued_at"]))
            _discard_job_frame(entry["image"])
            continue
        if now < entry["due_at"]:
            remaining.append(entry)
            continue
        if not os.path.exists(entry["image"]):
            log.warning("drop hub alert for %s: retry frame is gone", cfg.name)
            _drop_job_dirs([entry["image"]])
            continue
        entry["attempts"] += 1
        ok = send_alert_photo(cfg, secrets, entry["image"], entry["caption"],
                              score=entry["score"],
                              incident=incident.incident_id(cfg.name, event),
                              send_path="hubpoll_retry", etype=entry.get("etype", "motion"))
        monitor.audit_event(cfg, event, "motion", "hubpoll", "send", score=entry["score"],
                            threshold=cfg.scorer.threshold if entry["score"] is not None else None,
                            telegram=ok, reason="retry", extra=entry.get("audit_extra"))
        if ok:
            log.info("alert hub clip sent for %s on retry %d [hubpoll]",
                     cfg.name, entry["attempts"])
            _, on_alert = alert_gate(state, cfg.name, app.alerts.cooldown, now,
            separate_vehicle_cooldown=cfg.separate_vehicle_cooldown)
            on_alert("motion", event, score=entry["score"], threshold=cfg.scorer.threshold)
            _discard_job_frame(entry["image"])
        elif entry["attempts"] >= HUB_RETRY_MAX_ATTEMPTS:
            log.warning("drop hub alert for %s: delivery failed %d times",
                        cfg.name, entry["attempts"])
            _discard_job_frame(entry["image"])
        else:
            entry["due_at"] = now + HUB_RETRY_DELAY
            remaining.append(entry)
    state.pending_hub = remaining


def run_hubpoll_pass(app: AppConfig, cam_clients, state: MonitorState, *, now, secrets,
                     night=True, hub_for=None, frame_for=None, time_str=None,
                     score_for=None, clip_frame_for=None, hub_worker=None):
    """Turn clips indexed on the hub into scored alerts, for cameras that use ``hubpoll``.

    A standalone pass on purpose: the sampler only advances groups the getEvents path
    created, and a battery camera creates none. So this triggers (a new clip on the hub),
    captures (stored clip, then go2rtc fallback), scores, gates and sends on its own, reusing the existing scorer,
    cooldown gate and sender unchanged.

    The per-camera cursor is the newest clip start already consumed. It is advanced even
    when a clip yields no alert — a clip we could not turn into a frame must not be retried
    forever — and it starts at ``now`` on the first pass, so a hub full of stored clips does
    not arrive as an alert storm at startup.

    A camera the hub reports as recording 24/7 is resolved but never polled for clips:
    every clip on such a camera would look identical to a triggered one, and hubpoll has no
    confirmed way to tell them apart yet (see ``docs/battery-cameras-on-a-hub.md``).

    A camera with ``hub_clip_worker`` (and a ``hub_worker``, :class:`sdworker.SdWorker`)
    does not wait for the download: a new clip is queued in ``state.pending_hub_clips``,
    saved with the runtime state before the cursor moves past it, and a worker thread
    (one per hub) downloads it and cuts the frames. A later pass collects the frames and
    scores, gates and sends exactly as the inline path does (:func:`_deliver_hub_frames`).
    """
    hub_for = hub_for or _default_hub_client
    frame_for = frame_for or _default_hub_frame
    clip_frame_for = clip_frame_for or _default_clip_frame
    time_str = time_str or _default_time_str
    score_for = score_for or _default_score_for
    cooldown = app.alerts.cooldown
    cursor_before = dict(state.hub_cursor)
    alerted_before = dict(state.hub_inactive_alerted)
    try:
        _run_hubpoll_cameras(app, cam_clients, state, now=now, secrets=secrets,
                             night=night, hub_for=hub_for, frame_for=frame_for,
                             time_str=time_str, score_for=score_for,
                             clip_frame_for=clip_frame_for, cooldown=cooldown,
                             hub_worker=hub_worker)
        if hub_worker is not None:
            process_hub_clip_queue(app, state, hub_worker, now=now, secrets=secrets,
                                   frame_for=frame_for, score_for=score_for,
                                   time_str=time_str, clip_frame_for=clip_frame_for,
                                   cooldown=cooldown, night=night)
        check_hub_inactivity(app, state, now=now, secrets=secrets, night=night,
                             hub_for=hub_for)
    finally:
        if state.pending_hub:
            try:
                process_pending_hub(app, state, now=now, secrets=secrets)
            except Exception:  # noqa: BLE001 - must not skip the cursor save below
                log.exception("hub: retrying queued alerts failed")
        if state.hub_cursor != cursor_before:
            # The queue first: a crash between the two writes replays a clip (it is queued
            # once anyway); the other order would lose it.
            runtime_state.save_if_changed(state, now, logger=log)
        if state.hub_cursor_path and state.hub_cursor != cursor_before:
            save_hub_cursor(state.hub_cursor_path, state.hub_cursor, logger=log)
        if state.hub_inactive_path and state.hub_inactive_alerted != alerted_before:
            save_hub_cursor(state.hub_inactive_path, state.hub_inactive_alerted, logger=log)


def check_hub_inactivity(app, state, *, now, secrets, night, hub_for):
    """One Telegram notice when a hubpoll camera's hub has indexed no clip for N days.

    Opt-in per camera (``inactivity_alert_days``). The newest clip comes from the hub
    itself (one query per camera per day, 90-day window) merged with any clip this process
    already consumed, so a restart does not depend on in-memory state. A failed query sends
    nothing. After a notice the next one needs a newer clip or another N days of silence,
    so a quiet site is told once rather than on every pass. A muted camera stays silent and
    is told when it is unmuted, if still inactive.
    """
    for cfg in app.cameras:
        days = cfg.inactivity_alert_days
        if not days or "hubpoll" not in cfg.detection.sources:
            continue
        device = state.hub_devices.get(cfg.name)
        if device is None or device.get("record_24h"):
            continue
        if camera_muted(cfg, night, now):
            continue
        if now < state.hub_inactive_next_check.get(cfg.name, 0):
            continue
        client = hub_for(cfg, state, now)
        if client is None:
            continue
        try:
            ok, clip = client.latest_clip(device["device_id"], device["mac"],
                                          now - HUB_INACTIVITY_WINDOW, now, now=now)
        except Exception as exc:  # noqa: BLE001 - a watchdog must never break the poll
            log.warning("hub inactivity check for %s failed: %s", cfg.name, type(exc).__name__)
            ok, clip = False, None
        if not ok:
            state.hub_inactive_next_check[cfg.name] = now + HUB_INACTIVITY_RETRY
            continue
        state.hub_inactive_next_check[cfg.name] = now + HUB_INACTIVITY_CHECK_EVERY
        seen = [t for t in (clip["start_time"] if clip else None,
                            state.hub_last_clip.get(cfg.name)) if t is not None]
        # No clip in the whole window: idle for at least the window (>= any valid N).
        last = max(seen) if seen else now - HUB_INACTIVITY_WINDOW
        limit = days * 86400
        if now - last <= limit:
            continue
        alerted_at = state.hub_inactive_alerted.get(cfg.name)
        if alerted_at is not None and alerted_at >= last and now - alerted_at < limit:
            continue
        idle = notify.format_duration(now - last)
        text = (f"💤 camera '{cfg.name}': no hub clip for over {days} day(s)"
                f" (last {idle} ago)" if seen else
                f"💤 camera '{cfg.name}': no hub clip in the last 90 days")
        if notify.send_operational(secrets["telegram_token"], secrets["telegram_chat"], text):
            state.hub_inactive_alerted[cfg.name] = now
            log.info("hub inactivity notice sent for %s", cfg.name)
        else:
            log.warning("hub inactivity notice delivery failed for %s", cfg.name)


def _run_hubpoll_cameras(app, cam_clients, state, *, now, secrets, night, hub_for,
                         frame_for, time_str, score_for, clip_frame_for, cooldown,
                         hub_worker=None):
    for cfg in app.cameras:
        if "hubpoll" not in cfg.detection.sources:
            continue
        if now - state.hub_last_poll.get(cfg.name, 0) < cfg.hub_poll_interval:
            continue
        client = hub_for(cfg, state, now)
        if client is None:
            continue
        device = state.hub_devices.get(cfg.name)
        if device is None:
            device = hubclient.match_camera(
                client.list_cameras(now), name=cfg.name,
                mac=cfg.hub_device_mac, device_id=cfg.hub_device_id)
            if device is None:
                # Either the hub is away (its client is backing off, nothing to say) or it
                # answered a list this camera is not in — pin hub_device_mac in that case.
                state.events_reachable[cfg.name] = bool(client.connected)
                if client.connected:
                    log.warning("hubpoll %s: no matching camera in the hub's device list",
                                cfg.name)
                continue
            state.hub_devices[cfg.name] = device
            state.hub_last_ok[cfg.name] = now
            log.info("hubpoll %s: resolved to hub camera %r (%s)",
                     cfg.name, device["alias"], device["model"])
            if device["record_24h"]:
                # hubpoll's whole model is "a new clip is a triggered event" — true for the
                # event-only cameras this path was built and measured against, false for a
                # camera the hub has switched to continuous recording, where every indexed
                # segment would otherwise be scored and alerted on as motion. Refuse rather
                # than guess from video_type, whose values are not confirmed for this fleet.
                log.warning(
                    "hubpoll %s: hub reports 24/7 recording (plan_24h_record) for this "
                    "camera; hubpoll cannot yet tell a continuous segment from a triggered "
                    "clip, so alerts stay disabled for it — see "
                    "docs/battery-cameras-on-a-hub.md", cfg.name)
        state.hub_last_poll[cfg.name] = now
        if device["record_24h"]:
            continue
        cursor = state.hub_cursor.get(cfg.name)
        if cursor is None:
            state.hub_cursor[cfg.name] = now
            log.info("hubpoll %s: cursor started at now (history not replayed)", cfg.name)
            continue
        clips = client.search_clips(device["device_id"], device["mac"], cursor, now, now=now)
        state.events_reachable[cfg.name] = bool(client.connected)
        if client.connected:
            state.hub_last_ok[cfg.name] = now
        if not clips:
            continue
        grab = frame_for(cfg)
        clip_fetch = clip_frame_for(cfg, device)
        score = score_for(cfg)
        can_alert, on_alert = alert_gate(state, cfg.name, cooldown, now,
            separate_vehicle_cooldown=cfg.separate_vehicle_cooldown)
        # night_only/quiet_hours camera outside its window: drain the cursor silently,
        # exactly as the getEvents path drains its watermark, so the window edge does
        # not replay the whole gap.
        muted = camera_muted(cfg, night, now)
        for clip in clips:
            if clip["start_time"] <= cursor:
                # The hub's window is inclusive and it re-lists a clip that is still the
                # newest one; dedup here as well as in the client, so a re-list can never
                # re-alert.
                continue
            state.hub_cursor[cfg.name] = clip["start_time"]
            state.hub_last_clip[cfg.name] = max(
                clip["start_time"], state.hub_last_clip.get(cfg.name, 0))
            if muted:
                continue
            if cfg.hub_clip_worker and hub_worker is not None:
                _queue_hub_clip(state, cfg, clip, now)
                continue
            # A hub clip is a triggered recording, not a classified detection: the camera
            # does not tell us what it saw, so it is gated as bare motion and the scorer
            # decides.
            etype = "motion"
            # Normalized like a getEvents entry, so a hub event reads the same way downstream.
            event = detection.normalize_event({"start_time": clip["start_time"]},
                                              getattr(cfg, "event_profile", None))
            clip_extra = _hub_clip_audit(clip)
            # The clip is fetched first because the clip *is* the event: it carries the
            # moment of detection and arrives in a few seconds. A live grab only happens
            # once the poll has noticed the clip — 20-30 s later, by which time the camera
            # is usually asleep again and the frame shows an empty scene. Measured against
            # the real hub: ~3 MB and 3-5 s per event, which buys a frame that matches the
            # detection instead of one that merely follows it.
            image = clip_fetch(clip)
            if not image:
                # One retry: the download costs a few seconds, transient refusals were
                # observed in production that the same call reproduced fine a minute later,
                # and the clip is the only frame that matches the event. The message says
                # "no frame", not "download failed" — the download is only one of the two
                # steps here, and naming the wrong one sent a real investigation astray.
                log.info("hubpoll %s: no frame from the clip at %s; retrying once",
                         cfg.name, int(clip["start_time"]))
                image = clip_fetch(clip)
            if not image:
                log.info("hubpoll %s: clip unavailable for %s; trying a live frame",
                         cfg.name, int(clip["start_time"]))
                image = grab()
            if not image:
                log.info("hubpoll %s: no frame for the clip at %s; skipping",
                         cfg.name, int(clip["start_time"]))
                monitor.audit_event(cfg, event, etype, "hubpoll", "drop", reason="no_frame",
                                    extra=clip_extra)
                continue
            _deliver_hub_frames(cfg, state, clip, event, etype, image, clip_extra,
                                HubDelivery(score=score, can_alert=can_alert,
                                            on_alert=on_alert, secrets=secrets,
                                            time_str=time_str, now=now,
                                            hold_unscored=holds_unscored(cfg, night)))


@dataclass(frozen=True)
class HubDelivery:
    """Scoring, gating and send context shared by every frame of one hub clip."""

    score: object
    can_alert: object
    on_alert: object
    secrets: dict
    time_str: object
    now: float
    hold_unscored: bool = False
    path: str = "hubpoll"


def _deliver_hub_frames(cfg, state, clip, event, etype, image, clip_extra, delivery):
    """Score, gate and send the frame(s) a hub clip produced; queue a failed send for retry.

    Shared by the inline path and the clip worker, so a clip decided on either is judged
    identically. ``image`` is one path or a list; every frame not queued for a retry is
    deleted on the way out. Returns the caption of the delivered photo, else None.
    """
    score, can_alert, on_alert = delivery.score, delivery.can_alert, delivery.on_alert
    secrets, time_str, now = delivery.secrets, delivery.time_str, delivery.now
    hold_unscored, path = delivery.hold_unscored, delivery.path
    frames = image if isinstance(image, list) else [image]
    queued_image = None
    try:
        image, s = (frames[0], None) if score is None else _select_recording_frame(
            cfg, event, etype, frames, score, path=path, keep_below=True,
            audit_extra=clip_extra)
        if score is not None and s is None and hold_unscored:
            # scorer.unscored_at_night: hold - no unverified hub photo at night.
            log.warning("scorer unavailable at night; %s %s clip held", path, cfg.name)
            monitor.audit_event(cfg, event, etype, path, "scorer_unavailable",
                                reason="held_at_night", extra=clip_extra)
            sentlog.archive_review_if_configured(
                image, {**sentlog.review_meta(cfg.name, "hold", etype, None, event),
                        **{k: v for k, v in clip_extra.items() if v is not None}})
            return None
        if score is not None and s is None:
            log.warning("scorer unavailable; %s passes %s frame through", path, cfg.name)
        elif s is not None and s < cfg.scorer.threshold:
            log.info("drop hub clip: score %.2f below threshold %.2f",
                     s, cfg.scorer.threshold)
            monitor.audit_event(cfg, event, etype, path, "drop", score=s,
                                threshold=cfg.scorer.threshold,
                                reason="below_threshold", extra=clip_extra)
            # Same review-log the sampler's hold uses (no-op unless TAPO_REVIEW_LOG_DIR).
            sentlog.archive_review_if_configured(
                image, {**sentlog.review_meta(cfg.name, "drop", etype, s, event),
                        **{k: v for k, v in clip_extra.items() if v is not None}})
            return None
        if not can_alert(etype, event):
            log.info("skip hub clip: cooldown active [%s]", path)
            monitor.audit_event(cfg, event, etype, path, "cooldown", score=s,
                                threshold=cfg.scorer.threshold if s is not None else None,
                                extra=clip_extra)
            return None
        description = _caption_describe(cfg, secrets["groq_key"], image, secrets.get("vision"))
        caption = notify.build_caption(
            monitor.TYPE_EMOJI.get(etype, "👁"), time_str(clip),
            description=description or None, score=s, camera=notify.caption_camera(cfg),
        )
        ok = send_alert_photo(cfg, secrets, image, caption, score=s,
                              incident=incident.incident_id(cfg.name, event),
                              send_path=path, etype=etype)
        monitor.audit_event(cfg, event, etype, path, "send", score=s,
                            threshold=cfg.scorer.threshold if score is not None else None,
                            telegram=ok, extra=clip_extra)
        if ok:
            log.info("alert hub clip sent for %s (score=%s) [%s]",
                     cfg.name, f"{s:.2f}" if s is not None else "n/a", path)
            on_alert(etype, event, score=s,
                     threshold=cfg.scorer.threshold if score is not None else None)
            return caption
        log.warning("hub clip Telegram delivery failed for %s; retry queued",
                    cfg.name)
        # The cursor is already past this clip, so this queue is the only
        # remaining copy: keep the chosen frame for a bounded retry.
        state.pending_hub.append({
            "camera": cfg.name, "start_time": clip["start_time"],
            "image": image, "caption": caption, "score": s, "etype": etype,
            "attempts": 1, "queued_at": now, "due_at": now + HUB_RETRY_DELAY,
            "audit_extra": clip_extra,
        })
        queued_image = image
    finally:
        for frame in frames:
            if frame != queued_image:
                _safe_unlink(frame)
        _drop_job_dirs(frames)


def _queue_hub_clip(state, cfg, clip, now):
    """Remember a new hub clip for the worker; a clip already queued is not added twice."""
    start = clip["start_time"]
    if any(e["camera"] == cfg.name and e["start_time"] == start
           for e in state.pending_hub_clips):
        return
    state.pending_hub_clips.append({
        "camera": cfg.name, "start_time": start, "end_time": clip.get("end_time"),
        "video_type": clip.get("video_type"), "queued_at": now})
    log.info("hubpoll %s: clip at %s queued for the worker", cfg.name, int(start))


def _hub_clip_job(fetch, clip, name):
    """The worker's half: download the clip and cut its frames, one retry. Never touches
    daemon state. Returns a list of frame paths (empty when the clip yielded nothing)."""
    image = fetch(clip)
    if not image:
        log.info("hubpoll %s: no frame from the clip at %s; retrying once",
                 name, int(clip["start_time"]))
        image = fetch(clip)
    if not image:
        return []
    return list(image) if isinstance(image, list) else [image]


def _finish_hub_clip(state, cfg, entry, frames, *, now, secrets, frame_for, score_for,
                     time_str, cooldown, night=True):
    """Decide and send one queued clip, given the frames its job returned (maybe none)."""
    clip = {k: entry.get(k) for k in ("start_time", "end_time", "video_type")}
    event = detection.normalize_event({"start_time": clip["start_time"]},
                                      getattr(cfg, "event_profile", None))
    clip_extra = _hub_clip_audit(clip)
    image = frames
    if not image:
        log.info("hubpoll %s: clip unavailable for %s; trying a live frame",
                 cfg.name, int(clip["start_time"]))
        image = frame_for(cfg)()
    if not image:
        log.info("hubpoll %s: no frame for the clip at %s; skipping",
                 cfg.name, int(clip["start_time"]))
        monitor.audit_event(cfg, event, "motion", "hubpoll", "drop", reason="no_frame",
                            extra=clip_extra)
        return
    can_alert, on_alert = alert_gate(state, cfg.name, cooldown, now,
            separate_vehicle_cooldown=cfg.separate_vehicle_cooldown)
    _deliver_hub_frames(cfg, state, clip, event, "motion", image, clip_extra,
                        HubDelivery(score=score_for(cfg), can_alert=can_alert,
                                    on_alert=on_alert, secrets=secrets, time_str=time_str,
                                    now=now, hold_unscored=holds_unscored(cfg, night)))


def process_hub_clip_queue(app, state, worker, *, now, secrets, frame_for, score_for,
                           time_str, clip_frame_for, cooldown, night=True):
    """Hand queued hub clips to ``worker`` and decide the ones that came back.

    One download per hub at a time (the worker is keyed by hub host, and a hub tolerates a
    single session). Nothing is lost to a failing worker: a job that raised, returned no
    frame or overran :data:`HUB_CLIP_JOB_TIMEOUT` is replaced by a live frame, like the
    inline path's last resort. An entry stays queued (and saved) until its alert is decided,
    so a restart resubmits it; one older than :data:`HUB_PENDING_TTL` is dropped. A result
    arriving for an entry already given up on is deleted, never sent.
    """
    cfg_by_name = {c.name: c for c in app.cameras}
    queue = state.pending_hub_clips
    decided = []                          # entries to leave the queue (by identity)

    def key(entry):
        return (entry["camera"], entry["start_time"])

    def finish(entry, frames):
        """Settle the entry (it joins ``decided``) unless deciding raised and a try is left."""
        cfg = cfg_by_name[entry["camera"]]
        state.hub_clip_started.pop(key(entry), None)
        try:
            _finish_hub_clip(state, cfg, entry, frames, now=now, secrets=secrets,
                             frame_for=frame_for, score_for=score_for, time_str=time_str,
                             cooldown=cooldown, night=night)
        except Exception:  # noqa: BLE001 - one bad clip must not end the pass
            entry["finish_attempts"] = entry.get("finish_attempts", 0) + 1
            log.exception("hubpoll %s: deciding the clip at %s failed (attempt %d)",
                          cfg.name, int(entry["start_time"]), entry["finish_attempts"])
            if entry["finish_attempts"] >= HUB_CLIP_FINISH_ATTEMPTS:
                decided.append(entry)
            return
        decided.append(entry)

    def collect():
        for result in worker.poll():
            entry = result.context
            if not any(e is entry for e in queue) or any(e is entry for e in decided):
                for frame in result.value or []:
                    _discard_job_frame(frame)   # given up on while it ran: never send it late
                continue
            if result.error is not None:
                log.warning("hubpoll %s: clip job failed: %s", entry["camera"],
                            type(result.error).__name__)
            finish(entry, [] if result.error is not None else list(result.value or []))

    collect()
    for entry in list(queue):
        if any(e is entry for e in decided):
            continue
        cfg = cfg_by_name.get(entry["camera"])
        age = now - entry.get("queued_at", now)
        if cfg is None or age > HUB_PENDING_TTL:
            log.info("drop hub clip for %s: too old or camera gone (age=%ds)",
                     entry["camera"], int(age))
            state.hub_clip_started.pop(key(entry), None)
            decided.append(entry)
            continue
        if worker.pending(key(entry)):
            started = state.hub_clip_started.get(key(entry), now)
            if now - started > HUB_CLIP_JOB_TIMEOUT:
                log.warning("hubpoll %s: clip job for %s overran %ds; using a live frame",
                            cfg.name, int(entry["start_time"]), HUB_CLIP_JOB_TIMEOUT)
                finish(entry, [])           # the stuck job's late result is deleted
            continue
        device = state.hub_devices.get(cfg.name)
        if device is None or worker.busy(cfg.hub_host):
            if age > HUB_CLIP_JOB_TIMEOUT:
                # Stuck behind a download that never returned (or a hub that is gone):
                # a late live frame beats no alert.
                log.warning("hubpoll %s: clip at %s waited %ds for the worker; "
                            "using a live frame", cfg.name, int(entry["start_time"]), int(age))
                finish(entry, [])
            continue                        # not resolved after a restart / hub in use
        state.hub_clip_started[key(entry)] = now
        clip = {"start_time": entry["start_time"], "end_time": entry.get("end_time"),
                "video_type": entry.get("video_type")}
        worker.submit(cfg.hub_host, key(entry),
                      functools.partial(_hub_clip_job, clip_frame_for(cfg, device), clip,
                                        cfg.name),
                      context=entry)
        collect()                           # an inline worker has the answer already
    state.pending_hub_clips[:] = [e for e in queue if not any(e is d for d in decided)]
