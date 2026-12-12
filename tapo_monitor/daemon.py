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

import collections
import functools
import gc
import json
import logging
import math
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time as _time
import urllib.parse
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from . import (
    alarminfo,
    alertclip,
    batterycam,
    batteryrunner,
    batterywatch,
    camera,
    capabilities,
    cli,
    detection,
    dnsfix,
    drift,
    enrich,
    faces,
    health,
    hubclient,
    incident,
    incident_archive,
    ledger,
    logsafe,
    monitor,
    motion,
    mqtt,
    netdiag,
    notify,
    outbox,
    panlimit,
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
    tracking,
    twin,
    weather,
)
from .backoff import capped_exp
from .config import (
    AppConfig,
    CameraConfig,
    resolve_camera_credentials,
    resolve_hub_credentials,
    resolve_rtsp_credentials,
    sleeps,
)

log = logging.getLogger(__name__)

# Drop a queued SD fetch once its event ages past the getEvents poll window; bounds the
# queue if a camera stays offline so it can never grow without limit.
PENDING_MAX_AGE = 600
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

# A single transient scorer timeout would otherwise flip the whole frame to passthrough
# (unfiltered spam). Retry once after this delay before degrading.
SCORER_RETRY_DELAY = 0.5
# Frames of one extracted sequence scored at once. Scoring a remote site's frames is
# bound by its uplink (six 1280 px frames took 5.9 s one by one, 3.5 s together, with
# identical scores); downscaling instead is not an option — it moved gray-band scores by
# up to 0.45. The scoring service is threaded, so a few concurrent requests are cheap.
SCORE_PARALLEL = 4


_safe_unlink = snapshot.safe_unlink


@dataclass
class CameraPlan:
    autotrack_on: bool
    rain_parked: bool
    motion_sensitivity: int
    smarttrack: tuple
    preset: str | None
    person_sensitivity: int | None = None
    # Firmware return timer for a track, in seconds, or None to leave the camera's own
    # value alone. Set only where tracking actually runs — see plan_camera.
    back_time: int | None = None
    # Day/night mode to assert this tick ("on" = IR/B&W, "off" = day/colour, "auto"), or
    # None to leave the camera's day/night mode untouched.
    night_vision: str | None = None
    ldc: bool | None = None
    tamper_detection: bool | None = None
    tamper_sensitivity: str | None = None
    whitelamp_force_time: int | None = None
    whitelamp_intensity: int | None = None
    # Firmware night-vision mode ("md_night_vision" = smart: the camera lights its own white
    # lamp on detection), or None to leave it alone. Set only by light_trigger mode firmware.
    night_vision_mode: str | None = None
    # Desired firmware auto-upgrade switch for the twin's drift check only; never applied.
    firmware_auto_upgrade: bool | None = None
    # Night-vision mode the twin expects, for its drift check only; never applied. None
    # = no expectation (explicit night_vision / software light_trigger in the config).
    night_vision_expect: str | None = None


SMART_NIGHT_VISION = "md_night_vision"
IR_NIGHT_VISION = "inf_night_vision"


def plan_night_vision_mode(cfg: CameraConfig, clock: datetime | None = None) -> str | None:
    """Pure: the firmware night-vision mode for a light_trigger in firmware mode.

    The polled lamp toggle lands ~20 s after the event (median getEvents lag on the
    C560WS, 2026-09-16..23), when someone walking past is already out of frame. Inside
    the window the camera's own smart night vision lights the lamp on detection instead;
    outside it the camera is kept on plain IR so the lamp stays dark.
    """
    lt = getattr(cfg, "light_trigger", None)
    if lt is None or not lt.enabled or getattr(lt, "mode", "software") != "firmware":
        return None
    if lt.window is None or scheduling.in_clock_window(lt.window, clock):
        return SMART_NIGHT_VISION
    return IR_NIGHT_VISION


def expected_night_vision_mode(cfg: CameraConfig, clock: datetime | None = None) -> str | None:
    """Pure: the night-vision mode the twin should find, or None for "no expectation".

    Firmware light_trigger: whatever the plan writes. No (enabled) light_trigger and no
    ``night_vision:`` key: plain IR, white light only when something sets it. Any other
    explicit setting is an exception the config owns, so nothing is expected of it.
    """
    planned = plan_night_vision_mode(cfg, clock)
    if planned is not None:
        return planned
    lt = getattr(cfg, "light_trigger", None)
    if lt is not None and lt.enabled:
        return None
    if getattr(cfg, "night_vision", None) is not None:
        return None
    return IR_NIGHT_VISION


def plan_camera(cfg: CameraConfig, night: bool, rain_active: bool,
                clock: datetime | None = None) -> CameraPlan:
    """Pure: decide the camera-control actions for one tick (``clock`` = local time).

    ``tracking.night_end`` moves the end of the night for tracking and its presets only.
    ``night`` itself, which the forced-IR plan below reads, stays the shared one.
    """
    tracking_night = night
    if cfg.tracking.night_end is not None:
        tracking_night = scheduling.night_with_fixed_end(night, cfg.tracking.night_end, clock)
    autotrack_on, rain_parked = tracking.decide_tracking(
        cfg.role, tracking_night, rain_active, cfg.weather.strategy, cfg.weather.storm_park
    )
    sensitivity = tracking.decide_motion_sensitivity(
        rain_active, cfg.weather.motion_normal, cfg.weather.motion_rain, cfg.weather.strategy
    )
    if not autotrack_on:
        # Parked: day, rain, or role=static. A static camera never tracks, so this holds
        # its view around the clock — and that recall is its only automatic way back from
        # a nudge. One sat aimed at asphalt for two days (2026-08-18..20) with nothing in
        # the system able to correct it.
        preset = cfg.tracking.day_preset
        back_time = None                          # nothing is tracking: no dwell to configure
    else:
        preset = cfg.tracking.night_preset        # tracking at night -> optional night preset
        # The dwell belongs to the same branch as night_preset, and for the same reason:
        # a tracking camera tracks only at night, so by day (or parked in a storm) there
        # is no track to come back from. Writing it then would configure a timer for
        # something that cannot happen.
        back_time = cfg.tracking.back_time
    night_vision = None
    if cfg.night_vision == "ir":
        night_vision = "on" if night else "off"   # IR/B&W at night, day/colour by day
    elif cfg.night_vision == "auto":
        night_vision = "auto"                      # re-assert the camera's own auto switch
    return CameraPlan(
        autotrack_on=autotrack_on,
        rain_parked=rain_parked,
        motion_sensitivity=sensitivity,
        smarttrack=tuple(cfg.tracking.smarttrack),
        preset=preset,
        person_sensitivity=cfg.person_sensitivity,
        night_vision=night_vision,
        back_time=back_time,
        ldc=cfg.ldc,
        tamper_detection=cfg.tamper_detection,
        tamper_sensitivity=cfg.tamper_sensitivity,
        whitelamp_force_time=cfg.whitelamp_force_time,
        whitelamp_intensity=cfg.whitelamp_intensity,
        night_vision_mode=plan_night_vision_mode(cfg, clock),
        firmware_auto_upgrade=cfg.firmware_auto_upgrade,
        night_vision_expect=expected_night_vision_mode(cfg, clock),
    )


def effective_night(cfg: CameraConfig, astronomical_night: bool) -> bool:
    """Apply the camera's explicit schedule to the shared astronomical decision."""
    if cfg.schedule == "always_day":
        return False
    if cfg.schedule == "always_night":
        return True
    return astronomical_night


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


def camera_muted(cfg: CameraConfig, night: bool, now) -> bool:
    """Whether this camera's Telegram traffic (detections + outage notices) is muted now.

    Two mutually exclusive schedule gates (enforced at config load): ``night_only`` mutes
    outside the shared astral night, ``quiet_hours`` mutes inside a fixed local clock
    window. Neither set leaves the camera unmuted around the clock.
    """
    if cfg.night_only and not night:
        return True
    if cfg.quiet_hours is not None:
        return scheduling.in_clock_window(cfg.quiet_hours, datetime.fromtimestamp(now))
    return False


def _repair_allowed(policy, name):
    """Return whether one bounded camera repair may run this control pass.

    The guard repairs predate the reliability feature and always ran every pass, so
    ``auto_fix``/``allowed_repairs`` bound them only while ``reliability.enabled`` is
    true. A disabled reliability block is inert: trimming the allow-list of a feature
    that is off must not silently switch off the repairs that guard known regressions
    (person detection stuck off, auto-track without the people-only filter).
    """
    if policy is None or not policy.enabled:
        return True
    return bool(policy.auto_fix and name in policy.allowed_repairs)


def _repair(name, call, failures):
    """Run one bounded repair, reporting a refusal instead of swallowing it.

    The repairs are idempotent re-assertions sent every control pass, so the useful
    signal is not how often they ran but whether the camera is refusing them: a camera
    with person detection stuck off demotes every person to bare motion. Counting into
    ``failures`` lets the daily digest say so; the exception stays contained, because a
    control failure must never stop polling. Returns whether the camera took the call.
    """
    try:
        call()
    except Exception as exc:  # noqa: BLE001 - a camera control failure must not stop polling
        log.warning("self-heal %s refused by camera: %s", name, logsafe.describe(exc))
        if failures is not None:
            failures[name] = failures.get(name, 0) + 1
        return False
    return True


RECALL_REPEAT_SECONDS = 1800

# Keyed by (camera, preset): what the last logged refusal said, when it was logged, and
# how many identical ones have been swallowed since.
_recall_state: dict = {}


def recall_failure_repeat(state, key, message, now, repeat_after=RECALL_REPEAT_SECONDS):
    """``(should_log, suppressed)`` for one refused recall. Mutates ``state``. Pure-ish.

    A camera that refuses every recall wrote the same warning once a control pass: 1104
    identical lines in ten hours, on two cameras someone had simply switched to privacy
    mode, which parks the lens and refuses every motor call. Dropping the
    warning is the wrong repair — it exists because a silently refused recall once left a
    camera aimed at the ground for two days. So the first refusal is logged, identical
    ones are counted rather than printed, and the count rides along the next line, which
    comes when the message changes, when the camera recovers, or after ``repeat_after``.
    """
    previous = state.get(key)
    same = previous is not None and previous["message"] == message
    if previous is None or not same or now - previous["logged"] >= repeat_after:
        state[key] = {"message": message, "logged": now, "count": 0}
        return True, (previous["count"] if same else 0)
    previous["count"] += 1
    return False, previous["count"]


def _recall_preset(cam, preset, camera=None) -> bool:
    """Recall a preset, riding out one stale-transport refusal.

    pytapo does not announce that its session went stale — the camera answers
    motorMoveToPreset with ERR_CODE_NULL_TRANSPORT and error_code -1, and only
    -64303 (cruise conflict) is retried inside the library, so that refusal
    propagates. The next request re-authenticates the transport, which is why a
    second attempt is worth making at all. Observed once on 2026-08-27 05:59,
    leaving a camera off-target until the following control pass — cheap then,
    less so now: pan_limit leans on preset recalls dozens of times a night, and
    the night preset is the only thing that corrects tilt at all.

    A refusal that repeats is logged once and then counted, not repeated every pass;
    see :func:`recall_failure_repeat`.
    """
    key = (camera, str(preset))
    where = f" on {camera}" if camera else ""
    controller = getattr(cam, "_rotation_stop_control", None)
    if controller is not None and not controller.prepare_recall(preset):
        log.info("rotation stop: preset %s return deferred%s", preset, where)
        return False
    try:
        cam.setPreset(preset)
    except Exception as first:  # noqa: BLE001 - a camera control failure must not stop polling
        try:
            if controller is not None and not controller.prepare_recall(preset):
                return False
            cam.setPreset(preset)
        except Exception as exc:  # noqa: BLE001 - same, after the retry also failed
            should_log, suppressed = recall_failure_repeat(
                _recall_state, key, str(exc), _time.monotonic())
            if should_log:
                same_since = f" ({suppressed} identical since)" if suppressed else ""
                log.warning("failed to recall preset %s%s: %s%s",
                            preset, where, exc, same_since)
            return False
        log.info("preset %s recalled%s on retry after: %s", preset, where, first)
    recovered = _recall_state.pop(key, None)
    if recovered is not None:
        log.info("preset %s recalled again%s after %d refusal(s)",
                 preset, where, recovered["count"] + 1)
    return True


def _apply_night_vision_mode(cam, mode, camera=None, failures=None):
    """Switch the firmware night-vision mode, writing only when it differs.

    Unlike the other re-assertions this one is read first: an image-pipeline write every
    control pass is not free, and the switch happens only twice a night.
    """
    try:
        current = cam.getNightVisionModeConfig()["image"]["switch"].get("night_vision_mode")
    except Exception:  # noqa: BLE001 - unreadable: write it anyway, the write is idempotent
        current = None
    if current == mode:
        return
    try:
        cam.setNightVisionModeConfig(mode)
    except Exception as exc:  # noqa: BLE001 - a camera control failure must not stop polling
        log.warning("self-heal night_vision_mode refused by camera: %s",
                    logsafe.describe(exc))
        if failures is not None:
            failures["night_vision_mode"] = failures.get("night_vision_mode", 0) + 1
        return
    log.info("night vision mode %s -> %s%s", current, mode, f" on {camera}" if camera else "")


