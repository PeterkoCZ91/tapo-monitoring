import json
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tapo_monitor import config, detection, monitor, snapshot


def test_collect_detections_basic():
    events = [
        {"start_time": 50, "event_type": "personDetection"},   # old, skipped
        {"start_time": 200, "event_type": "personDetection"},  # new person
        {"start_time": 150, "event_type": "vehicleDetection"}, # new vehicle -> skip
    ]
    alertable, watermark = monitor.collect_detections(events, last_seen=100)
    assert [t for _e, t in alertable] == ["person"]
    assert watermark == 200


def test_collect_detections_face_is_person():
    events = [{"start_time": 10, "event_type": "motion",
               "event_info": [{"face_id": 7}]}]
    alertable, _ = monitor.collect_detections(events, last_seen=0)
    assert alertable[0][1] == "person"


def test_collect_detections_person_bit_without_type():
    # The live failure: firmware sends event_type=None, person signal in events_1.
    events = [{"start_time": 10, "events_1": detection.PERSON_BIT}]
    alertable, _ = monitor.collect_detections(events, last_seen=0, strict_people=True)
    assert [t for _e, t in alertable] == ["person"]


def test_collect_detections_strict_funnels_motion():
    # Under strict, bare motion is now a candidate (funnelled through Groq at alert
    # time), not blind-dropped — recovers people the on-device AI misses as motion.
    events = [{"start_time": 10, "event_type": "motion"}]
    alertable, _ = monitor.collect_detections(events, last_seen=0, strict_people=True)
    assert [t for _e, t in alertable] == ["motion"]


def test_collect_detections_keeps_motion_when_not_strict():
    events = [{"start_time": 10, "event_type": "motion"}]
    alertable, _ = monitor.collect_detections(events, last_seen=0, strict_people=False)
    assert [t for _e, t in alertable] == ["motion"]


def test_collect_detections_empty_advances_nothing():
    alertable, watermark = monitor.collect_detections([], last_seen=500)
    assert alertable == []
    assert watermark == 500


def test_collect_detections_watermark_only_from_fresh():
    events = [{"start_time": 50, "event_type": "personDetection"}]  # older than watermark
    alertable, watermark = monitor.collect_detections(events, last_seen=100)
    assert alertable == []
    assert watermark == 100


def test_run_monitor_reports_getevents_error():
    errors = []
    class Cam:
        def getEvents(self):
            raise RuntimeError("-40214")
    cfg = config.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]}).cameras[0]
    assert monitor.run_monitor(
        Cam(), cfg, 0, now=100, groq_key="", telegram_token="", telegram_chat="",
        snapshot=lambda *a: None, time_str=lambda e: "t",
        poll_observe=lambda ok, error=None: errors.append((ok, str(error))),
    ) == 0
    assert errors == [(False, "-40214")]


def test_run_monitor_skips_scene_duplicate_before_snapshot():
    sent = []
    snapshots = []

    class Cam:
        def getEvents(self):
            return [_person_event(100)]

    camera_cfg = config.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10"}]}
    ).cameras[0]

    watermark = monitor.run_monitor(
        Cam(), camera_cfg, 0, now=100, groq_key="", telegram_token="", telegram_chat="",
        snapshot=lambda *a: snapshots.append(a) or "/tmp/frame.jpg",
        time_str=lambda e: "t",
        scene_alert=lambda etype, event: False,
        send_alert=lambda *a, **_: sent.append(a) or True,
    )

    assert watermark == 100
    assert snapshots == []
    assert sent == []

def _person_event(start=100):
    # events_1 bit19 (524288) + bit1 (2) = camera-confirmed person
    return {"start_time": start, "events_1": 524290, "alarm_type": 2}


def test_run_monitor_defers_without_live_send_when_empty(monkeypatch):
    # Confirmed person but the live frame is empty (mistimed grab or a phantom AI-person
    # fire): don't ping an empty photo now. Defer to the SD follow-up with live_sent=False
    # so it delivers the real event-time frame and, if it finds no subject, an event-time
    # fallback instead of a duplicate empty live ping.
    sent = []
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "empty scene")
    deferred = []
    alerted = []

    class Cam:
        def getEvents(self):
            return [_person_event(100)]

    cfg = config.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10"}]}).cameras[0]
    wm = monitor.run_monitor(
        Cam(), cfg, 0, now=1000, groq_key="k", telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        on_alert=lambda et: alerted.append(et),
        defer=lambda ev, et, live_sent: deferred.append((ev["start_time"], et, live_sent)))
    assert sent == []                               # no empty live ping
    assert deferred == [(100, "person", False)]     # SD must deliver, live_sent=False
    assert alerted == ["person"]                    # still counts for per-type cooldown
    assert wm == 100


def test_run_monitor_drops_empty_person_when_burst_already_sent(monkeypatch):
    # A frame of this same passage already alerted (e.g. bare motion scored above
    # motion_send_threshold seconds earlier): an SD follow-up would just repeat it.
    sent = []
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "empty scene")
    deferred = []
    alerted = []

    class Cam:
        def getEvents(self):
            return [_person_event(100)]

    cfg = config.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10"}]}).cameras[0]
    monitor.run_monitor(
        Cam(), cfg, 0, now=1000, groq_key="k", telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        on_alert=lambda et: alerted.append(et),
        defer=lambda ev, et, live_sent: deferred.append((ev["start_time"], et, live_sent)),
        burst_sent=lambda: True)
    assert sent == []                 # no empty live ping
    assert deferred == []             # no duplicate SD follow-up queued
    assert alerted == []              # nothing delivered -> nothing recorded for cooldown


def test_run_monitor_defers_empty_person_when_burst_unsent(monkeypatch):
    # Existing defer behavior preserved when nothing from this burst has gone out yet.
    sent = []
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "empty scene")
    deferred = []

    class Cam:
        def getEvents(self):
            return [_person_event(100)]

    cfg = config.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10"}]}).cameras[0]
    monitor.run_monitor(
        Cam(), cfg, 0, now=1000, groq_key="k", telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        defer=lambda ev, et, live_sent: deferred.append((ev["start_time"], et, live_sent)),
        burst_sent=lambda: False)
    assert deferred == [(100, "person", False)]


def test_run_monitor_sends_empty_live_when_no_sd(monkeypatch):
    # With SD disabled (defer=None, e.g. the Pi Zero), keep the always-send safety net:
    # a confirmed person with an empty live frame still goes out so we never miss it.
    sent = []
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "empty scene")

    class Cam:
        def getEvents(self):
            return [_person_event(100)]

    cfg = config.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10"}]}).cameras[0]
    monitor.run_monitor(
        Cam(), cfg, 0, now=1000, groq_key="k", telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        defer=None)
    assert len(sent) == 1     # safety net: empty live still sent when there's no SD path


def test_run_monitor_no_defer_when_live_has_person(monkeypatch):
    sent = []
    monkeypatch.setattr(
        monitor.notify, "send_photo", lambda *a, **k: sent.append(a) or True)
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "Person at the gate")
    deferred = []

    class Cam:
        def getEvents(self):
            return [_person_event(100)]

    cfg = config.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10"}]}).cameras[0]
    monitor.run_monitor(
        Cam(), cfg, 0, now=1000, groq_key="k", telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        defer=lambda ev, et, live_sent: deferred.append(et))
    assert len(sent) == 1     # live sent
    assert deferred == []     # live already has the person -> no SD follow-up


