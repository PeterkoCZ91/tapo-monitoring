"""Alert clip from a Reolink camera's SD card over Baichuan (TCP 9000), with its audio.

A Reolink camera sends no audio over RTSP, but its SD recording has it. ``clip_source:
reolink_sd`` downloads the event window from the card with ``reolink_aio`` (0.23.1 or newer,
which has the recording download), then remuxes the raw streams itself: the camera labels
its frames H.264 although they are HEVC, so the library's own MP4 helpers fail. The video
frames go to a raw ``.hevc`` file, the audio frames (already ADTS AAC) to a ``.aac`` file,
and ffmpeg copies both into one MP4 at the frame rate measured from the frame times. The
normal transcode of :mod:`alertclip` takes it from there (it keeps the audio).

The download uses its own short-lived login, so the long-lived event subscription is never
touched. The recording is complete only after the camera closes its file, so the clip is
due like a card clip and a failed read is retried by the queue. ``reolink_aio`` and the
camera are I/O kept out of tests: the functions take injectable collaborators.
"""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
from datetime import datetime, timedelta, timezone

from . import camera, logsafe
from .config import resolve_camera_credentials

log = logging.getLogger(__name__)

# Whole download, login included; a 32 s main-stream window is ~30 MB.
DOWNLOAD_TIMEOUT = 120
MAX_BYTES = 200 * 1024 * 1024
# Used only when the frame times give no usable rate.
FALLBACK_FPS = 20.0
REMUX_TIMEOUT = 120


def window(start, pre_roll, seconds):
    """Naive local ``(begin, end)`` datetimes (the camera's clock) for an event. Pure."""
    begin = datetime.fromtimestamp(int(start) - int(pre_roll))
    return begin, begin + timedelta(seconds=int(pre_roll) + int(seconds))


def sniff_codec(frames):
    """``(codec, index)``: the codec named by the first parameter set in the frames, and the
    index of the frame that carries it. ``(None, None)`` when no frame has one. Pure.

    The library reads the codec from the first frame only. A window that starts in the
    middle of a group of pictures has no parameter set there, so the camera's header label
    (wrongly H264 on this camera) stands, although later frames are plain HEVC. HEVC VPS
    and SPS (NAL types 32, 33) and H.264 SPS (type 7) cannot be mistaken for each other.
    """
    for i, frame in enumerate(frames):
        pos = frame.find(b"\x00\x00\x01")
        while pos != -1 and pos + 3 < len(frame):
            nal = frame[pos + 3]
            if (nal >> 1) & 0x3F in (32, 33) and not nal & 0x81:
                return "h265", i
            if nal & 0x1F == 7 and not nal & 0x80:
                return "h264", i
            pos = frame.find(b"\x00\x00\x01", pos + 3)
    return None, None


def frame_rate(frames, duration):
    """Frames per second from a frame count and the seconds they span. Pure."""
    if frames > 1 and duration and duration > 0:
        rate = (frames - 1) / duration
        if 1.0 <= rate <= 120.0:
            return rate
    return FALLBACK_FPS


def remux_args(hevc, aac, dst, fps):
    """ffmpeg argv: raw HEVC (at ``fps``) and ADTS AAC copied into one MP4. Pure.

    ``aac`` is None for a recording without audio.
    """
    argv = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "hevc", "-r", f"{fps:.3f}", "-i", hevc]
    if aac:
        argv += ["-f", "aac", "-i", aac]
    return argv + ["-c", "copy", "-tag:v", "hvc1", dst]


async def _download(host, user, password, begin, end, *, host_factory=None,
                    stream_factory=None):  # pragma: no cover - camera I/O
    if host_factory is None:
        from reolink_aio.api import Host as host_factory
    if stream_factory is None:
        from reolink_aio.baichuan.media_decoder import MediaStream as stream_factory
    api = host_factory(host, user, password)
    bc = api.baichuan
    media = stream_factory()
    size = 0
    await bc.login()
    try:
        for name in ("get_host_data", "get_states", "get_uid"):
            try:
                await getattr(bc, name)()
            except Exception:  # noqa: BLE001 - best effort, only the UID matters
                log.debug("reolink sd: %s failed", name, exc_info=True)
        # reolink_aio looks the UID up per channel; without its HTTP API only None is set.
        api._uid[0] = api._uid.get(None, "Unknown")
        async for chunk in bc._download_recording(0, begin, end, "main", media):
            size += len(chunk)
            if size > MAX_BYTES:
                raise ValueError(f"recording larger than {MAX_BYTES} bytes")
            media.decode_chunk(chunk, final=False)
        media.decode_chunk(b"", final=True)
    finally:
        # Host.logout, not only baichuan: the constructor opened an HTTP session too.
        try:
            await api.logout()
        except Exception:  # noqa: BLE001 - best-effort logout
            log.debug("reolink sd: logout failed", exc_info=True)
    return media


