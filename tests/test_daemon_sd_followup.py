import os
import threading
import time

import pytest

from tapo_monitor import config as cfg
from tapo_monitor import daemon
from tests._daemon_helpers import (  # noqa: F401
    _cam,
    _fresh_recall_state,
    _pending,
    _run_pending,
    patch_daemon,
)


@pytest.mark.parametrize("source", ["sd", "recording"])
def test_pending_dense_start_does_not_overload_a_serial_uplink(monkeypatch, source):

    sent = []
    app = cfg.load_config_from_dict({"cameras": [
        {"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
         "snapshot_source": source, "sd_dense_start": True,
         "scorer": {"url": "http://x/score", "threshold": 0.4}}]})
    state = daemon.MonitorState()
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    overlap = threading.Event()
    first_in_flight = threading.Event()
    frames = [f"/f{i}.jpg" for i in range(10)]

    def score(frame):
        # Competing uploads make the opening upload miss its deadline on a slow link.
        if frame == frames[0]:
            first_in_flight.set()
            timed_out = overlap.wait(0.1)
            first_in_flight.clear()
            return None if timed_out else 0.1
        if first_in_flight.is_set():
            overlap.set()
        return 0.9 if frame == frames[-1] else 0.1

    def fetch(c, start, span=None, out_dir=None, on_frame=None, **kw):
        if on_frame:
            for frame in frames:
                on_frame(frame)
        return frames

    patch_daemon(monkeypatch, "score_for", lambda c: score)
    monkeypatch.setattr(daemon.recclip, "fetch_recording_frames", fetch)
    patch_daemon(monkeypatch, "_caption_describe", lambda *a, **k: "")
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **kw: sent.append(img) or True)
    daemon.process_pending_sd(
        app, {"a": object()}, state, now=1075,
        secrets={"telegram_token": "t", "telegram_chat": "c", "groq_key": "k"},
        snapshot_for=lambda c: (lambda cam, ev: None), time_str=lambda ev: "T",
        **({"fetch_frames": fetch} if source == "sd" else {}))
    assert sent == [frames[-1]]


def test_pending_unscored_card_photo_is_marked_unverified_and_degraded(monkeypatch):
    # A real outage (no frame of the clip scored) still passes the card photo through, as
    # the sampler does, but it must not read like a confirmed alert on the phone.
    sent, audits = [], []
    app = cfg.load_config_from_dict({"cameras": [
        {"name": "a", "host": "203.0.113.10", "sd_snapshot": True, "snapshot_source": "sd",
         "scorer": {"url": "http://x/score", "threshold": 0.4}}]})
    state = daemon.MonitorState()
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    frames = ["/f0.jpg", "/f1.jpg"]

    def fetch(c, start, span=None, out_dir=None, on_frame=None, **kw):
        return frames

    patch_daemon(monkeypatch, "score_for", lambda c: (lambda frame: None))
    patch_daemon(monkeypatch, "_caption_describe", lambda *a, **k: "")
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **kw: sent.append(cap) or True)
    real_audit = daemon.monitor.audit_event
    monkeypatch.setattr(daemon.monitor, "audit_event",
                        lambda cfg_, ev, et, path, action, **kw: audits.append((path, action, kw))
                        or real_audit(cfg_, ev, et, path, action, **kw))
    daemon.process_pending_sd(
        app, {"a": object()}, state, now=1075,
        secrets={"telegram_token": "t", "telegram_chat": "c", "groq_key": "k"},
        snapshot_for=lambda c: (lambda cam, ev: None), time_str=lambda ev: "T",
        fetch_frames=fetch)
    assert len(sent) == 1 and "(unverified)" in sent[0]
    send = [kw for path, action, kw in audits if path == "sd" and action == "send"]
    assert send and send[0].get("extra") == {"degraded": "true"}
    assert send[0].get("reason") == "scorer_unavailable"


@pytest.mark.parametrize("source", ["recording", "sd"])
@pytest.mark.parametrize("parallel", [2, 4])
def test_pending_scoring_honours_the_configured_upload_limit(monkeypatch, source, parallel):

    sent = []
    app = cfg.load_config_from_dict({"cameras": [
        {"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
         "snapshot_source": source, "sd_score_parallel": parallel,
         "scorer": {"url": "http://x/score", "threshold": 0.4}}]})
    state = daemon.MonitorState()
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    frames = [f"/f{i}.jpg" for i in range(8)]
    barrier = threading.Barrier(parallel, timeout=5)
    lock = threading.Lock()
    active = peak = 0

    def score(frame):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        barrier.wait()
        time.sleep(0.01)
        with lock:
            active -= 1
        return 0.9 if frame == frames[-1] else 0.1

    def fetch(c, start, span=None, out_dir=None, on_frame=None, **kw):
        if on_frame:
            for frame in frames:
                on_frame(frame)
        return frames

    patch_daemon(monkeypatch, "score_for", lambda c: score)
    monkeypatch.setattr(daemon.recclip, "fetch_recording_frames", fetch)
    patch_daemon(monkeypatch, "_caption_describe", lambda *a, **k: "")
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **kw: sent.append(img) or True)
    daemon.process_pending_sd(
        app, {"a": object()}, state, now=1075,
        secrets={"telegram_token": "t", "telegram_chat": "c", "groq_key": "k"},
        snapshot_for=lambda c: (lambda cam, ev: None), time_str=lambda ev: "T",
        **({"fetch_frames": fetch} if source == "sd" else {}))
    assert (sent, peak) == ([frames[-1]], parallel)


@pytest.mark.parametrize("source", ["recording", "sd"])
def test_pending_recording_source_sends_sharpest(monkeypatch, source):
    # A recording-source camera: process_pending_sd must route through
    # _select_recording_frame (score all, pick sharpest above threshold) and send it,
    # including the camera-SD path, which previously stopped at the first hit.
    sent = []
    app = cfg.load_config_from_dict({"groq": {}, "cameras": [
        {"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
         "snapshot_source": source,
         "scorer": {"url": "http://x/score", "threshold": 0.4}}]})
    state = daemon.MonitorState()
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    scores = {"/f0.jpg": 0.2, "/f1.jpg": 0.9, "/f2.jpg": 0.7}
    blur = {"/f1.jpg": 8.0, "/f2.jpg": 3.0}          # f2 sharper than the higher-scoring f1
    patch_daemon(monkeypatch, "score_for", lambda cfg_: (lambda f: scores[f]))
    monkeypatch.setattr(daemon.recclip, "blur_score", lambda f: blur[f])
    patch_daemon(monkeypatch, "_caption_describe", lambda *a, **k: "")
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(img) or True)
    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c", "face_names": {}}
    daemon.process_pending_sd(
        app, {"a": object()}, state, now=1075, secrets=secrets,
        snapshot_for=lambda cfg_: (lambda cam, ev: None), time_str=lambda ev: "T",
        fetch_frames=lambda c, s, span=None, out_dir=None: ["/f0.jpg", "/f1.jpg", "/f2.jpg"])
    assert sent == ["/f2.jpg"]


