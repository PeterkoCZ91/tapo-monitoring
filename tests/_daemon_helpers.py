import importlib
import pkgutil

import pytest

import tapo_monitor
from tapo_monitor import config as cfg
from tapo_monitor import daemon


def patch_daemon(monkeypatch, name, value):
    """Replace ``name`` in ``daemon`` and in every ``daemon_*`` module that holds it.

    ``daemon.py`` is being split into sibling modules and each one looks a name up in
    its own namespace, so a plain ``setattr(daemon, ...)`` would stop reaching the
    code that moved. Patching every module that has the name keeps one call site.
    """
    hit = False
    for info in pkgutil.iter_modules(tapo_monitor.__path__):
        if info.name == "daemon" or info.name.startswith("daemon_"):
            mod = importlib.import_module(f"tapo_monitor.{info.name}")
            if hasattr(mod, name):
                monkeypatch.setattr(mod, name, value)
                hit = True
    assert hit, f"no daemon module has {name}"


@pytest.fixture(autouse=True)
def _fresh_recall_state(monkeypatch):
    """Give every test its own preset-recall throttle state.

    The throttle is a module-level dict, so without this a test that logs a refusal
    silences the next test that logs the same one — order-dependently, which is the
    worst way to find out.
    """
    patch_daemon(monkeypatch, "_recall_state", {})


def _cam(**overrides):
    base = {"name": "c", "host": "203.0.113.10"}
    base.update(overrides)
    app = cfg.load_config_from_dict({"cameras": [base]})
    return app.cameras[0]


def _app(*cameras):
    return cfg.load_config_from_dict({"cameras": [
        {"host": f"203.0.113.{10 + i}", **camera} for i, camera in enumerate(cameras)]})


def _nightvision_fakecam():
    from tapo_monitor import tracking

    class FakeCam:
        def __init__(self):
            self.daynight = "unset"
        def executeFunction(self, *a, **k):
            pass
        def setMotionDetection(self, sensitivity=False, enabled=None, **kw):
            pass
        def setPersonDetection(self, enabled, sensitivity=False):
            pass
        def setVehicleDetection(self, enabled, sensitivity=False):
            pass
        def setDayNightMode(self, mode):
            self.daynight = mode
        def setAutoTrackTarget(self, enabled):
            pass
        def getAutoTrackTarget(self):
            return {"enabled": "off"}

    return FakeCam, tracking


class _FakeEventCam:
    """A fake camera returning a scripted list of getEvents() batches across ticks."""
    def __init__(self, batches):
        self._batches = list(batches)
    def getEvents(self):
        return self._batches.pop(0) if self._batches else []


def _no_snapshot(cfg):
    # snapshot returning None short-circuits enrich/notify (no network/ffmpeg)
    return lambda cam, event: None


def _app_with_stall_threshold(seconds):
    return cfg.load_config_from_dict({
        "cameras": [{"name": "c", "host": "203.0.113.10"}],
        "alerts": {"stall_threshold": seconds},
    })


class _CountingNotify:
    """Capture send_photo calls so we can assert the cooldown rate-limits bursts."""
    def __init__(self):
        self.photos = 0
    def send_photo(self, *a, **k):
        self.photos += 1
        return True


def _corroboration_app(motion_send=0.6, sd_snapshot=False):
    scorer = {"url": "http://127.0.0.1:1/score", "threshold": 0.3}
    if motion_send is not None:
        scorer["motion_send_threshold"] = motion_send
    camera = {
        "name": "a", "host": "203.0.113.10",
        "sampler": {"enabled": True, "interval": 30, "max_frames": 6, "group_gap": 90},
        "scorer": scorer,
    }
    if sd_snapshot:
        camera["sd_snapshot"] = True
    return cfg.load_config_from_dict({"groq": {}, "cameras": [camera]})


def _pending(cam_clients, sent, *, sd_ok=True, rtsp_ok=True, snapshot_calls=None):
    """Build app+state+collaborators for process_pending_sd tests."""
    app = cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True}]})
    state = daemon.MonitorState()
    def fetch_frames(cfg_, start_time, span=None, out_dir=None):
        return ["/tmp/sd.jpg"] if sd_ok else []
    def snapshot_for(cfg_):
        def snap(cam, ev):
            if snapshot_calls is not None:
                snapshot_calls.append(ev.get("start_time"))
            return "/tmp/rtsp.jpg" if rtsp_ok else None
        return snap
    return app, state, fetch_frames, snapshot_for


