import threading
from unittest.mock import sentinel

import pytest

from tapo_monitor import config as cfg
from tapo_monitor import daemon
from tests._daemon_helpers import (  # noqa: F401
    _cam,
    _fresh_recall_state,
    _nightvision_fakecam,
    patch_daemon,
)


def test_run_once_plans_each_camera():
    app = cfg.load_config_from_dict({"cameras": [
        {"name": "a", "host": "203.0.113.10"},
        {"name": "b", "host": "203.0.113.11", "role": "static"},
    ]})
    plans = daemon.run_once(app, now=1000, is_night=lambda: True, is_raining=lambda *a, **k: False)
    assert plans["a"].autotrack_on is True
    assert plans["b"].autotrack_on is False


def test_run_once_keeps_injected_weather_callback_contract():
    app = cfg.load_config_from_dict({"cameras": [
        {"name": "a", "host": "203.0.113.10",
         "weather": {"strategy": "lower_sensitivity"}},
    ]})
    seen = []

    def is_raining(now, threshold, poll_interval):
        seen.append((now, threshold, poll_interval))
        return False

    daemon.run_once(app, now=1000, is_night=lambda: True, is_raining=is_raining)
    assert seen == [(1000, 0.1, 900)]


def test_run_once_skips_weather_when_strategy_none():
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    called = {"weather": 0}
    def is_raining(*a, **k):
        called["weather"] += 1
        return True
    # default weather strategy is "none" -> weather must not be queried
    daemon.run_once(app, now=1, is_night=lambda: True, is_raining=is_raining)
    assert called["weather"] == 0


def test_run_once_passes_configured_location_to_weather(monkeypatch):
    app = cfg.AppConfig(
        location=cfg.Location(
            lat=sentinel.weather_lat, lon=sentinel.weather_lon, tz=sentinel.weather_tz,
        ),
        cameras=[_cam(name="a", weather={"strategy": "lower_sensitivity"})],
    )
    seen = {}
    def is_raining(now, **kwargs):
        seen.update(kwargs)
        return True
    monkeypatch.setattr(daemon.weather, "is_raining_now", is_raining)
    plans = daemon.run_once(app, now=1, is_night=lambda: True)
    assert seen == {"threshold": 0.1, "poll_interval": 900,
                    "lat": sentinel.weather_lat, "lon": sentinel.weather_lon,
                    "tz": sentinel.weather_tz}
    assert plans["a"].motion_sensitivity == 20


def test_run_once_applies_via_connect(monkeypatch):
    from tapo_monitor import tracking
    monkeypatch.setattr(tracking._time, "sleep", lambda _: None)
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})

    class FakeCam:
        def __init__(self):
            self.state = False
            self.sensitivity = None
        def executeFunction(self, *a, **k):
            pass
        def setMotionDetection(self, sensitivity=False, enabled=None, **kw):
            self.sensitivity = sensitivity
        def setAutoTrackTarget(self, enabled):
            self.state = enabled
        def getAutoTrackTarget(self):
            return {"enabled": "on" if self.state else "off"}

    cam = FakeCam()
    daemon.run_once(app, now=1, connect=lambda c: (cam, None),
                    is_night=lambda: True, is_raining=lambda *a, **k: False)
    assert cam.state is True             # auto-track asserted on (night)
    assert cam.sensitivity == 60         # sensitivity applied as int


def test_run_once_skips_the_recall_for_a_camera_the_twin_saw_in_privacy_mode(monkeypatch):
    # Wiring test on purpose: apply_plan can skip perfectly and still change nothing in
    # production if the control pass never tells it which cameras are parked. This
    # project has shipped that exact shape of dead code twice.
    from tapo_monitor import tracking
    monkeypatch.setattr(tracking._time, "sleep", lambda _: None)
    app = cfg.load_config_from_dict({"cameras": [
        {"name": "yard", "host": "203.0.113.10", "tracking": {"day_preset": "4"}},
    ]})
    recalled = []

    class FakeCam:
        def executeFunction(self, *a, **k):
            pass
        def setMotionDetection(self, sensitivity=False, enabled=None, **kw):
            pass
        def setPersonDetection(self, enabled, sensitivity=False):
            pass
        def setVehicleDetection(self, enabled, sensitivity=False):
            pass
        def setPreset(self, preset):
            recalled.append(preset)
        def setAutoTrackTarget(self, enabled):
            pass
        def getAutoTrackTarget(self):
            return {"enabled": "off"}

    cam = FakeCam()
    daemon.run_once(app, now=1, connect=lambda c: (cam, None),
                    is_night=lambda: False, is_raining=lambda *a, **k: False,
                    privacy={"yard"})
    assert recalled == []

    daemon.run_once(app, now=1, connect=lambda c: (cam, None),
                    is_night=lambda: False, is_raining=lambda *a, **k: False,
                    privacy=set())
    assert recalled == ["4"]


def test_apply_plan_self_heals_person_detection(monkeypatch):
    # Regression 2026-06-15: the camera's AI person detection (events_1 bit 19)
    # silently went 'off' after a daemon restart, so people arrived only as bare
    # motion and got dropped. apply_plan must re-assert person detection ON each
    # tick — the same self-heal the daemon already does for motion/auto-track.
    from tapo_monitor import tracking
    monkeypatch.setattr(tracking._time, "sleep", lambda _: None)

    class FakeCam:
        def __init__(self):
            self.person = None
        def executeFunction(self, *a, **k):
            pass
        def setMotionDetection(self, sensitivity=False, enabled=None, **kw):
            pass
        def setPersonDetection(self, enabled, sensitivity=False):
            self.person = enabled
        def setAutoTrackTarget(self, enabled):
            pass
        def getAutoTrackTarget(self):
            return {"enabled": "off"}

    cam = FakeCam()
    plan = daemon.plan_camera(_cam(), night=False, rain_active=False)
    daemon.apply_plan(cam, plan)
    assert cam.person is True


def test_apply_plan_sets_person_sensitivity_when_configured(monkeypatch):
    # The camera's AI person detector (events_1 bit 19) can false-fire "person" on an
    # empty yard. Lowering its sensitivity at the source quiets those empty alerts.
    # When a per-camera person_sensitivity is configured, apply_plan must pass it to
    # setPersonDetection so it is re-asserted (self-healing) every control tick.
    from tapo_monitor import tracking
    monkeypatch.setattr(tracking._time, "sleep", lambda _: None)

    class FakeCam:
        def __init__(self):
            self.person = None
            self.person_sensitivity = "unset"
        def executeFunction(self, *a, **k):
            pass
        def setMotionDetection(self, sensitivity=False, enabled=None, **kw):
            pass
        def setPersonDetection(self, enabled, sensitivity=False):
            self.person = enabled
            self.person_sensitivity = sensitivity
        def setVehicleDetection(self, enabled, sensitivity=False):
            pass
        def setAutoTrackTarget(self, enabled):
            pass
        def getAutoTrackTarget(self):
            return {"enabled": "off"}

    cam = FakeCam()
    plan = daemon.plan_camera(_cam(person_sensitivity=40), night=False, rain_active=False)
    daemon.apply_plan(cam, plan)
    assert cam.person is True
    assert cam.person_sensitivity == 40


def test_apply_plan_person_sensitivity_default_unchanged(monkeypatch):
    # With no person_sensitivity configured, apply_plan must NOT pass a sensitivity,
    # leaving the camera's value untouched (pytapo default sentinel False).
    from tapo_monitor import tracking
    monkeypatch.setattr(tracking._time, "sleep", lambda _: None)

    class FakeCam:
        def __init__(self):
            self.person = None
            self.person_sensitivity = "unset"
        def executeFunction(self, *a, **k):
            pass
        def setMotionDetection(self, sensitivity=False, enabled=None, **kw):
            pass
        def setPersonDetection(self, enabled, sensitivity=False):
            self.person = enabled
            self.person_sensitivity = sensitivity
        def setVehicleDetection(self, enabled, sensitivity=False):
            pass
        def setAutoTrackTarget(self, enabled):
            pass
        def getAutoTrackTarget(self):
            return {"enabled": "off"}

    cam = FakeCam()
    plan = daemon.plan_camera(_cam(), night=False, rain_active=False)
    daemon.apply_plan(cam, plan)
    assert cam.person is True
    assert cam.person_sensitivity is False  # default sentinel -> camera value unchanged


def test_apply_plan_forces_ir_at_night(monkeypatch):
    # night_vision: ir -> daemon forces the camera to IR ("on") during the night window.
    FakeCam, tracking = _nightvision_fakecam()
    monkeypatch.setattr(tracking._time, "sleep", lambda _: None)
    cam = FakeCam()
    plan = daemon.plan_camera(_cam(night_vision="ir"), night=True, rain_active=False)
    daemon.apply_plan(cam, plan)
    assert cam.daynight == "on"