def apply_plan(cam, plan: CameraPlan, reliability_config=None, *,
               repair_failures=None, camera=None, privacy_on=False, hold=False,
               motion_refusals=None, linkage=False, repaired=None, lenses=None):
    """Apply a CameraPlan to a connected camera in firmware-safe order.

    SmartTrack / motion sensitivity / preset first; auto-track asserted LAST and verified.
    Returns True if auto-track ended in the intended state. Refused repairs are counted
    into ``repair_failures`` when given, so a camera quietly rejecting them is visible.

    ``hold`` asks for the preset recall to be skipped this pass because auto-track has the
    lens on a subject. It is honoured ONLY while the plan actually tracks: with tracking
    off the recall is the single thing that repairs a drifted or nudged aim, so a hold
    leaking into the day would rebuild the two-day asphalt incident silently.
    Both exceptions are decided by :func:`tapo_monitor.motion.decide`, the same arbiter
    the pan-limit guard asks; refusals are counted into ``motion_refusals`` when given.
    ``linkage`` skips the recall while a dual-lens camera's firmware is turning its
    pan/tilt lens after a subject (see :func:`cameras_under_linkage`). ``repaired``, when
    given, collects the self-heals the camera accepted this pass (``detection_notice``
    uses it to tell "switched back on" from "still off").

    ``lenses`` is a dual-lens camera's per-lens reading (:func:`read_lenses`). With it,
    motion sensitivity, person detection and vehicle-off are repaired per lens with
    ``chn_id`` — only on the lenses that drifted or could not be read — because a setter
    without ``chn_id`` reaches the wide lens alone. Without it (every single-lens camera)
    the calls are chn-less. Endstop-owned cameras first read supported settings and
    repair only mismatches or unreadable values; other cameras keep their write policy.
    """
    if lenses is not None:
        _repair_lenses(cam, lenses, "motion_sensitivity",
                       lambda lens: _int_or_none(lens.get("digital_sensitivity"))
                       != int(plan.motion_sensitivity)
                       or str(lens.get("enabled", "")).lower() == "off",
                       # The number alone: a write that also carries the ``sensitivity``
                       # label is overridden by the label (measured on a C545D).
                       lambda chn: cam.setMotionDetection(
                           enabled=True, sensitivity=int(plan.motion_sensitivity), chn_id=chn),
                       None, camera)
    elif not tracking.guard_setting_matches(
            cam, "getMotionDetection",
            {"digital_sensitivity": int(plan.motion_sensitivity), "enabled": "on"}):
        # ``enabled=True`` too: a camera whose motion detection was switched off
        # kept its sensitivity and was never switched back on.
        _repair("motion_sensitivity",
                lambda: cam.setMotionDetection(
                    enabled=True, sensitivity=int(plan.motion_sensitivity)),
                repair_failures)
    # Force IR night vision when configured (night_vision: ir). The camera otherwise stays
    # in colour mode under a streetlight, whose slow shutter smears any moving subject; IR
    # runs a faster shutter, so the event frame is sharper. Re-asserted every tick so it
    # follows the day/night schedule. Left before apply_smarttrack (safe zone): SmartTrack
    # and auto-track re-assert last, so this cannot leave the tracking filter wiped.
    if plan.night_vision is not None and lenses is not None:
        _repair_lens_setting(cam, lenses, "day_night_mode",
                             lambda value: value != plan.night_vision,
                             lambda chn: cam.setDayNightMode(plan.night_vision, chn_id=chn),
                             repair_failures, camera)
    elif (plan.night_vision is not None
            and not tracking.guard_setting_matches(cam, "getDayNightMode", plan.night_vision)):
        try:
            cam.setDayNightMode(plan.night_vision)
        except Exception as exc:  # noqa: BLE001 - a camera control failure must not stop polling
            log.warning("failed to set day/night mode %s: %s", plan.night_vision,
                        logsafe.describe(exc))
    # Self-heal AI person detection (events_1 bit 19). It silently went 'off'
    # after a daemon restart (2026-06-15), demoting people to bare motion that the
    # funnel then dropped. Re-assert ON every tick. When a per-camera
    # person_sensitivity is configured, re-assert it too (lower = fewer false
    # AI-person detections on an empty yard); otherwise leave sensitivity untouched.
    if lenses is not None and _repair_allowed(reliability_config, "person_detection"):
        def _person_drifted(lens):
            if lens.get("enabled") != "on":
                return True
            return (plan.person_sensitivity is not None
                    and _int_or_none(lens.get("sensitivity")) != plan.person_sensitivity)

        def _person_lenses(chn):
            if plan.person_sensitivity is not None:
                cam.setPersonDetection(True, sensitivity=plan.person_sensitivity, chn_id=chn)
            else:
                cam.setPersonDetection(True, chn_id=chn)
        if (_repair_lenses(cam, lenses, "person_detection", _person_drifted,
                           _person_lenses, repair_failures, camera)
                and repaired is not None):
            repaired.add("person_detection")
    elif _repair_allowed(reliability_config, "person_detection"):
        person_expected = {"enabled": "on"}
        if plan.person_sensitivity is not None:
            person_expected["sensitivity"] = str(plan.person_sensitivity)
        def _person():
            if plan.person_sensitivity is not None:
                cam.setPersonDetection(True, sensitivity=plan.person_sensitivity)
            else:
                cam.setPersonDetection(True)
        if (not tracking.guard_setting_matches(cam, "getPersonDetection", person_expected)
                and _repair("person_detection", _person, repair_failures) and repaired is not None):
            repaired.add("person_detection")
    # Keep the camera following people, not cars: the C560WS auto-track swings after any
    # AI-detected target, so vehicle detection is re-asserted OFF every tick (SmartTrack
    # already excludes vehicles, but that alone doesn't stop the detector feeding track).
    if lenses is not None and _repair_allowed(reliability_config, "vehicle_detection"):
        _repair_lenses(cam, lenses, "vehicle_detection",
                       lambda lens: lens.get("enabled") != "off",
                       lambda chn: cam.setVehicleDetection(False, chn_id=chn),
                       repair_failures, camera)
    elif (_repair_allowed(reliability_config, "vehicle_detection")
          and not capabilities.absent_vehicle_detection(cam)
          and not tracking.guard_setting_matches(cam, "getVehicleDetection", {"enabled": "off"})):
        _repair("vehicle_detection", lambda: cam.setVehicleDetection(False),
                repair_failures)
    if plan.ldc is not None and _repair_allowed(reliability_config, "ldc"):
        if hasattr(cam, "setLensDistortionCorrection"):
            _repair("ldc", lambda: cam.setLensDistortionCorrection(plan.ldc),
                    repair_failures)
    if (plan.tamper_detection is not None and lenses is not None
            and _repair_allowed(reliability_config, "tamper_detection")):
        if hasattr(cam, "setTamperDetection"):
            def _norm(sens):
                return "medium" if sens == "normal" else sens
            want_enabled = "on" if plan.tamper_detection else "off"
            want_sens = _norm(plan.tamper_sensitivity or "normal")

            def _tamper_drifted(lens):
                if not isinstance(lens, Mapping) or str(lens.get("enabled")) != want_enabled:
                    return True
                return bool(plan.tamper_detection) and _norm(lens.get("sensitivity")) != want_sens
            _repair_lens_setting(
                cam, lenses, "tamper_detection", _tamper_drifted,
                lambda chn: cam.setTamperDetection(
                    plan.tamper_detection, plan.tamper_sensitivity or "normal", chn_id=chn),
                repair_failures, camera)
    elif plan.tamper_detection is not None and _repair_allowed(reliability_config, "tamper_detection"):
        if hasattr(cam, "setTamperDetection"):
            def _tamper():
                cam.setTamperDetection(plan.tamper_detection, plan.tamper_sensitivity or "normal")
            _repair("tamper_detection", _tamper, repair_failures)
    if ((plan.whitelamp_force_time is not None or plan.whitelamp_intensity is not None)
            and lenses is not None and _repair_allowed(reliability_config, "whitelamp_config")):
        if hasattr(cam, "setWhitelampConfig"):
            lamp_wanted = {key: value for key, value in (
                ("wtl_force_time", plan.whitelamp_force_time),
                ("wtl_intensity_level", plan.whitelamp_intensity)) if value is not None}

            def _lamp_drifted(lens):
                if not isinstance(lens, Mapping):
                    return True
                # Only keys the lens reports can drift. The C545D's second lens answers
                # without wtl_force_time; treating that as drift rewrote it every pass.
                drifted = False
                for key, value in lamp_wanted.items():
                    if key not in lens:
                        _note_lamp_key_unsupported(camera, lens, key)
                    elif str(lens[key]) != str(value):
                        drifted = True
                return drifted

            def _lamp_lenses(chn):
                kwargs = {}
                if plan.whitelamp_force_time is not None:
                    kwargs["forceTime"] = plan.whitelamp_force_time
                if plan.whitelamp_intensity is not None:
                    kwargs["intensityLevel"] = plan.whitelamp_intensity
                cam.setWhitelampConfig(chn_id=chn, **kwargs)
            _repair_lens_setting(cam, lenses, "whitelamp_config", _lamp_drifted,
                                 _lamp_lenses, repair_failures, camera)
    elif (plan.whitelamp_force_time is not None or plan.whitelamp_intensity is not None) and _repair_allowed(reliability_config, "whitelamp_config"):
        if hasattr(cam, "setWhitelampConfig"):
            def _wtl():
                kwargs = {}
                if plan.whitelamp_force_time is not None:
                    kwargs["forceTime"] = plan.whitelamp_force_time
                if plan.whitelamp_intensity is not None:
                    kwargs["intensityLevel"] = plan.whitelamp_intensity
                cam.setWhitelampConfig(**kwargs)
            lamp_expected = {}
            if plan.whitelamp_force_time is not None:
                lamp_expected["wtl_force_time"] = plan.whitelamp_force_time
            if plan.whitelamp_intensity is not None:
                lamp_expected["wtl_intensity_level"] = plan.whitelamp_intensity
            if not tracking.guard_setting_matches(cam, "getWhitelampConfig", lamp_expected):
                _repair("whitelamp_config", _wtl, repair_failures)
    if (plan.night_vision_mode is not None and lenses is not None
            and hasattr(cam, "setNightVisionModeConfig")):
        _repair_lens_setting(
            cam, lenses, "night_vision_mode",
            lambda value: value != plan.night_vision_mode,
            lambda chn: cam.setNightVisionModeConfig(plan.night_vision_mode, chn_id=chn),
            repair_failures, camera)
    elif plan.night_vision_mode is not None and hasattr(cam, "setNightVisionModeConfig"):
        _apply_night_vision_mode(cam, plan.night_vision_mode, camera, repair_failures)
    # A refused recall must be visible: the camera answers configuration calls happily
    # while sitting off-target, so a silent failure here is indistinguishable from a
    # healthy camera. One sat aimed at the ground for two days (2026-08-20) while this
    # very call was re-sent every tick.
    # ...unless the lens is parked. Privacy mode refuses every motor call, so the
    # recall cannot land however often it is re-sent: two cameras
    # spent ten hours refusing it 1140 times on 2026-08-29. Skipping is safe precisely
    # because it is narrow — only a privacy state actually read (this pass, else by the
    # twin) turns it off, an unknown one still recalls, and the aim is restored on the
    # first pass after the switch goes off. The camera is not silently un-repaired either: privacy.enabled is
    # a critical drift key, so the twin reports the parked lens itself.
    if plan.preset:
        move = motion.decide(motion.SCHEDULE, privacy_on=privacy_on, hold=hold,
                             autotrack_on=plan.autotrack_on, linkage=linkage)
        if move.allowed:
            _recall_preset(cam, plan.preset, camera)
        else:
            if motion_refusals is not None:
                motion.count_refusal(motion_refusals, camera, motion.SCHEDULE, move.reason)
            if move.reason == motion.LINKAGE:
                log.info("preset %s recall held for %s: the firmware's lens linkage is "
                         "moving the pan/tilt lens", plan.preset, camera)
            if move.reason == motion.HOLD:
                # Said out loud: a lens that stays off its preset looks identical to a
                # refused recall, and that failure mode has cost this fleet two days of
                # blind asphalt.
                log.info("preset %s recall held for %s: auto-track is on a subject",
                         plan.preset, camera)
    # apply_smarttrack MUST be the LAST configuration call before ensure_autotrack.
    # Live evidence (2026-06-23) showed one of the calls above resets smart_track_info
    # to ALL-OFF; running SmartTrack first let those calls wipe the night people-only
    # filter, so auto-track followed any motion (including cars). Nothing may run between
    # apply_smarttrack and ensure_autotrack — setSmartTrackConfig clears the auto-track
    # master switch, so ensure_autotrack (setAutoTrackTarget) has to stay truly last.
    # Clear the separate tracking filters when parked as well: switching the master
    # off alone leaves the previous night's people-following filter enabled.
    if not plan.autotrack_on and capabilities.fixed_lens(cam):
        # A verified fixed-lens model has no SmartTrack or auto-track: the writes are
        # refused and the read-back can never confirm, which warned on every pass.
        return True
    if _repair_allowed(reliability_config, "smarttrack"):
        kinds = plan.smarttrack if plan.autotrack_on else ()
        _repair("smarttrack", lambda: tracking.apply_smarttrack(cam, kinds),
                repair_failures)
    return tracking.ensure_autotrack(cam, plan.autotrack_on, back_time=plan.back_time)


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


def _int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError):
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
_LENS_KIND = {"motion_sensitivity": "motion", "person_detection": "person",
              "vehicle_detection": "vehicle", "day_night_mode": "day_night",
              "tamper_detection": "tamper", "whitelamp_config": "whitelamp",
              "night_vision_mode": "night_vision_mode"}
_read_lens_setting = camera.read_lens_setting


def _repair_lens_setting(cam, lenses, name, drifted, write, failures, camera_name):
    """:func:`_repair_lenses` for a setting :func:`read_lenses` does not read per pass.

    Reads ``name``'s setting on every lens first (:func:`tapo_monitor.camera.read_lens_setting`)
    and writes, with ``chn_id``, only to the lenses that drifted or could not be read.
    """
    kind = _LENS_KIND[name]
    channels = tuple(lenses.get("channels", ()))
    view = {"channels": channels, kind: _read_lens_setting(cam, kind, channels)}
    return _repair_lenses(cam, view, name, drifted, write, failures, camera_name)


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


UNREAD_REPAIR_SECONDS = 600

_LAMP_KEY_UNSUPPORTED_LOGGED: set = set()  # (camera, key) already reported


def _note_lamp_key_unsupported(camera, lens, key):
    """Say once per camera and key that a lens does not report a configured lamp key."""
    if "wtl_force_time" not in lens and "wtl_intensity_level" not in lens:
        return                  # this lens has no lamp at all: nothing to report
    if (camera, key) in _LAMP_KEY_UNSUPPORTED_LOGGED:
        return
    _LAMP_KEY_UNSUPPORTED_LOGGED.add((camera, key))
    log.info("whitelamp_config: a lens of %s does not report %s; not applied there",
             camera, key)


def _repair_lenses(cam, lenses, name, drifted, write, failures, camera):
    """Send one self-heal to the lenses that drifted or could not be read.

    ``write`` gets the list of lens channels (the ``chn_id``). Returns whether a write
    went out and the camera took it — False when every lens read back as wanted, which
    sends no call at all. A refused write is counted into ``failures`` under ``name``
    like any other self-heal (``None``: not counted).
    """
    reading = lenses.get(_LENS_KIND[name]) or {}
    targets = [c for c in lenses.get("channels", ())
               if c not in reading or drifted(reading[c])]
    # A lens that cannot be read is written blind; at most once per 10 minutes per client.
    unread = [c for c in targets if c not in reading]
    if unread:
        seen = getattr(cam, "_tapo_unread_writes", None)
        if not isinstance(seen, dict):
            seen = {}
            try:
                cam._tapo_unread_writes = seen
            except AttributeError:
                pass
        now_m = _time.monotonic()
        held = [c for c in unread if now_m - seen.get((name, c), -1e9) < UNREAD_REPAIR_SECONDS]
        for c in unread:
            if c not in held:
                seen[(name, c)] = now_m
        targets = [c for c in targets if c not in held]
    if not targets:
        return False
    drift = [c for c in targets if c in reading]
    if drift:
        log.info("self-heal %s on lens %s%s", name, ",".join(map(str, drift)),
                 f" of {camera}" if camera else "")
    try:
        write(targets)
    except Exception as exc:  # noqa: BLE001 - a camera control failure must not stop polling
        log.warning("self-heal %s refused by camera for lens %s: %s", name,
                    ",".join(map(str, targets)), exc)
        if failures is not None:
            failures[name] = failures.get(name, 0) + 1
        return False
    return True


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


def backoff_seconds(fails, base=60, cap=1800):
    """Exponential connect backoff: base, 2·base, 4·base … capped at ``cap``.

    Pure. ``fails`` is the count of *consecutive* failures (1 after the first).
    The C560WS locks out a source IP for ~30 min after repeated failed logins, so
    backing off (rather than retrying every 60 s tick) avoids deepening a lockout.
    """
    if fails < 1:
        return 0
    return capped_exp(base, fails - 1, cap)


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


def update_outage(state: "MonitorState", name, ok, now, threshold):
    """Pure per-camera outage state transition.

    Returns ("alert"|"recovered"|None, state) and mutates the outage bookkeeping in
    ``state``. ``ok`` is the latest unauthenticated network-health observation.
    Emits "alert" once when a continuous outage reaches ``threshold`` seconds, and
    "recovered" once when a previously-alerted camera comes back.
    """
    if ok:
        state.last_success[name] = now
        fail_since = state.fail_since.pop(name, None)
        was_alerted = state.outage_alerted.get(name, False)
        state.outage_alerted.pop(name, None)
        if fail_since is None:
            state.online_since.setdefault(name, now)
        else:
            state.last_outage_duration[name] = max(0, now - fail_since)
            state.total_observed_offline[name] = (
                state.total_observed_offline.get(name, 0)
                + state.last_outage_duration[name]
            )
            state.online_since[name] = now
            state.reconnect_count[name] = state.reconnect_count.get(name, 0) + 1
        if was_alerted:
            state.recovery_pending[name] = state.last_outage_duration.get(name, 0)
        if name in state.recovery_pending:
            return "recovered", state
        return None, state

    fail_since = state.fail_since.get(name)
    if fail_since is None:
        state.fail_since[name] = now
        fail_since = now
        online_since = state.online_since.get(name)
        if online_since is not None:
            state.last_observed_uptime[name] = max(0, now - online_since)
            state.total_observed_online[name] = (
                state.total_observed_online.get(name, 0)
                + state.last_observed_uptime[name]
            )
    already = state.outage_alerted.get(name, False)
    if notify.outage_alert_due(fail_since, now, already, threshold):
        state.outage_alerted[name] = True
        return "alert", state
    return None, state


def _default_snapshot(cfg: CameraConfig, stream=None, recorder_fallback=False):
    """Build a snapshot(cam, event) callable for one camera (RTSP only for now).

    Credentials and stream/port come from the config (resolved from the environment),
    NOT from the pytapo ``cam`` object, whose login is often a different account.
    ``stream`` overrides the camera's default RTSP stream (the sampler's follow-up
    grabs may want the high-res stream even where the hot path uses the fast one).
    """
    user, password = resolve_rtsp_credentials(cfg)
    # A dual-lens camera's frame says which lens took it, for the caption; the recorder
    # fallback below stays untagged, since nothing says which lens that recording shows.
    lens = detection.stream_lens(getattr(cfg, "event_profile", None), stream or cfg.rtsp_stream)

    def grab():
        url = snapshot.rtsp_url(
            camera.active_host(cfg), user, password, stream=stream or cfg.rtsp_stream,
            port=cfg.rtsp_port
        )
        native_grab = cfg.crop_to_subject and cfg.crop_from_native
        image = snapshot.capture_rtsp(url, timeout=cfg.rtsp_timeout, rotate=cfg.rotate,
                                      scale=not native_grab,
                                      keyframes_only=cfg.rtsp_keyframes_only)
        if image and native_grab:
            # The crop needs the detail, but nothing else does: a native frame reaching the
            # scorer, the captioner or Telegram costs all three for no gain. So reduce here,
            # once, and hand the original along only for the crop to use.
            width, height = snapshot.image_size(image)
            if width and width <= snapshot.DELIVERY_WIDTH:
                # This stream is already at (or below) delivery width — the native grab
                # returned the same frame, so there is no twin to carry and nothing to
                # reduce. Measured: the low-res substream of a C560WS is 1280x720.
                return image
            reduced = _reduced(image, os.path.dirname(image), width=width)
            if reduced:
                return snapshot.Frame(reduced, native=image, native_width=width,
                                      native_height=height)
            log.debug("crop_from_native %s: reduction failed, sending the native frame",
                      cfg.name)
        return image

    def snap(_cam, _event):
        image = snapshot.with_lens(grab(), lens)
        if image or not recorder_fallback:
            return image or None
        image = snapshot.latest_recording_frame(
            camera.recording_hosts(cfg) if cfg.hosts else cfg.host,
            timeout=cfg.rtsp_timeout, rotate=cfg.rotate)
        if image:
            log.info("snapshot %s: live RTSP failed, using recorder fallback", cfg.name)
        return image
    return snap


def _sampler_snapshot(cfg: CameraConfig):
    return _default_snapshot(cfg, stream=cfg.sampler.stream)


def _lens_snapshot(cfg: CameraConfig):
    """Grab from the second lens of a dual-lens camera (``lens_pick_stream``)."""
    return _default_snapshot(cfg, stream=cfg.lens_pick_stream)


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


SAMPLER_LATE_LOG = 10   # seconds a sampler frame may run past its due time before it is logged
FRAME_TIME_GAP = 60     # seconds between event and grab before the caption names the frame


def _frame_time(event, now):
    """``HH:MM:SS`` of a grab made well after its event started, else None. Pure-ish.

    A sampler follow-up can be minutes younger than the event the caption's time names;
    the reader then needs to know the photo is not from that moment.
    """
    try:
        if now - float(event.get("start_time")) <= FRAME_TIME_GAP:
            return None
    except (TypeError, ValueError):
        return None
    return _time.strftime("%H:%M:%S", _time.localtime(now))


def _default_time_str(event):  # pragma: no cover - trivial formatting
    return _time.strftime("%Y-%m-%d %H:%M:%S", _time.localtime(event.get("start_time", _time.time())))


# ``last_alert`` / ``last_event_start`` key of the newest delivered photo whose person score
# reached the camera's threshold, whatever its event type: its send time for
# _sd_within_cooldown, its camera event start for alert_gate. Not a cooldown of its own.
PERSON_PHOTO = "person_photo"


def photo_had_person(score, threshold):
    """Whether a delivered photo's person score reached ``threshold``. Pure.

    No score or no threshold (an unscored send) is no evidence of a person.
    """
    if score is None or threshold is None:
        return False
    return float(getattr(score, "person", score)) >= float(threshold)


def _start_of(event):
    try:
        return float(event.get("start_time"))
    except (AttributeError, TypeError, ValueError):
        return None


