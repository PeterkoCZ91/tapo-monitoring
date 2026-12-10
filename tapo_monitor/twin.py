"""Camera Digital Twin orchestration and private local persistence.

The low-level camera reads live in :mod:`tapo_monitor.capabilities`; the comparison
algorithm lives in :mod:`tapo_monitor.drift`.  This module translates the few states the
daemon actively controls into a stable desired/actual contract and persists the latest
redacted fleet view for offline CLI inspection.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Mapping

from . import capabilities, drift

SCHEMA_VERSION = 1
# Bounded so the always-rewritten state file cannot grow without limit when a camera flaps.
HISTORY_LIMIT = 50
_HHMM = re.compile(r"[0-2][0-9]:[0-5][0-9]")


def default_state_path(env=None, home=None):
    """Return the twin-state path, honoring TAPO_TWIN_STATE_FILE and XDG."""
    env = os.environ if env is None else env
    override = env.get("TAPO_TWIN_STATE_FILE")
    if override:
        return os.path.expanduser(override)
    state_home = env.get("XDG_STATE_HOME")
    if not state_home:
        home = home or env.get("HOME") or os.path.expanduser("~")
        state_home = os.path.join(home, ".local", "state")
    return os.path.join(state_home, "tapo-monitor", "twin.json")


def evaluate_snapshot(camera_name, plan, snapshot):
    """Return desired/actual/drift dictionaries for one camera snapshot."""
    desired = {
        # A camera in privacy mode is not monitoring anything. It is a legitimate thing
        # for someone to switch on, which is exactly why it has to be reported: the
        # drift report fires on the transition, so it says so once when it goes on and
        # once when it comes back, instead of every control pass.
        "privacy.enabled": False,
        "detection.person.enabled": True,
        "detection.vehicle.enabled": False,
        "detection.motion.enabled": True,
        "detection.motion.sensitivity": int(plan.motion_sensitivity),
        "tracking.auto.enabled": bool(plan.autotrack_on),
        "clock.synchronized": True,
    }
    actual = {
        "privacy.enabled": _enabled(_probe_value(snapshot, "privacy", "lens_mask")),
        "detection.person.enabled": _enabled(_probe_value(snapshot, "detection", "person")),
        "detection.vehicle.enabled": _enabled(
            _probe_value(snapshot, "detection", "vehicle")
        ),
        "detection.motion.enabled": _enabled(_probe_value(snapshot, "detection", "motion")),
        "detection.motion.sensitivity": _sensitivity(
            _probe_value(snapshot, "detection", "motion")
        ),
        "tracking.auto.enabled": _enabled(_probe_value(snapshot, "track", "auto_target")),
        "clock.synchronized": _clock_synced(
            _probe_value(snapshot, "basic", "clock_correction")
        ),
    }
    severities = {
        "privacy.enabled": "critical",
        "detection.person.enabled": "critical",
        "detection.vehicle.enabled": "warning",
        "detection.motion.enabled": "critical",
        "detection.motion.sensitivity": "warning",
        "tracking.auto.enabled": "critical",
        "clock.synchronized": "warning",
    }
    if getattr(plan, "tamper_detection", None) is not None:
        desired["detection.tamper.enabled"] = bool(plan.tamper_detection)
        actual["detection.tamper.enabled"] = _enabled(
            _probe_value(snapshot, "detection", "tamper")
        )
        severities["detection.tamper.enabled"] = "critical"
    if getattr(plan, "ldc", None) is not None:
        desired["video.ldc.enabled"] = bool(plan.ldc)
        actual["video.ldc.enabled"] = _enabled(
            _probe_value(snapshot, "video", "ldc")
        )
        severities["video.ldc.enabled"] = "warning"
    if getattr(plan, "whitelamp_force_time", None) is not None:
        desired["light.whitelamp.force_time"] = int(plan.whitelamp_force_time)
        cfg_val = _probe_value(snapshot, "light", "whitelamp_config")
        actual_val = drift.UNKNOWN
        if isinstance(cfg_val, Mapping):
            raw_wtl = cfg_val.get("wtl_force_time", drift.UNKNOWN)
            try:
                actual_val = int(raw_wtl)
            except (TypeError, ValueError):
                actual_val = drift.UNKNOWN
        actual["light.whitelamp.force_time"] = actual_val
        severities["light.whitelamp.force_time"] = "warning"
    if getattr(plan, "smarttrack", None):
        smart_val = _probe_value(snapshot, "track", "smart_config")
        if isinstance(smart_val, Mapping):
            st_info = (
                smart_val.get("smart_track", {}).get("smart_track_info")
                if isinstance(smart_val.get("smart_track"), Mapping)
                else smart_val.get("smart_track_info")
            )
            if isinstance(st_info, Mapping):
                if "pet_enabled" in st_info:
                    desired["tracking.smart.pet_enabled"] = ("pet" in plan.smarttrack)
                    actual["tracking.smart.pet_enabled"] = _enabled(st_info.get("pet_enabled"))
                    severities["tracking.smart.pet_enabled"] = "warning"
                if "vehicle_enabled" in st_info:
                    desired["tracking.smart.vehicle_enabled"] = ("vehicle" in plan.smarttrack)
                    actual["tracking.smart.vehicle_enabled"] = _enabled(st_info.get("vehicle_enabled"))
                    severities["tracking.smart.vehicle_enabled"] = "warning"
    if getattr(plan, "firmware_auto_upgrade", None) is not None:
        # Report only: the monitor never writes this setting, whichever way it drifts.
        desired["firmware.auto_upgrade.enabled"] = bool(plan.firmware_auto_upgrade)
        actual["firmware.auto_upgrade.enabled"] = _auto_upgrade_enabled(
            _probe_value(snapshot, "firmware", "auto_upgrade"))
        severities["firmware.auto_upgrade.enabled"] = "warning"
    expected_mode = getattr(plan, "night_vision_expect", None)
    if isinstance(expected_mode, str):
        # Report only, never written back: a drifted mode is for a person to judge.
        desired["light.night_vision.mode"] = expected_mode
        actual["light.night_vision.mode"] = night_vision_mode(snapshot)
        severities["light.night_vision.mode"] = "warning"
    _dual_lens_paths(snapshot, desired, actual, severities)
    report = drift.evaluate_drift(
        desired, actual, severities=severities, scope=str(camera_name)
    )
    return {"desired": desired, "actual": _json_actual(actual), "drift": report.to_dict()}


_MODE_NAME = re.compile(r"[a-z][a-z0-9_]{0,39}")


def night_vision_mode(snapshot):
    """The night-vision mode string one snapshot read, or ``drift.UNKNOWN``. Pure.

    ``getNightVisionModeConfig`` answers ``{"image": {"switch": {"night_vision_mode":
    ...}}}``; a lens-level answer may be flat. Anything else (empty, keyed by channel, a
    non-string) is unknown, never a guess.
    """
    value = _probe_value(snapshot, "light", "night_vision_mode")
    if value is drift.UNSUPPORTED:
        return value
    if not isinstance(value, Mapping):
        return drift.UNKNOWN
    node = value
    for key in ("image", "switch"):
        inner = node.get(key)
        if isinstance(inner, Mapping):
            node = inner
    mode = node.get("night_vision_mode")
    if isinstance(mode, str) and _MODE_NAME.fullmatch(mode):
        return mode
    return drift.UNKNOWN


def lamp_status(snapshot):
    """``(lit, rest_time)`` from the snapshot's ``getWhitelampStatus``, ``(None, None)`` if unread."""
    value = _probe_value(snapshot, "light", "whitelamp_status")
    if not isinstance(value, Mapping):
        return None, None
    raw = value.get("status")
    if isinstance(raw, bool):
        lit = int(raw)
    elif isinstance(raw, (int, str)) and str(raw) in ("0", "1"):
        lit = int(raw)
    else:
        return None, None
    rest = value.get("rest_time")
    try:
        rest = int(rest)
    except (TypeError, ValueError):
        rest = None
    return lit, rest


