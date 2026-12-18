"""Hub client: request shaping, response parsing, and one held session.

The response fixtures below are the shapes a real hub answered with (device ids, MACs and
aliases replaced): indexed single-key wrappers (``search_results_1``) rather than plain
lists, which is what the parsers exist to flatten.
"""

import asyncio
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytapo.media_stream.session

from tapo_monitor import hubclient

DEV = "8021AAAA1111BBBB2222CCCC3333DDDD4444EEEE"
MAC = "AABBCCDDEEFF"

DEVICE_LIST_RESULT = {
    "general_camera_manage": {
        "max_bound": 4,
        "current_bound": 2,
        "paired_general_device_list": [
            {"alias": "gate", "mac": MAC, "device_id": DEV, "network_mode": "wireless",
             "hub_storage_enabled": True, "plan_24h_record": False,
             "device_model": "C410", "device_type": "SMART.IPCAMERA", "category": "camera"},
            {"alias": "yard", "mac": "112233445566", "device_id": "8021FFFF", "network_mode": "NONE",
             "hub_storage_enabled": True, "plan_24h_record": False,
             "device_model": "C460", "device_type": "SMART.IPCAMERA", "category": "camera"},
        ],
    }
}

DAYS_RESULT = {
    "playback": {
        "search_results": [
            {"search_results_1": {"date": "20260807"}},
            {"search_results_2": {"date": "20260813"}},
        ]
    }
}

CLIPS_RESULT = {
    "playback": {
        "search_video_results": [
            {"search_video_results_1": {"startTime": 1786665978, "endTime": 1786665989,
                                        "video_type": "2"}},
            {"search_video_results_2": {"startTime": 1786669259, "endTime": 1786669272,
                                        "video_type": "2"}},
        ],
        "filter_enable": True,
    }
}


def _raw(result, error_code=0):
    """The transport-level envelope a multipleRequest call comes back in."""
    return {"result": {"responses": [{"method": "x", "result": result,
                                      "error_code": error_code}]}, "error_code": 0}


# ── request shaping (pure) ────────────────────────────────────────────────────

def test_wrap_puts_one_method_in_a_multiple_request():
    # Single-call requests hit a framing bug on this firmware, so everything is wrapped.
    payload = hubclient.wrap("getDeviceInfo", {"device_info": {"name": ["basic_info"]}})
    assert payload == {"method": "multipleRequest", "params": {"requests": [
        {"method": "getDeviceInfo", "params": {"device_info": {"name": ["basic_info"]}}}]}}


def test_device_list_params_ask_for_the_paired_general_devices():
    assert hubclient.DEVICE_LIST_PARAMS == {
        "general_camera_manage": {"paired_general_device_list": {}}}


def test_day_search_params_address_the_camera_by_id_and_mac():
    params = hubclient.day_search_params(DEV, MAC, "20260801", "20260814")
    assert params == {"playback": {"search_year_utility": {
        "channel": [0], "child_device_id": DEV, "child_device_mac": MAC,
        "start_date": "20260801", "end_date": "20260814"}}}


def test_clip_search_params_carry_the_time_window_and_player_id():
    params = hubclient.clip_search_params(DEV, MAC, 100, 200, player_id="PID")
    inner = params["playback"]["search_video_with_utc"]
    assert inner["channel"] == 0
    assert (inner["child_device_id"], inner["child_device_mac"]) == (DEV, MAC)
    assert (inner["start_time"], inner["end_time"]) == (100, 200)
    assert (inner["start_index"], inner["end_index"]) == (0, 999)
    assert inner["player_id"] == "PID"


def test_new_player_id_is_uppercase_hex_without_dashes():
    pid = hubclient.new_player_id()
    assert pid == pid.upper() and "-" not in pid and len(pid) == 32
    assert pid != hubclient.new_player_id()


# ── response parsing (pure) ───────────────────────────────────────────────────

def test_unwrap_returns_the_inner_error_code_and_result():
    assert hubclient.unwrap(_raw({"a": 1})) == (0, {"a": 1})
    assert hubclient.unwrap(_raw({}, error_code=-40106)) == (-40106, {})


