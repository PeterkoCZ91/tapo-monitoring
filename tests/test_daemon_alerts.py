import json
from urllib.parse import urlsplit

import pytest

from tapo_monitor import config as cfg
from tapo_monitor import daemon, runtime_state
from tests._daemon_helpers import (  # noqa: F401
    _cam,
    _clip,
    _clip_frames,
    _corroboration_app,
    _CountingNotify,
    _FakeEventCam,
    _FakeHub,
    _frames,
    _fresh_recall_state,
    _group,
    _hub_fail_once,
    _hub_for,
    _hub_secrets,
    _pending,
    _rescue_group,
    _run_pending,
    _run_sampler,
    _sampler_app,
    patch_daemon,
)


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
    patch_daemon(monkeypatch, "_safe_unlink", lambda p: None)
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


def test_default_snapshot_uses_config_rtsp_credentials(monkeypatch):
    monkeypatch.setenv("CAM_RTSP_USER", "camuser")
    monkeypatch.setenv("CAM_RTSP_PASSWORD", "campw")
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
    parts = urlsplit(captured["url"])
    assert (parts.scheme, parts.username, parts.password) == ("rtsp", "camuser", "campw")
    assert (parts.hostname, parts.port, parts.path) == ("192.0.2.50", 8554, "/stream2")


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
    parts = urlsplit(captured["url"])
    assert (parts.scheme, parts.netloc) == ("rtsp", ":@192.0.2.51:554")
    assert parts.path == "/stream1"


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


def _capture_incidents(monkeypatch):
    """Record the incident and the path name each delivery path hands to send_alert_photo."""
    incidents = []
    patch_daemon(monkeypatch, "send_alert_photo",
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