def test_run_monitor_removes_live_snapshot_after_send(monkeypatch, tmp_path):
    image = tmp_path / "live.jpg"
    image.write_bytes(b"jpg")
    sent = []
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "Person at the gate")

    class Cam:
        def getEvents(self):
            return [_person_event(100)]

    cfg = config.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10"}]}).cameras[0]
    monitor.run_monitor(
        Cam(), cfg, 0, now=1000, groq_key="k", telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: str(image), time_str=lambda ev: "T")
    assert len(sent) == 1
    assert not image.exists()


def test_run_monitor_removes_live_snapshot_after_motion_drop(monkeypatch, tmp_path):
    image = tmp_path / "motion.jpg"
    image.write_bytes(b"jpg")
    sent = []
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "empty scene")

    class Cam:
        def getEvents(self):
            return [{"start_time": 100, "events_1": 2, "alarm_type": 2}]

    cfg = config.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10"}]}).cameras[0]
    monitor.run_monitor(
        Cam(), cfg, 0, now=1000, groq_key="k", telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: str(image), time_str=lambda ev: "T")
    assert sent == []
    assert not image.exists()


def test_run_monitor_defers_on_live_snapshot_failure(monkeypatch):
    sent = []
    monkeypatch.setattr(monitor.notify, "send_photo",
                        lambda *a, **k: sent.append(a))
    deferred = []

    class Cam:
        def getEvents(self):
            return [_person_event(100)]

    cfg = config.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10"}]}).cameras[0]
    monitor.run_monitor(
        Cam(), cfg, 0, now=1000, groq_key="k", telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: None,   # live grab fails (both attempts)
        time_str=lambda ev: "T",
        defer=lambda ev, et, live_sent: deferred.append((et, live_sent)))
    assert sent == []                       # nothing sent live
    assert deferred == [("person", False)]  # SD follow-up must rescue, live_sent=False


def test_run_monitor_defer_leaves_motion_inline(monkeypatch):
    sent = []
    monkeypatch.setattr(
        monitor.notify, "send_photo", lambda *a, **k: sent.append(a) or True)
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "Person walking")
    deferred = []

    class Cam:
        def getEvents(self):
            return [{"start_time": 100, "events_1": 2, "alarm_type": 2}]  # bare motion

    cfg = config.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10"}]}).cameras[0]
    monitor.run_monitor(
        Cam(), cfg, 0, now=1000, groq_key="k", telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/x.jpg", time_str=lambda ev: "T",
        defer=lambda ev, et, live_sent: deferred.append(et))
    assert deferred == []        # motion is NOT deferred
    assert len(sent) == 1        # motion sent inline as today


def test_run_monitor_drops_motion_when_groq_blank(monkeypatch):
    # Groq timeout/failure returns '' (not "empty scene"); a bare-motion event must still
    # drop, not send a content-free alert (the night-time false-motion blanks).
    sent = []
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "")

    class Cam:
        def getEvents(self):
            return [{"start_time": 100, "events_1": 2, "alarm_type": 2}]  # bare motion

    cfg = config.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10"}]}).cameras[0]
    monitor.run_monitor(
        Cam(), cfg, 0, now=1000, groq_key="k", telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/x.jpg", time_str=lambda ev: "T")
    assert sent == []            # blank Groq -> motion dropped, no blank alert


def test_run_monitor_continues_after_cooldown_event():
    sent = []
    grabbed = []

    class Cam:
        def getEvents(self):
            return [_person_event(1050), _person_event(1300)]

    cfg = config.load_config_from_dict({
        "cameras": [{"name": "a", "host": "203.0.113.10",
                     "enrich": {"groq": False}}]
    }).cameras[0]
    watermark = monitor.run_monitor(
        Cam(), cfg, 0, now=1300, groq_key="", telegram_token="", telegram_chat="",
        snapshot=lambda _cam, event: grabbed.append(event["start_time"]) or "/tmp/x.jpg",
        time_str=lambda _event: "T",
        can_alert=lambda _etype, event: event["start_time"] == 1300,
        send_alert=lambda image, caption, score, **_: sent.append((image, caption, score)) or True,
    )

    assert grabbed == [1300]
    assert len(sent) == 1
    assert watermark == 1300


def test_run_monitor_notes_the_light_in_the_caption_when_enabled():
    sent = []

    class Cam:
        def getEvents(self):
            return [_person_event(100)]
        def getWhitelampStatus(self):
            return {"status": 1, "rest_time": 240}

    cfg = config.load_config_from_dict({
        "cameras": [{"name": "a", "host": "203.0.113.10",
                     "enrich": {"groq": False, "light_status": True}}]
    }).cameras[0]
    monitor.run_monitor(
        Cam(), cfg, 0, now=100, groq_key="", telegram_token="", telegram_chat="",
        snapshot=lambda cam, event: "/tmp/x.jpg", time_str=lambda event: "T",
        send_alert=lambda image, caption, score, **_: sent.append(caption) or True,
    )
    assert len(sent) == 1
    assert "🔦" in sent[0]


def test_run_monitor_skips_the_light_check_when_disabled():
    calls = []

    class Cam:
        def getEvents(self):
            return [_person_event(100)]
        def getWhitelampStatus(self):
            calls.append(1)
            return {"status": 1}

    cfg = config.load_config_from_dict({
        "cameras": [{"name": "a", "host": "203.0.113.10", "enrich": {"groq": False}}]
    }).cameras[0]
    sent = []
    monitor.run_monitor(
        Cam(), cfg, 0, now=100, groq_key="", telegram_token="", telegram_chat="",
        snapshot=lambda cam, event: "/tmp/x.jpg", time_str=lambda event: "T",
        send_alert=lambda image, caption, score, **_: sent.append(caption) or True,
    )
    assert calls == []                   # light_status off: never even asked
    assert "🔦" not in sent[0]


def test_cooldown_overridden_by_recognized_face(monkeypatch):
    # 2026-07-06 18:37:22 live: the camera recognized 3 known faces 40 s after a person
    # alert, and the per-type cooldown silently ate the richest event of the day. A face
    # is new information, not a duplicate ping — it must break through the cooldown.
    sent = []
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "Two people")

    event = dict(_person_event(100), event_info=[{"face_id": 7}, {"face_id": 9}])

    class Cam:
        def getEvents(self):
            return [event]

    cfg = config.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10"}]}).cameras[0]
    monitor.run_monitor(
        Cam(), cfg, 0, now=1000, groq_key="k", telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        can_alert=lambda et: False,
        face_names={7: "Alice", 9: "Bob"})
    assert len(sent) == 1     # known face event alerts despite the active cooldown


def test_known_face_ignored_when_ignore_known_enabled(monkeypatch, caplog):
    # The real audit_event runs here: a stub accepting any keyword hid that the skip
    # passed one audit_event does not take, so the first known face raised TypeError.
    sent = []
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "A person")

    event = dict(_person_event(100), event_info=[{"face_id": 7}])

    class Cam:
        def getEvents(self):
            return [event]

    cfg = config.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10"}]}).cameras[0]
    with caplog.at_level("INFO", logger="tapo_monitor.monitor"):
        monitor.run_monitor(
            Cam(), cfg, 0, now=1000, groq_key="k", telegram_token="t", telegram_chat="c",
            snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
            face_names={7: "Alice"},
            ignore_known=True)
    assert sent == []
    audit = [r.getMessage() for r in caplog.records if r.getMessage().startswith("audit ")]
    assert any("action=ignore_known" in line and "reason=known_face" in line
               for line in audit)
    assert not any("Alice" in line for line in audit)   # the ledger holds no identities


