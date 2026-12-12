"""Snapshot grabbing, crop and downscale helpers split out of daemon.py.

Re-exported from :mod:`tapo_monitor.daemon`, so ``daemon.<name>`` keeps working.
"""

from __future__ import annotations

import math
import os
import subprocess
import tempfile

from . import (
    camera,
    detection,
    enrich,
    notify,
    scorer,
    snapshot,
)
from .config import (
    CameraConfig,
    resolve_rtsp_credentials,
)
from .daemon_state import log  # noqa: E402

_safe_unlink = snapshot.safe_unlink


def _default_snapshot(cfg: CameraConfig, stream=None, recorder_fallback=False):
    """Build a snapshot(cam, event) callable for one camera (RTSP only for now).

    Credentials and stream/port come from the config (resolved from the environment),
    NOT from the pytapo ``cam`` object, whose login is often a different account.
    ``stream`` overrides the camera's default RTSP stream (the sampler's follow-up
    grabs may want the high-res stream even where the hot path uses the fast one).
    """
    user, password = resolve_rtsp_credentials(cfg)
    # A dual-lens camera's frame says which lens took it, for the caption; the recorder
    # fallback below stays untagged, since nothing says which lens that recording shows.
    lens = detection.stream_lens(getattr(cfg, "event_profile", None), stream or cfg.rtsp_stream)

    def grab():
        url = snapshot.rtsp_url(
            camera.active_host(cfg), user, password, stream=stream or cfg.rtsp_stream,
            port=cfg.rtsp_port
        )
        native_grab = cfg.crop_to_subject and cfg.crop_from_native
        image = snapshot.capture_rtsp(url, timeout=cfg.rtsp_timeout, rotate=cfg.rotate,
                                      scale=not native_grab,
                                      keyframes_only=cfg.rtsp_keyframes_only)
        if image and native_grab:
            # The crop needs the detail, but nothing else does: a native frame reaching the
            # scorer, the captioner or Telegram costs all three for no gain. So reduce here,
            # once, and hand the original along only for the crop to use.
            width, height = snapshot.image_size(image)
            if width and width <= snapshot.DELIVERY_WIDTH:
                # This stream is already at (or below) delivery width — the native grab
                # returned the same frame, so there is no twin to carry and nothing to
                # reduce. Measured: the low-res substream of a C560WS is 1280x720.
                return image
            reduced = _reduced(image, os.path.dirname(image), width=width)
            if reduced:
                return snapshot.Frame(reduced, native=image, native_width=width,
                                      native_height=height)
            log.debug("crop_from_native %s: reduction failed, sending the native frame",
                      cfg.name)
        return image

    def snap(_cam, _event):
        image = snapshot.with_lens(grab(), lens)
        if image or not recorder_fallback:
            return image or None
        image = snapshot.latest_recording_frame(
            camera.recording_hosts(cfg) if cfg.hosts else cfg.host,
            timeout=cfg.rtsp_timeout, rotate=cfg.rotate)
        if image:
            log.info("snapshot %s: live RTSP failed, using recorder fallback", cfg.name)
        return image
    return snap


def _sampler_snapshot(cfg: CameraConfig):
    return _default_snapshot(cfg, stream=cfg.sampler.stream)


def _lens_snapshot(cfg: CameraConfig):
    """Grab from the second lens of a dual-lens camera (``lens_pick_stream``)."""
    return _default_snapshot(cfg, stream=cfg.lens_pick_stream)


def _widen_to_scene_ratio(cw, ch, w, h, widen_frac, min_ratio):
    """Widen only a vertical sliver to the minimum useful aspect ratio. Pure.

    Sizing each axis on its own can yield a vertical sliver — which Telegram shows as a
    strip and :func:`_reduced` never resamples, because it is already narrower than the
    delivery width. A standing person is naturally taller than the scene, however, so
    forcing every portrait crop to the scene ratio throws away too much of the zoom.

    Widen only until ``min_ratio`` is reached, and never beyond ``widen_frac`` of the
    frame. Narrowing is never an option: it would cut the subject's own box.
    """
    want = ch * min_ratio
    if cw >= want:
        return cw                                   # already wide enough
    return max(cw, min(want, widen_frac * w, float(w)))


