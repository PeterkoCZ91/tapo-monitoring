from tapo_monitor import daemon, notify, snapshot
from tests._daemon_helpers import (  # noqa: F401
    _app_with_stall_threshold,
    _cam,
    _fresh_recall_state,
    patch_daemon,
)
from tests.conftest import FakeResponse as _Resp


def test_compute_crop_pads_and_centres_on_box():
    # small box (100..140 x, 100..200 y) in a 1000x1000 frame -> padded, min-size crop
    rect = daemon.compute_crop([100, 100, 140, 200], 1000, 1000, pad=0.4, min_frac=0.22)
    x, y, cw, ch = rect
    assert cw >= 220 and ch >= 220               # enforced min 22% of frame
    assert x <= 120 <= x + cw and y <= 150 <= y + ch   # box centre inside the crop
    assert x >= 0 and x + cw <= 1000 and y >= 0 and y + ch <= 1000


def test_compute_crop_none_when_subject_fills_frame():
    assert daemon.compute_crop([0, 0, 900, 900], 1000, 1000, skip_frac=0.55) is None


def test_compute_crop_clamps_to_frame_edges():
    rect = daemon.compute_crop([0, 0, 30, 40], 1000, 1000)   # box in the corner
    x, y, cw, ch = rect
    assert x == 0 and y == 0 and x + cw <= 1000 and y + ch <= 1000


def test_crop_for_subject_crops_to_box(tmp_path):
    cam = _cam(crop_to_subject=True, scorer={"url": "http://x/score", "tiles": 2})
    src = tmp_path / "frame.jpg"
    src.write_bytes(b"jpeg")
    result = {"person": 0.9, "box": [100, 100, 200, 300], "w": 1000, "h": 800}
    captured = {}
    def fake_ffmpeg(image, out_path, rect):
        captured["rect"] = rect
        open(out_path, "w").write("crop")
    out = daemon.crop_for_subject(cam, str(src), str(tmp_path),
                                  score_result=result, run_ffmpeg=fake_ffmpeg)
    assert out != str(src) and out.endswith(".jpg")
    assert captured["rect"][2] > 0 and captured["rect"][3] > 0


def test_crop_for_subject_returns_original_without_box(tmp_path):
    cam = _cam(crop_to_subject=True, scorer={"url": "http://x/score"})
    src = tmp_path / "frame.jpg"
    src.write_bytes(b"jpeg")
    out = daemon.crop_for_subject(cam, str(src), str(tmp_path),
                                  score_result={"person": 0.1, "box": None},
                                  run_ffmpeg=lambda *a: None)
    assert out == str(src)


def test_crop_for_subject_noop_when_disabled(tmp_path):
    cam = _cam(scorer={"url": "http://x/score"})     # crop_to_subject defaults False
    src = tmp_path / "frame.jpg"
    src.write_bytes(b"jpeg")
    out = daemon.crop_for_subject(cam, str(src), str(tmp_path),
                                  score_result={"box": [1, 2, 3, 4], "w": 100, "h": 100})
    assert out == str(src)


def test_send_alert_photo_archives_uncropped_scene(monkeypatch, tmp_path):
    # The zoom is what the user wants in Telegram; the sent log needs the scene, or a
    # false positive on an empty yard is unreviewable — it archives a blurry close-up.
    cam = _cam(crop_to_subject=True, scorer={"url": "http://x/score", "tiles": 2})
    full = tmp_path / "frame.jpg"
    full.write_bytes(b"\xff\xd8WHOLE-SCENE")
    crop = tmp_path / "crop.jpg"
    crop.write_bytes(b"\xff\xd8ZOOM")
    patch_daemon(monkeypatch, "crop_for_subject", lambda *a, **k: str(crop))
    posted = []
    monkeypatch.setattr(notify.urllib.request, "urlopen",
                        lambda req, timeout=None: (posted.append(req.data), _Resp(b'{"ok":true}'))[1])
    archive = tmp_path / "sent"
    monkeypatch.setenv("TAPO_SENT_LOG_DIR", str(archive))

    ok = daemon.send_alert_photo(cam, {"telegram_token": "t", "telegram_chat": "c"},
                                 str(full), "caption", score=0.8)

    assert ok is True
    assert b"ZOOM" in posted[0]                     # Telegram got the zoom
    saved = list(archive.glob("*.jpg"))
    assert len(saved) == 1
    assert saved[0].read_bytes() == b"\xff\xd8WHOLE-SCENE"


