import json
import os

from tapo_monitor import config as cfg
from tapo_monitor import daemon, runtime_state
from tests._daemon_helpers import (  # noqa: F401
    HUB_CAMS,
    _cam,
    _clip,
    _clip_frames,
    _CountingNotify,
    _FakeHub,
    _frames,
    _fresh_recall_state,
    _hub_app,
    _hub_fail_once,
    _hub_for,
    _hub_secrets,
    _scores,
)


def test_hubpoll_first_pass_arms_the_cursor_without_replaying_history(monkeypatch, tmp_path):
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app()
    hub = _FakeHub(clips=[[_clip(500)]])
    state = daemon.MonitorState()

    daemon.run_hubpoll_pass(app, {}, state, now=1000, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))

    assert counter.photos == 0          # a day of old clips must not arrive at startup
    assert state.hub_cursor["gate"] == 1000
    assert hub.searches == []


def test_hubpoll_sends_one_alert_per_fresh_clip(monkeypatch, tmp_path):
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app()
    hub = _FakeHub(clips=[[_clip(1100), _clip(1200)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000

    daemon.run_hubpoll_pass(app, {}, state, now=1300, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))

    assert counter.photos == 2
    assert hub.searches == [("DEV1", "AABBCCDDEEFF", 1000, 1300)]
    assert state.hub_cursor["gate"] == 1200


def test_hubpoll_captions_the_clip_time_not_the_send_time(monkeypatch, tmp_path):
    captions = []
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda token, chat, path, caption, **k: captions.append(caption) or True)
    app = _hub_app()
    hub = _FakeHub(clips=[[_clip(1100)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000

    daemon.run_hubpoll_pass(app, {}, state, now=9999, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            time_str=lambda clip: f"clip@{int(clip['start_time'])}",
                            clip_frame_for=_clip_frames(tmp_path))

    assert captions and "clip@1100" in captions[0]


def test_hubpoll_caption_names_the_camera_only_when_asked(monkeypatch, tmp_path):
    captions = []
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda token, chat, path, caption, **k: captions.append(caption) or True)
    for opt_in in (False, True):
        app = _hub_app(caption_camera=True) if opt_in else _hub_app()
        hub = _FakeHub(clips=[[_clip(1100)]])
        state = daemon.MonitorState()
        state.hub_cursor["gate"] = 1000
        daemon.run_hubpoll_pass(app, {}, state, now=1300, secrets=_hub_secrets(),
                                hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                                time_str=lambda clip: "T",
                                clip_frame_for=_clip_frames(tmp_path))
    assert captions[0].startswith("👁 T")
    assert captions[1].startswith("👁 gate · T")


def test_hubpoll_does_not_reprocess_a_clip_it_already_sent(monkeypatch, tmp_path):
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app()
    # The hub answers the same clip again on the next poll; the cursor must exclude it.
    hub = _FakeHub(clips=[[_clip(1100)], [_clip(1100)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000

    daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))
    daemon.run_hubpoll_pass(app, {}, state, now=1400, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))

    assert counter.photos == 1
    assert hub.searches[1][2] == 1100        # second poll starts at the advanced cursor


def test_hubpoll_honours_the_poll_interval(monkeypatch, tmp_path):
    monkeypatch.setattr(daemon.notify, "send_photo", lambda *a, **k: True)
    app = _hub_app(hub_poll_interval=60)
    hub = _FakeHub(clips=[[], []])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000

    daemon.run_hubpoll_pass(app, {}, state, now=1100, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))
    daemon.run_hubpoll_pass(app, {}, state, now=1130, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))
    assert len(hub.searches) == 1            # 30s < 60s: the hub is left alone
    daemon.run_hubpoll_pass(app, {}, state, now=1161, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))
    assert len(hub.searches) == 2