@pytest.mark.parametrize("source", ["recording", "sd"])
def test_pending_largest_pick_sends_the_bigger_subject_from_a_dense_start(monkeypatch,
                                                                            source):
    # sd_frame_pick: largest (dense start follows it): the fetch is asked for the dense
    # opening frames, and the frame with the biggest person box within the blur guard
    # goes out instead of the sharpest, smaller one.
    sent, fetches = [], []
    app = cfg.load_config_from_dict({"groq": {}, "cameras": [
        {"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
         "snapshot_source": source, "sd_frame_pick": "largest",
         "scorer": {"url": "http://x/score", "threshold": 0.3}}]})
    state = daemon.MonitorState()
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    scores = {"/f00.jpg": 0.05, "/f04.jpg": 0.86, "/f06.jpg": 0.86, "/f10.jpg": 0.71}
    boxes = {"/f04.jpg": [1074, 311, 1115, 421], "/f06.jpg": [1026, 270, 1070, 364],
             "/f10.jpg": [1020, 290, 1047, 357]}
    blur = {"/f04.jpg": 0.260, "/f06.jpg": 0.112, "/f10.jpg": 0.104}
    def score(frame):
        if frame in boxes:
            score.boxes[frame] = boxes[frame]
        return scores[frame]
    score.boxes = {}
    def fetch(c, s, span=None, out_dir=None, **kw):
        fetches.append(kw.get("dense"))
        return list(scores)
    patch_daemon(monkeypatch, "score_for", lambda cfg_: score)
    monkeypatch.setattr(daemon.recclip, "blur_score", lambda f, box=None: blur[f])
    patch_daemon(monkeypatch, "_caption_describe", lambda *a, **k: "")
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(img) or True)
    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c", "face_names": {}}
    daemon.process_pending_sd(
        app, {"a": object()}, state, now=1075, secrets=secrets,
        snapshot_for=lambda cfg_: (lambda cam, ev: None), time_str=lambda ev: "T",
        fetch_frames=fetch)
    assert fetches == [(daemon.sdclip.DENSE_START_SECONDS, daemon.sdclip.DENSE_START_EVERY)]
    assert sent == ["/f04.jpg"]       # "sharpest" would send the far-away /f10.jpg


def test_pending_default_pick_asks_for_no_dense_frames(monkeypatch):
    fetches = []
    app, state, Cam, secrets = _recording_followup(monkeypatch)
    def fetch_frames(cfg_, start_time, span=None, out_dir=None, **kw):
        fetches.append(kw)
        return []
    daemon.process_pending_sd(app, {"a": Cam()}, state, now=state.pending_sd[0]["due_at"],
                              secrets=secrets, snapshot_for=lambda _cfg: (lambda cam, ev: None),
                              time_str=lambda ev: "T", fetch_frames=fetch_frames)
    assert fetches == [{}]


def test_dense_start_only_for_the_window_that_starts_at_the_event(monkeypatch):
    # The early look reads the event's opening seconds densely; the rest of the window,
    # read after an empty early look, starts 24 s in and keeps the normal spacing.
    app, state, Cam, secrets = _recording_followup(monkeypatch)
    app.cameras[0].sd_dense_start = True
    calls = []
    def fetch_frames(cfg_, start_time, span=None, out_dir=None, **kw):
        calls.append((start_time, kw.get("dense")))
        return []
    run = lambda now: daemon.process_pending_sd(  # noqa: E731
        app, {"a": Cam()}, state, now=now, secrets=secrets,
        snapshot_for=lambda _cfg: (lambda cam, ev: None), time_str=lambda ev: "T",
        fetch_frames=fetch_frames)
    run(state.pending_sd[0]["due_at"])
    run(state.pending_sd[0]["due_at"])
    dense = (daemon.sdclip.DENSE_START_SECONDS, daemon.sdclip.DENSE_START_EVERY)
    assert calls == [(500, dense), (500 + daemon.recclip.RECORDING_EARLY_SPAN, None)]


def _recording_followup(monkeypatch, source="recording", **cam_extra):
    # A confirmed person whose live frame is empty, on a camera that reads the local
    # recording (or the SD card): the follow-up is queued by the real live pass.
    monkeypatch.setattr(daemon.notify, "send_photo", lambda *a, **k: True)
    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "empty scene")
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
                                  "snapshot_source": source, "sd_span_cap": 120,
                                  **cam_extra}]})
    state = daemon.MonitorState()

    class Cam:
        def getEvents(self):
            return [{"start_time": 500, "end_time": 640,
                     "events_1": 524290, "alarm_type": 2}]

    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c", "face_names": {}}
    daemon.run_monitor_pass(app, {"a": Cam()}, state, now=2000, secrets=secrets,
                            snapshot_for=lambda _cfg: (lambda cam, ev: "/tmp/live.jpg"),
                            time_str=lambda ev: "T")
    return app, state, Cam, secrets


def test_recording_followup_takes_an_early_look_at_the_opening_seconds(monkeypatch):
    _, state, _, _ = _recording_followup(monkeypatch)
    entry = state.pending_sd[0]
    assert entry["span"] == daemon.recclip.RECORDING_EARLY_SPAN
    assert entry["rest_span"] == 120
    assert entry["due_at"] == 500 + daemon.recclip.fresh_delay(
        daemon.recclip.RECORDING_EARLY_SPAN)


def test_recording_defaults_keep_todays_early_look(monkeypatch):
    app, state, _, _ = _recording_followup(monkeypatch)
    camera = app.cameras[0]
    assert (camera.recording_early_span, camera.recording_ready_margin) == (24, 15)
    entry = state.pending_sd[0]
    assert (entry["span"], entry["rest_span"], entry["due_at"]) == (24, 120, 500 + 24 + 15)


def test_recording_early_span_and_margin_keys_are_used(monkeypatch):
    app, state, Cam, secrets = _recording_followup(
        monkeypatch, recording_early_span=12, recording_ready_margin=8)
    entry = state.pending_sd[0]
    assert (entry["span"], entry["rest_span"], entry["due_at"]) == (12, 120, 500 + 12 + 8)
    calls = []
    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        calls.append((start_time, span))
        return []
    daemon.process_pending_sd(app, {"a": Cam()}, state, now=entry["due_at"], secrets=secrets,
                              snapshot_for=lambda _cfg: (lambda cam, ev: None),
                              time_str=lambda ev: "T", fetch_frames=fetch_frames)
    # The rest of the window is read after the configured margin, from where the look ended.
    assert calls == [(500, 12)]
    assert (state.pending_sd[0]["offset"], state.pending_sd[0]["due_at"]) == (12, 500 + 120 + 8)


def test_recording_early_span_and_margin_are_validated():
    base = {"name": "a", "host": "203.0.113.10"}
    for key, ok, bad in (("recording_early_span", (6, 60), (5, 61, "x", True, 12.5)),
                         ("recording_ready_margin", (5, 60), (4, 61, "x", True, 7.5))):
        for value in ok:
            camera = cfg.load_config_from_dict({"cameras": [{**base, key: value}]}).cameras[0]
            assert getattr(camera, key) == value
        for value in bad:
            with pytest.raises(cfg.ConfigError, match=key):
                cfg.load_config_from_dict({"cameras": [{**base, key: value}]})


def test_frame_selection_log_names_the_offset_from_the_event_start(caplog):
    cam = _cam(sd_snapshot=True, snapshot_source="recording",
               scorer={"url": "http://x/score", "threshold": 0.4})
    def pick(event, frame):
        caplog.clear()
        with caplog.at_level("INFO"):
            daemon._select_recording_frame(
                cam, event=event, etype="person", frames=[frame],
                score=lambda f: 0.9, blur_score=lambda f: 5.0)
        return caplog.text
    assert "offset=12.0" in pick({"start_time": 1000}, "rec_1000_at1012.jpg")
    assert "offset=n/a" in pick({"start_time": 1000}, "f0.jpg")
    assert "offset=n/a" in pick({}, "rec_1000_at1012.jpg")


