"""Telegram notifications and the camera-down watchdog.

Transport (``send_text`` / ``send_photo``) is a thin urllib layer. The decision and
formatting helpers (``build_caption``, ``is_empty_scene``, ``outage_alert_due``) are
pure and tested.
"""

import html
import http.client
import json
import logging
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from . import sentlog

_API = "https://api.telegram.org"

log = logging.getLogger(__name__)

# A transient Telegram/network failure would otherwise lose a real alert; retry once.
TELEGRAM_RETRY_DELAY = 1.0
# Telegram's 429 names how long to wait (``parameters.retry_after``). Honour it, but never
# stall a camera thread for longer than this; a longer ban just fails the send as before.
TELEGRAM_RETRY_AFTER_MAX = 10.0

# A post whose upload finished but whose answer never came (read timeout, connection
# dropped). Telegram has usually accepted it by then: on a slow uplink the photo arrived
# and the retry posted it a second time. Truthy, so callers count it
# as delivered and neither retry nor queue it in the outbox.
UNCONFIRMED = "unconfirmed"


# Telegram rejects a photo/album/video caption longer than this many characters (400),
# and a caption that is rejected every time loses the alert for good.
CAPTION_MAX = 1024


def clip_caption(caption):
    """``caption`` cut to Telegram's limit, ending in an ellipsis when it was shortened."""
    caption = caption or ""
    if len(caption) <= CAPTION_MAX:
        return caption
    return caption[:CAPTION_MAX - 1].rstrip() + "…"


_rate = threading.local()


def _note_retry_after(exc):
    """Remember the wait Telegram asked for in a 429, for ``_retry_delay``."""
    _rate.seconds = None
    if not (isinstance(exc, urllib.error.HTTPError) and exc.code == 429):
        return
    wait = None
    try:
        wait = json.loads(exc.read().decode(errors="replace")).get("parameters", {}).get("retry_after")
    except Exception:  # noqa: BLE001 - malformed error body just means no retry_after hint
        pass
    if wait is None:
        wait = exc.headers.get("Retry-After") if exc.headers else None
    try:
        _rate.seconds = float(wait)
    except (TypeError, ValueError):
        pass


def _retry_delay():
    """Seconds to wait before the one retry: Telegram's ask (capped), else the default."""
    wait = getattr(_rate, "seconds", None)
    _rate.seconds = None
    if wait is None or wait < 0:
        return TELEGRAM_RETRY_DELAY
    return min(max(wait, TELEGRAM_RETRY_DELAY), TELEGRAM_RETRY_AFTER_MAX)


def _failed_post(exc, what):
    """False when the request certainly did not reach Telegram, else UNCONFIRMED.

    ``urlopen`` wraps every error raised while connecting or uploading in ``URLError``
    (``HTTPError`` is Telegram's own refusal). Anything else came while waiting for or
    reading the answer, after the whole request was sent.
    """
    _note_retry_after(exc)
    if isinstance(exc, urllib.error.URLError) or not isinstance(
            exc, (OSError, http.client.HTTPException)):
        return False
    log.warning("Telegram %s: no answer after upload (%s); not resending, "
                "it most likely arrived", what, type(exc).__name__)
    return UNCONFIRMED


# Marker the vision model returns for a frame with nothing of interest.
EMPTY_MARKER = "empty"

# Animal confidence at which the caption is worth marking. Deliberately well above the
# noise floor seen on empty scenes (0.00-0.13 on real negatives) and below what a real
# dog scores next to its owner (0.80-0.86 measured), so a person walking a dog reads as
# one. Captions only — the send decision never looks at this.
ANIMAL_CAPTION_MIN = 0.6

# Message id of the last photo/album this thread delivered, so a later alert clip can
# reply to it. Thread-local: each camera runs on its own thread and must never pick up
# another camera's alert. The send functions keep returning plain bools.
_delivered = threading.local()


def last_message_id():
    """``message_id`` of the last successful sendPhoto/sendMediaGroup on this thread."""
    return getattr(_delivered, "message_id", None)


