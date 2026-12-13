import pytest

from tapo_monitor import config as cfg
from tapo_monitor import daemon
from tests._daemon_helpers import (  # noqa: F401
    _cam,
    _corroboration_app,
    _FakeEventCam,
    _fresh_recall_state,
    _group,
    _keep_app,
    _run_pending,
    _run_sampler,
    _sampler_app,
    patch_daemon,
)


def test_sampler_notes_the_light_when_enabled(monkeypatch):
    sent = []
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10",
                                    "sampler": {"enabled": True, "interval": 30,
                                                "max_frames": 6, "group_gap": 90},
                                    "scorer": {"url": "http://127.0.0.1:1/score",
                                              "threshold": 0.4},
                                    "enrich": {"light_status": True}}]})
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(cap) or True)
    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "Person")
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, img, timeout=10, tiles=1, **kw: {"person": 0.9, "animal": 0.0})
    patch_daemon(monkeypatch, "_safe_unlink", lambda p: None)

    class Cam:
        def getWhitelampStatus(self):
            return {"status": 1}

    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c", "face_names": {}}
    daemon.process_sampler(app, {"a": Cam()}, state, now=1035, secrets=secrets,
                           snapshot_for=lambda c: (lambda cam, ev: "/tmp/f.jpg"),
                           time_str=lambda ev: "T")
    assert len(sent) == 1
    assert "🔦" in sent[0]


def _sd_then_sampler(monkeypatch, *, sd_score, sampler_start=1000, sd_start=1000):
    """An SD follow-up delivers at t=1100, the sampler group is due again at t=1250.

    Returns the photos the sampler tick sent. 150 s later the 120 s wall-clock cooldown
    is over, so only the SD delivery recorded on the group can stop a second message.
    """
    sent = []
    app = _keep_app()
    camera = app.cameras[0]
    state = daemon.MonitorState()
    state.groups["a"] = {
        "camera": "a", "etype": "person", "event": {"start_time": sampler_start},
        "started": sampler_start, "last_event_at": 1240, "frames": 1, "next_due": 1250,
        "sent": False, "delivered": False, "pir_backed": True}
    entry = {"camera": "a", "etype": "person", "event": {"start_time": sd_start},
             "due_at": 0, "live_sent": False}
    state.pending_sd.append(entry)
    job = daemon._SdJob(entry=entry, cfg=camera, out_dir="/nonexistent", span=36,
                        offset=0, full_span=36, scored=True)
    pick = daemon._SdPick(frames=["/card.jpg"], image="/card.jpg", score=sd_score)
    patch_daemon(monkeypatch, "send_alert_photo",
                        lambda *a, **k: sent.append(k["send_path"]) or True)
    patch_daemon(monkeypatch, "_caption_describe", lambda *a, **k: "")
    daemon._finish_sd_followup(app, {}, state, job, pick, None, now=1100.0,
                               secrets={"groq_key": "", "face_names": {}},
                               snapshot_for=None, time_str=lambda _e: "T", night=True)
    assert sent == ["sd"]
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, img, timeout=10, tiles=1, **kw:
                        {"person": 0.9, "animal": 0.0})
    patch_daemon(monkeypatch, "_safe_unlink", lambda p: None)
    daemon.process_sampler(app, {"a": object()}, state, now=1250,
                           secrets={"groq_key": "", "face_names": {}},
                           snapshot_for=lambda c: (lambda cam, ev: "/tmp/f.jpg"),
                           time_str=lambda ev: "T")
    return sent[1:]


def test_sampler_does_not_repeat_a_person_the_sd_follow_up_delivered(monkeypatch):
    # Field bug: SD delivered the person, the still-open sampler group scored a frame
    # past the wall-clock cooldown and sent the same incident again.
    assert _sd_then_sampler(monkeypatch, sd_score=0.8) == []


def test_sampler_still_sends_after_an_sd_photo_of_nobody(monkeypatch):
    # Recall: an SD photo below the person threshold is not this passage's person.
    assert len(_sd_then_sampler(monkeypatch, sd_score=0.2)) == 1


