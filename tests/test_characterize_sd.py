"""Characterization tests for rarely-hit branches of ``_finish_sd_followup``.

They pin what the code does today; they are not a statement of what it should do.
"""
from tapo_monitor import config as cfg
from tapo_monitor import daemon, daemon_alert, daemon_sd
from tests._daemon_helpers import patch_daemon


class _Outbox:
    def __init__(self):
        self.resolved = []

    def resolve(self, incident_id, why=None):
        self.resolved.append(why)


def _setup(monkeypatch, *, reliability=None, faces=None, entry=None, scored=False):
    data = {"cameras": [{"name": "cam1", "host": "192.0.2.10", "sd_snapshot": True}]}
    if reliability is not None:
        data["reliability"] = reliability
    if faces is not None:
        data["faces"] = faces
    app = cfg.load_config_from_dict(data)
    camera = app.cameras[0]
    state = daemon.MonitorState()
    entry = {"camera": "cam1", "etype": "person", "event": {"start_time": 1000},
             "due_at": 0, "live_sent": False, **(entry or {})}
    job = daemon_sd._SdJob(entry=entry, cfg=camera, out_dir="/nonexistent", span=30,
                           offset=0, full_span=30, scored=scored)
    audits = []
    monkeypatch.setattr(daemon.monitor, "audit_event",
                        lambda c, ev, et, path, action, **kw: audits.append((path, action, kw)))
    box = _Outbox()
    monkeypatch.setattr(daemon_alert, "_outbox", box)
    patch_daemon(monkeypatch, "_safe_unlink", lambda p: None)
    return app, camera, state, job, audits, box


def _finish(app, state, job, pick, snapshot_for, secrets=None):
    return daemon_sd._finish_sd_followup(
        app, {"cam1": object()}, state, job, pick, None, now=1100,
        secrets=secrets or {"groq_key": "", "telegram_token": "t", "telegram_chat": "c"},
        snapshot_for=snapshot_for, time_str=lambda ev: "T", night=False)


def _no_snapshot_expected(cfg_):
    raise AssertionError("no live fallback grab expected")


def test_sd_fetch_latency_observed_when_reliability_metrics_on(monkeypatch):
    app, camera, state, job, _, _ = _setup(
        monkeypatch, reliability={"enabled": True}, entry={"live_sent": True})
    kept = _finish(app, state, job, daemon_sd._SdPick(fetch_seconds=1.5), _no_snapshot_expected)
    assert kept is False                  # live already sent + no frames: dropped
    bucket = state.latency["cam1"]["sd_fetch"]
    assert bucket["count"] == 1 and bucket["max_s"] == 1.5


def test_sd_fetch_latency_not_observed_when_reliability_disabled(monkeypatch):
    app, camera, state, job, _, _ = _setup(monkeypatch, entry={"live_sent": True})
    _finish(app, state, job, daemon_sd._SdPick(fetch_seconds=1.5), _no_snapshot_expected)
    assert state.latency == {}


def test_failed_download_within_cooldown_skips_before_the_live_fallback(monkeypatch):
    app, camera, state, job, audits, box = _setup(monkeypatch)
    # A delivered photo already showed a person a moment ago.
    state.last_alert[("cam1", daemon_alert.PERSON_PHOTO)] = 1090
    kept = _finish(app, state, job, daemon_sd._SdPick(), _no_snapshot_expected)
    assert kept is False
    assert audits == [("sd", "cooldown", {"score": None, "threshold": None,
                                          "reason": "sd_within_cooldown"})]
    assert box.resolved == ["skipped within the cooldown [sd]"]


def test_ignore_known_face_skips_the_card_photo(monkeypatch):
    sent = []
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda *a, **k: sent.append(a) or True)
    event = {"start_time": 1000, "event_info": [{"face_id": 7}]}
    app, camera, state, job, audits, box = _setup(
        monkeypatch, faces={"ignore_known": True}, entry={"event": event})
    pick = daemon_sd._SdPick(frames=["/f.jpg"], image="/f.jpg", description="a man")
    kept = _finish(app, state, job, pick, _no_snapshot_expected,
                   secrets={"groq_key": "", "telegram_token": "t", "telegram_chat": "c",
                            "face_names": {7: "Alice"}})
    assert kept is False and sent == []
    assert ("sd", "ignore_known", {"reason": "known_face"}) in audits
    assert box.resolved == ["skipped, known face [sd]"]