def keeps_sampling(cfg):
    """Whether ``sampler.keep_sampling_on_defer`` is in force for this camera now."""
    return bool(cfg.sampler.enabled and cfg.sampler.keep_sampling_on_defer)


def open_burst_entries(state, name, first, last, cooldown):
    """Queued person follow-ups of camera ``name`` whose burst is kept open. Pure.

    Those queued with ``sampler.keep_sampling_on_defer`` (``keep_sampling``) that no
    delivery has marked yet, belonging to the passage whose camera event starts span
    ``first``..``last``: an entry's start less than ``cooldown`` outside that span, the
    gate's own notion of one passage (the defer dedup uses it too). A sampler group
    passes its first and newest event start, so a burst longer than the cooldown still
    covers every follow-up it queued.
    """
    if first is None or last is None:
        return []
    lo, hi = min(first, last), max(first, last)
    out = []
    for entry in state.pending_sd:
        if (entry.get("camera") != name or entry.get("etype") == "motion"
                or not entry.get("keep_sampling") or entry.get("passage_delivered")):
            continue
        start = _start_of(entry.get("event"))
        if start is not None and lo - cooldown < start < hi + cooldown:
            out.append(entry)
    return out


def group_span(group):
    """First and newest camera event start of a sampler group (see open_burst_entries)."""
    newest = _start_of(group.get("event"))
    try:
        first = float(group.get("started"))
    except (TypeError, ValueError):
        first = newest
    return first, newest if newest is not None else first


def note_passage_delivered(state, name, first, last, *, person_photo, cooldown):
    """A photo of this passage reached the phone: mark its open-burst follow-ups done.

    Marks ``passage_delivered`` on :func:`open_burst_entries`, which
    :func:`_sd_followup_blocked` then drops: their defer left the burst open, so the
    sampler or a later live frame may have delivered the person while the follow-up
    waited for its window, and one visit must stay one message. Only a photo that showed
    a person (``person_photo``: its person score reached the camera's threshold) counts,
    whatever the event type; an unscored photo, or a tamper/pet/motion photo of nobody,
    never does, so the person on the card still goes out.
    """
    if not person_photo:
        return
    for entry in open_burst_entries(state, name, first, last, cooldown):
        entry["passage_delivered"] = True


def alert_gate(state, name, cooldown, now):
    """Build (can_alert, on_alert) for one camera at ``now``.

    Per-type cooldown: a confirmed detection (person/pet/tamper) is gated only by other
    confirmed alerts; bare motion is quieted by either a recent confirmed or motion alert.
    So motion never eats a real person, but a person does suppress a same-walk motion.

    The gate also compares camera event start times. Tapo can deliver several near-identical
    person events seconds apart, and a later one may only be processed minutes later after
    an SD follow-up. Wall-clock cooldown alone then expires even though the camera event is
    the same passage.

    ``on_alert`` also takes the delivered photo's ``score`` and the ``threshold`` it was
    held to; a photo that showed a person is stamped under :data:`PERSON_PHOTO` (send time
    for :func:`_sd_within_cooldown`, camera event start for the confirmed gate here, so a
    person event the camera reports minutes late is still the walk a motion photo
    already showed). Arming for a defer passes neither.
    """
    def key_for(etype):
        # A vehicle alert has a cooldown of its own so it can never eat a person alert.
        return etype if etype in ("motion", "vehicle") else "confirmed"

    def event_start(event):
        if not isinstance(event, dict):
            return None
        try:
            return float(event.get("start_time"))
        except (TypeError, ValueError):
            return None

    def event_time_allowed(keys, event):
        start = event_start(event)
        if start is None:
            return True
        for key in keys:
            last_start = state.last_event_start.get((name, key))
            if last_start is not None and abs(start - last_start) < cooldown:
                return False
        return True

    def can_alert(etype, event=None):
        confirmed_ts = state.last_alert.get((name, "confirmed"))
        if etype == "vehicle":
            # Its own cooldown, and also quiet while a person alert of this passage
            # is cooling down: one visit never sends a person and a vehicle photo.
            vehicle_ts = state.last_alert.get((name, "vehicle"))
            return (notify.should_send_alert(vehicle_ts, now, cooldown)
                    and notify.should_send_alert(confirmed_ts, now, cooldown)
                    and event_time_allowed(("vehicle", "confirmed"), event))
        if etype != "motion":
            # PERSON_PHOTO: a motion photo that showed the person is this passage's alert
            # too, so a confirmed event of the same walk the camera reports late is not.
            return (notify.should_send_alert(confirmed_ts, now, cooldown)
                    and event_time_allowed(("confirmed", PERSON_PHOTO), event))
        motion_ts = state.last_alert.get((name, "motion"))
        recent = [t for t in (confirmed_ts, motion_ts) if t is not None]
        return (notify.should_send_alert(max(recent) if recent else None, now, cooldown)
                and event_time_allowed(("confirmed", "motion"), event))

    def on_alert(etype, event=None, *, score=None, threshold=None):
        key = key_for(etype)
        state.last_alert[(name, key)] = now
        start = event_start(event)
        if photo_had_person(score, threshold):
            state.last_alert[(name, PERSON_PHOTO)] = now
            if start is not None:
                state.last_event_start[(name, PERSON_PHOTO)] = start
        if start is not None:
            state.last_event_start[(name, key)] = start

    return can_alert, on_alert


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


def _widen_to_scene_ratio(cw, ch, w, h, widen_frac, min_ratio):
    """Widen only a vertical sliver to the minimum useful aspect ratio. Pure.

    Sizing each axis on its own can yield a vertical sliver — which Telegram shows as a
    strip and :func:`_reduced` never resamples, because it is already narrower than the
    delivery width. A standing person is naturally taller than the scene, however, so
    forcing every portrait crop to the scene ratio throws away too much of the zoom.

    Widen only until ``min_ratio`` is reached, and never beyond ``widen_frac`` of the
    frame. Narrowing is never an option: it would cut the subject's own box.
    """
    want = ch * min_ratio
    if cw >= want:
        return cw                                   # already wide enough
    return max(cw, min(want, widen_frac * w, float(w)))


def compute_crop(box, w, h, pad=0.4, min_frac=0.22, skip_frac=0.55,
                 widen_frac=0.60, min_ratio=2 / 3):
    """Padded, clamped integer crop rect ``(x, y, cw, ch)`` around a person box, or None.

    Returns None when the subject already fills >= ``skip_frac`` of the frame (nothing to
    zoom to). Otherwise pads the box by ``pad`` on each side, enforces a minimum size
    (``min_frac`` of the frame) so a distant, tiny box still yields a readable photo with
    context rather than a postage stamp, and widens a too-tall result towards the scene
    ratio (see :func:`_widen_to_scene_ratio`). Pure.

    The rect is centred on the box where the frame allows it, and clamped inside the frame
    otherwise — a subject standing at the edge of the scene sits at the edge of its crop,
    which is the best any rect containing it can do.
    """
    if w <= 0 or h <= 0:
        return None
    try:
        x1, y1, x2, y2 = (float(v) for v in box)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in (x1, y1, x2, y2)):
        return None
    # YOLO boxes can overshoot an input edge, particularly on a tiled inference pass.
    # Measure and centre the crop on their visible part; an entirely off-frame result is
    # not a useful subject crop.
    x1, x2 = max(0.0, x1), min(float(w), x2)
    y1, y2 = max(0.0, y1), min(float(h), y2)
    bw, bh = x2 - x1, y2 - y1
    if bw <= 0 or bh <= 0:
        return None
    if bw * bh >= skip_frac * w * h:
        return None
    cw = min(max(bw * (1 + 2 * pad), min_frac * w), float(w))
    ch = min(max(bh * (1 + 2 * pad), min_frac * h), float(h))
    cw = _widen_to_scene_ratio(cw, ch, w, h, widen_frac, min_ratio)
    ccx, ccy = (x1 + x2) / 2, (y1 + y2) / 2
    x = min(max(0.0, ccx - cw / 2), w - cw)
    y = min(max(0.0, ccy - ch / 2), h - ch)
    return (round(x), round(y), round(cw), round(ch))


def _run_ffmpeg(argv, timeout=20):  # pragma: no cover - subprocess I/O
    """Run one silent ffmpeg conversion, raising on failure. The single place to add
    logging or flags for every still-image transform the daemon makes."""
    subprocess.run(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   timeout=timeout, check=True)


def _run_crop_ffmpeg(image, out_path, rect):
    x, y, cw, ch = rect
    _run_ffmpeg(["ffmpeg", "-y", "-i", image, "-vf", f"crop={cw}:{ch}:{x}:{y}",
                 "-q:v", "2", out_path])


_SCORE_RESULTS: "collections.OrderedDict" = collections.OrderedDict()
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


def crop_for_subject(cfg, image, out_dir, secrets=None, score_result=None, run_ffmpeg=None,
                     source=None, source_width=None, source_height=None, etype=None):
    """Crop ``image`` to the detected person (a zoom) for ``crop_to_subject`` cameras.

    Re-scores the chosen frame with tiling to get the person box + frame dims, then
    ffmpeg-crops to a padded box. Returns the crop path, or ``image`` unchanged when
    cropping is off, there is no box, the subject already fills the frame, or ffmpeg fails
    — the alert always goes out with *some* image.

    ``source`` (with its ``source_width``) crops a higher-resolution copy of the same
    frame instead of the scored one, scaling the rect into its coordinate space. Scoring
    stays on the small frame: the service resizes to its input size regardless, so a 4K
    frame buys no accuracy and costs the *shared* scorer 2-3x per request. Only the crop
    needs the pixels. Both frames come from one grab, so there is no time skew between
    where the subject was scored and where it is cropped.

    ``source_height`` bounds the scaled rect. Without it the rect is clamped against a
    height inferred from the scale factor, which is right whenever the aspect ratio is
    preserved — but the real value is preferred, because a rotated or letterboxed stream
    breaks that assumption and an overflowing rect costs the alert its zoom.
    """
    if not getattr(cfg, "crop_to_subject", False) or not cfg.scorer.url:
        return image
    result = score_result
    if result is None:
        result = scorer.score(cfg.scorer, image, timeout=cfg.scorer.timeout,
                                    tiles=cfg.scorer.tiles,
                                    source_id=scorer.source_id_for_camera(cfg.name),
                                    ignore_zones=scorer.zones_for_lens(
                                        cfg.scorer, snapshot.frame_lens(image)),
                                    max_person_box=cfg.scorer.max_person_box,
                                    ignore_boxes=cfg.scorer.ignore_boxes,
                                    ignore_boxes_mode=cfg.scorer.ignore_boxes_mode,
                                    alert_zones=cfg.scorer.alert_zones,
                                    alert_zones_mode=cfg.scorer.alert_zones_mode)
    if not result:
        return image
    vboxes = result.get("vehicle_boxes") or []
    if etype == "vehicle":
        # A vehicle alert zooms on the car even when the same frame also holds
        # a person; the person alert is a separate message with its own crop.
        # vehicle_scores is parallel to vehicle_boxes: crop to the best-scoring car.
        box = None
        scores = result.get("vehicle_scores") or []

        def _score_at(i):
            try:
                return float(scores[i]) if i < len(scores) else 0.0
            except (TypeError, ValueError):
                return 0.0

        try:
            if vboxes:
                best = vboxes[max(range(len(vboxes)), key=_score_at)]
                box = [float(v) for v in best]
        except (TypeError, ValueError):
            box = None
    else:
        # Person alerts (and callers without an explicit etype) only use the
        # person box. Without one the full frame is the honest photo.
        box = scorer.subject_box(result)
    w, h = result.get("w"), result.get("h")
    if not box or not w or not h:
        return image
    rect = compute_crop(box, w, h, min_frac=getattr(cfg, "crop_min_frac", 0.22))
    if rect is None:
        return image
    crop_target = image
    if source and source_width and w and h:
        factor_x = source_width / w
        factor_y = (source_height / h) if source_height else factor_x
        if factor_x >= 1 and factor_y >= 1 and (factor_x > 1 or factor_y > 1):
            x, cw = (round(v * factor_x) for v in (rect[0], rect[2]))
            y, ch = (round(v * factor_y) for v in (rect[1], rect[3]))
            max_w, max_h = source_width, source_height or round(h * factor_y)
            cw, ch = min(cw, max_w), min(ch, max_h)
            x = min(max(0, x), max_w - cw)
            y = min(max(0, y), max_h - ch)
            rect = (x, y, cw, ch)
            crop_target = source
    out_path = _unique_jpg(out_dir, "crop_")
    try:
        (run_ffmpeg or _run_crop_ffmpeg)(crop_target, out_path, rect)
    except Exception:  # noqa: BLE001 - ffmpeg runner may raise anything; fall back to the uncropped image
        log.debug("crop_to_subject: ffmpeg failed for %s", crop_target, exc_info=True)
        _safe_unlink(out_path)
        return image
    if os.path.exists(out_path) and os.path.getsize(out_path) > 0:
        log.info("crop_to_subject %s: zoomed to %s", cfg.name, rect)
        return out_path
    _safe_unlink(out_path)
    return image


def _unique_jpg(out_dir, prefix):
    """A fresh, collision-free ``.jpg`` path (created empty) in ``out_dir``.

    Millisecond-stamped names collided between threads; ``mkstemp`` cannot. Without an
    ``out_dir`` the process temp dir is used, never a hard-coded ``/tmp``. The caller
    unlinks it when the render fails.
    """
    fd, path = tempfile.mkstemp(prefix=prefix, suffix=".jpg", dir=out_dir or None)
    os.close(fd)
    return path


def _run_downscale(src, out_path):
    _run_ffmpeg(snapshot.downscale_args(src, out_path))


def _reduced(src, out_dir, run=None, width=None):
    """Downscaled copy of ``src`` for delivery, or None if it is not needed or failed.

    A crop is usually already narrower than the delivery width; scaling it up adds no
    detail and only inflates the upload, so an image that is small enough is left alone.
    ``width`` skips the probe for a caller that already measured it.
    """
    if width is None:
        width = snapshot.image_width(src)
    if width and width <= snapshot.DELIVERY_WIDTH:
        return None
    out_path = _unique_jpg(out_dir, "small_")
    try:
        (run or _run_downscale)(src, out_path)
    except Exception:  # noqa: BLE001 - ffmpeg runner may raise anything; deliver the original image
        log.debug("downscale failed for %s", src, exc_info=True)
        _safe_unlink(out_path)
        return None
    if os.path.exists(out_path) and os.path.getsize(out_path) > 0:
        return out_path
    _safe_unlink(out_path)
    return None


def _archive_copy(image, out_dir):
    """Reduced copy of the native frame ``image`` was cropped from, or None. Best effort.

    The sent log would otherwise keep the delivery-width frame, too coarse to judge a
    small person's crop afterwards. A 4K original is cut to :data:`snapshot.ARCHIVE_WIDTH`
    at a lighter JPEG quality so the retention budget (days of alerts) stays small.
    """
    native = getattr(image, "native", None)
    if not native:
        return None
    out_path = _unique_jpg(out_dir, "archive_")
    try:
        _run_ffmpeg(snapshot.archive_args(native, out_path))
    except Exception:  # noqa: BLE001 - ffmpeg runner may raise anything; archive copy is optional
        log.debug("archive copy failed for %s", native, exc_info=True)
        _safe_unlink(out_path)
        return None
    if os.path.exists(out_path) and os.path.getsize(out_path) > 0:
        return out_path
    _safe_unlink(out_path)
    return None


def send_alert_photo(cfg, secrets, image, caption, downscale=None, score=None,
                     incident=None, send_path=None, etype=None):
    """Deliver one alert frame (:func:`_deliver_alert_photo`) and tell the MQTT bridge.

    Every alert path funnels through here, so this is where the bridge learns of an alert:
    only a delivered (or, for a collect-only camera, recorded) one, and after the fact,
    so MQTT can never delay or change a Telegram send. Without the ``mqtt:`` block the
    hook is a no-op.

    The same funnel feeds the opt-in outbox (:func:`_note_outbox`): a failed real send is
    kept on disk for a late delivery, and a delivered incident clears any copy an earlier
    failure left there. ``etype`` (the camera's event type) tells the bridge a vehicle
    alert from a person one, and the outbox falls back to it when the frame could not be
    scored.
    """
    notify.clear_last_message_id()
    ok = _deliver_alert_photo(cfg, secrets, image, caption, downscale=downscale, score=score,
                              incident=incident, send_path=send_path, etype=etype)
    if ok:
        mqtt.note_alert(cfg.name, image=image, score=score, etype=etype)
        # Only a photo Telegram really took has an id: collect-only sends none.
        _clips.note_alert(cfg, incident, message_id=notify.last_message_id(),
                          caption=caption, now=_time.time())
    _note_outbox(cfg, ok, image=image, caption=caption, score=score, incident=incident,
                 send_path=send_path, etype=etype)
    return ok


# Clips waiting for their card window (``clip_video``); inert while no camera opts in.
# Module-level like the outbox: send_alert_photo sees the camera, not the daemon state.
_clips = alertclip.ClipQueue()


# The opt-in outbox (``outbox:`` block), or None when off — the default. Module-level for
# the same reason as _app_silenced: send_alert_photo sees the camera, not the daemon state.
_outbox: outbox.Outbox | None = None


def outbox_default_dir(env=None, home=None):
    """``outbox/`` beside the health state file (same env/XDG resolution)."""
    return os.path.join(os.path.dirname(health.default_state_path(env, home)), "outbox")


def configure_outbox(app, env=None, home=None):
    """Build :data:`_outbox` from ``app.outbox``; None (and nothing on disk) when off."""
    global _outbox
    cfg = app.outbox
    if not cfg.enabled:
        _outbox = None
        return None
    _outbox = outbox.Outbox(cfg.dir or outbox_default_dir(env, home),
                            max_age=cfg.max_age, max_entries=cfg.max_entries,
                            max_bytes=cfg.max_bytes,
                            max_photos=cfg.max_photos, summary=cfg.summary,
                            lang=cfg.lang)
    _outbox.sweep(_time.time())
    _outbox._enforce_cap()  # apply a newly lowered limit to entries from an older run
    waiting = len(_outbox.entries())
    log.info("outbox enabled: %s (%d undelivered alert(s) waiting)", _outbox.dir, waiting)
    if not _review_log_configured(env):
        log.warning("outbox: %s is unset, so late alerts that are not sent to the phone "
                    "(no person, past the photo cap, refused) are counted and discarded",
                    sentlog.ENV_REVIEW_DIR)
    return _outbox


