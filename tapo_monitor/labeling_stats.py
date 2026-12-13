"""False-alarm, miss and incident statistics over the labeled frames.

Split out of :mod:`tapo_monitor.labeling`, which re-exports everything.
"""

from __future__ import annotations

import math
import os
import re
import statistics
import time

from . import incident, sentlog
from .labeling_store import (
    BANDS,
    BOX_LABELS,
    LABELS,
    _index_records,
    _norm_box,
    _number,
    _sample_rate,
    _verdict,
    band,
    index_meta,
    latest_labels,
)

# each class, before it reads as a recommendation. Below that it is marked "too few
# labels": on a handful of frames the minimum-error cut sits wherever one odd frame is.
MIN_SUPPORT_DECIDED = 20
MIN_SUPPORT_PER_CLASS = 5
DAY_NIGHT = ("day", "night", "unknown")


BOX_SCORE = 0.45      # a model box counts as a detection from this score
BOX_IOU = 0.3         # a drawn person is found when a detection overlaps it this much
SMALL_HEIGHT = 0.10   # "small person": drawn box height below this (frame fraction)


def iou(a, b):
    """Intersection over union of two ``[x1, y1, x2, y2]`` boxes. Pure."""
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    if w <= 0 or h <= 0:
        return 0.0
    inter = w * h
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def _recall_block():
    return {"people": 0, "found": 0, "missed": 0, "small": 0, "small_found": 0,
            "small_missed": 0, "false_boxes": 0, "true_boxes": 0,
            "inferred": 0}


def box_stats(records, *, box_score=BOX_SCORE, box_iou=BOX_IOU):
    """Box verdicts of the labeled frames: per model and the hand-drawn ones.

    None when no label carries boxes. Records are label lines (latest per frame), so a
    relabeled or undone frame counts once, with its current boxes.
    """
    models: dict[str, dict[str, int]] = {}
    drawn = {"person": 0, "no_person": 0}
    recall: dict[str, dict[str, int]] = {}
    frames = 0
    for rec in records:
        boxes = rec.get("boxes")
        if not isinstance(boxes, list) or not boxes:
            continue
        counted = False
        index_boxes = rec.get("index_boxes") or ()
        # With a ``models`` field, exactly the models that ran count (one that found nothing
        # misses). Without it (old format) a model counts only if the index holds a box of
        # it, and its recall may be overstated.
        listed = rec.get("index_models")
        present = set(listed) if listed is not None else {b[5] for b in index_boxes}
        for item in boxes:
            if (isinstance(item, dict) and item.get("source") != "drawn"
                    and item.get("label") in BOX_LABELS):
                block = recall.setdefault(str(item.get("model") or "unknown"),
                                          _recall_block())
                score = _number(item.get("score"))
                if item["label"] == "no_person" and score is not None and score >= box_score:
                    block["false_boxes"] += 1
                elif item["label"] == "person":
                    block["true_boxes"] += 1
            if not (isinstance(item, dict) and item.get("source") == "drawn"
                    and item.get("label") == "person"):
                continue
            target = _norm_box(item.get("box"))
            if target is None:
                continue
            small = target[3] - target[1] < SMALL_HEIGHT
            for model in present:
                block = recall.setdefault(model, _recall_block())
                hit = any(b[5] == model and b[4] >= box_score
                          and iou(target, b[:4]) >= box_iou
                          for b in index_boxes)
                block["people"] += 1
                if listed is None:
                    block["inferred"] += 1
                block["found" if hit else "missed"] += 1
                if small:
                    block["small"] += 1
                    block["small_found" if hit else "small_missed"] += 1
        for item in boxes:
            if not isinstance(item, dict) or item.get("label") not in BOX_LABELS:
                continue
            counted = True
            if item.get("source") == "drawn":
                drawn[item["label"]] += 1
            else:
                name = str(item.get("model") or "unknown")
                row = models.setdefault(name, {"person": 0, "no_person": 0})
                row[item["label"]] += 1
        frames += counted
    if not frames:
        return None
    return {"frames": frames, "models": dict(sorted(models.items())), "drawn": drawn,
            "recall": dict(sorted(recall.items())),
            "params": {"score": box_score, "iou": box_iou, "small_height": SMALL_HEIGHT}}


