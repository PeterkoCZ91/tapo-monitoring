"""Crash-safe JSON state files: write a private temp file, fsync it, rename over the target."""

from __future__ import annotations

import json
import os
import tempfile


def write_json_atomic(path, build, *, prefix, logger=None, failure="state save failed",
                      exc_text=str, newline=False, **dump_kwargs):
    """Write ``build()`` as JSON to ``path`` atomically with mode 0600; return success.

    ``build`` runs inside the guarded block, so a payload that cannot be assembled or
    serialised counts as a failed save, not a crash. A failure is logged as a warning
    ``"<failure>: <exc_text(exc)>"`` and returns False; the old file stays untouched.
    """
    temp = None
    try:
        directory = os.path.dirname(os.path.abspath(path))
        os.makedirs(directory, mode=0o700, exist_ok=True)
        fd, temp = tempfile.mkstemp(prefix=prefix, dir=directory, text=True)
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(build(), fh, **dump_kwargs)
            if newline:
                fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(temp, path)
        temp = None
        return True
    except (OSError, TypeError, ValueError) as exc:
        if logger is not None:
            logger.warning("%s: %s", failure, exc_text(exc))
        return False
    finally:
        if temp is not None:
            try:
                os.unlink(temp)
            except OSError:
                pass
