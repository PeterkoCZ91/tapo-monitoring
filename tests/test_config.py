import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tapo_monitor import config as cfg


def _minimal():
    return {
        "cameras": [
            {"name": "front", "host": "192.0.2.50"},
        ]
    }


# ── valid configs + defaults ─────────────────────────────────────────────────

def test_minimal_config_loads_with_defaults():
    app = cfg.load_config_from_dict(_minimal())
    assert len(app.cameras) == 1
    cam = app.cameras[0]
    assert cam.name == "front"
    assert cam.host == "192.0.2.50"
    # sensible defaults
    assert cam.role == "tracking"
    assert cam.schedule == "astral"
    assert cam.weather.strategy == "none"
    assert cam.weather.motion_normal == 60
    assert cam.weather.motion_rain == 20
    assert cam.detection.strict_people is True
    assert cam.enrich.snapshot == "rtsp"
    assert cam.enrich.light_status is False


def test_coordinator_group_and_scene_window_parse():
    data = {"cameras": [{"name": "f", "host": "192.0.2.50", "coordinator": {
        "group": "overlap-group", "scene_window": 18,
    }}]}

    coordinator = cfg.load_config_from_dict(data).cameras[0].coordinator

    assert coordinator.group == "overlap-group"
    assert coordinator.scene_window == 18


def test_coordinator_scene_window_rejects_non_positive_value():
    data = {"cameras": [{"name": "f", "host": "192.0.2.50", "coordinator": {
        "scene_window": 0,
    }}]}

    with pytest.raises(cfg.ConfigError, match="scene_window"):
        cfg.load_config_from_dict(data)


def _grouped(*cams):
    return {"cameras": [
        {"name": name, "host": f"192.0.2.{50 + i}",
         "coordinator": {"group": group, **({"camera_order": order} if order else {})}}
        for i, (name, group, order) in enumerate(cams)
    ]}


def test_coordinator_camera_order_naming_its_own_group_loads():
    data = _grouped(("gate", "yard", ["gate", "porch"]), ("porch", "yard", None))

    coordinator = cfg.load_config_from_dict(data).cameras[0].coordinator

    assert coordinator.camera_order == ("gate", "porch")


def test_coordinator_camera_order_rejects_a_camera_of_another_group():
    # A name from another group never meets this camera in the scene window, so
    # direction would stay unknown forever without anything saying why.
    data = _grouped(("gate", "yard", ["gate", "garage"]), ("porch", "yard", None),
                    ("garage", "street", None))

    with pytest.raises(cfg.ConfigError) as exc:
        cfg.load_config_from_dict(data)

    message = str(exc.value)
    assert "camera 'gate'" in message
    assert "'yard'" in message
    assert "'garage'" in message
    assert "'porch'" not in message.split("members")[0]


def test_coordinator_camera_order_rejects_an_unknown_camera_name():
    data = _grouped(("gate", "yard", ["gate", "porh", "shed"]), ("porch", "yard", None))

    with pytest.raises(cfg.ConfigError, match=r"camera 'gate'.*'porh', 'shed'.*'yard'"):
        cfg.load_config_from_dict(data)


def test_coordinator_camera_order_requires_a_group():
    data = {"cameras": [{"name": "gate", "host": "192.0.2.50",
                         "coordinator": {"camera_order": ["gate"]}}]}

    with pytest.raises(cfg.ConfigError, match=r"camera 'gate'.*camera_order.*group"):
        cfg.load_config_from_dict(data)


def test_night_vision_defaults_none_and_parses():
    assert cfg.load_config_from_dict(_minimal()).cameras[0].night_vision is None
    data = {"cameras": [{"name": "f", "host": "192.0.2.50", "night_vision": "ir"}]}
    assert cfg.load_config_from_dict(data).cameras[0].night_vision == "ir"


def test_night_vision_rejects_bad_value():
    data = {"cameras": [{"name": "f", "host": "192.0.2.50", "night_vision": "sometimes"}]}
    with pytest.raises(cfg.ConfigError):
        cfg.load_config_from_dict(data)


def test_snapshot_source_defaults_sd():
    assert cfg.load_config_from_dict(_minimal()).cameras[0].snapshot_source == "sd"


def test_snapshot_source_recording_requires_sd_snapshot():
    ok = {"cameras": [{"name": "f", "host": "192.0.2.50",
                       "sd_snapshot": True, "snapshot_source": "recording"}]}
    assert cfg.load_config_from_dict(ok).cameras[0].snapshot_source == "recording"
    bad = {"cameras": [{"name": "f", "host": "192.0.2.50", "snapshot_source": "recording"}]}
    with pytest.raises(cfg.ConfigError):
        cfg.load_config_from_dict(bad)


def test_snapshot_source_rejects_bad_value():
    data = {"cameras": [{"name": "f", "host": "192.0.2.50", "snapshot_source": "cloud"}]}
    with pytest.raises(cfg.ConfigError):
        cfg.load_config_from_dict(data)


def test_crop_to_subject_defaults_false_and_parses():
    assert cfg.load_config_from_dict(_minimal()).cameras[0].crop_to_subject is False
    data = {"cameras": [{"name": "f", "host": "192.0.2.50", "crop_to_subject": True}]}
    assert cfg.load_config_from_dict(data).cameras[0].crop_to_subject is True


def test_scorer_tiles_defaults_one_and_parses():
    assert cfg.load_config_from_dict(_minimal()).cameras[0].scorer.tiles == 1
    data = {"cameras": [{"name": "f", "host": "192.0.2.50",
                         "scorer": {"url": "http://x/score", "tiles": 2}}]}
    assert cfg.load_config_from_dict(data).cameras[0].scorer.tiles == 2


def test_scorer_tiles_rejects_below_one():
    data = {"cameras": [{"name": "f", "host": "192.0.2.50", "scorer": {"tiles": 0}}]}
    with pytest.raises(cfg.ConfigError):
        cfg.load_config_from_dict(data)


def test_pan_limit_defaults_disabled():
    pl = cfg.load_config_from_dict(_minimal()).cameras[0].pan_limit
    assert pl.enabled is False and pl.margin == 0.01 and pl.poll_interval == 6


def test_pan_limit_parses():
    data = {"cameras": [{"name": "f", "host": "192.0.2.50", "pan_limit": {
        "enabled": True, "margin": 0.02, "poll_interval": 8, "onvif_port": 2020,
        "onvif_user_env": "ONVIF_USER", "onvif_password_env": "ONVIF_PASS"}}]}
    pl = cfg.load_config_from_dict(data).cameras[0].pan_limit
    assert pl.enabled is True and pl.margin == 0.02 and pl.poll_interval == 8
    assert pl.onvif_user_env == "ONVIF_USER" and pl.onvif_port == 2020


@pytest.mark.parametrize("value", [0, -1, True, "soon", float("nan"), float("inf")])
def test_pan_limit_evidence_budget_rejects_bad_values(value):
    data = {"cameras": [{"name": "a", "host": "203.0.113.10",
                         "pan_limit": {"evidence_budget": value}}]}
    with pytest.raises(cfg.ConfigError, match="evidence_budget"):
        cfg.load_config_from_dict(data)


def test_pan_limit_evidence_budget_parses():
    data = {"cameras": [{"name": "a", "host": "203.0.113.10",
                         "pan_limit": {"evidence_budget": 1.5}}]}
    assert cfg.load_config_from_dict(data).cameras[0].pan_limit.evidence_budget == 1.5


def test_pan_limit_recall_evidence_defaults_on():
    assert cfg.load_config_from_dict(_minimal()).cameras[0].pan_limit.recall_evidence is True


def test_pan_limit_recall_evidence_parses_off():
    data = {"cameras": [{"name": "a", "host": "203.0.113.10",
                         "pan_limit": {"recall_evidence": False}}]}
    assert cfg.load_config_from_dict(data).cameras[0].pan_limit.recall_evidence is False


@pytest.mark.parametrize("value", ["no", 0, 1, None, "false"])
def test_pan_limit_recall_evidence_rejects_non_bool(value):
    data = {"cameras": [{"name": "a", "host": "203.0.113.10",
                         "pan_limit": {"recall_evidence": value}}]}
    with pytest.raises(cfg.ConfigError, match="recall_evidence"):
        cfg.load_config_from_dict(data)


def test_pan_limit_recall_evidence_off_rejects_an_evidence_budget():
    # A budget for a frame that is never grabbed is a contradiction, not a no-op.
    data = {"cameras": [{"name": "a", "host": "203.0.113.10", "pan_limit": {
        "recall_evidence": False, "evidence_budget": 2}}]}
    with pytest.raises(cfg.ConfigError, match="evidence_budget.*recall_evidence"):
        cfg.load_config_from_dict(data)


def test_pan_limit_recall_evidence_is_accepted_and_ignored_in_stop_mode():
    data = {"cameras": [{"name": "a", "host": "203.0.113.10", "pan_limit": {
        "mode": "stop", "right_preset": "4", "recall_evidence": False}}]}
    pl = cfg.load_config_from_dict(data).cameras[0].pan_limit
    assert pl.mode == "stop" and pl.recall_evidence is False


def test_pan_limit_hold_grace_defaults_to_twenty_seconds():
    pl = cfg.load_config_from_dict(_minimal()).cameras[0].pan_limit
    assert pl.hold_grace == 20


def test_pan_limit_hold_grace_parses_and_rejects_negative():
    data = {"cameras": [{"name": "f", "host": "192.0.2.50",
                         "pan_limit": {"hold_grace": 0}}]}
    assert cfg.load_config_from_dict(data).cameras[0].pan_limit.hold_grace == 0
    data["cameras"][0]["pan_limit"]["hold_grace"] = -1
    with pytest.raises(cfg.ConfigError, match="hold_grace"):
        cfg.load_config_from_dict(data)


def test_pan_limit_parses_tilt_window():
    data = {"cameras": [{"name": "f", "host": "192.0.2.50", "pan_limit": {
        "enabled": True, "tilt": True, "tilt_min": -1.0, "tilt_max": -0.6}}]}
    pl = cfg.load_config_from_dict(data).cameras[0].pan_limit
    assert pl.tilt is True and pl.tilt_min == -1.0 and pl.tilt_max == -0.6


def test_pan_limit_tilt_defaults_to_off():
    # Derived from presets a tilt bound is only meaningful when the presets sit at
    # sensible heights, so it is opted into per camera rather than assumed.
    data = {"cameras": [{"name": "f", "host": "192.0.2.50",
                         "pan_limit": {"enabled": True}}]}
    pl = cfg.load_config_from_dict(data).cameras[0].pan_limit
    assert pl.tilt is False and pl.tilt_min is None and pl.tilt_max is None


