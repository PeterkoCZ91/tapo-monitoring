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
