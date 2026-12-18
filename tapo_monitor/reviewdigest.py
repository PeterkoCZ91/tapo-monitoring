"""Opt-in daily Telegram digest of the corroboration review log.

The review log (``TAPO_REVIEW_LOG_DIR``) quietly accumulates the frames corroboration
suppressed — exactly the evidence needed to judge whether holds are dropping ghosts or
people, and exactly the folder nobody opens. When ``TAPO_REVIEW_DIGEST_TIME`` is set to
a local ``HH:MM``, the daemon sends one summary message per day at that time, plus the
few highest-scoring suppressed frames, so the day's holds walk into Telegram on their
own. A digest goes out even on a quiet day: silence must mean "nothing suppressed",
never "the digest broke".

Best-effort like the rest of the sent-log family: a failure logs and returns, it never
raises into the daemon loop, and a failed send retries on the next tick rather than
being marked done.
"""

import json
import logging
import math
import os
import re
import time
from pathlib import Path

from . import ledger, notify, sentlog, twin
from .shadowscan import SUMMARY_MAX_AGE, SUMMARY_NAME

# Seconds a producer clock may run ahead of ours before its timestamp is rejected.
CLOCK_SKEW = 10

log = logging.getLogger(__name__)

ENV_TIME = "TAPO_REVIEW_DIGEST_TIME"
ENV_MAX_PHOTOS = "TAPO_REVIEW_DIGEST_MAX_PHOTOS"
ENV_PROBLEMS_ONLY = "TAPO_REVIEW_DIGEST_PROBLEMS_ONLY"
ENV_LOG_ONLY = "TAPO_REVIEW_DIGEST_LOG_ONLY"
ENV_EXPECTED_FINGERPRINT = "TAPO_EXPECTED_FINGERPRINT"
DEFAULT_MAX_PHOTOS = 4
# Scorer failures below this share of requests are noise (a handful of timeouts in
# 190k requests), shown in the detail line but not worth a "degraded" headline.
SCORER_FAILURE_RATE_LIMIT = 0.01
WINDOW_SECONDS = 86400.0
STATE_NAME = ".digest-sent"
SCORER_BASELINE_NAME = ".digest-scorer"


def digest_time_from_env(env=None):
    """Configured local send time as ``(hour, minute)``, or None when off/garbage."""
    env = os.environ if env is None else env
    raw = (env.get(ENV_TIME) or "").strip()
    try:
        hour, minute = (int(part) for part in raw.split(":"))
    except ValueError:
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour, minute


def max_photos_from_env(env=None):
    """Photo cap per digest; falls back to the default on missing/garbage input."""
    env = os.environ if env is None else env
    try:
        return max(0, int(env[ENV_MAX_PHOTOS]))
    except (KeyError, TypeError, ValueError):
        return DEFAULT_MAX_PHOTOS


def expected_fingerprint_from_env(env=None):
    """Fingerprint of the intended release, or None when no expectation is set. Pure.

    Whitespace is stripped because the value is typically pasted from ``tapo-monitor
    version`` output into a unit file; the compare itself happens case-insensitively in
    ``fleet_lines``.
    """
    env = os.environ if env is None else env
    return (env.get(ENV_EXPECTED_FINGERPRINT) or "").strip() or None


def _day(now):
    return time.strftime("%Y-%m-%d", time.localtime(now))


def due(now, hhmm, last_day):
    """True when today's digest time has passed and today's digest is unsent. Pure."""
    local = time.localtime(now)
    if (local.tm_hour, local.tm_min) < tuple(hhmm):
        return False
    return last_day != _day(now)


def last_sent_day(review_dir):
    """Day stamp of the last delivered digest, or None."""
    try:
        with open(os.path.join(review_dir, STATE_NAME), encoding="utf-8") as f:
            return f.read().strip() or None
    except OSError:
        return None