def test_sampler_sends_a_new_incident_after_an_sd_person_delivery(monkeypatch):
    # The SD delivery belongs to an earlier incident (start 400 s before this group).
    assert len(_sd_then_sampler(monkeypatch, sd_score=0.8, sampler_start=1000,
                                sd_start=600)) == 1


def test_sampler_due_group_scores_and_sends(monkeypatch):
    sent = []
    app = _sampler_app()
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    _run_sampler(app, state, 1035, sent, monkeypatch, score=0.9)
    assert len(sent) == 1
    g = state.groups["a"]
    assert g["sent"] is True
    assert g["frames"] == 1
    assert state.last_alert[("a", "motion")] == 1035   # cooldown recorded


def test_sampler_send_records_the_passage_start_for_the_event_gate(monkeypatch):
    # Without the group's camera event the gate cannot tell a late event of the same
    # walk from a new one (wall-clock cooldown alone expires while the camera lags).
    sent = []
    app = _sampler_app()
    state = daemon.MonitorState()
    state.groups["a"] = _group(started=1000)
    _run_sampler(app, state, 1035, sent, monkeypatch, score=0.9)
    assert state.last_event_start[("a", "motion")] == 1000
    assert state.last_event_start[("a", daemon.PERSON_PHOTO)] == 1000


def test_sampler_send_marks_group_delivered(monkeypatch):
    # The sampler's own alert is a real delivery: a later confirmed-but-empty person of
    # the same burst may then skip its duplicate SD follow-up.
    sent = []
    app = _sampler_app()
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    _run_sampler(app, state, 1035, sent, monkeypatch, score=0.9)
    assert state.groups["a"]["delivered"] is True


def test_sampler_failed_delivery_leaves_group_undelivered(monkeypatch):
    sent = []
    app = _sampler_app()
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    _run_sampler(app, state, 1035, sent, monkeypatch, score=0.9, delivered=False)
    assert state.groups["a"].get("delivered") is not True


def test_sampler_failed_delivery_keeps_group_retryable(monkeypatch):
    sent = []
    app = _sampler_app()
    state = daemon.MonitorState()
    state.groups["a"] = _group()

    _run_sampler(app, state, 1035, sent, monkeypatch, score=0.9, delivered=False)
    assert len(sent) == 1
    assert state.groups["a"]["sent"] is False
    assert ("a", "motion") not in state.last_alert


def test_sampler_scene_duplicate_is_suppressed(monkeypatch):
    sent = []
    app = cfg.load_config_from_dict({"cameras": [{
        "name": "a", "host": "203.0.113.10",
        "coordinator": {"group": "overlap-group"},
        "sampler": {"enabled": True, "interval": 30, "max_frames": 6, "group_gap": 90},
        "scorer": {"url": "http://127.0.0.1:1/score", "threshold": 0.4},
    }]})
    state = daemon.MonitorState()
    state.groups["a"] = _group(started=1000)
    state.scene_coordinator.record_delivery(
        "overlap-group", "b", "motion", {"start_time": 1000}, 1000
    )

    _run_sampler(app, state, 1035, sent, monkeypatch, score=0.9)

    assert sent == []
    assert state.groups["a"]["sent"] is True


def test_pending_scene_duplicate_is_suppressed_before_fetch(monkeypatch):
    sent = []
    fetch_calls = []
    app = cfg.load_config_from_dict({"cameras": [{
        "name": "a", "host": "203.0.113.10", "sd_snapshot": True,
        "coordinator": {"group": "overlap-group"},
    }]})
    state = daemon.MonitorState()
    state.pending_sd = [{"camera": "a", "etype": "person",
                         "event": {"start_time": 1000}, "due_at": 1075,
                         "live_sent": False}]
    state.scene_coordinator.record_delivery(
        "overlap-group", "b", "person", {"start_time": 1000}, 1000
    )

    _run_pending(
        app, state, {"a": object()}, 1080,
        lambda *args, **kwargs: fetch_calls.append(True) or ["/tmp/sd.jpg"],
        lambda cfg_: (lambda cam, ev: None), sent, monkeypatch,
    )

    assert sent == []
    assert fetch_calls == []
    assert state.pending_sd == []