def _review_log_configured(env=None):
    env = os.environ if env is None else env
    return bool((env.get(sentlog.ENV_REVIEW_DIR) or "").strip())


def resolve_outbox(cfg, event, why):
    """Tell the outbox a path decided this incident must not go out. Never raises.

    Without it, an alert whose live send failed and whose SD follow-up then deliberately
    dropped it (same passage already alerted, no subject on the card, ...) would be
    revived by the outbox hours later.
    """
    box = _outbox
    if box is None:
        return
    try:
        box.resolve(incident.incident_id(cfg.name, event), why=why)
    except Exception:  # noqa: BLE001 - bookkeeping must never break a decision path
        log.debug("outbox: resolve failed for %s", cfg.name, exc_info=True)


def _note_outbox(cfg, ok, *, image, caption, score, incident, send_path, etype):
    """Keep a failed real send in the outbox, or clear a delivered incident. Never raises.

    A collect-only or app-silenced camera is never captured: it reports success anyway,
    and a failure there means the frame itself was unreadable.
    """
    box = _outbox
    if box is None:
        return
    try:
        now = _time.time()
        app_silenced = cfg.follow_app_notifications and cfg.name in _app_silenced
        real_send = cfg.telegram_alerts and not app_silenced
        if ok:
            box.resolve(incident)
            if real_send:           # a recorded-only "success" says nothing about Telegram
                box.note_delivered(now)
            return
        if not real_send:
            return
        box.capture(camera=cfg.name, image=image, caption=caption, failed_at=now,
                    incident=incident, etype=etype, score=score, send_path=send_path)
    except Exception:  # noqa: BLE001 - the outbox must never break an alert path
        log.warning("outbox: bookkeeping failed for %s", cfg.name, exc_info=True)


def _night_at(ts):
    """The astral night gate at a past moment (``scheduling.is_night`` for that time)."""
    return scheduling.is_night(datetime.fromtimestamp(ts).astimezone())


def _entry_score(entry):
    """An outbox entry's stored score as the SubjectScore the send path expects."""
    if not entry.score:
        return None
    return scorer.SubjectScore(entry.score.get("person", 0.0), entry.score.get("animal", 0.0),
                               entry.score.get("persons"))


def outbox_pass(app, state, *, now, secrets, box=None, probe=None, score_for_fn=None,
                night_at=None):
    """Drain the opt-in outbox once Telegram answers again (:func:`outbox.drain`).

    A no-op without the ``outbox:`` block, and a single directory listing while it is
    empty. ``app`` is the configuration as loaded, not the tick's night-adjusted copy:
    an entry is judged by the threshold of *its* event time, and a person at 02:00 does
    not become a day-threshold question because the link came back at 10:00.

    Incidents an in-memory retry (SD follow-up, hub retry) still holds are left to it,
    and late photos go straight to :func:`_deliver_alert_photo` — the sent log gets them
    with ``path=outbox``, but no cooldown is armed, so a late photo never silences a
    fresh live alert. Collaborators are injectable for testing.
    """
    box = _outbox if box is None else box
    if box is None or not box.has_entries():
        return None
    token, chat = secrets.get("telegram_token"), secrets.get("telegram_chat")
    if not token or not chat:
        return None
    probe = probe or (lambda: notify.telegram_reachable(token))
    score_for_fn = score_for_fn or score_for
    night_at = night_at or _night_at
    cfg_by_name = {c.name: c for c in app.cameras}
    busy = {incident.incident_id(e.get("camera"), e.get("event")) for e in state.pending_sd}
    busy |= {incident.incident_id(e.get("camera"), {"start_time": e.get("start_time")})
             for e in state.pending_hub}
    busy.discard(None)

    def threshold_for(camera, ts):
        cfg = cfg_by_name[camera]
        return scorer_threshold(cfg, night_at(ts)) if cfg.scorer.url else None

    def send_photo(entry, caption):
        return _deliver_alert_photo(cfg_by_name[entry.camera], secrets, entry.image, caption,
                                    score=_entry_score(entry), incident=entry.incident,
                                    send_path="outbox", etype=entry.etype)

    def archive_review(entry, meta):
        sentlog.archive_review_if_configured(entry.image, meta, now=now)

    try:
        report = outbox.drain(
            box, now=now, known_cameras=set(cfg_by_name),
            send_text=lambda text: notify.send_text(token, chat, text),
            send_photo=send_photo, archive_review=archive_review,
            score_for=lambda camera: score_for_fn(cfg_by_name[camera]),
            threshold_for=threshold_for, probe=probe, busy=busy,
            review_enabled=_review_log_configured())
    except Exception:  # noqa: BLE001 - a late delivery must never cost the live tick
        log.warning("outbox drain failed; entries kept for the next tick", exc_info=True)
        return None
    if report["sent"] or report["reviewed"] or report["dropped"] or report["failed"]:
        log.info("outbox drain: %d sent, %d to the review log, %d undeliverable, "
                 "%d dropped%s%s", report["sent"], report["reviewed"], report["failed"],
                 report["dropped"], " (stopped on a failed send)" if report["stopped"] else "",
                 " (tick budget used, continuing)" if report["budget"] else "")
    return report


def _deliver_alert_photo(cfg, secrets, image, caption, downscale=None, score=None,
                         incident=None, send_path=None, etype=None):
    """Send one alert frame: the zoom goes to Telegram, the whole scene to the sent log.

    ``crop_to_subject`` cameras push a close-up, which is what the user wants to look at
    but useless for reviewing a false positive later — a cropped empty yard is just a
    blurry patch. So the archive keeps the frame as it was before cropping.

    ``image`` is already at delivery width. When it carries a native original (see
    :class:`snapshot.Frame`) the crop is taken from that instead, so the zoom keeps the
    camera's detail while everything sent stays small. No config flag is read here: the
    frame either brought the detail along or it did not.

    ``incident`` and ``send_path`` (the delivery path, :data:`sentlog.SEND_PATHS`) go to
    the sent-log index with the frame.
    """
    token, chat = secrets["telegram_token"], secrets["telegram_chat"]
    app_silenced = cfg.follow_app_notifications and cfg.name in _app_silenced
    if not cfg.telegram_alerts or app_silenced:
        # Data collection only: keep the record a real send leaves and report success, so
        # cooldowns, audits and the incident statistics stay what they would be live.
        try:
            with open(image, "rb") as fh:
                frame = fh.read()
        except OSError:
            return False
        sentlog.archive_if_configured(frame, caption, camera=cfg.name, score=score,
                                      incident=incident, send_path=send_path)
        log.info("alert recorded, not sent (%s) for %s",
                 "telegram_alerts off" if not cfg.telegram_alerts
                 else "Tapo app notifications off", cfg.name)
        return True
    companion = getattr(image, "companion", None)
    if companion:
        # Lens album: both frames, whole (a subject crop would show one lens's person),
        # as one message. A refused album falls back to the single photo below, so the
        # alert is never lost to the album.
        if notify.send_album(token, chat, [image, companion[0]], caption, camera=cfg.name,
                             scores=[score, companion[2]], incident=incident,
                             send_path=send_path):
            return True
        log.warning("lens album for %s not delivered; sending the single photo", cfg.name)
        both, single = snapshot.album_lens(image), snapshot.frame_lens(image)
        if both and single and f"· {both} lenses" in caption:
            caption = caption.replace(f"· {both} lenses", f"· {single} lens")
    out_dir = os.path.dirname(image)
    if score is None:
        # No score means the scorer was unavailable and the frame passed through. A crop
        # would re-score it and zoom on whatever low-confidence box turned up, which is
        # not what the sampler decided to send: keep the whole frame.
        cropped = image
    else:
        cropped = crop_for_subject(cfg, image, out_dir, secrets,
                                   score_result=_recall_score_result(cfg.name, image),
                                   source=getattr(image, "native", None),
                                   source_width=getattr(image, "native_width", None),
                                   source_height=getattr(image, "native_height", None),
                                   etype=etype)
    crop_temp = cropped if cropped != image else None      # crop_for_subject has no None
    if crop_temp and not getattr(image, "native", None) and _crop_too_small(
            cfg, crop_temp, floor=getattr(cfg, "crop_min_px_delivery", 0)):
        # Cut from the delivery-width frame (an SD clip has no native grab), a distant
        # subject leaves ~150 px that Telegram blows up into mush and no larger source to
        # fall back on: the whole frame is the alert and the zoom is dropped.
        log.info("crop_to_subject %s: crop narrower than crop_min_px_delivery; "
                 "sending the whole frame", cfg.name)
        _safe_unlink(crop_temp)
        cropped, crop_temp = image, None
    if crop_temp and getattr(image, "native", None) and _crop_too_small(cfg, crop_temp):
        # A few hundred source pixels upscaled for delivery is mush the reader cannot
        # judge: the whole frame is the alert, the crop only rides along as a second photo.
        # Only a crop cut from the native grab is measured in source pixels; one cut from
        # the delivery-width frame is always a few hundred px wide and keeps the old zoom.
        try:
            ok = notify.send_photo(token, chat, image, caption, camera=cfg.name, score=score,
                                   incident=incident, send_path=send_path)
            if ok:
                notify.send_photo(token, chat, crop_temp, "🔍 zoom", archive=False,
                                  record_id=False)
            return ok
        finally:
            _safe_unlink(crop_temp)
    small_crop = _reduced(cropped, out_dir, downscale) if crop_temp else None
    to_send = small_crop or cropped
    # The crop was cut from the native frame: keep a reduced copy of that, not the
    # delivery-width one, so a tiny crop can be reviewed against the whole scene.
    archive_copy = _archive_copy(image, out_dir) if crop_temp else None
    try:
        if to_send == image:        # nothing replaced the frame, nothing extra to archive
            return notify.send_photo(token, chat, to_send, caption,
                                     camera=cfg.name, score=score, incident=incident,
                                     send_path=send_path)
        return notify.send_photo(token, chat, to_send, caption,
                                 archive_path=archive_copy or image,
                                 camera=cfg.name, score=score, incident=incident,
                                 send_path=send_path)
    finally:
        for temp in (small_crop, crop_temp, archive_copy):
            _safe_unlink(temp)


def _crop_too_small(cfg, crop, floor=None):
    """Whether the crop is narrower than ``floor`` px (default ``crop_min_px``; 0 = never)."""
    if floor is None:
        floor = getattr(cfg, "crop_min_px", 0)
    if not floor:
        return False
    width = snapshot.image_width(crop)
    return bool(width) and width < floor


def _caption_describe(cfg, groq_key, images, vision=None):
    """Caption-only Groq for already-approved frame(s); never blocks a send.

    ``images`` may be a single path or a chronological sequence — a sequence lets the
    caption describe movement and direction across the event, not one frozen pose.
    """
    if not cfg.enrich.groq:
        return ""
    desc = enrich.groq_describe(groq_key, images, **(vision or {}))
    return "" if notify.is_empty_scene(desc) else desc


def sd_followup_spans(cfg, event, etype):
    """Return the initial and maximum SD windows for a follow-up."""
    full_span = sdclip.event_span(event, cap=cfg.sd_span_cap)
    if etype != "motion" or not cfg.sd_motion:
        return full_span, full_span
    first_cap = cfg.sd_motion_span_cap
    if first_cap is None:
        first_cap = min(cfg.sd_span_cap or sdclip.SD_SPAN_CAP, sdclip.SD_SPAN_CAP)
    if cfg.sd_span_cap is not None:
        first_cap = min(first_cap, cfg.sd_span_cap)

    return sdclip.event_span(event, cap=first_cap), full_span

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

        can_alert, gate_on_alert = alert_gate(state, name, cooldown, now)
        # What the live pass's last arming said about its photo: the delivery's observe
        # call right after it reads whether that photo showed a person.
        live_armed: dict = {}

        def on_alert(etype, event=None, *, score=None, threshold=None,
                     _raw=gate_on_alert, _armed=live_armed):
            _armed["person_photo"] = photo_had_person(score, threshold)
            _raw(etype, event, score=score, threshold=threshold)

        def open_burst(event, _name=name, _cfg=cfg):
            # The camera's switch, not only the entry's stamp: queued entries persist, and
            # turning the switch off must end the exception at once.
            if not keeps_sampling(_cfg):
                return False
            start = _start_of(event)
            return bool(open_burst_entries(state, _name, start, start, cooldown))

        def defer(event, etype, live_sent, keep_sampling=False, _name=name, _cfg=cfg,
                  _source=cfg.snapshot_source):
            key = "motion" if etype == "motion" else "confirmed"
            first_span, full_span = sd_followup_spans(_cfg, event, etype)
            try:
                start = float(event.get("start_time"))
            except (TypeError, ValueError):
                start = None
            for pending in state.pending_sd:
                if pending["camera"] != _name:
                    continue
                pending_key = "motion" if pending["etype"] == "motion" else "confirmed"
                if pending_key != key:
                    continue
                if key == "motion":
                    log.info("drop %s: SD follow-up already pending for %s", etype, _name)
                    return False
                try:
                    pending_start = float(pending["event"].get("start_time"))
                except (TypeError, ValueError):
                    pending_start = None
                if start is not None and pending_start is not None:
                    if abs(start - pending_start) < cooldown:
                        log.info("drop %s: duplicate SD follow-up already pending for %s", etype, _name)
                        return False
                elif pending["etype"] == etype:
                    log.info("drop %s: SD follow-up already pending for %s", etype, _name)
                    return False
            # A local recording is cheap to read twice, so it gets an early first look
            # at the event's opening seconds. The SD card (a slow download behind
            # pytapo's freshness guard) does so only when the camera opts in
            # (sd_early_look): its look is shorter, from the aligned segment start.
            if _source == "recording":
                early = recclip.early_span(first_span, _cfg.recording_early_span)
            elif _cfg.sd_early_look:
                early = sdclip.card_early_span(first_span, _cfg.sd_early_span)
            else:
                early = None
            entry = {
                "camera": _name,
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
                                                      _cfg.recording_ready_margin)
                             if _source == "recording"
                             else sdclip.fresh_delay(early or first_span,
                                                     guard=_cfg.sd_fresh_guard)),
                "live_sent": live_sent,
            }
            if key == "confirmed":
                # The live pass armed the cooldown for this defer just before queuing
                # it; a later arming is a delivery (see _sd_within_cooldown).
                entry["armed_at"] = state.last_alert.get((_name, key))
                if keep_sampling:
                    # sampler.keep_sampling_on_defer: the burst stays open; a person
                    # photo of it may pass the cooldown and then marks this entry
                    # (open_burst_entries, note_passage_delivered).
                    entry["keep_sampling"] = True
            if early:
                entry["rest_span"] = first_span     # read the remainder if the look is empty
            state.pending_sd.append(entry)
            return True
        # A lastalarm camera has no SD card: live frame only, never an SD follow-up.
        defer_fn = defer if (cfg.sd_snapshot and not (lastalarm or pushed)) else None
        raw_snapshot = snapshot_for(cfg)
        raw_score = score_for(cfg)

        def observe_latency(operation, seconds, _name=name):
            if not (app.reliability.enabled and app.reliability.latency_metrics):
                return
            bucket = state.latency.setdefault(_name, {})
            reliability.observe_latency(bucket, operation, seconds)

        def timed_snapshot(camera, event, _raw=raw_snapshot):
            started = _time.monotonic()
            try:
                return _raw(camera, event)
            finally:
                observe_latency("snapshot", _time.monotonic() - started)

        # Scores the lens pick already measured, by frame path: the pick scored the frame
        # it kept, so the live pass takes that answer instead of asking again.
        lens_scores: dict = {}

        def timed_score(image, _raw=raw_score, _known=lens_scores):
            if image in _known:
                return _known.pop(image)
            started = _time.monotonic()
            try:
                return _raw(image) if _raw is not None else None
            finally:
                observe_latency("scorer", _time.monotonic() - started)

        score = timed_score if raw_score is not None else None
        profile = detection.event_profile(getattr(cfg, "event_profile", None))
        live_snapshot: Callable[..., Any] = timed_snapshot
        if (getattr(cfg, "lens_pick_stream", None) and raw_score is not None
                and profile.pt_channel is not None):
            raw_second = lens_snapshot_for(cfg)

            def lens_pick_snapshot(camera, event, _first=timed_snapshot, _raw=raw_second,
                                   _cfg=cfg, _pt=profile.pt_channel, _score=raw_score,
                                   _known=lens_scores):
                first = _first(camera, event)
                if _pt not in detection.event_channels(event):
                    return first
                started = _time.monotonic()
                try:
                    second = _raw(camera, event)
                finally:
                    observe_latency("snapshot", _time.monotonic() - started)
                image, s = pick_lens_frame(_cfg, first, second, _score)
                if image and s is not None:
                    _known[image] = s
                return image

            live_snapshot = lens_pick_snapshot
        seen_kw = {}
        if profile.pt_channel is not None:
            def event_seen(event, _cfg=cfg):
                note_lens_event(state, _cfg, event)
            seen_kw["event_seen"] = event_seen

        corroborate = None
        if cfg.sampler.enabled and cfg.scorer.motion_send_threshold is not None:
            def corroborate(event, s, _name=name, _cfg=cfg):
                g = sampler.ensure_group(state.groups, _name, event, "motion", now, _cfg.sampler)
                if _cfg.scorer.person_bit_skips_hold and sampler.is_pir_backed(event):
                    # Bit 5 is the camera's person class (alarm code 6): such events reach
                    # the person threshold about as often as AI-person ones (43-80 % vs
                    # 59-79 % on three cameras), and a replay of their journals found the
                    # hold only delaying or losing them, never catching a false alarm.
                    return "drop" if s < _cfg.scorer.threshold else "send"
                return sampler.corroborate_motion(
                    g, s, _cfg.scorer.threshold, _cfg.scorer.motion_send_threshold)

        def observe(event, etype, sent, delivered=False, _name=name, _cfg=cfg,
                    _armed=live_armed):
            if delivered:
                # The live send armed the gate (live_on_alert) just before this call.
                start = _start_of(event)
                note_passage_delivered(state, _name, start, start, cooldown=cooldown,
                                       person_photo=_armed.pop("person_photo", False))
                state.scene_coordinator.record_delivery(
                    _cfg.coordinator.group, _name, etype, event, now,
                    window=_cfg.coordinator.scene_window,
                )
                scene_event = state.scene_coordinator.scene_event(
                    _cfg.coordinator.group, event.get("start_time"),
                    window=_cfg.coordinator.scene_window,
                    camera_order=_cfg.coordinator.camera_order,
                )
                if scene_event is not None and state.event_ledger is not None:
                    state.event_ledger.record_scene_event(
                        group=scene_event.group, event_at=scene_event.event_at,
                        lead_camera=scene_event.lead_camera,
                        follow_camera=scene_event.follow_camera,
                        delta_seconds=scene_event.delta_seconds,
                        direction=scene_event.direction,
                    )
            if _cfg.sampler.enabled:
                sampler.observe_event(state.groups, _name, event, etype, sent, now,
                                      _cfg.sampler, delivered=delivered)

        def scene_alert(etype, event, _name=name, _cfg=cfg):
            return state.scene_coordinator.allows(
                _cfg.coordinator.group, _name, etype, event, now,
                window=_cfg.coordinator.scene_window,
            )

        def hold_archive(image, etype, s, event=None, _name=name):
            path = sentlog.archive_review_if_configured(
                image, sentlog.review_meta(_name, "hold", etype, s, event))
            g = state.groups.get(_name)
            if g is not None:
                # Remembered so the sampler's expiry can tell "no second frame ever came"
                # from "a pan_limit recall yanked the subject out of view mid-wait", and
                # still has a frame to send when the hold expiry policy says so.
                sampler.remember_held_frame(g, path, s, now,
                                            lens=snapshot.frame_lens(image))
            return path

        def burst_sent(_name=name, _cfg=cfg):
            # Only a real delivery suppresses a follow-up: "sent" also means "queued for
            # SD" or "Telegram refused it", and dropping a confirmed person on either
            # would lose it for good.
            g = state.groups.get(_name)
            return bool(g and g.get("delivered")
                        and (now - g["last_event_at"]) <= _cfg.sampler.group_gap)

        # The private capture is keyword-only on purpose: monitor._health_observe calls
        # its observer as observe(ok, error) and falls back to observe(ok) on TypeError,
        # so a capture sitting in the second positional slot silently swallows `error`
        # and files every observation under it instead of under the camera.
        def poll_observe(ok, error=None, *, _name=name):
            state.events_reachable[_name] = bool(ok)
            if ok:
                # An alerted episode keeps its start until the watchdog has sent the
                # "restored" notice, which reports the episode's length from it.
                if not state.event_alerted.get(_name):
                    state.event_fail_since.pop(_name, None)
                state.event_error.pop(_name, None)
            else:
                state.event_fail_since.setdefault(_name, now)
                if error is not None:
                    detail = type(error).__name__
                    text = str(error).replace("\n", " ").strip()
                    state.event_error[_name] = f"{detail}: {text[:160]}" if text else detail

        def media_observe(ok, error=None, *, _name=name):
            state.rtsp_reachable[_name] = bool(ok)

        def send_alert(image, caption, score, incident=None, send_path="live", etype=None,
                       _cfg=cfg):
            # The live pass takes the same crop+archive route as the sampler and the SD
            # follow-up: a zoom to Telegram, the whole scene to the sent log.
            started = _time.monotonic()
            try:
                if (state.scene_coordinator is not None and getattr(_cfg, "coordinator", None)
                        and _cfg.coordinator.group):
                    state.scene_coordinator.record_candidate(
                        _cfg.coordinator.group, _cfg.name, image, score, captured_at=now,
                        window=_cfg.coordinator.scene_window,
                    )
                return send_alert_photo(_cfg, secrets, image, caption, score=score,
                                        incident=incident, send_path=send_path,
                                        etype=etype)
            finally:
                observe_latency("telegram", _time.monotonic() - started)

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
        if dark_only and not scheduling.is_night(datetime.fromtimestamp(now),
                                                 location=app.location):
            return "daylight"
        hold = _LAMP_WET.get(cfg.name) if wet else None
        if hold is not None and hold.held(now, cfg.weather.clear_delay):
            return "rain, snow or fog"
        return None
    return veto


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