def test_plan_night_vision_mode_follows_light_trigger_window():
    from datetime import datetime
    firmware = _cam(light_trigger={"window": "00:30-04:30", "mode": "firmware"})
    inside, outside = datetime(2026, 1, 1, 3, 4), datetime(2026, 1, 1, 23, 1)
    assert daemon.plan_camera(firmware, True, False, inside).night_vision_mode == "md_night_vision"
    assert daemon.plan_camera(firmware, True, False, outside).night_vision_mode == "inf_night_vision"
    software = _cam(light_trigger="00:30-04:30")
    assert daemon.plan_camera(software, True, False, inside).night_vision_mode is None
    assert daemon.plan_camera(_cam(), True, False, inside).night_vision_mode is None


def test_apply_night_vision_mode_writes_only_on_change(caplog):
    class Cam:
        def __init__(self, mode):
            self.mode, self.writes = mode, []

        def getNightVisionModeConfig(self):
            return {"image": {"switch": {"night_vision_mode": self.mode}}}

        def setNightVisionModeConfig(self, mode):
            self.writes.append(mode)
            self.mode = mode

    cam = Cam("md_night_vision")
    daemon._apply_night_vision_mode(cam, "md_night_vision")
    assert cam.writes == []
    cam = Cam("inf_night_vision")
    with caplog.at_level("INFO"):
        daemon._apply_night_vision_mode(cam, "md_night_vision", "c")
    assert cam.writes == ["md_night_vision"]
    assert "inf_night_vision -> md_night_vision on c" in caplog.text


def test_apply_night_vision_mode_counts_refusal():
    class Cam:
        def getNightVisionModeConfig(self):
            raise RuntimeError("unreadable")

        def setNightVisionModeConfig(self, mode):
            raise RuntimeError("-40106")

    failures = {}
    daemon._apply_night_vision_mode(Cam(), "md_night_vision", failures=failures)
    assert failures == {"night_vision_mode": 1}


def test_apply_plan_ir_daytime_restores_colour(monkeypatch):
    # By day the same camera must be put back to day/colour ("off"), not left on IR.
    FakeCam, tracking = _nightvision_fakecam()
    monkeypatch.setattr(tracking._time, "sleep", lambda _: None)
    cam = FakeCam()
    plan = daemon.plan_camera(_cam(night_vision="ir"), night=False, rain_active=False)
    daemon.apply_plan(cam, plan)
    assert cam.daynight == "off"


def test_crop_for_subject_person_alert_uses_person_box_when_both_exist(monkeypatch, tmp_path):
    # The companion to the vehicle case: a person alert on a frame that also
    # holds a car must zoom on the person, not the car.
    cam = _cam(crop_to_subject=True, scorer={"url": "http://x/score"})
    image = str(tmp_path / "frame.jpg")
    open(image, "wb").write(b"frame")
    result = {"w": 1280, "h": 720, "box": [600, 100, 700, 300],
              "vehicle_boxes": [[100, 400, 500, 600]]}
    rects = []

    def fake_ffmpeg(src, out, rect):
        rects.append(rect)
        open(out, "wb").write(b"crop")

    cropped = daemon.crop_for_subject(cam, image, str(tmp_path),
                                      score_result=result, run_ffmpeg=fake_ffmpeg,
                                      etype="person")
    assert cropped != image
    x, y, cw, ch = rects[0]
    # The person box is high and right; the vehicle box is low and left.
    assert y < 300 and x > 200


def test_crop_for_subject_person_alert_without_person_box_stays_uncropped(monkeypatch, tmp_path):
    # A person alert must never zoom on a car in the frame. With no person box
    # the whole frame is the honest photo.
    cam = _cam(crop_to_subject=True, scorer={"url": "http://x/score"})
    image = str(tmp_path / "frame.jpg")
    open(image, "wb").write(b"frame")
    result = {"w": 1280, "h": 720, "box": None,
              "vehicle_boxes": [[100, 400, 500, 600]], "vehicle_scores": [0.9]}
    called = []

    def fake_ffmpeg(src, out, rect):
        called.append(rect)
        open(out, "wb").write(b"crop")

    cropped = daemon.crop_for_subject(cam, image, str(tmp_path),
                                      score_result=result, run_ffmpeg=fake_ffmpeg,
                                      etype="person")
    assert cropped == image
    assert called == []


def test_crop_for_subject_vehicle_alert_picks_best_scoring_vehicle(monkeypatch, tmp_path):
    # vehicle_scores is parallel to vehicle_boxes; the first box is not always
    # the best one. The crop should follow the highest-scoring vehicle.
    cam = _cam(crop_to_subject=True, scorer={"url": "http://x/score"})
    image = str(tmp_path / "frame.jpg")
    open(image, "wb").write(b"frame")
    result = {"w": 1280, "h": 720,
              "vehicle_boxes": [[100, 400, 200, 480], [900, 100, 1100, 400]],
              "vehicle_scores": [0.4, 0.9]}
    rects = []

    def fake_ffmpeg(src, out, rect):
        rects.append(rect)
        open(out, "wb").write(b"crop")

    cropped = daemon.crop_for_subject(cam, image, str(tmp_path),
                                      score_result=result, run_ffmpeg=fake_ffmpeg,
                                      etype="vehicle")
    assert cropped != image
    x, y, cw, ch = rects[0]
    assert x > 800 and y < 200


def test_crop_for_subject_vehicle_alert_tolerates_none_score(monkeypatch, tmp_path):
    cam = _cam(crop_to_subject=True, scorer={"url": "http://x/score"})
    image = str(tmp_path / "frame.jpg")
    open(image, "wb").write(b"frame")
    result = {"w": 1280, "h": 720,
              "vehicle_boxes": [[100, 400, 200, 480], [900, 100, 1100, 400]],
              "vehicle_scores": [None, 0.5]}
    rects = []

    def fake_ffmpeg(src, out, rect):
        rects.append(rect)
        open(out, "wb").write(b"crop")

    cropped = daemon.crop_for_subject(cam, image, str(tmp_path),
                                      score_result=result, run_ffmpeg=fake_ffmpeg,
                                      etype="vehicle")
    assert cropped != image
    assert rects[0][0] > 800


def test_crop_for_subject_vehicle_alert_uses_vehicle_box_not_person_box(monkeypatch, tmp_path):
    # A single frame can hold both a person and a car. The person alert and the
    # vehicle alert are separate messages, and each must zoom on its own subject.
    cam = _cam(crop_to_subject=True, scorer={"url": "http://x/score"})
    image = str(tmp_path / "frame.jpg")
    open(image, "wb").write(b"frame")
    result = {"w": 1280, "h": 720, "box": [600, 100, 700, 300],
              "vehicle_boxes": [[100, 400, 500, 600]]}
    rects = []

    def fake_ffmpeg(src, out, rect):
        rects.append(rect)
        open(out, "wb").write(b"crop")

    cropped = daemon.crop_for_subject(cam, image, str(tmp_path),
                                      score_result=result, run_ffmpeg=fake_ffmpeg,
                                      etype="vehicle")
    assert cropped != image
    x, y, cw, ch = rects[0]
    # The vehicle box is low and left; the person box is high and right.
    assert y > 300 and x < 200


def test_crop_for_subject_falls_back_to_vehicle_box(monkeypatch, tmp_path):
    # A vehicle alert whose score has no person box should still be cropped to
    # the car. Without the fallback the whole frame goes out.
    cam = _cam(crop_to_subject=True, scorer={"url": "http://x/score"})
    image = str(tmp_path / "frame.jpg")
    open(image, "wb").write(b"frame")
    result = {"w": 1280, "h": 720, "box": None,
              "vehicle_boxes": [[100, 100, 500, 500]]}
    rects = []

    def fake_ffmpeg(src, out, rect):
        rects.append(rect)
        open(out, "wb").write(b"crop")

    cropped = daemon.crop_for_subject(cam, image, str(tmp_path),
                                      score_result=result, run_ffmpeg=fake_ffmpeg,
                                      etype="vehicle")
    assert cropped != image
    assert len(rects) == 1
    x, y, cw, ch = rects[0]
    assert x <= 100 and y <= 100 and x + cw >= 500 and y + ch >= 500