def clear_last_message_id():
    """Forget the recorded id, so a failed send that follows cannot reuse a stale one."""
    _delivered.message_id = None


def _read_ok(resp, record_id):
    """Telegram's ``"ok":true`` check; when ``record_id``, remember ``result.message_id``.

    An album answers with a list of messages; the first one carries the caption. A body
    that passes the ok check but is not valid JSON still counts as delivered, with no id.
    """
    text = resp.read().decode(errors="replace")
    ok = resp.status < 300 and '"ok":true' in text
    if ok and record_id:
        try:
            result = json.loads(text).get("result")
            if isinstance(result, list):
                result = result[0] if result else None
            message_id = result.get("message_id") if isinstance(result, dict) else None
            _delivered.message_id = message_id if isinstance(message_id, int) else None
        except (ValueError, AttributeError):
            _delivered.message_id = None
    return ok


def is_empty_scene(description, marker=EMPTY_MARKER):
    """True if the AI description marks an empty scene, or is blank.

    A blank/whitespace description means the vision model returned nothing (timeout or
    failure), so we can't confirm a subject — treat it as empty rather than letting a
    content-free alert through. Without this a Groq timeout sent a captionless blank: a
    bare-motion event that should have dropped, or an SD follow-up frame with no subject.
    """
    text = (description or "").strip()
    if not text:
        return True
    return marker in text.lower()


def caption_camera(cfg):
    """The name :func:`build_caption` shows for ``cfg``: its name when the camera opts in
    with ``caption_camera: true``, else None (the caption stays as it always was)."""
    return cfg.name if getattr(cfg, "caption_camera", False) else None


def build_caption(emoji, time_str, description=None, detail=None, count=None,
                  minutes_since_last=None, score=None, light=None, lens=None,
                  frame_time=None, unverified=False, camera=None):
    """Assemble an alert caption. Pure — no I/O.

    ``camera`` names the camera at the front of the headline ("👤 front · 23:14"), for a
    camera with ``caption_camera: true`` (see :func:`caption_camera`); None or empty adds
    nothing, so the caption is exactly what it was without the option.

    ``score`` may carry the scorer's animal confidence alongside the person one; when the
    scorer is confident an animal is present the caption says so. A dog walker and a lone
    figure are indistinguishable as a bare person emoji — and comparing the two scores
    would not separate them, because a dog walker scores high on *both* (measured 0.91
    person / 0.80 animal). So the animal score is read on its own.

    ``light`` is the camera's white-lamp state at alert time (True/False), or None when
    unknown/not checked (``enrich.light_status`` off, or the query failed) — a caption
    never claims a light state it did not actually observe.

    ``score`` may also carry the number of people the scorer found at the camera's
    threshold (``persons``); two or more are named in the headline, because the scorer's
    box and score describe only the most confident one. An older scorer reports no
    count, and the caption then says nothing about it.

    ``lens`` names the lens of a dual-lens camera that took the photo ("wide",
    "pan/tilt"; "wide + pan/tilt" for an album of both); None — a single-lens camera, or a frame of unknown source — adds nothing.

    ``frame_time`` ("HH:MM:SS") names when the photo was taken, for a follow-up frame
    grabbed well after the event the headline time refers to. ``unverified`` marks a photo
    that reached the alert without a score (scorer unavailable), so it is not read as a
    confirmed person.

    This never changes *whether* an alert goes out — the threshold gates on person
    confidence alone.
    """
    animal = getattr(score, "animal", None)
    if animal is not None and animal >= ANIMAL_CAPTION_MIN:
        emoji = f"{emoji}🐾"
    if light is True:
        emoji = f"{emoji}🔦"
    if camera:
        emoji = f"{emoji} {camera} ·"
    headline = f"{emoji} {detail} {time_str}".strip() if detail else f"{emoji} {time_str}"
    if frame_time:
        headline = f"{headline} · frame {frame_time}"
    persons = getattr(score, "persons", None)
    if isinstance(persons, int) and persons >= 2:
        headline = f"{headline} · {persons} people"
    if lens:
        headline = f"{headline} · {lens} {'lenses' if ' + ' in lens else 'lens'}"
    if unverified:
        headline = f"{headline} (unverified)"
    lines = [headline]
    if description:
        lines.append(f'"{description}"')
    if count:
        suffix = f" · last {minutes_since_last} min ago" if minutes_since_last else ""
        lines.append(f"📊 detection #{count} today{suffix}")
    return "\n".join(lines)