def _drop_job_dirs(paths):
    """Remove the (now empty) ``sdjob_*`` dirs the given frames lived in. Never raises."""
    for path in paths:
        parent = os.path.dirname(str(path))
        if os.path.basename(parent).startswith(sdworker.JOB_DIR_PREFIX):
            try:
                os.rmdir(parent)
            except OSError:
                pass          # not empty (a frame kept for a retry) or already gone


def _discard_job_frame(path):
    """Delete a hub clip frame and, if it was the last file, the job dir it lived in."""
    _safe_unlink(path)
    _drop_job_dirs([path])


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
    temp = None
    try:
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, mode=0o700, exist_ok=True)
        fd, temp = tempfile.mkstemp(prefix=".hubcursor-", dir=directory, text=True)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"version": 1, "cursor": cursor}, fh, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temp, path)
        temp = None
        return True
    except (OSError, TypeError, ValueError) as exc:
        if logger is not None:
            logger.warning("hub cursor save failed: %s", exc)
        return False
    finally:
        if temp is not None:
            try:
                os.unlink(temp)
            except OSError:
                pass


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
            _, on_alert = alert_gate(state, cfg.name, app.alerts.cooldown, now)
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
            process_pending_hub(app, state, now=now, secrets=secrets)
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
        can_alert, on_alert = alert_gate(state, cfg.name, cooldown, now)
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
                                score=score, can_alert=can_alert, on_alert=on_alert,
                                secrets=secrets, time_str=time_str, now=now,
                                hold_unscored=holds_unscored(cfg, night))


def _deliver_hub_frames(cfg, state, clip, event, etype, image, clip_extra, *, score,
                       can_alert, on_alert, secrets, time_str, now, hold_unscored=False,
                       path="hubpoll"):
    """Score, gate and send the frame(s) a hub clip produced; queue a failed send for retry.

    Shared by the inline path and the clip worker, so a clip decided on either is judged
    identically. ``image`` is one path or a list; every frame not queued for a retry is
    deleted on the way out. Returns the caption of the delivered photo, else None.
    """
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
    can_alert, on_alert = alert_gate(state, cfg.name, app.alerts.cooldown, now)
    if ring:
        caption = _deliver_battery_ring(cfg, state, event, clip, frames, score=score,
                                        on_alert=on_alert, secrets=secrets,
                                        time_str=time_str, now=now)
    else:
        caption = _deliver_hub_frames(
            cfg, state, clip, event, "motion", frames, {}, score=score,
            can_alert=can_alert, on_alert=on_alert, secrets=secrets, time_str=time_str,
            now=now, hold_unscored=holds_unscored(cfg, night), path="batterywake")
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
    can_alert, on_alert = alert_gate(state, cfg.name, cooldown, now)
    _deliver_hub_frames(cfg, state, clip, event, "motion", image, clip_extra,
                        score=score_for(cfg), can_alert=can_alert, on_alert=on_alert,
                        secrets=secrets, time_str=time_str, now=now,
                        hold_unscored=holds_unscored(cfg, night))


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


class _Prescorer:
    """Scores frames as they are extracted; ``score`` then answers from the result.

    ``submit`` is the extractor's ``on_frame`` hook. ``score(frame)`` waits for that
    frame's request, or scores inline a frame that was never submitted, so it is a drop-in
    for the scorer it wraps, ``boxes`` included. ``close`` waits for requests still in
    flight; each is bounded by the scorer's own timeout.
    """

    def __init__(self, score, parallel=SCORE_PARALLEL):
        self._score = score
        self._pool = ThreadPoolExecutor(max_workers=parallel)
        self._pending = {}

        def result(frame):
            pending = self._pending.get(frame)
            if pending is None:
                return score(frame)
            answer = pending.result()
            if answer is None:
                # A failed prescore is not an answer to keep: asking again is a retry,
                # which must reach the scorer (it may have failed over meanwhile).
                self._pending.pop(frame, None)
            return answer

        result.boxes = getattr(score, "boxes", None)
        result.heights = getattr(score, "heights", None)
        self.score = result

    def submit(self, frame):
        self._pending[frame] = self._pool.submit(self._score, frame)

    def close(self):
        self._pool.shutdown(wait=True)


def _select_recording_frame(cfg, event, etype, frames, score, blur_score=None,
                            *, path="sd", keep_below=False, audit_extra=None,
                            pick="sharpest", vehicle_out=None, frame_detail=None):
    """Pick the sharpest subject from an already-extracted, bounded frame sequence.

    Whatever the pick, candidates smeared by the camera's own motion are set aside first
    (:func:`recclip.smeared_frames`, ``frame_detail`` overrides its measurement).

    ``pick="largest"`` instead takes the frame with the largest subject box among
    candidates not much blurrier than the sharpest (:func:`recclip.select_largest`);
    without a box for every candidate it stays with the sharpest. ``pick="tallest"`` ranks
    by box height and prefers boxes clear of the frame edge (:func:`recclip.select_tallest`).
    Missing blur measurements fall back to detection score. Frames are scored
    with bounded concurrency (:func:`_score_all`). Only a sequence the scorer answered for
    not at all passes through unscored (an outage); a frame that failed while others scored
    is retried once and otherwise left out of the decision. Hub callers keep the best rejected candidate
    so their normal threshold gate can audit the rejected clip once.

    ``vehicle_out``, when a list, collects ``(frame, vehicle_score)`` for every frame that
    :func:`monitor.vehicle_verdict` calls a vehicle (no person, vehicle opted in); the
    selection itself is unchanged.
    """
    blur_score = blur_score or recclip.blur_score
    above, below = [], []
    parallel = cfg.sd_score_parallel if path == "sd" else SCORE_PARALLEL
    scores = _score_all(score, frames, parallel)
    # The scorer answered for some frames: a frame that failed is a blip (a restart, a
    # failover switching mid-batch), not an outage. Give it one more try, and if it still
    # fails decide on the frames that did score instead of passing the clip through.
    scored_any = any(s is not None for s in scores)
    failed = [f for f, s in zip(frames, scores, strict=True) if s is None]
    if failed and scored_any:
        log.info("frame selection %s [%s]: rescoring %d frame(s) that failed while others "
                 "scored", cfg.name, path, len(failed))
        scores = [score(f) if s is None else s for f, s in zip(frames, scores, strict=True)]
    for frame, s in zip(frames, scores, strict=True):
        if s is None:
            monitor.audit_event(cfg, event, etype, path, "scorer_unavailable",
                                extra=audit_extra)
            if scored_any:
                continue
            return frame, s
        if vehicle_out is not None and monitor.vehicle_verdict(cfg, s):
            vehicle_out.append((frame, s.vehicle))
        if s >= cfg.scorer.threshold:
            above.append((frame, s))
        else:
            below.append((frame, s))
    if below and not keep_below:
        # One line per sequence: nine frames under the threshold are one decision.
        log.info("frame selection %s [%s]: %d frame(s) below threshold %.2f",
                 cfg.name, path, len(below), cfg.scorer.threshold)
        if not above:
            # Audited as a drop only when the whole sequence missed: a sequence whose
            # best frame is sent is one send, and counting it twice skews the reports.
            monitor.audit_event(cfg, event, etype, path, "drop",
                                score=max(s for _, s in below),
                                threshold=cfg.scorer.threshold, reason="below_threshold",
                                extra=audit_extra)
    if not above:
        if keep_below and below:
            return max(below, key=lambda fs: fs[1])
        if below:
            # The whole sequence missed the threshold: offer its best frame, the one most
            # likely to hold a person the scorer underrated, to the drop sample.
            frame, s = max(below, key=lambda fs: fs[1])
            monitor.sample_drop(cfg, frame, etype, s, path, event)
        return None, None
    above.sort(key=lambda fs: fs[1], reverse=True)
    if len(above) > 1:
        # A frame smeared by the camera's own swing is never the photo to send; keep the
        # rest, or all of them when every candidate is smeared (better than nothing).
        smeared = recclip.smeared_frames(frames, detail=frame_detail)
        steady = [fs for fs in above if fs[0] not in smeared]
        if steady and len(steady) < len(above):
            log.info("frame selection %s [%s]: skipped %d frame(s) smeared by camera motion",
                     cfg.name, path, len(above) - len(steady))
            above = steady
    boxes = getattr(score, "boxes", None) or {}
    if etype == "person" and getattr(cfg, "min_person_height", None):
        # One sequence comes from one source, so a single probe of the first frame's
        # size serves every frame lacking a scorer-reported height. An unknown height
        # or missing box is "unknown", not "too small": keep that frame.
        probed: list = []

        def probe(frame):
            if not probed:
                try:
                    probed.append(snapshot.image_size(frame))
                except (OSError, TypeError, ValueError):
                    probed.append(None)
            return probed[0]

        close = []
        for fs in above:
            height = monitor.person_box_height_fraction(
                score, fs[0], lambda: probe(above[0][0]))
            if height is None or height >= cfg.min_person_height:
                close.append(fs)
        if not close:
            if getattr(cfg, "min_person_height_fallback", False):
                log.info("frame selection %s [%s]: all %d frame(s) show only a "
                         "distant person (min height %.2f); sending the best "
                         "available", cfg.name, path, len(above), cfg.min_person_height)
            else:
                log.info("frame selection %s [%s]: all %d frame(s) show only a "
                         "distant person (min height %.2f)", cfg.name, path, len(above),
                         cfg.min_person_height)
                monitor.audit_event(cfg, event, etype, path, "drop",
                                    score=max(s for _, s in above),
                                    threshold=cfg.scorer.threshold, reason="too_far",
                                    extra=audit_extra)
                return None, None
        else:
            above = close
    if getattr(cfg, "sd_prefer_face", False) and len(above) > 1:
        # A frame showing the person's face beats a bigger or sharper one of their back or
        # with the head cut off. Only a known answer counts, and only a face on the chosen
        # person (centre inside their box); with no such frame the pick is unchanged.
        known = getattr(score, "faces", None) or {}
        with_face = [fs for fs in above
                     if faces.faces_in_box(known.get(fs[0]) or [], boxes.get(fs[0]))]
        if with_face and len(with_face) < len(above):
            log.info("frame selection %s [%s]: %d of %d frame(s) show a face; picking among those",
                     cfg.name, path, len(with_face), len(above))
            above = with_face
    # Mixing crop and whole-frame measurements is not comparable: use boxes all-or-none.
    use_boxes = all(boxes.get(f) for f, _ in above)
    ranked = [(f, blur_score(f, box=boxes[f]) if use_boxes else blur_score(f))
              for f, _ in above]
    if pick == "largest" and use_boxes:
        image = recclip.select_largest([(f, b, boxes[f]) for f, b in ranked])
    elif pick == "tallest" and use_boxes:
        size = snapshot.image_size(above[0][0])
        image = recclip.select_tallest([(f, b, boxes[f]) for f, b in ranked],
                                       frame_size=size)
    else:
        pick = "sharpest"
        image = recclip.select_sharpest(ranked)
    selected = next(s for f, s in above if f == image)
    selected_blur = next(b for f, b in ranked if f == image)
    area = recclip.box_area(boxes[image]) if use_boxes else None
    # Seconds from the event's start to the picked frame (its capture epoch is in the file
    # name), so the share of finds inside the first seconds can be measured. Log only.
    taken = sdclip.frame_capture_time(image)
    try:
        offset = f"{taken - float(event.get('start_time')):.1f}"
    except (TypeError, ValueError):
        offset = "n/a"
    log.info("frame selection %s [%s]: picked %d/%d (%s), subjects=%d score=%.3f blur=%s "
             "box_area=%s offset=%s", cfg.name, path, frames.index(image) + 1, len(frames),
             pick, len(above), selected, selected_blur, None if area is None else int(area),
             offset)
    return image, selected


@dataclass
class _SdJob:
    """What the loop remembers about one follow-up while its job runs."""
    entry: dict
    cfg: CameraConfig
    out_dir: str
    span: float
    offset: float
    full_span: float
    scored: bool


@dataclass
class _SdPick:
    """A follow-up job's answer: the frames read and the one chosen (None: nobody)."""
    frames: list = field(default_factory=list)
    image: str | None = None
    description: str = ""
    score: float | None = None
    fetch_seconds: float | None = None
    vehicle_image: str | None = None      # best vehicle-only frame (scorer.alert_vehicles)
    vehicle_score: float | None = None


def _sd_followup_job(cfg, event, etype, fetch, start, span, out_dir, score, *,
                     prescore, dense_kw, panlimit_windows, groq_key, vision=None):
    """Read one follow-up window and pick its frame. Runs on the SD worker's thread.

    Everything it needs arrives as a value (the pan-limit windows as a copy): it must not
    touch MonitorState. Audit and log lines are its only side effects besides the frames
    in ``out_dir``, which the loop removes when it collects the result.
    """
    prescorer = _Prescorer(score, cfg.sd_score_parallel) if prescore else None
    fetch_started = _time.monotonic()
    # dense_kw carries every optional fetch keyword (dense frames, the card's offset).
    try:
        # A local recording yields its frames one ffmpeg seek at a time: score each as it
        # lands instead of after the last one, so decoding and the (uplink-bound) scoring
        # overlap. The camera card downloads one clip, so there is nothing to overlap.
        if prescorer is not None:
            frames = fetch(cfg, start, span=span, out_dir=out_dir,
                           on_frame=prescorer.submit, **dense_kw)
            score = prescorer.score
        else:
            frames = fetch(cfg, start, span=span, out_dir=out_dir, **dense_kw)
        pick = _SdPick(frames=list(frames or []),
                       fetch_seconds=_time.monotonic() - fetch_started)
        # Both sources carry capture epochs. Filter before either scorer selection;
        # retain the original frames so an all-filtered batch cannot trigger a blind
        # live fallback. Unknown timestamps stay eligible, as with older SD names. The
        # windows were copied at submit: any recorded later opens after this window
        # was already on disk.
        eligible_frames = []
        for frame in pick.frames:
            taken = sdclip.frame_capture_time(frame)
            if taken is not None and any(lo <= taken <= hi for lo, hi in panlimit_windows):
                monitor.audit_event(cfg, event, etype, "sd", "drop",
                                    reason="panlimit_window")
            else:
                eligible_frames.append(frame)
        if score is not None:
            vehicles = []
            pick.image, pick.score = _select_recording_frame(
                cfg, event, etype, eligible_frames, score, pick=cfg.sd_frame_pick,
                vehicle_out=vehicles)
            if vehicles:
                pick.vehicle_image, pick.vehicle_score = max(vehicles, key=lambda fv: fv[1])
            return pick
        # Without a local scorer, retain the caption-based/raw selection.
        for frame in eligible_frames:
            desc = (enrich.groq_describe(groq_key, frame, **(vision or {}))
                    if cfg.enrich.groq else "")
            # Raw mode (the vision endpoint off): no subject arbiter -> first frame wins as-is.
            if not cfg.enrich.groq or not notify.is_empty_scene(desc):
                pick.image, pick.description = frame, desc   # subject found in this frame
                break
        return pick
    finally:
        if prescorer is not None:
            prescorer.close()