def _native_frame(path):
    return daemon.snapshot.Frame(str(path), native=str(path))


def _crop_send_setup(monkeypatch, tmp_path, crop_width, crop_min_px=400):
    cam = _cam(crop_to_subject=True, crop_min_px=crop_min_px,
               scorer={"url": "http://x/score", "tiles": 2})
    full = tmp_path / "frame.jpg"
    full.write_bytes(b"\xff\xd8WHOLE-SCENE")
    crop = tmp_path / "crop.jpg"
    crop.write_bytes(b"\xff\xd8ZOOM")
    calls = []
    patch_daemon(monkeypatch, "crop_for_subject",
                        lambda *a, **k: (calls.append(1), str(crop))[1])
    monkeypatch.setattr(daemon.snapshot, "image_width", lambda p: crop_width)
    patch_daemon(monkeypatch, "_reduced", lambda *a, **k: None)
    posted = []
    monkeypatch.setattr(notify.urllib.request, "urlopen",
                        lambda req, timeout=None: (posted.append(req.data), _Resp(b'{"ok":true}'))[1])
    archive = tmp_path / "sent"
    monkeypatch.setenv("TAPO_SENT_LOG_DIR", str(archive))
    return cam, full, crop, calls, posted, archive


def test_unscored_alert_is_sent_whole_not_cropped(monkeypatch, tmp_path):
    # Scorer unavailable -> passthrough with no score. Re-scoring just to zoom on a
    # low-confidence box once sent an unreadable 154px patch as the alert.
    cam, full, _crop, calls, posted, _archive = _crop_send_setup(monkeypatch, tmp_path, 900)

    ok = daemon.send_alert_photo(cam, {"telegram_token": "t", "telegram_chat": "c"},
                                 str(full), "caption", score=None)

    assert ok is True
    assert calls == []
    assert len(posted) == 1 and b"WHOLE-SCENE" in posted[0]


def test_small_crop_sends_whole_frame_then_the_crop(monkeypatch, tmp_path):
    cam, full, crop, calls, posted, archive = _crop_send_setup(monkeypatch, tmp_path, 154)

    ok = daemon.send_alert_photo(cam, {"telegram_token": "t", "telegram_chat": "c"},
                                 _native_frame(full), "caption", score=0.8)

    assert ok is True
    assert len(posted) == 2
    assert b"WHOLE-SCENE" in posted[0] and b"caption" in posted[0]
    assert b"ZOOM" in posted[1]
    saved = list(archive.glob("*.jpg"))
    assert len(saved) == 1 and saved[0].read_bytes() == b"\xff\xd8WHOLE-SCENE"
    assert not crop.exists()


def test_normal_crop_is_still_the_only_photo(monkeypatch, tmp_path):
    cam, full, _crop, _calls, posted, _archive = _crop_send_setup(monkeypatch, tmp_path, 900)

    daemon.send_alert_photo(cam, {"telegram_token": "t", "telegram_chat": "c"},
                            _native_frame(full), "caption", score=0.8)

    assert len(posted) == 1 and b"ZOOM" in posted[0]


def test_crop_min_px_zero_keeps_small_crops_as_before(monkeypatch, tmp_path):
    cam, full, _crop, _calls, posted, _archive = _crop_send_setup(monkeypatch, tmp_path, 154,
                                                                  crop_min_px=0)

    daemon.send_alert_photo(cam, {"telegram_token": "t", "telegram_chat": "c"},
                            _native_frame(full), "caption", score=0.8)

    assert len(posted) == 1 and b"ZOOM" in posted[0]