def test_hubpoll_drops_a_frame_below_the_scorer_threshold(monkeypatch, tmp_path):
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app(scorer={"url": "http://scorer/score", "threshold": 0.5})
    hub = _FakeHub(clips=[[_clip(1100)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000

    daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path), score_for=_scores(0.2))

    assert counter.photos == 0
    assert state.hub_cursor["gate"] == 1100


def test_hubpoll_sends_a_frame_above_the_scorer_threshold(monkeypatch, tmp_path):
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app(scorer={"url": "http://scorer/score", "threshold": 0.5})
    hub = _FakeHub(clips=[[_clip(1100)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000

    daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path), score_for=_scores(0.9))
    assert counter.photos == 1


def test_hubpoll_passes_a_frame_through_when_the_scorer_is_unavailable(monkeypatch, tmp_path):
    # A scorer outage must not silence the site: the same passthrough the other paths use.
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app(scorer={"url": "http://scorer/score", "threshold": 0.5})
    hub = _FakeHub(clips=[[_clip(1100)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000

    daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path), score_for=_scores(None))
    assert counter.photos == 1


def test_hubpoll_cooldown_rate_limits_a_burst(monkeypatch, tmp_path):
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app(cooldown=120)
    hub = _FakeHub(clips=[[_clip(1100), _clip(1130)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000

    daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))
    assert counter.photos == 1
    assert state.hub_cursor["gate"] == 1130   # both clips consumed, one delivered


def test_hubpoll_resolves_the_camera_addressing_once(monkeypatch, tmp_path):
    monkeypatch.setattr(daemon.notify, "send_photo", lambda *a, **k: True)
    app = _hub_app()
    hub = _FakeHub(clips=[[], []])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000

    daemon.run_hubpoll_pass(app, {}, state, now=1100, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))
    daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))

    assert hub.list_calls == 1                 # cached: the hub is asked once, not per tick
    assert state.hub_devices["gate"]["device_id"] == "DEV1"


def test_hubpoll_disables_a_camera_the_hub_records_24_7(monkeypatch, tmp_path, caplog):
    """A continuously-recording camera (e.g. C460) must not alert on every segment."""
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app()
    always_on = [{**HUB_CAMS[0], "model": "C460", "record_24h": True}]
    hub = _FakeHub(cameras=always_on, clips=[[_clip(1100)], [_clip(1200)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000

    with caplog.at_level("WARNING"):
        daemon.run_hubpoll_pass(app, {}, state, now=1100, secrets=_hub_secrets(),
                                hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                                clip_frame_for=_clip_frames(tmp_path))
        daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                                hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                                clip_frame_for=_clip_frames(tmp_path))

    assert counter.photos == 0
    assert hub.searches == []                  # never even asked for clips
    assert state.hub_cursor["gate"] == 1000     # cursor untouched, nothing was consumed
    assert sum("24/7" in r.message for r in caplog.records) == 1   # warned once, not per tick


def test_hubpoll_is_quiet_when_the_hub_cannot_be_reached(monkeypatch, tmp_path):
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app()
    hub = _FakeHub(cameras=[], connected=False)   # session down: no device list, no clips
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000

    daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))

    assert counter.photos == 0
    assert state.events_reachable["gate"] is False
    assert state.hub_cursor["gate"] == 1000       # nothing is lost while the hub is away


def test_hubpoll_mutes_a_night_only_camera_by_day_but_keeps_the_cursor_moving(
        monkeypatch, tmp_path):
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app(night_only=True)
    hub = _FakeHub(clips=[[_clip(1100), _clip(1150)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000

    daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(), night=False,
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))

    assert counter.photos == 0
    assert state.hub_cursor["gate"] == 1150   # drained, so dusk does not replay the day


def test_hubpoll_ignores_cameras_that_do_not_use_the_source(monkeypatch, tmp_path):
    app = cfg.load_config_from_dict({"cameras": [{"name": "a", "host": "203.0.113.10"}]})
    hub = _FakeHub(clips=[[_clip(1100)]])
    state = daemon.MonitorState()

    daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))

    assert hub.list_calls == 0 and hub.searches == []
    assert state.hub_cursor == {}


def test_watchdog_ignores_a_sleeping_hubpoll_camera(monkeypatch):
    # A battery camera fails ICMP nearly always; that is health, not an outage.
    sent = []
    monkeypatch.setattr(daemon.notify, "send_text", lambda t, c, text: sent.append(text) or True)
    app = _hub_app()
    state = daemon.MonitorState()
    state.network_reachable["gate"] = False

    daemon._watchdog_pass(app, {}, state, now=0, secrets=_hub_secrets())
    daemon._watchdog_pass(app, {}, state, now=100_000, secrets=_hub_secrets())

    assert sent == []