def lamp_without_cause(snapshot, *, expected_mode, detected_recently):
    """Why a lit white lamp has no cause, or None. Pure.

    ``expected_mode`` None means the config owns the night-vision setting (explicit key or
    software light_trigger): no claim. A lamp lit while the camera is in plain IR is always
    an anomaly; in any other mode it needs a camera detection shortly before, and
    ``detected_recently`` None (no ledger to ask) is unknown, not a claim.
    """
    if expected_mode is None:
        return None
    lit, _rest = lamp_status(snapshot)
    if lit != 1:
        return None
    mode = night_vision_mode(snapshot)
    effective = mode if isinstance(mode, str) else expected_mode
    if effective == "inf_night_vision":
        return "lit_in_ir_mode"
    if detected_recently is False:
        return "no_detection"
    return None


def state_changes(previous, current, *, at):
    """Lamp status and night-vision mode transitions between two fleet entries. Pure.

    Kept apart from :func:`transitions` so a flapping lamp cannot crowd health and drift out
    of the bounded history. A change needs a known value on both sides; ``rest_time`` is the
    remaining lamp seconds at the new observation and never triggers a change by itself.
    """
    if not previous or not current:
        return ()
    old, new = previous.get("snapshot") or {}, current.get("snapshot") or {}
    changes = []
    old_mode, new_mode = night_vision_mode(old), night_vision_mode(new)
    if isinstance(old_mode, str) and isinstance(new_mode, str) and old_mode != new_mode:
        changes.append({"at": float(at), "kind": "state", "key": "night_vision_mode",
                        "from": old_mode, "to": new_mode})
    old_lit, _ = lamp_status(old)
    new_lit, rest = lamp_status(new)
    if old_lit is not None and new_lit is not None and old_lit != new_lit:
        item = {"at": float(at), "kind": "state", "key": "whitelamp_status",
                "from": old_lit, "to": new_lit}
        if rest is not None:
            item["rest_time"] = rest
        changes.append(item)
    return tuple(changes)