def test_loop_step_persists_event_watermark_after_monitor(monkeypatch, tmp_path):
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    state = daemon.MonitorState(health_path=str(tmp_path / "health.json"))
    saved = []
    monkeypatch.setattr(
        daemon.health, "save_state",
        lambda path, current, logger=None: saved.append(daemon.health.snapshot(current)),
    )

    def monitor(*args, **kwargs):
        state.last_seen["a"] = 1234

    daemon.loop_step(
        app,
        {},
        state,
        now=1000,
        secrets={},
        last_control=1000,
        control_interval=60,
        hooks=daemon.LoopHooks(run_control=lambda *a, **k: {}, watchdog=lambda *a, **k: None, monitor=monitor, drain=lambda *a, **k: None, sample=lambda *a, **k: None, guard=lambda *a, **k: None, inspect=lambda *a, **k: None, digest=lambda *a, **k: None))

    assert saved and saved[-1]["last_seen"] == {"a": 1234}


def test_sampler_below_threshold_keeps_sampling(monkeypatch):
    sent = []
    app = _sampler_app()
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    _run_sampler(app, state, 1035, sent, monkeypatch, score=0.1)
    assert sent == []
    g = state.groups["a"]
    assert g["sent"] is False
    assert g["frames"] == 1
    assert g["next_due"] == 1035 + 30


def test_sampler_low_scores_close_motion_group_early(monkeypatch):
    sent = []
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10",
                                  "sampler": {"enabled": True, "interval": 30,
                                              "max_frames": 6, "group_gap": 90,
                                              "low_score_exit": 1, "low_score": 0.15},
                                  "scorer": {"url": "http://127.0.0.1:1/score",
                                             "threshold": 0.4}}]})
    state = daemon.MonitorState()
    state.groups["a"] = _group()

    _run_sampler(app, state, 1035, sent, monkeypatch, score=0.05)

    assert sent == []
    g = state.groups["a"]
    scfg = app.cameras[0].sampler
    assert daemon.sampler.due(g, 1035 + 31, scfg) is False   # closed early
    assert daemon.sampler.expired(g, g["last_event_at"] + 91, scfg) is True


def test_sampler_scorer_down_sends_once(monkeypatch):
    sent = []
    app = _sampler_app()
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    _run_sampler(app, state, 1035, sent, monkeypatch, score=None)
    assert len(sent) == 1                    # passthrough, but bounded:
    assert state.groups["a"]["sent"] is True  # one send per group, not six


def test_sampler_not_due_or_sent_group_untouched(monkeypatch):
    sent = []
    app = _sampler_app()
    state = daemon.MonitorState()
    state.groups["a"] = _group(sent=True)
    _run_sampler(app, state, 1035, sent, monkeypatch)
    assert sent == []
    state.groups["a"] = _group()
    _run_sampler(app, state, 1010, sent, monkeypatch)   # before next_due
    assert sent == []
    assert state.groups["a"]["frames"] == 0


def test_process_sampler_holds_first_marginal_motion(monkeypatch):
    # A single marginal follow-up frame (threshold <= score < motion_send_threshold)
    # must be held for corroboration, not sent.
    sent = []
    app = _sampler_app(threshold=0.3, motion_send=0.6)
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    _run_sampler(app, state, 1035, sent, monkeypatch, score=0.4)
    assert sent == []
    g = state.groups["a"]
    assert g["sent"] is False
    assert g["motion_candidates"] == 1
    assert g["frames"] == 1                    # still sampling


def test_process_sampler_hold_archives_review_frame(monkeypatch):
    reviews = []
    monkeypatch.setattr(daemon.sentlog, "archive_review_if_configured",
                        lambda path, meta, **k: reviews.append(meta))
    sent = []
    app = _sampler_app(threshold=0.3, motion_send=0.6)
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    _run_sampler(app, state, 1035, sent, monkeypatch, score=0.4)
    assert sent == []
    assert len(reviews) == 1 and reviews[0]["verdict"] == "hold"
    assert reviews[0]["incident"] == "a-1000" and reviews[0]["event_start"] == 1000


_real_audit_event = daemon.monitor.audit_event