def test_unknown_face_alerts_when_ignore_known_enabled(monkeypatch):
    sent = []
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "A person")

    event = dict(_person_event(100), event_info=[{"face_id": 99}])

    class Cam:
        def getEvents(self):
            return [event]

    cfg = config.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10"}]}).cameras[0]
    monitor.run_monitor(
        Cam(), cfg, 0, now=1000, groq_key="k", telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        face_names={7: "Alice"},
        ignore_known=True)
    assert len(sent) == 1


def test_tamper_event_alerts_even_when_scorer_returns_zero(monkeypatch):
    sent = []
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: sent.append(a))

    event = {"start_time": 100, "event_type": "tamper", "events_1": 0}

    class Cam:
        def getEvents(self):
            return [event]

    cfg = config.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10", "scorer": {"url": "http://scorer", "threshold": 0.5}}]}
    ).cameras[0]
    monitor.run_monitor(
        Cam(), cfg, 0, now=1000, groq_key="k", telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        score=lambda img: 0.05,
    )
    assert len(sent) == 1
    assert "⚠️" in sent[0][3]


def test_unknown_face_does_not_override_cooldown(monkeypatch):
    sent = []
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "A person")

    event = dict(_person_event(100), event_info=[{"face_id": 7}])

    class Cam:
        def getEvents(self):
            return [event]

    cfg = config.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10"}]}).cameras[0]
    monitor.run_monitor(
        Cam(), cfg, 0, now=1000, groq_key="k", telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        can_alert=lambda et: False,
        face_names={})
    assert sent == []         # unknown face burst duplicate stays cooled down


def test_cooldown_still_skips_person_without_face(monkeypatch):
    sent = []
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "A person")

    class Cam:
        def getEvents(self):
            return [_person_event(100)]

    cfg = config.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10"}]}).cameras[0]
    monitor.run_monitor(
        Cam(), cfg, 0, now=1000, groq_key="k", telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        can_alert=lambda et: False)
    assert sent == []         # faceless burst duplicate stays cooled down


def test_cooldown_skip_does_not_feed_sampler():
    observed = []

    class Cam:
        def getEvents(self):
            return [_person_event(100)]

    cfg = config.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10"}]}).cameras[0]
    monitor.run_monitor(
        Cam(), cfg, 0, now=1000, groq_key="k", telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        can_alert=lambda et: False,
        observe=lambda ev, et, sent: observed.append((ev, et, sent)))

    assert observed == []


def _pir_motion_event(start=100):
    # events_1 bit1 (motion) + bit5 (PIR) = physically-near motion, no AI person bit —
    # exactly how the camera reported a woman with children in the yard (2026-07-06).
    return {"start_time": start, "events_1": 34, "alarm_type": 6}


def test_sd_motion_defers_empty_pir_motion(monkeypatch):
    # Live 2026-07-06 16:28-16:57: five PIR-backed motion events with people in the
    # yard were dropped because the live grab missed them and bare motion had no SD
    # second chance. With sd_motion the empty live defers instead of dropping.
    sent, deferred = [], []
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "empty scene")

    class Cam:
        def getEvents(self):
            return [_pir_motion_event(100)]

    cfg = config.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10", "sd_motion": True,
                      "detection": {"strict_people": False}}]}).cameras[0]
    monitor.run_monitor(
        Cam(), cfg, 0, now=1000, groq_key="k", telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        defer=lambda ev, et, live_sent: deferred.append((et, live_sent)))
    assert sent == []
    assert deferred == [("motion", False)]


def test_sd_motion_ignores_software_only_motion(monkeypatch):
    # events_1=2 (software motion, no PIR) is distant flicker — street traffic, shadows.
    # Deferring those would queue a ~2 min SD download for every passing car; only
    # PIR-backed motion (something physically near) earns the second chance.
    sent, deferred = [], []
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "empty scene")

    class Cam:
        def getEvents(self):
            return [{"start_time": 100, "events_1": 2, "alarm_type": 2}]

    cfg = config.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10", "sd_motion": True,
                      "detection": {"strict_people": False}}]}).cameras[0]
    monitor.run_monitor(
        Cam(), cfg, 0, now=1000, groq_key="k", telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        defer=lambda ev, et, live_sent: deferred.append((et, live_sent)))
    assert sent == [] and deferred == []      # dropped exactly as before


def test_sd_motion_defers_pir_without_motion_bit(monkeypatch):
    # PIR-only events are still hardware-backed motion and deserve the SD second chance.
    sent, deferred = [], []
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "empty scene")

    class Cam:
        def getEvents(self):
            return [{"start_time": 100, "events_1": 32, "alarm_type": 6}]

    cfg = config.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10", "sd_motion": True,
                      "detection": {"strict_people": False}}]}).cameras[0]
    monitor.run_monitor(
        Cam(), cfg, 0, now=1000, groq_key="k", telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        defer=lambda ev, et, live_sent: deferred.append((et, live_sent)))
    assert sent == [] and deferred == [("motion", False)]

def test_motion_empty_still_drops_without_sd_motion(monkeypatch):
    sent, deferred = [], []
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "empty scene")

    class Cam:
        def getEvents(self):
            return [_pir_motion_event(100)]

    cfg = config.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10",
                      "detection": {"strict_people": False}}]}).cameras[0]
    monitor.run_monitor(
        Cam(), cfg, 0, now=1000, groq_key="k", telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        defer=lambda ev, et, live_sent: deferred.append((et, live_sent)))
    assert sent == [] and deferred == []


def test_recording_source_defers_bare_motion_for_scored_frame(monkeypatch):
    """Recording-backed cameras must search the recorder before dropping motion."""
    sent, deferred = [], []
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: sent.append(a))

    class Cam:
        def getEvents(self):
            return [{"start_time": 100, "events_1": 2, "alarm_type": 2}]

    cfg = config.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10",
                      "sd_snapshot": True, "snapshot_source": "recording"}]}
    ).cameras[0]
    monitor.run_monitor(
        Cam(), cfg, 0, now=1000, groq_key="k", telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        score=lambda path: 0.1,
        defer=lambda ev, et, live_sent: deferred.append((et, live_sent)))
    assert sent == []
    assert deferred == [("motion", False)]


def test_run_monitor_raw_mode_sends_motion_without_groq(monkeypatch):
    # enrich.groq=false = raw mode: no AI arbiter, so bare motion must not be dropped
    # as "empty scene" (blank description) — the live frame goes straight to Telegram.
    sent = []
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: sent.append(a))
    groq_calls = []
    monkeypatch.setattr(monitor.enrich, "groq_describe",
                        lambda *a, **k: groq_calls.append(a) or "empty scene")

    class Cam:
        def getEvents(self):
            return [{"start_time": 100, "event_type": "motion"}]

    cfg = config.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10",
                      "enrich": {"groq": False}}]}).cameras[0]
    monitor.run_monitor(
        Cam(), cfg, 0, now=1000, groq_key="k", telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T")
    assert len(sent) == 1     # raw mode: motion frame sent, not dropped
    assert groq_calls == []   # and Groq never called


def test_run_monitor_raw_mode_sends_person_live_directly(monkeypatch):
    # Raw mode: a confirmed person's live frame is never "empty" -> no SD defer detour.
    sent = []
    monkeypatch.setattr(
        monitor.notify, "send_photo", lambda *a, **k: sent.append(a) or True)
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "empty scene")
    deferred = []

    class Cam:
        def getEvents(self):
            return [_person_event(100)]

    cfg = config.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10",
                      "enrich": {"groq": False}}]}).cameras[0]
    monitor.run_monitor(
        Cam(), cfg, 0, now=1000, groq_key="k", telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        defer=lambda ev, et, live_sent: deferred.append(et))
    assert len(sent) == 1
    assert deferred == []