def _dual_lens_paths(snapshot, desired, actual, severities):
    """Add the multi-lens drift paths when the snapshot read them. Mutates the dicts.

    Only a snapshot taken with lens channels (see ``capabilities.collect_snapshot``) has
    the ``dual_cam`` / ``detection_chn`` groups, so a single-lens camera's evaluation is
    unchanged. The firmware lens linkage is what points the pan/tilt lens at a person;
    switched off, that lens just sits there, which is worth a warning. AI person
    detection is read per lens because a setter without ``chn_id`` reaches channel 1
    only, so the pan/tilt lens can lose it unseen.
    """
    groups = snapshot.get("groups") if isinstance(snapshot, Mapping) else None
    if not isinstance(groups, Mapping):
        return
    if "dual_cam" in groups:
        linkage = _probe_value(snapshot, "dual_cam", "linkage")
        if isinstance(linkage, Mapping):
            inner = linkage.get("dual_cam_linkage", linkage)
            if isinstance(inner, Mapping):
                linkage = inner.get("linkage_state", inner)
        desired["dual_cam.linkage.enabled"] = True
        actual["dual_cam.linkage.enabled"] = _enabled(linkage)
        severities["dual_cam.linkage.enabled"] = "warning"
    if "detection_chn" in groups:
        person = _probe_value(snapshot, "detection_chn", "person")
        if isinstance(person, Mapping):
            for chn in sorted(person, key=str):
                path = f"detection.person.chn{chn}.enabled"
                desired[path] = True
                actual[path] = _enabled(person[chn])
                severities[path] = "critical"