def test_crop_min_px_does_not_apply_without_a_native_source(monkeypatch, tmp_path):
    # crop_min_px counts native pixels, so a crop cut from the delivery-width frame keeps
    # its single zoom photo; crop_min_px_delivery (off by default) is the floor there.
    cam, full, _crop, _calls, posted, _archive = _crop_send_setup(monkeypatch, tmp_path, 282)

    daemon.send_alert_photo(cam, {"telegram_token": "t", "telegram_chat": "c"},
                            str(full), "caption", score=0.8)

    assert len(posted) == 1 and b"ZOOM" in posted[0]


def test_crop_min_px_delivery_sends_the_whole_frame_instead_of_a_tiny_crop(
        monkeypatch, tmp_path):
    # An SD frame (1280 px, no native) gave a 154 px crop of a distant
    # walker, which Telegram blew up into mush. Opt-in floor: below it, no zoom at all.
    cam, full, crop, _calls, posted, _archive = _crop_send_setup(monkeypatch, tmp_path, 154)
    cam.crop_min_px_delivery = 300

    ok = daemon.send_alert_photo(cam, {"telegram_token": "t", "telegram_chat": "c"},
                                 str(full), "caption", score=0.8)

    assert ok is True
    assert len(posted) == 1
    assert b"WHOLE-SCENE" in posted[0] and b"caption" in posted[0]
    assert not crop.exists()


def test_crop_min_px_delivery_keeps_a_crop_wide_enough(monkeypatch, tmp_path):
    cam, full, _crop, _calls, posted, _archive = _crop_send_setup(monkeypatch, tmp_path, 462)
    cam.crop_min_px_delivery = 300

    daemon.send_alert_photo(cam, {"telegram_token": "t", "telegram_chat": "c"},
                            str(full), "caption", score=0.8)

    assert len(posted) == 1 and b"ZOOM" in posted[0]


def test_default_snapshot_returns_delivery_frame_carrying_its_native_twin(monkeypatch, tmp_path):
    # The snapshot factory feeds *every* consumer (live scorer, sampler, Groq, Telegram).
    # Handing them a native frame made all of them pay 4K; only the crop wants it. So the
    # frame handed out is delivery width, with the native original riding along for the crop.
    native = tmp_path / "native.jpg"
    native.write_bytes(b"4k")
    scene = tmp_path / "scene.jpg"
    scene.write_bytes(b"1280")
    monkeypatch.setattr(daemon.snapshot, "capture_rtsp", lambda url, **kw: str(native))
    monkeypatch.setattr(daemon.snapshot, "image_size", lambda p: (3840, 2160))
    patch_daemon(monkeypatch, "_reduced", lambda src, out_dir, run=None, width=None: str(scene))
    patch_daemon(monkeypatch, "resolve_rtsp_credentials", lambda cfg: ("u", "p"))

    out = daemon._default_snapshot(_cam(crop_to_subject=True, crop_from_native=True))(None, None)

    assert str(out) == str(scene)              # consumers see the delivery-width frame
    assert out.native == str(native)           # the crop can still reach the full detail
    assert out.native_width == 3840


def test_tick_reports_a_failing_loop_step_to_the_watchdog(monkeypatch):
    # The wiring this whole feature rests on: a raising loop_step must be what feeds the
    # stall watchdog. Isolated tests of update_stall cannot catch this being mis-wired.
    app = _app_with_stall_threshold(900)
    state = daemon.MonitorState()
    sent = []
    monkeypatch.setattr(daemon.notify, "send_text",
                        lambda tok, chat, text: (sent.append(text), True)[1])
    monkeypatch.setattr(daemon, "loop_step",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("broken tick")))
    secrets = {"telegram_token": "t", "telegram_chat": "c"}

    for now in (1000, 1500, 1900, 2500):
        daemon.tick(app, {}, state, now=now, secrets=secrets,
                    last_control=None, control_interval=60)

    assert len(sent) == 1 and sent[0].startswith("🔴")