def _motion_event(start=100):
    return {"start_time": start, "event_type": "motion"}


def _cfg_with_scorer(threshold=0.4):
    return config.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10",
                      "scorer": {"url": "http://127.0.0.1:8765/score",
                                 "threshold": threshold}}]}).cameras[0]


def test_run_monitor_scorer_sends_motion_above_threshold(monkeypatch):
    sent = []
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: sent.append(a))
    # Groq is caption-only now: a caption comes back but must not gate the send.
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "Person walking")

    class Cam:
        def getEvents(self):
            return [_motion_event(100)]

    monitor.run_monitor(
        Cam(), _cfg_with_scorer(), 0, now=1000, groq_key="k",
        telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        score=lambda img: 0.9)
    assert len(sent) == 1
    assert "Person walking" in sent[0][3]      # caption present


def test_run_monitor_scorer_drops_motion_below_threshold(monkeypatch):
    sent = []
    groq_calls = []
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(monitor.enrich, "groq_describe",
                        lambda *a, **k: groq_calls.append(a) or "whatever")
    observed = []

    class Cam:
        def getEvents(self):
            return [_motion_event(100)]

    monitor.run_monitor(
        Cam(), _cfg_with_scorer(), 0, now=1000, groq_key="k",
        telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        score=lambda img: 0.1,
        observe=lambda ev, et, s: observed.append((ev["start_time"], et, s)))
    assert sent == []
    assert groq_calls == []                     # no caption for a dropped frame
    assert observed == [(100, "motion", False)]  # sampler group gets to keep looking


def test_run_monitor_scorer_unavailable_passes_through(monkeypatch):
    sent = []
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "empty scene")

    class Cam:
        def getEvents(self):
            return [_motion_event(100)]

    monitor.run_monitor(
        Cam(), _cfg_with_scorer(), 0, now=1000, groq_key="k",
        telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        score=lambda img: None)
    assert len(sent) == 1                       # raw passthrough, never a silent drop
    assert "empty scene" not in (sent[0][3] or "")  # empty-marker caption suppressed


def test_run_monitor_scorer_person_below_threshold_still_defers(monkeypatch):
    # Camera-confirmed person, scorer says frame is empty -> SD follow-up path, exactly
    # like the Groq-empty case: never dropped outright.
    sent = []
    deferred = []
    alerted = []
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "x")
    observed = []

    class Cam:
        def getEvents(self):
            return [_person_event(100)]

    monitor.run_monitor(
        Cam(), _cfg_with_scorer(), 0, now=1000, groq_key="k",
        telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        score=lambda img: 0.1,
        on_alert=lambda et: alerted.append(et),
        defer=lambda ev, et, live_sent: deferred.append((et, live_sent)),
        observe=lambda ev, et, s: observed.append(s))
    assert sent == []
    assert deferred == [("person", False)]
    assert alerted == ["person"]
    assert observed == [True]                   # handed to SD = handled, group stops


def test_run_monitor_defers_when_live_person_is_too_small(monkeypatch):
    # A distant person passes the score but fills only 40 of 720 px. Without
    # min_person_height the live frame goes out unreadable; with it the SD
    # follow-up gets the chance to pick a closer frame.
    sent = []
    deferred = []
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "Person")
    monkeypatch.setattr(monitor.snapshot, "image_size", lambda p: (1280, 720))

    def score(image):
        return 0.832
    score.boxes = {"/tmp/live.jpg": [600, 320, 640, 360]}

    cfg = config.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10",
                      "scorer": {"url": "http://127.0.0.1:8765/score", "threshold": 0.4},
                      "min_person_height": 0.30}]}).cameras[0]

    class Cam:
        def getEvents(self):
            return [_person_event(100)]

    monitor.run_monitor(
        Cam(), cfg, 0, now=1000, groq_key="k", telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        score=score,
        defer=lambda ev, et, live_sent: deferred.append((et, live_sent)))
    assert sent == []
    assert deferred == [("person", False)]


def _run_live_min_height(monkeypatch, score, probe):
    sent = []
    deferred = []
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: sent.append(a) or True)
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "Person")
    monkeypatch.setattr(monitor.snapshot, "image_size", probe)
    cfg = config.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10",
                      "scorer": {"url": "http://127.0.0.1:8765/score", "threshold": 0.4},
                      "min_person_height": 0.30}]}).cameras[0]

    class Cam:
        def getEvents(self):
            return [_person_event(100)]

    monitor.run_monitor(
        Cam(), cfg, 0, now=1000, groq_key="k", telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        score=score,
        defer=lambda ev, et, live_sent: deferred.append((et, live_sent)))
    return sent, deferred


def test_run_monitor_min_person_height_keeps_frame_when_size_unknown(monkeypatch):
    def score(image):
        return 0.832
    score.boxes = {"/tmp/live.jpg": [600, 320, 640, 360]}
    sent, deferred = _run_live_min_height(monkeypatch, score, lambda p: (None, None))
    assert len(sent) == 1
    assert deferred == []


def test_run_monitor_min_person_height_keeps_frame_without_box(monkeypatch):
    def score(image):
        return 0.832
    score.boxes = {}
    sent, deferred = _run_live_min_height(monkeypatch, score, lambda p: (1280, 720))
    assert len(sent) == 1
    assert deferred == []


def test_run_monitor_min_person_height_prefers_scorer_height_over_probe(monkeypatch):
    def boom(p):
        raise AssertionError("ffprobe must not be called")

    def score(image):
        return 0.832
    score.boxes = {"/tmp/live.jpg": [600, 320, 640, 360]}
    score.heights = {"/tmp/live.jpg": 720}
    sent, deferred = _run_live_min_height(monkeypatch, score, boom)
    assert sent == []
    assert deferred == [("person", False)]


def test_run_monitor_observe_reports_sent_alert(monkeypatch):
    sent = []
    monkeypatch.setattr(
        monitor.notify, "send_photo", lambda *a, **k: sent.append(a) or True)
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "Person")
    observed = []

    class Cam:
        def getEvents(self):
            return [_motion_event(100)]

    monitor.run_monitor(
        Cam(), _cfg_with_scorer(), 0, now=1000, groq_key="k",
        telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        score=lambda img: 0.9,
        observe=lambda ev, et, s: observed.append(s))
    assert observed == [True]


def test_run_monitor_observe_reports_delivered_send(monkeypatch):
    # ``sent`` only means "handled"; the sampler's dedupe guard needs to know whether
    # a photo actually reached Telegram, so a real delivery also reports delivered.
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: True)
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "Person")
    observed = []

    class Cam:
        def getEvents(self):
            return [_motion_event(100)]

    monitor.run_monitor(
        Cam(), _cfg_with_scorer(), 0, now=1000, groq_key="k",
        telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        score=lambda img: 0.9,
        observe=lambda ev, et, sent, delivered=False: observed.append((sent, delivered)))
    assert observed == [(True, True)]


def test_run_monitor_observe_reports_queued_followup_as_undelivered(monkeypatch):
    # Handed to the SD follow-up: nothing has been delivered yet, so a later frame of
    # the same burst must still be allowed its own follow-up.
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: True)
    observed = []

    class Cam:
        def getEvents(self):
            return [_person_event(100)]

    monitor.run_monitor(
        Cam(), _cfg_with_scorer(), 0, now=1000, groq_key="k",
        telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        score=lambda img: 0.1,
        defer=lambda ev, et, live_sent: None,
        observe=lambda ev, et, sent, delivered=False: observed.append((sent, delivered)))
    assert observed == [(True, False)]