def mark_sent(review_dir, now):
    """Record that today's digest went out (best-effort)."""
    tmp = os.path.join(review_dir, STATE_NAME + ".tmp")
    try:
        os.makedirs(review_dir, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(_day(now))
        os.replace(tmp, os.path.join(review_dir, STATE_NAME))
    except OSError:
        log.warning("review digest: could not write state; it will be resent",
                    exc_info=True)


def collect(review_dir, now, window=WINDOW_SECONDS):
    """Review-log index entries from the last ``window`` seconds, oldest first."""
    entries = []
    try:
        with open(os.path.join(review_dir, sentlog.INDEX_NAME), encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        return entries
    for line in lines:
        try:
            record = json.loads(line)
            ts = float(record["ts"])
        except (KeyError, TypeError, ValueError):
            continue
        if now - ts <= window and record.get("file"):
            entries.append(record)
    return entries


def _camera_stats(entries):
    cameras = {}
    for e in entries:
        cam = str(e.get("camera", "cam"))
        best = cameras.setdefault(cam, {"count": 0, "max": 0.0})
        best["count"] += 1
        try:
            best["max"] = max(best["max"], float(e.get("person", 0.0)))
        except (TypeError, ValueError):
            pass
    return cameras


def _camera_lines(cameras):
    lines = []
    for cam in sorted(cameras, key=lambda c: -cameras[c]["count"]):
        stats = cameras[cam]
        lines.append(f"{cam}: {stats['count']} (max p{stats['max']:.2f})")
    return lines


def is_drop_sample(entry):
    """True for a randomly sampled below-threshold frame (it carries ``sample_rate``). Pure.

    The hub poll's drops share the ``drop`` verdict but are archived in full and carry no
    rate, so they stay with the suppressed frames exactly as before.
    """
    return entry.get("verdict") == "drop" and "sample_rate" in entry


def build_summary(entries):
    """One-message digest text: total plus per-camera counts with the max score.

    Entries with ``verdict == "shadow"`` (the shadow scan's own miss candidates) are
    broken out into a separate section below the regular hold counts, and the random
    drop sample into a single count line: it is labelling material, and a random share of
    the day's empty frames must not read as suppressed alerts. Everything else (including
    entries with no verdict at all) keeps today's rendering unchanged. Pure.
    """
    sampled = [e for e in entries if is_drop_sample(e)]
    entries = [e for e in entries if not is_drop_sample(e)]
    if not entries:
        lines = ["\U0001f4cb Review digest: no suppressed frames in the last 24h"]
    else:
        holds = [e for e in entries if e.get("verdict") != "shadow"]
        shadow = [e for e in entries if e.get("verdict") == "shadow"]
        lines = [f"\U0001f4cb Review digest: {len(holds)} suppressed frame(s) in the last 24h"]
        lines.extend(_camera_lines(_camera_stats(holds)))
        if shadow:
            lines.append(f"shadow: {len(shadow)} miss candidate(s)")
            lines.extend(_camera_lines(_camera_stats(shadow)))
    if sampled:
        lines.append(f"drop sample: {len(sampled)} below-threshold frame(s) kept for labelling")
    return "\n".join(lines)


def alert_lines(sent_dir, now, window=WINDOW_SECONDS):
    """What actually reached the phone in the window, from the sent-log index.

    The index is the only durable record: an in-memory counter resets on every restart,
    and a restart is exactly when you most want to know what the day looked like. A
    refused delivery is counted apart, because an alert Telegram rejected did not happen.
    Returns [] when there is no sent log — silence beats an invented zero.
    """
    if not sent_dir:
        return []
    delivered, refused = {}, 0
    try:
        with open(os.path.join(sent_dir, sentlog.INDEX_NAME), encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        return []
    for line in lines:
        try:
            record = json.loads(line)
            ts = float(record["ts"])
        except (KeyError, TypeError, ValueError):
            continue
        if now - ts > window or not record.get("file"):
            continue
        if record.get("delivered", True):
            camera = str(record.get("camera", "cam"))
            delivered[camera] = delivered.get(camera, 0) + 1
        else:
            refused += 1
    total = sum(delivered.values())
    if not total and not refused:
        return ["alerts 24h: none"]
    detail = ", ".join(f"{cam} {delivered[cam]}"
                       for cam in sorted(delivered, key=lambda c: -delivered[c]))
    line = f"alerts 24h: {total} sent"
    if detail:
        line += f" ({detail})"
    if refused:
        line += f", {refused} undelivered"
    return [line]


def fleet_lines(health):
    """Render a fleet-health snapshot for the digest. Pure.

    Two rules decide everything here. It may only claim "OK" for what it actually looked
    at, so a subsystem the caller could not check (no recorder on this host, no scorer
    metrics) produces no line at all rather than a reassuring one. And any failed check
    takes the headline away: a heartbeat that says OK while a camera is unreachable is
    worse than no heartbeat, because it converts a silence you might notice into a
    confirmation you will trust.
    """
    if not isinstance(health, dict):
        return []
    problems, detail, unknown = [], [], []

    cameras = health.get("cameras") or {}
    # Three states, not two. Before the first control pass reachability is unknown, and
    # neither "unreachable" (cries wolf) nor silence (lets OK cover it) is honest.
    reachable = [n for n, s in sorted(cameras.items()) if (s or {}).get("reachable") is True]
    unreachable = [n for n, s in sorted(cameras.items())
                   if (s or {}).get("reachable") is False]
    unchecked = [n for n, s in sorted(cameras.items())
                 if (s or {}).get("reachable") is None]
    no_events = [n for n, s in sorted(cameras.items())
                 if (s or {}).get("reachable") is True and (s or {}).get("events") is False]
    clock_skew = [n for n, s in sorted(cameras.items())
                  if (s or {}).get("clock_skew")]
    for name, entry in sorted(cameras.items()):
        entry = entry or {}
        if entry.get("hub"):
            continue
        if "control_health" not in entry:
            if any((health.get("repairs") or {}).values()):
                unknown.append(name)
            continue
        control = entry.get("control_health")
        if not isinstance(control, dict):
            unknown.append(name)
            continue
        age, limit = control.get("age_s"), control.get("max_age_s")
        fresh = (isinstance(age, (int, float)) and isinstance(limit, (int, float))
                 and math.isfinite(age) and math.isfinite(limit) and 0 <= age <= limit)
        if fresh:
            inhibition = control.get("tracking_inhibition")
            if isinstance(inhibition, dict) and inhibition.get("active") is True:
                reason = inhibition.get("reason", "unknown")
                if reason == "pose_unavailable":
                    problems.append(f"{name} endstop hold after position loss")
                elif reason == "starting" or (inhibition.get("healthy") is False and reason != "suspended"):
                    problems.append(f"{name} endstop position unverified")
                else:
                    detail.append(f"{name} endstop safety hold ({reason})")
        if not fresh:
            unknown.append(name)
        elif control.get("drift", 0):
            problems.append(f"{name} control drift / {control.get('status', 'unknown')}")
        elif control.get("status") not in (None, "unknown", "ok"):
            causes = control.get("causes") or ()
            suffix = f" ({', '.join(str(c) for c in causes)})" if causes else ""
            problems.append(f"{name} {control.get('status')}{suffix}")
        elif control.get("status") != "ok" or control.get("drift") != 0:
            unknown.append(name)
    if unknown:
        detail.append("current control health unknown: " + ", ".join(unknown))
    def _hub_note(name):
        entry = cameras.get(name) or {}
        age = entry.get("hub_age")
        if not entry.get("hub") or age is None:
            return ""
        return f" (hub last answered {notify.format_duration(age)} ago)"

    if unreachable:
        problems.append(", ".join(f"{n} unreachable{_hub_note(n)}" for n in unreachable))
    if no_events:
        problems.append(f"{', '.join(no_events)} event API down")
    if clock_skew:
        problems.append(f"{', '.join(clock_skew)} clock skew > 5s")
    if unchecked:
        detail.append("not checked yet: " + ", ".join(
            f"{n} (hub has not answered since start)"
            if (cameras.get(n) or {}).get("hub") else n for n in unchecked))
    hubs = {n: s for n, s in sorted(cameras.items()) if (s or {}).get("hub")}
    answered = [f"{n} {notify.format_duration(s['hub_age'])} ago"
                for n, s in hubs.items()
                if s.get("reachable") is True and s.get("hub_age") is not None]
    if answered:
        detail.append("hub last answered " + ", ".join(answered))
    if hubs:
        detail.append("last hub event: " + ", ".join(
            f"{n} {notify.format_duration(s['last_event_age'])} ago"
            if s.get("last_event_age") is not None else f"{n} none since start"
            for n, s in hubs.items()))

    # Firmware is information, never a failed check: whether a camera may update itself
    # (a new firmware can change how it logs in) and any update seen in the last day.
    firmware = {n: s["firmware"] for n, s in sorted(cameras.items())
                if isinstance((s or {}).get("firmware"), dict)}
    if firmware:
        detail.append("firmware: " + "; ".join(
            f"{n} {twin.firmware_text(f)}" for n, f in firmware.items()))
    changed = [f"{n} {f['changed'].get('from')} \u2192 {f['changed'].get('to')}"
               f" ({notify.format_duration(f['changed'].get('age_s') or 0)} ago)"
               for n, f in firmware.items() if isinstance(f.get("changed"), dict)]
    if changed:
        detail.append("firmware changed: " + "; ".join(changed))
        # A hint only: nothing is run, and the camera is not contacted.
        detail.append("refresh its fixture: tapo-monitor report --host <camera-ip>"
                      " (see docs/camera-reports.md)")

    tick = health.get("tick") or {}
    if tick.get("ok") is False:
        stalled = tick.get("stalled_for")
        problems.append("daemon tick stalled"
                        + (f" for {notify.format_duration(stalled)}" if stalled else ""))

    scorer = health.get("scorer")
    if isinstance(scorer, dict):
        if scorer.get("ok"):
            failed = int(scorer.get("failed", 0) or 0)
            requests = int(scorer.get("requests", 0) or 0)
            rate = f" ({failed / requests:.3%})" if failed and requests else ""
            detail.append(
                f"scorer {failed} failed / {requests} req{rate}"
                f"{' (24h)' if scorer.get('window') else ''}, "
                f"p95 {float(scorer.get('p95', 0.0)):.2f}s")
            if failed and (not requests or failed / requests > SCORER_FAILURE_RATE_LIMIT):
                problems.append(f"scorer {failed} failed request(s)")
        else:
            problems.append(f"scorer unreachable ({scorer.get('error', 'no answer')})")

    recorder = health.get("recorder")
    if isinstance(recorder, dict):
        age = recorder.get("age_s")
        shown = f"{int(age)}s old" if age is not None else "age unknown"
        detail.append(f"recorder newest file {shown}")
        if recorder.get("status") != "ok":
            problems.append(f"recorder {recorder.get('status', 'unknown')}")

    repairs = health.get("repairs") or {}
    refused = {name: count for name, count in sorted(repairs.items()) if count}
    if refused:
        detail.append("self-heal refused since start: "
                        + ", ".join(f"{name} {count}\u00d7" for name, count in refused.items()))

    # Held motor moves are the arbiter doing its job (a hold keeping the lens on a
    # subject, a parked lens left alone), so they are detail, never a failed check.
    held = [f"{name} " + ", ".join(f"{key} {count}\u00d7"
                                   for key, count in sorted(counts.items()) if count)
            for name, counts in sorted((health.get("motion_refusals") or {}).items())
            if any(counts.values())]
    if held:
        detail.append("motor moves held since start: " + "; ".join(held))
    carried = health.get("runtime_restored") or {}
    if any(carried.values()):
        hub = int(carried.get("pending_hub", 0))
        detail.append(
            f"restart carried {hub} hub retr{'y' if hub == 1 else 'ies'}, "
            f"{int(carried.get('pending_sd', 0))} SD follow-up(s), "
            f"{int(carried.get('cooldowns', 0))} cooldown(s)")
    logs = log_usage_line(health.get("logs"))
    if logs:
        detail.append(logs)
    ledger_storage = ledger_usage_line(health.get("ledger_storage"))
    if ledger_storage:
        detail.append(ledger_storage)

    # Which code the host runs. Deploys are rsync copies, so this fingerprint is the only
    # version statement a host can make \u2014 and silent drift has twice been found only by
    # manual inventory, after the fact. With an expectation configured, drift is a failed
    # check like any other; without one the line is informational.
    package = health.get("package") or {}
    running = package.get("running")
    if running:
        detail.append(f"package {running}")
        expected = package.get("expected")
        if expected and expected.lower() != str(running).lower():
            problems.append(f"package {running} != expected {expected}")

    if problems:
        head = "\U0001f7e0 Fleet degraded — " + "; ".join(problems)
    elif not cameras:
        return []
    elif unknown:
        head = "⚪ Fleet unknown — current control health not established"
    else:
        head = "\U0001f49a Fleet OK — " + ", ".join(reachable) + " reachable"
    return [head] + [f"   {line}" for line in detail]


def radio_context_lines(snapshot, now, *, gateway=False):
    """Latest passive watcher-radio observation, independently of ICMP health."""
    if snapshot is None:
        return []
    label = "Wi-Fi gateway" if gateway else "Wi-Fi watcher host"
    try:
        at = snapshot["at"]
        if (isinstance(at, bool) or not isinstance(at, (int, float))
                or not math.isfinite(at) or at > now + CLOCK_SKEW):
            raise ValueError("invalid radio timestamp")
        if now - at > 600:
            return [f"{label}: stale observation"]
        rows = snapshot["interfaces"]
        if not isinstance(rows, list) or len(rows) > 4:
            raise ValueError("invalid radio interfaces")
        if not rows or snapshot.get("status") == "unavailable":
            return [f"{label}: unavailable"]
        lines = []
        for row in rows:
            interface = row["interface"]
            if not isinstance(interface, str) or not re.fullmatch(r"[\w.:-]{1,32}", interface):
                raise ValueError("invalid interface")
            signal, rate, power = (row.get(k) for k in ("signal_dbm", "bitrate_mbps", "power_save"))
            def numeric(value, minimum=0, maximum=None):
                return (not isinstance(value, bool) and isinstance(value, (int, float))
                        and math.isfinite(value) and value >= minimum
                        and (maximum is None or value <= maximum))
            signal_text = f"{signal:g}dBm" if numeric(signal, -150, 0) else "unknown"
            rate_text = f"{rate:g}Mb/s" if numeric(rate) else "unknown"
            power_text = "on" if power is True else "off" if power is False else "unknown"
            line = (f"{label} {interface}: signal {signal_text}, link {rate_text}, "
                    f"power save {power_text}")
            interval = row.get("delta_interval_s")
            deltas = row.get("counter_deltas")
            if numeric(interval, 0, 600) and interval > 0 and isinstance(deltas, dict):
                counts = []
                for key, short in (("tx_retries", "retries"), ("tx_failed", "failed"),
                                   ("tx_excessive_retries", "excessive retries")):
                    value = deltas.get(key)
                    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                        counts.append(f"{short} +{value}")
                if counts:
                    line += f"; {', '.join(counts)} over {interval:.0f}s"
            lines.append(line)
        return lines
    except (ValueError, TypeError, KeyError, AttributeError):
        return [f"{label}: observation unavailable"]


def network_context_lines(now, *, path=None):
    """Read the bounded local ICMP cache; never probe or scan history in the daemon.

    ICMP is context, never a verdict about event delivery. Partial clock hours retain
    their probe counts so a single burst cannot masquerade as a full hour of evidence.
    """
    path = (Path.home() / ".local/state/tapo-network-watch/summary.json"
            if path is None else Path(path))
    try:
        with path.open(encoding="utf-8") as stream:
            raw = stream.read(256 * 1024 + 1)
        if len(raw) > 256 * 1024:
            raise ValueError("oversized network cache")
        data = json.loads(raw)
        at = data["at"]
        if not isinstance(at, (int, float)) or not math.isfinite(at) or at > now + CLOCK_SKEW:
            raise ValueError("invalid network cache timestamp")
        if now - at > 600:
            return ["ICMP 24h: stale summary; current measurements unknown"]
        rows = data["targets"]
        if data.get("window_hours") != 24 or not isinstance(rows, list) or len(rows) > 16:
            raise ValueError("invalid network summary")
        lines = []
        for row in rows:
            name = row["name"]
            if not isinstance(name, str) or len(name) > 128:
                raise ValueError("invalid target label")
            name = " ".join(name.split())
            def number(key, source=row, *, percentage=False):
                value = source.get(key)
                if value is None:
                    return "unknown"
                if (not isinstance(value, (int, float)) or isinstance(value, bool)
                        or not math.isfinite(value) or value < 0
                        or (percentage and value > 100)):
                    raise ValueError("invalid network metric")
                return f"{value:.1f}" + ("%" if percentage else "")

            counts = [row.get(key) for key in ("sent", "received", "probes", "probe_errors")]
            if any(not isinstance(v, int) or isinstance(v, bool) or v < 0 for v in counts):
                raise ValueError("invalid network counters")
            sent, received, probes, errors = counts
            if received > sent or errors > probes:
                raise ValueError("inconsistent network counters")
            loss = number("loss_pct", percentage=True) if sent else "unknown"
            line = (f"ICMP 24h {name}: loss {loss} ({received}/{sent} packets), "
                    f"RTT avg/p95 {number('avg_ms')}/{number('p95_ms')}ms, "
                    f"jitter {number('jitter_ms')}ms; "
                    f"coverage {number('coverage_pct', percentage=True)} / {probes} probes, "
                    f"{errors} probe errors")
            age = row.get("measurement_age_s")
            if age is None:
                line += "; last measurement unknown"
            elif number("measurement_age_s") != "unknown" and now - at + age > 600:
                line += "; last measurement stale"
            worst = row.get("worst_hour")
            if worst is not None:
                if not isinstance(worst, dict):
                    raise ValueError("invalid network hour")
                count = worst.get("probes")
                if not isinstance(count, int) or isinstance(count, bool) or count < 1:
                    raise ValueError("invalid hourly probe count")
                line += (f"; worst UTC hour {number('loss_pct', worst, percentage=True)}"
                         f" / {count} probes")
            lines.append(line)
        skipped = data.get("skipped_records", 0)
        if not isinstance(skipped, int) or skipped < 0:
            raise ValueError("invalid skipped records")
        if skipped:
            lines.append(f"ICMP: {skipped} invalid history records omitted")
        lines.extend(radio_context_lines(data.get("host_radio"), now,
                                         gateway=bool(data.get("measurement_origin"))))
        # Leave room for the review and fleet sections in Telegram's text limit.
        shown, size = [], 0
        for line in lines:
            if size + len(line) > 1800:
                shown.append(f"ICMP: {len(lines) - len(shown)} further target lines omitted")
                break
            shown.append(line)
            size += len(line) + 1
        return shown or ["ICMP 24h: no measurement history yet"]
    except FileNotFoundError:
        return []
    except (OSError, ValueError, TypeError, KeyError, UnicodeError):
        return ["ICMP 24h: summary unavailable; current measurements unknown"]


def ledger_usage_line(usage):
    """DB/WAL storage detail; missing measurements never imply healthy storage."""
    if not isinstance(usage, dict):
        return None
    parts = []
    for key, label in (("db", "DB"), ("wal", "WAL")):
        row = usage.get(key)
        if not isinstance(row, dict):
            parts.append(f"{label} unknown")
            continue
        size = row.get("bytes")
        if (row.get("status") == "present" and isinstance(size, (int, float))
                and not isinstance(size, bool) and math.isfinite(size) and size >= 0):
            parts.append(f"{label} {size / (1024 * 1024):.1f} MB / 1 file")
        else:
            status = row.get("status")
            if key == "wal" and status == "missing":
                status = "absent"
            parts.append(f"{label} {status if status in ('missing', 'absent', 'unreadable') else 'unknown'}")
    return "ledger " + ", ".join(parts)


def log_usage_line(logs):
    """One detail line on the archives' disk use, or None. Pure.

    Detail, never a failed check: a filling disk is announced once by the daemon's own
    warning, and the digest only keeps the numbers in front of the reader every day.
    """
    if not isinstance(logs, dict):
        return None
    parts = [f"{d['name']} {float(d['mb']):.1f} MB / {int(d['files'])}"
             f"{'' if d.get('complete', True) else '+'} files"
             for d in logs.get("dirs") or []]
    free = logs.get("free_mb")
    if free is not None:
        floor = int(logs.get("floor_mb") or 0)
        low = f" (below the {floor} MB floor)" if floor and free < floor else ""
        parts.append(f"{float(free):.0f} MB free{low}")
    return "logs " + ", ".join(parts) if parts else None


def scan_context_line(review_dir, now):
    """One-line shadow-scan status for the digest, or None to stay silent.

    None when the summary file is absent (hosts without a recorder never mention the
    scan) or on any read/parse failure. A stale ``generated_at`` (older than
    ``SUMMARY_MAX_AGE``) renders a plain "no recent run" notice instead of numbers that
    might be a day or more out of date; a fresh summary renders the totals across all
    cameras. Best-effort: never raises.
    """
    try:
        with open(os.path.join(review_dir, SUMMARY_NAME), encoding="utf-8") as f:
            summary = json.load(f)
        generated_at = float(summary["generated_at"])
    except (OSError, ValueError, TypeError, KeyError):
        return None
    if now - generated_at > SUMMARY_MAX_AGE:
        return "shadow scan: no recent run"
    cameras = summary.get("cameras")
    if not isinstance(cameras, dict):
        return None
    segments = frames = matched = candidates = skipped = 0
    missing, incomplete = [], []
    degraded = timeouts = 0
    for camera, stats in cameras.items():
        try:
            segments += int(stats.get("segments", 0) or 0)
            frames += int(stats.get("frames_scored", 0) or 0)
            matched += int(stats.get("matched", 0) or 0)
            candidates += int(stats.get("shadow_only", 0) or 0)
            skipped += int(stats.get("segments_skipped", 0) or 0)
            degraded += int(stats.get("segments_degraded", 0) or 0)
            timeouts += int(stats.get("extraction_timeouts", 0) or 0)
            if (stats.get("coverage") == "missing"
                    or not stats.get("segments") or not stats.get("frames_scored")):
                missing.append(str(camera))
            elif stats.get("coverage") in ("partial", "degraded"):
                incomplete.append(str(camera))
        except (AttributeError, TypeError, ValueError):
            return None
    # Covered, not merely present: a run that spent its decode budget reports the same
    # segment total as a complete one, so reading only that total made a scan that had
    # left 74 % of a camera's day untouched look finished.
    line = (f"shadow scan {summary.get('date')}: {segments - skipped} of {segments} "
            f"segments, {frames} frames, {matched} matched, {candidates} candidate(s)")
    if skipped:
        line += f" — {skipped} skipped (decode budget spent)"
    if missing:
        line += " — missing data: " + ", ".join(missing)
    if incomplete:
        line += " — incomplete coverage: " + ", ".join(incomplete)
    if degraded:
        line += f" — {degraded} degraded segment(s), {timeouts} extraction timeout(s)"
    if summary.get("aborted"):
        line += " — aborted"
    if summary.get("trimmed"):
        line += " — scoring budget spent"
    return line


def _review_file(review_dir, name):
    """Real path of an index ``file`` when it is a file inside ``review_dir``, else None.

    The index is data on disk: an absolute path or ``..`` must not make the digest upload
    arbitrary files to Telegram.
    """
    try:
        base = os.path.realpath(review_dir)
        path = os.path.realpath(os.path.join(base, str(name)))
        if os.path.commonpath([base, path]) != base or path == base:
            return None
        return path if os.path.isfile(path) else None
    except (OSError, ValueError):
        return None


def pick_photos(entries, review_dir, limit):
    """The ``limit`` highest-scoring entries whose frame still exists on disk. Pure-ish.

    The random drop sample is never picked: on a quiet day it would fill the digest with
    empty low-score frames that belong on the labelling page, not on the phone.
    """
    def score(e):
        try:
            return float(e.get("person", 0.0))
        except (TypeError, ValueError):
            return 0.0

    ranked = sorted((e for e in entries if not is_drop_sample(e)), key=score, reverse=True)
    picked = []
    for e in ranked:
        if len(picked) >= limit:
            break
        if _review_file(review_dir, e.get("file")) is not None:
            picked.append(e)
    return picked


def photo_caption(entry):
    """Skimmable per-photo caption: verdict, camera, score, local event time. Pure.

    Shadow entries record ``ts`` as the (much later) scan-run time; the true observation
    time lives in ``event_ts`` when the shadow worker set it, so that takes priority.
    """
    stamp = entry.get("event_ts")
    if stamp is None:
        stamp = entry.get("ts")
    try:
        when = time.strftime("%H:%M", time.localtime(float(stamp)))
    except (TypeError, ValueError, OverflowError, OSError):
        when = "?"
    try:
        score = f"p{float(entry.get('person', 0.0)):.2f}"
    except (TypeError, ValueError):
        score = "p?"
    return f"{entry.get('verdict', 'hold')} {entry.get('camera', 'cam')} {score} {when}"


SCORER_BASELINE_MAX_AGE = 36 * 3600


def _scorer_baseline(review_dir):
    """Counters saved by the last digest that saw the scorer, or None when too old.

    The file is only rewritten while the scorer is reachable, so after an outage it can
    be days old; a delta against it would span far more than the "24h" it is labelled.
    """
    try:
        path = os.path.join(review_dir, SCORER_BASELINE_NAME)
        if time.time() - os.path.getmtime(path) > SCORER_BASELINE_MAX_AGE:
            return None
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return int(data["requests"]), int(data["failed"])
    except (OSError, ValueError, TypeError, KeyError):
        return None


def scorer_daily_delta(scorer, baseline):
    """Scorer health with lifetime counters turned into since-last-digest counts. Pure.

    The scorer's counters persist across restarts, so the raw numbers are lifetime
    totals and one bad week stays in every later digest. A counter below the baseline
    means the state was reset; the current value is then the whole delta. Without a
    baseline (first digest) the totals are shown as they are.
    """
    if not isinstance(scorer, dict) or not scorer.get("ok") or baseline is None:
        return scorer
    requests, failed = int(scorer.get("requests", 0) or 0), int(scorer.get("failed", 0) or 0)
    base_requests, base_failed = baseline
    if requests < base_requests or failed < base_failed:
        return scorer
    return {**scorer, "requests": requests - base_requests, "failed": failed - base_failed,
            "window": "24h"}


def _save_scorer_baseline(review_dir, scorer):
    if not isinstance(scorer, dict) or not scorer.get("ok"):
        return
    try:
        with open(os.path.join(review_dir, SCORER_BASELINE_NAME), "w", encoding="utf-8") as f:
            json.dump({"requests": int(scorer.get("requests", 0) or 0),
                       "failed": int(scorer.get("failed", 0) or 0)}, f)
    except OSError:
        log.warning("could not save scorer digest baseline", exc_info=True)


def run_if_due(*, env=None, now=None, send_text, send_photo, health=None, ledger_path=None):
    """Send the daily digest when configured and due. Returns True when it went out.

    A failed text send leaves the day unmarked so the next tick retries; photos are
    best-effort on top of a delivered summary. Never raises.

    ``health`` is an optional fleet snapshot from the caller. With it, this one message a
    day is also the only positive "everything is alive" signal the fleet sends: every
    other Telegram message is a transition, so without it a dead host and a quiet night
    look identical. Omitting it keeps the previous message shape exactly.

    ``ledger_path`` is the actual enabled ledger's path from the daemon. ``None``
    disables this measurement; the digest never discovers or creates a default DB.
    Sizes are sampled only when due, without opening SQLite or checkpointing WAL.
    """
    env = os.environ if env is None else env
    hhmm = digest_time_from_env(env)
    review_dir = (env.get(sentlog.ENV_REVIEW_DIR) or "").strip() or None
    if hhmm is None or review_dir is None:
        return False
    now = time.time() if now is None else now
    try:
        if not due(now, hhmm, last_sent_day(review_dir)):
            return False
        entries = collect(review_dir, now)
        text = build_summary(entries)
        context = scan_context_line(review_dir, now)
        if context is not None:
            text = f"{text}\n{context}"
        raw_scorer = health.get("scorer") if isinstance(health, dict) else None
        if isinstance(health, dict):
            # Log sizes once per digest, not in the per-tick snapshot: walking the
            # archives every few seconds would be telemetry eating the loop.
            health = {**health,
                      "scorer": scorer_daily_delta(raw_scorer, _scorer_baseline(review_dir)),
                      "logs": sentlog.log_usage(env),
                      "ledger_storage": ledger.storage_usage(ledger_path)}
        fleet = fleet_lines(health)
        if ((env.get(ENV_PROBLEMS_ONLY) or "").strip().lower() in ("1", "true", "yes", "on")
                and fleet and fleet[0].startswith("💚 Fleet OK")):
            # Advance the daily baseline even on silent days: later failures must not
            # be diluted by weeks of successful requests. Unknown health still sends.
            mark_sent(review_dir, now)
            _save_scorer_baseline(review_dir, raw_scorer)
            log.info("review digest skipped: fleet healthy (problems only)")
            return False
        cache_path = env.get("TAPO_NETWORK_SUMMARY_FILE")
        network = (network_context_lines(now, path=cache_path) if cache_path
                   else network_context_lines(now))
        alerts = alert_lines(sentlog.archive_dir_from_env(env), now)
        # Alerts belong under the fleet header when there is one: the indent is what says
        # these numbers describe the fleet the header just vouched for.
        sections = (fleet + [f"   {line}" for line in network + alerts]
                    if fleet else network + alerts)
        if sections:
            text = text + "\n\n" + "\n".join(sections)
        if (env.get(ENV_LOG_ONLY) or "").strip().lower() in ("1", "true", "yes", "on"):
            # Journal only: no Telegram text or photos, but the day is still marked and
            # the scorer baseline advanced, exactly as after a delivered digest.
            mark_sent(review_dir, now)
            _save_scorer_baseline(review_dir, raw_scorer)
            log.info("review digest logged (log only)\n%s", text)
            return True
        if not send_text(text):
            log.warning("review digest delivery failed; will retry next tick")
            return False
        photos = 0
        for entry in pick_photos(entries, review_dir, max_photos_from_env(env)):
            try:
                path = _review_file(review_dir, entry.get("file"))
                if path is None:
                    continue
                send_photo(path, photo_caption(entry))
                photos += 1
            except Exception:  # noqa: BLE001 - photos are best-effort on a delivered text
                log.warning("review digest photo failed", exc_info=True)
        mark_sent(review_dir, now)
        _save_scorer_baseline(review_dir, raw_scorer)
        # Say it out loud. Only failures used to log, so a working digest was
        # indistinguishable in the journal from one that had quietly stopped running, and
        # the only evidence either way was the state file.
        log.info("review digest sent: %d suppressed frame(s), %d photo(s)\n%s",
                 sum(not is_drop_sample(e) for e in entries), photos, text)
        return True
    except Exception:  # noqa: BLE001 - telemetry must never break the daemon loop
        log.warning("review digest failed", exc_info=True)
        return False