def test_loop_step_runs_the_hubpoll_pass():
    app = _hub_app()
    state = daemon.MonitorState()
    calls = []

    daemon.loop_step(
        app,
        {},
        state,
        now=1000,
        secrets=_hub_secrets(),
        last_control=1000,
        control_interval=60,
        hooks=daemon.LoopHooks(run_control=lambda *a, **k: {}, watchdog=lambda *a, **k: None, monitor=lambda *a, **k: None, drain=lambda *a, **k: None, sample=lambda *a, **k: None, guard=lambda *a, **k: None, inspect=lambda *a, **k: None, digest=lambda **k: None, is_night=lambda: True, hubpoll=lambda *a, **k: calls.append("hubpoll")))
    assert calls == ["hubpoll"]


def test_connect_camera_does_not_log_into_a_hubpoll_camera(monkeypatch):
    from tapo_monitor import camera as camera_mod
    pinged = []
    monkeypatch.setattr(camera_mod, "ping_reachable",
                        lambda host, **k: pinged.append(host) or True)
    monkeypatch.setattr(camera_mod, "connect",
                        lambda factory: (_ for _ in ()).throw(AssertionError("logged in")))
    app = _hub_app()
    state = daemon.MonitorState()
    clients = {}

    client, err = daemon._connect_camera(clients, state, 0)(app.cameras[0])

    assert client is None and clients == {}
    assert pinged == []          # a sleeping camera is not worth a ping either