def firmware_info(snapshot):
    """The firmware version and auto-upgrade setting read by one snapshot. Pure.

    ``auto_upgrade`` is True/False only for an answer the camera actually gave
    (``getFirmwareAutoUpgradeConfig``: ``{"auto_upgrade": {"common": {"enabled": "on",
    "time": "03:00", ...}}}``); anything else is ``None``, never a guess.
    """
    version = None
    info = _probe_value(snapshot, "basic", "info")
    if isinstance(info, Mapping):
        device = info.get("device_info")
        basic = device.get("basic_info") if isinstance(device, Mapping) else None
        raw = basic.get("sw_version") if isinstance(basic, Mapping) else None
        if isinstance(raw, str) and raw.strip():
            version = raw.strip()
    common = _auto_upgrade_common(_probe_value(snapshot, "firmware", "auto_upgrade"))
    enabled = _auto_upgrade_enabled(common)
    raw_time = common.get("time") if isinstance(common, Mapping) else None
    window = raw_time if isinstance(raw_time, str) and _HHMM.fullmatch(raw_time) else None
    return {"version": version,
            "auto_upgrade": enabled if isinstance(enabled, bool) else None,
            "auto_upgrade_time": window}


def firmware_text(info):
    """``"<version>, auto-upgrade: on (03:00)"`` / ``off`` / ``unknown``. Pure."""
    info = info if isinstance(info, Mapping) else {}
    version = info.get("version") or "unknown"
    return f"{version}, auto-upgrade: {auto_upgrade_text(info)}"


def auto_upgrade_text(info):
    """``on (03:00)``, ``on``, ``off`` or ``unknown`` for a :func:`firmware_info`. Pure."""
    enabled = info.get("auto_upgrade") if isinstance(info, Mapping) else None
    if enabled is True:
        window = info.get("auto_upgrade_time")
        return f"on ({window})" if window else "on"
    if enabled is False:
        return "off"
    return "unknown"


def entry_firmware_version(entry):
    """The firmware version a persisted fleet entry recorded, or None. Pure.

    Entries written before the ``firmware`` block existed still carry the snapshot.
    """
    if not isinstance(entry, Mapping):
        return None
    block = entry.get("firmware")
    if isinstance(block, Mapping):
        return block.get("version")
    return firmware_info(entry.get("snapshot") or {}).get("version")


def last_firmware_change(entry):
    """The newest ``firmware`` history transition of a fleet entry, or None. Pure."""
    history = entry.get("history") if isinstance(entry, Mapping) else None
    for item in reversed(history or []):
        if isinstance(item, Mapping) and item.get("kind") == "firmware":
            return item
    return None


def cameras_in_privacy(fleet):
    """Names whose last snapshot read privacy mode as ON. Pure.

    Only a value the probe actually returned counts: `unknown` is also what an
    unreachable camera looks like, and a camera nobody could read still needs its aim
    repaired. Callers use this to skip motor calls a parked lens can only refuse.
    """
    names = set()
    if not isinstance(fleet, Mapping):
        return names
    for name, entry in fleet.items():
        if not isinstance(entry, Mapping):
            continue
        actual = entry.get("actual")
        if isinstance(actual, Mapping) and actual.get("privacy.enabled") is True:
            names.add(str(name))
    return names


def privacy_from_reading(value):
    """``True``/``False`` for a raw ``getPrivacyMode`` answer, ``None`` when unreadable. Pure.

    The same parsing the twin applies to its probe, for callers that read the switch
    themselves; ``None`` means "not known" and must never be taken for "parked".
    """
    result = _enabled(value)
    return result if isinstance(result, bool) else None


def _alertable_paths(entry):
    results = (entry or {}).get("drift", {}).get("results", [])
    return {str(item.get("path", "")) for item in results
            if isinstance(item, Mapping) and item.get("alertable")}