def _sampler_drop_run(monkeypatch, *, sample):
    """One below-threshold sampler frame; returns (group, audits, drop samples)."""
    audits, samples = [], []
    real_audit = _real_audit_event
    monkeypatch.setattr(daemon.monitor, "audit_event",
                        lambda *a, **k: audits.append((a[3:], k)) or real_audit(*a, **k))
    monkeypatch.setattr(daemon.sentlog, "archive_drop_sample_if_configured",
                        lambda path, meta, **k: samples.append((path, meta)) if sample else None)
    sent = []
    app = _sampler_app(threshold=0.4)
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    _run_sampler(app, state, 1035, sent, monkeypatch, score=0.1)
    assert sent == []
    return state.groups["a"], audits, samples


def test_process_sampler_drop_is_offered_to_the_drop_sample(monkeypatch):
    group, audits, samples = _sampler_drop_run(monkeypatch, sample=True)
    assert samples == [("/tmp/f.jpg", {"camera": "a", "verdict": "drop", "etype": "motion",
                                       "person": 0.1, "animal": 0.0, "incident": "a-1000",
                                       "event_start": 1000, "path": "sampler"})]
    bare_group, bare_audits, _ = _sampler_drop_run(monkeypatch, sample=False)
    assert group == bare_group                # the drop sample decides nothing
    assert audits == bare_audits
    assert (("sampler", "drop"), {"score": 0.1, "threshold": 0.4,
                                  "reason": "below_threshold"}) in [
        ((a[0], a[1]), k) for a, k in audits]


def test_process_sampler_hold_is_not_offered_to_the_drop_sample(monkeypatch):
    monkeypatch.setattr(daemon.sentlog, "archive_review_if_configured", lambda *a, **k: None)
    monkeypatch.setattr(daemon.sentlog, "archive_drop_sample_if_configured",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("sampled")))
    sent = []
    app = _sampler_app(threshold=0.3, motion_send=0.6)
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    _run_sampler(app, state, 1035, sent, monkeypatch, score=0.4)
    assert sent == []


def test_sampler_hold_remembers_archived_frame(monkeypatch):
    # The expiry rescue can only send what it can still find: the group keeps the
    # archived hold frame's path and the time the hold was taken.
    reviews = []
    monkeypatch.setattr(daemon.sentlog, "archive_review_if_configured",
                        lambda path, meta, **k: reviews.append(meta) or "/rl/a_hold_p0.40_x.jpg")
    sent = []
    app = _sampler_app(threshold=0.3, motion_send=0.6)
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    _run_sampler(app, state, 1035, sent, monkeypatch, score=0.4)
    assert sent == []
    g = state.groups["a"]
    assert g["hold_path"] == "/rl/a_hold_p0.40_x.jpg"
    assert g["hold_at"] == 1035
    assert len(reviews) == 1


def test_live_hold_remembers_archived_frame(monkeypatch):
    # The proven loss (p0.62, 2026-08-31 19:57) held on the *live* pass and the follow-up
    # frames only dropped, so the live hold must stamp the group exactly like the sampler.
    from tapo_monitor import monitor as mon
    monkeypatch.setattr(mon.notify, "send_photo", lambda *a, **k: True)
    monkeypatch.setattr(mon.enrich, "groq_describe", lambda *a, **k: "x")
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, img, timeout=10, tiles=1, **kw: {"person": 0.4, "animal": 0.0})
    reviews = []
    monkeypatch.setattr(daemon.sentlog, "archive_review_if_configured",
                        lambda path, meta, **k: reviews.append(meta) or "/rl/a_hold_p0.40_x.jpg")
    app = _corroboration_app(motion_send=0.6)
    state = daemon.MonitorState()
    secrets = {"telegram_token": "t", "telegram_chat": "c", "groq_key": "k", "face_names": {}}
    cam = _FakeEventCam([[{"start_time": 1000, "events_1": 2}]])   # bare non-PIR motion

    daemon.run_monitor_pass(app, {"a": cam}, state, now=1005, secrets=secrets,
                            snapshot_for=lambda c: (lambda cam_, ev: "/tmp/x.jpg"),
                            time_str=lambda e: "t")

    g = state.groups["a"]
    assert g["motion_candidates"] == 1
    assert g["hold_path"] == "/rl/a_hold_p0.40_x.jpg"
    assert g["hold_at"] == 1005
    assert len(reviews) == 1                  # archived once, not once per module


