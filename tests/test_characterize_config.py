"""Pin WHICH error a camera config reports first when several options are wrong.

Expected messages were recorded from the parser before it was split into per-concern
helpers (differential run over ~6600 mutated configs: no differences).
"""

import pytest

from tapo_monitor import config

CASES = [
    ('{"caption_camera": "ir", "host": "192.0.2.10", "name": "cam1", "sd_frame_pick": 100}',
     "camera 'cam1': 'sd_frame_pick' must be one of [largest, sharpest, tallest], got 100"),
    ('{"clip_url": 7, "host": "192.0.2.10", "name": 1, "recording_early_span": "recording", "sd_prefer_face": "reolink_sd"}',
     "camera 1: 'sd_prefer_face' must be true or false"),
    ('{"crop_from_native": 1, "crop_min_px_delivery": null, "host": "192.0.2.10", "inactivity_alert_days": null, "name": "cam1", "reachability": "http://x"}',
     "camera 'cam1': 'reachability' must be one of [ping, tcp], got 'http://x'"),
    ('{"crop_to_subject": ["a"], "host": "192.0.2.10", "name": "cam1", "reolink_triggers": "ir", "tamper_detection": "ir"}',
     "camera 'cam1': 'reolink_triggers' has invalid ['i', 'r']; allowed: [dog_cat, motion, people, vehicle]"),
    ('{"event_profile": "", "host": "192.0.2.10", "hub_device_id": {"a": 1}, "lens_album": "tcp", "name": "cam1", "pan_limit": 1000000}',
     "camera 'cam1': 'event_profile' must be one of [c545d, default], got ''"),
    ('{"follow_app_notifications": "reolink_sd", "host": "192.0.2.10", "name": "cam1", "rtsp_timeout": false}',
     "camera 'cam1': 'follow_app_notifications' must be true or false"),
    ('{"go2rtc_src": "sd", "host": "192.0.2.10", "name": "cam1", "role": "reolink_sd"}',
     "camera 'cam1': 'role' must be one of [static, tracking], got 'reolink_sd'"),
    ('{"host": "192.0.2.10", "hub_device_id": 100, "name": "cam1", "reolink_triggers": 5, "role": false}',
     "camera 'cam1': 'role' must be one of [static, tracking], got False"),
    ('{"host": "192.0.2.10", "hub_poll_interval": 0.5, "inactivity_alert_days": "ir", "name": "cam1"}',
     "camera 'cam1': 'hub_poll_interval' must be >= 1"),
    ('{"host": "192.0.2.10", "name": "cam1", "password_env": "recording", "quiet_hours": 100}',
     "camera 'cam1': 'quiet_hours' invalid clock window 100, expected 'HH:MM-HH:MM'"),
    ('{"host": "192.0.2.10", "name": "cam1", "password_env": "reolink_sd", "schedule": 1000000, "whitelamp_force_time": ""}',
     "camera 'cam1': 'schedule' must be one of [always_day, always_night, astral], got 1000000"),
    ('{"host": "192.0.2.10", "name": "cam1", "rtsp_keyframes_only": 0.5, "sd_early_look": false}',
     "camera 'cam1': 'rtsp_keyframes_only' must be true or false"),
    ('{"host": "192.0.2.10", "name": "cam1", "schedule": true, "sd_dense_start": 5}',
     "camera 'cam1': 'schedule' must be one of [always_day, always_night, astral], got True"),
    ('{"host": "192.0.2.10", "name": "cam1", "sd_fresh_guard": 0, "weather": "tcp"}',
     "camera 'cam1': 'sd_fresh_guard' must be between 10 and 120"),
]


@pytest.mark.parametrize("raw, message", CASES)
def test_first_error_wins(raw, message):
    import json
    data = {"cameras": [json.loads(raw)]}
    with pytest.raises(config.ConfigError) as err:
        config.load_config_from_dict(data)
    assert str(err.value) == message