def process_pending_sd(app, cam_clients, state, *, now, secrets, snapshot_for=None,
                       time_str=None, fetch_frames=None, night=True, worker=None):
    """Send queued confirmed-person SD follow-ups whose segment is now downloadable.

    Each entry waits SD_FRESH_DELAY past its event, then we pull candidate frames spanning
    the event from SD (via a fresh subprocess) and let Groq pick the one showing the
    subject — the camera fires on motion start, so the person is often only in view a few
    seconds in. The follow-up is sent only when it's *better* than what already went out:

      * a frame shows the subject -> send it (the accurate, in-frame photo);
      * frames were pulled but none shows the subject -> send nothing: Groq checked the
        whole event window, and every live such case (2026-07-02..06) was a false
        positive (passing car at night) — a blank photo helps nobody;
      * SD produced no frames at all and no live went out -> send a live-RTSP grab
        (zero checked frames is no evidence of absence; trust the camera).

    A follow-up is queued only when its live frame did not go out, so it is the first
    message about its event, but it arrives minutes later: by then another passage may
    have alerted live. A person photo is therefore held to the confirmed cooldown when
    its result is back (:func:`_sd_within_cooldown`): inside it the frame goes to the
    review log instead of the phone, so one visit makes one message. Motion follow-ups
    have their own gate (:func:`_sd_followup_blocked`). Entries past PENDING_MAX_AGE are
    dropped; entries for a camera not reachable this tick are kept.

    The read and the frame pick run on ``worker`` (:mod:`tapo_monitor.sdworker`): the loop
    submits a due entry and, on a later tick, collects the result and decides what to
    send (:func:`_finish_sd_followup`). The entry stays queued, and persisted, while its
    job runs, so a restart reads it again. The default worker runs the job at submit, so
    a single call still reads and sends.
    """
    snapshot_for = snapshot_for or (lambda cfg: _default_snapshot(cfg, recorder_fallback=True))
    time_str = time_str or _default_time_str
    worker = worker if worker is not None else sdworker.InlineSdWorker()
    fetch_override = fetch_frames   # tests inject one fetch for every source
    cfg_by_name = {c.name: c for c in app.cameras}
    keep = {}                       # id(entry) -> kept, for entries whose job came back

    def collect():
        for done in worker.poll():
            if isinstance(done.context, alertclip.ClipJob):
                _clips.finish(done.context, value=done.value, error=done.error, now=now)
                continue
            keep[id(done.context.entry)] = _finish_sd_followup(
                app, cam_clients, state, done.context, done.value, done.error, now=now,
                secrets=secrets, snapshot_for=snapshot_for, time_str=time_str, night=night)

    collect()
    remaining = []
    processed_by_camera = {}
    for entry in state.pending_sd:
        if id(entry) in keep or worker.pending(id(entry)):
            remaining.append(entry)   # collected this tick or still being read
            continue
        cfg = cfg_by_name.get(entry["camera"])
        event = entry["event"]
        etype = entry["etype"]
        start_time = event.get("start_time") or 0
        if cfg is None:
            log.warning("drop %s: SD follow-up for unknown camera %r", etype, entry["camera"])
            continue
        if camera_muted(cfg, night, now):
            continue                          # outside window: drop, won't replay later
        if now - start_time > PENDING_MAX_AGE:
            # Past the getEvents poll window: usually a stale event re-queued after a
            # daemon restart (its segment is long gone). Log it so the queue isn't a
            # silent black hole — an unexplained missing [sd] alert traces back here.
            log.info("drop %s: SD follow-up too old (age=%ds > %ds), no segment",
                     etype, int(now - start_time), PENDING_MAX_AGE)
            continue
        if now < entry["due_at"]:
            remaining.append(entry)               # segment not fresh yet -> keep
            continue
        cam = cam_clients.get(entry["camera"])
        if cam is None:
            remaining.append(entry)               # camera offline this tick -> keep
            continue
        verdict = _sd_followup_blocked(app, cfg, state, entry, now)
        if verdict == "wait":
            remaining.append(entry)
            continue
        if verdict:
            continue

        # One read per camera at a time: the next waits (and is checked again) until the
        # worker has handed the previous one back.
        if worker.busy(entry["camera"]):
            remaining.append(entry)
            continue
        limit = cfg.sd_jobs_per_tick
        if limit is not None and processed_by_camera.get(entry["camera"], 0) >= limit:
            remaining.append(entry)               # slow-host backpressure -> next tick
            continue
        processed_by_camera[entry["camera"]] = processed_by_camera.get(entry["camera"], 0) + 1

        # Pull SD frames in a fresh subprocess; pick the frame Groq sees a subject in.
        # The window is sized from the event's own seconds (see sdclip.event_span),
        # bounded by the camera's hardware budget (sd_span_cap).
        # Give the job its own temp dir, dropped when the loop collects the result: a slow
        # host (Pi Zero) can blow the subprocess timeout, and the killed child never
        # reaches its own cleanup -> the segment mp4 + partial frames orphan in /tmp until
        # the tmpfs fills. A dir whose daemon stopped mid-job is cleared at the next start.
        if fetch_override is not None:
            fetch = fetch_override
        elif cfg.snapshot_source == "recording":
            fetch = recclip.fetch_recording_frames   # reads RECORDING_ROOT for the tree
        else:
            fetch = sdclip.fetch_sd_frames_subprocess
        span = entry.get("span")
        if span is None:  # backwards-compatible with entries queued by older daemons
            span = sdclip.event_span(event, cap=cfg.sd_span_cap)
        full_span = entry.get("full_span", sdclip.event_span(event, cap=cfg.sd_span_cap))
        # Seconds into the event this window starts: > 0 once an early look has read
        # the opening seconds, so the remainder is not scored twice.
        offset = entry.get("offset", 0)
        score = score_for(cfg)
        # Denser frames over the event's opening seconds, only for a window that starts
        # at the event (not the rest after an early look). Passed only when on, so an
        # injected fetch without the keyword keeps working.
        dense_kw = ({"dense": (sdclip.DENSE_START_SECONDS, sdclip.DENSE_START_EVERY)}
                    if cfg.sd_dense_start and offset == 0 else {})
        # The card looks its segment up by the event start and skips the offset inside
        # the segment (which can begin before the event); a local recording is indexed
        # by wall clock, so it simply starts later.
        fetch_start = start_time + offset
        if offset and cfg.snapshot_source != "recording":
            fetch_start = start_time
            dense_kw["offset"] = offset
        if (cfg.snapshot_source != "recording"
                and cfg.sd_fresh_guard != sdclip.PYTAPO_FRESH_GUARD):
            dense_kw["guard"] = cfg.sd_fresh_guard
        job = _SdJob(entry=entry, cfg=cfg, out_dir=sdworker.job_dir(), span=span,
                     offset=offset, full_span=full_span, scored=score is not None)
        run = functools.partial(
            _sd_followup_job, cfg, dict(event), etype, fetch, fetch_start, span,
            job.out_dir, score,
            prescore=score is not None and fetch is recclip.fetch_recording_frames,
            dense_kw=dense_kw,
            panlimit_windows=list(state.pan_limit_out_of_bounds.get(cfg.name, ())),
            groq_key=secrets.get("groq_key"),
            vision=secrets.get("vision"))
        remaining.append(entry)
        worker.submit(entry["camera"], id(entry), run, context=job)
        collect()                     # an inline worker has the answer already
    state.pending_sd = [entry for entry in remaining if keep.get(id(entry), True)]
    return state.pending_sd


def _sd_followup_blocked(app, cfg, state, entry, now):
    """Whether a follow-up may go out now: None (yes), "wait" (later) or "drop".

    Asked before its window is read and again when the result is back, since the live
    pass and the sampler keep alerting while the job runs.
    """
    event, etype = entry["event"], entry["etype"]
    if entry.get("passage_delivered"):
        # Queued with the burst left open (sampler.keep_sampling_on_defer), and the
        # sampler or a later live frame has since delivered this passage.
        log.info("drop %s: this passage already alerted [sd]", etype)
        monitor.audit_event(cfg, event, etype, "sd", "cooldown",
                            reason="passage_already_alerted")
        resolve_outbox(cfg, event, "dropped, passage already alerted [sd]")
        return "drop"
    if not state.scene_coordinator.allows(
            cfg.coordinator.group, entry["camera"], etype, event, now,
            window=cfg.coordinator.scene_window):
        log.info("skip %s: scene duplicate [sd]", etype)
        monitor.audit_event(cfg, event, etype, "sd", "scene_duplicate",
                            reason="same_scene")
        resolve_outbox(cfg, event, "dropped as a scene duplicate [sd]")
        return "drop"
    if etype == "motion":
        # Unconfirmed motion waits for its window while the live sampler keeps working
        # the same burst, so the sampler may have alerted already. The send below only
        # *records* itself in the alert gate, so without asking first the same passage
        # arrives twice, minutes apart. Two different answers matter here: a
        # same-passage alert (the gate compares camera event starts, which is what
        # survives the follow-up's own delay) can never become sendable, so the entry
        # is finished; a plain wall-clock cooldown expires, so that entry still
        # deserves its turn and goes back on the queue rather than being thrown away.
        can_alert, _ = alert_gate(state, cfg.name, app.alerts.cooldown, now)
        if not can_alert(etype, event):
            if not can_alert(etype):
                return "wait"
            log.info("drop %s: this passage already alerted [sd]", etype)
            monitor.audit_event(cfg, event, etype, "sd", "cooldown",
                                reason="passage_already_alerted")
            resolve_outbox(cfg, event, "dropped, passage already alerted [sd]")
            return "drop"
    return None


def _sd_within_cooldown(app, cfg, state, etype, now):
    """Whether a confirmed follow-up would reach the phone inside the cooldown. Pure.

    The follow-up re-reads a passage whose live frame stayed below the threshold, about
    two minutes after it. When the next passage alerted live in between, the two photos
    land within a second of each other (seen on a dual-lens camera: the live alert, then
    0.3 s later the card photo of a passage 145 s earlier). So the confirmed cooldown
    applies to it as to every live send.

    The live pass arms that cooldown when it queues a follow-up, too (so the rest of the
    burst is quiet), and a queued follow-up is not a message. Each queued entry keeps
    the arming its defer made (``armed_at``): when the newest arming is one of those,
    nothing has reached the phone since. An entry queued by an older daemon has no such
    stamp, and then the follow-up is sent as before.

    A motion alert counts only when its photo showed a person (its person score reached
    the camera's threshold at send time, stamped as :data:`PERSON_PHOTO`): the card
    photo would then be the same person again, seconds apart (seen: a sampler motion
    photo at 0.69, then 36 s later the card photo of the same second at 0.79). A motion
    photo of nobody still lets the person on the card upgrade it. State written before
    the stamp existed has none, so it behaves as before. Motion follow-ups are gated
    before their read (:func:`_sd_followup_blocked`).
    """
    if etype == "motion":
        return False
    person_photo = state.last_alert.get((cfg.name, PERSON_PHOTO))
    if not notify.should_send_alert(person_photo, now, app.alerts.cooldown):
        return True                      # a delivered photo already showed a person
    last = state.last_alert.get((cfg.name, "confirmed"))
    if notify.should_send_alert(last, now, app.alerts.cooldown):
        return False
    for pending in state.pending_sd:
        if pending["camera"] != cfg.name or pending["etype"] == "motion":
            continue
        if pending.get("armed_at", last) == last:
            return False                 # armed by a defer: nothing reached the phone
    return True


def _skip_sd_within_cooldown(cfg, event, etype, image, score, threshold):
    """Log, audit and archive (review log) a follow-up the cooldown keeps off the phone.

    ``image`` is the chosen card frame, or None when the read produced none (no live
    grab is made for a photo that will not be sent).
    """
    reason = "sd_within_cooldown"
    log.info("skip %s: camera alerted within the cooldown [sd]", etype)
    resolve_outbox(cfg, event, "skipped within the cooldown [sd]")
    monitor.audit_event(cfg, event, etype, "sd", "cooldown", score=score,
                        threshold=threshold, reason=reason)
    if image:
        meta = sentlog.review_meta(cfg.name, "cooldown", etype,
                                   score if score is not None else 0.0, event)
        if score is None:       # an unscored read: no invented score in the index
            meta.pop("person", None)
            meta.pop("animal", None)
        sentlog.archive_review_if_configured(image, {**meta, "path": "sd", "reason": reason})


def _score_fallback_grab(cfg, event, etype, image):
    """Score the live grab that stands in for a failed card read; False drops it.

    The grab is taken when the follow-up comes due, a couple of minutes after an event
    whose own live frame already scored below the threshold, so "trust the camera" sent
    the yard as it looks minutes later. On one camera whose card reads fail with -40214
    every such photo in three days (8 of 8) was an empty scene. A grab that shows a person
    still scores as one and goes out; only a scorer that cannot answer (None) keeps the
    old trust-the-camera send.
    """
    s = score_for(cfg)(image)
    if s is None or s >= cfg.scorer.threshold:
        return s
    log.info("drop %s: live grab after a failed card read shows nobody "
             "(score=%.3f < %.2f) [sd]", etype, float(s), cfg.scorer.threshold)
    monitor.audit_event(cfg, event, etype, "sd", "drop", score=s,
                        threshold=cfg.scorer.threshold, reason="fallback_below_threshold")
    monitor.sample_drop(cfg, image, etype, s, "sd", event)
    resolve_outbox(cfg, event, "dropped, live grab shows nobody [sd]")
    return False


def _sd_vehicle_alert(app, cfg, state, entry, pick, *, now, secrets, time_str):
    """Opt-in vehicle photo from an SD follow-up window that shows a vehicle and no person.

    Called only when no frame of the window reached the person threshold, so a person
    always has precedence. A side alert like the live and sampler ones: its own cooldown
    and audit type (:func:`alert_gate`, which also dedups against a vehicle alert the live
    pass or the sampler already sent for this event), and it neither closes the follow-up
    nor counts as its delivery. ``entry["vehicle_sent"]`` keeps the retried reads of one
    window (early look, extended span, failed delivery) from alerting twice.
    """
    event = entry["event"]
    can_alert, on_alert = alert_gate(state, cfg.name, app.alerts.cooldown, now)
    if not can_alert("vehicle", event):
        log.info("skip vehicle: cooldown active [sd]")
        monitor.audit_event(cfg, event, "vehicle", "sd", "cooldown")
        return
    if cfg.scorer.vehicle_mode == "observe":
        log.info("observe vehicle (score=%.2f) [sd]: not sent", pick.vehicle_score)
        monitor.audit_event(cfg, event, "vehicle", "sd", "would_send", score=pick.vehicle_score,
                            threshold=cfg.scorer.vehicle_threshold, reason="vehicle_observe")
        entry["vehicle_sent"] = True     # one audit per window, as one alert would be
        return
    caption = notify.build_caption(monitor.TYPE_EMOJI["vehicle"], time_str(event),
                                   lens=snapshot.frame_lens(pick.vehicle_image),
                                   camera=notify.caption_camera(cfg))
    ok = send_alert_photo(cfg, secrets, pick.vehicle_image, caption, score=None,
                          incident=incident.incident_id(cfg.name, event),
                          send_path="sd", etype="vehicle")
    monitor.audit_event(cfg, event, "vehicle", "sd", "send", score=pick.vehicle_score,
                        threshold=cfg.scorer.vehicle_threshold, telegram=ok)
    if ok:
        log.info("alert vehicle sent (score=%.2f) [sd]", pick.vehicle_score)
        on_alert("vehicle", event)
        entry["vehicle_sent"] = True


