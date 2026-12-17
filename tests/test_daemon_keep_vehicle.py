import json

import pytest

from tapo_monitor import config as cfg
from tapo_monitor import daemon
from tests import test_daemon as _td
from tests._daemon_helpers import (  # noqa: F401
    CAR,
    _app,
    _clip_frames,
    _FakeHub,
    _frames,
    _fresh_recall_state,
    _group,
    _hub_app,
    _hub_for,
    _hub_secrets,
    _keep_app,
    _run_sampler,
    _run_vehicle_sampler,
    _run_vehicle_sd,
    _sampler_app,
    _vehicle_app,
    _vehicle_scores,
    _vehicle_sd,
    patch_daemon,
)
from tests.test_daemon import _loiter_app, _run_loiter_ticks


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
    patch_daemon(monkeypatch, "send_alert_photo", lambda *a, **k: True)
    patch_daemon(monkeypatch, "_caption_describe", lambda *a, **k: "")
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
    patch_daemon(monkeypatch, "send_alert_photo", lambda *a, **k: True)
    patch_daemon(monkeypatch, "_caption_describe", lambda *a, **k: "")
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
    patch_daemon(monkeypatch, "send_alert_photo", lambda *a, **k: True)
    patch_daemon(monkeypatch, "_caption_describe", lambda *a, **k: "")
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
    patch_daemon(monkeypatch, "score_for", lambda _cfg: None)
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
    daemon.loop_step(
        app,
        {},
        state,
        now=1000,
        secrets={},
        last_control=1000,
        control_interval=60,
        hooks=daemon.LoopHooks(monitor=noop, hubpoll=noop, sample=noop, drain=noop, guard=noop, digest=noop, late=noop, is_night=lambda: True))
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
    daemon.loop_step(
        app,
        {},
        state,
        now=1000,
        secrets={},
        last_control=None,
        control_interval=60,
        hooks=daemon.LoopHooks(run_control=refused, watchdog=noop, inspect=noop, monitor=noop, hubpoll=noop, sample=noop, drain=noop, guard=noop, digest=noop, late=noop, privacy_notice=noop, detection_notice=noop, connect_factory=lambda *a: None, is_night=lambda: True))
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
    patch_daemon(monkeypatch, "_safe_unlink", lambda p: None)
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
    monkeypatch.setattr(_td, "_loiter_app", named)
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


def test_alert_gate_vehicle_ignores_person_cooldown_when_separate_opted_in():
    state = daemon.MonitorState()
    can, on = daemon.alert_gate(state, "a", cooldown=120, now=1000)
    on("person")
    can2, _ = daemon.alert_gate(state, "a", cooldown=120, now=1050,
                                separate_vehicle_cooldown=True)
    assert can2("vehicle") is True            # person does not eat vehicle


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
    patch_daemon(monkeypatch, "_safe_unlink", lambda p: None)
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


PERSON = {"person": 0.9, "animal": 0.0, "vehicle": 0.0}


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


def test_sd_followup_vehicle_sends_while_a_person_alert_cools_down(monkeypatch):
    sent = []
    app, state, fetch = _vehicle_sd(["/tmp/sdf_1000_1_00.jpg"])
    app.cameras[0].separate_vehicle_cooldown = True
    _vehicle_scores(monkeypatch, {"/tmp/sdf_1000_1_00.jpg": CAR})
    _, on_alert = daemon.alert_gate(state, "a", app.alerts.cooldown, 1290)
    on_alert("person")
    _run_vehicle_sd(app, state, fetch, sent, monkeypatch)
    assert len(sent) == 1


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


def test_lamp_daylight_veto_passes_an_aware_utc_time(monkeypatch):
    import types
    seen = []
    monkeypatch.setattr(daemon.scheduling, "is_night",
                        lambda now, location=None: seen.append(now) or True)
    app = types.SimpleNamespace(location=object())
    lt = types.SimpleNamespace(enabled=True, weather="off", daylight="veto")
    cfg = types.SimpleNamespace(name="a", light_trigger=lt)
    daemon._lamp_veto(app, cfg, 1_700_000_000)()
    assert len(seen) == 1 and seen[0].tzinfo is not None
