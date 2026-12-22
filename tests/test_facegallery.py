"""Face names read from the camera's own gallery (faces.from_camera)."""
import logging

import pytest

from tapo_monitor import daemon, facegallery
from tapo_monitor.config import ConfigError, load_config_from_dict


def _config(from_camera=True, camera=None):
    data = {"cameras": [camera or {"name": "cam", "host": "192.0.2.1",
                                   "user_env": "U", "password_env": "P"}]}
    if from_camera is not None:
        data["faces"] = {"from_camera": from_camera}
    return load_config_from_dict(data)


def _gallery(*faces):
    return {"face_detection": {"search_faces_info_result": {
        "faces_infos": [{"face_id": i, "name": n, "tag": t} for i, n, t in faces]}}}


class Cam:
    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []

    def executeFunction(self, method, params):  # noqa: N802 - pytapo's name
        self.calls.append((method, params))
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer


def test_only_named_faces_are_kept():
    result = _gallery((1, "Alex", "familiar"), (2, "stranger-1-2", "stranger"),
                      (3, "  ", "familiar"), ("x", "Sam", "familiar"))
    assert facegallery.parse_gallery(result) == {1: "Alex"}


def test_from_camera_must_be_a_boolean():
    with pytest.raises(ConfigError):
        _config("yes please")


def test_names_are_merged_and_the_env_mapping_wins():
    state, secrets = daemon.MonitorState(), {"face_names": {1: "Manual"}}
    cam = Cam(_gallery((1, "Alex", "familiar"), (2, "Sam", "familiar")))
    facegallery.refresh(_config(), {"cam": cam}, state, now=1000, secrets=secrets)
    assert secrets["face_names"] == {1: "Manual", 2: "Sam"}
    assert cam.calls == [("searchFacesInfo", {"face_detection": {
        "search_faces_info": facegallery.QUERY}})]


def test_gallery_is_read_once_an_hour_and_a_removed_name_goes():
    state, secrets = daemon.MonitorState(), {"face_names": {}}
    cam = Cam(_gallery((1, "Alex", "familiar")), _gallery())
    app, clients = _config(), {"cam": cam}
    for now in (1000, 1060, 1000 + facegallery.REFRESH_S - 1):
        facegallery.refresh(app, clients, state, now=now, secrets=secrets)
    assert len(cam.calls) == 1
    facegallery.refresh(app, clients, state, now=1000 + facegallery.REFRESH_S,
                        secrets=secrets)
    assert secrets["face_names"] == {}


def test_a_failed_read_keeps_the_names_and_logs_no_text(caplog):
    state, secrets = daemon.MonitorState(), {"face_names": {}}
    cam = Cam(_gallery((1, "Alex", "familiar")), Exception("boom http://192.0.2.1"))
    for now in (0, facegallery.REFRESH_S):
        facegallery.refresh(_config(), {"cam": cam}, state, now=now, secrets=secrets)
    assert secrets["face_names"] == {1: "Alex"}
    assert "192.0.2.1" not in caplog.text and "Alex" not in caplog.text


def test_an_authentication_error_stops_asking_that_camera(caplog):
    state, secrets = daemon.MonitorState(), {"face_names": {}}
    cam = Cam(Exception("Error: Invalid login credentials, error_code: -40209"))
    with caplog.at_level(logging.WARNING):
        for now in (0, facegallery.REFRESH_S, 5 * facegallery.REFRESH_S):
            facegallery.refresh(_config(), {"cam": cam}, state, now=now, secrets=secrets)
    assert len(cam.calls) == 1
    assert "until restart" in caplog.text


@pytest.mark.parametrize("extra", [
    {"detection": {"sources": ["batterywake"]}},
    {"detection": {"sources": ["reolink"]}},
])
def test_cameras_that_must_not_be_logged_in_to_are_skipped(extra):
    camera = {"name": "cam", "host": "192.0.2.1", "user_env": "U",
              "password_env": "P", **extra}
    cam = Cam(_gallery())
    facegallery.refresh(_config(camera=camera), {"cam": cam}, daemon.MonitorState(),
                        now=0, secrets={"face_names": {}})
    assert cam.calls == []


def test_off_by_default():
    cam = Cam(_gallery((1, "Alex", "familiar")))
    secrets = {"face_names": {}}
    facegallery.refresh(_config(None), {"cam": cam}, daemon.MonitorState(),
                        now=0, secrets=secrets)
    assert cam.calls == [] and secrets == {"face_names": {}}


def test_the_control_pass_reads_the_gallery_before_events():
    seen = []
    cam = Cam(_gallery((1, "Alex", "familiar")))
    secrets = {"face_names": {}}

    def nothing(*a, **k):
        return None

    clients = {}

    def reconnect(*a, **k):
        clients["cam"] = cam

    daemon.loop_step(
        _config(), clients, daemon.MonitorState(), now=100, secrets=secrets,
        last_control=None, control_interval=60,
        hooks=daemon.LoopHooks(
            run_control=reconnect, watchdog=nothing, inspect=nothing, hubpoll=nothing,
            sample=nothing, drain=nothing, guard=nothing, digest=nothing, late=nothing,
            privacy_notice=nothing, detection_notice=nothing,
            connect_factory=nothing, is_night=lambda: False,
            monitor=lambda *a, **k: seen.append(dict(k["secrets"]["face_names"]))))
    assert seen == [{1: "Alex"}]


def test_a_failed_read_is_retried_soon_once_and_warns_once(caplog):
    state, secrets = daemon.MonitorState(), {"face_names": {}}
    cam = Cam(TimeoutError(), TimeoutError(), _gallery((1, "Alex", "familiar")))
    app, clients = _config(), {"cam": cam}
    with caplog.at_level(logging.WARNING):
        for now in (0, facegallery.RETRY_S):
            facegallery.refresh(app, clients, state, now=now, secrets=secrets)
        assert len(cam.calls) == 2
        facegallery.refresh(app, clients, state, now=2 * facegallery.RETRY_S,
                            secrets=secrets)
        assert len(cam.calls) == 2      # a camera that keeps failing: hourly again
    assert caplog.text.count("face gallery not read") == 1
    facegallery.refresh(app, clients, state,
                        now=facegallery.RETRY_S + facegallery.REFRESH_S, secrets=secrets)
    assert secrets["face_names"] == {1: "Alex"}