def test_sd_card_followup_keeps_one_window(monkeypatch):
    # The SD card is a slow download behind pytapo's freshness guard: no second read.
    _, state, _, _ = _recording_followup(monkeypatch, source="sd")
    entry = state.pending_sd[0]
    assert entry["span"] == 120 and "rest_span" not in entry
    assert entry["due_at"] == 500 + daemon.sdclip.fresh_delay(120)


def test_early_look_with_a_subject_sends_without_reading_the_rest(monkeypatch):
    app, state, Cam, secrets = _recording_followup(monkeypatch)
    calls, sent = [], []
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(img) or True)
    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "Person")
    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        calls.append((start_time, span))
        return ["/tmp/rec.jpg"]
    due = state.pending_sd[0]["due_at"]
    daemon.process_pending_sd(app, {"a": Cam()}, state, now=due, secrets=secrets,
                              snapshot_for=lambda _cfg: (lambda cam, ev: None),
                              time_str=lambda ev: "T", fetch_frames=fetch_frames)
    assert calls == [(500, daemon.recclip.RECORDING_EARLY_SPAN)]
    assert sent == ["/tmp/rec.jpg"] and state.pending_sd == []


def test_empty_early_look_reads_only_the_rest_at_the_full_windows_time(monkeypatch):
    app, state, Cam, secrets = _recording_followup(monkeypatch)
    early = daemon.recclip.RECORDING_EARLY_SPAN
    calls, sent, live = [], [], []
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(img) or True)
    frames = {"early": [], "rest": ["/tmp/rest.jpg"]}
    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        calls.append((start_time, span))
        # Nothing on disk yet for the opening seconds: no live fallback may fire.
        return frames["early" if len(calls) == 1 else "rest"]
    def snapshot_for(_cfg):
        return lambda cam, ev: live.append(ev) or "/tmp/live.jpg"
    run = lambda now: daemon.process_pending_sd(  # noqa: E731
        app, {"a": Cam()}, state, now=now, secrets=secrets, snapshot_for=snapshot_for,
        time_str=lambda ev: "T", fetch_frames=fetch_frames)

    run(state.pending_sd[0]["due_at"])
    assert sent == [] and live == []
    entry = state.pending_sd[0]
    assert (entry["offset"], entry["span"]) == (early, 120 - early)
    assert entry["due_at"] == 500 + daemon.recclip.fresh_delay(120)
    run(entry["due_at"] - 1)
    assert len(calls) == 1                         # not due yet

    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "Person")
    run(entry["due_at"])
    assert calls == [(500, early), (500 + early, 120 - early)]
    assert sent == ["/tmp/rest.jpg"] and state.pending_sd == []


def _card_early_followup(monkeypatch, **extra):
    monkeypatch.setattr(daemon.notify, "send_photo", lambda *a, **k: True)
    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "empty scene")
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
                                  "sd_early_look": True, **extra}]})
    state = daemon.MonitorState()

    class Cam:
        def getEvents(self):
            return [{"start_time": 500, "end_time": 536,
                     "events_1": 524290, "alarm_type": 2}]

    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c", "face_names": {}}
    daemon.run_monitor_pass(app, {"a": Cam()}, state, now=2000, secrets=secrets,
                            snapshot_for=lambda _cfg: (lambda cam, ev: "/tmp/live.jpg"),
                            time_str=lambda ev: "T")
    return app, state, Cam, secrets


def test_card_early_look_reads_the_first_seconds_sooner(monkeypatch):
    _, state, _, _ = _card_early_followup(monkeypatch)
    entry = state.pending_sd[0]
    early = daemon.sdclip.CARD_EARLY_SPAN
    assert (entry["span"], entry["rest_span"]) == (early, 36)
    assert entry["due_at"] == 500 + daemon.sdclip.fresh_delay(early)   # +87, not +105


def test_card_early_span_key_shortens_the_first_window(monkeypatch):
    _, state, _, _ = _card_early_followup(monkeypatch, sd_early_span=12)
    entry = state.pending_sd[0]
    assert (entry["span"], entry["rest_span"]) == (12, 36)
    assert entry["due_at"] == 500 + daemon.sdclip.fresh_delay(12)


def test_card_early_span_defaults_and_is_validated():
    base = {"name": "a", "host": "203.0.113.10"}
    assert cfg.load_config_from_dict({"cameras": [base]}).cameras[0].sd_early_span == 18
    for bad in (5, 31, "x", True):
        with pytest.raises(cfg.ConfigError, match="sd_early_span"):
            cfg.load_config_from_dict({"cameras": [{**base, "sd_early_span": bad}]})


def test_card_early_look_skips_a_window_too_short_to_split(monkeypatch):
    # A span capped below 24 s cannot be split; 20 is below the 36 s floor anyway, so
    # force the cap through the first-span helper.
    patch_daemon(monkeypatch, "sd_followup_spans", lambda *a: (20, 20))
    _, state, _, _ = _card_early_followup(monkeypatch)
    entry = state.pending_sd[0]
    assert entry["span"] == 20 and "rest_span" not in entry
    assert entry["due_at"] == 500 + daemon.sdclip.fresh_delay(20)


def test_card_early_look_is_off_by_default(monkeypatch):
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    assert app.cameras[0].sd_early_look is False
    with pytest.raises(cfg.ConfigError, match="sd_early_look"):
        cfg.load_config_from_dict(
            {"cameras": [{"name": "a", "host": "203.0.113.10", "sd_early_look": "yes"}]})


def test_card_early_look_with_a_subject_sends_without_reading_the_rest(monkeypatch):
    app, state, Cam, secrets = _card_early_followup(monkeypatch)
    calls, sent = [], []
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(img) or True)
    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "Person")
    def fetch_frames(cfg_, start_time, span=None, out_dir=None, **kw):
        calls.append((start_time, span, kw))
        return ["/tmp/card.jpg"]
    daemon.process_pending_sd(app, {"a": Cam()}, state, now=state.pending_sd[0]["due_at"],
                              secrets=secrets, snapshot_for=lambda _cfg: (lambda cam, ev: None),
                              time_str=lambda ev: "T", fetch_frames=fetch_frames)
    assert calls == [(500, daemon.sdclip.CARD_EARLY_SPAN, {})]
    assert sent == ["/tmp/card.jpg"] and state.pending_sd == []


def test_empty_card_early_look_reads_the_rest_by_offset_behind_the_card_guard(monkeypatch):
    # The early look read frames and saw nobody: only the rest is read, by offset.
    app, state, Cam, secrets = _card_early_followup(monkeypatch)
    early = daemon.sdclip.CARD_EARLY_SPAN
    calls, sent, live = [], [], []
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(img) or True)
    def fetch_frames(cfg_, start_time, span=None, out_dir=None, **kw):
        calls.append((start_time, span, kw))
        return ["/tmp/early.jpg"] if len(calls) == 1 else ["/tmp/rest.jpg"]
    def snapshot_for(_cfg):
        return lambda cam, ev: live.append(ev) or "/tmp/live.jpg"
    run = lambda now: daemon.process_pending_sd(  # noqa: E731
        app, {"a": Cam()}, state, now=now, secrets=secrets, snapshot_for=snapshot_for,
        time_str=lambda ev: "T", fetch_frames=fetch_frames)

    run(state.pending_sd[0]["due_at"])            # groq: "empty scene" -> nobody
    assert sent == [] and live == []
    entry = state.pending_sd[0]
    assert (entry["offset"], entry["span"]) == (early, 36 - early)
    assert entry["early_frames"] is True
    # The card's rest waits for the whole window to clear pytapo's guard (+105), not
    # the recorder's +15 margin.
    assert entry["due_at"] == 500 + daemon.sdclip.fresh_delay(36)
    run(entry["due_at"] - 1)
    assert len(calls) == 1

    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "Person")
    run(entry["due_at"])
    # The card is looked up by the event start and skips the offset inside its segment.
    assert calls == [(500, early, {}), (500, 36 - early, {"offset": early})]
    assert sent == ["/tmp/rest.jpg"] and state.pending_sd == []