def _rate(part, whole):
    return part / whole if whole else None


def _verdict_block(records):
    """Decided review frames of one verdict: persons among them, sampled ones scaled."""
    person = sum(1 for r in records if r["label"] == "person")
    block = {"person": person, "decided": len(records), "rate": _rate(person, len(records)),
             "sampled": sum(1 for r in records if r["sample_rate"]),
             "estimated_person": None, "estimated_decided": None}
    if block["sampled"]:
        # A sampled frame stands for 1/sample_rate dropped frames. An estimate, and one
        # that only covers the part of the sample that has been labeled.
        weights = [(r, 1 / r["sample_rate"] if r["sample_rate"] else 1.0) for r in records]
        block["estimated_person"] = sum(w for r, w in weights if r["label"] == "person")
        block["estimated_decided"] = sum(w for _, w in weights)
    return block


def _summarize(records):
    counts = dict.fromkeys(LABELS, 0)
    fa_no = fa_decided = miss_yes = miss_decided = 0
    review = {}
    for rec in records:
        label = rec["label"]
        counts[label] += 1
        if label == "unsure":
            continue
        if rec.get("source") == "review":
            miss_decided += 1
            miss_yes += label == "person"
            review.setdefault(rec.get("verdict") or "unknown", []).append(rec)
        else:
            fa_decided += 1
            fa_no += label == "no_person"
    counts["total"] = len(records)
    return {
        "counts": counts,
        "false_alarms": {"no_person": fa_no, "decided": fa_decided,
                         "rate": _rate(fa_no, fa_decided)},
        "misses": {"person": miss_yes, "decided": miss_decided,
                   "rate": _rate(miss_yes, miss_decided)},
        # A person in a held frame is a hold error (corroboration waited on a real
        # subject); a person in a dropped frame is a real miss.
        "verdicts": {name: _verdict_block(review[name])
                     for name in sorted(review, key=lambda v: (v != "hold", v != "drop", v))},
    }


def best_threshold(pairs):
    """Threshold on ``score >= t`` with the fewest errors over ``(score, is_person)``.

    Candidates are the labeled scores themselves. Ties go to the lower threshold, i.e.
    fewer misses: a missed person costs more than one more photo to glance at.
    ``supported`` says whether there were enough labels of both classes to trust it.
    """
    pairs = [(float(s), bool(p)) for s, p in pairs]
    persons = sum(1 for _, p in pairs if p)
    result = {"threshold": None, "errors": None, "false_alarms": None, "misses": None,
              "accuracy": None, "n": len(pairs), "person": persons,
              "no_person": len(pairs) - persons,
              "supported": (len(pairs) >= MIN_SUPPORT_DECIDED
                            and min(persons, len(pairs) - persons) >= MIN_SUPPORT_PER_CLASS)}
    if not pairs:
        return result
    best = None
    for t in sorted({s for s, _ in pairs}):
        fp = sum(1 for s, p in pairs if s >= t and not p)
        fn = sum(1 for s, p in pairs if s < t and p)
        if best is None or fp + fn < best[1] + best[2]:
            best = (t, fp, fn)
    assert best is not None
    t, fp, fn = best
    result.update(threshold=t, errors=fp + fn, false_alarms=fp, misses=fn,
                  accuracy=1 - (fp + fn) / len(pairs))
    return result


def _best(records):
    return best_threshold((r["score"], r["label"] == "person") for r in records
                          if r["score"] is not None and r["label"] != "unsure")


def _slice(records):
    block = _summarize(records)
    block["threshold"] = _best(records)
    return block


def _camera(rec):
    return str(rec.get("camera") or "unknown")


def night_classifier(app, *, is_night=None):
    """``(camera, ts) -> bool``: night as the daemon would have judged it for a frame.

    Site night from :func:`tapo_monitor.replay.default_is_night` (the configured
    location, in the site's timezone; ``is_night(ts)`` replaces it, e.g. in tests), then
    the camera's own ``schedule`` via :func:`tapo_monitor.daemon.effective_night`. A
    camera missing from the config gets the site's night. Imported here, not at the top:
    only ``--config`` needs the daemon, the labeling page never does.
    """
    from . import daemon, replay

    site = is_night if is_night is not None else replay.default_is_night(app)
    cameras = {cfg.name: cfg for cfg in app.cameras}

    def night(camera, ts):
        astronomical = bool(site(ts))
        cfg = cameras.get(camera)
        return daemon.effective_night(cfg, astronomical) if cfg is not None else astronomical

    return night


