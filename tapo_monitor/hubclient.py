"""Hub client for battery cameras that record to a Tapo hub.

A battery camera with no usable SD keeps no event index of its own — its recordings, and
therefore its detections, live on the hub it is bound to, and it sleeps between events.
So the hub is the event source. Newer hub firmware does *not* expose those cameras through
the child-device family (that one covers sub-GHz sensors and doorbells): they come from a
paired-general-device list, and their recordings are addressed by device id + MAC rather
than by an NVR-style channel. See docs/superpowers/specs for the design and the evidence.

Two operational facts shape this module:

* **The handshake is what is rate-limited, not the queries.** A fresh session is accepted
  only sporadically, while several queries inside an established session are reliable. So
  one session is opened and *held*, and every failure arms an exponential backoff instead
  of an immediate retry. The phone app competes for the hub's session slot, so eviction is
  normal — it is logged, never alerted on.
* **Requests must be wrapped one method at a time.** A bare single-method call hits a
  framing bug on this firmware, and an unknown method sent with empty params has been
  observed to take the whole session down, so params are always namespace-shaped.

Everything above :class:`HubClient` is pure and tested; the real transport at the bottom is
a thin I/O wrapper kept deliberately untested, as elsewhere in this package.
"""

from __future__ import annotations

import json
import logging
import time as _time
import uuid

from . import apiguard, snapshot
from .backoff import capped_exp

log = logging.getLogger(__name__)

_safe_unlink = snapshot.safe_unlink
safe_unlink = _safe_unlink

# Ask the hub which cameras are bound to it for recording.
DEVICE_LIST_PARAMS: dict[str, dict] = {"general_camera_manage": {"paired_general_device_list": {}}}

DEVICE_LIST_METHOD = "getGeneralDeviceList"
DAY_SEARCH_METHOD = "searchDateWithVideo"
CLIP_SEARCH_METHOD = "searchVideoWithUTC"

# Opening a session means UDP discovery, which authenticates nothing: the handshake only
# happens on the first send. So a new session is proved with one cheap call before it is
# called established — otherwise the client reports a session it does not have, and the
# handshake failure lands on whichever query happened to be next.
PROBE_METHOD = "getDeviceInfo"
PROBE_PARAMS = {"device_info": {"name": ["basic_info"]}}

# A hub answers a refused method rather than dropping the connection, so these are not
# session failures: -40106 unknown method, -40101 bad params, -50021 unsupported model.
SESSION_QUERY_TIMEOUT = 30


def wrap(method, params):
    """Build the ``multipleRequest`` envelope carrying exactly one method. Pure.

    Raises :class:`apiguard.DeniedMethodError` for a denied method, so no hub request
    can carry one either.
    """
    if apiguard.is_denied(method):
        raise apiguard.DeniedMethodError(method)
    return {"method": "multipleRequest",
            "params": {"requests": [{"method": method, "params": params}]}}


def unwrap(raw):
    """Return ``(error_code, result)`` from a hub response. Pure.

    A malformed or empty response yields ``(None, {})`` — never ``(0, …)``, so a hub that
    answers something unexpected is not mistaken for a successful call.
    """
    try:
        response = raw["result"]["responses"][0]
    except (TypeError, KeyError, IndexError):
        return None, {}
    if not isinstance(response, dict):
        return None, {}
    result = response.get("result")
    return response.get("error_code"), result if isinstance(result, dict) else {}


def day_search_params(device_id, mac, start_date, end_date):
    """Params for the day index of one camera. Dates are local ``YYYYMMDD``. Pure."""
    return {"playback": {"search_year_utility": {
        "channel": [0],
        "child_device_id": device_id,
        "child_device_mac": mac,
        "start_date": start_date,
        "end_date": end_date,
    }}}