def outage_alert_due(fail_since, now, already_alerted, threshold):
    """True when a continuous outage has lasted >= threshold and we have not alerted yet.

    Keeps the once-a-minute timer from spamming: alert once per outage, not per tick.
    """
    if fail_since is None or already_alerted:
        return False
    return now - fail_since >= threshold


def format_duration(seconds):
    """Return a compact human-readable duration using at most two units."""
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    units = []
    if days:
        units.append(f"{days}d")
    if hours:
        units.append(f"{hours}h")
    if minutes:
        units.append(f"{minutes}m")
    if secs or not units:
        units.append(f"{secs}s")
    return " ".join(units[:2])


def should_send_alert(last_alert_ts, now, cooldown):
    """True when enough time has passed since the last detection alert.

    Rate-limits bursts of detections on one camera: the first alert (no prior
    timestamp) always passes; subsequent ones only after ``cooldown`` seconds.
    """
    if last_alert_ts is None:
        return True
    if now < last_alert_ts:
        return True                     # the clock stepped back: the cooldown is over
    return now - last_alert_ts >= cooldown


def send_operational(token, chat_id, text):
    """Route operational notices separately from detection photos and digests.

    Both override variables are required: a partial destination must never combine
    one site's bot with another site's chat. With no override, retain the caller's
    existing destination. Labels are escaped because send_text uses Telegram HTML.
    """
    import os

    override_token = os.environ.get("TAPO_OPS_TELEGRAM_TOKEN")
    override_chat = os.environ.get("TAPO_OPS_TELEGRAM_CHAT_ID")
    if bool(override_token) != bool(override_chat):
        return False
    if override_token and override_chat:
        token, chat_id = override_token, override_chat
    label = os.environ.get("TAPO_OPS_LABEL")
    if label:
        text = f"[{html.escape(label)}] {text}"
    return send_text(token, chat_id, text)


def _post_text(token, chat_id, text, parse_mode):
    fields = {"chat_id": chat_id, "text": text}
    if parse_mode:
        fields["parse_mode"] = parse_mode
    urllib.request.urlopen(
        urllib.request.Request(f"{_API}/bot{token}/sendMessage",
                               data=urllib.parse.urlencode(fields).encode()),
        timeout=10,
    )


def send_text(token, chat_id, text):
    """Send a Telegram message as HTML. Returns True on success.

    Callers pass either text already escaped for HTML (``outbox.summary_text``) or raw
    text with dynamic parts such as ``<urlopen error ...>``. Escaping here would double
    escape the first kind, so the message goes out as HTML first; when Telegram rejects
    it as unparseable (HTTP 400) it is resent as plain text with entities decoded, so an
    alert is never lost to a stray ``<``.
    """
    plain = False
    for attempt in range(2):
        try:
            _post_text(token, chat_id, html.unescape(text) if plain else text,
                       None if plain else "HTML")
            return True
        except urllib.error.HTTPError as exc:
            if exc.code == 400 and not plain:
                plain = True            # unparseable HTML: resend as plain text at once
                try:
                    _post_text(token, chat_id, html.unescape(text), None)
                    return True
                except Exception:  # noqa: BLE001 - best-effort; failure is reported as False
                    return False
            failed = _failed_post(exc, "sendMessage")
            if exc.code != 429:         # other refusals (401/403/5xx) are not retried
                return False
        except Exception as exc:  # noqa: BLE001 - network send is best-effort; classified by _failed_post
            failed = _failed_post(exc, "sendMessage")
        if failed:
            return failed               # UNCONFIRMED: most likely delivered, never resend
        if attempt == 0:
            time.sleep(_retry_delay())
    return False


