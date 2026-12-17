"""Battery-camera passes and the privacy, detection and app-notification notices split out of daemon.py.

Re-exported from :mod:`tapo_monitor.daemon`, so ``daemon.<name>`` keeps working.
"""

from __future__ import annotations

import os
import shutil
import time as _time
from collections.abc import Mapping
from typing import TYPE_CHECKING

from . import (
    alertclip,
    batterycam,
    batterywatch,
    detection,
    incident,
    monitor,
    notify,
    runtime_state,
)
from .config import (
    AppConfig,
    CameraConfig,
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
from .daemon_hub import (  # noqa: F401
    HUB_CLIP_FINISH_ATTEMPTS,
    HUB_CLIP_JOB_TIMEOUT,
    HUB_CURSOR_MAX_AGE,
    HUB_INACTIVITY_CHECK_EVERY,
    HUB_INACTIVITY_RETRY,
    HUB_INACTIVITY_WINDOW,
    HUB_PENDING_TTL,
    HUB_RETRY_DELAY,
    HUB_RETRY_MAX_ATTEMPTS,
    HubDelivery,
    _default_clip_frame,
    _default_hub_client,
    _default_hub_frame,
    _deliver_hub_frames,
    _finish_hub_clip,
    _hub_clip_audit,
    _hub_clip_job,
    _queue_hub_clip,
    _run_hubpoll_cameras,
    check_hub_inactivity,
    close_hub_clients,
    fetch_hub_clip_frames,
    hub_cursor_default_path,
    hub_inactivity_default_path,
    hubpoll_decoder_warning,
    load_hub_cursor,
    process_hub_clip_queue,
    process_pending_hub,
    run_hubpoll_pass,
    save_hub_cursor,
)
from .daemon_imaging import _safe_unlink
from .daemon_panguard import (  # noqa: F401
    PAN_GUARD_ONVIF_TIMEOUT,
    PAN_GUARD_REBUILD_CAP,
    PANLIMIT_SETTLE_SECONDS,
    PANLIMIT_WINDOW_KEEP,
    _archive_panlimit_frame,
    _archive_panlimit_frame_bounded,
    _pan_guard_pass,
    _panlimit_grabs,
    _panlimit_grabs_lock,
    _record_out_of_bounds,
    linkage_due,
    parked_lenses,
)
from .daemon_sampler import (  # noqa: F401
    _LAMP_CAUSE_EVENTS,
    LAMP_CAUSE_LEAD,
    SAMPLER_LATE_LOG,
    _check_lamp_without_cause,
    _expire_hold,
    _hold_expiry_blocked,
    _log_firmware_change,
    _loiter_notice,
    _record_light_states,
    _rescue_expired_hold,
    _sampler_vehicle_alert,
    _send_held_frame,
    _suppress_sampler_frame,
    cameras_holding_recall,
    hold_due,
    hold_expiry_archive_warning,
    keeps_sampling,
    process_digital_twin,
    process_sampler,
    thresholds_for_tick,
)
from .daemon_scoring import _default_score_for, holds_unscored
from .daemon_sd import (  # noqa: F401
    FRAME_TIME_GAP,
    _finish_sd_followup,
    _frame_time,
    _Prescorer,
    _score_fallback_grab,
    _sd_delivered_person,
    _sd_followup_blocked,
    _sd_followup_job,
    _sd_vehicle_alert,
    _sd_within_cooldown,
    _SdJob,
    _SdPick,
    _skip_sd_within_cooldown,
    _start_of,
    group_span,
    note_passage_delivered,
    open_burst_entries,
    process_pending_sd,
    sd_followup_spans,
)
from .daemon_state import log  # noqa: E402

if TYPE_CHECKING:
    from .daemon import MonitorState


# Cameras whose getMsgPushConfig answer was not understood (or carried fields this
# module does not interpret), so each is logged once per process rather than every pass.
_app_push_logged: set = set()


_APP_PUSH_KNOWN = {"notification_enabled", "rich_notification_enabled"}


def app_notifications_from_reading(value, camera=None):
    """``chn1_msg_push_info`` -> True (app notifies), False (silenced) or None. Pure-ish.

    The only shape seen on tested firmware is ``{"notification_enabled": "on"|"off",
    "rich_notification_enabled": ...}``: an on/off switch, no schedule. Anything else is
    None ("not known", never silencing) and logged once per camera; extra fields next to a
    readable switch — a schedule on some firmware, perhaps — are logged once and ignored.
    """
    flag = value.get("notification_enabled") if isinstance(value, Mapping) else None
    if flag not in ("on", "off"):
        if camera not in _app_push_logged:
            _app_push_logged.add(camera)
            log.warning("app notification switch of %s not understood, ignored: %r",
                        camera, value)
        return None
    extra = sorted(set(value) - _APP_PUSH_KNOWN)
    if extra and camera not in _app_push_logged:
        _app_push_logged.add(camera)
        log.info("app notification config of %s has fields not interpreted: %s",
                 camera, ", ".join(map(str, extra)))
    return flag == "on"


def run_batterywake_pass(app: AppConfig, state: MonitorState, runner, *, now, secrets,
                         night=True, score_for=None, time_str=None):
    """Alert on the events the battery runner collected since the last tick.

    The runner (:class:`batteryrunner.BatteryRunner`) does all camera contact on its own
    threads; this pass only drains finished jobs and delivers them. A ring is always sent
    (no scorer threshold, no cooldown check); any other event is judged like a hubpoll
    clip by :func:`_deliver_hub_frames` (person score only). The clip follows its photo as
    a reply when ``battery_wake.send_clip``. Each job's temp dir is removed whatever
    happened, unless a failed send queued a frame inside it for a retry.
    """
    score_for = score_for or _default_score_for
    time_str = time_str or _default_time_str
    jobs, cursors = runner.drain()
    cameras = {cfg.name: cfg for cfg in app.cameras}
    try:
        _battery_notices(app, state, runner, now=now, secrets=secrets)
    except Exception:  # noqa: BLE001 - a level notice must never cost an alert
        log.exception("batterywake: the battery check failed")
    try:
        for job in jobs:
            cfg = cameras.get(job.camera)
            try:
                if cfg is not None:
                    _deliver_battery_job(app, cfg, state, job, now=now, secrets=secrets,
                                         night=night, score_for=score_for,
                                         time_str=time_str)
            except Exception:  # noqa: BLE001 - one bad job must not lose the others
                log.exception("batterywake %s: delivering an event failed", job.camera)
            finally:
                _finish_battery_job(state, job)
    finally:
        if cursors != {k: state.battery_cursor.get(k) for k in cursors}:
            state.battery_cursor.update(cursors)
            runtime_state.save_if_changed(state, now, logger=log)


def _deliver_battery_lines(lines, name, secrets):
    """Send the notices; True when any of them was not delivered."""
    failed = False
    for line in lines:
        log.warning("batterywake %s: %s", name, line)
        if not notify.send_operational(secrets["telegram_token"], secrets["telegram_chat"], line):
            log.warning("batterywake %s: notice not delivered, will retry", name)
            failed = True
    return failed


def _battery_notices(app, state, runner, *, now, secrets):
    """Send the battery level and silence notices for every ``batterywake`` camera.

    The level was read inside the login each wake already makes (no extra wake). The state
    is saved with the runtime state, so a restart neither repeats a notice nor forgets the
    readings behind the drain rate.
    """
    levels, wakes = runner.drain_battery()
    changed = False
    for cfg in app.cameras:
        if "batterywake" not in cfg.detection.sources:
            continue
        name = cfg.name
        watch = state.battery_watch.setdefault(name, batterywatch.new_state())
        level_lines, quiet_lines = [], []
        if name in wakes:
            batterywatch.woke(watch, wakes[name])
            changed = True
        level_before = (list(watch["announced"]), watch["low_flag"])
        if name in levels:
            seen_at, status = levels[name]
            status = status if isinstance(status, dict) else {}
            level_lines += batterywatch.observe(
                watch, seen_at, status.get("battery_percent"),
                low_flag=status.get("low_battery") is True,
                charging=str(status.get("battery_charging", "NO")).upper() not in ("NO", "0", ""),
                name=name)
            changed = True
        silent_before = watch["silent_announced"]
        quiet = batterywatch.silent(watch, now, cfg.battery_wake.silent_hours, name=name)
        if quiet:
            quiet_lines.append(quiet)
            changed = True

        # The flags that stop a notice repeating are set before sending. A failed send must
        # not use the notice up: put the flag back so the next pass sends it again (a notice
        # that did go out beside a failed one may then repeat once, which beats losing one).
        if _deliver_battery_lines(level_lines, name, secrets):
            watch["announced"], watch["low_flag"] = level_before
        if _deliver_battery_lines(quiet_lines, name, secrets):
            watch["silent_announced"] = silent_before
    if changed:
        runtime_state.save_if_changed(state, now, logger=log)


def _finish_battery_job(state, job):
    """Delete the job's clip, leftover frames and dir (not a frame awaiting a retry)."""
    if job.clip:
        _safe_unlink(job.clip)
    if not job.dir:
        return
    prefix = os.path.join(job.dir, "")
    if any(str(e.get("image", "")).startswith(prefix) for e in state.pending_hub
           if isinstance(e, dict)):
        for frame in job.frames:
            if not any(e.get("image") == frame for e in state.pending_hub
                       if isinstance(e, dict)):
                _safe_unlink(frame)
        return
    shutil.rmtree(job.dir, ignore_errors=True)


def _deliver_battery_job(app, cfg, state, job, *, now, secrets, night, score_for, time_str):
    event = job.event
    frames = list(job.frames)
    ring = batterycam.is_ring(event)
    # A press is for the owner whatever the schedule says: only detections are muted.
    if not ring and camera_muted(cfg, night, now):
        log.info("batterywake %s: event dropped outside the camera's alert window", cfg.name)
        return
    clip = {"start_time": event.get("start_time", now)}
    if not ring and not frames:
        log.info("batterywake %s: no frame for the event at %s; skipping",
                 cfg.name, int(float(clip["start_time"])))
        monitor.audit_event(cfg, event, "motion", "batterywake", "drop", reason="no_frame")
        return
    score = score_for(cfg)
    can_alert, on_alert = alert_gate(state, cfg.name, app.alerts.cooldown, now,
            separate_vehicle_cooldown=cfg.separate_vehicle_cooldown)
    if ring:
        caption = _deliver_battery_ring(cfg, state, event, clip, frames, score=score,
                                        on_alert=on_alert, secrets=secrets,
                                        time_str=time_str, now=now)
    else:
        caption = _deliver_hub_frames(
            cfg, state, clip, event, "motion", frames, {},
            HubDelivery(score=score, can_alert=can_alert, on_alert=on_alert, secrets=secrets,
                        time_str=time_str, now=now, hold_unscored=holds_unscored(cfg, night),
                        path="batterywake"))
    if not (caption and cfg.battery_wake.send_clip and job.clip and os.path.exists(job.clip)):
        return
    # Read straight after the photo: the id is per thread and the next send replaces it.
    reply_to = notify.last_message_id()
    if not notify.send_video(secrets["telegram_token"], secrets["telegram_chat"], job.clip,
                             alertclip.caption(caption), reply_to=reply_to):
        log.warning("batterywake %s: clip delivery failed", cfg.name)


def _deliver_battery_ring(cfg, state, event, clip, frames, *, score, on_alert, secrets,
                          time_str, now):
    """Send a doorbell press unconditionally; returns the caption when it was delivered.

    The scorer only picks the best frame (a visitor is the point) and puts its score on
    the caption; it never decides whether the ring is sent. Without a frame the ring goes
    out as text.
    """
    image, s = None, None
    queued_image = None
    try:
        if frames and score is not None:
            image, s = _select_recording_frame(cfg, event, "ring", frames, score,
                                               path="batterywake", keep_below=True)
        if image is None and frames:
            image = frames[0]
        state_word = batterycam.ring_state(event)
        caption = notify.build_caption(
            monitor.TYPE_EMOJI["ring"], time_str(clip),
            description=f"ring {state_word}" if state_word else "ring",
            score=s, camera=notify.caption_camera(cfg))
        notify.clear_last_message_id()
        if image:
            ok = send_alert_photo(cfg, secrets, image, caption, score=s,
                                  incident=incident.incident_id(cfg.name, event),
                                  send_path="batterywake", etype="ring")
        else:
            ok = notify.send_text(secrets["telegram_token"], secrets["telegram_chat"],
                                  caption)
        log.info("batterywake %s: ring %s start=%s alarm_type=%s events_1=%s "
                 "age=%.0fs delivered=%s", cfg.name, state_word or "unknown",
                 int(float(event.get("start_time") or 0)), event.get("alarm_type"),
                 event.get("events_1"),
                 max(0.0, now - float(event.get("start_time") or now)), ok)
        monitor.audit_event(cfg, event, "ring", "batterywake", "send", score=s,
                            telegram=ok)
        if ok:
            on_alert("ring", event, score=s,
                     threshold=cfg.scorer.threshold if s is not None else None)
            return caption
        if image:
            log.warning("ring Telegram delivery failed for %s; retry queued", cfg.name)
            state.pending_hub.append({
                "camera": cfg.name, "start_time": clip["start_time"],
                "image": image, "caption": caption, "score": s, "etype": "ring",
                "attempts": 1, "queued_at": now, "due_at": now + HUB_RETRY_DELAY,
                "audit_extra": {},
            })
            queued_image = image
        else:
            log.warning("ring Telegram delivery failed for %s", cfg.name)
        return None
    finally:
        for frame in frames:
            if frame != queued_image:
                _safe_unlink(frame)


def note_lens_event(state: MonitorState, cfg: CameraConfig, event):
    """Remember that ``event`` fired on ``cfg``'s pan/tilt lens, if its profile has one.

    Keeps the newest of the event's start and end time (the end grows while the camera
    still sees the subject). A profile without a pan/tilt lens records nothing.
    """
    profile = detection.event_profile(getattr(cfg, "event_profile", None))
    if profile.pt_channel is None or profile.pt_channel not in detection.event_channels(event):
        return
    times = []
    for key in ("end_time", "start_time"):
        try:
            times.append(float(event.get(key)))
        except (TypeError, ValueError):
            continue
    if not times:
        return
    seen = max(times)
    if seen > state.lens_linkage_at.get(cfg.name, float("-inf")):
        state.lens_linkage_at[cfg.name] = seen


def privacy_notice_pass(app, state, *, secrets, send_text=None):
    """Tell Telegram once when a ``privacy_notice`` camera enters or leaves privacy mode.

    Reads ``state.privacy_seen``, which the control pass fills from the camera's own
    switch (no answer this pass, no decision). The first reading after a fresh start is
    announced only when the lens is parked; ``privacy_announced`` is persisted, so a
    restart neither repeats nor misses a change. A failed send is retried next pass.
    """
    send_text = send_text or (lambda text: notify.send_operational(
        secrets["telegram_token"], secrets["telegram_chat"], text))
    for cfg in app.cameras:
        if not cfg.privacy_notice:
            continue
        seen = (state.privacy_seen or {}).get(cfg.name)
        if seen is None:
            continue
        announced = state.privacy_announced.get(cfg.name)
        if announced == seen or (announced is None and seen is False):
            state.privacy_announced[cfg.name] = seen
            continue
        text = (f"🔒 camera '{cfg.name}' is in privacy mode — not watching" if seen
                else f"🔓 camera '{cfg.name}' left privacy mode — watching again")
        if send_text(text):
            state.privacy_announced[cfg.name] = seen
            log.info("privacy notice sent for %s: %s", cfg.name, "on" if seen else "off")
        else:
            log.warning("privacy notice for %s not delivered; retrying next pass", cfg.name)


# A person-detection switch the self-heal turns back on is announced at most this often
# per camera; the repeats in between are counted into the next message. The 2026-06-15
# failure (the switch dropping after every daemon restart) would otherwise send one
# message per restart, and a switch something keeps turning off one per control pass.
PERSON_RESTORED_QUIET = 24 * 3600


def _detection_text(camera, kind, state, repeats=0, lenses=()):
    """The notice text; ``lenses`` names the lenses a switch is off on, when not all."""
    label = "motion detection" if kind == "motion" else "person detection"
    where = f" on the {' and '.join(lenses)} lens" if lenses else ""
    if state == "restored":
        more = f" ({repeats} more time(s) since the last notice)" if repeats else ""
        return (f"↩️ camera '{camera}': {label} was switched off{where} — switched it "
                f"back on{more}")
    if state:
        return f"✅ camera '{camera}': {label} is back on"
    if kind == "motion":
        reports = "that lens reports" if lenses else "the camera reports"
        return (f"🚫 camera '{camera}': motion detection is switched off{where} — "
                f"{reports} no events")
    return (f"🚫 camera '{camera}': person detection is off{where} and was not switched "
            "back on — people arrive as bare motion")


def detection_notice_pass(app, state, *, secrets, now=None, send_text=None):
    """Tell Telegram once when a ``detection_notice`` camera's motion or person detection
    is switched off, and once when it is back on.

    Reads ``state.detection_seen`` from the control pass (no reading, no decision). Motion
    detection is never re-asserted, so it works like the privacy notice: off is announced,
    then on; a fresh start announces only "off". Person detection is re-asserted ON every
    pass (the self-heal), so the switch is read before that and a pass that found it off
    and switched it back reads ``"restored"``: ONE message ("switched it back on"), no
    off/on pair — the next pass reads "on" and that is already what was announced. Those
    messages are capped to one per :data:`PERSON_RESTORED_QUIET`, the repeats counted
    into the next one. Only when the self-heal is refused or not allowed does person stay
    off; that is announced once as off, then once as back on. ``detection_announced`` is
    persisted; a failed send is retried on the next pass.
    """
    now = _time.time() if now is None else now
    send_text = send_text or (lambda text: notify.send_operational(
        secrets["telegram_token"], secrets["telegram_chat"], text))
    for cfg in app.cameras:
        if not cfg.detection_notice:
            continue
        seen = (state.detection_seen or {}).get(cfg.name) or {}
        announced = state.detection_announced.setdefault(cfg.name, {})
        for kind in ("motion", "person"):
            value = seen.get(kind)
            if value is None:
                continue
            # Named only when some lenses of a dual-lens camera are off, not all.
            lenses = tuple((seen.get("lenses") or {}).get(kind, ()))
            if value == "restored":
                last = announced.get("restored_at")
                # An announced "off" is always followed by the news that it is back on.
                if (last is not None and now - last < PERSON_RESTORED_QUIET
                        and not announced.get("restored_unsent")
                        and announced.get(kind) is not False):
                    announced["restored_repeats"] = announced.get("restored_repeats", 0) + 1
                    announced[kind] = True
                    log.info("person detection of %s switched back on again (notice "
                             "held, %d since the last one)", cfg.name,
                             announced["restored_repeats"])
                    continue
                text = _detection_text(cfg.name, kind, "restored",
                                       announced.get("restored_repeats", 0), lenses)
                announced[kind] = True
                if send_text(text):
                    announced.update(restored_at=now, restored_repeats=0,
                                     restored_unsent=False)
                    log.info("detection notice sent for %s: person restored", cfg.name)
                else:
                    announced["restored_unsent"] = True
                    log.warning("detection notice for %s not delivered; retrying next "
                                "pass", cfg.name)
                continue
            if kind == "person" and value is True and announced.get("restored_unsent"):
                # A "switched it back on" that did not go out is still owed: the state it
                # reports is the one read now, so it is sent rather than dropped.
                text = _detection_text(cfg.name, kind, "restored",
                                       announced.get("restored_repeats", 0))
                if send_text(text):
                    announced.update(restored_at=now, restored_repeats=0,
                                     restored_unsent=False)
                announced[kind] = True
                continue
            previous = announced.get(kind)
            if previous == value or (previous is None and value is True):
                announced[kind] = value
                continue
            if send_text(_detection_text(cfg.name, kind, value, lenses=lenses)):
                announced[kind] = value
                log.info("detection notice sent for %s: %s %s", cfg.name, kind,
                         "on" if value else "off")
            else:
                log.warning("detection notice for %s not delivered; retrying next pass",
                            cfg.name)


def app_notifications_notice_pass(app, state, *, secrets, send_text=None):
    """Announce the camera's app notification switch, independently of photo delivery.

    Unknown reads leave the last announced state intact. A fresh enabled camera is
    quiet; a fresh disabled one is reported. Persist only successful announcements
    so failed deliveries retry on the next control pass.
    """
    send_text = send_text or (lambda text: notify.send_operational(
        secrets["telegram_token"], secrets["telegram_chat"], text))
    for cfg in app.cameras:
        if not cfg.app_notifications_notice:
            continue
        seen = state.app_push_seen.get(cfg.name)
        if not isinstance(seen, bool):
            continue
        previous = state.app_push_announced.get(cfg.name)
        if previous == seen or (previous is None and seen is True):
            state.app_push_announced[cfg.name] = seen
            continue
        text = (f"🔔 camera '{cfg.name}': Tapo app notifications are back on" if seen
                else f"🔕 camera '{cfg.name}': Tapo app notifications are switched off")
        if send_text(text):
            state.app_push_announced[cfg.name] = seen
            log.info("app notification notice sent for %s: %s", cfg.name,
                     "on" if seen else "off")
        else:
            log.warning("app notification notice for %s not delivered; retrying next pass",
                        cfg.name)
