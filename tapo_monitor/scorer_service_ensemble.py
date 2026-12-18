"""Ensemble gate: combines the primary score with a second detector's inside an uncertainty band."""

import logging
import os
import threading
import time
from dataclasses import dataclass

from .scorer_service_inference import _env_setting
from .scorer_service_shadow import SHADOW_WARN_SECONDS, _shadow_call

log = logging.getLogger("tapo_monitor.scorer_service")


ENSEMBLE_LOW = 0.12
ENSEMBLE_HIGH = 0.45
ENSEMBLE_BAND = 0.10
ENSEMBLE_TIMEOUT = 2.0


class EnsembleConfigError(ValueError):
    """``TAPO_SCORER_ENSEMBLE*`` settings are unusable; the service must not start."""


@dataclass
class EnsembleConfig:
    """Combine the primary and the shadow person score into one reply (``gate`` mode).

    ``host`` is the person threshold the clients apply (the old ``high``); ``trust`` is the
    shadow score trusted on its own and defaults to ``host``. A shadow score in
    ``[trust, host)`` is remapped linearly into ``[host, host + band)`` so that clients that
    compare ``person`` with their own threshold (and its hold band) accept it.
    """

    mode: str = "gate"
    low: float = ENSEMBLE_LOW
    host: float = ENSEMBLE_HIGH
    timeout: float = ENSEMBLE_TIMEOUT
    trust: float | None = None
    band: float = ENSEMBLE_BAND

    def __post_init__(self):
        if self.trust is None:
            self.trust = self.host

    @property
    def high(self):
        """Backward-compatible name of ``host``."""
        return self.host


def load_ensemble(env=None, shadow=None):
    """Ensemble settings from ``TAPO_SCORER_ENSEMBLE*``; ``None`` (off) when unset.

    Needs the shadow settings (the second service); raises ``EnsembleConfigError`` for an
    unknown mode, a missing shadow or unusable numbers rather than starting half-configured.
    ``TAPO_SCORER_ENSEMBLE_HOST`` (alias ``_HIGH``), ``_TRUST`` (default: HOST), ``_BAND``,
    ``_LOW`` and ``_TIMEOUT`` tune the rule.
    """
    env = os.environ if env is None else env
    mode = (env.get("TAPO_SCORER_ENSEMBLE") or "").strip().lower()
    if not mode or mode == "off":
        return None
    if mode != "gate":
        raise EnsembleConfigError("TAPO_SCORER_ENSEMBLE must be 'gate' (or unset)")
    if shadow is None:
        raise EnsembleConfigError("TAPO_SCORER_ENSEMBLE needs TAPO_SCORER_SHADOW_URL")
    host_default = _env_setting(env, "TAPO_SCORER_ENSEMBLE_HIGH", float, ENSEMBLE_HIGH)
    host = _env_setting(env, "TAPO_SCORER_ENSEMBLE_HOST", float, host_default)
    cfg = EnsembleConfig(
        mode=mode,
        low=_env_setting(env, "TAPO_SCORER_ENSEMBLE_LOW", float, ENSEMBLE_LOW),
        host=host,
        timeout=_env_setting(env, "TAPO_SCORER_ENSEMBLE_TIMEOUT", float, ENSEMBLE_TIMEOUT),
        trust=_env_setting(env, "TAPO_SCORER_ENSEMBLE_TRUST", float, host),
        band=_env_setting(env, "TAPO_SCORER_ENSEMBLE_BAND", float, ENSEMBLE_BAND),
    )
    if not (0.0 < cfg.low < cfg.trust <= cfg.host <= 1.0) or cfg.band < 0 or cfg.timeout <= 0:
        raise EnsembleConfigError(
            "TAPO_SCORER_ENSEMBLE_LOW/TRUST/HOST/BAND/TIMEOUT need "
            "0 < LOW < TRUST <= HOST <= 1, BAND >= 0 and TIMEOUT > 0")
    return cfg


def _remap_marginal(config, score):
    """Map a shadow score in ``[trust, host)`` linearly into ``[host, host + band)``."""
    mapped = config.host + (score - config.trust) / (config.host - config.trust) * config.band
    return min(mapped, 1.0)