def transitions(previous, current, *, at):
    """Changes between two consecutive observations of one camera. Pure.

    A snapshot answers "what is wrong now"; only a transition answers "since when", which
    is what an operator reconstructing an incident actually needs. Reported changes are
    the aggregate health status and each drift path opening or clearing.

    The first observation of a camera has nothing to compare against, so it yields no
    transitions rather than a synthetic "appeared" entry.
    """
    if not previous:
        return ()
    changes = []
    was = str((previous.get("health") or {}).get("status", "unknown"))
    now_status = str((current.get("health") or {}).get("status", "unknown"))
    if was != now_status:
        changes.append({"at": float(at), "kind": "health", "from": was, "to": now_status})
    before, after = _alertable_paths(previous), _alertable_paths(current)
    for path in sorted(after - before):
        changes.append({"at": float(at), "kind": "drift", "event": "opened", "path": path})
    for path in sorted(before - after):
        changes.append({"at": float(at), "kind": "drift", "event": "cleared", "path": path})
    # A firmware update is worth a line in the history (a new firmware may log in
    # differently), but it is not a fault: it never becomes drift. Only two versions
    # actually read count; an unreadable one is not a change.
    old_fw, new_fw = entry_firmware_version(previous), entry_firmware_version(current)
    if old_fw and new_fw and old_fw != new_fw:
        changes.append({"at": float(at), "kind": "firmware", "from": old_fw, "to": new_fw})
    return tuple(changes)


def extend_history(history, new_items, *, limit=HISTORY_LIMIT):
    """Append transitions to a bounded history, dropping the oldest first. Pure.

    The bound is what makes this safe to keep in the same always-rewritten state file:
    the entry cannot grow without limit no matter how long a camera flaps.
    """
    combined = [item for item in (history or []) if isinstance(item, Mapping)]
    combined.extend(new_items)
    return combined[-max(1, int(limit)):] if combined else []


def fleet_entry(*, captured_at, snapshot, health, evaluation, previous=None):
    """Build one fully JSON-safe persisted fleet entry.

    ``previous`` is that camera's last entry; passing it carries the bounded transition
    history forward and appends whatever changed since. Omitting it keeps the entry a pure
    snapshot, which is what a one-shot probe wants.
    """
    entry = {
        "captured_at": float(captured_at),
        "snapshot": snapshot,
        "health": health.to_dict() if hasattr(health, "to_dict") else health,
        **evaluation,
        "firmware": firmware_info(snapshot),
    }
    if previous is not None:
        entry["history"] = extend_history(
            previous.get("history"), transitions(previous, entry, at=captured_at)
        )
    return capabilities.redact(entry)


def save_state(path, cameras, logger=None):
    """Atomically persist a redacted fleet twin with mode 0600."""
    directory = os.path.dirname(os.path.abspath(path))
    temp_path = None
    try:
        os.makedirs(directory, mode=0o700, exist_ok=True)
        fd, temp_path = tempfile.mkstemp(prefix=".twin-", dir=directory, text=True)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(
                {"version": SCHEMA_VERSION, "cameras": capabilities.redact(cameras)},
                fh,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temp_path, path)
        temp_path = None
        return True
    except (OSError, TypeError, ValueError) as exc:
        if logger is not None:
            logger.warning("digital twin state save failed: %s", type(exc).__name__)
        return False
    finally:
        if temp_path is not None:
            try:
                os.unlink(temp_path)
            except OSError:
                pass


def load_state(path, logger=None):
    """Load and minimally validate a fleet twin; return an empty fleet on failure."""
    try:
        with open(path, encoding="utf-8") as fh:
            payload = json.load(fh)
        if not isinstance(payload, Mapping) or payload.get("version") != SCHEMA_VERSION:
            raise ValueError("unsupported digital twin state version")
        cameras = payload.get("cameras")
        if not isinstance(cameras, Mapping):
            raise ValueError("digital twin cameras must be an object")
        return {str(name): value for name, value in cameras.items() if isinstance(value, Mapping)}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        if logger is not None:
            logger.warning("digital twin state load failed: %s", type(exc).__name__)
        return {}


def alertable_keys(evaluation):
    """Return stable keys for currently alertable drift results."""
    results = evaluation.get("drift", {}).get("results", [])
    return {str(item["key"]) for item in results
            if isinstance(item, Mapping) and item.get("alertable") and item.get("key")}


