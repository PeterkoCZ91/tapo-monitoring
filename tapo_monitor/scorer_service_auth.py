"""Bearer-token handling for the scoring service: secret loading and request authorization."""

import hmac
import logging
import os

log = logging.getLogger("tapo_monitor.scorer_service")


class TokenConfigError(ValueError):
    """The shared-token settings are unusable; the service must not start unprotected."""


def load_token(env=None):
    """The shared bearer token from ``TAPO_SCORER_TOKEN_FILE`` or ``TAPO_SCORER_TOKEN``.

    ``None`` when neither is set (authentication stays off). The file wins over the value
    and must not be readable by group or others (0600); a file that is named but missing,
    unreadable, too open or empty is an error, never a silent fall back to an open service.
    """
    env = os.environ if env is None else env
    return _load_secret(env, "TAPO_SCORER_TOKEN_FILE", "TAPO_SCORER_TOKEN")


def _load_secret(env, file_var, value_var):
    """A secret from ``file_var`` (a 0600 file, wins) or ``value_var``; ``None`` if unset."""
    path = (env.get(file_var) or "").strip()
    if path:
        try:
            mode = os.stat(path).st_mode
            if mode & 0o077:
                raise TokenConfigError(
                    f"{file_var} must be mode 0600 (not readable by group/others)")
            with open(path, encoding="utf-8") as f:
                token = f.read().strip()
        except OSError as exc:
            raise TokenConfigError(
                f"cannot read {file_var}: {exc.strerror or 'error'}") from None
        if not token:
            raise TokenConfigError(f"{file_var} is empty")
        return token
    return (env.get(value_var) or "").strip() or None



def _authorized(header, token):
    """True when ``header`` is ``Bearer <token>``; constant-time comparison, never raises."""
    if not isinstance(header, str):
        return False
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer":
        return False
    return hmac.compare_digest(value.strip().encode("utf-8", "replace"),
                               token.encode("utf-8", "replace"))
