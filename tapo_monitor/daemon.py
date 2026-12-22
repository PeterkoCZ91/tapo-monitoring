"""Config-driven daemon: one per-camera state machine for the whole fleet.

Replaces the trio of standalone scripts (camera_automation / person_monitor / groq_watch)
with a single loop that, each tick and per camera:

1. determines day/night (``scheduling.is_night``) and rain (``weather.is_raining_now``);
2. builds a pure :class:`CameraPlan` (what tracking / sensitivity / preset should be);
3. applies it in the firmware-safe order (SmartTrack/sensitivity/preset first, auto-track
   asserted last — see :mod:`tapo_monitor.tracking`).

The planning step is pure and tested; the apply/run steps are thin I/O orchestration.

Alongside camera control (:func:`run_once`), the daemon runs the detection pipeline each
tick (:func:`run_monitor_pass`): for every camera polling ``getevents`` it advances a
per-camera watermark held in :class:`MonitorState` and fires the enrich/notify steps via
:func:`monitor.run_monitor`. Secrets are resolved from the environment once per tick by
:func:`resolve_secrets`.
"""

import logging
import math
import os
import signal
import time as _time
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from . import (
    alarminfo,
    batteryrunner,
    camera,
    cli,
    detection,
    dnsfix,
    enrich,
    facegallery,
    health,
    incident_archive,
    ledger,
    logsafe,
    monitor,
    mqtt,
    netdiag,
    notify,
    recclip,
    rediscover,
    reliability,
    reolink,
    reviewdigest,
    runtime_state,
    sampler,
    scene,
    scheduling,
    scorer,
    sdclip,
    sdworker,
    sentlog,
    snapshot,
    statusd,
    stopcontrol,
    twin,
    weather,
)
from .config import (
    AppConfig,
    sleeps,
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
from .daemon_connect import (  # noqa: F401
    ADDRESS_CONFLICT_LOG_EVERY,
    FAILOVER_AFTER_FAILS,
    FAILOVER_AUTH_REJECT_SECONDS,
    FAILOVER_REJECT_MAX_SECONDS,
    FAILOVER_REJECT_SECONDS,
    PRIMARY_PROBE_INTERVAL,
    _camera_answers,
    _confirm_switch,
    _connect_camera,
    _connect_reolink,
    _fail_over,
    _log_address_conflict,
    _maybe_return_to_primary,
    _recall_preset,
    _recall_state,
    _reject_seconds,
    _revert_return,
    _settle_rediscovered,
    _take_rediscovered,
    backoff_seconds,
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
from .daemon_imaging import (  # noqa: F401
    _caption_describe,
    _crop_too_small,
    _default_snapshot,
    _lens_snapshot,
    _reduced,
    _run_crop_ffmpeg,
    _run_downscale,
    _run_ffmpeg,
    _safe_unlink,
    _sampler_snapshot,
    _unique_jpg,
    _widen_to_scene_ratio,
    compute_crop,
    crop_for_subject,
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
from .daemon_notices import (  # noqa: F401
    _APP_PUSH_KNOWN,
    PERSON_RESTORED_QUIET,
    _app_push_logged,
    _battery_notices,
    _deliver_battery_job,
    _deliver_battery_lines,
    _deliver_battery_ring,
    _detection_text,
    _finish_battery_job,
    app_notifications_from_reading,
    app_notifications_notice_pass,
    detection_notice_pass,
    note_lens_event,
    privacy_notice_pass,
    run_batterywake_pass,
)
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
from .daemon_plan import (  # noqa: F401
    _LAMP_KEY_UNSUPPORTED_LOGGED,
    _LENS_KIND,
    UNREAD_REPAIR_SECONDS,
    CameraPlan,
    _apply_night_vision_mode,
    _int_or_none,
    _note_lamp_key_unsupported,
    _read_lens_setting,
    _repair,
    _repair_allowed,
    _repair_lens_setting,
    _repair_lenses,
    apply_plan,
    plan_camera,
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
from .daemon_scoring import (  # noqa: F401
    _SCORE_RESULTS,
    _SCORE_RESULTS_LOCK,
    _SCORE_RESULTS_MAX,
    SCORE_PARALLEL,
    SCORER_DOWN_NOTICE_AFTER,
    SCORER_RETRY_DELAY,
    _default_score_for,
    _entry_score,
    _fetch_scorer_metrics,
    _recall_score_result,
    _remember_score_result,
    _score_all,
    _score_key,
    _scorer_label,
    apply_active_scorers,
    holds_unscored,
    score_for,
    scorer_threshold,
    watch_scorer_health,
    watch_scorer_switches,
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


def read_privacy(cam):
    """Read the privacy switch on an already-connected client: True, False or None.

    One getter call, no login: the twin probes privacy only every ``probe_interval``
    (15 min by default), which let the first control pass after the switch went on send
    a recall the parked lens could only refuse, and restored the aim up to a probe late
    after it went off. ``None`` — firmware without the call, a refused or odd answer —
    means "not known" and callers fall back to the twin; it is never read as parked.
    """
    getter = getattr(cam, "getPrivacyMode", None)
    if not callable(getter):
        return None
    try:
        return twin.privacy_from_reading(getter())
    except Exception as exc:  # noqa: BLE001 - an optional read must not stop the pass
        log.debug("privacy read failed: %s", logsafe.describe(exc))
        return None


def _switch_state(value):
    """``{"enabled": "on"|"off"}`` -> True/False; any other shape -> None. Pure."""
    if isinstance(value, Mapping):
        flag = value.get("enabled")
        if flag in ("on", "off"):
            return flag == "on"
    return None


def read_detection(cam):
    """Read motion and person detection on a connected client: ``{"motion", "person"}``.

    Each value is True/False, or None when the getter is missing, refused or answers an
    odd shape — "not known", never read as "off". Getters without ``chn_id``, which on a
    dual-lens camera answer for the wide lens only; such a camera is read per lens instead
    (:func:`read_lenses`, :func:`detection_from_lenses`).
    """
    out = {}
    for kind, name in (("motion", "getMotionDetection"), ("person", "getPersonDetection")):
        getter = getattr(cam, name, None)
        value = None
        if callable(getter):
            try:
                value = _switch_state(getter())
            except Exception as exc:  # noqa: BLE001 - an optional read must not stop the pass
                log.debug("%s detection read failed: %s", kind, logsafe.describe(exc))
        out[kind] = value
    return out


# What a dual-lens control pass reads per lens (``chn_id``) before repairing it, and which
# reading each self-heal compares against.
_LENS_READS = (("motion", "getMotionDetection"), ("person", "getPersonDetection"),
               ("vehicle", "getVehicleDetection"))


def read_lenses(cam, channels):
    """Read motion, person and vehicle detection per lens: ``{"channels", kind: {chn: …}}``.

    One getter call per kind with ``chn_id=channels`` (three per control pass), for a
    dual-lens camera only. Each ``kind`` maps a lens channel (int) to that lens's answer;
    a lens missing from it — getter missing, refused, or an odd shape — is "not known":
    the repair writes to it anyway, and the detection notice never reads it as "off".
    """
    chn = [int(c) for c in channels]
    out: dict[str, Any] = {"channels": tuple(chn)}
    for kind, name in _LENS_READS:
        getter = getattr(cam, name, None)
        per_lens: dict[int, Mapping] = {}
        raw = None
        if callable(getter):
            try:
                raw = getter(chn_id=list(chn))
            except Exception as exc:  # noqa: BLE001 - an optional read must not stop the pass
                log.debug("per-lens %s detection read failed: %s", kind,
                          logsafe.describe(exc))
        if isinstance(raw, Mapping):
            for c in chn:
                lens = raw.get(str(c), raw.get(c))
                if isinstance(lens, Mapping):
                    per_lens[c] = lens
        out[kind] = per_lens
    return out


def lens_name(profile, channel):
    """What a notice calls lens ``channel`` of ``profile``: ``pan/tilt`` or ``wide``. Pure."""
    if channel == detection.event_profile(profile).pt_channel:
        return "pan/tilt"
    return "wide" if channel == 1 else f"lens {channel}"


def detection_from_lenses(lenses, profile=None):
    """:func:`read_detection`'s answer, from a per-lens reading (:func:`read_lenses`). Pure.

    A switch is False when any lens reads it off, True when every lens reads it on, None
    otherwise. When only some lenses are off they are named under ``lenses`` (kind ->
    lens names) so the notice can say which; a switch off on every lens names none.
    """
    channels = tuple(lenses.get("channels", ()))
    out: dict[str, Any] = {}
    named: dict[str, tuple] = {}
    for kind in ("motion", "person"):
        reading = lenses.get(kind) or {}
        states = {c: _switch_state(reading.get(c)) for c in channels}
        off = [c for c, on in states.items() if on is False]
        if off:
            out[kind] = False
            if len(off) < len(channels):
                named[kind] = tuple(lens_name(profile, c) for c in off)
        elif channels and all(on is True for on in states.values()):
            out[kind] = True
        else:
            out[kind] = None
    if named:
        out["lenses"] = named
    return out


def read_app_notifications(cam, camera=None):
    """Read the Tapo app's notification switch (``getMsgPushConfig``): True/False/None.

    pytapo's ``getNotificationsEnabled`` asks ``chn1_msg_push_info``, which is device-wide
    (``chn2_…`` answers -40101 on a dual-lens camera). A missing or refused call is None.
    """
    getter = getattr(cam, "getNotificationsEnabled", None)
    if not callable(getter):
        return None
    try:
        value = getter()
    except Exception as exc:  # noqa: BLE001 - an optional read must not stop the pass
        log.debug("app notification read failed for %s: %s", camera, logsafe.describe(exc))
        return None
    return app_notifications_from_reading(value, camera)


def run_once(app: AppConfig, now=None, connect=None, is_night=None, is_raining=None,
             repair_failures=None, privacy=None, hold=None, motion_refusals=None,
             privacy_seen=None, linkage=None, detection_seen=None, app_push_seen=None):
    """One pass over all cameras. Dependencies injectable for testing.

    Returns a dict {camera_name: CameraPlan} of what was planned. ``repair_failures`` is
    the sink for refused self-heals, so a day of them can be reported rather than only
    logged one line at a time. ``privacy`` names the cameras whose lens the twin last saw
    parked; they get every configuration call but no motor call. ``hold`` names the
    cameras whose auto-track is currently on a subject; they keep every configuration call
    too, but their preset recall waits (see :func:`cameras_holding_recall`). ``linkage``
    names dual-lens cameras whose firmware is moving the pan/tilt lens; their recall
    waits too, whatever auto-track says (see :func:`cameras_under_linkage`).

    A camera that moves (a preset or the pan guard) also has its privacy switch read on
    the connected client this pass (:func:`read_privacy`); a definite answer overrides the
    twin's ``privacy`` for this pass and is stored in ``privacy_seen`` for the guard.

    A ``detection_notice`` camera has motion and person detection read BEFORE
    :func:`apply_plan` re-asserts person detection, into ``detection_seen``: person is
    ``"restored"`` when it was off and the self-heal switched it back on this pass. A
    ``follow_app_notifications`` camera has the app's notification switch read into
    ``app_push_seen``. Both are cleared per camera first, so an unread pass decides nothing.
    """
    now = now if now is not None else _time.time()
    is_night = is_night or scheduling.is_night
    if is_raining is None:
        def is_raining(now, *, threshold, poll_interval):
            return weather.is_raining_now(
                now,
                threshold=threshold,
                poll_interval=poll_interval,
                lat=app.location.lat,
                lon=app.location.lon,
                tz=app.location.tz,
            )

    night = is_night() if is_night is not scheduling.is_night else scheduling.is_night(location=app.location)
    plans = {}
    for cfg in app.cameras:
        rain_active = False
        # Use the config location; weather module defaults are import-time env values.
        if cfg.weather.strategy != "none" or cfg.weather.storm_park:
            rain_active = is_raining(
                now,
                threshold=cfg.weather.precip_threshold,
                poll_interval=cfg.weather.poll_interval,
            )
        lt = cfg.light_trigger
        if lt.enabled and lt.weather == "veto":
            # The lamp veto only reads this; the weather is fetched here, never in the event path.
            wet = rain_active or is_raining(
                now, threshold=cfg.weather.precip_threshold,
                poll_interval=cfg.weather.poll_interval)
            _LAMP_WET.setdefault(cfg.name, weather.WetHold()).update(
                now, wet, cfg.weather.clear_delay)
        plan = plan_camera(cfg, effective_night(cfg, night), rain_active,
                           datetime.fromtimestamp(now))
        plans[cfg.name] = plan
        if privacy_seen is not None:
            privacy_seen.pop(cfg.name, None)
        if detection_seen is not None:
            detection_seen.pop(cfg.name, None)
        if app_push_seen is not None:
            app_push_seen.pop(cfg.name, None)
        if connect is not None:
            cam, _err = connect(cfg)
            # A Reolink camera has none of the Tapo control API: connect only keeps its
            # event subscription alive.
            if cam is not None and not reolink.is_reolink(cfg):
                profile = detection.event_profile(getattr(cfg, "event_profile", None))
                # A dual-lens camera has its detection read per lens once, before the
                # self-heal: the repairs write only to the lenses that drifted, and the
                # detection notice reads the same answer (no second read).
                lens_read = (read_lenses(cam, profile.channels) if profile.channels
                             else None)
                detection_read = None
                if cfg.detection_notice and detection_seen is not None:
                    detection_read = (detection_from_lenses(lens_read, profile)
                                      if lens_read is not None else read_detection(cam))
                if (cfg.follow_app_notifications or cfg.app_notifications_notice) and app_push_seen is not None:
                    pushes = read_app_notifications(cam, cfg.name)
                    if pushes is not None:
                        app_push_seen[cfg.name] = pushes
                privacy_on = cfg.name in (privacy or ())
                if plan.preset or cfg.pan_limit.enabled or cfg.privacy_notice:
                    fresh = read_privacy(cam)
                    if fresh is not None:
                        privacy_on = fresh
                        if privacy_seen is not None:
                            privacy_seen[cfg.name] = fresh
                # apply_plan asserts auto-track last and verifies it. Dropping that answer
                # made a camera that refuses auto-track indistinguishable from a healthy
                # one: every other control call is accepted, and the one setting the night
                # depends on never takes — with not a single log line to show for it.
                # Passed only when set, so the call a single-lens camera sees is unchanged.
                linked: dict[str, Any] = ({"linkage": True} if cfg.name in (linkage or ())
                                          else {})
                repaired: set[str] = set()
                if detection_read is not None:
                    linked["repaired"] = repaired
                if lens_read is not None:
                    linked["lenses"] = lens_read
                controller = getattr(cam, "_rotation_stop_control", None)
                if controller is not None:
                    plan = controller.control_plan(plan)
                    plans[cfg.name] = plan
                if not apply_plan(cam, plan, app.reliability,
                                  repair_failures=repair_failures, camera=cfg.name,
                                  privacy_on=privacy_on,
                                  hold=cfg.name in (hold or ()),
                                  motion_refusals=motion_refusals, **linked):
                    log.warning("auto-track %s not confirmed for %s: the camera took the "
                                "call but read back the other state",
                                "on" if plan.autotrack_on else "off", cfg.name)
                if detection_read is not None and detection_seen is not None:
                    if (detection_read["person"] is False
                            and "person_detection" in repaired):
                        detection_read["person"] = "restored"
                    detection_seen[cfg.name] = detection_read
    return plans


def resolve_secrets(app: AppConfig) -> dict:
    """Read secret values from the env vars named in the config. Pure-ish (env read only).

    Missing or unset env vars resolve to an empty string so callers never crash.
    Returns {telegram_token, telegram_chat, groq_key, face_names}.
    """
    def env(mapping, key):
        name = (mapping or {}).get(key)
        return os.environ.get(name, "") if name else ""

    return {
        "telegram_token": env(app.telegram, "token_env"),
        "telegram_chat": env(app.telegram, "chat_id_env"),
        "groq_key": env(app.groq, "api_key_env"),
        # The vision endpoint's settings, so any OpenAI-compatible server can
        # answer: a local llama.cpp/vLLM/Ollama keeps the frames on the LAN.
        "vision": {
            "base_url": (app.groq or {}).get("base_url") or enrich.DEFAULT_BASE_URL,
            "model": (app.groq or {}).get("model") or enrich.DEFAULT_MODEL,
            "prompt": (app.groq or {}).get("prompt") or enrich.VISION_PROMPT,
            "max_tokens": int((app.groq or {}).get("max_tokens") or 160),
            "timeout": int((app.groq or {}).get("timeout") or 20),
            "json_mode": bool((app.groq or {}).get("json_mode", True)),
        },
        "face_names": enrich.parse_face_names(env(app.faces, "names_env")),
    }


@dataclass
class MonitorState:
    """Per-camera state carried across ticks.

    ``last_seen``         detection watermark (newest start_time alerted).
    ``last_alert``        timestamp of the last detection alert sent (cooldown gate).
    ``last_event_start``  camera event start time of the last alert/deferred alert.
    ``fail_since``        when the current network outage began, or absent if up.
    ``outage_alerted``    cameras for which a 🔴 outage alert has already fired.
    ``online_since``      beginning of the current observed-online interval.
    ``last_success``      most recent successful health observation.
    ``last_outage_duration`` duration of the most recently completed outage.
    ``last_observed_uptime`` observed uptime immediately before the current/last outage.
    ``reconnect_count``   completed observed offline -> online transitions.
    ``recovery_pending``  recovery notifications awaiting confirmed delivery.
    ``total_observed_online`` accumulated completed online intervals.
    ``total_observed_offline`` accumulated completed offline intervals.
    ``network_reachable`` latest unauthenticated ICMP observation per camera.
    ``network_fails``     consecutive failed ICMP observations per camera.
    ``active_hosts``      failed-over address per camera (persisted in the health file).
    ``connect_fails``     consecutive API failures per camera (drives auth backoff).
    ``connect_backoff_until`` earliest time we may try connecting again per camera.
    ``health_path``       optional durable health-state path used by the daemon.
    ``events_reachable``  latest getEvents poll outcome per camera.
    ``rtsp_reachable``    latest event-triggered RTSP snapshot outcome per camera.
    ``twin_fleet``        latest redacted Digital Twin entry per camera.
    ``groups``            open sampler event-groups per camera (see tapo_monitor.sampler).
    ``last_tick_at``      wall time of the most recent tick attempt.
    ``last_tick_ok``      whether that tick completed without raising.
    """
    last_seen: dict = field(default_factory=dict)
    last_alert: dict = field(default_factory=dict)
    last_event_start: dict = field(default_factory=dict)
    fail_since: dict = field(default_factory=dict)
    outage_alerted: dict = field(default_factory=dict)
    outage_preserver: incident_archive.OutagePreserver = field(default_factory=incident_archive.OutagePreserver)
    online_since: dict = field(default_factory=dict)
    last_success: dict = field(default_factory=dict)
    last_outage_duration: dict = field(default_factory=dict)
    last_observed_uptime: dict = field(default_factory=dict)
    reconnect_count: dict = field(default_factory=dict)
    recovery_pending: dict = field(default_factory=dict)
    total_observed_online: dict = field(default_factory=dict)
    total_observed_offline: dict = field(default_factory=dict)
    network_reachable: dict = field(default_factory=dict)
    # Outage diagnosis (neighbour state, host Wi-Fi, camera signal); runtime only.
    net_diag: netdiag.Diagnostics = field(default_factory=netdiag.Diagnostics)
    network_fails: dict = field(default_factory=dict)
    # Opt-in host failover (``host:`` as a list). ``active_hosts`` is the persisted choice
    # per camera, ``host_identity`` the camera's MAC (memory only) and ``failover_rejected``
    # the candidates that answered TCP but turned out to be another device.
    active_hosts: dict = field(default_factory=dict)
    # Opt-in scorer failover (``scorer.url`` as a list): ``{primary url: active index}``,
    # persisted in the health file next to ``active_hosts``.
    active_scorers: dict = field(default_factory=dict)
    host_identity: dict = field(default_factory=dict)
    failover_rejected: dict = field(default_factory=dict)
    # Opt-in MAC rediscovery (``mac:``): searches on a worker thread, the address found per
    # camera (``{"host", "mac"}``, persisted in the health file), one pending notice per
    # move, and when the "address is this host's own" / "other MAC there" lines were logged.
    rediscovery: rediscover.Rediscovery = field(default_factory=rediscover.Rediscovery)
    discovered_hosts: dict = field(default_factory=dict)
    host_moved_notices: dict = field(default_factory=dict)
    address_conflict_logged: dict = field(default_factory=dict)
    # Return to the primary host: when the active address last changed, and consecutive
    # successful TCP probes of the primary while failed over (memory only).
    host_switched_at: dict = field(default_factory=dict)
    # Consecutive "that address is another device" refusals per camera and candidate.
    reject_streak: dict = field(default_factory=dict)
    primary_ok: dict = field(default_factory=dict)
    primary_probe_at: dict = field(default_factory=dict)
    connect_fails: dict = field(default_factory=dict)
    connect_backoff_until: dict = field(default_factory=dict)
    health_path: str | None = None
    events_reachable: dict = field(default_factory=dict)
    event_error: dict = field(default_factory=dict)
    event_fail_since: dict = field(default_factory=dict)
    event_alerted: dict = field(default_factory=dict)
    event_restart_attempted: dict = field(default_factory=dict)
    rtsp_reachable: dict = field(default_factory=dict)
    latency: dict = field(default_factory=dict)
    recorder_health: dict = field(default_factory=dict)
    repair_failures: dict = field(default_factory=dict)
    repair_last_failure_at: float | None = None
    desired_plans: dict = field(default_factory=dict)
    twin_last_probe: dict = field(default_factory=dict)
    twin_fleet: dict = field(default_factory=dict)
    twin_alerted: dict = field(default_factory=dict)
    # Lamp-without-cause: cameras whose current episode is already on record.
    twin_lamp_episode: dict = field(default_factory=dict)
    twin_path: str | None = None
    event_ledger: object | None = None
    tick_fail_since: float | None = None
    stall_alerted: bool = False
    # Read by the status endpoint: "did the last tick complete, and when was it?"
    # None until the first tick has run.
    last_tick_at: float | None = None
    last_tick_ok: bool | None = None
    ledger_handler: ledger.AuditLedgerHandler | None = None
    retention_maintenance: sentlog.RetentionMaintenance | None = None
    pending_sd: list = field(default_factory=list)
    lastalarm_clients: dict = field(default_factory=dict)   # camera -> alarminfo.LastAlarmClient
    # faces.from_camera: camera -> {face_id: name}, when each is read again, and the
    # names_env mapping that overrides them (captured on the first read).
    face_gallery: dict = field(default_factory=dict)
    face_gallery_due: dict = field(default_factory=dict)
    face_env_names: dict | None = None
    face_gallery_failed: set = field(default_factory=set)   # warned, not yet read again
    groups: dict = field(default_factory=dict)
    scene_coordinator: scene.SceneCoordinator = field(default_factory=scene.SceneCoordinator)
    pan_guard: dict = field(default_factory=dict)   # per-camera ONVIF pan-limit state
    stop_controls: dict = field(default_factory=dict)
    # Per camera, the privacy switch as the last control pass read it (True/False); absent
    # when unread, so the twin's probe applies (see parked_lenses).
    privacy_seen: dict = field(default_factory=dict)
    # camera -> privacy state last announced on Telegram (privacy_notice); persisted
    privacy_announced: dict = field(default_factory=dict)
    # Per camera, motion/person detection as the last control pass read it (see run_once;
    # person may be "restored"), and what detection_notice last announced; the latter is
    # persisted. Per camera, the Tapo app's notification switch as last read (True/False,
    # absent when unread: an unread switch never silences).
    detection_seen: dict = field(default_factory=dict)
    detection_announced: dict = field(default_factory=dict)
    app_push_seen: dict = field(default_factory=dict)
    app_push_announced: dict = field(default_factory=dict)
    # Wall time of the last pan_limit recall per camera (the tick's own `now`, so it is
    # directly comparable to the sampler's): lets an expiring hold tell "no second frame
    # ever came" from "the guard yanked the subject out of view mid-corroboration".
    pan_limit_recall_at: dict = field(default_factory=dict)
    # Per camera, when the current uninterrupted preset-recall hold started (see
    # cameras_holding_recall). Cleared the moment the recall is let through again, so the
    # cap always measures one stretch rather than the whole night.
    recall_hold_since: dict = field(default_factory=dict)
    # Per dual-lens camera, the newest camera time (event end, else start) at which an
    # event fired on its pan/tilt lens: the firmware's lens linkage is moving that lens
    # then, so the motor paths leave it alone for the profile's linkage_hold after it.
    lens_linkage_at: dict = field(default_factory=dict)
    # Per camera, refused motor moves by "<requester>:<reason>" (see tapo_monitor.motion),
    # so a lens held on purpose is distinguishable from one nothing is trying to move.
    motion_refusals: dict = field(default_factory=dict)
    # Queues and cooldowns persisted across a restart (see tapo_monitor.runtime_state):
    # the file path, and the snapshot last written so an unchanged tick skips the write.
    runtime_path: str | None = None
    runtime_saved: dict | None = None
    # What the last start restored from runtime.json (counts), reported in the digest.
    runtime_restored: dict = field(default_factory=dict)
    # Detached view the status endpoint serves, republished by the main thread every tick
    # (see statusd.publish); the endpoint thread never reads the live dicts above.
    status_view: dict | None = None
    # Per camera, the recent intervals in which the lens is known to have been off its
    # allowed span. The SD follow-up arrives ~2 minutes after the event and re-scores what
    # the camera *recorded*, so the guard having fixed the aim by then does not help: the
    # out-of-bounds view is already on the card. These windows let those frames be skipped.
    pan_limit_out_of_bounds: dict = field(default_factory=dict)
    # ── hubpoll (battery cameras indexed on a hub) ───────────────────────────
    # Sessions are keyed by hub host, not camera: two cameras on one hub share the single
    # session that hub tolerates. Kept here rather than in ``cam_clients`` because that
    # mapping is cleared on every control pass, which would destroy a held session.
    hub_clients: dict = field(default_factory=dict)
    hub_devices: dict = field(default_factory=dict)   # camera -> hub-side {device_id, mac}
    hub_cursor: dict = field(default_factory=dict)    # camera -> newest clip start consumed
    hub_last_poll: dict = field(default_factory=dict)
    # camera -> time the hub last answered a query for it (the fleet digest's probe for
    # a camera that sleeps through pings); a dead or backing-off session never sets it.
    hub_last_ok: dict = field(default_factory=dict)
    # Hub alerts whose Telegram delivery failed, waiting for a bounded retry (the hub
    # cursor has already moved past their clip, so this queue is the only copy).
    pending_hub: list = field(default_factory=list)
    # ``hub_clip_worker``: clips noticed on the hub whose download runs on the worker. The
    # cursor is already past them, so this list (persisted) is the only copy of the alert.
    pending_hub_clips: list = field(default_factory=list)
    hub_clip_started: dict = field(default_factory=dict)   # (camera, start) -> submit time
    # batterywake: camera -> start of the newest event collected (see batteryrunner); the
    # runner owns the live value, the daemon copies it here so runtime.json carries it.
    battery_cursor: dict = field(default_factory=dict)
    battery_watch: dict = field(default_factory=dict)
    hub_cursor_path: str | None = None
    # Inactivity watchdog: newest clip start seen this process, next allowed hub query and
    # when the last notice went out (persisted beside the cursor so a restart cannot repeat it).
    hub_last_clip: dict = field(default_factory=dict)
    hub_inactive_next_check: dict = field(default_factory=dict)
    hub_inactive_alerted: dict = field(default_factory=dict)
    hub_inactive_path: str | None = None
    # Log-disk floor (see _log_disk_pass): next check and whether the warning is out. In
    # memory only, so a restart while the disk is still low repeats the warning once.
    log_disk_next_check: float = 0.0
    log_disk_warned: bool = False


def update_stall(state: "MonitorState", ok, now, threshold):
    """Pure transition for the daemon's own liveness. Returns ("alert"|"recovered"|None, state).

    ``ok`` is whether the last tick completed. Emits "alert" once when ticks have been
    failing continuously for ``threshold`` seconds, "recovered" once when one succeeds
    after that alert.
    """
    if ok:
        was_alerted = state.stall_alerted
        state.tick_fail_since = None
        state.stall_alerted = False
        return ("recovered", state) if was_alerted else (None, state)

    if state.tick_fail_since is None:
        state.tick_fail_since = now
    # Same debounce as the per-camera outage watchdog: once per outage, not per tick.
    if notify.outage_alert_due(state.tick_fail_since, now, state.stall_alerted, threshold):
        state.stall_alerted = True
        return "alert", state
    return None, state


def stall_watchdog(app: AppConfig, state: "MonitorState", secrets, *, ok, now):
    """Alert when the daemon's own loop has been failing for too long.

    The per-camera outage watchdog runs inside ``loop_step``; when that call is what
    breaks, it never runs at all — the daemon just logs a tick error every poll and goes
    quiet, which is indistinguishable from a calm night. This one lives in the outer
    loop, so a daemon throwing on every tick still says so out loud.

    Best-effort by construction: it must never be the reason the surviving loop dies.
    """
    try:
        event, _ = update_stall(state, ok, now, app.alerts.stall_threshold)
        if event == "alert":
            down = notify.format_duration(max(0, now - (state.tick_fail_since or now)))
            if notify.send_operational(secrets["telegram_token"], secrets["telegram_chat"],
                                f"🔴 monitor stalled: no successful tick for {down}"):
                log.info("stall alert sent")
            else:
                # Delivery is part of the transition; an outage whose symptom is silence
                # must not be muted by a swallowed message.
                state.stall_alerted = False
                log.warning("stall notification delivery failed")
        elif event == "recovered":
            if notify.send_operational(secrets["telegram_token"], secrets["telegram_chat"],
                                "🟢 monitor recovered: ticks completing again"):
                log.info("stall recovery sent")
    except Exception:  # noqa: BLE001 - the watchdog may never kill the loop it guards
        log.debug("stall watchdog failed", exc_info=True)


def pick_lens_frame(cfg, first, second, score, blur_score=None):
    """The better of two frames of one event, one per lens, and its score.

    ``first`` is the ``rtsp_stream`` grab, ``second`` the ``lens_pick_stream`` grab; either
    may be None. Both are scored; a scorer failure keeps ``first`` (the frame the camera
    would have sent without the pick) and leaves the verdict to the normal passthrough.
    Among frames over ``scorer.threshold`` the larger subject wins by the same rule as
    ``sd_frame_pick: largest`` (:func:`recclip.select_largest`: blur guard, 1.25x gain),
    falling back to the higher score when a box is missing; with none over it the higher
    score wins, so the drop or defer that follows sees the best evidence there was. The
    frame not picked is removed. Returns ``(frame, score)``; the score is None when it was
    not measured.
    """
    frames = [f for f in (first, second) if f]
    if len(frames) < 2:
        return (frames[0] if frames else None), None
    scores = []
    for frame in frames:
        s = score(frame)
        if s is None:
            _safe_unlink(second)
            return first, None
        scores.append(s)
    above = [(f, s) for f, s in zip(frames, scores, strict=True) if s >= cfg.scorer.threshold]
    boxes = getattr(score, "boxes", None) or {}
    if len(above) == 2 and all(boxes.get(f) for f, _ in above):
        blur_score = blur_score or recclip.blur_score
        above.sort(key=lambda fs: fs[1], reverse=True)
        image = recclip.select_largest([(f, blur_score(f, box=boxes[f]), boxes[f])
                                        for f, _ in above])
        pick = "largest"
    else:
        pool = above or list(zip(frames, scores, strict=True))
        image = max(pool, key=lambda fs: fs[1])[0]
        pick = "score"
    chosen = next(s for f, s in zip(frames, scores, strict=True) if f == image)
    other, other_score = next((f, s) for f, s in zip(frames, scores, strict=True)
                              if f != image)
    album = (getattr(cfg, "lens_album", False) and len(above) == 2
             and lens_subjects_differ(chosen, other_score))
    if album:
        image = snapshot.with_companion(image, other, snapshot.frame_lens(other), other_score)
    else:
        _safe_unlink(other)
    log.info("lens pick %s: %s (%s%s) scores=%s", cfg.name,
             "second lens" if image == second else "first lens", pick,
             ", album" if album else "", "/".join(f"{s:.3f}" for s in scores))
    return image, chosen


def lens_subjects_differ(first, second):
    """Whether two lens frames of one event hold a different number of people. Pure.

    The scorer reports how many people it found at the camera's threshold
    (``SubjectScore.persons``); the lenses see through different fields of view, so
    comparing boxes across them means nothing, while a head count is lens-independent.
    Unequal counts mean one lens sees someone the other does not. A score without a count
    (an older scorer, a bare float) never differs: no evidence, no album.
    """
    a, b = getattr(first, "persons", None), getattr(second, "persons", None)
    return isinstance(a, int) and isinstance(b, int) and a != b


def _queue_sd_followup(state, cfg, cooldown, now, event, etype, live_sent, keep_sampling=False):
    """Queue a deferred SD/recording follow-up for ``event``; False when one is already pending."""
    name = cfg.name
    source = cfg.snapshot_source
    key = "motion" if etype == "motion" else "confirmed"
    first_span, full_span = sd_followup_spans(cfg, event, etype)
    try:
        start = float(event.get("start_time"))
    except (TypeError, ValueError):
        start = None
    for pending in state.pending_sd:
        if pending["camera"] != name:
            continue
        pending_key = "motion" if pending["etype"] == "motion" else "confirmed"
        if pending_key != key:
            continue
        if key == "motion":
            log.info("drop %s: SD follow-up already pending for %s", etype, name)
            return False
        try:
            pending_start = float(pending["event"].get("start_time"))
        except (TypeError, ValueError):
            pending_start = None
        if start is not None and pending_start is not None:
            if abs(start - pending_start) < cooldown:
                log.info("drop %s: duplicate SD follow-up already pending for %s", etype, name)
                return False
        elif pending["etype"] == etype:
            log.info("drop %s: SD follow-up already pending for %s", etype, name)
            return False
    # A local recording is cheap to read twice, so it gets an early first look
    # at the event's opening seconds. The SD card (a slow download behind
    # pytapo's freshness guard) does so only when the camera opts in
    # (sd_early_look): its look is shorter, from the aligned segment start.
    if source == "recording":
        early = recclip.early_span(first_span, cfg.recording_early_span)
    elif cfg.sd_early_look:
        early = sdclip.card_early_span(first_span, cfg.sd_early_span)
    else:
        early = None
    entry = {
        "camera": name,
        "etype": etype,
        "event": event,
        "span": early or first_span,
        "full_span": full_span,
        # Window and due time follow the camera's own event seconds (end_time),
        # bounded by the camera's hardware budget (sd_span_cap): a longer event
        # needs a wider window AND a later fetch, or the window end is still
        # inside pytapo's freshness guard and downloads empty.
        "due_at": (event.get("start_time") or now)
                  + (recclip.fresh_delay(early or first_span,
                                              cfg.recording_ready_margin)
                     if source == "recording"
                     else sdclip.fresh_delay(early or first_span,
                                             guard=cfg.sd_fresh_guard)),
        "live_sent": live_sent,
    }
    if key == "confirmed":
        # The live pass armed the cooldown for this defer just before queuing
        # it; a later arming is a delivery (see _sd_within_cooldown).
        entry["armed_at"] = state.last_alert.get((name, key))
        if keep_sampling:
            # sampler.keep_sampling_on_defer: the burst stays open; a person
            # photo of it may pass the cooldown and then marks this entry
            # (open_burst_entries, note_passage_delivered).
            entry["keep_sampling"] = True
    if early:
        entry["rest_span"] = first_span     # read the remainder if the look is empty
    state.pending_sd.append(entry)
    return True


def _live_on_alert(raw, armed, etype, event, score, threshold):
    """Record whether the live photo showed a person, then forward to the gate's arming."""
    armed["person_photo"] = photo_had_person(score, threshold)
    raw(etype, event, score=score, threshold=threshold)


def _open_burst(state, cfg, cooldown, event):
    # The camera's switch, not only the entry's stamp: queued entries persist, and
    # turning the switch off must end the exception at once.
    if not keeps_sampling(cfg):
        return False
    start = _start_of(event)
    return bool(open_burst_entries(state, cfg.name, start, start, cooldown))


def _observe_latency(app, state, name, operation, seconds):
    if not (app.reliability.enabled and app.reliability.latency_metrics):
        return
    bucket = state.latency.setdefault(name, {})
    reliability.observe_latency(bucket, operation, seconds)


def _timed_snapshot(observe_latency, raw, camera, event):
    started = _time.monotonic()
    try:
        return raw(camera, event)
    finally:
        observe_latency("snapshot", _time.monotonic() - started)


def _timed_score(observe_latency, raw, known, image):
    if image in known:
        return known.pop(image)
    started = _time.monotonic()
    try:
        return raw(image) if raw is not None else None
    finally:
        observe_latency("scorer", _time.monotonic() - started)


def _lens_pick_snapshot(observe_latency, first_fn, raw, cfg, pt, score, known, camera, event):
    first = first_fn(camera, event)
    if pt not in detection.event_channels(event):
        return first
    started = _time.monotonic()
    try:
        second = raw(camera, event)
    finally:
        observe_latency("snapshot", _time.monotonic() - started)
    image, s = pick_lens_frame(cfg, first, second, score)
    if image and s is not None:
        known[image] = s
    return image


def _corroborate_motion(state, cfg, now, event, s):
    g = sampler.ensure_group(state.groups, cfg.name, event, "motion", now, cfg.sampler)
    if cfg.scorer.person_bit_skips_hold and sampler.is_pir_backed(event):
        # Bit 5 is the camera's person class (alarm code 6): such events reach
        # the person threshold about as often as AI-person ones (43-80 % vs
        # 59-79 % on three cameras), and a replay of their journals found the
        # hold only delaying or losing them, never catching a false alarm.
        return "drop" if s < cfg.scorer.threshold else "send"
    return sampler.corroborate_motion(
        g, s, cfg.scorer.threshold, cfg.scorer.motion_send_threshold)


def _observe_event(state, cfg, cooldown, now, armed, event, etype, sent, delivered=False):
    name = cfg.name
    if delivered:
        # The live send armed the gate (live_on_alert) just before this call.
        start = _start_of(event)
        note_passage_delivered(state, name, start, start, cooldown=cooldown,
                               person_photo=armed.pop("person_photo", False))
        state.scene_coordinator.record_delivery(
            cfg.coordinator.group, name, etype, event, now,
            window=cfg.coordinator.scene_window,
        )
        scene_event = state.scene_coordinator.scene_event(
            cfg.coordinator.group, event.get("start_time"),
            window=cfg.coordinator.scene_window,
            camera_order=cfg.coordinator.camera_order,
        )
        if scene_event is not None and state.event_ledger is not None:
            state.event_ledger.record_scene_event(
                group=scene_event.group, event_at=scene_event.event_at,
                lead_camera=scene_event.lead_camera,
                follow_camera=scene_event.follow_camera,
                delta_seconds=scene_event.delta_seconds,
                direction=scene_event.direction,
            )
    if cfg.sampler.enabled:
        sampler.observe_event(state.groups, name, event, etype, sent, now,
                              cfg.sampler, delivered=delivered)


def _scene_allows(state, cfg, now, etype, event):
    return state.scene_coordinator.allows(
        cfg.coordinator.group, cfg.name, etype, event, now,
        window=cfg.coordinator.scene_window,
    )


def _hold_archive(state, name, now, image, etype, s, event=None):
    path = sentlog.archive_review_if_configured(
        image, sentlog.review_meta(name, "hold", etype, s, event))
    g = state.groups.get(name)
    if g is not None:
        # Remembered so the sampler's expiry can tell "no second frame ever came"
        # from "a pan_limit recall yanked the subject out of view mid-wait", and
        # still has a frame to send when the hold expiry policy says so.
        sampler.remember_held_frame(g, path, s, now,
                                    lens=snapshot.frame_lens(image))
    return path


def _burst_sent(state, cfg, now):
    # Only a real delivery suppresses a follow-up: "sent" also means "queued for
    # SD" or "Telegram refused it", and dropping a confirmed person on either
    # would lose it for good.
    g = state.groups.get(cfg.name)
    return bool(g and g.get("delivered")
                and (now - g["last_event_at"]) <= cfg.sampler.group_gap)


def _poll_observed(state, name, now, ok, error=None):
    state.events_reachable[name] = bool(ok)
    if ok:
        # An alerted episode keeps its start until the watchdog has sent the
        # "restored" notice, which reports the episode's length from it.
        if not state.event_alerted.get(name):
            state.event_fail_since.pop(name, None)
        state.event_error.pop(name, None)
    else:
        state.event_fail_since.setdefault(name, now)
        if error is not None:
            detail = type(error).__name__
            text = str(error).replace("\n", " ").strip()
            state.event_error[name] = f"{detail}: {text[:160]}" if text else detail


def _send_live_alert(state, cfg, secrets, now, observe_latency, image, caption, score,
                     incident=None, send_path="live", etype=None):
    # The live pass takes the same crop+archive route as the sampler and the SD
    # follow-up: a zoom to Telegram, the whole scene to the sent log.
    started = _time.monotonic()
    try:
        if (state.scene_coordinator is not None and getattr(cfg, "coordinator", None)
                and cfg.coordinator.group):
            state.scene_coordinator.record_candidate(
                cfg.coordinator.group, cfg.name, image, score, captured_at=now,
                window=cfg.coordinator.scene_window,
            )
        return send_alert_photo(cfg, secrets, image, caption, score=score,
                                incident=incident, send_path=send_path,
                                etype=etype)
    finally:
        observe_latency("telegram", _time.monotonic() - started)


def run_monitor_pass(app: AppConfig, cam_clients, state: MonitorState, *, now, secrets,
                     snapshot_for=None, time_str=None, night=True, lens_snapshot_for=None):
    """Poll the detection pipeline once per camera that uses ``getevents``.

    ``cam_clients`` maps camera name -> connected client (anything exposing ``getEvents()``);
    cameras without a client are skipped. Advances ``state.last_seen[name]`` per camera and
    returns the updated mapping. Collaborators (snapshot / time_str) are injectable.

    A per-camera cooldown (``app.alerts.cooldown``) rate-limits detection alerts so a
    burst of detections within the window produces at most one notification.

    A dual-lens camera (event profile with a pan/tilt lens) reports every event to
    :func:`note_lens_event`, and with ``lens_pick_stream`` set an event on the pan/tilt
    lens grabs that stream as well and keeps the better frame (:func:`pick_lens_frame`).
    ``lens_snapshot_for(cfg)`` builds that second grab; injectable like ``snapshot_for``.
    """
    snapshot_for = snapshot_for or _default_snapshot
    lens_snapshot_for = lens_snapshot_for or _lens_snapshot
    time_str = time_str or _default_time_str
    cooldown = app.alerts.cooldown
    for cfg in app.cameras:
        lastalarm = ("lastalarm" in cfg.detection.sources
                     and "getevents" not in cfg.detection.sources)
        pushed = reolink.is_reolink(cfg)     # the client queues the camera's pushes
        if "getevents" not in cfg.detection.sources and not (lastalarm or pushed):
            continue
        cam = cam_clients.get(cfg.name)
        if cam is None:
            continue
        last_seen = state.last_seen.get(cfg.name, 0)
        if lastalarm:
            # Card-less camera: getLastAlarmInfo stands in for getEvents (one wrapper and
            # one SeenAlarms per camera, so pacing and dedupe survive across passes).
            wrapper = state.lastalarm_clients.get(cfg.name)
            if wrapper is None:
                wrapper = alarminfo.LastAlarmClient(cam, alarminfo.SeenAlarms(),
                                                    name=cfg.name)
                state.lastalarm_clients[cfg.name] = wrapper
            wrapper.cam = cam
            wrapper.last_seen = last_seen
            cam = wrapper
        name = cfg.name

        can_alert, gate_on_alert = alert_gate(state, name, cooldown, now,
            separate_vehicle_cooldown=cfg.separate_vehicle_cooldown)
        # What the live pass's last arming said about its photo: the delivery's observe
        # call right after it reads whether that photo showed a person.
        live_armed: dict = {}

        def on_alert(etype, event=None, *, score=None, threshold=None,
                     _raw=gate_on_alert, _armed=live_armed):
            _live_on_alert(_raw, _armed, etype, event, score, threshold)

        def open_burst(event, _cfg=cfg):
            return _open_burst(state, _cfg, cooldown, event)

        def defer(event, etype, live_sent, keep_sampling=False, _cfg=cfg):
            return _queue_sd_followup(state, _cfg, cooldown, now, event, etype, live_sent,
                                      keep_sampling)

        # A lastalarm camera has no SD card: live frame only, never an SD follow-up.
        defer_fn = defer if (cfg.sd_snapshot and not (lastalarm or pushed)) else None
        raw_snapshot = snapshot_for(cfg)
        raw_score = score_for(cfg)

        def observe_latency(operation, seconds, _name=name):
            _observe_latency(app, state, _name, operation, seconds)

        def timed_snapshot(camera, event, _raw=raw_snapshot):
            return _timed_snapshot(observe_latency, _raw, camera, event)

        # Scores the lens pick already measured, by frame path: the pick scored the frame
        # it kept, so the live pass takes that answer instead of asking again.
        lens_scores: dict = {}

        def timed_score(image, _raw=raw_score, _known=lens_scores):
            return _timed_score(observe_latency, _raw, _known, image)

        score = timed_score if raw_score is not None else None
        profile = detection.event_profile(getattr(cfg, "event_profile", None))
        live_snapshot: Callable[..., Any] = timed_snapshot
        if (getattr(cfg, "lens_pick_stream", None) and raw_score is not None
                and profile.pt_channel is not None):
            raw_second = lens_snapshot_for(cfg)

            def lens_pick_snapshot(camera, event, _first=timed_snapshot, _raw=raw_second,
                                   _cfg=cfg, _pt=profile.pt_channel, _score=raw_score,
                                   _known=lens_scores):
                return _lens_pick_snapshot(observe_latency, _first, _raw, _cfg, _pt, _score,
                                           _known, camera, event)

            live_snapshot = lens_pick_snapshot
        seen_kw = {}
        if profile.pt_channel is not None:
            def event_seen(event, _cfg=cfg):
                note_lens_event(state, _cfg, event)
            seen_kw["event_seen"] = event_seen

        corroborate = None
        if cfg.sampler.enabled and cfg.scorer.motion_send_threshold is not None:
            def corroborate(event, s, _cfg=cfg):
                return _corroborate_motion(state, _cfg, now, event, s)

        def observe(event, etype, sent, delivered=False, _cfg=cfg, _armed=live_armed):
            _observe_event(state, _cfg, cooldown, now, _armed, event, etype, sent, delivered)

        def scene_alert(etype, event, _cfg=cfg):
            return _scene_allows(state, _cfg, now, etype, event)

        def hold_archive(image, etype, s, event=None, _name=name):
            return _hold_archive(state, _name, now, image, etype, s, event)

        def burst_sent(_cfg=cfg):
            return _burst_sent(state, _cfg, now)

        # The private capture is keyword-only on purpose: monitor._health_observe calls
        # its observer as observe(ok, error) and falls back to observe(ok) on TypeError,
        # so a capture sitting in the second positional slot silently swallows `error`
        # and files every observation under it instead of under the camera.
        def poll_observe(ok, error=None, *, _name=name):
            _poll_observed(state, _name, now, ok, error)

        def media_observe(ok, error=None, *, _name=name):
            state.rtsp_reachable[_name] = bool(ok)

        def send_alert(image, caption, score, incident=None, send_path="live", etype=None,
                       _cfg=cfg):
            return _send_live_alert(state, _cfg, secrets, now, observe_latency, image, caption, score,
                             incident, send_path, etype)

        # night_only camera during the day: mute (drain the watermark, alert nothing).
        watermark = monitor.run_monitor(
            cam, cfg, last_seen,
            now=now,
            groq_key=secrets["groq_key"],
            vision=secrets.get("vision"),
            telegram_token=secrets["telegram_token"],
            telegram_chat=secrets["telegram_chat"],
            snapshot=live_snapshot,
            time_str=time_str,
            can_alert=can_alert,
            on_alert=on_alert,
            face_names=secrets.get("face_names"),
            ignore_known=bool((app.faces or {}).get("ignore_known", False)),
            defer=defer_fn,
            score=score,
            corroborate=corroborate,
            observe=observe,
            burst_sent=burst_sent,
            open_burst=open_burst,
            latency_observe=observe_latency,
            send_alert=send_alert,
            poll_observe=poll_observe,
            media_observe=media_observe,
            scene_alert=scene_alert,
            hold_archive=hold_archive,
            mute=camera_muted(cfg, night, now),
            hold_unscored=holds_unscored(cfg, night),
            trigger_whitelamp=camera.trigger_whitelamp,
            lamp_veto=_lamp_veto(app, cfg, now),
            **seen_kw,
        )
        state.last_seen[cfg.name] = watermark
    return state.last_seen


_LAMP_WET: dict = {}


def _lamp_veto(app, cfg, now):
    """A callable giving the reason the lamp must stay dark, or None. None without a veto.

    Read-only: the control pass keeps the per-camera hold fresh, so an event never waits for
    the weather service.
    """
    lt = cfg.light_trigger
    wet = lt.enabled and lt.weather == "veto"
    dark_only = lt.enabled and lt.daylight == "veto"
    if not (wet or dark_only):
        return None

    def veto():
        if dark_only and not scheduling.is_night(datetime.fromtimestamp(now, timezone.utc),
                                                 location=app.location):
            return "daylight"
        hold = _LAMP_WET.get(cfg.name) if wet else None
        if hold is not None and hold.held(now, cfg.weather.clear_delay):
            return "rain, snow or fog"
        return None
    return veto


def inert_preset_warning(app: AppConfig):
    """The warning for a static camera that configures a ``night_preset``, or None. Pure.

    A static camera never tracks, so ``plan_camera`` parks it at ``day_preset`` around the
    clock and its ``night_preset`` is never recalled. The config still reads as if a second
    view were being held at night while nothing holds it.
    """
    names = [cfg.name for cfg in app.cameras
             if cfg.role == "static" and cfg.tracking.night_preset]
    if not names:
        return None
    return (f"night_preset not recalled for static camera(s) {', '.join(names)}: "
            "role=static never tracks, so the camera stays parked at day_preset")


def control_due(last_control, now, interval):
    """True if the camera-control pass is due. Pure.

    ``last_control`` is the time the control pass last ran, or None if it never has
    (first tick is always due). Once run, it's due again after ``interval`` seconds.
    """
    return last_control is None or (now - last_control) >= interval


def cameras_under_linkage(app: AppConfig, state: "MonitorState", now):
    """Names whose pan/tilt lens the firmware's lens linkage is moving right now. Pure-ish.

    Only cameras whose event profile has a pan/tilt lens can appear; every other camera
    keeps the motor arbitration it always had.
    """
    names = set()
    for cfg in app.cameras:
        profile = detection.event_profile(getattr(cfg, "event_profile", None))
        if linkage_due(state.lens_linkage_at.get(cfg.name), now, profile.linkage_hold):
            names.add(cfg.name)
    return names


def inert_dwell_warning(app: AppConfig):
    """The warning for a ``track_hold`` that no ``back_time`` backs up, or None. Pure.

    The two halves are one dwell and the shorter one decides. Holding our own recall for
    three minutes while the camera's firmware still swings home after its own back_time
    reads like a configured dwell and delivers nothing — the one failure here that leaves
    no trace in the log at all.
    """
    names = [cfg.name for cfg in app.cameras
             if cfg.tracking.track_hold and cfg.tracking.back_time is None]
    if not names:
        return None
    return (f"track_hold set without back_time for camera(s) {', '.join(names)}: the "
            "firmware returns the lens on its own timer (30 s out of the box), so the "
            "hold buys no extra footage")


def sync_app_silence(app, state):
    """Rebuild :data:`_app_silenced` from this control pass's reads; log each change."""
    now_off = {cfg.name for cfg in app.cameras
               if cfg.follow_app_notifications
               and (state.app_push_seen or {}).get(cfg.name) is False}
    for name in sorted(now_off - _app_silenced):
        log.info("Tapo app notifications off for %s: alerts recorded, not sent", name)
    for name in sorted(_app_silenced - now_off):
        log.info("Tapo app notifications on again for %s (or unread): alerts sent", name)
    _app_silenced.clear()
    _app_silenced.update(now_off)
    return now_off


def _in_panlimit_window(state, name, when):
    """True when a frame recorded at ``when`` was taken while the aim was out of bounds."""
    return any(start <= when <= end
               for start, end in state.pan_limit_out_of_bounds.get(name, ()))


def _recorder_rank(status):
    """Order for the fleet recorder aggregate: a checked ``degraded`` beats a checked ``ok``,
    and both beat ``unknown`` (not checked). Any other status counts as degraded."""
    return {"ok": 2, "unknown": 0}.get(status, 3)


# A firmware change stays in the digest for one day after the probe that saw it.
def fleet_health_snapshot(app: AppConfig, state: MonitorState, *, now,
                          fetch_metrics=None, env=None):
    """Assemble the fleet snapshot the daily digest renders. Never raises.

    Everything here is already known to the daemon except the shared scorer, which is
    asked once a day: when it dies, alerts stop at every site at once, and today the only
    symptom is suspicious quiet. A subsystem that cannot be established stays ``None`` so
    the digest can omit it rather than vouch for it.

    The snapshot also carries the running package fingerprint (the value ``tapo-monitor
    version`` prints) and the expectation from ``TAPO_EXPECTED_FINGERPRINT``, so the
    digest can say which code the host runs and flag drift from the intended release.
    """
    cameras = {}
    for cfg in app.cameras:
        entry = {
            "reachable": state.network_reachable.get(cfg.name),
            "events": state.events_reachable.get(cfg.name),
        }
        if sleeps(cfg) and "hubpoll" not in cfg.detection.sources:
            entry["sleeps"] = True      # never logged in to: no control view to vouch for
            entry["control_health"] = None
        elif "hubpoll" not in cfg.detection.sources or "getevents" in cfg.detection.sources:
            entry["control_health"] = None
            observed = state.twin_fleet.get(cfg.name, {})
            if not isinstance(observed, Mapping):
                observed = {}
            captured = observed.get("captured_at")
            if (isinstance(captured, (int, float)) and math.isfinite(captured) and captured <= now
                    and (state.repair_last_failure_at is None
                         or captured >= state.repair_last_failure_at)):
                observed_health = observed.get("health")
                control_view: dict = {
                    "status": (observed_health.get("status", "unknown")
                               if isinstance(observed_health, Mapping) else "unknown"),
                    "drift": len(twin.actionable_results(observed)),
                    "age_s": max(0.0, now - captured),
                    "max_age_s": max(2 * app.observability.probe_interval,
                                     app.alerts.outage_threshold),
                }
                causes = (observed_health.get("causes")
                          if isinstance(observed_health, Mapping) else None)
                if causes:
                    control_view["causes"] = list(causes)
                inhibition = observed.get("tracking_inhibition")
                if isinstance(inhibition, Mapping) and inhibition.get("active") is True:
                    control_view["tracking_inhibition"] = dict(inhibition)
                entry["control_health"] = control_view
        firmware = _digest_firmware(state.twin_fleet.get(cfg.name), now)
        if firmware is not None:
            entry["firmware"] = firmware
        if hasattr(state, "scene_coordinator") and state.scene_coordinator is not None:
            clock_offset = state.scene_coordinator.clock_offset(cfg.name)
            if clock_offset is not None:
                entry["clock_offset"] = clock_offset
                entry["clock_skew"] = abs(clock_offset) > 5.0
        if "hubpoll" in cfg.detection.sources and "getevents" not in cfg.detection.sources:
            # No ping probe fits a battery camera, and a second hub session is out of the
            # question (the hub kills the held one). The held session's last answer is the
            # probe: older than the outage threshold counts as unreachable.
            last_ok = state.hub_last_ok.get(cfg.name)
            entry["hub"] = True
            entry["reachable"] = (None if last_ok is None
                                  else now - last_ok <= app.alerts.outage_threshold)
            if last_ok is not None:
                entry["hub_age"] = max(0.0, now - last_ok)
            last_clip = state.hub_last_clip.get(cfg.name)
            entry["last_event_age"] = (None if last_clip is None
                                       else max(0.0, now - last_clip))
        cameras[cfg.name] = entry

    stalled = None if state.tick_fail_since is None else max(0.0,
                                                            now - state.tick_fail_since)
    tick = {"ok": state.tick_fail_since is None, "stalled_for": stalled}

    # object, not float: the failure branch reports an exception name, and inference
    # from the success branch alone would make that a type error.
    scorer_health: dict[str, object] | None = None
    urls = [c.scorer.url for c in app.cameras if c.scorer.url]
    if urls:
        # One /metrics per distinct endpoint: the sites share a scorer, so asking per
        # camera would poll the same process twice for the same answer.
        url = sorted({scorer.active_url(c.scorer) for c in app.cameras if c.scorer.url})[0]
        metrics_url = url[: -len("/score")] + "/metrics" if url.endswith("/score") else url
        if fetch_metrics is None:
            token_env = next((c.scorer.token_env for c in app.cameras
                              if c.scorer.url and c.scorer.token_env), None)
            token = scorer.resolve_token(token_env)
            fetch_metrics = lambda u: _fetch_scorer_metrics(u, token=token)  # noqa: E731
        try:
            metrics = fetch_metrics(metrics_url) or {}
            scorer_health = {
                "ok": True,
                "requests": int(metrics.get("requests", 0) or 0),
                "failed": int(metrics.get("failed", 0) or 0),
                "p95": float(metrics.get("request_seconds_p95", 0.0) or 0.0),
            }
        except Exception as exc:  # noqa: BLE001 - telemetry must never break the loop
            scorer_health = {"ok": False, "error": type(exc).__name__}

    recorder = None
    for entry in state.recorder_health.values():
        if not isinstance(entry, dict):
            continue
        age = entry.get("latest_age_s")
        candidate = {"status": entry.get("status", "unknown"),
                     "age_s": None if age is None else float(age)}
        # Worst camera wins: one silent recorder is the whole story, not an average.
        # Severity is degraded > unknown > ok, except that "unknown" (no recording root,
        # no directory for that camera) is the absence of a check, so it never overrides a
        # camera that was actually checked; it survives only when nothing was.
        if recorder is None or _recorder_rank(candidate["status"]) > _recorder_rank(
                recorder["status"]):
            recorder = candidate

    try:
        fingerprint = cli.package_fingerprint()
    except OSError:
        fingerprint = None
    package = None if fingerprint is None else {
        "running": fingerprint,
        "expected": reviewdigest.expected_fingerprint_from_env(env),
    }

    return {"cameras": cameras, "tick": tick, "scorer": scorer_health,
            "recorder": recorder, "repairs": dict(state.repair_failures),
            "package": package,
            "motion_refusals": {name: dict(counts)
                                for name, counts in state.motion_refusals.items()},
            "runtime_restored": dict(state.runtime_restored)}


def _review_digest_pass(*, now, secrets, app=None, state=None):
    """Send the daily review-log digest when configured and due (opt-in via env).

    Carries the fleet snapshot too: this is the only message the daemon sends that is not
    a transition, so it is the only place a working fleet can say so out loud.
    """
    token = secrets.get("telegram_token")
    chat = secrets.get("telegram_chat")
    if not token or not chat:
        return
    health = None
    if app is not None and state is not None:
        try:
            health = fleet_health_snapshot(app, state, now=now)
        except Exception:  # noqa: BLE001 - a broken probe must not cost us the digest
            log.warning("fleet health snapshot failed", exc_info=True)
    reviewdigest.run_if_due(
        now=now,
        health=health,
        ledger_path=(getattr(state.event_ledger, "path", None)
                     if state is not None else None),
        send_text=lambda text: notify.send_text(token, chat, text),
        # Digest photos are re-sent evidence, not alerts: keep them out of the sent log.
        send_photo=lambda path, caption: notify.send_photo(
            token, chat, path, caption, archive=False),
    )


LOG_DISK_CHECK_EVERY = 600      # seconds between free-space checks of the log filesystem
LOG_DISK_REARM = 1.1            # recovered once free space is 10 % above the floor


def _log_disk_pass(state, *, now, secrets, env=None):
    """Warn once when the filesystem holding the frame logs falls below its floor.

    ``TAPO_LOG_DISK_MIN_FREE_MB`` (default 1024, 0 off). One warning per low spell, one
    recovery note once free space is back above the floor with a margin, so a disk
    hovering at the line cannot page on every check. An undelivered message leaves the
    state unchanged and is retried on the next check. Never raises.
    """
    if now < state.log_disk_next_check:
        return
    state.log_disk_next_check = now + LOG_DISK_CHECK_EVERY
    try:
        floor = sentlog.log_disk_min_free_mb_from_env(env)
        dirs = sentlog.log_dirs_from_env(env)
        free = sentlog.free_mb([path for _, path in dirs]) if floor and dirs else None
        if free is None:
            return
        token, chat = secrets.get("telegram_token"), secrets.get("telegram_chat")
        if not state.log_disk_warned and free < floor:
            names = "/".join(name for name, _ in dirs)
            if notify.send_operational(token, chat, f"💾 log disk low: {free:.0f} MB free, below "
                                             f"the {floor} MB floor ({names} logs)"):
                state.log_disk_warned = True
                log.warning("log disk warning sent: %.0f MB free, floor %d MB", free, floor)
        elif state.log_disk_warned and free >= floor * LOG_DISK_REARM:
            if notify.send_operational(token, chat, f"✅ log disk recovered: {free:.0f} MB free"):
                state.log_disk_warned = False
                log.info("log disk recovery sent: %.0f MB free", free)
    except Exception:  # noqa: BLE001 - telemetry must never break the daemon loop
        log.warning("log disk check failed", exc_info=True)


@dataclass(frozen=True)
class LoopHooks:
    """The passes :func:`loop_step` runs, each overridable for tests.

    A ``None`` field means the production pass; ``is_night`` and ``connect_factory`` are
    the two non-pass collaborators (night gate, per-tick camera connector).
    """
    run_control: Callable | None = None
    watchdog: Callable | None = None
    monitor: Callable | None = None
    drain: Callable | None = None
    sample: Callable | None = None
    connect_factory: Callable | None = None
    is_night: Callable | None = None
    guard: Callable | None = None
    inspect: Callable | None = None
    digest: Callable | None = None
    hubpoll: Callable | None = None
    privacy_notice: Callable | None = None
    detection_notice: Callable | None = None
    late: Callable | None = None
    batterywake: Callable | None = None


@dataclass(frozen=True)
class LoopWorkers:
    """Background workers that live as long as the daemon (all optional)."""
    sd_worker: Any = None
    hub_worker: Any = None
    battery_runner: Any = None


def loop_step(app: AppConfig, cam_clients, state: MonitorState, *, now, secrets,
              last_control, control_interval,
              hooks: LoopHooks | None = None, workers: LoopWorkers | None = None):
    """One loop iteration with control decoupled from event polling.

    The slow, rarely-changing work (camera tracking/sensitivity/preset + the per-tick
    reconnect) runs only when :func:`control_due`; the fast detection poll + SD-queue
    drain run every tick on the *already-connected* clients. This shrinks the gap between
    a person's passage and the live snapshot from one control interval (~60s, which almost
    always snapped an empty scene) to one poll interval (~seconds), without re-logging in
    each poll — repeated logins are what risk the C560WS lockout.

    Healthy stop-mode clients remain available across control passes so the guard
    always has its existing native OFF session. Other clients are rebuilt as before;
    all are reused on the fast polls between control passes. Collaborators are injectable for testing through ``hooks`` (:class:`LoopHooks`). Returns the
    (possibly advanced) ``last_control``.

    ``workers.sd_worker`` (:class:`sdworker.SdWorker`) reads SD/recording follow-ups in the
    background, so a slow camera-card download no longer holds up the other passes; it
    lives as long as the daemon. Without one the drain reads inline, as it always did.
    ``workers.hub_worker`` does the same for the hub clips of cameras with ``hub_clip_worker``.
    """
    hooks = hooks or LoopHooks()
    workers = workers or LoopWorkers()
    sd_worker, hub_worker, battery_runner = (
        workers.sd_worker, workers.hub_worker, workers.battery_runner)
    run_control = hooks.run_control
    watchdog = hooks.watchdog
    monitor = hooks.monitor
    drain = hooks.drain
    sample = hooks.sample
    connect_factory = hooks.connect_factory
    is_night = hooks.is_night
    guard = hooks.guard
    inspect = hooks.inspect
    digest = hooks.digest
    hubpoll = hooks.hubpoll
    privacy_notice = hooks.privacy_notice
    detection_notice = hooks.detection_notice
    late = hooks.late
    batterywake = hooks.batterywake
    run_control = run_control or run_once
    watchdog = watchdog or _watchdog_pass
    monitor = monitor or run_monitor_pass
    hubpoll = hubpoll or run_hubpoll_pass
    batterywake = batterywake or run_batterywake_pass
    drain = drain or process_pending_sd
    late = late or outbox_pass
    sample = sample or process_sampler
    guard = guard or _pan_guard_pass
    inspect = inspect or process_digital_twin
    privacy_notice = privacy_notice or privacy_notice_pass
    detection_notice = detection_notice or detection_notice_pass
    digest = digest or _review_digest_pass
    connect_factory = connect_factory or _connect_camera
    is_night = is_night or scheduling.is_night
    night = is_night()                    # one source of truth for this tick's night gate
    if control_due(last_control, now, control_interval):
        # A healthy stop-mode session is also the guard's emergency OFF path.
        # Retiring it every minute created a blind window and needless camera logins.
        # A Reolink client is its push subscription: closing it would drop events.
        retained = {c.name for c in app.cameras
                    if (stopcontrol.enabled(c) or reolink.is_reolink(c))
                    and state.events_reachable.get(c.name) is not False}
        for name, client in list(cam_clients.items()):
            if name not in retained:
                camera.close_client(client)
                cam_clients.pop(name, None)
        # Only a dual-lens camera whose firmware is moving its pan/tilt lens adds this;
        # everything else sees the control call it always did.
        linked = cameras_under_linkage(app, state, now)
        extra = {"linkage": linked} if linked else {}
        # Passed only when a camera opts in, so every other control call is unchanged.
        if any(c.detection_notice for c in app.cameras):
            extra["detection_seen"] = state.detection_seen
        if any(c.follow_app_notifications or c.app_notifications_notice for c in app.cameras):
            extra["app_push_seen"] = state.app_push_seen
        previous_repairs = dict(state.repair_failures)
        plans = run_control(app, now=now, connect=connect_factory(cam_clients, state, now),
                            repair_failures=state.repair_failures,
                            privacy=twin.cameras_in_privacy(state.twin_fleet),
                            privacy_seen=state.privacy_seen,
                            hold=cameras_holding_recall(app, state, now),
                            motion_refusals=state.motion_refusals, **extra)
        if any(count > previous_repairs.get(name, 0)
               for name, count in state.repair_failures.items()):
            state.repair_last_failure_at = now
        if isinstance(plans, Mapping):
            state.desired_plans.update(plans)
        watchdog(app, cam_clients, state, now=now, secrets=secrets, night=night)
        facegallery.refresh(app, cam_clients, state, now=now, secrets=secrets)
        inspect(app, cam_clients, state, now=now, secrets=secrets)
        privacy_notice(app, state, secrets=secrets)
        detection_notice(app, state, secrets=secrets, now=now)
        sync_app_silence(app, state)
        app_notifications_notice_pass(app, state, secrets=secrets)
        # Privacy and detection switches as this pass read them (no-op without mqtt:).
        mqtt.observe(app, state)
        last_control = now
    # Everything that scores sees this tick's thresholds (scorer.night_threshold at night).
    scoring = thresholds_for_tick(app, night)
    previous_watermark = dict(state.last_seen)
    monitor(scoring, cam_clients, state, now=now, secrets=secrets, night=night)
    if state.health_path and state.last_seen != previous_watermark:
        health.save_state(state.health_path, state, logger=log)
    hub_kw = {"hub_worker": hub_worker} if hub_worker is not None else {}
    hubpoll(scoring, cam_clients, state, now=now, secrets=secrets, night=night, **hub_kw)
    if battery_runner is not None:
        batterywake(scoring, state, battery_runner, now=now, secrets=secrets, night=night)
    sample(scoring, cam_clients, state, now=now, secrets=secrets, night=night)
    drain_kw = {"worker": sd_worker} if sd_worker is not None else {}
    drain(scoring, cam_clients, state, now=now, secrets=secrets, night=night, **drain_kw)
    if sd_worker is not None:
        # After the follow-ups: a clip only takes a camera's card thread they left idle.
        _clips.drain(app, sd_worker, now=now, secrets=secrets)
    # After the in-memory retries, so they win whatever they can still deliver themselves.
    late(app, state, now=now, secrets=secrets)
    guard(app, cam_clients, state, now=now, secrets=secrets, night=night)
    digest(now=now, secrets=secrets, app=app, state=state)
    if state.retention_maintenance is not None:
        state.retention_maintenance.tick(now)
    _log_disk_pass(state, now=now, secrets=secrets)
    runtime_state.save_if_changed(state, now, logger=log)
    mqtt.observe(app, state)          # reachability/health as of this tick; cache-only
    return last_control


def main(argv=None):  # pragma: no cover - thin entry point
    import sys

    from .config import load_config

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    # Before anything reaches the network: a site whose resolver filters the alert endpoint
    # would otherwise fail every delivery at DNS (see tapo_monitor.dnsfix).
    dnsfix.install_from_env()
    path = (argv or sys.argv[1:] or ["cameras.yaml"])[0]
    app = load_config(path)
    poll_interval = app.loop.event_interval
    control_interval = app.loop.control_interval
    state = MonitorState()
    state.hub_cursor_path = hub_cursor_default_path()
    state.hub_cursor = load_hub_cursor(state.hub_cursor_path, _time.time(), logger=log)
    state.hub_inactive_path = hub_inactivity_default_path()
    state.hub_inactive_alerted = load_hub_cursor(
        state.hub_inactive_path, _time.time(), logger=log, max_age=math.inf)
    state.health_path = health.default_state_path()
    restored = health.load_state(state.health_path, state, logger=log)
    apply_active_hosts(app.cameras, state)
    apply_active_scorers(app.cameras, state)
    watch_scorer_switches(state)
    state.runtime_path = runtime_state.default_path()
    carried = runtime_state.load(state.runtime_path, state, _time.time(), logger=log)
    state.runtime_restored = dict(carried)
    if any(carried.values()):
        log.info("runtime state restored: %d hub retr%s, %d SD follow-up(s), "
                 "%d hub clip(s), %d cooldown(s)",
                 carried["pending_hub"], "y" if carried["pending_hub"] == 1 else "ies",
                 carried["pending_sd"], carried["pending_hub_clips"], carried["cooldowns"])
    state.twin_path = twin.default_state_path()
    state.twin_fleet = twin.load_state(state.twin_path, logger=log)
    state.twin_alerted = {
        name: set(entry.get("alerted_keys", []))
        for name, entry in state.twin_fleet.items()
    }
    if app.observability.ledger:
        try:
            state.event_ledger = ledger.EventLedger()
            state.ledger_handler = ledger.AuditLedgerHandler(state.event_ledger)
            monitor.log.addHandler(state.ledger_handler)
            log.info("event ledger initialized: %s", state.event_ledger.path)
        except Exception as exc:  # noqa: BLE001 - observability must not block startup
            log.warning("event ledger initialization failed: %s", type(exc).__name__)
    state.retention_maintenance = sentlog.RetentionMaintenance(
        event_ledger=state.event_ledger,
        ledger_retention_days=app.observability.ledger_retention_days,
    )
    # Opt-in JSON status endpoint (observability.status_port). start() contains its own
    # failures and the thread is a daemon, so the monitor loop owes it nothing.
    statusd.start(app, state, started_at=_time.time())
    # Opt-in MQTT bridge (mqtt: block). Its own thread and bounded queue: a slow or absent
    # broker never reaches this loop, and a missing paho-mqtt is an error line, not a stop.
    mqtt.start(app)
    # Opt-in outbox (outbox: block): alerts Telegram did not take survive for a late send.
    configure_outbox(app)
    secrets = resolve_secrets(app)
    watch_scorer_health(app, secrets)
    log.info("loaded %d camera(s); poll events every %ds, control every %ds; face_names=%d known",
             len(app.cameras), poll_interval, control_interval, len(secrets.get("face_names") or {}))
    log.info("health state %s: %s", "restored" if restored else "initialized", state.health_path)
    decoder_warning = hubpoll_decoder_warning(app, snapshot.decoder_available())
    if decoder_warning:
        log.warning("%s", decoder_warning)
    preset_warning = inert_preset_warning(app)
    if preset_warning:
        log.warning("%s", preset_warning)
    dwell_warning = inert_dwell_warning(app)
    if dwell_warning:
        log.warning("%s", dwell_warning)
    expiry_warning = hold_expiry_archive_warning(app)
    if expiry_warning:
        log.warning("%s", expiry_warning)
    sdworker.clean_orphan_job_dirs(logger=log)
    sd_worker = sdworker.SdWorker()
    hub_worker = (sdworker.SdWorker()
                  if any(c.hub_clip_worker for c in app.cameras) else None)
    battery_runner = None
    if any("batterywake" in c.detection.sources for c in app.cameras):
        battery_runner = batteryrunner.BatteryRunner(app, cursors=state.battery_cursor)
        battery_runner.start()
    cam_clients = {}
    last_control = None

    # SIGTERM (what a restart sends) would skip the cleanup in shutdown(), so it is turned
    # into a normal exit — at the tick boundary, see GracefulStop.
    stop = GracefulStop()
    signal.signal(signal.SIGTERM, stop.handle)
    signal.signal(signal.SIGINT, stop.handle)
    try:
        while not stop.requested:
            with stop.tick():
                last_control = tick(app, cam_clients, state, now=_time.time(),
                                    secrets=secrets, last_control=last_control,
                                    control_interval=control_interval,
                                    sd_worker=sd_worker, hub_worker=hub_worker,
                                    battery_runner=battery_runner)
            if stop.requested:
                break
            _time.sleep(poll_interval)
    finally:
        shutdown(state, now=_time.time(), sd_worker=sd_worker, hub_worker=hub_worker,
                 battery_runner=battery_runner)


class GracefulStop:
    """Turn a stop signal into an exit at the tick boundary, not mid camera call.

    Raising from the signal handler used to unwind whatever was running — half a preset
    recall, a Telegram send whose delivery then went unrecorded. A signal that arrives
    inside a tick now only sets ``requested`` and the loop exits after the tick; one
    between ticks (the loop is asleep) exits at once. A second signal during the same
    tick exits at once too, so a hung tick can still be stopped by hand.
    """

    def __init__(self):
        self.requested = False
        self._in_tick = False

    def handle(self, signum, _frame):
        if self._in_tick and not self.requested:
            self.requested = True
            log.info("signal %s received; stopping after the current tick", signum)
            return
        log.info("signal %s received; releasing sessions and exiting", signum)
        raise SystemExit(0)

    @contextmanager
    def tick(self):
        self._in_tick = True
        try:
            yield
        finally:
            self._in_tick = False


# Bounded so the whole stop fits comfortably inside systemd's default 90 s stop timeout.
SHUTDOWN_LEDGER_TIMEOUT = 5.0


def shutdown(state: MonitorState, *, now, sd_worker=None, hub_worker=None,
             battery_runner=None):
    """Leave nothing behind a stop that the next start would pay for. Never raises.

    A hub tolerates one session, and a dangling one makes the next start be accepted and
    immediately dropped. Queued alerts and cooldowns are written once more, in case the
    last tick changed them after its save. The audit ledger gets a bounded wait so the
    decisions just before a restart reach SQLite rather than dying in the queue.

    A follow-up still being read is not waited for (a camera-card download can take
    longer than the whole stop timeout): its entry is on the saved queue and is read again
    after the start, and the next start clears the job's temp dir.
    """
    for controller in state.stop_controls.values():
        try:
            controller.close()
        except Exception:  # noqa: BLE001 - continue shutdown; never expose camera replies
            log.warning("rotation stop shutdown failed")
    if sd_worker is not None:
        if sd_worker.in_flight():
            log.info("stopping with %d SD follow-up(s) being read; queued for the restart",
                     sd_worker.in_flight())
        sd_worker.shutdown(wait=False)
    if hub_worker is not None:
        if hub_worker.in_flight():
            log.info("stopping with %d hub clip(s) downloading; queued for the restart",
                     hub_worker.in_flight())
        hub_worker.shutdown(wait=False)
    if battery_runner is not None:
        try:
            battery_runner.stop()
        except Exception:  # noqa: BLE001 - never block the rest of the shutdown
            log.warning("battery runner stop failed")
    close_hub_clients(state)
    runtime_state.save_if_changed(state, now, logger=log)
    mqtt.stop()                       # says "offline" itself; bounded, never raises
    handler = state.ledger_handler
    if handler is not None and not handler.flush(timeout=SHUTDOWN_LEDGER_TIMEOUT):
        log.warning("audit ledger: %d audit line(s) not written before exit",
                    handler.pending())


def tick(app: AppConfig, cam_clients, state: MonitorState, *, now, secrets,
         last_control, control_interval, sd_worker=None, hub_worker=None,
         battery_runner=None):
    """Run one loop iteration and report its outcome to the stall watchdog.

    Deliberately outside ``loop_step``: when the tick itself is what breaks, this is the
    only code left running, so it is what has to notice. Returns the new ``last_control``
    (unchanged when the tick failed, so the control pass stays due).
    """
    try:
        last_control = loop_step(
            app, cam_clients, state, now=now, secrets=secrets,
            last_control=last_control, control_interval=control_interval,
            workers=LoopWorkers(sd_worker, hub_worker, battery_runner),
        )
        tick_ok = True
    except Exception as e:  # noqa: BLE001 - one bad tick must not end the daemon
        tick_ok = False
        # A traceback keeps real bugs debuggable; masked so a camera URL, token or
        # address inside an exception text never reaches the journal.
        log.error("tick error: %s", logsafe.masked_traceback(e))
    state.last_tick_ok = tick_ok
    state.last_tick_at = now
    stall_watchdog(app, state, secrets, ok=tick_ok, now=now)
    statusd.publish(app, state)
    mqtt.note_tick(tick_ok)
    return last_control


def _watchdog_pass(app: AppConfig, cam_clients, state: MonitorState, *, now, secrets, night=True):
    """Advance per-camera outage state and send 🔴/🟢 alerts once per transition.

    A night_only/quiet_hours camera is silent outside its window (no 🔴/🟢), matching the
    rule that all of that camera's Telegram traffic — detection and operational alike —
    stays inside the window.
    """
    token = secrets["telegram_token"]
    chat = secrets["telegram_chat"]
    from . import camera as camera_api
    previous = health.snapshot(state)
    for cfg in app.cameras:
        if camera_muted(cfg, night, now):
            continue
        moved = state.host_moved_notices.get(cfg.name)
        if moved:
            if notify.send_operational(token, chat, moved):
                state.host_moved_notices.pop(cfg.name, None)
                log.info("host move notice sent for %s", cfg.name)
            else:
                log.warning("host move notification delivery failed for %s", cfg.name)
        if "hubpoll" in cfg.detection.sources or sleeps(cfg):
            # A battery camera sleeps through nearly every ping (measured ~6 % answered in
            # deep night), so ICMP says nothing about its health and would alert nightly.
            # Its liveness comes from the hub poll instead (state.events_reachable).
            continue
        # Network uptime is intentionally independent from API/auth health. The connector
        # records a fresh ping result on every control pass; fall back to the historical
        # client-based behaviour only for injected/test connectors that do not.
        ok = state.network_reachable.get(cfg.name, cam_clients.get(cfg.name) is not None)
        if ok and cfg.name in state.fail_since and state.connect_fails.get(cfg.name):
            # Something answers ping at the address, but no camera login has worked since
            # the outage began: after a DHCP shuffle that is often another device (or this
            # host) holding the camera's old address. Not back until a login succeeds.
            ok = False
        event, _ = update_outage(state, cfg.name, ok, now, app.alerts.outage_threshold)
        if not ok and now - state.fail_since[cfg.name] >= app.alerts.outage_threshold:
            state.outage_preserver.submit(
                os.getenv("RECORDING_ROOT"),
                camera.recording_key(cfg, os.getenv("RECORDING_ROOT")),
                outage_at=state.fail_since[cfg.name], observed_at=now,
            )
        if event == "alert":
            uptime = state.last_observed_uptime.get(cfg.name)
            detail = (f" after {notify.format_duration(uptime)} observed uptime"
                      if uptime is not None else "")
            if not cfg.outage_notices:
                log.info("outage of %s not announced (outage_notices: false), the external "
                         "watch owns it", cfg.name)
            elif notify.send_operational(
                    token, chat, f"🔴 camera '{cfg.name}' unreachable{detail}"):
                log.info("outage alert sent for %s", cfg.name)
            else:
                # Delivery is part of the transition: retry while the outage remains due.
                state.outage_alerted.pop(cfg.name, None)
                log.warning("outage notification delivery failed for %s", cfg.name)
        elif event == "recovered":
            duration = state.last_outage_duration.get(cfg.name)
            detail = (f" after {notify.format_duration(duration)} outage"
                      if duration is not None else "")
            if not cfg.outage_notices:
                state.recovery_pending.pop(cfg.name, None)
                log.info("recovery of %s not announced (outage_notices: false)", cfg.name)
            elif notify.send_operational(
                    token, chat, f"🟢 camera '{cfg.name}' back online{detail}"):
                state.recovery_pending.pop(cfg.name, None)
                log.info("recovery notice sent for %s", cfg.name)
            else:
                log.warning("recovery notification delivery failed for %s", cfg.name)
    for cfg in app.cameras:
        if camera_muted(cfg, night, now):
            continue
        if not {"getevents", "lastalarm"} & set(cfg.detection.sources):
            continue
        name = cfg.name
        event_ok = state.events_reachable.get(name)
        if event_ok is False and name in state.fail_since:
            # The network layer already owns this outage (ping fails, 🔴/🟢 above): with
            # no client getEvents cannot succeed, and a second notice, a reboot of the
            # camera the moment it returns or a "restored" line would all describe the
            # same outage. Stand down and restart the event clock, so a still-broken
            # event API counts its threshold from when the camera is reachable again.
            # An episode already alerted before the outage keeps its start and flag.
            if not state.event_alerted.get(name):
                state.event_fail_since.pop(name, None)
            continue
        if event_ok is False:
            started = state.event_fail_since.setdefault(name, now)
            age = max(0, now - started)
            if age >= app.alerts.event_failure_threshold and not state.event_alerted.get(name):
                detail = f" after {notify.format_duration(age)}"
                reason = state.event_error.get(name)
                if reason:
                    detail += f" ({reason})"
                delivered = notify.send_operational(
                    token, chat, f"event API unavailable for camera {name}{detail}"
                )
                if delivered:
                    state.event_alerted[name] = True
                    log.info("event failure alert sent for %s", name)
            if (app.alerts.event_restart_enabled
                    and age >= app.alerts.event_restart_threshold
                    and not state.event_restart_attempted.get(name)):
                client = cam_clients.get(name)
                if client is not None and not reolink.is_reolink(cfg):
                    state.event_restart_attempted[name] = True
                    if camera_api.reboot(client):
                        log.warning("event API restart requested for %s", name)
                        if notify.send_operational(
                            token, chat, f"event API restart requested for camera {name}"
                        ):
                            log.info("event restart notice sent for %s", name)
                    else:
                        log.warning("event API restart failed for %s", name)
        elif event_ok is True:
            if state.event_alerted.get(name):
                age = max(0, now - state.event_fail_since.get(name, now))
                delivered = notify.send_operational(
                    token, chat,
                    f"event API restored for camera {name} after "
                    f"{notify.format_duration(age)}"
                )
                if delivered:
                    state.event_alerted.pop(name, None)
                    log.info("event recovery notice sent for %s", name)
            state.event_fail_since.pop(name, None)
            state.event_restart_attempted.pop(name, None)
            state.event_error.pop(name, None)
    if state.health_path and health.snapshot(state) != previous:
        health.save_state(state.health_path, state, logger=log)


def apply_active_hosts(cameras, state):
    """Restore each camera's persisted active address, if it is still a candidate.

    An address found by MAC rediscovery comes back first (as the extra candidate) while
    the camera still has the same ``mac:``; otherwise its record is dropped.
    """
    discovered = getattr(state, "discovered_hosts", {})
    for cfg in cameras:
        if cfg.name in discovered and not rediscover.restore(cfg, discovered[cfg.name]):
            discovered.pop(cfg.name, None)
        host = state.active_hosts.get(cfg.name)
        if host and host in camera.candidate_hosts(cfg):
            cfg.active_host = host
            # The hold-down before a return to the primary is memory only: restart it.
            state.host_switched_at[cfg.name] = _time.time()