def test_run_monitor_observe_reports_failed_send_as_undelivered(monkeypatch):
    # Telegram refused the photo and the SD retry is queued: handled, not delivered.
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: False)
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "Person")
    observed = []

    class Cam:
        def getEvents(self):
            return [_motion_event(100)]

    monitor.run_monitor(
        Cam(), _cfg_with_scorer(), 0, now=1000, groq_key="k",
        telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        score=lambda img: 0.9,
        defer=lambda ev, et, live_sent: None,
        observe=lambda ev, et, sent, delivered=False: observed.append((sent, delivered)))
    assert observed == [(True, False)]


def test_run_monitor_failed_delivery_does_not_arm_alert_gate(monkeypatch):
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: False)
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "Person")
    alerted = []
    observed = []

    class Cam:
        def getEvents(self):
            return [_motion_event(100)]

    monitor.run_monitor(
        Cam(), _cfg_with_scorer(), 0, now=1000, groq_key="k",
        telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        score=lambda img: 0.9,
        on_alert=lambda et: alerted.append(et),
        observe=lambda ev, et, sent: observed.append(sent))

    assert alerted == []
    assert observed == [False]


def test_run_monitor_failed_delivery_queues_sd_retry(monkeypatch):
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: False)
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "Person")
    deferred = []
    observed = []

    class Cam:
        def getEvents(self):
            return [_motion_event(100)]

    monitor.run_monitor(
        Cam(), _cfg_with_scorer(), 0, now=1000, groq_key="k",
        telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        score=lambda img: 0.9,
        defer=lambda ev, et, live_sent: deferred.append((et, live_sent)),
        observe=lambda ev, et, sent: observed.append(sent))

    assert deferred == [("motion", False)]
    assert observed == [True]


# ── multi-frame corroboration wiring for motion ──────────────────────────────

def test_run_monitor_motion_holds_on_corroborate_hold(monkeypatch):
    sent = []
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "x")
    observed = []

    class Cam:
        def getEvents(self):
            return [_motion_event(100)]

    monitor.run_monitor(
        Cam(), _cfg_with_scorer(threshold=0.3), 0, now=1000, groq_key="k",
        telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        score=lambda img: 0.4, corroborate=lambda ev, s: "hold",
        observe=lambda ev, et, s: observed.append((et, s)))
    assert sent == []                         # held, not sent
    assert observed == [("motion", False)]    # group stays open to keep sampling


def test_run_monitor_hold_archives_review_frame(monkeypatch):
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: None)
    reviews = []
    monkeypatch.setattr(monitor.sentlog, "archive_review_if_configured",
                        lambda path, meta, **k: reviews.append((path, meta)))

    class Cam:
        def getEvents(self):
            return [_motion_event(100)]

    monitor.run_monitor(
        Cam(), _cfg_with_scorer(threshold=0.3), 0, now=1000, groq_key="k",
        telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        score=lambda img: 0.4, corroborate=lambda ev, s: "hold")
    assert len(reviews) == 1
    assert reviews[0][1]["verdict"] == "hold"
    assert reviews[0][1]["camera"] == "a"
    assert reviews[0][1]["incident"] == "a-100"      # groups with the visit's other frames
    assert reviews[0][1]["event_start"] == 100


def test_run_monitor_hold_uses_injected_hold_archive(monkeypatch):
    # The daemon injects an archiver that also remembers the archived path on the
    # sampler group; when it is passed, the inline review-log write must stand down
    # or every hold would be archived twice.
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: None)
    monkeypatch.setattr(monitor.sentlog, "archive_review_if_configured",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("inline archive")))
    archived = []

    class Cam:
        def getEvents(self):
            return [_motion_event(100)]

    monitor.run_monitor(
        Cam(), _cfg_with_scorer(threshold=0.3), 0, now=1000, groq_key="k",
        telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        score=lambda img: 0.4, corroborate=lambda ev, s: "hold",
        hold_archive=lambda image, etype, s, event: archived.append((image, etype, s, event)))
    # The event goes along so the archiver can name the incident.
    assert archived == [("/tmp/live.jpg", "motion", 0.4, _motion_event(100))]


def _run_live_drop(monkeypatch, tmp_path, caplog, *, rate, corroborate):
    """One below-threshold live motion frame (p0.10 against 0.3), review log on."""
    monkeypatch.setattr(monitor.notify, "send_photo",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("sent")))
    monkeypatch.setenv("TAPO_REVIEW_LOG_DIR", str(tmp_path / "review"))
    monkeypatch.setenv("TAPO_REVIEW_DROP_SAMPLE", rate)
    frame = tmp_path / "live.jpg"
    frame.write_bytes(b"\xff\xd8LIVE")
    observed = []

    class Cam:
        def getEvents(self):
            return [_motion_event(100)]

    caplog.clear()
    with caplog.at_level("INFO", logger="tapo_monitor.monitor"):
        watermark = monitor.run_monitor(
            Cam(), _cfg_with_scorer(threshold=0.3), 0, now=1000, groq_key="k",
            telegram_token="t", telegram_chat="c",
            snapshot=lambda cam, ev: str(frame), time_str=lambda ev: "T",
            score=lambda img: 0.1, corroborate=corroborate,
            observe=lambda ev, et, s: observed.append((et, s)))
    # event_age_s is measured against the wall clock, so it differs between two runs.
    audit = [re.sub(r" event_age_s=\S+", "", r.getMessage())
             for r in caplog.records if r.getMessage().startswith("audit ")]
    index = tmp_path / "review" / "index.jsonl"
    records = ([json.loads(line) for line in index.read_text().splitlines()]
               if index.exists() else [])
    assert not frame.exists()                 # the pass still owns and unlinks its frame
    return watermark, observed, audit, records


@pytest.mark.parametrize("corroborate", [None, lambda ev, s: "drop"],
                         ids=["plain_drop", "corroboration_drop"])
def test_run_monitor_live_drop_is_sampled_without_changing_the_decision(
        monkeypatch, tmp_path, caplog, corroborate):
    off = _run_live_drop(monkeypatch, tmp_path, caplog, rate="0", corroborate=corroborate)
    on = _run_live_drop(monkeypatch, tmp_path, caplog, rate="1", corroborate=corroborate)
    assert off[:3] == on[:3]                  # watermark, observe calls, audit lines
    assert off[3] == []
    assert len(on[3]) == 1
    rec = on[3][0]
    assert rec["verdict"] == "drop" and rec["path"] == "live" and rec["sample_rate"] == 1.0
    assert rec["camera"] == "a" and rec["person"] == 0.1
    assert rec["incident"] == "a-100" and rec["event_start"] == 100
    assert (tmp_path / "review" / rec["file"]).read_bytes() == b"\xff\xd8LIVE"


def test_run_monitor_motion_sends_on_corroborate_send(monkeypatch):
    sent = []
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: sent.append(a) or True)
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "Person")

    class Cam:
        def getEvents(self):
            return [_motion_event(100)]

    monitor.run_monitor(
        Cam(), _cfg_with_scorer(threshold=0.3), 0, now=1000, groq_key="k",
        telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        score=lambda img: 0.4, corroborate=lambda ev, s: "send")
    assert len(sent) == 1