def test_pan_limit_rejects_inverted_tilt_window():
    data = {"cameras": [{"name": "f", "host": "192.0.2.50", "pan_limit": {
        "tilt": True, "tilt_min": -0.6, "tilt_max": -1.0}}]}
    with pytest.raises(cfg.ConfigError):
        cfg.load_config_from_dict(data)


def test_pan_limit_rejects_bad_poll_interval():
    data = {"cameras": [{"name": "f", "host": "192.0.2.50",
                         "pan_limit": {"poll_interval": 0}}]}
    with pytest.raises(cfg.ConfigError):
        cfg.load_config_from_dict(data)


def test_multiple_cameras():
    data = {"cameras": [
        {"name": "a", "host": "198.51.100.10"},
        {"name": "b", "host": "198.51.100.11", "role": "static"},
    ]}
    app = cfg.load_config_from_dict(data)
    assert [c.name for c in app.cameras] == ["a", "b"]
    assert app.cameras[1].role == "static"


def test_location_and_weather_parsed():
    data = {
        "location": {"lat": 50.0, "lon": 14.0, "tz": "Europe/Prague"},
        "cameras": [{
            "name": "yard", "host": "198.51.100.12",
            "weather": {"strategy": "lower_sensitivity", "motion_rain": 10},
        }],
    }
    app = cfg.load_config_from_dict(data)
    assert app.location.lat == 50.0
    assert app.cameras[0].weather.strategy == "lower_sensitivity"
    assert app.cameras[0].weather.motion_rain == 10
    assert app.cameras[0].weather.storm_park is False   # opt-in, off by default


def test_storm_park_parsed():
    data = {"cameras": [{
        "name": "yard", "host": "198.51.100.12",
        "weather": {"strategy": "lower_sensitivity", "storm_park": True},
    }]}
    app = cfg.load_config_from_dict(data)
    assert app.cameras[0].weather.storm_park is True


# ── validation errors ────────────────────────────────────────────────────────

def test_no_cameras_is_error():
    with pytest.raises(cfg.ConfigError):
        cfg.load_config_from_dict({"cameras": []})


def test_missing_host_is_error():
    with pytest.raises(cfg.ConfigError):
        cfg.load_config_from_dict({"cameras": [{"name": "x"}]})


def test_missing_name_is_error():
    with pytest.raises(cfg.ConfigError):
        cfg.load_config_from_dict({"cameras": [{"host": "198.51.100.10"}]})


def test_invalid_role_is_error():
    with pytest.raises(cfg.ConfigError):
        cfg.load_config_from_dict({"cameras": [{"name": "x", "host": "203.0.113.10", "role": "spinning"}]})


def test_invalid_schedule_is_error():
    with pytest.raises(cfg.ConfigError):
        cfg.load_config_from_dict({"cameras": [{"name": "x", "host": "203.0.113.10", "schedule": "midnight"}]})


def test_invalid_weather_strategy_is_error():
    with pytest.raises(cfg.ConfigError):
        cfg.load_config_from_dict({"cameras": [
            {"name": "x", "host": "203.0.113.10", "weather": {"strategy": "make_it_rain"}}
        ]})


def test_invalid_detection_source_is_error():
    with pytest.raises(cfg.ConfigError):
        cfg.load_config_from_dict({"cameras": [
            {"name": "x", "host": "203.0.113.10", "detection": {"sources": ["telepathy"]}}
        ]})


def test_strict_people_requires_a_boolean():
    with pytest.raises(cfg.ConfigError):
        cfg.load_config_from_dict({"cameras": [{
            "name": "x", "host": "203.0.113.10",
            "detection": {"strict_people": "false"},
        }]})


def test_caption_camera_is_off_by_default_and_opt_in():
    assert cfg.load_config_from_dict(_minimal()).cameras[0].caption_camera is False
    data = _minimal()
    data["cameras"][0]["caption_camera"] = True
    assert cfg.load_config_from_dict(data).cameras[0].caption_camera is True


@pytest.mark.parametrize("value", ["true", "yes", 1, 0, None])
def test_caption_camera_requires_a_boolean(value):
    data = _minimal()
    data["cameras"][0]["caption_camera"] = value
    with pytest.raises(cfg.ConfigError, match="caption_camera"):
        cfg.load_config_from_dict(data)


def test_duplicate_camera_names_is_error():
    with pytest.raises(cfg.ConfigError):
        cfg.load_config_from_dict({"cameras": [
            {"name": "dup", "host": "203.0.113.10"},
            {"name": "dup", "host": "203.0.113.11"},
        ]})


def test_error_message_names_the_camera():
    with pytest.raises(cfg.ConfigError) as exc:
        cfg.load_config_from_dict({"cameras": [{"name": "porch", "host": "203.0.113.10", "role": "bad"}]})
    assert "porch" in str(exc.value)


def test_shipped_example_config_is_valid():
    example = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "cameras.example.yaml"
    )
    app = cfg.load_config(example)
    assert [c.name for c in app.cameras] == ["front", "yard"]
    assert app.telegram["token_env"] == "TELEGRAM_TOKEN"
    # credential env references parsed from the example
    assert app.cameras[0].user_env == "CAM_USER"
    assert app.cameras[0].password_env == "CAM_PASSWORD"
    # RTSP credential env references parsed from the example
    assert app.cameras[0].rtsp_user_env == "CAM_RTSP_USER"
    assert app.cameras[0].rtsp_password_env == "CAM_RTSP_PASSWORD"
    # alerts block parsed
    assert app.alerts.cooldown == 120
    assert app.alerts.outage_threshold == 900


# ── credential env fields ─────────────────────────────────────────────────────

def test_config_without_credential_fields_validates():
    app = cfg.load_config_from_dict(_minimal())
    cam = app.cameras[0]
    assert cam.user_env is None
    assert cam.password_env is None
    assert cam.cloud_password_env is None


def test_config_with_credential_fields_validates():
    data = {"cameras": [{
        "name": "front", "host": "192.0.2.50",
        "user_env": "CAM_USER", "password_env": "CAM_PASSWORD",
        "cloud_password_env": "CAM_CLOUD",
    }]}
    cam = cfg.load_config_from_dict(data).cameras[0]
    assert cam.user_env == "CAM_USER"
    assert cam.password_env == "CAM_PASSWORD"
    assert cam.cloud_password_env == "CAM_CLOUD"


def test_person_sensitivity_defaults_to_none():
    cam = cfg.load_config_from_dict(_minimal()).cameras[0]
    assert cam.person_sensitivity is None


def test_person_sensitivity_round_trips():
    data = {"cameras": [{
        "name": "front", "host": "192.0.2.50", "person_sensitivity": 40,
    }]}
    cam = cfg.load_config_from_dict(data).cameras[0]
    assert cam.person_sensitivity == 40


def test_alerts_defaults_when_absent():
    app = cfg.load_config_from_dict(_minimal())
    assert app.alerts.cooldown == 120
    assert app.alerts.outage_threshold == 900


def test_alerts_override():
    data = {"alerts": {"cooldown": 30, "outage_threshold": 60},
            "cameras": [{"name": "front", "host": "192.0.2.50"}]}
    app = cfg.load_config_from_dict(data)
    assert app.alerts.cooldown == 30
    assert app.alerts.outage_threshold == 60


def test_crop_from_native_requires_crop_to_subject():
    # On its own the flag buys a multi-second native grab per frame and crops nothing.
    data = {"cameras": [{"name": "front", "host": "192.0.2.50", "crop_from_native": True}]}
    with pytest.raises(cfg.ConfigError, match="crop_from_native"):
        cfg.load_config_from_dict(data)


def test_stall_threshold_defaults_and_overrides():
    assert cfg.load_config_from_dict(_minimal()).alerts.stall_threshold == 900
    data = {"alerts": {"stall_threshold": 300},
            "cameras": [{"name": "front", "host": "192.0.2.50"}]}
    assert cfg.load_config_from_dict(data).alerts.stall_threshold == 300


def test_event_watchdog_defaults_and_overrides():
    app = cfg.load_config_from_dict(_minimal())
    assert app.alerts.event_failure_threshold == 300
    assert app.alerts.event_restart_threshold == 900
    assert app.alerts.event_restart_enabled is True
    data = {"alerts": {"event_failure_threshold": 20, "event_restart_threshold": 40,
                         "event_restart_enabled": False},
            "cameras": [{"name": "front", "host": "192.0.2.50"}]}
    app = cfg.load_config_from_dict(data)
    assert app.alerts.event_failure_threshold == 20
    assert app.alerts.event_restart_threshold == 40
    assert app.alerts.event_restart_enabled is False


@pytest.mark.parametrize(
    ("alerts", "message"),
    [({"event_failure_threshold": 0}, "event_failure_threshold"),
     ({"event_failure_threshold": 60, "event_restart_threshold": 30},
      "event_restart_threshold")],
)
def test_event_watchdog_rejects_unsafe_ranges(alerts, message):
    data = {"alerts": alerts, "cameras": [{"name": "front", "host": "192.0.2.50"}]}
    with pytest.raises(cfg.ConfigError, match=message):
        cfg.load_config_from_dict(data)



def test_observability_defaults_are_safe_and_opt_in():
    obs = cfg.load_config_from_dict(_minimal()).observability
    assert obs.digital_twin is False
    assert obs.drift_alerts is False
    assert obs.ledger is False
    assert obs.probe_interval == 900
    assert obs.ledger_retention_days == 30
    assert obs.shadow_match_window == 20


def test_observability_overrides_round_trip():
    data = {
        "observability": {
            "digital_twin": True,
            "probe_interval": 600,
            "drift_alerts": True,
            "ledger": True,
            "ledger_retention_days": 14,
            "shadow_match_window": 12,
        },
        "cameras": [{"name": "front", "host": "192.0.2.50"}],
    }
    obs = cfg.load_config_from_dict(data).observability
    assert obs.digital_twin is True
    assert obs.probe_interval == 600
    assert obs.drift_alerts is True
    assert obs.ledger is True
    assert obs.ledger_retention_days == 14
    assert obs.shadow_match_window == 12


