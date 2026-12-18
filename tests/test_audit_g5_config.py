import pytest

from tapo_monitor import config as cfg


def _minimal(**extra):
    return {"cameras": [{"name": "front", "host": "192.0.2.50"}], **extra}


# -- C7: quoted booleans must be refused, not coerced to True ---------------------------

@pytest.mark.parametrize("patch", [
    lambda d: d["cameras"][0].update(sd_snapshot="false"),
    lambda d: d["cameras"][0].update(sd_motion="false"),
    lambda d: d["cameras"][0].update(privacy_notice="no"),
    lambda d: d["cameras"][0].update(crop_to_subject="false"),
    lambda d: d["cameras"][0].update(crop_to_subject=True, crop_from_native="false"),
    lambda d: d["cameras"][0].update(sampler={"enabled": "false"}),
    lambda d: d["cameras"][0].update(enrich={"groq": "false"}),
    lambda d: d["cameras"][0].update(enrich={"light_status": "no"}),
    lambda d: d["cameras"][0].update(weather={"storm_park": "false"}),
])
def test_c7_quoted_bool_strings_are_rejected(patch):
    data = _minimal()
    patch(data)
    with pytest.raises(cfg.ConfigError, match="true or false"):
        cfg.load_config_from_dict(data)


def test_c7_real_bools_still_load():
    data = _minimal()
    data["cameras"][0].update(sd_snapshot=True, sd_motion=False, privacy_notice=True,
                              crop_to_subject=True, crop_from_native=True,
                              sampler={"enabled": True}, enrich={"groq": False},
                              weather={"storm_park": True})
    app = cfg.load_config_from_dict(data)
    assert app.cameras[0].privacy_notice is True


# -- C8: ordinary mistakes are ConfigErrors that name the place -------------------------

@pytest.mark.parametrize("patch", [
    lambda c: c.update(weather={"poll_interval": "abc"}),
    lambda c: c.update(weather={"clear_delay": None}),
    lambda c: c.update(weather={"motion_normal": "x"}),
    lambda c: c.update(sd_span_cap="abc"),
    lambda c: c.update(sd_motion_span_cap="abc"),
    lambda c: c.update(person_sensitivity="high"),
    lambda c: c.update(sampler=True),
    lambda c: c.update(scorer="http://x"),
    lambda c: c.update(weather=[]),
    lambda c: c.update(tracking=5),
    lambda c: c.update(enrich=1),
    lambda c: c.update(pan_limit=True),
    lambda c: c.update(detection="getevents"),
    lambda c: c.update(coordinator=[]),
    lambda c: c.update(battery_wake="x"),
])
def test_c8_bad_camera_values_raise_config_error(patch):
    data = _minimal()
    patch(data["cameras"][0])
    with pytest.raises(cfg.ConfigError, match="front"):
        cfg.load_config_from_dict(data)


def test_c8_location_that_is_not_a_mapping_raises_config_error():
    with pytest.raises(cfg.ConfigError, match="location"):
        cfg.load_config_from_dict(_minimal(location="x"))


def test_c8_check_reports_a_yaml_syntax_error_without_a_traceback(tmp_path, capsys):
    from tapo_monitor import cli
    path = tmp_path / "cameras.yaml"
    path.write_text("cameras: [\n  - name: a\n", encoding="utf-8")
    assert cli.main(["check", str(path)]) == 2
    assert "Error loading" in capsys.readouterr().err


def test_c8_selfcheck_names_the_config_problem(tmp_path, capsys):
    from tapo_monitor import cli
    path = tmp_path / "cameras.yaml"
    path.write_text("cameras:\n  - name: front\n    host: 192.0.2.50\n"
                    "    sampler: true\n", encoding="utf-8")
    cli.main(["selfcheck", str(path)])
    out = capsys.readouterr().out
    assert "config: FAILED" in out
    assert "sampler" in out
    path.write_text("cameras: [\n", encoding="utf-8")
    cli.main(["selfcheck", str(path)])
    assert "at line" in capsys.readouterr().out


# -- C9: ranges, bools and truncation ---------------------------------------------------