def test_run_monitor_pir_motion_honors_corroborate(monkeypatch):
    # PIR says the motion was physically near, not that the frame contains a person.
    # A marginal PIR-backed score must therefore wait for a second visual confirmation.
    sent = []
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: sent.append(a) or True)
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "Person")
    called = []

    class Cam:
        def getEvents(self):
            return [_pir_motion_event(100)]

    monitor.run_monitor(
        Cam(), _cfg_with_scorer(threshold=0.3), 0, now=1000, groq_key="k",
        telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        score=lambda img: 0.4, corroborate=lambda ev, s: called.append(s) or "hold")
    assert called == [0.4]
    assert sent == []


def test_run_monitor_person_ignores_corroborate(monkeypatch):
    sent = []
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: sent.append(a) or True)
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "Person")
    called = []

    class Cam:
        def getEvents(self):
            return [_person_event(100)]

    monitor.run_monitor(
        Cam(), _cfg_with_scorer(threshold=0.3), 0, now=1000, groq_key="k",
        telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        score=lambda img: 0.9, corroborate=lambda ev, s: called.append(s) or "hold")
    assert called == []
    assert len(sent) == 1



def test_run_monitor_mute_drains_watermark_without_alerting(monkeypatch):
    # night_only during the day: still poll + advance the watermark (so the day's
    # backlog doesn't replay at nightfall) but grab nothing and send nothing.
    sent = []
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *a, **k: sent.append(a))
    grabbed = []

    class Cam:
        def getEvents(self):
            return [_person_event(100)]

    cfg = config.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10"}]}).cameras[0]
    wm = monitor.run_monitor(
        Cam(), cfg, 0, now=1000, groq_key="k", telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: grabbed.append(ev) or "/tmp/live.jpg",
        time_str=lambda ev: "T", mute=True)
    assert sent == []       # nothing sent
    assert grabbed == []    # never grabbed a frame
    assert wm == 100        # watermark advanced past the day's events


def test_run_monitor_reports_event_and_media_health(monkeypatch):
    monkeypatch.setattr(monitor.notify, "send_photo", lambda *args, **kwargs: True)
    cfg = config.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10"}]}
    ).cameras[0]
    event_health = []
    media_health = []

    class Cam:
        def getEvents(self):
            return [_person_event(100)]

    monitor.run_monitor(
        Cam(), cfg, 0, now=1000, groq_key="", telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, event: "/tmp/live.jpg", time_str=lambda event: "T",
        # both observers take the shape the production caller sends, observe(ok, error);
        # a one-argument double falls into _health_observe's TypeError fallback and never
        # exercises the real call
        poll_observe=lambda ok, error=None: event_health.append(ok),
        media_observe=lambda ok, error=None: media_health.append(ok),
    )

    assert event_health == [True]
    assert media_health == [True]


def test_run_monitor_reports_failed_event_poll_without_media_probe():
    cfg = config.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10"}]}
    ).cameras[0]
    event_health = []
    media_health = []

    class Cam:
        def getEvents(self):
            raise RuntimeError("camera API unavailable")

    watermark = monitor.run_monitor(
        Cam(), cfg, 123, now=1000, groq_key="", telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, event: None, time_str=lambda event: "T",
        poll_observe=lambda ok, error=None: event_health.append(ok),
        media_observe=lambda ok, error=None: media_health.append(ok),
    )

    assert watermark == 123
    assert event_health == [False]
    assert media_health == []


def test_monitor_safe_unlink_removes_the_native_twin(tmp_path):
    native = tmp_path / "native.jpg"
    reduced = tmp_path / "reduced.jpg"
    native.write_bytes(b"big")
    reduced.write_bytes(b"small")
    frame = snapshot.Frame(str(reduced), native=str(native), native_width=3840)

    monitor._safe_unlink(frame)

    assert not reduced.exists()
    assert not native.exists(), "live path leaks the native original"


def test_live_pass_sends_through_the_injected_alert_sender(monkeypatch):
    # The live pass posted straight to Telegram, so it never zoomed to the subject and
    # threw away the native grab it had just paid for. It must take the same route as
    # the sampler and the SD follow-up.
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "Person at the gate")
    monkeypatch.setattr(monitor.notify, "send_photo",
                        lambda *a, **k: pytest.fail("live pass bypassed send_alert"))
    calls = []

    class Cam:
        def getEvents(self):
            return [_person_event(100)]

    cfg = config.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10"}]}).cameras[0]
    monitor.run_monitor(
        Cam(), cfg, 0, now=1000, groq_key="k", telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        send_alert=lambda image, caption, score, **kw: calls.append(
            (image, caption, score, kw.get("incident"))) or True)

    assert len(calls) == 1, "live alert did not go through send_alert"
    assert calls[0][0] == "/tmp/live.jpg"
    assert calls[0][1].startswith("👤")
    assert calls[0][3] == "a-100"                # the sent log can name the incident


def test_live_pass_without_sender_still_posts_directly(monkeypatch):
    # Default stays notify.send_photo, so a caller that does not care is unaffected.
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "Person at the gate")
    posted = []
    monkeypatch.setattr(monitor.notify, "send_photo",
                        lambda *a, **k: posted.append(a) or True)

    class Cam:
        def getEvents(self):
            return [_person_event(100)]

    cfg = config.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10"}]}).cameras[0]
    monitor.run_monitor(
        Cam(), cfg, 0, now=1000, groq_key="k", telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T")

    assert len(posted) == 1


def test_audit_error_keeps_the_exception_message_out_of_the_audit_line(caplog):
    # The audit line is what AuditLedgerHandler persists, and the ledger is documented
    # as free of camera addresses. A requests/pytapo failure text carries the camera IP
    # (and sometimes a session token), so only the exception class may travel there.
    cfg = _cfg_with_scorer()
    error = Exception("Invalid stok value from 203.0.113.10 (url /stok=abc123/ds)")
    with caplog.at_level("INFO", logger="tapo_monitor.monitor"):
        monitor.audit_error(cfg, error, now=1000.0)

    audit_lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("audit ")]
    assert audit_lines == ["audit camera=a path=getevents action=error etype=system "
                           "start=1000.0 reason=Exception"]
    assert "203.0.113.10" not in audit_lines[0]
    assert "stok" not in audit_lines[0]


def test_get_events_failure_logs_a_fixed_diagnosis_not_the_exception_text(monkeypatch, caplog):
    # The journal names the failure class only: exception text can carry a session URL.
    cfg = _cfg_with_scorer()

    class Cam:
        def getEvents(self):
            raise Exception("Invalid stok value from 203.0.113.10")  # must not reach the log

    with caplog.at_level("WARNING", logger="tapo_monitor.monitor"):
        watermark = monitor.run_monitor(
            Cam(), cfg, 5, now=10, groq_key="", telegram_token="", telegram_chat="",
            snapshot=lambda *a: None, time_str=lambda e: "t")

    assert watermark == 5
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert warnings == ["getEvents failed camera=a protocol=native operation=getEvents "
                        "class=Exception reason=authentication_failure"]


def test_get_events_failure_never_logs_session_url_or_token(caplog):
    cfg = _cfg_with_scorer()

    class Cam:
        def getEvents(self):
            raise Exception("ConnectTimeout: url: /stok=dummy-session-value/ds "
                            "host=203.0.113.10 connect timeout=10")

    with caplog.at_level("WARNING", logger="tapo_monitor.monitor"):
        monitor.run_monitor(
            Cam(), cfg, 5, now=10, groq_key="", telegram_token="", telegram_chat="",
            snapshot=lambda *a: None, time_str=lambda e: "t")

    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert warnings == ["getEvents failed camera=a protocol=native operation=getEvents "
                        "class=Exception reason=connect_timeout"]
    assert "dummy-session-value" not in caplog.text
    assert "203.0.113.10" not in caplog.text