def test_unwrap_of_a_malformed_response_is_not_an_error_code_of_zero():
    # A hub that answers something unexpected must not be mistaken for a successful call.
    assert hubclient.unwrap({}) == (None, {})
    assert hubclient.unwrap({"result": {"responses": []}}) == (None, {})
    assert hubclient.unwrap(None) == (None, {})


def test_parse_cameras_flattens_the_paired_device_list():
    cams = hubclient.parse_cameras(DEVICE_LIST_RESULT)
    assert [c["alias"] for c in cams] == ["gate", "yard"]
    assert cams[0]["device_id"] == DEV
    assert cams[0]["mac"] == MAC
    assert cams[0]["model"] == "C410"
    assert cams[0]["hub_storage"] is True


def test_parse_cameras_ignores_non_camera_children():
    result = {"general_camera_manage": {"paired_general_device_list": [
        {"alias": "sensor", "category": "sensor", "mac": "1", "device_id": "2"}]}}
    assert hubclient.parse_cameras(result) == []


def test_parse_cameras_of_an_empty_or_malformed_result_is_empty():
    assert hubclient.parse_cameras({}) == []
    assert hubclient.parse_cameras({"general_camera_manage": {}}) == []
    assert hubclient.parse_cameras(None) == []


def test_parse_days_flattens_the_indexed_wrappers():
    assert hubclient.parse_days(DAYS_RESULT) == ["20260807", "20260813"]


def test_parse_days_of_a_camera_with_no_footage_is_empty():
    assert hubclient.parse_days({"playback": {}}) == []
    assert hubclient.parse_days({}) == []


def test_parse_clips_reads_start_and_end_times_in_order():
    clips = hubclient.parse_clips(CLIPS_RESULT)
    assert [c["start_time"] for c in clips] == [1786665978.0, 1786669259.0]
    assert clips[0]["end_time"] == 1786665989.0
    assert clips[0]["video_type"] == "2"


def test_parse_clips_sorts_by_start_time():
    result = {"playback": {"search_video_results": [
        {"search_video_results_1": {"startTime": 300, "endTime": 310}},
        {"search_video_results_2": {"startTime": 100, "endTime": 110}},
    ]}}
    assert [c["start_time"] for c in hubclient.parse_clips(result)] == [100.0, 300.0]


def test_parse_clips_skips_entries_without_a_usable_start_time():
    result = {"playback": {"search_video_results": [
        {"search_video_results_1": {"endTime": 110}},
        {"search_video_results_2": {"startTime": "nonsense"}},
        {"search_video_results_3": {"startTime": 200, "endTime": 210}},
    ]}}
    assert [c["start_time"] for c in hubclient.parse_clips(result)] == [200.0]


def test_day_string_is_the_local_calendar_day():
    # 1786665978 is 2026-08-14 in the hub's local time; the parameter is a local date.
    assert hubclient.day_string(1786665978, localtime=lambda t: __import__("time").gmtime(t)) \
        == "20260814"


# ── camera matching (pure) ───────────────────────────────────────────────────

def test_match_camera_prefers_the_configured_mac_ignoring_separators():
    cam = hubclient.match_camera(hubclient.parse_cameras(DEVICE_LIST_RESULT),
                                 name="whatever", mac="aa-bb-cc-dd-ee-ff")
    assert cam["device_id"] == DEV


def test_match_camera_falls_back_to_the_alias():
    cam = hubclient.match_camera(hubclient.parse_cameras(DEVICE_LIST_RESULT), name="YARD")
    assert cam["mac"] == "112233445566"


def test_match_camera_uses_the_only_bound_camera_when_nothing_else_matches():
    only = hubclient.parse_cameras(DEVICE_LIST_RESULT)[:1]
    assert hubclient.match_camera(only, name="unrelated")["device_id"] == DEV


def test_match_camera_refuses_to_guess_between_several_cameras():
    assert hubclient.match_camera(hubclient.parse_cameras(DEVICE_LIST_RESULT),
                                  name="unrelated") is None
    assert hubclient.match_camera([], name="gate") is None


# ── held session ─────────────────────────────────────────────────────────────

