"""Characterization tests for rarely taken branches of ``daemon.apply_plan``.

These pin what the code does today, not what it ought to do.
"""
import logging

import pytest

from tapo_monitor import daemon, tracking
from tests.test_fix_lens_repairs import LENSES, LensCam


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    monkeypatch.setattr(tracking._time, "sleep", lambda _: None)


def _plan(**kw):
    base = dict(autotrack_on=False, rain_parked=False, motion_sensitivity=50,
                smarttrack=(), preset=None)
    base.update(kw)
    return daemon.CameraPlan(**base)


class _PlainCam:
    """A single-lens client with no readable settings and scripted setter outcomes."""

    def __init__(self, daynight_error=None, nvm_current="__unreadable__", nvm_error=None):
        self.daynight_error = daynight_error
        self.nvm_current = nvm_current
        self.nvm_error = nvm_error
        self.writes = []

    def setDayNightMode(self, mode):
        self.writes.append(("day_night", mode))
        if self.daynight_error:
            raise self.daynight_error

    def getNightVisionModeConfig(self):
        if self.nvm_current == "__unreadable__":
            raise RuntimeError("no read")
        return {"image": {"switch": {"night_vision_mode": self.nvm_current}}}

    def setNightVisionModeConfig(self, mode, chn_id=None):
        self.writes.append(("nvm", mode, chn_id))
        if self.nvm_error:
            raise self.nvm_error


def test_day_night_write_refusal_is_a_warning_and_not_counted(caplog):
    cam = _PlainCam(daynight_error=RuntimeError("refused"))
    failures = {}
    with caplog.at_level(logging.WARNING):
        daemon.apply_plan(cam, _plan(night_vision="inf_night"), repair_failures=failures)
    assert ("day_night", "inf_night") in cam.writes
    assert "failed to set day/night mode inf_night" in caplog.text
    # unlike _repair(), this path does not feed repair_failures (pinned as is)
    assert "day_night_mode" not in failures


def test_non_mapping_lamp_reading_counts_as_drift_and_is_rewritten():
    cam = LensCam(lamp={1: "garbage", 2: {"wtl_force_time": "60"}})
    daemon.apply_plan(cam, _plan(whitelamp_force_time=60), repair_failures={},
                      camera="cam1", lenses=LENSES)
    # lens 2 already matches; only the unreadable-shape lens 1 is written
    assert [w for w in cam.writes if w[0] == "lamp"] == [("lamp", 60, False, [1])]


def test_night_vision_mode_single_lens_unreadable_is_written_blind():
    cam = _PlainCam()
    daemon.apply_plan(cam, _plan(night_vision_mode="ir"), repair_failures={})
    assert cam.writes == [("nvm", "ir", None)]


def test_night_vision_mode_single_lens_already_set_is_not_written():
    cam = _PlainCam(nvm_current="ir")
    daemon.apply_plan(cam, _plan(night_vision_mode="ir"), repair_failures={})
    assert cam.writes == []


def test_night_vision_mode_single_lens_refusal_is_counted(caplog):
    cam = _PlainCam(nvm_current="color", nvm_error=RuntimeError("no"))
    failures = {}
    with caplog.at_level(logging.WARNING):
        daemon.apply_plan(cam, _plan(night_vision_mode="ir"), repair_failures=failures)
    assert failures["night_vision_mode"] == 1
    assert "self-heal night_vision_mode refused by camera" in caplog.text


def test_night_vision_mode_is_skipped_when_the_camera_lacks_the_setter():
    class NoSetter:
        pass
    daemon.apply_plan(NoSetter(), _plan(night_vision_mode="ir"), repair_failures={})


def test_night_vision_mode_dual_lens_writes_only_drifted_lens():
    cam = LensCam(nvm={1: "ir", 2: "color"})
    daemon.apply_plan(cam, _plan(night_vision_mode="ir"), repair_failures={},
                      camera="cam1", lenses=LENSES)
    assert [w for w in cam.writes if w[0] == "nvm"] == [("nvm", "ir", [2])]