@pytest.mark.parametrize(
    ("key", "value"),
    [("probe_interval", 59), ("ledger_retention_days", 0), ("shadow_match_window", 0)],
)
def test_observability_rejects_unsafe_ranges(key, value):
    data = {
        "observability": {key: value},
        "cameras": [{"name": "front", "host": "192.0.2.50"}],
    }
    with pytest.raises(cfg.ConfigError):
        cfg.load_config_from_dict(data)


def test_status_endpoint_defaults_off_and_localhost():
    obs = cfg.load_config_from_dict(_minimal()).observability
    assert obs.status_port == 0
    assert obs.status_bind == "127.0.0.1"


def test_status_endpoint_opt_in_round_trip():
    data = {
        "observability": {"status_port": 8730, "status_bind": "192.0.2.20"},
        "cameras": [{"name": "front", "host": "192.0.2.50"}],
    }
    obs = cfg.load_config_from_dict(data).observability
    assert obs.status_port == 8730
    assert obs.status_bind == "192.0.2.20"


@pytest.mark.parametrize(
    ("key", "value"),
    [("status_port", -1), ("status_port", 65536), ("status_port", "web"),
     ("status_bind", ""), ("status_bind", 42)],
)
def test_status_endpoint_rejects_invalid_values(key, value):
    data = {
        "observability": {key: value},
        "cameras": [{"name": "front", "host": "192.0.2.50"}],
    }
    with pytest.raises(cfg.ConfigError, match=key):
        cfg.load_config_from_dict(data)


# ── resolve_camera_credentials (monkeypatched env) ───────────────────────────

def _cred_cam(**overrides):
    base = {"name": "front", "host": "192.0.2.50"}
    base.update(overrides)
    return cfg.load_config_from_dict({"cameras": [base]}).cameras[0]


def test_resolve_credentials_present(monkeypatch):
    monkeypatch.setenv("CAM_USER", "admin")
    monkeypatch.setenv("CAM_PASSWORD", "pw")
    monkeypatch.setenv("CAM_CLOUD", "cloudpw")
    cam = _cred_cam(user_env="CAM_USER", password_env="CAM_PASSWORD",
                    cloud_password_env="CAM_CLOUD")
    assert cfg.resolve_camera_credentials(cam) == ("admin", "pw", "cloudpw")


def test_resolve_credentials_missing_is_empty(monkeypatch):
    monkeypatch.delenv("NOPE_USER", raising=False)
    monkeypatch.delenv("NOPE_PW", raising=False)
    cam = _cred_cam(user_env="NOPE_USER", password_env="NOPE_PW")
    assert cfg.resolve_camera_credentials(cam) == ("", "", "")


def test_resolve_credentials_cloud_falls_back_to_password(monkeypatch):
    monkeypatch.setenv("CAM_USER", "admin")
    monkeypatch.setenv("CAM_PASSWORD", "pw")
    monkeypatch.delenv("CAM_CLOUD", raising=False)
    cam = _cred_cam(user_env="CAM_USER", password_env="CAM_PASSWORD",
                    cloud_password_env="CAM_CLOUD")
    assert cfg.resolve_camera_credentials(cam) == ("admin", "pw", "pw")


def test_resolve_credentials_no_env_names(monkeypatch):
    cam = _cred_cam()
    assert cfg.resolve_camera_credentials(cam) == ("", "", "")


# ── RTSP credential / stream fields ──────────────────────────────────────────

def test_rtsp_fields_default_when_absent():
    cam = _cred_cam()
    assert cam.rtsp_user_env is None
    assert cam.rtsp_password_env is None
    assert cam.rtsp_port == 554
    assert cam.rtsp_stream == "stream1"
    assert cam.rtsp_timeout == 15


def test_rtsp_timeout_parsed():
    assert _cred_cam(rtsp_timeout=25).rtsp_timeout == 25


def test_rtsp_fields_parsed():
    cam = _cred_cam(
        rtsp_user_env="CAM_RTSP_USER",
        rtsp_password_env="CAM_RTSP_PASSWORD",
        rtsp_port=8554,
        rtsp_stream="stream2",
    )
    assert cam.rtsp_user_env == "CAM_RTSP_USER"
    assert cam.rtsp_password_env == "CAM_RTSP_PASSWORD"
    assert cam.rtsp_port == 8554
    assert cam.rtsp_stream == "stream2"


def test_rtsp_port_as_string_is_coerced():
    cam = _cred_cam(rtsp_port="8554")
    assert cam.rtsp_port == 8554


def test_invalid_rtsp_port_is_error():
    with pytest.raises(cfg.ConfigError):
        cfg.load_config_from_dict({"cameras": [
            {"name": "x", "host": "203.0.113.10", "rtsp_port": "not-a-number"}
        ]})


def test_resolve_rtsp_credentials_present(monkeypatch):
    monkeypatch.setenv("CAM_RTSP_USER", "rtspadmin")
    monkeypatch.setenv("CAM_RTSP_PASSWORD", "rtsppw")
    cam = _cred_cam(rtsp_user_env="CAM_RTSP_USER", rtsp_password_env="CAM_RTSP_PASSWORD")
    assert cfg.resolve_rtsp_credentials(cam) == ("rtspadmin", "rtsppw")


def test_resolve_rtsp_credentials_missing_is_empty(monkeypatch):
    monkeypatch.delenv("NOPE_RTSP_USER", raising=False)
    monkeypatch.delenv("NOPE_RTSP_PW", raising=False)
    cam = _cred_cam(rtsp_user_env="NOPE_RTSP_USER", rtsp_password_env="NOPE_RTSP_PW")
    assert cfg.resolve_rtsp_credentials(cam) == ("", "")


def test_resolve_rtsp_credentials_no_env_names():
    cam = _cred_cam()
    assert cfg.resolve_rtsp_credentials(cam) == ("", "")


# ── sd_snapshot flag ──────────────────────────────────────────────────────────

def test_camera_sd_snapshot_defaults_false():
    app = cfg.load_config_from_dict({"cameras": [{"name": "front", "host": "192.0.2.50"}]})
    assert app.cameras[0].sd_snapshot is False


def test_camera_sd_snapshot_parsed_true():
    app = cfg.load_config_from_dict({
        "cameras": [{"name": "front", "host": "192.0.2.50", "sd_snapshot": True}]})
    assert app.cameras[0].sd_snapshot is True


def test_loop_defaults():
    app = cfg.load_config_from_dict({"cameras": [{"name": "x", "host": "203.0.113.10"}]})
    assert app.loop.event_interval == 4
    assert app.loop.control_interval == 60


def test_loop_overrides():
    app = cfg.load_config_from_dict({
        "cameras": [{"name": "x", "host": "203.0.113.10"}],
        "loop": {"event_interval": 3, "control_interval": 90},
    })
    assert app.loop.event_interval == 3
    assert app.loop.control_interval == 90


def test_camera_config_parses_sd_span_cap():
    app = cfg.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10", "sd_span_cap": 120},
                     {"name": "b", "host": "203.0.113.11"}]})
    assert app.cameras[0].sd_span_cap == 120
    assert app.cameras[1].sd_span_cap is None     # default: package cap decides


def test_camera_config_parses_sd_motion_span_cap():
    app = cfg.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10",
                      "sd_motion_span_cap": 48}]})
    assert app.cameras[0].sd_motion_span_cap == 48


def test_camera_config_parses_sd_motion():
    app = cfg.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10", "sd_motion": True},
                     {"name": "b", "host": "203.0.113.11"}]})
    assert app.cameras[0].sd_motion is True
    assert app.cameras[1].sd_motion is False    # opt-in: costs a download per burst


def test_camera_config_parses_sd_jobs_per_tick():
    app = cfg.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10", "sd_jobs_per_tick": 1},
                     {"name": "b", "host": "203.0.113.11"}]})
    assert app.cameras[0].sd_jobs_per_tick == 1
    assert app.cameras[1].sd_jobs_per_tick is None


def test_camera_config_sd_frame_pick_defaults_to_todays_behaviour():
    app = cfg.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10"},
                     {"name": "b", "host": "203.0.113.11", "sd_frame_pick": "largest"},
                     {"name": "c", "host": "203.0.113.12", "sd_frame_pick": "largest",
                      "sd_dense_start": False},
                     {"name": "d", "host": "203.0.113.13", "sd_dense_start": True}]})
    picks = [(c.sd_frame_pick, c.sd_dense_start) for c in app.cameras]
    # Dense start follows the pick unless set: alone it lets "sharpest" choose a later,
    # smaller subject, so it is on by default only together with "largest".
    assert picks == [("sharpest", False), ("largest", True), ("largest", False),
                     ("sharpest", True)]


def test_camera_config_accepts_the_tallest_pick_and_dense_start_follows_it():
    app = cfg.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10", "sd_frame_pick": "tallest"}]})
    assert (app.cameras[0].sd_frame_pick, app.cameras[0].sd_dense_start) == ("tallest", True)


def test_camera_config_sd_scoring_concurrency_is_bounded_and_defaults_to_one():
    app = cfg.load_config_from_dict({"cameras": [
        {"name": "a", "host": "203.0.113.10"},
        {"name": "b", "host": "203.0.113.11", "sd_score_parallel": 4}]})
    assert [c.sd_score_parallel for c in app.cameras] == [1, 4]
    for invalid in (0, -1, 5, True, False, 1.5, "2", None):
        with pytest.raises(cfg.ConfigError, match="sd_score_parallel"):
            cfg.load_config_from_dict({"cameras": [
                {"name": "a", "host": "203.0.113.10", "sd_score_parallel": invalid}]})


def test_camera_config_sd_prefer_face_is_off_by_default_and_must_be_a_bool():
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    assert app.cameras[0].sd_prefer_face is False
    app = cfg.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10", "sd_prefer_face": True}]})
    assert app.cameras[0].sd_prefer_face is True
    with pytest.raises(cfg.ConfigError, match="sd_prefer_face"):
        cfg.load_config_from_dict(
            {"cameras": [{"name": "a", "host": "203.0.113.10", "sd_prefer_face": "yes"}]})


def test_camera_config_rejects_bad_sd_frame_pick_and_dense_start():
    with pytest.raises(cfg.ConfigError, match="sd_frame_pick"):
        cfg.load_config_from_dict(
            {"cameras": [{"name": "a", "host": "203.0.113.10", "sd_frame_pick": "biggest"}]})
    with pytest.raises(cfg.ConfigError, match="sd_dense_start"):
        cfg.load_config_from_dict(
            {"cameras": [{"name": "a", "host": "203.0.113.10", "sd_dense_start": "yes"}]})
    with pytest.raises(cfg.ConfigError, match="did you mean 'sd_frame_pick'"):
        cfg.load_config_from_dict(
            {"cameras": [{"name": "a", "host": "203.0.113.10", "sd_frame_pik": "largest"}]})


