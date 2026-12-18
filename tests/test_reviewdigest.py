import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tapo_monitor import reviewdigest, sentlog


def _local_ts(year, month, day, hour, minute, second=0):
    return time.mktime((year, month, day, hour, minute, second, 0, 0, -1))


def _write_entry(review_dir, name, ts, camera, person, body=b"\xff\xd8JPG"):
    os.makedirs(review_dir, exist_ok=True)
    with open(os.path.join(review_dir, name), "wb") as f:
        f.write(body)
    record = {"ts": ts, "file": name, "camera": camera, "verdict": "hold",
              "etype": "motion", "person": person, "animal": 0.0}
    with open(os.path.join(review_dir, sentlog.INDEX_NAME), "a", encoding="utf-8") as idx:
        idx.write(json.dumps(record) + "\n")


# ── env parsing ──────────────────────────────────────────────────────────────

def test_digest_time_parses_hh_mm():
    assert reviewdigest.digest_time_from_env({"TAPO_REVIEW_DIGEST_TIME": "20:45"}) == (20, 45)


def test_digest_time_missing_or_garbage_is_off():
    assert reviewdigest.digest_time_from_env({}) is None
    assert reviewdigest.digest_time_from_env({"TAPO_REVIEW_DIGEST_TIME": ""}) is None
    assert reviewdigest.digest_time_from_env({"TAPO_REVIEW_DIGEST_TIME": "later"}) is None
    assert reviewdigest.digest_time_from_env({"TAPO_REVIEW_DIGEST_TIME": "25:00"}) is None


def test_max_photos_default_and_override():
    assert reviewdigest.max_photos_from_env({}) == reviewdigest.DEFAULT_MAX_PHOTOS
    assert reviewdigest.max_photos_from_env({"TAPO_REVIEW_DIGEST_MAX_PHOTOS": "2"}) == 2
    assert reviewdigest.max_photos_from_env(
        {"TAPO_REVIEW_DIGEST_MAX_PHOTOS": "junk"}) == reviewdigest.DEFAULT_MAX_PHOTOS


def test_expected_fingerprint_strips_and_is_off_when_unset():
    assert reviewdigest.expected_fingerprint_from_env(
        {"TAPO_EXPECTED_FINGERPRINT": " abc123def456 \n"}) == "abc123def456"
    assert reviewdigest.expected_fingerprint_from_env({}) is None
    assert reviewdigest.expected_fingerprint_from_env(
        {"TAPO_EXPECTED_FINGERPRINT": "   "}) is None


# ── due / sent-state ─────────────────────────────────────────────────────────

def test_due_only_after_configured_time():
    before = _local_ts(2026, 8, 13, 20, 44)
    after = _local_ts(2026, 8, 13, 20, 45)
    assert reviewdigest.due(before, (20, 45), None) is False
    assert reviewdigest.due(after, (20, 45), None) is True


def test_due_not_twice_the_same_day():
    now = _local_ts(2026, 8, 13, 21, 0)
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    assert reviewdigest.due(now, (20, 45), today) is False
    assert reviewdigest.due(now, (20, 45), "2026-08-12") is True


def test_mark_sent_roundtrip(tmp_path):
    review_dir = str(tmp_path)
    now = _local_ts(2026, 8, 13, 21, 0)
    assert reviewdigest.last_sent_day(review_dir) is None
    reviewdigest.mark_sent(review_dir, now)
    assert reviewdigest.last_sent_day(review_dir) == "2026-08-13"


# ── collecting entries ───────────────────────────────────────────────────────

def test_collect_keeps_last_window_only(tmp_path):
    review_dir = str(tmp_path)
    now = _local_ts(2026, 8, 13, 21, 0)
    _write_entry(review_dir, "old.jpg", now - 90000, "front", 0.31)
    _write_entry(review_dir, "new.jpg", now - 3600, "front", 0.64)
    entries = reviewdigest.collect(review_dir, now)
    assert [e["file"] for e in entries] == ["new.jpg"]


def test_collect_skips_garbage_lines_and_missing_index(tmp_path):
    review_dir = str(tmp_path)
    now = _local_ts(2026, 8, 13, 21, 0)
    assert reviewdigest.collect(review_dir, now) == []
    _write_entry(review_dir, "a.jpg", now - 60, "front", 0.59)
    with open(os.path.join(review_dir, sentlog.INDEX_NAME), "a", encoding="utf-8") as idx:
        idx.write("not json\n")
        idx.write(json.dumps({"file": "no-ts.jpg"}) + "\n")
    entries = reviewdigest.collect(review_dir, now)
    assert [e["file"] for e in entries] == ["a.jpg"]


# ── summary + photo selection ────────────────────────────────────────────────

def test_summary_counts_per_camera_with_max_score():
    entries = [
        {"ts": 1.0, "file": "a.jpg", "camera": "front", "person": 0.64},
        {"ts": 2.0, "file": "b.jpg", "camera": "front", "person": 0.59},
        {"ts": 3.0, "file": "c.jpg", "camera": "yard", "person": 0.55},
    ]
    text = reviewdigest.build_summary(entries)
    assert "3 suppressed frame(s)" in text
    assert "front: 2 (max p0.64)" in text
    assert "yard: 1 (max p0.55)" in text


def test_summary_when_quiet_says_so():
    text = reviewdigest.build_summary([])
    assert "no suppressed frames" in text


def test_summary_breaks_out_shadow_verdict():
    entries = [
        {"ts": 1.0, "file": "a.jpg", "camera": "front", "person": 0.64},
        {"ts": 2.0, "file": "b.jpg", "camera": "front", "person": 0.81,
         "verdict": "shadow"},
    ]
    text = reviewdigest.build_summary(entries)
    assert "1 suppressed frame(s)" in text            # holds counted without shadow
    assert "shadow: 1 miss candidate(s)" in text
    assert "front: 1 (max p0.81)" in text


def test_pick_photos_highest_scores_capped_existing_only(tmp_path):
    review_dir = str(tmp_path)
    now = _local_ts(2026, 8, 13, 21, 0)
    _write_entry(review_dir, "low.jpg", now - 300, "front", 0.31)
    _write_entry(review_dir, "top.jpg", now - 200, "front", 0.64)
    _write_entry(review_dir, "mid.jpg", now - 100, "yard", 0.55)
    entries = reviewdigest.collect(review_dir, now)
    entries.append({"ts": now, "file": "gone.jpg", "camera": "front", "person": 0.99})
    picked = reviewdigest.pick_photos(entries, review_dir, limit=2)
    assert [e["file"] for e in picked] == ["top.jpg", "mid.jpg"]


