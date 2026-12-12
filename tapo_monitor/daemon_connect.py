"""Camera connect, failover and rediscovery split out of daemon.py.

Re-exported from :mod:`tapo_monitor.daemon`, so ``daemon.<name>`` keeps working.
"""

from __future__ import annotations

import logging
import math
import time as _time

from . import (
    camera,
    health,
    logsafe,
    rediscover,
    reolink,
    stopcontrol,
)
from .backoff import capped_exp
from .config import (
    CameraConfig,
    resolve_camera_credentials,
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
from .daemon_night import recall_failure_repeat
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

# Keyed by (camera, preset): what the last logged refusal said, when it was logged, and
# how many identical ones have been swallowed since.
_recall_state: dict = {}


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


def backoff_seconds(fails, base=60, cap=1800):
    """Exponential connect backoff: base, 2·base, 4·base … capped at ``cap``.

    Pure. ``fails`` is the count of *consecutive* failures (1 after the first).
    The C560WS locks out a source IP for ~30 min after repeated failed logins, so
    backing off (rather than retrying every 60 s tick) avoids deepening a lockout.
    """
    if fails < 1:
        return 0
    return capped_exp(base, fails - 1, cap)


# Consecutive failed pings (one per control pass) before another host candidate is tried.
FAILOVER_AFTER_FAILS = 2


# A candidate that answered TCP but is another device is not retried for this long.
FAILOVER_REJECT_SECONDS = 600


PRIMARY_PROBE_INTERVAL = 60    # seconds between TCP probes of a failed-over camera's primary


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


def _note_network_state(cfg, state, reachable, now):
    """Record the ping result and log reachability transitions."""
    if state is None:
        return
    name = cfg.name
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


def _login_client(cfg, state, cam_clients):
    """Reuse the cached stop-control client when it is healthy, else log in afresh."""
    name = cfg.name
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


def _note_connect_failure(state, name, err, now):
    """Count a failed login and back the camera off until the next attempt."""
    fails = state.connect_fails.get(name, 0) + 1
    state.connect_fails[name] = fails
    wait = max(backoff_seconds(fails),
               camera.authentication_retry_after(err) or 0)
    if now is not None:
        state.connect_backoff_until[name] = now + wait
    log.warning("connect %s failed (#%d): %s; backing off %ds", name, fails,
                logsafe.describe(err), wait)


def _attach_stop_control(cfg, state, cam_clients, client):
    """Create or reuse the rotation stop controller and start it on this client."""
    name = cfg.name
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
        _note_network_state(cfg, state, reachable, now)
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

        client, err = _login_client(cfg, state, cam_clients)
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
                client, err = _login_client(cfg, state, cam_clients)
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
        if state is not None and client is None and not auth_failed:
            _note_connect_failure(state, name, err, now)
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
            _attach_stop_control(cfg, state, cam_clients, client)
        return client, err

    return connect