def test_tick_returns_last_control_from_a_healthy_loop_step(monkeypatch):
    app = _app_with_stall_threshold(900)
    state = daemon.MonitorState()
    monkeypatch.setattr(daemon, "loop_step", lambda *a, **k: 4242)

    out = daemon.tick(app, {}, state, now=1000, secrets={"telegram_token": "t",
                                                         "telegram_chat": "c"},
                      last_control=None, control_interval=60)

    assert out == 4242
    assert state.tick_fail_since is None


def test_safe_unlink_removes_the_native_twin_too(tmp_path):
    # Every consumer already funnels its frame through _safe_unlink; carrying the twin
    # there is what keeps a sampler that drops 5 of 6 frames from leaking 5 native files.
    native = tmp_path / "native.jpg"
    native.write_bytes(b"4k")
    scene = tmp_path / "scene.jpg"
    scene.write_bytes(b"1280")

    daemon._safe_unlink(snapshot.Frame(str(scene), native=str(native)))

    assert not scene.exists() and not native.exists()


def test_send_alert_photo_crops_from_the_native_twin(monkeypatch, tmp_path):
    # No config flag is consulted here: the frame either carries a native original or not.
    cam = _cam(crop_to_subject=True, scorer={"url": "http://x/score", "tiles": 2})
    native = tmp_path / "native.jpg"
    native.write_bytes(b"\xff\xd8NATIVE")
    scene = tmp_path / "scene.jpg"
    scene.write_bytes(b"\xff\xd8SCENE")
    seen = {}

    def fake_crop(cfg, image, out_dir, secrets=None, **kw):
        seen.update(image=image, source=kw.get("source"), width=kw.get("source_width"))
        crop = tmp_path / "crop.jpg"
        crop.write_bytes(b"\xff\xd8CROP")
        return str(crop)

    patch_daemon(monkeypatch, "crop_for_subject", fake_crop)
    patch_daemon(monkeypatch, "_reduced", lambda *a, **k: None)   # crop already narrow
    posted = []
    monkeypatch.setattr(notify.urllib.request, "urlopen",
                        lambda req, timeout=None: (posted.append(req.data), _Resp(b'{"ok":true}'))[1])
    archive = tmp_path / "sent"
    monkeypatch.setenv("TAPO_SENT_LOG_DIR", str(archive))

    frame = snapshot.Frame(str(scene), native=str(native), native_width=3840)
    ok = daemon.send_alert_photo(cam, {"telegram_token": "t", "telegram_chat": "c"},
                                 frame, "caption", score=0.8)

    assert ok is True
    assert seen == {"image": str(scene), "source": str(native), "width": 3840}
    assert b"CROP" in posted[0]
    assert list(archive.glob("*.jpg"))[0].read_bytes() == b"\xff\xd8SCENE"


def _crop_archive_case(monkeypatch, tmp_path, ffmpeg):
    cam = _cam(crop_to_subject=True, scorer={"url": "http://x/score", "tiles": 2})
    native = tmp_path / "native.jpg"
    native.write_bytes(b"\xff\xd8NATIVE")
    scene = tmp_path / "scene.jpg"
    scene.write_bytes(b"\xff\xd8SCENE")
    crop = tmp_path / "crop.jpg"
    crop.write_bytes(b"\xff\xd8CROP")
    patch_daemon(monkeypatch, "crop_for_subject", lambda *a, **k: str(crop))
    patch_daemon(monkeypatch, "_reduced", lambda *a, **k: None)
    patch_daemon(monkeypatch, "_run_ffmpeg", ffmpeg)
    monkeypatch.setattr(notify.urllib.request, "urlopen",
                        lambda req, timeout=None: _Resp(b'{"ok":true}'))
    archive = tmp_path / "sent"
    monkeypatch.setenv("TAPO_SENT_LOG_DIR", str(archive))
    frame = snapshot.Frame(str(scene), native=str(native), native_width=3840)
    assert daemon.send_alert_photo(cam, {"telegram_token": "t", "telegram_chat": "c"},
                                   frame, "caption", score=0.8)
    return native, archive


