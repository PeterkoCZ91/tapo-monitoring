"""Weather-based gating (rain and dense fog) for auto-tracking cameras.

In the rain, an auto-tracking camera latches onto raindrops and IR reflections. This
module tells the daemon whether it's currently raining so it can lower motion
sensitivity or pause tracking.

Source: open-meteo (free, no key). To avoid hammering the API, the result is cached and
only refetched once per ``RAIN_POLL_INTERVAL`` (default 15 min) even if the caller runs
every minute. Hysteresis (``RAIN_CLEAR_DELAY``) keeps "rain mode" on for a while after
the rain stops — drops linger on the lens.

On API error the last cached value is used (or False). Coordinates come from env only
(RAIN_* falling back to NIGHT_*); with none set, gating is skipped (returns False).
"""

import json
import math
import os
import stat
import sys
import tempfile
import urllib.parse
import urllib.request

_warned_env: set[str] = set()


def _warn_env(name, raw, default):
    # Once per variable: import-time config problems must not spam or crash.
    if name not in _warned_env:
        _warned_env.add(name)
        print(f"[weather] invalid {name}={raw!r}, using {default!r}", file=sys.stderr, flush=True)


def _env_number(name, default, cast):
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        val = cast(raw.strip())
        if isinstance(val, float) and not math.isfinite(val):
            raise ValueError(raw)
        return val
    except (ValueError, OverflowError):
        _warn_env(name, raw, default)
        return default


def _env_coord(primary, fallback):
    name = primary if os.getenv(primary) else fallback
    return _env_number(name, None, float)


LAT = _env_coord("RAIN_LAT", "NIGHT_LAT")
LON = _env_coord("RAIN_LON", "NIGHT_LON")
TZ = os.getenv("RAIN_TZ") or os.getenv("NIGHT_TZ") or "UTC"
PRECIP_THRESHOLD = _env_number("RAIN_PRECIP_THRESHOLD", 0.1, float)
# Dense fog (WMO: visibility < 1 km, or weather code 45/48) fools a camera like rain does:
# the IR light scatters off the water droplets. 0 disables the fog condition.
FOG_VISIBILITY_M = _env_number("FOG_VISIBILITY_M", 1000, float)
_FOG_CODES = (45, 48)
# Snow (WMO codes: slight/moderate/heavy snow, snow grains, snow showers) fools the camera
# the same way: flakes light up under the lamp or IR. ``snowfall`` is in cm and is not
# part of ``precipitation`` thresholds, so any non-zero snowfall counts.
_SNOW_CODES = (71, 73, 75, 77, 85, 86)
CLEAR_DELAY = _env_number("RAIN_CLEAR_DELAY", 1800, int)
POLL_INTERVAL = _env_number("RAIN_POLL_INTERVAL", 900, int)
# After a failed fetch, do not retry for this long (each attempt blocks up to 5 s).
FAIL_BACKOFF = 120
# A cached "raining" older than this is not trusted when the API is down.
STALE_MAX = 6 * 3600
_fail_until: dict[str, float] = {}
STATE_DIR = os.getenv("STATE_DIR", "/tmp")
CACHE_PATH = os.path.join(STATE_DIR, "tapo_rain_cache")
LAST_RAIN_PATH = os.path.join(STATE_DIR, "tapo_rain_last_seen")

_API = "https://api.open-meteo.com/v1/forecast"