class _FakeSession:
    """A hub session that answers scripted results and can be made to fail."""

    def __init__(self, results=None, fail_after=None):
        self.results = list(results or [])
        self.fail_after = fail_after
        self.calls = []
        self.closed = False

    def send(self, method, params):
        self.calls.append((method, params))
        if self.fail_after is not None and len(self.calls) > self.fail_after:
            raise ConnectionError("Server disconnected")
        if method == hubclient.PROBE_METHOD:
            return _raw({"device_info": {"basic_info": {"device_model": "H200"}}})
        return _raw(self.results.pop(0) if self.results else {})

    def close(self):
        self.closed = True


def _connector(*sessions):
    """A connect() handing out the given sessions in order; raises when exhausted."""
    made = []
    queue = list(sessions)

    def connect():
        if not queue:
            raise ConnectionError("hub refused the handshake")
        session = queue.pop(0)
        made.append(session)
        return session
    connect.made = made
    return connect


def test_client_connects_once_and_reuses_the_session():
    # The hub's handshake is what is rate-limited, not the queries inside a session.
    session = _FakeSession([DEVICE_LIST_RESULT, DAYS_RESULT])
    connect = _connector(session)
    client = hubclient.HubClient(connect)

    client.list_cameras(now=0)
    client.search_days(DEV, MAC, "20260801", "20260814", now=1)

    assert len(connect.made) == 1
    assert [m for m, _ in session.calls] == [
        hubclient.PROBE_METHOD, "getGeneralDeviceList", "searchDateWithVideo"]


def test_a_dropped_session_is_not_reused_and_backs_off():
    # Two calls survive — the probe that proves the session, then one real query.
    session = _FakeSession([DEVICE_LIST_RESULT], fail_after=2)
    connect = _connector(session)          # only one session available
    client = hubclient.HubClient(connect, backoff_base=60)

    assert client.list_cameras(now=0) != []          # first query works
    assert client.search_days(DEV, MAC, "1", "2", now=1) == []   # second drops the session
    assert client.connected is False
    # Within the backoff window the client must not even try to reconnect.
    assert client.list_cameras(now=30) == []
    assert len(connect.made) == 1


def test_the_client_reconnects_once_the_backoff_expires():
    first = _FakeSession([], fail_after=0)
    second = _FakeSession([DEVICE_LIST_RESULT])
    connect = _connector(first, second)
    client = hubclient.HubClient(connect, backoff_base=60)

    assert client.list_cameras(now=0) == []      # first session dies immediately
    assert client.list_cameras(now=61) != []     # after the wait, a fresh session works
    assert len(connect.made) == 2


def test_backoff_grows_with_consecutive_failures_and_is_capped():
    connect = _connector()               # every connect fails
    client = hubclient.HubClient(connect, backoff_base=60, backoff_cap=200)

    assert client.ensure_session(now=0) is False
    assert client.retry_at == 60
    assert client.ensure_session(now=60) is False
    assert client.retry_at == 180          # 60 + 120
    assert client.ensure_session(now=180) is False
    assert client.retry_at == 380          # capped at 200, not 240


def test_a_successful_query_clears_the_backoff():
    session = _FakeSession([DEVICE_LIST_RESULT, DEVICE_LIST_RESULT], fail_after=None)
    connect = _connector(_FakeSession([], fail_after=0), session)
    client = hubclient.HubClient(connect, backoff_base=60)

    client.list_cameras(now=0)            # fails, arms the backoff
    assert client.list_cameras(now=61) != []
    assert client.fails == 0
    assert client.retry_at == 0


def test_an_error_code_from_the_hub_keeps_the_session():
    # A refused method is an answer, not a dead session: -40106 must not cost a handshake.
    class _ErrSession(_FakeSession):
        def send(self, method, params):
            self.calls.append((method, params))
            return _raw({}, error_code=-40106)

    session = _ErrSession()
    connect = _connector(session)
    client = hubclient.HubClient(connect)

    assert client.search_clips(DEV, MAC, 0, 10, now=0) == []
    assert client.connected is True
    assert client.fails == 0


def test_search_clips_returns_clips_newer_than_the_cursor_only():
    session = _FakeSession([CLIPS_RESULT])
    client = hubclient.HubClient(_connector(session))
    clips = client.search_clips(DEV, MAC, 1786665978, 1786700000, now=0)
    # The window is inclusive on the hub side; the cursor clip itself must not repeat.
    assert [c["start_time"] for c in clips] == [1786669259.0]