def test_send_alert_photo_archives_a_reduced_native_when_it_cropped_from_it(monkeypatch, tmp_path):
    # A postage-stamp crop cannot be reviewed from the delivery-width copy later.
    ran = []

    def fake_ffmpeg(argv, timeout=20):
        ran.append(argv)
        with open(argv[-1], "wb") as fh:
            fh.write(b"\xff\xd8ARCHIVE")

    native, archive = _crop_archive_case(monkeypatch, tmp_path, fake_ffmpeg)
    assert ran and ran[0][ran[0].index("-i") + 1] == str(native)
    assert list(archive.glob("*.jpg"))[0].read_bytes() == b"\xff\xd8ARCHIVE"
    assert list(tmp_path.glob("archive_*")) == []          # temp copy removed


def test_send_alert_photo_archives_the_scene_when_the_reduced_native_fails(monkeypatch, tmp_path):
    def broken(argv, timeout=20):
        raise OSError("ffmpeg gone")

    _, archive = _crop_archive_case(monkeypatch, tmp_path, broken)
    assert list(archive.glob("*.jpg"))[0].read_bytes() == b"\xff\xd8SCENE"


def test_default_snapshot_keeps_native_resolution_for_crop_cameras(monkeypatch, tmp_path):
    # The crop is only worth taking from a frame that still has the detail in it.
    seen = {}
    monkeypatch.setattr(daemon.snapshot, "capture_rtsp",
                        lambda url, **kw: seen.update(kw) or str(tmp_path / "f.jpg"))
    patch_daemon(monkeypatch, "resolve_rtsp_credentials", lambda cfg: ("u", "p"))

    daemon._default_snapshot(_cam(crop_to_subject=True, crop_from_native=True))(None, None)
    assert seen["scale"] is False


def test_default_snapshot_scales_for_crop_camera_without_native_opt_in(monkeypatch, tmp_path):
    # A native grab is measurably slower on a weak machine (~+0.5s on a Pi Zero, plus a
    # probe and a reduction), so cropping alone must not opt a camera into it.
    seen = {}
    monkeypatch.setattr(daemon.snapshot, "capture_rtsp",
                        lambda url, **kw: seen.update(kw) or str(tmp_path / "f.jpg"))
    patch_daemon(monkeypatch, "resolve_rtsp_credentials", lambda cfg: ("u", "p"))

    daemon._default_snapshot(_cam(crop_to_subject=True))(None, None)
    assert seen["scale"] is True


def test_default_snapshot_scales_when_not_cropping(monkeypatch, tmp_path):
    # Every other camera keeps paying the cheap downscale at capture, as before.
    seen = {}
    monkeypatch.setattr(daemon.snapshot, "capture_rtsp",
                        lambda url, **kw: seen.update(kw) or str(tmp_path / "f.jpg"))
    patch_daemon(monkeypatch, "resolve_rtsp_credentials", lambda cfg: ("u", "p"))

    daemon._default_snapshot(_cam())(None, None)
    assert seen["scale"] is True


def test_reduced_skips_images_already_within_delivery_width(monkeypatch, tmp_path):
    # A crop is usually narrower than the delivery width; running it through the scaler
    # would upscale it, adding no detail and inflating the file (measured 74kB -> 122kB).
    src = tmp_path / "crop.jpg"
    src.write_bytes(b"jpeg")
    monkeypatch.setattr(daemon.snapshot, "image_width", lambda p: 842)
    ran = []

    assert daemon._reduced(str(src), str(tmp_path), lambda s, o: ran.append(s)) is None
    assert ran == []


def test_reduced_still_scales_a_wide_image(monkeypatch, tmp_path):
    src = tmp_path / "native.jpg"
    src.write_bytes(b"jpeg")
    monkeypatch.setattr(daemon.snapshot, "image_width", lambda p: 3840)

    out = daemon._reduced(str(src), str(tmp_path), lambda s, o: open(o, "w").write("small"))
    assert out and out != str(src)


