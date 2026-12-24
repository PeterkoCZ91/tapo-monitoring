"""Reolink SD clip: window, frame rate, remux argv and the fetch with fakes."""

import asyncio
import os
from datetime import datetime
from types import SimpleNamespace

from tapo_monitor import config as cfg
from tapo_monitor import reolinksd


def _cam():
    return cfg.load_config_from_dict({"cameras": [{
        "name": "front", "host": "203.0.113.10", "detection": {"sources": ["reolink"]},
        "clip_video": True, "clip_source": "reolink_sd"}]}).cameras[0]


def _media(**kw):
    base = dict(video_frames=[b"\x00\x00\x01a", b"\x00\x00\x01b"], audio_frames=[b"\xff\xf1"],
                video_codec="h265", video_duration=1.0,
                start_time=datetime.fromtimestamp(5000))
    base.update(kw)
    return SimpleNamespace(**base)


def _fake_download(media):
    async def download(host, user, password, begin, end):
        download.args = (host, begin, end)
        return media
    return download


def test_window_and_frame_rate():
    begin, end = reolinksd.window(1000, 2, 30)
    assert (end - begin).total_seconds() == 32
    assert begin == datetime.fromtimestamp(998)
    assert reolinksd.frame_rate(200, 10.0) == 199 / 10.0
    assert reolinksd.frame_rate(1, 0.0) == reolinksd.FALLBACK_FPS
    assert reolinksd.frame_rate(50, 0) == reolinksd.FALLBACK_FPS


def test_remux_args_with_and_without_audio():
    a = reolinksd.remux_args("v.hevc", "a.aac", "o.mp4", 19.88)
    assert a[a.index("-r") + 1] == "19.880"
    assert a.count("-i") == 2 and "hvc1" in a and a[-1] == "o.mp4"
    assert reolinksd.remux_args("v.hevc", None, "o.mp4", 20).count("-i") == 1


def test_fetch_remuxes_streams(tmp_path):
    seen = {}

    def run(argv, timeout):
        seen["argv"] = argv
        seen["video"] = open(argv[argv.index("-i") + 1], "rb").read()
        seen["audio"] = open(argv[argv.index("-i", argv.index("-i") + 1) + 1], "rb").read()
        open(argv[-1], "wb").write(b"mp4")

    dl = _fake_download(_media(start_time=_camera_stamp(5000)))
    path, start = reolinksd.fetch_sd_clip(_cam(), 1000, str(tmp_path), 2, 30,
                                          download=dl, run=run)
    assert path == str(tmp_path / "sd.mp4") and start == 5000
    assert seen["video"].endswith(b"b") and seen["audio"] == b"\xff\xf1"
    assert dl.args[0] == "203.0.113.10"
    assert sorted(os.listdir(tmp_path)) == ["sd.mp4"]    # raw streams removed


def test_fetch_failures_return_none(tmp_path):
    def boom(*a):
        raise ConnectionError("down")

    async def failing(*a):
        raise boom()

    cam = _cam()
    run = lambda argv, timeout: None  # noqa: E731
    assert reolinksd.fetch_sd_clip(cam, 1, str(tmp_path), 2, 30,
                                   download=failing, run=run) == (None, None)
    for media in (_media(video_frames=[]), _media(video_codec="h264")):
        assert reolinksd.fetch_sd_clip(cam, 1, str(tmp_path), 2, 30,
                                       download=_fake_download(media), run=run) == (None, None)
    # remux that writes nothing
    assert reolinksd.fetch_sd_clip(cam, 1, str(tmp_path), 2, 30,
                                   download=_fake_download(_media()), run=run) == (None, None)