def _sampled_drop(name, camera, person):
    return {"ts": 4.0, "file": name, "camera": camera, "person": person,
            "verdict": "drop", "etype": "motion", "path": "sampler", "sample_rate": 0.05}


def test_summary_counts_the_drop_sample_apart_from_suppressed_frames():
    # A random share of empty frames is labelling material, not suppressed alerts: it
    # must neither inflate the suppressed count nor take over a camera's max score.
    entries = [
        {"ts": 1.0, "file": "a.jpg", "camera": "front", "person": 0.64, "verdict": "hold"},
        {"ts": 2.0, "file": "hub.jpg", "camera": "front", "person": 0.12, "verdict": "drop"},
        _sampled_drop("s1.jpg", "front", 0.03),
        _sampled_drop("s2.jpg", "yard", 0.29),
    ]
    text = reviewdigest.build_summary(entries)
    assert "2 suppressed frame(s)" in text            # the hold and the hub drop, as before
    assert "front: 2 (max p0.64)" in text
    assert "yard" not in text
    assert text.endswith("drop sample: 2 below-threshold frame(s) kept for labelling")


def test_summary_with_only_the_drop_sample_still_says_nothing_was_suppressed():
    text = reviewdigest.build_summary([_sampled_drop("s1.jpg", "front", 0.03)])
    assert text.splitlines() == [
        "\U0001f4cb Review digest: no suppressed frames in the last 24h",
        "drop sample: 1 below-threshold frame(s) kept for labelling"]


def test_pick_photos_never_sends_the_drop_sample(tmp_path):
    review_dir = str(tmp_path)
    for name in ("s1.jpg", "hold.jpg"):
        (tmp_path / name).write_bytes(b"\xff\xd8JPG")
    entries = [_sampled_drop("s1.jpg", "front", 0.29),
               {"ts": 1.0, "file": "hold.jpg", "camera": "front", "person": 0.2,
                "verdict": "hold"}]
    picked = reviewdigest.pick_photos(entries, review_dir, limit=4)
    assert [e["file"] for e in picked] == ["hold.jpg"]


# ── photo captions ───────────────────────────────────────────────────────────

def test_photo_caption_shadow_prefers_event_ts_over_scan_ts():
    scan_ts = _local_ts(2026, 8, 13, 3, 0)
    event_ts = _local_ts(2026, 8, 13, 13, 45)
    caption = reviewdigest.photo_caption({
        "verdict": "shadow", "camera": "front", "person": 0.81,
        "ts": scan_ts, "event_ts": event_ts})
    assert "13:45" in caption
    assert "03:0" not in caption


def test_photo_caption_hold_without_event_ts_uses_ts_as_before():
    ts = _local_ts(2026, 8, 13, 20, 45)
    caption = reviewdigest.photo_caption({
        "verdict": "hold", "camera": "front", "person": 0.42, "ts": ts})
    assert caption == "hold front p0.42 20:45"


# ── orchestration ────────────────────────────────────────────────────────────

def _env(tmp_path, hhmm="20:45"):
    return {"TAPO_REVIEW_LOG_DIR": str(tmp_path), "TAPO_REVIEW_DIGEST_TIME": hhmm}


def test_run_if_due_off_without_config(tmp_path):
    sent = []
    assert reviewdigest.run_if_due(
        env={}, now=_local_ts(2026, 8, 13, 21, 0),
        send_text=lambda t: sent.append(t) or True,
        send_photo=lambda p, c: True) is False
    assert sent == []


def test_run_if_due_sends_text_and_capped_photos_once(tmp_path):
    review_dir = str(tmp_path)
    now = _local_ts(2026, 8, 13, 21, 0)
    for i, score in enumerate((0.64, 0.59, 0.55, 0.41, 0.33)):
        _write_entry(review_dir, f"e{i}.jpg", now - 60 * (i + 1), "front", score)
    texts, photos = [], []
    env = dict(_env(tmp_path), TAPO_REVIEW_DIGEST_MAX_PHOTOS="3")

    assert reviewdigest.run_if_due(
        env=env, now=now,
        send_text=lambda t: texts.append(t) or True,
        send_photo=lambda p, c: photos.append((p, c)) or True) is True
    assert len(texts) == 1
    assert "5 suppressed frame(s)" in texts[0]
    assert len(photos) == 3
    assert photos[0][0] == os.path.join(review_dir, "e0.jpg")
    assert "p0.64" in photos[0][1]

    # Same day again: already sent, nothing more goes out.
    assert reviewdigest.run_if_due(
        env=env, now=now + 600,
        send_text=lambda t: texts.append(t) or True,
        send_photo=lambda p, c: photos.append((p, c)) or True) is False
    assert len(texts) == 1 and len(photos) == 3


def test_run_if_due_log_only_sends_nothing_but_marks_the_day(tmp_path, caplog):
    review_dir = str(tmp_path)
    now = _local_ts(2026, 8, 13, 21, 0)
    _write_entry(review_dir, "e0.jpg", now - 60, "front", 0.64)
    texts, photos = [], []
    env = dict(_env(tmp_path), TAPO_REVIEW_DIGEST_LOG_ONLY="1")

    def run(at):
        return reviewdigest.run_if_due(
            env=env, now=at,
            send_text=lambda t: texts.append(t) or True,
            send_photo=lambda p, c: photos.append((p, c)) or True)

    with caplog.at_level("INFO", logger=reviewdigest.log.name):
        assert run(now) is True
    assert texts == [] and photos == []
    assert "1 suppressed frame(s)" in caplog.text
    assert run(now + 600) is False


def test_run_if_due_logs_the_full_digest_text(tmp_path, caplog):
    # The message went only to Telegram, so reading what a host said meant asking the owner
    # to paste it. The journal now carries the same text.
    review_dir = str(tmp_path)
    now = _local_ts(2026, 8, 13, 21, 0)
    _write_entry(review_dir, "e0.jpg", now - 60, "front", 0.64)
    texts = []
    with caplog.at_level("INFO", logger="tapo_monitor.reviewdigest"):
        assert reviewdigest.run_if_due(
            env=_env(tmp_path), now=now,
            send_text=lambda t: texts.append(t) or True,
            send_photo=lambda p, c: True) is True
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert texts[0] in logged


