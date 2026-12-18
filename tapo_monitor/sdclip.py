"""Pull the camera-recorded frames around an event's timestamp from the SD card.

Unlike a live RTSP grab (which is ~30 s late and usually empty), this fetches the
segment the camera recorded *around* the event and extracts several candidate frames, so
a confirmed-person alert can show the moment the subject is actually in view — the camera
fires the event when motion starts, but the person may only walk into clear view a few
seconds later, so the very first frame is often empty.

Two lessons baked in (2026-06-15):
  * Use a **dedicated, freshly-logged-in client** for the download, not the long-lived
    client the daemon uses for ``getEvents`` — the reused session makes the media
    download fall into a broken auth path ("Cannot run the event loop ...") and silently
    fail. A fresh client per (low-rate) confirmed person is cheap and reliable.
  * Extract **several frames across the segment**, not just the first one, and let the
    caller (Groq) pick the one with the subject.

The async download (pytapo media stream) and the ffmpeg subprocess are thin I/O kept out
of tests; the orchestrators take injectable collaborators so their logic is unit-tested.
"""

import asyncio
import glob
import logging
import os
import re
import subprocess
import sys
import threading
import time as _time

from . import apiguard, camera, logsafe, snapshot

log = logging.getLogger(__name__)

# How long to wait for the download thread before giving up (live-RTSP fallback then).
# A 36 s pull takes ~64 s on the Pi Zero (a 60 s pull ~107 s); 150 gives headroom under
# real load. The follow-up is already deferred, so a slightly later photo is fine.
SD_DOWNLOAD_TIMEOUT = 150


# Seconds of recording to pull from the event start. The camera fires the event at motion
# start, but the subject often only walks into clear view 15-25 s in (confirmed 2026-07-02:
# a real person+dog appeared ~20 s into a 60 s clip while offsets 0-9 s were empty grass),
# so a 12 s window extracted only empty frames and sent a blank photo. 36 s covers the
# subject with margin; kept below the full segment because a 60 s pull (~107 s, ~25 MB) is
# too close to SD_DOWNLOAD_TIMEOUT on the Pi Zero.
SD_SPAN = 36


def download_timeout(span=SD_SPAN):
    """Seconds to wait for the download subprocess before giving up.

    Scales with the requested span so wider retry windows (e.g. 80 s) do not time out
    prematurely while preserving the proven 150 s floor.
    """
    return max(SD_DOWNLOAD_TIMEOUT, int(span * 2.5) + 30)


# Ceiling for an event-sized window (see event_span): 48 s downloads in ~90 s on the
# Pi Zero, comfortably under SD_DOWNLOAD_TIMEOUT where a full 60 s pull (~107 s) is not.
SD_SPAN_CAP = 48
# pytapo's Downloader refuses any window whose END is younger than this ("Recording in
# progress" -> it yields once and writes an empty file). Mirrors
# Downloader.FRESH_RECORDING_TIME_SECONDS (kept literal here so importing this module
# never needs pytapo; a test cross-checks the value).
PYTAPO_FRESH_GUARD = 60
# Slack on top of the freshness guard for camera-clock skew and poll-tick granularity.
FRESH_SLACK = 9


def event_span(event, cap=None):
    """Seconds of recording to pull for ``event``, from the camera's own seconds.

    The camera reports the event's real duration (``start_time``..``end_time``) — a
    person is in view somewhere inside THAT window, not necessarily in the first
    SD_SPAN seconds (live 2026-07-06: a 73 s event, subject not in the first half).
    Clamped to [SD_SPAN, cap]: never narrower than the proven default (the fast poll
    can see an event whose end_time is still growing), never wider than the hardware
    download budget. ``cap`` defaults to the Pi Zero-safe SD_SPAN_CAP; a camera on
    capable hardware may allow more (config ``sd_span_cap`` — app clips run ~2 min,
    and a 48 s scan misses a subject in the later two thirds). Missing/degenerate
    end_time -> SD_SPAN.
    """
    try:
        duration = int(event.get("end_time")) - int(event.get("start_time"))
    except (AttributeError, TypeError, ValueError):
        return SD_SPAN
    return max(SD_SPAN, min(duration, cap or SD_SPAN_CAP))


def fresh_delay(span=SD_SPAN, guard=None):
    """Seconds past the event start before its SD window can be downloaded.

    The window end sits ``span`` past the (segment-aligned ~ event) start, so the wait
    must cover the span PLUS pytapo's freshness guard. The old flat 75 was tuned for a
    12 s span; left unchanged when the span went 12->36, the guard rejected ~3 of 4
    downloads (live 2026-07-02..05) and alerts fell back to stale live photos — hence
    derived, not hardcoded.
    """
    return span + (PYTAPO_FRESH_GUARD if guard is None else int(guard)) + FRESH_SLACK


SD_FRESH_DELAY = fresh_delay()  # = 105 for the default span

