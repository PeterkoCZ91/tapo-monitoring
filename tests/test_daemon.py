import json
import logging
import os
import sys
import threading
import time
from unittest.mock import sentinel

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tapo_monitor import config as cfg
from tapo_monitor import daemon, enrich, notify, runtime_state, snapshot
from tests.conftest import FakeResponse as _Resp


@pytest.fixture(autouse=True)
def _fresh_recall_state(monkeypatch):
    """Give every test its own preset-recall throttle state.

    The throttle is a module-level dict, so without this a test that logs a refusal
    silences the next test that logs the same one — order-dependently, which is the
    worst way to find out.
    """
    monkeypatch.setattr(daemon, "_recall_state", {})


def _cam(**overrides):
    base = {"name": "c", "host": "203.0.113.10"}
    base.update(overrides)
    app = cfg.load_config_from_dict({"cameras": [base]})
    return app.cameras[0]


# ── plan_camera (pure) ───────────────────────────────────────────────────────

def test_camera_answers_tcp_reachability_uses_tcp_not_ping(monkeypatch):
    # Opt-in reachability: tcp lets an unprivileged container skip ICMP. The
    # default path must still call ping.
    cfg = _cam(reachability="tcp")
    calls = {"ping": 0, "tcp": 0}

    def fake_ping(host):
        calls["ping"] += 1
        return False

    def fake_tcp(host, timeout=1):
        assert timeout == 1
        calls["tcp"] += 1
        return True

    monkeypatch.setattr(daemon.camera, "ping_reachable", fake_ping)
    monkeypatch.setattr(daemon.camera, "tcp_reachable", fake_tcp)
    assert daemon._camera_answers(cfg, None, 0) is True
    assert calls == {"ping": 0, "tcp": 1}

    default = _cam()
    assert daemon._camera_answers(default, None, 0) is False
    assert calls == {"ping": 1, "tcp": 1}


def test_plan_tracking_night_dry():
    plan = daemon.plan_camera(_cam(), night=True, rain_active=False)
    assert plan.autotrack_on is True
    assert plan.rain_parked is False
    assert plan.motion_sensitivity == 60
    assert plan.preset is None  # no night_preset by default

def test_plan_tracking_day_parks_at_day_preset():
    plan = daemon.plan_camera(_cam(tracking={"day_preset": "2"}), night=False, rain_active=False)
    assert plan.autotrack_on is False
    assert plan.preset == "2"

def test_plan_rain_lower_sensitivity_keeps_tracking():
    cam = _cam(weather={"strategy": "lower_sensitivity", "motion_normal": 60, "motion_rain": 20})
    plan = daemon.plan_camera(cam, night=True, rain_active=True)
    assert plan.autotrack_on is True
    assert plan.motion_sensitivity == 20

def test_plan_rain_disable_tracking_parks():
    cam = _cam(weather={"strategy": "disable_tracking"}, tracking={"day_preset": "2"})
    plan = daemon.plan_camera(cam, night=True, rain_active=True)
    assert plan.autotrack_on is False
    assert plan.rain_parked is True
    assert plan.preset == "2"


def test_plan_without_day_preset_parks_without_recalling():
    cam = _cam(weather={"strategy": "disable_tracking"})
    plan = daemon.plan_camera(cam, night=True, rain_active=True)
    assert plan.autotrack_on is False
    assert plan.preset is None
    assert daemon.plan_camera(cam, night=False, rain_active=False).preset is None

def test_plan_static_never_tracks():
    plan = daemon.plan_camera(_cam(role="static"), night=True, rain_active=False)
    assert plan.autotrack_on is False


def test_plan_static_parks_at_day_preset():
    # A static camera is the one that most needs the recall: nothing else ever moves it
    # back. One sat aimed at asphalt for two days (2026-08-18..20) after being nudged,
    # and re-sending its parked preset every control tick is the only automatic way home.
    cam = _cam(role="static", tracking={"day_preset": "4"})
    plan = daemon.plan_camera(cam, night=False, rain_active=False)
    assert plan.preset == "4"


def test_plan_static_holds_the_same_preset_at_night():
    # A static camera never tracks, so there is no night position to hand over to —
    # night_preset stays unused and the parked view is held around the clock.
    cam = _cam(role="static", tracking={"day_preset": "4", "night_preset": "9"})
    plan = daemon.plan_camera(cam, night=True, rain_active=False)
    assert plan.preset == "4"


def test_plan_night_vision_untouched_by_default():
    assert daemon.plan_camera(_cam(), night=True, rain_active=False).night_vision is None
    assert daemon.plan_camera(_cam(), night=False, rain_active=False).night_vision is None

def test_plan_night_vision_ir_follows_schedule():
    cam = _cam(night_vision="ir")
    assert daemon.plan_camera(cam, night=True, rain_active=False).night_vision == "on"
    assert daemon.plan_camera(cam, night=False, rain_active=False).night_vision == "off"

def test_plan_night_vision_auto_reasserts():
    cam = _cam(night_vision="auto")
    assert daemon.plan_camera(cam, night=True, rain_active=False).night_vision == "auto"
    assert daemon.plan_camera(cam, night=False, rain_active=False).night_vision == "auto"


def test_effective_night_honours_per_camera_schedule():
    assert daemon.effective_night(_cam(schedule="always_day"), True) is False
    assert daemon.effective_night(_cam(schedule="always_night"), False) is True
    assert daemon.effective_night(_cam(schedule="astral"), True) is True


# ── day/night scorer threshold (pure) ────────────────────────────────────────

def _app(*cameras):
    return cfg.load_config_from_dict({"cameras": [
        {"host": f"203.0.113.{10 + i}", **camera} for i, camera in enumerate(cameras)]})


def test_scorer_threshold_is_the_night_value_only_during_the_cameras_night():
    scorer = {"url": "http://x/score", "threshold": 0.5, "night_threshold": 0.3}
    astral = _app({"name": "a", "scorer": scorer}).cameras[0]
    assert daemon.scorer_threshold(astral, True) == 0.3
    assert daemon.scorer_threshold(astral, False) == 0.5
    always_night = _app({"name": "a", "schedule": "always_night", "scorer": scorer}).cameras[0]
    assert daemon.scorer_threshold(always_night, False) == 0.3
    always_day = _app({"name": "a", "schedule": "always_day", "scorer": scorer}).cameras[0]
    assert daemon.scorer_threshold(always_day, True) == 0.5
    unset = _app({"name": "a", "scorer": {"threshold": 0.5}}).cameras[0]
    assert daemon.scorer_threshold(unset, True) == 0.5


def test_thresholds_for_tick_returns_the_same_app_when_nothing_changes():
    app = _app({"name": "a", "scorer": {"threshold": 0.5}},
               {"name": "b", "scorer": {"threshold": 0.5, "night_threshold": 0.3}})
    assert daemon.thresholds_for_tick(app, False) is app          # day: nobody changes
    app_without = _app({"name": "a", "scorer": {"threshold": 0.5}})
    assert daemon.thresholds_for_tick(app_without, True) is app_without
    # A night value equal to the day value changes nothing either.
    same = _app({"name": "a", "scorer": {"threshold": 0.5, "night_threshold": 0.5}})
    assert daemon.thresholds_for_tick(same, True) is same


def test_thresholds_for_tick_copies_only_the_cameras_whose_night_is_on():
    app = _app({"name": "a", "scorer": {"threshold": 0.5}},
               {"name": "b", "scorer": {"threshold": 0.5, "night_threshold": 0.3}},
               {"name": "c", "schedule": "always_night",
                "scorer": {"threshold": 0.6, "night_threshold": 0.4}})
    night = daemon.thresholds_for_tick(app, True)
    assert [c.scorer.threshold for c in night.cameras] == [0.5, 0.3, 0.4]
    assert night.cameras[0] is app.cameras[0]                     # untouched: shared
    assert night.cameras[1].sampler is app.cameras[1].sampler     # only scorer is copied
    assert night.alerts is app.alerts
    # The loaded config itself is never modified.
    assert [c.scorer.threshold for c in app.cameras] == [0.5, 0.5, 0.6]
    day = daemon.thresholds_for_tick(app, False)
    assert [c.scorer.threshold for c in day.cameras] == [0.5, 0.5, 0.4]   # always_night


def test_loop_step_hands_the_night_thresholds_to_every_scoring_pass_only():
    app = _app({"name": "a", "scorer": {"threshold": 0.5, "night_threshold": 0.3}})
    seen = {}

    def record(name):
        def run(app_, *a, **k):
            seen[name] = app_.cameras[0].scorer.threshold
        return run

    daemon.loop_step(app, {}, daemon.MonitorState(), now=1000, secrets={},
                     last_control=None, control_interval=60,
                     run_control=record("control"), watchdog=record("watchdog"),
                     inspect=record("inspect"), monitor=record("monitor"),
                     hubpoll=record("hubpoll"), sample=record("sample"),
                     drain=record("drain"), guard=record("guard"),
                     digest=lambda **k: None, connect_factory=lambda *a: None,
                     is_night=lambda: True)
    assert seen == {"control": 0.5, "watchdog": 0.5, "inspect": 0.5, "monitor": 0.3,
                    "hubpoll": 0.3, "sample": 0.3, "drain": 0.3, "guard": 0.5}


# ── run_once (injected deps) ─────────────────────────────────────────────────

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


def _nightvision_fakecam():
    from tapo_monitor import tracking

    class FakeCam:
        def __init__(self):
            self.daynight = "unset"
        def executeFunction(self, *a, **k):
            pass
        def setMotionDetection(self, sensitivity=False, enabled=None, **kw):
            pass
        def setPersonDetection(self, enabled, sensitivity=False):
            pass
        def setVehicleDetection(self, enabled, sensitivity=False):
            pass
        def setDayNightMode(self, mode):
            self.daynight = mode
        def setAutoTrackTarget(self, enabled):
            pass
        def getAutoTrackTarget(self):
            return {"enabled": "off"}

    return FakeCam, tracking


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
    score.faces = {f: None for f in frames}                  # unknown: pick unchanged
    assert daemon._select_recording_frame(cam, **kw)[0] == "back.jpg"


def test_score_all_scores_concurrently_and_keeps_the_order():
    # A barrier only opens when two requests are in flight at once: scored one by one,
    # the first call would wait out its timeout and raise.
    import threading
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

    monkeypatch.setattr(daemon, "apply_plan", fake_apply_plan)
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
    monkeypatch.setattr(daemon, "apply_plan", lambda *a, **k: False)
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
    monkeypatch.setattr(daemon, "apply_plan", lambda *a, **k: True)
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


def test_self_heal_switches_disabled_motion_detection_back_on():
    class FakeCam:
        def __init__(self):
            self.calls = []

        def getMotionDetection(self):
            return {"digital_sensitivity": "60", "enabled": "off"}

        def setMotionDetection(self, sensitivity=False, enabled=None, **kw):
            self.calls.append((sensitivity, enabled))

    cam = FakeCam()
    plan = daemon.CameraPlan(False, False, 60, (), None)
    daemon.apply_plan(cam, plan)
    assert cam.calls == [(60, True)]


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


# ── backoff_seconds ──────────────────────────────────────────────────────────

def test_backoff_doubles_from_base():
    assert daemon.backoff_seconds(1) == 60
    assert daemon.backoff_seconds(2) == 120
    assert daemon.backoff_seconds(3) == 240

def test_backoff_caps_at_30_min():
    assert daemon.backoff_seconds(10) == 1800
    assert daemon.backoff_seconds(100) == 1800

def test_backoff_zero_before_first_failure():
    assert daemon.backoff_seconds(0) == 0


# ── ping preflight / API backoff separation ──────────────────────────────────

def test_connect_camera_ping_failure_skips_login(monkeypatch):
    from tapo_monitor import camera
    monkeypatch.setattr(camera, "ping_reachable", lambda host: False)
    monkeypatch.setattr(
        camera, "tapo_factory",
        lambda *a: (_ for _ in ()).throw(AssertionError("must not build API client")))
    state = daemon.MonitorState()

    client, err = daemon._connect_camera({}, state, now=100)(_cam())

    assert client is None
    assert isinstance(err, ConnectionError)
    assert state.network_reachable["c"] is False
    assert state.network_fails["c"] == 1
    assert state.connect_fails == {}


def test_connect_camera_ping_success_then_logs_in(monkeypatch):
    from tapo_monitor import camera
    monkeypatch.setattr(camera, "ping_reachable", lambda host: True)
    monkeypatch.setattr(camera, "tapo_factory", lambda *a: lambda: "CAM")
    monkeypatch.setattr(camera, "connect", lambda factory: (factory(), None))
    state = daemon.MonitorState()
    clients = {}

    client, err = daemon._connect_camera(clients, state, now=100)(_cam())

    assert (client, err) == ("CAM", None)
    assert clients == {"c": "CAM"}
    assert state.network_reachable["c"] is True


def test_connect_camera_still_pings_during_api_backoff(monkeypatch):
    from tapo_monitor import camera
    calls = []
    monkeypatch.setattr(camera, "ping_reachable", lambda host: calls.append(host) or True)
    state = daemon.MonitorState()
    state.connect_backoff_until["c"] = 1000

    assert daemon._connect_camera({}, state, now=100)(_cam()) == (None, "backoff")
    assert calls == ["203.0.113.10"]
    assert state.network_reachable["c"] is True


def test_api_success_after_connect_failures_logs_recovery(monkeypatch, caplog):
    import logging

    from tapo_monitor import camera
    class Client:
        def performRequest(self, request):
            return {"result": "ok"}

    monkeypatch.setattr(camera, "ping_reachable", lambda host: True)
    monkeypatch.setattr(camera, "tapo_factory", lambda *a: lambda: Client())
    monkeypatch.setattr(camera, "connect", lambda factory: (factory(), None))
    state = daemon.MonitorState()
    state.connect_fails["c"] = 3

    with caplog.at_level(logging.INFO, logger="tapo_monitor.daemon"):
        client, err = daemon._connect_camera({}, state, now=100)(_cam())
        assert client.performRequest({"method": "get"}) == {"result": "ok"}

    assert state.connect_fails == {}
    assert "camera API c recovered after 3 failure(s)" in caplog.text


def test_connect_camera_api_failure_keeps_exponential_backoff(monkeypatch):
    from tapo_monitor import camera
    monkeypatch.setattr(camera, "ping_reachable", lambda host: True)
    monkeypatch.setattr(camera, "tapo_factory", lambda *a: lambda: None)
    monkeypatch.setattr(camera, "connect", lambda factory: (None, RuntimeError("bad auth")))
    state = daemon.MonitorState()

    client, err = daemon._connect_camera({}, state, now=100)(_cam())

    assert client is None
    assert isinstance(err, RuntimeError)
    assert state.network_reachable["c"] is True
    assert state.connect_fails["c"] == 1
    assert state.connect_backoff_until["c"] == 160


def test_api_auth_failure_enters_backoff_before_next_control_connect(monkeypatch):
    from tapo_monitor import camera

    created = []

    class Client:
        def __init__(self, fail):
            self.fail = fail
            self.requests = 0

        def performRequest(self, request):
            self.requests += 1
            if self.fail:
                raise RuntimeError("Invalid authentication data")
            return {"result": "ok"}

    monkeypatch.setattr(camera, "ping_reachable", lambda host: True)
    clock = [100]
    monkeypatch.setattr(daemon._time, "time", lambda: clock[0])
    monkeypatch.setattr(camera, "tapo_factory", lambda *args: lambda: created.append(
        Client(fail=not created)) or created[-1])
    monkeypatch.setattr(camera, "close_client", lambda client: None)
    state = daemon.MonitorState()
    clients = {}

    client, err = daemon._connect_camera(clients, state, now=100)(_cam())
    assert err is None
    with pytest.raises(RuntimeError, match="Invalid authentication data"):
        client.performRequest({"method": "get"})
    with pytest.raises(camera.CameraAuthenticationBackoffError):
        client.performRequest({"method": "get"})
    assert client.requests == 1

    # loop_step retires ordinary clients before the next control pass.
    clients.pop("c", None)
    next_client, err = daemon._connect_camera(clients, state, now=110)(_cam())

    assert next_client is None
    assert err == "backoff"
    assert len(created) == 1

    clock[0] = 160
    recovered, err = daemon._connect_camera(clients, state, now=160)(_cam())
    assert err is None
    assert recovered.performRequest({"method": "get"}) == {"result": "ok"}
    assert state.connect_fails == {}
    assert state.connect_backoff_until == {}


# ── resolve_secrets (monkeypatched env) ──────────────────────────────────────

def test_resolve_secrets_reads_env(monkeypatch):
    monkeypatch.setenv("TG_TOKEN", "tk1")
    monkeypatch.setenv("TG_CHAT", "555")
    monkeypatch.setenv("GROQ_KEY", "gk789")
    monkeypatch.setenv("FACES", "12:alice")
    app = cfg.load_config_from_dict({
        "telegram": {"token_env": "TG_TOKEN", "chat_id_env": "TG_CHAT"},
        "groq": {"api_key_env": "GROQ_KEY"},
        "faces": {"names_env": "FACES"},
        "cameras": [{"name": "a", "host": "203.0.113.10"}],
    })
    secrets = daemon.resolve_secrets(app)
    assert secrets == {"telegram_token": "tk1", "telegram_chat": "555",
                       "groq_key": "gk789", "face_names": {12: "alice"},
                       "vision": {"base_url": enrich.DEFAULT_BASE_URL,
                                  "model": enrich.DEFAULT_MODEL,
                                  "prompt": enrich.VISION_PROMPT,
                                  "max_tokens": 160, "timeout": 20, "json_mode": True}}


def test_resolve_secrets_uses_configured_vision_endpoint(monkeypatch):
    # Only the env var *name* lives in the config; the key itself never does.
    monkeypatch.setenv("LOCAL_VISION_KEY", "kept-out-of-config")
    app = cfg.load_config_from_dict({
        "telegram": {"token_env": "TG_TOKEN", "chat_id_env": "TG_CHAT"},
        "groq": {"api_key_env": "LOCAL_VISION_KEY",
                 "base_url": "http://192.168.2.215:11436/v1",
                 "model": "local-vision", "json_mode": False},
        "cameras": [{"name": "a", "host": "203.0.113.10"}],
    })

    secrets = daemon.resolve_secrets(app)

    assert secrets["groq_key"] == "kept-out-of-config"
    assert secrets["vision"]["base_url"] == "http://192.168.2.215:11436/v1"
    assert secrets["vision"]["model"] == "local-vision"
    assert secrets["vision"]["json_mode"] is False
    assert secrets["vision"]["base_url"] != enrich.DEFAULT_BASE_URL


def test_resolve_secrets_missing_env_is_empty(monkeypatch):
    monkeypatch.delenv("MISSING_TOKEN", raising=False)
    app = cfg.load_config_from_dict({
        "telegram": {"token_env": "MISSING_TOKEN", "chat_id_env": "MISSING_CHAT"},
        "groq": {},
        "cameras": [{"name": "a", "host": "203.0.113.10"}],
    })
    secrets = daemon.resolve_secrets(app)
    assert secrets == {"telegram_token": "", "telegram_chat": "", "groq_key": "",
                       "face_names": {},
                       "vision": {"base_url": enrich.DEFAULT_BASE_URL,
                                  "model": enrich.DEFAULT_MODEL,
                                  "prompt": enrich.VISION_PROMPT,
                                  "max_tokens": 160, "timeout": 20, "json_mode": True}}


# ── run_monitor_pass (injected deps, fake camera) ────────────────────────────

class _FakeEventCam:
    """A fake camera returning a scripted list of getEvents() batches across ticks."""
    def __init__(self, batches):
        self._batches = list(batches)
    def getEvents(self):
        return self._batches.pop(0) if self._batches else []


def _no_snapshot(cfg):
    # snapshot returning None short-circuits enrich/notify (no network/ffmpeg)
    return lambda cam, event: None


def test_run_monitor_pass_advances_watermark_across_ticks():
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    cam = _FakeEventCam([
        [{"start_time": 100, "event_type": "personDetection"}],
        [{"start_time": 250, "event_type": "personDetection"}],
    ])
    state = daemon.MonitorState()
    secrets = {"telegram_token": "", "telegram_chat": "", "groq_key": ""}

    daemon.run_monitor_pass(app, {"a": cam}, state, now=1, secrets=secrets,
                            snapshot_for=_no_snapshot, time_str=lambda e: "t")
    assert state.last_seen["a"] == 100

    daemon.run_monitor_pass(app, {"a": cam}, state, now=2, secrets=secrets,
                            snapshot_for=_no_snapshot, time_str=lambda e: "t")
    assert state.last_seen["a"] == 250  # advanced; old events not re-alerted


def test_run_monitor_pass_records_rtsp_health_under_the_camera_name():
    # The RTSP layer of the digital twin read state.rtsp_reachable[name] and always found
    # nothing, so health could never reach "ok". monitor._health_observe calls its observer
    # as observe(ok, error), and media_observe's second positional slot was its private
    # _name capture -- so every observation was filed under None instead of the camera.
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    cam = _FakeEventCam([[{"start_time": 100, "event_type": "personDetection"}]])
    state = daemon.MonitorState()
    secrets = {"telegram_token": "", "telegram_chat": "", "groq_key": ""}

    daemon.run_monitor_pass(app, {"a": cam}, state, now=1, secrets=secrets,
                            snapshot_for=_no_snapshot, time_str=lambda e: "t")

    assert state.rtsp_reachable == {"a": False}   # snapshot returned None


def test_run_monitor_pass_skips_non_getevents_cameras():
    app = cfg.load_config_from_dict({"cameras": [
        {"name": "a", "host": "203.0.113.10", "detection": {"sources": ["onvif"]}},
    ]})
    cam = _FakeEventCam([[{"start_time": 100, "event_type": "personDetection"}]])
    state = daemon.MonitorState()
    secrets = {"telegram_token": "", "telegram_chat": "", "groq_key": ""}
    daemon.run_monitor_pass(app, {"a": cam}, state, now=1, secrets=secrets,
                            snapshot_for=_no_snapshot, time_str=lambda e: "t")
    assert "a" not in state.last_seen


def test_run_monitor_pass_skips_cameras_without_client():
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    state = daemon.MonitorState()
    secrets = {"telegram_token": "", "telegram_chat": "", "groq_key": ""}
    daemon.run_monitor_pass(app, {}, state, now=1, secrets=secrets,
                            snapshot_for=_no_snapshot, time_str=lambda e: "t")
    assert state.last_seen == {}


# ── loop cadence: decoupled control vs fast event poll ───────────────────────

def test_control_due_first_tick_and_at_interval():
    assert daemon.control_due(None, 0, 60) is True       # never run yet
    assert daemon.control_due(0, 30, 60) is False         # 30s < 60s
    assert daemon.control_due(0, 60, 60) is True          # exactly due
    assert daemon.control_due(0, 100, 60) is True         # overdue


def test_loop_step_decouples_control_from_event_poll():
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    secrets = {"telegram_token": "", "telegram_chat": "", "groq_key": ""}
    calls = {"control": 0, "watchdog": 0, "monitor": 0, "drain": 0}

    def fake_control(app, now, connect, repair_failures=None, privacy=None, hold=None,
                         motion_refusals=None, privacy_seen=None):
        calls["control"] += 1
        connect(app.cameras[0])  # populate cam_clients like the real connect does

    def fake_watchdog(app, cc, state, *, now, secrets, night=True):
        calls["watchdog"] += 1

    def fake_monitor(app, cc, state, *, now, secrets, night=True):
        calls["monitor"] += 1

    def fake_drain(app, cc, state, *, now, secrets, night=True):
        calls["drain"] += 1

    def fake_connect_factory(cam_clients, state, now):
        def connect(c):
            cam_clients[c.name] = "client"
            return "client", None
        return connect

    state = daemon.MonitorState()
    cam_clients = {}
    kw = dict(secrets=secrets, control_interval=60, run_control=fake_control,
              watchdog=fake_watchdog, monitor=fake_monitor, drain=fake_drain,
              connect_factory=fake_connect_factory)

    last = daemon.loop_step(app, cam_clients, state, now=0, last_control=None, **kw)
    assert last == 0
    assert calls == {"control": 1, "watchdog": 1, "monitor": 1, "drain": 1}
    assert cam_clients == {"a": "client"}

    last = daemon.loop_step(app, cam_clients, state, now=4, last_control=last, **kw)
    assert last == 0
    assert calls == {"control": 1, "watchdog": 1, "monitor": 2, "drain": 2}
    assert cam_clients == {"a": "client"}     # reused, not cleared

    last = daemon.loop_step(app, cam_clients, state, now=60, last_control=last, **kw)
    assert last == 60
    assert calls == {"control": 2, "watchdog": 2, "monitor": 3, "drain": 3}


# ── update_stall (the daemon's own dead-man's switch) ────────────────────────

def test_stall_no_alert_before_threshold():
    state = daemon.MonitorState()
    ev, _ = daemon.update_stall(state, ok=False, now=1000, threshold=900)
    assert ev is None
    ev, _ = daemon.update_stall(state, ok=False, now=1500, threshold=900)
    assert ev is None  # 500s < 900s


def test_stall_one_alert_at_threshold():
    state = daemon.MonitorState()
    daemon.update_stall(state, ok=False, now=1000, threshold=900)
    ev, _ = daemon.update_stall(state, ok=False, now=1900, threshold=900)
    assert ev == "alert"


def test_stall_no_duplicate_alerts():
    state = daemon.MonitorState()
    daemon.update_stall(state, ok=False, now=1000, threshold=900)
    daemon.update_stall(state, ok=False, now=1900, threshold=900)   # alert
    ev, _ = daemon.update_stall(state, ok=False, now=3000, threshold=900)
    assert ev is None


def test_stall_recovery_after_alert():
    state = daemon.MonitorState()
    daemon.update_stall(state, ok=False, now=1000, threshold=900)
    daemon.update_stall(state, ok=False, now=1900, threshold=900)   # alert
    ev, _ = daemon.update_stall(state, ok=True, now=2000, threshold=900)
    assert ev == "recovered"


def test_stall_recovery_without_prior_alert_is_silent():
    state = daemon.MonitorState()
    daemon.update_stall(state, ok=False, now=1000, threshold=900)   # below threshold
    ev, _ = daemon.update_stall(state, ok=True, now=1100, threshold=900)
    assert ev is None


def test_stall_healthy_tick_is_noop():
    state = daemon.MonitorState()
    ev, _ = daemon.update_stall(state, ok=True, now=1000, threshold=900)
    assert ev is None


# ── stall_watchdog (outer-loop notification) ─────────────────────────────────

def _app_with_stall_threshold(seconds):
    return cfg.load_config_from_dict({
        "cameras": [{"name": "c", "host": "203.0.113.10"}],
        "alerts": {"stall_threshold": seconds},
    })


def test_stall_watchdog_alerts_once_then_recovers(monkeypatch):
    # The failure this exists for: loop_step raises every tick, so the per-camera
    # watchdog inside it never runs. This one is in the outer loop and must still speak.
    app = _app_with_stall_threshold(900)
    state = daemon.MonitorState()
    sent = []
    monkeypatch.setattr(daemon.notify, "send_text",
                        lambda tok, chat, text: (sent.append(text), True)[1])
    secrets = {"telegram_token": "t", "telegram_chat": "c"}

    daemon.stall_watchdog(app, state, secrets, ok=False, now=1000)
    daemon.stall_watchdog(app, state, secrets, ok=False, now=1500)
    assert sent == []
    daemon.stall_watchdog(app, state, secrets, ok=False, now=1900)
    daemon.stall_watchdog(app, state, secrets, ok=False, now=2500)
    assert len(sent) == 1 and sent[0].startswith("🔴")

    daemon.stall_watchdog(app, state, secrets, ok=True, now=2600)
    assert len(sent) == 2 and sent[1].startswith("🟢")


def test_stall_watchdog_routes_outage_and_recovery_to_operator(monkeypatch):
    app = _app_with_stall_threshold(120)
    state = daemon.MonitorState()
    sent = []
    monkeypatch.setenv("TAPO_OPS_TELEGRAM_TOKEN", "dummy-operator-bot")
    monkeypatch.setenv("TAPO_OPS_TELEGRAM_CHAT_ID", "dummy-operator-chat")
    monkeypatch.setenv("TAPO_OPS_LABEL", "Site A")
    monkeypatch.setattr(daemon.notify, "send_text",
                        lambda *args: sent.append(args) or True)
    secrets = {"telegram_token": "dummy-detection-bot", "telegram_chat": "dummy-detection-chat"}
    daemon.stall_watchdog(app, state, secrets, ok=False, now=1000)
    daemon.stall_watchdog(app, state, secrets, ok=False, now=1120)
    daemon.stall_watchdog(app, state, secrets, ok=True, now=1130)
    assert len(sent) == 2
    assert all(args[:2] == ("dummy-operator-bot", "dummy-operator-chat") for args in sent)
    assert sent[0][2].startswith("[Site A] 🔴")
    assert sent[1][2].startswith("[Site A] 🟢")


def test_tick_records_a_completed_tick(monkeypatch):
    # The status endpoint reports "last tick result/time"; the tick has to write it.
    app = _app_with_stall_threshold(900)
    state = daemon.MonitorState()
    monkeypatch.setattr(daemon.notify, "send_text", lambda *a, **k: True)
    monkeypatch.setattr(daemon, "loop_step", lambda *a, **k: 1000)
    daemon.tick(app, {}, state, now=1000, secrets={"telegram_token": "t", "telegram_chat": "c"},
                last_control=None, control_interval=60)
    assert state.last_tick_ok is True
    assert state.last_tick_at == 1000


def test_tick_records_a_failed_tick(monkeypatch):
    app = _app_with_stall_threshold(900)
    state = daemon.MonitorState()
    monkeypatch.setattr(daemon.notify, "send_text", lambda *a, **k: True)

    def boom(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(daemon, "loop_step", boom)
    daemon.tick(app, {}, state, now=1060, secrets={"telegram_token": "t", "telegram_chat": "c"},
                last_control=None, control_interval=60)
    assert state.last_tick_ok is False
    assert state.last_tick_at == 1060


def test_stall_watchdog_retries_undelivered_alert(monkeypatch):
    # A swallowed Telegram message must not permanently mute an outage whose whole
    # symptom is silence — the alert is due again on the next tick.
    app = _app_with_stall_threshold(900)
    state = daemon.MonitorState()
    attempts = []
    monkeypatch.setattr(daemon.notify, "send_text",
                        lambda tok, chat, text: (attempts.append(text), False)[1])
    secrets = {"telegram_token": "t", "telegram_chat": "c"}

    daemon.stall_watchdog(app, state, secrets, ok=False, now=1000)
    daemon.stall_watchdog(app, state, secrets, ok=False, now=1900)   # undelivered
    daemon.stall_watchdog(app, state, secrets, ok=False, now=2000)   # must try again
    assert len(attempts) == 2


def test_stall_watchdog_says_when_notifications_went_out(monkeypatch, caplog):
    # Same gap the review digest had: only failed deliveries logged, so from the journal
    # a delivered 🔴/🟢 and a swallowed one looked identical.
    app = _app_with_stall_threshold(900)
    state = daemon.MonitorState()
    monkeypatch.setattr(daemon.notify, "send_text", lambda tok, chat, text: True)
    secrets = {"telegram_token": "t", "telegram_chat": "c"}

    with caplog.at_level("INFO", logger="tapo_monitor.daemon"):
        daemon.stall_watchdog(app, state, secrets, ok=False, now=1000)
        daemon.stall_watchdog(app, state, secrets, ok=False, now=1900)
        daemon.stall_watchdog(app, state, secrets, ok=True, now=2000)

    assert "stall alert sent" in caplog.messages
    assert "stall recovery sent" in caplog.messages


def test_stall_watchdog_never_raises_into_the_loop(monkeypatch):
    # It runs in the one place that survives a broken tick; it must not become the
    # reason that loop dies.
    app = _app_with_stall_threshold(900)
    state = daemon.MonitorState()
    monkeypatch.setattr(daemon.notify, "send_text",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("telegram down")))

    daemon.stall_watchdog(app, state, {"telegram_token": "t", "telegram_chat": "c"},
                          ok=False, now=1000)
    daemon.stall_watchdog(app, state, {"telegram_token": "t", "telegram_chat": "c"},
                          ok=False, now=1900)   # would raise if unguarded


def test_watchdog_event_api_alert_restart_and_recovery(monkeypatch, caplog):
    app = cfg.load_config_from_dict({
        "alerts": {"event_failure_threshold": 10, "event_restart_threshold": 20},
        "cameras": [{"name": "a", "host": "203.0.113.10"}],
    })
    state = daemon.MonitorState()
    state.network_reachable["a"] = True
    state.events_reachable["a"] = False
    state.event_fail_since["a"] = 0
    state.event_error["a"] = "RuntimeError: -40214"
    sent = []
    monkeypatch.setattr(daemon.notify, "send_text", lambda tok, chat, msg: sent.append(msg) or True)
    from tapo_monitor import camera
    rebooted = []
    monkeypatch.setattr(camera, "reboot", lambda client: rebooted.append(client) or True)
    secrets = {"telegram_token": "t", "telegram_chat": "c"}
    with caplog.at_level("INFO", logger="tapo_monitor.daemon"):
        daemon._watchdog_pass(app, {"a": object()}, state, now=10, secrets=secrets)
        assert sent and "event API unavailable" in sent[0]
        daemon._watchdog_pass(app, {"a": object()}, state, now=20, secrets=secrets)
        assert rebooted and state.event_restart_attempted["a"] is True
        state.events_reachable["a"] = True
        daemon._watchdog_pass(app, {"a": object()}, state, now=30, secrets=secrets)
    assert any("event API restored" in msg for msg in sent)
    # Each delivered message also leaves a journal line (the message itself is the only
    # other trace, and it cannot be checked from the host).
    assert "event failure alert sent for a" in caplog.messages
    assert "event restart notice sent for a" in caplog.messages
    assert "event recovery notice sent for a" in caplog.messages

# ── update_outage (pure transitions) ─────────────────────────────────────────

def test_outage_no_alert_before_threshold():
    state = daemon.MonitorState()
    ev, _ = daemon.update_outage(state, "a", ok=False, now=1000, threshold=900)
    assert ev is None
    ev, _ = daemon.update_outage(state, "a", ok=False, now=1500, threshold=900)
    assert ev is None  # 500s < 900s


def test_outage_one_alert_at_threshold():
    state = daemon.MonitorState()
    daemon.update_outage(state, "a", ok=False, now=1000, threshold=900)
    ev, _ = daemon.update_outage(state, "a", ok=False, now=1900, threshold=900)
    assert ev == "alert"


def test_outage_no_duplicate_alerts():
    state = daemon.MonitorState()
    daemon.update_outage(state, "a", ok=False, now=1000, threshold=900)
    daemon.update_outage(state, "a", ok=False, now=1900, threshold=900)  # alert
    ev, _ = daemon.update_outage(state, "a", ok=False, now=3000, threshold=900)
    assert ev is None  # already alerted


def test_outage_recovery_after_alert():
    state = daemon.MonitorState()
    daemon.update_outage(state, "a", ok=False, now=1000, threshold=900)
    daemon.update_outage(state, "a", ok=False, now=1900, threshold=900)  # alert
    ev, _ = daemon.update_outage(state, "a", ok=True, now=2000, threshold=900)
    assert ev == "recovered"
    assert "a" not in state.fail_since
    assert "a" not in state.outage_alerted


def test_outage_recovery_without_prior_alert_is_silent():
    state = daemon.MonitorState()
    daemon.update_outage(state, "a", ok=False, now=1000, threshold=900)  # below threshold
    ev, _ = daemon.update_outage(state, "a", ok=True, now=1100, threshold=900)
    assert ev is None  # never alerted, so no 🟢 spam


def test_outage_ok_camera_is_noop():
    state = daemon.MonitorState()
    ev, _ = daemon.update_outage(state, "a", ok=True, now=1000, threshold=900)
    assert ev is None
    assert state.fail_since == {}


def test_outage_tracks_observed_uptime_and_recovery_metrics():
    state = daemon.MonitorState()
    daemon.update_outage(state, "a", ok=True, now=100, threshold=900)
    daemon.update_outage(state, "a", ok=True, now=200, threshold=900)
    daemon.update_outage(state, "a", ok=False, now=300, threshold=900)

    assert state.online_since["a"] == 100
    assert state.last_success["a"] == 200
    assert state.last_observed_uptime["a"] == 200
    assert state.total_observed_online["a"] == 200

    daemon.update_outage(state, "a", ok=False, now=1200, threshold=900)
    ev, _ = daemon.update_outage(state, "a", ok=True, now=1300, threshold=900)

    assert ev == "recovered"
    assert state.online_since["a"] == 1300
    assert state.last_outage_duration["a"] == 1000
    assert state.total_observed_offline["a"] == 1000
    assert state.reconnect_count["a"] == 1


# ── detection cooldown wired into run_monitor_pass ────────────────────────────

class _CountingNotify:
    """Capture send_photo calls so we can assert the cooldown rate-limits bursts."""
    def __init__(self):
        self.photos = 0
    def send_photo(self, *a, **k):
        self.photos += 1
        return True


def test_run_monitor_pass_cooldown_rate_limits(monkeypatch):
    from tapo_monitor import monitor as mon
    counter = _CountingNotify()
    monkeypatch.setattr(mon.notify, "send_photo", counter.send_photo)
    monkeypatch.setattr(mon.notify, "is_empty_scene", lambda d: False)

    app = cfg.load_config_from_dict({
        "alerts": {"cooldown": 120},
        "cameras": [{"name": "a", "host": "203.0.113.10", "enrich": {"groq": False}}],
    })
    state = daemon.MonitorState()
    secrets = {"telegram_token": "t", "telegram_chat": "c", "groq_key": ""}

    def snap(cfg):  # always returns an image path
        return lambda cam, event: "/tmp/x.jpg"

    # first tick: a detection -> one alert
    cam = _FakeEventCam([
        [{"start_time": 100, "event_type": "personDetection"}],
        [{"start_time": 200, "event_type": "personDetection"}],
        [{"start_time": 5000, "event_type": "personDetection"}],
    ])
    daemon.run_monitor_pass(app, {"a": cam}, state, now=1000, secrets=secrets,
                            snapshot_for=snap, time_str=lambda e: "t")
    assert counter.photos == 1

    # second tick within cooldown: detection present but suppressed
    daemon.run_monitor_pass(app, {"a": cam}, state, now=1050, secrets=secrets,
                            snapshot_for=snap, time_str=lambda e: "t")
    assert counter.photos == 1

    # third tick after cooldown: alert allowed again
    daemon.run_monitor_pass(app, {"a": cam}, state, now=1200, secrets=secrets,
                            snapshot_for=snap, time_str=lambda e: "t")
    assert counter.photos == 2


# ── motion funnel: strict motion alerts only on Groq-confirmed person/animal ──

def _motion_app():
    return cfg.load_config_from_dict({
        "cameras": [{"name": "a", "host": "203.0.113.10"}],  # strict_people defaults True
    })


def _run_motion_once(monkeypatch, groq_reply):
    """Feed one bare-motion event, script Groq's reply, return photos sent."""
    from tapo_monitor import monitor as mon
    counter = _CountingNotify()
    monkeypatch.setattr(mon.notify, "send_photo", counter.send_photo)
    monkeypatch.setattr(mon.enrich, "groq_describe", lambda *a, **k: groq_reply)

    state = daemon.MonitorState()
    secrets = {"telegram_token": "t", "telegram_chat": "c", "groq_key": "k"}
    cam = _FakeEventCam([[{"start_time": 100, "events_1": 2}]])  # bare motion, no person bit

    def snap(cfg):
        return lambda cam, event: "/tmp/x.jpg"

    daemon.run_monitor_pass(_motion_app(), {"a": cam}, state, now=1000, secrets=secrets,
                            snapshot_for=snap, time_str=lambda e: "t")
    return counter.photos


def test_motion_alerts_when_groq_sees_person(monkeypatch):
    assert _run_motion_once(monkeypatch, "a man in a dark coat walking left") == 1


def test_motion_alerts_when_groq_sees_animal(monkeypatch):
    assert _run_motion_once(monkeypatch, "a cat crossing the driveway") == 1


def test_motion_dropped_when_groq_reports_empty(monkeypatch):
    # A lone vehicle / empty frame -> Groq says "empty scene" -> no person/animal -> drop.
    assert _run_motion_once(monkeypatch, "empty scene") == 0


def test_motion_alerts_on_clothing_without_person_noun(monkeypatch):
    # Regression (the 11:18 miss): Groq often describes a person by clothing/behaviour
    # without ever using a person noun. We must trust the prompt (non-empty = a person
    # or animal) and alert, not require a magic word.
    assert _run_motion_once(
        monkeypatch, "grey hoodie, black pants, white shoes, walking away towards a white car"
    ) == 1


# ── camera-confirmed person: trust the camera, always send (Groq = caption only) ─

def _run_person_once(monkeypatch, groq_reply):
    """Feed one camera-confirmed person event (AI person bit), return photos sent."""
    from tapo_monitor import monitor as mon
    counter = _CountingNotify()
    monkeypatch.setattr(mon.notify, "send_photo", counter.send_photo)
    monkeypatch.setattr(mon.enrich, "groq_describe", lambda *a, **k: groq_reply)

    state = daemon.MonitorState()
    secrets = {"telegram_token": "t", "telegram_chat": "c", "groq_key": "k"}
    cam = _FakeEventCam([[{"start_time": 100, "events_1": 524288}]])  # PERSON_BIT

    def snap(cfg):
        return lambda cam, event: "/tmp/x.jpg"

    daemon.run_monitor_pass(_motion_app(), {"a": cam}, state, now=1000, secrets=secrets,
                            snapshot_for=snap, time_str=lambda e: "t")
    return counter.photos


# ── corroboration wired into the live monitor pass ───────────────────────────

def _corroboration_app(motion_send=0.6, sd_snapshot=False):
    scorer = {"url": "http://127.0.0.1:1/score", "threshold": 0.3}
    if motion_send is not None:
        scorer["motion_send_threshold"] = motion_send
    camera = {
        "name": "a", "host": "203.0.113.10",
        "sampler": {"enabled": True, "interval": 30, "max_frames": 6, "group_gap": 90},
        "scorer": scorer,
    }
    if sd_snapshot:
        camera["sd_snapshot"] = True
    return cfg.load_config_from_dict({"groq": {}, "cameras": [camera]})


def _run_marginal_motion_pass(monkeypatch, motion_send):
    from tapo_monitor import monitor as mon
    counter = _CountingNotify()
    monkeypatch.setattr(mon.notify, "send_photo", counter.send_photo)
    monkeypatch.setattr(mon.enrich, "groq_describe", lambda *a, **k: "x")
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, img, timeout=10, tiles=1, **kw: {"person": 0.4, "animal": 0.0})
    state = daemon.MonitorState()
    secrets = {"telegram_token": "t", "telegram_chat": "c", "groq_key": "k"}
    cam = _FakeEventCam([[{"start_time": 100, "events_1": 2}]])   # bare non-PIR motion
    daemon.run_monitor_pass(_corroboration_app(motion_send), {"a": cam}, state,
                            now=1000, secrets=secrets,
                            snapshot_for=lambda c: (lambda cam, ev: "/tmp/x.jpg"),
                            time_str=lambda e: "t")
    return counter.photos, state


def _run_recording_motion_pass(monkeypatch, person_score):
    """One bare motion event on a camera shaped like production: recorder-backed
    snapshots, sampler on, and a motion_send_threshold above the scorer threshold."""
    from tapo_monitor import monitor as mon
    counter = _CountingNotify()
    monkeypatch.setattr(mon.notify, "send_photo", counter.send_photo)
    monkeypatch.setattr(mon.enrich, "groq_describe", lambda *a, **k: "x")
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, img, timeout=10, tiles=1, **kw: {"person": person_score,
                                                                    "animal": 0.0})
    app = cfg.load_config_from_dict({"groq": {}, "cameras": [{
        "name": "a", "host": "203.0.113.10",
        "sd_snapshot": True, "snapshot_source": "recording",
        "sampler": {"enabled": True, "interval": 30, "max_frames": 6, "group_gap": 90},
        "scorer": {"url": "http://127.0.0.1:1/score", "threshold": 0.55,
                   "motion_send_threshold": 0.70},
    }]})
    state = daemon.MonitorState()
    secrets = {"telegram_token": "t", "telegram_chat": "c", "groq_key": "k"}
    cam = _FakeEventCam([[{"start_time": 100, "events_1": 2}]])   # bare non-PIR motion
    daemon.run_monitor_pass(app, {"a": cam}, state, now=1000, secrets=secrets,
                            snapshot_for=lambda c: (lambda cam, ev: "/tmp/x.jpg"),
                            time_str=lambda e: "t")
    return counter.photos, state


def test_run_monitor_pass_gives_below_threshold_motion_a_recorder_look(monkeypatch):
    # The recorder second look is the whole point of snapshot_source: recording -- a live
    # frame can score 0.05 on a subject the recording shows at 0.83. It was unreachable:
    # `empty` is `score < scorer.threshold` and corroborate is handed that same threshold
    # as its confirm level, so every frame that would qualify for the recorder look is
    # dropped by the corroborate verdict first, one branch earlier.
    photos, state = _run_recording_motion_pass(monkeypatch, person_score=0.05)

    assert photos == 0                                    # nothing sent live
    assert [p["etype"] for p in state.pending_sd] == ["motion"]


def test_run_monitor_pass_keeps_sampling_after_a_motion_recorder_look(monkeypatch):
    # The recorder look is extra evidence, not a replacement. Marking the burst as sent
    # would stand the live sampler down (sampler.due checks group["sent"]) and trade six
    # live frames for one recorder window that may find nothing.
    _photos, state = _run_recording_motion_pass(monkeypatch, person_score=0.05)

    assert state.groups["a"]["sent"] is False


def test_run_monitor_pass_still_holds_marginal_recording_motion(monkeypatch):
    # Only the below-threshold path changes: a marginal frame must keep waiting for
    # corroboration rather than skipping straight to the recorder.
    photos, state = _run_recording_motion_pass(monkeypatch, person_score=0.60)

    assert photos == 0
    assert state.pending_sd == []
    assert state.groups["a"]["motion_candidates"] == 1


def test_run_monitor_pass_sends_clear_recording_motion_without_deferring(monkeypatch):
    photos, state = _run_recording_motion_pass(monkeypatch, person_score=0.90)

    assert photos == 1
    assert state.pending_sd == []


def _run_person_bit_pass(monkeypatch, events_1, skip, person):
    """One live motion frame at ``person`` on a camera with the corroboration band."""
    from tapo_monitor import monitor as mon
    counter = _CountingNotify()
    monkeypatch.setattr(mon.notify, "send_photo", counter.send_photo)
    monkeypatch.setattr(mon.enrich, "groq_describe", lambda *a, **k: "x")
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, img, timeout=10, tiles=1, **kw: {"person": person,
                                                                    "animal": 0.0})
    app = cfg.load_config_from_dict({"groq": {}, "cameras": [{
        "name": "a", "host": "203.0.113.10",
        "sampler": {"enabled": True, "interval": 30, "max_frames": 6, "group_gap": 90},
        "scorer": {"url": "http://127.0.0.1:1/score", "threshold": 0.3,
                   "motion_send_threshold": 0.6, "person_bit_skips_hold": skip},
    }]})
    state = daemon.MonitorState()
    secrets = {"telegram_token": "t", "telegram_chat": "c", "groq_key": "k"}
    cam = _FakeEventCam([[{"start_time": 100, "events_1": events_1}]])
    daemon.run_monitor_pass(app, {"a": cam}, state, now=1000, secrets=secrets,
                            snapshot_for=lambda c: (lambda cam, ev: "/tmp/x.jpg"),
                            time_str=lambda e: "t")
    return counter.photos, state


def test_person_bit_frame_in_the_band_sends_without_waiting_when_enabled(monkeypatch):
    # events_1 34 = bits 1 + 5: bit 5 is the camera's person class (alarm code 6).
    photos, state = _run_person_bit_pass(monkeypatch, 34, skip=True, person=0.4)
    assert photos == 1
    assert state.groups["a"].get("motion_candidates", 0) == 0


def test_person_bit_frame_is_still_held_while_the_switch_is_off(monkeypatch):
    photos, state = _run_person_bit_pass(monkeypatch, 34, skip=False, person=0.4)
    assert photos == 0
    assert state.groups["a"]["motion_candidates"] == 1


def test_person_bit_frame_below_the_threshold_is_still_dropped(monkeypatch):
    photos, _state = _run_person_bit_pass(monkeypatch, 34, skip=True, person=0.1)
    assert photos == 0


def test_bare_motion_keeps_the_hold_with_the_switch_on(monkeypatch):
    photos, state = _run_person_bit_pass(monkeypatch, 2, skip=True, person=0.4)
    assert photos == 0
    assert state.groups["a"]["motion_candidates"] == 1


def test_person_bit_switch_must_be_a_boolean():
    with pytest.raises(cfg.ConfigError, match="person_bit_skips_hold"):
        cfg.load_config_from_dict({"cameras": [{
            "name": "a", "host": "203.0.113.10",
            "scorer": {"url": "http://x", "person_bit_skips_hold": "yes"}}]})


def test_run_monitor_pass_holds_first_marginal_motion(monkeypatch):
    photos, state = _run_marginal_motion_pass(monkeypatch, motion_send=0.6)
    assert photos == 0                                   # held, not sent
    assert state.groups["a"]["motion_candidates"] == 1   # candidate recorded


def test_run_monitor_pass_sends_marginal_when_feature_off(monkeypatch):
    photos, _ = _run_marginal_motion_pass(monkeypatch, motion_send=None)
    assert photos == 1                                   # legacy: 0.4 >= threshold -> send


def test_corroborated_motion_sends_on_the_next_sampler_frame(monkeypatch):
    # End to end across two ticks: the live pass holds a marginal non-PIR motion frame and
    # the candidate survives on the group, so the sampler's next marginal frame corroborates
    # it and the alert goes out. Unit tests cover the two halves separately; this ties the
    # shared group state together.
    from tapo_monitor import monitor as mon
    counter = _CountingNotify()
    monkeypatch.setattr(mon.notify, "send_photo", counter.send_photo)
    monkeypatch.setattr(mon.enrich, "groq_describe", lambda *a, **k: "x")
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, img, timeout=10, tiles=1, **kw: {"person": 0.4, "animal": 0.0})
    monkeypatch.setattr(daemon, "_safe_unlink", lambda p: None)
    app = _corroboration_app(motion_send=0.6)
    state = daemon.MonitorState()
    secrets = {"telegram_token": "t", "telegram_chat": "c", "groq_key": "k", "face_names": {}}
    cam = _FakeEventCam([[{"start_time": 1000, "events_1": 2}]])   # bare non-PIR motion

    def snap(_cfg):
        return lambda cam_, ev: "/tmp/x.jpg"

    daemon.run_monitor_pass(app, {"a": cam}, state, now=1005, secrets=secrets,
                            snapshot_for=snap, time_str=lambda e: "t")
    assert counter.photos == 0                          # tick 1: single frame is held
    assert state.groups["a"]["motion_candidates"] == 1

    daemon.process_sampler(app, {"a": cam}, state, now=1040, secrets=secrets,
                           snapshot_for=snap, time_str=lambda e: "t")
    assert counter.photos == 1                          # tick 2: corroborated -> sent
    g = state.groups["a"]
    assert g["motion_candidates"] == 2
    assert g["sent"] is True and g["delivered"] is True


def _run_confirmed_person_with_open_group(monkeypatch, sent, delivered=False,
                                          last_event_at=995):
    """One confirmed-person event, empty-scoring live frame, on an sd_snapshot camera
    with an open group for "a" already marked ``sent``. Returns (photos, state)."""
    from tapo_monitor import monitor as mon
    counter = _CountingNotify()
    monkeypatch.setattr(mon.notify, "send_photo", counter.send_photo)
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, img, timeout=10, tiles=1, **kw: {"person": 0.1, "animal": 0.0})
    app = _corroboration_app(sd_snapshot=True)
    state = daemon.MonitorState()
    state.groups["a"] = {
        "camera": "a", "etype": "motion", "event": {"start_time": 90},
        "started": 90, "last_event_at": last_event_at, "frames": 0,
        "next_due": 10**9, "sent": sent, "delivered": delivered,
    }
    secrets = {"telegram_token": "t", "telegram_chat": "c", "groq_key": "k"}
    cam = _FakeEventCam([[{"start_time": 100, "events_1": 524288}]])
    daemon.run_monitor_pass(app, {"a": cam}, state, now=1000, secrets=secrets,
                            snapshot_for=lambda c: (lambda cam, ev: "/tmp/x.jpg"),
                            time_str=lambda e: "t")
    return counter.photos, state


def test_run_monitor_pass_skips_sd_followup_when_burst_delivered(monkeypatch):
    # A bare-motion frame of the same passage already alerted seconds earlier: the
    # confirmed-but-empty-live person must not queue a duplicate SD follow-up.
    photos, state = _run_confirmed_person_with_open_group(monkeypatch, sent=True,
                                                          delivered=True)
    assert photos == 0
    assert state.pending_sd == []


def test_run_monitor_pass_defers_when_burst_unsent(monkeypatch):
    # No prior alert for this burst: the SD follow-up is still queued as before.
    photos, state = _run_confirmed_person_with_open_group(monkeypatch, sent=False)
    assert photos == 0
    assert len(state.pending_sd) == 1


def test_run_monitor_pass_defers_when_burst_sent_but_undelivered(monkeypatch):
    # ``sent`` also covers "queued for the SD follow-up" and "Telegram refused the
    # photo" — neither delivered anything, so a camera-confirmed person must still get
    # its own follow-up instead of being silently dropped.
    photos, state = _run_confirmed_person_with_open_group(monkeypatch, sent=True,
                                                          delivered=False)
    assert photos == 0
    assert len(state.pending_sd) == 1


def test_run_monitor_pass_defers_when_delivered_group_is_stale(monkeypatch):
    # The delivered alert belongs to an older burst (last event past group_gap=90):
    # this person is new information, not a duplicate.
    photos, state = _run_confirmed_person_with_open_group(monkeypatch, sent=True,
                                                          delivered=True,
                                                          last_event_at=880)
    assert photos == 0
    assert len(state.pending_sd) == 1


def test_run_monitor_pass_marks_group_delivered_on_live_send(monkeypatch):
    # Wiring: a delivered live alert records ``delivered`` on the group, which is what
    # the SD-follow-up dedupe guard reads.
    from tapo_monitor import monitor as mon
    counter = _CountingNotify()
    monkeypatch.setattr(mon.notify, "send_photo", counter.send_photo)
    monkeypatch.setattr(mon.enrich, "groq_describe", lambda *a, **k: "Person")
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, img, timeout=10, tiles=1, **kw: {"person": 0.9, "animal": 0.0})
    state = daemon.MonitorState()
    secrets = {"telegram_token": "t", "telegram_chat": "c", "groq_key": "k"}
    cam = _FakeEventCam([[{"start_time": 100, "events_1": 524288}]])
    daemon.run_monitor_pass(_corroboration_app(), {"a": cam}, state, now=1000,
                            secrets=secrets,
                            snapshot_for=lambda c: (lambda cam, ev: "/tmp/x.jpg"),
                            time_str=lambda e: "t")
    assert counter.photos == 1
    assert state.groups["a"]["delivered"] is True


# ── scorer retry before passthrough ──────────────────────────────────────────

def test_score_for_retries_once_before_passthrough(monkeypatch):
    cam_cfg = cfg.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10",
                      "scorer": {"url": "http://x/score", "threshold": 0.3}}]}).cameras[0]
    calls = []

    def fake_score_image(url, path, timeout=10, tiles=1, **kw):
        calls.append(1)
        return None if len(calls) == 1 else {"person": 0.9, "animal": 0.0}

    monkeypatch.setattr(daemon.scorer, "score_image", fake_score_image)
    monkeypatch.setattr(daemon._time, "sleep", lambda *_: None)
    s = daemon.score_for(cam_cfg)("/tmp/x.jpg")
    assert len(calls) == 2           # retried once
    assert float(s) == 0.9           # second attempt's value used


def _fake_clock(monkeypatch, values):
    """Feed ``daemon._time.monotonic`` fixed readings (no real sleeping/waiting)."""
    clock = iter(values)
    real = daemon._time.monotonic
    monkeypatch.setattr(daemon._time, "monotonic", lambda: next(clock, real()))


def test_score_for_skips_retry_when_first_attempt_hung(monkeypatch):
    # A hung scorer already cost a full timeout; retrying doubles that for every scored
    # frame of every tick, so only a fast (connection-refused-style) failure is retried.
    cam_cfg = cfg.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10",
                      "scorer": {"url": "http://x/score", "timeout": 10}}]}).cameras[0]
    calls, slept = [], []
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda *a, **k: calls.append(1) or None)
    monkeypatch.setattr(daemon._time, "sleep", lambda d: slept.append(d))
    _fake_clock(monkeypatch, [0.0, 10.5])       # first attempt ran past the timeout

    assert daemon.score_for(cam_cfg)("/tmp/x.jpg") is None
    assert len(calls) == 1                      # no second full-timeout attempt
    assert slept == []


def test_score_for_logs_retry_after_fast_failure(monkeypatch, caplog):
    cam_cfg = cfg.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10",
                      "scorer": {"url": "http://x/score", "timeout": 10}}]}).cameras[0]
    calls = []
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda *a, **k: calls.append(1) or None)
    monkeypatch.setattr(daemon._time, "sleep", lambda *_: None)
    _fake_clock(monkeypatch, [0.0, 0.2])        # refused instantly -> a blip, retry it

    with caplog.at_level("INFO", logger="tapo_monitor.daemon"):
        assert daemon.score_for(cam_cfg)("/tmp/x.jpg") is None
    assert len(calls) == 2
    assert "scorer retry" in caplog.text        # a flaky scorer stays visible


def test_score_for_returns_none_after_two_failures(monkeypatch):
    cam_cfg = cfg.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10",
                      "scorer": {"url": "http://x/score"}}]}).cameras[0]
    calls = []
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda *a, **k: calls.append(1) or None)
    monkeypatch.setattr(daemon._time, "sleep", lambda *_: None)
    assert daemon.score_for(cam_cfg)("/tmp/x.jpg") is None
    assert len(calls) == 2           # tried twice, then gave up


def test_confirmed_person_sent_even_when_groq_empty(monkeypatch):
    # The 08:49 miss: camera confirmed a person but the (stale) RTSP frame looked empty
    # to Groq, so we dropped a real person. Trust the camera: send anyway.
    assert _run_person_once(monkeypatch, "empty scene") == 1


def test_confirmed_person_sent_with_description(monkeypatch):
    assert _run_person_once(monkeypatch, "a man in a dark coat walking left") == 1


# ── per-type cooldown: motion must not suppress a person; person quiets motion ─

def _two_tick_pass(monkeypatch, first_event, second_event):
    """Run two ticks 5s apart with the same camera; return number of photos sent."""
    from tapo_monitor import monitor as mon
    counter = _CountingNotify()
    monkeypatch.setattr(mon.notify, "send_photo", counter.send_photo)
    monkeypatch.setattr(mon.enrich, "groq_describe", lambda *a, **k: "a man walking")
    app = cfg.load_config_from_dict({
        "alerts": {"cooldown": 120},
        "cameras": [{"name": "a", "host": "203.0.113.10"}],
    })
    state = daemon.MonitorState()
    secrets = {"telegram_token": "t", "telegram_chat": "c", "groq_key": "k"}
    cam = _FakeEventCam([[first_event], [second_event]])

    def snap(cfg):
        return lambda c, e: "/tmp/x.jpg"

    daemon.run_monitor_pass(app, {"a": cam}, state, now=1000, secrets=secrets,
                            snapshot_for=snap, time_str=lambda e: "t")
    daemon.run_monitor_pass(app, {"a": cam}, state, now=1005, secrets=secrets,
                            snapshot_for=snap, time_str=lambda e: "t")
    return counter.photos


def test_motion_alert_does_not_suppress_following_person(monkeypatch):
    # The live leak: a motion alert armed the shared cooldown and ate a real person
    # seconds later. Person must alert regardless of a recent motion alert.
    photos = _two_tick_pass(
        monkeypatch,
        {"start_time": 100, "events_1": 2},        # bare motion -> motion alert
        {"start_time": 200, "events_1": 524288},   # confirmed person 5s later
    )
    assert photos == 2


def test_person_alert_suppresses_following_motion(monkeypatch):
    # No duplicate of the same walk: a person alert quiets motion within the cooldown.
    photos = _two_tick_pass(
        monkeypatch,
        {"start_time": 100, "events_1": 524288},   # confirmed person -> alert
        {"start_time": 200, "events_1": 2},         # motion 5s later (same person)
    )
    assert photos == 1


# ── snapshot retry: a slow Pi's transient RTSP failure must not lose a person ──

def _run_with_snapshots(monkeypatch, snapshot_results):
    """Run one person event; snapshot() yields snapshot_results in order. Returns
    (photos_sent, snapshot_call_count)."""
    from tapo_monitor import monitor as mon
    counter = _CountingNotify()
    monkeypatch.setattr(mon.notify, "send_photo", counter.send_photo)
    monkeypatch.setattr(mon.enrich, "groq_describe", lambda *a, **k: "a man walking")
    calls = {"n": 0}

    def snap(cfg):
        def _s(cam, event):
            i = calls["n"]
            calls["n"] += 1
            return snapshot_results[i] if i < len(snapshot_results) else snapshot_results[-1]
        return _s

    state = daemon.MonitorState()
    secrets = {"telegram_token": "t", "telegram_chat": "c", "groq_key": "k"}
    cam = _FakeEventCam([[{"start_time": 100, "events_1": 524288}]])  # confirmed person
    daemon.run_monitor_pass(_motion_app(), {"a": cam}, state, now=1000, secrets=secrets,
                            snapshot_for=snap, time_str=lambda e: "t")
    return counter.photos, calls["n"]


def test_snapshot_retried_once_then_succeeds(monkeypatch):
    # First RTSP grab fails (None), retry succeeds -> person still reaches Telegram.
    photos, attempts = _run_with_snapshots(monkeypatch, [None, "/tmp/x.jpg"])
    assert photos == 1
    assert attempts == 2  # failed once, retried once


def test_snapshot_failure_after_retry_drops(monkeypatch):
    # Both attempts fail -> drop (no infinite retry), exactly two attempts.
    photos, attempts = _run_with_snapshots(monkeypatch, [None, None])
    assert photos == 0
    assert attempts == 2


# ── _default_snapshot builds the URL from config, not the cam object ──────────

def test_default_snapshot_uses_config_rtsp_credentials(monkeypatch):
    monkeypatch.setenv("CAM_RTSP_USER", "rtspadmin")
    monkeypatch.setenv("CAM_RTSP_PASSWORD", "rtsppw")
    camcfg = _cam(
        host="192.0.2.50",
        rtsp_user_env="CAM_RTSP_USER",
        rtsp_password_env="CAM_RTSP_PASSWORD",
        rtsp_port=8554,
        rtsp_stream="stream2",
    )
    captured = {}

    def fake_capture(url, **kwargs):
        captured["url"] = url
        return "/tmp/snap.jpg"

    monkeypatch.setattr(daemon.snapshot, "capture_rtsp", fake_capture)
    snap = daemon._default_snapshot(camcfg)
    # cam object has NO user/password/host attributes — must not be relied upon.
    result = snap(object(), {"start_time": 1})
    assert result == "/tmp/snap.jpg"
    assert captured["url"] == "rtsp://rtspadmin:rtsppw@192.0.2.50:8554/stream2"


def test_default_snapshot_empty_creds_when_env_missing(monkeypatch):
    monkeypatch.delenv("MISSING_RTSP_USER", raising=False)
    monkeypatch.delenv("MISSING_RTSP_PW", raising=False)
    camcfg = _cam(
        host="192.0.2.51",
        rtsp_user_env="MISSING_RTSP_USER",
        rtsp_password_env="MISSING_RTSP_PW",
    )
    captured = {}
    monkeypatch.setattr(daemon.snapshot, "capture_rtsp",
                        lambda url, **kwargs: captured.setdefault("url", url))
    snap = daemon._default_snapshot(camcfg)
    snap(object(), {"start_time": 1})
    # defaults: port 554, stream1; empty credentials
    assert captured["url"] == "rtsp://:@192.0.2.51:554/stream1"


def test_default_snapshot_does_not_use_recorder_fallback_by_default(monkeypatch):
    camcfg = _cam(host="192.0.2.52")
    called = {"recorder": False}
    monkeypatch.setattr(daemon.snapshot, "capture_rtsp", lambda url, **kwargs: None)

    def fake_latest(*args, **kwargs):
        called["recorder"] = True
        return "/tmp/rec.jpg"

    monkeypatch.setattr(daemon.snapshot, "latest_recording_frame", fake_latest)

    assert daemon._default_snapshot(camcfg)(object(), {"start_time": 1}) is None
    assert called["recorder"] is False


def test_default_snapshot_uses_recorder_fallback_when_enabled(monkeypatch):
    camcfg = _cam(host="192.0.2.52")
    monkeypatch.setattr(daemon.snapshot, "capture_rtsp", lambda url, **kwargs: None)
    monkeypatch.setattr(
        daemon.snapshot, "latest_recording_frame", lambda host, **kwargs: f"/tmp/{host}.jpg"
    )

    snap = daemon._default_snapshot(camcfg, recorder_fallback=True)

    assert snap(object(), {"start_time": 1}) == "/tmp/192.0.2.52.jpg"


# ── alert_gate: module-level cooldown helper ──────────────────────────────────

def test_alert_gate_confirmed_gated_only_by_confirmed():
    state = daemon.MonitorState()
    can, on = daemon.alert_gate(state, "a", cooldown=120, now=1000)
    assert can("person") is True          # nothing sent yet
    on("person")                          # records confirmed at now=1000
    can2, _ = daemon.alert_gate(state, "a", cooldown=120, now=1050)
    assert can2("person") is False        # within cooldown of a confirmed alert


def test_alert_gate_gates_delayed_same_event_burst_by_camera_time():
    state = daemon.MonitorState()
    can, on = daemon.alert_gate(state, "a", cooldown=120, now=1000)
    first = {"start_time": 1783598881}
    assert can("person", first) is True
    on("person", first)

    # Tapo may emit another person event one second later but the daemon only sees it
    # minutes later after SD work. It is still the same camera-side passage.
    can2, _ = daemon.alert_gate(state, "a", cooldown=120, now=1300)
    assert can2("person", {"start_time": 1783598889}) is False


def test_alert_gate_allows_later_camera_event_after_event_cooldown():
    state = daemon.MonitorState()
    can, on = daemon.alert_gate(state, "a", cooldown=120, now=1000)
    first = {"start_time": 1783598881}
    on("person", first)

    can2, _ = daemon.alert_gate(state, "a", cooldown=120, now=1300)
    assert can2("person", {"start_time": 1783599244}) is True


def test_alert_gate_late_person_event_of_a_passage_a_motion_photo_already_showed():
    # Seen on a C560WS: a motion event at 11:15:04 was alerted by the sampler with a 0.91
    # person photo; the camera reported the AI person event of the same walk (11:15:05)
    # only 549 s later, and its card photo went out ten minutes after the first.
    state = daemon.MonitorState()
    _, on = daemon.alert_gate(state, "a", cooldown=120, now=1000)
    on("motion", {"start_time": 1792055704}, score=0.91, threshold=0.35)
    can, _ = daemon.alert_gate(state, "a", cooldown=120, now=1600)
    assert can("person", {"start_time": 1792055705}) is False
    assert can("person", {"start_time": 1792056400}) is True     # a later passage


def test_alert_gate_motion_photo_of_nobody_does_not_block_the_late_person():
    state = daemon.MonitorState()
    _, on = daemon.alert_gate(state, "a", cooldown=120, now=1000)
    on("motion", {"start_time": 1792055704}, score=0.10, threshold=0.35)
    can, _ = daemon.alert_gate(state, "a", cooldown=120, now=1600)
    assert can("person", {"start_time": 1792055705}) is True     # the card may upgrade it


def test_alert_gate_unscored_motion_photo_does_not_block_the_late_person():
    state = daemon.MonitorState()
    _, on = daemon.alert_gate(state, "a", cooldown=120, now=1000)
    on("motion", {"start_time": 1792055704})
    can, _ = daemon.alert_gate(state, "a", cooldown=120, now=1600)
    assert can("person", {"start_time": 1792055705}) is True


def test_alert_gate_motion_does_not_block_person():
    state = daemon.MonitorState()
    _, on = daemon.alert_gate(state, "a", cooldown=120, now=1000)
    on("motion")                          # a motion alert at now=1000
    can, _ = daemon.alert_gate(state, "a", cooldown=120, now=1050)
    assert can("person") is True          # motion never silences a person
    assert can("motion") is False         # but motion silences motion


# ── pan_limit (soft PTZ bound) ────────────────────────────────────────────────

def _raw_cam_dict():
    return {"name": "camera-a", "host": "203.0.113.10", "pan_limit": {
        "enabled": True, "margin": 0.01, "poll_interval": 6,
        "onvif_user_env": "U", "onvif_password_env": "P"}}


def _patch_panlimit(monkeypatch, pan_x, gotos):
    monkeypatch.setattr(daemon.panlimit, "build_ptz", lambda *a, **k: ("PTZ", "tok"))
    monkeypatch.setattr(daemon.panlimit, "read_preset_bounds",
                        lambda ptz, tok: (0.39, "1", 0.61, "3"))
    monkeypatch.setattr(daemon.panlimit, "read_pan_x", lambda ptz, tok: pan_x)
    monkeypatch.setattr(daemon.panlimit, "goto_preset",
                        lambda ptz, tok, target: gotos.append(target))


def test_pan_guard_recalls_when_past_right_bound(monkeypatch):
    app = cfg.load_config_from_dict({"cameras": [_raw_cam_dict()]})
    gotos = []
    _patch_panlimit(monkeypatch, pan_x=0.63, gotos=gotos)   # past the wall
    state = daemon.MonitorState()
    daemon._pan_guard_pass(app, {}, state, now=100, secrets={}, night=True)
    assert gotos == ["3"]                                    # recalled to Maximalne


def test_pan_guard_noop_within_bounds(monkeypatch):
    app = cfg.load_config_from_dict({"cameras": [_raw_cam_dict()]})
    gotos = []
    _patch_panlimit(monkeypatch, pan_x=0.58, gotos=gotos)   # mid-range
    state = daemon.MonitorState()
    daemon._pan_guard_pass(app, {}, state, now=100, secrets={}, night=True)
    assert gotos == []


def _tilt_cam_dict(**pan_limit):
    d = _raw_cam_dict()
    d["pan_limit"].update({"tilt": True, "tilt_min": -1.0, "tilt_max": -0.6})
    d["pan_limit"].update(pan_limit)
    return d


def _patch_tilt(monkeypatch, pan_x, tilt_y, gotos, reads=None):
    monkeypatch.setattr(daemon.panlimit, "build_ptz", lambda *a, **k: ("PTZ", "tok"))
    monkeypatch.setattr(daemon.panlimit, "read_preset_bounds",
                        lambda ptz, tok: (0.39, "1", 0.61, "3"))
    monkeypatch.setattr(daemon.panlimit, "read_preset_tilt_bounds",
                        lambda ptz, tok, low, high: (-1.0, "1", -0.87, "4"))
    monkeypatch.setattr(daemon.panlimit, "read_pan_x", lambda ptz, tok: pan_x)

    def _tilt(ptz, tok):
        if reads is not None:
            reads.append("tilt")
        return tilt_y

    monkeypatch.setattr(daemon.panlimit, "read_tilt_y", _tilt)
    monkeypatch.setattr(daemon.panlimit, "goto_preset",
                        lambda ptz, tok, target: gotos.append(target))


def test_pan_guard_recalls_when_tilt_leaves_its_bound(monkeypatch):
    # pan_limit only ever clamped pan, so a camera auto-tracking upward was corrected by
    # nothing but the night preset. Observed tilt -0.7067 on a camera whose working
    # presets sit at -0.87 and below.
    app = cfg.load_config_from_dict({"cameras": [_tilt_cam_dict()]})
    gotos = []
    _patch_tilt(monkeypatch, pan_x=0.50, tilt_y=-0.7067, gotos=gotos)
    daemon._pan_guard_pass(app, {}, daemon.MonitorState(), now=100, secrets={}, night=True)
    assert gotos == ["4"]


def test_pan_guard_leaves_tilt_alone_within_its_bound(monkeypatch):
    app = cfg.load_config_from_dict({"cameras": [_tilt_cam_dict()]})
    gotos = []
    _patch_tilt(monkeypatch, pan_x=0.50, tilt_y=-0.95, gotos=gotos)
    daemon._pan_guard_pass(app, {}, daemon.MonitorState(), now=100, secrets={}, night=True)
    assert gotos == []


def test_pan_guard_does_not_read_tilt_when_pan_is_already_out(monkeypatch):
    # A preset sets both axes, so the pan recall fixes tilt too; reading it would only
    # cost another ONVIF round trip on a camera that is about to move anyway.
    app = cfg.load_config_from_dict({"cameras": [_tilt_cam_dict()]})
    gotos, reads = [], []
    _patch_tilt(monkeypatch, pan_x=0.99, tilt_y=-0.7067, gotos=gotos, reads=reads)
    daemon._pan_guard_pass(app, {}, daemon.MonitorState(), now=100, secrets={}, night=True)
    assert gotos == ["3"] and reads == []


def test_pan_guard_never_reads_tilt_when_tilt_is_off(monkeypatch):
    d = _raw_cam_dict()                                   # tilt defaults to off
    app = cfg.load_config_from_dict({"cameras": [d]})
    gotos, reads = [], []
    _patch_tilt(monkeypatch, pan_x=0.50, tilt_y=0.99, gotos=gotos, reads=reads)
    daemon._pan_guard_pass(app, {}, daemon.MonitorState(), now=100, secrets={}, night=True)
    assert gotos == [] and reads == []


def test_pan_guard_throttles_by_poll_interval(monkeypatch):
    app = cfg.load_config_from_dict({"cameras": [_raw_cam_dict()]})
    calls = []
    monkeypatch.setattr(daemon.panlimit, "build_ptz", lambda *a, **k: ("PTZ", "tok"))
    monkeypatch.setattr(daemon.panlimit, "read_preset_bounds",
                        lambda ptz, tok: (0.39, "1", 0.61, "3"))
    monkeypatch.setattr(daemon.panlimit, "read_pan_x",
                        lambda ptz, tok: calls.append(1) or 0.58)
    monkeypatch.setattr(daemon.panlimit, "goto_preset", lambda *a: None)
    state = daemon.MonitorState()
    daemon._pan_guard_pass(app, {}, state, now=100, secrets={}, night=True)
    daemon._pan_guard_pass(app, {}, state, now=103, secrets={}, night=True)  # within 6s
    daemon._pan_guard_pass(app, {}, state, now=107, secrets={}, night=True)  # past 6s
    assert len(calls) == 2


def test_pan_guard_disabled_does_nothing(monkeypatch):
    app = cfg.load_config_from_dict({"cameras": [{"name": "c", "host": "203.0.113.10"}]})
    monkeypatch.setattr(daemon.panlimit, "build_ptz",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("should not build")))
    daemon._pan_guard_pass(app, {}, daemon.MonitorState(), now=1, secrets={}, night=True)


def test_pan_guard_recall_stamps_recall_time(monkeypatch):
    # The sampler's hold-rescue needs to know *when* this camera was last recalled; the
    # stamp shares the tick's wall-clock `now`, so the two are directly comparable.
    app = cfg.load_config_from_dict({"cameras": [_raw_cam_dict()]})
    _patch_panlimit(monkeypatch, pan_x=0.63, gotos=[])
    state = daemon.MonitorState()
    daemon._pan_guard_pass(app, {}, state, now=100, secrets={}, night=True)
    assert state.pan_limit_recall_at["camera-a"] == 100


def test_pan_guard_within_bounds_stamps_nothing(monkeypatch):
    app = cfg.load_config_from_dict({"cameras": [_raw_cam_dict()]})
    _patch_panlimit(monkeypatch, pan_x=0.58, gotos=[])
    state = daemon.MonitorState()
    daemon._pan_guard_pass(app, {}, state, now=100, secrets={}, night=True)
    assert state.pan_limit_recall_at == {}


def test_pan_guard_recall_archives_evidence_before_moving(monkeypatch, tmp_path):
    # The out-of-bounds view IS the evidence — after the recall it is gone — so the grab
    # must happen before goto_preset, and land outside the review log (the digest reads
    # that dir; twenty guard frames a night must not flood it).
    monkeypatch.setenv("TAPO_REVIEW_LOG_DIR", str(tmp_path / "review-log"))
    app = cfg.load_config_from_dict({"cameras": [_raw_cam_dict()]})
    calls = []

    def fake_capture(url, out_dir="/tmp", timeout=15, rotate=0, scale=True, **k):
        calls.append("grab")
        frame = tmp_path / "snap.jpg"
        frame.write_bytes(b"\xff\xd8EVIDENCE")
        return str(frame)

    monkeypatch.setattr(daemon.snapshot, "capture_rtsp", fake_capture)
    monkeypatch.setattr(daemon.panlimit, "build_ptz", lambda *a, **k: ("PTZ", "tok"))
    monkeypatch.setattr(daemon.panlimit, "read_preset_bounds",
                        lambda ptz, tok: (0.39, "1", 0.61, "3"))
    monkeypatch.setattr(daemon.panlimit, "read_pan_x", lambda ptz, tok: 0.63)
    monkeypatch.setattr(daemon.panlimit, "goto_preset",
                        lambda ptz, tok, target: calls.append(target))

    daemon._pan_guard_pass(app, {}, daemon.MonitorState(), now=100, secrets={}, night=True)

    assert calls == ["grab", "3"]
    saved = list((tmp_path / "panlimit-log").glob("panlimit_camera-a_pan+0.6300_*.jpg"))
    assert len(saved) == 1
    assert saved[0].read_bytes() == b"\xff\xd8EVIDENCE"


def test_pan_guard_evidence_failure_never_blocks_recall(monkeypatch, tmp_path):
    monkeypatch.setenv("TAPO_REVIEW_LOG_DIR", str(tmp_path / "review-log"))
    app = cfg.load_config_from_dict({"cameras": [_raw_cam_dict()]})
    gotos = []
    _patch_panlimit(monkeypatch, pan_x=0.63, gotos=gotos)

    def broken_capture(*a, **k):
        raise RuntimeError("rtsp timeout")

    monkeypatch.setattr(daemon.snapshot, "capture_rtsp", broken_capture)
    state = daemon.MonitorState()
    daemon._pan_guard_pass(app, {}, state, now=100, secrets={}, night=True)
    assert gotos == ["3"]
    assert state.pan_limit_recall_at["camera-a"] == 100
    assert "ptz" in state.pan_guard["camera-a"]   # not treated as an ONVIF failure


def _budget_app(monkeypatch, tmp_path, budget):
    monkeypatch.setenv("TAPO_REVIEW_LOG_DIR", str(tmp_path / "review-log"))
    raw = _raw_cam_dict()
    raw["pan_limit"]["evidence_budget"] = budget
    return cfg.load_config_from_dict({"cameras": [raw]})


def _frame_file(tmp_path, name="snap.jpg"):
    frame = tmp_path / name
    frame.write_bytes(b"\xff\xd8EVIDENCE")
    return frame


def _wait_for_grabs_to_finish():
    deadline = time.monotonic() + 5
    while daemon._panlimit_grabs and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not daemon._panlimit_grabs


def test_pan_guard_without_budget_grabs_on_the_guard_thread(monkeypatch, tmp_path):
    monkeypatch.setenv("TAPO_REVIEW_LOG_DIR", str(tmp_path / "review-log"))
    app = cfg.load_config_from_dict({"cameras": [_raw_cam_dict()]})
    assert app.cameras[0].pan_limit.evidence_budget is None
    threads = []

    def capture(*a, **k):
        threads.append(threading.current_thread())
        return str(_frame_file(tmp_path))

    monkeypatch.setattr(daemon.snapshot, "capture_rtsp", capture)
    _patch_panlimit(monkeypatch, pan_x=0.63, gotos=[])
    daemon._pan_guard_pass(app, {}, daemon.MonitorState(), now=100, secrets={}, night=True)
    assert threads == [threading.current_thread()]


def test_pan_guard_budget_keeps_a_grab_that_finishes_in_time(monkeypatch, tmp_path):
    app = _budget_app(monkeypatch, tmp_path, 5)
    calls = []

    def capture(*a, **k):
        calls.append("grab")
        return str(_frame_file(tmp_path))

    monkeypatch.setattr(daemon.snapshot, "capture_rtsp", capture)
    _patch_panlimit(monkeypatch, pan_x=0.63, gotos=calls)
    daemon._pan_guard_pass(app, {}, daemon.MonitorState(), now=100, secrets={}, night=True)
    assert calls == ["grab", "3"]
    assert len(list((tmp_path / "panlimit-log").glob("panlimit_camera-a_*.jpg"))) == 1
    _wait_for_grabs_to_finish()


def test_pan_guard_budget_recalls_past_a_hung_grab_and_drops_the_late_frame(monkeypatch, tmp_path):
    # A frame that arrives after the recall shows the swing back, not the out-of-bounds
    # view, so it must not land in the log looking like evidence.
    app = _budget_app(monkeypatch, tmp_path, 0.05)
    release = threading.Event()
    frame = _frame_file(tmp_path)

    def capture(*a, **k):
        assert release.wait(5)
        return str(frame)

    gotos = []
    monkeypatch.setattr(daemon.snapshot, "capture_rtsp", capture)
    _patch_panlimit(monkeypatch, pan_x=0.63, gotos=gotos)
    state = daemon.MonitorState()
    daemon._pan_guard_pass(app, {}, state, now=100, secrets={}, night=True)
    assert gotos == ["3"]                     # the grab is still hanging here
    assert state.pan_limit_recall_at["camera-a"] == 100
    release.set()
    _wait_for_grabs_to_finish()
    assert not list((tmp_path / "panlimit-log").glob("*.jpg"))
    assert not frame.exists()                 # the late capture's temp file is removed


def test_pan_guard_budget_failed_grab_does_not_cost_the_recall(monkeypatch, tmp_path):
    app = _budget_app(monkeypatch, tmp_path, 5)
    gotos = []

    def broken(*a, **k):
        raise RuntimeError("rtsp timeout")

    monkeypatch.setattr(daemon.snapshot, "capture_rtsp", broken)
    _patch_panlimit(monkeypatch, pan_x=0.63, gotos=gotos)
    daemon._pan_guard_pass(app, {}, daemon.MonitorState(), now=100, secrets={}, night=True)
    assert gotos == ["3"]
    _wait_for_grabs_to_finish()


def test_pan_guard_budget_never_stacks_grabs_for_one_camera(monkeypatch, tmp_path):
    app = _budget_app(monkeypatch, tmp_path, 0.05)
    release = threading.Event()
    grabs = []

    def capture(*a, **k):
        grabs.append("grab")
        assert release.wait(5)
        return str(_frame_file(tmp_path))

    monkeypatch.setattr(daemon.snapshot, "capture_rtsp", capture)
    cam = app.cameras[0]
    for now in (100, 104):
        daemon._archive_panlimit_frame_bounded(cam, "pan", 0.63, now=now, budget=0.05)
    assert grabs == ["grab"]
    release.set()
    _wait_for_grabs_to_finish()


def _recall_order_app(monkeypatch, tmp_path, **pan_limit):
    monkeypatch.setenv("TAPO_REVIEW_LOG_DIR", str(tmp_path / "review-log"))
    raw = _raw_cam_dict()
    raw["pan_limit"].update(pan_limit)
    return cfg.load_config_from_dict({"cameras": [raw]})


def _slow_capture(tmp_path, calls, clock, seconds=3.0):
    """A grab that costs ``seconds`` on a fake clock, like a real RTSP keyframe wait."""
    def capture(*a, **k):
        calls.append("grab")
        clock[0] += seconds
        return str(_frame_file(tmp_path))
    return capture


def _clocked_gotos(calls, clock, sent_at):
    def goto(ptz, tok, target):
        calls.append(target)
        sent_at.append(clock[0])
    return goto


@pytest.mark.parametrize("extra", [{}, {"recall_evidence": True},
                                   {"recall_evidence": True, "evidence_budget": 5}])
def test_pan_guard_default_grabs_the_frame_before_the_recall(monkeypatch, tmp_path, extra):
    app = _recall_order_app(monkeypatch, tmp_path, **extra)
    calls, clock, sent_at = [], [0.0], []
    monkeypatch.setattr(daemon.snapshot, "capture_rtsp", _slow_capture(tmp_path, calls, clock))
    _patch_panlimit(monkeypatch, pan_x=0.63, gotos=[])
    monkeypatch.setattr(daemon.panlimit, "goto_preset", _clocked_gotos(calls, clock, sent_at))
    daemon._pan_guard_pass(app, {}, daemon.MonitorState(), now=100, secrets={}, night=True)
    assert calls == ["grab", "3"]
    assert sent_at == [3.0]                   # the recall waited for the grab
    _wait_for_grabs_to_finish()


@pytest.mark.parametrize("extra", [{}, {"tilt": True, "tilt_min": -1.0, "tilt_max": -0.6}])
def test_pan_guard_recall_first_sends_goto_preset_without_any_grab(monkeypatch, tmp_path,
                                                                   extra):
    # Opt-out: the 3 s grab is gone from in front of GotoPreset, and no frame is taken
    # after the recall either, since that would show the swing back.
    app = _recall_order_app(monkeypatch, tmp_path, recall_evidence=False, **extra)
    calls, clock, sent_at = [], [0.0], []
    monkeypatch.setattr(daemon.snapshot, "capture_rtsp", _slow_capture(tmp_path, calls, clock))
    _patch_panlimit(monkeypatch, pan_x=0.63, gotos=[])
    monkeypatch.setattr(daemon.panlimit, "read_preset_tilt_bounds",
                        lambda ptz, tok, low, high: (-1.0, "1", -0.87, "4"))
    monkeypatch.setattr(daemon.panlimit, "goto_preset", _clocked_gotos(calls, clock, sent_at))
    state = daemon.MonitorState()
    daemon._pan_guard_pass(app, {}, state, now=100, secrets={}, night=True)
    assert calls == ["3"]
    assert sent_at == [0.0]
    assert state.pan_limit_recall_at["camera-a"] == 100
    assert state.pan_limit_out_of_bounds["camera-a"]          # sampler window still recorded
    assert not daemon._panlimit_grabs
    assert not list((tmp_path / "panlimit-log").glob("*.jpg"))


def test_pan_guard_recall_first_keeps_the_parked_lens_refusal(monkeypatch, tmp_path):
    app = _recall_order_app(monkeypatch, tmp_path, recall_evidence=False)
    calls = []
    monkeypatch.setattr(daemon.snapshot, "capture_rtsp",
                        lambda *a, **k: calls.append("grab"))
    _patch_panlimit(monkeypatch, pan_x=0.63, gotos=[])

    def refused(ptz, tok, target):
        calls.append(target)
        raise RuntimeError("-64324 Privacy mode is ON")

    monkeypatch.setattr(daemon.panlimit, "goto_preset", refused)
    monkeypatch.setattr(daemon.panlimit, "is_motor_refusal", lambda e: True)
    state = daemon.MonitorState()
    daemon._pan_guard_pass(app, {}, state, now=100, secrets={}, night=True)
    assert calls == ["3"]
    assert state.pan_guard["camera-a"]["refused"] == daemon.motion.PRIVACY
    assert "ptz" in state.pan_guard["camera-a"]
    assert "camera-a" not in state.pan_limit_recall_at


def test_pan_guard_stop_mode_ignores_recall_evidence(monkeypatch, tmp_path):
    app = _recall_order_app(monkeypatch, tmp_path, recall_evidence=False, mode="stop",
                            right_preset="3")
    assert app.cameras[0].pan_limit.recall_evidence is False
    monkeypatch.setattr(daemon.panlimit, "build_ptz",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no recall pass")))
    daemon._pan_guard_pass(app, {}, daemon.MonitorState(), now=100, secrets={}, night=True)


def test_pan_guard_budget_survives_a_thread_that_cannot_start(monkeypatch, tmp_path):
    app = _budget_app(monkeypatch, tmp_path, 5)
    gotos = []

    def no_thread(self):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(daemon.threading.Thread, "start", no_thread)
    _patch_panlimit(monkeypatch, pan_x=0.63, gotos=gotos)
    daemon._pan_guard_pass(app, {}, daemon.MonitorState(), now=100, secrets={}, night=True)
    assert gotos == ["3"]
    assert not daemon._panlimit_grabs


def test_pan_guard_skips_grab_without_archive_dir(monkeypatch):
    monkeypatch.delenv("TAPO_REVIEW_LOG_DIR", raising=False)
    monkeypatch.delenv("TAPO_SENT_LOG_DIR", raising=False)
    app = cfg.load_config_from_dict({"cameras": [_raw_cam_dict()]})
    gotos = []
    _patch_panlimit(monkeypatch, pan_x=0.63, gotos=gotos)
    monkeypatch.setattr(daemon.snapshot, "capture_rtsp",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no grab")))
    daemon._pan_guard_pass(app, {}, daemon.MonitorState(), now=100, secrets={}, night=True)
    assert gotos == ["3"]


def _held_guard(monkeypatch, pan_x, gotos, *, autotrack_on=True, hold_grace=None):
    d = _raw_cam_dict()
    d["tracking"] = {"track_hold": 180, "back_time": 180}
    if hold_grace is not None:
        d["pan_limit"]["hold_grace"] = hold_grace
    app = cfg.load_config_from_dict({"cameras": [d]})
    _patch_panlimit(monkeypatch, pan_x=pan_x, gotos=gotos)
    state = daemon.MonitorState()
    state.last_seen["camera-a"] = 95                     # a fresh event re-armed the hold
    state.desired_plans["camera-a"] = daemon.CameraPlan(
        autotrack_on=autotrack_on, rain_parked=False, motion_sensitivity=50,
        smarttrack=(), preset="1")
    return app, state


def test_pan_guard_waits_out_the_hold_grace_before_recalling(monkeypatch):
    # The dwell holds the lens on a subject; the guard used to yank it off within one
    # poll. It now waits hold_grace (20 s) of continuous out-of-bounds before recalling.
    gotos = []
    app, state = _held_guard(monkeypatch, 0.63, gotos)
    daemon._pan_guard_pass(app, {}, state, now=100, secrets={}, night=True)
    daemon._pan_guard_pass(app, {}, state, now=107, secrets={}, night=True)
    daemon._pan_guard_pass(app, {}, state, now=114, secrets={}, night=True)
    assert gotos == []
    assert state.motion_refusals["camera-a"]["pan_limit:hold"] == 3
    daemon._pan_guard_pass(app, {}, state, now=121, secrets={}, night=True)
    assert gotos == ["3"]
    assert state.pan_limit_recall_at["camera-a"] == 121


def test_pan_guard_grace_restarts_when_the_lens_comes_back(monkeypatch):
    positions = iter([0.63, 0.58, 0.63, 0.63])
    gotos = []
    app, state = _held_guard(monkeypatch, 0.63, gotos)
    monkeypatch.setattr(daemon.panlimit, "read_pan_x", lambda ptz, tok: next(positions))
    for now in (100, 107, 114, 121):
        daemon._pan_guard_pass(app, {}, state, now=now, secrets={}, night=True)
    assert gotos == []                           # out since 114 only: 7 s < 20 s


def test_pan_guard_grace_restarts_after_an_onvif_failure(monkeypatch):
    positions = iter([0.63, OSError("onvif timeout"), 0.63, 0.63])

    def read(ptz, tok):
        value = next(positions)
        if isinstance(value, Exception):
            raise value
        return value

    gotos = []
    app, state = _held_guard(monkeypatch, 0.63, gotos)
    monkeypatch.setattr(daemon.panlimit, "read_pan_x", read)
    for now in (100, 107, 114, 121):
        daemon._pan_guard_pass(app, {}, state, now=now, secrets={}, night=True)
    assert gotos == []                           # out since 114 again: 7 s < 20 s


def test_pan_guard_ignores_a_hold_when_the_plan_does_not_track(monkeypatch):
    gotos = []
    app, state = _held_guard(monkeypatch, 0.63, gotos, autotrack_on=False)
    daemon._pan_guard_pass(app, {}, state, now=100, secrets={}, night=True)
    assert gotos == ["3"]


def test_pan_guard_zero_grace_overrides_the_hold_at_once(monkeypatch):
    gotos = []
    app, state = _held_guard(monkeypatch, 0.63, gotos, hold_grace=0)
    daemon._pan_guard_pass(app, {}, state, now=100, secrets={}, night=True)
    assert gotos == ["3"]


def test_pan_guard_recalls_at_once_after_the_hold_expires(monkeypatch):
    gotos = []
    app, state = _held_guard(monkeypatch, 0.63, gotos)
    state.last_seen["camera-a"] = 100 - 181             # last event older than track_hold
    daemon._pan_guard_pass(app, {}, state, now=100, secrets={}, night=True)
    assert gotos == ["3"]


def test_pan_guard_leaves_a_parked_lens_alone(monkeypatch):
    # Privacy mode refuses every motor call; the guard re-sent its recall every
    # poll. It now does not even open ONVIF while the twin reads privacy as on.
    app = cfg.load_config_from_dict({"cameras": [_raw_cam_dict()]})
    monkeypatch.setattr(daemon.panlimit, "build_ptz",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("no ONVIF")))
    state = daemon.MonitorState()
    state.twin_fleet = {"camera-a": {"actual": {"privacy.enabled": True}}}
    daemon._pan_guard_pass(app, {}, state, now=100, secrets={}, night=True)
    daemon._pan_guard_pass(app, {}, state, now=107, secrets={}, night=True)
    assert state.motion_refusals["camera-a"]["pan_limit:privacy"] == 2


def test_scheduled_recall_refusals_are_counted(monkeypatch):
    class Cam:
        def __init__(self):
            self.presets = []

        def __getattr__(self, name):
            return lambda *a, **k: None

        def setPreset(self, preset):
            self.presets.append(preset)

    plan = daemon.CameraPlan(autotrack_on=True, rain_parked=False, motion_sensitivity=50,
                             smarttrack=(), preset="1")
    monkeypatch.setattr(daemon.tracking, "apply_smarttrack", lambda *a, **k: None)
    monkeypatch.setattr(daemon.tracking, "ensure_autotrack", lambda *a, **k: True)
    counters = {}
    cam = Cam()
    daemon.apply_plan(cam, plan, camera="a", hold=True, motion_refusals=counters)
    daemon.apply_plan(cam, plan, camera="a", privacy_on=True, motion_refusals=counters)
    assert cam.presets == []
    assert counters == {"a": {"schedule:hold": 1, "schedule:privacy": 1}}


# ── crop_to_subject (zoom)────────────────────────────────────────────────────

def test_compute_crop_pads_and_centres_on_box():
    # small box (100..140 x, 100..200 y) in a 1000x1000 frame -> padded, min-size crop
    rect = daemon.compute_crop([100, 100, 140, 200], 1000, 1000, pad=0.4, min_frac=0.22)
    x, y, cw, ch = rect
    assert cw >= 220 and ch >= 220               # enforced min 22% of frame
    assert x <= 120 <= x + cw and y <= 150 <= y + ch   # box centre inside the crop
    assert 0 <= x and x + cw <= 1000 and 0 <= y and y + ch <= 1000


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


# ── send_alert_photo (crop goes out, whole scene is archived) ────────────────

def test_send_alert_photo_archives_uncropped_scene(monkeypatch, tmp_path):
    # The zoom is what the user wants in Telegram; the sent log needs the scene, or a
    # false positive on an empty yard is unreviewable — it archives a blurry close-up.
    cam = _cam(crop_to_subject=True, scorer={"url": "http://x/score", "tiles": 2})
    full = tmp_path / "frame.jpg"
    full.write_bytes(b"\xff\xd8WHOLE-SCENE")
    crop = tmp_path / "crop.jpg"
    crop.write_bytes(b"\xff\xd8ZOOM")
    monkeypatch.setattr(daemon, "crop_for_subject", lambda *a, **k: str(crop))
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
    monkeypatch.setattr(daemon, "crop_for_subject",
                        lambda *a, **k: (calls.append(1), str(crop))[1])
    monkeypatch.setattr(daemon.snapshot, "image_width", lambda p: crop_width)
    monkeypatch.setattr(daemon, "_reduced", lambda *a, **k: None)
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
    monkeypatch.setattr(daemon, "_reduced", lambda src, out_dir, run=None, width=None: str(scene))
    monkeypatch.setattr(daemon, "resolve_rtsp_credentials", lambda cfg: ("u", "p"))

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

    monkeypatch.setattr(daemon, "crop_for_subject", fake_crop)
    monkeypatch.setattr(daemon, "_reduced", lambda *a, **k: None)   # crop already narrow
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
    monkeypatch.setattr(daemon, "crop_for_subject", lambda *a, **k: str(crop))
    monkeypatch.setattr(daemon, "_reduced", lambda *a, **k: None)
    monkeypatch.setattr(daemon, "_run_ffmpeg", ffmpeg)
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
    monkeypatch.setattr(daemon, "resolve_rtsp_credentials", lambda cfg: ("u", "p"))

    daemon._default_snapshot(_cam(crop_to_subject=True, crop_from_native=True))(None, None)
    assert seen["scale"] is False


def test_default_snapshot_scales_for_crop_camera_without_native_opt_in(monkeypatch, tmp_path):
    # A native grab is measurably slower on a weak machine (~+0.5s on a Pi Zero, plus a
    # probe and a reduction), so cropping alone must not opt a camera into it.
    seen = {}
    monkeypatch.setattr(daemon.snapshot, "capture_rtsp",
                        lambda url, **kw: seen.update(kw) or str(tmp_path / "f.jpg"))
    monkeypatch.setattr(daemon, "resolve_rtsp_credentials", lambda cfg: ("u", "p"))

    daemon._default_snapshot(_cam(crop_to_subject=True))(None, None)
    assert seen["scale"] is True


def test_default_snapshot_scales_when_not_cropping(monkeypatch, tmp_path):
    # Every other camera keeps paying the cheap downscale at capture, as before.
    seen = {}
    monkeypatch.setattr(daemon.snapshot, "capture_rtsp",
                        lambda url, **kw: seen.update(kw) or str(tmp_path / "f.jpg"))
    monkeypatch.setattr(daemon, "resolve_rtsp_credentials", lambda cfg: ("u", "p"))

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
    monkeypatch.setattr(daemon, "crop_for_subject", lambda *a, **k: str(crop))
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


# ── process_pending_sd ────────────────────────────────────────────────────────

@pytest.mark.parametrize("source", ["sd", "recording"])
def test_pending_dense_start_does_not_overload_a_serial_uplink(monkeypatch, source):
    import threading

    sent = []
    app = cfg.load_config_from_dict({"cameras": [
        {"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
         "snapshot_source": source, "sd_dense_start": True,
         "scorer": {"url": "http://x/score", "threshold": 0.4}}]})
    state = daemon.MonitorState()
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    overlap = threading.Event()
    first_in_flight = threading.Event()
    frames = [f"/f{i}.jpg" for i in range(10)]

    def score(frame):
        # Competing uploads make the opening upload miss its deadline on a slow link.
        if frame == frames[0]:
            first_in_flight.set()
            timed_out = overlap.wait(0.1)
            first_in_flight.clear()
            return None if timed_out else 0.1
        if first_in_flight.is_set():
            overlap.set()
        return 0.9 if frame == frames[-1] else 0.1

    def fetch(c, start, span=None, out_dir=None, on_frame=None, **kw):
        if on_frame:
            for frame in frames:
                on_frame(frame)
        return frames

    monkeypatch.setattr(daemon, "score_for", lambda c: score)
    monkeypatch.setattr(daemon.recclip, "fetch_recording_frames", fetch)
    monkeypatch.setattr(daemon, "_caption_describe", lambda *a, **k: "")
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **kw: sent.append(img) or True)
    daemon.process_pending_sd(
        app, {"a": object()}, state, now=1075,
        secrets={"telegram_token": "t", "telegram_chat": "c", "groq_key": "k"},
        snapshot_for=lambda c: (lambda cam, ev: None), time_str=lambda ev: "T",
        **({"fetch_frames": fetch} if source == "sd" else {}))
    assert sent == [frames[-1]]


def test_pending_unscored_card_photo_is_marked_unverified_and_degraded(monkeypatch):
    # A real outage (no frame of the clip scored) still passes the card photo through, as
    # the sampler does, but it must not read like a confirmed alert on the phone.
    sent, audits = [], []
    app = cfg.load_config_from_dict({"cameras": [
        {"name": "a", "host": "203.0.113.10", "sd_snapshot": True, "snapshot_source": "sd",
         "scorer": {"url": "http://x/score", "threshold": 0.4}}]})
    state = daemon.MonitorState()
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    frames = ["/f0.jpg", "/f1.jpg"]

    def fetch(c, start, span=None, out_dir=None, on_frame=None, **kw):
        return frames

    monkeypatch.setattr(daemon, "score_for", lambda c: (lambda frame: None))
    monkeypatch.setattr(daemon, "_caption_describe", lambda *a, **k: "")
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **kw: sent.append(cap) or True)
    real_audit = daemon.monitor.audit_event
    monkeypatch.setattr(daemon.monitor, "audit_event",
                        lambda cfg_, ev, et, path, action, **kw: audits.append((path, action, kw))
                        or real_audit(cfg_, ev, et, path, action, **kw))
    daemon.process_pending_sd(
        app, {"a": object()}, state, now=1075,
        secrets={"telegram_token": "t", "telegram_chat": "c", "groq_key": "k"},
        snapshot_for=lambda c: (lambda cam, ev: None), time_str=lambda ev: "T",
        fetch_frames=fetch)
    assert len(sent) == 1 and "(unverified)" in sent[0]
    send = [kw for path, action, kw in audits if path == "sd" and action == "send"]
    assert send and send[0].get("extra") == {"degraded": "true"}
    assert send[0].get("reason") == "scorer_unavailable"


@pytest.mark.parametrize("source", ["recording", "sd"])
@pytest.mark.parametrize("parallel", [2, 4])
def test_pending_scoring_honours_the_configured_upload_limit(monkeypatch, source, parallel):
    import threading
    import time

    sent = []
    app = cfg.load_config_from_dict({"cameras": [
        {"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
         "snapshot_source": source, "sd_score_parallel": parallel,
         "scorer": {"url": "http://x/score", "threshold": 0.4}}]})
    state = daemon.MonitorState()
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    frames = [f"/f{i}.jpg" for i in range(8)]
    barrier = threading.Barrier(parallel, timeout=5)
    lock = threading.Lock()
    active = peak = 0

    def score(frame):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        barrier.wait()
        time.sleep(0.01)
        with lock:
            active -= 1
        return 0.9 if frame == frames[-1] else 0.1

    def fetch(c, start, span=None, out_dir=None, on_frame=None, **kw):
        if on_frame:
            for frame in frames:
                on_frame(frame)
        return frames

    monkeypatch.setattr(daemon, "score_for", lambda c: score)
    monkeypatch.setattr(daemon.recclip, "fetch_recording_frames", fetch)
    monkeypatch.setattr(daemon, "_caption_describe", lambda *a, **k: "")
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **kw: sent.append(img) or True)
    daemon.process_pending_sd(
        app, {"a": object()}, state, now=1075,
        secrets={"telegram_token": "t", "telegram_chat": "c", "groq_key": "k"},
        snapshot_for=lambda c: (lambda cam, ev: None), time_str=lambda ev: "T",
        **({"fetch_frames": fetch} if source == "sd" else {}))
    assert (sent, peak) == ([frames[-1]], parallel)


@pytest.mark.parametrize("source", ["recording", "sd"])
def test_pending_recording_source_sends_sharpest(monkeypatch, source):
    # A recording-source camera: process_pending_sd must route through
    # _select_recording_frame (score all, pick sharpest above threshold) and send it,
    # including the camera-SD path, which previously stopped at the first hit.
    sent = []
    app = cfg.load_config_from_dict({"groq": {}, "cameras": [
        {"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
         "snapshot_source": source,
         "scorer": {"url": "http://x/score", "threshold": 0.4}}]})
    state = daemon.MonitorState()
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    scores = {"/f0.jpg": 0.2, "/f1.jpg": 0.9, "/f2.jpg": 0.7}
    blur = {"/f1.jpg": 8.0, "/f2.jpg": 3.0}          # f2 sharper than the higher-scoring f1
    monkeypatch.setattr(daemon, "score_for", lambda cfg_: (lambda f: scores[f]))
    monkeypatch.setattr(daemon.recclip, "blur_score", lambda f: blur[f])
    monkeypatch.setattr(daemon, "_caption_describe", lambda *a, **k: "")
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(img) or True)
    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c", "face_names": {}}
    daemon.process_pending_sd(
        app, {"a": object()}, state, now=1075, secrets=secrets,
        snapshot_for=lambda cfg_: (lambda cam, ev: None), time_str=lambda ev: "T",
        fetch_frames=lambda c, s, span=None, out_dir=None: ["/f0.jpg", "/f1.jpg", "/f2.jpg"])
    assert sent == ["/f2.jpg"]


@pytest.mark.parametrize("source", ["recording", "sd"])
def test_pending_largest_pick_sends_the_bigger_subject_from_a_dense_start(monkeypatch,
                                                                            source):
    # sd_frame_pick: largest (dense start follows it): the fetch is asked for the dense
    # opening frames, and the frame with the biggest person box within the blur guard
    # goes out instead of the sharpest, smaller one.
    sent, fetches = [], []
    app = cfg.load_config_from_dict({"groq": {}, "cameras": [
        {"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
         "snapshot_source": source, "sd_frame_pick": "largest",
         "scorer": {"url": "http://x/score", "threshold": 0.3}}]})
    state = daemon.MonitorState()
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    scores = {"/f00.jpg": 0.05, "/f04.jpg": 0.86, "/f06.jpg": 0.86, "/f10.jpg": 0.71}
    boxes = {"/f04.jpg": [1074, 311, 1115, 421], "/f06.jpg": [1026, 270, 1070, 364],
             "/f10.jpg": [1020, 290, 1047, 357]}
    blur = {"/f04.jpg": 0.260, "/f06.jpg": 0.112, "/f10.jpg": 0.104}
    def score(frame):
        if frame in boxes:
            score.boxes[frame] = boxes[frame]
        return scores[frame]
    score.boxes = {}
    def fetch(c, s, span=None, out_dir=None, **kw):
        fetches.append(kw.get("dense"))
        return list(scores)
    monkeypatch.setattr(daemon, "score_for", lambda cfg_: score)
    monkeypatch.setattr(daemon.recclip, "blur_score", lambda f, box=None: blur[f])
    monkeypatch.setattr(daemon, "_caption_describe", lambda *a, **k: "")
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(img) or True)
    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c", "face_names": {}}
    daemon.process_pending_sd(
        app, {"a": object()}, state, now=1075, secrets=secrets,
        snapshot_for=lambda cfg_: (lambda cam, ev: None), time_str=lambda ev: "T",
        fetch_frames=fetch)
    assert fetches == [(daemon.sdclip.DENSE_START_SECONDS, daemon.sdclip.DENSE_START_EVERY)]
    assert sent == ["/f04.jpg"]       # "sharpest" would send the far-away /f10.jpg


def test_pending_default_pick_asks_for_no_dense_frames(monkeypatch):
    fetches = []
    app, state, Cam, secrets = _recording_followup(monkeypatch)
    def fetch_frames(cfg_, start_time, span=None, out_dir=None, **kw):
        fetches.append(kw)
        return []
    daemon.process_pending_sd(app, {"a": Cam()}, state, now=state.pending_sd[0]["due_at"],
                              secrets=secrets, snapshot_for=lambda _cfg: (lambda cam, ev: None),
                              time_str=lambda ev: "T", fetch_frames=fetch_frames)
    assert fetches == [{}]


def test_dense_start_only_for_the_window_that_starts_at_the_event(monkeypatch):
    # The early look reads the event's opening seconds densely; the rest of the window,
    # read after an empty early look, starts 24 s in and keeps the normal spacing.
    app, state, Cam, secrets = _recording_followup(monkeypatch)
    app.cameras[0].sd_dense_start = True
    calls = []
    def fetch_frames(cfg_, start_time, span=None, out_dir=None, **kw):
        calls.append((start_time, kw.get("dense")))
        return []
    run = lambda now: daemon.process_pending_sd(  # noqa: E731
        app, {"a": Cam()}, state, now=now, secrets=secrets,
        snapshot_for=lambda _cfg: (lambda cam, ev: None), time_str=lambda ev: "T",
        fetch_frames=fetch_frames)
    run(state.pending_sd[0]["due_at"])
    run(state.pending_sd[0]["due_at"])
    dense = (daemon.sdclip.DENSE_START_SECONDS, daemon.sdclip.DENSE_START_EVERY)
    assert calls == [(500, dense), (500 + daemon.recclip.RECORDING_EARLY_SPAN, None)]




def _recording_followup(monkeypatch, source="recording", **cam_extra):
    # A confirmed person whose live frame is empty, on a camera that reads the local
    # recording (or the SD card): the follow-up is queued by the real live pass.
    monkeypatch.setattr(daemon.notify, "send_photo", lambda *a, **k: True)
    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "empty scene")
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
                                  "snapshot_source": source, "sd_span_cap": 120,
                                  **cam_extra}]})
    state = daemon.MonitorState()

    class Cam:
        def getEvents(self):
            return [{"start_time": 500, "end_time": 640,
                     "events_1": 524290, "alarm_type": 2}]

    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c", "face_names": {}}
    daemon.run_monitor_pass(app, {"a": Cam()}, state, now=2000, secrets=secrets,
                            snapshot_for=lambda _cfg: (lambda cam, ev: "/tmp/live.jpg"),
                            time_str=lambda ev: "T")
    return app, state, Cam, secrets


def test_recording_followup_takes_an_early_look_at_the_opening_seconds(monkeypatch):
    _, state, _, _ = _recording_followup(monkeypatch)
    entry = state.pending_sd[0]
    assert entry["span"] == daemon.recclip.RECORDING_EARLY_SPAN
    assert entry["rest_span"] == 120
    assert entry["due_at"] == 500 + daemon.recclip.fresh_delay(
        daemon.recclip.RECORDING_EARLY_SPAN)


def test_recording_defaults_keep_todays_early_look(monkeypatch):
    app, state, _, _ = _recording_followup(monkeypatch)
    camera = app.cameras[0]
    assert (camera.recording_early_span, camera.recording_ready_margin) == (24, 15)
    entry = state.pending_sd[0]
    assert (entry["span"], entry["rest_span"], entry["due_at"]) == (24, 120, 500 + 24 + 15)


def test_recording_early_span_and_margin_keys_are_used(monkeypatch):
    app, state, Cam, secrets = _recording_followup(
        monkeypatch, recording_early_span=12, recording_ready_margin=8)
    entry = state.pending_sd[0]
    assert (entry["span"], entry["rest_span"], entry["due_at"]) == (12, 120, 500 + 12 + 8)
    calls = []
    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        calls.append((start_time, span))
        return []
    daemon.process_pending_sd(app, {"a": Cam()}, state, now=entry["due_at"], secrets=secrets,
                              snapshot_for=lambda _cfg: (lambda cam, ev: None),
                              time_str=lambda ev: "T", fetch_frames=fetch_frames)
    # The rest of the window is read after the configured margin, from where the look ended.
    assert calls == [(500, 12)]
    assert (state.pending_sd[0]["offset"], state.pending_sd[0]["due_at"]) == (12, 500 + 120 + 8)


def test_recording_early_span_and_margin_are_validated():
    base = {"name": "a", "host": "203.0.113.10"}
    for key, ok, bad in (("recording_early_span", (6, 60), (5, 61, "x", True, 12.5)),
                         ("recording_ready_margin", (5, 60), (4, 61, "x", True, 7.5))):
        for value in ok:
            camera = cfg.load_config_from_dict({"cameras": [{**base, key: value}]}).cameras[0]
            assert getattr(camera, key) == value
        for value in bad:
            with pytest.raises(cfg.ConfigError, match=key):
                cfg.load_config_from_dict({"cameras": [{**base, key: value}]})


def test_frame_selection_log_names_the_offset_from_the_event_start(caplog):
    cam = _cam(sd_snapshot=True, snapshot_source="recording",
               scorer={"url": "http://x/score", "threshold": 0.4})
    def pick(event, frame):
        caplog.clear()
        with caplog.at_level("INFO"):
            daemon._select_recording_frame(
                cam, event=event, etype="person", frames=[frame],
                score=lambda f: 0.9, blur_score=lambda f: 5.0)
        return caplog.text
    assert "offset=12.0" in pick({"start_time": 1000}, "rec_1000_at1012.jpg")
    assert "offset=n/a" in pick({"start_time": 1000}, "f0.jpg")
    assert "offset=n/a" in pick({}, "rec_1000_at1012.jpg")


def test_sd_card_followup_keeps_one_window(monkeypatch):
    # The SD card is a slow download behind pytapo's freshness guard: no second read.
    _, state, _, _ = _recording_followup(monkeypatch, source="sd")
    entry = state.pending_sd[0]
    assert entry["span"] == 120 and "rest_span" not in entry
    assert entry["due_at"] == 500 + daemon.sdclip.fresh_delay(120)


def test_early_look_with_a_subject_sends_without_reading_the_rest(monkeypatch):
    app, state, Cam, secrets = _recording_followup(monkeypatch)
    calls, sent = [], []
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(img) or True)
    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "Person")
    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        calls.append((start_time, span))
        return ["/tmp/rec.jpg"]
    due = state.pending_sd[0]["due_at"]
    daemon.process_pending_sd(app, {"a": Cam()}, state, now=due, secrets=secrets,
                              snapshot_for=lambda _cfg: (lambda cam, ev: None),
                              time_str=lambda ev: "T", fetch_frames=fetch_frames)
    assert calls == [(500, daemon.recclip.RECORDING_EARLY_SPAN)]
    assert sent == ["/tmp/rec.jpg"] and state.pending_sd == []


def test_empty_early_look_reads_only_the_rest_at_the_full_windows_time(monkeypatch):
    app, state, Cam, secrets = _recording_followup(monkeypatch)
    early = daemon.recclip.RECORDING_EARLY_SPAN
    calls, sent, live = [], [], []
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(img) or True)
    frames = {"early": [], "rest": ["/tmp/rest.jpg"]}
    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        calls.append((start_time, span))
        # Nothing on disk yet for the opening seconds: no live fallback may fire.
        return frames["early" if len(calls) == 1 else "rest"]
    def snapshot_for(_cfg):
        return lambda cam, ev: live.append(ev) or "/tmp/live.jpg"
    run = lambda now: daemon.process_pending_sd(  # noqa: E731
        app, {"a": Cam()}, state, now=now, secrets=secrets, snapshot_for=snapshot_for,
        time_str=lambda ev: "T", fetch_frames=fetch_frames)

    run(state.pending_sd[0]["due_at"])
    assert sent == [] and live == []
    entry = state.pending_sd[0]
    assert (entry["offset"], entry["span"]) == (early, 120 - early)
    assert entry["due_at"] == 500 + daemon.recclip.fresh_delay(120)
    run(entry["due_at"] - 1)
    assert len(calls) == 1                         # not due yet

    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "Person")
    run(entry["due_at"])
    assert calls == [(500, early), (500 + early, 120 - early)]
    assert sent == ["/tmp/rest.jpg"] and state.pending_sd == []


def _card_early_followup(monkeypatch, **extra):
    monkeypatch.setattr(daemon.notify, "send_photo", lambda *a, **k: True)
    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "empty scene")
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
                                  "sd_early_look": True, **extra}]})
    state = daemon.MonitorState()

    class Cam:
        def getEvents(self):
            return [{"start_time": 500, "end_time": 536,
                     "events_1": 524290, "alarm_type": 2}]

    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c", "face_names": {}}
    daemon.run_monitor_pass(app, {"a": Cam()}, state, now=2000, secrets=secrets,
                            snapshot_for=lambda _cfg: (lambda cam, ev: "/tmp/live.jpg"),
                            time_str=lambda ev: "T")
    return app, state, Cam, secrets


def test_card_early_look_reads_the_first_seconds_sooner(monkeypatch):
    _, state, _, _ = _card_early_followup(monkeypatch)
    entry = state.pending_sd[0]
    early = daemon.sdclip.CARD_EARLY_SPAN
    assert (entry["span"], entry["rest_span"]) == (early, 36)
    assert entry["due_at"] == 500 + daemon.sdclip.fresh_delay(early)   # +87, not +105


def test_card_early_span_key_shortens_the_first_window(monkeypatch):
    _, state, _, _ = _card_early_followup(monkeypatch, sd_early_span=12)
    entry = state.pending_sd[0]
    assert (entry["span"], entry["rest_span"]) == (12, 36)
    assert entry["due_at"] == 500 + daemon.sdclip.fresh_delay(12)


def test_card_early_span_defaults_and_is_validated():
    base = {"name": "a", "host": "203.0.113.10"}
    assert cfg.load_config_from_dict({"cameras": [base]}).cameras[0].sd_early_span == 18
    for bad in (5, 31, "x", True):
        with pytest.raises(cfg.ConfigError, match="sd_early_span"):
            cfg.load_config_from_dict({"cameras": [{**base, "sd_early_span": bad}]})


def test_card_early_look_skips_a_window_too_short_to_split(monkeypatch):
    # A span capped below 24 s cannot be split; 20 is below the 36 s floor anyway, so
    # force the cap through the first-span helper.
    monkeypatch.setattr(daemon, "sd_followup_spans", lambda *a: (20, 20))
    _, state, _, _ = _card_early_followup(monkeypatch)
    entry = state.pending_sd[0]
    assert entry["span"] == 20 and "rest_span" not in entry
    assert entry["due_at"] == 500 + daemon.sdclip.fresh_delay(20)


def test_card_early_look_is_off_by_default(monkeypatch):
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    assert app.cameras[0].sd_early_look is False
    with pytest.raises(cfg.ConfigError, match="sd_early_look"):
        cfg.load_config_from_dict(
            {"cameras": [{"name": "a", "host": "203.0.113.10", "sd_early_look": "yes"}]})


def test_card_early_look_with_a_subject_sends_without_reading_the_rest(monkeypatch):
    app, state, Cam, secrets = _card_early_followup(monkeypatch)
    calls, sent = [], []
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(img) or True)
    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "Person")
    def fetch_frames(cfg_, start_time, span=None, out_dir=None, **kw):
        calls.append((start_time, span, kw))
        return ["/tmp/card.jpg"]
    daemon.process_pending_sd(app, {"a": Cam()}, state, now=state.pending_sd[0]["due_at"],
                              secrets=secrets, snapshot_for=lambda _cfg: (lambda cam, ev: None),
                              time_str=lambda ev: "T", fetch_frames=fetch_frames)
    assert calls == [(500, daemon.sdclip.CARD_EARLY_SPAN, {})]
    assert sent == ["/tmp/card.jpg"] and state.pending_sd == []


def test_empty_card_early_look_reads_the_rest_by_offset_behind_the_card_guard(monkeypatch):
    # The early look read frames and saw nobody: only the rest is read, by offset.
    app, state, Cam, secrets = _card_early_followup(monkeypatch)
    early = daemon.sdclip.CARD_EARLY_SPAN
    calls, sent, live = [], [], []
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(img) or True)
    def fetch_frames(cfg_, start_time, span=None, out_dir=None, **kw):
        calls.append((start_time, span, kw))
        return ["/tmp/early.jpg"] if len(calls) == 1 else ["/tmp/rest.jpg"]
    def snapshot_for(_cfg):
        return lambda cam, ev: live.append(ev) or "/tmp/live.jpg"
    run = lambda now: daemon.process_pending_sd(  # noqa: E731
        app, {"a": Cam()}, state, now=now, secrets=secrets, snapshot_for=snapshot_for,
        time_str=lambda ev: "T", fetch_frames=fetch_frames)

    run(state.pending_sd[0]["due_at"])            # groq: "empty scene" -> nobody
    assert sent == [] and live == []
    entry = state.pending_sd[0]
    assert (entry["offset"], entry["span"]) == (early, 36 - early)
    assert entry["early_frames"] is True
    # The card's rest waits for the whole window to clear pytapo's guard (+105), not
    # the recorder's +15 margin.
    assert entry["due_at"] == 500 + daemon.sdclip.fresh_delay(36)
    run(entry["due_at"] - 1)
    assert len(calls) == 1

    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "Person")
    run(entry["due_at"])
    # The card is looked up by the event start and skips the offset inside its segment.
    assert calls == [(500, early, {}), (500, 36 - early, {"offset": early})]
    assert sent == ["/tmp/rest.jpg"] and state.pending_sd == []


def test_unread_card_early_look_rereads_the_whole_window_from_the_start(monkeypatch):
    # The early look produced no frames at all (download or lookup failed): the opening
    # seconds were never checked, so the whole window is read at its usual time.
    app, state, Cam, secrets = _card_early_followup(monkeypatch, sd_fresh_guard=40)
    early = daemon.sdclip.CARD_EARLY_SPAN
    calls, sent, audits = [], [], []
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(img) or True)
    monkeypatch.setattr(daemon.monitor, "audit_event",
                        lambda *a, **k: audits.append((a[4], k.get("reason"))))
    def fetch_frames(cfg_, start_time, span=None, out_dir=None, **kw):
        calls.append((start_time, span, kw))
        return [] if len(calls) == 1 else ["/tmp/whole.jpg"]
    run = lambda now: daemon.process_pending_sd(  # noqa: E731
        app, {"a": Cam()}, state, now=now, secrets=secrets,
        snapshot_for=lambda _cfg: (lambda cam, ev: None), time_str=lambda ev: "T",
        fetch_frames=fetch_frames)
    run(state.pending_sd[0]["due_at"])
    entry = state.pending_sd[0]
    assert entry["span"] == 36 and "offset" not in entry and "rest_span" not in entry
    assert "early_frames" not in entry
    assert entry["due_at"] == 500 + daemon.sdclip.fresh_delay(36, guard=40)
    assert ("retry", f"early_look_unread={early}->36") in audits
    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "Person")
    run(entry["due_at"])
    assert calls == [(500, early, {"guard": 40}), (500, 36, {"guard": 40})]
    assert sent == ["/tmp/whole.jpg"] and state.pending_sd == []


def test_card_rest_with_no_frames_after_a_checked_early_look_drops(monkeypatch):
    # The early look checked frames of nobody; the rest produced none (past a short
    # segment's end, or a failed read): a checked window, dropped, no blind live grab.
    app, state, Cam, secrets = _card_early_followup(monkeypatch)
    sent, live, resolved = [], [], []
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(img) or True)
    monkeypatch.setattr(daemon, "resolve_outbox", lambda cfg_, ev, why: resolved.append(why))
    frames = [["/tmp/early.jpg"], []]
    def snapshot_for(_cfg):
        return lambda cam, ev: live.append(ev) or "/tmp/live.jpg"
    run = lambda now: daemon.process_pending_sd(  # noqa: E731
        app, {"a": Cam()}, state, now=now, secrets=secrets, snapshot_for=snapshot_for,
        time_str=lambda ev: "T", fetch_frames=lambda *a, **k: frames.pop(0))
    run(state.pending_sd[0]["due_at"])
    run(state.pending_sd[0]["due_at"])
    assert live == [] and sent == [] and state.pending_sd == []
    assert resolved == ["dropped, no subject on the card [sd]"]


def test_card_reads_that_both_fail_fall_back_to_the_live_grab(monkeypatch):
    # The early look read nothing and the whole-window re-read read nothing either:
    # the full look owns the live fallback, as without the early look.
    app, state, Cam, secrets = _card_early_followup(monkeypatch)
    sent, live = [], []
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(img) or True)
    monkeypatch.setattr(daemon, "score_for", lambda cfg_: None)
    def snapshot_for(_cfg):
        return lambda cam, ev: live.append(ev) or "/tmp/live.jpg"
    run = lambda now: daemon.process_pending_sd(  # noqa: E731
        app, {"a": Cam()}, state, now=now, secrets=secrets, snapshot_for=snapshot_for,
        time_str=lambda ev: "T", fetch_frames=lambda *a, **k: [])
    run(state.pending_sd[0]["due_at"])
    assert live == []
    run(state.pending_sd[0]["due_at"])
    assert len(live) == 1 and sent == ["/tmp/live.jpg"] and state.pending_sd == []


def test_card_rest_goes_to_the_card_subprocess_with_its_offset(monkeypatch):
    app, state, Cam, secrets = _card_early_followup(monkeypatch)
    calls = []
    def fake_subprocess(cfg_, start_time, span=None, out_dir=None, **kw):
        calls.append((start_time, span, kw))
        return ["/tmp/nobody.jpg"]
    monkeypatch.setattr(daemon.sdclip, "fetch_sd_frames_subprocess", fake_subprocess)
    monkeypatch.setattr(daemon, "score_for", lambda cfg_: None)   # groq: "empty scene"
    run = lambda now: daemon.process_pending_sd(  # noqa: E731
        app, {"a": Cam()}, state, now=now, secrets=secrets,
        snapshot_for=lambda _cfg: (lambda cam, ev: None), time_str=lambda ev: "T")
    run(state.pending_sd[0]["due_at"])
    run(state.pending_sd[0]["due_at"])
    early = daemon.sdclip.CARD_EARLY_SPAN
    assert calls == [(500, early, {}), (500, 36 - early, {"offset": early})]


def test_card_fresh_guard_moves_both_due_times_and_reaches_the_fetch(monkeypatch):
    app, state, Cam, secrets = _card_early_followup(monkeypatch, sd_fresh_guard=30)
    early = daemon.sdclip.CARD_EARLY_SPAN
    entry = state.pending_sd[0]
    assert entry["due_at"] == 500 + daemon.sdclip.fresh_delay(early, guard=30)
    calls = []
    def fetch_frames(cfg_, start_time, span=None, out_dir=None, **kw):
        calls.append(kw)
        return ["/tmp/nobody.jpg"]
    run = lambda now: daemon.process_pending_sd(  # noqa: E731
        app, {"a": Cam()}, state, now=now, secrets=secrets,
        snapshot_for=lambda _cfg: (lambda cam, ev: None), time_str=lambda ev: "T",
        fetch_frames=fetch_frames)
    run(entry["due_at"])
    assert state.pending_sd[0]["due_at"] == 500 + daemon.sdclip.fresh_delay(36, guard=30)
    run(state.pending_sd[0]["due_at"])
    assert calls == [{"guard": 30}, {"offset": early, "guard": 30}]


def test_card_fresh_guard_default_and_bounds():
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    assert app.cameras[0].sd_fresh_guard == daemon.sdclip.PYTAPO_FRESH_GUARD == 60
    for bad in (5, 200, "soon"):
        with pytest.raises(cfg.ConfigError, match="sd_fresh_guard"):
            cfg.load_config_from_dict(
                {"cameras": [{"name": "a", "host": "203.0.113.10", "sd_fresh_guard": bad}]})


def test_recording_frames_are_scored_while_the_next_is_extracted(monkeypatch):
    # The fake extractor hands over frame 0 and then waits until someone scores it:
    # only a follow-up that scores during extraction gets past the wait.
    import threading
    app, state, Cam, secrets = _recording_followup(monkeypatch)
    scored_first = threading.Event()
    calls, sent = [], []
    def fetch(cfg_, start_time, span=None, out_dir=None, on_frame=None):
        on_frame("/f0.jpg")
        assert scored_first.wait(5), "frame 0 was not scored during extraction"
        on_frame("/f1.jpg")
        return ["/f0.jpg", "/f1.jpg"]
    def score(frame):
        calls.append(frame)
        if frame == "/f0.jpg":
            scored_first.set()
        return {"/f0.jpg": 0.2, "/f1.jpg": 0.9}[frame]
    score.boxes = {}
    monkeypatch.setattr(daemon.recclip, "fetch_recording_frames", fetch)
    monkeypatch.setattr(daemon, "score_for", lambda cfg_: score)
    monkeypatch.setattr(daemon.recclip, "blur_score", lambda f, **k: 1.0)
    monkeypatch.setattr(daemon, "_caption_describe", lambda *a, **k: "")
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(img) or True)
    daemon.process_pending_sd(app, {"a": Cam()}, state, now=state.pending_sd[0]["due_at"],
                              secrets=secrets, snapshot_for=lambda _cfg: (lambda cam, ev: None),
                              time_str=lambda ev: "T")
    assert sorted(calls) == ["/f0.jpg", "/f1.jpg"]       # each frame scored exactly once
    assert sent == ["/f1.jpg"]


def test_prescorer_answers_like_the_scorer_it_wraps():
    boxes = {"/a.jpg": [1, 2, 3, 4]}
    def score(frame):
        return 0.7
    score.boxes = boxes
    pre = daemon._Prescorer(score)
    pre.submit("/a.jpg")
    assert pre.score("/a.jpg") == 0.7
    assert pre.score("/never-submitted.jpg") == 0.7       # scored inline
    assert pre.score.boxes is boxes
    pre.close()


def test_early_span_needs_room_for_a_second_read():
    early = daemon.recclip.RECORDING_EARLY_SPAN
    step = daemon.recclip.RECORDING_FRAME_EVERY
    assert daemon.recclip.early_span(early + step) == early
    assert daemon.recclip.early_span(early + step - 1) is None


def _pending(cam_clients, sent, *, sd_ok=True, rtsp_ok=True, snapshot_calls=None):
    """Build app+state+collaborators for process_pending_sd tests."""
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True}]})
    state = daemon.MonitorState()
    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        return ["/tmp/sd.jpg"] if sd_ok else []
    def snapshot_for(cfg_):
        def snap(cam, ev):
            if snapshot_calls is not None:
                snapshot_calls.append(ev.get("start_time"))
            return "/tmp/rtsp.jpg" if rtsp_ok else None
        return snap
    return app, state, fetch_frames, snapshot_for


def _run_pending(app, state, cam_clients, now, fetch_frames, snapshot_for, sent, monkeypatch,
                 groq=None):
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append((img, cap)) or True)
    monkeypatch.setattr(daemon.enrich, "groq_describe",
                        groq or (lambda *a, **k: "Person at door"))
    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c", "face_names": {}}
    return daemon.process_pending_sd(
        app, cam_clients, state, now=now, secrets=secrets,
        snapshot_for=snapshot_for, time_str=lambda ev: "T",
        fetch_frames=fetch_frames)


def test_pending_motion_skips_a_burst_the_group_already_delivered(monkeypatch):
    # A motion follow-up is queued while the live sampler keeps working on the same burst,
    # so by the time the recorder window is downloadable the sampler may already have sent.
    # There is no cooldown check before the send, only a recording of it afterwards, so the
    # same passage would reach the phone twice minutes apart.
    sent = []
    app, state, fetch_frames, snapshot_for = _pending({}, sent)
    event = {"start_time": 100}
    state.pending_sd.append({"camera": "a", "etype": "motion", "event": event,
                             "span": 30, "full_span": 30, "due_at": 0, "live_sent": False})
    # record a prior send the way the production senders do
    _, on_alert = daemon.alert_gate(state, "a", app.alerts.cooldown, 150)
    on_alert("motion", event)

    remaining = _run_pending(app, state, {"a": object()}, 400, fetch_frames,
                             snapshot_for, sent, monkeypatch)

    assert sent == []
    assert remaining == []


def test_pending_respects_camera_sd_jobs_per_tick(monkeypatch):
    sent = []
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10",
                                    "sd_snapshot": True, "sd_jobs_per_tick": 1}]})
    state = daemon.MonitorState()
    calls = []

    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        calls.append(start_time)
        return [f"/tmp/sd-{start_time}.jpg"]

    def snapshot_for(cfg_):
        return lambda cam, ev: None

    # Two separate passages, both due, and both confirmed: the per-tick limit must be the
    # only thing holding one back. A motion entry here would instead be held by the alert
    # gate (the first send starts a cooldown), which is a different mechanism -- see
    # test_pending_motion_skips_a_burst_the_group_already_delivered.
    state.pending_sd = [
        {"camera": "a", "etype": "person",
         "event": {"start_time": 600}, "due_at": 1075, "live_sent": True},
        {"camera": "a", "etype": "person",
         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": True},
    ]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent, monkeypatch)
    assert calls == [600]
    assert len(sent) == 1
    assert state.pending_sd == [{"camera": "a", "etype": "person",
                                 "event": {"start_time": 1000},
                                 "due_at": 1075, "live_sent": True}]

def test_pending_not_due_is_kept(monkeypatch):
    sent = []
    app, state, fetch_frames, snapshot_for = _pending({}, sent)
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": True}]
    _run_pending(app, state, {"a": object()}, 1050, fetch_frames, snapshot_for, sent, monkeypatch)
    assert len(state.pending_sd) == 1     # still waiting (now < due_at)
    assert sent == []


def test_pending_due_sends_sd_frame(monkeypatch):
    sent = []
    app, state, fetch_frames, snapshot_for = _pending({}, sent)
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": True}]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent, monkeypatch)
    assert len(sent) == 1
    assert sent[0][0] == "/tmp/sd.jpg"    # the SD frame, not RTSP
    assert state.pending_sd == []         # entry consumed


def test_pending_failed_delivery_is_requeued_without_cooldown(monkeypatch):
    app, state, fetch_frames, snapshot_for = _pending({}, [])
    entry = {"camera": "a", "etype": "person",
             "event": {"start_time": 1000}, "due_at": 1075, "live_sent": True}
    state.pending_sd = [entry]
    monkeypatch.setattr(daemon.notify, "send_photo", lambda *a, **k: False)
    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "Person")
    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c",
               "face_names": {}}

    daemon.process_pending_sd(
        app, {"a": object()}, state, now=1080, secrets=secrets,
        snapshot_for=snapshot_for, time_str=lambda ev: "T", fetch_frames=fetch_frames)

    assert state.pending_sd == [entry]
    assert entry["due_at"] == 1140
    assert ("a", "person") not in state.last_alert


def test_pending_sd_notes_the_light_when_enabled(monkeypatch):
    sent = []
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(cap) or True)
    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "Person at door")
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
                                    "enrich": {"light_status": True}}]})
    state = daemon.MonitorState()
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": True}]

    class Cam:
        def getWhitelampStatus(self):
            return {"status": 1}

    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        return ["/tmp/sd.jpg"]
    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c", "face_names": {}}
    daemon.process_pending_sd(app, {"a": Cam()}, state, now=1080, secrets=secrets,
                              snapshot_for=lambda c: (lambda cam, ev: None),
                              time_str=lambda ev: "T", fetch_frames=fetch_frames)
    assert len(sent) == 1
    assert "🔦" in sent[0]


def test_pending_falls_back_to_rtsp_when_sd_fails(monkeypatch):
    # live never went out (live_sent=False): SD fails -> live-RTSP fallback rescues.
    sent = []
    app, state, fetch_frames, snapshot_for = _pending({}, sent, sd_ok=False, rtsp_ok=True)
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent, monkeypatch)
    assert len(sent) == 1
    assert sent[0][0] == "/tmp/rtsp.jpg"  # live RTSP fallback


def test_pending_fallback_caption_names_the_frame_time_when_it_lags(monkeypatch):
    # The live grab is made at `now`, minutes after the event the headline time names.
    sent = []
    app, state, fetch_frames, snapshot_for = _pending({}, sent, sd_ok=False, rtsp_ok=True)
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent, monkeypatch)
    assert sent[0][0] == "/tmp/rtsp.jpg"
    assert " · frame " in sent[0][1]


def test_pending_card_frame_caption_has_no_frame_time(monkeypatch):
    sent = []
    app, state, fetch_frames, snapshot_for = _pending({}, sent, sd_ok=True, rtsp_ok=False)
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent, monkeypatch)
    assert len(sent) == 1
    assert " · frame " not in sent[0][1]


def test_pending_dropped_when_sd_and_rtsp_fail(monkeypatch):
    sent = []
    app, state, fetch_frames, snapshot_for = _pending({}, sent, sd_ok=False, rtsp_ok=False)
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent, monkeypatch)
    assert sent == []
    assert state.pending_sd == []         # given up, not retried forever


def test_pending_follow_up_ignores_cooldown(monkeypatch):
    # The live alert just set a confirmed cooldown timestamp; the SD follow-up for that
    # same event must still send (it's a better photo, not a new detection).
    sent = []
    app, state, fetch_frames, snapshot_for = _pending({}, sent)
    state.last_alert[("a", "confirmed")] = 1075     # live alert moments ago
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": True}]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent, monkeypatch)
    assert len(sent) == 1                  # follow-up sent despite recent confirmed alert
    assert sent[0][0] == "/tmp/sd.jpg"


def test_pending_sd_send_updates_cooldown_for_later_motion(monkeypatch):
    # Regression: a person was rescued by SD, then the same passage appeared
    # as motion minutes later and sent again. SD sends must update the shared alert gate.
    sent = []
    app, state, fetch_frames, snapshot_for = _pending({}, sent)
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]

    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent, monkeypatch)

    assert len(sent) == 1
    can, _ = daemon.alert_gate(state, "a", cooldown=120, now=1090)
    assert can("motion", {"start_time": 1010}) is False


def test_pending_stale_entry_dropped(monkeypatch, caplog):
    sent = []
    app, state, fetch_frames, snapshot_for = _pending({}, sent)
    # event 700 s old (> PENDING_MAX_AGE) -> drop without sending
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": True}]
    with caplog.at_level("INFO", logger="tapo_monitor.daemon"):
        _run_pending(app, state, {"a": object()}, 1700, fetch_frames, snapshot_for, sent, monkeypatch)
    assert sent == []
    assert state.pending_sd == []
    assert "too old" in caplog.text and "age=700s" in caplog.text   # not a silent drop


def test_pending_waits_when_camera_offline(monkeypatch):
    sent = []
    app, state, fetch_frames, snapshot_for = _pending({}, sent)
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": True}]
    _run_pending(app, state, {}, 1080, fetch_frames, snapshot_for, sent, monkeypatch)  # no client
    assert sent == []
    assert len(state.pending_sd) == 1     # retained for a later tick


def test_pending_groq_picks_frame_with_subject(monkeypatch):
    # Camera fires on motion start, so the first SD frame is often empty and the
    # subject only walks into view a few seconds in. Groq must pick that frame.
    sent = []
    app, state, _fetch, snapshot_for = _pending({}, sent)
    frames = ["/tmp/f0.jpg", "/tmp/f1.jpg", "/tmp/f2.jpg"]
    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        return frames
    descs = {"/tmp/f0.jpg": "empty scene", "/tmp/f1.jpg": "empty scene",
             "/tmp/f2.jpg": "Person in a red jacket"}
    def groq(key, img):
        return descs[img]
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": True}]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent,
                 monkeypatch, groq=groq)
    assert len(sent) == 1
    assert sent[0][0] == "/tmp/f2.jpg"            # the frame with the person
    assert "Person in a red jacket" in sent[0][1]  # caption from that frame


def test_pending_removes_sd_job_dir(monkeypatch):
    # The daemon hands the fetch a private job dir and must delete the whole tree
    # afterwards (candidate frames and anything else the download left in it).
    sent = []
    app, state, _fetch, snapshot_for = _pending({}, sent)
    seen = {}

    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        seen["dir"] = out_dir
        frame_paths = []
        for i, _desc in enumerate(("empty scene", "Person in a red jacket", "empty scene")):
            path = os.path.join(out_dir, f"f{i}.jpg")
            with open(path, "wb") as fh:
                fh.write(b"jpg")
            frame_paths.append(path)
        seen["descs"] = dict(zip(frame_paths, ("empty scene", "Person in a red jacket",
                                               "empty scene"), strict=True))
        return frame_paths

    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": True}]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent,
                 monkeypatch, groq=lambda _key, img: seen["descs"][img])
    assert len(sent) == 1
    assert not os.path.exists(seen["dir"])       # whole job dir gone, no frames left behind


def test_pending_cleans_job_dir_when_subprocess_leaves_orphans(monkeypatch):
    # Regression: a Pi Zero blows the SD subprocess timeout, the killed child never runs
    # its own cleanup, and it leaves the segment mp4 + partial frames behind while
    # returning no usable frames. The daemon must still drop the whole job dir.
    sent = []
    app, state, _fetch, snapshot_for = _pending({}, sent)
    seen = {}

    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        seen["dir"] = out_dir
        # simulate the orphans a killed download subprocess leaves in its out_dir
        with open(os.path.join(out_dir, "sd_1000.mp4"), "wb") as fh:
            fh.write(b"x" * 1024)
        with open(os.path.join(out_dir, "sdf_1000_partial.jpg"), "wb") as fh:
            fh.write(b"jpg")
        return []                                 # timeout -> no usable frames returned

    state.pending_sd = [{"camera": "a", "etype": "motion",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent, monkeypatch)
    assert sent == []                             # nothing to send (motion, no subject)
    assert not os.path.exists(seen["dir"])        # orphaned mp4 + partial frame cleaned up


def test_pending_removes_rtsp_fallback_snapshot(monkeypatch, tmp_path):
    sent = []
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True}]})
    state = daemon.MonitorState()
    image = tmp_path / "rtsp.jpg"

    def snapshot_for(cfg_):
        def snap(cam, ev):
            image.write_bytes(b"jpg")
            return str(image)
        return snap

    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    _run_pending(app, state, {"a": object()}, 1080, lambda _cfg, _start, span=None, out_dir=None: [],
                 snapshot_for, sent, monkeypatch)
    assert len(sent) == 1
    assert not image.exists()


def _run_scored_fallback(monkeypatch, tmp_path, person):
    """A person follow-up whose card read returns nothing, on a camera with a scorer."""
    sent = []
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
                                  "scorer": {"url": "http://127.0.0.1:1/score",
                                             "threshold": 0.5}}]})
    state = daemon.MonitorState()
    image = tmp_path / "rtsp.jpg"
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, img, timeout=10, tiles=1, **kw:
                        None if person is None else {"person": person, "animal": 0.0})

    def snapshot_for(cfg_):
        def snap(cam, ev):
            image.write_bytes(b"jpg")
            return str(image)
        return snap

    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    _run_pending(app, state, {"a": object()}, 1080, lambda _cfg, _start, span=None, out_dir=None: [],
                 snapshot_for, sent, monkeypatch)
    return sent, state, image


def test_pending_drops_an_empty_live_grab_after_a_failed_card_read(monkeypatch, tmp_path):
    # Seen on one camera: the card read failed (-40214), and the live grab taken minutes
    # after the event went out unscored on the camera's person bit — 8 of 8 empty yards.
    sent, state, image = _run_scored_fallback(monkeypatch, tmp_path, person=0.01)
    assert sent == []
    assert state.pending_sd == []
    assert not image.exists()


def test_pending_sd_timeout_falls_back_without_logging_camera_reply(monkeypatch, caplog):
    sent = []
    app, state, _, snapshot_for = _pending({}, sent)
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]

    def timed_out(*args, **kwargs):
        raise TimeoutError("raw-camera-reply-private")

    with caplog.at_level("INFO"):
        _run_pending(app, state, {"a": object()}, 1080, timed_out, snapshot_for,
                     sent, monkeypatch)
    assert len(sent) == 1
    failures = [r.getMessage() for r in caplog.records
                if r.name == daemon.monitor.__name__ and "action=error" in r.getMessage()]
    assert len(failures) == 1
    assert "camera=a path=sd action=error etype=person" in failures[0]
    assert "reason=sd_timeout" in failures[0]
    assert "raw-camera-reply-private" not in caplog.text
    assert "Traceback" not in caplog.text


def test_pending_sends_a_live_grab_that_shows_a_person(monkeypatch, tmp_path):
    sent, _state, _image = _run_scored_fallback(monkeypatch, tmp_path, person=0.9)
    assert len(sent) == 1


def test_pending_trusts_the_camera_when_the_scorer_cannot_score_the_grab(monkeypatch, tmp_path):
    sent, _state, _image = _run_scored_fallback(monkeypatch, tmp_path, person=None)
    assert len(sent) == 1


def test_pending_all_empty_with_live_sent_sends_nothing(monkeypatch):
    # Live (empty) already went out; SD finds no subject -> no duplicate empty ping.
    sent = []
    app, state, _fetch, snapshot_for = _pending({}, sent)
    frames = ["/tmp/f0.jpg", "/tmp/f1.jpg", "/tmp/f2.jpg"]
    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        return frames
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": True}]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent,
                 monkeypatch, groq=lambda *a, **k: "empty scene")
    assert sent == []                    # nothing sent
    assert state.pending_sd == []        # entry consumed


def test_pending_all_empty_without_live_sends_nothing(monkeypatch):
    # Groq saw nobody in ANY SD frame and no live went out either: sending the middle
    # frame anyway meant a blank photo ping. Live 2026-07-02..06: every such case was a
    # night false positive on a passing car (visually verified against the SD clip), so
    # drop it — the audit log keeps the trace.
    sent = []
    app, state, _fetch, snapshot_for = _pending({}, sent)
    frames = ["/tmp/f0.jpg", "/tmp/f1.jpg", "/tmp/f2.jpg"]
    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        return frames
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent,
                 monkeypatch, groq=lambda *a, **k: "empty scene")
    assert sent == []                    # no blank photo
    assert state.pending_sd == []        # entry consumed, not retried


def test_run_monitor_pass_enqueues_sd_without_live_send_when_empty(monkeypatch):
    # Confirmed person on an sd_snapshot camera with an empty live frame: nothing is
    # pinged now; the SD follow-up is enqueued with live_sent=False so it delivers the
    # real event-time frame (or an event-time fallback) instead of a duplicate empty.
    sent = []
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(img))
    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "empty scene")
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True}]})
    state = daemon.MonitorState()

    class Cam:
        def getEvents(self):
            return [{"start_time": 500, "events_1": 524290, "alarm_type": 2}]

    def snapshot_for(_cfg):
        return lambda cam, ev: "/tmp/live.jpg"

    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c", "face_names": {}}
    daemon.run_monitor_pass(app, {"a": Cam()}, state, now=2000, secrets=secrets,
                            snapshot_for=snapshot_for, time_str=lambda ev: "T")
    assert sent == []                                     # no empty live ping
    assert len(state.pending_sd) == 1
    assert state.pending_sd[0]["camera"] == "a"
    assert state.pending_sd[0]["event"]["start_time"] == 500
    assert state.pending_sd[0]["live_sent"] is False
    assert state.pending_sd[0]["due_at"] == 500 + daemon.sdclip.SD_FRESH_DELAY


def test_snapshot_failed_defer_blocks_near_duplicate_person(monkeypatch):
    # When live RTSP fails, the first confirmed person is handed to SD. That defer must
    # arm the same gate as a send, otherwise a near-identical Tapo event creates another
    # SD job and later sends a duplicate photo.
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True}]})
    state = daemon.MonitorState()

    class Cam:
        def getEvents(self):
            return [
                {"start_time": 500, "events_1": 524290, "alarm_type": 2},
                {"start_time": 501, "events_1": 524290, "alarm_type": 2},
            ]

    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c", "face_names": {}}
    daemon.run_monitor_pass(app, {"a": Cam()}, state, now=2000, secrets=secrets,
                            snapshot_for=lambda _cfg: (lambda cam, ev: None),
                            time_str=lambda ev: "T")

    assert len(state.pending_sd) == 1
    assert state.pending_sd[0]["event"]["start_time"] == 500


def test_defer_due_at_follows_camera_event_end_time(monkeypatch):
    # A long event (camera says 73 s) needs a wider window AND a later due time, or the
    # download window end is still inside pytapo's freshness guard when the fetch fires.
    sent = []
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(img))
    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "empty scene")
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True}]})
    state = daemon.MonitorState()

    class Cam:
        def getEvents(self):
            return [{"start_time": 500, "end_time": 573,
                     "events_1": 524290, "alarm_type": 2}]

    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c", "face_names": {}}
    daemon.run_monitor_pass(app, {"a": Cam()}, state, now=2000, secrets=secrets,
                            snapshot_for=lambda _cfg: (lambda cam, ev: "/tmp/live.jpg"),
                            time_str=lambda ev: "T")
    assert len(state.pending_sd) == 1
    expected_span = daemon.sdclip.event_span(state.pending_sd[0]["event"])
    assert expected_span == daemon.sdclip.SD_SPAN_CAP
    assert state.pending_sd[0]["due_at"] == 500 + daemon.sdclip.fresh_delay(expected_span)


def test_pending_passes_event_span_to_fetch(monkeypatch):
    # The SD fetch must pull the window the camera's event seconds dictate, not a fixed one.
    sent = []
    app, state, _fetch, snapshot_for = _pending({}, sent)
    got = {}

    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        got["span"] = span
        return ["/tmp/sd.jpg"]

    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000, "end_time": 1073},
                         "due_at": 1117, "live_sent": False}]
    _run_pending(app, state, {"a": object()}, 1200, fetch_frames, snapshot_for, sent, monkeypatch)
    assert got["span"] == daemon.sdclip.SD_SPAN_CAP
    assert len(sent) == 1


def test_defer_and_fetch_honor_camera_sd_span_cap(monkeypatch):
    # A camera allowed a wider budget (Pi 4) must size BOTH the due time and the fetch
    # window from its own cap, not the package default.
    sent = []
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(img))
    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "empty scene")
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
                                  "sd_span_cap": 120}]})
    state = daemon.MonitorState()

    class Cam:
        def getEvents(self):
            return [{"start_time": 500, "end_time": 640,
                     "events_1": 524290, "alarm_type": 2}]

    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c", "face_names": {}}
    daemon.run_monitor_pass(app, {"a": Cam()}, state, now=2000, secrets=secrets,
                            snapshot_for=lambda _cfg: (lambda cam, ev: "/tmp/live.jpg"),
                            time_str=lambda ev: "T")
    assert state.pending_sd[0]["due_at"] == 500 + daemon.sdclip.fresh_delay(120)

    got = {}
    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        got["span"] = span
        return ["/tmp/sd.jpg"]
    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "Person")
    daemon.process_pending_sd(app, {"a": Cam()}, state, now=500 + 200, secrets=secrets,
                              snapshot_for=lambda _cfg: (lambda cam, ev: None),
                              time_str=lambda ev: "T", fetch_frames=fetch_frames)
    assert got["span"] == 120


def test_defer_dedups_pending_motion_per_camera():
    # A yard burst fires several empty-motion events in minutes; each deferred one costs
    # a ~2 min SD download, so at most ONE motion follow-up may wait per camera. Person
    # entries are unaffected (they are confirmed and must all deliver).
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
                                  "sd_motion": True,
                                  "detection": {"strict_people": False}}]})
    state = daemon.MonitorState()
    events = [{"start_time": 500, "events_1": 34, "alarm_type": 6},
              {"start_time": 540, "events_1": 34, "alarm_type": 6}]

    class Cam:
        def getEvents(self):
            return events

    import unittest.mock as mock
    with mock.patch.object(daemon.notify, "send_photo"), \
         mock.patch.object(daemon.enrich, "groq_describe", return_value="empty scene"):
        secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c",
                   "face_names": {}}
        daemon.run_monitor_pass(app, {"a": Cam()}, state, now=2000, secrets=secrets,
                                snapshot_for=lambda _cfg: (lambda cam, ev: "/tmp/live.jpg"),
                                time_str=lambda ev: "T")
    motions = [e for e in state.pending_sd if e["etype"] == "motion"]
    assert len(motions) == 1                  # burst deduped to one follow-up


def test_pending_motion_never_sends_blind_fallback(monkeypatch):
    # Motion is UNCONFIRMED: when SD yields no frames there is zero evidence of a
    # subject, so no live-RTSP fallback may fire (that safety net is for camera-
    # confirmed people only).
    sent = []
    calls = []
    app, state, _fetch, _snap = _pending({}, sent)
    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        return []
    def snapshot_for(cfg_):
        def snap(cam, ev):
            calls.append(1)
            return "/tmp/rtsp.jpg"
        return snap
    state.pending_sd = [{"camera": "a", "etype": "motion",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent, monkeypatch)
    assert sent == [] and calls == []         # no blind ping, no wasted grab


def test_pending_motion_with_subject_sends(monkeypatch):
    sent = []
    app, state, _fetch, snapshot_for = _pending({}, sent)
    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        return ["/tmp/f0.jpg"]
    state.pending_sd = [{"camera": "a", "etype": "motion",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent,
                 monkeypatch, groq=lambda *a, **k: "Woman with two children by bicycles")
    assert len(sent) == 1                     # the rescued in-frame photo


def test_pending_scorer_pick_captions_with_frame_sequence(monkeypatch):
    # With a scorer as arbiter, Groq only captions the send. Passing the whole frame
    # sequence (not just the winning frame) lets the caption describe movement and
    # direction across the event instead of one frozen pose.
    sent = []
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
                                  "scorer": {"url": "http://127.0.0.1:1/score",
                                             "threshold": 0.4}}]})
    state = daemon.MonitorState()
    frames = [f"/tmp/f{i}.jpg" for i in range(3)]

    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        return frames

    scores = {"/tmp/f0.jpg": 0.1, "/tmp/f1.jpg": 0.9, "/tmp/f2.jpg": 0.8}
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, img, timeout=10, tiles=1, **kw: {"person": scores[img], "animal": 0.0})
    groq_calls = []
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames,
                 lambda cfg_: (lambda cam, ev: None), sent, monkeypatch,
                 groq=lambda _key, images, **k: groq_calls.append(images) or "Person walks right")
    assert len(sent) == 1
    assert sent[0][0] == "/tmp/f1.jpg"          # scorer's pick is still the photo sent
    assert groq_calls == [frames]               # caption sees the whole sequence, in order


def test_pending_send_marks_open_group_delivered(monkeypatch):
    # The SD follow-up is the alert the burst was waiting for: mark the group delivered
    # so the dedupe guard can suppress a duplicate follow-up for the same passage.
    sent = []
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
                                  "sampler": {"enabled": True, "interval": 30,
                                              "max_frames": 6, "group_gap": 90},
                                  "scorer": {"url": "http://127.0.0.1:1/score",
                                             "threshold": 0.4}}]})
    state = daemon.MonitorState()
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, img, timeout=10, tiles=1, **kw: {"person": 0.9, "animal": 0.0})
    state.groups["a"] = {"camera": "a", "etype": "person", "event": {"start_time": 1000},
                         "started": 1000, "last_event_at": 1010, "frames": 0,
                         "next_due": 10**9, "sent": True, "delivered": False}
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    _run_pending(app, state, {"a": object()}, 1080,
                 lambda cfg_, start, span=None, out_dir=None: ["/tmp/sd.jpg"],
                 lambda cfg_: (lambda cam, ev: None), sent, monkeypatch)
    assert len(sent) == 1
    assert state.groups["a"]["delivered"] is True


def test_pending_raw_mode_sends_sd_frame_without_groq(monkeypatch):
    # enrich.groq=false = raw mode: the SD follow-up must not require Groq to see a
    # subject (blank desc would read as "no subject" and drop everything) — send the
    # first frame directly.
    sent = []
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
                                    "enrich": {"groq": False}}]})
    state = daemon.MonitorState()
    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        return ["/tmp/sd.jpg"]
    def snapshot_for(cfg_):
        return lambda cam, ev: None
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    groq_calls = []
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent,
                 monkeypatch, groq=lambda *a, **k: groq_calls.append(a) or "empty scene")
    assert len(sent) == 1
    assert sent[0][0] == "/tmp/sd.jpg"
    assert groq_calls == []
    assert state.pending_sd == []

# -- process_sampler ----------------------------------------------------------

def _sampler_app(threshold=0.4, url="http://127.0.0.1:1/score", motion_send=None):
    scorer = {"url": url, "threshold": threshold}
    if motion_send is not None:
        scorer["motion_send_threshold"] = motion_send
    return cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10",
                                    "sampler": {"enabled": True, "interval": 30,
                                                "max_frames": 6, "group_gap": 90},
                                    "scorer": scorer}]})


def _group(started=1000, etype="motion", sent=False, frames=0):
    return {"camera": "a", "etype": etype, "event": {"start_time": started},
            "started": started, "last_event_at": started + 10,
            "frames": frames, "next_due": started + 30, "sent": sent}


def _run_sampler(app, state, now, sent, monkeypatch, *, score=0.9, snap="/tmp/f.jpg",
                 groq="Person", delivered=True):
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append((img, cap)) or delivered)
    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: groq)
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, img, timeout=10, tiles=1, **kw: None if score is None
                        else {"person": score, "animal": 0.0})
    monkeypatch.setattr(daemon, "_safe_unlink", lambda p: None)
    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c", "face_names": {}}
    daemon.process_sampler(app, {"a": object()}, state, now=now, secrets=secrets,
                           snapshot_for=lambda c: (lambda cam, ev: snap),
                           time_str=lambda ev: "T")


def test_sampler_notes_the_light_when_enabled(monkeypatch):
    sent = []
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10",
                                    "sampler": {"enabled": True, "interval": 30,
                                                "max_frames": 6, "group_gap": 90},
                                    "scorer": {"url": "http://127.0.0.1:1/score",
                                              "threshold": 0.4},
                                    "enrich": {"light_status": True}}]})
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(cap) or True)
    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "Person")
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, img, timeout=10, tiles=1, **kw: {"person": 0.9, "animal": 0.0})
    monkeypatch.setattr(daemon, "_safe_unlink", lambda p: None)

    class Cam:
        def getWhitelampStatus(self):
            return {"status": 1}

    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c", "face_names": {}}
    daemon.process_sampler(app, {"a": Cam()}, state, now=1035, secrets=secrets,
                           snapshot_for=lambda c: (lambda cam, ev: "/tmp/f.jpg"),
                           time_str=lambda ev: "T")
    assert len(sent) == 1
    assert "🔦" in sent[0]


def _sd_then_sampler(monkeypatch, *, sd_score, sampler_start=1000, sd_start=1000):
    """An SD follow-up delivers at t=1100, the sampler group is due again at t=1250.

    Returns the photos the sampler tick sent. 150 s later the 120 s wall-clock cooldown
    is over, so only the SD delivery recorded on the group can stop a second message.
    """
    sent = []
    app = _keep_app()
    camera = app.cameras[0]
    state = daemon.MonitorState()
    state.groups["a"] = {
        "camera": "a", "etype": "person", "event": {"start_time": sampler_start},
        "started": sampler_start, "last_event_at": 1240, "frames": 1, "next_due": 1250,
        "sent": False, "delivered": False, "pir_backed": True}
    entry = {"camera": "a", "etype": "person", "event": {"start_time": sd_start},
             "due_at": 0, "live_sent": False}
    state.pending_sd.append(entry)
    job = daemon._SdJob(entry=entry, cfg=camera, out_dir="/nonexistent", span=36,
                        offset=0, full_span=36, scored=True)
    pick = daemon._SdPick(frames=["/card.jpg"], image="/card.jpg", score=sd_score)
    monkeypatch.setattr(daemon, "send_alert_photo",
                        lambda *a, **k: sent.append(k["send_path"]) or True)
    monkeypatch.setattr(daemon, "_caption_describe", lambda *a, **k: "")
    daemon._finish_sd_followup(app, {}, state, job, pick, None, now=1100.0,
                               secrets={"groq_key": "", "face_names": {}},
                               snapshot_for=None, time_str=lambda _e: "T", night=True)
    assert sent == ["sd"]
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, img, timeout=10, tiles=1, **kw:
                        {"person": 0.9, "animal": 0.0})
    monkeypatch.setattr(daemon, "_safe_unlink", lambda p: None)
    daemon.process_sampler(app, {"a": object()}, state, now=1250,
                           secrets={"groq_key": "", "face_names": {}},
                           snapshot_for=lambda c: (lambda cam, ev: "/tmp/f.jpg"),
                           time_str=lambda ev: "T")
    return sent[1:]


def test_sampler_does_not_repeat_a_person_the_sd_follow_up_delivered(monkeypatch):
    # Field bug: SD delivered the person, the still-open sampler group scored a frame
    # past the wall-clock cooldown and sent the same incident again.
    assert _sd_then_sampler(monkeypatch, sd_score=0.8) == []


def test_sampler_still_sends_after_an_sd_photo_of_nobody(monkeypatch):
    # Recall: an SD photo below the person threshold is not this passage's person.
    assert len(_sd_then_sampler(monkeypatch, sd_score=0.2)) == 1


def test_sampler_sends_a_new_incident_after_an_sd_person_delivery(monkeypatch):
    # The SD delivery belongs to an earlier incident (start 400 s before this group).
    assert len(_sd_then_sampler(monkeypatch, sd_score=0.8, sampler_start=1000,
                                sd_start=600)) == 1


def test_sampler_due_group_scores_and_sends(monkeypatch):
    sent = []
    app = _sampler_app()
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    _run_sampler(app, state, 1035, sent, monkeypatch, score=0.9)
    assert len(sent) == 1
    g = state.groups["a"]
    assert g["sent"] is True
    assert g["frames"] == 1
    assert state.last_alert[("a", "motion")] == 1035   # cooldown recorded


def test_sampler_send_records_the_passage_start_for_the_event_gate(monkeypatch):
    # Without the group's camera event the gate cannot tell a late event of the same
    # walk from a new one (wall-clock cooldown alone expires while the camera lags).
    sent = []
    app = _sampler_app()
    state = daemon.MonitorState()
    state.groups["a"] = _group(started=1000)
    _run_sampler(app, state, 1035, sent, monkeypatch, score=0.9)
    assert state.last_event_start[("a", "motion")] == 1000
    assert state.last_event_start[("a", daemon.PERSON_PHOTO)] == 1000


def test_sampler_send_marks_group_delivered(monkeypatch):
    # The sampler's own alert is a real delivery: a later confirmed-but-empty person of
    # the same burst may then skip its duplicate SD follow-up.
    sent = []
    app = _sampler_app()
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    _run_sampler(app, state, 1035, sent, monkeypatch, score=0.9)
    assert state.groups["a"]["delivered"] is True


def test_sampler_failed_delivery_leaves_group_undelivered(monkeypatch):
    sent = []
    app = _sampler_app()
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    _run_sampler(app, state, 1035, sent, monkeypatch, score=0.9, delivered=False)
    assert state.groups["a"].get("delivered") is not True


def test_sampler_failed_delivery_keeps_group_retryable(monkeypatch):
    sent = []
    app = _sampler_app()
    state = daemon.MonitorState()
    state.groups["a"] = _group()

    _run_sampler(app, state, 1035, sent, monkeypatch, score=0.9, delivered=False)
    assert len(sent) == 1
    assert state.groups["a"]["sent"] is False
    assert ("a", "motion") not in state.last_alert


def test_sampler_scene_duplicate_is_suppressed(monkeypatch):
    sent = []
    app = cfg.load_config_from_dict({"cameras": [{
        "name": "a", "host": "203.0.113.10",
        "coordinator": {"group": "overlap-group"},
        "sampler": {"enabled": True, "interval": 30, "max_frames": 6, "group_gap": 90},
        "scorer": {"url": "http://127.0.0.1:1/score", "threshold": 0.4},
    }]})
    state = daemon.MonitorState()
    state.groups["a"] = _group(started=1000)
    state.scene_coordinator.record_delivery(
        "overlap-group", "b", "motion", {"start_time": 1000}, 1000
    )

    _run_sampler(app, state, 1035, sent, monkeypatch, score=0.9)

    assert sent == []
    assert state.groups["a"]["sent"] is True


def test_pending_scene_duplicate_is_suppressed_before_fetch(monkeypatch):
    sent = []
    fetch_calls = []
    app = cfg.load_config_from_dict({"cameras": [{
        "name": "a", "host": "203.0.113.10", "sd_snapshot": True,
        "coordinator": {"group": "overlap-group"},
    }]})
    state = daemon.MonitorState()
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075,
                         "live_sent": False}]
    state.scene_coordinator.record_delivery(
        "overlap-group", "b", "person", {"start_time": 1000}, 1000
    )

    _run_pending(
        app, state, {"a": object()}, 1080,
        lambda *args, **kwargs: fetch_calls.append(True) or ["/tmp/sd.jpg"],
        lambda cfg_: (lambda cam, ev: None), sent, monkeypatch,
    )

    assert sent == []
    assert fetch_calls == []
    assert state.pending_sd == []


def test_loop_step_persists_event_watermark_after_monitor(monkeypatch, tmp_path):
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    state = daemon.MonitorState(health_path=str(tmp_path / "health.json"))
    saved = []
    monkeypatch.setattr(
        daemon.health, "save_state",
        lambda path, current, logger=None: saved.append(daemon.health.snapshot(current)),
    )

    def monitor(*args, **kwargs):
        state.last_seen["a"] = 1234

    daemon.loop_step(
        app, {}, state, now=1000, secrets={}, last_control=1000, control_interval=60,
        run_control=lambda *a, **k: {}, watchdog=lambda *a, **k: None,
        monitor=monitor, drain=lambda *a, **k: None, sample=lambda *a, **k: None,
        guard=lambda *a, **k: None, inspect=lambda *a, **k: None,
        digest=lambda *a, **k: None,
    )

    assert saved and saved[-1]["last_seen"] == {"a": 1234}


def test_sampler_below_threshold_keeps_sampling(monkeypatch):
    sent = []
    app = _sampler_app()
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    _run_sampler(app, state, 1035, sent, monkeypatch, score=0.1)
    assert sent == []
    g = state.groups["a"]
    assert g["sent"] is False
    assert g["frames"] == 1
    assert g["next_due"] == 1035 + 30


def test_sampler_low_scores_close_motion_group_early(monkeypatch):
    sent = []
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10",
                                  "sampler": {"enabled": True, "interval": 30,
                                              "max_frames": 6, "group_gap": 90,
                                              "low_score_exit": 1, "low_score": 0.15},
                                  "scorer": {"url": "http://127.0.0.1:1/score",
                                             "threshold": 0.4}}]})
    state = daemon.MonitorState()
    state.groups["a"] = _group()

    _run_sampler(app, state, 1035, sent, monkeypatch, score=0.05)

    assert sent == []
    g = state.groups["a"]
    scfg = app.cameras[0].sampler
    assert daemon.sampler.due(g, 1035 + 31, scfg) is False   # closed early
    assert daemon.sampler.expired(g, g["last_event_at"] + 91, scfg) is True


def test_sampler_scorer_down_sends_once(monkeypatch):
    sent = []
    app = _sampler_app()
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    _run_sampler(app, state, 1035, sent, monkeypatch, score=None)
    assert len(sent) == 1                    # passthrough, but bounded:
    assert state.groups["a"]["sent"] is True  # one send per group, not six


def test_sampler_not_due_or_sent_group_untouched(monkeypatch):
    sent = []
    app = _sampler_app()
    state = daemon.MonitorState()
    state.groups["a"] = _group(sent=True)
    _run_sampler(app, state, 1035, sent, monkeypatch)
    assert sent == []
    state.groups["a"] = _group()
    _run_sampler(app, state, 1010, sent, monkeypatch)   # before next_due
    assert sent == []
    assert state.groups["a"]["frames"] == 0


def test_process_sampler_holds_first_marginal_motion(monkeypatch):
    # A single marginal follow-up frame (threshold <= score < motion_send_threshold)
    # must be held for corroboration, not sent.
    sent = []
    app = _sampler_app(threshold=0.3, motion_send=0.6)
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    _run_sampler(app, state, 1035, sent, monkeypatch, score=0.4)
    assert sent == []
    g = state.groups["a"]
    assert g["sent"] is False
    assert g["motion_candidates"] == 1
    assert g["frames"] == 1                    # still sampling


def test_process_sampler_hold_archives_review_frame(monkeypatch):
    reviews = []
    monkeypatch.setattr(daemon.sentlog, "archive_review_if_configured",
                        lambda path, meta, **k: reviews.append(meta))
    sent = []
    app = _sampler_app(threshold=0.3, motion_send=0.6)
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    _run_sampler(app, state, 1035, sent, monkeypatch, score=0.4)
    assert sent == []
    assert len(reviews) == 1 and reviews[0]["verdict"] == "hold"
    assert reviews[0]["incident"] == "a-1000" and reviews[0]["event_start"] == 1000


_real_audit_event = daemon.monitor.audit_event


def _sampler_drop_run(monkeypatch, *, sample):
    """One below-threshold sampler frame; returns (group, audits, drop samples)."""
    audits, samples = [], []
    real_audit = _real_audit_event
    monkeypatch.setattr(daemon.monitor, "audit_event",
                        lambda *a, **k: audits.append((a[3:], k)) or real_audit(*a, **k))
    monkeypatch.setattr(daemon.sentlog, "archive_drop_sample_if_configured",
                        lambda path, meta, **k: samples.append((path, meta)) if sample else None)
    sent = []
    app = _sampler_app(threshold=0.4)
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    _run_sampler(app, state, 1035, sent, monkeypatch, score=0.1)
    assert sent == []
    return state.groups["a"], audits, samples


def test_process_sampler_drop_is_offered_to_the_drop_sample(monkeypatch):
    group, audits, samples = _sampler_drop_run(monkeypatch, sample=True)
    assert samples == [("/tmp/f.jpg", {"camera": "a", "verdict": "drop", "etype": "motion",
                                       "person": 0.1, "animal": 0.0, "incident": "a-1000",
                                       "event_start": 1000, "path": "sampler"})]
    bare_group, bare_audits, _ = _sampler_drop_run(monkeypatch, sample=False)
    assert group == bare_group                # the drop sample decides nothing
    assert audits == bare_audits
    assert (("sampler", "drop"), {"score": 0.1, "threshold": 0.4,
                                  "reason": "below_threshold"}) in [
        ((a[0], a[1]), k) for a, k in audits]


def test_process_sampler_hold_is_not_offered_to_the_drop_sample(monkeypatch):
    monkeypatch.setattr(daemon.sentlog, "archive_review_if_configured", lambda *a, **k: None)
    monkeypatch.setattr(daemon.sentlog, "archive_drop_sample_if_configured",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("sampled")))
    sent = []
    app = _sampler_app(threshold=0.3, motion_send=0.6)
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    _run_sampler(app, state, 1035, sent, monkeypatch, score=0.4)
    assert sent == []


def test_sampler_hold_remembers_archived_frame(monkeypatch):
    # The expiry rescue can only send what it can still find: the group keeps the
    # archived hold frame's path and the time the hold was taken.
    reviews = []
    monkeypatch.setattr(daemon.sentlog, "archive_review_if_configured",
                        lambda path, meta, **k: reviews.append(meta) or "/rl/a_hold_p0.40_x.jpg")
    sent = []
    app = _sampler_app(threshold=0.3, motion_send=0.6)
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    _run_sampler(app, state, 1035, sent, monkeypatch, score=0.4)
    assert sent == []
    g = state.groups["a"]
    assert g["hold_path"] == "/rl/a_hold_p0.40_x.jpg"
    assert g["hold_at"] == 1035
    assert len(reviews) == 1


def test_live_hold_remembers_archived_frame(monkeypatch):
    # The proven loss (p0.62, 2026-08-31 19:57) held on the *live* pass and the follow-up
    # frames only dropped, so the live hold must stamp the group exactly like the sampler.
    from tapo_monitor import monitor as mon
    monkeypatch.setattr(mon.notify, "send_photo", lambda *a, **k: True)
    monkeypatch.setattr(mon.enrich, "groq_describe", lambda *a, **k: "x")
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, img, timeout=10, tiles=1, **kw: {"person": 0.4, "animal": 0.0})
    reviews = []
    monkeypatch.setattr(daemon.sentlog, "archive_review_if_configured",
                        lambda path, meta, **k: reviews.append(meta) or "/rl/a_hold_p0.40_x.jpg")
    app = _corroboration_app(motion_send=0.6)
    state = daemon.MonitorState()
    secrets = {"telegram_token": "t", "telegram_chat": "c", "groq_key": "k", "face_names": {}}
    cam = _FakeEventCam([[{"start_time": 1000, "events_1": 2}]])   # bare non-PIR motion

    daemon.run_monitor_pass(app, {"a": cam}, state, now=1005, secrets=secrets,
                            snapshot_for=lambda c: (lambda cam_, ev: "/tmp/x.jpg"),
                            time_str=lambda e: "t")

    g = state.groups["a"]
    assert g["motion_candidates"] == 1
    assert g["hold_path"] == "/rl/a_hold_p0.40_x.jpg"
    assert g["hold_at"] == 1005
    assert len(reviews) == 1                  # archived once, not once per module


def test_process_sampler_hold_clears_low_score_streak(monkeypatch):
    # A marginal (held) frame is evidence the group is not empty, so it must clear the
    # low-score streak like any other above-low frame — otherwise low/low/hold/low closes
    # a group that is still holding a candidate.
    sent = []
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10",
                                  "sampler": {"enabled": True, "interval": 30,
                                              "max_frames": 6, "group_gap": 90,
                                              "low_score_exit": 2, "low_score": 0.15},
                                  "scorer": {"url": "http://127.0.0.1:1/score",
                                             "threshold": 0.3,
                                             "motion_send_threshold": 0.6}}]})
    state = daemon.MonitorState()
    g = _group()
    g["low_streak"] = 1                       # one low frame short of the early exit
    state.groups["a"] = g
    _run_sampler(app, state, 1035, sent, monkeypatch, score=0.4)   # marginal -> hold
    assert sent == []
    assert g["motion_candidates"] == 1
    assert "low_streak" not in g              # the hold cleared the streak
    assert g.get("early_exit") is None
    assert daemon.sampler.due(g, 1066, app.cameras[0].sampler) is True   # still sampling


def test_process_sampler_sends_second_marginal_motion(monkeypatch):
    sent = []
    app = _sampler_app(threshold=0.3, motion_send=0.6)
    state = daemon.MonitorState()
    g = _group()
    g["motion_candidates"] = 1                 # one candidate already seen
    state.groups["a"] = g
    _run_sampler(app, state, 1035, sent, monkeypatch, score=0.4)
    assert len(sent) == 1                       # corroborated -> send
    assert state.groups["a"]["sent"] is True


def test_process_sampler_pir_group_unaffected_by_corroboration(monkeypatch):
    # PIR-backed motion keeps the legacy immediate path: 0.4 >= threshold -> send.
    sent = []
    app = _sampler_app(threshold=0.3, motion_send=0.6)
    state = daemon.MonitorState()
    g = _group()
    g["pir_backed"] = True
    state.groups["a"] = g
    _run_sampler(app, state, 1035, sent, monkeypatch, score=0.4)
    assert len(sent) == 1
    assert state.groups["a"]["sent"] is True


def test_sampler_expired_group_removed(monkeypatch):
    sent = []
    app = _sampler_app()
    state = daemon.MonitorState()
    state.groups["a"] = _group(sent=True)
    _run_sampler(app, state, 1000 + 10 + 91, sent, monkeypatch)   # past gap
    assert "a" not in state.groups
    assert sent == []


def test_sampler_expired_unconfirmed_hold_audited(monkeypatch, caplog):
    sent = []
    app = _sampler_app(threshold=0.3, motion_send=0.6)
    state = daemon.MonitorState()
    g = _group()
    g["motion_candidates"] = 1
    g["last_hold_score"] = 0.41
    state.groups["a"] = g
    with caplog.at_level("INFO", logger="tapo_monitor.monitor"):
        _run_sampler(app, state, 1000 + 30 * 6 + 91, sent, monkeypatch)  # past window+gap
    assert "a" not in state.groups
    assert sent == []
    assert "action=drop" in caplog.text
    assert "reason=hold_expired" in caplog.text
    assert "score=0.4100" in caplog.text


def test_sampler_expired_group_without_candidates_not_audited(monkeypatch, caplog):
    sent = []
    app = _sampler_app(threshold=0.3, motion_send=0.6)
    state = daemon.MonitorState()
    g = _group()
    state.groups["a"] = g
    with caplog.at_level("INFO", logger="tapo_monitor.monitor"):
        _run_sampler(app, state, 1000 + 30 * 6 + 91, sent, monkeypatch)  # past window+gap
    assert "a" not in state.groups
    assert sent == []
    assert "hold_expired" not in caplog.text


# ── hold rescue: a pan_limit recall broke the corroboration wait ──────────────

def _rescue_group(tmp_path, held_at=1100, score=0.62):
    frame = tmp_path / "a_hold_p0.62_x.jpg"
    frame.write_bytes(b"\xff\xd8HELD")
    g = _group()
    g["motion_candidates"] = 1
    g["last_hold_score"] = score
    g["hold_path"] = str(frame)
    g["hold_at"] = held_at
    return g, str(frame)


def test_expired_hold_rescued_after_pan_limit_recall(monkeypatch, tmp_path, caplog):
    # A held marginal motion waits for a second frame; a pan_limit recall mid-wait yanks
    # the subject out of view, so the second frame can never come. The archived hold frame
    # is the best remaining evidence: send it instead of dropping it as hold_expired.
    sent = []
    app = _sampler_app(threshold=0.3, motion_send=0.6)
    state = daemon.MonitorState()
    g, frame = _rescue_group(tmp_path)
    state.groups["a"] = g
    state.pan_limit_recall_at["a"] = 1150     # recall landed mid-hold
    with caplog.at_level("INFO", logger="tapo_monitor.monitor"):
        _run_sampler(app, state, 1271, sent, monkeypatch)  # past window+gap
    assert [img for img, _cap in sent] == [frame]
    assert state.last_alert[("a", "motion")] == 1271      # cooldown recorded
    assert "a" not in state.groups
    assert "action=send" in caplog.text
    assert "reason=hold_rescue_recall" in caplog.text
    assert "score=0.6200" in caplog.text
    assert "hold_expired" not in caplog.text


def test_rescued_hold_caption_names_the_camera_when_asked(monkeypatch, tmp_path):
    sent = []
    app = _sampler_app(threshold=0.3, motion_send=0.6)
    app.cameras[0].caption_camera = True
    state = daemon.MonitorState()
    g, frame = _rescue_group(tmp_path)
    state.groups["a"] = g
    state.pan_limit_recall_at["a"] = 1150
    _run_sampler(app, state, 1271, sent, monkeypatch)
    assert [img for img, _cap in sent] == [frame]
    assert sent[0][1].startswith("👁 a · T")


def test_expired_hold_without_recall_stays_hold_expired(monkeypatch, tmp_path, caplog):
    sent = []
    app = _sampler_app(threshold=0.3, motion_send=0.6)
    state = daemon.MonitorState()
    g, _frame = _rescue_group(tmp_path)
    state.groups["a"] = g                     # no recall stamped for this camera
    with caplog.at_level("INFO", logger="tapo_monitor.monitor"):
        _run_sampler(app, state, 1271, sent, monkeypatch)
    assert sent == []
    assert "reason=hold_expired" in caplog.text


def test_expired_hold_ignores_recall_before_the_hold(monkeypatch, tmp_path, caplog):
    # A recall that happened before the frame was held cannot have broken its
    # corroboration — only a recall inside (hold_at, now) rescues.
    sent = []
    app = _sampler_app(threshold=0.3, motion_send=0.6)
    state = daemon.MonitorState()
    g, _frame = _rescue_group(tmp_path, held_at=1100)
    state.groups["a"] = g
    state.pan_limit_recall_at["a"] = 1050
    with caplog.at_level("INFO", logger="tapo_monitor.monitor"):
        _run_sampler(app, state, 1271, sent, monkeypatch)
    assert sent == []
    assert "reason=hold_expired" in caplog.text


def test_expired_hold_rescue_respects_cooldown(monkeypatch, tmp_path, caplog):
    sent = []
    app = _sampler_app(threshold=0.3, motion_send=0.6)
    state = daemon.MonitorState()
    g, _frame = _rescue_group(tmp_path)
    state.groups["a"] = g
    state.pan_limit_recall_at["a"] = 1150
    state.last_alert[("a", "motion")] = 1200  # inside the 120 s cooldown at now=1271
    with caplog.at_level("INFO", logger="tapo_monitor.monitor"):
        _run_sampler(app, state, 1271, sent, monkeypatch)
    assert sent == []
    assert "reason=hold_expired" in caplog.text


def test_expired_hold_rescue_missing_file_falls_back(monkeypatch, tmp_path, caplog):
    sent = []
    app = _sampler_app(threshold=0.3, motion_send=0.6)
    state = daemon.MonitorState()
    g, frame = _rescue_group(tmp_path)
    os.unlink(frame)                          # review-log retention beat us to it
    state.groups["a"] = g
    state.pan_limit_recall_at["a"] = 1150
    with caplog.at_level("INFO", logger="tapo_monitor.monitor"):
        _run_sampler(app, state, 1271, sent, monkeypatch)
    assert sent == []
    assert "reason=hold_expired" in caplog.text


def test_expired_hold_rescue_failed_delivery_not_recorded(monkeypatch, tmp_path, caplog):
    sent = []
    app = _sampler_app(threshold=0.3, motion_send=0.6)
    state = daemon.MonitorState()
    g, frame = _rescue_group(tmp_path)
    state.groups["a"] = g
    state.pan_limit_recall_at["a"] = 1150
    with caplog.at_level("INFO", logger="tapo_monitor.monitor"):
        _run_sampler(app, state, 1271, sent, monkeypatch, delivered=False)
    assert [img for img, _cap in sent] == [frame]         # attempted
    assert ("a", "motion") not in state.last_alert        # but no cooldown for a failure
    assert "telegram=false" in caplog.text
    assert "reason=hold_rescue_recall" in caplog.text


def test_sampler_grab_failure_counts_attempt(monkeypatch):
    sent = []
    app = _sampler_app()
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    _run_sampler(app, state, 1035, sent, monkeypatch, snap=None)
    assert sent == []
    g = state.groups["a"]
    assert g["frames"] == 1                  # attempt consumed, schedule advanced
    assert g["next_due"] == 1035 + 30


def test_sampler_cooldown_blocks_and_closes(monkeypatch):
    sent = []
    app = _sampler_app()
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    state.last_alert[("a", "confirmed")] = 1030   # fresh confirmed alert
    _run_sampler(app, state, 1035, sent, monkeypatch, score=0.9)
    assert sent == []
    assert state.groups["a"]["sent"] is True      # this walk already alerted


def test_score_for_none_without_url():
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    assert daemon.score_for(app.cameras[0]) is None


def test_score_for_maps_result_and_failure(monkeypatch):
    app = _sampler_app(threshold=0.4)
    camera_cfg = app.cameras[0]
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, img, timeout=10, tiles=1, **kw: {"person": 0.2, "animal": 0.6})
    assert daemon.score_for(camera_cfg)("/tmp/x.jpg") == 0.2
    monkeypatch.setattr(daemon.scorer, "score_image", lambda url, img, timeout=10, tiles=1, **kw: None)
    assert daemon.score_for(camera_cfg)("/tmp/x.jpg") is None


def test_loop_step_runs_sampler_every_tick(monkeypatch):
    app = _sampler_app()
    calls = []
    daemon.loop_step(
        app, {}, daemon.MonitorState(), now=1000, secrets={},
        last_control=1000, control_interval=60,
        run_control=lambda *a, **k: {}, watchdog=lambda *a, **k: None,
        monitor=lambda *a, **k: None, drain=lambda *a, **k: None,
        sample=lambda *a, **k: calls.append(k["now"]))
    assert calls == [1000]

def test_loop_step_runs_review_digest_every_tick():
    app = _sampler_app()
    calls = []
    daemon.loop_step(
        app, {}, daemon.MonitorState(), now=1000, secrets={"telegram_token": "t"},
        last_control=1000, control_interval=60,
        run_control=lambda *a, **k: {}, watchdog=lambda *a, **k: None,
        monitor=lambda *a, **k: None, drain=lambda *a, **k: None,
        sample=lambda *a, **k: None,
        digest=lambda *, now, secrets, app=None, state=None: calls.append(
            (now, secrets["telegram_token"], app is not None, state is not None)))
    # app and state travel with it now: the digest carries the fleet snapshot
    assert calls == [(1000, "t", True, True)]


def test_pending_scorer_picks_frame_above_threshold(monkeypatch):
    sent = []
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
                                    "scorer": {"url": "http://127.0.0.1:1/score",
                                               "threshold": 0.4}}]})
    state = daemon.MonitorState()
    scores = {"/tmp/sd-1.jpg": 0.1, "/tmp/sd-2.jpg": 0.9}
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, img, timeout=10, tiles=1, **kw: {"person": scores[img], "animal": 0.0})

    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        return ["/tmp/sd-1.jpg", "/tmp/sd-2.jpg"]

    def snapshot_for(cfg_):
        return lambda cam, ev: None

    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent,
                 monkeypatch, groq=lambda *a, **k: "Person at door")
    assert len(sent) == 1
    assert sent[0][0] == "/tmp/sd-2.jpg"           # first frame ABOVE threshold wins
    assert "Person at door" in sent[0][1]          # Groq captioned the approved frame


def test_pending_scorer_all_below_threshold_drops(monkeypatch):
    sent = []
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
                                    "scorer": {"url": "http://127.0.0.1:1/score",
                                               "threshold": 0.4}}]})
    state = daemon.MonitorState()
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, img, timeout=10, tiles=1, **kw: {"person": 0.05, "animal": 0.0})

    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        return ["/tmp/sd-1.jpg"]

    def snapshot_for(cfg_):
        return lambda cam, ev: None

    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": True}]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent, monkeypatch)
    assert sent == []


def test_pending_scorer_failure_passes_frame_through(monkeypatch):
    sent = []
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
                                    "scorer": {"url": "http://127.0.0.1:1/score",
                                               "threshold": 0.4}}]})
    state = daemon.MonitorState()
    monkeypatch.setattr(daemon.scorer, "score_image", lambda url, img, timeout=10, tiles=1, **kw: None)

    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        return ["/tmp/sd-1.jpg"]

    def snapshot_for(cfg_):
        return lambda cam, ev: None

    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent, monkeypatch)
    assert len(sent) == 1



# ── night_only gating ─────────────────────────────────────────────────────────

def _capture_mute(monkeypatch):
    captured = {}
    def fake_run_monitor(cam, c, last_seen, **kw):
        captured["mute"] = kw.get("mute")
        return 42
    monkeypatch.setattr(daemon.monitor, "run_monitor", fake_run_monitor)
    return captured


def test_run_monitor_pass_mutes_night_only_camera_by_day(monkeypatch):
    app = cfg.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10", "night_only": True}]})
    captured = _capture_mute(monkeypatch)
    state = daemon.MonitorState()
    secrets = {"telegram_token": "", "telegram_chat": "", "groq_key": ""}
    daemon.run_monitor_pass(app, {"a": object()}, state, now=1, secrets=secrets,
                            snapshot_for=_no_snapshot, time_str=lambda e: "t", night=False)
    assert captured["mute"] is True
    assert state.last_seen["a"] == 42          # watermark still advanced (silent drain)


def test_run_monitor_pass_honours_faces_ignore_known_from_the_config(monkeypatch):
    # The live pass read the switch from the resolved secrets, which never carry it, so
    # faces.ignore_known silently did nothing on the live path (the SD path read the
    # config and worked).
    captured = {}

    def fake_run_monitor(cam, c, last_seen, **kw):
        captured["ignore_known"] = kw.get("ignore_known")
        return 0

    monkeypatch.setattr(daemon.monitor, "run_monitor", fake_run_monitor)
    app = cfg.load_config_from_dict({"faces": {"names_env": "N", "ignore_known": True},
                                     "cameras": [{"name": "a", "host": "203.0.113.10"}]})
    secrets = {"telegram_token": "", "telegram_chat": "", "groq_key": ""}
    daemon.run_monitor_pass(app, {"a": object()}, daemon.MonitorState(), now=1,
                            secrets=secrets, snapshot_for=_no_snapshot,
                            time_str=lambda e: "t", night=True)
    assert captured["ignore_known"] is True


def test_run_monitor_pass_active_night_only_camera_at_night(monkeypatch):
    app = cfg.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10", "night_only": True}]})
    captured = _capture_mute(monkeypatch)
    state = daemon.MonitorState()
    secrets = {"telegram_token": "", "telegram_chat": "", "groq_key": ""}
    daemon.run_monitor_pass(app, {"a": object()}, state, now=1, secrets=secrets,
                            snapshot_for=_no_snapshot, time_str=lambda e: "t", night=True)
    assert captured["mute"] is False


def test_run_monitor_pass_never_mutes_normal_camera_by_day(monkeypatch):
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    captured = _capture_mute(monkeypatch)
    state = daemon.MonitorState()
    secrets = {"telegram_token": "", "telegram_chat": "", "groq_key": ""}
    daemon.run_monitor_pass(app, {"a": object()}, state, now=1, secrets=secrets,
                            snapshot_for=_no_snapshot, time_str=lambda e: "t", night=False)
    assert captured["mute"] is False


def test_sampler_skips_night_only_camera_by_day(monkeypatch):
    sent = []
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "night_only": True,
                                    "sampler": {"enabled": True},
                                    "scorer": {"url": "http://x/score"}}]})
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    monkeypatch.setattr(daemon.notify, "send_photo", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(daemon, "_safe_unlink", lambda p: None)
    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c", "face_names": {}}
    daemon.process_sampler(app, {"a": object()}, state, now=1035, secrets=secrets,
                           snapshot_for=lambda c: (lambda cam, ev: "/tmp/f.jpg"),
                           time_str=lambda ev: "T", night=False)
    assert sent == []
    assert "a" not in state.groups                  # muted: group dropped, not resurrected later


def test_pending_skips_night_only_camera_by_day(monkeypatch):
    sent = []
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
                                    "night_only": True}]})
    state = daemon.MonitorState()
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": True}]
    called = []
    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        called.append(start_time)
        return ["/tmp/sd.jpg"]
    monkeypatch.setattr(daemon.notify, "send_photo", lambda *a, **k: sent.append(a))
    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c", "face_names": {}}
    daemon.process_pending_sd(app, {"a": object()}, state, now=1080, secrets=secrets,
                              snapshot_for=lambda c: (lambda cam, ev: None),
                              time_str=lambda ev: "T", fetch_frames=fetch_frames, night=False)
    assert sent == []
    assert called == []                              # SD not even fetched by day
    assert state.pending_sd == []                    # entry dropped (won't replay at night)


def test_watchdog_skips_night_only_camera_by_day(monkeypatch):
    app = cfg.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10", "night_only": True}]})
    sent = []
    monkeypatch.setattr(
        daemon.notify, "send_text", lambda tok, chat, msg: sent.append(msg) or True)
    state = daemon.MonitorState()
    state.fail_since["a"] = 0
    secrets = {"telegram_token": "t", "telegram_chat": "c"}
    daemon._watchdog_pass(app, {}, state, now=100000, secrets=secrets, night=False)
    assert sent == []                                # no 🔴 by day for a night_only camera


def test_watchdog_alerts_night_only_camera_at_night(monkeypatch):
    app = cfg.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10", "night_only": True}]})
    sent = []
    monkeypatch.setattr(
        daemon.notify, "send_text", lambda tok, chat, msg: sent.append(msg) or True)
    state = daemon.MonitorState()
    state.fail_since["a"] = 0
    secrets = {"telegram_token": "t", "telegram_chat": "c"}
    daemon._watchdog_pass(app, {}, state, now=100000, secrets=secrets, night=True)
    assert len(sent) == 1 and "unreachable" in sent[0]


# ── quiet_hours gating ────────────────────────────────────────────────────────

def _epoch(y, mo, d, h, mi):
    from datetime import datetime
    return datetime(y, mo, d, h, mi).timestamp()


def test_run_monitor_pass_active_quiet_hours_camera_outside_window(monkeypatch):
    app = cfg.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10", "quiet_hours": "00:30-04:30"}]})
    captured = _capture_mute(monkeypatch)
    state = daemon.MonitorState()
    secrets = {"telegram_token": "", "telegram_chat": "", "groq_key": ""}
    daemon.run_monitor_pass(app, {"a": object()}, state, now=_epoch(2026, 1, 1, 12, 0),
                            secrets=secrets, snapshot_for=_no_snapshot, time_str=lambda e: "t",
                            night=True)
    assert captured["mute"] is False


def test_run_monitor_pass_mutes_quiet_hours_camera_inside_window(monkeypatch):
    app = cfg.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10", "quiet_hours": "00:30-04:30"}]})
    captured = _capture_mute(monkeypatch)
    state = daemon.MonitorState()
    secrets = {"telegram_token": "", "telegram_chat": "", "groq_key": ""}
    daemon.run_monitor_pass(app, {"a": object()}, state, now=_epoch(2026, 1, 1, 2, 0),
                            secrets=secrets, snapshot_for=_no_snapshot, time_str=lambda e: "t",
                            night=False)
    assert captured["mute"] is True


def test_watchdog_alerts_quiet_hours_camera_outside_window(monkeypatch):
    app = cfg.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10", "quiet_hours": "00:30-04:30"}]})
    sent = []
    monkeypatch.setattr(
        daemon.notify, "send_text", lambda tok, chat, msg: sent.append(msg) or True)
    state = daemon.MonitorState()
    state.fail_since["a"] = 0
    secrets = {"telegram_token": "t", "telegram_chat": "c"}
    daemon._watchdog_pass(app, {}, state, now=_epoch(2026, 1, 1, 12, 0), secrets=secrets,
                          night=True)
    assert len(sent) == 1 and "unreachable" in sent[0]


def test_watchdog_skips_quiet_hours_camera_inside_window(monkeypatch):
    app = cfg.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10", "quiet_hours": "00:30-04:30"}]})
    sent = []
    monkeypatch.setattr(
        daemon.notify, "send_text", lambda tok, chat, msg: sent.append(msg) or True)
    state = daemon.MonitorState()
    state.fail_since["a"] = 0
    secrets = {"telegram_token": "t", "telegram_chat": "c"}
    daemon._watchdog_pass(app, {}, state, now=_epoch(2026, 1, 1, 2, 0), secrets=secrets,
                          night=False)
    assert sent == []                                # no 🔴 inside quiet_hours



def test_watchdog_messages_include_uptime_and_outage_duration(monkeypatch):
    app = cfg.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    sent = []
    monkeypatch.setattr(
        daemon.notify, "send_text", lambda tok, chat, msg: sent.append(msg) or True)
    state = daemon.MonitorState()
    secrets = {"telegram_token": "t", "telegram_chat": "c"}

    daemon._watchdog_pass(app, {"a": object()}, state, now=0, secrets=secrets)
    daemon._watchdog_pass(app, {}, state, now=3600, secrets=secrets)
    daemon._watchdog_pass(app, {}, state, now=4500, secrets=secrets)
    daemon._watchdog_pass(app, {"a": object()}, state, now=5400, secrets=secrets)

    assert sent == [
        "🔴 camera 'a' unreachable after 1h observed uptime",
        "🟢 camera 'a' back online after 30m outage",
    ]


def test_watchdog_says_when_outage_notifications_went_out(monkeypatch, caplog):
    # Only failed deliveries logged, so a delivered 🔴/🟢 left no trace in the journal —
    # same gap the review digest had.
    app = cfg.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    monkeypatch.setattr(daemon.notify, "send_text", lambda tok, chat, msg: True)
    state = daemon.MonitorState()
    secrets = {"telegram_token": "t", "telegram_chat": "c"}

    with caplog.at_level("INFO", logger="tapo_monitor.daemon"):
        daemon._watchdog_pass(app, {"a": object()}, state, now=0, secrets=secrets)
        daemon._watchdog_pass(app, {}, state, now=3600, secrets=secrets)
        daemon._watchdog_pass(app, {}, state, now=4500, secrets=secrets)
        daemon._watchdog_pass(app, {"a": object()}, state, now=5400, secrets=secrets)

    assert "outage alert sent for a" in caplog.messages
    assert "recovery notice sent for a" in caplog.messages


def test_watchdog_uses_ping_health_independently_from_api_client(monkeypatch):
    app = cfg.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    sent = []
    monkeypatch.setattr(
        daemon.notify, "send_text", lambda tok, chat, msg: sent.append(msg) or True)
    state = daemon.MonitorState()
    secrets = {"telegram_token": "t", "telegram_chat": "c"}

    state.network_reachable["a"] = True
    daemon._watchdog_pass(app, {}, state, now=0, secrets=secrets)
    assert state.online_since["a"] == 0
    assert state.fail_since == {}

    state.network_reachable["a"] = False
    daemon._watchdog_pass(app, {}, state, now=1000, secrets=secrets)
    daemon._watchdog_pass(app, {}, state, now=1900, secrets=secrets)
    assert len(sent) == 1 and "unreachable" in sent[0]

    state.network_reachable["a"] = True
    daemon._watchdog_pass(app, {}, state, now=2000, secrets=secrets)
    assert len(sent) == 2 and "back online after 16m 40s outage" in sent[1]


def test_watchdog_retries_failed_outage_delivery(monkeypatch):
    app = cfg.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    state = daemon.MonitorState()
    state.network_reachable["a"] = False
    state.fail_since["a"] = 0
    results = iter((False, True))
    sent = []

    def send_text(token, chat, message):
        sent.append(message)
        return next(results)

    monkeypatch.setattr(daemon.notify, "send_text", send_text)
    secrets = {"telegram_token": "t", "telegram_chat": "c"}

    daemon._watchdog_pass(app, {}, state, now=1000, secrets=secrets)
    assert "a" not in state.outage_alerted
    daemon._watchdog_pass(app, {}, state, now=1001, secrets=secrets)

    assert len(sent) == 2
    assert state.outage_alerted["a"] is True


def test_watchdog_retries_failed_recovery_delivery(monkeypatch):
    app = cfg.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    state = daemon.MonitorState()
    state.network_reachable["a"] = True
    state.fail_since["a"] = 0
    state.outage_alerted["a"] = True
    results = iter((False, True))
    sent = []

    def send_text(token, chat, message):
        sent.append(message)
        return next(results)

    monkeypatch.setattr(daemon.notify, "send_text", send_text)
    secrets = {"telegram_token": "t", "telegram_chat": "c"}

    daemon._watchdog_pass(app, {}, state, now=1000, secrets=secrets)
    assert state.recovery_pending["a"] == 1000
    daemon._watchdog_pass(app, {}, state, now=1001, secrets=secrets)

    assert len(sent) == 2
    assert "a" not in state.recovery_pending


def test_watchdog_persists_only_when_durable_health_changes(monkeypatch, tmp_path):
    app = cfg.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    state = daemon.MonitorState()
    state.health_path = str(tmp_path / "health.json")
    state.network_reachable["a"] = True
    saved = []
    monkeypatch.setattr(
        daemon.health, "save_state",
        lambda path, current, logger=None: saved.append((path, daemon.health.snapshot(current))))
    secrets = {"telegram_token": "t", "telegram_chat": "c"}

    daemon._watchdog_pass(app, {}, state, now=100, secrets=secrets)
    daemon._watchdog_pass(app, {}, state, now=200, secrets=secrets)

    assert len(saved) == 1
    assert saved[0][0] == state.health_path
    assert saved[0][1]["online_since"] == {"a": 100}


def test_loop_step_passes_night_to_detection_passes():
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    seen = {}
    daemon.loop_step(
        app, {}, daemon.MonitorState(), now=1000, secrets={},
        last_control=1000, control_interval=60,
        run_control=lambda *a, **k: {},
        watchdog=lambda *a, **k: seen.__setitem__("wd", k.get("night")),
        monitor=lambda *a, **k: seen.__setitem__("mon", k.get("night")),
        drain=lambda *a, **k: seen.__setitem__("drain", k.get("night")),
        sample=lambda *a, **k: seen.__setitem__("sample", k.get("night")),
        is_night=lambda: True)
    assert seen == {"mon": True, "sample": True, "drain": True}


def _twin_snapshot(*, vehicle=False):
    def available(value):
        return {"state": "available", "value": value}

    return {
        "schema_version": 1,
        "groups": {
            "basic": {"info": available({"model": "test"})},
            "storage": {"sd_card": available({"status": "normal"})},
            "detection": {
                "person": available({"enabled": "on"}),
                "vehicle": available({"enabled": "on" if vehicle else "off"}),
                "motion": available({"sensitivity": 60}),
            },
            "track": {"auto_target": available({"enabled": "on"})},
        },
    }


def _twin_app(*, drift_alerts=False):
    return cfg.load_config_from_dict({
        "observability": {
            "digital_twin": True,
            "probe_interval": 60,
            "drift_alerts": drift_alerts,
        },
        "cameras": [{"name": "a", "host": "203.0.113.10"}],
    })


def _twin_state():
    state = daemon.MonitorState()
    state.network_reachable["a"] = True
    state.events_reachable["a"] = True
    state.rtsp_reachable["a"] = True
    state.desired_plans["a"] = daemon.CameraPlan(
        autotrack_on=True,
        rain_parked=False,
        motion_sensitivity=60,
        smarttrack=("person",),
        preset=None,
    )
    return state


def test_digital_twin_reuses_client_and_respects_probe_interval():
    app = _twin_app()
    state = _twin_state()
    camera_client = object()
    seen = []

    def probe(client):
        seen.append(client)
        return _twin_snapshot()

    daemon.process_digital_twin(
        app, {"a": camera_client}, state, now=100, secrets={}, probe=probe)
    daemon.process_digital_twin(
        app, {"a": camera_client}, state, now=130, secrets={}, probe=probe)

    assert seen == [camera_client]
    assert state.twin_fleet["a"]["health"]["status"] == "ok"
    assert state.twin_fleet["a"]["drift"]["counts"]["drift"] == 0


@pytest.mark.parametrize("sources, expected", [(["lastalarm"], "ok"), (["getevents"], "degraded")])
def test_digital_twin_empty_card_slot_is_ok_only_for_a_card_less_camera(sources, expected):
    # 2026-10-21: a C545D without a card, on the lastalarm source by design, kept every
    # digest orange as "control drift / degraded" because its slot reported offline.
    app = cfg.load_config_from_dict({
        "observability": {"digital_twin": True, "probe_interval": 60},
        "cameras": [{"name": "a", "host": "203.0.113.10", "detection": {"sources": sources}}],
    })
    state = _twin_state()
    snapshot = _twin_snapshot()
    snapshot["groups"]["storage"]["sd_card"]["value"] = [
        {"hd_info_1": {"detect_status": "offline", "status": "offline", "free_space": "0B"}}]

    daemon.process_digital_twin(app, {"a": object()}, state, now=100, secrets={},
                                probe=lambda client: snapshot)

    assert state.twin_fleet["a"]["health"]["layers"]["storage"] == expected


def test_digital_twin_deduplicates_drift_and_reports_recovery(monkeypatch):
    app = _twin_app(drift_alerts=True)
    state = _twin_state()
    messages = []
    monkeypatch.setattr(
        daemon.notify, "send_text",
        lambda token, chat, message: messages.append(message) or True,
    )
    snapshots = iter((_twin_snapshot(vehicle=True), _twin_snapshot(vehicle=True),
                      _twin_snapshot(vehicle=False)))
    secrets = {"telegram_token": "t", "telegram_chat": "c"}

    for now in (100, 160, 220):
        daemon.process_digital_twin(
            app, {"a": object()}, state, now=now, secrets=secrets,
            probe=lambda client: next(snapshots),
        )

    assert len(messages) == 2
    assert "configuration drift" in messages[0]
    assert "recovered" in messages[1]
    assert state.twin_alerted["a"] == set()


def test_digital_twin_says_when_drift_alerts_went_out(monkeypatch, caplog):
    # The 2026-09-01 fleet review could not tell from the journal whether drift alerts
    # were ever delivered: only the Telegram message existed, and only failures logged.
    # Mirror the review digest — say the delivery out loud, kind and camera, no body.
    app = _twin_app(drift_alerts=True)
    state = _twin_state()
    monkeypatch.setattr(daemon.notify, "send_text", lambda token, chat, message: True)
    snapshots = iter((_twin_snapshot(vehicle=True), _twin_snapshot(vehicle=False)))
    secrets = {"telegram_token": "t", "telegram_chat": "c"}

    with caplog.at_level("INFO", logger="tapo_monitor.daemon"):
        for now in (100, 160):
            daemon.process_digital_twin(
                app, {"a": object()}, state, now=now, secrets=secrets,
                probe=lambda client: next(snapshots),
            )

    assert any(message.startswith("drift alert sent for a: ")
               for message in caplog.messages)
    assert "drift recovery sent for a" in caplog.messages


def test_digital_twin_stays_quiet_about_undelivered_drift_alerts(monkeypatch, caplog):
    # The journal line means "delivered", not "attempted" — a swallowed send must not
    # leave a trace that reads as a delivery.
    app = _twin_app(drift_alerts=True)
    state = _twin_state()
    monkeypatch.setattr(daemon.notify, "send_text", lambda token, chat, message: False)
    secrets = {"telegram_token": "t", "telegram_chat": "c"}

    with caplog.at_level("INFO", logger="tapo_monitor.daemon"):
        daemon.process_digital_twin(
            app, {"a": object()}, state, now=100, secrets=secrets,
            probe=lambda client: _twin_snapshot(vehicle=True),
        )

    assert not any("sent" in message for message in caplog.messages)


def test_digital_twin_probe_failure_isolated_and_throttled():
    app = _twin_app()
    state = _twin_state()
    calls = []

    def broken_probe(client):
        calls.append(client)
        raise RuntimeError("broken probe")

    daemon.process_digital_twin(
        app, {"a": object()}, state, now=100, secrets={}, probe=broken_probe)
    daemon.process_digital_twin(
        app, {"a": object()}, state, now=130, secrets={}, probe=broken_probe)

    assert len(calls) == 1
    assert state.twin_fleet == {}


def test_loop_step_preserves_control_plan_for_digital_twin():
    app = _twin_app()
    state = daemon.MonitorState()
    plan = daemon.CameraPlan(True, False, 60, ("person",), None)
    seen = []

    daemon.loop_step(
        app, {}, state, now=100, secrets={}, last_control=None, control_interval=60,
        run_control=lambda *args, **kwargs: {"a": plan},
        watchdog=lambda *args, **kwargs: None,
        monitor=lambda *args, **kwargs: None,
        drain=lambda *args, **kwargs: None,
        sample=lambda *args, **kwargs: None,
        guard=lambda *args, **kwargs: None,
        inspect=lambda app, clients, current, **kwargs:
            seen.append(current.desired_plans["a"]),
        connect_factory=lambda *args: None,
        is_night=lambda: True,
    )

    assert seen == [plan]


def test_motion_sd_short_window_retries_full_span(monkeypatch):
    app = cfg.load_config_from_dict({
        "groq": {},
        "cameras": [{"name": "a", "host": "203.0.113.10",
                     "sd_snapshot": True, "sd_motion": True,
                     "sd_span_cap": 120, "sd_motion_span_cap": 48,
                     "scorer": {"url": "http://scorer"}}],
    })
    assert daemon.sd_followup_spans(
        app.cameras[0], {"start_time": 1000, "end_time": 1120}, "motion") == (48, 120)
    state = daemon.MonitorState()
    state.pending_sd = [{"camera": "a", "etype": "motion",
                         "event": {"start_time": 1000, "end_time": 1120},
                         "due_at": 0, "live_sent": False,
                         "span": 48, "full_span": 120}]
    calls = []
    monkeypatch.setattr(daemon, "score_for", lambda _cfg: lambda _path: 0.01)

    def fetch_frames(_cfg, _start, span=None, out_dir=None):
        calls.append(span)
        return ["/tmp/sd.jpg"]

    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c",
               "face_names": {}}
    daemon.process_pending_sd(app, {"a": object()}, state, now=1200,
                              secrets=secrets, fetch_frames=fetch_frames)
    assert calls == [48]


def test_default_snapshot_skips_the_twin_when_grab_is_already_delivery_width(
        monkeypatch, tmp_path):
    # A substream that is natively 1280 wide has no detail to gain: the "native" grab
    # returned the same frame, so there is nothing to reduce and no twin to carry.
    grabbed = tmp_path / "snap.jpg"
    grabbed.write_bytes(b"jpeg")
    monkeypatch.setattr(daemon.snapshot, "capture_rtsp", lambda url, **kw: str(grabbed))
    monkeypatch.setattr(daemon.snapshot, "image_size", lambda p: (1280, 720))
    monkeypatch.setattr(daemon, "resolve_rtsp_credentials", lambda cfg: ("u", "p"))

    def _no_downscale(*a, **k):
        raise AssertionError("must not downscale a frame already at delivery width")

    monkeypatch.setattr(daemon, "_reduced", _no_downscale)

    out = daemon._default_snapshot(_cam(crop_to_subject=True, crop_from_native=True))(
        None, None)

    assert str(out) == str(grabbed)
    assert getattr(out, "native", None) is None


def test_default_snapshot_carries_native_height_on_the_twin(monkeypatch, tmp_path):
    # The crop clamps its scaled rect against the original's bounds, so the height has
    # to travel with the width.
    native = tmp_path / "native.jpg"
    native.write_bytes(b"4k")
    scene = tmp_path / "scene.jpg"
    scene.write_bytes(b"1280")
    monkeypatch.setattr(daemon.snapshot, "capture_rtsp", lambda url, **kw: str(native))
    monkeypatch.setattr(daemon.snapshot, "image_size", lambda p: (3840, 2160))
    monkeypatch.setattr(daemon, "_reduced",
                        lambda src, out_dir, run=None, width=None: str(scene))
    monkeypatch.setattr(daemon, "resolve_rtsp_credentials", lambda cfg: ("u", "p"))

    out = daemon._default_snapshot(_cam(crop_to_subject=True, crop_from_native=True))(
        None, None)

    assert out.native == str(native)
    assert out.native_width == 3840
    assert out.native_height == 2160


def test_compute_crop_keeps_a_usefully_wide_portrait_zoom():
    # A standing figure is naturally taller than the scene. It needs to remain a zoom,
    # not expand all the way to 16:9 just to match neighbouring photos in the chat.
    _, _, cw, ch = daemon.compute_crop([953, 192, 1000, 321], 1280, 720)
    assert cw / ch >= 1.2, f"portrait zoom widened too much: {cw}x{ch}"


def test_compute_crop_caps_widening_and_never_returns_a_noodle():
    # Reaching 16:9 here would need 1095px of a 1280 frame — the zoom would vanish. The
    # widen stops at the minimum ratio instead, which is enough to kill the sliver.
    _, _, cw, ch = daemon.compute_crop([0, 185, 60, 527], 1280, 720)
    assert cw / ch >= 2 / 3 - 0.01, f"noodle: {cw}x{ch}"
    assert cw <= 0.60 * 1280, f"widen cap exceeded: {cw}"


def test_compute_crop_never_narrows_an_already_wide_crop():
    _, _, cw, _ = daemon.compute_crop([972, 25, 1026, 117], 1280, 720)
    assert cw >= 281, "widening must never shrink the existing width"


def test_compute_crop_rounds_instead_of_truncating():
    # 0.22 * 1280 = 281.6 -> 282. Truncation quietly shaved a pixel off every crop.
    _, _, cw, _ = daemon.compute_crop([600, 300, 610, 320], 1280, 720)
    assert cw == 282


def test_compute_crop_keeps_the_rect_inside_the_frame_after_widening():
    # A tall box hard against the right edge: widening must not push the rect out.
    x, y, cw, ch = daemon.compute_crop([1240, 100, 1275, 600], 1280, 720)
    assert 0 <= x and x + cw <= 1280
    assert 0 <= y and y + ch <= 720


def test_compute_crop_clips_an_overflowing_detector_box():
    # Detector coordinates may run past an edge; only the visible subject should guide
    # the crop, otherwise the centre can be pulled outside the actual image.
    x, y, cw, ch = daemon.compute_crop([-50, 100, 40, 300], 1280, 720)
    assert x == 0 and y >= 0 and x + cw <= 1280 and y + ch <= 720


def test_compute_crop_rejects_a_box_outside_the_frame():
    assert daemon.compute_crop([-80, 100, -10, 300], 1280, 720) is None


def test_crop_for_subject_clamps_the_scaled_rect_inside_the_native_frame(tmp_path):
    # Scaling assumes the native frame has the scored frame's aspect ratio. A rotation or
    # a letterboxed stream breaks that, and an overflowing rect only shows up as a failed
    # ffmpeg and an alert quietly missing its zoom — so clamp instead.
    cam = _cam(crop_to_subject=True, crop_from_native=True,
               scorer={"url": "http://x/score", "tiles": 2})
    small = tmp_path / "small.jpg"
    small.write_bytes(b"jpeg-1280")
    native = tmp_path / "native.jpg"
    native.write_bytes(b"jpeg-native")
    scored = {"person": 0.9, "box": [1200, 600, 1270, 715], "w": 1280, "h": 720}
    captured = {}

    def fake_ffmpeg(image, out_path, rect):
        captured["rect"] = rect
        open(out_path, "w").write("crop")

    out = daemon.crop_for_subject(cam, str(small), str(tmp_path), score_result=scored,
                                  run_ffmpeg=fake_ffmpeg, source=str(native),
                                  source_width=3840, source_height=2000)

    x, y, cw, ch = captured["rect"]
    assert x >= 0 and y >= 0
    assert x + cw <= 3840, f"rect overflows native width: {captured['rect']}"
    assert y + ch <= 2000, f"rect overflows native height: {captured['rect']}"
    assert out != str(small)


def test_crop_for_subject_infers_native_height_when_not_given(tmp_path):
    # Older callers pass only the width; the scale factor then implies the height, which
    # is right whenever the aspect ratio is preserved.
    cam = _cam(crop_to_subject=True, crop_from_native=True,
               scorer={"url": "http://x/score", "tiles": 2})
    small = tmp_path / "small.jpg"
    small.write_bytes(b"jpeg-1280")
    native = tmp_path / "native.jpg"
    native.write_bytes(b"jpeg-3840")
    scored = {"person": 0.9, "box": [100, 100, 200, 300], "w": 1280, "h": 720}
    captured = {}

    def fake_ffmpeg(image, out_path, rect):
        captured["rect"] = rect
        open(out_path, "w").write("crop")

    daemon.crop_for_subject(cam, str(small), str(tmp_path), score_result=scored,
                            run_ffmpeg=fake_ffmpeg, source=str(native), source_width=3840)

    plain = daemon.compute_crop(scored["box"], 1280, 720)
    assert captured["rect"] == tuple(round(v * 3.0) for v in plain)


def test_crop_for_subject_scales_native_coordinates_per_axis(tmp_path):
    cam = _cam(crop_to_subject=True, crop_from_native=True,
               scorer={"url": "http://x/score", "tiles": 2})
    small, native = tmp_path / "small.jpg", tmp_path / "native.jpg"
    small.write_bytes(b"jpeg-small")
    native.write_bytes(b"jpeg-native")
    scored = {"person": 0.9, "box": [100, 100, 200, 300], "w": 1280, "h": 720}
    captured = {}

    def fake_ffmpeg(image, out_path, rect):
        captured["rect"] = rect
        open(out_path, "w").write("crop")

    daemon.crop_for_subject(cam, str(small), str(tmp_path), score_result=scored,
                            run_ffmpeg=fake_ffmpeg, source=str(native),
                            source_width=2560, source_height=2160)

    plain = daemon.compute_crop(scored["box"], 1280, 720)
    assert captured["rect"] == (plain[0] * 2, plain[1] * 3,
                                plain[2] * 2, plain[3] * 3)


def test_run_monitor_pass_live_alert_goes_through_the_cropping_sender(monkeypatch, tmp_path):
    # The wiring, not the pieces: the live pass must reach send_alert_photo, so a
    # crop_to_subject camera zooms on the live path too and the sent log keeps the scene.
    app = cfg.load_config_from_dict({"cameras": [{
        "name": "a", "host": "203.0.113.10", "crop_to_subject": True,
        "scorer": {"url": "http://x/score"},
    }]})
    cam = _FakeEventCam([[{"start_time": 100, "events_1": 524290, "alarm_type": 2}]])
    frame = tmp_path / "live.jpg"
    frame.write_bytes(b"\xff\xd8LIVE")
    cropped = []

    monkeypatch.setattr(daemon, "crop_for_subject",
                        lambda *a, **k: cropped.append(a[1]) or a[1])
    monkeypatch.setattr(daemon.notify, "send_photo", lambda *a, **k: True)
    monkeypatch.setattr(daemon.monitor.enrich, "groq_describe", lambda *a, **k: "a person")
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda *a, **k: {"person": 0.9, "box": [1, 2, 3, 4], "w": 100, "h": 100})

    state = daemon.MonitorState()
    secrets = {"telegram_token": "t", "telegram_chat": "c", "groq_key": "k"}
    daemon.run_monitor_pass(app, {"a": cam}, state, now=1, secrets=secrets,
                            snapshot_for=lambda c: (lambda _cam, _ev: str(frame)),
                            time_str=lambda e: "t")

    assert cropped == [str(frame)], "live alert never reached crop_for_subject"


def test_send_alert_photo_records_camera_and_score_in_the_index(monkeypatch, tmp_path):
    # End to end through the real send path: the index line must name the camera, so a
    # two-camera host can tell from the archive which one fired.
    cam = _cam(name="yard")
    frame = tmp_path / "scene.jpg"
    frame.write_bytes(b"\xff\xd8SCENE")
    archive = tmp_path / "sent"
    monkeypatch.setenv("TAPO_SENT_LOG_DIR", str(archive))
    monkeypatch.setattr(daemon.notify.urllib.request, "urlopen",
                        lambda req, timeout=None: _Resp(b'{"ok":true}'))

    daemon.send_alert_photo(cam, {"telegram_token": "t", "telegram_chat": "c"},
                            str(frame), "caption",
                            score=daemon.scorer.SubjectScore(0.77, 0.31))

    rec = json.loads((archive / "index.jsonl").read_text().strip())
    assert rec["camera"] == "yard"
    assert rec["person"] == 0.77
    assert rec["animal"] == 0.31


def test_crop_for_subject_honours_the_cameras_min_frac(tmp_path):
    # A lower floor is the only lever left once the subject is centred: it decides how
    # much scene surrounds a distant person, and it is per-camera.
    cam = _cam(crop_to_subject=True, crop_min_frac=0.12,
               scorer={"url": "http://x/score", "tiles": 2})
    src = tmp_path / "frame.jpg"
    src.write_bytes(b"jpeg")
    result = {"person": 0.9, "box": [600, 300, 640, 400], "w": 1280, "h": 720}
    captured = {}
    def fake_ffmpeg(image, out_path, rect):
        captured["rect"] = rect
        open(out_path, "w").write("crop")
    daemon.crop_for_subject(cam, str(src), str(tmp_path),
                            score_result=result, run_ffmpeg=fake_ffmpeg)
    # 0.12 * 1280 = 153.6 -> 154, against the 282 the 0.22 default would force.
    assert captured["rect"][2] == 154, captured["rect"]


# ── hubpoll: clips indexed on the hub become scored alerts ───────────────────

HUB_CAMS = [{"alias": "gate", "device_id": "DEV1", "mac": "AABBCCDDEEFF",
             "model": "C410", "hub_storage": True, "record_24h": False}]


def _hub_app(cooldown=0, **overrides):
    cam = {"name": "gate", "host": "192.0.2.50",
           "detection": {"sources": ["hubpoll"]},
           "hub_host": "192.0.2.60", "go2rtc_src": "gate",
           "enrich": {"groq": False}}
    cam.update(overrides)
    return cfg.load_config_from_dict({"alerts": {"cooldown": cooldown}, "cameras": [cam]})


class _FakeHub:
    """A hub client answering scripted clip batches."""

    def __init__(self, cameras=None, clips=(), connected=True):
        self.cameras = list(HUB_CAMS if cameras is None else cameras)
        self.batches = list(clips)
        self.connected = connected
        self.list_calls = 0
        self.searches = []

    def list_cameras(self, now):
        self.list_calls += 1
        return list(self.cameras)

    def search_clips(self, device_id, mac, since, until, now):
        self.searches.append((device_id, mac, since, until))
        return list(self.batches.pop(0)) if self.batches else []


def _hub_for(hub):
    def factory(cfg_, state, now):
        return hub
    return factory


def _clip(start, end=None):
    return {"start_time": float(start), "end_time": float(end or start + 11),
            "video_type": "2"}


def _frames(tmp_path, results=None):
    """Build frame_for(cfg); ``results`` may inject misses as None entries."""
    queue = list(results or [])
    calls = []

    def frame_for(_cfg):
        def grab():
            calls.append(1)
            outcome = queue.pop(0) if queue else "ok"
            if outcome is None:
                return None
            path = tmp_path / f"frame{len(calls)}.jpg"
            path.write_bytes(b"jpegbytes")
            return str(path)
        return grab
    frame_for.calls = calls
    return frame_for


def _hub_secrets():
    return {"telegram_token": "t", "telegram_chat": "c", "groq_key": ""}


def _scores(*values):
    """An injectable score_for yielding the given scores (None = scorer unavailable)."""
    queue = list(values)

    def score_for(_cfg):
        def score(_image):
            return queue.pop(0) if queue else None
        return score
    return score_for


def test_hubpoll_first_pass_arms_the_cursor_without_replaying_history(monkeypatch, tmp_path):
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app()
    hub = _FakeHub(clips=[[_clip(500)]])
    state = daemon.MonitorState()

    daemon.run_hubpoll_pass(app, {}, state, now=1000, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))

    assert counter.photos == 0          # a day of old clips must not arrive at startup
    assert state.hub_cursor["gate"] == 1000
    assert hub.searches == []


def test_hubpoll_sends_one_alert_per_fresh_clip(monkeypatch, tmp_path):
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app()
    hub = _FakeHub(clips=[[_clip(1100), _clip(1200)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000

    daemon.run_hubpoll_pass(app, {}, state, now=1300, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))

    assert counter.photos == 2
    assert hub.searches == [("DEV1", "AABBCCDDEEFF", 1000, 1300)]
    assert state.hub_cursor["gate"] == 1200


def test_hubpoll_captions_the_clip_time_not_the_send_time(monkeypatch, tmp_path):
    captions = []
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda token, chat, path, caption, **k: captions.append(caption) or True)
    app = _hub_app()
    hub = _FakeHub(clips=[[_clip(1100)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000

    daemon.run_hubpoll_pass(app, {}, state, now=9999, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            time_str=lambda clip: f"clip@{int(clip['start_time'])}",
                            clip_frame_for=_clip_frames(tmp_path))

    assert captions and "clip@1100" in captions[0]


def test_hubpoll_caption_names_the_camera_only_when_asked(monkeypatch, tmp_path):
    captions = []
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda token, chat, path, caption, **k: captions.append(caption) or True)
    for opt_in in (False, True):
        app = _hub_app(caption_camera=True) if opt_in else _hub_app()
        hub = _FakeHub(clips=[[_clip(1100)]])
        state = daemon.MonitorState()
        state.hub_cursor["gate"] = 1000
        daemon.run_hubpoll_pass(app, {}, state, now=1300, secrets=_hub_secrets(),
                                hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                                time_str=lambda clip: "T",
                                clip_frame_for=_clip_frames(tmp_path))
    assert captions[0].startswith("👁 T")
    assert captions[1].startswith("👁 gate · T")


def test_hubpoll_does_not_reprocess_a_clip_it_already_sent(monkeypatch, tmp_path):
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app()
    # The hub answers the same clip again on the next poll; the cursor must exclude it.
    hub = _FakeHub(clips=[[_clip(1100)], [_clip(1100)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000

    daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))
    daemon.run_hubpoll_pass(app, {}, state, now=1400, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))

    assert counter.photos == 1
    assert hub.searches[1][2] == 1100        # second poll starts at the advanced cursor


def test_hubpoll_honours_the_poll_interval(monkeypatch, tmp_path):
    monkeypatch.setattr(daemon.notify, "send_photo", lambda *a, **k: True)
    app = _hub_app(hub_poll_interval=60)
    hub = _FakeHub(clips=[[], []])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000

    daemon.run_hubpoll_pass(app, {}, state, now=1100, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))
    daemon.run_hubpoll_pass(app, {}, state, now=1130, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))
    assert len(hub.searches) == 1            # 30s < 60s: the hub is left alone
    daemon.run_hubpoll_pass(app, {}, state, now=1161, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))
    assert len(hub.searches) == 2


def test_hubpoll_drops_a_frame_below_the_scorer_threshold(monkeypatch, tmp_path):
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app(scorer={"url": "http://scorer/score", "threshold": 0.5})
    hub = _FakeHub(clips=[[_clip(1100)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000

    daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path), score_for=_scores(0.2))

    assert counter.photos == 0
    assert state.hub_cursor["gate"] == 1100


def test_hubpoll_sends_a_frame_above_the_scorer_threshold(monkeypatch, tmp_path):
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app(scorer={"url": "http://scorer/score", "threshold": 0.5})
    hub = _FakeHub(clips=[[_clip(1100)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000

    daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path), score_for=_scores(0.9))
    assert counter.photos == 1


def test_hubpoll_passes_a_frame_through_when_the_scorer_is_unavailable(monkeypatch, tmp_path):
    # A scorer outage must not silence the site: the same passthrough the other paths use.
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app(scorer={"url": "http://scorer/score", "threshold": 0.5})
    hub = _FakeHub(clips=[[_clip(1100)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000

    daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path), score_for=_scores(None))
    assert counter.photos == 1


def test_hubpoll_cooldown_rate_limits_a_burst(monkeypatch, tmp_path):
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app(cooldown=120)
    hub = _FakeHub(clips=[[_clip(1100), _clip(1130)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000

    daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))
    assert counter.photos == 1
    assert state.hub_cursor["gate"] == 1130   # both clips consumed, one delivered


def test_hubpoll_resolves_the_camera_addressing_once(monkeypatch, tmp_path):
    monkeypatch.setattr(daemon.notify, "send_photo", lambda *a, **k: True)
    app = _hub_app()
    hub = _FakeHub(clips=[[], []])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000

    daemon.run_hubpoll_pass(app, {}, state, now=1100, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))
    daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))

    assert hub.list_calls == 1                 # cached: the hub is asked once, not per tick
    assert state.hub_devices["gate"]["device_id"] == "DEV1"


def test_hubpoll_disables_a_camera_the_hub_records_24_7(monkeypatch, tmp_path, caplog):
    """A continuously-recording camera (e.g. C460) must not alert on every segment."""
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app()
    always_on = [{**HUB_CAMS[0], "model": "C460", "record_24h": True}]
    hub = _FakeHub(cameras=always_on, clips=[[_clip(1100)], [_clip(1200)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000

    with caplog.at_level("WARNING"):
        daemon.run_hubpoll_pass(app, {}, state, now=1100, secrets=_hub_secrets(),
                                hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                                clip_frame_for=_clip_frames(tmp_path))
        daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                                hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                                clip_frame_for=_clip_frames(tmp_path))

    assert counter.photos == 0
    assert hub.searches == []                  # never even asked for clips
    assert state.hub_cursor["gate"] == 1000     # cursor untouched, nothing was consumed
    assert sum("24/7" in r.message for r in caplog.records) == 1   # warned once, not per tick


def test_hubpoll_is_quiet_when_the_hub_cannot_be_reached(monkeypatch, tmp_path):
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app()
    hub = _FakeHub(cameras=[], connected=False)   # session down: no device list, no clips
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000

    daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))

    assert counter.photos == 0
    assert state.events_reachable["gate"] is False
    assert state.hub_cursor["gate"] == 1000       # nothing is lost while the hub is away


def test_hubpoll_mutes_a_night_only_camera_by_day_but_keeps_the_cursor_moving(
        monkeypatch, tmp_path):
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app(night_only=True)
    hub = _FakeHub(clips=[[_clip(1100), _clip(1150)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000

    daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(), night=False,
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))

    assert counter.photos == 0
    assert state.hub_cursor["gate"] == 1150   # drained, so dusk does not replay the day


def test_hubpoll_ignores_cameras_that_do_not_use_the_source(monkeypatch, tmp_path):
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    hub = _FakeHub(clips=[[_clip(1100)]])
    state = daemon.MonitorState()

    daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))

    assert hub.list_calls == 0 and hub.searches == []
    assert state.hub_cursor == {}


def test_watchdog_ignores_a_sleeping_hubpoll_camera(monkeypatch):
    # A battery camera fails ICMP nearly always; that is health, not an outage.
    sent = []
    monkeypatch.setattr(daemon.notify, "send_text", lambda t, c, text: sent.append(text) or True)
    app = _hub_app()
    state = daemon.MonitorState()
    state.network_reachable["gate"] = False

    daemon._watchdog_pass(app, {}, state, now=0, secrets=_hub_secrets())
    daemon._watchdog_pass(app, {}, state, now=100_000, secrets=_hub_secrets())

    assert sent == []


def test_loop_step_runs_the_hubpoll_pass():
    app = _hub_app()
    state = daemon.MonitorState()
    calls = []

    daemon.loop_step(
        app, {}, state, now=1000, secrets=_hub_secrets(), last_control=1000,
        control_interval=60,
        run_control=lambda *a, **k: {}, watchdog=lambda *a, **k: None,
        monitor=lambda *a, **k: None, drain=lambda *a, **k: None,
        sample=lambda *a, **k: None, guard=lambda *a, **k: None,
        inspect=lambda *a, **k: None, digest=lambda **k: None,
        is_night=lambda: True,
        hubpoll=lambda *a, **k: calls.append("hubpoll"),
    )
    assert calls == ["hubpoll"]


def test_connect_camera_does_not_log_into_a_hubpoll_camera(monkeypatch):
    from tapo_monitor import camera as camera_mod
    pinged = []
    monkeypatch.setattr(camera_mod, "ping_reachable",
                        lambda host, **k: pinged.append(host) or True)
    monkeypatch.setattr(camera_mod, "connect",
                        lambda factory: (_ for _ in ()).throw(AssertionError("logged in")))
    app = _hub_app()
    state = daemon.MonitorState()
    clients = {}

    client, err = daemon._connect_camera(clients, state, 0)(app.cameras[0])

    assert client is None and clients == {}
    assert pinged == []          # a sleeping camera is not worth a ping either


# ── hubpoll frame fallback: the clip stored on the hub ───────────────────────

def _clip_frames(tmp_path, results=None):
    """Build clip_frame_for(cfg); ``results`` may inject failures as None entries."""
    queue = list(results or [])
    calls = []

    def clip_frame_for(_cfg, _device):
        def fetch(clip):
            calls.append(clip["start_time"])
            outcome = queue.pop(0) if queue else "ok"
            if outcome is None:
                return None
            path = tmp_path / f"clipframe{len(calls)}.jpg"
            path.write_bytes(b"clipjpeg")
            return str(path)
        return fetch
    clip_frame_for.calls = calls
    return clip_frame_for


def test_hubpoll_takes_the_frame_from_the_stored_clip(monkeypatch, tmp_path):
    # The clip IS the event: it carries the moment of detection and downloads in seconds.
    # A live grab happens 20-30s later, when the camera is usually asleep again and the
    # scene is empty — the empty-scene false alert this project has already paid for once.
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app()
    hub = _FakeHub(clips=[[_clip(1100)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000
    clip_frames = _clip_frames(tmp_path)
    live_frames = _frames(tmp_path)

    daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=live_frames,
                            clip_frame_for=clip_frames)

    assert counter.photos == 1
    assert clip_frames.calls == [1100.0]
    assert live_frames.calls == []          # the live path is not even touched


def test_hubpoll_falls_back_to_a_live_frame_when_the_clip_download_fails(
        monkeypatch, tmp_path):
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app()
    hub = _FakeHub(clips=[[_clip(1100)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000
    live_frames = _frames(tmp_path)

    daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=live_frames,
                            clip_frame_for=_clip_frames(tmp_path, [None, None]))

    assert counter.photos == 1
    assert live_frames.calls == [1]         # the sidecar rescued the event


def test_hubpoll_skips_the_clip_when_neither_frame_path_works(monkeypatch, tmp_path):
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app()
    hub = _FakeHub(clips=[[_clip(1100)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000

    daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path, [None]),
                            clip_frame_for=_clip_frames(tmp_path, [None, None]))

    assert counter.photos == 0                 # never a blank alert
    assert state.hub_cursor["gate"] == 1100    # and not retried forever


def test_hubpoll_scores_a_clip_frame_like_any_other(monkeypatch, tmp_path):
    # The fallback must not become a way past the scorer.
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app(scorer={"url": "http://scorer/score", "threshold": 0.5})
    hub = _FakeHub(clips=[[_clip(1100)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000

    daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path, [None]),
                            clip_frame_for=_clip_frames(tmp_path), score_for=_scores(0.1))

    assert counter.photos == 0


# ── releasing the hub's session slot on shutdown ─────────────────────────────

class _HeldClient:
    def __init__(self, fail=False):
        self.closed = False
        self._fail = fail

    def close(self):
        if self._fail:
            raise OSError("session already gone")
        self.closed = True


def test_close_hub_clients_closes_every_held_session():
    # A session left dangling keeps occupying the hub, which only tolerates one.
    state = daemon.MonitorState()
    first, second = _HeldClient(), _HeldClient()
    state.hub_clients = {"hub-a": first, "hub-b": second}

    daemon.close_hub_clients(state)

    assert (first.closed, second.closed) == (True, True)
    assert state.hub_clients == {}


def test_close_hub_clients_survives_a_session_that_refuses_to_close():
    state = daemon.MonitorState()
    good = _HeldClient()
    state.hub_clients = {"hub-a": _HeldClient(fail=True), "hub-b": good}

    daemon.close_hub_clients(state)          # must not raise on the way out

    assert good.closed is True
    assert state.hub_clients == {}


def test_hubpoll_retries_the_clip_download_once_before_the_live_frame(monkeypatch, tmp_path):
    # The download is a few seconds and the clip is the only frame that matches the event,
    # so a transient failure is worth one retry before settling for a live grab that may
    # show an empty scene. Observed in production: three failures in a row that the same
    # call reproduced fine a minute later.
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app()
    hub = _FakeHub(clips=[[_clip(1100)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000
    clip_frames = _clip_frames(tmp_path, [None])      # first call fails, second succeeds
    live_frames = _frames(tmp_path)

    daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=live_frames,
                            clip_frame_for=clip_frames)

    assert counter.photos == 1
    assert clip_frames.calls == [1100.0, 1100.0]      # retried the clip
    assert live_frames.calls == []                    # never needed the sidecar


def test_hubpoll_gives_up_on_the_clip_after_one_retry(monkeypatch, tmp_path):
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app()
    hub = _FakeHub(clips=[[_clip(1100)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000
    clip_frames = _clip_frames(tmp_path, [None, None])
    live_frames = _frames(tmp_path)

    daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=live_frames,
                            clip_frame_for=clip_frames)

    assert counter.photos == 1
    assert len(clip_frames.calls) == 2                # two attempts, not more
    assert live_frames.calls == [1]                   # then the sidecar rescued it


# ── hubpoll prerequisites ────────────────────────────────────────────────────


def test_hubpoll_decoder_warning_names_the_camera_when_the_decoder_is_missing():
    warning = daemon.hubpoll_decoder_warning(_hub_app(), available=False)
    assert warning is not None
    assert "gate" in warning and "ffmpeg" in warning


def test_hubpoll_decoder_warning_is_silent_when_the_decoder_is_present():
    assert daemon.hubpoll_decoder_warning(_hub_app(), available=True) is None


def test_hubpoll_decoder_warning_is_silent_without_a_hubpoll_camera():
    app = cfg.load_config_from_dict({"cameras": [{"name": "c", "host": "203.0.113.10"}]})
    assert daemon.hubpoll_decoder_warning(app, available=False) is None


def test_score_for_passes_the_pseudonymous_source_id(monkeypatch):
    # The scorer groups its per-source metrics on this header. It is a hash of the
    # camera name, never the name itself.
    calls = []
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, image, **kw: calls.append((url, image, kw)) or
                        {"person": 0.9, "animal": 0.0})
    camera = _cam(scorer={"url": "http://127.0.0.1:8765/score", "threshold": 0.4})

    assert daemon.score_for(camera)("/tmp/frame.jpg") == 0.9

    url, image, kwargs = calls[0]
    assert (url, image) == ("http://127.0.0.1:8765/score", "/tmp/frame.jpg")
    assert kwargs["source_id"] == daemon.scorer.source_id_for_camera("c")
    assert "c" not in kwargs["source_id"]


def test_crop_for_subject_passes_the_pseudonymous_source_id(monkeypatch):
    calls = []
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, image, **kw: calls.append(kw) or None)
    camera = _cam(scorer={"url": "http://127.0.0.1:8765/score", "threshold": 0.4},
                  crop_to_subject=True)

    daemon.crop_for_subject(camera, "/tmp/frame.jpg", "/tmp")

    assert calls[0]["source_id"] == daemon.scorer.source_id_for_camera("c")


def test_inert_preset_warning_names_static_cameras_that_set_a_night_preset():
    # A static camera parks at day_preset around the clock, so night_preset is the key
    # that never runs on one. It still reads as if a second view were being held.
    app = cfg.load_config_from_dict({"cameras": [
        {"name": "yard", "host": "203.0.113.10", "role": "static",
         "tracking": {"day_preset": "4", "night_preset": "5"}},
        {"name": "front", "host": "203.0.113.11", "role": "tracking",
         "tracking": {"day_preset": "1", "night_preset": "2"}},
        {"name": "gate", "host": "203.0.113.12", "role": "static",
         "tracking": {"day_preset": "4"}},
    ]})

    warning = daemon.inert_preset_warning(app)

    assert "static camera(s) yard:" in warning     # tracking role excluded
    assert "gate" not in warning                   # day_preset on a static camera is held


def test_inert_preset_warning_is_none_when_no_static_camera_sets_a_night_preset():
    app = cfg.load_config_from_dict({"cameras": [
        {"name": "yard", "host": "203.0.113.10", "role": "static",
         "tracking": {"day_preset": "4"}},
        {"name": "front", "host": "203.0.113.11", "tracking": {"night_preset": "2"}}]})

    assert daemon.inert_preset_warning(app) is None


# ── pan-limit window: frames the camera recorded while its aim was off ────────
def _pending_scored(frames):
    """app+state+fetch for an SD follow-up whose frames go through the scorer."""
    app = cfg.load_config_from_dict({
        "groq": {},
        "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
                     "scorer": {"url": "http://127.0.0.1:1/score", "threshold": 0.5}}],
    })
    state = daemon.MonitorState()

    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        return list(frames)

    state.pending_sd.append({"camera": "a", "etype": "person", "event": {"start_time": 1000},
                             "span": 30, "full_span": 30, "due_at": 0, "live_sent": True})
    return app, state, fetch_frames


def _score_recorder(monkeypatch, scored, person=0.9):
    monkeypatch.setattr(
        daemon.scorer, "score_image",
        lambda url, path, **k: scored.append(path) or {"person": person, "animal": 0.0})


@pytest.mark.parametrize("source", ["sd", "recording"])
def test_pending_sd_skips_a_frame_recorded_while_the_lens_was_out_of_bounds(source, monkeypatch, caplog):
    # 2026-09-02 04:36:59: the guard pulled a camera off the scaffolding it had drifted
    # onto, and two minutes later the SD follow-up scored a frame recorded *during* that
    # swing at 0.63 and delivered the IR-lit netting as a person. Correcting the aim
    # cannot unrecord what the card already holds, so such frames must not be scored.
    sent, scored = [], []
    inside, after = "/tmp/sdf_1000_1_00_at1000.jpg", "/tmp/sdf_1000_1_18_at1018.jpg"
    app, state, fetch_frames = _pending_scored([inside, after])
    app.cameras[0].snapshot_source = source
    daemon._record_out_of_bounds(state, "a", 1002.0, 6)
    _score_recorder(monkeypatch, scored)

    with caplog.at_level("INFO", logger="tapo_monitor.monitor"):
        _run_pending(app, state, {"a": object()}, 1300, fetch_frames,
                     lambda cfg_: (lambda cam, ev: None), sent, monkeypatch)

    assert scored == [after], "the out-of-bounds frame must never reach the scorer"
    assert [img for img, _ in sent] == [after]
    assert any("reason=panlimit_window" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("source", ["sd", "recording"])
def test_pending_sd_scores_a_frame_whose_name_carries_no_capture_time(source, monkeypatch):
    # An unparseable name means "unknown", and unknown must be scored: a naming change or
    # an older queued entry must never cost a real detection.
    sent, scored = [], []
    app, state, fetch_frames = _pending_scored(["/tmp/sdf_1000_1_00.jpg"])
    app.cameras[0].snapshot_source = source
    daemon._record_out_of_bounds(state, "a", 1002.0, 6)
    _score_recorder(monkeypatch, scored)

    _run_pending(app, state, {"a": object()}, 1300, fetch_frames,
                 lambda cfg_: (lambda cam, ev: None), sent, monkeypatch)

    assert scored == ["/tmp/sdf_1000_1_00.jpg"]
    assert len(sent) == 1


@pytest.mark.parametrize("source", ["sd", "recording"])
def test_pending_sd_is_unaffected_when_the_guard_never_fired(source, monkeypatch):
    sent, scored = [], []
    app, state, fetch_frames = _pending_scored(["/tmp/sdf_1000_1_00_at1000.jpg"])
    app.cameras[0].snapshot_source = source
    _score_recorder(monkeypatch, scored)

    _run_pending(app, state, {"a": object()}, 1300, fetch_frames,
                 lambda cfg_: (lambda cam, ev: None), sent, monkeypatch)

    assert scored == ["/tmp/sdf_1000_1_00_at1000.jpg"]
    assert len(sent) == 1


def test_out_of_bounds_window_opens_a_whole_poll_interval_before_the_recall():
    # The poll is the only evidence of when the lens left: it was inside at the previous
    # one, so everything since then is suspect, not just the instant of the recall.
    state = daemon.MonitorState()
    daemon._record_out_of_bounds(state, "a", 1000.0, 6)

    assert daemon._in_panlimit_window(state, "a", 993.9) is False  # before the last good poll
    assert daemon._in_panlimit_window(state, "a", 994.0) is True   # that poll itself
    assert daemon._in_panlimit_window(state, "a", 996.0) is True
    assert daemon._in_panlimit_window(state, "a", 1000.0) is True
    assert daemon._in_panlimit_window(state, "a", 1005.0) is True   # lens still travelling
    assert daemon._in_panlimit_window(state, "a", 1005.5) is False
    assert daemon._in_panlimit_window(state, "b", 1000.0) is False


def test_out_of_bounds_windows_are_bounded():
    # A guard firing seventeen times a night must not grow the state without limit.
    state = daemon.MonitorState()
    for tick in range(50):
        daemon._record_out_of_bounds(state, "a", 1000.0 + tick, 6)

    assert len(state.pan_limit_out_of_bounds["a"]) == daemon.PANLIMIT_WINDOW_KEEP
    assert daemon._in_panlimit_window(state, "a", 1049.0) is True   # newest kept


def test_expired_hold_rescued_when_recall_follows_in_same_loop_step(monkeypatch, tmp_path, caplog):
    # loop_step runs monitor -> sample -> guard with one shared now value. A live
    # hold followed seconds later by a physical recall therefore has equal stamps.
    sent = []
    app = _sampler_app(threshold=0.3, motion_send=0.6)
    state = daemon.MonitorState()
    group, frame = _rescue_group(tmp_path, held_at=1100)
    order = []

    def hold(*args, now, **kwargs):
        order.append("hold")
        group["hold_at"] = now
        state.groups["a"] = group

    def recall(*args, now, **kwargs):
        order.append("recall")
        state.pan_limit_recall_at["a"] = now

    def noop(*args, **kwargs):
        pass

    daemon.loop_step(
        app, {}, state, now=1100, secrets={}, last_control=1100,
        control_interval=60, monitor=hold, sample=noop, drain=noop,
        hubpoll=noop, guard=recall, digest=noop, is_night=lambda: True)
    assert order == ["hold", "recall"]
    assert group["hold_at"] == state.pan_limit_recall_at["a"]
    with caplog.at_level("INFO", logger="tapo_monitor.monitor"):
        _run_sampler(app, state, 1271, sent, monkeypatch)
    assert [image for image, _caption in sent] == [frame]
    assert "reason=hold_rescue_recall" in caplog.text
    assert "hold_expired" not in caplog.text


@pytest.mark.parametrize("source", ["sd", "recording"])
def test_panlimit_filtered_batch_never_uses_blind_live_fallback(source, monkeypatch):
    sent, scored, grabbed = [], [], []
    app, state, fetch = _pending_scored(["/tmp/frame_at1000.jpg"])
    app.cameras[0].snapshot_source = source
    state.pending_sd[0]["live_sent"] = False
    daemon._record_out_of_bounds(state, "a", 1002, 6)
    _score_recorder(monkeypatch, scored)

    _run_pending(app, state, {"a": object()}, 1300, fetch,
                 lambda cfg_: (lambda cam, ev: grabbed.append(True)), sent, monkeypatch)

    assert not scored and not sent and not grabbed


# ── night dwell: back_time + the preset-recall hold ──────────────────────────

def test_plan_carries_the_dwell_only_where_tracking_runs():
    # back_time is the firmware's return timer for a track. A tracking camera tracks only
    # at night, so the dwell belongs to the same branch as night_preset: by day there is
    # no track to come back from and nothing to configure.
    cam = _cam(tracking={"night_preset": "2", "back_time": 180})

    assert daemon.plan_camera(cam, night=True, rain_active=False).back_time == 180
    assert daemon.plan_camera(cam, night=False, rain_active=False).back_time is None


def test_plan_drops_the_dwell_when_rain_parks_the_camera():
    # storm_park turns tracking off for the night. A parked camera is in the day shape:
    # it holds a preset and does not track, so the dwell must not travel with the plan.
    cam = _cam(tracking={"night_preset": "2", "back_time": 180},
               weather={"storm_park": True, "strategy": "lower_sensitivity"})

    assert daemon.plan_camera(cam, night=True, rain_active=True).back_time is None


def test_hold_due_keeps_the_lens_on_a_fresh_subject():
    assert daemon.hold_due(last_event_at=100, now=140, hold_seconds=180, held_since=None) is True


def test_hold_due_releases_once_the_events_stop():
    # The subject is gone: nothing is being watched, so the camera goes home.
    assert daemon.hold_due(last_event_at=100, now=300, hold_seconds=180, held_since=None) is False


def test_hold_due_is_off_when_the_camera_has_no_dwell_configured():
    assert daemon.hold_due(last_event_at=100, now=110, hold_seconds=0, held_since=None) is False


def test_hold_due_has_never_seen_an_event():
    assert daemon.hold_due(last_event_at=None, now=110, hold_seconds=180, held_since=None) is False


def test_hold_due_caps_one_uninterrupted_stretch():
    # A through-location produces events all evening, and each one re-arms the hold. Without
    # a cap the preset would never be recalled again — and on this fleet that recall is the
    # only thing that corrects tilt (pan_limit.tilt is deliberately off). So a single
    # unbroken hold ends after hold_seconds even while events keep arriving.
    assert daemon.hold_due(last_event_at=295, now=300, hold_seconds=180, held_since=100) is False
    assert daemon.hold_due(last_event_at=295, now=270, hold_seconds=180, held_since=100) is True


def test_apply_plan_holds_the_recall_while_tracking_at_night(monkeypatch):
    # The point of the whole change: auto-track has swung the lens onto somebody and the
    # control pass must not yank it back mid-passage, or the SD clip the user actually
    # watches shows the empty home view instead of the subject.
    FakeCam, tracking = _nightvision_fakecam()
    monkeypatch.setattr(tracking._time, "sleep", lambda _: None)
    recalled = []

    class CountingCam(FakeCam):
        def setPreset(self, preset):
            recalled.append(preset)

    plan = daemon.plan_camera(_cam(tracking={"night_preset": "2"}),
                              night=True, rain_active=False)
    assert plan.autotrack_on is True

    daemon.apply_plan(CountingCam(), plan, hold=True)

    assert recalled == []


def test_apply_plan_never_holds_the_recall_by_day(monkeypatch):
    # THE regression this test exists for. By day auto-track is off and the 60 s recall is
    # the ONLY thing that repairs the aim: one camera sat pointed at asphalt for two days
    # (2026-08-18..20) because nothing could bring it back. A hold that leaked into the day
    # would rebuild exactly that failure, silently.
    FakeCam, tracking = _nightvision_fakecam()
    monkeypatch.setattr(tracking._time, "sleep", lambda _: None)
    recalled = []

    class CountingCam(FakeCam):
        def setPreset(self, preset):
            recalled.append(preset)

    plan = daemon.plan_camera(_cam(tracking={"day_preset": "4", "night_preset": "2"}),
                              night=False, rain_active=False)
    assert plan.autotrack_on is False

    daemon.apply_plan(CountingCam(), plan, hold=True)

    assert recalled == ["4"]


def test_apply_plan_never_holds_the_recall_for_a_rain_parked_camera(monkeypatch):
    # A storm-parked camera is in the day shape at night: tracking off, holding a preset.
    # Nothing is being followed, so there is nothing to keep the lens on.
    FakeCam, tracking = _nightvision_fakecam()
    monkeypatch.setattr(tracking._time, "sleep", lambda _: None)
    recalled = []

    class CountingCam(FakeCam):
        def setPreset(self, preset):
            recalled.append(preset)

    plan = daemon.plan_camera(
        _cam(tracking={"day_preset": "4", "night_preset": "2"},
             weather={"storm_park": True, "strategy": "lower_sensitivity"}),
        night=True, rain_active=True)
    assert plan.autotrack_on is False

    daemon.apply_plan(CountingCam(), plan, hold=True)

    assert recalled == ["4"]


def test_cameras_holding_recall_tracks_the_stretch(monkeypatch):
    app = cfg.load_config_from_dict({"cameras": [
        {"name": "yard", "host": "203.0.113.10",
         "tracking": {"night_preset": "2", "track_hold": 180}},
    ]})
    state = daemon.MonitorState()
    state.last_seen["yard"] = 1000

    assert daemon.cameras_holding_recall(app, state, now=1010) == {"yard"}
    assert state.recall_hold_since["yard"] == 1010

    # The stretch is measured from where it started, not from the newest event, so a
    # passage that keeps firing events still lets the recall through once the cap passes.
    state.last_seen["yard"] = 1185
    assert daemon.cameras_holding_recall(app, state, now=1190) == set()
    assert "yard" not in state.recall_hold_since


def test_cameras_holding_recall_ignores_a_camera_without_the_setting():
    app = cfg.load_config_from_dict({"cameras": [
        {"name": "yard", "host": "203.0.113.10", "tracking": {"night_preset": "2"}},
    ]})
    state = daemon.MonitorState()
    state.last_seen["yard"] = 1000

    assert daemon.cameras_holding_recall(app, state, now=1010) == set()


def test_run_once_holds_the_recall_for_a_camera_that_is_still_tracking(monkeypatch):
    # Wiring test on purpose, same reason as the privacy one above: apply_plan can hold
    # perfectly and change nothing in production if the control pass never says which
    # cameras are on a subject. This project has shipped that dead shape twice.
    from tapo_monitor import tracking
    monkeypatch.setattr(tracking._time, "sleep", lambda _: None)
    app = cfg.load_config_from_dict({"cameras": [
        {"name": "yard", "host": "203.0.113.10",
         "tracking": {"night_preset": "2", "track_hold": 180}},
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
            return {"enabled": "on", "back_time": "30"}

    cam = FakeCam()
    daemon.run_once(app, now=1, connect=lambda c: (cam, None),
                    is_night=lambda: True, is_raining=lambda *a, **k: False,
                    hold={"yard"})
    assert recalled == []

    daemon.run_once(app, now=1, connect=lambda c: (cam, None),
                    is_night=lambda: True, is_raining=lambda *a, **k: False,
                    hold=set())
    assert recalled == ["2"]


def test_inert_dwell_warning_names_a_hold_no_back_time_backs_up():
    app = cfg.load_config_from_dict({"cameras": [
        {"name": "yard", "host": "203.0.113.10", "tracking": {"track_hold": 180}},
    ]})
    warning = daemon.inert_dwell_warning(app)
    assert warning is not None and "yard" in warning


def test_inert_dwell_warning_quiet_when_both_halves_are_set():
    app = cfg.load_config_from_dict({"cameras": [
        {"name": "yard", "host": "203.0.113.10",
         "tracking": {"track_hold": 180, "back_time": 180}},
    ]})
    assert daemon.inert_dwell_warning(app) is None


def test_inert_dwell_warning_quiet_for_a_camera_with_no_dwell():
    app = cfg.load_config_from_dict({"cameras": [
        {"name": "yard", "host": "203.0.113.10"},
    ]})
    assert daemon.inert_dwell_warning(app) is None


# ── hubpoll: delivery retry queue and cursor persistence ─────────────────────

def _flaky_send(monkeypatch, outcomes):
    calls = []
    queue = list(outcomes)
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda *a, **k: calls.append(1) or (queue.pop(0) if queue else True))
    return calls


def _hub_fail_once(tmp_path, monkeypatch, outcomes):
    calls = _flaky_send(monkeypatch, outcomes)
    app = _hub_app()
    hub = _FakeHub(clips=[[_clip(1100)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000
    daemon.run_hubpoll_pass(app, {}, state, now=1300, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))
    return app, state, calls


def test_hubpoll_failed_delivery_is_queued_and_retried(monkeypatch, tmp_path):
    app, state, calls = _hub_fail_once(tmp_path, monkeypatch, [False])
    assert state.hub_cursor["gate"] == 1100
    assert len(state.pending_hub) == 1 and len(calls) == 1
    entry = state.pending_hub[0]
    assert os.path.exists(entry["image"])
    daemon.process_pending_hub(app, state, now=1310, secrets=_hub_secrets())
    assert len(calls) == 1                       # not yet due
    daemon.process_pending_hub(app, state, now=1361, secrets=_hub_secrets())
    assert len(calls) == 2 and state.pending_hub == []
    assert not os.path.exists(entry["image"])


def test_hub_retry_queued_before_a_restart_is_delivered_once_after_it(monkeypatch, tmp_path):
    # The hub cursor is already past the clip, so the retry queue is the only copy of this
    # alert; a deploy restart used to drop it.
    from tapo_monitor import runtime_state
    app, state, calls = _hub_fail_once(tmp_path, monkeypatch, [False])
    path = tmp_path / "runtime.json"
    runtime_state.save(path, runtime_state.snapshot(state), now=1300)

    restarted = daemon.MonitorState()
    runtime_state.load(path, restarted, now=1320)
    daemon.process_pending_hub(app, restarted, now=1361, secrets=_hub_secrets())
    daemon.process_pending_hub(app, restarted, now=1500, secrets=_hub_secrets())
    assert len(calls) == 2 and restarted.pending_hub == []


def test_hubpoll_retry_gives_up_after_max_attempts(monkeypatch, tmp_path):
    app, state, calls = _hub_fail_once(tmp_path, monkeypatch, [False] * 10)
    image = state.pending_hub[0]["image"]
    now = 1300
    for _ in range(10):
        now += daemon.HUB_RETRY_DELAY
        daemon.process_pending_hub(app, state, now=now, secrets=_hub_secrets())
    assert len(calls) == daemon.HUB_RETRY_MAX_ATTEMPTS
    assert state.pending_hub == [] and not os.path.exists(image)


def test_hubpoll_retry_drops_after_ttl(monkeypatch, tmp_path):
    app, state, calls = _hub_fail_once(tmp_path, monkeypatch, [False])
    image = state.pending_hub[0]["image"]
    daemon.process_pending_hub(app, state, now=1300 + daemon.HUB_PENDING_TTL + 1,
                               secrets=_hub_secrets())
    assert len(calls) == 1 and state.pending_hub == [] and not os.path.exists(image)


def test_hubpoll_pass_drains_pending_queue(monkeypatch, tmp_path):
    app, state, calls = _hub_fail_once(tmp_path, monkeypatch, [False])
    daemon.run_hubpoll_pass(app, {}, state, now=1400, secrets=_hub_secrets(),
                            hub_for=_hub_for(_FakeHub()), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))
    assert len(calls) == 2 and state.pending_hub == []


def test_hub_cursor_persists_and_clamps_age(tmp_path):
    path = str(tmp_path / "sub" / "hub_cursor.json")
    assert daemon.save_hub_cursor(path, {"gate": 90000.0, "old": 1.0})
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"
    got = daemon.load_hub_cursor(path, now=100000.0)
    assert got["gate"] == 90000.0
    assert got["old"] == 100000.0 - daemon.HUB_CURSOR_MAX_AGE
    assert daemon.load_hub_cursor(str(tmp_path / "missing.json"), 5) == {}
    (tmp_path / "bad.json").write_text("{nope")
    assert daemon.load_hub_cursor(str(tmp_path / "bad.json"), 5) == {}


def test_hubpoll_pass_saves_cursor_and_restored_cursor_replays_gap(monkeypatch, tmp_path):
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app()
    path = str(tmp_path / "hub_cursor.json")
    state = daemon.MonitorState()
    state.hub_cursor_path = path
    hub = _FakeHub()
    daemon.run_hubpoll_pass(app, {}, state, now=1000, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))
    assert json.load(open(path))["cursor"] == {"gate": 1000}
    # "restart": new state restores the cursor; a clip from the downtime is alerted
    state2 = daemon.MonitorState()
    state2.hub_cursor = daemon.load_hub_cursor(path, now=1050)
    hub2 = _FakeHub(clips=[[_clip(1020)]])
    daemon.run_hubpoll_pass(app, {}, state2, now=1100, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub2), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))
    assert counter.photos == 1


# ── hubpoll: audit fields, review log, inactivity watchdog ────────────────────

class _LatestHub(_FakeHub):
    """Adds the inactivity query; ``answers`` is a list of (ok, clip) results."""

    def __init__(self, answers, **kw):
        super().__init__(**kw)
        self.answers = list(answers)
        self.latest_calls = 0

    def latest_clip(self, device_id, mac, since, until, now):
        self.latest_calls += 1
        return self.answers.pop(0) if self.answers else (True, None)


DAY = 86400


def _inactive_state(now):
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = now
    state.hub_devices["gate"] = HUB_CAMS[0]
    return state


def _inactive_pass(app, state, hub, now, tmp_path):
    daemon.run_hubpoll_pass(app, {}, state, now=now, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))


def _texts(monkeypatch):
    sent = []
    monkeypatch.setattr(daemon.notify, "send_text",
                        lambda token, chat, text: sent.append(text) or True)
    return sent


def test_inactivity_notice_sent_once_not_every_pass(monkeypatch, tmp_path):
    sent = _texts(monkeypatch)
    now = 100 * DAY
    app = _hub_app(inactivity_alert_days=7)
    state = _inactive_state(now)
    hub = _LatestHub([(True, _clip(now - 10 * DAY))] * 10)
    for i in range(4):
        _inactive_pass(app, state, hub, now + i * (DAY + 1), tmp_path)
    assert len(sent) == 1 and "gate" in sent[0]
    assert hub.latest_calls == 4          # at most one query per day
    # another N days of silence -> a second notice
    _inactive_pass(app, state, hub, now + 8 * DAY + 100, tmp_path)
    assert len(sent) == 2


def test_inactivity_query_at_most_daily(monkeypatch, tmp_path):
    _texts(monkeypatch)
    now = 100 * DAY
    app = _hub_app(inactivity_alert_days=7)
    state = _inactive_state(now)
    hub = _LatestHub([(True, _clip(now - 1 * DAY))] * 5)
    for i in range(5):
        _inactive_pass(app, state, hub, now + i * 3600, tmp_path)
    assert hub.latest_calls == 1


def test_inactivity_resets_after_a_new_clip(monkeypatch, tmp_path):
    sent = _texts(monkeypatch)
    monkeypatch.setattr(daemon.notify, "send_photo", lambda *a, **k: True)
    now = 100 * DAY
    app = _hub_app(inactivity_alert_days=7)
    state = _inactive_state(now)
    hub = _LatestHub([(True, _clip(now - 10 * DAY))])
    _inactive_pass(app, state, hub, now, tmp_path)
    assert len(sent) == 1
    # a clip arrives, then silence again for more than N days (alerted_at < new clip)
    t1 = now + 2 * DAY
    hub.batches = [[_clip(t1 - 100)]]
    hub.answers = [(True, _clip(t1 - 100))]
    _inactive_pass(app, state, hub, t1, tmp_path)
    assert len(sent) == 1
    t2 = t1 + 8 * DAY
    hub.answers = [(True, _clip(t1 - 100))]
    _inactive_pass(app, state, hub, t2, tmp_path)
    assert len(sent) == 2


def test_inactivity_off_by_default_sends_nothing(monkeypatch, tmp_path):
    sent = _texts(monkeypatch)
    now = 100 * DAY
    app = _hub_app()
    state = _inactive_state(now)
    hub = _LatestHub([(True, _clip(now - 50 * DAY))])
    _inactive_pass(app, state, hub, now, tmp_path)
    assert sent == [] and hub.latest_calls == 0


def test_inactivity_failed_query_sends_nothing_and_retries_later(monkeypatch, tmp_path):
    sent = _texts(monkeypatch)
    now = 100 * DAY
    app = _hub_app(inactivity_alert_days=7)
    state = _inactive_state(now)
    hub = _LatestHub([(False, None), (True, _clip(now - 20 * DAY))])
    _inactive_pass(app, state, hub, now, tmp_path)
    assert sent == [] and hub.latest_calls == 1
    _inactive_pass(app, state, hub, now + 60, tmp_path)      # too soon to retry
    assert hub.latest_calls == 1
    _inactive_pass(app, state, hub, now + 3700, tmp_path)
    assert len(sent) == 1


def test_inactivity_muted_camera_is_silent(monkeypatch, tmp_path):
    sent = _texts(monkeypatch)
    now = 100 * DAY
    app = _hub_app(inactivity_alert_days=7, night_only=True)
    state = _inactive_state(now)
    hub = _LatestHub([(True, _clip(now - 20 * DAY))])
    daemon.run_hubpoll_pass(app, {}, state, now=now, secrets=_hub_secrets(), night=False,
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))
    assert sent == []


def test_inactivity_notice_state_persisted_across_restart(monkeypatch, tmp_path):
    sent = _texts(monkeypatch)
    now = 100 * DAY
    app = _hub_app(inactivity_alert_days=7)
    state = _inactive_state(now)
    state.hub_inactive_path = str(tmp_path / "inact.json")
    hub = _LatestHub([(True, _clip(now - 10 * DAY))] * 3)
    _inactive_pass(app, state, hub, now, tmp_path)
    fresh = _inactive_state(now)
    fresh.hub_inactive_alerted = daemon.load_hub_cursor(
        state.hub_inactive_path, now, max_age=float("inf"))
    _inactive_pass(app, fresh, hub, now + DAY + 1, tmp_path)
    assert len(sent) == 1


def test_hub_drop_audit_carries_score_threshold_type_and_length(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(daemon.notify, "send_photo", lambda *a, **k: True)
    app = _hub_app(scorer={"url": "http://scorer/score", "threshold": 0.5})
    hub = _FakeHub(clips=[[_clip(1100, 1112)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000
    with caplog.at_level("INFO"):
        daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                                hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                                clip_frame_for=_clip_frames(tmp_path), score_for=_scores(0.2))
    line = next(r.getMessage() for r in caplog.records if "action=drop" in r.getMessage())
    for part in ("reason=below_threshold", "score=0.2", "threshold=0.5",
                 "video_type=2", "clip_s=12.0"):
        assert part in line
    from tapo_monitor import audit
    assert audit.parse_audit_line(line)["clip_s"] == 12.0


def test_hub_drop_below_threshold_goes_to_review_log(monkeypatch, tmp_path):
    monkeypatch.setattr(daemon.notify, "send_photo", lambda *a, **k: True)
    review = tmp_path / "review"
    monkeypatch.setenv("TAPO_REVIEW_LOG_DIR", str(review))
    app = _hub_app(scorer={"url": "http://scorer/score", "threshold": 0.5})
    hub = _FakeHub(clips=[[_clip(1100)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000
    daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path), score_for=_scores(0.2))
    assert len(list(review.glob("gate_drop*.jpg"))) == 1
    record = json.loads((review / "index.jsonl").read_text())
    assert record["incident"] == "gate-1100" and record["event_start"] == 1100


# ── graceful stop ─────────────────────────────────────────────────────────────

def test_stop_signal_between_ticks_exits_at_once():
    stop = daemon.GracefulStop()
    with pytest.raises(SystemExit):
        stop.handle(15, None)


def test_stop_signal_mid_tick_lets_the_tick_finish():
    # A SIGTERM used to raise inside whatever camera call was running, cutting a preset
    # recall or a Telegram send in half. The first one now waits for the tick boundary.
    stop = daemon.GracefulStop()
    with stop.tick():
        stop.handle(15, None)                    # no raise: the tick runs to its end
    assert stop.requested


def test_second_stop_signal_mid_tick_exits_at_once():
    stop = daemon.GracefulStop()
    with stop.tick():
        stop.handle(15, None)
        with pytest.raises(SystemExit):
            stop.handle(15, None)


def test_shutdown_saves_runtime_state_flushes_the_ledger_and_closes_hubs(tmp_path):
    closed, flushed = [], []

    class Hub:
        def close(self):
            closed.append(1)

    class Handler:
        def flush(self, timeout):
            flushed.append(timeout)
            return True

        def pending(self):
            return 0

    state = daemon.MonitorState()
    state.hub_clients["hub"] = Hub()
    state.ledger_handler = Handler()
    state.runtime_path = str(tmp_path / "runtime.json")
    state.pending_sd.append({"camera": "a", "etype": "person", "event": {"start_time": 1}})
    daemon.shutdown(state, now=1000)
    assert closed == [1] and state.hub_clients == {}
    assert flushed == [daemon.SHUTDOWN_LEDGER_TIMEOUT]
    assert json.loads((tmp_path / "runtime.json").read_text())["pending_sd"]


def test_shutdown_reports_audit_lines_it_could_not_write(caplog):
    class Handler:
        def flush(self, timeout):
            return False

        def pending(self):
            return 7

    state = daemon.MonitorState()
    state.ledger_handler = Handler()
    with caplog.at_level(logging.WARNING, logger="tapo_monitor.daemon"):
        daemon.shutdown(state, now=1000)
    assert "7 audit line(s)" in caplog.text


def test_shutdown_survives_a_failing_hub_close():
    class Hub:
        def close(self):
            raise OSError("gone")

    state = daemon.MonitorState()
    state.hub_clients["hub"] = Hub()
    daemon.shutdown(state, now=1000)
    assert state.hub_clients == {}


def test_read_privacy_parses_the_switch_and_never_guesses_parked():
    from types import SimpleNamespace

    def cam(answer):
        def getter():
            if isinstance(answer, Exception):
                raise answer
            return answer
        return SimpleNamespace(getPrivacyMode=getter)

    assert daemon.read_privacy(cam({"enabled": "on"})) is True
    assert daemon.read_privacy(cam({"enabled": "off"})) is False
    assert daemon.read_privacy(cam({})) is None
    assert daemon.read_privacy(cam(Exception("-40401"))) is None
    assert daemon.read_privacy(SimpleNamespace()) is None


def test_parked_lenses_prefers_the_control_pass_read_over_the_twin():
    state = daemon.MonitorState()
    state.twin_fleet = {"a": {"actual": {"privacy.enabled": True}},
                        "b": {"actual": {"privacy.enabled": False}},
                        "c": {"actual": {"privacy.enabled": True}}}
    state.privacy_seen = {"a": False, "b": True}
    assert daemon.parked_lenses(state) == {"b", "c"}


# ── incident on every archived frame ─────────────────────────────────────────

def _capture_incidents(monkeypatch):
    """Record the incident and the path name each delivery path hands to send_alert_photo."""
    incidents = []
    monkeypatch.setattr(daemon, "send_alert_photo",
                        lambda cfg_, secrets, image, caption, **k:
                        incidents.append((k.get("incident"), k.get("send_path"))) or True)
    return incidents


def test_live_send_names_the_incident(monkeypatch):
    incidents = _capture_incidents(monkeypatch)
    monkeypatch.setattr(daemon.monitor.notify, "is_empty_scene", lambda d: False)
    app = cfg.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10", "enrich": {"groq": False}}]})
    cam = _FakeEventCam([[{"start_time": 100, "event_type": "personDetection"}]])
    daemon.run_monitor_pass(app, {"a": cam}, daemon.MonitorState(), now=1000,
                            secrets={"telegram_token": "t", "telegram_chat": "c",
                                     "groq_key": ""},
                            snapshot_for=lambda c: (lambda cam, ev: "/tmp/x.jpg"),
                            time_str=lambda e: "t")
    assert incidents == [("a-100", "live")]


def test_sampler_send_names_the_incident(monkeypatch):
    incidents = _capture_incidents(monkeypatch)
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    _run_sampler(_sampler_app(), state, 1035, [], monkeypatch, score=0.9)
    assert incidents == [("a-1000", "sampler")]


def test_sd_follow_up_names_the_incident(monkeypatch):
    incidents = _capture_incidents(monkeypatch)
    app, state, fetch_frames, snapshot_for = _pending({}, [])
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, [], monkeypatch)
    assert incidents == [("a-1000", "sd")]


def test_hub_clip_send_and_retry_name_the_incident(monkeypatch, tmp_path):
    app, state, _calls = _hub_fail_once(tmp_path, monkeypatch, [False])
    incidents = _capture_incidents(monkeypatch)
    daemon.process_pending_hub(app, state, now=1361, secrets=_hub_secrets())
    assert incidents == [("gate-1100", "hubpoll_retry")]   # the clip's incident

    incidents.clear()
    hub = _FakeHub(clips=[[_clip(1200)]])
    fresh = daemon.MonitorState()
    fresh.hub_cursor["gate"] = 1100
    daemon.run_hubpoll_pass(app, {}, fresh, now=1300, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))
    assert incidents == [("gate-1200", "hubpoll")]


def test_hold_rescue_names_the_incident(monkeypatch, tmp_path):
    incidents = _capture_incidents(monkeypatch)
    state = daemon.MonitorState()
    state.groups["a"], _frame = _rescue_group(tmp_path)
    state.pan_limit_recall_at["a"] = 1150
    _run_sampler(_sampler_app(threshold=0.3, motion_send=0.6), state, 1271, [], monkeypatch)
    assert incidents == [("a-1000", "hold_rescue")]


def test_sent_log_record_carries_incident_and_event_start(monkeypatch, tmp_path):
    # The whole route: the delivery path's incident reaches the sent-log index.
    monkeypatch.setenv("TAPO_SENT_LOG_DIR", str(tmp_path / "sent"))
    monkeypatch.setattr(daemon.notify, "_post_photo", lambda *a: True)
    frame = tmp_path / "f.jpg"
    frame.write_bytes(b"\xff\xd8FRAME")
    assert daemon.send_alert_photo(_cam(), {"telegram_token": "t", "telegram_chat": "c"},
                                   str(frame), "cap", incident="c-1000", send_path="sd")
    record = json.loads((tmp_path / "sent" / "index.jsonl").read_text())
    assert record["incident"] == "c-1000" and record["event_start"] == 1000
    assert record["path"] == "sd"


def test_live_pass_names_its_path_in_the_sent_log(monkeypatch, tmp_path):
    # The live pass reaches the index through the daemon's send_alert closure.
    monkeypatch.setenv("TAPO_SENT_LOG_DIR", str(tmp_path / "sent"))
    monkeypatch.setattr(daemon.notify, "_post_photo", lambda *a: True)
    monkeypatch.setattr(daemon.monitor.notify, "is_empty_scene", lambda d: False)
    frame = tmp_path / "f.jpg"
    frame.write_bytes(b"\xff\xd8FRAME")
    app = cfg.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10", "enrich": {"groq": False}}]})
    cam = _FakeEventCam([[{"start_time": 100, "event_type": "personDetection"}]])
    daemon.run_monitor_pass(app, {"a": cam}, daemon.MonitorState(), now=1000,
                            secrets={"telegram_token": "t", "telegram_chat": "c",
                                     "groq_key": ""},
                            snapshot_for=lambda c: (lambda cam, ev: str(frame)),
                            time_str=lambda e: "t")
    record = json.loads((tmp_path / "sent" / "index.jsonl").read_text())
    assert (record["incident"], record["path"]) == ("a-100", "live")



# ── log disk floor: one warning per low spell ────────────────────────────────

def _disk_env(tmp_path, floor="1024"):
    (tmp_path / "review").mkdir(exist_ok=True)
    return {"TAPO_REVIEW_LOG_DIR": str(tmp_path / "review"),
            "TAPO_LOG_DISK_MIN_FREE_MB": floor}


def _disk_free(monkeypatch, free_mb):
    monkeypatch.setattr(daemon.sentlog.shutil, "disk_usage",
                        lambda p: type("U", (), {"free": int(free_mb * 1024 * 1024)})())


def _disk_texts(monkeypatch, delivered=True):
    texts = []
    monkeypatch.setattr(daemon.notify, "send_text",
                        lambda tok, chat, text: texts.append(text) or delivered)
    return texts


_DISK_SECRETS = {"telegram_token": "t", "telegram_chat": "c"}


def test_log_disk_warns_once_and_rearms_after_recovery(monkeypatch, tmp_path):
    env = _disk_env(tmp_path)
    texts = _disk_texts(monkeypatch)
    state = daemon.MonitorState()
    step = daemon.LOG_DISK_CHECK_EVERY

    _disk_free(monkeypatch, 500)
    daemon._log_disk_pass(state, now=1000, secrets=_DISK_SECRETS, env=env)
    assert texts == ["💾 log disk low: 500 MB free, below the 1024 MB floor "
                     "(review/pan-limit logs)"]
    daemon._log_disk_pass(state, now=1000 + step, secrets=_DISK_SECRETS, env=env)
    assert len(texts) == 1                      # still low: no repeat

    _disk_free(monkeypatch, 1100)               # above the floor, inside the margin
    daemon._log_disk_pass(state, now=1000 + 2 * step, secrets=_DISK_SECRETS, env=env)
    assert len(texts) == 1

    _disk_free(monkeypatch, 4096)
    daemon._log_disk_pass(state, now=1000 + 3 * step, secrets=_DISK_SECRETS, env=env)
    assert texts[-1] == "✅ log disk recovered: 4096 MB free"

    _disk_free(monkeypatch, 500)                # re-armed: a new low spell warns again
    daemon._log_disk_pass(state, now=1000 + 4 * step, secrets=_DISK_SECRETS, env=env)
    assert len(texts) == 3 and texts[-1].startswith("💾 log disk low")


def test_log_disk_check_is_throttled(monkeypatch, tmp_path):
    env = _disk_env(tmp_path)
    texts = _disk_texts(monkeypatch, delivered=False)
    state = daemon.MonitorState()
    _disk_free(monkeypatch, 500)
    daemon._log_disk_pass(state, now=1000, secrets=_DISK_SECRETS, env=env)
    daemon._log_disk_pass(state, now=1005, secrets=_DISK_SECRETS, env=env)
    assert len(texts) == 1                      # not every tick
    assert state.log_disk_warned is False       # undelivered: retried on the next check
    daemon._log_disk_pass(state, now=1000 + daemon.LOG_DISK_CHECK_EVERY,
                          secrets=_DISK_SECRETS, env=env)
    assert len(texts) == 2


def test_log_disk_floor_zero_or_no_logs_stays_silent(monkeypatch, tmp_path):
    texts = _disk_texts(monkeypatch)
    _disk_free(monkeypatch, 1)
    daemon._log_disk_pass(daemon.MonitorState(), now=1000, secrets=_DISK_SECRETS,
                          env=_disk_env(tmp_path, floor="0"))
    daemon._log_disk_pass(daemon.MonitorState(), now=1000, secrets=_DISK_SECRETS, env={})
    assert texts == []


def test_log_disk_check_never_raises(monkeypatch, tmp_path):
    monkeypatch.setattr(daemon.notify, "send_text", lambda *a: 1 / 0)
    _disk_free(monkeypatch, 1)
    daemon._log_disk_pass(daemon.MonitorState(), now=1000, secrets=_DISK_SECRETS,
                          env=_disk_env(tmp_path))


def test_a_control_pass_closes_the_clients_it_replaces(monkeypatch):
    # A client left open by one control pass must not survive into the next: the loop
    # below keeps its own reference to every client, as leaked references would.
    closed = []
    monkeypatch.setattr(daemon.camera, "close_client", lambda c: closed.append(c))
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    state = daemon.MonitorState()
    old = object()
    cam_clients = {"a": old}
    daemon.loop_step(app, cam_clients, state, now=1000, secrets={}, last_control=0,
                     control_interval=60, run_control=lambda *a, **k: {},
                     watchdog=lambda *a, **k: None, monitor=lambda *a, **k: None,
                     drain=lambda *a, **k: None, sample=lambda *a, **k: None,
                     guard=lambda *a, **k: None, inspect=lambda *a, **k: None,
                     digest=lambda **k: None, hubpoll=lambda *a, **k: None,
                     connect_factory=lambda *a, **k: (lambda c: (None, None)),
                     is_night=lambda: False, privacy_notice=lambda *a, **k: None)
    assert closed == [old] and cam_clients == {}


def _cooldown_case(entries, last_alert):
    app = cfg.load_config_from_dict(
        {"alerts": {"cooldown": 120}, "cameras": [{"name": "a", "host": "203.0.113.10"}]})
    state = daemon.MonitorState()
    state.pending_sd = [{"camera": "a", "etype": "person", "event": {"start_time": 10},
                         **e} for e in entries]
    state.last_alert.update(last_alert)
    return app, app.cameras[0], state


def test_sd_person_waits_out_a_confirmed_delivery_made_after_its_defer():
    app, c, state = _cooldown_case([{"armed_at": 12.0}], {("a", "confirmed"): 155.0})
    assert daemon._sd_within_cooldown(app, c, state, "person", 160.0)
    assert not daemon._sd_within_cooldown(app, c, state, "person", 275.0)   # expired
    assert not daemon._sd_within_cooldown(app, c, state, "motion", 160.0)


def test_sd_person_is_not_held_by_its_own_defer_or_a_motion_alert():
    app, c, state = _cooldown_case([{"armed_at": 12.0}],
                                   {("a", "confirmed"): 12.0, ("a", "motion"): 150.0})
    assert not daemon._sd_within_cooldown(app, c, state, "person", 160.0)


def test_sd_person_queued_by_an_older_daemon_is_sent_as_before():
    app, c, state = _cooldown_case([{}], {("a", "confirmed"): 155.0})
    assert not daemon._sd_within_cooldown(app, c, state, "person", 160.0)


def test_a_delivered_motion_photo_counts_as_a_person_only_at_the_threshold():
    app, c, state = _cooldown_case([{"armed_at": 12.0}], {("a", "confirmed"): 12.0})
    _, on_alert = daemon.alert_gate(state, "a", 120, 150.0)
    on_alert("motion", score=0.44, threshold=0.45)       # nobody on the photo
    on_alert("motion")                                   # unscored
    assert ("a", daemon.PERSON_PHOTO) not in state.last_alert
    assert not daemon._sd_within_cooldown(app, c, state, "person", 160.0)
    on_alert("motion", score=0.45, threshold=0.45)
    assert state.last_alert[("a", daemon.PERSON_PHOTO)] == 150.0
    assert state.last_alert[("a", "confirmed")] == 12.0  # the motion gate is untouched
    assert daemon._sd_within_cooldown(app, c, state, "person", 160.0)
    assert not daemon._sd_within_cooldown(app, c, state, "person", 270.0)   # expired
    assert not daemon._sd_within_cooldown(app, c, state, "motion", 160.0)


def test_the_person_photo_stamp_survives_a_restart(tmp_path):
    app, c, state = _cooldown_case([{"armed_at": 12.0}], {("a", "confirmed"): 12.0})
    _, on_alert = daemon.alert_gate(state, "a", 120, 150.0)
    on_alert("motion", score=0.69, threshold=0.45)
    path = str(tmp_path / "runtime.json")
    assert runtime_state.save(path, runtime_state.snapshot(state), 151.0)
    restored = daemon.MonitorState()
    runtime_state.load(path, restored, 155.0)
    assert daemon._sd_within_cooldown(app, c, restored, "person", 160.0)


# ── sampler.keep_sampling_on_defer: which deliveries finish an open-burst follow-up ──

def _keep_app(cooldown=120):
    return cfg.load_config_from_dict(
        {"alerts": {"cooldown": cooldown},
         "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
                      "scorer": {"url": "http://scorer.invalid/score", "threshold": 0.45},
                      "sampler": {"enabled": True, "keep_sampling_on_defer": True}}]})


def _open_entry(start, **extra):
    return {"camera": "a", "etype": "person", "event": {"start_time": start},
            "keep_sampling": True, "armed_at": start, **extra}


@pytest.mark.parametrize("held_score, marked", [(0.6, True), (0.3, False)])
def test_a_held_frame_send_marks_the_open_burst_only_when_it_showed_a_person(
        monkeypatch, tmp_path, held_score, marked):
    app = _keep_app()
    camera = app.cameras[0]
    state = daemon.MonitorState()
    entry = _open_entry(1000.0)
    state.pending_sd.append(entry)
    frame = tmp_path / "held.jpg"
    frame.write_bytes(b"\xff\xd8held")
    group = {"event": {"start_time": 1030.0}, "started": 1000.0, "hold_path": str(frame),
             "hold_score": held_score}
    monkeypatch.setattr(daemon, "send_alert_photo", lambda *a, **k: True)
    monkeypatch.setattr(daemon, "_caption_describe", lambda *a, **k: "")
    daemon._send_held_frame(app, camera, state, group, now=1200.0,
                            secrets={"groq_key": ""}, time_str=lambda _e: "T",
                            reason="hold_expiry_send", threshold=0.45,
                            send_path="hold_expiry")
    assert bool(entry.get("passage_delivered")) is marked


def test_a_held_frame_send_records_the_passage_start(monkeypatch, tmp_path):
    app = _keep_app()
    camera = app.cameras[0]
    state = daemon.MonitorState()
    frame = tmp_path / "held.jpg"
    frame.write_bytes(b"\xff\xd8held")
    group = {"event": {"start_time": 1030.0}, "started": 1000.0, "hold_path": str(frame),
             "hold_score": 0.9}
    monkeypatch.setattr(daemon, "send_alert_photo", lambda *a, **k: True)
    monkeypatch.setattr(daemon, "_caption_describe", lambda *a, **k: "")
    daemon._send_held_frame(app, camera, state, group, now=1200.0,
                            secrets={"groq_key": ""}, time_str=lambda _e: "T",
                            reason="hold_expiry_send", threshold=0.45,
                            send_path="hold_expiry")
    name = camera.name
    assert state.last_event_start[(name, "motion")] == 1030.0
    assert state.last_event_start[(name, daemon.PERSON_PHOTO)] == 1030.0


@pytest.mark.parametrize("etype, person_photo, marked", [
    ("tamper", False, False), ("pet", False, False), ("motion", False, False),
    ("person", False, False),                  # an unscored person photo
    ("person", True, True), ("motion", True, True), ("tamper", True, True),
])
def test_only_a_photo_that_showed_a_person_marks_the_open_burst(etype, person_photo, marked):
    state = daemon.MonitorState()
    entry = _open_entry(1000.0)
    state.pending_sd.append(entry)
    daemon.note_passage_delivered(state, "a", 1030.0, 1030.0, person_photo=person_photo,
                                  cooldown=120)
    assert bool(entry.get("passage_delivered")) is marked


def test_a_sampler_group_marks_every_follow_up_of_a_burst_longer_than_the_cooldown():
    # Follow-ups at 1000 and 1130 (two passages for the defer dedup), one sampler group
    # from 1000 whose newest person event is 1260: its delivery covers both.
    state = daemon.MonitorState()
    first, second, other = _open_entry(1000.0), _open_entry(1130.0), _open_entry(1500.0)
    state.pending_sd.extend([first, second, other])
    group = {"started": 1000.0, "event": {"start_time": 1260.0}}
    daemon.note_passage_delivered(state, "a", *daemon.group_span(group), person_photo=True,
                                  cooldown=120)
    assert first.get("passage_delivered") and second.get("passage_delivered")
    assert not other.get("passage_delivered")


def test_an_sd_delivery_marks_the_open_burst_of_the_same_passage(monkeypatch, tmp_path):
    # A motion card follow-up of the same passage delivers a person photo: the queued
    # person follow-up of the open burst is done too.
    app = _keep_app()
    camera = app.cameras[0]
    state = daemon.MonitorState()
    person_entry = _open_entry(1010.0)
    motion_entry = {"camera": "a", "etype": "motion", "event": {"start_time": 1000.0},
                    "due_at": 0, "live_sent": False}
    state.pending_sd.extend([motion_entry, person_entry])
    frame = tmp_path / "card.jpg"
    frame.write_bytes(b"\xff\xd8card")
    job = daemon._SdJob(entry=motion_entry, cfg=camera, out_dir=str(tmp_path / "job"),
                        span=36, offset=0, full_span=36, scored=True)
    pick = daemon._SdPick(frames=[str(frame)], image=str(frame), score=0.79)
    monkeypatch.setattr(daemon, "send_alert_photo", lambda *a, **k: True)
    monkeypatch.setattr(daemon, "_caption_describe", lambda *a, **k: "")
    kept = daemon._finish_sd_followup(app, {}, state, job, pick, None, now=1100.0,
                                      secrets={"groq_key": "", "face_names": {}},
                                      snapshot_for=None, time_str=lambda _e: "T",
                                      night=True)
    assert kept is False
    assert person_entry.get("passage_delivered") is True


def test_defer_answers_whether_it_queued(monkeypatch):
    app = _keep_app()
    captured = {}

    def fake_run_monitor(cam, cfg_, last_seen, **kw):
        captured.update(kw)
        return last_seen

    monkeypatch.setattr(daemon.monitor, "run_monitor", fake_run_monitor)
    monkeypatch.setattr(daemon, "score_for", lambda _cfg: None)
    state = daemon.MonitorState()
    daemon.run_monitor_pass(app, {"a": object()}, state, now=2000.0,
                            secrets={"groq_key": "", "telegram_token": "t",
                                     "telegram_chat": "c"},
                            snapshot_for=lambda _cfg: (lambda *a: None))
    defer = captured["defer"]
    assert defer({"start_time": 1000.0}, "person", False, keep_sampling=True) is True
    assert defer({"start_time": 1010.0}, "person", False, keep_sampling=True) is False
    assert len(state.pending_sd) == 1 and state.pending_sd[0]["keep_sampling"] is True


def test_hubpoll_records_when_the_hub_last_answered(monkeypatch, tmp_path):
    app = _hub_app()
    hub = _FakeHub(clips=[[]])
    state = daemon.MonitorState()
    daemon.run_hubpoll_pass(app, {}, state, now=1000, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))
    assert state.hub_last_ok["gate"] == 1000      # resolved through the held session
    hub.connected = False
    daemon.run_hubpoll_pass(app, {}, state, now=1100, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))
    assert state.hub_last_ok["gate"] == 1000      # a dead session is not an answer


def test_fleet_health_snapshot_probes_hub_cameras_from_the_last_hub_answer():
    app = _hub_app()
    state = daemon.MonitorState()
    snap = daemon.fleet_health_snapshot(app, state, now=1000, fetch_metrics=lambda u: None)
    assert snap["cameras"]["gate"]["reachable"] is None      # hub never answered yet
    assert snap["cameras"]["gate"]["hub"] is True

    state.hub_last_ok["gate"] = 820
    state.hub_last_clip["gate"] = 400
    snap = daemon.fleet_health_snapshot(app, state, now=1000, fetch_metrics=lambda u: None)
    entry = snap["cameras"]["gate"]
    assert entry["reachable"] is True
    assert entry["hub_age"] == 180
    assert entry["last_event_age"] == 600

    stale = app.alerts.outage_threshold + 1000
    snap = daemon.fleet_health_snapshot(app, state, now=820 + stale,
                                        fetch_metrics=lambda u: None)
    assert snap["cameras"]["gate"]["reachable"] is False


def test_fleet_snapshot_carries_current_control_health_and_missing_verification():
    app = cfg.load_config_from_dict({'cameras': [
        {'name': 'a', 'host': '203.0.113.10'},
        {'name': 'b', 'host': '203.0.113.11'},
    ]})
    state = daemon.MonitorState()
    state.twin_fleet['a'] = {'captured_at': 950, 'health': {'status': 'ok'},
                             'drift': {'results': []}}
    state.repair_failures = {'person_detection': 1}
    snap = daemon.fleet_health_snapshot(app, state, now=1000)
    assert snap['cameras']['a']['control_health'] == {
        'status': 'ok', 'drift': 0, 'age_s': 50,
        'max_age_s': max(2 * app.observability.probe_interval, app.alerts.outage_threshold),
    }
    assert snap['cameras']['b']['control_health'] is None
    assert snap['repairs'] == {'person_detection': 1}


@pytest.mark.parametrize("statuses, expected", [
    (("ok", "unknown"), "ok"),
    (("unknown", "ok"), "ok"),
    (("degraded", "unknown"), "degraded"),
    (("unknown", "degraded"), "degraded"),
    (("ok", "degraded", "unknown"), "degraded"),
    (("unknown", "unknown"), "unknown"),
    (("ok", "ok"), "ok"),
])
def test_fleet_snapshot_recorder_severity(statuses, expected):
    from tapo_monitor import reviewdigest
    app = cfg.load_config_from_dict({'cameras': [{'name': 'a', 'host': '203.0.113.10'}]})
    state = daemon.MonitorState()
    state.recorder_health = {
        f"c{i}": {"status": status, "latest_age_s": 5.0 if status != "unknown" else None}
        for i, status in enumerate(statuses)}
    snap = daemon.fleet_health_snapshot(app, state, now=1000)
    assert snap["recorder"]["status"] == expected
    assert set(snap["recorder"]) == {"status", "age_s"}
    if expected == "unknown":
        assert snap["recorder"]["age_s"] is None
    problems = "\n".join(reviewdigest.fleet_lines(snap))
    assert ("recorder unknown" in problems) == (expected == "unknown")


def test_loop_step_schedules_retention_on_an_event_free_tick():
    from types import SimpleNamespace
    app = _app({'name': 'a'})
    seen = []
    state = daemon.MonitorState()
    state.retention_maintenance = SimpleNamespace(tick=seen.append)
    def noop(*a, **k):
        return None
    daemon.loop_step(app, {}, state, now=1000, secrets={},
                     last_control=1000, control_interval=60,
                     monitor=noop, hubpoll=noop, sample=noop, drain=noop,
                     guard=noop, digest=noop, late=noop, is_night=lambda: True)
    assert seen == [1000]


def test_fleet_snapshot_cannot_certify_recovery_before_a_new_repair_refusal():
    app = _app({'name': 'a'})
    state = daemon.MonitorState()
    state.twin_fleet['a'] = {'captured_at': 950, 'health': {'status': 'ok'},
                             'drift': {'results': []}}
    state.repair_last_failure_at = 980
    assert daemon.fleet_health_snapshot(app, state, now=1000)['cameras']['a']['control_health'] is None
    state.twin_fleet['a']['captured_at'] = 990
    assert daemon.fleet_health_snapshot(app, state, now=1000)['cameras']['a']['control_health']['status'] == 'ok'


def test_new_control_refusal_invalidates_an_earlier_healthy_observation():
    app = _app({'name': 'a'})
    state = daemon.MonitorState()
    state.twin_fleet['a'] = {'captured_at': 950, 'health': {'status': 'ok'},
                             'drift': {'results': []}}
    def refused(*a, repair_failures, **kw):
        repair_failures['person_detection'] = 1
    def noop(*a, **k):
        return None
    daemon.loop_step(app, {}, state, now=1000, secrets={},
                     last_control=None, control_interval=60, run_control=refused,
                     watchdog=noop, inspect=noop, monitor=noop, hubpoll=noop,
                     sample=noop, drain=noop, guard=noop, digest=noop, late=noop,
                     privacy_notice=noop, detection_notice=noop,
                     connect_factory=lambda *a: None, is_night=lambda: True)
    assert state.repair_last_failure_at == 1000
    assert daemon.fleet_health_snapshot(app, state, now=1000)['cameras']['a']['control_health'] is None


def test_review_digest_pass_uses_the_active_ledger_path(monkeypatch, tmp_path):
    from types import SimpleNamespace
    seen = {}
    monkeypatch.setattr(daemon.reviewdigest, 'run_if_due', lambda **kwargs: seen.update(kwargs))
    state = daemon.MonitorState()
    actual = str(tmp_path / 'active-ledger.sqlite3')
    state.event_ledger = SimpleNamespace(path=actual)
    daemon._review_digest_pass(now=1000, state=state,
                               secrets={'telegram_token': 't', 'telegram_chat': 'c'})
    assert seen['ledger_path'] == actual
    state.event_ledger = None
    daemon._review_digest_pass(now=1000, state=state,
                               secrets={'telegram_token': 't', 'telegram_chat': 'c'})
    assert seen['ledger_path'] is None


def _loiter_app(frames=3, tolerance=0, with_scorer=True):
    camera = {
        "name": "a", "host": "203.0.113.10",
        "sampler": {"enabled": True, "interval": 30, "max_frames": 6, "group_gap": 90,
                    "loiter_frames": frames, "loiter_miss_tolerance": tolerance},
    }
    if with_scorer:
        camera["scorer"] = {"url": "http://127.0.0.1:1/score", "threshold": 0.3}
    return cfg.load_config_from_dict({"groq": {}, "cameras": [camera]})


def _run_loiter_ticks(monkeypatch, scores, *, sent=True, zone=None, **app_kw):
    """Run one sampler tick per score on a group; return (captions, state)."""
    from tapo_monitor import monitor as mon
    captions = []

    def send_photo(token, chat, path, caption, *a, **k):
        captions.append(caption)
        return True
    monkeypatch.setattr(mon.notify, "send_photo", send_photo)
    monkeypatch.setattr(mon.enrich, "groq_describe", lambda *a, **k: "x")
    seq = iter(scores)
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, img, timeout=10, tiles=1, **kw:
                        {"person": next(seq), "animal": 0.0})
    monkeypatch.setattr(daemon, "_safe_unlink", lambda p: None)
    app = _loiter_app(**app_kw)
    state = daemon.MonitorState()
    secrets = {"telegram_token": "t", "telegram_chat": "c", "groq_key": "k", "face_names": {}}
    state.groups["a"] = {
        "camera": "a", "etype": "person", "event": {"start_time": 1000},
        "started": 1000, "last_event_at": 1000, "frames": 0, "next_due": 1030,
        "sent": sent, "delivered": sent, "pir_backed": True,
    }
    for i in range(len(scores)):
        state.groups["a"]["last_event_at"] = 1000 + 30 * (i + 1)   # camera keeps firing
        daemon.process_sampler(app, {"a": object()}, state, now=1030 + 30 * i,
                               secrets=secrets,
                               snapshot_for=lambda c: (lambda cam_, ev: "/tmp/x.jpg"),
                               time_str=lambda e: "t", loiter_zone=zone)
    return captions, state


def _run_zoned_loiter(monkeypatch, tmp_path, boxes, zones):
    """Loiter ticks through the real score path: scorer HTTP stubbed, zones in the config."""
    import io
    import json as _json

    from tapo_monitor import monitor as mon
    captions = []
    monkeypatch.setattr(mon.notify, "send_photo",
                        lambda token, chat, path, caption, *a, **k: captions.append(caption) or True)
    monkeypatch.setattr(mon.enrich, "groq_describe", lambda *a, **k: "x")
    body = _json.dumps({"person": 0.9, "animal": 0.0, "box": boxes[0], "w": 1000, "h": 500,
                        "person_scores": [0.9] * len(boxes), "person_boxes": boxes}).encode()
    monkeypatch.setattr(daemon.scorer.urllib.request, "urlopen",
                        lambda req, timeout=10: io.BytesIO(body))
    monkeypatch.setattr(daemon, "_safe_unlink", lambda p: None)
    frame = tmp_path / "x.jpg"
    frame.write_bytes(b"jpg")
    app = cfg.load_config_from_dict({"groq": {}, "cameras": [{
        "name": "a", "host": "203.0.113.10",
        "sampler": {"enabled": True, "interval": 30, "max_frames": 6, "group_gap": 90,
                    "loiter_frames": 3},
        "scorer": {"url": "http://127.0.0.1:1/score", "threshold": 0.3, "alert_zones": zones}}]})
    state = daemon.MonitorState()
    secrets = {"telegram_token": "t", "telegram_chat": "c", "groq_key": "k", "face_names": {}}
    state.groups["a"] = {
        "camera": "a", "etype": "person", "event": {"start_time": 1000},
        "started": 1000, "last_event_at": 1000, "frames": 0, "next_due": 1030,
        "sent": True, "delivered": True, "pir_backed": True,
    }
    for i in range(6):
        state.groups["a"]["last_event_at"] = 1000 + 30 * (i + 1)
        daemon.process_sampler(app, {"a": object()}, state, now=1030 + 30 * i,
                               secrets=secrets,
                               snapshot_for=lambda c: (lambda cam_, ev: str(frame)),
                               time_str=lambda e: "t")
    return captions


RIGHT_HALF = [[[0.5, 0.0], [1.0, 0.0], [1.0, 1.0], [0.5, 1.0]]]


def test_loiter_counts_only_a_person_standing_in_an_alert_zone(monkeypatch, tmp_path):
    inside = _run_zoned_loiter(monkeypatch, tmp_path, [[700, 100, 800, 300]], RIGHT_HALF)
    assert len(inside) == 1 and "lingering" in inside[0]
    outside = _run_zoned_loiter(monkeypatch, tmp_path, [[100, 100, 200, 300]], RIGHT_HALF)
    assert outside == []                      # feet left of the zone: no streak, no notice
    no_zone = _run_zoned_loiter(monkeypatch, tmp_path, [[100, 100, 200, 300]], [])
    assert len(no_zone) == 1                  # without zones the same frame counts as before


def test_loiter_sends_one_notice_for_a_lingering_person_in_a_sent_group(monkeypatch):
    captions, state = _run_loiter_ticks(monkeypatch, [0.9] * 6)
    assert len(captions) == 1                    # six person frames, one notice
    assert "lingering" in captions[0] and "~2 min" in captions[0]
    assert state.groups["a"]["loiter_sent"] is True


def test_loiter_notice_names_the_camera_when_asked(monkeypatch):
    captions, _ = _run_loiter_ticks(monkeypatch, [0.9] * 6)
    assert captions[0].startswith("🧍 t")
    real = _loiter_app

    def named(**kw):
        app = real(**kw)
        app.cameras[0].caption_camera = True
        return app
    monkeypatch.setattr(sys.modules[__name__], "_loiter_app", named)
    captions, _ = _run_loiter_ticks(monkeypatch, [0.9] * 6)
    assert captions[0].startswith("🧍 a · t")


def test_loiter_does_not_fire_when_the_person_leaves(monkeypatch):
    captions, _ = _run_loiter_ticks(monkeypatch, [0.9, 0.9, 0.0, 0.9, 0.9, 0.0])
    assert captions == []


def test_loiter_zone_hook_rejecting_the_person_blocks_the_notice(monkeypatch):
    captions, _ = _run_loiter_ticks(monkeypatch, [0.9] * 6, zone=lambda c, img: False)
    assert captions == []


def test_loiter_unsent_group_still_sends_its_alert_and_counts_that_frame(monkeypatch):
    captions, state = _run_loiter_ticks(monkeypatch, [0.9, 0.9, 0.9], sent=False)
    assert len(captions) == 2                    # the alert photo + one loiter notice
    assert sum("lingering" in c for c in captions) == 1


def test_loiter_requires_a_scorer():
    with pytest.raises(cfg.ConfigError, match="loiter_frames"):
        _loiter_app(with_scorer=False)


def test_loiter_frames_cannot_exceed_max_frames():
    with pytest.raises(cfg.ConfigError, match="loiter_frames"):
        _loiter_app(frames=7)


# ── vehicle alerts (scorer.alert_vehicles) ────────────────────────────────────

def _vehicle_app(enabled=True, zones=None):
    scorer_cfg = {"url": "http://127.0.0.1:1/score", "threshold": 0.4,
                  "alert_vehicles": enabled, "vehicle_threshold": 0.5}
    if zones:
        scorer_cfg["alert_zones"] = zones
    return cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10",
                                    "sampler": {"enabled": True, "interval": 30,
                                                "max_frames": 6, "group_gap": 90},
                                    "scorer": scorer_cfg}]})


def _run_vehicle_sampler(app, state, sent, monkeypatch, result, now=1035):
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(cap) or True)
    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "")
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, img, timeout=10, tiles=1, **kw: result)
    monkeypatch.setattr(daemon, "_safe_unlink", lambda p: None)
    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c", "face_names": {}}
    daemon.process_sampler(app, {"a": object()}, state, now=now, secrets=secrets,
                           snapshot_for=lambda c: (lambda cam, ev: "/tmp/f.jpg"),
                           time_str=lambda ev: "T")


def test_alert_gate_vehicle_has_its_own_cooldown_and_never_arms_the_person_one():
    state = daemon.MonitorState()
    can, on = daemon.alert_gate(state, "a", cooldown=120, now=1000)
    assert can("vehicle") is True
    on("vehicle")
    can2, _ = daemon.alert_gate(state, "a", cooldown=120, now=1050)
    assert can2("vehicle") is False           # a second car photo waits out the cooldown
    assert can2("person") is True             # ... but the car never eats a person alert
    assert ("a", "confirmed") not in state.last_alert


def test_alert_gate_vehicle_waits_while_a_person_alert_is_in_cooldown():
    state = daemon.MonitorState()
    can, on = daemon.alert_gate(state, "a", cooldown=120, now=1000)
    on("person")
    can2, _ = daemon.alert_gate(state, "a", cooldown=120, now=1050)
    assert can2("vehicle") is False           # the person alert of this passage covers it


def test_sampler_alerts_a_vehicle_when_opted_in_and_nobody_is_there(monkeypatch):
    sent = []
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    _run_vehicle_sampler(_vehicle_app(), state, sent, monkeypatch,
                         {"person": 0.0, "animal": 0.0, "vehicle": 0.8})
    assert len(sent) == 1 and "🚗" in sent[0] and "👁" not in sent[0]
    assert state.last_alert[("a", "vehicle")] == 1035
    assert ("a", "confirmed") not in state.last_alert and ("a", "motion") not in state.last_alert
    assert state.groups["a"]["sent"] is False     # the group still waits for a person


def test_sampler_vehicle_caption_names_the_camera_when_asked(monkeypatch):
    sent = []
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    app = _vehicle_app()
    app.cameras[0].caption_camera = True
    _run_vehicle_sampler(app, state, sent, monkeypatch,
                         {"person": 0.0, "animal": 0.0, "vehicle": 0.8})
    assert len(sent) == 1 and sent[0].startswith("🚗 a · T")


def test_sampler_person_caption_names_the_camera_only_when_asked(monkeypatch):
    captions = []
    for opt_in in (False, True):
        sent = []
        app = _sampler_app()
        app.cameras[0].caption_camera = opt_in
        state = daemon.MonitorState()
        state.groups["a"] = _group()
        _run_sampler(app, state, 1035, sent, monkeypatch)
        captions.append(sent[0][1])
    assert captions[0].startswith("👁 T")
    assert captions[1].startswith("👁 a · T")
    assert captions[1].replace("a · ", "", 1) == captions[0]


def test_sampler_vehicle_is_off_unless_opted_in(monkeypatch):
    sent = []
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    _run_vehicle_sampler(_vehicle_app(enabled=False), state, sent, monkeypatch,
                         {"person": 0.0, "animal": 0.0, "vehicle": 0.9})
    assert sent == []


def test_sampler_person_wins_over_a_vehicle_in_the_same_frame(monkeypatch):
    sent = []
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    _run_vehicle_sampler(_vehicle_app(), state, sent, monkeypatch,
                         {"person": 0.9, "animal": 0.0, "vehicle": 0.9})
    assert len(sent) == 1 and "🚗" not in sent[0]
    assert ("a", "vehicle") not in state.last_alert


def test_sampler_vehicle_respects_its_cooldown(monkeypatch):
    sent = []
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    result = {"person": 0.0, "animal": 0.0, "vehicle": 0.8}
    _run_vehicle_sampler(_vehicle_app(), state, sent, monkeypatch, result)
    state.groups["a"]["next_due"] = 1040
    _run_vehicle_sampler(_vehicle_app(), state, sent, monkeypatch, result, now=1070)
    assert len(sent) == 1


def test_sampler_vehicle_outside_the_alert_zone_is_ignored(monkeypatch, tmp_path):
    import io
    zones = [[[0.5, 0.0], [1.0, 0.0], [1.0, 1.0], [0.5, 1.0]]]
    body = json.dumps({"person": 0.0, "animal": 0.0, "vehicle": 0.9, "w": 1000, "h": 500,
                       "person_scores": [], "person_boxes": [], "vehicle_scores": [0.9],
                       "vehicle_boxes": [[100, 100, 300, 300]]}).encode()
    sent = []
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(cap) or True)
    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "")
    monkeypatch.setattr(daemon.scorer.urllib.request, "urlopen",
                        lambda req, timeout=10: io.BytesIO(body))
    monkeypatch.setattr(daemon, "_safe_unlink", lambda p: None)
    frame = tmp_path / "f.jpg"
    frame.write_bytes(b"jpg")
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c", "face_names": {}}
    daemon.process_sampler(_vehicle_app(zones=zones), {"a": object()}, state, now=1035,
                           secrets=secrets,
                           snapshot_for=lambda c: (lambda cam, ev: str(frame)),
                           time_str=lambda ev: "T")
    assert sent == []


# ── vehicle alerts on the SD follow-up path ───────────────────────────────────

def _vehicle_sd(frames, *, enabled=True, entry=None, zones=None):
    scorer_cfg = {"url": "http://127.0.0.1:1/score", "threshold": 0.5,
                  "alert_vehicles": enabled, "vehicle_threshold": 0.5}
    if zones:
        scorer_cfg["alert_zones"] = zones
    app = cfg.load_config_from_dict({
        "groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
                                   "scorer": scorer_cfg}]})
    state = daemon.MonitorState()
    state.pending_sd.append({"camera": "a", "etype": "person", "event": {"start_time": 1000},
                             "span": 30, "full_span": 30, "due_at": 0, "live_sent": True,
                             **(entry or {})})
    return app, state, lambda cfg_, start_time, span=None, out_dir=None: list(frames)


def _vehicle_scores(monkeypatch, by_frame):
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, path, **k: by_frame[path])


CAR = {"person": 0.0, "animal": 0.0, "vehicle": 0.8}
PERSON = {"person": 0.9, "animal": 0.0, "vehicle": 0.0}


def _run_vehicle_sd(app, state, fetch, sent, monkeypatch, now=1300):
    return _run_pending(app, state, {"a": object()}, now, fetch,
                        lambda cfg_: (lambda cam, ev: None), sent, monkeypatch)


def test_sd_followup_alerts_a_vehicle_without_closing_or_delivering(monkeypatch):
    sent = []
    app, state, fetch = _vehicle_sd(["/tmp/sdf_1000_1_00.jpg"])
    _vehicle_scores(monkeypatch, {"/tmp/sdf_1000_1_00.jpg": CAR})
    _run_vehicle_sd(app, state, fetch, sent, monkeypatch)
    assert len(sent) == 1 and "🚗" in sent[0][1] and sent[0][0] == "/tmp/sdf_1000_1_00.jpg"
    assert state.last_alert[("a", "vehicle")] == 1300
    assert ("a", "confirmed") not in state.last_alert


def test_sd_followup_vehicle_caption_names_the_camera_when_asked(monkeypatch):
    sent = []
    app, state, fetch = _vehicle_sd(["/tmp/sdf_1000_1_00.jpg"])
    app.cameras[0].caption_camera = True
    _vehicle_scores(monkeypatch, {"/tmp/sdf_1000_1_00.jpg": CAR})
    _run_vehicle_sd(app, state, fetch, sent, monkeypatch)
    assert len(sent) == 1 and sent[0][1].startswith("🚗 a · T")


def test_sd_followup_person_caption_names_the_camera_when_asked(monkeypatch):
    sent = []
    frame = "/tmp/sdf_1000_1_05.jpg"
    app, state, fetch = _vehicle_sd([frame], entry={"live_sent": False})
    app.cameras[0].caption_camera = True
    _vehicle_scores(monkeypatch, {frame: PERSON})
    _run_vehicle_sd(app, state, fetch, sent, monkeypatch)
    assert [img for img, _ in sent] == [frame] and sent[0][1].startswith("👤 a · T")


def test_sd_followup_vehicle_is_off_unless_opted_in(monkeypatch):
    sent = []
    app, state, fetch = _vehicle_sd(["/tmp/sdf_1000_1_00.jpg"], enabled=False)
    _vehicle_scores(monkeypatch, {"/tmp/sdf_1000_1_00.jpg": CAR})
    _run_vehicle_sd(app, state, fetch, sent, monkeypatch)
    assert sent == []


def test_sd_followup_person_wins_over_a_vehicle_frame(monkeypatch):
    sent = []
    frames = ["/tmp/sdf_1000_1_00.jpg", "/tmp/sdf_1000_1_05.jpg"]
    app, state, fetch = _vehicle_sd(frames, entry={"live_sent": False})
    _vehicle_scores(monkeypatch, {frames[0]: CAR, frames[1]: PERSON})
    _run_vehicle_sd(app, state, fetch, sent, monkeypatch)
    assert [img for img, _ in sent] == [frames[1]] and "🚗" not in sent[0][1]
    assert ("a", "vehicle") not in state.last_alert


def test_sd_followup_vehicle_waits_while_a_person_alert_cools_down(monkeypatch):
    sent = []
    app, state, fetch = _vehicle_sd(["/tmp/sdf_1000_1_00.jpg"])
    _vehicle_scores(monkeypatch, {"/tmp/sdf_1000_1_00.jpg": CAR})
    _, on_alert = daemon.alert_gate(state, "a", app.alerts.cooldown, 1290)
    on_alert("person")
    _run_vehicle_sd(app, state, fetch, sent, monkeypatch)
    assert sent == []


def test_sd_followup_vehicle_dedups_against_the_live_alert_of_the_same_event(monkeypatch):
    sent = []
    app, state, fetch = _vehicle_sd(["/tmp/sdf_1000_1_00.jpg"])
    _vehicle_scores(monkeypatch, {"/tmp/sdf_1000_1_00.jpg": CAR})
    _, on_alert = daemon.alert_gate(state, "a", app.alerts.cooldown, 1010)
    on_alert("vehicle", {"start_time": 1000})   # sent long before this read
    _run_vehicle_sd(app, state, fetch, sent, monkeypatch, now=5000)
    assert sent == []


def test_sd_followup_vehicle_is_sent_once_over_retried_reads(monkeypatch):
    sent = []
    app, state, fetch = _vehicle_sd(["/tmp/sdf_1000_1_00.jpg"],
                                    entry={"rest_span": 60, "live_sent": True})
    _vehicle_scores(monkeypatch, {"/tmp/sdf_1000_1_00.jpg": CAR})
    remaining = _run_vehicle_sd(app, state, fetch, sent, monkeypatch)
    assert remaining and remaining[0]["vehicle_sent"] is True     # window goes on being read
    state.last_alert.clear()
    state.last_event_start.clear()                                 # even without the gate
    remaining[0]["due_at"] = 0
    _run_vehicle_sd(app, state, fetch, sent, monkeypatch, now=1400)
    assert len(sent) == 1


def test_sd_followup_vehicle_outside_the_alert_zone_is_ignored(monkeypatch, tmp_path):
    import io
    zones = [[[0.5, 0.0], [1.0, 0.0], [1.0, 1.0], [0.5, 1.0]]]
    body = json.dumps({"person": 0.0, "animal": 0.0, "vehicle": 0.9, "w": 1000, "h": 500,
                       "person_scores": [], "person_boxes": [], "vehicle_scores": [0.9],
                       "vehicle_boxes": [[100, 100, 300, 300]]}).encode()
    monkeypatch.setattr(daemon.scorer.urllib.request, "urlopen",
                        lambda req, timeout=10: io.BytesIO(body))
    sent = []
    frame = tmp_path / "sdf_1000_1_00.jpg"
    frame.write_bytes(b"jpg")
    app, state, fetch = _vehicle_sd([str(frame)], zones=zones)
    _run_vehicle_sd(app, state, fetch, sent, monkeypatch)
    assert sent == []


# -- sampler: scorer outage after earlier low scores ---------------------------

def _scored_group(scored=1, frames=1):
    g = _group(frames=frames)
    g["scored"] = scored
    g["next_due"] = 1030
    return g


def test_sampler_holds_unscored_frame_after_prior_low_scores(monkeypatch, caplog):
    sent = []
    app = _sampler_app()
    state = daemon.MonitorState()
    state.groups["a"] = _scored_group()
    with caplog.at_level("INFO"):
        _run_sampler(app, state, 1035, sent, monkeypatch, score=None)
    assert sent == []
    assert state.groups["a"]["sent"] is False          # group stays open
    assert state.groups["a"]["frames"] == 2            # schedule moved on
    assert "action=scorer_unavailable" in caplog.text
    assert "reason=skipped_prior_low_scores" in caplog.text


def test_sampler_on_error_open_restores_passthrough(monkeypatch):
    sent = []
    app = _sampler_app()
    app.cameras[0].scorer.on_error = "open"
    state = daemon.MonitorState()
    state.groups["a"] = _scored_group()
    _run_sampler(app, state, 1035, sent, monkeypatch, score=None)
    assert len(sent) == 1


def test_sampler_last_frame_fails_open_even_after_low_scores(monkeypatch):
    sent = []
    app = _sampler_app()
    state = daemon.MonitorState()
    state.groups["a"] = _scored_group(frames=5)         # this grab is frame 6 of 6
    _run_sampler(app, state, 1035, sent, monkeypatch, score=None)
    assert len(sent) == 1


def test_sampler_unscored_send_is_marked_degraded(monkeypatch, caplog):
    sent = []
    app = _sampler_app()
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    with caplog.at_level("INFO"):
        _run_sampler(app, state, 1035, sent, monkeypatch, score=None)
    assert "(unverified)" in sent[0][1]
    assert "reason=scorer_unavailable" in caplog.text
    assert "degraded=true" in caplog.text


def test_sampler_counts_scored_frames_and_names_late_frame_time(monkeypatch):
    sent = []
    app = _sampler_app()
    state = daemon.MonitorState()
    g = _group()
    g["next_due"] = 1030
    state.groups["a"] = g
    _run_sampler(app, state, 1200, sent, monkeypatch, score=0.9)
    assert g["scored"] == 1
    assert " · frame " in sent[0][1]
    assert "(unverified)" not in sent[0][1]


def test_sampler_logs_a_frame_that_runs_late(monkeypatch, caplog):
    app = _sampler_app()
    state = daemon.MonitorState()
    g = _group()
    g["next_due"] = 1000
    state.groups["a"] = g
    with caplog.at_level("INFO"):
        _run_sampler(app, state, 1038, [], monkeypatch, score=0.9)
    assert "sampler a frame 1 late by 38 s" in caplog.text


def test_sampler_is_silent_when_a_frame_runs_on_time(monkeypatch, caplog):
    app = _sampler_app()
    state = daemon.MonitorState()
    g = _group()
    g["next_due"] = 1000
    state.groups["a"] = g
    with caplog.at_level("INFO"):
        _run_sampler(app, state, 1008, [], monkeypatch, score=0.9)
    assert "late by" not in caplog.text


def test_sampler_grabs_without_a_control_client(monkeypatch):
    sent = []
    app = _sampler_app()
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(cap) or True)
    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "Person")
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, img, timeout=10, tiles=1, **kw: {"person": 0.9, "animal": 0.0})
    monkeypatch.setattr(daemon, "_safe_unlink", lambda p: None)
    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c", "face_names": {}}
    daemon.process_sampler(app, {}, state, now=1035, secrets=secrets,
                           snapshot_for=lambda c: (lambda cam, ev: "/tmp/f.jpg"),
                           time_str=lambda ev: "T")
    assert len(sent) == 1


def test_plan_expects_ir_night_vision_unless_configured_otherwise():
    from datetime import datetime
    inside, outside = datetime(2026, 1, 1, 3, 4), datetime(2026, 1, 1, 23, 1)
    # No light_trigger and no night_vision: plain IR is the intended mode.
    assert daemon.plan_camera(_cam(), True, False, inside).night_vision_expect == "inf_night_vision"
    # Firmware light_trigger: the planned mode follows its window.
    firmware = _cam(light_trigger={"window": "00:30-04:30", "mode": "firmware"})
    assert daemon.plan_camera(firmware, True, False, inside).night_vision_expect == "md_night_vision"
    assert daemon.plan_camera(firmware, True, False, outside).night_vision_expect == "inf_night_vision"
    # Explicit settings are exceptions: nothing is expected, so nothing can drift.
    assert daemon.plan_camera(_cam(night_vision="auto"), True, False, inside).night_vision_expect is None
    assert daemon.plan_camera(_cam(night_vision="ir"), True, False, inside).night_vision_expect is None
    assert daemon.plan_camera(
        _cam(light_trigger="00:30-04:30"), True, False, inside).night_vision_expect is None


def _light_entry(mode, lamp, rest=0):
    return {"snapshot": {"groups": {"light": {
        "night_vision_mode": {"state": "available", "value": {
            "image": {"switch": {"night_vision_mode": mode}}}},
        "whitelamp_status": {"state": "available", "value": {
            "status": lamp, "rest_time": rest}}}}}}


def test_record_light_states_writes_transitions_to_the_ledger_and_survives_errors():
    from types import SimpleNamespace

    class Ledger:
        def __init__(self):
            self.rows = []

        def record_state_change(self, **row):
            self.rows.append(row)

    ledger_ = Ledger()
    state = SimpleNamespace(event_ledger=ledger_)
    daemon._record_light_states(state, "cam", _light_entry("inf_night_vision", 0),
                                _light_entry("inf_night_vision", 1, 60), 100.0)
    assert [(r["camera"], r["key"], r["value"]) for r in ledger_.rows] == [
        ("cam", "whitelamp_status", 1)]
    assert ledger_.rows[0]["rest_time"] == 60
    # No ledger, a first observation or a broken ledger never raise.
    daemon._record_light_states(SimpleNamespace(event_ledger=None), "cam", None,
                                _light_entry("a", 0), 1.0)

    class Broken:
        def record_state_change(self, **row):
            raise OSError("disk")

    daemon._record_light_states(SimpleNamespace(event_ledger=Broken()), "cam",
                                _light_entry("a", 0), _light_entry("b", 1), 1.0)


def test_lamp_veto_is_read_only_and_follows_the_hold(monkeypatch):
    from tapo_monitor import config as cfgmod
    from tapo_monitor import daemon, weather
    daemon._LAMP_WET.clear()
    app = cfgmod.load_config_from_dict({
        "location": {"lat": 50.0, "lon": 15.0, "tz": "Europe/Prague"},
        "cameras": [{"name": "a", "host": "203.0.113.10",
                     "weather": {"clear_delay": 600},
                     "light_trigger": {"window": "00:30-04:30", "weather": "veto"}},
                    {"name": "b", "host": "203.0.113.11",
                     "light_trigger": {"window": "00:30-04:30"}}]})

    def no_fetch(*a, **k):
        raise AssertionError("the event path must not fetch the weather")
    monkeypatch.setattr(weather, "is_raining_now", no_fetch)
    assert daemon._lamp_veto(app, app.cameras[1], 1000) is None
    assert daemon._lamp_veto(app, app.cameras[0], 1000)() is None       # nothing seen yet
    daemon._LAMP_WET["a"] = weather.WetHold()
    daemon._LAMP_WET["a"].update(1000, True, 600)
    assert daemon._lamp_veto(app, app.cameras[0], 1300)() == "rain, snow or fog"
    assert daemon._lamp_veto(app, app.cameras[0], 1700)() is None


def test_control_pass_feeds_the_lamp_hold_from_the_weather():
    from tapo_monitor import config as cfgmod
    from tapo_monitor import daemon
    daemon._LAMP_WET.clear()
    app = cfgmod.load_config_from_dict({
        "location": {"lat": 50.0, "lon": 15.0, "tz": "Europe/Prague"},
        "cameras": [{"name": "a", "host": "203.0.113.10",
                     "light_trigger": {"window": "00:30-04:30", "weather": "veto"}}]})
    calls = []

    def raining(now, *, threshold, poll_interval):
        calls.append(now)
        return True
    daemon.run_once(app, now=5000, connect=lambda cfg: (None, "offline"),
                    is_night=lambda: True, is_raining=raining)
    assert calls and daemon._LAMP_WET["a"].held(5100, 1800)


def test_lamp_veto_daylight_blocks_the_lamp_between_sunrise_and_sunset():
    from datetime import datetime, timezone

    from tapo_monitor import config as cfgmod
    from tapo_monitor import daemon
    app = cfgmod.load_config_from_dict({
        "location": {"lat": 50.0, "lon": 15.0, "tz": "Europe/Prague"},
        "cameras": [{"name": "a", "host": "203.0.113.10",
                     "light_trigger": {"enabled": True, "daylight": "veto", "types": ["person"]}},
                    {"name": "b", "host": "203.0.113.11",
                     "light_trigger": {"types": ["person"], "enabled": True}}]})
    noon = datetime(2026, 11, 22, 11, 0, tzinfo=timezone.utc).timestamp()
    midnight = datetime(2026, 11, 22, 23, 30, tzinfo=timezone.utc).timestamp()
    assert daemon._lamp_veto(app, app.cameras[0], noon)() == "daylight"
    assert daemon._lamp_veto(app, app.cameras[0], midnight)() is None
    assert daemon._lamp_veto(app, app.cameras[1], noon) is None     # opt-in only


def test_light_trigger_daylight_rejects_firmware_mode_and_unknown_values():
    import pytest

    from tapo_monitor import config as cfgmod
    for bad in ({"daylight": "veto", "mode": "firmware", "window": "22:00-05:00"},
                {"daylight": "sometimes"}):
        with pytest.raises(cfgmod.ConfigError):
            cfgmod.load_config_from_dict({"cameras": [
                {"name": "a", "host": "203.0.113.10", "light_trigger": bad}]})


def _run_outage(monkeypatch, **camera):
    app = cfg.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10", **camera}]})
    sent = []
    monkeypatch.setattr(
        daemon.notify, "send_text", lambda tok, chat, msg: sent.append(msg) or True)
    state = daemon.MonitorState()
    secrets = {"telegram_token": "t", "telegram_chat": "c"}
    daemon._watchdog_pass(app, {"a": object()}, state, now=0, secrets=secrets)
    daemon._watchdog_pass(app, {}, state, now=3600, secrets=secrets)
    daemon._watchdog_pass(app, {}, state, now=4500, secrets=secrets)
    daemon._watchdog_pass(app, {"a": object()}, state, now=5400, secrets=secrets)
    return sent, state


def test_outage_notices_off_sends_nothing_but_still_tracks_the_outage(monkeypatch, caplog):
    # An external watch (a VPS pinging every site) owns the "unreachable" message, so a
    # site-wide link failure is one notice there rather than one per camera here.
    with caplog.at_level("INFO", logger="tapo_monitor.daemon"):
        sent, state = _run_outage(monkeypatch, outage_notices=False)
    assert sent == []
    assert "not announced" in caplog.text
    assert "a" not in state.recovery_pending      # nothing is owed once it is back
    assert "a" not in state.fail_since


def test_outage_notices_default_on_and_must_be_a_bool(monkeypatch):
    sent, _ = _run_outage(monkeypatch)
    assert len(sent) == 2
    with pytest.raises(cfg.ConfigError, match="outage_notices"):
        cfg.load_config_from_dict(
            {"cameras": [{"name": "a", "host": "203.0.113.10", "outage_notices": "no"}]})


def test_default_snapshot_passes_keyframes_only_from_the_camera_config(monkeypatch):
    # The alert photo of a Reolink must skip to a keyframe (a mid-GOP join gives a gray frame).
    seen = []
    monkeypatch.setattr(daemon.snapshot, "capture_rtsp",
                        lambda url, **kw: seen.append(kw.get("keyframes_only")) or "/tmp/s.jpg")
    for flag in (True, False):
        daemon._default_snapshot(_cam(host="192.0.2.50", rtsp_keyframes_only=flag))(
            object(), {"start_time": 1})
    assert seen == [True, False]


def test_score_result_is_remembered_per_exact_file(tmp_path):
    img = tmp_path / "f.jpg"
    img.write_bytes(b"a")
    daemon._remember_score_result("cam", str(img), {"h": 1})
    assert daemon._recall_score_result("cam", str(img)) == {"h": 1}
    assert daemon._recall_score_result("other", str(img)) is None
    import os
    os.utime(img, ns=(1, 1))              # same path, different file state: no stale hit
    assert daemon._recall_score_result("cam", str(img)) is None
    assert daemon._recall_score_result("cam", str(tmp_path / "gone.jpg")) is None