def test_select_recording_frame_picks_sharpest_above_threshold():
    cam = _cam(sd_snapshot=True, snapshot_source="recording",
               scorer={"url": "http://x/score", "threshold": 0.4})
    frames = ["f0.jpg", "f1.jpg", "f2.jpg"]
    scores = {"f0.jpg": 0.2, "f1.jpg": 0.9, "f2.jpg": 0.7}   # f0 below threshold
    blur = {"f1.jpg": 8.0, "f2.jpg": 3.0}                    # f2 sharper
    image, s = daemon._select_recording_frame(
        cam, event={"start_time": 1}, etype="person", frames=frames,
        score=lambda f: scores[f], blur_score=lambda f: blur[f])
    assert image == "f2.jpg"
    assert s == 0.7


def test_select_recording_frame_keeps_frames_when_size_unknown(monkeypatch):
    # A failed ffprobe returns (None, None), which is truthy. An unknown size
    # must keep the frame: the option gates size, it must not drop every frame
    # when the size cannot be measured.
    cam = _cam(sd_snapshot=True, snapshot_source="sd",
               scorer={"url": "http://x/score", "threshold": 0.4},
               min_person_height=0.30)
    monkeypatch.setattr(daemon.snapshot, "image_size", lambda p: (None, None))
    scores = {"f0.jpg": 0.9}

    def score(f):
        return scores[f]
    score.boxes = {"f0.jpg": [10, 300, 60, 330]}

    image, s = daemon._select_recording_frame(
        cam, event={"start_time": 1}, etype="person", frames=["f0.jpg"],
        score=score, blur_score=lambda f, box=None: 1.0, pick="largest")
    assert (image, s) == ("f0.jpg", 0.9)


def test_select_recording_frame_keeps_frames_without_boxes(monkeypatch):
    # A scorer that returns no boxes leaves the size gate unable to judge.
    # Keep the frame rather than treating a missing box as "too small".
    cam = _cam(sd_snapshot=True, snapshot_source="sd",
               scorer={"url": "http://x/score", "threshold": 0.4},
               min_person_height=0.30)
    monkeypatch.setattr(daemon.snapshot, "image_size", lambda p: (1280, 720))
    scores = {"f0.jpg": 0.9}

    def score(f):
        return scores[f]
    score.boxes = {}

    image, s = daemon._select_recording_frame(
        cam, event={"start_time": 1}, etype="person", frames=["f0.jpg"],
        score=score, blur_score=lambda f, box=None: 1.0, pick="largest")
    assert (image, s) == ("f0.jpg", 0.9)


def test_select_recording_frame_rejects_a_sequence_of_only_small_people(monkeypatch):
    # Every card frame holds a confident but distant person. No usable close
    # picture exists, so the follow-up records too_far and sends nothing.
    cam = _cam(sd_snapshot=True, snapshot_source="sd",
               scorer={"url": "http://x/score", "threshold": 0.4},
               min_person_height=0.30)
    monkeypatch.setattr(daemon.snapshot, "image_size", lambda p: (1280, 720))
    actions = []
    monkeypatch.setattr(daemon.monitor, "audit_event",
                        lambda cfg, ev, etype, path, action, **kw: actions.append((action, kw.get("reason"))))
    monkeypatch.setattr(daemon.monitor, "sample_drop", lambda *a, **kw: None)
    scores = {"f0.jpg": 0.9, "f1.jpg": 0.8}

    def score(f):
        return scores[f]
    score.boxes = {"f0.jpg": [10, 300, 60, 330], "f1.jpg": [10, 320, 60, 350]}

    image, s = daemon._select_recording_frame(
        cam, event={"start_time": 1}, etype="person", frames=["f0.jpg", "f1.jpg"],
        score=score, blur_score=lambda f, box=None: 1.0, pick="largest")
    assert (image, s) == (None, None)
    assert ("drop", "too_far") in actions


def test_select_recording_frame_falls_back_to_small_person_when_opted_in(monkeypatch):
    # Cameras with a fixed wide view may never get a close frame. The fallback
    # sends the best small one instead of losing the alert.
    cam = _cam(sd_snapshot=True, snapshot_source="sd",
               scorer={"url": "http://x/score", "threshold": 0.4},
               min_person_height=0.30, min_person_height_fallback=True)
    monkeypatch.setattr(daemon.snapshot, "image_size", lambda p: (1280, 720))
    scores = {"f0.jpg": 0.9, "f1.jpg": 0.8}

    def score(f):
        return scores[f]
    score.boxes = {"f0.jpg": [10, 300, 60, 330], "f1.jpg": [10, 320, 60, 350]}

    image, s = daemon._select_recording_frame(
        cam, event={"start_time": 1}, etype="person", frames=["f0.jpg", "f1.jpg"],
        score=score, blur_score=lambda f, box=None: 1.0, pick="largest")
    assert (image, s) == ("f0.jpg", 0.9)


def test_select_recording_frame_ring_is_not_gated_by_min_person_height(monkeypatch):
    # Battery-camera doorbell frames go through the same picker as "ring"; a small
    # person box must not drop a ring as too_far.
    cam = _cam(sd_snapshot=True, snapshot_source="sd",
               scorer={"url": "http://x/score", "threshold": 0.4},
               min_person_height=0.30)
    monkeypatch.setattr(daemon.snapshot, "image_size", lambda p: (1280, 720))
    actions = []
    monkeypatch.setattr(daemon.monitor, "audit_event",
                        lambda cfg, ev, etype, path, action, **kw: actions.append((action, kw.get("reason"))))

    def score(f):
        return 0.9
    score.boxes = {"f0.jpg": [10, 300, 60, 330]}

    image, s = daemon._select_recording_frame(
        cam, event={"start_time": 1}, etype="ring", frames=["f0.jpg"],
        score=score, blur_score=lambda f, box=None: 1.0, pick="largest")
    assert (image, s) == ("f0.jpg", 0.9)
    assert ("drop", "too_far") not in actions


def test_select_recording_frame_uses_scorer_height_without_probing(monkeypatch):
    # The scorer answer carries the frame height; ffprobe must not run when it does.
    cam = _cam(sd_snapshot=True, snapshot_source="sd",
               scorer={"url": "http://x/score", "threshold": 0.4},
               min_person_height=0.30)

    def boom(p):
        raise AssertionError("ffprobe must not be called")
    monkeypatch.setattr(daemon.snapshot, "image_size", boom)
    monkeypatch.setattr(daemon.monitor, "audit_event", lambda *a, **kw: None)

    def score(f):
        return 0.9
    score.boxes = {"f0.jpg": [10, 300, 60, 330]}
    score.heights = {"f0.jpg": 720}

    image, s = daemon._select_recording_frame(
        cam, event={"start_time": 1}, etype="person", frames=["f0.jpg"],
        score=score, blur_score=lambda f, box=None: 1.0, pick="largest")
    assert (image, s) == (None, None)


def test_select_recording_frame_audits_a_drop_only_when_no_frame_passes(monkeypatch):
    # A sequence whose best frame is sent is one send, not also a drop: soak and incident
    # reports would otherwise count the incident twice.
    cam = _cam(sd_snapshot=True, snapshot_source="sd",
               scorer={"url": "http://x/score", "threshold": 0.4})
    actions = []
    monkeypatch.setattr(daemon.monitor, "audit_event",
                        lambda cfg, ev, etype, path, action, **kw: actions.append(action))
    monkeypatch.setattr(daemon.monitor, "sample_drop", lambda *a, **kw: None)
    kw = dict(event={"start_time": 1}, etype="person", frames=["f0.jpg", "f1.jpg"],
              blur_score=lambda f: 1.0)
    mixed = {"f0.jpg": 0.01, "f1.jpg": 0.95}
    assert daemon._select_recording_frame(cam, score=lambda f: mixed[f], **kw)[0] == "f1.jpg"
    assert "drop" not in actions
    assert daemon._select_recording_frame(cam, score=lambda f: 0.01, **kw) == (None, None)
    assert actions == ["drop"]


def test_select_recording_frame_tallest_ranks_by_height_and_skips_cut_frames(monkeypatch):
    cam = _cam(sd_snapshot=True, snapshot_source="recording",
               scorer={"url": "http://x/score", "threshold": 0.4})
    monkeypatch.setattr(daemon.snapshot, "image_size", lambda p: (1000, 600))
    frames = ["f0.jpg", "f1.jpg", "f2.jpg"]
    boxes = {"f0.jpg": [100, 100, 140, 200],      # 100 px tall
             "f1.jpg": [100, 100, 220, 190],      # larger area, 90 px tall
             "f2.jpg": [100, 400, 140, 600]}      # tallest but touches the bottom edge

    def score(f):
        return 0.9
    score.boxes = boxes
    kw = dict(event={"start_time": 1}, etype="person", frames=frames, score=score,
              blur_score=lambda f, box=None: 1.0)
    assert daemon._select_recording_frame(cam, pick="largest", **kw)[0] == "f1.jpg"
    assert daemon._select_recording_frame(cam, pick="tallest", **kw)[0] == "f0.jpg"


