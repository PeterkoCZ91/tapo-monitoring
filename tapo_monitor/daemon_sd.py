"""SD-card follow-up: the pending-SD queue, the follow-up job and its delivery, split out of daemon.py.

Re-exported from :mod:`tapo_monitor.daemon`, so ``daemon.<name>`` keeps working.
"""

from __future__ import annotations

import functools
import shutil
import time as _time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from . import (
    alertclip,
    camera,
    enrich,
    incident,
    logsafe,
    monitor,
    notify,
    recclip,
    reliability,
    sdclip,
    sdworker,
    sentlog,
    snapshot,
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
from .daemon_imaging import _caption_describe, _default_snapshot, _safe_unlink
from .daemon_scoring import SCORE_PARALLEL, holds_unscored, score_for
from .daemon_state import PENDING_MAX_AGE, log  # noqa: E402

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


def _start_of(event):
    try:
        return float(event.get("start_time"))
    except (AttributeError, TypeError, ValueError):
        return None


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
            entry = done.context.entry
            try:
                keep[id(entry)] = _finish_sd_followup(
                    app, cam_clients, state, done.context, done.value, done.error, now=now,
                    secrets=secrets, snapshot_for=snapshot_for, time_str=time_str, night=night)
            except Exception:  # noqa: BLE001 - one bad entry must not end the pass
                # Without this the error left the whole pass, so entries already delivered
                # stayed queued (sent again next tick) and the rest of the tick, the pan
                # guard included, never ran. Try the entry again, then give it up.
                entry["finish_attempts"] = entry.get("finish_attempts", 0) + 1
                log.exception("%s: deciding the SD follow-up at %s failed (attempt %d)",
                              entry.get("camera"), entry.get("event", {}).get("start_time"),
                              entry["finish_attempts"])
                keep[id(entry)] = entry["finish_attempts"] < HUB_CLIP_FINISH_ATTEMPTS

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
        can_alert, _ = alert_gate(state, cfg.name, app.alerts.cooldown, now,
            separate_vehicle_cooldown=cfg.separate_vehicle_cooldown)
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
    can_alert, on_alert = alert_gate(state, cfg.name, app.alerts.cooldown, now,
            separate_vehicle_cooldown=cfg.separate_vehicle_cooldown)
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


def _requeue_sd_rest(cfg, entry, frames, card, span, offset, start_time):
    """Requeue a follow-up whose early look found nothing; the entry is edited in place."""
    event, etype = entry["event"], entry["etype"]
    if card and not frames:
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
        return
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


def _sd_book_send(app, state, cfg, entry, event, etype, scored, ok, label, description,
                  selected_score, now):
    """Record a sent SD follow-up in the alert gate and passage state, or queue a retry.

    Returns whether the entry stays queued.
    """
    _, on_alert = alert_gate(state, cfg.name, app.alerts.cooldown, now,
            separate_vehicle_cooldown=cfg.separate_vehicle_cooldown)
    kept = False
    if ok:
        log.info("alert %s sent (faces=%r, desc=%r) [sd]", etype, label, description)
        on_alert(etype, event, score=selected_score,
                 threshold=cfg.scorer.threshold if scored else None)
        open_group = state.groups.get(entry["camera"])
        if open_group is not None:
            # This burst has now really been alerted on: a later empty-live frame
            # of the same passage may skip its duplicate follow-up.
            open_group["delivered"] = True
        start = _start_of(event)
        person_photo = photo_had_person(
            selected_score, cfg.scorer.threshold if scored else None)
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
    return kept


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
        if image is None and entry.get("rest_span"):
            _requeue_sd_rest(cfg, entry, frames, card, span, offset, start_time)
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
        kept = _sd_book_send(app, state, cfg, entry, event, etype, job.scored, ok, label,
                             description, selected_score, now)
        monitor.audit_event(cfg, event, etype, "sd", "send", score=selected_score,
                            threshold=cfg.scorer.threshold if job.scored else None,
                            telegram=ok,
                            reason="scorer_unavailable" if unscored else None,
                            extra={"degraded": "true"} if unscored else None)
        return kept
    finally:
        shutil.rmtree(job.out_dir, ignore_errors=True)   # frames + any orphaned mp4/partials
        _safe_unlink(fallback_image)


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