def combine_ensemble(config, primary, shadow):
    """One reply from the primary result and the shadow payload (both dicts with ``person``).

    1. shadow >= host -> shadow's person and boxes.
    2. trust <= shadow < host -> person remapped into ``[host, host + band)``, shadow boxes
       (``person_scores`` from the shadow, remapped the same way), ``used = shadow_marginal``.
    3. primary >= host and shadow >= low -> the primary reply.
    4. else ``min(max(primary, shadow), host - 0.01)`` on the primary reply.
    Returns ``(reply, used)``.
    """
    p = float(primary["person"])
    s = float(shadow["person"])
    reply = dict(primary)
    shadow_scores = shadow.get("person_scores")
    if isinstance(shadow_scores, list):
        try:
            for x in shadow_scores:
                float(x)
        except (TypeError, ValueError):
            # A malformed shadow list must not kill the reply: degrade to the primary.
            reply["ensemble"] = {"mode": config.mode, "primary": round(p, 4),
                                 "shadow": round(s, 4), "used": "primary"}
            return reply, "primary"
    marginal = config.trust <= s < config.host
    if s >= config.host or marginal:
        used = "shadow_marginal" if marginal else "shadow"
        reply["person"] = round(_remap_marginal(config, s) if marginal else s, 4)
        for key in ("box", "person_boxes", "person_scores"):
            if key in shadow:
                reply[key] = shadow[key]
            else:
                reply.pop(key, None)
        scores = reply.get("person_scores")
        if marginal and isinstance(scores, list):
            # Clients rebuild ``person`` from the list too: remap it with the same rule.
            reply["person_scores"] = [
                round(_remap_marginal(config, float(x)), 4)
                if config.trust <= float(x) < config.host else x for x in scores]
    elif p >= config.host and s >= config.low:
        used = "primary"
    else:
        used = "neither"
        cap = max(0.0, config.host - 0.01)
        reply["person"] = round(min(max(p, s), cap), 4)
        scores = reply.get("person_scores")
        if isinstance(scores, list):
            # A person the second model denied must not return through the list: a client
            # that rebuilds ``person`` from it (alert zones) would otherwise revive it.
            reply["person_scores"] = [min(float(x), cap) for x in scores]
    reply["ensemble"] = {"mode": config.mode, "primary": round(p, 4),
                         "shadow": round(s, 4), "used": used}
    return reply, used


class EnsembleGate:
    """Per-request ensemble: starts the shadow call, joins it within the timeout, combines.

    Any shadow problem yields the primary reply untouched (``used: primary_only``). Failures
    are counted and warned about at most once a minute, by error class only.
    """

    def __init__(self, config, shadow):
        self.config = config
        self.shadow = shadow
        self._lock = threading.Lock()
        self._last_warn = None
        self.counts = {"requests": 0, "shadow": 0, "primary": 0, "shadow_marginal": 0,
                       "neither": 0, "primary_only": 0, "failed": 0, "timeouts": 0}

    def snapshot(self):
        with self._lock:
            return {"mode": self.config.mode, **self.counts}

    def _count(self, *keys):
        with self._lock:
            for key in keys:
                self.counts[key] += 1

    def start(self, body, tiles):
        """Begin the shadow call in the background; returns the handle for ``finish``."""
        started = time.monotonic()
        box = {}

        def run():
            try:
                box["out"] = _shadow_call(self.shadow.url, self.shadow.token, body, tiles,
                                          self.config.timeout)
            except Exception as exc:  # noqa: BLE001 - never raise out of the worker
                box["out"] = (None, "connection")
                log.debug("ensemble call failed: %s", type(exc).__name__)

        thread = threading.Thread(target=run, name="scorer-ensemble", daemon=True)
        thread.start()
        return thread, box, started

    def finish(self, handle, primary):
        """``(reply, shadow_person, error, shadow_seconds, shadow_payload)``; waits at most
        the timeout counted from ``start``."""
        thread, box, started = handle
        thread.join(max(0.0, started + self.config.timeout - time.monotonic()))
        out = box.get("out")
        seconds = time.monotonic() - started
        self._count("requests")
        primary_person = primary.get("person") if isinstance(primary, dict) else None
        usable = (not isinstance(primary_person, bool)
                  and isinstance(primary_person, (int, float)))
        payload, error = out if out is not None else (None, "timeout")
        if payload is not None and usable:
            reply, used = combine_ensemble(self.config, primary, payload)
            self._count(used)
            return reply, float(payload["person"]), None, seconds, payload
        self._count("primary_only")
        if error:
            self._count("failed")
            if error == "timeout":
                self._count("timeouts")
            self._warn(error)
        reply = primary
        if usable:
            reply = dict(primary)
            reply["ensemble"] = {"mode": self.config.mode,
                                 "primary": round(float(primary_person), 4),
                                 "shadow": None, "used": "primary_only"}
        shadow_person = float(payload["person"]) if payload is not None else None
        return reply, shadow_person, error, seconds, payload

    def _warn(self, error):
        now = time.monotonic()
        if self._last_warn is None or now - self._last_warn >= SHADOW_WARN_SECONDS:
            self._last_warn = now
            log.warning("ensemble shadow call failed, serving the primary score: %s", error)