def test_client_close_releases_the_session():
    session = _FakeSession([DEVICE_LIST_RESULT])
    client = hubclient.HubClient(_connector(session))
    client.list_cameras(now=0)
    client.close()
    assert session.closed is True
    assert client.connected is False


def test_clip_search_params_send_whole_seconds():
    # The firmware answered an empty list for a window sent as floats (time.time()), while
    # the same window as integers returned the clips. Start floors and end ceils, so
    # rounding can only widen the window, never hide a clip.
    inner = hubclient.clip_search_params(DEV, MAC, 100.7, 200.2,
                                         player_id="PID")["playback"]["search_video_with_utc"]
    assert (inner["start_time"], inner["end_time"]) == (100, 201)
    assert isinstance(inner["start_time"], int) and isinstance(inner["end_time"], int)


# ── hub clip download (port 8800) request shaping ────────────────────────────

def test_download_query_params_select_the_camera_and_download_mode():
    # Newer firmware wants type=download + camera_mac on the media endpoint; the older
    # type=sdvod shape is what makes pytapo's stock downloaders fail silently here.
    assert hubclient.download_query_params(MAC, "PID") == {
        "camera_mac": MAC, "type": "download", "playerId": "PID", "media_type": 0}


def test_prime_query_params_open_a_playback_session_at_the_clip_start():
    # The hub only arms its per-session nonce generator once something opens a playback
    # URL — the app does it implicitly when a user views a recording.
    assert hubclient.prime_query_params(MAC, "PID", 1786665978.9) == {
        "camera_mac": MAC, "type": "playback", "playerId": "PID",
        "start_time": "1786665978"}


def test_download_payload_wraps_the_request_in_a_download_block():
    payload = hubclient.download_payload(DEV, MAC, 1786665978, 1786665989, "PID")
    assert payload["type"] == "request"
    assert payload["seq"] == 1
    assert payload["params"]["method"] == "get"
    dl = payload["params"]["download"]
    assert (dl["dev_id"], dl["mac"]) == (DEV, MAC)
    assert (dl["start_time"], dl["end_time"]) == ("1786665978", "1786665989")
    assert dl["channels"] == [0]
    assert dl["client_id"] == 1
    assert dl["event_type"] == []
    assert dl["media_type"] == 0
    assert dl["player_id"] == "PID"
    assert dl["audio_config"] == {"encode_type": "OPUS", "sample_rate": "16"}


def test_download_payload_sends_whole_seconds_as_strings():
    dl = hubclient.download_payload(DEV, MAC, 100.9, 200.2,
                                   "PID")["params"]["download"]
    assert (dl["start_time"], dl["end_time"]) == ("100", "201")


def test_stop_payload_asks_the_hub_to_close_the_stream():
    assert hubclient.stop_payload() == {
        "type": "request", "seq": 2, "params": {"stop": "null"}, "method": "do"}


def test_is_nonce_missing_recognises_the_unprimed_hub():
    assert hubclient.is_nonce_missing(Exception("Nonce is missing from key exchange"))
    assert hubclient.is_nonce_missing(Exception("nonce is missing")) is True
    assert hubclient.is_nonce_missing(Exception("Server disconnected")) is False


# ── stream control messages (pure) ───────────────────────────────────────────

def test_stream_event_reports_a_refused_request():
    assert hubclient.stream_event(
        {"type": "response", "params": {"error_code": -71114}}) == ("error", -71114)


def test_stream_event_picks_up_the_session_id():
    assert hubclient.stream_event(
        {"type": "response", "params": {"session_id": "7"}}) == ("session", 7)


def test_stream_event_reports_the_finished_notification():
    assert hubclient.stream_event({"type": "notification", "params": {
        "event_type": "stream_status", "status": "finished"}}) == ("finished", None)


def test_stream_event_ignores_anything_else():
    assert hubclient.stream_event({"type": "response", "params": {"error_code": 0}}) \
        == (None, None)
    assert hubclient.stream_event({"type": "notification", "params": {}}) == (None, None)
    assert hubclient.stream_event({}) == (None, None)
    assert hubclient.stream_event(None) == (None, None)