def test_select_recording_frame_skips_a_frame_smeared_by_camera_motion(monkeypatch):
    cam = _cam(sd_snapshot=True, snapshot_source="recording",
               scorer={"url": "http://x/score", "threshold": 0.4})
    monkeypatch.setattr(daemon.snapshot, "image_size", lambda p: (1000, 600))
    frames = ["still0.jpg", "walker.jpg", "pan.jpg", "still1.jpg"]
    boxes = {"walker.jpg": [100, 100, 140, 200],     # 100 px tall
             "pan.jpg": [100, 100, 200, 400]}        # 300 px tall, but the view is smeared

    def score(f):
        return 0.9 if f in boxes else 0.1
    score.boxes = boxes
    detail = {"still0.jpg": 1000, "walker.jpg": 950, "pan.jpg": 300, "still1.jpg": 1010}.get
    kw = dict(event={"start_time": 1}, etype="person", frames=frames, score=score,
              blur_score=lambda f, box=None: 1.0, pick="tallest")
    assert daemon._select_recording_frame(cam, frame_detail=detail, **kw)[0] == "walker.jpg"
    # Unmeasurable detail (no Pillow/numpy) leaves the selection as it was.
    assert daemon._select_recording_frame(cam, frame_detail=lambda f: None,
                                          **kw)[0] == "pan.jpg"


def test_select_recording_frame_keeps_smeared_frames_when_nothing_else_passed(monkeypatch):
    cam = _cam(sd_snapshot=True, snapshot_source="recording",
               scorer={"url": "http://x/score", "threshold": 0.4})
    frames = ["still0.jpg", "pan0.jpg", "pan1.jpg", "still1.jpg"]

    def score(f):
        return 0.9 if f.startswith("pan") else 0.1
    detail = {"still0.jpg": 1000, "pan0.jpg": 300, "pan1.jpg": 320, "still1.jpg": 1010}.get
    image, _s = daemon._select_recording_frame(
        cam, event={"start_time": 1}, etype="person", frames=frames, score=score,
        blur_score=lambda f, box=None: {"pan0.jpg": 2.0, "pan1.jpg": 1.0}[f],
        frame_detail=detail)
    assert image == "pan1.jpg"


def test_select_recording_frame_prefers_a_frame_with_a_face_on_the_person(monkeypatch):
    cam = _cam(sd_snapshot=True, snapshot_source="recording", sd_prefer_face=True,
               scorer={"url": "http://x/score", "threshold": 0.4})
    monkeypatch.setattr(daemon.snapshot, "image_size", lambda p: (1000, 600))
    frames = ["back.jpg", "face.jpg", "stray.jpg"]
    boxes = {"back.jpg": [100, 100, 160, 400],      # tallest: seen from behind
             "face.jpg": [500, 150, 550, 330],
             "stray.jpg": [700, 150, 750, 350]}

    def score(f):
        return 0.9
    score.boxes = boxes
    score.faces = {"back.jpg": [],
                   "face.jpg": [[515, 155, 535, 175, 0.9]],
                   "stray.jpg": [[10, 10, 40, 40, 0.9]]}     # a face, but not on the person
    kw = dict(event={"start_time": 1}, etype="person", frames=frames, score=score,
              blur_score=lambda f, box=None: 1.0, pick="tallest", frame_detail=lambda f: None)
    assert daemon._select_recording_frame(cam, **kw)[0] == "face.jpg"
    off = _cam(sd_snapshot=True, snapshot_source="recording",
               scorer={"url": "http://x/score", "threshold": 0.4})
    assert daemon._select_recording_frame(off, **kw)[0] == "back.jpg"
    score.faces = dict.fromkeys(frames)                  # unknown: pick unchanged
    assert daemon._select_recording_frame(cam, **kw)[0] == "back.jpg"


def test_score_all_scores_concurrently_and_keeps_the_order():
    # A barrier only opens when two requests are in flight at once: scored one by one,
    # the first call would wait out its timeout and raise.
    barrier = threading.Barrier(2, timeout=5)
    def score(frame):
        barrier.wait()
        return {"/a.jpg": 0.1, "/b.jpg": 0.9}[frame]
    assert daemon._score_all(score, ["/a.jpg", "/b.jpg"]) == [0.1, 0.9]
    assert daemon._score_all(lambda f: 0.5, ["/only.jpg"]) == [0.5]
    assert daemon._score_all(lambda f: 0.5, []) == []


def test_select_recording_frame_leaves_a_failed_frame_out_between_candidates():
    # A failure between confirmed candidates never wins and no longer ends the sequence:
    # the failed frame is left out and the confirmed frames on both sides compete.
    cam = _cam(sd_snapshot=True, snapshot_source="recording",
               scorer={"url": "http://x/score", "threshold": 0.5})
    scores = {"/f0.jpg": 0.8, "/f1.jpg": None, "/f2.jpg": 0.95}
    blur = {"/f0.jpg": 3.0, "/f2.jpg": 1.0}         # lower is sharper: f2 wins
    image, s = daemon._select_recording_frame(
        cam, {"start_time": 1}, "motion", ["/f0.jpg", "/f1.jpg", "/f2.jpg"],
        lambda f: scores[f], blur_score=lambda f, **k: blur[f])
    assert (image, s) == ("/f2.jpg", 0.95)


def test_select_recording_frame_none_when_all_below():
    cam = _cam(sd_snapshot=True, snapshot_source="recording",
               scorer={"url": "http://x/score", "threshold": 0.4})
    image, s = daemon._select_recording_frame(
        cam, event={"start_time": 1}, etype="person", frames=["a.jpg"],
        score=lambda f: 0.05, blur_score=lambda f: 1.0)
    assert image is None and s is None


def _recording_selection(monkeypatch, scores, **kw):
    samples = []
    monkeypatch.setattr(daemon.sentlog, "archive_drop_sample_if_configured",
                        lambda path, meta, **k: samples.append((path, meta)))
    cam = _cam(sd_snapshot=True, snapshot_source="recording",
               scorer={"url": "http://x/score", "threshold": 0.4})
    result = daemon._select_recording_frame(
        cam, event={"start_time": 1}, etype="person", frames=list(scores),
        score=lambda f: scores[f], blur_score=lambda f: 1.0, **kw)
    return result, samples


def test_select_recording_frame_samples_only_the_best_of_a_dropped_sequence(monkeypatch):
    # Nine frames under the threshold are one decision: one audit line, one sample offer.
    result, samples = _recording_selection(
        monkeypatch, {"a.jpg": 0.05, "b.jpg": 0.21, "c.jpg": 0.12})
    assert result == (None, None)             # the drop itself is unchanged
    assert [(p, m["person"], m["verdict"], m["path"]) for p, m in samples] == [
        ("b.jpg", 0.21, "drop", "sd")]
    assert (samples[0][1]["incident"], samples[0][1]["event_start"]) == ("c-1", 1)


def test_select_recording_frame_does_not_sample_a_sequence_that_sends(monkeypatch):
    result, samples = _recording_selection(monkeypatch, {"a.jpg": 0.05, "b.jpg": 0.8})
    assert result == ("b.jpg", 0.8)
    assert samples == []


def test_select_recording_frame_leaves_the_hub_drop_to_its_own_archive(monkeypatch):
    # keep_below hands the best rejected frame back; the hub poll archives every such
    # drop in full, so sampling it here would archive it twice.
    result, samples = _recording_selection(
        monkeypatch, {"a.jpg": 0.05, "b.jpg": 0.21}, path="hubpoll", keep_below=True)
    assert result == ("b.jpg", 0.21)
    assert samples == []


def test_select_recording_frame_passes_through_when_scorer_down():
    cam = _cam(sd_snapshot=True, snapshot_source="recording",
               scorer={"url": "http://x/score", "threshold": 0.4})
    image, s = daemon._select_recording_frame(
        cam, event={"start_time": 1}, etype="person", frames=["a.jpg", "b.jpg"],
        score=lambda f: None, blur_score=lambda f: 1.0)
    assert image == "a.jpg" and s is None


