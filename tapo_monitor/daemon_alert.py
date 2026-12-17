"""Alert photo delivery, the alert gate and the outbox glue split out of daemon.py.

Re-exported from :mod:`tapo_monitor.daemon`, so ``daemon.<name>`` keeps working.
"""

from __future__ import annotations

import os
import time as _time
from datetime import datetime

from . import (
    alertclip,
    faces,
    health,
    incident,
    monitor,
    mqtt,
    notify,
    outbox,
    recclip,
    scheduling,
    sdclip,
    sdworker,
    sentlog,
    snapshot,
)
from .config import (
    CameraConfig,
)
from .daemon_imaging import (
    _crop_too_small,
    _reduced,
    _run_ffmpeg,
    _safe_unlink,
    _unique_jpg,
    crop_for_subject,
)
from .daemon_night import _night_at
from .daemon_scoring import (
    SCORE_PARALLEL,
    _entry_score,
    _recall_score_result,
    _score_all,
    score_for,
    scorer_threshold,
)
from .daemon_state import log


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


def alert_gate(state, name, cooldown, now, separate_vehicle_cooldown=False):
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
            # Its own cooldown. By default also quiet while a person alert of this
            # passage is cooling down; with separate_vehicle_cooldown the two types
            # never block each other, so one incident (car arrives, person gets out)
            # sends both photos. Event-time dedupe still applies.
            vehicle_ts = state.last_alert.get((name, "vehicle"))
            vehicle_ok = notify.should_send_alert(vehicle_ts, now, cooldown)
            if not separate_vehicle_cooldown:
                vehicle_ok = vehicle_ok and notify.should_send_alert(confirmed_ts, now, cooldown)
            return vehicle_ok and event_time_allowed(("vehicle", "confirmed"), event)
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
            box, outbox.DrainHooks(
                send_text=lambda text: notify.send_text(token, chat, text),
                send_photo=send_photo, archive_review=archive_review,
                score_for=lambda camera: score_for_fn(cfg_by_name[camera]),
                threshold_for=threshold_for, probe=probe),
            now=now, known_cameras=set(cfg_by_name), busy=busy,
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


# Cameras whose Tapo app notifications are off right now (follow_app_notifications),
# rebuilt from ``MonitorState.app_push_seen`` after every control pass. Module-level
# because every delivery path funnels into send_alert_photo, which is handed the camera's
# config but not the daemon state; the daemon runs one MonitorState per process.
_app_silenced: set = set()
