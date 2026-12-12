import os
import threading
import time

import pytest

from tapo_monitor import config as cfg
from tapo_monitor import daemon
from tests._daemon_helpers import (  # noqa: F401
    _cam,
    _fresh_recall_state,
    _group,
    _nightvision_fakecam,
    _rescue_group,
    _run_pending,
    _run_sampler,
    _sampler_app,
)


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
