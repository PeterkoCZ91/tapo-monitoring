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

    dl = _fake_download(_media())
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
