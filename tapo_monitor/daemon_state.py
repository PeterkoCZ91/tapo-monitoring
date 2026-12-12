"""State shared by the modules split out of ``daemon.py``.

The logger keeps the name ``tapo_monitor.daemon`` so log lines and test
``caplog`` filters do not change when code moves between the modules.
"""

from __future__ import annotations

import logging

log = logging.getLogger("tapo_monitor.daemon")

# Drop a queued SD fetch once its event ages past the getEvents poll window; bounds the
# queue if a camera stays offline so it can never grow without limit.
PENDING_MAX_AGE = 600
