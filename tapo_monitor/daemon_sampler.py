"""Sampler frames, held-frame expiry and the digital-twin pass split out of daemon.py.

Re-exported from :mod:`tapo_monitor.daemon`, so ``daemon.<name>`` keeps working.
"""

from __future__ import annotations

import os
from dataclasses import replace
from typing import TYPE_CHECKING

from . import (
    camera,
    capabilities,
    detection,
    drift,
    enrich,
    incident,
    monitor,
    notify,
    reliability,
    reolink,
    sampler,
    sentlog,
    snapshot,
    twin,
)
from .config import (
    AppConfig,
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
from .daemon_imaging import _caption_describe, _safe_unlink, _sampler_snapshot
from .daemon_scoring import holds_unscored, score_for, scorer_threshold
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


def thresholds_for_tick(app: AppConfig, night: bool) -> AppConfig:
    """``app`` as the scoring passes of one tick see it: night thresholds applied.

    Every camera whose :func:`scorer_threshold` differs from ``scorer.threshold`` gets a
    copy with that value in ``scorer.threshold``, so the many readers of that field need
    not know about the night. Nothing else changes and everything else is shared; the
    very same ``app`` comes back when no camera changes, the common case. Safe because
    per-camera state is keyed by camera name, never by config identity, and nothing
    mutates a config.

    The night is the tick's, not the event's: an event handled later (an SD follow-up, a
    hub clip, a held sampler group) is judged by the threshold of the tick that handles
    it. Around dusk and dawn that moves a few minutes of events to the other value, the
    same rule ``tapo-monitor replay`` models with each event's ``observed_at``.
    """
    cameras = []
    changed = False
    for cfg in app.cameras:
        threshold = scorer_threshold(cfg, night)
        if threshold != cfg.scorer.threshold:
            cfg = replace(cfg, scorer=replace(cfg.scorer, threshold=threshold))
            changed = True
        cameras.append(cfg)
    return replace(app, cameras=cameras) if changed else app


SAMPLER_LATE_LOG = 10   # seconds a sampler frame may run past its due time before it is logged


def keeps_sampling(cfg):
    """Whether ``sampler.keep_sampling_on_defer`` is in force for this camera now."""
    return bool(cfg.sampler.enabled and cfg.sampler.keep_sampling_on_defer)


def _suppress_sampler_frame(cfg, group, etype, s, scfg, image, verdict, *, now):
    """Log/audit one sampler frame that will not be sent and fold it into the group.

    ``verdict`` is "drop" (below threshold) or "hold" (marginal, awaiting corroboration);
    a held frame is archived for review, a dropped one offered to the random drop sample
    (possible misses for labelling). Either way the score updates the low-score
    streak, so a marginal frame keeps a motion-only group alive exactly like a good one.
    """
    if verdict == "hold":
        log.info("sampler %s frame %d/%d: score %.2f awaiting corroboration",
                 cfg.name, group["frames"], scfg.max_frames, s)
        monitor.audit_event(cfg, group["event"], etype, "sampler", "hold", score=s,
                            threshold=cfg.scorer.threshold, reason="awaiting_corroboration")
        path = sentlog.archive_review_if_configured(
            image, sentlog.review_meta(cfg.name, "hold", etype, s, group["event"]))
        # Same stamps the live pass leaves via hold_archive: the hold expiry reads them.
        sampler.remember_held_frame(group, path, s, now,
                                    lens=snapshot.frame_lens(image))
    else:
        log.info("sampler %s frame %d/%d: score %.2f below threshold %.2f",
                 cfg.name, group["frames"], scfg.max_frames, s, cfg.scorer.threshold)
        monitor.audit_event(cfg, group["event"], etype, "sampler", "drop", score=s,
                            threshold=cfg.scorer.threshold, reason="below_threshold")
        monitor.sample_drop(cfg, image, etype, s, "sampler", group["event"])
    if sampler.note_score(group, s, scfg):
        log.info("sampler %s: early exit after %d consecutive low frames",
                 cfg.name, group["low_streak"])
        monitor.audit_event(cfg, group["event"], etype, "sampler", "early_exit",
                            score=s, threshold=scfg.low_score, reason="low_score_streak")


def _send_held_frame(app, cfg, state, group, *, now, secrets, time_str, reason, threshold,
                     send_path):
    """Send the group's archived held frame through the normal alert path; audit it.

    Shared by the pan_limit rescue and the hold expiry policy, whose callers have already
    cleared the gates. ``reason`` tags the audit ``send`` line and ``threshold`` is what
    the score was held against there; ``send_path`` names the send in the sent log
    (``hold_rescue`` / ``hold_expiry``). A delivery arms the motion cooldown and records the
    scene delivery exactly like a sampler send. Returns the Telegram result.
    """
    path = group["hold_path"]
    s = sampler.held_score(group)
    _, on_alert = alert_gate(state, cfg.name, app.alerts.cooldown, now,
            separate_vehicle_cooldown=cfg.separate_vehicle_cooldown)
    description = _caption_describe(cfg, secrets["groq_key"], path, secrets.get("vision"))
    caption = notify.build_caption(
        monitor.TYPE_EMOJI.get("motion", "👁"), time_str(group["event"]),
        description=description or None, score=s, lens=group.get("hold_lens"),
        camera=notify.caption_camera(cfg))
    ok = send_alert_photo(cfg, secrets, path, caption, score=s,
                          incident=incident.incident_id(cfg.name, group["event"]),
                          send_path=send_path, etype="motion")
    monitor.audit_event(cfg, group["event"], "motion", "sampler", "send", score=s,
                        threshold=threshold, telegram=ok, reason=reason)
    if ok:
        log.info("%s %s: held frame sent (score=%s)",
                 reason, cfg.name, f"{s:.2f}" if s is not None else "n/a")
        on_alert("motion", group["event"], score=s, threshold=cfg.scorer.threshold)
        group["sent"] = True
        group["delivered"] = True
        note_passage_delivered(state, cfg.name, *group_span(group),
                               cooldown=app.alerts.cooldown,
                               person_photo=photo_had_person(s, cfg.scorer.threshold))
        state.scene_coordinator.record_delivery(
            cfg.coordinator.group, cfg.name, "motion", group["event"], now,
            window=cfg.coordinator.scene_window)
    else:
        log.warning("%s %s: Telegram delivery failed", reason, cfg.name)
    return ok


def _rescue_expired_hold(app, cfg, state, group, *, now, secrets, time_str):
    """Send the archived held frame when a pan_limit recall broke its corroboration.

    A held marginal motion frame waits for a second candidate; a pan-limit recall in
    that window physically removes the subject, so the second frame can never come and
    the hold dies as hold_expired (a real person at p0.62 was lost exactly this way,
    2026-08-31 19:57). When this camera was recalled between the hold and now, the
    archived hold frame is the best remaining evidence — send it through the normal
    alert path. Returns True when a rescue send was attempted (and audited); False
    hands the expiry on to the hold expiry policy.
    """
    path = group.get("hold_path")
    held_at = group.get("hold_at")
    recalled_at = state.pan_limit_recall_at.get(cfg.name)
    if not path or held_at is None or recalled_at is None:
        return False
    # loop_step shares one timestamp across monitor -> sampler -> pan guard.
    # Equality means the guard recalled after this hold in the same iteration.
    if not (held_at <= recalled_at <= now):
        return False
    if not os.path.exists(path):
        return False                      # review-log retention got there first
    can_alert, _ = alert_gate(state, cfg.name, app.alerts.cooldown, now,
            separate_vehicle_cooldown=cfg.separate_vehicle_cooldown)
    if not can_alert("motion"):
        return False
    _send_held_frame(app, cfg, state, group, now=now, secrets=secrets, time_str=time_str,
                     reason="hold_rescue_recall", threshold=cfg.scorer.threshold,
                     send_path="hold_rescue")
    return True


def _hold_expiry_blocked(app, cfg, state, group, *, now):
    """Why the expiry policy may not send this group's held frame now; None when it may.

    The gates a sampler send clears, plus two of its own: the score must reach
    ``sampler.hold_expiry_min_score`` and the review log must have archived the frame
    (and retention not yet removed it), and neither the motion cooldown nor the scene
    group may object. Asks without committing anything, so ``observe`` can use it too.
    """
    s = sampler.held_score(group)
    if s is None or s < sampler.hold_expiry_floor(cfg.sampler, cfg.scorer.threshold):
        return "below_floor"
    path = group.get("hold_path")
    if not path:
        return "no_archive"               # TAPO_REVIEW_LOG_DIR unset, or the write failed
    if not os.path.exists(path):
        return "archive_missing"          # review-log retention got there first
    can_alert, _ = alert_gate(state, cfg.name, app.alerts.cooldown, now,
            separate_vehicle_cooldown=cfg.separate_vehicle_cooldown)
    if not can_alert("motion"):
        return "cooldown"
    if not state.scene_coordinator.allows(cfg.coordinator.group, cfg.name, "motion",
                                          group["event"], now,
                                          window=cfg.coordinator.scene_window):
        return "scene_duplicate"
    return None


def _expire_hold(app, cfg, state, group, *, now, secrets, time_str):
    """Settle a held marginal motion whose corroborating frame never came.

    A pan_limit recall that broke the corroboration is rescued first. Otherwise
    ``sampler.hold_expiry`` decides: ``send`` delivers the archived held frame when
    :func:`_hold_expiry_blocked` allows (audited ``send``/``hold_expiry_send``);
    ``observe`` audits that same decision as ``would_send``/``hold_expiry_observe`` and
    sends nothing. Every hold that is not sent keeps its ``drop``/``hold_expired`` line,
    so expired holds are counted the same whatever the policy; with a policy on, that
    line also names what kept the frame back (``expiry=cooldown`` ...).
    """
    if _rescue_expired_hold(app, cfg, state, group, now=now, secrets=secrets,
                            time_str=time_str):
        return
    policy = cfg.sampler.hold_expiry
    extra = None
    if policy != "off":
        floor = sampler.hold_expiry_floor(cfg.sampler, cfg.scorer.threshold)
        blocked = _hold_expiry_blocked(app, cfg, state, group, now=now)
        if blocked is None and policy == "send":
            _send_held_frame(app, cfg, state, group, now=now, secrets=secrets,
                             time_str=time_str, reason="hold_expiry_send", threshold=floor,
                             send_path="hold_expiry")
            return
        if blocked is None:
            s = sampler.held_score(group)
            log.info("hold expiry %s: would send the held frame (score=%.2f) [observe]",
                     cfg.name, s)
            monitor.audit_event(cfg, group["event"], "motion", "sampler", "would_send",
                                score=s, threshold=floor, reason="hold_expiry_observe")
        else:
            log.info("hold expiry %s: held frame not sent (%s)", cfg.name, blocked)
            extra = {"expiry": blocked}
    # A held marginal motion never got its corroborating frame: make the discard visible
    # so threshold tuning can count expired holds like any other outcome.
    monitor.audit_event(cfg, group["event"], "motion", "sampler", "drop",
                        score=sampler.held_score(group),
                        threshold=cfg.scorer.threshold, reason="hold_expired", extra=extra)


def hold_expiry_archive_warning(app: AppConfig, env=None):
    """The warning for a hold expiry policy with no review log to send from, or None.

    The policy sends the frame the review log archived when it was held; without
    ``TAPO_REVIEW_LOG_DIR`` there is none, so every expiry ends as ``hold_expired`` with
    ``expiry=no_archive``. Said once at startup rather than hidden in every expiry.
    """
    env = os.environ if env is None else env
    if (env.get(sentlog.ENV_REVIEW_DIR) or "").strip():
        return None
    names = [cfg.name for cfg in app.cameras
             if cfg.sampler.enabled and cfg.sampler.hold_expiry != "off"]
    if not names:
        return None
    return (f"sampler.hold_expiry set for camera(s) {', '.join(names)} but "
            f"{sentlog.ENV_REVIEW_DIR} is unset: held frames are not archived, so an "
            "expiring hold has nothing to send and stays hold_expired")


def _loiter_notice(cfg, group, image, s, minutes, *, secrets, time_str):
    """Send the one "lingering" notice for a sampler group. Returns the delivery result."""
    caption = notify.build_caption(
        "🧍", time_str(group["event"]), description=f"lingering here for ~{minutes} min",
        score=s, lens=snapshot.frame_lens(image), camera=notify.caption_camera(cfg))
    ok = send_alert_photo(cfg, secrets, image, caption, score=s,
                          incident=incident.incident_id(cfg.name, group["event"]),
                          send_path="sampler", etype="person")
    monitor.audit_event(cfg, group["event"], "person", "sampler", "loiter", score=s,
                        threshold=cfg.scorer.threshold, telegram=ok,
                        extra={"minutes": minutes})
    return ok


def _sampler_vehicle_alert(app, cfg, state, group, image, s, *, now, secrets, time_str):
    """Opt-in vehicle photo from a sampler frame that shows a vehicle and no person.

    A side alert: its own cooldown and audit type (:func:`alert_gate`), it never arms the
    person cooldown nor closes the group, so the group keeps looking for the person.
    """
    can_alert, on_alert = alert_gate(state, cfg.name, app.alerts.cooldown, now,
            separate_vehicle_cooldown=cfg.separate_vehicle_cooldown)
    if not can_alert("vehicle", group["event"]):
        log.info("skip vehicle: cooldown active [sampler]")
        monitor.audit_event(cfg, group["event"], "vehicle", "sampler", "cooldown")
        return
    if cfg.scorer.vehicle_mode == "observe":
        log.info("observe vehicle (score=%.2f) [sampler]: not sent", s.vehicle)
        monitor.audit_event(cfg, group["event"], "vehicle", "sampler", "would_send",
                            score=s.vehicle, threshold=cfg.scorer.vehicle_threshold,
                            reason="vehicle_observe")
        return
    caption = notify.build_caption(monitor.TYPE_EMOJI["vehicle"], time_str(group["event"]),
                                   lens=snapshot.frame_lens(image),
                                   camera=notify.caption_camera(cfg))
    ok = send_alert_photo(cfg, secrets, image, caption, score=None,
                          incident=incident.incident_id(cfg.name, group["event"]),
                          send_path="sampler", etype="vehicle")
    monitor.audit_event(cfg, group["event"], "vehicle", "sampler", "send", score=s.vehicle,
                        threshold=cfg.scorer.vehicle_threshold, telegram=ok)
    if ok:
        log.info("alert vehicle sent (score=%.2f) [sampler]", s.vehicle)
        on_alert("vehicle", group["event"])


def _sampler_holds_unscored(cfg, group, image, etype, scfg, night):
    """True when an unscored sampler frame is held instead of sent (the group keeps going)."""
    if (cfg.scorer.on_error == "hold"
            and group.get("scored", 0) > 0 and group["frames"] < scfg.max_frames):
        # Earlier frames of this group were scored and stayed below the bar; an
        # unscored one is no evidence of a person, so wait for the next interval
        # instead of spending the group's one send on an unverified frame.
        log.warning("scorer unavailable; sampler %s holds frame %d/%d after %d "
                    "scored frame(s)", cfg.name, group["frames"], scfg.max_frames,
                    group["scored"])
        monitor.audit_event(cfg, group["event"], etype, "sampler",
                            "scorer_unavailable", reason="skipped_prior_low_scores")
        return True
    if holds_unscored(cfg, night):
        # scorer.unscored_at_night: hold - no unverified photo at night. The frame
        # stays in the review log; the group keeps sampling, so a later frame the
        # scorer can read may still send.
        log.warning("scorer unavailable at night; sampler %s holds frame %d/%d",
                    cfg.name, group["frames"], scfg.max_frames)
        monitor.audit_event(cfg, group["event"], etype, "sampler",
                            "scorer_unavailable", reason="held_at_night")
        sentlog.archive_review_if_configured(
            image, sentlog.review_meta(cfg.name, "hold", etype, None, group["event"]))
        return True
    return False


def _sampler_loiter_step(cfg, group, image, s, now, scfg, loiter_zone, *, secrets,
                         time_str):
    """Feed one scored frame to the loitering streak; notice or observe when it trips."""
    present = s >= cfg.scorer.threshold
    in_zone = (not present or loiter_zone is None or bool(loiter_zone(cfg, image)))
    if sampler.note_loiter(group, present, now, scfg, in_zone=in_zone):
        minutes = sampler.loiter_minutes(group, now, scfg)
        log.info("loitering %s: person on %d consecutive frames (~%d min)",
                 cfg.name, scfg.loiter_frames, minutes)
        if scfg.loiter_mode == "observe":
            monitor.audit_event(cfg, group["event"], "person", "sampler",
                                "would_loiter", score=s,
                                threshold=cfg.scorer.threshold,
                                extra={"minutes": minutes})
        elif not _loiter_notice(cfg, group, image, s, minutes, secrets=secrets,
                                time_str=time_str):
            log.warning("loiter notice for %s not delivered", cfg.name)


def _sampler_caption(cfg, cam, group, image, etype, s, unscored, now, secrets, time_str):
    """Describe the frame and build its caption. Returns (description, label, caption)."""
    description = _caption_describe(cfg, secrets["groq_key"], image)
    label = enrich.face_label(monitor.face_ids(group["event"]), secrets.get("face_names"))
    light = (camera.whitelamp_seen(cam, cfg.name, group["event"].get("start_time"),
                                   force_time=cfg.whitelamp_force_time)
             if cfg.enrich.light_status and cam is not None else None)
    caption = notify.build_caption(
        monitor.TYPE_EMOJI.get(etype, "👁"), time_str(group["event"]),
        description=description or None, detail=label or None, score=s,
        light=light, lens=snapshot.frame_lens(image),
        frame_time=_frame_time(group["event"], now), unverified=unscored,
        camera=notify.caption_camera(cfg),
    )
    return description, label, caption


def _sampler_after_send(app, state, cfg, group, etype, s, score, ok, label, description,
                        now, on_alert):
    """Book a delivered sampler alert (or log the failed delivery)."""
    if ok:
        log.info("alert %s sent (faces=%r, desc=%r, score=%s) [sampler]",
                 etype, label, description, f"{s:.2f}" if s is not None else "n/a")
        on_alert(etype, group["event"], score=s,
                 threshold=cfg.scorer.threshold if score is not None else None)
        group["sent"] = True
        group["delivered"] = True
        note_passage_delivered(
            state, cfg.name, *group_span(group), cooldown=app.alerts.cooldown,
            person_photo=photo_had_person(
                s, cfg.scorer.threshold if score is not None else None))
        state.scene_coordinator.record_delivery(
            cfg.coordinator.group, cfg.name, etype, group["event"], now,
            window=cfg.coordinator.scene_window,
        )
    else:
        log.warning("alert %s Telegram delivery failed [sampler]", etype)


def process_sampler(app, cam_clients, state, *, now, secrets, snapshot_for=None,
                    time_str=None, night=True, loiter_zone=None):
    """Advance sampler groups: follow-up grabs across each open event window.

    A group exists because its burst never produced a subject-bearing alert. Every
    ``sampler.interval`` seconds we grab another frame (optionally from the high-res
    stream) and let the scorer decide; the first frame above threshold is sent and
    closes the group. A scorer failure sends the frame through unfiltered but still
    closes the group — degraded mode is bounded spam (one ping), never a silent miss.

    With ``sampler.loiter_frames`` every scored frame also feeds the group's loitering
    streak (:func:`sampler.note_loiter`) and a sent group keeps sampling until the one
    notice went out. ``scorer.alert_zones`` already apply to the score (the answer holds only
    the people standing in a zone), so a person outside them does not count. The optional
    ``loiter_zone(cfg, image) -> bool`` is an extra per-frame veto: False discards the
    person; None accepts the whole frame.
    """
    time_str = time_str or _default_time_str
    for cfg in app.cameras:
        group = state.groups.get(cfg.name)
        if group is None:
            continue
        if not cfg.sampler.enabled:
            del state.groups[cfg.name]
            continue
        if camera_muted(cfg, night, now):
            del state.groups[cfg.name]        # muted: drop it, don't resurrect it after the window
            continue
        scfg = cfg.sampler
        if sampler.expired(group, now, scfg):
            if group.get("motion_candidates") and not group["sent"]:
                _expire_hold(app, cfg, state, group, now=now, secrets=secrets,
                             time_str=time_str)
            log.info("close group %s: %d follow-up frame(s), sent=%s",
                     cfg.name, group["frames"], group["sent"])
            del state.groups[cfg.name]
            continue
        if not sampler.due(group, now, scfg):
            continue
        # The grab is an RTSP pull and needs no control-API client, so a camera whose
        # control session is down still gets its follow-up frames (cam is None then).
        cam = cam_clients.get(cfg.name)
        snap = (snapshot_for or _sampler_snapshot)(cfg)
        image = snap(cam, group["event"])
        late = now - group["next_due"]
        sampler.record_grab(group, now, scfg)
        if late > SAMPLER_LATE_LOG:
            # The schedule restarts from the grab, so a busy tick shifts every later frame.
            log.info("sampler %s frame %d late by %.0f s", cfg.name, group["frames"], late)
        if not image:
            continue                          # grab hiccup: the schedule already moved on
        try:
            etype = group["etype"]
            score = score_for(cfg)
            s = score(image) if score is not None else None
            if score is not None and s is not None:
                group["scored"] = group.get("scored", 0) + 1
            if score is not None and s is None and _sampler_holds_unscored(
                    cfg, group, image, etype, scfg, night):
                continue
            motion_corr = (cfg.scorer.motion_send_threshold is not None
                           and etype == "motion" and not group.get("pir_backed"))
            if sampler.loiter_enabled(scfg) and s is not None:
                _sampler_loiter_step(cfg, group, image, s, now, scfg, loiter_zone,
                                     secrets=secrets, time_str=time_str)
            if monitor.vehicle_verdict(cfg, s):
                _sampler_vehicle_alert(app, cfg, state, group, image, s, now=now,
                                       secrets=secrets, time_str=time_str)
            if group["sent"]:
                continue                  # only here for the loitering watch: no new alert
            verdict = "send"
            if score is not None and s is not None:
                verdict = (sampler.corroborate_motion(
                               group, s, cfg.scorer.threshold, cfg.scorer.motion_send_threshold)
                           if motion_corr
                           else ("drop" if s < cfg.scorer.threshold else "send"))
            if verdict != "send":
                _suppress_sampler_frame(cfg, group, etype, s, scfg, image, verdict, now=now)
                continue
            unscored = score is not None and s is None
            if unscored:
                log.warning("scorer unavailable; sampler passes %s frame through", cfg.name)
                monitor.audit_event(cfg, group["event"], etype, "sampler", "scorer_unavailable")
            if _sd_delivered_person(group, app.alerts.cooldown):
                # The card follow-up already put this passage's person on the phone. The
                # wall-clock cooldown may be over by now (the group outlives it), but the
                # gate has no event here, so it cannot tell: skip the repeat.
                log.info("skip %s: SD already delivered this passage [sampler]", etype)
                monitor.audit_event(cfg, group["event"], etype, "sampler", "cooldown",
                                    reason="passage_already_alerted")
                group["sent"] = True
                continue
            can_alert, on_alert = alert_gate(state, cfg.name, app.alerts.cooldown, now,
            separate_vehicle_cooldown=cfg.separate_vehicle_cooldown)
            if (not can_alert(etype) and keeps_sampling(cfg)
                    and photo_had_person(s, cfg.scorer.threshold if score is not None else None)
                    and open_burst_entries(state, cfg.name, *group_span(group),
                                           app.alerts.cooldown)):
                # sampler.keep_sampling_on_defer: the cooldown was armed by this burst's
                # own empty-frame defer and nothing has reached the phone; a frame that
                # shows the person may pass it (the queued follow-up is then dropped).
                log.info("cooldown override %s: person in sampler frame, follow-up "
                         "still queued", etype)
            elif not can_alert(etype):
                # A confirmed alert for this walk already went out elsewhere; this
                # group's job is done.
                log.info("skip %s: cooldown active [sampler]", etype)
                monitor.audit_event(cfg, group["event"], etype, "sampler", "cooldown")
                group["sent"] = True
                continue
            if not state.scene_coordinator.allows(
                    cfg.coordinator.group, cfg.name, etype, group["event"], now,
                    window=cfg.coordinator.scene_window):
                log.info("skip %s: scene duplicate [sampler]", etype)
                monitor.audit_event(cfg, group["event"], etype, "sampler",
                                    "scene_duplicate", reason="same_scene")
                resolve_outbox(cfg, group["event"], "dropped as a scene duplicate [sampler]")
                group["sent"] = True
                continue
            description, label, caption = _sampler_caption(
                cfg, cam, group, image, etype, s, unscored, now, secrets, time_str)
            ok = send_alert_photo(cfg, secrets, image, caption, score=s,
                                  incident=incident.incident_id(cfg.name, group["event"]),
                                  send_path="sampler", etype=etype)
            monitor.audit_event(cfg, group["event"], etype, "sampler", "send", score=s,
                                threshold=cfg.scorer.threshold if score is not None else None,
                                telegram=ok,
                                reason="scorer_unavailable" if unscored else None,
                                extra={"degraded": "true"} if unscored else None)
            _sampler_after_send(app, state, cfg, group, etype, s, score, ok, label,
                                description, now, on_alert)
        finally:
            _safe_unlink(image)


def hold_due(last_event_at, now, hold_seconds, held_since):
    """True while the lens should be left where auto-track put it. Pure.

    The camera turns after somebody and the control pass pulls it straight back, so the
    clip on the SD card — which is what actually gets watched afterwards — shows the empty
    home view rather than whatever the person was doing. Holding the recall is what buys
    that footage; ``back_time`` alone cannot, because whichever timer is shorter wins.

    ``last_event_at`` is the camera's newest event time, so every fresh event re-arms the
    hold and a passage keeps the lens on its subject. ``held_since`` caps one unbroken
    stretch at ``hold_seconds``: a through-location fires events all evening and would
    otherwise never see its preset recalled again — and on this fleet that recall is the
    only thing that corrects tilt (``pan_limit.tilt`` is deliberately off everywhere).
    """
    if not hold_seconds or last_event_at is None:
        return False
    if now - last_event_at >= hold_seconds:
        return False                               # nobody there any more: go home
    if held_since is not None and now - held_since >= hold_seconds:
        return False                               # one stretch is up: let the recall through
    return True


def cameras_holding_recall(app: AppConfig, state: MonitorState, now):
    """Names whose preset recall waits this control pass. Mutates the hold bookkeeping.

    Call it on the control pass only: the state it keeps is "how long has this hold been
    running", and a hold that started on a fast poll would measure a stretch in which no
    recall could have happened anyway.
    """
    names = set()
    for cfg in app.cameras:
        hold_seconds = cfg.tracking.track_hold
        if hold_due(state.last_seen.get(cfg.name), now, hold_seconds,
                    state.recall_hold_since.get(cfg.name)):
            state.recall_hold_since.setdefault(cfg.name, now)
            names.add(cfg.name)
        else:
            state.recall_hold_since.pop(cfg.name, None)
    return names


def process_digital_twin(app, cam_clients, state, *, now, secrets, probe=None):
    """Refresh the opt-in Camera Digital Twin using already-connected clients only."""
    if not app.observability.digital_twin and not app.reliability.enabled:
        return state.twin_fleet
    probe = probe or capabilities.collect_snapshot
    changed = False
    for cfg in app.cameras:
        cam = cam_clients.get(cfg.name)
        if cam is None or reolink.is_reolink(cfg):     # the probes are Tapo API calls
            continue
        if "batterywake" in cfg.detection.sources:
            continue
        last_probe = state.twin_last_probe.get(cfg.name)
        if last_probe is not None and now - last_probe < app.observability.probe_interval:
            continue

        try:
            # A multi-lens profile adds the per-lens probes; everyone else is probed as before.
            lenses = detection.event_profile(getattr(cfg, "event_profile", None)).channels
            snapshot_data = probe(cam, channels=lenses) if lenses else probe(cam)
            if hasattr(state, "scene_coordinator") and state.scene_coordinator is not None:
                corr_probe = (
                    (snapshot_data.get("groups") or {})
                    .get("basic", {})
                    .get("clock_correction", {})
                )
                if isinstance(corr_probe, dict) and corr_probe.get("state") == "available":
                    try:
                        corr_val = float(corr_probe.get("value"))
                        state.scene_coordinator.record_clock_reading(cfg.name, now, now - corr_val)
                    except (TypeError, ValueError):
                        pass
            layers = capabilities.derive_health(
                snapshot_data,
                network=state.network_reachable.get(cfg.name),
                events=state.events_reachable.get(cfg.name),
                rtsp=state.rtsp_reachable.get(cfg.name),
            )
            if (layers.get("storage") == "degraded" and "lastalarm" in cfg.detection.sources
                    and capabilities.sd_card_absent(snapshot_data)):
                # A card-less camera runs on getLastAlarmInfo by design; its empty slot
                # is configuration, not a fault (the recorder check below still applies).
                layers["storage"] = "ok"
            recorder = state.recorder_health.get(
                cfg.name, {"status": "unknown", "reason": "disabled"}
            )
            if app.reliability.enabled and app.reliability.storage_health:
                recorder = reliability.recorder_health(
                    os.getenv("RECORDING_ROOT"),
                    camera.recording_key(cfg, os.getenv("RECORDING_ROOT")), now=now,
                    max_age=app.reliability.recorder_max_age,
                )
                state.recorder_health[cfg.name] = recorder
                if recorder.get("status") == "degraded":
                    layers["storage"] = "degraded"
            aggregate = drift.aggregate_health(layers)
            plan = state.desired_plans.get(cfg.name)
            if plan is None:
                empty_report = drift.evaluate_drift({}, {}, scope=cfg.name)
                evaluation = {
                    "desired": {},
                    "actual": {},
                    "drift": empty_report.to_dict(),
                }
            else:
                evaluation = twin.evaluate_snapshot(cfg.name, plan, snapshot_data)
        except Exception as exc:  # noqa: BLE001 - observability must not block alerts
            log.warning("digital twin %s probe failed: %s", cfg.name, type(exc).__name__)
            state.twin_last_probe[cfg.name] = now
            continue

        controller = getattr(cam, "_rotation_stop_control", None)
        if controller is not None:
            inhibition = controller.inhibition()
            if inhibition is not None:
                evaluation["tracking_inhibition"] = inhibition
        current_keys = twin.alertable_keys(evaluation)
        alerted = set(state.twin_alerted.get(cfg.name, set()))
        if app.observability.drift_alerts:
            # The same capture-time context is used by immediate notices and the
            # daily digest; a later guard state cannot reinterpret an older probe.
            actionable = twin.actionable_results(evaluation)
            actionable_keys = {str(item["key"]) for item in actionable if item.get("key")}
            inhibited_keys = current_keys - actionable_keys
            new_results = [item for item in actionable if item["key"] not in alerted]
            if new_results:
                details = ", ".join(
                    f"{item['path']} expected={item['expected']} actual={item['actual']}"
                    for item in new_results
                )
                if notify.send_operational(
                    secrets["telegram_token"], secrets["telegram_chat"],
                    f"⚠️ camera '{cfg.name}' configuration drift: {details}",
                ):
                    alerted.update(item["key"] for item in new_results)
                    # Like the review digest: say the delivery out loud, or a drift alert
                    # that reached Telegram leaves no trace in the journal at all.
                    log.info("drift alert sent for %s: %d drift(s)",
                             cfg.name, len(new_results))
            recovered = alerted - current_keys
            # If an earlier probe alerted just before the stopguard acquired the
            # tracking switch, clear that alert silently too: the OFF is owned by the
            # safety guard, not a camera setting that needs a recovery announcement.
            if inhibited_keys:
                recovered.difference_update(inhibited_keys)
                alerted.difference_update(inhibited_keys)
            if recovered and notify.send_operational(
                secrets["telegram_token"], secrets["telegram_chat"],
                f"✅ camera '{cfg.name}' configuration drift recovered",
            ):
                alerted.difference_update(recovered)
                log.info("drift recovery sent for %s", cfg.name)
        state.twin_alerted[cfg.name] = alerted

        entry = twin.fleet_entry(
            captured_at=now,
            snapshot=snapshot_data,
            health=aggregate,
            evaluation=evaluation,
            previous=state.twin_fleet.get(cfg.name),
        )
        entry["alerted_keys"] = sorted(alerted)
        _log_firmware_change(cfg.name, entry, now)
        _record_light_states(state, cfg.name, state.twin_fleet.get(cfg.name), entry, now)
        _check_lamp_without_cause(state, cfg, plan, entry, now)
        warnings = capabilities.storage_warnings(snapshot_data)
        if warnings:
            # Storage health already reads degraded; this says why, in the state file and
            # the journal: a fake-capacity card silently loses recordings and SD frames.
            entry["warnings"] = list(warnings)
            log.warning("digital twin %s: %s", cfg.name, "; ".join(warnings))
        entry["reliability"] = {
            "recorder": recorder,
            "latency": reliability.latency_snapshot(state.latency.get(cfg.name, {})),
        }
        state.twin_fleet[cfg.name] = entry
        state.twin_last_probe[cfg.name] = now
        changed = True
        log.info(
            "digital twin %s: health=%s drift=%d unknown=%d",
            cfg.name,
            aggregate.status,
            evaluation["drift"]["counts"]["drift"],
            evaluation["drift"]["counts"]["unknown"],
        )
    if changed and state.twin_path:
        twin.save_state(state.twin_path, state.twin_fleet, logger=log)
    return state.twin_fleet


def _log_firmware_change(name, entry, now):
    """One INFO line when this probe saw a different firmware version than the last.

    The twin already records the transition; this only makes it visible in the journal.
    It reads the entry just built, so it fires once per change and never on first sight.
    """
    change = twin.last_firmware_change(entry)
    if change is not None and change.get("at") == float(now):
        log.info("firmware changed %s: %s -> %s", name, change.get("from"), change.get("to"))


# getEvents reports about 13-20 s late; a detection this long before the lamp came on
# still counts as its cause.
LAMP_CAUSE_LEAD = 90


_LAMP_CAUSE_EVENTS = frozenset({"person", "motion"})


def _check_lamp_without_cause(state, cfg, plan, entry, now):
    """Log, once per episode, a white lamp that is lit for no known cause.

    Log and ledger only: no notice, no write to the camera. It reads the snapshot the twin
    probe already took and the event ledger. Only a camera whose ``getWhitelampStatus``
    answered can be judged; an unread lamp is no claim. The probe interval is the
    resolution, so only a long or permanent light is seen. Returns the reason or None.
    Never raises.
    """
    name = cfg.name
    try:
        expected = getattr(plan, "night_vision_expect", None)
        snapshot = (entry or {}).get("snapshot") or {}
        events = getattr(state, "event_ledger", None)
        detected = None
        if events is not None:
            force = getattr(cfg, "whitelamp_force_time", None) or camera.LAMP_DEFAULT_FORCE_TIME
            seen = events.observations(
                camera=name, start=max(0.0, now - force - LAMP_CAUSE_LEAD), end=now,
                source="camera")
            detected = any(o.event_type in _LAMP_CAUSE_EVENTS for o in seen)
        reason = twin.lamp_without_cause(
            snapshot, expected_mode=expected, detected_recently=detected)
        if reason is None:
            state.twin_lamp_episode.pop(name, None)
            return None
        if state.twin_lamp_episode.get(name):
            return reason                       # same episode, already on record
        state.twin_lamp_episode[name] = True
        mode = twin.night_vision_mode(snapshot)
        mode = mode if isinstance(mode, str) else "unknown"
        status, rest = twin.lamp_status(snapshot)
        seen_text = "unknown" if detected is None else ("yes" if detected else "no")
        log.warning("lamp without cause: camera=%s night_vision_mode=%s expected=%s status=%s "
                    "rest_time=%s reason=%s detection_in_window=%s",
                    name, mode, expected, status, rest, reason, seen_text)
        if events is not None:
            events.record_state_change(camera=name, key="lamp_without_cause", at=now,
                                       value=reason, rest_time=rest)
        return reason
    except Exception as exc:  # noqa: BLE001 - observability must not block probes
        log.warning("lamp anomaly check failed for %s: %s", name, type(exc).__name__)
        return None


def _record_light_states(state, name, previous, entry, now):
    """Write lamp / night-vision transitions between two twin probes to the ledger.

    Transitions only (see ``twin.state_changes``); never raises, a ledger problem must not
    cost a probe.
    """
    events = getattr(state, "event_ledger", None)
    if events is None or not previous:
        return
    try:
        for change in twin.state_changes(previous, entry, at=now):
            events.record_state_change(
                camera=name, key=change["key"], at=change["at"], value=change["to"],
                previous=change["from"], rest_time=change.get("rest_time"))
    except Exception as exc:  # noqa: BLE001 - observability must not block probes
        log.warning("light state ledger write failed for %s: %s", name, type(exc).__name__)