def test_select_recording_frame_rescores_a_frame_that_failed_while_others_scored(monkeypatch):
    # Seen during a scorer restart: the first card frame failed twice (its retry still hit
    # the restarting service), the rest scored ~0.004 on the backup, and the clip went out
    # unscored. A frame that failed while others scored gets one more try after the batch.
    cam = _cam(sd_snapshot=True, snapshot_source="sd",
               scorer={"url": "http://x/score", "threshold": 0.4})
    monkeypatch.setattr(daemon.monitor, "sample_drop", lambda *a, **kw: None)
    calls = {"a.jpg": 0}

    def score(f):
        if f == "a.jpg":
            calls[f] += 1
            return None if calls[f] == 1 else 0.003
        return 0.004

    result = daemon._select_recording_frame(
        cam, event={"start_time": 1}, etype="motion", frames=["a.jpg", "b.jpg", "c.jpg"],
        score=score, blur_score=lambda f: 1.0)
    assert result == (None, None)                 # an empty clip, dropped like any other
    assert calls["a.jpg"] == 2


def test_select_recording_frame_drops_a_clip_whose_scored_frames_all_missed(monkeypatch):
    # The failed frame still fails on the second try, but the scorer answered for the
    # other frames: that is not an outage, so no unscored passthrough.
    cam = _cam(sd_snapshot=True, snapshot_source="sd",
               scorer={"url": "http://x/score", "threshold": 0.4})
    actions = []
    monkeypatch.setattr(daemon.monitor, "audit_event",
                        lambda cfg, ev, etype, path, action, **kw: actions.append(action))
    monkeypatch.setattr(daemon.monitor, "sample_drop", lambda *a, **kw: None)
    scores = {"a.jpg": None, "b.jpg": 0.004, "c.jpg": 0.01}
    result = daemon._select_recording_frame(
        cam, event={"start_time": 1}, etype="motion", frames=list(scores),
        score=lambda f: scores[f], blur_score=lambda f: 1.0)
    assert result == (None, None)
    assert actions == ["scorer_unavailable", "drop"]


def test_select_recording_frame_keeps_a_person_found_after_a_failed_frame():
    cam = _cam(sd_snapshot=True, snapshot_source="sd",
               scorer={"url": "http://x/score", "threshold": 0.4})
    scores = {"a.jpg": None, "b.jpg": 0.9}
    result = daemon._select_recording_frame(
        cam, event={"start_time": 1}, etype="person", frames=list(scores),
        score=lambda f: scores[f], blur_score=lambda f: 1.0)
    assert result == ("b.jpg", 0.9)


def test_prescorer_scores_a_failed_frame_again_on_the_next_ask():
    answers = iter([None, 0.7])
    pre = daemon._Prescorer(lambda f: next(answers), parallel=1)
    pre.submit("a.jpg")
    assert pre.score("a.jpg") is None             # the prescored answer, as before
    assert pre.score("a.jpg") == 0.7              # a retry is a new request, not the cache
    pre.close()


def test_apply_plan_leaves_daynight_untouched_by_default(monkeypatch):
    # With no night_vision configured, apply_plan must never touch the camera's day/night
    # mode (a camera happily on its own "auto" stays there).
    FakeCam, tracking = _nightvision_fakecam()
    monkeypatch.setattr(tracking._time, "sleep", lambda _: None)
    cam = FakeCam()
    plan = daemon.plan_camera(_cam(), night=True, rain_active=False)
    daemon.apply_plan(cam, plan)
    assert cam.daynight == "unset"


def test_apply_plan_disables_vehicle_detection(monkeypatch):
    # The cameras should follow people, not cars. The C560WS auto-track follows any
    # AI-detected target, so leaving vehicle detection on makes the camera swing after
    # passing traffic. apply_plan re-asserts vehicle detection OFF each tick (mirror of
    # the person-detection self-heal).
    from tapo_monitor import tracking
    monkeypatch.setattr(tracking._time, "sleep", lambda _: None)

    class FakeCam:
        def __init__(self):
            self.vehicle = None
        def executeFunction(self, *a, **k):
            pass
        def setMotionDetection(self, sensitivity=False, enabled=None, **kw):
            pass
        def setPersonDetection(self, enabled, sensitivity=False):
            pass
        def setVehicleDetection(self, enabled, sensitivity=False):
            self.vehicle = enabled
        def setAutoTrackTarget(self, enabled):
            pass
        def getAutoTrackTarget(self):
            return {"enabled": "off"}

    cam = FakeCam()
    plan = daemon.plan_camera(_cam(), night=False, rain_active=False)
    daemon.apply_plan(cam, plan)
    assert cam.vehicle is False


@pytest.mark.parametrize("firmware,reading,should_repair", [
    ("1.3.2 Build 260820 Rel.65461n", Exception('{"error_code": -40101}'), False),
    ("1.3.2 Build 260820 Rel.65461n", {"enabled": "on"}, True),
    ("1.3.2 Build 260820 Rel.65461n", TimeoutError(), True),
    ("1.3.2 Build 260820 Rel.65461n", Exception('{"error_code": -40401}'), True),
    ("1.3.3", Exception('{"error_code": -40101}'), True),
])
def test_apply_plan_skips_only_verified_absent_vehicle_off(
        monkeypatch, firmware, reading, should_repair):
    from tapo_monitor import tracking
    monkeypatch.setattr(tracking._time, "sleep", lambda _: None)

    class Client:
        basicInfo = {"device_info": {"basic_info": {
            "device_model": "C216", "hw_version": "1.0", "sw_version": firmware,
        }}}

        def __init__(self):
            self.vehicle_writes = []
            self.person_writes = []
            self.smart_writes = []

        def getVehicleDetection(self):
            if isinstance(reading, Exception):
                raise reading
            return reading

        def setVehicleDetection(self, enabled):
            self.vehicle_writes.append(enabled)

        def setPersonDetection(self, enabled):
            self.person_writes.append(enabled)

        def setMotionDetection(self, **kwargs):
            pass

        def executeFunction(self, name, payload):
            self.smart_writes.append((name, payload))
            # A positive requested tracking feature still reaches the camera and its
            # refusal remains a repair failure, even when vehicle detection is absent.
            raise Exception('{"error_code": -40101}')

        def setAutoTrackTarget(self, enabled):
            pass

        def getAutoTrackTarget(self):
            return {"enabled": "on"}

    cam = Client()
    plan = daemon.plan_camera(_cam(tracking={"smarttrack": ["vehicle"]}),
                              night=True, rain_active=False)
    failures = {}
    daemon.apply_plan(cam, plan, repair_failures=failures)
    assert cam.vehicle_writes == ([False] if should_repair else [])
    assert cam.person_writes == [True]
    assert cam.smart_writes[0][0] == "setSmartTrackConfig"
    assert cam.smart_writes[0][1]["smart_track"]["smart_track_info"]["vehicle_enabled"] == "on"
    assert failures == {"smarttrack": 1}


def test_apply_plan_enforces_ldc_tamper_and_whitelamp(monkeypatch):
    from tapo_monitor import tracking
    monkeypatch.setattr(tracking._time, "sleep", lambda _: None)

    class FakeCam:
        def __init__(self):
            self.ldc = None
            self.tamper = None
            self.whitelamp = None
        def executeFunction(self, *a, **k):
            pass
        def setMotionDetection(self, sensitivity=False, enabled=None, **kw):
            pass
        def setPersonDetection(self, enabled, sensitivity=False):
            pass
        def setVehicleDetection(self, enabled, sensitivity=False):
            pass
        def setLensDistortionCorrection(self, enabled):
            self.ldc = enabled
        def setTamperDetection(self, enabled, sensitivity="normal"):
            self.tamper = (enabled, sensitivity)
        def setWhitelampConfig(self, **kwargs):
            self.whitelamp = kwargs
        def setAutoTrackTarget(self, enabled):
            pass
        def getAutoTrackTarget(self):
            return {"enabled": "off"}

    cam = FakeCam()
    camera_cfg = _cam(ldc=True, tamper_detection=True, tamper_sensitivity="high",
                      whitelamp_force_time=30, whitelamp_intensity=90)
    plan = daemon.plan_camera(camera_cfg, night=False, rain_active=False)
    daemon.apply_plan(cam, plan)
    assert cam.ldc is True
    assert cam.tamper == (True, "high")
    assert cam.whitelamp == {"forceTime": 30, "intensityLevel": 90}


def test_repair_policy_is_inert_while_reliability_is_disabled():
    # The person/vehicle/SmartTrack re-assertions predate the reliability feature and
    # have always run every control pass. With `reliability.enabled: false` the whole
    # block is off, so its `auto_fix`/`allowed_repairs` knobs must be inert — otherwise
    # trimming the allow-list of a DISABLED feature silently switches off the repairs
    # that guard known regressions (person detection stuck off, track without the
    # people-only filter).
    policy = cfg.ReliabilityConfig(enabled=False, auto_fix=False, allowed_repairs=())
    assert daemon._repair_allowed(policy, "person_detection") is True
    assert daemon._repair_allowed(policy, "smarttrack") is True
    assert daemon._repair_allowed(None, "person_detection") is True