def _run_pending(app, state, cam_clients, now, fetch_frames, snapshot_for, sent, monkeypatch,
                 groq=None):
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append((img, cap)) or True)
    monkeypatch.setattr(daemon.enrich, "groq_describe",
                        groq or (lambda *a, **k: "Person at door"))
    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c", "face_names": {}}
    return daemon.process_pending_sd(
        app, cam_clients, state, now=now, secrets=secrets,
        snapshot_for=snapshot_for, time_str=lambda ev: "T",
        fetch_frames=fetch_frames)


def _sampler_app(threshold=0.4, url="http://127.0.0.1:1/score", motion_send=None):
    scorer = {"url": url, "threshold": threshold}
    if motion_send is not None:
        scorer["motion_send_threshold"] = motion_send
    return cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10",
                                    "sampler": {"enabled": True, "interval": 30,
                                                "max_frames": 6, "group_gap": 90},
                                    "scorer": scorer}]})


def _group(started=1000, etype="motion", sent=False, frames=0):
    return {"camera": "a", "etype": etype, "event": {"start_time": started},
            "started": started, "last_event_at": started + 10,
            "frames": frames, "next_due": started + 30, "sent": sent}


def _run_sampler(app, state, now, sent, monkeypatch, *, score=0.9, snap="/tmp/f.jpg",
                 groq="Person", delivered=True):
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append((img, cap)) or delivered)
    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: groq)
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, img, timeout=10, tiles=1, **kw: None if score is None
                        else {"person": score, "animal": 0.0})
    patch_daemon(monkeypatch, "_safe_unlink", lambda p: None)
    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c", "face_names": {}}
    daemon.process_sampler(app, {"a": object()}, state, now=now, secrets=secrets,
                           snapshot_for=lambda c: (lambda cam, ev: snap),
                           time_str=lambda ev: "T")


def _rescue_group(tmp_path, held_at=1100, score=0.62):
    frame = tmp_path / "a_hold_p0.62_x.jpg"
    frame.write_bytes(b"\xff\xd8HELD")
    g = _group()
    g["motion_candidates"] = 1
    g["last_hold_score"] = score
    g["hold_path"] = str(frame)
    g["hold_at"] = held_at
    return g, str(frame)


HUB_CAMS = [{"alias": "gate", "device_id": "DEV1", "mac": "AABBCCDDEEFF",
             "model": "C410", "hub_storage": True, "record_24h": False}]


def _hub_app(cooldown=0, **overrides):
    cam = {"name": "gate", "host": "192.0.2.50",
           "detection": {"sources": ["hubpoll"]},
           "hub_host": "192.0.2.60", "go2rtc_src": "gate",
           "enrich": {"groq": False}}
    cam.update(overrides)
    return cfg.load_config_from_dict({"alerts": {"cooldown": cooldown}, "cameras": [cam]})


class _FakeHub:
    """A hub client answering scripted clip batches."""

    def __init__(self, cameras=None, clips=(), connected=True):
        self.cameras = list(HUB_CAMS if cameras is None else cameras)
        self.batches = list(clips)
        self.connected = connected
        self.list_calls = 0
        self.searches = []

    def list_cameras(self, now):
        self.list_calls += 1
        return list(self.cameras)

    def search_clips(self, device_id, mac, since, until, now):
        self.searches.append((device_id, mac, since, until))
        return list(self.batches.pop(0)) if self.batches else []


def _hub_for(hub):
    def factory(cfg_, state, now):
        return hub
    return factory


def _clip(start, end=None):
    return {"start_time": float(start), "end_time": float(end or start + 11),
            "video_type": "2"}


def _frames(tmp_path, results=None):
    """Build frame_for(cfg); ``results`` may inject misses as None entries."""
    queue = list(results or [])
    calls = []

    def frame_for(_cfg):
        def grab():
            calls.append(1)
            outcome = queue.pop(0) if queue else "ok"
            if outcome is None:
                return None
            path = tmp_path / f"frame{len(calls)}.jpg"
            path.write_bytes(b"jpegbytes")
            return str(path)
        return grab
    frame_for.calls = calls
    return frame_for


def _hub_secrets():
    return {"telegram_token": "t", "telegram_chat": "c", "groq_key": ""}


def _scores(*values):
    """An injectable score_for yielding the given scores (None = scorer unavailable)."""
    queue = list(values)

    def score_for(_cfg):
        def score(_image):
            return queue.pop(0) if queue else None
        return score
    return score_for


