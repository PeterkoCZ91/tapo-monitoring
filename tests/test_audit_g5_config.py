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