def _finish_sd_followup(app, cam_clients, state, job, pick, error, *, now, secrets,
                        snapshot_for, time_str, night):
    """Decide and send one follow-up whose job came back. Runs on the loop.

    Returns whether the entry stays queued (a retry, a failed delivery, a cooldown to wait
    out). The job's dir is removed here whatever the outcome.
    """
    entry, cfg = job.entry, job.cfg
    event, etype = entry["event"], entry["etype"]
    span, offset = job.span, job.offset
    start_time = event.get("start_time") or 0
    fallback_image = None
    try:
        if error is not None or pick is None:
            # A timeout was already recorded by the worker without camera response text.
            # Zero checked frames is no evidence of absence: continue with fallback.
            if logsafe.is_timeout(error):
                monitor.audit_event(cfg, event, etype, "sd", "error", reason="sd_timeout")
            else:
                log.warning("SD follow-up %s for %s failed %s", etype, cfg.name,
                            logsafe.describe(error))
            pick = _SdPick()
        if (pick.fetch_seconds is not None and app.reliability.enabled
                and app.reliability.latency_metrics):
            reliability.observe_latency(state.latency.setdefault(cfg.name, {}), "sd_fetch",
                                        pick.fetch_seconds)
        frames, image = pick.frames, pick.image
        description, selected_score = pick.description, pick.score
        if camera_muted(cfg, night, now):
            return False                      # the window closed while it was read
        # Asked again: an alert may have gone out for this passage while it was read.
        verdict = _sd_followup_blocked(app, cfg, state, entry, now)
        if verdict:
            return verdict == "wait"
        if image is None and pick.vehicle_image and not entry.get("vehicle_sent"):
            _sd_vehicle_alert(app, cfg, state, entry, pick, now=now, secrets=secrets,
                              time_str=time_str)
        card = cfg.snapshot_source != "recording"
        if image is None and entry.get("rest_span") and card and not frames:
            # The card's early look read nothing at all (download or lookup failed): the
            # opening seconds, where most subjects are, were never checked. Read the
            # whole window from the start at its usual time, as without the early look.
            rest = entry.pop("rest_span")
            entry.pop("offset", None)
            entry["span"] = rest
            entry["due_at"] = start_time + sdclip.fresh_delay(rest, guard=cfg.sd_fresh_guard)
            monitor.audit_event(cfg, event, etype, "sd", "retry",
                                reason=f"early_look_unread={span}->{rest}")
            log.info("retry %s: the card's early look read no frames; "
                     "reading the whole %ss window", etype, rest)
            return True
        if image is None and entry.get("rest_span"):
            # The early look found nobody (or the recording had nothing yet): read the
            # rest of the window at the time the whole window would have been read.
            # No live fallback here — the full look below still owns that decision.
            rest = entry.pop("rest_span")
            entry["offset"] = offset + span
            entry["span"] = rest - entry["offset"]
            if card:
                # Checked frames of nobody: an empty rest must not become a blind grab.
                entry["early_frames"] = True
            entry["due_at"] = start_time + (sdclip.fresh_delay(rest, guard=cfg.sd_fresh_guard)
                                            if card else recclip.fresh_delay(rest, cfg.recording_ready_margin))
            monitor.audit_event(cfg, event, etype, "sd", "retry",
                                reason=f"early_look={span}->{rest}")
            log.info("retry %s: no subject in the first %ss of the %s; "
                     "reading the rest at %ss", etype, span,
                     "card" if card else "recording", rest)
            return True
        if image is None:
            if frames:
                if (etype == "motion" and offset + span < job.full_span
                        and not entry.get("extended_retry")):
                    entry["span"] = job.full_span - offset
                    entry["extended_retry"] = True
                    entry["due_at"] = now
                    monitor.audit_event(
                        cfg, event, etype, "sd", "retry",
                        reason=f"extend_span={span}->{job.full_span}",
                    )
                    log.info("retry %s: no subject in %ss SD window; extending to %ss",
                             etype, span, job.full_span)
                    return True
                # Groq saw nobody in any frame spanning the whole event. Live
                # 2026-07-02..06 every such case was a false positive (passing car
                # at night), so a blank photo helps nobody — drop, keep the trace.
                log.info("drop %s: SD found no subject in %d frames%s", etype,
                         len(frames), ", live already sent" if entry.get("live_sent") else "")
                resolve_outbox(cfg, event, "dropped, no subject on the card [sd]")
                return False
            if entry.get("early_frames"):
                # The card's early look checked the opening seconds and saw nobody; the
                # rest produced nothing (past a short segment's end, or a failed read).
                # That is a checked window, not a blind one: drop as "no subject".
                log.info("drop %s: SD found no subject in the early look and the rest "
                         "produced no frames%s", etype,
                         ", live already sent" if entry.get("live_sent") else "")
                resolve_outbox(cfg, event, "dropped, no subject on the card [sd]")
                return False
            if entry.get("live_sent") or etype == "motion":
                # The (empty) live frame already went out, or this is unconfirmed
                # motion with no subject-bearing evidence. Do not send a blind ping.
                log.info("drop %s: SD produced no frames%s", etype,
                         ", live already sent" if entry.get("live_sent") else "")
                return False
            if _sd_within_cooldown(app, cfg, state, etype, now):
                _skip_sd_within_cooldown(cfg, event, etype, None, None, None)
                return False
            snap = snapshot_for(cfg)                      # SD download failed -> live RTSP
            cam = cam_clients.get(entry["camera"])
            image = fallback_image = snap(cam, event) or snap(cam, event)
            if image and job.scored:
                fallback_score = _score_fallback_grab(cfg, event, etype, image)
                if fallback_score is False:
                    return False
                selected_score = fallback_score
        if not image:
            log.warning("skip %s: snapshot failed (after retry)", etype)
            return False                              # drop
        if _sd_within_cooldown(app, cfg, state, etype, now):
            _skip_sd_within_cooldown(cfg, event, etype, image, selected_score,
                                     cfg.scorer.threshold if job.scored else None)
            return False
        cam = cam_clients.get(entry["camera"])
        if not description:
            # Caption from the whole (thinned) frame sequence when the chosen frame
            # came from SD; the RTSP fallback has no sequence to offer.
            images = (enrich.select_frames(frames, keep=image)
                      if image in frames else image)
            description = _caption_describe(cfg, secrets["groq_key"], images, secrets.get("vision"))
        label = enrich.face_label(monitor.face_ids(event), secrets.get("face_names"))
        if (app.faces or {}).get("ignore_known") and etype != "motion" and monitor.has_known_face(event, secrets.get("face_names")):
            log.info("skip %s: known face present [sd] (ignored: %s)", etype, label)
            monitor.audit_event(cfg, event, etype, "sd", "ignore_known", reason="known_face")
            resolve_outbox(cfg, event, "skipped, known face [sd]")
            return False
        light = (camera.whitelamp_seen(cam, cfg.name, event.get("start_time"),
                                       force_time=cfg.whitelamp_force_time)
                 if cfg.enrich.light_status and cam is not None else None)
        # The scorer is configured but answered for no frame (an outage): the photo still
        # goes out, marked like an unscored sampler send so it does not read as confirmed.
        unscored = job.scored and selected_score is None
        if unscored and holds_unscored(cfg, night):
            # scorer.unscored_at_night: hold - the card read was the second chance for a
            # frame the scorer could not read live; still unscored, it is not sent.
            log.warning("scorer unavailable at night; %s card follow-up held, not sent",
                        etype)
            sentlog.archive_review_if_configured(
                image, sentlog.review_meta(cfg.name, "hold", etype, None, event))
            monitor.audit_event(cfg, event, etype, "sd", "scorer_unavailable",
                                reason="held_at_night")
            return False
        caption = notify.build_caption(
            monitor.TYPE_EMOJI.get(etype, "👤"), time_str(event),
            description=description or None, detail=label or None,
            score=selected_score, light=light, lens=snapshot.frame_lens(image),
            # A card frame belongs to the event; the live fallback grab is made now.
            frame_time=_frame_time(event, now) if image == fallback_image else None,
            unverified=unscored, camera=notify.caption_camera(cfg),
        )
        ok = send_alert_photo(cfg, secrets, image, caption, score=selected_score,
                              incident=incident.incident_id(cfg.name, event),
                              send_path="sd", etype=etype)
        # SD follow-up is a real user-visible alert. Record it in the same gate as
        # live sends, otherwise a person rescued from SD can be followed minutes
        # later by a duplicate motion SD alert from the same passage.
        _, on_alert = alert_gate(state, cfg.name, app.alerts.cooldown, now)
        kept = False
        if ok:
            log.info("alert %s sent (faces=%r, desc=%r) [sd]", etype, label, description)
            on_alert(etype, event, score=selected_score,
                     threshold=cfg.scorer.threshold if job.scored else None)
            open_group = state.groups.get(entry["camera"])
            if open_group is not None:
                # This burst has now really been alerted on: a later empty-live frame
                # of the same passage may skip its duplicate follow-up.
                open_group["delivered"] = True
            start = _start_of(event)
            person_photo = photo_had_person(
                selected_score, cfg.scorer.threshold if job.scored else None)
            if open_group is not None and person_photo and start is not None:
                # The sampler checks this against its group's span (one visit, one message).
                open_group["sd_person_start"] = start
            note_passage_delivered(
                state, entry["camera"], start, start, cooldown=app.alerts.cooldown,
                person_photo=person_photo)
        else:
            log.warning("alert %s Telegram delivery failed [sd]; retry queued", etype)
            entry["due_at"] = now + 60
            kept = True
        monitor.audit_event(cfg, event, etype, "sd", "send", score=selected_score,
                            threshold=cfg.scorer.threshold if job.scored else None,
                            telegram=ok,
                            reason="scorer_unavailable" if unscored else None,
                            extra={"degraded": "true"} if unscored else None)
        return kept
    finally:
        shutil.rmtree(job.out_dir, ignore_errors=True)   # frames + any orphaned mp4/partials
        _safe_unlink(fallback_image)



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
    _, on_alert = alert_gate(state, cfg.name, app.alerts.cooldown, now)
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
    can_alert, _ = alert_gate(state, cfg.name, app.alerts.cooldown, now)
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
    can_alert, _ = alert_gate(state, cfg.name, app.alerts.cooldown, now)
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
    can_alert, on_alert = alert_gate(state, cfg.name, app.alerts.cooldown, now)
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


def _sd_delivered_person(group, cooldown):
    """True when an SD follow-up delivered a person photo inside this group's passage.

    ``sd_person_start`` is the camera start of the card event that was sent; it counts
    when it lies within ``cooldown`` of the group's first and newest event starts, so a
    later, separate incident that merely reuses the group is not suppressed.
    """
    start = group.get("sd_person_start")
    if start is None:
        return False
    first, newest = group_span(group)
    return first - cooldown < start < newest + cooldown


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
            if (score is not None and s is None and cfg.scorer.on_error == "hold"
                    and group.get("scored", 0) > 0 and group["frames"] < scfg.max_frames):
                # Earlier frames of this group were scored and stayed below the bar; an
                # unscored one is no evidence of a person, so wait for the next interval
                # instead of spending the group's one send on an unverified frame.
                log.warning("scorer unavailable; sampler %s holds frame %d/%d after %d "
                            "scored frame(s)", cfg.name, group["frames"], scfg.max_frames,
                            group["scored"])
                monitor.audit_event(cfg, group["event"], etype, "sampler",
                                    "scorer_unavailable", reason="skipped_prior_low_scores")
                continue
            if score is not None and s is None and holds_unscored(cfg, night):
                # scorer.unscored_at_night: hold - no unverified photo at night. The frame
                # stays in the review log; the group keeps sampling, so a later frame the
                # scorer can read may still send.
                log.warning("scorer unavailable at night; sampler %s holds frame %d/%d",
                            cfg.name, group["frames"], scfg.max_frames)
                monitor.audit_event(cfg, group["event"], etype, "sampler",
                                    "scorer_unavailable", reason="held_at_night")
                sentlog.archive_review_if_configured(
                    image, sentlog.review_meta(cfg.name, "hold", etype, None, group["event"]))
                continue
            motion_corr = (cfg.scorer.motion_send_threshold is not None
                           and etype == "motion" and not group.get("pir_backed"))
            if sampler.loiter_enabled(scfg) and s is not None:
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
            can_alert, on_alert = alert_gate(state, cfg.name, app.alerts.cooldown, now)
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
            ok = send_alert_photo(cfg, secrets, image, caption, score=s,
                                  incident=incident.incident_id(cfg.name, group["event"]),
                                  send_path="sampler", etype=etype)
            monitor.audit_event(cfg, group["event"], etype, "sampler", "send", score=s,
                                threshold=cfg.scorer.threshold if score is not None else None,
                                telegram=ok,
                                reason="scorer_unavailable" if unscored else None,
                                extra={"degraded": "true"} if unscored else None)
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
        finally:
            _safe_unlink(image)

def control_due(last_control, now, interval):
    """True if the camera-control pass is due. Pure.

    ``last_control`` is the time the control pass last ran, or None if it never has
    (first tick is always due). Once run, it's due again after ``interval`` seconds.
    """
    return last_control is None or (now - last_control) >= interval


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


def cameras_holding_recall(app: AppConfig, state: "MonitorState", now):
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


def note_lens_event(state: "MonitorState", cfg: CameraConfig, event):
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


# Cameras whose Tapo app notifications are off right now (follow_app_notifications),
# rebuilt from ``MonitorState.app_push_seen`` after every control pass. Module-level
# because every delivery path funnels into send_alert_photo, which is handed the camera's
# config but not the daemon state; the daemon runs one MonitorState per process.
_app_silenced: set = set()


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


def _in_panlimit_window(state, name, when):
    """True when a frame recorded at ``when`` was taken while the aim was out of bounds."""
    return any(start <= when <= end
               for start, end in state.pan_limit_out_of_bounds.get(name, ()))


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


def _fetch_scorer_metrics(url, timeout=5.0, token=None):
    """GET the shared scorer's /metrics as a dict (bearer ``token`` if given). Raises on failure."""
    import json as _json
    import urllib.request
    request = urllib.request.Request(url, headers=scorer.auth_headers(token))
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return _json.loads(response.read().decode("utf-8"))


def _recorder_rank(status):
    """Order for the fleet recorder aggregate: a checked ``degraded`` beats a checked ``ok``,
    and both beat ``unknown`` (not checked). Any other status counts as degraded."""
    return {"ok": 2, "unknown": 0}.get(status, 3)


# A firmware change stays in the digest for one day after the probe that saw it.
FIRMWARE_CHANGE_WINDOW = 86400.0


def _digest_firmware(observed, now):
    """The digest's firmware view of one twin entry, or None when nothing was read. Pure.

    Version and auto-upgrade come from the last probe; a version change the twin saw in
    the last day is added as ``changed``. Detail only, never a failed check.
    """
    if not isinstance(observed, Mapping):
        return None
    info = observed.get("firmware")
    if not isinstance(info, Mapping) or (info.get("version") is None
                                         and info.get("auto_upgrade") is None):
        return None
    view = {key: info.get(key) for key in ("version", "auto_upgrade", "auto_upgrade_time")}
    change = twin.last_firmware_change(observed)
    at = change.get("at") if change is not None else None
    if (isinstance(at, (int, float)) and math.isfinite(at)
            and 0 <= now - at <= FIRMWARE_CHANGE_WINDOW):
        view["changed"] = {"from": change.get("from"), "to": change.get("to"),
                           "age_s": max(0.0, float(now - at))}
    return view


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


def loop_step(app: AppConfig, cam_clients, state: MonitorState, *, now, secrets,
              last_control, control_interval,
              run_control=None, watchdog=None, monitor=None, drain=None, sample=None,
              connect_factory=None, is_night=None, guard=None, inspect=None, digest=None,
              hubpoll=None, sd_worker=None, hub_worker=None, privacy_notice=None, detection_notice=None,
              late=None, battery_runner=None, batterywake=None):
    """One loop iteration with control decoupled from event polling.

    The slow, rarely-changing work (camera tracking/sensitivity/preset + the per-tick
    reconnect) runs only when :func:`control_due`; the fast detection poll + SD-queue
    drain run every tick on the *already-connected* clients. This shrinks the gap between
    a person's passage and the live snapshot from one control interval (~60s, which almost
    always snapped an empty scene) to one poll interval (~seconds), without re-logging in
    each poll — repeated logins are what risk the C560WS lockout.

    Healthy stop-mode clients remain available across control passes so the guard
    always has its existing native OFF session. Other clients are rebuilt as before;
    all are reused on the fast polls between control passes. Collaborators are injectable for testing. Returns the
    (possibly advanced) ``last_control``.

    ``sd_worker`` (:class:`sdworker.SdWorker`) reads SD/recording follow-ups in the
    background, so a slow camera-card download no longer holds up the other passes; it
    lives as long as the daemon. Without one the drain reads inline, as it always did.
    ``hub_worker`` does the same for the hub clips of cameras with ``hub_clip_worker``.
    """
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
            sd_worker=sd_worker, hub_worker=hub_worker, battery_runner=battery_runner,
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


# Consecutive failed pings (one per control pass) before another host candidate is tried.
FAILOVER_AFTER_FAILS = 2
# A candidate that answered TCP but is another device is not retried for this long.
FAILOVER_REJECT_SECONDS = 600
PRIMARY_PROBE_INTERVAL = 60    # seconds between TCP probes of a failed-over camera's primary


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


def _fail_over(cfg, state, cam_clients, now):
    """Switch ``cfg`` to another candidate that answers TCP. Returns the old host or None.

    The camera stays "unreachable" for the outage logic until the login on the new address
    succeeds and its MAC matches (see :func:`_confirm_switch`).
    """
    name = cfg.name
    rejected = {h for h, until in state.failover_rejected.get(name, {}).items() if until > now}
    # An address of this host answers TCP for itself, never for the camera.
    rejected |= {h for h in camera.candidate_hosts(cfg)
                 if state.rediscovery.own_interface(h, now)}
    new = camera.find_alternate_host(cfg, skip=rejected)
    if new is None:
        return None
    old = camera.active_host(cfg)
    camera.set_active_host(cfg, new)
    stale = cam_clients.pop(name, None)
    if stale is not None:
        camera.close_client(stale)       # one pytapo session: close it before reopening
    return old


def _maybe_return_to_primary(cfg, state, cam_clients, now):
    """Probe the primary while failed over; switch back after a stable streak.

    Returns the address left (to be passed on as ``switched_from`` so the MAC check in
    :func:`_confirm_switch` runs on the primary), or None when staying.
    """
    name = cfg.name
    if now is None or camera.host_index(cfg) == 0:
        state.primary_ok.pop(name, None)
        return None
    if now < state.connect_backoff_until.get(name, 0):
        return None          # a switch would be undone by the backoff; wait it out
    primary = camera.candidate_hosts(cfg)[0]
    if state.rediscovery.own_interface(primary, now):
        return None          # the old address is this host's own now, never the camera
    rejected_until = state.failover_rejected.get(name, {}).get(primary, 0)
    if now < rejected_until or now - state.host_switched_at.get(name, 0) < \
            camera.PRIMARY_RETURN_MIN_SECONDS:
        return None
    # One short probe per interval, not per control pass: a primary that is still down
    # would otherwise cost a connect timeout on the main loop every pass.
    if now - state.primary_probe_at.get(name, 0) < PRIMARY_PROBE_INTERVAL:
        return None
    state.primary_probe_at[name] = now
    if camera.tcp_reachable(primary, timeout=1):
        state.primary_ok[name] = state.primary_ok.get(name, 0) + 1
    else:
        state.primary_ok.pop(name, None)
        return None
    if not camera.should_return_to_primary(
            cfg, now, state.host_switched_at.get(name, 0), state.primary_ok[name],
            rejected_until):
        return None
    state.primary_ok.pop(name, None)
    old = camera.active_host(cfg)
    camera.set_active_host(cfg, primary)
    stale = cam_clients.pop(name, None)
    if stale is not None:
        camera.close_client(stale)
    return old