def test_repair_policy_bounds_repairs_only_when_reliability_is_enabled():
    # Once the operator turns reliability on, the policy means exactly what the docs
    # say: auto_fix is the master switch and only allow-listed repairs may write.
    trimmed = cfg.ReliabilityConfig(enabled=True, allowed_repairs=("smarttrack",))
    assert daemon._repair_allowed(trimmed, "smarttrack") is True
    assert daemon._repair_allowed(trimmed, "person_detection") is False
    no_fix = cfg.ReliabilityConfig(enabled=True, auto_fix=False)
    assert daemon._repair_allowed(no_fix, "person_detection") is False


def test_apply_plan_keeps_guard_repairs_when_reliability_is_off(monkeypatch):
    # Behavior-level guarantee of the same rule: a config that never opted into
    # reliability still gets person detection re-asserted ON and vehicle detection
    # OFF, whatever its (inactive) policy keys say.
    from tapo_monitor import tracking
    monkeypatch.setattr(tracking._time, "sleep", lambda _: None)

    class FakeCam:
        def __init__(self):
            self.person = None
            self.vehicle = None
        def executeFunction(self, *a, **k):
            pass
        def setMotionDetection(self, sensitivity=False, enabled=None, **kw):
            pass
        def setPersonDetection(self, enabled, sensitivity=False):
            self.person = enabled
        def setVehicleDetection(self, enabled, sensitivity=False):
            self.vehicle = enabled
        def setAutoTrackTarget(self, enabled):
            pass
        def getAutoTrackTarget(self):
            return {"enabled": "off"}

    cam = FakeCam()
    plan = daemon.plan_camera(_cam(), night=False, rain_active=False)
    policy = cfg.ReliabilityConfig(enabled=False, auto_fix=False, allowed_repairs=())
    daemon.apply_plan(cam, plan, policy)
    assert cam.person is True
    assert cam.vehicle is False


def test_apply_plan_logs_preset_recall_failure(monkeypatch, caplog):
    # A refused preset recall used to be swallowed by a bare except, so a camera stuck
    # off-target looked exactly like a healthy one. Live cost (2026-08-20): a camera sat
    # aimed at the ground for two days while the daemon re-sent the same recall every
    # tick, and no log line said the recall was going nowhere.
    FakeCam, tracking = _nightvision_fakecam()
    monkeypatch.setattr(tracking._time, "sleep", lambda _: None)

    class RefusingCam(FakeCam):
        def setPreset(self, preset):
            raise RuntimeError("MOTOR_LOCKED_ROTOR")

    cam = RefusingCam()
    plan = daemon.plan_camera(_cam(role="tracking", tracking={"day_preset": "4"}),
                              night=False, rain_active=False)
    assert plan.preset == "4"
    with caplog.at_level("WARNING", logger="tapo_monitor.daemon"):
        daemon.apply_plan(cam, plan)
    assert "4" in caplog.text
    assert "MOTOR_LOCKED_ROTOR" in caplog.text


def test_apply_plan_skips_preset_recall_in_privacy_mode(monkeypatch):
    # Privacy mode parks the lens and refuses every motor call, so the
    # recall cannot land: two cameras produced 1140 refusals in ten hours on 2026-08-29.
    # The twin already reads the switch, so the control pass must spend no call at all on
    # a camera that physically cannot move.
    FakeCam, tracking = _nightvision_fakecam()
    monkeypatch.setattr(tracking._time, "sleep", lambda _: None)
    recalled = []

    class CountingCam(FakeCam):
        def setPreset(self, preset):
            recalled.append(preset)

    plan = daemon.plan_camera(_cam(role="tracking", tracking={"day_preset": "4"}),
                              night=False, rain_active=False)
    assert plan.preset == "4"

    daemon.apply_plan(CountingCam(), plan, privacy_on=True)

    assert recalled == []


def test_apply_plan_recalls_preset_when_privacy_is_off(monkeypatch):
    # The skip must be narrow: an unknown or disabled privacy switch keeps the recall,
    # because a camera left off-target is the failure this call exists to repair.
    FakeCam, tracking = _nightvision_fakecam()
    monkeypatch.setattr(tracking._time, "sleep", lambda _: None)
    recalled = []

    class CountingCam(FakeCam):
        def setPreset(self, preset):
            recalled.append(preset)

    plan = daemon.plan_camera(_cam(role="tracking", tracking={"day_preset": "4"}),
                              night=False, rain_active=False)

    daemon.apply_plan(CountingCam(), plan, privacy_on=False)

    assert recalled == ["4"]


def test_recall_failure_repeat_logs_once_then_counts():
    # 1104 identical warnings in ten hours, once a control pass, on two cameras somebody
    # had switched to privacy mode. Silencing the warning is the wrong repair — it exists
    # because a silently refused recall once left a camera aimed at the ground for two
    # days — so the repeats are counted instead of printed.
    state = {}
    key = ("yard", "4")

    assert daemon.recall_failure_repeat(state, key, "MOTOR_BUSY", now=0.0) == (True, 0)
    assert daemon.recall_failure_repeat(state, key, "MOTOR_BUSY", now=60.0) == (False, 1)
    assert daemon.recall_failure_repeat(state, key, "MOTOR_BUSY", now=120.0) == (False, 2)


def test_recall_failure_repeat_speaks_up_again_when_the_reason_changes():
    # A different refusal is a different fact and must not hide behind the running count.
    state = {}
    key = ("yard", "4")
    daemon.recall_failure_repeat(state, key, "MOTOR_BUSY", now=0.0)
    daemon.recall_failure_repeat(state, key, "MOTOR_BUSY", now=60.0)

    assert daemon.recall_failure_repeat(
        state, key, "ERR_CODE_NULL_TRANSPORT", now=120.0) == (True, 0)


def test_recall_failure_repeat_reports_the_count_after_the_interval():
    # A refusal that never ends still has to resurface, carrying what it swallowed.
    state = {}
    key = ("yard", "4")
    daemon.recall_failure_repeat(state, key, "MOTOR_BUSY", now=0.0)
    for tick in range(1, 5):
        daemon.recall_failure_repeat(state, key, "MOTOR_BUSY", now=60.0 * tick)

    assert daemon.recall_failure_repeat(
        state, key, "MOTOR_BUSY", now=daemon.RECALL_REPEAT_SECONDS) == (True, 4)


def test_apply_plan_names_the_camera_and_stops_repeating_a_refusal(monkeypatch, caplog):
    # Two cameras share a host, so a warning that does not name one is a guess.
    FakeCam, tracking = _nightvision_fakecam()
    monkeypatch.setattr(tracking._time, "sleep", lambda _: None)

    class RefusingCam(FakeCam):
        def setPreset(self, preset):
            raise RuntimeError("MOTOR_BUSY")

    cam = RefusingCam()
    plan = daemon.plan_camera(_cam(role="tracking", tracking={"day_preset": "4"}),
                              night=False, rain_active=False)
    with caplog.at_level("WARNING", logger="tapo_monitor.daemon"):
        for _ in range(5):
            daemon.apply_plan(cam, plan, camera="yard")

    warnings = [r for r in caplog.records if r.levelname == "WARNING"
                and "recall preset" in r.getMessage()]
    assert len(warnings) == 1
    assert "on yard" in warnings[0].getMessage()


def test_apply_plan_says_when_a_refused_recall_starts_working_again(monkeypatch, caplog):
    FakeCam, tracking = _nightvision_fakecam()
    monkeypatch.setattr(tracking._time, "sleep", lambda _: None)

    class FlakyCam(FakeCam):
        refuse = True

        def setPreset(self, preset):
            if FlakyCam.refuse:
                raise RuntimeError("MOTOR_BUSY")

    cam = FlakyCam()
    plan = daemon.plan_camera(_cam(role="tracking", tracking={"day_preset": "4"}),
                              night=False, rain_active=False)
    daemon.apply_plan(cam, plan, camera="yard")
    daemon.apply_plan(cam, plan, camera="yard")
    FlakyCam.refuse = False
    with caplog.at_level("INFO", logger="tapo_monitor.daemon"):
        daemon.apply_plan(cam, plan, camera="yard")

    assert "recalled again on yard after 2 refusal(s)" in caplog.text