def compute_crop(box, w, h, pad=0.4, min_frac=0.22, skip_frac=0.55,
                 widen_frac=0.60, min_ratio=2 / 3):
    """Padded, clamped integer crop rect ``(x, y, cw, ch)`` around a person box, or None.

    Returns None when the subject already fills >= ``skip_frac`` of the frame (nothing to
    zoom to). Otherwise pads the box by ``pad`` on each side, enforces a minimum size
    (``min_frac`` of the frame) so a distant, tiny box still yields a readable photo with
    context rather than a postage stamp, and widens a too-tall result towards the scene
    ratio (see :func:`_widen_to_scene_ratio`). Pure.

    The rect is centred on the box where the frame allows it, and clamped inside the frame
    otherwise — a subject standing at the edge of the scene sits at the edge of its crop,
    which is the best any rect containing it can do.
    """
    if w <= 0 or h <= 0:
        return None
    try:
        x1, y1, x2, y2 = (float(v) for v in box)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in (x1, y1, x2, y2)):
        return None
    # YOLO boxes can overshoot an input edge, particularly on a tiled inference pass.
    # Measure and centre the crop on their visible part; an entirely off-frame result is
    # not a useful subject crop.
    x1, x2 = max(0.0, x1), min(float(w), x2)
    y1, y2 = max(0.0, y1), min(float(h), y2)
    bw, bh = x2 - x1, y2 - y1
    if bw <= 0 or bh <= 0:
        return None
    if bw * bh >= skip_frac * w * h:
        return None
    cw = min(max(bw * (1 + 2 * pad), min_frac * w), float(w))
    ch = min(max(bh * (1 + 2 * pad), min_frac * h), float(h))
    cw = _widen_to_scene_ratio(cw, ch, w, h, widen_frac, min_ratio)
    ccx, ccy = (x1 + x2) / 2, (y1 + y2) / 2
    x = min(max(0.0, ccx - cw / 2), w - cw)
    y = min(max(0.0, ccy - ch / 2), h - ch)
    return (round(x), round(y), round(cw), round(ch))


def _run_ffmpeg(argv, timeout=20):  # pragma: no cover - subprocess I/O
    """Run one silent ffmpeg conversion, raising on failure. The single place to add
    logging or flags for every still-image transform the daemon makes."""
    subprocess.run(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   timeout=timeout, check=True)


def _run_crop_ffmpeg(image, out_path, rect):
    x, y, cw, ch = rect
    _run_ffmpeg(["ffmpeg", "-y", "-i", image, "-vf", f"crop={cw}:{ch}:{x}:{y}",
                 "-q:v", "2", out_path])


def crop_for_subject(cfg, image, out_dir, secrets=None, score_result=None, run_ffmpeg=None,
                     source=None, source_width=None, source_height=None, etype=None):
    """Crop ``image`` to the detected person (a zoom) for ``crop_to_subject`` cameras.

    Re-scores the chosen frame with tiling to get the person box + frame dims, then
    ffmpeg-crops to a padded box. Returns the crop path, or ``image`` unchanged when
    cropping is off, there is no box, the subject already fills the frame, or ffmpeg fails
    — the alert always goes out with *some* image.

    ``source`` (with its ``source_width``) crops a higher-resolution copy of the same
    frame instead of the scored one, scaling the rect into its coordinate space. Scoring
    stays on the small frame: the service resizes to its input size regardless, so a 4K
    frame buys no accuracy and costs the *shared* scorer 2-3x per request. Only the crop
    needs the pixels. Both frames come from one grab, so there is no time skew between
    where the subject was scored and where it is cropped.

    ``source_height`` bounds the scaled rect. Without it the rect is clamped against a
    height inferred from the scale factor, which is right whenever the aspect ratio is
    preserved — but the real value is preferred, because a rotated or letterboxed stream
    breaks that assumption and an overflowing rect costs the alert its zoom.
    """
    if not getattr(cfg, "crop_to_subject", False) or not cfg.scorer.url:
        return image
    result = score_result
    if result is None:
        result = scorer.score(cfg.scorer, image, timeout=cfg.scorer.timeout,
                                    tiles=cfg.scorer.tiles,
                                    source_id=scorer.source_id_for_camera(cfg.name),
                                    ignore_zones=scorer.zones_for_lens(
                                        cfg.scorer, snapshot.frame_lens(image)),
                                    max_person_box=cfg.scorer.max_person_box,
                                    ignore_boxes=cfg.scorer.ignore_boxes,
                                    ignore_boxes_mode=cfg.scorer.ignore_boxes_mode,
                                    alert_zones=cfg.scorer.alert_zones,
                                    alert_zones_mode=cfg.scorer.alert_zones_mode)
    if not result:
        return image
    vboxes = result.get("vehicle_boxes") or []
    if etype == "vehicle":
        # A vehicle alert zooms on the car even when the same frame also holds
        # a person; the person alert is a separate message with its own crop.
        # vehicle_scores is parallel to vehicle_boxes: crop to the best-scoring car.
        box = None
        scores = result.get("vehicle_scores") or []

        def _score_at(i):
            try:
                return float(scores[i]) if i < len(scores) else 0.0
            except (TypeError, ValueError):
                return 0.0

        try:
            if vboxes:
                best = vboxes[max(range(len(vboxes)), key=_score_at)]
                box = [float(v) for v in best]
        except (TypeError, ValueError):
            box = None
    else:
        # Person alerts (and callers without an explicit etype) only use the
        # person box. Without one the full frame is the honest photo.
        box = scorer.subject_box(result)
    w, h = result.get("w"), result.get("h")
    if not box or not w or not h:
        return image
    rect = compute_crop(box, w, h, min_frac=getattr(cfg, "crop_min_frac", 0.22))
    if rect is None:
        return image
    crop_target = image
    if source and source_width and w and h:
        factor_x = source_width / w
        factor_y = (source_height / h) if source_height else factor_x
        if factor_x >= 1 and factor_y >= 1 and (factor_x > 1 or factor_y > 1):
            x, cw = (round(v * factor_x) for v in (rect[0], rect[2]))
            y, ch = (round(v * factor_y) for v in (rect[1], rect[3]))
            max_w, max_h = source_width, source_height or round(h * factor_y)
            cw, ch = min(cw, max_w), min(ch, max_h)
            x = min(max(0, x), max_w - cw)
            y = min(max(0, y), max_h - ch)
            rect = (x, y, cw, ch)
            crop_target = source
    out_path = _unique_jpg(out_dir, "crop_")
    try:
        (run_ffmpeg or _run_crop_ffmpeg)(crop_target, out_path, rect)
    except Exception:  # noqa: BLE001 - ffmpeg runner may raise anything; fall back to the uncropped image
        log.debug("crop_to_subject: ffmpeg failed for %s", crop_target, exc_info=True)
        _safe_unlink(out_path)
        return image
    if os.path.exists(out_path) and os.path.getsize(out_path) > 0:
        log.info("crop_to_subject %s: zoomed to %s", cfg.name, rect)
        return out_path
    _safe_unlink(out_path)
    return image


