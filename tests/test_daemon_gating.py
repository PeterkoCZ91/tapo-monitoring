import json

import pytest

from tapo_monitor import config as cfg
from tapo_monitor import daemon
from tests._daemon_helpers import (  # noqa: F401
    _cam,
    _FakeEventCam,
    _fresh_recall_state,
    _group,
    _no_snapshot,
    patch_daemon,
)
from tests.conftest import FakeResponse as _Resp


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
    patch_daemon(monkeypatch, "_safe_unlink", lambda p: None)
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
        app,
        {},
        daemon.MonitorState(),
        now=1000,
        secrets={},
        last_control=1000,
        control_interval=60,
        hooks=daemon.LoopHooks(run_control=lambda *a, **k: {}, watchdog=lambda *a, **k: seen.__setitem__("wd", k.get("night")), monitor=lambda *a, **k: seen.__setitem__("mon", k.get("night")), drain=lambda *a, **k: seen.__setitem__("drain", k.get("night")), sample=lambda *a, **k: seen.__setitem__("sample", k.get("night")), is_night=lambda: True))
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
        app,
        {},
        state,
        now=100,
        secrets={},
        last_control=None,
        control_interval=60,
        hooks=daemon.LoopHooks(run_control=lambda *args, **kwargs: {"a": plan}, watchdog=lambda *args, **kwargs: None, monitor=lambda *args, **kwargs: None, drain=lambda *args, **kwargs: None, sample=lambda *args, **kwargs: None, guard=lambda *args, **kwargs: None, inspect=lambda app, clients, current, **kwargs:
            seen.append(current.desired_plans["a"]), connect_factory=lambda *args: None, is_night=lambda: True))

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
    patch_daemon(monkeypatch, "score_for", lambda _cfg: lambda _path: 0.01)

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
    patch_daemon(monkeypatch, "resolve_rtsp_credentials", lambda cfg: ("u", "p"))

    def _no_downscale(*a, **k):
        raise AssertionError("must not downscale a frame already at delivery width")

    patch_daemon(monkeypatch, "_reduced", _no_downscale)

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
    patch_daemon(monkeypatch, "_reduced",
                        lambda src, out_dir, run=None, width=None: str(scene))
    patch_daemon(monkeypatch, "resolve_rtsp_credentials", lambda cfg: ("u", "p"))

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
    assert x >= 0 and x + cw <= 1280
    assert y >= 0 and y + ch <= 720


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

    patch_daemon(monkeypatch, "crop_for_subject",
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