def _fetch_weather(lat=LAT, lon=LON, tz=TZ, timeout=5):
    """Fetch current precipitation from open-meteo. Raises on error."""
    qs = urllib.parse.urlencode({
        "latitude": lat,
        "longitude": lon,
        "current": "precipitation,rain,showers,snowfall,weather_code,visibility",
        "timezone": tz,
    })
    req = urllib.request.Request(f"{_API}?{qs}", headers={"User-Agent": "tapo-monitor/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def reading(api_json, fog_visibility=None):
    """``(precipitation_mm, other_wet)`` from an open-meteo response.

    ``other_wet`` is snow or fog, which count whatever a camera's precipitation threshold
    is. The two are kept apart so one cached reading can be judged against each camera's
    own threshold.
    """
    current = api_json.get("current") if isinstance(api_json, dict) else None
    if not isinstance(current, dict):
        return 0.0, False
    value = max(
        current.get("precipitation", 0) or 0,
        current.get("rain", 0) or 0,
        current.get("showers", 0) or 0,
    )
    other = is_snow(current) or is_fog(
        current, FOG_VISIBILITY_M if fog_visibility is None else fog_visibility)
    return float(value), bool(other)


def is_wet(precip, other_wet, threshold=PRECIP_THRESHOLD):
    """Judge a :func:`reading` against one camera's precipitation threshold (mm)."""
    # A threshold of 0 means "any rain", not "always wet": dry air reads 0 >= 0.
    return bool(other_wet) or (precip > 0 and precip >= threshold)


def parse_precip(api_json, threshold=PRECIP_THRESHOLD, fog_visibility=None):
    """True if the open-meteo response reports precipitation >= threshold (mm), snow or fog.

    Snow is a snow weather code or any non-zero ``snowfall``.

    Fog is a weather code of 45/48 or a visibility under ``fog_visibility`` metres
    (default :data:`FOG_VISIBILITY_M`; 0 turns the fog condition off).
    """
    return is_wet(*reading(api_json, fog_visibility), threshold)


def is_snow(current):
    if current.get("weather_code") in _SNOW_CODES:
        return True
    snowfall = current.get("snowfall")
    return (isinstance(snowfall, (int, float)) and not isinstance(snowfall, bool)
            and snowfall > 0)


def is_fog(current, fog_visibility=None):
    limit = FOG_VISIBILITY_M if fog_visibility is None else fog_visibility
    if limit <= 0:
        return False
    if current.get("weather_code") in _FOG_CODES:
        return True
    vis = current.get("visibility")
    return isinstance(vis, (int, float)) and not isinstance(vis, bool) and 0 <= vis < limit


def is_rain_active(now, last_seen, clear_delay=CLEAR_DELAY):
    """Hysteresis: rain mode stays on for clear_delay seconds after the last rain."""
    if last_seen is None:
        return False
    return (now - last_seen) < clear_delay


def is_cache_fresh(cache_ts, now, poll_interval=POLL_INTERVAL):
    """True if the cached value is younger than poll_interval (keeps API calls sparse)."""
    if cache_ts is None:
        return False
    return (now - cache_ts) < poll_interval


# ── cache (raining now) ─────────────────────────────────────────────────────

def read_reading(path=CACHE_PATH):
    """Return ``(timestamp, precipitation_mm, other_wet)`` from the cache, or Nones.

    Reads ``ts,precip,other`` and the ``ts,verdict`` of releases up to 0.16.4 (a cached
    "raining" there is kept as wet for every threshold, a "dry" as no rain at all).
    """
    try:
        fields = _read_text(path).strip().split(",")
        ts = float(fields[0])
        if not math.isfinite(ts):
            return None, None, None
        if len(fields) == 2 and fields[1] in ("0", "1"):
            return ts, 0.0, fields[1] == "1"
        if len(fields) == 3 and fields[2] in ("0", "1"):
            precip = float(fields[1])
            if not math.isfinite(precip) or precip < 0:
                return None, None, None
            return ts, precip, fields[2] == "1"
        return None, None, None
    except (OSError, ValueError):
        return None, None, None


def read_cache(path=CACHE_PATH, threshold=PRECIP_THRESHOLD):
    """Return (timestamp, raining_bool) from the cache, or (None, None)."""
    ts, precip, other = read_reading(path)
    if ts is None:
        return None, None
    return ts, is_wet(precip, other, threshold)


def _read_text(path):
    """Read a small regular file without following a symlink or blocking on a FIFO."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("not a regular file")
        return os.read(fd, 256).decode("ascii")
    finally:
        os.close(fd)


def _atomic_write(path, text):
    """Write via a private temp file + rename; a planted symlink at ``path`` is replaced,
    never followed."""
    directory = os.path.dirname(path) or "."
    try:
        fd, tmp = tempfile.mkstemp(prefix=".tapo_rain_", dir=directory)
    except OSError:
        return False
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(tmp, path)
        return True
    except OSError:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False


def write_cache(now, raining, path=CACHE_PATH):
    return _atomic_write(path, f"{now},{'1' if raining else '0'}")


def write_reading(now, precip, other_wet, path=CACHE_PATH):
    return _atomic_write(path, f"{now},{precip!r},{'1' if other_wet else '0'}")


# ── last-rain (hysteresis) ──────────────────────────────────────────────────

def touch_rain(now, path=LAST_RAIN_PATH):
    return _atomic_write(path, str(now))


def is_raining_now(now, threshold=PRECIP_THRESHOLD, poll_interval=POLL_INTERVAL,
                   cache_path=CACHE_PATH, lat=LAT, lon=LON, tz=TZ):
    """Is it raining now? Hits open-meteo at most once per poll_interval (else cache).
    On API error falls back to the last cached value (or False)."""
    cache_ts, cached_raining = read_cache(cache_path, threshold)
    if is_cache_fresh(cache_ts, now, poll_interval):
        return cached_raining
    # Stale cache: only trusted for STALE_MAX seconds, then "dry" (never rain forever).
    if cached_raining and (cache_ts is None or now - cache_ts >= STALE_MAX):
        cached_raining = False
    fallback = cached_raining if cached_raining is not None else False
    if lat is None or lon is None:
        # No coordinates configured -> skip weather gating (safe default).
        return fallback
    if now < _fail_until.get(cache_path, float("-inf")):
        return fallback
    try:
        precip, other_wet = reading(_fetch_weather(lat, lon, tz))
    except Exception:  # noqa: BLE001 - network/parse failure backs off and uses the fallback
        _fail_until[cache_path] = now + FAIL_BACKOFF
        return fallback
    _fail_until.pop(cache_path, None)
    write_reading(now, precip, other_wet, cache_path)
    return is_wet(precip, other_wet, threshold)


class WetHold:
    """Wet now, or wet within ``clear_delay`` seconds. One per camera; pure apart from state."""

    def __init__(self):
        self.last_wet = None

    def update(self, now, wet, clear_delay=CLEAR_DELAY):
        if wet:
            self.last_wet = now
        return self.held(now, clear_delay)

    def held(self, now, clear_delay=CLEAR_DELAY):
        """Read-only: is the hold still on? Never fetches anything."""
        return self.last_wet is not None and (now - self.last_wet) < clear_delay