@pytest.mark.parametrize("patch", [
    lambda c: c.update(person_sensitivity=500),
    lambda c: c.update(person_sensitivity=-1),
    lambda c: c.update(person_sensitivity=True),
    lambda c: c.update(person_sensitivity=40.5),
    lambda c: c.update(rtsp_port=0),
    lambda c: c.update(rtsp_port=99999),
    lambda c: c.update(rtsp_port=True),
    lambda c: c.update(sd_span_cap=-5),
    lambda c: c.update(sd_span_cap=2.9),
    lambda c: c.update(sd_motion_span_cap=0),
    lambda c: c.update(weather={"poll_interval": 0}),
    lambda c: c.update(weather={"poll_interval": -5}),
    lambda c: c.update(weather={"poll_interval": True}),
    lambda c: c.update(scorer={"tiles": 100}),
    lambda c: c.update(scorer={"tiles": True}),
    lambda c: c.update(person_sensitivity=float("nan")),
])
def test_c9_out_of_range_values_are_refused(patch):
    data = _minimal()
    patch(data["cameras"][0])
    with pytest.raises(cfg.ConfigError, match="front"):
        cfg.load_config_from_dict(data)


def test_c9_ordinary_values_still_load():
    data = _minimal()
    data["cameras"][0].update(person_sensitivity=0, rtsp_port=8554, sd_span_cap=120,
                              sd_motion_span_cap=48, weather={"poll_interval": 900},
                              scorer={"tiles": 2})
    cam = cfg.load_config_from_dict(data).cameras[0]
    assert (cam.person_sensitivity, cam.rtsp_port, cam.sd_span_cap) == (0, 8554, 120)
    data["cameras"][0].update(person_sensitivity="55", rtsp_port="554")
    cam = cfg.load_config_from_dict(data).cameras[0]
    assert (cam.person_sensitivity, cam.rtsp_port) == (55, 554)


# -- C10: 'hosts' is not a config key ---------------------------------------------------

def test_c10_hosts_key_is_refused_as_unknown():
    data = _minimal()
    data["cameras"][0]["hosts"] = ["192.0.2.50", "192.0.2.51"]
    with pytest.raises(cfg.ConfigError, match="hosts"):
        cfg.load_config_from_dict(data)


def test_c10_host_list_still_gives_failover_addresses():
    data = _minimal()
    data["cameras"][0]["host"] = ["192.0.2.50", "192.0.2.51"]
    assert cfg.load_config_from_dict(data).cameras[0].hosts == ("192.0.2.50", "192.0.2.51")


# -- C12: night_only with a schedule that is never night --------------------------------

def test_c12_night_only_with_always_day_is_refused():
    data = _minimal()
    data["cameras"][0].update(night_only=True, schedule="always_day")
    with pytest.raises(cfg.ConfigError, match="always_day"):
        cfg.load_config_from_dict(data)


@pytest.mark.parametrize("schedule", ["astral", "always_night"])
def test_c12_night_only_with_other_schedules_loads(schedule):
    data = _minimal()
    data["cameras"][0].update(night_only=True, schedule=schedule)
    assert cfg.load_config_from_dict(data).cameras[0].night_only is True


# -- C11: the light_trigger example in configuration.md must load -----------------------

def test_c11_light_trigger_doc_example_loads():
    import re
    from pathlib import Path

    import yaml
    text = (Path(__file__).resolve().parent.parent / "docs" / "configuration.md").read_text()
    section = text.split("### White lamp vetoes (`light_trigger`)", 1)[1]
    block = re.search(r"```yaml\n(.*?)```", section, re.S).group(1)
    data = yaml.safe_load(block)
    data["cameras"][0].setdefault("host", "192.0.2.50")
    app = cfg.load_config_from_dict(data)
    assert app.cameras[0].light_trigger.weather == "veto"


# -- C13: telegram / groq / faces blocks ------------------------------------------------

@pytest.mark.parametrize("extra", [
    {"telegram": ["x"]},
    {"telegram": {"token_env": 5}},
    {"groq": {"max_tokens": "abc"}},
    {"groq": {"timeout": 0}},
    {"groq": {"json_mode": "false"}},
    {"groq": "x"},
    {"faces": {"ignore_known": "no"}},
    {"faces": "x"},
])
def test_c13_bad_pass_through_blocks_are_refused(extra):
    with pytest.raises(cfg.ConfigError):
        cfg.load_config_from_dict(_minimal(**extra))


def test_c13_documented_blocks_still_load():
    app = cfg.load_config_from_dict(_minimal(
        telegram={"token_env": "T", "chat_id_env": "C"},
        groq={"api_key_env": "G", "base_url": "http://192.0.2.9:11436/v1", "model": "m",
              "prompt": "p", "max_tokens": 200, "timeout": 30, "json_mode": False},
        faces={"names_env": "F", "ignore_known": True}))
    assert app.groq["json_mode"] is False
    assert app.telegram["token_env"] == "T"


def test_c13_unrecognised_keys_stay_tolerated():
    app = cfg.load_config_from_dict(_minimal(telegram={"token_env": "T", "note": "x"}))
    assert app.telegram["note"] == "x"
