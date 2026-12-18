import logging
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tapo_monitor import camera, monitor
from tapo_monitor.config import CameraConfig, LightTriggerConfig


class FakeClient:
    def __init__(self, on=True, fail=False):
        self.on = on
        self.fail = fail
        self.reversed = 0

    def getWhitelampStatus(self):
        if self.fail:
            raise RuntimeError("boom")
        return {"status": 1 if self.on else 0, "rest_time": 10}

    def reverseWhitelampStatus(self):
        if self.fail:
            raise RuntimeError("boom")
        self.reversed += 1
        self.on = not self.on


@pytest.fixture(autouse=True)
def _clean():
    camera._lamp_triggers.clear()
    camera._lamp_spans.clear()
    yield
    camera._lamp_triggers.clear()
    camera._lamp_spans.clear()


def _cfg(mode="drop", grace=0, sw="software"):
    lt = LightTriggerConfig(enabled=True, types=("person",), mode=sw,
                            cancel_on_drop=mode, cancel_grace=grace)
    return CameraConfig(name="cam", host="203.0.113.10", light_trigger=lt)


def _arm(client, start=1000.0):
    now = time.time()
    camera.note_whitelamp("cam", now, now + 60)
    camera.note_triggered_lamp("cam", start, client, now + 60, lit_from=now)


def _drop(cfg, start=1000.0, etype="person", path="live", action="drop",
          reason="below_threshold"):
    monitor.audit_event(cfg, {"start_time": start}, etype, path, action, reason=reason)


def test_drop_of_our_incident_turns_lamp_off_and_cuts_span():
    client = FakeClient()
    _arm(client)
    _drop(_cfg())
    assert client.on is False and client.reversed == 1
    assert camera._lamp_spans["cam"][-1][1] <= time.time()
    _drop(_cfg())                       # a second drop never toggles it back on
    assert client.reversed == 1


def test_sd_path_drop_also_cancels():
    client = FakeClient()
    _arm(client)
    _drop(_cfg(), path="sd", reason="fallback_below_threshold")
    assert client.on is False


@pytest.mark.parametrize("kw", [
    {"start": 2000.0},                      # another incident
    {"path": "sampler"},
    {"path": "hubpoll"},
    {"action": "defer"},
    {"action": "send", "reason": None},
    {"etype": "motion"},
    {"reason": "burst_already_sent"},
    {"reason": "followup_pending"},
    {"reason": "panlimit_window"},
])
def test_other_events_leave_the_lamp_alone(kw):
    client = FakeClient()
    _arm(client)
    _drop(_cfg(), **kw)
    assert client.on is True and client.reversed == 0


def test_mode_off_or_firmware_untouched():
    for conf in (_cfg(mode="off"), _cfg(mode="off", sw="firmware")):
        client = FakeClient()
        _arm(client)
        _drop(conf)
        assert client.on is True


def test_lamp_already_dark_is_not_toggled():
    client = FakeClient(on=False)
    _arm(client)
    _drop(_cfg())
    assert client.reversed == 0 and client.on is False


def test_expired_lamp_is_not_cancelled():
    client = FakeClient()
    camera.note_triggered_lamp("cam", 1000.0, client, time.time() - 1)
    _drop(_cfg())
    assert client.reversed == 0


def test_grace_delays_the_switch_off_and_send_aborts_it():
    client = FakeClient()
    _arm(client)
    _drop(_cfg(grace=0.2), start=1000.0)
    assert client.on is True            # not yet
    time.sleep(0.6)
    assert client.on is False

    client2 = FakeClient()
    _arm(client2, start=1001.0)
    _drop(_cfg(grace=0.3), start=1001.0)
    _drop(_cfg(grace=0.3), start=1001.0, action="send", reason=None)
    time.sleep(0.7)
    assert client2.on is True and client2.reversed == 0


def test_a_delayed_switch_off_leaves_the_lamp_a_newer_incident_lit():
    old_client, new_client = FakeClient(), FakeClient()
    _arm(old_client, start=1000.0)
    _drop(_cfg(grace=0.2), start=1000.0)          # incident A is dropped: off in 0.2 s
    _arm(new_client, start=2000.0)                # incident B lights the lamp meanwhile
    time.sleep(0.6)
    assert old_client.reversed == 0               # A's timer must not switch B's lamp off
    assert new_client.reversed == 0 and new_client.on is True


def test_failure_never_raises():
    client = FakeClient(fail=True)
    _arm(client)
    _drop(_cfg())                       # status read raises inside; must not propagate
    assert camera.turn_off_whitelamp(client) is False
    assert camera.cancel_triggered_lamp("nobody", 1.0) is False


def test_cancel_hook_failure_does_not_break_audit(monkeypatch, caplog):
    def boom(*a, **k):
        raise RuntimeError("x")
    monkeypatch.setattr(camera, "cancel_triggered_lamp", boom)
    _arm(FakeClient())
    with caplog.at_level(logging.INFO):
        _drop(_cfg())
    assert "audit camera=" in caplog.text
    # The failure is not swallowed silently: a lamp that stays on has to leave a trace.
    assert "lamp cancel hook failed" in caplog.text


def _run_trigger(light_trigger):
    from datetime import datetime

    from tapo_monitor import config
    from tests.test_monitor import _person_event

    class Cam:
        def getEvents(self):
            return [_person_event(100)]

    cfg = config.load_config_from_dict({"cameras": [{
        "name": "cam", "host": "203.0.113.10", "light_trigger": light_trigger}]}).cameras[0]
    cam = Cam()
    monitor.run_monitor(
        cam, cfg, 0, now=datetime(2026, 1, 1, 2, 0).timestamp(), groq_key="",
        telegram_token="", telegram_chat="", snapshot=lambda *a: None,
        time_str=lambda e: "t", trigger_whitelamp=lambda c: True)
    return cam


def test_trigger_records_incident_only_when_cancel_on_drop_is_on():
    base = {"window": "00:30-04:30", "types": ["person"]}
    _run_trigger(dict(base, cancel_on_drop="drop"))
    assert "cam" in camera._lamp_triggers
    camera._lamp_triggers.clear()
    _run_trigger(base)
    assert "cam" not in camera._lamp_triggers