def test_apply_plan_retries_a_preset_recall_once(monkeypatch, caplog):
    # ERR_CODE_NULL_TRANSPORT means pytapo's session went stale, not that the motor
    # refused: the next request re-authenticates, so the second attempt gets through.
    # Seen live 2026-08-27 05:59 — one dropped recall left a camera off-target for a
    # whole control pass, which pan_limit and the night preset now depend on.
    FakeCam, tracking = _nightvision_fakecam()
    monkeypatch.setattr(tracking._time, "sleep", lambda _: None)

    class FlakyCam(FakeCam):
        def __init__(self):
            super().__init__()
            self.preset_calls = []

        def setPreset(self, preset):
            self.preset_calls.append(preset)
            if len(self.preset_calls) == 1:
                raise RuntimeError("Error: ERR_CODE_NULL_TRANSPORT")

    cam = FlakyCam()
    plan = daemon.plan_camera(_cam(role="tracking", tracking={"day_preset": "4"}),
                              night=False, rain_active=False)
    with caplog.at_level("WARNING", logger="tapo_monitor.daemon"):
        daemon.apply_plan(cam, plan)
    assert cam.preset_calls == ["4", "4"]
    # The retry succeeded, so nothing here is worth a warning.
    assert "failed to recall preset" not in caplog.text


def test_apply_plan_still_reports_a_preset_recall_that_never_lands(monkeypatch, caplog):
    # The retry must not turn a genuinely stuck camera back into a silent one: when both
    # attempts are refused, the warning has to survive.
    FakeCam, tracking = _nightvision_fakecam()
    monkeypatch.setattr(tracking._time, "sleep", lambda _: None)

    class RefusingCam(FakeCam):
        def __init__(self):
            super().__init__()
            self.preset_calls = []

        def setPreset(self, preset):
            self.preset_calls.append(preset)
            raise RuntimeError("MOTOR_LOCKED_ROTOR")

    cam = RefusingCam()
    plan = daemon.plan_camera(_cam(role="tracking", tracking={"day_preset": "4"}),
                              night=False, rain_active=False)
    with caplog.at_level("WARNING", logger="tapo_monitor.daemon"):
        daemon.apply_plan(cam, plan)
    assert cam.preset_calls == ["4", "4"]
    assert "MOTOR_LOCKED_ROTOR" in caplog.text


def test_run_once_passes_the_repair_sink_through_to_apply_plan(monkeypatch):
    # Per-call counting is only useful if it survives the call: the digest reads a day's
    # worth off the state, so the control pass has to carry a sink down to apply_plan.
    seen = {}

    def fake_apply_plan(cam, plan, reliability_config=None, *, repair_failures=None,
                        camera=None, privacy_on=False, hold=False,
                        motion_refusals=None):
        seen["got"] = repair_failures
        if repair_failures is not None:
            repair_failures["smarttrack"] = repair_failures.get("smarttrack", 0) + 1
        return True

    patch_daemon(monkeypatch, "apply_plan", fake_apply_plan)
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    sink = {}
    daemon.run_once(app, now=1000, connect=lambda cfg_: (object(), None),
                    is_night=lambda: False, repair_failures=sink)

    assert seen["got"] is sink
    assert sink == {"smarttrack": 1}


def test_run_once_logs_when_auto_track_is_not_confirmed(monkeypatch, caplog):
    # apply_plan asserts auto-track LAST and verifies it, then returns whether it stuck —
    # but run_once dropped that answer on the floor. A camera refusing auto-track every
    # tick produced no log line at all, which is the same silent failure the preset recall
    # had before 0d988f4: the camera answers every other control call happily while the
    # one setting that matters at night never takes.
    patch_daemon(monkeypatch, "apply_plan", lambda *a, **k: False)
    app = cfg.load_config_from_dict({"cameras": [
        {"name": "front", "host": "203.0.113.10", "role": "tracking"}]})

    with caplog.at_level("WARNING", logger="tapo_monitor.daemon"):
        daemon.run_once(app, now=1000, connect=lambda cfg_: (object(), None),
                        is_night=lambda: True, is_raining=lambda *a, **k: False)

    assert "front" in caplog.text
    assert "auto-track" in caplog.text
    assert "on" in caplog.text            # says which state was asked for


def test_run_once_stays_quiet_when_auto_track_is_confirmed(monkeypatch, caplog):
    # The warning is only worth anything if the healthy path is silent.
    patch_daemon(monkeypatch, "apply_plan", lambda *a, **k: True)
    app = cfg.load_config_from_dict({"cameras": [
        {"name": "front", "host": "203.0.113.10", "role": "tracking"}]})

    with caplog.at_level("WARNING", logger="tapo_monitor.daemon"):
        daemon.run_once(app, now=1000, connect=lambda cfg_: (object(), None),
                        is_night=lambda: True, is_raining=lambda *a, **k: False)

    assert caplog.text == ""


def test_loop_step_gives_the_control_pass_the_state_repair_counter(monkeypatch):
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    state = daemon.MonitorState()
    seen = {}

    def fake_run_control(app_, *, now, connect, repair_failures=None, privacy=None, hold=None,
                         motion_refusals=None, privacy_seen=None):
        seen["got"] = repair_failures
        return {}

    daemon.loop_step(app, {}, state, now=1000,
                     secrets={"telegram_token": "", "telegram_chat": "", "groq_key": ""},
                     last_control=0, control_interval=60, run_control=fake_run_control,
                     watchdog=lambda *a, **k: None, monitor=lambda *a, **k: None,
                     drain=lambda *a, **k: None, sample=lambda *a, **k: None)

    assert seen["got"] is state.repair_failures


def test_loop_step_tells_the_control_pass_which_cameras_are_parked():
    # The privacy state lives in the twin, which the tick refreshes; without this hand-off
    # the control pass has no way to know and keeps sending motor calls into a parked lens.
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    state = daemon.MonitorState()
    state.twin_fleet = {"a": {"actual": {"privacy.enabled": True}}}
    seen = {}

    def fake_run_control(app_, *, now, connect, repair_failures=None, privacy=None, hold=None,
                         motion_refusals=None, privacy_seen=None):
        seen["privacy"] = privacy
        return {}

    daemon.loop_step(app, {}, state, now=1000,
                     secrets={"telegram_token": "", "telegram_chat": "", "groq_key": ""},
                     last_control=0, control_interval=60, run_control=fake_run_control,
                     watchdog=lambda *a, **k: None, monitor=lambda *a, **k: None,
                     drain=lambda *a, **k: None, sample=lambda *a, **k: None,
                     inspect=lambda *a, **k: None)

    assert seen["privacy"] == {"a"}


def test_review_digest_pass_hands_the_digest_a_fleet_snapshot(monkeypatch):
    # The renderer is useless unless the daemon actually feeds it: without this the digest
    # keeps its old shape forever and the heartbeat never ships.
    seen = {}
    monkeypatch.setattr(daemon.reviewdigest, "run_if_due",
                        lambda **kw: seen.update(kw) or True)
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    state = daemon.MonitorState()
    state.network_reachable = {"a": True}

    daemon._review_digest_pass(app=app, state=state, now=1000,
                               secrets={"telegram_token": "t", "telegram_chat": "c"})

    assert seen["health"]["cameras"] == {
        "a": {"reachable": True, "events": None, "control_health": None}}


def test_fleet_health_snapshot_reads_what_the_daemon_already_knows():
    app = cfg.load_config_from_dict({"cameras": [
        {"name": "a", "host": "203.0.113.10",
         "scorer": {"url": "http://127.0.0.1:1/score", "threshold": 0.5}},
        {"name": "b", "host": "203.0.113.11",
         "scorer": {"url": "http://127.0.0.1:1/score", "threshold": 0.5}},
    ]})
    state = daemon.MonitorState()
    state.network_reachable = {"a": True, "b": False}
    state.events_reachable = {"a": True, "b": False}
    state.recorder_health = {"a": {"status": "ok", "latest_age_s": 47.25}}
    state.repair_failures = {"smarttrack": 3}

    def fetch_metrics(url):
        assert url == "http://127.0.0.1:1/metrics"   # derived from the score endpoint
        return {"requests": 4180, "failed": 0, "request_seconds_p95": 0.73}

    snap = daemon.fleet_health_snapshot(app, state, now=1000,
                                        fetch_metrics=fetch_metrics)

    assert snap["cameras"] == {"a": {"reachable": True, "events": True, "control_health": None},
                               "b": {"reachable": False, "events": False, "control_health": None}}
    assert snap["tick"] == {"ok": True, "stalled_for": None}
    assert snap["scorer"] == {"ok": True, "requests": 4180, "failed": 0, "p95": 0.73}
    assert snap["recorder"] == {"status": "ok", "age_s": 47.25}
    assert snap["repairs"] == {"smarttrack": 3}