def test_camera_config_min_person_height_validation():
    for bad in (True, "tall", 1.5, -0.1):
        with pytest.raises(cfg.ConfigError, match="min_person_height"):
            cfg.load_config_from_dict(
                {"cameras": [{"name": "a", "host": "203.0.113.10", "min_person_height": bad}]})
    ok = cfg.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10", "min_person_height": 0.3}]})
    assert ok.cameras[0].min_person_height == 0.3


# ── sampler and scorer config ────────────────────────────────────────────────

def test_sampler_scorer_defaults_off():
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    cam = app.cameras[0]
    assert cam.sampler.enabled is False
    assert (cam.sampler.interval, cam.sampler.max_frames, cam.sampler.group_gap) == (30, 6, 90)
    assert cam.sampler.stream is None
    assert cam.sampler.low_score_exit == 0
    assert cam.sampler.low_score == 0.15
    assert cam.scorer.url is None
    assert cam.scorer.threshold == 0.4
    assert cam.scorer.timeout == 10


def test_sampler_scorer_parsed():
    app = cfg.load_config_from_dict({"cameras": [{
        "name": "a", "host": "203.0.113.10",
        "sampler": {"enabled": True, "interval": 20, "max_frames": 4,
                    "group_gap": 60, "stream": "stream1",
                    "low_score_exit": 3, "low_score": 0.2},
        "scorer": {"url": "http://127.0.0.1:8765/score", "threshold": 0.55, "timeout": 5},
    }]})
    cam = app.cameras[0]
    assert cam.sampler.enabled is True
    assert (cam.sampler.interval, cam.sampler.max_frames, cam.sampler.group_gap) == (20, 4, 60)
    assert cam.sampler.stream == "stream1"
    assert cam.sampler.low_score_exit == 3
    assert cam.sampler.low_score == 0.2
    assert cam.scorer.url == "http://127.0.0.1:8765/score"
    assert cam.scorer.threshold == 0.55
    assert cam.scorer.timeout == 5


def test_scorer_threshold_validated():
    with pytest.raises(cfg.ConfigError):
        cfg.load_config_from_dict({"cameras": [{
            "name": "a", "host": "203.0.113.10",
            "scorer": {"url": "http://x/score", "threshold": 1.5},
        }]})


def test_sampler_interval_validated():
    with pytest.raises(cfg.ConfigError):
        cfg.load_config_from_dict({"cameras": [{
            "name": "a", "host": "203.0.113.10",
            "sampler": {"enabled": True, "interval": 0},
        }]})


def test_night_only_defaults_false():
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    assert app.cameras[0].night_only is False


def test_night_only_parsed():
    app = cfg.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10", "night_only": True}]})
    assert app.cameras[0].night_only is True


def test_quiet_hours_defaults_none():
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    assert app.cameras[0].quiet_hours is None


def test_quiet_hours_parses_to_minute_pair():
    app = cfg.load_config_from_dict({"cameras": [{
        "name": "a", "host": "203.0.113.10", "quiet_hours": "00:30-04:30",
    }]})
    assert app.cameras[0].quiet_hours == (30, 270)


def test_quiet_hours_rejects_bad_format():
    data = {"cameras": [{"name": "a", "host": "203.0.113.10", "quiet_hours": "not a window"}]}
    with pytest.raises(cfg.ConfigError, match="quiet_hours"):
        cfg.load_config_from_dict(data)


def test_quiet_hours_and_night_only_are_mutually_exclusive():
    data = {"cameras": [{
        "name": "a", "host": "203.0.113.10", "night_only": True, "quiet_hours": "00:30-04:30",
    }]}
    with pytest.raises(cfg.ConfigError, match="mutually exclusive"):
        cfg.load_config_from_dict(data)


def test_quiet_hours_mutes_inside_window():
    from datetime import datetime

    from tapo_monitor import daemon
    app = cfg.load_config_from_dict({"cameras": [{
        "name": "a", "host": "203.0.113.10", "quiet_hours": "00:30-04:30",
    }]})
    cam_cfg = app.cameras[0]
    inside = datetime(2026, 1, 1, 2, 0).timestamp()
    outside = datetime(2026, 1, 1, 12, 0).timestamp()
    assert daemon.camera_muted(cam_cfg, night=False, now=inside) is True
    assert daemon.camera_muted(cam_cfg, night=False, now=outside) is False


def test_light_trigger_defaults():
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    lt = app.cameras[0].light_trigger
    assert lt.enabled is False
    assert lt.window is None
    assert lt.types == ("person", "motion")


def test_light_trigger_parses_string():
    app = cfg.load_config_from_dict({"cameras": [{
        "name": "a", "host": "203.0.113.10", "light_trigger": "00:30-04:30",
    }]})
    lt = app.cameras[0].light_trigger
    assert lt.enabled is True
    assert lt.window == (30, 270)
    assert lt.types == ("person", "motion")


def test_light_trigger_parses_dict():
    app = cfg.load_config_from_dict({"cameras": [{
        "name": "a", "host": "203.0.113.10",
        "light_trigger": {"enabled": True, "window": "00:30-04:30", "types": ["person"]},
    }]})
    lt = app.cameras[0].light_trigger
    assert lt.enabled is True
    assert lt.window == (30, 270)
    assert lt.types == ("person",)


def test_light_trigger_dict_window_defaults_enabled_true():
    app = cfg.load_config_from_dict({"cameras": [{
        "name": "a", "host": "203.0.113.10",
        "light_trigger": {"window": "00:30-04:30"},
    }]})
    lt = app.cameras[0].light_trigger
    assert lt.enabled is True
    assert lt.window == (30, 270)
    assert lt.types == ("person", "motion")


def test_light_trigger_mode_defaults_to_software_and_parses_firmware():
    base = {"name": "a", "host": "203.0.113.10"}
    app = cfg.load_config_from_dict({"cameras": [dict(base, light_trigger="00:30-04:30")]})
    assert app.cameras[0].light_trigger.mode == "software"
    app = cfg.load_config_from_dict({"cameras": [dict(
        base, light_trigger={"window": "00:30-04:30", "mode": "firmware"})]})
    assert app.cameras[0].light_trigger.mode == "firmware"


def test_light_trigger_rejects_unknown_mode():
    data = {"cameras": [{"name": "a", "host": "203.0.113.10",
                         "light_trigger": {"window": "00:30-04:30", "mode": "loud"}}]}
    with pytest.raises(cfg.ConfigError, match="light_trigger.mode"):
        cfg.load_config_from_dict(data)


def test_light_trigger_rejects_bad_string_window():
    data = {"cameras": [{"name": "a", "host": "203.0.113.10", "light_trigger": "invalid"}]}
    with pytest.raises(cfg.ConfigError, match="light_trigger"):
        cfg.load_config_from_dict(data)


def test_light_trigger_rejects_bad_dict_window():
    data = {"cameras": [{"name": "a", "host": "203.0.113.10",
                         "light_trigger": {"window": "invalid"}}]}
    with pytest.raises(cfg.ConfigError, match="light_trigger.window"):
        cfg.load_config_from_dict(data)


def test_light_trigger_rejects_unknown_types():
    data = {"cameras": [{"name": "a", "host": "203.0.113.10",
                         "light_trigger": {"types": ["unknown_type"]}}]}
    with pytest.raises(cfg.ConfigError, match="light_trigger.types"):
        cfg.load_config_from_dict(data)


def test_load_camera_config():
    cam = cfg.load_camera_config({"name": "a", "host": "203.0.113.10", "light_trigger": "00:30-04:30"})
    assert cam.name == "a"
    assert cam.light_trigger.enabled is True
    assert cam.light_trigger.window == (30, 270)



def test_scorer_motion_send_threshold_defaults_none():
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    assert app.cameras[0].scorer.motion_send_threshold is None


def test_scorer_motion_send_threshold_parsed():
    data = {"cameras": [{"name": "a", "host": "203.0.113.10",
                         "scorer": {"url": "http://x/score", "threshold": 0.3,
                                    "motion_send_threshold": 0.6}}]}
    assert cfg.load_config_from_dict(data).cameras[0].scorer.motion_send_threshold == 0.6


def test_scorer_motion_send_threshold_must_exceed_threshold():
    data = {"cameras": [{"name": "a", "host": "203.0.113.10",
                         "scorer": {"threshold": 0.6, "motion_send_threshold": 0.5}}]}
    with pytest.raises(cfg.ConfigError):
        cfg.load_config_from_dict(data)


def _scorer_config(**scorer):
    return {"cameras": [{"name": "a", "host": "203.0.113.10", "scorer": scorer}]}


def test_scorer_on_error_defaults_to_hold_and_validates():
    app = cfg.load_config_from_dict(_scorer_config(url="http://x/score"))
    assert app.cameras[0].scorer.on_error == "hold"
    app = cfg.load_config_from_dict(_scorer_config(url="http://x/score", on_error="open"))
    assert app.cameras[0].scorer.on_error == "open"
    with pytest.raises(cfg.ConfigError, match="on_error"):
        cfg.load_config_from_dict(_scorer_config(on_error="ignore"))


def test_scorer_night_threshold_defaults_none():
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    assert app.cameras[0].scorer.night_threshold is None


def test_scorer_night_threshold_parsed_and_may_sit_either_side_of_threshold():
    for night in (0.25, 0.7):
        data = _scorer_config(url="http://x/score", threshold=0.5, night_threshold=night)
        assert cfg.load_config_from_dict(data).cameras[0].scorer.night_threshold == night


@pytest.mark.parametrize("value, message", [
    ("high", "scorer night_threshold must be a number"),
    (1.5, "scorer night_threshold must be between 0 and 1"),
    (-0.1, "scorer night_threshold must be between 0 and 1"),
])
def test_scorer_night_threshold_rejects_bad_values(value, message):
    with pytest.raises(cfg.ConfigError, match=message):
        cfg.load_config_from_dict(_scorer_config(threshold=0.4, night_threshold=value))