def test_unread_card_early_look_rereads_the_whole_window_from_the_start(monkeypatch):
    # The early look produced no frames at all (download or lookup failed): the opening
    # seconds were never checked, so the whole window is read at its usual time.
    app, state, Cam, secrets = _card_early_followup(monkeypatch, sd_fresh_guard=40)
    early = daemon.sdclip.CARD_EARLY_SPAN
    calls, sent, audits = [], [], []
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(img) or True)
    monkeypatch.setattr(daemon.monitor, "audit_event",
                        lambda *a, **k: audits.append((a[4], k.get("reason"))))
    def fetch_frames(cfg_, start_time, span=None, out_dir=None, **kw):
        calls.append((start_time, span, kw))
        return [] if len(calls) == 1 else ["/tmp/whole.jpg"]
    run = lambda now: daemon.process_pending_sd(  # noqa: E731
        app, {"a": Cam()}, state, now=now, secrets=secrets,
        snapshot_for=lambda _cfg: (lambda cam, ev: None), time_str=lambda ev: "T",
        fetch_frames=fetch_frames)
    run(state.pending_sd[0]["due_at"])
    entry = state.pending_sd[0]
    assert entry["span"] == 36 and "offset" not in entry and "rest_span" not in entry
    assert "early_frames" not in entry
    assert entry["due_at"] == 500 + daemon.sdclip.fresh_delay(36, guard=40)
    assert ("retry", f"early_look_unread={early}->36") in audits
    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "Person")
    run(entry["due_at"])
    assert calls == [(500, early, {"guard": 40}), (500, 36, {"guard": 40})]
    assert sent == ["/tmp/whole.jpg"] and state.pending_sd == []


def test_card_rest_with_no_frames_after_a_checked_early_look_drops(monkeypatch):
    # The early look checked frames of nobody; the rest produced none (past a short
    # segment's end, or a failed read): a checked window, dropped, no blind live grab.
    app, state, Cam, secrets = _card_early_followup(monkeypatch)
    sent, live, resolved = [], [], []
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(img) or True)
    patch_daemon(monkeypatch, "resolve_outbox", lambda cfg_, ev, why: resolved.append(why))
    frames = [["/tmp/early.jpg"], []]
    def snapshot_for(_cfg):
        return lambda cam, ev: live.append(ev) or "/tmp/live.jpg"
    run = lambda now: daemon.process_pending_sd(  # noqa: E731
        app, {"a": Cam()}, state, now=now, secrets=secrets, snapshot_for=snapshot_for,
        time_str=lambda ev: "T", fetch_frames=lambda *a, **k: frames.pop(0))
    run(state.pending_sd[0]["due_at"])
    run(state.pending_sd[0]["due_at"])
    assert live == [] and sent == [] and state.pending_sd == []
    assert resolved == ["dropped, no subject on the card [sd]"]


def test_card_reads_that_both_fail_fall_back_to_the_live_grab(monkeypatch):
    # The early look read nothing and the whole-window re-read read nothing either:
    # the full look owns the live fallback, as without the early look.
    app, state, Cam, secrets = _card_early_followup(monkeypatch)
    sent, live = [], []
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(img) or True)
    patch_daemon(monkeypatch, "score_for", lambda cfg_: None)
    def snapshot_for(_cfg):
        return lambda cam, ev: live.append(ev) or "/tmp/live.jpg"
    run = lambda now: daemon.process_pending_sd(  # noqa: E731
        app, {"a": Cam()}, state, now=now, secrets=secrets, snapshot_for=snapshot_for,
        time_str=lambda ev: "T", fetch_frames=lambda *a, **k: [])
    run(state.pending_sd[0]["due_at"])
    assert live == []
    run(state.pending_sd[0]["due_at"])
    assert len(live) == 1 and sent == ["/tmp/live.jpg"] and state.pending_sd == []


def test_card_rest_goes_to_the_card_subprocess_with_its_offset(monkeypatch):
    app, state, Cam, secrets = _card_early_followup(monkeypatch)
    calls = []
    def fake_subprocess(cfg_, start_time, span=None, out_dir=None, **kw):
        calls.append((start_time, span, kw))
        return ["/tmp/nobody.jpg"]
    monkeypatch.setattr(daemon.sdclip, "fetch_sd_frames_subprocess", fake_subprocess)
    patch_daemon(monkeypatch, "score_for", lambda cfg_: None)   # groq: "empty scene"
    run = lambda now: daemon.process_pending_sd(  # noqa: E731
        app, {"a": Cam()}, state, now=now, secrets=secrets,
        snapshot_for=lambda _cfg: (lambda cam, ev: None), time_str=lambda ev: "T")
    run(state.pending_sd[0]["due_at"])
    run(state.pending_sd[0]["due_at"])
    early = daemon.sdclip.CARD_EARLY_SPAN
    assert calls == [(500, early, {}), (500, 36 - early, {"offset": early})]


def test_card_fresh_guard_moves_both_due_times_and_reaches_the_fetch(monkeypatch):
    app, state, Cam, secrets = _card_early_followup(monkeypatch, sd_fresh_guard=30)
    early = daemon.sdclip.CARD_EARLY_SPAN
    entry = state.pending_sd[0]
    assert entry["due_at"] == 500 + daemon.sdclip.fresh_delay(early, guard=30)
    calls = []
    def fetch_frames(cfg_, start_time, span=None, out_dir=None, **kw):
        calls.append(kw)
        return ["/tmp/nobody.jpg"]
    run = lambda now: daemon.process_pending_sd(  # noqa: E731
        app, {"a": Cam()}, state, now=now, secrets=secrets,
        snapshot_for=lambda _cfg: (lambda cam, ev: None), time_str=lambda ev: "T",
        fetch_frames=fetch_frames)
    run(entry["due_at"])
    assert state.pending_sd[0]["due_at"] == 500 + daemon.sdclip.fresh_delay(36, guard=30)
    run(state.pending_sd[0]["due_at"])
    assert calls == [{"guard": 30}, {"offset": early, "guard": 30}]


def test_card_fresh_guard_default_and_bounds():
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    assert app.cameras[0].sd_fresh_guard == daemon.sdclip.PYTAPO_FRESH_GUARD == 60
    for bad in (5, 200, "soon"):
        with pytest.raises(cfg.ConfigError, match="sd_fresh_guard"):
            cfg.load_config_from_dict(
                {"cameras": [{"name": "a", "host": "203.0.113.10", "sd_fresh_guard": bad}]})


