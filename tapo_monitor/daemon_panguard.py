"""Pan-limit guard pass and its frame archiving split out of daemon.py.

Re-exported from :mod:`tapo_monitor.daemon`, so ``daemon.<name>`` keeps working.
"""

from __future__ import annotations

import gc
import math
import os
import threading
from typing import TYPE_CHECKING

from . import (
    camera,
    detection,
    motion,
    panlimit,
    sentlog,
    snapshot,
    twin,
)
from .backoff import capped_exp
from .config import (
    AppConfig,
    resolve_rtsp_credentials,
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
from .daemon_imaging import _safe_unlink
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


def parked_lenses(state):
    """Cameras whose lens privacy mode has parked, freshest reading first. Pure.

    The twin's last probe, overridden per camera by the control pass's own read of the
    switch (``state.privacy_seen``), which is never older than the probe: the twin only
    probes on control passes, right after that read. A ``None`` read keeps the twin value.
    """
    # Guard threads read these dicts while the daemon mutates them: iterate copies.
    parked = twin.cameras_in_privacy(dict(state.twin_fleet or {}))
    for name, seen in list((state.privacy_seen or {}).items()):
        if seen is True:
            parked.add(name)
        elif seen is False:
            parked.discard(name)
    return parked


def linkage_due(seen_at, now, hold_seconds):
    """True while a dual-lens camera's firmware owns its pan/tilt lens. Pure.

    ``seen_at`` is the newest time an event fired on that lens (see
    :func:`note_lens_event`). The firmware splits a long event every 180 s and a new
    segment re-arms this, so a subject that stays keeps the lens with the firmware; once
    no segment has come for ``hold_seconds`` the recall and the guard may move it again.
    """
    if not hold_seconds or seen_at is None:
        return False
    return now - seen_at < hold_seconds


# How long after a recall the lens may still be travelling back to the preset. Frames
# recorded inside it show the swing, not the scene.
PANLIMIT_SETTLE_SECONDS = 5


# Windows kept per camera. The SD follow-up reaches back a couple of minutes at most, so
# a handful covers every frame that can still be scored; older ones only waste memory.
PANLIMIT_WINDOW_KEEP = 8


def _record_out_of_bounds(state, name, now, poll_interval):
    """Note the interval in which this camera is known to have been off its span.

    The poll is the only evidence of *when* it left: it was inside at the previous one,
    so everything since then is suspect. Hence the window opens a full poll interval
    before the recall and closes once the lens has had time to travel back.
    """
    windows = state.pan_limit_out_of_bounds.setdefault(name, [])
    windows.append((now - max(float(poll_interval or 0), 0.0),
                    now + PANLIMIT_SETTLE_SECONDS))
    del windows[:-PANLIMIT_WINDOW_KEEP]


def _archive_panlimit_frame(cfg, axis, value, *, now, abandoned=None):
    """Best-effort frame of the out-of-bounds view, grabbed before the recall erases it.

    Deep-night guard interventions were undecidable after the fact — nothing below
    threshold is archived, so whether the guard pulled the camera off a wall or off a
    person was guesswork. Straight RTSP with the config credentials (no pytapo client
    needed); any failure is a debug line, never a reason to skip the recall.

    ``abandoned`` is set once the recall stopped waiting: a frame captured after that
    shows the swing back rather than the out-of-bounds view, so it is thrown away.
    """
    out_dir = sentlog.panlimit_dir_from_env()
    if out_dir is None:
        return
    try:
        user, password = resolve_rtsp_credentials(cfg)
        url = snapshot.rtsp_url(camera.active_host(cfg), user, password,
                                stream=cfg.rtsp_stream, port=cfg.rtsp_port)
        image = snapshot.capture_rtsp(url, timeout=cfg.rtsp_timeout, rotate=cfg.rotate,
                                      keyframes_only=cfg.rtsp_keyframes_only)
        if not image:
            log.debug("pan_limit %s: evidence grab returned nothing", cfg.name)
            return
        if abandoned is not None and abandoned.is_set():
            log.debug("pan_limit %s: evidence frame arrived after the recall", cfg.name)
            _safe_unlink(image)
            return
        try:
            sentlog.archive_panlimit_frame(out_dir, image, cfg.name,
                                           str(axis).split()[0], value, now=now)
        finally:
            _safe_unlink(image)
    except Exception:  # noqa: BLE001 - evidence must never block the recall
        log.debug("pan_limit %s: evidence grab failed", cfg.name, exc_info=True)


# Cameras with an evidence grab still running. A stream that hangs must not collect one
# stuck capture per recall.
_panlimit_grabs: set[str] = set()


_panlimit_grabs_lock = threading.Lock()


def _archive_panlimit_frame_bounded(cfg, axis, value, *, now, budget):
    """``_archive_panlimit_frame`` that holds the recall for at most ``budget`` seconds."""
    if sentlog.panlimit_dir_from_env() is None:
        return
    with _panlimit_grabs_lock:
        if cfg.name in _panlimit_grabs:
            log.debug("pan_limit %s: previous evidence grab still running", cfg.name)
            return
        _panlimit_grabs.add(cfg.name)
    abandoned = threading.Event()

    def grab():
        try:
            _archive_panlimit_frame(cfg, axis, value, now=now, abandoned=abandoned)
        finally:
            with _panlimit_grabs_lock:
                _panlimit_grabs.discard(cfg.name)

    worker = threading.Thread(target=grab, name=f"panlimit-evidence-{cfg.name}", daemon=True)
    try:
        worker.start()
    except RuntimeError:
        with _panlimit_grabs_lock:
            _panlimit_grabs.discard(cfg.name)
        log.debug("pan_limit %s: evidence grab not started", cfg.name, exc_info=True)
        return
    worker.join(budget)
    if worker.is_alive():
        abandoned.set()
        log.info("pan_limit %s: evidence grab took over %gs, recalling without it",
                 cfg.name, budget)


# A failed ONVIF build is retried after poll_interval * 2**fails, at most this many seconds.
# Every build parses the WSDL/XSD into ~2.8 MB of cyclic garbage: rebuilt on each 6 s poll
# while a camera was offline it took a Pi to OOM within the hour.
PAN_GUARD_REBUILD_CAP = 300


# Bounded WSDL fetch and ONVIF calls: a dead camera must not hold the loop for zeep's
# default 300 s. Looser than the stop guard's 1 s, since GotoPreset shares the transport.
PAN_GUARD_ONVIF_TIMEOUT = 3


def _pan_guard_pass(app: AppConfig, cam_clients, state: MonitorState, *, now, secrets,
                    night=True):
    """Soft pan-limit: recall a camera that auto-tracked past its preset span (see
    :mod:`tapo_monitor.panlimit`). Runs every tick, throttled per camera by
    ``pan_limit.poll_interval``. ONVIF is independent of the pytapo ``cam_clients`` and its
    own client/bounds are cached in ``state.pan_guard``; any ONVIF error is logged and the
    client rebuilt next poll — the guard must never kill the loop.

    Every recall is cleared with :func:`tapo_monitor.motion.decide` first: a lens parked by
    privacy mode is not touched at all (see :func:`parked_lenses`), and one a
    ``track_hold`` keeps on a subject is recalled only after ``pan_limit.hold_grace``
    seconds of continuous out-of-bounds. A ``GotoPreset`` the motor refuses (the lens
    parked between control passes) is counted as a privacy refusal and keeps the client.
    """
    parked = parked_lenses(state)
    for cfg in app.cameras:
        pl = cfg.pan_limit
        if not pl.enabled or pl.mode == "stop":
            continue
        if "batterywake" in cfg.detection.sources:      # ONVIF is a login too
            continue
        g = state.pan_guard.setdefault(cfg.name, {})
        if g.get("last_poll") is not None and now - g["last_poll"] < pl.poll_interval:
            continue
        g["last_poll"] = now
        if cfg.name in parked:
            motion.count_refusal(state.motion_refusals, cfg.name, motion.GUARD,
                                 motion.PRIVACY)
            if g.get("refused") != motion.PRIVACY:
                log.info("pan_limit %s: lens parked by privacy mode; not polling", cfg.name)
            g["refused"] = motion.PRIVACY
            g.pop("out_since", None)
            continue
        if "ptz" not in g and (now < g.get("retry_at", -math.inf)
                               or state.network_reachable.get(cfg.name) is False):
            # Backing off a failed build, or the ping already says the camera is gone:
            # a build now would only fail again and leave its WSDL garbage behind.
            g.pop("out_since", None)
            continue
        cached = "ptz" in g
        try:
            if g.get("ptz_host") not in (None, camera.active_host(cfg)):
                # The camera moved to another address: the ONVIF client points at the old one.
                for key in ("ptz", "token", "bounds", "tilt_bounds"):
                    g.pop(key, None)
            if "ptz" not in g:
                g["ptz_host"] = camera.active_host(cfg)
                user = os.getenv(pl.onvif_user_env or "", "")
                password = os.getenv(pl.onvif_password_env or "", "")
                g["ptz"], g["token"] = panlimit.build_ptz(
                    g["ptz_host"], pl.onvif_port, user, password,
                    timeout=PAN_GUARD_ONVIF_TIMEOUT)
                g["bounds"] = panlimit.read_preset_bounds(g["ptz"], g["token"])
                log.info("pan_limit %s: preset bounds %s", cfg.name, g["bounds"])
                if pl.tilt:
                    g["tilt_bounds"] = panlimit.read_preset_tilt_bounds(
                        g["ptz"], g["token"], pl.tilt_min, pl.tilt_max)
                    log.info("pan_limit %s: tilt bounds %s", cfg.name, g["tilt_bounds"])
            x = panlimit.read_pan_x(g["ptz"], g["token"])
            if g.pop("fails", 0):
                g.pop("retry_at", None)
                log.info("pan_limit %s: ONVIF answering again", cfg.name)
            target = panlimit.limit_target(x, g.get("bounds"), pl.margin)
            axis, value = "pan x", x
            # Tilt only when pan is already within bounds: a preset sets both axes, so one
            # recall fixes whichever is out and a second read would just cost a round trip.
            if target is None and pl.tilt:
                y = panlimit.read_tilt_y(g["ptz"], g["token"])
                target = panlimit.limit_target(y, g.get("tilt_bounds"), pl.margin)
                axis, value = "tilt y", y
            if target is None:
                g.pop("out_since", None)
                g.pop("refused", None)
                continue
            out_since = g.setdefault("out_since", now)
            plan = state.desired_plans.get(cfg.name)
            held = hold_due(state.last_seen.get(cfg.name), now, cfg.tracking.track_hold,
                            state.recall_hold_since.get(cfg.name))
            linked = linkage_due(
                state.lens_linkage_at.get(cfg.name), now,
                detection.event_profile(getattr(cfg, "event_profile", None)).linkage_hold)
            move = motion.decide(motion.GUARD, hold=held,
                                 autotrack_on=bool(getattr(plan, "autotrack_on", False)),
                                 out_of_bounds_for=now - out_since,
                                 hold_grace=pl.hold_grace, linkage=linked)
            if not move.allowed:
                motion.count_refusal(state.motion_refusals, cfg.name, motion.GUARD,
                                     move.reason)
                if move.reason == motion.LINKAGE:
                    if g.get("refused") != move.reason:
                        log.info("pan_limit %s: %s=%.4f out of bounds; recall waits while "
                                 "the firmware's lens linkage moves the pan/tilt lens",
                                 cfg.name, axis, value)
                    g["refused"] = move.reason
                    # The firmware aimed it there on purpose: the grace starts afresh
                    # once the linkage lets go.
                    g.pop("out_since", None)
                    continue
                if g.get("refused") != move.reason:
                    log.info("pan_limit %s: %s=%.4f out of bounds; recall waits up to %ds "
                             "while auto-track holds a subject",
                             cfg.name, axis, value, pl.hold_grace)
                g["refused"] = move.reason
                continue
            g.pop("refused", None)
            # recall_evidence false (recall first): nothing stands between the decision
            # and GotoPreset, so the lens gets no extra grab time to travel further.
            if pl.recall_evidence and pl.evidence_budget is None:
                _archive_panlimit_frame(cfg, axis, value, now=now)
            elif pl.recall_evidence:
                _archive_panlimit_frame_bounded(cfg, axis, value, now=now,
                                                budget=pl.evidence_budget)
            try:
                panlimit.goto_preset(g["ptz"], g["token"], target)
            except Exception as e:  # noqa: BLE001 - classified below, re-raised if transport
                if not panlimit.is_motor_refusal(e):
                    raise
                # The lens was parked between control passes: the camera answered, the
                # motor refused. Keep the client — rebuilding it every poll only adds
                # logins to a camera that is answering fine.
                motion.count_refusal(state.motion_refusals, cfg.name, motion.GUARD,
                                     motion.PRIVACY)
                if g.get("refused") != motion.PRIVACY:
                    log.info("pan_limit %s: recall preset %s refused by a parked lens: %s",
                             cfg.name, target, e)
                g["refused"] = motion.PRIVACY
                g.pop("out_since", None)
                continue
            g.pop("out_since", None)
            state.pan_limit_recall_at[cfg.name] = now
            _record_out_of_bounds(state, cfg.name, now, pl.poll_interval)
            log.info("pan_limit %s: %s=%.4f out of bounds -> recall preset %s",
                     cfg.name, axis, value, target)
        except Exception as e:  # noqa: BLE001 - an ONVIF hiccup must not kill the loop
            fails = g["fails"] = g.get("fails", 0) + 1
            wait = capped_exp(pl.poll_interval, fails, PAN_GUARD_REBUILD_CAP)
            g["retry_at"] = now + wait
            log.warning("pan_limit %s: %s (failure #%d; next ONVIF build in %ds)",
                        cfg.name, e, fails, wait)
            g.pop("ptz", None)          # force a clean rebuild once the backoff expires
            g.pop("token", None)
            if not cached:
                # The client built in this pass is garbage now, and its WSDL/XSD cycles
                # are not reliably collected before the next build adds more.
                gc.collect()
            # An unread position breaks the "continuously out of bounds" the hold grace
            # measures; a stale start would recall the lens with no grace on return.
            g.pop("out_since", None)
