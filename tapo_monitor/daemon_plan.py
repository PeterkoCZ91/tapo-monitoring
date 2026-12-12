"""Per-camera control plan and its application split out of daemon.py.

Re-exported from :mod:`tapo_monitor.daemon`, so ``daemon.<name>`` keeps working.
"""

from __future__ import annotations

import time as _time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from . import (
    camera,
    capabilities,
    logsafe,
    motion,
    scheduling,
    tracking,
)
from .config import (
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
from .daemon_night import expected_night_vision_mode, plan_night_vision_mode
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


def _repair_motion_sensitivity(cam, plan, lenses, repair_failures, camera):
    """Re-assert the motion sensitivity, per lens on a dual-lens camera."""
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

def _repair_day_night_mode(cam, plan, lenses, repair_failures, camera):
    """Force IR/day night vision when the plan asks for it."""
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

def _repair_person_detection(cam, plan, lenses, reliability_config, repair_failures,
                             camera, repaired):
    """Re-assert AI person detection (and its sensitivity) every pass."""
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

def _repair_vehicle_detection(cam, lenses, reliability_config, repair_failures, camera):
    """Re-assert vehicle detection OFF every pass."""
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

def _repair_ldc(cam, plan, reliability_config, repair_failures):
    """Re-assert lens distortion correction."""
    if plan.ldc is not None and _repair_allowed(reliability_config, "ldc"):
        if hasattr(cam, "setLensDistortionCorrection"):
            _repair("ldc", lambda: cam.setLensDistortionCorrection(plan.ldc),
                    repair_failures)

def _repair_tamper_detection(cam, plan, lenses, reliability_config, repair_failures,
                             camera):
    """Re-assert tamper detection, per lens on a dual-lens camera."""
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

def _repair_whitelamp_config(cam, plan, lenses, reliability_config, repair_failures,
                            camera):
    """Re-assert the white lamp configuration, per lens on a dual-lens camera."""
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

def _repair_night_vision_mode(cam, plan, lenses, repair_failures, camera):
    """Re-assert the firmware night-vision mode."""
    if (plan.night_vision_mode is not None and lenses is not None
            and hasattr(cam, "setNightVisionModeConfig")):
        _repair_lens_setting(
            cam, lenses, "night_vision_mode",
            lambda value: value != plan.night_vision_mode,
            lambda chn: cam.setNightVisionModeConfig(plan.night_vision_mode, chn_id=chn),
            repair_failures, camera)
    elif plan.night_vision_mode is not None and hasattr(cam, "setNightVisionModeConfig"):
        _apply_night_vision_mode(cam, plan.night_vision_mode, camera, repair_failures)

def _recall_scheduled_preset(cam, plan, privacy_on, hold, linkage, motion_refusals,
                            camera):
    """Recall the planned preset unless the motion arbiter holds it back."""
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
    _repair_motion_sensitivity(cam, plan, lenses, repair_failures, camera)
    _repair_day_night_mode(cam, plan, lenses, repair_failures, camera)
    _repair_person_detection(cam, plan, lenses, reliability_config, repair_failures,
                             camera, repaired)
    _repair_vehicle_detection(cam, lenses, reliability_config, repair_failures, camera)
    _repair_ldc(cam, plan, reliability_config, repair_failures)
    _repair_tamper_detection(cam, plan, lenses, reliability_config, repair_failures,
                             camera)
    _repair_whitelamp_config(cam, plan, lenses, reliability_config, repair_failures,
                             camera)
    _repair_night_vision_mode(cam, plan, lenses, repair_failures, camera)
    _recall_scheduled_preset(cam, plan, privacy_on, hold, linkage, motion_refusals, camera)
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


def _int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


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