def test_crop_for_subject_scales_box_into_source_frame(tmp_path):
    # Scoring a 4K frame costs the shared scorer 2-3x (measured 4.7-7.0s vs 2.4s) for a
    # decision it makes at 640px anyway. So the box is found on the downscaled copy and
    # scaled back up to crop the native frame — same grab, so no time skew between them.
    cam = _cam(crop_to_subject=True, crop_from_native=True,
               scorer={"url": "http://x/score", "tiles": 2})
    small = tmp_path / "small.jpg"
    small.write_bytes(b"jpeg-1280")
    native = tmp_path / "native.jpg"
    native.write_bytes(b"jpeg-3840")
    scored = {"person": 0.9, "box": [100, 100, 200, 300], "w": 1280, "h": 720}
    captured = {}

    def fake_ffmpeg(image, out_path, rect):
        captured["image"] = image
        captured["rect"] = rect
        open(out_path, "w").write("crop")

    out = daemon.crop_for_subject(cam, str(small), str(tmp_path), score_result=scored,
                                  run_ffmpeg=fake_ffmpeg, source=str(native),
                                  source_width=3840)

    assert out != str(small)
    assert captured["image"] == str(native)          # the native frame is what gets cropped
    plain = daemon.compute_crop(scored["box"], 1280, 720)
    assert captured["rect"] == tuple(round(v * 3.0) for v in plain)   # 3840/1280


def test_send_alert_photo_removes_the_crop_it_created(monkeypatch, tmp_path):
    # The crop is this function's own temp file. The caller unlinks the frame it passed in,
    # so an unremoved crop leaks one file per alert — that is how the Pi tmpfs filled up.
    cam = _cam(crop_to_subject=True, scorer={"url": "http://x/score", "tiles": 2})
    full = tmp_path / "frame.jpg"
    full.write_bytes(b"\xff\xd8WHOLE")
    crop = tmp_path / "crop_123.jpg"
    crop.write_bytes(b"\xff\xd8ZOOM")
    patch_daemon(monkeypatch, "crop_for_subject", lambda *a, **k: str(crop))
    monkeypatch.setattr(notify.urllib.request, "urlopen",
                        lambda req, timeout=None: _Resp(b'{"ok":true}'))
    monkeypatch.delenv("TAPO_SENT_LOG_DIR", raising=False)

    daemon.send_alert_photo(cam, {"telegram_token": "t", "telegram_chat": "c"},
                            str(full), "caption", score=0.8)

    assert not crop.exists()        # the zoom we made is gone
    assert full.exists()            # the frame we were handed is still the caller's


def test_send_alert_photo_archives_sent_frame_without_crop(monkeypatch, tmp_path):
    # No crop configured: sent and archived frame are the same, as before.
    cam = _cam(scorer={"url": "http://x/score"})
    src = tmp_path / "frame.jpg"
    src.write_bytes(b"\xff\xd8PLAIN")
    monkeypatch.setattr(notify.urllib.request, "urlopen",
                        lambda req, timeout=None: _Resp(b'{"ok":true}'))
    archive = tmp_path / "sent"
    monkeypatch.setenv("TAPO_SENT_LOG_DIR", str(archive))

    assert daemon.send_alert_photo(cam, {"telegram_token": "t", "telegram_chat": "c"},
                                   str(src), "caption") is True

    saved = list(archive.glob("*.jpg"))
    assert len(saved) == 1
    assert saved[0].read_bytes() == b"\xff\xd8PLAIN"


def test_tick_hands_the_workers_to_loop_step(monkeypatch):
    app = _app_with_stall_threshold(900)
    seen = {}

    def fake(*a, **k):
        seen.update(k)
        return 1

    monkeypatch.setattr(daemon, "loop_step", fake)
    daemon.tick(app, {}, daemon.MonitorState(), now=10, secrets={}, last_control=None,
                control_interval=60, sd_worker="sd", hub_worker="hub", battery_runner="bat")
    assert seen["workers"] == daemon.LoopWorkers("sd", "hub", "bat")
    assert "hooks" not in seen
