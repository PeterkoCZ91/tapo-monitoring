from tapo_monitor import batterywatch as bw

DAY = 86400


def test_a_notice_is_sent_once_per_threshold_and_rearms():
    s = bw.new_state()
    assert bw.observe(s, 0, 50) == []
    assert "30 %" not in "".join(bw.observe(s, 100, 29))      # first crossing says the level
    assert bw.observe(s, 200, 28) == []                        # same level, nothing new
    assert len(bw.observe(s, 300, 14)) == 1                    # second threshold
    assert bw.observe(s, 400, 13) == []
    bw.observe(s, 500, 80)                                     # recharged: rearmed
    assert len(bw.observe(s, 600, 29)) == 1


def test_charging_never_alerts_and_rearms():
    s = bw.new_state()
    assert bw.observe(s, 0, 10, charging=True) == []
    assert len(bw.observe(s, 10, 10)) >= 1


def test_low_battery_flag_is_announced_once():
    s = bw.new_state()
    assert any("low battery" in n for n in bw.observe(s, 0, 80, low_flag=True))
    assert not any("low battery" in n for n in bw.observe(s, 10, 80, low_flag=True))


def test_drain_rate_needs_a_day_of_readings_and_a_real_fall():
    assert bw.drain_per_day([[0, 90], [3600, 89]]) is None
    assert bw.drain_per_day([[0, 50], [2 * DAY, 90]]) is None           # rising
    rate = bw.drain_per_day([[0, 90], [DAY, 88], [2 * DAY, 86]])
    assert rate is not None and abs(rate - 2.0) < 0.01


def test_notice_names_the_days_left_when_a_rate_is_known():
    s = bw.new_state()
    for i, pct in enumerate((50, 45, 40, 35)):
        bw.observe(s, i * DAY, pct)
    note = bw.observe(s, 4 * DAY, 29)[0]
    assert "a day" in note and "days left" in note


def test_silence_is_announced_once_and_a_wake_clears_it():
    s = bw.new_state()
    assert bw.silent(s, 10, 48) is None                                  # never woke: no claim
    bw.woke(s, 0)
    assert bw.silent(s, 47 * 3600, 48) is None
    assert "no wake-up" in bw.silent(s, 49 * 3600, 48)
    assert bw.silent(s, 60 * 3600, 48) is None                           # once
    bw.woke(s, 61 * 3600)
    assert "no wake-up" in bw.silent(s, 120 * 3600, 48)
    assert bw.silent(s, 200 * 3600, 0) is None                           # 0 = off


def test_clean_survives_garbage():
    s = bw.clean({"readings": [[1, 2], "x", [3, 400]], "announced": ["a", 30, True],
                  "last_wake": "now", "low_flag": 1})
    assert s["readings"] == [[1.0, 2.0]] and s["announced"] == [30]
    assert s["last_wake"] is None and s["low_flag"] is False


def test_collect_reads_the_battery_inside_the_login_it_already_makes():
    from tapo_monitor import batterycam, config

    cfg = config.load_config_from_dict({"cameras": [{
        "name": "bell", "host": "203.0.113.20",
        "detection": {"sources": ["batterywake"]}}]}).cameras[0]
    seen, calls = [], []

    class Client:
        def getTimeCorrection(self):
            return 0

        def getBatteryStatus(self):
            calls.append("battery")
            return {"battery": {"status": {"battery_percent": 41}}}

        def getEvents(self, a, b):
            return []

    clock = iter(range(1000, 2000, 50))
    batterycam.collect(cfg, lambda: Client(), 100.0, now=lambda: float(next(clock)),
                       sleep=lambda s: None, battery_seen=seen.append)
    assert seen == [{"battery_percent": 41}] and calls == ["battery"]


def test_daemon_pass_sends_a_battery_notice_and_remembers_it(monkeypatch):
    from tapo_monitor import config, daemon, notify

    app = config.load_config_from_dict({"cameras": [{
        "name": "bell", "host": "203.0.113.20",
        "detection": {"sources": ["batterywake"]}}]})
    sent = []
    monkeypatch.setattr(notify, "send_operational", lambda t, c, text: sent.append(text) or True)
    monkeypatch.setattr(daemon.runtime_state, "save_if_changed", lambda *a, **k: None)

    class Runner:
        def drain_battery(self):
            return {"bell": (500.0, {"battery_percent": 12, "battery_charging": "NO"})}, \
                {"bell": 500.0}

    state = daemon.MonitorState()
    secrets = {"telegram_token": "t", "telegram_chat": "c"}
    daemon._battery_notices(app, state, Runner(), now=600.0, secrets=secrets)
    assert len(sent) == 2 and all("12 %" in n for n in sent)              # 30 and 15 level
    daemon._battery_notices(app, state, Runner(), now=700.0, secrets=secrets)
    assert len(sent) == 2                                                  # nothing repeats


def _notice_app():
    from tapo_monitor import config

    return config.load_config_from_dict({"cameras": [{
        "name": "bell", "host": "203.0.113.20",
        "detection": {"sources": ["batterywake"]}}]})


def test_failed_level_notice_is_retried_on_the_next_pass(monkeypatch):
    from tapo_monitor import daemon, notify

    app, outcomes, sent = _notice_app(), iter([False, False, True, True]), []
    monkeypatch.setattr(notify, "send_operational",
                        lambda t, c, text: sent.append(text) or next(outcomes))
    monkeypatch.setattr(daemon.runtime_state, "save_if_changed", lambda *a, **k: None)

    class Runner:
        def drain_battery(self):
            return {"bell": (500.0, {"battery_percent": 12, "battery_charging": "NO"})}, {}

    state, secrets = daemon.MonitorState(), {"telegram_token": "t", "telegram_chat": "c"}
    daemon._battery_notices(app, state, Runner(), now=600.0, secrets=secrets)
    assert len(sent) == 2 and state.battery_watch["bell"]["announced"] == []   # not used up
    daemon._battery_notices(app, state, Runner(), now=700.0, secrets=secrets)
    assert len(sent) == 4 and state.battery_watch["bell"]["announced"] == [15, 30]
    daemon._battery_notices(app, state, Runner(), now=800.0, secrets=secrets)
    assert len(sent) == 4                                                      # now it holds


def test_failed_silence_notice_is_retried_on_the_next_pass(monkeypatch):
    from tapo_monitor import daemon, notify

    app, outcomes, sent = _notice_app(), iter([False, True]), []
    monkeypatch.setattr(notify, "send_operational",
                        lambda t, c, text: sent.append(text) or next(outcomes))
    monkeypatch.setattr(daemon.runtime_state, "save_if_changed", lambda *a, **k: None)

    class Runner:
        def drain_battery(self):
            return {}, {}

    state, secrets = daemon.MonitorState(), {"telegram_token": "t", "telegram_chat": "c"}
    state.battery_watch["bell"] = {**bw.new_state(), "last_wake": 0.0}
    far = 60 * 3600.0
    daemon._battery_notices(app, state, Runner(), now=far, secrets=secrets)
    assert len(sent) == 1 and state.battery_watch["bell"]["silent_announced"] is False
    daemon._battery_notices(app, state, Runner(), now=far + 60, secrets=secrets)
    assert len(sent) == 2 and state.battery_watch["bell"]["silent_announced"] is True