def _clip_frames(tmp_path, results=None):
    """Build clip_frame_for(cfg); ``results`` may inject failures as None entries."""
    queue = list(results or [])
    calls = []

    def clip_frame_for(_cfg, _device):
        def fetch(clip):
            calls.append(clip["start_time"])
            outcome = queue.pop(0) if queue else "ok"
            if outcome is None:
                return None
            path = tmp_path / f"clipframe{len(calls)}.jpg"
            path.write_bytes(b"clipjpeg")
            return str(path)
        return fetch
    clip_frame_for.calls = calls
    return clip_frame_for


def _flaky_send(monkeypatch, outcomes):
    calls = []
    queue = list(outcomes)
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda *a, **k: calls.append(1) or (queue.pop(0) if queue else True))
    return calls


def _hub_fail_once(tmp_path, monkeypatch, outcomes):
    calls = _flaky_send(monkeypatch, outcomes)
    app = _hub_app()
    hub = _FakeHub(clips=[[_clip(1100)]])
    state = daemon.MonitorState()
    state.hub_cursor["gate"] = 1000
    daemon.run_hubpoll_pass(app, {}, state, now=1300, secrets=_hub_secrets(),
                            hub_for=_hub_for(hub), frame_for=_frames(tmp_path),
                            clip_frame_for=_clip_frames(tmp_path))
    return app, state, calls


def _keep_app(cooldown=120):
    return cfg.load_config_from_dict(
        {"alerts": {"cooldown": cooldown},
         "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
                      "scorer": {"url": "http://scorer.invalid/score", "threshold": 0.45},
                      "sampler": {"enabled": True, "keep_sampling_on_defer": True}}]})


def _vehicle_app(enabled=True, zones=None):
    scorer_cfg = {"url": "http://127.0.0.1:1/score", "threshold": 0.4,
                  "alert_vehicles": enabled, "vehicle_threshold": 0.5}
    if zones:
        scorer_cfg["alert_zones"] = zones
    return cfg.load_config_from_dict(
        {"groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10",
                                    "sampler": {"enabled": True, "interval": 30,
                                                "max_frames": 6, "group_gap": 90},
                                    "scorer": scorer_cfg}]})


def _run_vehicle_sampler(app, state, sent, monkeypatch, result, now=1035):
    monkeypatch.setattr(daemon.notify, "send_photo",
                        lambda tok, chat, img, cap, **k: sent.append(cap) or True)
    monkeypatch.setattr(daemon.enrich, "groq_describe", lambda *a, **k: "")
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, img, timeout=10, tiles=1, **kw: result)
    patch_daemon(monkeypatch, "_safe_unlink", lambda p: None)
    secrets = {"groq_key": "k", "telegram_token": "t", "telegram_chat": "c", "face_names": {}}
    daemon.process_sampler(app, {"a": object()}, state, now=now, secrets=secrets,
                           snapshot_for=lambda c: (lambda cam, ev: "/tmp/f.jpg"),
                           time_str=lambda ev: "T")


def _vehicle_sd(frames, *, enabled=True, entry=None, zones=None):
    scorer_cfg = {"url": "http://127.0.0.1:1/score", "threshold": 0.5,
                  "alert_vehicles": enabled, "vehicle_threshold": 0.5}
    if zones:
        scorer_cfg["alert_zones"] = zones
    app = cfg.load_config_from_dict({
        "groq": {}, "cameras": [{"name": "a", "host": "203.0.113.10", "sd_snapshot": True,
                                   "scorer": scorer_cfg}]})
    state = daemon.MonitorState()
    state.pending_sd.append({"camera": "a", "etype": "person", "event": {"start_time": 1000},
                             "span": 30, "full_span": 30, "due_at": 0, "live_sent": True,
                             **(entry or {})})
    return app, state, lambda cfg_, start_time, span=None, out_dir=None: list(frames)


def _vehicle_scores(monkeypatch, by_frame):
    monkeypatch.setattr(daemon.scorer, "score_image",
                        lambda url, path, **k: by_frame[path])


CAR = {"person": 0.0, "animal": 0.0, "vehicle": 0.8}


def _run_vehicle_sd(app, state, fetch, sent, monkeypatch, now=1300):
    return _run_pending(app, state, {"a": object()}, now, fetch,
                        lambda cfg_: (lambda cam, ev: None), sent, monkeypatch)


def loop_kw(**kw):
    """Split flat collaborator kwargs into the ``hooks`` / ``workers`` of ``loop_step``."""
    import dataclasses
    worker_names = {f.name for f in dataclasses.fields(daemon.LoopWorkers)}
    return {
        "hooks": daemon.LoopHooks(**{k: v for k, v in kw.items() if k not in worker_names}),
        "workers": daemon.LoopWorkers(**{k: v for k, v in kw.items() if k in worker_names}),
    }