def parse_camera_aliases(items):
    """``["OLD=NEW", ...]`` -> ``{"OLD": "NEW"}``; ValueError on a malformed item."""
    aliases = {}
    for item in items or ():
        old, sep, new = str(item).partition("=")
        old, new = old.strip(), new.strip()
        if not sep or not old or not new:
            raise ValueError(f"camera alias {item!r}: expected OLD=NEW")
        aliases[old] = new
    return aliases


def _aliased(camera, aliases):
    return aliases.get(camera, camera) if aliases and camera else camera


def compute_stats(dataset_dir, *, night=None, aliases=None, box_score=BOX_SCORE,
                  box_iou=BOX_IOU):
    """Label counts, false-alarm and miss estimates, per band/camera, best threshold.

    Review frames are also split by their index ``verdict`` (hold / drop). With
    ``night(camera, ts) -> bool`` (see :func:`night_classifier`) a ``day_night`` section
    repeats the summary and best threshold for day, night and frames without a time,
    and per camera for day and night. ``aliases`` (``{old: new}``) counts the records of a
    renamed camera under its new name in every table.
    """
    records = list(latest_labels(dataset_dir).values())
    meta = index_meta(dataset_dir)
    for rec in records:
        if aliases and rec.get("camera"):
            rec["camera"] = _aliased(str(rec["camera"]), aliases)
        rec["score"] = _number(rec.get("score"))
        # A label line carries no time or verdict; its frame's index record does.
        known = meta.get(rec.get("path"))
        if known is None:
            known = {"ts": _number(rec.get("ts")), "verdict": rec.get("verdict"),
                     "sample_rate": _sample_rate(rec.get("sample_rate")),
                     "index_boxes": None, "index_models": None}
        rec.update(known)
    stats = _summarize(records)
    stats["bands"] = {name: _summarize([r for r in records if band(r["score"]) == name])
                      for name in BANDS}
    cameras = sorted({_camera(r) for r in records})
    stats["cameras"] = {cam: _summarize([r for r in records if _camera(r) == cam])
                        for cam in cameras}
    auto = sum(1 for r in records if str(r.get("by") or "").startswith("auto"))
    stats["by"] = {"auto": auto, "human": len(records) - auto}
    stats["threshold"] = _best(records)
    boxes = box_stats(records, box_score=box_score, box_iou=box_iou)
    if boxes:
        stats["boxes"] = boxes
    if night is not None:
        for rec in records:
            rec["daypart"] = ("unknown" if rec["ts"] is None
                              else "night" if night(rec.get("camera"), rec["ts"]) else "day")
        parts = {name: _slice([r for r in records if r["daypart"] == name])
                 for name in DAY_NIGHT}
        parts["cameras"] = {
            cam: {name: _slice([r for r in records
                                if _camera(r) == cam and r["daypart"] == name])
                  for name in ("day", "night")}
            for cam in cameras}
        parts["min_support"] = {"decided": MIN_SUPPORT_DECIDED,
                                "per_class": MIN_SUPPORT_PER_CLASS}
        stats["day_night"] = parts
    stats["incidents"] = incident_stats(dataset_dir, night=night, aliases=aliases)
    return stats


# ── incidents ────────────────────────────────────────────────────────────────

# Without an incident ID, frames of one camera further apart than this start a new
# incident. Above the alert cooldown (120 s): a subject still in view when the cooldown
# ends is photographed again 120-150 s after the last alert, and that is the same visit.
# Above the sampler's group_gap (90 s), the daemon's own "same event group" rule; inside
# a visit the sampler grabs a frame every 30 s, so a longer silence means the scene went
# quiet. Two visits closer than this merge into one: that can hide a miss behind an
# alerted neighbour, never invent one, so the missed count errs low.
INCIDENT_GAP = 150.0
# Older sent records carry no event start, but their caption does: the daemon prints the
# camera's event start in the host's local time. It is read back in this machine's local
# time and trusted only up to this long before the frame, so a host in another timezone
# yields no start rather than a wrong one (real sends follow their event within minutes).
CAPTION_START_MAX_AGE = 3600.0
_CAPTION_TIME = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")
INCIDENT_STATUSES = ("person", "no_person", "unsure", "unlabeled")
REVIEW_VERDICTS = ("hold", "drop", "shadow")
# A sent frame from before the sent log named its delivery path.
UNKNOWN_PATH = "unknown"


