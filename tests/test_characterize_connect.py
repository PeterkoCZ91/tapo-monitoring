"""Characterization tests for rarely taken branches of ``daemon._connect_camera``.

These pin what the code does today, not what it ought to do.
"""
import logging

from tapo_monitor import camera, daemon, stopcontrol
from tapo_monitor import config as cfg
from tests._daemon_helpers import patch_daemon
from tests.test_fix_failover_return import A, B, _pass, _ready


def _single(**extra):
    base = {"name": "cam1", "host": "192.0.2.10"}
    base.update(extra)
    return cfg.load_config_from_dict({"cameras": [base]}).cameras[0]


class _RequestClient:
    def performRequest(self, request, *args, **kwargs):
        return {"ok": True}


def _patch_login(monkeypatch, client):
    monkeypatch.setattr(camera, "ping_reachable", lambda host: True)
    monkeypatch.setattr(camera, "tapo_factory", lambda *a: (lambda: client))
    monkeypatch.setattr(camera, "connect", lambda factory: (client, None))
    monkeypatch.setattr(camera, "close_client", lambda c: None)
    patch_daemon(monkeypatch, "resolve_camera_credentials", lambda c: ("u", "p", None))


def test_without_state_the_request_observer_is_not_installed(monkeypatch):
    client = _RequestClient()
    _patch_login(monkeypatch, client)
    clients = {}
    got, err = daemon._connect_camera(clients, None)(_single())
    assert got is client and err is None
    assert clients == {"cam1": client}
    # observe_client returned early: no wrapper, no per-camera bookkeeping
    assert not hasattr(client, "_tapo_monitor_request_observer")


def test_backoff_while_returning_reverts_the_return(monkeypatch):
    # _maybe_return_to_primary itself declines during a backoff, so this combination
    # is defensive and is forced here by faking the return decision.
    cam, st, built = _ready(monkeypatch)
    st.connect_backoff_until["c"] = 20_000

    def fake_return(cfg_, state, clients, now):
        camera.set_active_host(cfg_, A)
        return B
    patch_daemon(monkeypatch, "_maybe_return_to_primary", fake_return)
    client, err = daemon._connect_camera({}, st, now=10_000)(cam)
    assert (client, err) == (None, "backoff")
    assert camera.active_host(cam) == B
    assert st.failover_rejected["c"][A] == 10_000 + daemon.FAILOVER_REJECT_SECONDS
    assert st.host_switched_at["c"] == 10_000
    assert built == []                      # no login was attempted


def test_return_to_a_different_device_is_refused_and_camera_stays(monkeypatch, caplog):
    cam, st, built = _ready(monkeypatch, mac={A: "CC-DD", B: "AA-BB"})
    clients = {}
    connect = daemon._connect_camera(clients, st, now=10_000)
    with caplog.at_level(logging.WARNING):
        client, err = _pass(connect, cam, 3)
    assert client is not None and err is None
    assert camera.active_host(cam) == B and st.active_hosts == {"c": B}
    assert A in st.failover_rejected["c"]
    assert "return to primary c refused" in caplog.text
    assert built[-2:] == [A, B]             # tried the primary, then relogged on B
    assert clients["c"] is client


class _Controller:
    def __init__(self, start_error=None, tracking_off=True):
        self.start_error = start_error
        self.tracking_off = tracking_off
        self.disabled = 0

    def attach(self, client):
        pass

    def start(self):
        if self.start_error:
            raise self.start_error

    def disable_tracking(self):
        self.disabled += 1
        return self.tracking_off


def _stop_cam():
    return _single(pan_limit={"enabled": True, "mode": "stop", "right_preset": "right",
                              "stop_margin": 0.1},
                   tracking={"day_preset": "home", "night_preset": None})


def _run_stop(monkeypatch, controller):
    client = _RequestClient()
    _patch_login(monkeypatch, client)
    monkeypatch.setattr(stopcontrol, "StopControl", lambda *a, **k: controller)
    st = daemon.MonitorState()
    return daemon._connect_camera({}, st, now=1000), st, client


def test_stop_start_backoff_is_debug_only_but_tracking_is_still_disabled(
        monkeypatch, caplog):
    controller = _Controller(stopcontrol.StartBackoff("retry later"))
    connect, st, client = _run_stop(monkeypatch, controller)
    with caplog.at_level(logging.DEBUG):
        got, err = connect(_stop_cam())
    assert got is client and err is None
    assert controller.disabled == 1
    msgs = [(r.levelno, r.getMessage()) for r in caplog.records]
    assert (logging.DEBUG, "rotation stop cam1: initialization deferred (retry later)") in msgs
    assert not [m for lvl, m in msgs if lvl >= logging.WARNING and "rotation stop" in m]


def test_stop_start_failure_warns_with_the_exception_type_only(monkeypatch, caplog):
    controller = _Controller(RuntimeError("secret detail"))
    connect, st, client = _run_stop(monkeypatch, controller)
    with caplog.at_level(logging.WARNING):
        got, err = connect(_stop_cam())
    assert got is client
    assert controller.disabled == 1
    assert "rotation stop cam1: initialization failed (RuntimeError)" in caplog.text
    assert "secret detail" not in caplog.text
    assert "tracking OFF unconfirmed" not in caplog.text


def test_stop_start_failure_with_unconfirmed_tracking_off_warns(monkeypatch, caplog):
    controller = _Controller(RuntimeError("x"), tracking_off=False)
    connect, st, client = _run_stop(monkeypatch, controller)
    with caplog.at_level(logging.WARNING):
        got, err = connect(_stop_cam())
    assert got is client and err is None     # the client is still handed out
    assert "rotation stop cam1: tracking OFF unconfirmed" in caplog.text