def test_run_if_due_includes_the_fleet_health_and_alert_sections(tmp_path):
    # The point of the whole feature: one message a day that says the fleet is alive, not
    # only what it suppressed. Silence used to be the only "all good" signal there was.
    review_dir = str(tmp_path / "review")
    sent_dir = str(tmp_path / "sent")
    os.makedirs(review_dir)
    os.makedirs(sent_dir)
    now = _local_ts(2026, 8, 13, 21, 0)
    _write_entry(review_dir, "e0.jpg", now - 60, "front", 0.64)
    with open(os.path.join(sent_dir, "index.jsonl"), "w", encoding="utf-8") as f:
        f.write(json.dumps({"ts": now - 300, "file": "s.jpg", "camera": "front",
                            "delivered": True}) + "\n")
    env = {"TAPO_REVIEW_DIGEST_TIME": "20:45",
           sentlog.ENV_REVIEW_DIR: review_dir,
           sentlog.ENV_DIR: sent_dir}
    texts = []

    assert reviewdigest.run_if_due(
        env=env, now=now,
        send_text=lambda t: texts.append(t) or True,
        send_photo=lambda p, c: True,
        health={"cameras": {"front": {"reachable": True, "events": True}},
                "tick": {"ok": True}, "scorer": {"ok": True, "requests": 10, "failed": 0,
                                                 "p95": 0.4},
                "recorder": None, "repairs": {}}) is True

    assert len(texts) == 1
    assert "Fleet OK" in texts[0]
    assert "1 sent" in texts[0]
    assert "suppressed frame(s)" in texts[0]


def test_run_if_due_indents_alerts_under_the_fleet_header(tmp_path):
    review_dir = str(tmp_path / "review")
    sent_dir = str(tmp_path / "sent")
    os.makedirs(review_dir)
    os.makedirs(sent_dir)
    now = _local_ts(2026, 8, 13, 21, 0)
    with open(os.path.join(sent_dir, "index.jsonl"), "w", encoding="utf-8") as f:
        f.write(json.dumps({"ts": now - 300, "file": "s.jpg", "camera": "front",
                            "delivered": True}) + "\n")
    env = {"TAPO_REVIEW_DIGEST_TIME": "20:45",
           sentlog.ENV_REVIEW_DIR: review_dir, sentlog.ENV_DIR: sent_dir}
    texts = []

    reviewdigest.run_if_due(
        env=env, now=now, send_text=lambda t: texts.append(t) or True,
        send_photo=lambda p, c: True,
        health={"cameras": {"front": {"reachable": True, "events": True}},
                "tick": {"ok": True}, "scorer": None, "recorder": None, "repairs": {}})

    assert "\n   alerts 24h: 1 sent" in texts[0]


def test_run_if_due_without_health_keeps_the_old_message(tmp_path):
    review_dir = str(tmp_path)
    now = _local_ts(2026, 8, 13, 21, 0)
    _write_entry(review_dir, "e0.jpg", now - 60, "front", 0.64)
    texts = []

    assert reviewdigest.run_if_due(
        env=_env(tmp_path), now=now,
        send_text=lambda t: texts.append(t) or True,
        send_photo=lambda p, c: True) is True

    assert "Fleet" not in texts[0]


def test_run_if_due_says_when_a_digest_went_out(tmp_path, caplog):
    # Only failures were logged, so a delivered digest left no trace in the journal at all
    # and the only evidence it still worked was the .digest-sent stamp. A telemetry channel
    # that is silent when healthy cannot be distinguished from one that died.
    review_dir = str(tmp_path)
    now = _local_ts(2026, 8, 13, 21, 0)
    _write_entry(review_dir, "e0.jpg", now - 60, "front", 0.64)

    with caplog.at_level("INFO", logger="tapo_monitor.reviewdigest"):
        assert reviewdigest.run_if_due(
            env=_env(tmp_path), now=now,
            send_text=lambda t: True,
            send_photo=lambda p, c: True) is True

    assert any("digest" in message for message in caplog.messages)


def test_run_if_due_failed_text_send_retries_next_tick(tmp_path):
    now = _local_ts(2026, 8, 13, 21, 0)
    _write_entry(str(tmp_path), "a.jpg", now - 60, "front", 0.59)
    assert reviewdigest.run_if_due(
        env=_env(tmp_path), now=now,
        send_text=lambda t: False, send_photo=lambda p, c: True) is False
    sent = []
    assert reviewdigest.run_if_due(
        env=_env(tmp_path), now=now + 4,
        send_text=lambda t: sent.append(t) or True,
        send_photo=lambda p, c: True) is True
    assert len(sent) == 1


def test_run_if_due_never_raises(tmp_path):
    now = _local_ts(2026, 8, 13, 21, 0)
    _write_entry(str(tmp_path), "a.jpg", now - 60, "front", 0.59)

    def boom(_t):
        raise RuntimeError("telegram exploded")

    assert reviewdigest.run_if_due(
        env=_env(tmp_path), now=now,
        send_text=boom, send_photo=lambda p, c: True) is False


# ── shadow-scan context line ─────────────────────────────────────────────────