def test_scorer_motion_send_threshold_must_exceed_night_threshold():
    # At night the corroboration band is [night_threshold, motion_send_threshold).
    data = _scorer_config(threshold=0.3, night_threshold=0.6, motion_send_threshold=0.6)
    with pytest.raises(cfg.ConfigError, match="must be > night_threshold"):
        cfg.load_config_from_dict(data)
    data = _scorer_config(threshold=0.3, night_threshold=0.25, motion_send_threshold=0.6)
    assert cfg.load_config_from_dict(data).cameras[0].scorer.night_threshold == 0.25


def test_scorer_night_threshold_is_a_known_key_and_its_typo_is_not(caplog):
    assert _load_capturing(caplog, _scorer_config(night_threshold=0.3)).cameras[0] \
        .scorer.night_threshold == 0.3
    assert (_load_capturing(caplog, _scorer_config(night_treshold=0.3))
            == "cameras[0].scorer.night_treshold: unknown key "
               "(did you mean 'night_threshold'?)")


def _hold_expiry_config(scorer=None, **sampler):
    return {"cameras": [{"name": "a", "host": "203.0.113.10",
                         "scorer": {"threshold": 0.3, "motion_send_threshold": 0.6,
                                    **(scorer or {})},
                         "sampler": {"enabled": True, **sampler}}]}


def test_sampler_hold_expiry_defaults_off_with_the_threshold_as_floor():
    sampler = cfg.load_config_from_dict(_minimal()).cameras[0].sampler
    assert (sampler.hold_expiry, sampler.hold_expiry_min_score) == ("off", None)


@pytest.mark.parametrize("policy", ["off", "observe", "send"])
def test_sampler_hold_expiry_parses_each_policy(policy):
    data = _hold_expiry_config(hold_expiry=policy, hold_expiry_min_score=0.35)
    sampler = cfg.load_config_from_dict(data).cameras[0].sampler
    assert (sampler.hold_expiry, sampler.hold_expiry_min_score) == (policy, 0.35)


def test_sampler_hold_expiry_accepts_a_bare_yaml_off(tmp_path):
    # YAML 1.1 reads an unquoted `off` as false; it must still mean the policy "off".
    path = tmp_path / "cameras.yaml"
    path.write_text("cameras:\n  - name: a\n    host: 203.0.113.10\n"
                    "    sampler:\n      enabled: true\n      hold_expiry: off\n")
    assert cfg.load_config(path).cameras[0].sampler.hold_expiry == "off"


@pytest.mark.parametrize("sampler, message", [
    ({"hold_expiry": "always"}, "'sampler.hold_expiry' must be one of"),
    ({"hold_expiry": True}, "'sampler.hold_expiry' must be one of"),
    ({"hold_expiry_min_score": "high"}, "hold_expiry_min_score must be a number"),
    ({"hold_expiry_min_score": 1.5}, "hold_expiry_min_score must be between 0 and 1"),
    ({"hold_expiry_min_score": -0.1}, "hold_expiry_min_score must be between 0 and 1"),
    ({"hold_expiry": "send", "hold_expiry_min_score": 0.6},
     "hold_expiry_min_score must be < scorer motion_send_threshold"),
])
def test_sampler_hold_expiry_rejects_bad_values(sampler, message):
    with pytest.raises(cfg.ConfigError, match=message):
        cfg.load_config_from_dict(_hold_expiry_config(**sampler))


@pytest.mark.parametrize("policy", ["observe", "send"])
def test_sampler_hold_expiry_needs_motion_send_threshold(policy):
    data = {"cameras": [{"name": "a", "host": "203.0.113.10",
                         "scorer": {"threshold": 0.3},
                         "sampler": {"enabled": True, "hold_expiry": policy}}]}
    with pytest.raises(cfg.ConfigError, match="needs scorer motion_send_threshold"):
        cfg.load_config_from_dict(data)
    # Off needs nothing: it is today's behaviour.
    data["cameras"][0]["sampler"]["hold_expiry"] = "off"
    assert cfg.load_config_from_dict(data).cameras[0].sampler.hold_expiry == "off"


def test_sampler_hold_expiry_keys_are_known_and_their_typos_are_not(caplog):
    loaded = _load_capturing(caplog, _hold_expiry_config(hold_expiry="observe",
                                                         hold_expiry_min_score=0.4))
    assert loaded.cameras[0].sampler.hold_expiry == "observe"
    assert (_load_capturing(caplog, _hold_expiry_config(hold_expiry_min_scor=0.4))
            == "cameras[0].sampler.hold_expiry_min_scor: unknown key "
               "(did you mean 'hold_expiry_min_score'?)")


def test_camera_rotate_defaults_zero_and_parses():
    assert cfg.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10"}]}).cameras[0].rotate == 0
    data = {"cameras": [{"name": "a", "host": "203.0.113.10", "rotate": 180}]}
    assert cfg.load_config_from_dict(data).cameras[0].rotate == 180


def test_camera_rotate_rejects_non_quarter_turn():
    data = {"cameras": [{"name": "a", "host": "203.0.113.10", "rotate": 45}]}
    with pytest.raises(cfg.ConfigError):
        cfg.load_config_from_dict(data)


def test_crop_min_frac_defaults_and_overrides():
    # The floor is a per-camera knob: how far a distant subject may be zoomed depends on
    # how far the scene reaches, which differs per site.
    assert cfg.load_config_from_dict(_minimal()).cameras[0].crop_min_frac == 0.22
    data = {"cameras": [{"name": "front", "host": "192.0.2.50",
                         "crop_to_subject": True, "crop_min_frac": 0.12}]}
    assert cfg.load_config_from_dict(data).cameras[0].crop_min_frac == 0.12


def test_crop_min_frac_rejects_a_value_outside_the_frame():
    for bad in (0, -0.1, 1.5):
        data = {"cameras": [{"name": "front", "host": "192.0.2.50",
                             "crop_to_subject": True, "crop_min_frac": bad}]}
        with pytest.raises(cfg.ConfigError, match="crop_min_frac"):
            cfg.load_config_from_dict(data)


# ── hubpoll: battery cameras whose detections come from the hub ───────────────

def _hubpoll_camera(**overrides):
    cam = {"name": "gate", "host": "192.0.2.50",
           "detection": {"sources": ["hubpoll"]},
           "hub_host": "192.0.2.60", "go2rtc_src": "gate"}
    cam.update(overrides)
    return {"cameras": [cam]}


def test_hubpoll_is_a_valid_detection_source():
    cam = cfg.load_config_from_dict(_hubpoll_camera()).cameras[0]
    assert cam.detection.sources == ["hubpoll"]


def test_hubpoll_camera_parses_hub_fields():
    data = _hubpoll_camera(hub_device_id="ABCDEF0123", hub_device_mac="AABBCCDDEEFF",
                           hub_poll_interval=30)
    cam = cfg.load_config_from_dict(data).cameras[0]
    assert cam.hub_host == "192.0.2.60"
    assert cam.hub_device_id == "ABCDEF0123"
    assert cam.hub_device_mac == "AABBCCDDEEFF"
    assert cam.go2rtc_src == "gate"
    assert cam.hub_poll_interval == 30


def test_hub_fields_absent_by_default_on_a_normal_camera():
    cam = cfg.load_config_from_dict(_minimal()).cameras[0]
    assert cam.hub_host is None
    assert cam.go2rtc_src is None
    # Addressing is discovered from the hub at runtime, so both stay unset until then.
    assert cam.hub_device_id is None
    assert cam.hub_device_mac is None
    assert cam.hub_poll_interval == 20


def test_hubpoll_requires_hub_host():
    # A battery camera has no event source of its own: without the hub there is nothing.
    data = _hubpoll_camera()
    del data["cameras"][0]["hub_host"]
    with pytest.raises(cfg.ConfigError, match="hub_host"):
        cfg.load_config_from_dict(data)


def test_hubpoll_requires_go2rtc_src():
    # These cameras have no usable RTSP; go2rtc is where the alert frame comes from.
    data = _hubpoll_camera()
    del data["cameras"][0]["go2rtc_src"]
    with pytest.raises(cfg.ConfigError, match="go2rtc_src"):
        cfg.load_config_from_dict(data)


def test_hub_poll_interval_must_be_a_positive_integer():
    for bad in (0, -5, "soon"):
        with pytest.raises(cfg.ConfigError, match="hub_poll_interval"):
            cfg.load_config_from_dict(_hubpoll_camera(hub_poll_interval=bad))


def test_hubpoll_rejects_a_rotation_it_cannot_apply():
    # go2rtc hands over a finished JPEG and there is no capture-time filter behind it, so
    # a configured rotation would be silently dropped — the scorer would see it sideways.
    with pytest.raises(cfg.ConfigError, match="rotate"):
        cfg.load_config_from_dict(_hubpoll_camera(rotate=180))


def test_hub_credential_env_names_parse_and_default_to_none():
    assert cfg.load_config_from_dict(_minimal()).cameras[0].hub_user_env is None
    assert cfg.load_config_from_dict(_minimal()).cameras[0].hub_password_env is None
    cam = cfg.load_config_from_dict(
        _hubpoll_camera(hub_user_env="HUB_EMAIL", hub_password_env="HUB_PASS")).cameras[0]
    assert (cam.hub_user_env, cam.hub_password_env) == ("HUB_EMAIL", "HUB_PASS")


def test_resolve_hub_credentials_reads_the_named_env_vars(monkeypatch):
    monkeypatch.setenv("HUB_EMAIL", "account@example.invalid")
    monkeypatch.setenv("HUB_PASS", "s3cret")
    cam = cfg.load_config_from_dict(
        _hubpoll_camera(hub_user_env="HUB_EMAIL", hub_password_env="HUB_PASS")).cameras[0]
    assert cfg.resolve_hub_credentials(cam) == ("account@example.invalid", "s3cret")


def test_resolve_hub_credentials_missing_env_is_empty():
    cam = cfg.load_config_from_dict(_hubpoll_camera()).cameras[0]
    assert cfg.resolve_hub_credentials(cam) == ("", "")


def test_hubpoll_rejects_crop_from_native_it_cannot_honour():
    # Both frame paths hand over a finished JPEG with no native twin attached, so the flag
    # would silently buy nothing while costing the crop its detail.
    with pytest.raises(cfg.ConfigError, match="crop_from_native"):
        cfg.load_config_from_dict(_hubpoll_camera(crop_to_subject=True,
                                                 crop_from_native=True))


# ── unknown keys: fail early, full path + did-you-mean ────────────────────────

def _unknown_key_warnings(caplog):
    return [r.getMessage() for r in caplog.records
            if r.name == "tapo_monitor.config" and r.levelname == "WARNING"]