def test_download_closes_the_whole_host_not_only_baichuan():
    """``Host()`` opens an HTTP session in its constructor; only ``Host.logout`` closes it."""
    calls = []

    class FakeBaichuan:
        async def login(self):
            calls.append("login")

        async def logout(self):
            calls.append("baichuan.logout")

        async def _download_recording(self, *args):
            yield b"x"

    class FakeHost:
        def __init__(self, *args):
            self.baichuan = FakeBaichuan()
            self._uid = {}

        async def logout(self):
            calls.append("host.logout")

    media = SimpleNamespace(decode_chunk=lambda chunk, final: None)
    asyncio.run(reolinksd._download(
        "203.0.113.10", "u", "p", None, None,
        host_factory=FakeHost, stream_factory=lambda: media))
    assert calls == ["login", "host.logout"]


_SC = b"\x00\x00\x00\x01"
_HEVC_PFRAME = _SC + b"\x02\x01xx"       # NAL type 1, no parameter sets
_HEVC_KEY = _SC + b"\x40\x01vps" + _SC + b"\x42\x01sps" + _SC + b"\x26\x01idr"
_H264_KEY = _SC + b"\x67\x4dsps" + _SC + b"\x65\x88idr"


def test_sniff_codec_reads_parameter_sets_from_any_frame():
    assert reolinksd.sniff_codec([_HEVC_PFRAME, _HEVC_PFRAME, _HEVC_KEY]) == ("h265", 2)
    assert reolinksd.sniff_codec([_HEVC_KEY]) == ("h265", 0)
    assert reolinksd.sniff_codec([_H264_KEY, _HEVC_PFRAME]) == ("h264", 0)
    assert reolinksd.sniff_codec([_HEVC_PFRAME, b"junk"]) == (None, None)
    assert reolinksd.sniff_codec([]) == (None, None)


def test_fetch_trusts_the_stream_over_a_wrong_header_label(tmp_path):
    """A window that starts mid-GOP leaves the library on the header's H264 label."""
    seen = {}

    def run(argv, timeout):
        seen["video"] = open(argv[argv.index("-i") + 1], "rb").read()
        open(argv[-1], "wb").write(b"mp4")

    media = _media(video_codec="H264", video_frames=[_HEVC_PFRAME, _HEVC_PFRAME, _HEVC_KEY])
    path, _ = reolinksd.fetch_sd_clip(_cam(), 1000, str(tmp_path), 2, 30,
                                      download=_fake_download(media), run=run)
    assert path == str(tmp_path / "sd.mp4")
    assert seen["video"] == _HEVC_KEY       # frames before the first parameter set dropped


def test_fetch_still_refuses_a_real_h264_stream(tmp_path):
    media = _media(video_codec="H264", video_frames=[_H264_KEY])
    assert reolinksd.fetch_sd_clip(_cam(), 1, str(tmp_path), 2, 30,
                                   download=_fake_download(media),
                                   run=lambda argv, timeout: None) == (None, None)


def _camera_stamp(true_epoch):
    """The recording start as the library hands it over: the camera stores its local wall
    clock as if it were UTC, so ``fromtimestamp`` lands one UTC offset after the truth."""
    offset = datetime.fromtimestamp(true_epoch).astimezone().utcoffset().total_seconds()
    return datetime.fromtimestamp(true_epoch + offset)


def test_window_start_is_the_true_epoch_not_the_camera_stamp(tmp_path):
    true = 1_800_000_000
    media = _media(start_time=_camera_stamp(true))
    path, start = reolinksd.fetch_sd_clip(
        _cam(), true, str(tmp_path), 2, 30, download=_fake_download(media),
        run=lambda argv, timeout: open(argv[-1], "wb").write(b"mp4"))
    assert path and start == true


def test_window_start_moves_past_dropped_leading_frames(tmp_path):
    true = 1_800_000_000
    frames = [_HEVC_PFRAME] * 20 + [_HEVC_KEY] * 20      # 40 frames in 2 s: 20 fps
    media = _media(start_time=_camera_stamp(true), video_frames=frames, video_duration=2.0)
    _, start = reolinksd.fetch_sd_clip(
        _cam(), true, str(tmp_path), 2, 30, download=_fake_download(media),
        run=lambda argv, timeout: open(argv[-1], "wb").write(b"mp4"))
    assert start == true + 1                               # 20 frames at 20 fps = 1 s