def test_recording_frames_are_scored_while_the_next_is_extracted(monkeypatch):
    # The fake extractor hands over frame 0 and then waits until someone scores it:
    # only a follow-up that scores during extraction gets past the wait.
    app, state, Cam, secrets = _recording_followup(monkeypatch)
    scored_first = threading.Event()
    calls, sent = [], []
    def fetch(cfg_, start_time, span=None, out_dir=None, on_frame=None):
        on_frame("/f0.jpg")
        assert scored_first.wait(5), "frame 0 was not scored during extraction"
        on_frame("/f1.jpg")
        return ["/f0.jpg", "/f1.jpg"]
    def score(frame):
        calls.append(frame)
        if frame == "/f0.jpg":
            scored_first.set()
        return {"/f0.jpg": 0.2, "/f1.jpg": 0.9}[frame]
    score.boxes = {}
    monkeypatch.setattr(daemon.recclip, "fetch_recording_frames", fetch)
    patch_daemon(monkeypatch, "score_for", lambda cfg_: score)
    monkeypatch.setattr(daemon.recclip, "blur_score", lambda f, **k: 1.0)
    patch_daemon(monkeypatch, "_caption_describe", lambda *a, **k: "")
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(img) or True)
    daemon.process_pending_sd(app, {"a": Cam()}, state, now=state.pending_sd[0]["due_at"],
                              secrets=secrets, snapshot_for=lambda _cfg: (lambda cam, ev: None),
                              time_str=lambda ev: "T")
    assert sorted(calls) == ["/f0.jpg", "/f1.jpg"]       # each frame scored exactly once
    assert sent == ["/f1.jpg"]


def test_prescorer_answers_like_the_scorer_it_wraps():
    boxes = {"/a.jpg": [1, 2, 3, 4]}
    def score(frame):
        return 0.7
    score.boxes = boxes
    pre = daemon._Prescorer(score)
    pre.submit("/a.jpg")
    assert pre.score("/a.jpg") == 0.7
    assert pre.score("/never-submitted.jpg") == 0.7       # scored inline
    assert pre.score.boxes is boxes
    pre.close()


def test_early_span_needs_room_for_a_second_read():
    early = daemon.recclip.RECORDING_EARLY_SPAN
    step = daemon.recclip.RECORDING_FRAME_EVERY
    assert daemon.recclip.early_span(early + step) == early
    assert daemon.recclip.early_span(early + step - 1) is None


def test_pending_motion_skips_a_burst_the_group_already_delivered(monkeypatch):
    # A motion follow-up is queued while the live sampler keeps working on the same burst,
    # so by the time the recorder window is downloadable the sampler may already have sent.
    # There is no cooldown check before the send, only a recording of it afterwards, so the
    # same passage would reach the phone twice minutes apart.
    sent = []
    app, state, fetch_frames, snapshot_for = _pending({}, sent)
    event = {"start_time": 100}
    state.pending_sd.append({"camera": "a", "etype": "motion", "event": event,
                             "span": 30, "full_span": 30, "due_at": 0, "live_sent": False})
    # record a prior send the way the production senders do
    _, on_alert = daemon.alert_gate(state, "a", app.alerts.cooldown, 150)
    on_alert("motion", event)

    remaining = _run_pending(app, state, {"a": object()}, 400, fetch_frames,
                             snapshot_for, sent, monkeypatch)

    assert sent == []
    assert remaining == []


def test_pending_respects_camera_sd_jobs_per_tick(monkeypatch):
    sent = []
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10",
                                    "sd_snapshot": True, "sd_jobs_per_tick": 1}]})
    state = daemon.MonitorState()
    calls = []

    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        calls.append(start_time)
        return [f"/tmp/sd-{start_time}.jpg"]

    def snapshot_for(cfg_):
        return lambda cam, ev: None

    # Two separate passages, both due, and both confirmed: the per-tick limit must be the
    # only thing holding one back. A motion entry here would instead be held by the alert
    # gate (the first send starts a cooldown), which is a different mechanism -- see
    # test_pending_motion_skips_a_burst_the_group_already_delivered.
    state.pending_sd = [
        {"camera": "a", "etype": "person",
         "event": {"start_time": 600}, "due_at": 1075, "live_sent": True},
        {"camera": "a", "etype": "person",
         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": True},
    ]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent, monkeypatch)
    assert calls == [600]
    assert len(sent) == 1
    assert state.pending_sd == [{"camera": "a", "etype": "person",
                                 "event": {"start_time": 1000},
                                 "due_at": 1075, "live_sent": True}]


def test_pending_not_due_is_kept(monkeypatch):
    sent = []
    app, state, fetch_frames, snapshot_for = _pending({}, sent)
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": True}]
    _run_pending(app, state, {"a": object()}, 1050, fetch_frames, snapshot_for, sent, monkeypatch)
    assert len(state.pending_sd) == 1     # still waiting (now < due_at)
    assert sent == []


def test_pending_due_sends_sd_frame(monkeypatch):
    sent = []
    app, state, fetch_frames, snapshot_for = _pending({}, sent)
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": True}]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent, monkeypatch)
    assert len(sent) == 1
    assert sent[0][0] == "/tmp/sd.jpg"    # the SD frame, not RTSP
    assert state.pending_sd == []         # entry consumed


def test_pending_failed_delivery_is_requeued_without_cooldown(monkeypatch):
    app, state, fetch_frames, snapshot_for = _pending({}, [])
    entry = {"camera": "a", "etype": "person",
             "event": {"start_time": 1000}, "due_at": 1075, "live_sent": True}
    state.pending_sd = [entry]
    monkeypatch.setattr(daemon.notify, "send_photo", lambda *a, **k: False)
    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "Person")
    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c",
               "face_names": {}}

    daemon.process_pending_sd(
        app, {"a": object()}, state, now=1080, secrets=secrets,
        snapshot_for=snapshot_for, time_str=lambda ev: "T", fetch_frames=fetch_frames)

    assert state.pending_sd == [entry]
    assert entry["due_at"] == 1140
    assert ("a", "person") not in state.last_alert


def test_pending_sd_notes_the_light_when_enabled(monkeypatch):
    sent = []
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(cap) or True)
    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "Person at door")
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
                                    "enrich": {"light_status": True}}]})
    state = daemon.MonitorState()
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": True}]

    class Cam:
        def getWhitelampStatus(self):
            return {"status": 1}

    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        return ["/tmp/sd.jpg"]
    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c", "face_names": {}}
    daemon.process_pending_sd(app, {"a": Cam()}, state, now=1080, secrets=secrets,
                              snapshot_for=lambda c: (lambda cam, ev: None),
                              time_str=lambda ev: "T", fetch_frames=fetch_frames)
    assert len(sent) == 1
    assert "🔦" in sent[0]


def test_pending_falls_back_to_rtsp_when_sd_fails(monkeypatch):
    # live never went out (live_sent=False): SD fails -> live-RTSP fallback rescues.
    sent = []
    app, state, fetch_frames, snapshot_for = _pending({}, sent, sd_ok=False, rtsp_ok=True)
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent, monkeypatch)
    assert len(sent) == 1
    assert sent[0][0] == "/tmp/rtsp.jpg"  # live RTSP fallback


def test_pending_fallback_caption_names_the_frame_time_when_it_lags(monkeypatch):
    # The live grab is made at `now`, minutes after the event the headline time names.
    sent = []
    app, state, fetch_frames, snapshot_for = _pending({}, sent, sd_ok=False, rtsp_ok=True)
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent, monkeypatch)
    assert sent[0][0] == "/tmp/rtsp.jpg"
    assert " · frame " in sent[0][1]