def alertable_results(evaluation):
    """Return alertable drift result dictionaries in deterministic path order."""
    results = evaluation.get("drift", {}).get("results", [])
    return sorted(
        (item for item in results if isinstance(item, Mapping) and item.get("alertable")),
        key=lambda item: str(item.get("path", "")),
    )


def actionable_results(evaluation):
    """Exclude only an observed OFF owned by the guard when this probe was taken.

    Keep the raw drift report intact. In particular ON when OFF was requested is
    never an expected safety state and must remain alertable.
    """
    inhibition = evaluation.get("tracking_inhibition")
    owned = isinstance(inhibition, Mapping) and inhibition.get("active") is True
    return [item for item in alertable_results(evaluation)
            if not (owned and item.get("path") == "tracking.auto.enabled"
                    and item.get("expected") is True and item.get("actual") is False)]


def _probe_value(snapshot, group, name):
    try:
        result = snapshot["groups"][group][name]
    except (KeyError, TypeError):
        return drift.UNKNOWN
    if not isinstance(result, Mapping):
        return drift.UNKNOWN
    if result.get("state") != "available":
        try:
            info = snapshot["groups"]["basic"]["info"]
        except (KeyError, TypeError):
            info = None
        basic_info = info.get("value") if isinstance(info, Mapping) else None
        if (isinstance(info, Mapping) and info.get("state") == "available"
                and capabilities.verified_unsupported_operation(basic_info, group, name, result)):
            return drift.UNSUPPORTED
        return drift.UNSUPPORTED if result.get("reason") == "missing_method" else drift.UNKNOWN
    return result.get("value", drift.UNKNOWN)


def _enabled(value):
    if value in (drift.UNKNOWN, drift.UNSUPPORTED):
        return value
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        if value.lower() in {"on", "true", "1", "enabled"}:
            return True
        if value.lower() in {"off", "false", "0", "disabled"}:
            return False
    if not isinstance(value, Mapping):
        return drift.UNKNOWN
    raw = value.get("enabled", drift.UNKNOWN)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        if raw.lower() in {"on", "true", "1", "enabled"}:
            return True
        if raw.lower() in {"off", "false", "0", "disabled"}:
            return False
    return drift.UNKNOWN


def _auto_upgrade_common(value):
    if not isinstance(value, Mapping):
        return value
    inner = value.get("auto_upgrade", value)
    if isinstance(inner, Mapping):
        inner = inner.get("common", inner)
    return inner


def _auto_upgrade_enabled(value):
    common = _auto_upgrade_common(value)
    if not isinstance(common, Mapping):
        return common if common in (drift.UNKNOWN, drift.UNSUPPORTED) else drift.UNKNOWN
    return _enabled(common)


def _sensitivity(value):
    if value in (drift.UNKNOWN, drift.UNSUPPORTED):
        return value
    if not isinstance(value, Mapping):
        return drift.UNKNOWN
    raw = value.get("digital_sensitivity", value.get("sensitivity", drift.UNKNOWN))
    try:
        return int(raw)
    except (TypeError, ValueError):
        return drift.UNKNOWN


def _clock_synced(value, max_skew=5.0):
    if value in (drift.UNKNOWN, drift.UNSUPPORTED):
        return value
    if isinstance(value, Mapping):
        value = value.get("seconds", value.get("time_correction", value.get("offset", drift.UNKNOWN)))
        if value in (drift.UNKNOWN, drift.UNSUPPORTED):
            return value
    if isinstance(value, bool):
        # pytapo's getTimeCorrection answers False for an unreadable clock; float(False)
        # would read as a perfect 0.0 s offset.
        return drift.UNKNOWN
    try:
        offset = float(value)
        return abs(offset) <= max_skew
    except (TypeError, ValueError):
        return drift.UNKNOWN


def _json_actual(actual):
    return {
        path: (
            value.value
            if value is drift.UNKNOWN or value is drift.UNSUPPORTED
            else value
        )
        for path, value in actual.items()
    }