def _unique_jpg(out_dir, prefix):
    """A fresh, collision-free ``.jpg`` path (created empty) in ``out_dir``.

    Millisecond-stamped names collided between threads; ``mkstemp`` cannot. Without an
    ``out_dir`` the process temp dir is used, never a hard-coded ``/tmp``. The caller
    unlinks it when the render fails.
    """
    fd, path = tempfile.mkstemp(prefix=prefix, suffix=".jpg", dir=out_dir or None)
    os.close(fd)
    return path


def _run_downscale(src, out_path):
    _run_ffmpeg(snapshot.downscale_args(src, out_path))


def _reduced(src, out_dir, run=None, width=None):
    """Downscaled copy of ``src`` for delivery, or None if it is not needed or failed.

    A crop is usually already narrower than the delivery width; scaling it up adds no
    detail and only inflates the upload, so an image that is small enough is left alone.
    ``width`` skips the probe for a caller that already measured it.
    """
    if width is None:
        width = snapshot.image_width(src)
    if width and width <= snapshot.DELIVERY_WIDTH:
        return None
    out_path = _unique_jpg(out_dir, "small_")
    try:
        (run or _run_downscale)(src, out_path)
    except Exception:  # noqa: BLE001 - ffmpeg runner may raise anything; deliver the original image
        log.debug("downscale failed for %s", src, exc_info=True)
        _safe_unlink(out_path)
        return None
    if os.path.exists(out_path) and os.path.getsize(out_path) > 0:
        return out_path
    _safe_unlink(out_path)
    return None


def _crop_too_small(cfg, crop, floor=None):
    """Whether the crop is narrower than ``floor`` px (default ``crop_min_px``; 0 = never)."""
    if floor is None:
        floor = getattr(cfg, "crop_min_px", 0)
    if not floor:
        return False
    width = snapshot.image_width(crop)
    return bool(width) and width < floor


def _caption_describe(cfg, groq_key, images, vision=None):
    """Caption-only Groq for already-approved frame(s); never blocks a send.

    ``images`` may be a single path or a chronological sequence — a sequence lets the
    caption describe movement and direction across the event, not one frozen pose.
    """
    if not cfg.enrich.groq:
        return ""
    desc = enrich.groq_describe(groq_key, images, **(vision or {}))
    return "" if notify.is_empty_scene(desc) else desc
