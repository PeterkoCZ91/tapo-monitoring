"""Scoring service metrics: counters, latency percentiles and the durable journal."""

import calendar
import json
import logging
import os
import threading
import time
import uuid
from collections import deque

log = logging.getLogger("tapo_monitor.scorer_service")


SOURCE_ID_LENGTHS = range(16, 65)
LATENCY_SAMPLE_LIMIT = 1024
JOURNAL_STAMP = "%Y-%m-%dT%H:%M:%SZ"
METRICS_PERSIST_SECONDS = 60.0
METRICS_RETENTION_DAYS = 7.0
METRICS_RETENTION_FILES = 8
# Size backstop for the journal, on top of the age rotation. Nominal growth is ~2 MB a
# day, so seven retention days fit in ~14 MB and this cap never fires in normal
# operation — it exists so a burst of fat records cannot outgrow a small disk between
# two age checks.
METRICS_MAX_JOURNAL_BYTES = 32 * 1024 * 1024


def _parse_stamp(value):
    """Epoch for one journal ``recorded_at`` stamp, or None if it is not one."""
    if not isinstance(value, str):
        return None
    try:
        return float(calendar.timegm(time.strptime(value, JOURNAL_STAMP)))
    except ValueError:
        return None


def _safe_exc_text(exc, limit=120):
    """``str(exc)`` for a log line: path-like words dropped, whitespace folded, capped."""
    words = [("<path>" if w.startswith(("/", "~")) or "\\" in w else w)
             for w in str(exc).split()]
    return " ".join(words)[:limit]


def _normalize_source_id(value):
    if not isinstance(value, str):
        return None
    value = value.strip().lower()
    if len(value) not in SOURCE_ID_LENGTHS:
        return None
    return value if all(character in "0123456789abcdef" for character in value) else None


def _percentile(samples, fraction):
    if not samples:
        return 0.0
    ordered = sorted(samples)
    position = (len(ordered) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower)


def _positive_score(value):
    try:
        score = float(value)
    except (TypeError, ValueError):
        return False
    return 0.0 < score <= 1.0