def test_fleet_health_snapshot_carries_motion_refusals_and_restart_carry_over():
    # Phase 8.1 is read from the digest: how often the arbiter held a move back, and
    # what the last restart carried over instead of dropping.
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    state = daemon.MonitorState()
    state.motion_refusals = {"a": {"pan_limit:hold": 3}}
    state.runtime_restored = {"pending_hub": 1, "pending_sd": 0, "cooldowns": 2}
    snap = daemon.fleet_health_snapshot(app, state, now=1000)
    assert snap["motion_refusals"] == {"a": {"pan_limit:hold": 3}}
    assert snap["runtime_restored"] == {"pending_hub": 1, "pending_sd": 0, "cooldowns": 2}
    state.motion_refusals["a"]["pan_limit:hold"] = 9      # the snapshot is a copy
    assert snap["motion_refusals"]["a"]["pan_limit:hold"] == 3


def test_fleet_health_snapshot_reports_camera_clock_offset_and_skew():
    app = cfg.load_config_from_dict({"cameras": [
        {"name": "a", "host": "203.0.113.10"},
        {"name": "b", "host": "203.0.113.11"},
    ]})
    state = daemon.MonitorState()
    state.network_reachable = {"a": True, "b": True}
    state.events_reachable = {"a": True, "b": True}
    # a has 1.2s offset (within 5s), b has 8.5s offset (exceeds 5s skew)
    state.scene_coordinator.record_clock_reading("a", 1000.0, 1001.2)
    state.scene_coordinator.record_clock_reading("b", 1000.0, 1008.5)

    snap = daemon.fleet_health_snapshot(app, state, now=1000, fetch_metrics=lambda u: None)
    assert round(snap["cameras"]["a"]["clock_offset"], 1) == 1.2
    assert snap["cameras"]["a"]["clock_skew"] is False
    assert round(snap["cameras"]["b"]["clock_offset"], 1) == 8.5
    assert snap["cameras"]["b"]["clock_skew"] is True


def test_fleet_health_snapshot_reports_a_stalled_tick():
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    state = daemon.MonitorState()
    state.tick_fail_since = 400.0

    snap = daemon.fleet_health_snapshot(app, state, now=1000, fetch_metrics=lambda u: None)

    assert snap["tick"] == {"ok": False, "stalled_for": 600.0}


def test_fleet_health_snapshot_marks_an_unreachable_scorer_without_raising():
    app = cfg.load_config_from_dict({"cameras": [
        {"name": "a", "host": "203.0.113.10",
         "scorer": {"url": "http://127.0.0.1:1/score", "threshold": 0.5}}]})
    state = daemon.MonitorState()

    def boom(url):
        raise OSError("Connection refused")

    snap = daemon.fleet_health_snapshot(app, state, now=1000, fetch_metrics=boom)

    assert snap["scorer"]["ok"] is False
    assert "OSError" in snap["scorer"]["error"]
    # a host with no scorer configured must not get a scorer verdict at all
    plain = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    assert daemon.fleet_health_snapshot(plain, state, now=1000,
                                        fetch_metrics=boom)["scorer"] is None


def test_fleet_health_snapshot_carries_the_package_fingerprint():
    # Deploys are rsync copies, so "which code is this host running" has no answer on the
    # host except the fingerprint — and silent drift has twice been found only by manual
    # inventory. The snapshot carries it so the digest can say it once a day.
    from tapo_monitor import cli

    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    state = daemon.MonitorState()

    snap = daemon.fleet_health_snapshot(app, state, now=1000,
                                        fetch_metrics=lambda u: None, env={})
    assert snap["package"] == {"running": cli.package_fingerprint(), "expected": None}

    snap = daemon.fleet_health_snapshot(
        app, state, now=1000, fetch_metrics=lambda u: None,
        env={"TAPO_EXPECTED_FINGERPRINT": " abc123def456 "})
    assert snap["package"]["expected"] == "abc123def456"


def test_fleet_health_snapshot_omits_a_fingerprint_it_could_not_compute(monkeypatch):
    def boom():
        raise OSError("unreadable package dir")

    monkeypatch.setattr(daemon.cli, "package_fingerprint", boom)
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})

    snap = daemon.fleet_health_snapshot(app, daemon.MonitorState(), now=1000,
                                        fetch_metrics=lambda u: None, env={})

    assert snap["package"] is None


def test_apply_plan_reports_a_refused_self_heal(monkeypatch, caplog):
    # The three bounded repairs were re-asserted every control pass inside bare excepts,
    # so a camera that refuses them looked exactly like one that accepted them -- the same
    # blindness the preset recall had until it was made to speak. A camera with person
    # detection stuck off then demotes every person to bare motion, silently.
    FakeCam, tracking = _nightvision_fakecam()
    monkeypatch.setattr(tracking._time, "sleep", lambda _: None)

    class RefusingCam(FakeCam):
        def setPersonDetection(self, enabled, sensitivity=False):
            raise RuntimeError("DEVICE_BUSY")

    cam = RefusingCam()
    plan = daemon.plan_camera(_cam(), night=False, rain_active=False)
    failures = {}
    with caplog.at_level("WARNING", logger="tapo_monitor.daemon"):
        daemon.apply_plan(cam, plan, repair_failures=failures)

    assert "person_detection" in caplog.text
    # Class and category only: a camera's refusal text may echo a session URL or address.
    assert "class=RuntimeError" in caplog.text
    assert "DEVICE_BUSY" not in caplog.text
    assert failures == {"person_detection": 1}


def test_apply_plan_records_no_failure_when_self_heal_is_accepted(monkeypatch):
    FakeCam, tracking = _nightvision_fakecam()
    monkeypatch.setattr(tracking._time, "sleep", lambda _: None)

    failures = {}
    daemon.apply_plan(FakeCam(), daemon.plan_camera(_cam(), night=False, rain_active=False),
                      repair_failures=failures)

    assert failures == {}


def test_apply_plan_smarttrack_is_last_config_before_autotrack(monkeypatch):
    # Live evidence (2026-06-23): one of setMotionDetection/setPersonDetection/
    # setVehicleDetection/setPreset resets the camera's smart_track_info to ALL-OFF.
    # When apply_smarttrack ran FIRST (old order), the people-only filter set at night
    # was wiped by those later calls, leaving auto-track with no SmartTrack category, so
    # the camera followed any motion — including passing cars. apply_smarttrack must be
    # the LAST configuration call, immediately before ensure_autotrack (which must stay
    # truly last because setSmartTrackConfig clears the auto-track master switch).
    from tapo_monitor import tracking
    monkeypatch.setattr(tracking._time, "sleep", lambda _: None)

    class FakeCam:
        def __init__(self):
            self.order = []
        def executeFunction(self, name, *a, **k):
            if name == "setSmartTrackConfig":
                self.order.append("smarttrack")
        def setMotionDetection(self, sensitivity=False, enabled=None, **kw):
            self.order.append("motion")
        def setPersonDetection(self, enabled, sensitivity=False):
            self.order.append("person")
        def setVehicleDetection(self, enabled, sensitivity=False):
            self.order.append("vehicle")
        def setPreset(self, preset):
            self.order.append("preset")
        def setAutoTrackTarget(self, enabled):
            self.order.append("autotrack")
        def getAutoTrackTarget(self):
            return {"enabled": "on"}

    cam = FakeCam()
    # NIGHT plan so apply_smarttrack runs (only fires when plan.autotrack_on).
    plan = daemon.plan_camera(_cam(), night=True, rain_active=False)
    daemon.apply_plan(cam, plan)

    o = cam.order
    assert "smarttrack" in o and "autotrack" in o
    assert o.index("smarttrack") > o.index("vehicle")
    assert o.index("smarttrack") > o.index("person")
    assert o.index("smarttrack") > o.index("motion")
    assert o.index("autotrack") == len(o) - 1   # auto-track is truly last
    assert o.index("autotrack") > o.index("smarttrack")


def test_apply_plan_survives_camera_without_person_detection(monkeypatch):
    # Older firmware / pytapo without setPersonDetection must not break the tick.
    from tapo_monitor import tracking
    monkeypatch.setattr(tracking._time, "sleep", lambda _: None)

    class FakeCam:
        def executeFunction(self, *a, **k):
            pass
        def setMotionDetection(self, sensitivity=False, enabled=None, **kw):
            pass
        def setAutoTrackTarget(self, enabled):
            pass
        def getAutoTrackTarget(self):
            return {"enabled": "off"}

    plan = daemon.plan_camera(_cam(), night=False, rain_active=False)
    daemon.apply_plan(FakeCam(), plan)  # must not raise