def _load_capturing(caplog, data):
    with caplog.at_level("WARNING", logger="tapo_monitor.config"):
        try:
            return cfg.load_config_from_dict(data)
        except cfg.ConfigError as exc:
            return str(exc)


def test_unknown_top_level_key_warns_with_did_you_mean(caplog):
    data = _minimal()
    data["observabilty"] = {"digital_twin": True}

    _load_capturing(caplog, data)
    assert _load_capturing(caplog, data) == "observabilty: unknown key (did you mean 'observability'?)"


def test_unknown_camera_key_warns_with_the_indexed_path(caplog):
    data = {"cameras": [
        {"name": "front", "host": "192.0.2.50"},
        {"name": "yard", "host": "192.0.2.51", "rotat": 90},
    ]}

    _load_capturing(caplog, data)
    assert _load_capturing(caplog, data) == "cameras[1].rotat: unknown key (did you mean 'rotate'?)"


def test_unknown_scorer_key_warns_with_the_full_nested_path(caplog):
    data = {"cameras": [{"name": "front", "host": "192.0.2.50",
                         "scorer": {"url": "http://scorer/score", "tresh": 0.7}}]}

    _load_capturing(caplog, data)
    assert _load_capturing(caplog, data) == "cameras[0].scorer.tresh: unknown key (did you mean 'threshold'?)"


@pytest.mark.parametrize("section, typo, real", [
    ("detection", "sourcess", "sources"),
    ("tracking", "day_presett", "day_preset"),
    ("weather", "stategy", "strategy"),
    ("enrich", "snapshotz", "snapshot"),
    ("sampler", "intervall", "interval"),
    ("scorer", "treshold", "threshold"),
    ("coordinator", "grup", "group"),
    ("pan_limit", "marginn", "margin"),
])
def test_every_nested_camera_section_reports_its_unknown_keys(caplog, section, typo, real):
    data = {"cameras": [{"name": "front", "host": "192.0.2.50", section: {typo: 1}}]}

    _load_capturing(caplog, data)

    assert _load_capturing(caplog, data) == f"cameras[0].{section}.{typo}: unknown key (did you mean '{real}'?)"


@pytest.mark.parametrize("section, typo, real", [
    ("location", "latt", "lat"),
    ("alerts", "cooldwn", "cooldown"),
    ("loop", "event_intervall", "event_interval"),
    ("observability", "ledgr", "ledger"),
    ("reliability", "auto_fixx", "auto_fix"),
])
def test_every_top_level_section_reports_its_unknown_keys(caplog, section, typo, real):
    data = _minimal()
    data[section] = {typo: 1}

    _load_capturing(caplog, data)

    assert _load_capturing(caplog, data) == f"{section}.{typo}: unknown key (did you mean '{real}'?)"


def test_unknown_key_with_no_close_match_warns_without_a_suggestion(caplog):
    data = _minimal()
    data["cameras"][0]["frobnicator"] = True

    assert _load_capturing(caplog, data) == "cameras[0].frobnicator: unknown key"
    assert _unknown_key_warnings(caplog) == ["cameras[0].frobnicator: unknown key"]


def test_free_form_sections_stay_opaque(caplog):
    # telegram/groq/faces are pass-through dicts by design: their consumers pick the
    # env-var-name entries they need and ignore the rest, so nothing warns inside them.
    data = _minimal()
    data["telegram"] = {"token_env": "TG_TOKEN", "operator_note": "rotate weekly"}
    data["groq"] = {"api_key_env": "GROQ_KEY", "model": "llava"}
    data["faces"] = {"names_env": "FACE_NAMES", "extra": {"nested": True}}

    app = _load_capturing(caplog, data)

    assert app.telegram["operator_note"] == "rotate weekly"
    assert _unknown_key_warnings(caplog) == []


def test_fully_specified_valid_config_warns_nothing(caplog):
    data = {
        "location": {"lat": 50.0, "lon": 14.0, "tz": "Europe/Prague"},
        "alerts": {"cooldown": 60, "outage_threshold": 600},
        "loop": {"event_interval": 5, "control_interval": 90},
        "observability": {"digital_twin": True, "ledger": True},
        "reliability": {"enabled": True, "recorder_max_age": 120},
        "cameras": [{
            "name": "front", "host": "192.0.2.50", "role": "static",
            "rotate": 90, "night_only": True,
            "detection": {"sources": ["onvif"], "strict_people": False},
            "tracking": {"smarttrack": ["people"], "day_preset": "1"},
            "weather": {"strategy": "lower_sensitivity"},
            "enrich": {"snapshot": "rtsp", "groq": False},
            "sampler": {"enabled": True, "interval": 20},
            "scorer": {"url": "http://scorer/score", "threshold": 0.5},
            "coordinator": {"group": "yard-group", "scene_window": 10},
            "pan_limit": {"enabled": True, "margin": 0.02},
        }],
    }

    _load_capturing(caplog, data)

    assert _unknown_key_warnings(caplog) == []


def test_each_unknown_key_warns_exactly_once_and_loading_succeeds(caplog):
    data = _minimal()
    data["cameras"][0]["rotat"] = 90
    data["cameras"][0]["scorer"] = {"tresh": 0.7}

    error = _load_capturing(caplog, data)
    assert "cameras[0].rotat: unknown key (did you mean 'rotate'?)" in error
    assert "cameras[0].scorer.tresh" not in error
    assert len(_unknown_key_warnings(caplog)) == 1


def test_tracking_dwell_defaults_to_off():
    app = cfg.load_config_from_dict({"cameras": [{"name": "c", "host": "203.0.113.10"}]})
    assert app.cameras[0].tracking.back_time is None
    assert app.cameras[0].tracking.track_hold == 0


def test_enrich_light_status_parsed():
    app = cfg.load_config_from_dict({"cameras": [
        {"name": "c", "host": "203.0.113.10", "enrich": {"light_status": True}},
    ]})
    assert app.cameras[0].enrich.light_status is True


def test_tracking_dwell_parsed():
    app = cfg.load_config_from_dict({"cameras": [
        {"name": "c", "host": "203.0.113.10",
         "tracking": {"back_time": 180, "track_hold": 180}},
    ]})
    assert app.cameras[0].tracking.back_time == 180
    assert app.cameras[0].tracking.track_hold == 180


def test_inactivity_alert_days_defaults_off_and_parses():
    assert cfg.load_config_from_dict(_hubpoll_camera()).cameras[0].inactivity_alert_days is None
    cam = cfg.load_config_from_dict(_hubpoll_camera(inactivity_alert_days=14)).cameras[0]
    assert cam.inactivity_alert_days == 14


@pytest.mark.parametrize("value", [0, -1, 91, "7", 1.5, True])
def test_inactivity_alert_days_rejects_bad_values(value):
    with pytest.raises(cfg.ConfigError, match="inactivity_alert_days"):
        cfg.load_config_from_dict(_hubpoll_camera(inactivity_alert_days=value))


def test_inactivity_alert_days_requires_hubpoll():
    with pytest.raises(cfg.ConfigError, match="hubpoll"):
        cfg.load_config_from_dict(
            {"cameras": [{"name": "front", "host": "192.0.2.50",
                          "inactivity_alert_days": 7}]})


def test_camera_ldc_tamper_and_whitelamp_options_parsed():
    app = cfg.load_config_from_dict({
        "cameras": [{
            "name": "front",
            "host": "192.0.2.50",
            "ldc": True,
            "tamper_detection": True,
            "tamper_sensitivity": "high",
            "whitelamp_force_time": 30,
            "whitelamp_intensity": 80,
        }]
    })
    cam = app.cameras[0]
    assert cam.ldc is True
    assert cam.tamper_detection is True
    assert cam.tamper_sensitivity == "high"
    assert cam.whitelamp_force_time == 30
    assert cam.whitelamp_intensity == 80


def test_camera_ldc_rejects_non_bool():
    with pytest.raises(cfg.ConfigError, match="'ldc' must be a boolean"):
        cfg.load_config_from_dict({
            "cameras": [{"name": "front", "host": "192.0.2.50", "ldc": "yes"}]
        })


def test_camera_tamper_sensitivity_rejects_invalid():
    with pytest.raises(cfg.ConfigError, match="'tamper_sensitivity' must be one of"):
        cfg.load_config_from_dict({
            "cameras": [{"name": "front", "host": "192.0.2.50", "tamper_sensitivity": "extreme"}]
        })


def test_camera_whitelamp_force_time_rejects_out_of_range():
    with pytest.raises(cfg.ConfigError, match="'whitelamp_force_time' must be between"):
        cfg.load_config_from_dict({
            "cameras": [{"name": "front", "host": "192.0.2.50", "whitelamp_force_time": 2}]
        })
    with pytest.raises(cfg.ConfigError, match="'whitelamp_force_time' must be between"):
        cfg.load_config_from_dict({
            "cameras": [{"name": "front", "host": "192.0.2.50", "whitelamp_force_time": 600}]
        })


def test_camera_whitelamp_intensity_rejects_out_of_range():
    with pytest.raises(cfg.ConfigError, match="'whitelamp_intensity' must be between"):
        cfg.load_config_from_dict({
            "cameras": [{"name": "front", "host": "192.0.2.50", "whitelamp_intensity": 150}]
        })


# ── renamed keys: soft deprecation instead of an instant hard fail ────────────

@pytest.fixture
def renamed(monkeypatch):
    # RENAMED_KEYS ships empty; a made-up rename exercises the mechanism without
    # inventing a real one.
    table = {
        "cameras[].scorer.tresh_legacy": "cameras[].scorer.threshold",
        "cameras[].night_mode_legacy": "cameras[].night_vision",
        "alerts.cooldown_legacy": "alerts.cooldown",
    }
    monkeypatch.setattr(cfg, "RENAMED_KEYS", table)
    return table


def test_renamed_nested_camera_key_maps_to_the_new_key_and_warns_once(caplog, renamed):
    data = {"cameras": [{"name": "front", "host": "192.0.2.50",
                         "scorer": {"url": "http://scorer/score", "tresh_legacy": 0.7}}]}

    app = _load_capturing(caplog, data)

    assert app.cameras[0].scorer.threshold == 0.7
    assert _unknown_key_warnings(caplog) == [
        "cameras[0].scorer.tresh_legacy: renamed to 'threshold'; "
        "accepted for now, update the config"]