# ── a discovered device is not an established session ────────────────────────

def test_ensure_session_proves_a_new_session_with_a_probe():
    # UDP discovery alone authenticates nothing: the handshake happens on the first send.
    # Without a probe the client reports "established" while nothing is established, and
    # the handshake failure is then miscounted against the query that happened to be next.
    session = _FakeSession([DEVICE_LIST_RESULT])
    client = hubclient.HubClient(_connector(session))

    assert client.ensure_session(now=0) is True
    assert session.calls[0][0] == hubclient.PROBE_METHOD


def test_a_session_whose_probe_fails_is_not_established():
    session = _FakeSession(fail_after=0)          # dies on the handshake itself
    connect = _connector(session)
    client = hubclient.HubClient(connect, backoff_base=60)

    assert client.ensure_session(now=0) is False
    assert client.connected is False
    assert client.fails == 1                      # one handshake failure, not two
    assert client.retry_at == 60


def test_the_probe_runs_once_per_session_not_once_per_query():
    session = _FakeSession([DEVICE_LIST_RESULT, DAYS_RESULT])
    client = hubclient.HubClient(_connector(session))

    client.list_cameras(now=0)
    client.search_days(DEV, MAC, "20260801", "20260814", now=1)

    assert [m for m, _ in session.calls].count(hubclient.PROBE_METHOD) == 1


# ── download_clip transport integrity ─────────────────────────────────────────

class _MockStreamResponse:
    """Simulate a chunk or JSON message from HttpMediaSession.transceive()."""

    def __init__(self, mimetype, content):
        self.mimetype = mimetype
        if isinstance(content, (dict, list)):
            self.plaintext = json.dumps(content).encode()
        elif isinstance(content, str):
            self.plaintext = content.encode()
        else:
            self.plaintext = content


class _MockAsyncStream:
    """Async iterator yielding scripted responses or raising errors."""

    def __init__(self, items):
        self._items = list(items)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._items:
            raise StopAsyncIteration
        item = self._items.pop(0)
        if isinstance(item, type) and issubclass(item, BaseException):
            raise item()
        if isinstance(item, BaseException):
            raise item
        return item


class _MockMediaSession:
    """Mock HttpMediaSession recording transceive calls and yielding responses."""

    def __init__(self, stream_items=None, stop_items=None, **kwargs):
        self.stream_items = list(stream_items or [])
        self.stop_items = list(stop_items or [])
        self.kwargs = kwargs
        self.transceive_calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        pass

    def transceive(self, payload, session=None):
        self.transceive_calls.append((payload, session))
        if session is not None:
            return _MockAsyncStream(self.stop_items)
        return _MockAsyncStream(self.stream_items)


def test_download_clip_complete(monkeypatch, tmp_path):
    out_file = str(tmp_path / "clip.mp4")
    items = [
        _MockStreamResponse("application/json", {"type": "response", "params": {"session_id": 42}}),
        _MockStreamResponse("video/mp2t", b"chunk1"),
        _MockStreamResponse("video/mp2t", b"chunk2"),
        _MockStreamResponse("application/json", {
            "type": "notification",
            "params": {"event_type": "stream_status", "status": "finished"},
        }),
    ]
    created = []

    def factory(**kwargs):
        s = _MockMediaSession(stream_items=items, **kwargs)
        created.append(s)
        return s

    monkeypatch.setattr(pytapo.media_stream.session, "HttpMediaSession", factory)
    res = hubclient.download_clip("192.0.2.1", "cloudpw", DEV, MAC, 100, 200, out_file)
    assert res == out_file
    assert os.path.exists(out_file)
    with open(out_file, "rb") as f:
        assert f.read() == b"chunk1chunk2"
    assert len(created) == 1
    # Ensure polite stop payload was sent with the active session id
    assert any(s == 42 for _, s in created[0].transceive_calls)