def test_process_sampler_hold_clears_low_score_streak(monkeypatch):
    # A marginal (held) frame is evidence the group is not empty, so it must clear the
    # low-score streak like any other above-low frame — otherwise low/low/hold/low closes
    # a group that is still holding a candidate.
    sent = []
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10",
                                  "sampler": {"enabled": True, "interval": 30,
                                              "max_frames": 6, "group_gap": 90,
                                              "low_score_exit": 2, "low_score": 0.15},
                                  "scorer": {"url": "http://127.0.0.1:1/score",
                                             "threshold": 0.3,
                                             "motion_send_threshold": 0.6}}]})
    state = daemon.MonitorState()
    g = _group()
    g["low_streak"] = 1                       # one low frame short of the early exit
    state.groups["a"] = g
    _run_sampler(app, state, 1035, sent, monkeypatch, score=0.4)   # marginal -> hold
    assert sent == []
    assert g["motion_candidates"] == 1
    assert "low_streak" not in g              # the hold cleared the streak
    assert g.get("early_exit") is None
    assert daemon.sampler.due(g, 1066, app.cameras[0].sampler) is True   # still sampling


def test_process_sampler_sends_second_marginal_motion(monkeypatch):
    sent = []
    app = _sampler_app(threshold=0.3, motion_send=0.6)
    state = daemon.MonitorState()
    g = _group()
    g["motion_candidates"] = 1                 # one candidate already seen
    state.groups["a"] = g
    _run_sampler(app, state, 1035, sent, monkeypatch, score=0.4)
    assert len(sent) == 1                       # corroborated -> send
    assert state.groups["a"]["sent"] is True


def test_process_sampler_pir_group_unaffected_by_corroboration(monkeypatch):
    # PIR-backed motion keeps the legacy immediate path: 0.4 >= threshold -> send.
    sent = []
    app = _sampler_app(threshold=0.3, motion_send=0.6)
    state = daemon.MonitorState()
    g = _group()
    g["pir_backed"] = True
    state.groups["a"] = g
    _run_sampler(app, state, 1035, sent, monkeypatch, score=0.4)
    assert len(sent) == 1
    assert state.groups["a"]["sent"] is True


def test_sampler_expired_group_removed(monkeypatch):
    sent = []
    app = _sampler_app()
    state = daemon.MonitorState()
    state.groups["a"] = _group(sent=True)
    _run_sampler(app, state, 1000 + 10 + 91, sent, monkeypatch)   # past gap
    assert "a" not in state.groups
    assert sent == []


def test_sampler_expired_unconfirmed_hold_audited(monkeypatch, caplog):
    sent = []
    app = _sampler_app(threshold=0.3, motion_send=0.6)
    state = daemon.MonitorState()
    g = _group()
    g["motion_candidates"] = 1
    g["last_hold_score"] = 0.41
    state.groups["a"] = g
    with caplog.at_level("INFO", logger="tapo_monitor.monitor"):
        _run_sampler(app, state, 1000 + 30 * 6 + 91, sent, monkeypatch)  # past window+gap
    assert "a" not in state.groups
    assert sent == []
    assert "action=drop" in caplog.text
    assert "reason=hold_expired" in caplog.text
    assert "score=0.4100" in caplog.text


def test_sampler_expired_group_without_candidates_not_audited(monkeypatch, caplog):
    sent = []
    app = _sampler_app(threshold=0.3, motion_send=0.6)
    state = daemon.MonitorState()
    g = _group()
    state.groups["a"] = g
    with caplog.at_level("INFO", logger="tapo_monitor.monitor"):
        _run_sampler(app, state, 1000 + 30 * 6 + 91, sent, monkeypatch)  # past window+gap
    assert "a" not in state.groups
    assert sent == []
    assert "hold_expired" not in caplog.text


def _scored_group(scored=1, frames=1):
    g = _group(frames=frames)
    g["scored"] = scored
    g["next_due"] = 1030
    return g