def _incident_start(value):
    """The event start encoded in an incident ID (``<camera>-<start>``), or None."""
    try:
        return float(incident.parse(value)[1])
    except ValueError:
        return None


def caption_start(caption, ts):
    """The event start printed in a sent frame's caption as epoch seconds, or None.

    Pure apart from the local timezone.
    """
    found = _CAPTION_TIME.findall(caption) if isinstance(caption, str) else []
    if not found or ts is None:
        return None
    try:
        start = time.mktime(time.strptime(found[-1], "%Y-%m-%d %H:%M:%S"))
    except (ValueError, OverflowError):
        return None
    return start if 0 <= ts - start <= CAPTION_START_MAX_AGE else None


def incident_frames(dataset_dir, labels=None, aliases=None):
    """Every indexed frame as a dict for :func:`group_incidents`, labeled or not. Read-only.

    ``host`` is the directory holding the host's logs (``<host>/sent-log/index.jsonl``).
    A record without ``camera`` (older hosts) takes the host's camera when every other
    record of that host names the same one, else None. ``labels`` is ``{path: label}``;
    no hashing, so it stays cheap enough for every ``/stats`` request. A sent record
    without ``delivered`` counts as delivered: the sent log writes False only when
    delivery failed. ``send_path`` is the delivery path a sent record names (its index
    ``path``), else None. ``aliases`` (``{old: new}``) renames cameras before the
    host's single camera is inferred.
    """
    labels = labels or {}
    frames = []
    for rel, _, record in _index_records(os.path.realpath(dataset_dir)):
        camera = record.get("camera")
        ident = record.get("incident")
        ts = _number(record.get("ts"))
        frames.append({
            "path": rel, "host": "/".join(rel.split("/")[:-2]),
            "camera": _aliased(str(camera), aliases) if camera else None,
            "ts": ts,
            "incident": str(ident) if ident else None,
            "event_start": _number(record.get("event_start")),
            "caption_start": caption_start(record.get("caption"), ts),
            "source": "review" if "verdict" in record else "sent",
            "verdict": _verdict(record),
            "delivered": "verdict" not in record and record.get("delivered", True) is not False,
            "send_path": (str(record["path"]) if "verdict" not in record and record.get("path")
                          else None),
            "label": labels.get(rel),
        })
    named = {}
    for frame in frames:
        if frame["camera"]:
            named.setdefault(frame["host"], set()).add(frame["camera"])
    for frame in frames:
        if frame["camera"] is None and len(named.get(frame["host"], ())) == 1:
            frame["camera"] = next(iter(named[frame["host"]]))
    return frames


def group_incidents(frames, gap=INCIDENT_GAP):
    """Frames grouped into incidents per host and camera. Pure.

    A frame with an ``incident`` ID joins that incident. A frame without one joins the
    camera's previous incident (with or without an ID) when it is at most ``gap`` seconds
    after that incident's last frame, else starts a new one. An ID frame arriving within
    ``gap`` of an incident that has no ID yet adopts it: in a period where only some
    paths wrote IDs, the same visit is not counted once per path. Frames with neither a
    time nor an ID cannot be placed and are left out. Returns ``[{"id", "host",
    "camera", "frames"}]``.
    """
    cameras = {}
    for frame in frames:
        if frame["ts"] is None and not frame["incident"]:
            continue
        cameras.setdefault((frame["host"], frame["camera"] or ""), []).append(frame)
    out = []
    for (host, camera), items in sorted(cameras.items()):
        items.sort(key=lambda f: (f["ts"] is None, f["ts"] or 0.0))

        def new(ident, host=host, camera=camera):
            out.append({"id": ident, "host": host, "camera": camera or None,
                        "frames": [], "last": None})
            return out[-1]

        by_id = {}
        current = None
        for frame in items:
            ts, ident = frame["ts"], frame["incident"]
            near = (current is not None and ts is not None and current["last"] is not None
                    and ts - current["last"] <= gap)
            if ident:
                inc = by_id.get(ident)
                if inc is None and near and current["id"] is None:
                    inc = current
                    inc["id"] = ident
                elif inc is None:
                    inc = new(ident)
                by_id[ident] = inc
            else:
                inc = current if near else new(None)
            inc["frames"].append(frame)
            if ts is not None:
                inc["last"] = ts if inc["last"] is None else max(inc["last"], ts)
            current = inc
    for inc in out:
        del inc["last"]
    return out