def _run_ffmpeg(argv, timeout):  # pragma: no cover - real process
    subprocess.run(argv, check=True, timeout=timeout, stdout=subprocess.DEVNULL,
                   stderr=subprocess.PIPE)


def fetch_sd_clip(cfg, start, out_dir, pre_roll, seconds, guard=None, *,
                  download=None, run=_run_ffmpeg):
    """Download the event window from the card: ``(path, window_start)``.

    ``window_start`` is the epoch second of the recording's first frame (None when the
    camera did not say). ``(None, None)`` on any failure, so the caller can fall back.
    """
    del guard    # the card is read over Baichuan, not through pytapo's freshness guard
    begin, end = window(start, pre_roll, seconds)
    user, password, _cloud = resolve_camera_credentials(cfg)
    download = download or _download
    try:
        media = asyncio.run(asyncio.wait_for(
            download(camera.active_host(cfg), user, password, begin, end),
            DOWNLOAD_TIMEOUT))
    except Exception as exc:  # noqa: BLE001 - no clip is the failure, the caller falls back
        log.warning("clip %s: reolink SD download failed: %s", cfg.name,
                    logsafe.describe(exc))
        return None, None
    frames = list(getattr(media, "video_frames", None) or [])
    if not frames:
        log.warning("clip %s: reolink SD returned no video", cfg.name)
        return None, None
    label = (getattr(media, "video_codec", None) or "").lower()
    codec, first_key = sniff_codec(frames)
    if codec is None and label and "265" not in label and "hevc" not in label:
        log.warning("clip %s: reolink SD video is %s, only HEVC is remuxed", cfg.name, label)
        return None, None
    if codec == "h264":
        log.warning("clip %s: reolink SD video is h264, only HEVC is remuxed", cfg.name)
        return None, None
    if codec == "h265" and label and "265" not in label and "hevc" not in label:
        log.info("clip %s: reolink SD frames are HEVC although the header says %s; "
                 "%d leading frame(s) without a parameter set dropped",
                 cfg.name, label, first_key)
    fps_all = frame_rate(len(frames), getattr(media, "video_duration", 0.0))
    skipped_s = 0
    if first_key:
        skipped_s = int(first_key / fps_all)
        frames = frames[first_key:]
    hevc = os.path.join(out_dir, "sd.hevc")
    aac = os.path.join(out_dir, "sd.aac")
    dst = os.path.join(out_dir, "sd.mp4")
    audio = list(getattr(media, "audio_frames", None) or [])
    try:
        with open(hevc, "wb") as f:
            f.write(b"".join(frames))
        if audio:
            with open(aac, "wb") as f:
                f.write(b"".join(audio))
        fps = fps_all
        run(remux_args(hevc, aac if audio else None, dst, fps), timeout=REMUX_TIMEOUT)
    except Exception as exc:  # noqa: BLE001
        log.warning("clip %s: reolink SD remux failed: %s", cfg.name, logsafe.describe(exc))
        return None, None
    finally:
        for path in (hevc, aac):
            try:
                os.unlink(path)
            except OSError:
                pass
    if not os.path.exists(dst) or os.path.getsize(dst) == 0:
        log.warning("clip %s: reolink SD remux wrote nothing", cfg.name)
        return None, None
    started = getattr(media, "start_time", None)
    try:
        # The camera stores its local wall clock as if it were UTC and the library turns that
        # into a local time, so the stamp is one UTC offset late. Read it back as the wall
        # clock it is, then as local time (the window above is local time too).
        window_start = (int(datetime.fromtimestamp(started.timestamp(), timezone.utc)
                            .replace(tzinfo=None).timestamp()) + skipped_s) if started else None
    except (OverflowError, OSError, ValueError):
        window_start = None
    return dst, window_start