def test_sampler_holds_unscored_frame_after_prior_low_scores(monkeypatch, caplog):
    sent = []
    app = _sampler_app()
    state = daemon.MonitorState()
    state.groups["a"] = _scored_group()
    with caplog.at_level("INFO"):
        _run_sampler(app, state, 1035, sent, monkeypatch, score=None)
    assert sent == []
    assert state.groups["a"]["sent"] is False          # group stays open
    assert state.groups["a"]["frames"] == 2            # schedule moved on
    assert "action=scorer_unavailable" in caplog.text
    assert "reason=skipped_prior_low_scores" in caplog.text


def test_sampler_on_error_open_restores_passthrough(monkeypatch):
    sent = []
    app = _sampler_app()
    app.cameras[0].scorer.on_error = "open"
    state = daemon.MonitorState()
    state.groups["a"] = _scored_group()
    _run_sampler(app, state, 1035, sent, monkeypatch, score=None)
    assert len(sent) == 1


def test_sampler_last_frame_fails_open_even_after_low_scores(monkeypatch):
    sent = []
    app = _sampler_app()
    state = daemon.MonitorState()
    state.groups["a"] = _scored_group(frames=5)         # this grab is frame 6 of 6
    _run_sampler(app, state, 1035, sent, monkeypatch, score=None)
    assert len(sent) == 1


def test_sampler_unscored_send_is_marked_degraded(monkeypatch, caplog):
    sent = []
    app = _sampler_app()
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    with caplog.at_level("INFO"):
        _run_sampler(app, state, 1035, sent, monkeypatch, score=None)
    assert "(unverified)" in sent[0][1]
    assert "reason=scorer_unavailable" in caplog.text
    assert "degraded=true" in caplog.text


def test_sampler_counts_scored_frames_and_names_late_frame_time(monkeypatch):
    sent = []
    app = _sampler_app()
    state = daemon.MonitorState()
    g = _group()
    g["next_due"] = 1030
    state.groups["a"] = g
    _run_sampler(app, state, 1200, sent, monkeypatch, score=0.9)
    assert g["scored"] == 1
    assert " · frame " in sent[0][1]
    assert "(unverified)" not in sent[0][1]


def test_sampler_logs_a_frame_that_runs_late(monkeypatch, caplog):
    app = _sampler_app()
    state = daemon.MonitorState()
    g = _group()
    g["next_due"] = 1000
    state.groups["a"] = g
    with caplog.at_level("INFO"):
        _run_sampler(app, state, 1038, [], monkeypatch, score=0.9)
    assert "sampler a frame 1 late by 38 s" in caplog.text


def test_sampler_is_silent_when_a_frame_runs_on_time(monkeypatch, caplog):
    app = _sampler_app()
    state = daemon.MonitorState()
    g = _group()
    g["next_due"] = 1000
    state.groups["a"] = g
    with caplog.at_level("INFO"):
        _run_sampler(app, state, 1008, [], monkeypatch, score=0.9)
    assert "late by" not in caplog.text


def test_sampler_grabs_without_a_control_client(monkeypatch):
    sent = []
    app = _sampler_app()
    state = daemon.MonitorState()
    state.groups["a"] = _group()
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(cap) or True)
    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "Person")
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, img, timeout=10, tiles=1, **kw: {"person": 0.9, "animal": 0.0})
    patch_daemon(monkeypatch, "_safe_unlink", lambda p: None)
    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c", "face_names": {}}
    daemon.process_sampler(app, {}, state, now=1035, secrets=secrets,
                           snapshot_for=lambda c: (lambda cam, ev: "/tmp/f.jpg"),
                           time_str=lambda ev: "T")
    assert len(sent) == 1


