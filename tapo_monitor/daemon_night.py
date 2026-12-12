"""Night, outage, digest and recall helpers split out of ``daemon.py``.

Re-exported from :mod:`tapo_monitor.daemon`, so ``daemon.<name>`` keeps working.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import datetime
from typing import TYPE_CHECKING

from . import notify, scheduling, twin
from .config import CameraConfig

if TYPE_CHECKING:
    from .daemon import MonitorState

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


def effective_night(cfg: CameraConfig, astronomical_night: bool) -> bool:
    """Apply the camera's explicit schedule to the shared astronomical decision."""
    if cfg.schedule == "always_day":
        return False
    if cfg.schedule == "always_night":
        return True
    return astronomical_night


RECALL_REPEAT_SECONDS = 1800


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


def update_outage(state: MonitorState, name, ok, now, threshold):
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


def _night_at(ts):
    """The astral night gate at a past moment (``scheduling.is_night`` for that time)."""
    return scheduling.is_night(datetime.fromtimestamp(ts).astimezone())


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