def test_pending_card_frame_caption_has_no_frame_time(monkeypatch):
    sent = []
    app, state, fetch_frames, snapshot_for = _pending({}, sent, sd_ok=True, rtsp_ok=False)
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent, monkeypatch)
    assert len(sent) == 1
    assert " · frame " not in sent[0][1]


def test_pending_dropped_when_sd_and_rtsp_fail(monkeypatch):
    sent = []
    app, state, fetch_frames, snapshot_for = _pending({}, sent, sd_ok=False, rtsp_ok=False)
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent, monkeypatch)
    assert sent == []
    assert state.pending_sd == []         # given up, not retried forever


def test_pending_follow_up_ignores_cooldown(monkeypatch):
    # The live alert just set a confirmed cooldown timestamp; the SD follow-up for that
    # same event must still send (it's a better photo, not a new detection).
    sent = []
    app, state, fetch_frames, snapshot_for = _pending({}, sent)
    state.last_alert[("a", "confirmed")] = 1075     # live alert moments ago
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": True}]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent, monkeypatch)
    assert len(sent) == 1                  # follow-up sent despite recent confirmed alert
    assert sent[0][0] == "/tmp/sd.jpg"


def test_pending_sd_send_updates_cooldown_for_later_motion(monkeypatch):
    # Regression: a person was rescued by SD, then the same passage appeared
    # as motion minutes later and sent again. SD sends must update the shared alert gate.
    sent = []
    app, state, fetch_frames, snapshot_for = _pending({}, sent)
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]

    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent, monkeypatch)

    assert len(sent) == 1
    can, _ = daemon.alert_gate(state, "a", cooldown=120, now=1090)
    assert can("motion", {"start_time": 1010}) is False


def test_pending_stale_entry_dropped(monkeypatch, caplog):
    sent = []
    app, state, fetch_frames, snapshot_for = _pending({}, sent)
    # event 700 s old (> PENDING_MAX_AGE) -> drop without sending
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": True}]
    with caplog.at_level("INFO", logger="tapo_monitor.daemon"):
        _run_pending(app, state, {"a": object()}, 1700, fetch_frames, snapshot_for, sent, monkeypatch)
    assert sent == []
    assert state.pending_sd == []
    assert "too old" in caplog.text and "age=700s" in caplog.text   # not a silent drop


def test_pending_waits_when_camera_offline(monkeypatch):
    sent = []
    app, state, fetch_frames, snapshot_for = _pending({}, sent)
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": True}]
    _run_pending(app, state, {}, 1080, fetch_frames, snapshot_for, sent, monkeypatch)  # no client
    assert sent == []
    assert len(state.pending_sd) == 1     # retained for a later tick


def test_pending_groq_picks_frame_with_subject(monkeypatch):
    # Camera fires on motion start, so the first SD frame is often empty and the
    # subject only walks into view a few seconds in. Groq must pick that frame.
    sent = []
    app, state, _fetch, snapshot_for = _pending({}, sent)
    frames = ["/tmp/f0.jpg", "/tmp/f1.jpg", "/tmp/f2.jpg"]
    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        return frames
    descs = {"/tmp/f0.jpg": "empty scene", "/tmp/f1.jpg": "empty scene",
             "/tmp/f2.jpg": "Person in a red jacket"}
    def groq(key, img):
        return descs[img]
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": True}]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent,
                 monkeypatch, groq=groq)
    assert len(sent) == 1
    assert sent[0][0] == "/tmp/f2.jpg"            # the frame with the person
    assert "Person in a red jacket" in sent[0][1]  # caption from that frame


def test_pending_removes_sd_job_dir(monkeypatch):
    # The daemon hands the fetch a private job dir and must delete the whole tree
    # afterwards (candidate frames and anything else the download left in it).
    sent = []
    app, state, _fetch, snapshot_for = _pending({}, sent)
    seen = {}

    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        seen["dir"] = out_dir
        frame_paths = []
        for i, _desc in enumerate(("empty scene", "Person in a red jacket", "empty scene")):
            path = os.path.join(out_dir, f"f{i}.jpg")
            with open(path, "wb") as fh:
                fh.write(b"jpg")
            frame_paths.append(path)
        seen["descs"] = dict(zip(frame_paths, ("empty scene", "Person in a red jacket",
                                               "empty scene"), strict=True))
        return frame_paths

    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": True}]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent,
                 monkeypatch, groq=lambda _key, img: seen["descs"][img])
    assert len(sent) == 1
    assert not os.path.exists(seen["dir"])       # whole job dir gone, no frames left behind


def test_pending_cleans_job_dir_when_subprocess_leaves_orphans(monkeypatch):
    # Regression: a Pi Zero blows the SD subprocess timeout, the killed child never runs
    # its own cleanup, and it leaves the segment mp4 + partial frames behind while
    # returning no usable frames. The daemon must still drop the whole job dir.
    sent = []
    app, state, _fetch, snapshot_for = _pending({}, sent)
    seen = {}

    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        seen["dir"] = out_dir
        # simulate the orphans a killed download subprocess leaves in its out_dir
        with open(os.path.join(out_dir, "sd_1000.mp4"), "wb") as fh:
            fh.write(b"x" * 1024)
        with open(os.path.join(out_dir, "sdf_1000_partial.jpg"), "wb") as fh:
            fh.write(b"jpg")
        return []                                 # timeout -> no usable frames returned

    state.pending_sd = [{"camera": "a", "etype": "motion",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent, monkeypatch)
    assert sent == []                             # nothing to send (motion, no subject)
    assert not os.path.exists(seen["dir"])        # orphaned mp4 + partial frame cleaned up


def test_pending_removes_rtsp_fallback_snapshot(monkeypatch, tmp_path):
    sent = []
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True}]})
    state = daemon.MonitorState()
    image = tmp_path / "rtsp.jpg"

    def snapshot_for(cfg_):
        def snap(cam, ev):
            image.write_bytes(b"jpg")
            return str(image)
        return snap

    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    _run_pending(app, state, {"a": object()}, 1080, lambda _cfg, _start, span=None, out_dir=None: [],
                 snapshot_for, sent, monkeypatch)
    assert len(sent) == 1
    assert not image.exists()


def _run_scored_fallback(monkeypatch, tmp_path, person):
    """A person follow-up whose card read returns nothing, on a camera with a scorer."""
    sent = []
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
                                  "scorer": {"url": "http://127.0.0.1:1/score",
                                             "threshold": 0.5}}]})
    state = daemon.MonitorState()
    image = tmp_path / "rtsp.jpg"
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, img, timeout=10, tiles=1, **kw:
                        None if person is None else {"person": person, "animal": 0.0})

    def snapshot_for(cfg_):
        def snap(cam, ev):
            image.write_bytes(b"jpg")
            return str(image)
        return snap

    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    _run_pending(app, state, {"a": object()}, 1080, lambda _cfg, _start, span=None, out_dir=None: [],
                 snapshot_for, sent, monkeypatch)
    return sent, state, image


def test_pending_drops_an_empty_live_grab_after_a_failed_card_read(monkeypatch, tmp_path):
    # Seen on one camera: the card read failed (-40214), and the live grab taken minutes
    # after the event went out unscored on the camera's person bit — 8 of 8 empty yards.
    sent, state, image = _run_scored_fallback(monkeypatch, tmp_path, person=0.01)
    assert sent == []
    assert state.pending_sd == []
    assert not image.exists()


