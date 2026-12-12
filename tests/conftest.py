"""Shared test doubles.

Kept here rather than copied per module: three files had grown their own byte-identical
fake HTTP response, so a change to what ``notify`` reads off a response meant three edits.
"""


class FakeResponse:
    """Minimal stand-in for the object ``urllib.request.urlopen`` returns."""

    status = 200

    def __init__(self, body=b'{"ok":true}'):
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_scorer_pools():
    """Scorer failover state is module-level (one active URL per candidate list)."""
    from tapo_monitor import scorer
    if hasattr(scorer, "reset_pools"):
        scorer.reset_pools()
    yield
    if hasattr(scorer, "reset_pools"):
        scorer.reset_pools()


@pytest.fixture(autouse=True)
def _fresh_lamp_spans(monkeypatch):
    """Give every test its own record of when a lamp was seen lit (module-level state)."""
    from tapo_monitor import camera
    monkeypatch.setattr(camera, "_lamp_spans", {})


@pytest.fixture(autouse=True)
def _no_random_drop_sample(monkeypatch):
    """Keep the review log deterministic: the random drop sample is off unless a test asks.

    Tests that exercise it set ``TAPO_REVIEW_DROP_SAMPLE`` (or pass ``env``) and an rng;
    the hourly cap starts empty for every test.
    """
    from tapo_monitor import sentlog
    monkeypatch.setenv(sentlog.ENV_DROP_SAMPLE, "0")
    monkeypatch.setattr(sentlog, "_drop_cap", sentlog.DropSampleCap())


@pytest.fixture(autouse=True)
def _fresh_app_silence(monkeypatch):
    """Tapo-app notification silencing is module-level state in the daemon: start empty."""
    from tapo_monitor import daemon, daemon_alert, daemon_notices
    fresh = set()
    for mod in (daemon, daemon_alert):
        monkeypatch.setattr(mod, "_app_silenced", fresh)
    logged = set()
    for mod in (daemon, daemon_notices):
        monkeypatch.setattr(mod, "_app_push_logged", logged)


@pytest.fixture(autouse=True)
def _no_host_address_lookups(request, monkeypatch):
    """Keep the daemon's own-address and neighbour-MAC checks off the real host network.

    Otherwise a test camera address that happens to be one of the test machine's own (or
    its loopback) would turn "unreachable". ``tests/test_mac_rediscovery.py`` drives these
    lookups through its own fake ``ip`` output and opts out with ``REAL_REDISCOVERY``.
    """
    if getattr(request.module, "REAL_REDISCOVERY", False):
        return
    from tapo_monitor import rediscover
    monkeypatch.setattr(rediscover, "local_addresses", lambda run=None: {})
    monkeypatch.setattr(rediscover, "neighbour_mac", lambda ip, run=None: None)