def test_run_monitor_triggers_whitelamp_in_window():
    from datetime import datetime
    triggered = []

    class Cam:
        def getEvents(self):
            return [_person_event(100)]

    cfg = config.load_config_from_dict({"cameras": [{
        "name": "a", "host": "203.0.113.10",
        "light_trigger": "00:30-04:30",
    }]}).cameras[0]

    now_in = datetime(2026, 1, 1, 2, 0).timestamp()
    monitor.run_monitor(
        Cam(), cfg, 0, now=now_in, groq_key="", telegram_token="", telegram_chat="",
        snapshot=lambda *a: None, time_str=lambda e: "t",
        trigger_whitelamp=lambda cam: triggered.append(cam) or True,
    )
    assert len(triggered) == 1


def test_run_monitor_does_not_trigger_whitelamp_outside_window():
    from datetime import datetime
    triggered = []

    class Cam:
        def getEvents(self):
            return [_person_event(100)]

    cfg = config.load_config_from_dict({"cameras": [{
        "name": "a", "host": "203.0.113.10",
        "light_trigger": "00:30-04:30",
    }]}).cameras[0]

    now_out = datetime(2026, 1, 1, 12, 0).timestamp()
    monitor.run_monitor(
        Cam(), cfg, 0, now=now_out, groq_key="", telegram_token="", telegram_chat="",
        snapshot=lambda *a: None, time_str=lambda e: "t",
        trigger_whitelamp=lambda cam: triggered.append(cam) or True,
    )
    assert len(triggered) == 0


def test_run_monitor_does_not_trigger_whitelamp_when_disabled():
    from datetime import datetime
    triggered = []

    class Cam:
        def getEvents(self):
            return [_person_event(100)]

    cfg = config.load_config_from_dict({"cameras": [{
        "name": "a", "host": "203.0.113.10",
        "light_trigger": {"enabled": False, "window": "00:30-04:30"},
    }]}).cameras[0]

    now_in = datetime(2026, 1, 1, 2, 0).timestamp()
    monitor.run_monitor(
        Cam(), cfg, 0, now=now_in, groq_key="", telegram_token="", telegram_chat="",
        snapshot=lambda *a: None, time_str=lambda e: "t",
        trigger_whitelamp=lambda cam: triggered.append(cam) or True,
    )
    assert len(triggered) == 0


def test_run_monitor_leaves_lamp_to_firmware_in_firmware_mode():
    from datetime import datetime
    triggered = []

    class Cam:
        def getEvents(self):
            return [_person_event(100)]

    cfg = config.load_config_from_dict({"cameras": [{
        "name": "a", "host": "203.0.113.10",
        "light_trigger": {"window": "00:30-04:30", "mode": "firmware"},
    }]}).cameras[0]

    now_in = datetime(2026, 1, 1, 2, 0).timestamp()
    monitor.run_monitor(
        Cam(), cfg, 0, now=now_in, groq_key="", telegram_token="", telegram_chat="",
        snapshot=lambda *a: None, time_str=lambda e: "t",
        trigger_whitelamp=lambda cam: triggered.append(cam) or True,
    )
    assert triggered == []


def test_run_monitor_records_software_lamp_for_later_caption():
    from datetime import datetime

    from tapo_monitor import camera

    class Cam:
        def getEvents(self):
            return [_person_event(100)]

    cfg = config.load_config_from_dict({"cameras": [{
        "name": "a", "host": "203.0.113.10", "light_trigger": "00:30-04:30",
        "whitelamp_force_time": 60,
    }]}).cameras[0]
    now_in = datetime(2026, 1, 1, 2, 0).timestamp()
    monitor.run_monitor(
        Cam(), cfg, 0, now=now_in, groq_key="", telegram_token="", telegram_chat="",
        snapshot=lambda *a: None, time_str=lambda e: "t",
        trigger_whitelamp=lambda cam, force_time=None: True,
    )
    assert camera._lamp_spans["a"] == [(now_in, now_in + 60)]


def test_run_monitor_does_not_trigger_whitelamp_when_etype_mismatches():
    from datetime import datetime
    triggered = []

    class Cam:
        def getEvents(self):
            return [_person_event(100)]

    cfg = config.load_config_from_dict({"cameras": [{
        "name": "a", "host": "203.0.113.10",
        "light_trigger": {"enabled": True, "window": "00:30-04:30", "types": ["motion"]},
    }]}).cameras[0]

    now_in = datetime(2026, 1, 1, 2, 0).timestamp()
    monitor.run_monitor(
        Cam(), cfg, 0, now=now_in, groq_key="", telegram_token="", telegram_chat="",
        snapshot=lambda *a: None, time_str=lambda e: "t",
        trigger_whitelamp=lambda cam: triggered.append(cam) or True,
    )
    assert len(triggered) == 0


def test_run_monitor_triggers_whitelamp_with_configured_force_time():
    from datetime import datetime
    triggered_kwargs = []

    class Cam:
        def getEvents(self):
            return [_person_event(100)]

    cfg = config.load_config_from_dict({"cameras": [{
        "name": "a", "host": "203.0.113.10",
        "light_trigger": "20:00-04:30",
        "whitelamp_force_time": 60,
    }]}).cameras[0]

    now_in = datetime(2026, 1, 1, 21, 0).timestamp()

    def fake_trigger(cam, **kwargs):
        triggered_kwargs.append(kwargs)
        return True

    monitor.run_monitor(
        Cam(), cfg, 0, now=now_in, groq_key="", telegram_token="", telegram_chat="",
        snapshot=lambda *a: None, time_str=lambda e: "t",
        trigger_whitelamp=fake_trigger,
    )
    assert len(triggered_kwargs) == 1
    assert triggered_kwargs[0] == {"force_time": 60}


def test_run_monitor_triggers_whitelamp_fallback_on_legacy_callable():
    from datetime import datetime
    triggered = []

    class Cam:
        def getEvents(self):
            return [_person_event(100)]

    cfg = config.load_config_from_dict({"cameras": [{
        "name": "a", "host": "203.0.113.10",
        "light_trigger": "20:00-04:30",
        "whitelamp_force_time": 60,
    }]}).cameras[0]

    now_in = datetime(2026, 1, 1, 21, 0).timestamp()

    def legacy_trigger(cam):
        triggered.append(cam)
        return True

    monitor.run_monitor(
        Cam(), cfg, 0, now=now_in, groq_key="", telegram_token="", telegram_chat="",
        snapshot=lambda *a: None, time_str=lambda e: "t",
        trigger_whitelamp=legacy_trigger,
    )
    assert len(triggered) == 1




def _keep_cfg(scorer=True):
    cam = {"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
           "sampler": {"enabled": True, "keep_sampling_on_defer": True}}
    if scorer:
        cam["scorer"] = {"url": "http://127.0.0.1:8765/score", "threshold": 0.4}
    return config.load_config_from_dict({"cameras": [cam]}).cameras[0]


def _keep_run(monkeypatch, caplog, cfg, *, defer, score=None):
    caplog.set_level("INFO")
    monkeypatch.setattr(monitor.enrich, "groq_describe", lambda *a, **k: "empty scene")
    observed, alerted = [], []

    class Cam:
        def getEvents(self):
            return [_person_event(100)]

    monitor.run_monitor(
        Cam(), cfg, 0, now=1000, groq_key="k", telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        on_alert=lambda et, ev=None: alerted.append(et), defer=defer, score=score,
        observe=lambda ev, et, sent, delivered=False: observed.append(sent))
    audits = [r.getMessage() for r in caplog.records if r.getMessage().startswith("audit ")]
    return audits, observed, alerted