def test_plan_expects_ir_night_vision_unless_configured_otherwise():
    from datetime import datetime
    inside, outside = datetime(2026, 1, 1, 3, 4), datetime(2026, 1, 1, 23, 1)
    # No light_trigger and no night_vision: plain IR is the intended mode.
    assert daemon.plan_camera(_cam(), True, False, inside).night_vision_expect == "inf_night_vision"
    # Firmware light_trigger: the planned mode follows its window.
    firmware = _cam(light_trigger={"window": "00:30-04:30", "mode": "firmware"})
    assert daemon.plan_camera(firmware, True, False, inside).night_vision_expect == "md_night_vision"
    assert daemon.plan_camera(firmware, True, False, outside).night_vision_expect == "inf_night_vision"
    # Explicit settings are exceptions: nothing is expected, so nothing can drift.
    assert daemon.plan_camera(_cam(night_vision="auto"), True, False, inside).night_vision_expect is None
    assert daemon.plan_camera(_cam(night_vision="ir"), True, False, inside).night_vision_expect is None
    assert daemon.plan_camera(
        _cam(light_trigger="00:30-04:30"), True, False, inside).night_vision_expect is None


def _light_entry(mode, lamp, rest=0):
    return {"snapshot": {"groups": {"light": {
        "night_vision_mode": {"state": "available", "value": {
            "image": {"switch": {"night_vision_mode": mode}}}},
        "whitelamp_status": {"state": "available", "value": {
            "status": lamp, "rest_time": rest}}}}}}


def test_record_light_states_writes_transitions_to_the_ledger_and_survives_errors():
    from types import SimpleNamespace

    class Ledger:
        def __init__(self):
            self.rows = []

        def record_state_change(self, **row):
            self.rows.append(row)

    ledger_ = Ledger()
    state = SimpleNamespace(event_ledger=ledger_)
    daemon._record_light_states(state, "cam", _light_entry("inf_night_vision", 0),
                                _light_entry("inf_night_vision", 1, 60), 100.0)
    assert [(r["camera"], r["key"], r["value"]) for r in ledger_.rows] == [
        ("cam", "whitelamp_status", 1)]
    assert ledger_.rows[0]["rest_time"] == 60
    # No ledger, a first observation or a broken ledger never raise.
    daemon._record_light_states(SimpleNamespace(event_ledger=None), "cam", None,
                                _light_entry("a", 0), 1.0)

    class Broken:
        def record_state_change(self, **row):
            raise OSError("disk")

    daemon._record_light_states(SimpleNamespace(event_ledger=Broken()), "cam",
                                _light_entry("a", 0), _light_entry("b", 1), 1.0)


def test_lamp_veto_is_read_only_and_follows_the_hold(monkeypatch):
    from tapo_monitor import config as cfgmod
    from tapo_monitor import daemon, weather
    daemon._LAMP_WET.clear()
    app = cfgmod.load_config_from_dict({
        "location": {"lat": 50.0, "lon": 15.0, "tz": "Europe/Prague"},
        "cameras": [{"name": "a", "host": "203.0.113.10",
                     "weather": {"clear_delay": 600},
                     "light_trigger": {"window": "00:30-04:30", "weather": "veto"}},
                    {"name": "b", "host": "203.0.113.11",
                     "light_trigger": {"window": "00:30-04:30"}}]})

    def no_fetch(*a, **k):
        raise AssertionError("the event path must not fetch the weather")
    monkeypatch.setattr(weather, "is_raining_now", no_fetch)
    assert daemon._lamp_veto(app, app.cameras[1], 1000) is None
    assert daemon._lamp_veto(app, app.cameras[0], 1000)() is None       # nothing seen yet
    daemon._LAMP_WET["a"] = weather.WetHold()
    daemon._LAMP_WET["a"].update(1000, True, 600)
    assert daemon._lamp_veto(app, app.cameras[0], 1300)() == "rain, snow or fog"
    assert daemon._lamp_veto(app, app.cameras[0], 1700)() is None


def test_control_pass_feeds_the_lamp_hold_from_the_weather():
    from tapo_monitor import config as cfgmod
    from tapo_monitor import daemon
    daemon._LAMP_WET.clear()
    app = cfgmod.load_config_from_dict({
        "location": {"lat": 50.0, "lon": 15.0, "tz": "Europe/Prague"},
        "cameras": [{"name": "a", "host": "203.0.113.10",
                     "light_trigger": {"window": "00:30-04:30", "weather": "veto"}}]})
    calls = []

    def raining(now, *, threshold, poll_interval):
        calls.append(now)
        return True
    daemon.run_once(app, now=5000, connect=lambda cfg: (None, "offline"),
                    is_night=lambda: True, is_raining=raining)
    assert calls and daemon._LAMP_WET["a"].held(5100, 1800)


