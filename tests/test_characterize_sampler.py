"""Characterization tests for rarely-hit branches of ``process_sampler``.

They pin what the code does today; they are not a statement of what it should do.
"""
import logging

from tapo_monitor import config as cfg
from tapo_monitor import daemon
from tests._daemon_helpers import patch_daemon

SECRETS = {"telegram_token": "t", "telegram_chat": "c", "groq_key": "k", "face_names": {}}


def _group(**extra):
    return {"camera": "cam1", "etype": "person", "event": {"start_time": 1000},
            "started": 1000, "last_event_at": 1000, "frames": 0, "next_due": 1030,
            "sent": True, "delivered": True, "pir_backed": True, **extra}


def test_disabled_sampler_drops_the_group_it_still_has():
    app = cfg.load_config_from_dict({"cameras": [
        {"name": "cam1", "host": "192.0.2.10", "sampler": {"enabled": False}}]})
    state = daemon.MonitorState()
    state.groups["cam1"] = _group()
    snaps = []
    daemon.process_sampler(app, {"cam1": object()}, state, now=1030, secrets=SECRETS,
                           snapshot_for=lambda c: snaps.append(c) or (lambda cam, ev: None),
                           time_str=lambda ev: "T")
    assert state.groups == {}
    assert snaps == []                    # dropped before any grab was attempted


def test_undelivered_loiter_notice_is_logged_and_the_group_keeps_going(monkeypatch, caplog):
    app = cfg.load_config_from_dict({"cameras": [
        {"name": "cam1", "host": "192.0.2.10",
         "sampler": {"enabled": True, "interval": 30, "max_frames": 6, "group_gap": 90,
                     "loiter_frames": 1},
         "scorer": {"url": "http://127.0.0.1:1/score", "threshold": 0.3}}]})
    sent = []
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(cap) or False)
    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "")
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, img, timeout=10, tiles=1, **kw:
                        {"person": 0.9, "animal": 0.0})
    patch_daemon(monkeypatch, "_safe_unlink", lambda p: None)
    state = daemon.MonitorState()
    state.groups["cam1"] = _group()
    with caplog.at_level(logging.WARNING):
        daemon.process_sampler(app, {"cam1": object()}, state, now=1030, secrets=SECRETS,
                               snapshot_for=lambda c: (lambda cam, ev: "/tmp/x.jpg"),
                               time_str=lambda ev: "T")
    assert len(sent) == 1                 # the notice was attempted
    assert "loiter notice for cam1 not delivered" in caplog.text
    assert "cam1" in state.groups         # a failed notice does not close the group
