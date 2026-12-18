import json
import logging

import pytest

from tapo_monitor import config as cfg
from tapo_monitor import daemon, enrich
from tests._daemon_helpers import (  # noqa: F401
    CAR,
    _app,
    _app_with_stall_threshold,
    _cam,
    _clip,
    _clip_frames,
    _CountingNotify,
    _FakeEventCam,
    _FakeHub,
    _frames,
    _fresh_recall_state,
    _group,
    _hub_app,
    _hub_for,
    _hub_secrets,
    _no_snapshot,
    _run_vehicle_sampler,
    _run_vehicle_sd,
    _scores,
    _vehicle_app,
    _vehicle_scores,
    _vehicle_sd,
    loop_kw,
    patch_daemon,
)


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

    daemon.loop_step(
        app,
        {},
        daemon.MonitorState(),
        now=1000,
        secrets={},
        last_control=None,
        control_interval=60,
        hooks=daemon.LoopHooks(run_control=record("control"), watchdog=record("watchdog"), inspect=record("inspect"), monitor=record("monitor"), hubpoll=record("hubpoll"), sample=record("sample"), drain=record("drain"), guard=record("guard"), digest=lambda **k: None, connect_factory=lambda *a: None, is_night=lambda: True))
    assert seen == {"control": 0.5, "watchdog": 0.5, "inspect": 0.5, "monitor": 0.3,
                    "hubpoll": 0.3, "sample": 0.3, "drain": 0.3, "guard": 0.5}


def test_backoff_doubles_from_base():
    assert daemon.backoff_seconds(1) == 60
    assert daemon.backoff_seconds(2) == 120
    assert daemon.backoff_seconds(3) == 240


def test_backoff_caps_at_30_min():
    assert daemon.backoff_seconds(10) == 1800
    assert daemon.backoff_seconds(100) == 1800


def test_backoff_zero_before_first_failure():
    assert daemon.backoff_seconds(0) == 0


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
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    app.cameras[0].detection.sources = ["onvif"]     # research-only: the loader refuses it alone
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
    kw = dict(secrets=secrets, control_interval=60,
              **loop_kw(run_control=fake_control, watchdog=fake_watchdog,
                        monitor=fake_monitor, drain=fake_drain,
                        connect_factory=fake_connect_factory))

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
    patch_daemon(monkeypatch, "_safe_unlink", lambda p: None)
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