def telegram_reachable(token, timeout=5):
    """True when the Bot API answers ``getMe`` with ok. Sends nothing to any chat.

    The outbox asks this before draining after an outage: a cheap, silent check, so a
    still-dead link costs one short request rather than a failed photo upload.
    """
    try:
        with urllib.request.urlopen(f"{_API}/bot{token}/getMe", timeout=timeout) as resp:
            return resp.status < 300 and '"ok":true' in resp.read().decode(errors="replace")
    except Exception:  # noqa: BLE001 - reachability probe; any error means unreachable
        return False


def _post_photo(token, chat_id, image, caption, record_id=True):
    """POST one photo to Telegram. Returns True on success, False on any failure."""
    caption = clip_caption(caption)
    try:
        boundary = "tapoMonitorBoundary"
        body = (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n{chat_id}\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"caption\"\r\n\r\n{caption}\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"snap.jpg\"\r\n"
            f"Content-Type: image/jpeg\r\n\r\n"
        ).encode() + image + f"\r\n--{boundary}--\r\n".encode()
        req = urllib.request.Request(
            f"{_API}/bot{token}/sendPhoto",
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            return _read_ok(resp, record_id)
    except Exception as exc:  # noqa: BLE001 - network send is best-effort; failure is classified by _failed_post
        return _failed_post(exc, "sendPhoto")


def _post_album(token, chat_id, images, caption):
    """POST several photos as one Telegram album (sendMediaGroup). True on success."""
    caption = clip_caption(caption)
    try:
        boundary = "tapoMonitorBoundary"
        media = [{"type": "photo", "media": f"attach://p{i}"} for i in range(len(images))]
        media[0]["caption"] = caption
        body = (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"chat_id\"\r\n\r\n{chat_id}\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"media\"\r\n\r\n"
            f"{json.dumps(media, ensure_ascii=False)}\r\n"
        ).encode()
        for i, image in enumerate(images):
            body += (
                f"--{boundary}\r\nContent-Disposition: form-data; name=\"p{i}\"; "
                f"filename=\"snap{i}.jpg\"\r\nContent-Type: image/jpeg\r\n\r\n"
            ).encode() + image + b"\r\n"
        body += f"--{boundary}--\r\n".encode()
        req = urllib.request.Request(
            f"{_API}/bot{token}/sendMediaGroup",
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            return _read_ok(resp, True)
    except Exception as exc:  # noqa: BLE001 - network send is best-effort; failure is classified by _failed_post
        return _failed_post(exc, "sendMediaGroup")


def _archive_bytes(archive_path, sent_image):
    """Frame to keep in the sent log: the pre-crop one when readable, else what we sent."""
    if not archive_path:
        return sent_image
    try:
        with open(archive_path, "rb") as f:
            return f.read()
    except OSError:
        return sent_image


def send_photo(token, chat_id, image_path, caption, archive_path=None,
               camera=None, score=None, archive=True, incident=None, send_path=None,
               record_id=True):
    """Send a photo with a caption via multipart/form-data. Returns True on success.

    ``archive_path`` names a different frame to keep in the sent log: ``crop_to_subject``
    cameras push a zoom, and only the uncropped scene shows whether the alert was a false
    positive. Unreadable? The sent frame is archived instead — never nothing.
    ``archive=False`` keeps non-alert traffic (the review digest) out of the sent log,
    which is read as the record of delivered alerts. ``incident`` and ``send_path`` (the
    delivery path, :data:`sentlog.SEND_PATHS`) only go to the sent-log index.
    ``record_id=False`` leaves :func:`last_message_id` alone: the zoom photo that follows
    an alert must not take over the id the alert clip replies to.
    """
    try:
        with open(image_path, "rb") as f:
            image = f.read()
    except OSError:
        return False
    ok = _post_photo(token, chat_id, image, caption, record_id)
    if not ok:
        # A transient Telegram/network failure would otherwise lose a real alert.
        time.sleep(_retry_delay())
        ok = _post_photo(token, chat_id, image, caption, record_id)
    ok = bool(ok)               # UNCONFIRMED counts as delivered
    if archive:
        # Best-effort diagnostic copy of the frame (opt-in via env).
        sentlog.archive_if_configured(_archive_bytes(archive_path, image), caption,
                                      delivered=ok, camera=camera, score=score,
                                      incident=incident, send_path=send_path)
    return ok


def send_album(token, chat_id, image_paths, caption, camera=None, scores=None,
               incident=None, send_path=None):
    """Send 2-10 photos as one album, the caption on the first. Returns True on success.

    One message for one visit: the lens album of a dual-lens camera. Every frame goes to
    the sent log under the same incident, but only after Telegram accepted the album; a
    failed album archives nothing, so the caller's fallback single photo is the only
    record of that attempt. ``scores`` lines up with ``image_paths``.
    """
    try:
        images = []
        for path in image_paths:
            with open(path, "rb") as f:
                images.append(f.read())
    except OSError:
        return False
    if not 2 <= len(images) <= 10:
        return False
    ok = _post_album(token, chat_id, images, caption)
    if not ok:
        time.sleep(_retry_delay())
        ok = _post_album(token, chat_id, images, caption)
    ok = bool(ok)               # UNCONFIRMED counts as delivered
    if ok:
        now = time.time()
        for i, image in enumerate(images):
            sentlog.archive_if_configured(
                image, caption, delivered=True, now=now + i * 1e-6, camera=camera,
                score=(scores[i] if scores and i < len(scores) else None),
                incident=incident, send_path=send_path)
    return ok


def _post_video(token, chat_id, video, caption, reply_to, timeout, width, height,
                duration):
    """POST one MP4 to Telegram (sendVideo). Returns True on success, False otherwise."""
    caption = clip_caption(caption)
    try:
        # Random boundary: unlike a JPEG, a 30 s clip is large enough that a fixed string
        # could plausibly occur in it.
        boundary = f"tapoMonitor{secrets.token_hex(16)}"
        fields = [("chat_id", chat_id), ("caption", caption), ("supports_streaming", "true")]
        for name, value in (("width", width), ("height", height), ("duration", duration)):
            if value is not None:
                fields.append((name, int(value)))
        if reply_to is not None:
            # Still delivered if the photo was deleted meanwhile, just not as a reply.
            fields.append(("reply_parameters", json.dumps(
                {"message_id": reply_to, "allow_sending_without_reply": True})))
        body = "".join(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n"
            for name, value in fields
        ).encode() + (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"video\"; filename=\"clip.mp4\"\r\n"
            f"Content-Type: video/mp4\r\n\r\n"
        ).encode() + video + f"\r\n--{boundary}--\r\n".encode()
        req = urllib.request.Request(
            f"{_API}/bot{token}/sendVideo",
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return _read_ok(resp, False)
    except Exception as exc:  # noqa: BLE001 - network send is best-effort; failure is classified by _failed_post
        return _failed_post(exc, "sendVideo")


def send_video(token, chat_id, video_path, caption, reply_to=None, timeout=120,
               width=None, height=None, duration=None):
    """Send an MP4 clip, as a reply to message ``reply_to`` when given. True on success.

    The alert clip follows its photo, so it is never archived to the sent log (the photo
    already is) and never changes :func:`last_message_id`. ``width``/``height``/
    ``duration`` are hints that let Telegram show the player at the right size at once.
    """
    try:
        with open(video_path, "rb") as f:
            video = f.read()
    except OSError:
        return False
    args = (token, chat_id, video, caption, reply_to, timeout, width, height, duration)
    ok = _post_video(*args)
    if not ok:
        time.sleep(_retry_delay())
        ok = _post_video(*args)
    ok = bool(ok)               # UNCONFIRMED counts as delivered
    return ok
