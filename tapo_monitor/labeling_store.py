"""Frame, dataset and label store for the labeling tool: index loading, verdicts, the queue.

Split out of :mod:`tapo_monitor.labeling`, which re-exports everything.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import random
import threading
import time
from dataclasses import dataclass

from . import scorer
from .labeling_i18n import DEFAULT_LANG, STRINGS

log = logging.getLogger("tapo_monitor.labeling")


INDEX_NAME = "index.jsonl"
LABELS_NAME = "labels.jsonl"
# Teacher-model person scores written by tapo_monitor.autolabel, keyed by image hash.
TEACHER_NAME = "teacher.jsonl"
LABELS = ("person", "no_person", "unsure")
UNLABELED = "unlabeled"
GRAY_LOW = 0.30
GRAY_HIGH = 0.65
BANDS = ("gray", "low", "high", "none")
DEFAULT_PORT = 8791
DEFAULT_BIND = "127.0.0.1"


@dataclass(frozen=True)
class Frame:
    path: str            # relative to dataset_dir, '/'-separated
    sha256: str
    source: str          # "sent" or "review"
    camera: str | None
    ts: float | None
    score: float | None  # person score, when the record carried one
    verdict: str | None = None       # review frames: "hold", "drop", ...; None when sent
    sample_rate: float | None = None  # sampled drops: the fraction that was archived
    # Opt-in box labeling: None when the index record has no ``boxes`` key (whole-frame
    # labeling, as always); otherwise the detector boxes (x1, y1, x2, y2, score, model),
    # normalized 0-1, possibly none at all (the operator can still draw a missed one).
    boxes: tuple | None = None


def band(score):
    """Score band the queue and the stats are ordered by. Pure."""
    if score is None:
        return "none"
    if score < GRAY_LOW:
        return "low"
    if score > GRAY_HIGH:
        return "high"
    return "gray"


def _inside(root_real, path):
    real = os.path.realpath(path)
    return real != root_real and real.startswith(root_real + os.sep)


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_jsonl(path):
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.readlines()
    except OSError:
        return []
    records = []
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _sample_rate(value):
    rate = _number(value)
    return rate if rate is not None and 0 < rate <= 1 else None


def _index_records(root_real):
    """``(rel path, full path, record)`` for every JPEG record of every index, in order.

    ``rel`` is the name the labels use: relative to the dataset, symlinks resolved. The
    file itself need not exist any more; records resolving outside the dataset are
    dropped.
    """
    for dirpath, dirnames, filenames in os.walk(root_real):
        dirnames.sort()
        if INDEX_NAME not in filenames:
            continue
        for record in _read_jsonl(os.path.join(dirpath, INDEX_NAME)):
            name = record.get("file")
            if not isinstance(name, str) or not name.lower().endswith((".jpg", ".jpeg")):
                continue
            full = os.path.join(dirpath, name)
            if not _inside(root_real, full):
                continue
            rel = os.path.relpath(os.path.realpath(full), root_real).replace(os.sep, "/")
            yield rel, full, record


BOX_LABELS = ("person", "no_person")
BOX_SOURCES = ("model", "drawn")
MAX_BOXES = 200
MAX_MODEL_LEN = 32


def _unit(value):
    number = _number(value)
    return None if number is None or not math.isfinite(number) else min(1.0, max(0.0, number))


def _norm_box(values):
    """``[x1, y1, x2, y2]`` clamped to 0-1 and ordered, or None when it is not a box."""
    if not isinstance(values, (list, tuple)) or len(values) != 4:
        return None
    coords = [_unit(v) for v in values]
    if None in coords:
        return None
    x1, x2 = sorted(coords[0::2])
    y1, y2 = sorted(coords[1::2])
    return [x1, y1, x2, y2] if x2 > x1 and y2 > y1 else None


def parse_index_boxes(value):
    """The ``boxes`` field of an index record: ``[x1,y1,x2,y2,score,model]`` entries.

    None when the field is absent or not a list (the frame is labeled whole, as before);
    otherwise a tuple of the well-formed entries, dropping the others, so a collector's
    bad row cannot break the page.
    """
    if not isinstance(value, list):
        return None
    out = []
    for entry in value[:MAX_BOXES]:
        if not isinstance(entry, (list, tuple)) or len(entry) != 6:
            continue
        box = _norm_box(entry[:4])
        score = _unit(entry[4])
        model = entry[5]
        if box is None or score is None or not isinstance(model, str) or not model.strip():
            continue
        out.append((*box, score, model.strip()[:MAX_MODEL_LEN]))
    return tuple(out)


def parse_index_models(value):
    """The ``models`` field of an index record: names of the models that ran on the frame.

    None when absent (old format: only models with a box are known to have run), else the
    set of names, which may be empty or name models without any box.
    """
    if not isinstance(value, list):
        return None
    return frozenset(m.strip()[:MAX_MODEL_LEN] for m in value if isinstance(m, str) and m.strip())


def clean_box_labels(frame, boxes):
    """Validate the operator's box verdicts for ``frame`` into label-file entries.

    ``boxes`` is a list of ``{"label", "source", ...}``: ``source`` "model" names the
    frame's detector box by ``index`` (its coordinates, model and score come from the
    index, never from the client); "drawn" carries its own ``box``. Raises ValueError on
    anything malformed. Returns ``[{"box", "label", "source"[, "model", "score"]}]``.
    """
    if boxes is None:
        return []
    if not isinstance(boxes, list) or len(boxes) > MAX_BOXES:
        raise ValueError("boxes must be a list")
    out = []
    for item in boxes:
        if not isinstance(item, dict):
            raise ValueError("box must be an object")
        label, source = item.get("label"), item.get("source")
        if label not in BOX_LABELS or source not in BOX_SOURCES:
            raise ValueError("bad box label or source")
        if source == "model":
            index = item.get("index")
            known = frame.boxes or ()
            if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(known):
                raise ValueError("bad model box index")
            *coords, score, model = known[index]
            out.append({"box": coords, "label": label, "source": "model",
                        "model": model, "score": score})
        else:
            box = _norm_box(item.get("box"))
            if box is None:
                raise ValueError("bad drawn box")
            out.append({"box": box, "label": label, "source": "drawn"})
    return out


def suggest_label(boxes):
    """Whole-frame label the box verdicts imply, or None when they say nothing.

    Any person box makes the frame ``person``; boxes that are all ``no_person`` make it
    ``no_person``. Only a suggestion: a label the operator typed is never overridden.
    """
    labels = [b.get("label") for b in boxes or ()]
    if "person" in labels:
        return "person"
    return "no_person" if labels and all(x == "no_person" for x in labels) else None


def _verdict(record):
    return str(record["verdict"]) if "verdict" in record else None


def load_frames(dataset_dir):
    """Every indexed JPEG under ``dataset_dir``, one per image hash. Read-only.

    Records whose file is missing, unreadable, not a JPEG name or resolving outside
    the dataset (``..``, absolute names, symlinks) are skipped silently: a collected
    dataset is expected to have gaps where retention pruned a frame.
    """
    frames = []
    seen = set()
    for rel, full, record in _index_records(os.path.realpath(dataset_dir)):
        if not os.path.isfile(full):
            continue
        try:
            sha = _sha256(full)
        except OSError:
            continue
        if sha in seen:
            continue
        seen.add(sha)
        camera = record.get("camera")
        frames.append(Frame(
            path=rel, sha256=sha,
            source="review" if "verdict" in record else "sent",
            camera=str(camera) if camera else None,
            ts=_number(record.get("ts")),
            score=_number(record.get("person")),
            verdict=_verdict(record),
            sample_rate=_sample_rate(record.get("sample_rate")),
            boxes=parse_index_boxes(record.get("boxes")),
        ))
    return frames


def index_meta(dataset_dir):
    """``{rel path: {"ts", "verdict", "sample_rate"}}`` from the indexes, no hashing.

    What the stats need beyond a label line (which carries only path, score, camera and
    source): cheap enough to reread on every ``/stats`` request.
    """
    meta = {}
    for rel, _, record in _index_records(os.path.realpath(dataset_dir)):
        meta[rel] = {"ts": _number(record.get("ts")), "verdict": _verdict(record),
                     "sample_rate": _sample_rate(record.get("sample_rate")),
                     "index_boxes": parse_index_boxes(record.get("boxes")),
                     "index_models": parse_index_models(record.get("models"))}
    return meta


def latest_labels(dataset_dir):
    """``{sha256: latest label record}``; an undo back to unlabeled drops the hash."""
    latest = {}
    for record in _read_jsonl(os.path.join(dataset_dir, LABELS_NAME)):
        sha = record.get("sha256")
        if isinstance(sha, str):
            latest[sha] = record
    return {sha: rec for sha, rec in latest.items() if rec.get("label") in LABELS}


def teacher_scores(dataset_dir):
    """``{sha256: teacher person score}`` from ``teacher.jsonl``; latest line wins."""
    scores = {}
    for record in _read_jsonl(os.path.join(dataset_dir, TEACHER_NAME)):
        sha, person = record.get("sha256"), _number(record.get("person"))
        if isinstance(sha, str) and person is not None:
            scores[sha] = person
    return scores


def build_queue(frames, labeled, *, seed=None, low_sample=None, teacher=None):
    """Unlabeled frames in review order. Pure apart from the seeded shuffle.

    Frames a teacher model has scored come first, biggest disagreement with the
    production score first: after :mod:`tapo_monitor.autolabel` has labeled every
    frame both models agree on, what is left is exactly where one of them is wrong.
    Then the gray zone (the threshold's own uncertainty), a random sample of low scores
    (possible misses), high scores (possible false alarms, nearest the gray zone first)
    and frames without a score.
    """
    rng = random.Random(seed)
    teacher = teacher or {}
    disputed = []
    by_band = {name: [] for name in BANDS}
    for frame in frames:
        if frame.sha256 in labeled:
            continue
        if frame.sha256 in teacher:
            disputed.append(frame)
        else:
            by_band[band(frame.score)].append(frame)
    disputed.sort(key=lambda f: (-abs(teacher[f.sha256] - (0.5 if f.score is None
                                                           else f.score)), f.path))
    by_band["gray"].sort(key=lambda f: (f.ts or 0.0, f.path))
    low = sorted(by_band["low"], key=lambda f: f.path)
    rng.shuffle(low)
    if low_sample is not None:
        low = low[:max(0, int(low_sample))]
    by_band["high"].sort(key=lambda f: (f.score, f.path))
    by_band["none"].sort(key=lambda f: (f.ts or 0.0, f.path))
    return disputed + by_band["gray"] + low + by_band["high"] + by_band["none"]


class LabelSession:
    """One labeling run over a dataset: the queue, the label file, the undo stack.

    Thread-safe: the HTTP server is threaded and every mutation holds one lock.
    """

    def __init__(self, dataset_dir, *, seed=None, low_sample=None, night=None,
                 scorer_url=None, lang=DEFAULT_LANG, scorer_token_env="TAPO_SCORER_TOKEN"):
        self.dataset_dir = dataset_dir
        self.lang = lang if lang in STRINGS else DEFAULT_LANG
        self.scorer_url = scorer_url   # scoring service for the person-box overlay, or None
        self.scorer_token_env = scorer_token_env   # NAME of the env var with its token
        self._boxes: dict[str, dict | None] = {}
        self._boxes_lock = threading.Lock()
        self.night = night   # (camera, ts) -> bool for the /stats day/night split, or None
        self.root_real = os.path.realpath(dataset_dir)
        self.frames = {f.path: f for f in load_frames(dataset_dir)}
        self._labeled = latest_labels(dataset_dir)
        self._teacher = teacher_scores(dataset_dir)
        self._queue = build_queue(self.frames.values(), self._labeled,
                                  seed=seed, low_sample=low_sample, teacher=self._teacher)
        self._history: list[tuple] = []
        self._lock = threading.Lock()

    def pending(self):
        with self._lock:
            return list(self._queue)

    def next_frame(self):
        with self._lock:
            return self._queue[0] if self._queue else None

    def _frame(self, path):
        frame = self.frames.get(path)
        if frame is None:
            raise KeyError(path)
        return frame

    def _append(self, frame, label, now, *, undo=False, boxes=None):
        record = {"path": frame.path, "sha256": frame.sha256, "label": label,
                  "labeled_at": float(time.time() if now is None else now),
                  "score": frame.score, "camera": frame.camera, "source": frame.source}
        if boxes:
            record["boxes"] = boxes
        if undo:
            record["undo"] = True
        with open(os.path.join(self.dataset_dir, LABELS_NAME), "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
        return record

    def label(self, path, label, *, now=None, boxes=None):
        """Append one verdict for ``path`` and drop it from the queue.

        ``boxes`` (box-labeled frames only, see :func:`clean_box_labels`) are stored beside
        the verdict. ``label=None`` takes the one the boxes suggest; an explicit label is
        always kept as given.
        """
        with self._lock:
            frame = self._frame(path)
            box_labels = clean_box_labels(frame, boxes)
            if label is None:
                label = suggest_label(box_labels)
            if label not in LABELS:
                raise ValueError(f"unknown label {label!r}")
            record = self._append(frame, label, now, boxes=box_labels)
            previous = self._labeled.get(frame.sha256)
            self._labeled[frame.sha256] = record
            position = next((i for i, f in enumerate(self._queue) if f.path == path), None)
            if position is not None:
                del self._queue[position]
            self._history.append(("label", frame, previous, position))
            return record

    def skip(self, path):
        """Move ``path`` to the back of the queue; nothing is written."""
        with self._lock:
            frame = self._frame(path)
            position = next((i for i, f in enumerate(self._queue) if f.path == path), None)
            if position is None:
                return
            del self._queue[position]
            self._queue.append(frame)
            self._history.append(("skip", frame, None, position))

    def undo(self, *, now=None):
        """Revert the last label or skip. A label undo is a new line, never an edit."""
        with self._lock:
            if not self._history:
                return None
            entry = self._history.pop()
            kind, frame, previous, position = entry
            if kind == "skip":
                # The frame may have been labeled from another tab meanwhile: nothing to move.
                if frame in self._queue:
                    self._queue.remove(frame)
                    self._queue.insert(position, frame)
                return frame
            restored = previous.get("label") if previous else UNLABELED
            try:
                record = self._append(frame, restored, now, undo=True,
                                      boxes=previous.get("boxes") if previous else None)
            except OSError:
                # Nothing was written: keep the entry so memory and file stay in step.
                self._history.append(entry)
                raise
            if previous:
                self._labeled[frame.sha256] = record
            else:
                self._labeled.pop(frame.sha256, None)
                # Back to the front: the operator pressed undo to look at it again.
                self._queue.insert(0, frame)
            return frame

    def state(self):
        with self._lock:
            frame = self._queue[0] if self._queue else None
            view = _frame_view(frame)
            if view is not None:
                view["teacher"] = self._teacher.get(frame.sha256)
            return {"frame": view, "remaining": len(self._queue),
                    "labeled": len(self._labeled), "can_undo": bool(self._history)}

    def person_boxes(self, rel):
        """Person boxes the scorer sees in an indexed frame, cached per file.

        ``{"boxes", "scores", "w", "h"}`` (boxes in pixels of a ``w``x``h`` frame), or None
        when the overlay is off, the frame is unknown or the scorer fails. Never raises:
        labeling must work without the boxes. Failures are not cached.
        """
        if not self.scorer_url:
            return None
        full = self.image_path(rel)
        if full is None:
            return None
        with self._boxes_lock:
            if rel in self._boxes:
                return self._boxes[rel]
        try:
            result = scorer.score_image(self.scorer_url, full,
                                        token=scorer.resolve_token(self.scorer_token_env))
            boxes = result.get("person_boxes") if isinstance(result, dict) else None
            scores = result.get("person_scores") if isinstance(result, dict) else None
            w, h = result.get("w"), result.get("h")
            if (not isinstance(boxes, list) or not isinstance(scores, list)
                    or len(boxes) != len(scores) or not _number(w) or not _number(h)
                    or w <= 0 or h <= 0):
                return None
            out = {"boxes": [[float(v) for v in box] for box in boxes],
                   "scores": [float(v) for v in scores], "w": w, "h": h}
        except Exception as exc:  # noqa: BLE001 - a bad scorer answer must not break labeling
            log.warning("scorer overlay failed for %s: %s", rel, exc)
            return None
        with self._boxes_lock:
            self._boxes[rel] = out
        return out

    def image_path(self, rel):
        """Absolute path of an indexed frame inside the dataset, or None."""
        frame = self.frames.get(rel)
        if frame is None:
            return None
        full = os.path.join(self.root_real, *frame.path.split("/"))
        return full if _inside(self.root_real, full) and os.path.isfile(full) else None


def _frame_view(frame):
    if frame is None:
        return None
    when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(frame.ts)) if frame.ts else None
    return {"path": frame.path, "camera": frame.camera, "ts": frame.ts, "time": when,
            "source": frame.source, "verdict": frame.verdict, "score": frame.score,
            "band": band(frame.score),
            "boxes": None if frame.boxes is None else [list(b) for b in frame.boxes]}


# ── stats ────────────────────────────────────────────────────────────────────

# A slice's best threshold needs this many decided frames with a score, and this many of