def test_pending_sd_timeout_falls_back_without_logging_camera_reply(monkeypatch, caplog):
    sent = []
    app, state, _, snapshot_for = _pending({}, sent)
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]

    def timed_out(*args, **kwargs):
        raise TimeoutError("raw-camera-reply-private")

    with caplog.at_level("INFO"):
        _run_pending(app, state, {"a": object()}, 1080, timed_out, snapshot_for,
                     sent, monkeypatch)
    assert len(sent) == 1
    failures = [r.getMessage() for r in caplog.records
                if r.name == daemon.monitor.__name__ and "action=error" in r.getMessage()]
    assert len(failures) == 1
    assert "camera=a path=sd action=error etype=person" in failures[0]
    assert "reason=sd_timeout" in failures[0]
    assert "raw-camera-reply-private" not in caplog.text
    assert "Traceback" not in caplog.text


def test_pending_sends_a_live_grab_that_shows_a_person(monkeypatch, tmp_path):
    sent, _state, _image = _run_scored_fallback(monkeypatch, tmp_path, person=0.9)
    assert len(sent) == 1


def test_pending_trusts_the_camera_when_the_scorer_cannot_score_the_grab(monkeypatch, tmp_path):
    sent, _state, _image = _run_scored_fallback(monkeypatch, tmp_path, person=None)
    assert len(sent) == 1


def test_pending_all_empty_with_live_sent_sends_nothing(monkeypatch):
    # Live (empty) already went out; SD finds no subject -> no duplicate empty ping.
    sent = []
    app, state, _fetch, snapshot_for = _pending({}, sent)
    frames = ["/tmp/f0.jpg", "/tmp/f1.jpg", "/tmp/f2.jpg"]
    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        return frames
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": True}]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent,
                 monkeypatch, groq=lambda *a, **k: "empty scene")
    assert sent == []                    # nothing sent
    assert state.pending_sd == []        # entry consumed


def test_pending_all_empty_without_live_sends_nothing(monkeypatch):
    # Groq saw nobody in ANY SD frame and no live went out either: sending the middle
    # frame anyway meant a blank photo ping. Live 2026-07-02..06: every such case was a
    # night false positive on a passing car (visually verified against the SD clip), so
    # drop it — the audit log keeps the trace.
    sent = []
    app, state, _fetch, snapshot_for = _pending({}, sent)
    frames = ["/tmp/f0.jpg", "/tmp/f1.jpg", "/tmp/f2.jpg"]
    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        return frames
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent,
                 monkeypatch, groq=lambda *a, **k: "empty scene")
    assert sent == []                    # no blank photo
    assert state.pending_sd == []        # entry consumed, not retried


def test_run_monitor_pass_enqueues_sd_without_live_send_when_empty(monkeypatch):
    # Confirmed person on an sd_snapshot camera with an empty live frame: nothing is
    # pinged now; the SD follow-up is enqueued with live_sent=False so it delivers the
    # real event-time frame (or an event-time fallback) instead of a duplicate empty.
    sent = []
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(img))
    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "empty scene")
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True}]})
    state = daemon.MonitorState()

    class Cam:
        def getEvents(self):
            return [{"start_time": 500, "events_1": 524290, "alarm_type": 2}]

    def snapshot_for(_cfg):
        return lambda cam, ev: "/tmp/live.jpg"

    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c", "face_names": {}}
    daemon.run_monitor_pass(app, {"a": Cam()}, state, now=2000, secrets=secrets,
                            snapshot_for=snapshot_for, time_str=lambda ev: "T")
    assert sent == []                                     # no empty live ping
    assert len(state.pending_sd) == 1
    assert state.pending_sd[0]["camera"] == "a"
    assert state.pending_sd[0]["event"]["start_time"] == 500
    assert state.pending_sd[0]["live_sent"] is False
    assert state.pending_sd[0]["due_at"] == 500 + daemon.sdclip.SD_FRESH_DELAY


def test_snapshot_failed_defer_blocks_near_duplicate_person(monkeypatch):
    # When live RTSP fails, the first confirmed person is handed to SD. That defer must
    # arm the same gate as a send, otherwise a near-identical Tapo event creates another
    # SD job and later sends a duplicate photo.
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True}]})
    state = daemon.MonitorState()

    class Cam:
        def getEvents(self):
            return [
                {"start_time": 500, "events_1": 524290, "alarm_type": 2},
                {"start_time": 501, "events_1": 524290, "alarm_type": 2},
            ]

    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c", "face_names": {}}
    daemon.run_monitor_pass(app, {"a": Cam()}, state, now=2000, secrets=secrets,
                            snapshot_for=lambda _cfg: (lambda cam, ev: None),
                            time_str=lambda ev: "T")

    assert len(state.pending_sd) == 1
    assert state.pending_sd[0]["event"]["start_time"] == 500


def test_defer_due_at_follows_camera_event_end_time(monkeypatch):
    # A long event (camera says 73 s) needs a wider window AND a later due time, or the
    # download window end is still inside pytapo's freshness guard when the fetch fires.
    sent = []
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(img))
    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "empty scene")
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True}]})
    state = daemon.MonitorState()

    class Cam:
        def getEvents(self):
            return [{"start_time": 500, "end_time": 573,
                     "events_1": 524290, "alarm_type": 2}]

    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c", "face_names": {}}
    daemon.run_monitor_pass(app, {"a": Cam()}, state, now=2000, secrets=secrets,
                            snapshot_for=lambda _cfg: (lambda cam, ev: "/tmp/live.jpg"),
                            time_str=lambda ev: "T")
    assert len(state.pending_sd) == 1
    expected_span = daemon.sdclip.event_span(state.pending_sd[0]["event"])
    assert expected_span == daemon.sdclip.SD_SPAN_CAP
    assert state.pending_sd[0]["due_at"] == 500 + daemon.sdclip.fresh_delay(expected_span)


def test_pending_passes_event_span_to_fetch(monkeypatch):
    # The SD fetch must pull the window the camera's event seconds dictate, not a fixed one.
    sent = []
    app, state, _fetch, snapshot_for = _pending({}, sent)
    got = {}

    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        got["span"] = span
        return ["/tmp/sd.jpg"]

    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000, "end_time": 1073},
                         "due_at": 1117, "live_sent": False}]
    _run_pending(app, state, {"a": object()}, 1200, fetch_frames, snapshot_for, sent, monkeypatch)
    assert got["span"] == daemon.sdclip.SD_SPAN_CAP
    assert len(sent) == 1


def test_defer_and_fetch_honor_camera_sd_span_cap(monkeypatch):
    # A camera allowed a wider budget (Pi 4) must size BOTH the due time and the fetch
    # window from its own cap, not the package default.
    sent = []
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(img))
    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "empty scene")
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
                                  "sd_span_cap": 120}]})
    state = daemon.MonitorState()

    class Cam:
        def getEvents(self):
            return [{"start_time": 500, "end_time": 640,
                     "events_1": 524290, "alarm_type": 2}]

    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c", "face_names": {}}
    daemon.run_monitor_pass(app, {"a": Cam()}, state, now=2000, secrets=secrets,
                            snapshot_for=lambda _cfg: (lambda cam, ev: "/tmp/live.jpg"),
                            time_str=lambda ev: "T")
    assert state.pending_sd[0]["due_at"] == 500 + daemon.sdclip.fresh_delay(120)

    got = {}
    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        got["span"] = span
        return ["/tmp/sd.jpg"]
    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "Person")
    daemon.process_pending_sd(app, {"a": Cam()}, state, now=500 + 200, secrets=secrets,
                              snapshot_for=lambda _cfg: (lambda cam, ev: None),
                              time_str=lambda ev: "T", fetch_frames=fetch_frames)
    assert got["span"] == 120