def summarize_incident(inc):
    """Status, alert and timing of one incident from :func:`group_incidents`. Pure.

    ``status``: ``person`` when any frame is labeled person, ``no_person`` when every
    labeled frame is no_person, ``unsure`` when labeled otherwise, else ``unlabeled``.
    ``alerted``: a delivered sent frame. ``start``: the camera's event start (a frame's
    ``event_start``, else the one in the incident ID, else the earliest caption time),
    else the first frame's time; ``start_source`` says which. ``delay`` runs from there
    to the first delivered sent frame, and ``first_path`` is the delivery path that sent
    that frame (``unknown`` when its record names none; None when not alerted).
    """
    frames = inc["frames"]
    labels = [f["label"] for f in frames if f["label"]]
    if "person" in labels:
        status = "person"
    elif labels and all(label == "no_person" for label in labels):
        status = "no_person"
    else:
        status = "unsure" if labels else "unlabeled"
    event = [f["event_start"] for f in frames if f["event_start"] is not None]
    captions = [f["caption_start"] for f in frames if f.get("caption_start") is not None]
    times = [f["ts"] for f in frames if f["ts"] is not None]
    start, source = None, None
    for candidate, name in ((min(event) if event else None, "event"),
                            (_incident_start(inc["id"]) if inc["id"] else None, "incident_id"),
                            (min(captions) if captions else None, "caption"),
                            (min(times) if times else None, "first_frame")):
        if candidate is not None:
            start, source = candidate, name
            break
    alerts = [f for f in frames if f["source"] == "sent" and f["delivered"]]
    alert_times = [f["ts"] for f in alerts if f["ts"] is not None]
    delay = min(alert_times) - start if alert_times and start is not None else None
    first_path = None
    if alerts:
        first = min(alerts, key=lambda f: (f["ts"] is None, f["ts"] or 0.0))
        first_path = first.get("send_path") or UNKNOWN_PATH
    verdicts = {}
    for frame in frames:
        if frame["source"] == "review":
            entry = verdicts.setdefault(frame["verdict"] or "unknown",
                                        {"frames": 0, "person": 0})
            entry["frames"] += 1
            entry["person"] += frame["label"] == "person"
    return {"id": inc["id"], "host": inc["host"], "camera": inc["camera"],
            "start": start, "start_source": source, "status": status,
            "frames": len(frames), "labeled": len(labels), "alerted": bool(alerts),
            "delay": delay, "first_path": first_path, "verdicts": verdicts}


def _percentile(values, fraction):
    """Nearest-rank percentile of sorted ``values``, or None when empty."""
    if not values:
        return None
    return values[max(0, math.ceil(fraction * len(values)) - 1)]


def _delay_block(incidents):
    """``n``, ``from_event_start``, median and p90 of the incidents' alert delays. Pure."""
    timed = [i for i in incidents if i["delay"] is not None]
    delays = sorted(i["delay"] for i in timed)
    return {"n": len(delays),
            "from_event_start": sum(1 for i in timed if i["start_source"] != "first_frame"),
            "median": statistics.median(delays) if delays else None,
            "p90": _percentile(delays, 0.9)}


def _path_order(name):
    """Sort key: the daemon's delivery paths in their order, others by name, unknown last."""
    if name in sentlog.SEND_PATHS:
        return (0, sentlog.SEND_PATHS.index(name), name)
    return (2 if name == UNKNOWN_PATH else 1, 0, name)