def test_hubpoll_takes_the_frame_from_the_stored_clip(monkeypatch, tmp_path):
    # The clip IS the event: it carries the moment of detection and downloads in seconds.
    # A live grab happens 20-30s later, when the camera is usually asleep again and the
    # scene is empty — the empty-scene false alert this project has already paid for once.
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app()
    hub = _FakeHub(clips=[[_clip(1100)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000
    clip_frames = _clip_frames(tmp_path)
    live_frames = _frames(tmp_path)

    daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=live_frames,
                            clip_frame_for=clip_frames)

    assert counter.photos == 1
    assert clip_frames.calls == [1100.0]
    assert live_frames.calls == []          # the live path is not even touched


def test_hubpoll_falls_back_to_a_live_frame_when_the_clip_download_fails(
        monkeypatch, tmp_path):
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app()
    hub = _FakeHub(clips=[[_clip(1100)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000
    live_frames = _frames(tmp_path)

    daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=live_frames,
                            clip_frame_for=_clip_frames(tmp_path, [None, None]))

    assert counter.photos == 1
    assert live_frames.calls == [1]         # the sidecar rescued the event


def test_hubpoll_skips_the_clip_when_neither_frame_path_works(monkeypatch, tmp_path):
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app()
    hub = _FakeHub(clips=[[_clip(1100)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000

    daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path, [None]),
                            clip_frame_for=_clip_frames(tmp_path, [None, None]))

    assert counter.photos == 0                 # never a blank alert
    assert state.hub_cursor["gate"] == 1100    # and not retried forever


def test_hubpoll_scores_a_clip_frame_like_any_other(monkeypatch, tmp_path):
    # The fallback must not become a way past the scorer.
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app(scorer={"url": "http://scorer/score", "threshold": 0.5})
    hub = _FakeHub(clips=[[_clip(1100)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000

    daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path, [None]),
                            clip_frame_for=_clip_frames(tmp_path), score_for=_scores(0.1))

    assert counter.photos == 0


class _HeldClient:
    def __init__(self, fail=False):
        self.closed = False
        self._fail = fail

    def close(self):
        if self._fail:
            raise OSError("session already gone")
        self.closed = True


def test_close_hub_clients_closes_every_held_session():
    # A session left dangling keeps occupying the hub, which only tolerates one.
    state = daemon.MonitorState()
    first, second = _HeldClient(), _HeldClient()
    state.hub_clients = {"hub-a": first, "hub-b": second}

    daemon.close_hub_clients(state)

    assert (first.closed, second.closed) == (True, True)
    assert state.hub_clients == {}


def test_close_hub_clients_survives_a_session_that_refuses_to_close():
    state = daemon.MonitorState()
    good = _HeldClient()
    state.hub_clients = {"hub-a": _HeldClient(fail=True), "hub-b": good}

    daemon.close_hub_clients(state)          # must not raise on the way out

    assert good.closed is True
    assert state.hub_clients == {}


def test_hubpoll_retries_the_clip_download_once_before_the_live_frame(monkeypatch, tmp_path):
    # The download is a few seconds and the clip is the only frame that matches the event,
    # so a transient failure is worth one retry before settling for a live grab that may
    # show an empty scene. Observed in production: three failures in a row that the same
    # call reproduced fine a minute later.
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app()
    hub = _FakeHub(clips=[[_clip(1100)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000
    clip_frames = _clip_frames(tmp_path, [None])      # first call fails, second succeeds
    live_frames = _frames(tmp_path)

    daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=live_frames,
                            clip_frame_for=clip_frames)

    assert counter.photos == 1
    assert clip_frames.calls == [1100.0, 1100.0]      # retried the clip
    assert live_frames.calls == []                    # never needed the sidecar


def test_hubpoll_gives_up_on_the_clip_after_one_retry(monkeypatch, tmp_path):
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app()
    hub = _FakeHub(clips=[[_clip(1100)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000
    clip_frames = _clip_frames(tmp_path, [None, None])
    live_frames = _frames(tmp_path)

    daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=live_frames,
                            clip_frame_for=clip_frames)

    assert counter.photos == 1
    assert len(clip_frames.calls) == 2                # two attempts, not more
    assert live_frames.calls == [1]                   # then the sidecar rescued it


def test_hubpoll_decoder_warning_names_the_camera_when_the_decoder_is_missing():
    warning = daemon.hubpoll_decoder_warning(_hub_app(), available=False)
    assert warning is not None
    assert "gate" in warning and "ffmpeg" in warning


def test_hubpoll_decoder_warning_is_silent_when_the_decoder_is_present():
    assert daemon.hubpoll_decoder_warning(_hub_app(), available=True) is None


def test_hubpoll_decoder_warning_is_silent_without_a_hubpoll_camera():
    app = cfg.load_config_from_dict({"cameras": [{"name": "c", "host": "203.0.113.10"}]})
    assert daemon.hubpoll_decoder_warning(app, available=False) is None


def test_score_for_passes_the_pseudonymous_source_id(monkeypatch):
    # The scorer groups its per-source metrics on this header. It is a hash of the
    # camera name, never the name itself.
    calls = []
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, image, **kw: calls.append((url, image, kw)) or
                        {"person": 0.9, "animal": 0.0})
    camera = _cam(scorer={"url": "http://127.0.0.1:8765/score", "threshold": 0.4})

    assert daemon.score_for(camera)("/tmp/frame.jpg") == 0.9

    url, image, kwargs = calls[0]
    assert (url, image) == ("http://127.0.0.1:8765/score", "/tmp/frame.jpg")
    assert kwargs["source_id"] == daemon.scorer.source_id_for_camera("c")
    assert "c" not in kwargs["source_id"]


def test_crop_for_subject_passes_the_pseudonymous_source_id(monkeypatch):
    calls = []
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, image, **kw: calls.append(kw) or None)
    camera = _cam(scorer={"url": "http://127.0.0.1:8765/score", "threshold": 0.4},
                  crop_to_subject=True)

    daemon.crop_for_subject(camera, "/tmp/frame.jpg", "/tmp")

    assert calls[0]["source_id"] == daemon.scorer.source_id_for_camera("c")


def test_inert_preset_warning_names_static_cameras_that_set_a_night_preset():
    # A static camera parks at day_preset around the clock, so night_preset is the key
    # that never runs on one. It still reads as if a second view were being held.
    app = cfg.load_config_from_dict({"cameras": [
        {"name": "yard", "host": "203.0.113.10", "role": "static",
         "tracking": {"day_preset": "4", "night_preset": "5"}},
        {"name": "front", "host": "203.0.113.11", "role": "tracking",
         "tracking": {"day_preset": "1", "night_preset": "2"}},
        {"name": "gate", "host": "203.0.113.12", "role": "static",
         "tracking": {"day_preset": "4"}},
    ]})

    warning = daemon.inert_preset_warning(app)

    assert "static camera(s) yard:" in warning     # tracking role excluded
    assert "gate" not in warning                   # day_preset on a static camera is held


def test_inert_preset_warning_is_none_when_no_static_camera_sets_a_night_preset():
    app = cfg.load_config_from_dict({"cameras": [
        {"name": "yard", "host": "203.0.113.10", "role": "static",
         "tracking": {"day_preset": "4"}},
        {"name": "front", "host": "203.0.113.11", "tracking": {"night_preset": "2"}}]})

    assert daemon.inert_preset_warning(app) is None


def test_hubpoll_failed_delivery_is_queued_and_retried(monkeypatch, tmp_path):
    app, state, calls = _hub_fail_once(tmp_path, monkeypatch, [False])
    assert state.hub_cursor["gate"] == 1100
    assert len(state.pending_hub) == 1 and len(calls) == 1
    entry = state.pending_hub[0]
    assert os.path.exists(entry["image"])
    daemon.process_pending_hub(app, state, now=1310, secrets=_hub_secrets())
    assert len(calls) == 1                       # not yet due
    daemon.process_pending_hub(app, state, now=1361, secrets=_hub_secrets())
    assert len(calls) == 2 and state.pending_hub == []
    assert not os.path.exists(entry["image"])


def test_hub_retry_queued_before_a_restart_is_delivered_once_after_it(monkeypatch, tmp_path):
    # The hub cursor is already past the clip, so the retry queue is the only copy of this
    # alert; a deploy restart used to drop it.
    app, state, calls = _hub_fail_once(tmp_path, monkeypatch, [False])
    path = tmp_path / "runtime.json"
    runtime_state.save(path, runtime_state.snapshot(state), now=1300)

    restarted = daemon.MonitorState()
    runtime_state.load(path, restarted, now=1320)
    daemon.process_pending_hub(app, restarted, now=1361, secrets=_hub_secrets())
    daemon.process_pending_hub(app, restarted, now=1500, secrets=_hub_secrets())
    assert len(calls) == 2 and restarted.pending_hub == []


def test_hubpoll_retry_gives_up_after_max_attempts(monkeypatch, tmp_path):
    app, state, calls = _hub_fail_once(tmp_path, monkeypatch, [False] * 10)
    image = state.pending_hub[0]["image"]
    now = 1300
    for _ in range(10):
        now += daemon.HUB_RETRY_DELAY
        daemon.process_pending_hub(app, state, now=now, secrets=_hub_secrets())
    assert len(calls) == daemon.HUB_RETRY_MAX_ATTEMPTS
    assert state.pending_hub == [] and not os.path.exists(image)


def test_hubpoll_retry_drops_after_ttl(monkeypatch, tmp_path):
    app, state, calls = _hub_fail_once(tmp_path, monkeypatch, [False])
    image = state.pending_hub[0]["image"]
    daemon.process_pending_hub(app, state, now=1300 + daemon.HUB_PENDING_TTL + 1,
                               secrets=_hub_secrets())
    assert len(calls) == 1 and state.pending_hub == [] and not os.path.exists(image)


def test_hubpoll_pass_drains_pending_queue(monkeypatch, tmp_path):
    app, state, calls = _hub_fail_once(tmp_path, monkeypatch, [False])
    daemon.run_hubpoll_pass(app, {}, state, now=1400, secrets=_hub_secrets(),
                            hub_for=_hub_for(_FakeHub()), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))
    assert len(calls) == 2 and state.pending_hub == []


def test_hub_cursor_persists_and_clamps_age(tmp_path):
    path = str(tmp_path / "sub" / "hub_cursor.json")
    assert daemon.save_hub_cursor(path, {"gate": 90000.0, "old": 1.0})
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"
    got = daemon.load_hub_cursor(path, now=100000.0)
    assert got["gate"] == 90000.0
    assert got["old"] == 100000.0 - daemon.HUB_CURSOR_MAX_AGE
    assert daemon.load_hub_cursor(str(tmp_path / "missing.json"), 5) == {}
    (tmp_path / "bad.json").write_text("{nope")
    assert daemon.load_hub_cursor(str(tmp_path / "bad.json"), 5) == {}


def test_hubpoll_pass_saves_cursor_and_restored_cursor_replays_gap(monkeypatch, tmp_path):
    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app()
    path = str(tmp_path / "hub_cursor.json")
    state = daemon.MonitorState()
    state.hub_cursor_path = path
    hub = _FakeHub()
    daemon.run_hubpoll_pass(app, {}, state, now=1000, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))
    assert json.load(open(path))["cursor"] == {"gate": 1000}
    # "restart": new state restores the cursor; a clip from the downtime is alerted
    state2 = daemon.MonitorState()
    state2.hub_cursor = daemon.load_hub_cursor(path, now=1050)
    hub2 = _FakeHub(clips=[[_clip(1020)]])
    daemon.run_hubpoll_pass(app, {}, state2, now=1100, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub2), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))
    assert counter.photos == 1


class _LatestHub(_FakeHub):
    """Adds the inactivity query; ``answers`` is a list of (ok, clip) results."""

    def __init__(self, answers, **kw):
        super().__init__(**kw)
        self.answers = list(answers)
        self.latest_calls = 0

    def latest_clip(self, device_id, mac, since, until, now):
        self.latest_calls += 1
        return self.answers.pop(0) if self.answers else (True, None)


DAY = 86400


def _inactive_state(now):
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = now
    state.hub_devices["gate"] = HUB_CAMS[0]
    return state


def _inactive_pass(app, state, hub, now, tmp_path):
    daemon.run_hubpoll_pass(app, {}, state, now=now, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))


def _texts(monkeypatch):
    sent = []
    monkeypatch.setattr(daemon.notify, "send_text",
                        lambda token, chat, text: sent.append(text) or True)
    return sent


def test_inactivity_notice_sent_once_not_every_pass(monkeypatch, tmp_path):
    sent = _texts(monkeypatch)
    now = 100 * DAY
    app = _hub_app(inactivity_alert_days=7)
    state = _inactive_state(now)
    hub = _LatestHub([(True, _clip(now - 10 * DAY))] * 10)
    for i in range(4):
        _inactive_pass(app, state, hub, now + i * (DAY + 1), tmp_path)
    assert len(sent) == 1 and "gate" in sent[0]
    assert hub.latest_calls == 4          # at most one query per day
    # another N days of silence -> a second notice
    _inactive_pass(app, state, hub, now + 8 * DAY + 100, tmp_path)
    assert len(sent) == 2


def test_inactivity_query_at_most_daily(monkeypatch, tmp_path):
    _texts(monkeypatch)
    now = 100 * DAY
    app = _hub_app(inactivity_alert_days=7)
    state = _inactive_state(now)
    hub = _LatestHub([(True, _clip(now - 1 * DAY))] * 5)
    for i in range(5):
        _inactive_pass(app, state, hub, now + i * 3600, tmp_path)
    assert hub.latest_calls == 1


def test_inactivity_resets_after_a_new_clip(monkeypatch, tmp_path):
    sent = _texts(monkeypatch)
    monkeypatch.setattr(daemon.notify, "send_photo", lambda *a, **k: True)
    now = 100 * DAY
    app = _hub_app(inactivity_alert_days=7)
    state = _inactive_state(now)
    hub = _LatestHub([(True, _clip(now - 10 * DAY))])
    _inactive_pass(app, state, hub, now, tmp_path)
    assert len(sent) == 1
    # a clip arrives, then silence again for more than N days (alerted_at < new clip)
    t1 = now + 2 * DAY
    hub.batches = [[_clip(t1 - 100)]]
    hub.answers = [(True, _clip(t1 - 100))]
    _inactive_pass(app, state, hub, t1, tmp_path)
    assert len(sent) == 1
    t2 = t1 + 8 * DAY
    hub.answers = [(True, _clip(t1 - 100))]
    _inactive_pass(app, state, hub, t2, tmp_path)
    assert len(sent) == 2


def test_inactivity_off_by_default_sends_nothing(monkeypatch, tmp_path):
    sent = _texts(monkeypatch)
    now = 100 * DAY
    app = _hub_app()
    state = _inactive_state(now)
    hub = _LatestHub([(True, _clip(now - 50 * DAY))])
    _inactive_pass(app, state, hub, now, tmp_path)
    assert sent == [] and hub.latest_calls == 0


def test_inactivity_failed_query_sends_nothing_and_retries_later(monkeypatch, tmp_path):
    sent = _texts(monkeypatch)
    now = 100 * DAY
    app = _hub_app(inactivity_alert_days=7)
    state = _inactive_state(now)
    hub = _LatestHub([(False, None), (True, _clip(now - 20 * DAY))])
    _inactive_pass(app, state, hub, now, tmp_path)
    assert sent == [] and hub.latest_calls == 1
    _inactive_pass(app, state, hub, now + 60, tmp_path)      # too soon to retry
    assert hub.latest_calls == 1
    _inactive_pass(app, state, hub, now + 3700, tmp_path)
    assert len(sent) == 1


def test_inactivity_muted_camera_is_silent(monkeypatch, tmp_path):
    sent = _texts(monkeypatch)
    now = 100 * DAY
    app = _hub_app(inactivity_alert_days=7, night_only=True)
    state = _inactive_state(now)
    hub = _LatestHub([(True, _clip(now - 20 * DAY))])
    daemon.run_hubpoll_pass(app, {}, state, now=now, secrets=_hub_secrets(), night=False,
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))
    assert sent == []


def test_inactivity_notice_state_persisted_across_restart(monkeypatch, tmp_path):
    sent = _texts(monkeypatch)
    now = 100 * DAY
    app = _hub_app(inactivity_alert_days=7)
    state = _inactive_state(now)
    state.hub_inactive_path = str(tmp_path / "inact.json")
    hub = _LatestHub([(True, _clip(now - 10 * DAY))] * 3)
    _inactive_pass(app, state, hub, now, tmp_path)
    fresh = _inactive_state(now)
    fresh.hub_inactive_alerted = daemon.load_hub_cursor(
        state.hub_inactive_path, now, max_age=float("inf"))
    _inactive_pass(app, fresh, hub, now + DAY + 1, tmp_path)
    assert len(sent) == 1


def test_hub_drop_audit_carries_score_threshold_type_and_length(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(daemon.notify, "send_photo", lambda *a, **k: True)
    app = _hub_app(scorer={"url": "http://scorer/score", "threshold": 0.5})
    hub = _FakeHub(clips=[[_clip(1100, 1112)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000
    with caplog.at_level("INFO"):
        daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                                hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                                clip_frame_for=_clip_frames(tmp_path), score_for=_scores(0.2))
    line = next(r.getMessage() for r in caplog.records if "action=drop" in r.getMessage())
    for part in ("reason=below_threshold", "score=0.2", "threshold=0.5",
                 "video_type=2", "clip_s=12.0"):
        assert part in line
    from tapo_monitor import audit
    assert audit.parse_audit_line(line)["clip_s"] == 12.0


def test_hub_drop_below_threshold_goes_to_review_log(monkeypatch, tmp_path):
    monkeypatch.setattr(daemon.notify, "send_photo", lambda *a, **k: True)
    review = tmp_path / "review"
    monkeypatch.setenv("TAPO_REVIEW_LOG_DIR", str(review))
    app = _hub_app(scorer={"url": "http://scorer/score", "threshold": 0.5})
    hub = _FakeHub(clips=[[_clip(1100)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000
    daemon.run_hubpoll_pass(app, {}, state, now=1200, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path), score_for=_scores(0.2))
    assert len(list(review.glob("gate_drop*.jpg"))) == 1
    record = json.loads((review / "index.jsonl").read_text())
    assert record["incident"] == "gate-1100" and record["event_start"] == 1100


def test_hubpoll_pass_saves_cursor_when_the_pending_retry_raises(monkeypatch, tmp_path):
    from tapo_monitor import daemon_hub

    counter = _CountingNotify()
    monkeypatch.setattr(daemon.notify, "send_photo", counter.send_photo)
    app = _hub_app()
    path = str(tmp_path / "hub_cursor.json")
    state = daemon.MonitorState()
    state.hub_cursor_path = path
    state.pending_hub = [{"stub": True}]

    def boom(*a, **k):
        raise RuntimeError("retry blew up")

    monkeypatch.setattr(daemon_hub, "process_pending_hub", boom)
    daemon.run_hubpoll_pass(app, {}, state, now=1000, secrets=_hub_secrets(),
                            hub_for=_hub_for(_FakeHub()), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))
    assert json.load(open(path))["cursor"] == {"gate": 1000}