def test_renamed_camera_and_top_level_keys_map_too(caplog, renamed):
    data = {"alerts": {"cooldown_legacy": 45},
            "cameras": [{"name": "front", "host": "192.0.2.50"},
                        {"name": "yard", "host": "192.0.2.51", "night_mode_legacy": "ir"}]}

    app = _load_capturing(caplog, data)

    assert app.alerts.cooldown == 45
    assert app.cameras[1].night_vision == "ir"
    assert app.cameras[0].night_vision is None
    assert len(_unknown_key_warnings(caplog)) == 2


def test_renamed_key_does_not_mutate_the_callers_mapping(renamed):
    data = {"cameras": [{"name": "front", "host": "192.0.2.50",
                         "scorer": {"tresh_legacy": 0.7}}]}

    cfg.load_config_from_dict(data)

    assert data["cameras"][0]["scorer"] == {"tresh_legacy": 0.7}


def test_old_and_new_key_together_is_an_error(renamed):
    data = {"cameras": [{"name": "front", "host": "192.0.2.50",
                         "scorer": {"tresh_legacy": 0.7, "threshold": 0.5}}]}

    with pytest.raises(cfg.ConfigError,
                       match=r"cameras\[0\]\.scorer\.tresh_legacy.*'threshold'"):
        cfg.load_config_from_dict(data)


def test_unrelated_typo_still_fails_with_a_rename_table(caplog, renamed):
    data = _minimal()
    data["cameras"][0]["rotat"] = 90

    assert _load_capturing(caplog, data) == "cameras[0].rotat: unknown key (did you mean 'rotate'?)"


def test_shipped_renames_stay_within_their_own_section():
    # The mechanism only moves a key inside the mapping it sits in; a rename across
    # sections would need the value carried between parsers, which nothing does yet.
    for old, new in cfg.RENAMED_KEYS.items():
        assert old.rpartition(".")[0] == new.rpartition(".")[0], (old, new)
        assert old != new


def test_sampler_keep_sampling_on_defer_defaults_off_and_parses(caplog):
    assert cfg.load_config_from_dict(_minimal()).cameras[0].sampler \
        .keep_sampling_on_defer is False
    with caplog.at_level("WARNING", logger="tapo_monitor.config"):
        app = cfg.load_config_from_dict(_hold_expiry_config(keep_sampling_on_defer=True))
    assert app.cameras[0].sampler.keep_sampling_on_defer is True
    assert "unknown key" not in caplog.text


def test_sampler_keep_sampling_on_defer_must_be_a_bool():
    with pytest.raises(cfg.ConfigError, match="keep_sampling_on_defer' must be true or false"):
        cfg.load_config_from_dict(_hold_expiry_config(keep_sampling_on_defer="yes"))


def test_scorer_ignore_zones_parse_as_fractions():
    app = cfg.load_config_from_dict({"cameras": [{
        "name": "a", "host": "203.0.113.10",
        "scorer": {"url": "http://x", "ignore_zones": [[0, 0.45, 0.12, 0.7]]}}]})
    assert app.cameras[0].scorer.ignore_zones == ((0.0, 0.45, 0.12, 0.7),)


@pytest.mark.parametrize("zones", [[[0, 0, 1]], [[0.5, 0, 0.4, 1]], [[0, 0, 1.5, 1]],
                                   "0,0,1,1", [["a", 0, 1, 1]]])
def test_scorer_ignore_zones_reject_bad_rects(zones):
    with pytest.raises(cfg.ConfigError, match="ignore_zones"):
        cfg.load_config_from_dict({"cameras": [{
            "name": "a", "host": "203.0.113.10",
            "scorer": {"url": "http://x", "ignore_zones": zones}}]})


def _max_box_cfg(**scorer_kw):
    return cfg.load_config_from_dict({"cameras": [{
        "name": "a", "host": "203.0.113.10", "scorer": {"url": "http://x", **scorer_kw}}]})


def test_scorer_max_person_box_defaults_off_and_parses():
    assert _max_box_cfg().cameras[0].scorer.max_person_box is None
    assert _max_box_cfg(max_person_box=0.9).cameras[0].scorer.max_person_box == 0.9
    assert _max_box_cfg(max_person_box=1).cameras[0].scorer.max_person_box == 1.0


@pytest.mark.parametrize("value", [0, -0.1, 1.5, "big", True, [0.9]])
def test_scorer_max_person_box_rejects_bad_values(value):
    with pytest.raises(cfg.ConfigError, match="max_person_box"):
        _max_box_cfg(max_person_box=value)


def _alert_cfg(zones, **camera):
    return {"cameras": [{"name": "a", "host": "203.0.113.10",
                         "scorer": {"url": "http://x", "alert_zones": zones}, **camera}]}


def test_scorer_alert_zones_parse_as_polygons():
    app = cfg.load_config_from_dict(_alert_cfg([[[0.5, 0], [1, 0], [1, 1], [0.5, 1]]]))
    assert app.cameras[0].scorer.alert_zones == (((0.5, 0.0), (1.0, 0.0), (1.0, 1.0), (0.5, 1.0)),)
    assert cfg.load_config_from_dict({"cameras": [{
        "name": "a", "host": "203.0.113.10"}]}).cameras[0].scorer.alert_zones == ()


@pytest.mark.parametrize("zones", [[[[0, 0], [1, 1]]], [[[0, 0], [1, 0], [1.5, 1]]],
                                   [[[0, 0], [1, 0], [1]]], [[[0, 0], [1, 0], ["a", 1]]],
                                   [[[0, 0], [0.5, 0], [1, 0]]], "0,0,1,1", [[0, 0, 1, 1]]])
def test_scorer_alert_zones_reject_bad_polygons(zones):
    with pytest.raises(cfg.ConfigError, match="alert_zones"):
        cfg.load_config_from_dict(_alert_cfg(zones))


def test_scorer_alert_zones_are_refused_on_a_rotating_lens_profile():
    zone = [[[0.5, 0], [1, 0], [1, 1]]]
    with pytest.raises(cfg.ConfigError, match="alert_zones need a fixed view"):
        cfg.load_config_from_dict(_alert_cfg(zone, event_profile="c545d"))

def test_scorer_vehicle_alerts_default_off_and_parse():
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10", "scorer": {"url": "http://x"}}]})
    assert app.cameras[0].scorer.alert_vehicles is False
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10", "scorer": {
        "url": "http://x", "alert_vehicles": True, "vehicle_threshold": 0.6}}]})
    assert app.cameras[0].scorer.alert_vehicles is True
    assert app.cameras[0].scorer.vehicle_threshold == 0.6


@pytest.mark.parametrize("scorer_cfg", [{"alert_vehicles": "yes"}, {"vehicle_threshold": 2},
                                        {"vehicle_threshold": "x"}])
def test_scorer_vehicle_options_reject_bad_values(scorer_cfg):
    with pytest.raises(cfg.ConfigError, match="vehicle"):
        cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10",
                                       "scorer": {"url": "http://x", **scorer_cfg}}]})


def test_scorer_alert_zones_warn_when_the_camera_can_move(caplog):
    zone = [[[0.5, 0], [1, 0], [1, 1]]]
    moving = _load_capturing(caplog, _alert_cfg(zone))
    assert moving.cameras[0].scorer.alert_zones
    assert any("alert_zones" in m and "role is not static" in m
               for m in _unknown_key_warnings(caplog))
    caplog.clear()
    _load_capturing(caplog, _alert_cfg(zone, role="static", pan_limit={"enabled": True}))
    assert any("pan_limit is enabled" in m for m in _unknown_key_warnings(caplog))
    caplog.clear()
    _load_capturing(caplog, _alert_cfg(zone, role="static"))
    assert not _unknown_key_warnings(caplog)


def test_crop_min_px_defaults_overrides_and_rejects_negatives():
    assert cfg.load_config_from_dict(_minimal()).cameras[0].crop_min_px == 400
    data = {"cameras": [{"name": "front", "host": "192.0.2.50", "crop_min_px": 250}]}
    assert cfg.load_config_from_dict(data).cameras[0].crop_min_px == 250
    data["cameras"][0]["crop_min_px"] = -1
    with pytest.raises(cfg.ConfigError, match="crop_min_px"):
        cfg.load_config_from_dict(data)


def test_crop_min_px_delivery_is_off_by_default_and_rejects_negatives():
    assert cfg.load_config_from_dict(_minimal()).cameras[0].crop_min_px_delivery == 0
    data = {"cameras": [{"name": "front", "host": "192.0.2.50",
                         "crop_min_px_delivery": 300}]}
    assert cfg.load_config_from_dict(data).cameras[0].crop_min_px_delivery == 300
    data["cameras"][0]["crop_min_px_delivery"] = -1
    with pytest.raises(cfg.ConfigError, match="crop_min_px_delivery"):
        cfg.load_config_from_dict(data)
    data["cameras"][0]["crop_min_px_delivery"] = True
    with pytest.raises(cfg.ConfigError, match="crop_min_px_delivery"):
        cfg.load_config_from_dict(data)


# ── tracking.day_preset has no implicit default ──────────────────────────────

def test_camera_without_tracking_section_has_no_day_preset_and_recalls_nothing():
    # A camera with no tracking block and no preset "2" on the device logged
    # "failed to recall preset 2" every minute (seen on a fixed camera since 2026-10-14).
    from tapo_monitor import daemon

    cam = cfg.load_config_from_dict(_minimal()).cameras[0]

    assert cam.tracking.day_preset is None
    assert cam.tracking.night_preset is None
    for night in (False, True):
        for rain in (False, True):
            assert daemon.plan_camera(cam, night=night, rain_active=rain).preset is None


def test_static_camera_without_day_preset_recalls_nothing():
    from tapo_monitor import daemon

    data = _minimal()
    data["cameras"][0]["role"] = "static"
    cam = cfg.load_config_from_dict(data).cameras[0]

    assert daemon.plan_camera(cam, night=False, rain_active=False).preset is None
    assert daemon.plan_camera(cam, night=True, rain_active=False).preset is None


def test_explicit_day_preset_is_still_recalled_when_parked():
    from tapo_monitor import daemon

    data = _minimal()
    data["cameras"][0]["tracking"] = {"day_preset": "2"}
    cam = cfg.load_config_from_dict(data).cameras[0]

    assert cam.tracking.day_preset == "2"
    assert daemon.plan_camera(cam, night=False, rain_active=False).preset == "2"


def test_storm_park_without_day_preset_warns(caplog):
    data = _minimal()
    data["cameras"][0]["weather"] = {"strategy": "lower_sensitivity", "storm_park": True}
    app = _load_capturing(caplog, data)

    assert app.cameras[0].tracking.day_preset is None
    assert "storm_park" in caplog.text and "day_preset" in caplog.text