def test_lamp_veto_daylight_blocks_the_lamp_between_sunrise_and_sunset():
    from datetime import datetime, timezone

    from tapo_monitor import config as cfgmod
    from tapo_monitor import daemon
    app = cfgmod.load_config_from_dict({
        "location": {"lat": 50.0, "lon": 15.0, "tz": "Europe/Prague"},
        "cameras": [{"name": "a", "host": "203.0.113.10",
                     "light_trigger": {"enabled": True, "daylight": "veto", "types": ["person"]}},
                    {"name": "b", "host": "203.0.113.11",
                     "light_trigger": {"types": ["person"], "enabled": True}}]})
    noon = datetime(2026, 11, 22, 11, 0, tzinfo=timezone.utc).timestamp()
    midnight = datetime(2026, 11, 22, 23, 30, tzinfo=timezone.utc).timestamp()
    assert daemon._lamp_veto(app, app.cameras[0], noon)() == "daylight"
    assert daemon._lamp_veto(app, app.cameras[0], midnight)() is None
    assert daemon._lamp_veto(app, app.cameras[1], noon) is None     # opt-in only


def test_light_trigger_daylight_rejects_firmware_mode_and_unknown_values():
    import pytest

    from tapo_monitor import config as cfgmod
    for bad in ({"daylight": "veto", "mode": "firmware", "window": "22:00-05:00"},
                {"daylight": "sometimes"}):
        with pytest.raises(cfgmod.ConfigError):
            cfgmod.load_config_from_dict({"cameras": [
                {"name": "a", "host": "203.0.113.10", "light_trigger": bad}]})


def _run_outage(monkeypatch, **camera):
    app = cfg.load_config_from_dict(
        {"cameras": [{"name": "a", "host": "203.0.113.10", **camera}]})
    sent = []
    monkeypatch.setattr(
        daemon.notify, "send_text", lambda tok, chat, msg: sent.append(msg) or True)
    state = daemon.MonitorState()
    secrets = {"telegram_token": "t", "telegram_chat": "c"}
    daemon._watchdog_pass(app, {"a": object()}, state, now=0, secrets=secrets)
    daemon._watchdog_pass(app, {}, state, now=3600, secrets=secrets)
    daemon._watchdog_pass(app, {}, state, now=4500, secrets=secrets)
    daemon._watchdog_pass(app, {"a": object()}, state, now=5400, secrets=secrets)
    return sent, state


def test_outage_notices_off_sends_nothing_but_still_tracks_the_outage(monkeypatch, caplog):
    # An external watch (a VPS pinging every site) owns the "unreachable" message, so a
    # site-wide link failure is one notice there rather than one per camera here.
    with caplog.at_level("INFO", logger="tapo_monitor.daemon"):
        sent, state = _run_outage(monkeypatch, outage_notices=False)
    assert sent == []
    assert "not announced" in caplog.text
    assert "a" not in state.recovery_pending      # nothing is owed once it is back
    assert "a" not in state.fail_since


def test_outage_notices_default_on_and_must_be_a_bool(monkeypatch):
    sent, _ = _run_outage(monkeypatch)
    assert len(sent) == 2
    with pytest.raises(cfg.ConfigError, match="outage_notices"):
        cfg.load_config_from_dict(
            {"cameras": [{"name": "a", "host": "203.0.113.10", "outage_notices": "no"}]})


def test_default_snapshot_passes_keyframes_only_from_the_camera_config(monkeypatch):
    # The alert photo of a Reolink must skip to a keyframe (a mid-GOP join gives a gray frame).
    seen = []
    monkeypatch.setattr(daemon.snapshot, "capture_rtsp",
                        lambda url, **kw: seen.append(kw.get("keyframes_only")) or "/tmp/s.jpg")
    for flag in (True, False):
        daemon._default_snapshot(_cam(host="192.0.2.50", rtsp_keyframes_only=flag))(
            object(), {"start_time": 1})
    assert seen == [True, False]