def test_keep_sampling_duplicate_defer_is_audited_as_pending_not_defer(monkeypatch, caplog):
    calls = []

    def defer(ev, et, live_sent, keep_sampling=False):
        calls.append(keep_sampling)
        return False                                  # already pending for this passage

    audits, observed, _ = _keep_run(monkeypatch, caplog, _keep_cfg(), defer=defer,
                                    score=lambda img: 0.1)
    assert calls == [True]
    assert not [a for a in audits if "action=defer" in a]
    [drop] = [a for a in audits if "action=drop" in a]
    assert "reason=followup_pending" in drop and "keep_sampling=true" in drop
    assert observed == [False]


def test_keep_sampling_queued_defer_arms_and_leaves_the_group_open(monkeypatch, caplog):
    audits, observed, alerted = _keep_run(
        monkeypatch, caplog, _keep_cfg(),
        defer=lambda ev, et, live_sent, keep_sampling=False: True, score=lambda img: 0.1)
    [line] = [a for a in audits if "action=defer" in a]
    assert "keep_sampling=true" in line and "reason=below_threshold" in line
    assert alerted == ["person"] and observed == [False]


def test_keep_sampling_needs_a_scorer_groq_only_defers_as_before(monkeypatch, caplog):
    calls = []

    def defer(ev, et, live_sent, keep_sampling=False):
        calls.append(keep_sampling)

    audits, observed, alerted = _keep_run(monkeypatch, caplog, _keep_cfg(scorer=False),
                                          defer=defer)
    assert calls == [False]                           # the legacy defer
    assert observed == [True] and alerted == ["person"]
    assert not [a for a in audits if "keep_sampling" in a]


# ── vehicle alerts on the live path (scorer.alert_vehicles) ───────────────────

def _vehicle_cfg(enabled=True):
    return config.load_config_from_dict({"cameras": [{
        "name": "a", "host": "203.0.113.10",
        "scorer": {"url": "http://127.0.0.1:1/score", "threshold": 0.4,
                   "alert_vehicles": enabled, "vehicle_threshold": 0.5}}]}).cameras[0]


def _run_live_vehicle(monkeypatch, cfg, result, *, can_alert=None, defer=None):
    from tapo_monitor import scorer
    sent, armed, audits = [], [], []
    monkeypatch.setattr(monitor, "audit_event",
                        lambda cfg_, ev, etype, path, action, **k: audits.append((etype, action)))
    monkeypatch.setattr(monitor, "_safe_unlink", lambda p: None)

    class Cam:
        def getEvents(self):
            return [_person_event(100)]

    score = scorer.subject_score(result, threshold=cfg.scorer.threshold)
    monitor.run_monitor(
        Cam(), cfg, 0, now=1000, groq_key="", telegram_token="t", telegram_chat="c",
        snapshot=lambda cam, ev: "/tmp/live.jpg", time_str=lambda ev: "T",
        score=lambda img: score, can_alert=can_alert,
        on_alert=lambda et, ev=None, **k: armed.append(et),
        defer=defer,
        send_alert=lambda img, cap, s, **k: sent.append((cap, k.get("etype"))) or True)
    return sent, armed, audits


def test_live_alerts_a_vehicle_in_an_empty_person_frame(monkeypatch):
    deferred = []
    sent, armed, audits = _run_live_vehicle(
        monkeypatch, _vehicle_cfg(), {"person": 0.05, "animal": 0.0, "vehicle": 0.8},
        defer=lambda ev, et, live_sent, **k: deferred.append(et))
    assert [etype for _cap, etype in sent] == ["vehicle"]
    assert "🚗" in sent[0][0]
    assert ("vehicle", "send") in audits
    assert "vehicle" in armed
    assert deferred == ["person"]       # the camera-confirmed person still gets its SD look


def test_live_captions_name_the_camera_only_when_asked(monkeypatch):
    plain = _vehicle_cfg()
    sent, _armed, _audits = _run_live_vehicle(
        monkeypatch, plain, {"person": 0.05, "animal": 0.0, "vehicle": 0.8})
    assert sent[0][0].startswith("🚗 T")
    named = _vehicle_cfg()
    named.caption_camera = True
    sent, _armed, _audits = _run_live_vehicle(
        monkeypatch, named, {"person": 0.05, "animal": 0.0, "vehicle": 0.8})
    assert sent[0][0].startswith("🚗 a · T")
    sent, _armed, _audits = _run_live_vehicle(
        monkeypatch, named, {"person": 0.9, "animal": 0.0, "vehicle": 0.0})
    assert [etype for _cap, etype in sent] == ["person"]
    assert sent[0][0].startswith("👤 a · T")


def test_live_vehicle_never_replaces_a_person_alert(monkeypatch):
    sent, armed, audits = _run_live_vehicle(
        monkeypatch, _vehicle_cfg(), {"person": 0.9, "animal": 0.0, "vehicle": 0.9})
    assert [etype for _cap, etype in sent] == ["person"]
    assert "vehicle" not in armed


def test_live_vehicle_is_off_unless_opted_in(monkeypatch):
    sent, _armed, _audits = _run_live_vehicle(
        monkeypatch, _vehicle_cfg(enabled=False),
        {"person": 0.05, "animal": 0.0, "vehicle": 0.9})
    assert "vehicle" not in [etype for _cap, etype in sent]


def test_live_vehicle_respects_its_cooldown(monkeypatch):
    sent, _armed, audits = _run_live_vehicle(
        monkeypatch, _vehicle_cfg(), {"person": 0.05, "animal": 0.0, "vehicle": 0.9},
        can_alert=lambda etype, event=None: etype != "vehicle")
    assert "vehicle" not in [etype for _cap, etype in sent]
    assert ("vehicle", "cooldown") in audits


def _lamp_cfg(**light):
    return config.load_config_from_dict({"location": {"lat": 50.0, "lon": 15.0}, "cameras": [{
        "name": "a", "host": "203.0.113.10",
        "light_trigger": {"window": "00:30-04:30", "types": ["person"], **light},
    }]}).cameras[0]


def _poll_with_veto(veto):
    from datetime import datetime
    triggered = []

    class Cam:
        def getEvents(self):
            return [_person_event(100)]

    monitor.run_monitor(
        Cam(), _lamp_cfg(weather="veto"), 0, now=datetime(2026, 1, 1, 2, 0).timestamp(),
        groq_key="", telegram_token="", telegram_chat="",
        snapshot=lambda *a: None, time_str=lambda e: "t",
        trigger_whitelamp=lambda cam: triggered.append(cam) or True, lamp_veto=veto,
    )
    return triggered


def test_weather_veto_keeps_the_lamp_dark_and_says_why(caplog):
    caplog.set_level("INFO")
    assert _poll_with_veto(lambda: "rain, snow or fog") == []
    assert "white lamp for a not lit (person event): rain, snow or fog" in caplog.text


def test_no_veto_still_lights_the_lamp():
    assert len(_poll_with_veto(lambda: None)) == 1


def test_a_failing_veto_never_stops_the_lamp_or_the_alert(caplog):
    caplog.set_level("INFO")

    def broken():
        raise RuntimeError("cache unreadable")
    assert len(_poll_with_veto(broken)) == 1
    assert "weather veto failed for a (RuntimeError); lighting the lamp" in caplog.text