def test_storm_park_with_day_preset_does_not_warn(caplog):
    data = _minimal()
    data["cameras"][0]["weather"] = {"strategy": "lower_sensitivity", "storm_park": True}
    data["cameras"][0]["tracking"] = {"day_preset": "1"}
    _load_capturing(caplog, data)

    assert "storm_park" not in caplog.text


def test_disable_tracking_without_day_preset_warns(caplog):
    data = _minimal()
    data["cameras"][0]["weather"] = {"strategy": "disable_tracking"}
    _load_capturing(caplog, data)

    assert "disable_tracking" in caplog.text and "day_preset" in caplog.text


# ── batterywake: a sleeping battery camera that is never woken ────────────────

def _batterywake_camera(**overrides):
    cam = {"name": "door", "host": "192.0.2.70",
           "detection": {"sources": ["batterywake"]}}
    cam.update(overrides)
    return {"cameras": [cam]}


def test_batterywake_source_accepted_with_defaults():
    cam = cfg.load_config_from_dict(_batterywake_camera()).cameras[0]
    assert cam.detection.sources == ["batterywake"]
    assert cam.battery_wake == cfg.BatteryWakeConfig()
    assert cam.battery_wake.ping_interval == 1.0
    assert cam.battery_wake.event_wait == 75
    assert cam.battery_wake.frames == 6
    assert cam.battery_wake.send_clip is True


def test_batterywake_must_be_the_only_source():
    data = _batterywake_camera(detection={"sources": ["batterywake", "getevents"]})
    with pytest.raises(cfg.ConfigError, match="batterywake"):
        cfg.load_config_from_dict(data)


def test_batterywake_requires_host():
    data = _batterywake_camera()
    del data["cameras"][0]["host"]
    with pytest.raises(cfg.ConfigError, match="host"):
        cfg.load_config_from_dict(data)


def test_battery_wake_block_parses():
    data = _batterywake_camera(battery_wake={"ping_interval": 0.5, "event_wait": 60,
                                             "frames": 3, "send_clip": False})
    bw = cfg.load_config_from_dict(data).cameras[0].battery_wake
    assert bw == cfg.BatteryWakeConfig(ping_interval=0.5, event_wait=60, frames=3,
                                       send_clip=False)


@pytest.mark.parametrize("block", [
    {"ping_interval": 0}, {"ping_interval": "x"}, {"ping_interval": True},
    {"frames": 0}, {"frames": True}, {"event_wait": 19}, {"send_clip": "yes"},
    {"bogus": 1},
])
def test_battery_wake_block_validates(block):
    with pytest.raises(cfg.ConfigError):
        cfg.load_config_from_dict(_batterywake_camera(battery_wake=block))


def test_battery_wake_block_needs_the_source():
    data = {"cameras": [{"name": "door", "host": "192.0.2.70",
                         "battery_wake": {"frames": 3}}]}
    with pytest.raises(cfg.ConfigError, match="battery_wake"):
        cfg.load_config_from_dict(data)


@pytest.mark.parametrize("extra", [
    {"sd_snapshot": True}, {"clip_video": True}, {"mac": "02:00:00:aa:bb:cc"},
])
def test_batterywake_rejects_sd_and_clip_options(extra):
    with pytest.raises(cfg.ConfigError, match="batterywake"):
        cfg.load_config_from_dict(_batterywake_camera(**extra))


def test_sleeps_helper():
    def cam(sources):
        data = {"cameras": [{"name": "c", "host": "192.0.2.71",
                             "detection": {"sources": sources},
                             "hub_host": "192.0.2.60", "go2rtc_src": "c"}]}
        return cfg.load_config_from_dict(data).cameras[0]
    assert cfg.sleeps(cam(["batterywake"])) is True
    assert cfg.sleeps(cam(["hubpoll"])) is True
    assert cfg.sleeps(cam(["getevents"])) is False


def test_light_trigger_weather_defaults_off_and_accepts_veto():
    base = {"name": "a", "host": "203.0.113.10"}
    off = cfg.load_config_from_dict({"cameras": [dict(base, light_trigger="00:30-04:30")]})
    assert off.cameras[0].light_trigger.weather == "off"
    on = cfg.load_config_from_dict({"location": {"lat": 50.0, "lon": 15.0}, "cameras": [dict(
        base, light_trigger={"window": "00:30-04:30", "weather": "veto"})]})
    assert on.cameras[0].light_trigger.weather == "veto"
    yaml_off = cfg.load_config_from_dict({"cameras": [dict(
        base, light_trigger={"window": "00:30-04:30", "weather": False})]})
    assert yaml_off.cameras[0].light_trigger.weather == "off"      # a bare `off` in YAML


def test_light_trigger_weather_veto_needs_a_location():
    cam = {"name": "a", "host": "203.0.113.10",
           "light_trigger": {"window": "00:30-04:30", "weather": "veto"}}
    with pytest.raises(cfg.ConfigError, match="location"):
        cfg.load_config_from_dict({"cameras": [cam]})


def test_light_trigger_weather_veto_needs_software_mode_and_a_known_value():
    base = {"name": "a", "host": "203.0.113.10"}
    for light in ({"window": "00:30-04:30", "mode": "firmware", "weather": "veto"},
                  {"window": "00:30-04:30", "weather": "sometimes"}):
        with pytest.raises(cfg.ConfigError):
            cfg.load_config_from_dict({"cameras": [dict(base, light_trigger=light)]})


def test_light_trigger_cancel_on_drop_defaults_off_and_parses():
    base = {"name": "a", "host": "203.0.113.10"}
    off = cfg.load_config_from_dict({"cameras": [dict(base, light_trigger="00:30-04:30")]})
    assert off.cameras[0].light_trigger.cancel_on_drop == "off"
    assert off.cameras[0].light_trigger.cancel_grace == 0
    on = cfg.load_config_from_dict({"cameras": [dict(
        base, light_trigger={"window": "00:30-04:30", "cancel_on_drop": "drop",
                             "cancel_grace": 3})]})
    assert on.cameras[0].light_trigger.cancel_on_drop == "drop"
    assert on.cameras[0].light_trigger.cancel_grace == 3
    yaml_off = cfg.load_config_from_dict({"cameras": [dict(
        base, light_trigger={"window": "00:30-04:30", "cancel_on_drop": False})]})
    assert yaml_off.cameras[0].light_trigger.cancel_on_drop == "off"


def test_light_trigger_cancel_on_drop_needs_software_mode_and_valid_values():
    base = {"name": "a", "host": "203.0.113.10"}
    for light in ({"window": "00:30-04:30", "mode": "firmware", "cancel_on_drop": "drop"},
                  {"window": "00:30-04:30", "cancel_on_drop": "sometimes"},
                  {"window": "00:30-04:30", "cancel_grace": -1},
                  {"window": "00:30-04:30", "cancel_grace": 9999}):
        with pytest.raises(cfg.ConfigError):
            cfg.load_config_from_dict({"cameras": [dict(base, light_trigger=light)]})


@pytest.mark.parametrize("value", [0, -3])
def test_scorer_timeout_below_one_second_is_refused(value):
    # urlopen(timeout=0) fails at once, so every frame would pass unscored.
    with pytest.raises(cfg.ConfigError, match="timeout"):
        _cred_cam(scorer={"url": "http://127.0.0.1:8765/score", "timeout": value})


@pytest.mark.parametrize("value", [0, -1])
def test_rtsp_timeout_below_one_second_is_refused(value):
    with pytest.raises(cfg.ConfigError, match="rtsp_timeout"):
        _cred_cam(rtsp_timeout=value)


@pytest.mark.parametrize("sources", [[], ["motion"], ["onvif"], ["onvif", "motion"]])
def test_detection_sources_must_include_one_that_produces_events(sources):
    # onvif and motion are research-only: a camera with nothing else never raises an event.
    with pytest.raises(cfg.ConfigError, match="detection.sources"):
        _cred_cam(detection={"sources": sources})


def test_detection_sources_keep_research_sources_beside_a_real_one():
    cam = _cred_cam(detection={"sources": ["getevents", "onvif", "motion"]})
    assert cam.detection.sources == ["getevents", "onvif", "motion"]


@pytest.mark.parametrize("location", [
    {"lat": "abc", "lon": 14.0, "tz": "Europe/Prague"},
    {"lat": 999, "lon": 14.0, "tz": "Europe/Prague"},
    {"lat": 50.0, "lon": -181, "tz": "Europe/Prague"},
    {"lat": 50.0, "lon": 14.0, "tz": "Nope/Zone"},
    {"lat": True, "lon": 14.0, "tz": "Europe/Prague"},
])
def test_a_bad_location_is_refused_not_silently_replaced_by_the_clock(location):
    with pytest.raises(cfg.ConfigError, match="location"):
        cfg.load_config_from_dict({"location": location,
                                   "cameras": [{"name": "a", "host": "203.0.113.10"}]})


def test_a_location_on_the_equator_or_the_prime_meridian_is_a_location():
    app = cfg.load_config_from_dict({"location": {"lat": 0, "lon": 0, "tz": "UTC"},
                                     "cameras": [{"name": "a", "host": "203.0.113.10"}]})
    assert (app.location.lat, app.location.lon) == (0, 0)


def test_a_duplicate_yaml_key_is_refused(tmp_path):
    # PyYAML keeps the last of two equal keys, so a pasted second "scorer:" block used to
    # wipe the scorer url of the first without a word.
    path = tmp_path / "cameras.yaml"
    path.write_text(
        "cameras:\n"
        "  - name: a\n    host: 203.0.113.10\n"
        "    scorer: {url: 'http://127.0.0.1:8765/score', threshold: 0.4}\n"
        "    scorer: {threshold: 0.9}\n", encoding="utf-8")
    with pytest.raises(cfg.ConfigError, match="duplicate key 'scorer'"):
        cfg.load_config(str(path))


def test_yaml_merge_keys_may_override_without_counting_as_duplicates(tmp_path):
    path = tmp_path / "cameras.yaml"
    path.write_text(
        "cameras:\n"
        "  - &first {name: a, host: 203.0.113.10, role: static}\n"
        "  - {<<: *first, name: b, role: tracking}\n", encoding="utf-8")
    assert [c.role for c in cfg.load_config(str(path)).cameras] == ["static", "tracking"]