class ScorerMetrics:
    """Thread-safe aggregate metrics with optional durable, rotating snapshots."""

    _PERSISTED_FIELDS = (
        "requests", "completed", "failed", "inference_runs", "max_in_flight",
        "score_successes", "person_candidates", "animal_candidates",
        "malformed_responses", "artifact", "request_seconds_total", "request_seconds_max",
        "score_seconds_total", "score_seconds_max", "restart_count",
    )

    def __init__(self, metrics_file=None, persist_seconds=60, retention_days=7,
                 retention_files=8, max_journal_bytes=METRICS_MAX_JOURNAL_BYTES):
        self._lock = threading.Lock()
        self._metrics_file = os.fspath(metrics_file) if metrics_file else None
        self._state_file = f"{self._metrics_file}.state" if self._metrics_file else None
        self._persist_seconds = max(0.0, float(persist_seconds))
        self._retention_seconds = max(1.0, float(retention_days) * 24 * 60 * 60)
        self._retention_files = max(1, int(retention_files))
        self._max_journal_bytes = max(1, int(max_journal_bytes))
        self._last_persist = None
        self._journal_started = None
        self._request_samples = deque(maxlen=LATENCY_SAMPLE_LIMIT)
        self._score_samples = deque(maxlen=LATENCY_SAMPLE_LIMIT)
        self._sources = {}
        self.arch = None        # detector family name, set by make_server
        self.instance_id = uuid.uuid4().hex[:16]
        self.started_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        self.started = time.monotonic()
        self.requests = self.completed = self.failed = 0
        self.inference_runs = self.in_flight = self.max_in_flight = 0
        self.score_successes = 0
        self.person_candidates = self.animal_candidates = 0
        self.malformed_responses = 0
        self.artifact = 0       # frames answered as partially decoded video, not scored
        self.failure_reasons = {}
        self.request_seconds_total = self.request_seconds_max = 0.0
        self.score_seconds_total = self.score_seconds_max = 0.0
        self.restart_count = 0
        self._load_state()
        self.restart_count += 1

    @staticmethod
    def _new_source():
        return {
            "requests": 0,
            "completed": 0,
            "failed": 0,
            "score_successes": 0,
            "person_candidates": 0,
            "animal_candidates": 0,
            "malformed_responses": 0,
            "failure_reasons": {},
            "request_samples": deque(maxlen=LATENCY_SAMPLE_LIMIT),
            "score_samples": deque(maxlen=LATENCY_SAMPLE_LIMIT),
        }

    def _source_bucket(self, source_id):
        if source_id is None:
            return None
        if source_id not in self._sources and len(self._sources) >= 64:
            return None
        return self._sources.setdefault(source_id, self._new_source())

    def _load_state(self):
        if not self._state_file:
            return
        try:
            with open(self._state_file, encoding="utf-8") as state_file:
                payload = json.load(state_file)
        except (OSError, ValueError, TypeError):
            return
        counters = payload.get("counters", payload) if isinstance(payload, dict) else {}
        if not isinstance(counters, dict):
            return
        for field in self._PERSISTED_FIELDS:
            value = counters.get(field)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                setattr(self, field, value)
        reasons = counters.get("failure_reasons")
        if isinstance(reasons, dict):
            self.failure_reasons = {
                str(key): int(value) for key, value in reasons.items()
                if isinstance(value, int) and value >= 0
            }
        sources = counters.get("sources")
        if isinstance(sources, dict):
            for source_id, source in sources.items():
                source_id = _normalize_source_id(source_id)
                if source_id is None or not isinstance(source, dict) or len(self._sources) >= 64:
                    continue
                bucket = self._source_bucket(source_id)
                for field in (
                    "requests", "completed", "failed", "score_successes",
                    "person_candidates", "animal_candidates", "malformed_responses",
                ):
                    value = source.get(field)
                    if isinstance(value, int) and value >= 0:
                        bucket[field] = value
                reasons = source.get("failure_reasons")
                if isinstance(reasons, dict):
                    bucket["failure_reasons"] = {
                        str(key): int(value) for key, value in reasons.items()
                        if isinstance(value, int) and value >= 0
                    }

    def _source_snapshot_unlocked(self, bucket):
        return {
            key: value for key, value in bucket.items()
            if key not in ("request_samples", "score_samples")
        } | {
            "request_seconds_p50": round(_percentile(bucket["request_samples"], 0.50), 6),
            "request_seconds_p95": round(_percentile(bucket["request_samples"], 0.95), 6),
            "score_seconds_p50": round(_percentile(bucket["score_samples"], 0.50), 6),
            "score_seconds_p95": round(_percentile(bucket["score_samples"], 0.95), 6),
        }

    def _sources_snapshot_unlocked(self):
        return {
            source_id: self._source_snapshot_unlocked(bucket)
            for source_id, bucket in self._sources.items()
        }

    def _persistent_snapshot_unlocked(self):
        return {field: getattr(self, field) for field in self._PERSISTED_FIELDS} | {
            "failure_reasons": dict(self.failure_reasons),
            "sources": self._sources_snapshot_unlocked(),
        }

    def _rotated_paths(self):
        directory = os.path.dirname(self._metrics_file) or "."
        prefix = os.path.basename(self._metrics_file) + "."
        try:
            names = os.listdir(directory)
        except OSError:
            return []
        return [
            os.path.join(directory, name) for name in names
            if name.startswith(prefix) and name[len(prefix):len(prefix) + 8].isdigit()
        ]

    def _journal_started_at(self):
        """Epoch of the current journal's oldest record.

        Deliberately not the file mtime: the journal is appended every persist
        interval, so its mtime is always fresh and an mtime-based age never reaches
        the retention window — the file would grow forever. Foreign content that
        carries no parseable stamp falls back to mtime, which is the only age signal
        left for a file this process did not write.
        """
        if self._journal_started is not None:
            return self._journal_started
        try:
            with open(self._metrics_file, encoding="utf-8") as journal:
                first_line = journal.readline()
        except OSError:
            return None
        try:
            payload = json.loads(first_line)
        except ValueError:
            payload = {}
        started = _parse_stamp(payload.get("recorded_at") if isinstance(payload, dict) else None)
        if started is None:
            try:
                started = os.path.getmtime(self._metrics_file)
            except OSError:
                return None
        self._journal_started = started
        return started

    def _journal_oversized(self):
        """True when the journal has outgrown the size cap.

        The size is read fresh from the filesystem, so growth this process did not
        write (a crashed twin, a copy truncated and re-fed by an operator) counts too.
        """
        try:
            return os.path.getsize(self._metrics_file) >= self._max_journal_bytes
        except OSError:
            return False

    def _rotate_if_needed(self, now):
        started = self._journal_started_at()
        aged_out = started is not None and now - started >= self._retention_seconds
        if not aged_out and not self._journal_oversized():
            return
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime(now))
        rotated = f"{self._metrics_file}.{stamp}"
        suffix = 1
        while os.path.exists(rotated):
            rotated = f"{self._metrics_file}.{stamp}.{suffix}"
            suffix += 1
        os.replace(self._metrics_file, rotated)
        self._journal_started = None            # the next append starts a fresh journal
        paths = sorted(self._rotated_paths(), key=os.path.getmtime, reverse=True)
        for path in paths[self._retention_files:]:
            try:
                os.unlink(path)
            except OSError:
                pass

    def _persist_unlocked(self):
        if not self._metrics_file:
            return
        directory = os.path.dirname(self._metrics_file) or "."
        os.makedirs(directory, exist_ok=True)
        counters = self._persistent_snapshot_unlocked()
        state_tmp = f"{self._state_file}.tmp"
        with open(state_tmp, "w", encoding="utf-8") as state_file:
            json.dump({"version": 1, "counters": counters}, state_file,
                      sort_keys=True, separators=(",", ":"))
            state_file.write("\n")
        os.chmod(state_tmp, 0o640)
        os.replace(state_tmp, self._state_file)
        now = time.time()
        self._rotate_if_needed(now)
        with open(self._metrics_file, "a", encoding="utf-8") as journal:
            json.dump({"recorded_at": time.strftime(JOURNAL_STAMP, time.gmtime(now)),
                       **counters}, journal, sort_keys=True, separators=(",", ":"))
            journal.write("\n")
        os.chmod(self._metrics_file, 0o640)
        if self._journal_started is None:
            self._journal_started = now

    def _persist_if_due_unlocked(self):
        if not self._metrics_file:
            return
        now = time.monotonic()
        if self._last_persist is None or now - self._last_persist >= self._persist_seconds:
            try:
                self._persist_unlocked()
            except (OSError, TypeError, ValueError) as exc:
                # Persistence is observability only; a full/read-only disk must not
                # turn an otherwise valid scoring request into a 500 response.
                log.warning("scorer metrics persistence failed: %s", type(exc).__name__)
            self._last_persist = now

    def flush(self):
        """Durably write the current aggregate snapshot, if persistence is enabled."""
        with self._lock:
            if self._metrics_file:
                try:
                    self._persist_unlocked()
                except (OSError, TypeError, ValueError) as exc:
                    log.warning("scorer metrics persistence failed: %s", type(exc).__name__)
                self._last_persist = time.monotonic()

    def begin(self, tiles, source_id=None):
        with self._lock:
            self.requests += 1
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
            self.inference_runs += 1 + (tiles * tiles if tiles > 1 else 0)
            bucket = self._source_bucket(_normalize_source_id(source_id))
            if bucket is not None:
                bucket["requests"] += 1

    def finish(self, request_seconds, score_seconds, ok, result=None, failure_reason=None,
               source_id=None):
        with self._lock:
            self.in_flight -= 1
            self.completed += 1
            self.failed += int(not ok)
            if ok and isinstance(result, dict):
                self.score_successes += 1
                self.person_candidates += int(_positive_score(result.get("person")))
                self.animal_candidates += int(_positive_score(result.get("animal")))
                self.artifact += int(result.get("artifact") is True)
            elif ok:
                self.malformed_responses += 1
                failure_reason = "malformed_response"
            if failure_reason:
                self.failure_reasons[failure_reason] = self.failure_reasons.get(
                    failure_reason, 0) + 1
            self.request_seconds_total += request_seconds
            self.request_seconds_max = max(self.request_seconds_max, request_seconds)
            self.score_seconds_total += score_seconds
            self.score_seconds_max = max(self.score_seconds_max, score_seconds)
            self._request_samples.append(request_seconds)
            self._score_samples.append(score_seconds)
            bucket = self._source_bucket(_normalize_source_id(source_id))
            if bucket is not None:
                bucket["completed"] += 1
                bucket["failed"] += int(not ok)
                bucket["request_samples"].append(request_seconds)
                bucket["score_samples"].append(score_seconds)
                if ok and isinstance(result, dict):
                    bucket["score_successes"] += 1
                    bucket["person_candidates"] += int(_positive_score(result.get("person")))
                    bucket["animal_candidates"] += int(_positive_score(result.get("animal")))
                elif ok:
                    bucket["malformed_responses"] += 1
                    failure_reason = "malformed_response"
                if failure_reason:
                    bucket["failure_reasons"][failure_reason] = (
                        bucket["failure_reasons"].get(failure_reason, 0) + 1
                    )
            self._persist_if_due_unlocked()

    def snapshot(self):
        with self._lock:
            snapshot = {
                "uptime_seconds": round(time.monotonic() - self.started, 3),
                "requests": self.requests,
                "completed": self.completed,
                "failed": self.failed,
                "score_successes": self.score_successes,
                "person_candidates": self.person_candidates,
                "animal_candidates": self.animal_candidates,
                "malformed_responses": self.malformed_responses,
                "artifact": self.artifact,
                "failure_reasons": dict(self.failure_reasons),
                "inference_runs": self.inference_runs,
                "in_flight": self.in_flight,
                "max_in_flight": self.max_in_flight,
                "request_seconds_total": round(self.request_seconds_total, 6),
                "request_seconds_max": round(self.request_seconds_max, 6),
                "score_seconds_total": round(self.score_seconds_total, 6),
                "score_seconds_max": round(self.score_seconds_max, 6),
                "request_seconds_p50": round(_percentile(self._request_samples, 0.50), 6),
                "request_seconds_p95": round(_percentile(self._request_samples, 0.95), 6),
                "score_seconds_p50": round(_percentile(self._score_samples, 0.50), 6),
                "score_seconds_p95": round(_percentile(self._score_samples, 0.95), 6),
                "instance_id": self.instance_id,
                "started_at": self.started_at,
                "restart_count": self.restart_count,
                "sources": self._sources_snapshot_unlocked(),
            }
            if self.arch:
                snapshot["arch"] = self.arch
            return snapshot