def _floor_int(value):
    return int(value // 1)


def _ceil_int(value):
    return -int(-value // 1)


def clip_search_params(device_id, mac, start_time, end_time, player_id, end_index=999):
    """Params for the clip index of one camera over an epoch window. Pure.

    The window is sent as whole seconds: measured against a real hub, a window carrying
    ``time.time()`` floats came back empty while the identical window as integers returned
    the clips. Start floors and end ceils, so the rounding can only widen the window.
    """
    return {"playback": {"search_video_with_utc": {
        "channel": 0,
        "child_device_id": device_id,
        "child_device_mac": mac,
        "start_time": _floor_int(start_time),
        "end_time": _ceil_int(end_time),
        "start_index": 0,
        "end_index": end_index,
        "player_id": player_id,
    }}}


def new_player_id():
    """A fresh playback client id in the form the hub expects (upper hex, no dashes)."""
    return uuid.uuid4().hex.upper()


def _indexed_values(entries):
    """Yield the inner dicts of the hub's ``{"<name>_<n>": {...}}`` wrappers. Pure."""
    if not isinstance(entries, list):
        return
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        for value in entry.values():
            if isinstance(value, dict):
                yield value


def parse_cameras(result):
    """Return the cameras bound to the hub as normalized dicts. Pure.

    Non-camera children and malformed payloads are dropped rather than raised on: this
    runs on every startup and must never be the reason a daemon refuses to boot.
    """
    if not isinstance(result, dict):
        return []
    devices = (result.get("general_camera_manage") or {}).get("paired_general_device_list")
    if not isinstance(devices, list):
        return []
    cameras = []
    for dev in devices:
        if not isinstance(dev, dict) or dev.get("category") != "camera":
            continue
        if not dev.get("device_id") or not dev.get("mac"):
            continue
        cameras.append({
            "alias": dev.get("alias") or "",
            "device_id": dev["device_id"],
            "mac": dev["mac"],
            "model": dev.get("device_model") or "",
            "hub_storage": bool(dev.get("hub_storage_enabled")),
            "record_24h": bool(dev.get("plan_24h_record")),
        })
    return cameras


def parse_days(result):
    """Return the ``YYYYMMDD`` days that hold footage for one camera. Pure."""
    if not isinstance(result, dict):
        return []
    entries = (result.get("playback") or {}).get("search_results")
    return [str(v["date"]) for v in _indexed_values(entries) if v.get("date")]


def parse_clips(result):
    """Return the camera's clips as ``{start_time, end_time, video_type}``, oldest first.

    Pure. Entries without a usable start time are skipped — a clip we cannot place in time
    is not something to alert on.
    """
    if not isinstance(result, dict):
        return []
    entries = (result.get("playback") or {}).get("search_video_results")
    clips = []
    for value in _indexed_values(entries):
        try:
            start = float(value["startTime"])
        except (KeyError, TypeError, ValueError):
            continue
        try:
            end = float(value.get("endTime"))
        except (TypeError, ValueError):
            end = None
        clips.append({"start_time": start, "end_time": end,
                      "video_type": value.get("video_type")})
    return sorted(clips, key=lambda c: c["start_time"])


def day_string(timestamp, localtime=_time.localtime):
    """Format an epoch as the local ``YYYYMMDD`` the day index expects. Pure-ish."""
    return _time.strftime("%Y%m%d", localtime(timestamp))


def _normalize_mac(mac):
    return "".join(ch for ch in str(mac or "") if ch.isalnum()).upper()


def match_camera(cameras, name=None, mac=None, device_id=None):
    """Pick the hub-side camera for one configured camera, or None. Pure.

    Tried in order: a configured MAC (separators and case ignored), a configured device id,
    an alias equal to the camera's name, and finally — only when the hub has exactly one
    camera bound — that one. With several cameras and no match it returns None rather than
    guessing: alerting from the wrong camera is worse than not alerting.
    """
    if mac:
        wanted = _normalize_mac(mac)
        for cam in cameras:
            if _normalize_mac(cam["mac"]) == wanted:
                return cam
    if device_id:
        for cam in cameras:
            if cam["device_id"] == device_id:
                return cam
    if name:
        wanted = str(name).strip().lower()
        for cam in cameras:
            if cam["alias"].strip().lower() == wanted:
                return cam
    return cameras[0] if len(cameras) == 1 else None


def _backoff(fails, base, cap):
    """Exponential backoff seconds for ``fails`` consecutive failures. Pure."""
    if fails < 1:
        return 0
    return capped_exp(base, fails - 1, cap)


class HubClient:
    """One held session to the hub, with backoff and no alerting of its own.

    ``connect()`` is injected and must return a session object exposing
    ``send(method, params) -> raw response`` and, optionally, ``close()``. Any exception
    from either is treated as "the session is gone": it is dropped and a backoff armed.
    Query methods return empty results while the session is down, so callers need no
    special case for a hub that is briefly unavailable.
    """

    def __init__(self, connect, *, backoff_base=60, backoff_cap=300, player_id=None):
        self._connect = connect
        self._session = None
        self._backoff_base = backoff_base
        self._backoff_cap = backoff_cap
        self.player_id = player_id or new_player_id()
        self.fails = 0
        self.retry_at = 0

    @property
    def connected(self):
        return self._session is not None

    def ensure_session(self, now):
        """Open the session if needed. Returns whether one is available."""
        if self._session is not None:
            return True
        if now < self.retry_at:
            return False
        try:
            self._session = self._connect()
        except Exception as exc:  # noqa: BLE001 - a refused handshake is routine here
            self._fail(now, "connect", exc)
            return False
        try:
            self._session.send(PROBE_METHOD, PROBE_PARAMS)
        except Exception as exc:  # noqa: BLE001 - this is where the handshake really lands
            self._fail(now, "handshake", exc)
            return False
        log.info("hub session established")
        return True

    def _fail(self, now, what, exc):
        self._drop()
        self.fails += 1
        wait = _backoff(self.fails, self._backoff_base, self._backoff_cap)
        self.retry_at = now + wait
        log.info("hub %s failed (#%d): %s; retrying in %ds",
                 what, self.fails, type(exc).__name__, wait)

    def _drop(self):
        session = self._session
        self._session = None
        if session is None:
            return
        close = getattr(session, "close", None)
        if close is None:
            return
        try:
            close()
        except Exception:  # noqa: BLE001 - closing a dead session may itself fail
            log.debug("closing hub session failed", exc_info=True)

    def query(self, method, params, now):
        """Run one method inside the held session. Returns ``(error_code, result)``."""
        if not self.ensure_session(now):
            return None, {}
        try:
            raw = self._session.send(method, params)
        except Exception as exc:  # noqa: BLE001 - includes eviction by the phone app
            self._fail(now, f"query {method}", exc)
            return None, {}
        self.fails = 0
        self.retry_at = 0
        code, result = unwrap(raw)
        if code not in (0, None):
            # The hub answered and the session is fine; the method or params were refused.
            log.debug("hub %s returned error_code %s", method, code)
        return code, result

    def close(self):
        """Release the session (e.g. on shutdown)."""
        self._drop()

    def list_cameras(self, now):
        """Cameras currently bound to the hub for recording; empty when unavailable."""
        _, result = self.query(DEVICE_LIST_METHOD, DEVICE_LIST_PARAMS, now)
        return parse_cameras(result)

    def search_days(self, device_id, mac, start_date, end_date, now):
        """Local ``YYYYMMDD`` days holding footage for one camera."""
        _, result = self.query(DAY_SEARCH_METHOD,
                               day_search_params(device_id, mac, start_date, end_date), now)
        return parse_days(result)

    def search_clips(self, device_id, mac, since, until, now):
        """Clips of one camera started after ``since`` and no later than ``until``.

        The hub's window is inclusive, so the clip sitting exactly on the cursor is
        filtered out here — otherwise every poll would re-deliver the last alert.
        """
        _, result = self.query(
            CLIP_SEARCH_METHOD,
            clip_search_params(device_id, mac, since, until, self.player_id), now)
        return [c for c in parse_clips(result) if c["start_time"] > since]

    def latest_clip(self, device_id, mac, since, until, now):
        """Newest clip in a window as ``(ok, clip_or_None)``.

        Unlike :meth:`search_clips` this tells a failed query from an empty index, which
        the inactivity watchdog needs: silence from a broken hub must not read as "no
        clips". ``ok`` is true only for a non-empty answer without an error code; the
        caller must keep the window at or below ~90 days (longer windows time out).
        """
        code, result = self.query(
            CLIP_SEARCH_METHOD,
            clip_search_params(device_id, mac, since, until, self.player_id), now)
        if code not in (0, None) or not result:
            return False, None
        clips = parse_clips(result)
        return True, (clips[-1] if clips else None)


def download_query_params(mac, player_id):
    """Query params for the hub's media endpoint in download mode. Pure.

    Newer hub firmware expects ``type=download`` plus the camera's MAC here; the older
    ``type=sdvod`` shape is why pytapo's stock downloaders fail on it.
    """
    return {"camera_mac": mac, "type": "download", "playerId": player_id, "media_type": 0}


def prime_query_params(mac, player_id, start_time):
    """Query params for a throwaway playback session that arms the hub's nonce. Pure.

    The hub only arms its per-session nonce generator once something opens a playback
    URL — the phone app does that implicitly whenever a user views a recording. Without
    it a download attempt fails with "Nonce is missing from key exchange".
    """
    return {"camera_mac": mac, "type": "playback", "playerId": player_id,
            "start_time": str(_floor_int(start_time))}


def download_payload(device_id, mac, start_time, end_time, player_id):
    """The multipart request body that asks the hub for one clip. Pure.

    Times go out as whole-second strings, floored/ceiled so rounding can only widen the
    requested span. The camera is addressed by device id + MAC, as everywhere else in the
    hub-storage protocol.
    """
    return {
        "type": "request",
        "seq": 1,
        "params": {
            "method": "get",
            "download": {
                "audio_config": {"encode_type": "OPUS", "sample_rate": "16"},
                "dev_id": device_id,
                "mac": mac,
                "channels": [0],
                "client_id": 1,
                "end_time": str(_ceil_int(end_time)),
                "event_type": [],
                "media_type": 0,
                "player_id": player_id,
                "start_time": str(_floor_int(start_time)),
            },
        },
    }


def stop_payload(seq=2):
    """The body that closes a finished download stream. Pure."""
    return {"type": "request", "seq": seq, "params": {"stop": "null"}, "method": "do"}


def is_nonce_missing(exc):
    """Whether a failure is the hub's unprimed-nonce error. Pure.

    pytapo treats a key-exchange header without a nonce as fatal, which is why priming a
    throwaway playback session helps. Worth knowing before chasing this further: other
    clients of the same endpoint report firmware variants that omit the header on purpose
    and serve the media parts in plaintext, so this error is not by itself proof that the
    session was set up wrong.
    """
    return "nonce is missing" in str(exc).lower()


def stream_event(message):
    """Classify one JSON control message from a media stream. Pure.

    Returns ``("error", code)``, ``("session", id)``, ``("finished", None)`` or
    ``(None, None)``. The reader needs all three: an error to give up on, the session id
    to close the stream politely, and the finished notification to stop reading.
    """
    if not isinstance(message, dict):
        return None, None
    params = message.get("params")
    if not isinstance(params, dict):
        return None, None
    kind = message.get("type")
    if kind == "response":
        code = params.get("error_code")
        if isinstance(code, int) and code != 0:
            return "error", code
        if "session_id" in params:
            try:
                return "session", int(params["session_id"])
            except (TypeError, ValueError):
                return None, None
        return None, None
    if kind == "notification" and params.get("event_type") == "stream_status" \
            and params.get("status") == "finished":
        return "finished", None
    return None, None


DEFAULT_ENCRYPTION = "sha256"
DOWNLOAD_PORT = 8800


def download_clip(host, cloud_password, device_id, mac, start_time, end_time, out_path,
                  *, encryption_method=DEFAULT_ENCRYPTION, super_secret_key="",
                  username="admin", window_size=50, stall_timeout=10.0,
                  prime_wait=3.0, total_timeout=300.0):  # pragma: no cover - real media-stream I/O
    """Download one hub-stored clip to ``out_path``. Returns the path or None.

    Thin wrapper around pytapo's ``HttpMediaSession``, which already handles the digest
    auth and multipart framing on port 8800 — only the query params and body needed the
    newer download shape (see :func:`download_query_params`, :func:`download_payload`).

    The hub arms its per-session nonce generator only after something opens a playback
    URL, so a first attempt failing with "Nonce is missing from key exchange" is followed
    by a throwaway playback session and one retry.
    """
    import asyncio

    async def attempt():
        from pytapo.media_stream.session import HttpMediaSession

        player_id = new_player_id()
        session = HttpMediaSession(
            ip=host, cloud_password=cloud_password, super_secret_key=super_secret_key,
            encryptionMethod=encryption_method, port=DOWNLOAD_PORT, username=username,
            query_params=download_query_params(mac, player_id), window_size=window_size)
        payload = json.dumps(
            download_payload(device_id, mac, start_time, end_time, player_id),
            separators=(",", ":"))
        chunks = 0
        messages = 0
        session_id = None
        finished = False
        with open(out_path, "wb") as out:
            async with session:
                stream = session.transceive(payload)
                while True:
                    try:
                        resp = await asyncio.wait_for(stream.__anext__(),
                                                      timeout=stall_timeout)
                    except (StopAsyncIteration, TimeoutError, asyncio.TimeoutError):
                        break
                    if resp.mimetype == "application/json":
                        messages += 1
                        try:
                            message = json.loads(resp.plaintext.decode())
                        except (ValueError, UnicodeDecodeError):
                            continue
                        kind, value = stream_event(message)
                        if kind == "error":
                            log.info("hub clip download refused: error_code %s", value)
                            _safe_unlink(out_path)
                            return None
                        if kind == "session":
                            session_id = value
                        elif kind == "finished":
                            finished = True
                            break
                    elif resp.mimetype == "video/mp2t":
                        out.write(resp.plaintext)
                        chunks += 1
                if session_id is not None:
                    # Leaving the stream open holds the hub's single slot; the app does
                    # send this, and the hub is slow to accept the next session without it.
                    try:
                        stop = session.transceive(
                            json.dumps(stop_payload(), separators=(",", ":")),
                            session=session_id)
                        for _ in range(2):
                            try:
                                await asyncio.wait_for(stop.__anext__(), timeout=1.5)
                            except (StopAsyncIteration, TimeoutError,
                                    asyncio.TimeoutError):
                                break
                    except Exception:  # noqa: BLE001 - cleanup must not fail the download
                        log.debug("stopping the clip stream failed", exc_info=True)
        if not chunks:
            # Silence here cost a production debugging session: the pass reported "download
            # failed" while this function had returned None without a word about why.
            log.info("hub clip download produced no video parts (session=%s, json=%d)",
                     session_id, messages)
            _safe_unlink(out_path)
            return None
        if not finished:
            log.info("hub clip download incomplete or interrupted (chunks=%d, finished=False)",
                     chunks)
            _safe_unlink(out_path)
            return None
        return out_path

    async def prime():
        from pytapo.media_stream.session import HttpMediaSession

        session = HttpMediaSession(
            ip=host, cloud_password=cloud_password, super_secret_key=super_secret_key,
            encryptionMethod=encryption_method, port=DOWNLOAD_PORT, username=username,
            query_params=prime_query_params(mac, new_player_id(), start_time),
            window_size=50)
        async with session:
            pass

    async def run():
        try:
            return await attempt()
        except Exception as exc:  # noqa: BLE001 - one retry for the unprimed-nonce case
            if not is_nonce_missing(exc):
                raise
            log.info("hub nonce not armed; priming with a playback session and retrying")
            await prime()
            await asyncio.sleep(prime_wait)
            return await attempt()

    try:
        # The per-chunk stall timeout alone lets a hub that trickles data forever hold the
        # (possibly main-thread) caller indefinitely; cap the whole download.
        return asyncio.run(asyncio.wait_for(run(), timeout=total_timeout))
    except Exception:  # noqa: BLE001 - a missed frame is not worth killing the tick
        log.info("hub clip download failed", exc_info=True)
        _safe_unlink(out_path)
        return None


def kasa_session(host, email, password, timeout=SESSION_QUERY_TIMEOUT):  # pragma: no cover
    """Open a real SslAes session to the hub. Thin I/O wrapper around python-kasa.

    The kasa transport is async while the daemon is not, so the session owns a private
    event loop on its own thread: coroutines are submitted to it and waited on. That keeps
    one authenticated session alive across daemon ticks without ever nesting event loops —
    the trap that makes the camera-side media APIs unusable from here.
    """
    import asyncio
    import threading

    class _Session:
        def __init__(self):
            self._device = None
            self._http = None
            self._closed = False
            self._loop = asyncio.new_event_loop()
            self._thread = threading.Thread(target=self._run,
                                            name="hub-session", daemon=True)
            self._thread.start()
            try:
                self._device = self._await(self._open())
            except BaseException:
                self.close()
                raise

        def _run(self):
            try:
                self._loop.run_forever()
            finally:
                try:
                    self._loop.run_until_complete(self._shutdown())
                finally:
                    self._loop.close()

        async def _shutdown(self):
            pending = [task for task in asyncio.all_tasks() if task is not asyncio.current_task()]
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            try:
                if self._device is not None:
                    await asyncio.wait_for(self._device.protocol.close(), timeout=timeout)
            except Exception:  # noqa: BLE001 - HTTP resources still need closing
                log.debug("hub protocol close failed", exc_info=True)
            finally:
                if self._http is not None:
                    await self._http.close()

        def _await(self, coro):
            future = asyncio.run_coroutine_threadsafe(coro, self._loop)
            try:
                return future.result(timeout=timeout)
            except TimeoutError:
                future.cancel()
                raise

        async def _open(self):
            import aiohttp
            from kasa import Discover
            from kasa.credentials import Credentials
            self._http = aiohttp.ClientSession(connector=aiohttp.TCPConnector(force_close=True))
            self._device = await Discover.discover_single(
                host, credentials=Credentials(email, password))
            # H200 firmware can disconnect the second request on a reused socket,
            # including the second step of login. Keep auth, but use fresh sockets.
            self._device.config.http_client = self._http
            return self._device

        async def _send(self, method, params):
            transport = self._device.protocol._transport
            return await transport.send(json.dumps(wrap(method, params)))

        def send(self, method, params):
            if self._closed:
                raise RuntimeError("hub session is closed")
            return self._await(self._send(method, params))

        def close(self):
            if not self._closed:
                self._closed = True
                self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout=timeout + 1)
            if self._thread.is_alive():
                log.warning("hub session thread did not stop within the shutdown timeout")

    return _Session()