def test_defer_dedups_pending_motion_per_camera():
    # A yard burst fires several empty-motion events in minutes; each deferred one costs
    # a ~2 min SD download, so at most ONE motion follow-up may wait per camera. Person
    # entries are unaffected (they are confirmed and must all deliver).
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
                                  "sd_motion": True,
                                  "detection": {"strict_people": False}}]})
    state = daemon.MonitorState()
    events = [{"start_time": 500, "events_1": 34, "alarm_type": 6},
              {"start_time": 540, "events_1": 34, "alarm_type": 6}]

    class Cam:
        def getEvents(self):
            return events

    import unittest.mock as mock
    with mock.patch.object(daemon.notify, "send_photo"), \
         mock.patch.object(daemon.enrich, "groq_describe", return_value="empty scene"):
        secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c",
                   "face_names": {}}
        daemon.run_monitor_pass(app, {"a": Cam()}, state, now=2000, secrets=secrets,
                                snapshot_for=lambda _cfg: (lambda cam, ev: "/tmp/live.jpg"),
                                time_str=lambda ev: "T")
    motions = [e for e in state.pending_sd if e["etype"] == "motion"]
    assert len(motions) == 1                  # burst deduped to one follow-up


def test_pending_motion_never_sends_blind_fallback(monkeypatch):
    # Motion is UNCONFIRMED: when SD yields no frames there is zero evidence of a
    # subject, so no live-RTSP fallback may fire (that safety net is for camera-
    # confirmed people only).
    sent = []
    calls = []
    app, state, _fetch, _snap = _pending({}, sent)
    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        return []
    def snapshot_for(cfg_):
        def snap(cam, ev):
            calls.append(1)
            return "/tmp/rtsp.jpg"
        return snap
    state.pending_sd = [{"camera": "a", "etype": "motion",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent, monkeypatch)
    assert sent == [] and calls == []         # no blind ping, no wasted grab


def test_pending_motion_with_subject_sends(monkeypatch):
    sent = []
    app, state, _fetch, snapshot_for = _pending({}, sent)
    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        return ["/tmp/f0.jpg"]
    state.pending_sd = [{"camera": "a", "etype": "motion",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent,
                 monkeypatch, groq=lambda *a, **k: "Woman with two children by bicycles")
    assert len(sent) == 1                     # the rescued in-frame photo


def test_pending_scorer_pick_captions_with_frame_sequence(monkeypatch):
    # With a scorer as arbiter, Groq only captions the send. Passing the whole frame
    # sequence (not just the winning frame) lets the caption describe movement and
    # direction across the event instead of one frozen pose.
    sent = []
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
                                  "scorer": {"url": "http://127.0.0.1:1/score",
                                             "threshold": 0.4}}]})
    state = daemon.MonitorState()
    frames = [f"/tmp/f{i}.jpg" for i in range(3)]

    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        return frames

    scores = {"/tmp/f0.jpg": 0.1, "/tmp/f1.jpg": 0.9, "/tmp/f2.jpg": 0.8}
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, img, timeout=10, tiles=1, **kw: {"person": scores[img], "animal": 0.0})
    groq_calls = []
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames,
                 lambda cfg_: (lambda cam, ev: None), sent, monkeypatch,
                 groq=lambda _key, images, **k: groq_calls.append(images) or "Person walks right")
    assert len(sent) == 1
    assert sent[0][0] == "/tmp/f1.jpg"          # scorer's pick is still the photo sent
    assert groq_calls == [frames]               # caption sees the whole sequence, in order


def test_pending_send_marks_open_group_delivered(monkeypatch):
    # The SD follow-up is the alert the burst was waiting for: mark the group delivered
    # so the dedupe guard can suppress a duplicate follow-up for the same passage.
    sent = []
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
                                  "sampler": {"enabled": True, "interval": 30,
                                              "max_frames": 6, "group_gap": 90},
                                  "scorer": {"url": "http://127.0.0.1:1/score",
                                             "threshold": 0.4}}]})
    state = daemon.MonitorState()
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, img, timeout=10, tiles=1, **kw: {"person": 0.9, "animal": 0.0})
    state.groups["a"] = {"camera": "a", "etype": "person", "event": {"start_time": 1000},
                         "started": 1000, "last_event_at": 1010, "frames": 0,
                         "next_due": 10**9, "sent": True, "delivered": False}
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    _run_pending(app, state, {"a": object()}, 1080,
                 lambda cfg_, start, span=None, out_dir=None: ["/tmp/sd.jpg"],
                 lambda cfg_: (lambda cam, ev: None), sent, monkeypatch)
    assert len(sent) == 1
    assert state.groups["a"]["delivered"] is True


def test_pending_raw_mode_sends_sd_frame_without_groq(monkeypatch):
    # enrich.groq=false = raw mode: the SD follow-up must not require Groq to see a
    # subject (blank desc would read as "no subject" and drop everything) — send the
    # first frame directly.
    sent = []
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
                                    "enrich": {"groq": False}}]})
    state = daemon.MonitorState()
    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        return ["/tmp/sd.jpg"]
    def snapshot_for(cfg_):
        return lambda cam, ev: None
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075, "live_sent": False}]
    groq_calls = []
    _run_pending(app, state, {"a": object()}, 1080, fetch_frames, snapshot_for, sent,
                 monkeypatch, groq=lambda *a, **k: groq_calls.append(a) or "empty scene")
    assert len(sent) == 1
    assert sent[0][0] == "/tmp/sd.jpg"
    assert groq_calls == []
    assert state.pending_sd == []


def _two_entry_queue():
    app = cfg.load_config_from_dict({"cameras": [
        {"name": "a", "host": "203.0.113.10", "sd_snapshot": True, "snapshot_source": "sd"},
        {"name": "b", "host": "203.0.113.11", "sd_snapshot": True, "snapshot_source": "sd"}]})
    state = daemon.MonitorState()
    state.pending_sd = [
        {"camera": name, "etype": "person", "event": {"start_time": 1000}, "due_at": 1075,
         "live_sent": False} for name in ("a", "b")]
    return app, state


def test_one_failing_followup_does_not_resend_or_stall_the_others(monkeypatch):
    from tapo_monitor import daemon_sd

    app, state = _two_entry_queue()
    decided = []

    def finish(app_, clients, state_, job, value, error, **kw):
        decided.append(job.entry["camera"])
        if job.entry["camera"] == "b":
            raise RuntimeError("bad entry")
        return False                      # "a" went out: it leaves the queue

    monkeypatch.setattr(daemon_sd, "_finish_sd_followup", finish)
    monkeypatch.setattr(daemon_sd, "_sd_followup_job", lambda *a, **k: [])
    kw = dict(secrets={}, snapshot_for=lambda c: (lambda cam, ev: None), time_str=lambda ev: "T")

    daemon.process_pending_sd(app, {"a": object(), "b": object()}, state, now=1075, **kw)

    # "a" was delivered, so it must not be queued again (that would send it twice); "b"
    # failed and stays queued for another try instead of ending the whole tick.
    assert [e["camera"] for e in state.pending_sd] == ["b"]
    assert state.pending_sd[0]["finish_attempts"] == 1

    daemon.process_pending_sd(app, {"a": object(), "b": object()}, state, now=1076, **kw)
    assert state.pending_sd == []         # a second failure gives the entry up
    assert decided == ["a", "b", "b"]