def _first_alert_block(incidents):
    """Per delivery path of the first delivered frame: how many alerted incidents it
    opened, their share and their delay from event start. Over every alerted incident,
    labeled or not: which path is late does not depend on a label. Pure."""
    alerted = [i for i in incidents if i["alerted"]]
    paths = {}
    for inc in alerted:
        paths.setdefault(inc.get("first_path") or UNKNOWN_PATH, []).append(inc)
    return {name: {"incidents": len(paths[name]),
                   "share": _rate(len(paths[name]), len(alerted)),
                   "delay": _delay_block(paths[name])}
            for name in sorted(paths, key=_path_order)}


def _incident_block(incidents):
    """Counts, miss and false-alarm rates and alert delay over some incidents. Pure."""
    counts = dict.fromkeys(INCIDENT_STATUSES, 0)
    for inc in incidents:
        counts[inc["status"]] += 1
    person = [i for i in incidents if i["status"] == "person"]
    missed = [i for i in person if not i["alerted"]]
    alerted = [i for i in incidents if i["alerted"]]
    decided = [i for i in alerted if i["status"] in ("person", "no_person")]
    false_alarms = sum(1 for i in decided if i["status"] == "no_person")
    # Which review verdicts the frames of missed incidents had: a person in a held frame
    # means the hold swallowed the visit, one only in dropped frames the threshold did.
    verdicts = {}
    for inc in missed:
        names = inc["verdicts"] or {"none": {"frames": 0, "person": 0}}
        for name, entry in names.items():
            block = verdicts.setdefault(name, {"incidents": 0, "frames": 0,
                                               "person_incidents": 0})
            block["incidents"] += 1
            block["frames"] += entry["frames"]
            block["person_incidents"] += entry["person"] > 0
    order = {name: i for i, name in enumerate(REVIEW_VERDICTS)}
    return {
        "total": len(incidents), "counts": counts,
        "labeled": len(incidents) - counts["unlabeled"],
        "alerted": len(alerted),
        "person_alerted": len(person) - len(missed),
        "missed": {"count": len(missed), "person": len(person),
                   "rate": _rate(len(missed), len(person))},
        "false_alarms": {"count": false_alarms, "decided": len(decided),
                         "rate": _rate(false_alarms, len(decided))},
        "delay": _delay_block([i for i in person if i["alerted"]]),
        "missed_verdicts": {name: verdicts[name] for name in
                            sorted(verdicts, key=lambda v: (order.get(v, len(order)), v))},
        "first_alert": _first_alert_block(incidents),
    }


def _daypart(night, inc):
    if inc["start"] is None:
        return "unknown"
    return "night" if night(inc["camera"], inc["start"]) else "day"


def incident_stats(dataset_dir, *, night=None, gap=INCIDENT_GAP, aliases=None):
    """Quality per incident rather than per frame: the ``incidents`` stats section.

    Every indexed frame counts, labeled or not (a delivery matters even when nobody
    labeled its frame). Overall, per camera and, with ``night`` (see
    :func:`night_classifier`, applied to the incident start), per day and night; plus
    the missed person incidents themselves.
    """
    labels = {rec.get("path"): rec["label"] for rec in latest_labels(dataset_dir).values()}
    frames = incident_frames(dataset_dir, labels, aliases)
    incidents = [summarize_incident(inc) for inc in group_incidents(frames, gap)]
    result = {"gap_seconds": gap, "frames": len(frames), "all": _incident_block(incidents)}
    cameras = sorted({_camera(i) for i in incidents})
    result["cameras"] = {cam: _incident_block([i for i in incidents if _camera(i) == cam])
                         for cam in cameras}
    if night is not None:
        for inc in incidents:
            inc["daypart"] = _daypart(night, inc)
        result["day_night"] = {name: _incident_block([i for i in incidents
                                                      if i["daypart"] == name])
                               for name in DAY_NIGHT}
    result["missed"] = [
        {key: inc[key] for key in ("id", "host", "camera", "start", "frames", "verdicts")}
        for inc in sorted(incidents, key=lambda i: (i["start"] or 0.0, _camera(i)))
        if inc["status"] == "person" and not inc["alerted"]]
    return result