# The card's early look (config ``sd_early_look``): the first CARD_EARLY_SPAN seconds from
# the aligned segment start, read as soon as they clear the freshness guard. The frame a
# follow-up sent lay in the first 12 s in 87.5-92.5 % of card reads (two sites, 7 days,
# 2026-09-28), and 18 s on the 6 s grid keeps the frames at 0, 6 and 12 s, so most photos
# are the same ones, only earlier: a shorter window is both due and downloaded sooner.
CARD_EARLY_SPAN = 18


def card_early_span(span, early=CARD_EARLY_SPAN):
    """The card's first-look window for a ``span``-second follow-up, or None. Pure.
    ``early`` is the configured look (config ``sd_early_span``).

    A window that ends barely later than the look would read almost the same frames
    twice, so the split needs at least one more frame interval beyond it.
    """
    if int(span) >= int(early) + SD_FRAME_EVERY:
        return int(early)
    return None


# Extract one candidate frame every N seconds of the downloaded span (36/6 -> 7 candidates,
# so a mid-clip subject is caught without exploding the per-event Groq call count).
SD_FRAME_EVERY = 6


def frame_every(span):
    """Frame spacing for ``span`` that keeps the candidate count (~8) — and with it the
    per-event Groq call count — flat as the window widens: 48/6 and 120/15 both yield
    8 frames. Never denser than SD_FRAME_EVERY."""
    return max(SD_FRAME_EVERY, int(span) // 8)


# Denser frames at the start of a clip (config ``sd_dense_start``). The camera fires when
# motion starts, so a subject walking *away* is at its largest in the first few seconds
# and a 6 s grid can skip that moment entirely: a person entering at +3 s was seen only
# at +6 s, at half the size. Every DENSE_START_EVERY seconds over the first
# DENSE_START_SECONDS of the event, then the normal grid.
DENSE_START_SECONDS = 12
DENSE_START_EVERY = 2


def frame_offsets(span, every, dense=None, dense_from=0):
    """Seek offsets (seconds, ascending, unique) for a ``span``-second clip. Pure.

    The normal grid ``0, every, 2*every, ...``; with ``dense = (seconds, step)`` also
    every ``step`` seconds over ``[dense_from, dense_from + seconds)``. The dense frames
    are added to the grid, never replace it, so the old candidates stay candidates.
    """
    span, every = max(int(span), 1), max(int(every), 1)
    offsets = set(range(0, span, every))
    if dense:
        seconds, step = (int(v) for v in dense)
        start = max(int(dense_from), 0)
        offsets.update(range(start, min(start + seconds, span), max(step, 1)))
    return sorted(offsets)


_safe_unlink = snapshot.safe_unlink


def build_client(host, user, password, cloud_password):  # pragma: no cover - network I/O
    """A fresh pytapo client dedicated to one SD download (separate from the poller)."""
    from pytapo import Tapo

    return apiguard.guard_client(Tapo(host, user, password, cloud_password or password))


def _drain_loop(loop, grace=5.0):
    """Let a finished loop's abandoned async generators close, then cancel what is left.

    A coroutine that returns from inside ``async for`` (pytapo's getRecordingSnapshot)
    leaves nested async generators suspended. When they are collected, the loop's
    finalizer only *schedules* ``aclose()`` as a task, and ``shutdown_asyncgens`` no
    longer knows them; closing the loop right away destroys those tasks pending and logs
    "Task was destroyed but it is pending!" (and leaks the media session). So: let the
    scheduled closers run to completion (bounded by ``grace``), cancel stragglers, and
    shut the remaining generators down. Best effort, never raises.
    """
    try:
        loop.run_until_complete(asyncio.sleep(0))   # finalizer callbacks create their tasks
        pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
        if pending:
            _done, still = loop.run_until_complete(asyncio.wait(pending, timeout=grace))
            for task in still:
                task.cancel()
            if still:
                loop.run_until_complete(asyncio.gather(*still, return_exceptions=True))
        loop.run_until_complete(loop.shutdown_asyncgens())
    except Exception:  # noqa: BLE001 - teardown only
        pass


def _run_in_fresh_loop(make_coro, timeout=SD_DOWNLOAD_TIMEOUT, cleanup=None):
    """Run ``make_coro()`` to completion on a dedicated thread with its own event loop.

    The daemon triggers the SD download from the same thread its ``getEvents`` poller
    uses; pytapo leaves that thread's event loop in a state where ``asyncio.run`` /
    ``run_until_complete`` on the download raises "cannot run the event loop while
    another loop is running" (with a "coroutine 'Transport.authenticate' was never
    awaited" warning) and the download silently fails. A brand-new thread has no
    current loop, so we create one there and run the coroutine in isolation. The
    coroutine is built *inside* the worker (via ``make_coro``) so it binds to that loop.

    A thread cannot be killed, so after a timeout the download may still be running and
    writing its file. ``cleanup`` (best effort, called with no arguments) is therefore run
    once at the timeout and again when the abandoned worker finally ends, so its output
    does not outlive the caller's interest.
    """
    box = {}
    lock = threading.Lock()

    def run_cleanup():
        if cleanup is None:
            return
        try:
            cleanup()
        except Exception:  # noqa: BLE001 - best effort
            pass

    def worker():
        loop = asyncio.new_event_loop()
        try:
            asyncio.set_event_loop(loop)
            box["result"] = loop.run_until_complete(make_coro())
        except BaseException as exc:  # noqa: BLE001 - re-raised on the caller thread
            box["error"] = exc
        finally:
            # Cleanly close the download's async generators (pytapo's HttpMediaSession
            # stream) before tearing down the loop; otherwise closing leaves a pending
            # "async_generator_athrow" task and logs "coroutine 'aclose' was never
            # awaited" / "Task was destroyed but it is pending!".
            _drain_loop(loop)
            loop.close()
            asyncio.set_event_loop(None)
            with lock:
                abandoned = box.get("abandoned", False)
            if abandoned:
                run_cleanup()

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        with lock:
            box["abandoned"] = True
        run_cleanup()
        if not thread.is_alive():      # it ended between the join and the flag
            run_cleanup()
        raise TimeoutError(f"SD download did not finish within {timeout}s")
    if "error" in box:
        raise box["error"]
    return box.get("result")


def _download_segment(client, start, end, time_correction, out_dir,
                      guard=None):  # pragma: no cover - I/O
    """Download an SD segment [start, end] to an mp4. Returns the path or None.

    ``guard`` overrides pytapo's freshness guard on this one downloader.
    """
    from pytapo.media_stream.downloader import Downloader

    out_dir = out_dir.rstrip("/")
    file_name = f"sd_{int(start)}.mp4"
    out_path = os.path.join(out_dir, file_name)
    try:
        # window_size=50 (not pytapo's default 200): pytapo's own comment warns "with
        # higher values camera sometimes stops sending data", and its internal retry
        # drops to 50. The C560WS mostly returned an empty segment at 200 (2 of 3 live
        # downloads failed with no data); 50 is the camera-friendly value.
        # pytapo 3.4.28 defaults to the app's fast "download" (lens 0 only); keep the
        # 3.4.18 playback of channels [0, 1], mp4 remux and per-chunk progress checks.
        downloader = Downloader(client, start, end, time_correction, out_dir + "/",
                                overwriteFiles=True, window_size=50, fileName=file_name,
                                method="playback", output="mp4", progressInterval=0)
        if guard is not None:
            downloader.FRESH_RECORDING_TIME_SECONDS = int(guard)

        # Pre-warm pytapo's synchronous control calls BEFORE any event loop is running.
        # Downloader.download() calls client.getUserID() from *inside* the running
        # download loop; with hass=None that routes through asyncHandler ->
        # loop.run_until_complete and raises "Cannot run the event loop while another
        # loop is running" (the real cause of every empty SD frame — confirmed live
        # 2026-06-22). getUserID memoises on the client, so calling it here (no loop
        # running) means download() finds it cached and issues no control request inside
        # the loop. (getAudioConfig runs in an executor thread, so it doesn't collide;
        # getMediaSession only reads attributes cached at auth time.)
        client.getUserID()

        async def run():
            async for _status in downloader.download():
                pass

        # Run on a dedicated thread+loop so the daemon poller's loop can't break it.
        _run_in_fresh_loop(lambda: run(), cleanup=lambda: _safe_unlink(out_path))
    except Exception:  # noqa: BLE001 - third-party downloader raises arbitrary errors; traceback is printed
        # DIAGNOSTIC (2026-06-22): the real download error was being swallowed into a
        # silent None, so the journal only ever showed "SD found no subject". Print the
        # full traceback to stderr — in the download subprocess this is captured by the
        # parent and surfaced in the daemon journal (see fetch_sd_frames_subprocess).
        import traceback
        traceback.print_exc()
        _safe_unlink(out_path)      # a failed/partial download must not leave its mp4
        return None
    exists = os.path.exists(out_path) and os.path.getsize(out_path) > 0
    if not exists:
        print(f"SD download produced no/empty file: {out_path}", file=sys.stderr)
    return out_path if exists else None


# Capture epoch carried in a frame's own name, e.g. sdf_1788316600_..._12_at1788316593.jpg.
# Any run of digits: a shorter number simply cannot fall inside a window built from real
# clock readings, so a misparse costs a frame nothing.
_CAPTURE_STAMP = re.compile(r"_at(\d+)\.jpg$")


def frame_capture_time(path):
    """Epoch this frame was recorded, or None when its name does not carry one.

    The offset in the name counts from the *segment* the camera had on its card, which
    can begin minutes before the event, and the process that reads these paths never
    sees that number — the frames cross a subprocess boundary as filenames and nothing
    else. So the absolute stamp travels in the name too. Callers must treat None as
    "unknown", never as "fine": a name we cannot parse must not cost a real detection.
    """
    match = _CAPTURE_STAMP.search(os.path.basename(str(path)))
    return float(match.group(1)) if match else None


def _extract_frames(mp4_path, out_dir, base, span, every, rotate=0,
                    clip_start=None, dense=None, dense_from=0):  # pragma: no cover - I/O
    """Extract one JPEG every ``every`` seconds across ``span``. Returns paths (in order).

    With ``clip_start`` the name also carries each frame's capture epoch, which is what
    lets a consumer ask *when* a frame was taken — see :func:`frame_capture_time`.
    ``dense``/``dense_from`` add the denser opening frames (:func:`frame_offsets`).
    """
    out_dir = out_dir.rstrip("/")
    vf = snapshot.scaled_vf(rotate)
    paths = []
    for offset in frame_offsets(span, every, dense, dense_from):
        stamp = "" if clip_start is None else f"_at{int(clip_start) + offset}"
        out_path = os.path.join(out_dir, f"{base}_{offset:02d}{stamp}.jpg")
        try:
            subprocess.run(
                ["ffmpeg", "-y", "-ss", str(offset), "-protocol_whitelist", "file",
                 "-i", mp4_path, "-frames:v", "1",
                 "-vf", vf, "-q:v", "2", "-update", "1", out_path],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=True,
            )
        except Exception:  # noqa: BLE001 - ffmpeg failure on one frame must not abort the rest
            _safe_unlink(out_path)      # ffmpeg may have written part of it before dying
            continue
        if os.path.exists(out_path) and os.path.getsize(out_path) > 0:
            paths.append(out_path)
        else:
            _safe_unlink(out_path)
    return paths


# How far around the event to search the recording index for the matching segment.
SD_SEG_LOOKBACK = 180
SD_SEG_LOOKAHEAD = 60


# A fresh session's first control calls sometimes fail with a transient camera error
# (-40214, seen on getUserID inside the segment lookup: 8 of ~120 card reads in 7 days on
# one C560WS, each a lost read; 6 of 140 on another C560WS in 16 days, plus one "Invalid
# authentication data" that hit the poller at the same second). pytapo logs in again by
# itself only on -40401, so the session stays dead: the retry closes the transport first,
# which makes the next request authenticate afresh. One more try after a short pause;
# the pause is far below the download itself.
SD_LOOKUP_RETRY_PAUSE = 5


def _drop_session(client):
    """Close a pytapo client's transport so its next request logs in again. Never raises."""
    close = getattr(client, "close", None)
    if callable(close):
        try:
            close()
        except Exception as exc:  # noqa: BLE001 - a failed close still lets the retry run
            print(f"SD session close failed: {exc}", file=sys.stderr)


def _segment_bounds(client, event_start, lookback=SD_SEG_LOOKBACK, lookahead=SD_SEG_LOOKAHEAD,
                    sleep=_time.sleep, retry_pause=None):
    """Bounds (start, end) of the recorded SD segment nearest the event, or None.

    The camera records event-triggered clips; asking the download API for those *actual*
    recorded bounds is more reliable than guessing ``[event, event+span]``, which often
    returns an empty segment (the C560WS delivered no data for ~3 of 4 guessed windows).
    ``getRecordingsUTC`` is a control call, so this runs before the download loop (no
    event loop yet). Tolerant of a missing API / odd result shapes -> None (caller falls
    back to the guessed window). It also warms ``getUserID`` for the download.

    A failed lookup is printed (the parent logs the subprocess's stderr when the read
    comes back empty). With ``retry_pause`` (seconds) it is tried once more after that
    pause, on a fresh login (the client's transport is closed first); without it (the
    default) one failure is final, as before.
    """
    lookup = getattr(client, "getRecordingsUTC", None)
    if lookup is None:
        return None
    results = None
    for attempt in (1, 2):
        try:
            results = lookup(int(event_start - lookback), int(event_start + lookahead))
            break
        except Exception as exc:  # noqa: BLE001 - third-party lookup raises arbitrary errors; retried then reported
            print(f"SD segment lookup failed (attempt {attempt}): {exc}", file=sys.stderr)
            if attempt == 2 or retry_pause is None:
                return None
            sleep(retry_pause)
            _drop_session(client)
    best = None
    for item in results or []:
        seg = item if isinstance(item, dict) and "startTime" in item else None
        if seg is None and isinstance(item, dict):  # some firmwares nest under a numeric key
            seg = next((v for v in item.values() if isinstance(v, dict) and "startTime" in v), None)
        if not seg:
            continue
        try:
            s, e = int(seg["startTime"]), int(seg["endTime"])
        except (KeyError, TypeError, ValueError):
            continue
        if best is None or abs(s - event_start) < abs(best[0] - event_start):
            best = (s, e)   # the segment whose start sits closest to the event
    return best


def fetch_sd_frames(client, start_time, out_dir="/tmp", span=SD_SPAN, every=SD_FRAME_EVERY,
                    download=_download_segment, extract_frames=_extract_frames,
                    segment_bounds=_segment_bounds, rotate=0, dense=None, offset=0,
                    stats=None, guard=None, lookup_retry=False):
    """Return candidate JPEG paths spanning the event, oldest first (empty list on failure).

    ``client`` should be a dedicated, freshly-connected pytapo client (see
    :func:`build_client`). ``dense = (seconds, step)`` adds denser frames over the
    event's opening seconds (:data:`DENSE_START_SECONDS`), counted from the event start
    even when the camera's segment began earlier.

    ``offset`` seconds are skipped from the start of the window: the rest of a window
    after the card's early look. The segment is still looked up by the *event* start
    (the camera's index is what makes the download reliable), and the window is
    ``[segment start + offset, segment start + offset + span]``, clipped to the segment.

    ``stats``, when a dict, receives the read's window, bytes and stage seconds, and a
    ``reason``: ``ok``, ``no_segment`` (the card returned nothing for the window),
    ``empty_frames`` (a file arrived but no frame came out of it) or ``window_empty``.
    ``guard`` overrides pytapo's freshness guard (config ``sd_fresh_guard``).
    ``lookup_retry`` tries a failed segment lookup once more after
    :data:`SD_LOOKUP_RETRY_PAUSE` seconds on a fresh login (the daemon's card-read
    subprocess turns it on unless told ``lookup_retry=0``).
    """
    try:
        time_correction = client.getTimeCorrection() or 0
    except Exception as exc:  # noqa: BLE001 - third-party client raises arbitrary errors; assume no time correction
        log.warning("SD read: getTimeCorrection failed (%s: %s); assuming no correction",
                    type(exc).__name__, exc)
        time_correction = 0
    offset = max(int(offset or 0), 0)
    # Align to the camera's real recorded segment when we can find it; otherwise fall back
    # to the guessed window. The real bounds download reliably where the guess returns
    # nothing. Cap the span so a long segment doesn't pull a huge file for a few frames.
    seg = (segment_bounds(client, start_time, retry_pause=SD_LOOKUP_RETRY_PAUSE)
           if lookup_retry else segment_bounds(client, start_time))
    if seg:
        dl_start, dl_end = seg[0] + offset, min(seg[1], seg[0] + offset + span)
    else:
        dl_start, dl_end = start_time + offset, start_time + offset + span
    info = stats if stats is not None else {}
    info.update(window=[int(dl_start), int(dl_end)], offset=offset, aligned=bool(seg),
                lead=(int(start_time - seg[0]) if seg else None))
    if dl_end <= dl_start:
        info["reason"] = "window_empty"
        print(f"SD fetch: the segment ends before offset {offset} "
              f"(segment={seg[0]}..{seg[1]})", file=sys.stderr)
        return []
    dl_span = max(int(dl_end - dl_start), 1)
    started = _time.monotonic()
    mp4 = download(client, dl_start, dl_end, time_correction, out_dir,
                   **({"guard": guard} if guard is not None else {}))
    info["download_s"] = round(_time.monotonic() - started, 1)
    if not mp4:
        info["reason"] = "no_segment"
        print(f"SD fetch: download returned no segment "
              f"(start={int(dl_start)}, end={int(dl_end)}, aligned={bool(seg)}, "
              f"tc={time_correction})", file=sys.stderr)
        return []
    try:
        info["bytes"] = os.path.getsize(mp4)
    except OSError:
        info["bytes"] = None
    started = _time.monotonic()
    try:
        base = f"sdf_{int(start_time)}_{int(_time.time() * 1000)}"
        extra = ({"dense": dense, "dense_from": max(int(start_time - dl_start), 0)}
                 if dense else {})
        frames = extract_frames(mp4, out_dir, base, dl_span, every, rotate=rotate,
                                clip_start=dl_start, **extra)
        info["reason"] = "ok" if frames else "empty_frames"
        if not frames:
            print(f"SD fetch: extracted 0 frames from {mp4}", file=sys.stderr)
        return frames
    finally:
        info["extract_s"] = round(_time.monotonic() - started, 1)
        _safe_unlink(mp4)


# Stdout marker the download subprocess prints for each extracted frame, so the parent
# can pick the paths out of any pytapo/ffmpeg chatter on stdout.
_FRAME_MARKER = "FRAME:"
# ...and one line with the read's window, bytes and stage seconds (JSON), for the log.
_STATS_MARKER = "STATS:"


def log_card_read(camera_name, stats_json, frames, total_seconds):
    """Log one line per card read from the subprocess's STATS line; never raises."""
    import json

    try:
        st = json.loads(stats_json)
        window = st.get("window") or [0, 0]
    except (ValueError, AttributeError):
        return
    def num(key, fmt="%.1f"):
        value = st.get(key)
        return "-" if value is None else fmt % value
    reason = st.get("reason")
    log.info("SD read %s: window=%ss offset=%s lead=%s aligned=%s bytes=%s "
             "connect=%ss download=%ss extract=%ss frames=%d total=%.1fs%s",
             camera_name, int(window[1]) - int(window[0]), st.get("offset", 0),
             st.get("lead"), st.get("aligned"), num("bytes", "%d"), num("connect_s"),
             num("download_s"), num("extract_s"), frames, total_seconds,
             f" reason={reason}" if isinstance(reason, str) and reason.isidentifier() else "")


def _remove_abandoned_downloads(out_dir, since):
    """Unlink ``sd_*.mp4`` in ``out_dir`` written since ``since`` (epoch). Never raises.

    A killed download subprocess leaves its partial mp4 behind. The mtime bound keeps a
    shared ``out_dir`` safe from files of other reads that started earlier.
    """
    try:
        for path in glob.glob(os.path.join(out_dir, "sd_*.mp4")):
            try:
                if os.path.getmtime(path) >= since - 2:
                    _safe_unlink(path)
            except OSError:
                continue
    except Exception:  # noqa: BLE001 - best effort
        pass


def fetch_sd_frames_subprocess(cfg, start_time, out_dir="/tmp", span=SD_SPAN,
                               every=None, run=None, python=None, timeout=None,
                               dense=None, offset=0, guard=None):
    """Download SD frames in a FRESH subprocess and return its JPEG paths ([] on failure).

    The in-process download silently fails inside the daemon: its long-lived getEvents
    poller leaves the process's pytapo event-loop state broken, so the media download
    falls into a never-awaited-auth path (running it on a worker thread isn't enough —
    the client built in-process is already tainted). A standalone process has no such
    state and downloads reliably, so we shell out to one. Credentials are inherited from
    the daemon's environment (systemd EnvironmentFile); we pass only the env-var *names*.
    ``dense = (seconds, step)`` travels as two trailing arguments, appended only when
    set, so the argv without it is exactly the older one. A non-zero ``offset`` (the
    rest of a window after the card's early look) travels as a trailing ``offset=N``,
    a freshness ``guard`` other than pytapo's as ``guard=N``.
    """
    import subprocess as _sp
    import sys as _sys

    run = run or _sp.run
    python = python or _sys.executable
    if every is None:
        every = frame_every(span)
    if timeout is None:
        timeout = download_timeout(span)
    argv = [python, "-m", "tapo_monitor.sdclip", "download",
            camera.active_host(cfg), cfg.user_env or "", cfg.password_env or "",
            cfg.cloud_password_env or "", str(int(start_time)), out_dir,
            str(int(span)), str(int(every)), str(int(getattr(cfg, "rotate", 0)))]
    if dense:
        argv += [str(int(dense[0])), str(int(dense[1]))]
    if offset:
        argv.append(f"offset={int(offset)}")
    if guard is not None:
        argv.append(f"guard={int(guard)}")
    started = _time.monotonic()
    started_wall = _time.time()
    camera_name = getattr(cfg, "name", "camera")
    log.info("SD transfer start %s: at=%.3f timeout=%ss", camera_name, _time.time(), timeout)
    try:
        proc = run(argv, capture_output=True, text=True, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - subprocess runner may raise anything; logged, SD read skipped
        _remove_abandoned_downloads(out_dir, started_wall)
        log.info("SD transfer finish %s: at=%.3f elapsed=%.1fs outcome=%s",
                 camera_name, _time.time(), _time.monotonic() - started, type(exc).__name__)
        log.warning("SD subprocess failed to run: %s", logsafe.describe(exc))
        return []
    log.info("SD transfer finish %s: at=%.3f elapsed=%.1fs exit=%s",
             camera_name, _time.time(), _time.monotonic() - started, proc.returncode)
    # DIAGNOSTIC (2026-06-22): the download subprocess swallowed its real failure into an
    # empty result, so the journal never showed *why* SD produced nothing. Log its exit
    # code + stderr tail whenever it yields no frames, so the next daytime person reveals
    # the actual cause (auth/media-session/freshness/extraction) in `journalctl`.
    # ffmpeg and pytapo echo URLs (RTSP credentials, /stok= sessions) and addresses:
    # mask first, then take the tail, so a cut cannot leave half a credential behind.
    stderr_tail = logsafe.mask_text((proc.stderr or "").strip())[-800:]
    if proc.returncode != 0:
        log.warning("SD subprocess exit=%s; stderr: %s", proc.returncode, stderr_tail)
        return []
    lines = (proc.stdout or "").splitlines()
    frames = [ln[len(_FRAME_MARKER):].strip() for ln in lines if ln.startswith(_FRAME_MARKER)]
    for ln in lines:
        if ln.startswith(_STATS_MARKER):
            log_card_read(getattr(cfg, "name", cfg.host), ln[len(_STATS_MARKER):],
                          len(frames), _time.monotonic() - started)
    if not frames:
        log.warning("SD subprocess returned no frames; stderr: %s", stderr_tail)
    return frames


def _split_options(argv):
    """Split subprocess argv into ``(positional, {key: value})`` for ``key=value`` words."""
    options = dict(a.split("=", 1) for a in argv if "=" in a)
    return [a for a in argv if "=" not in a], options


def _connect_from_env(host, user_env, pass_env, cloud_env):  # pragma: no cover - network I/O
    """Connect from credentials named by env vars: ``(client, error, {"connect_s": ...})``."""
    from . import camera

    user = os.environ.get(user_env, "") if user_env else ""
    password = os.environ.get(pass_env, "") if pass_env else ""
    cloud = (os.environ.get(cloud_env, "") if cloud_env else "") or password
    factory = camera.tapo_factory(host, user, password, cloud)
    started = _time.monotonic()
    client, err = camera.connect(factory)
    return client, err, {"connect_s": round(_time.monotonic() - started, 1)}


def download_main(argv):  # pragma: no cover - subprocess entry, real camera I/O
    """Entry for the download subprocess: build a fresh client, fetch frames, print paths.

    argv: host user_env password_env cloud_env start out_dir span every [rotate
    [dense_seconds dense_every]] [offset=N] [guard=N] [lookup_retry=0|1 (default 1)]
    """
    import json

    argv, options = _split_options(argv)
    host, user_env, pass_env, cloud_env, start, out_dir, span, every = argv[:8]
    rotate = int(argv[8]) if len(argv) > 8 else 0
    dense = (int(argv[9]), int(argv[10])) if len(argv) > 10 else None
    offset = int(options.get("offset", 0))
    guard = int(options["guard"]) if "guard" in options else None
    client, _err, stats = _connect_from_env(host, user_env, pass_env, cloud_env)
    if client is None:
        print(f"SD connect failed: {_err}", file=sys.stderr)
        print(_STATS_MARKER + json.dumps(stats))
        return 4
    frames = fetch_sd_frames(client, int(start), out_dir=out_dir,
                             span=int(span), every=int(every), rotate=rotate,
                             dense=dense, offset=offset, stats=stats, guard=guard,
                             # On unless the caller says lookup_retry=0: a lost read
                             # costs the whole photo, the retry at most
                             # SD_LOOKUP_RETRY_PAUSE s (it came with sd_early_look only).
                             lookup_retry=options.get("lookup_retry", "1") != "0")
    for path in frames:
        print(f"{_FRAME_MARKER}{path}")
    print(_STATS_MARKER + json.dumps(stats))
    return 0


# ── alert clip: a short video around the event, sent after the alert ────────────────

# Shortest clip worth sending; anything below is a sliver of the segment edge.
CLIP_MIN_SECONDS = 3

# Stdout marker the clip subprocess prints for the downloaded mp4.
_CLIP_MARKER = "CLIP:"


def clip_window(event_start, seg, pre_roll, seconds):
    """Card window ``(start, end)`` for an alert clip, or None when it is too short.

    The wanted window is ``[event_start - pre_roll, event_start + seconds]``; a known
    segment ``seg = (start, end)`` clips it, since the camera serves nothing outside its
    recording (an event at the segment start loses its pre-roll).
    """
    start, end = event_start - pre_roll, event_start + seconds
    if seg:
        start, end = max(seg[0], start), min(seg[1], end)
    if end - start < CLIP_MIN_SECONDS:
        return None
    return start, end


def fetch_sd_clip(client, start_time, out_dir, pre_roll=2, seconds=30,
                  download=_download_segment, segment_bounds=_segment_bounds,
                  stats=None, guard=None, lookup_retry=True):
    """Download the card's video around the event; return the mp4 path or None.

    The same read as :func:`fetch_sd_frames` (segment lookup, freshness ``guard``,
    ``stats``), but the window is :func:`clip_window` and the mp4 is neither turned
    into frames nor deleted: the caller owns it.
    """
    try:
        time_correction = client.getTimeCorrection() or 0
    except Exception as exc:  # noqa: BLE001 - third-party client raises arbitrary errors; assume no time correction
        log.warning("SD read: getTimeCorrection failed (%s: %s); assuming no correction",
                    type(exc).__name__, exc)
        time_correction = 0
    seg = (segment_bounds(client, start_time, retry_pause=SD_LOOKUP_RETRY_PAUSE)
           if lookup_retry else segment_bounds(client, start_time))
    info = stats if stats is not None else {}
    window = clip_window(start_time, seg, pre_roll, seconds)
    info.update(aligned=bool(seg))
    if window is None:
        info.update(window=[int(start_time), int(start_time)], lead=None)
        print(f"SD clip: no window of {CLIP_MIN_SECONDS}+ s around {int(start_time)} "
              f"(segment={seg})", file=sys.stderr)
        return None
    dl_start, dl_end = window
    info.update(window=[int(dl_start), int(dl_end)], lead=int(start_time - dl_start))
    started = _time.monotonic()
    mp4 = download(client, dl_start, dl_end, time_correction, out_dir,
                   **({"guard": guard} if guard is not None else {}))
    info["download_s"] = round(_time.monotonic() - started, 1)
    if not mp4:
        print(f"SD clip: download returned no segment "
              f"(start={int(dl_start)}, end={int(dl_end)}, aligned={bool(seg)}, "
              f"tc={time_correction})", file=sys.stderr)
        return None
    try:
        info["bytes"] = os.path.getsize(mp4)
    except OSError:
        info["bytes"] = None
    return mp4


def fetch_sd_clip_subprocess(cfg, start_time, out_dir, pre_roll=2, seconds=30,
                             run=None, python=None, timeout=None, guard=None):
    """Download the alert clip in a FRESH subprocess; return ``(path, window_start)``.

    ``window_start`` is the epoch the mp4 begins at (the STATS window start), so the
    caller can seek to ``event_start - pre_roll`` inside it; None when the child sent no
    usable STATS line. ``(None, None)`` on any failure. Same reasons and conventions as
    :func:`fetch_sd_frames_subprocess`: only the credential env-var *names* travel in
    argv, a freshness ``guard`` as ``guard=N``.
    """
    import json
    import subprocess as _sp
    import sys as _sys

    run = run or _sp.run
    python = python or _sys.executable
    if timeout is None:
        timeout = download_timeout(pre_roll + seconds)
    argv = [python, "-m", "tapo_monitor.sdclip", "clip",
            camera.active_host(cfg), cfg.user_env or "", cfg.password_env or "",
            cfg.cloud_password_env or "", str(int(start_time)), out_dir,
            str(int(pre_roll)), str(int(seconds))]
    if guard is not None:
        argv.append(f"guard={int(guard)}")
    started = _time.monotonic()
    started_wall = _time.time()
    camera_name = getattr(cfg, "name", "camera")
    log.info("SD clip start %s: at=%.3f timeout=%ss", camera_name, _time.time(), timeout)
    try:
        proc = run(argv, capture_output=True, text=True, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - subprocess runner may raise anything; logged, clip skipped
        _remove_abandoned_downloads(out_dir, started_wall)
        log.warning("SD clip subprocess failed to run: %s", logsafe.describe(exc))
        return None, None
    # ffmpeg and pytapo echo URLs (RTSP credentials, /stok= sessions) and addresses:
    # mask first, then take the tail, so a cut cannot leave half a credential behind.
    stderr_tail = logsafe.mask_text((proc.stderr or "").strip())[-800:]
    if proc.returncode != 0:
        log.warning("SD clip subprocess exit=%s; stderr: %s", proc.returncode, stderr_tail)
        return None, None
    lines = (proc.stdout or "").splitlines()
    clips = [ln[len(_CLIP_MARKER):].strip() for ln in lines if ln.startswith(_CLIP_MARKER)]
    window_start = None
    for ln in lines:
        if ln.startswith(_STATS_MARKER):
            stats_json = ln[len(_STATS_MARKER):]
            log_card_read(getattr(cfg, "name", cfg.host), stats_json,
                          0, _time.monotonic() - started)
            try:
                window_start = int(json.loads(stats_json)["window"][0])
            except (ValueError, TypeError, KeyError, IndexError):
                window_start = None
    path = clips[-1] if clips else None
    if not path or not os.path.exists(path) or os.path.getsize(path) <= 0:
        log.warning("SD clip subprocess returned no clip; stderr: %s", stderr_tail)
        return None, None
    return path, window_start


def clip_main(argv):
    """Entry for the clip subprocess: build a fresh client, download, print the path.

    argv: host user_env password_env cloud_env start out_dir pre_roll seconds [guard=N]
    [lookup_retry=0|1 (default 1)]
    """
    import json

    argv, options = _split_options(argv)
    host, user_env, pass_env, cloud_env, start, out_dir, pre_roll, seconds = argv[:8]
    guard = int(options["guard"]) if "guard" in options else None
    client, _err, stats = _connect_from_env(host, user_env, pass_env, cloud_env)
    if client is None:
        print(f"SD connect failed: {_err}", file=sys.stderr)
        print(_STATS_MARKER + json.dumps(stats))
        return 4
    path = fetch_sd_clip(client, int(start), out_dir, pre_roll=int(pre_roll),
                         seconds=int(seconds), stats=stats, guard=guard,
                         lookup_retry=options.get("lookup_retry", "1") != "0")
    if path:
        print(f"{_CLIP_MARKER}{path}")
    print(_STATS_MARKER + json.dumps(stats))
    return 0


if __name__ == "__main__":  # pragma: no cover - CLI dispatch
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "download":
        raise SystemExit(download_main(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] == "clip":
        raise SystemExit(clip_main(sys.argv[2:]))
    raise SystemExit(2)
