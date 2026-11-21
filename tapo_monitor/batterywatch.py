"""Battery level notices and a silence check for a ``batterywake`` camera. Pure.

The level is read from the login the daemon makes on every wake anyway, so this never
costs the camera an extra login. A notice is sent once each time the level falls below a
threshold and is armed again once it is back above the threshold plus :data:`REARM`.
The drain rate is a straight line through the readings of the last week; it is only
reported when the readings span at least a day and the level actually fell.
"""

from __future__ import annotations

LEVELS = (30, 15)
REARM = 5
KEEP_SECONDS = 8 * 86400
MIN_SPAN_SECONDS = 86400
MAX_READINGS = 400


def new_state():
    return {"readings": [], "announced": [], "low_flag": False,
            "last_wake": None, "silent_announced": False}


def clean(raw):
    """A well-formed state from whatever was persisted."""
    state = new_state()
    if not isinstance(raw, dict):
        return state
    rows = []
    for item in raw.get("readings") or []:
        try:
            ts, pct = float(item[0]), float(item[1])
        except (TypeError, ValueError, IndexError, KeyError):
            continue
        if 0 <= pct <= 100:
            rows.append([ts, pct])
    state["readings"] = rows[-MAX_READINGS:]
    state["announced"] = sorted({int(x) for x in raw.get("announced") or []
                                 if isinstance(x, (int, float)) and not isinstance(x, bool)})
    state["low_flag"] = raw.get("low_flag") is True
    last = raw.get("last_wake")
    state["last_wake"] = float(last) if isinstance(last, (int, float)) and not isinstance(
        last, bool) else None
    state["silent_announced"] = raw.get("silent_announced") is True
    return state


def drain_per_day(readings):
    """Percent lost per day over the readings, or None when it cannot be told."""
    if len(readings) < 2:
        return None
    first, last = readings[0], readings[-1]
    span = last[0] - first[0]
    if span < MIN_SPAN_SECONDS:
        return None
    n = len(readings)
    mean_t = sum(r[0] for r in readings) / n
    mean_p = sum(r[1] for r in readings) / n
    var = sum((r[0] - mean_t) ** 2 for r in readings)
    if var <= 0:
        return None
    slope = sum((r[0] - mean_t) * (r[1] - mean_p) for r in readings) / var   # % per second
    per_day = -slope * 86400
    return per_day if per_day > 0 else None


def observe(state, now, percent, *, low_flag=False, charging=False, name="doorbell"):
    """Record one reading and return the notices it calls for (list of text lines)."""
    notices = []
    try:
        percent = float(percent)
    except (TypeError, ValueError):
        return notices
    if not 0 <= percent <= 100:
        return notices
    state["readings"] = [r for r in state["readings"] if now - r[0] <= KEEP_SECONDS]
    state["readings"].append([now, percent])
    state["readings"] = state["readings"][-MAX_READINGS:]
    announced = set(state["announced"])
    if charging:
        announced = set()
    else:
        for level in LEVELS:
            if percent <= level and level not in announced:
                announced.add(level)
                rate = drain_per_day(state["readings"])
                tail = ""
                if rate:
                    tail = f", about {rate:.1f} % a day, roughly {percent / rate:.0f} days left"
                notices.append(f"🔋 {name}: battery at {percent:.0f} %{tail}")
            elif percent > level + REARM:
                announced.discard(level)
    state["announced"] = sorted(announced)
    if low_flag and not state["low_flag"]:
        notices.append(f"🔋 {name}: the camera reports a low battery")
    state["low_flag"] = bool(low_flag)
    return notices


def silent(state, now, hours, *, name="doorbell"):
    """A notice when the camera has not woken for ``hours`` hours, once per silence."""
    last = state.get("last_wake")
    if not hours or last is None:
        return None
    quiet = now - last
    if quiet >= hours * 3600:
        if state["silent_announced"]:
            return None
        state["silent_announced"] = True
        return (f"🔕 {name}: no wake-up or event for {quiet / 3600:.0f} h "
                "(battery empty, off the network, or simply quiet)")
    state["silent_announced"] = False
    return None


def woke(state, now):
    state["last_wake"] = float(now)
    state["silent_announced"] = False