FAILOVER_AUTH_REJECT_SECONDS = 3600
FAILOVER_REJECT_MAX_SECONDS = 6 * 3600


def _reject_seconds(state, name, host):
    """Rejection time for a candidate that was another device: 600 s, doubling from the
    third consecutive refusal (600, 600, 1200, 2400 ... up to 6 h)."""
    streak = state.reject_streak.setdefault(name, {})
    streak[host] = streak.get(host, 0) + 1
    extra = max(0, streak[host] - 2)
    return capped_exp(FAILOVER_REJECT_SECONDS, extra, FAILOVER_REJECT_MAX_SECONDS)


def _revert_return(cfg, state, switched_from, tried_host, now, seconds):
    """Undo a return to the primary: back to the working address, primary rejected for a
    while. Saved choice and connect counters of the working camera are left alone."""
    camera.set_active_host(cfg, switched_from)
    state.failover_rejected.setdefault(cfg.name, {})[tried_host] = now + seconds
    state.host_switched_at[cfg.name] = now


def _confirm_switch(cfg, state, client, old, now):
    """After a login on a new address: keep the switch if it is the same camera.

    Returns True when kept. The MAC learned from the previous address is compared with the
    new one; if either is unknown the switch is kept and logged as unverified.
    """
    name = cfg.name
    new = camera.active_host(cfg)
    known = state.host_identity.get(name)
    seen = camera.device_identity(client)
    if known and seen and known != seen:
        camera.set_active_host(cfg, old)
        state.failover_rejected.setdefault(name, {})[new] = (
            now + _reject_seconds(state, name, new))
        state.host_switched_at[name] = now
        camera.close_client(client)
        log.warning("host switch %s -> %s refused: that address is a different device",
                    old, new)
        return False
    if known and seen:
        verified = "verified by MAC"
    else:
        verified = "unverified (no MAC to compare)"
        if seen:
            state.host_identity[name] = seen
    state.reject_streak.get(name, {}).pop(new, None)
    index = camera.candidate_hosts(cfg).index(new)
    returned = index == 0
    if returned:
        state.active_hosts.pop(name, None)
        if getattr(cfg, "discovered_host", None):
            # Back at the configured address: the rediscovered one is history.
            cfg.discovered_host = None
            state.discovered_hosts.pop(name, None)
    else:
        state.active_hosts[name] = new
    state.host_switched_at[name] = now
    state.primary_ok.pop(name, None)
    log.warning("host switch %s: %s -> %s (%s)", name, old, new, verified)
    log.info("audit camera=%s path=network action=%s etype=system start=%s "
             "reason=%s host_index=%d identity=%s",
             name, "host_return" if returned else "host_switch", int(now),
             "primary_back" if returned else "unreachable",
             index, "mac" if known and seen else "unverified")
    if state.health_path:
        health.save_state(state.health_path, state, logger=log)
    return True


def _connect_reolink(cfg: CameraConfig, cam_clients, state, now):
    """Keep one live push subscription per Reolink camera; (client, err) like connect."""
    name = cfg.name
    previous = cam_clients.get(name)
    if previous is not None and getattr(previous, "alive", False):
        return previous, None
    if previous is not None:
        camera.close_client(previous)
        cam_clients.pop(name, None)
    user, password, _cloud = resolve_camera_credentials(cfg)
    try:
        client = reolink.connect(camera.active_host(cfg), user, password,
                                 triggers=cfg.reolink_triggers or reolink.TRIGGERS)
    except Exception as exc:  # noqa: BLE001 - a failed login backs off like any camera
        if state is not None:
            fails = state.connect_fails.get(name, 0) + 1
            state.connect_fails[name] = fails
            wait = backoff_seconds(fails)
            if now is not None:
                state.connect_backoff_until[name] = now + wait
            log.warning("connect %s failed (#%d): %s: %s; backing off %ds",
                        name, fails, type(exc).__name__, exc, wait)
        return None, exc
    if state is not None:
        if state.connect_fails.pop(name, 0):
            log.info("camera %s reconnected", name)
        state.connect_backoff_until.pop(name, None)
    cam_clients[name] = client
    return client, None


# The "address is this host's own" / "another MAC answers there" lines, at most this often.
ADDRESS_CONFLICT_LOG_EVERY = 3600


def _log_address_conflict(state, name, now, level, msg, *args):
    if now - state.address_conflict_logged.get(name, -math.inf) >= ADDRESS_CONFLICT_LOG_EVERY:
        state.address_conflict_logged[name] = now
        log.log(level, msg, *args)


def _camera_answers(cfg, state, now):
    """Ping the active address, refusing answers that cannot be the camera.

    An address of this host (DHCP gave the camera's old address to one of its own
    interfaces) answers ping for itself; with ``mac:`` set, a neighbour entry with another
    MAC means another device took the address. Both count as unreachable, and both start
    the MAC search for a camera with ``mac:``.
    """
    host = camera.active_host(cfg)
    if state is not None:
        iface = state.rediscovery.own_interface(host, now)
        if iface:
            _log_address_conflict(state, cfg.name, now, logging.ERROR,
                                  "camera %s IP %s belongs to this host (%s)",
                                  cfg.name, host, iface)
            return False
    if getattr(cfg, "reachability", "ping") == "tcp":
        # Match the ping probe's 1 s budget so a down camera costs the same per pass.
        if not camera.tcp_reachable(host, timeout=1):
            return False
    elif not camera.ping_reachable(host):
        return False
    mac = getattr(cfg, "mac", None)
    if state is not None and mac and state.rediscovery.available():
        seen = rediscover.neighbour_mac(host)
        if seen and seen != mac:
            _log_address_conflict(state, cfg.name, now, logging.WARNING,
                                  "camera %s IP %s answers with MAC %s, not the camera's %s",
                                  cfg.name, host, seen, mac)
            return False
    return True


def _take_rediscovered(cfg, state, cam_clients, now):
    """Point a ``mac:`` camera at the address its MAC was found at, if a search found one.

    Returns ``(old, found, previous discovered_host)`` for :func:`_settle_rediscovered`, or
    None. The login that follows goes through the usual host-switch path, which compares
    the camera's MAC (``getBasicInfo``) with the configured one before keeping the switch.
    """
    mac = getattr(cfg, "mac", None)
    if state is None or not mac:
        return None
    name = cfg.name
    state.host_identity[name] = rediscover.identity_form(mac)
    found = state.rediscovery.take(name)
    old = camera.active_host(cfg)
    if not found or found == old or state.rediscovery.own_interface(found, now):
        return None
    previous = cfg.discovered_host
    if found not in (cfg.hosts or (cfg.host,)):
        cfg.discovered_host = found
    camera.set_active_host(cfg, found)
    stale = cam_clients.pop(name, None)
    if stale is not None:
        camera.close_client(stale)       # one pytapo session: close it before reopening
    # Logins that failed against whatever answered at the old address say nothing about
    # the camera at the new one.
    state.connect_backoff_until.pop(name, None)
    state.connect_fails.pop(name, None)
    log.info("camera %s: mac %s seen at %s, trying it", name, mac, found)
    return old, found, previous


def _settle_rediscovered(cfg, state, move, client, now):
    """Keep a verified move (log, notice, persist) or undo it and skip that address."""
    old, found, previous = move
    name = cfg.name
    if client is not None and camera.active_host(cfg) == found:
        if found in (cfg.hosts or (cfg.host,)):
            state.discovered_hosts.pop(name, None)
        else:
            state.discovered_hosts[name] = {"host": found, "mac": cfg.mac}
        log.warning("camera %s moved %s -> %s (mac %s)", name, old, found, cfg.mac)
        log.warning("camera %s: set its host to %s in the config or reserve the address in "
                    "the router; until then the address found is kept in the health state",
                    name, found)
        state.host_moved_notices[name] = (
            f"📍 camera '{name}' moved {old} -> {found} (found by its MAC); update the "
            f"config or reserve the address in the router")
        if state.health_path:
            health.save_state(state.health_path, state, logger=log)
        return
    state.rediscovery.reject(name, found, now)
    cfg.discovered_host = previous
    if camera.active_host(cfg) != old:
        camera.set_active_host(cfg, old)
    log.warning("camera %s: mac %s seen at %s, but the login there failed or it is "
                "another device; staying at %s", name, cfg.mac, found, old)


def _connect_camera(cam_clients, state=None, now=None):
    """Return a connect(cfg) that builds a pytapo client and caches it for the monitor pass.

    A cheap ping separates a disconnected camera from an API or authentication failure.
    Offline devices never reach the login path. Ping runs on every control pass, including
    while API login is backed off, so physical availability remains independently visible.

    A camera configured with several ``host`` candidates that stays unreachable for
    ``FAILOVER_AFTER_FAILS`` passes is moved to the first other candidate that answers on
    the API port and proves to be the same device. Every address comes from
    ``camera.active_host``.

    A camera with ``mac:`` that stays unreachable for ``rediscover.SEARCH_AFTER_FAILS``
    passes is searched for by its MAC on a worker thread; an address found there is tried
    on a later pass through the same switch-and-verify path (see :func:`_take_rediscovered`).
    """
    from . import camera

    def observe_client(client, name):
        if state is None:
            return

        def auth_failure(failed_client, _error):
            fails = state.connect_fails.get(name, 0) + 1
            state.connect_fails[name] = fails
            wait = max(backoff_seconds(fails),
                       camera.authentication_retry_after(_error) or 0)
            state.connect_backoff_until[name] = _time.time() + wait
            log.warning("camera API authentication %s failed; backing off %ds",
                        name, wait)
            failed_client._tapo_auth_failed = True
            if cam_clients.get(name) is failed_client:
                cam_clients.pop(name, None)
                camera.close_client(failed_client)

        def api_success(_client):
            fails = state.connect_fails.pop(name, 0)
            state.connect_backoff_until.pop(name, None)
            if fails:
                log.info("camera API %s recovered after %d failure(s)", name, fails)

        camera.observe_client_requests(
            client, on_auth_failure=auth_failure, on_success=api_success)

    def connect(cfg: CameraConfig):
        if "getevents" not in cfg.detection.sources and "hubpoll" in cfg.detection.sources:
            # A hubpoll-only camera has no stok login to make and sleeps through the ping;
            # spending a control pass on both every minute buys nothing.
            return None, "hubpoll"
        if sleeps(cfg):
            # A battery camera is woken by any login or ping; its wake detector owns it.
            return None, "sleeping"
        at = now if now is not None else _time.time()
        move = _take_rediscovered(cfg, state, cam_clients, at)
        result = attempt(cfg, move[0] if move else None)
        if move:
            _settle_rediscovered(cfg, state, move, result[0], at)
        elif state is not None and getattr(cfg, "mac", None):
            if state.network_reachable.get(cfg.name):
                state.rediscovery.reset(cfg.name)
            elif (state.network_fails.get(cfg.name, 0) >= rediscover.SEARCH_AFTER_FAILS
                  and state.rediscovery.available()):
                helpers = getattr(cfg, "mac_helper", ())
                extra = {"helpers": helpers} if helpers else {}
                state.rediscovery.request(cfg.name, cfg.mac, camera.active_host(cfg), at,
                                          **extra)
        return result

    def attempt(cfg: CameraConfig, moved_from):
        name = cfg.name
        switched_from = None
        returning = False
        if moved_from is not None:
            # Seen in the neighbour table with its MAC just now; the login decides.
            reachable = True
            switched_from = moved_from
        else:
            reachable = _camera_answers(cfg, state, now if now is not None else _time.time())
        if moved_from is not None:
            pass             # just switched by rediscovery: no failover or return now
        elif (not reachable and state is not None and len(camera.candidate_hosts(cfg)) > 1
                and state.network_fails.get(name, 0) + 1 >= FAILOVER_AFTER_FAILS):
            switched_from = _fail_over(cfg, state, cam_clients, now if now is not None else 0)
            reachable = switched_from is not None
        elif reachable and state is not None and len(camera.candidate_hosts(cfg)) > 1:
            switched_from = _maybe_return_to_primary(cfg, state, cam_clients, now)
            returning = switched_from is not None
        if state is not None:
            was_reachable = state.network_reachable.get(name)
            state.network_reachable[name] = reachable
            if reachable:
                state.network_fails.pop(name, None)
                if was_reachable is False:
                    log.info("network %s reachable again", name)
            else:
                fails = state.network_fails.get(name, 0) + 1
                state.network_fails[name] = fails
                if was_reachable is not False:
                    log.warning("network %s unreachable", name)
            state.net_diag.network_event(name, camera.active_host(cfg), reachable=reachable,
                                        was_reachable=was_reachable,
                                        now=now if now is not None else _time.time())
        if not reachable:
            previous = cam_clients.pop(name, None)
            if previous is not None:
                camera.close_client(previous)
            return None, ConnectionError("camera did not answer ping")

        if state is not None and now is not None:
            if now < state.connect_backoff_until.get(name, 0):
                if returning:         # never leave a half-finished return behind
                    _revert_return(cfg, state, switched_from, camera.active_host(cfg),
                                   now, FAILOVER_REJECT_SECONDS)
                return None, "backoff"

        if reolink.is_reolink(cfg):
            return _connect_reolink(cfg, cam_clients, state, now)

        def login():
            previous = cam_clients.get(name)
            session = getattr(previous, "_tapo_session_guard", None)
            reusable = (previous is not None and stopcontrol.enabled(cfg)
                        and getattr(previous, "_rotation_stop_host", None)
                        == camera.active_host(cfg)
                        and session is not None and not session.retired
                        and state is not None and state.events_reachable.get(name) is not False)
            if reusable:
                return previous, None
            # Never open a second native session alongside a stale cached client.
            if previous is not None:
                camera.close_client(previous)
                cam_clients.pop(name, None)
            user, password, cloud = resolve_camera_credentials(cfg)
            factory = camera.tapo_factory(camera.active_host(cfg), user, password, cloud)
            return camera.connect(factory)

        client, err = login()
        if client is not None:
            observe_client(client, name)
        if returning:
            # A failed return is not an outage: the camera works at the address it left.
            tried = camera.active_host(cfg)
            outcome = None
            if client is None:
                outcome = FAILOVER_REJECT_SECONDS
            elif getattr(client, "_tapo_auth_failed", False):
                outcome = FAILOVER_AUTH_REJECT_SECONDS
            elif not _confirm_switch(cfg, state, client, switched_from, now or 0):
                outcome = 0          # refused and already reverted by _confirm_switch
            if outcome is not None:
                if outcome:
                    if client is not None:
                        camera.close_client(client)
                    _revert_return(cfg, state, switched_from, tried, now or 0, outcome)
                log.warning("return to primary %s refused; staying on the working address",
                            name)
                client, err = login()
                if client is not None:
                    observe_client(client, name)
            switched_from = None
        if client is not None and state is not None and len(camera.candidate_hosts(cfg)) > 1:
            if switched_from is not None:
                if not _confirm_switch(cfg, state, client, switched_from, now or 0):
                    state.network_reachable[name] = False
                    return None, ConnectionError("candidate host is a different device")
            elif name not in state.host_identity:
                identity = camera.device_identity(client)
                if identity:
                    state.host_identity[name] = identity
        elif switched_from is not None and client is None:
            # The new address answers TCP but the login failed: do not keep a half switch.
            tried = camera.active_host(cfg)
            camera.set_active_host(cfg, switched_from)
            state.failover_rejected.setdefault(name, {})[tried] = (
                (now or 0) + FAILOVER_REJECT_SECONDS)
            state.network_reachable[name] = False
        auth_failed = bool(client is not None
                           and getattr(client, "_tapo_auth_failed", False))
        if auth_failed:
            if switched_from is not None:
                # An auth failure during device_identity() is caught by that helper
                # and returns None. Do not mistake that for an unverifiable but
                # usable candidate: without an authenticated identity, retain the
                # original address and reject this candidate temporarily.
                tried = camera.active_host(cfg)
                camera.set_active_host(cfg, switched_from)
                state.active_hosts.pop(name, None)
                state.failover_rejected.setdefault(name, {})[tried] = (
                    (now or 0) + FAILOVER_REJECT_SECONDS)
                state.network_reachable[name] = False
            camera.close_client(client)
            client = None
            err = camera.CameraAuthenticationBackoffError(
                "camera authentication failed; retry deferred")
        if state is not None:
            if client is None and not auth_failed:
                fails = state.connect_fails.get(name, 0) + 1
                state.connect_fails[name] = fails
                wait = max(backoff_seconds(fails),
                           camera.authentication_retry_after(err) or 0)
                if now is not None:
                    state.connect_backoff_until[name] = now + wait
                log.warning("connect %s failed (#%d): %s; backing off %ds", name, fails,
                            logsafe.describe(err), wait)
        if client is not None:
            cam_clients[name] = client
            if state is not None:
                state.net_diag.poll_signal(name, client, now if now is not None else _time.time())
            try:
                # Stable identity for per-camera locks (after a failover the same camera
                # answers on another address).
                client._tapo_camera_name = name
            except (AttributeError, TypeError):
                pass
            if state is not None and stopcontrol.enabled(cfg):
                controller = state.stop_controls.get(name)
                if controller is None:
                    controller = stopcontrol.StopControl(
                        cfg, lambda: cam_clients.get(name),
                        suspended=lambda: name in parked_lenses(state),
                        recall=lambda client, preset, _n=name: _recall_preset(client, preset, _n))
                    state.stop_controls[name] = controller
                controller.attach(client)
                client._rotation_stop_control = controller
                try:
                    controller.start()
                except Exception as exc:  # noqa: BLE001 - inhibit tracking until verified
                    if isinstance(exc, stopcontrol.StartBackoff):
                        log.debug("rotation stop %s: initialization deferred (%s)", name, exc)
                    else:
                        log.warning("rotation stop %s: initialization failed (%s)",
                                    name, type(exc).__name__)
                    if not controller.disable_tracking():
                        log.warning("rotation stop %s: tracking OFF unconfirmed", name)
        return client, err

    return connect