def test_download_clip_truncated_stream_end(monkeypatch, tmp_path):
    out_file = str(tmp_path / "clip.mp4")
    items = [
        _MockStreamResponse("application/json", {"type": "response", "params": {"session_id": 42}}),
        _MockStreamResponse("video/mp2t", b"chunk1"),
        # Stream terminates (StopAsyncIteration) before finished notification
    ]
    monkeypatch.setattr(pytapo.media_stream.session, "HttpMediaSession",
                        lambda **kwargs: _MockMediaSession(stream_items=items, **kwargs))
    res = hubclient.download_clip("192.0.2.1", "cloudpw", DEV, MAC, 100, 200, out_file)
    assert res is None
    assert not os.path.exists(out_file)


def test_download_clip_truncated_timeout(monkeypatch, tmp_path):
    out_file = str(tmp_path / "clip.mp4")
    items = [
        _MockStreamResponse("application/json", {"type": "response", "params": {"session_id": 42}}),
        _MockStreamResponse("video/mp2t", b"chunk1"),
        TimeoutError("stall"),
    ]
    monkeypatch.setattr(pytapo.media_stream.session, "HttpMediaSession",
                        lambda **kwargs: _MockMediaSession(stream_items=items, **kwargs))
    res = hubclient.download_clip("192.0.2.1", "cloudpw", DEV, MAC, 100, 200, out_file)
    assert res is None
    assert not os.path.exists(out_file)


def test_download_clip_zero_chunks(monkeypatch, tmp_path):
    out_file = str(tmp_path / "clip.mp4")
    items = [
        _MockStreamResponse("application/json", {"type": "response", "params": {"session_id": 42}}),
        _MockStreamResponse("application/json", {
            "type": "notification",
            "params": {"event_type": "stream_status", "status": "finished"},
        }),
    ]
    monkeypatch.setattr(pytapo.media_stream.session, "HttpMediaSession",
                        lambda **kwargs: _MockMediaSession(stream_items=items, **kwargs))
    res = hubclient.download_clip("192.0.2.1", "cloudpw", DEV, MAC, 100, 200, out_file)
    assert res is None
    assert not os.path.exists(out_file)


def test_download_clip_refused_error(monkeypatch, tmp_path):
    out_file = str(tmp_path / "clip.mp4")
    items = [
        _MockStreamResponse("application/json", {"type": "response", "params": {"error_code": -71114}}),
    ]
    monkeypatch.setattr(pytapo.media_stream.session, "HttpMediaSession",
                        lambda **kwargs: _MockMediaSession(stream_items=items, **kwargs))
    res = hubclient.download_clip("192.0.2.1", "cloudpw", DEV, MAC, 100, 200, out_file)
    assert res is None
    assert not os.path.exists(out_file)


def test_download_clip_refused_error_after_chunks(monkeypatch, tmp_path):
    out_file = str(tmp_path / "clip.mp4")
    items = [
        _MockStreamResponse("application/json", {"type": "response", "params": {"session_id": 42}}),
        _MockStreamResponse("video/mp2t", b"chunk1"),
        _MockStreamResponse("application/json", {"type": "response", "params": {"error_code": -71114}}),
    ]
    monkeypatch.setattr(pytapo.media_stream.session, "HttpMediaSession",
                        lambda **kwargs: _MockMediaSession(stream_items=items, **kwargs))
    res = hubclient.download_clip("192.0.2.1", "cloudpw", DEV, MAC, 100, 200, out_file)
    assert res is None
    assert not os.path.exists(out_file)


class _TrickleStream:
    """Endless stream that delivers one video part per tick, never finishing."""

    def __aiter__(self):
        return self

    async def __anext__(self):
        await asyncio.sleep(0.02)
        return _MockStreamResponse("video/mp2t", b"x")


def test_download_clip_total_deadline_stops_a_trickling_stream(monkeypatch, tmp_path):
    out_file = str(tmp_path / "clip.mp4")

    class _Session(_MockMediaSession):
        def transceive(self, payload, session=None):
            return _TrickleStream() if session is None else _MockAsyncStream([])

    monkeypatch.setattr(pytapo.media_stream.session, "HttpMediaSession",
                        lambda **kwargs: _Session(**kwargs))
    started = time.monotonic()
    res = hubclient.download_clip("192.0.2.1", "cloudpw", DEV, MAC, 100, 200, out_file,
                                  total_timeout=0.3)
    assert res is None
    assert time.monotonic() - started < 3
    assert not os.path.exists(out_file)