def test_scan_context_line_absent_fresh_and_stale(tmp_path):
    now = _local_ts(2026, 8, 13, 20, 45)
    review = str(tmp_path)
    assert reviewdigest.scan_context_line(review, now) is None
    summary = {"date": "2026-08-12", "generated_at": now - 3600,
               "cameras": {"front": {"segments": 96, "frames_scored": 700,
                                      "observations": 3, "matched": 2,
                                      "shadow_only": 1}}}
    with open(os.path.join(review, ".shadow-scan.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f)
    line = reviewdigest.scan_context_line(review, now)
    assert "2026-08-12" in line and "96 segments" in line
    assert "2 matched" in line and "1 candidate(s)" in line
    summary["generated_at"] = now - 40 * 3600
    with open(os.path.join(review, ".shadow-scan.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f)
    assert reviewdigest.scan_context_line(review, now) == "shadow scan: no recent run"


def test_run_if_due_appends_scan_context(tmp_path):
    now = _local_ts(2026, 8, 13, 21, 0)
    _write_entry(str(tmp_path), "a.jpg", now - 60, "front", 0.59)
    with open(os.path.join(str(tmp_path), ".shadow-scan.json"), "w",
              encoding="utf-8") as f:
        json.dump({"date": "2026-08-12", "generated_at": now - 3600,
                   "cameras": {}}, f)
    texts = []
    assert reviewdigest.run_if_due(
        env=_env(tmp_path), now=now,
        send_text=lambda t: texts.append(t) or True,
        send_photo=lambda p, c: True) is True
    assert "shadow scan 2026-08-12" in texts[0]


def test_fleet_lines_reports_ok_and_names_what_it_checked():
    # The whole point of a positive heartbeat: it has to say which subsystems it actually
    # verified, so "OK" cannot be read as covering something nobody looked at.
    lines = reviewdigest.fleet_lines({
        "cameras": {"front": {"reachable": True, "events": True},
                    "yard": {"reachable": True, "events": True}},
        "tick": {"ok": True},
        "scorer": {"ok": True, "requests": 4180, "failed": 0, "p95": 0.73},
        "recorder": {"status": "ok", "age_s": 47.0},
        "repairs": {},
    })
    text = "\n".join(lines)
    assert text.startswith("\U0001f49a Fleet OK")
    assert "front" in text and "yard" in text
    assert "4180" in text and "0 failed" in text
    assert "47s" in text


def test_fleet_lines_report_motion_refusals_and_restart_carry_over_as_detail():
    lines = reviewdigest.fleet_lines({
        "cameras": {"front": {"reachable": True, "events": True}},
        "tick": {"ok": True}, "scorer": None, "recorder": None, "repairs": {},
        "motion_refusals": {"front": {"schedule:hold": 12, "pan_limit:hold": 3}},
        "runtime_restored": {"pending_hub": 1, "pending_sd": 2, "cooldowns": 4},
    })
    text = "\n".join(lines)
    assert text.startswith("\U0001f49a Fleet OK")        # information, not a failure
    assert "motor moves held since start: front pan_limit:hold 3\u00d7, schedule:hold 12\u00d7" in text
    assert "restart carried 1 hub retry, 2 SD follow-up(s), 4 cooldown(s)" in text


def test_fleet_lines_stay_quiet_without_refusals_or_carry_over():
    lines = reviewdigest.fleet_lines({
        "cameras": {"front": {"reachable": True, "events": True}},
        "tick": {"ok": True}, "scorer": None, "recorder": None, "repairs": {},
        "motion_refusals": {"front": {}},
        "runtime_restored": {"pending_hub": 0, "pending_sd": 0, "cooldowns": 0},
    })
    text = "\n".join(lines)
    assert "held" not in text and "restart carried" not in text


def test_fleet_lines_never_says_ok_when_a_camera_is_unreachable():
    lines = reviewdigest.fleet_lines({
        "cameras": {"front": {"reachable": False, "events": True},
                    "yard": {"reachable": True, "events": True}},
        "tick": {"ok": True},
        "scorer": None, "recorder": None, "repairs": {},
    })
    text = "\n".join(lines)
    assert "Fleet OK" not in text
    assert "front" in text and "unreachable" in text


def test_fleet_lines_distinguishes_not_yet_checked_from_unreachable():
    # Before the first control pass a camera's reachability is simply unknown. Calling
    # that "unreachable" cries wolf; hiding it lets "Fleet OK" imply a camera nobody
    # looked at is fine. It has to be named as unchecked.
    lines = reviewdigest.fleet_lines({
        "cameras": {"front": {"reachable": True, "events": True},
                    "yard": {"reachable": None, "events": None}},
        "tick": {"ok": True}, "scorer": None, "recorder": None, "repairs": {},
    })
    text = "\n".join(lines)
    assert "unreachable" not in text
    assert "yard" in text
    assert "not checked" in text


def test_fleet_lines_never_says_ok_when_the_scorer_is_down():
    lines = reviewdigest.fleet_lines({
        "cameras": {"front": {"reachable": True, "events": True}},
        "tick": {"ok": True},
        "scorer": {"ok": False, "error": "ConnectionRefused"},
        "recorder": None, "repairs": {},
    })
    text = "\n".join(lines)
    assert "Fleet OK" not in text
    assert "scorer" in text


def test_fleet_lines_stays_silent_about_subsystems_it_could_not_check():
    # A host with no recorder must not get a recorder line at all, the same way the
    # shadow-scan line is omitted there. Claiming nothing beats claiming "ok".
    lines = reviewdigest.fleet_lines({
        "cameras": {"front": {"reachable": True, "events": True}},
        "tick": {"ok": True}, "scorer": None, "recorder": None, "repairs": {},
    })
    text = "\n".join(lines)
    assert "recorder" not in text
    assert "scorer" not in text
    assert text.startswith("\U0001f49a Fleet OK")


def test_fleet_lines_flags_clock_skew():
    lines = reviewdigest.fleet_lines({
        "cameras": {"front": {"reachable": True, "events": True, "clock_skew": True},
                    "yard": {"reachable": True, "events": True, "clock_skew": False}},
        "tick": {"ok": True}, "scorer": None, "recorder": None, "repairs": {},
    })
    text = "\n".join(lines)
    assert "Fleet OK" not in text
    assert "front" in text and "clock skew" in text


def test_fleet_lines_reports_a_camera_refusing_its_self_heal():
    lines = reviewdigest.fleet_lines({
        "cameras": {"front": {"reachable": True, "events": True}},
        "tick": {"ok": True}, "scorer": None, "recorder": None,
        "repairs": {"person_detection": 12},
    })
    text = "\n".join(lines)
    assert "Fleet OK" not in text
    assert "person_detection" in text and "12" in text


def test_fleet_lines_reports_a_stalled_daemon():
    lines = reviewdigest.fleet_lines({
        "cameras": {"front": {"reachable": True, "events": True}},
        "tick": {"ok": False, "stalled_for": 900.0},
        "scorer": None, "recorder": None, "repairs": {},
    })
    text = "\n".join(lines)
    assert "Fleet OK" not in text
    assert "tick" in text or "stalled" in text


def test_fleet_lines_reports_the_running_package_fingerprint():
    # Which code a host runs has twice been established only by manual inventory, after
    # the drift had already cost something. The digest is the one message the fleet sends
    # every day, so it is where the running fingerprint belongs. Without an expectation
    # the line is informational and must not touch the OK headline.
    lines = reviewdigest.fleet_lines({
        "cameras": {"front": {"reachable": True, "events": True}},
        "tick": {"ok": True}, "scorer": None, "recorder": None, "repairs": {},
        "package": {"running": "abc123def456", "expected": None},
    })
    text = "\n".join(lines)
    assert text.startswith("\U0001f49a Fleet OK")
    assert "package abc123def456" in text


def test_fleet_lines_fails_the_check_on_fingerprint_drift():
    # An expectation that is set and missed is a failed check like any other: it takes
    # the OK headline away and the drift line names running vs expected.
    lines = reviewdigest.fleet_lines({
        "cameras": {"front": {"reachable": True, "events": True}},
        "tick": {"ok": True}, "scorer": None, "recorder": None, "repairs": {},
        "package": {"running": "abc123def456", "expected": "987fedcba654"},
    })
    text = "\n".join(lines)
    assert "Fleet OK" not in text
    assert "abc123def456" in lines[0]
    assert "987fedcba654" in lines[0]
    assert "expected" in lines[0]


def test_fleet_lines_compares_fingerprints_case_insensitively():
    lines = reviewdigest.fleet_lines({
        "cameras": {"front": {"reachable": True, "events": True}},
        "tick": {"ok": True}, "scorer": None, "recorder": None, "repairs": {},
        "package": {"running": "abc123def456", "expected": "ABC123DEF456"},
    })
    assert lines[0].startswith("\U0001f49a Fleet OK")


def test_fleet_lines_stays_silent_about_an_unknown_fingerprint():
    # Same rule as the recorder and the scorer: a fingerprint nobody computed gets no
    # line, because an invented one would be vouched for by the OK headline.
    lines = reviewdigest.fleet_lines({
        "cameras": {"front": {"reachable": True, "events": True}},
        "tick": {"ok": True}, "scorer": None, "recorder": None, "repairs": {},
        "package": None,
    })
    assert "package" not in "\n".join(lines)


def test_alert_lines_counts_what_actually_went_out(tmp_path):
    # "Alerts sent" has to come from the sent log, not from a counter that a restart
    # resets: the index is the only durable record of what reached the phone.
    sent = str(tmp_path)
    now = _local_ts(2026, 8, 13, 20, 45)
    rows = [
        {"ts": now - 60, "file": "a.jpg", "camera": "front", "delivered": True},
        {"ts": now - 120, "file": "b.jpg", "camera": "front", "delivered": True},
        {"ts": now - 180, "file": "c.jpg", "camera": "yard", "delivered": False},
        {"ts": now - 40 * 3600, "file": "old.jpg", "camera": "front", "delivered": True},
    ]
    with open(os.path.join(sent, "index.jsonl"), "w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row) + "\n")

    lines = reviewdigest.alert_lines(sent, now)
    text = "\n".join(lines)
    assert "2 sent" in text              # the 40h-old one is outside the window
    assert "front 2" in text
    assert "1 undelivered" in text       # a refused send is not a sent alert


def test_alert_lines_without_a_sent_log_is_silent(tmp_path):
    assert reviewdigest.alert_lines(str(tmp_path), 1000.0) == []
    assert reviewdigest.alert_lines(None, 1000.0) == []


def test_scan_context_line_says_when_the_scan_skipped_part_of_the_day(tmp_path):
    # A scan that ran out of decode budget reports the same segment total as a complete
    # one, so the digest read as full coverage while a camera had 74 % of its day
    # unscanned (2026-08-25). The skipped count is the whole point of the summary flag.
    now = _local_ts(2026, 8, 13, 20, 45)
    review = str(tmp_path)
    summary = {"date": "2026-08-12", "generated_at": now - 3600,
               "extract_exhausted": True,
               "cameras": {
                   "front": {"segments": 96, "frames_scored": 700, "observations": 3,
                             "matched": 2, "shadow_only": 1, "segments_skipped": 0},
                   "yard": {"segments": 96, "frames_scored": 99, "observations": 1,
                            "matched": 1, "shadow_only": 0, "segments_skipped": 71}}}
    with open(os.path.join(review, ".shadow-scan.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f)

    line = reviewdigest.scan_context_line(review, now)
    assert "121 of 192 segments" in line     # covered, not merely present
    assert "71 skipped" in line


def test_scan_context_line_complete_run_does_not_mention_skipping(tmp_path):
    now = _local_ts(2026, 8, 13, 20, 45)
    review = str(tmp_path)
    summary = {"date": "2026-08-12", "generated_at": now - 3600,
               "cameras": {"front": {"segments": 96, "frames_scored": 700,
                                     "observations": 3, "matched": 2,
                                     "shadow_only": 1, "segments_skipped": 0}}}
    with open(os.path.join(review, ".shadow-scan.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f)

    line = reviewdigest.scan_context_line(review, now)
    assert "96 of 96 segments" in line
    assert "skipped" not in line


def test_scan_context_line_malformed_cameras_returns_none(tmp_path):
    now = _local_ts(2026, 8, 13, 20, 45)
    review = str(tmp_path)
    summary = {"date": "2026-08-12", "generated_at": now - 3600,
               "cameras": ["not", "a", "dict"]}
    with open(os.path.join(review, ".shadow-scan.json"), "w", encoding="utf-8") as f:
        json.dump(summary, f)
    assert reviewdigest.scan_context_line(review, now) is None


def test_run_if_due_delivers_digest_despite_malformed_scan_summary(tmp_path):
    now = _local_ts(2026, 8, 13, 21, 0)
    _write_entry(str(tmp_path), "a.jpg", now - 60, "front", 0.59)
    with open(os.path.join(str(tmp_path), ".shadow-scan.json"), "w",
              encoding="utf-8") as f:
        json.dump({"date": "2026-08-12", "generated_at": now - 3600,
                   "cameras": ["not", "a", "dict"]}, f)
    texts = []
    assert reviewdigest.run_if_due(
        env=_env(tmp_path), now=now,
        send_text=lambda t: texts.append(t) or True,
        send_photo=lambda p, c: True) is True
    assert len(texts) == 1
    assert "1 suppressed frame(s)" in texts[0]


def test_scan_context_names_camera_without_data(tmp_path):
    summary = {"generated_at": 1000, "date": "2026-08-12", "aborted": False,
               "cameras": {"front": {"segments": 0, "frames_scored": 0},
                           "back": {"segments": 96, "frames_scored": 400}}}
    (tmp_path / ".shadow-scan.json").write_text(json.dumps(summary))
    line = reviewdigest.scan_context_line(str(tmp_path), 1000)
    assert "missing data: front" in line


def test_scan_context_reports_degraded_extraction(tmp_path):
    summary = {"generated_at": 1000, "date": "2026-08-12", "aborted": True,
               "cameras": {"front": {"segments": 96, "frames_scored": 400,
                                     "coverage": "degraded", "segments_degraded": 7,
                                     "extraction_timeouts": 7}}}
    (tmp_path / ".shadow-scan.json").write_text(json.dumps(summary))
    line = reviewdigest.scan_context_line(str(tmp_path), 1000)
    assert "incomplete coverage: front" in line
    assert "7 degraded segment(s), 7 extraction timeout(s)" in line
    assert "aborted" in line


def test_fleet_lines_scorer_failure_noise_is_not_degraded():
    base = {"cameras": {"a": {"reachable": True, "events": True}}}
    quiet = reviewdigest.fleet_lines({**base, "scorer": {
        "ok": True, "requests": 190815, "failed": 11, "p95": 1.87}})
    assert quiet[0].startswith("\U0001f49a") and "0.006%" in quiet[1]
    loud = reviewdigest.fleet_lines({**base, "scorer": {
        "ok": True, "requests": 100, "failed": 5, "p95": 1.0}})
    assert loud[0].startswith("\U0001f7e0")


def test_scorer_daily_delta():
    s = {"ok": True, "requests": 1000, "failed": 12, "p95": 1.0}
    out = reviewdigest.scorer_daily_delta(s, (900, 10))
    assert (out["requests"], out["failed"], out["window"]) == (100, 2, "24h")
    assert reviewdigest.scorer_daily_delta(s, None) is s
    assert reviewdigest.scorer_daily_delta(s, (5000, 10)) is s  # counters reset


def test_scorer_baseline_older_than_a_day_and_a_half_is_not_used(tmp_path):
    # A baseline kept through a multi-day scorer outage must not be shown as "24h".
    path = tmp_path / reviewdigest.SCORER_BASELINE_NAME
    path.write_text('{"requests": 100, "failed": 1}')
    assert reviewdigest._scorer_baseline(str(tmp_path)) == (100, 1)
    old = time.time() - 3 * 86400
    os.utime(path, (old, old))
    assert reviewdigest._scorer_baseline(str(tmp_path)) is None


def _fleet_with_logs(logs):
    return reviewdigest.fleet_lines({
        "cameras": {"front": {"reachable": True, "events": True}},
        "tick": {"ok": True}, "scorer": None, "recorder": None, "repairs": {},
        "logs": logs})


def test_fleet_lines_report_log_sizes_and_free_space_as_detail():
    lines = _fleet_with_logs({
        "dirs": [{"name": "sent", "mb": 12.34, "files": 140, "complete": True},
                 {"name": "review", "mb": 85.0, "files": 50000, "complete": False}],
        "free_mb": 20480.4, "floor_mb": 1024})
    assert lines[0].startswith("\U0001f49a Fleet OK")
    assert ("   logs sent 12.3 MB / 140 files, review 85.0 MB / 50000+ files, "
            "20480 MB free") in lines


def test_fleet_lines_mark_a_low_disk_without_failing_the_check():
    lines = _fleet_with_logs({"dirs": [{"name": "review", "mb": 1.0, "files": 3}],
                              "free_mb": 512.0, "floor_mb": 1024})
    assert lines[0].startswith("\U0001f49a Fleet OK")   # the daemon's warning pages, not this
    assert "   logs review 1.0 MB / 3 files, 512 MB free (below the 1024 MB floor)" in lines
    disabled = _fleet_with_logs({"dirs": [], "free_mb": 512.0, "floor_mb": 0})
    assert "   logs 512 MB free" in disabled
    assert not any("logs" in line for line in _fleet_with_logs(None))


def test_run_if_due_measures_the_logs_for_the_fleet_block(tmp_path):
    review_dir = str(tmp_path / "review")
    os.makedirs(review_dir)
    now = _local_ts(2026, 8, 13, 21, 0)
    _write_entry(review_dir, "e0.jpg", now - 60, "front", 0.64)
    texts = []
    reviewdigest.run_if_due(
        env={"TAPO_REVIEW_DIGEST_TIME": "20:45", sentlog.ENV_REVIEW_DIR: review_dir},
        now=now, send_text=lambda t: texts.append(t) or True, send_photo=lambda p, c: True,
        health={"cameras": {"front": {"reachable": True, "events": True}},
                "tick": {"ok": True}, "scorer": None, "recorder": None, "repairs": {}})
    line = next(x for x in texts[0].splitlines() if x.startswith("   logs review "))
    assert " MB free" in line


def test_fleet_lines_report_hub_cameras_by_hub_answer_and_last_event():
    lines = reviewdigest.fleet_lines({
        "cameras": {"gate": {"reachable": True, "events": True, "hub": True,
                             "hub_age": 180, "last_event_age": 2 * 86400},
                    "yard": {"reachable": True, "events": True, "hub": True,
                             "hub_age": 60, "last_event_age": None}},
        "tick": {"ok": True}, "scorer": None, "recorder": None, "repairs": {},
    })
    text = "\n".join(lines)
    assert text.startswith("\U0001f49a Fleet OK")
    assert "not checked" not in text
    assert "hub last answered gate 3m ago, yard 1m ago" in text
    assert "last hub event: gate 2d ago, yard none since start" in text


def test_fleet_lines_flag_a_hub_that_stopped_answering():
    lines = reviewdigest.fleet_lines({
        "cameras": {"gate": {"reachable": False, "events": False, "hub": True,
                             "hub_age": 7200, "last_event_age": None}},
        "tick": {"ok": True}, "scorer": None, "recorder": None, "repairs": {},
    })
    text = "\n".join(lines)
    assert "Fleet OK" not in text
    assert "gate unreachable (hub last answered 2h ago)" in text


def test_fleet_lines_name_a_hub_that_never_answered_since_start():
    lines = reviewdigest.fleet_lines({
        "cameras": {"gate": {"reachable": None, "events": None, "hub": True}},
        "tick": {"ok": True}, "scorer": None, "recorder": None, "repairs": {},
    })
    text = "\n".join(lines)
    assert "not checked yet: gate (hub has not answered since start)" in text


def _control_snapshot(control, repairs=None):
    return {"cameras": {"front": {"reachable": True, "events": True,
                                   "control_health": control}},
            "repairs": repairs or {}}


def test_recovered_control_keeps_historic_refusals_out_of_degraded_headline():
    health = _control_snapshot({"status": "ok", "drift": 0, "age_s": 20,
                                "max_age_s": 600}, {"person_detection": 1})
    lines = reviewdigest.fleet_lines(health)
    assert "Fleet OK" in lines[0]
    assert "self-heal refused since start: person_detection 1×" in "\n".join(lines)


def test_current_control_failure_is_degraded_without_refusal_counter():
    lines = reviewdigest.fleet_lines(_control_snapshot(
        {"status": "ok", "drift": 1, "age_s": 20, "max_age_s": 600}))
    assert "Fleet degraded" in lines[0]
    assert "front control drift" in lines[0]


def test_missing_or_stale_control_never_claims_fleet_ok():
    for control in (None, {}, {"status": "ok", "drift": 0, "age_s": 601,
                              "max_age_s": 600}):
        lines = reviewdigest.fleet_lines(_control_snapshot(control))
        assert "Fleet unknown" in lines[0]
        assert "Fleet OK" not in lines[0]


def test_legacy_refusals_are_history_with_unknown_current_control():
    lines = reviewdigest.fleet_lines({
        "cameras": {"front": {"reachable": True}}, "repairs": {"person_detection": 1}})
    assert "Fleet unknown" in lines[0]
    assert "since start" in "\n".join(lines)


def _network_summary(now=1000):
    return {"at": now, "window_hours": 24, "targets": [{
        "name": "camera", "probes": 10, "probe_errors": 1, "sent": 45,
        "received": 40, "loss_pct": 11.1, "avg_ms": 20, "p95_ms": 80,
        "jitter_ms": 9, "coverage_pct": 1.4, "measurement_age_s": 30,
        "worst_hour": {"at": 0, "probes": 4, "loss_pct": 25}}]}


def test_network_digest_exposes_coverage_loss_and_worst_partial_hour(tmp_path):
    path = tmp_path / "summary.json"
    path.write_text(json.dumps(_network_summary()))
    text = "\n".join(reviewdigest.network_context_lines(1030, path=path))
    assert "ICMP 24h camera" in text
    assert "40/45" in text and "11.1%" in text
    assert "coverage 1.4%" in text and "10 probes" in text
    assert "worst UTC hour 25.0% / 4 probes" in text
    assert "1 probe errors" in text


def test_network_digest_stale_and_invalid_cache_are_unknown(tmp_path):
    path = tmp_path / "summary.json"
    path.write_text(json.dumps(_network_summary()))
    assert "stale" in " ".join(reviewdigest.network_context_lines(2000, path=path))
    path.write_text('{"at": NaN}')
    assert "unavailable" in " ".join(reviewdigest.network_context_lines(1030, path=path))
    path.write_text("x" * (256 * 1024 + 1))
    assert "unavailable" in " ".join(reviewdigest.network_context_lines(1030, path=path))
    assert reviewdigest.network_context_lines(1030, path=tmp_path / "absent") == []


def test_network_digest_does_not_treat_errors_as_packet_loss(tmp_path):
    data = _network_summary()
    data["targets"][0].update(sent=0, received=0, loss_pct=None,
                              avg_ms=None, p95_ms=None, jitter_ms=None,
                              worst_hour=None, measurement_age_s=None)
    path = tmp_path / "summary.json"
    path.write_text(json.dumps(data))
    text = " ".join(reviewdigest.network_context_lines(1030, path=path))
    assert "loss unknown" in text
    assert "100.0%" not in text


def test_fresh_control_error_and_drift_are_current_degradation():
    for status, drift in (("failed", 0), ("unknown", 1)):
        lines = reviewdigest.fleet_lines(_control_snapshot({
            "status": status, "drift": drift, "age_s": 10, "max_age_s": 600}))
        assert "Fleet degraded" in lines[0]


def test_network_digest_fresh_cache_does_not_hide_stale_measurements(tmp_path):
    data = _network_summary()
    data["targets"][0]["measurement_age_s"] = 700
    path = tmp_path / "summary.json"
    path.write_text(json.dumps(data))
    assert "last measurement stale" in " ".join(
        reviewdigest.network_context_lines(1030, path=path))


def test_network_digest_limits_text_and_rejects_invalid_counters(tmp_path):
    path = tmp_path / "summary.json"
    data = _network_summary()
    data["targets"] *= 16
    path.write_text(json.dumps(data))
    lines = reviewdigest.network_context_lines(1030, path=path)
    assert len("\n".join(lines)) < 1900
    assert "omitted" in lines[-1]
    data["targets"][0]["received"] = 100
    path.write_text(json.dumps(data))
    assert "unavailable" in " ".join(reviewdigest.network_context_lines(1030, path=path))


def test_run_if_due_renders_cached_icmp_under_current_health(tmp_path, monkeypatch):
    now = _local_ts(2026, 8, 13, 21, 0)
    cache = tmp_path / "network.json"
    cache.write_text(json.dumps(_network_summary(now)))
    reader = reviewdigest.network_context_lines
    calls = []
    def cached(at):
        calls.append(at)
        return reader(at, path=cache)
    monkeypatch.setattr(reviewdigest, "network_context_lines", cached)
    review = tmp_path / "review"
    review.mkdir()
    texts = []
    assert reviewdigest.run_if_due(
        env={"TAPO_REVIEW_DIGEST_TIME": "20:45", sentlog.ENV_REVIEW_DIR: str(review)},
        now=now, send_text=lambda text: texts.append(text) or True,
        send_photo=lambda *args: True,
        health=_control_snapshot({"status": "ok", "drift": 0, "age_s": 10,
                                  "max_age_s": 600}))
    assert calls == [now]
    assert "Fleet OK" in texts[0]
    assert "   ICMP 24h camera: loss 11.1%" in texts[0]


def test_run_if_due_uses_configured_gateway_cache(tmp_path):
    now = _local_ts(2026, 8, 13, 21, 0)
    cache = tmp_path / 'gateway-summary.json'
    cache.write_text(json.dumps(_network_summary(now)))
    review = tmp_path / 'review'
    review.mkdir()
    texts = []
    assert reviewdigest.run_if_due(
        env={'TAPO_REVIEW_DIGEST_TIME': '20:45', sentlog.ENV_REVIEW_DIR: str(review),
             'TAPO_NETWORK_SUMMARY_FILE': str(cache)},
        now=now, send_text=lambda text: texts.append(text) or True,
        send_photo=lambda *args: True)
    assert 'ICMP 24h camera: loss 11.1%' in texts[0]


def test_ledger_digest_reports_sizes_without_changing_health():
    lines = reviewdigest.fleet_lines({
        "cameras": {"front": {"reachable": True, "events": True}},
        "tick": {"ok": True}, "ledger_storage": {
            "db": {"status": "present", "bytes": 2 * 1024 * 1024, "files": 1},
            "wal": {"status": "present", "bytes": 1024 * 1024, "files": 1}}})
    assert lines[0].startswith("💚 Fleet OK")
    assert "   ledger DB 2.0 MB / 1 file, WAL 1.0 MB / 1 file" in lines
    assert reviewdigest.ledger_usage_line(None) is None
    assert reviewdigest.ledger_usage_line({
        "db": {"status": "missing", "bytes": None, "files": 0},
        "wal": {"status": "unreadable", "bytes": None, "files": None}
    }) == "ledger DB missing, WAL unreadable"


def test_digest_reads_ledger_only_when_due_and_uses_actual_enabled_path(tmp_path, monkeypatch):
    review_dir = tmp_path / "review"
    review_dir.mkdir()
    now = _local_ts(2026, 8, 13, 21, 0)
    path = tmp_path / "custom.sqlite3"
    path.write_bytes(b"d" * 1024 * 1024)
    reads = []
    original = reviewdigest.ledger.storage_usage

    def read(at):
        reads.append(at)
        return original(at)

    monkeypatch.setattr(reviewdigest.ledger, "storage_usage", read)
    env = {"TAPO_REVIEW_DIGEST_TIME": "20:45", sentlog.ENV_REVIEW_DIR: str(review_dir),
           "TAPO_LEDGER_FILE": str(tmp_path / "unused.sqlite3")}
    texts = []
    kwargs = dict(env=env, send_text=lambda t: texts.append(t) or True,
                  send_photo=lambda p, c: True, ledger_path=path,
                  health={"cameras": {"front": {"reachable": True, "events": True}},
                          "tick": {"ok": True}})
    assert reviewdigest.run_if_due(now=now, **kwargs)
    assert "ledger DB 1.0 MB / 1 file, WAL absent" in texts[0]
    assert reads == [path]
    assert not (tmp_path / "unused.sqlite3").exists()
    assert not reviewdigest.run_if_due(now=now + 60, **kwargs)
    assert reads == [path]


def test_radio_digest_is_host_specific_and_preserves_icmp_on_invalid_radio(tmp_path):
    path = tmp_path / 'summary.json'
    data = _network_summary(1000)
    data['measurement_origin'] = 'gateway'
    data['host_radio'] = {'at': 1000, 'status': 'available', 'interfaces': [
        {'interface': 'wlan0', 'signal_dbm': -55, 'bitrate_mbps': 130,
         'power_save': True, 'delta_interval_s': 120,
         'counter_deltas': {'tx_retries': 2, 'tx_excessive_retries': 1},
         'ssid': 'never-display-this'}]}
    path.write_text(json.dumps(data))
    text = '\n'.join(reviewdigest.network_context_lines(1030, path=path))
    assert 'Wi-Fi gateway wlan0: signal -55dBm, link 130Mb/s, power save on' in text
    assert 'retries +2, excessive retries +1 over 120s' in text
    assert 'never-display-this' not in text
    assert 'ICMP 24h camera: loss 11.1%' in text
    data['host_radio']['interfaces'] = 'invalid'
    path.write_text(json.dumps(data))
    text = '\n'.join(reviewdigest.network_context_lines(1030, path=path))
    assert 'ICMP 24h camera: loss 11.1%' in text
    assert 'Wi-Fi gateway: observation unavailable' in text


def test_radio_digest_labels_stale_unsupported_and_unknown_fields():
    assert reviewdigest.radio_context_lines(None, 1000) == []
    assert reviewdigest.radio_context_lines({'at': 0}, 1000) == ['Wi-Fi watcher host: stale observation']
    assert reviewdigest.radio_context_lines({'at': 1000, 'interfaces': [], 'status': 'unavailable'}, 1000) == ['Wi-Fi watcher host: unavailable']
    text = ' '.join(reviewdigest.radio_context_lines(
        {'at': 1000, 'interfaces': [{'interface': 'wlan0', 'signal_dbm': -256,
                                    'power_save': None}]}, 1030))
    assert 'signal unknown, link unknown, power save unknown' in text


def test_problems_only_digest_suppresses_healthy_summary_and_photos(tmp_path):
    now = _local_ts(2026, 8, 13, 21, 0)
    _write_entry(str(tmp_path), 'hold.jpg', now - 60, 'front', 0.6)
    env = dict(_env(tmp_path), TAPO_REVIEW_DIGEST_PROBLEMS_ONLY='1')
    texts, photos = [], []
    result = reviewdigest.run_if_due(
        env=env, now=now, health={'cameras': {'front': {'reachable': True, 'events': True}},
                                 'scorer': {'ok': True, 'requests': 100, 'failed': 0}},
        send_text=lambda t: texts.append(t) or True,
        send_photo=lambda p, c: photos.append(p) or True)
    assert result is False
    assert texts == photos == []
    assert reviewdigest.last_sent_day(str(tmp_path)) == time.strftime('%Y-%m-%d', time.localtime(now))
    assert reviewdigest._scorer_baseline(str(tmp_path)) == (100, 0)


def test_problems_only_digest_keeps_faults_unknown_health_and_delivery_retry(tmp_path):
    now = _local_ts(2026, 8, 13, 21, 0)
    env = dict(_env(tmp_path), TAPO_REVIEW_DIGEST_PROBLEMS_ONLY='1')
    for health in (None, {'cameras': {'front': {'reachable': False, 'events': False}}},
                   {'cameras': {'front': {'reachable': True, 'control_health': None}}}):
        texts = []
        assert reviewdigest.run_if_due(
            env=env, now=now, health=health, send_text=lambda t, texts=texts: texts.append(t) or False,
            send_photo=lambda p, c: True) is False
        assert len(texts) == 1
        assert reviewdigest.last_sent_day(str(tmp_path)) is None
    texts = []
    assert reviewdigest.run_if_due(
        env=env, now=now, health={'cameras': {'front': {'reachable': False}}},
        send_text=lambda t: texts.append(t) or True, send_photo=lambda p, c: True) is True
    assert 'Fleet degraded' in texts[0]


@pytest.mark.parametrize('reason, healthy, expected', [
    ('pose_unavailable', True, 'endstop hold after position loss'),
    ('pose_unavailable', False, 'endstop hold after position loss'),
    ('starting', False, 'endstop position unverified'),
])
def test_safety_position_failures_remain_degraded_instead_of_becoming_control_drift(reason, healthy, expected):
    control = {'status': 'ok', 'drift': 0, 'age_s': 20, 'max_age_s': 600,
               'tracking_inhibition': {'active': True, 'reason': reason, 'healthy': healthy}}
    lines = reviewdigest.fleet_lines(_control_snapshot(control))
    assert 'Fleet degraded' in lines[0] and expected in lines[0]
    assert 'control drift' not in '\n'.join(lines)


def test_normal_boundary_safety_hold_is_information_and_other_drift_remains_degraded():
    control = {'status': 'ok', 'drift': 0, 'age_s': 20, 'max_age_s': 600,
               'tracking_inhibition': {'active': True, 'reason': 'boundary', 'healthy': True}}
    lines = reviewdigest.fleet_lines(_control_snapshot(control))
    assert 'Fleet OK' in lines[0]
    assert 'endstop safety hold (boundary)' in '\n'.join(lines)
    control['drift'] = 1
    assert 'control drift' in reviewdigest.fleet_lines(_control_snapshot(control))[0]


def test_degraded_layer_without_drift_names_its_cause_not_control_drift():
    control = {'status': 'degraded', 'drift': 0, 'causes': ['storage'],
               'age_s': 20, 'max_age_s': 600}
    lines = reviewdigest.fleet_lines(_control_snapshot(control))
    assert 'Fleet degraded' in lines[0] and 'front degraded (storage)' in lines[0]
    assert 'control drift' not in '\n'.join(lines)
