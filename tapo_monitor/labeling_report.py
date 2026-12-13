"""Text and HTML-table formatting of the labeling statistics.

Split out of :mod:`tapo_monitor.labeling`, which re-exports everything.
"""

from __future__ import annotations

from .labeling_i18n import DEFAULT_LANG, tr
from .labeling_stats import DAY_NIGHT, MIN_SUPPORT_DECIDED, MIN_SUPPORT_PER_CLASS, _rate
from .labeling_store import BANDS


def _pct(value):
    return "n/a" if value is None else f"{value * 100:.1f}%"


def _part(name, lang):
    """Display name of a day/night slice (``unknown`` included)."""
    return tr(lang, "d_" + name)


def _stats_rows(stats, lang=DEFAULT_LANG):
    """``(name, labeled, person, no_person, unsure, false alarms, misses)`` rows."""
    rows = []
    groups = [(tr(lang, "r_all"), stats)]
    groups += [(tr(lang, "r_band", name=name), stats["bands"][name]) for name in BANDS]
    groups += [(tr(lang, "r_camera", name=name), block)
               for name, block in stats["cameras"].items()]
    for name, block in groups:
        c, fa, miss = block["counts"], block["false_alarms"], block["misses"]
        rows.append((name, str(c["total"]), str(c["person"]), str(c["no_person"]),
                     str(c["unsure"]),
                     f"{fa['no_person']}/{fa['decided']} ({_pct(fa['rate'])})",
                     f"{miss['person']}/{miss['decided']} ({_pct(miss['rate'])})"))
    return rows


def _headers(lang, *keys):
    return tuple(tr(lang, "h_" + key) for key in keys)


def stats_headers(lang=DEFAULT_LANG):
    return _headers(lang, "group", "labeled", "person", "no_person", "unsure",
                    "false_alarms_sent", "misses_review")


def day_night_headers(lang=DEFAULT_LANG):
    return _headers(lang, "slice", "n", "person", "no_person", "best_threshold", "errors",
                    "false_alarms", "misses", "note")


def incident_headers(lang=DEFAULT_LANG):
    return _headers(lang, "group", "incidents_col", "labeled", "person", "person_alerted",
                    "missed", "false_alarms", "delay_median", "delay_p90")


def first_alert_headers(lang=DEFAULT_LANG):
    return _headers(lang, "group", "path", "first_alerts", "share", "delay_n",
                    "delay_median", "delay_p90")


def _threshold_line(best, lang=DEFAULT_LANG):
    if best["threshold"] is None:
        return tr(lang, "threshold_na")
    return tr(lang, "threshold_line", threshold=best["threshold"], errors=best["errors"],
              n=best["n"], false_alarms=best["false_alarms"], misses=best["misses"],
              accuracy=_pct(best["accuracy"]))


def _verdict_lines(stats, lang=DEFAULT_LANG):
    """Misses by review verdict; nothing while every labeled review frame was a hold."""
    verdicts = stats.get("verdicts") or {}
    if not set(verdicts) - {"hold", "unknown"}:
        return []
    out = [tr(lang, "verdict_head")]
    for name, block in verdicts.items():
        text = f"  {name}: {block['person']}/{block['decided']} ({_pct(block['rate'])})"
        if block["sampled"]:
            text += tr(lang, "verdict_sampled", sampled=block["sampled"],
                       est_person=block["estimated_person"],
                       est_decided=block["estimated_decided"])
        out.append(text)
    return out


def _box_headers(lang=DEFAULT_LANG):
    return _headers(lang, "box_model", "box_person", "box_no_person", "box_total")


def _box_rows(boxes, lang=DEFAULT_LANG):
    rows = [[name, str(b["person"]), str(b["no_person"]), str(b["person"] + b["no_person"])]
            for name, b in boxes["models"].items()]
    d = boxes["drawn"]
    rows.append([tr(lang, "box_drawn"), str(d["person"]), str(d["no_person"]),
                 str(d["person"] + d["no_person"])])
    return rows


def _box_recall_headers(lang=DEFAULT_LANG):
    return _headers(lang, "box_model", "box_people", "box_found", "box_missed", "box_recall",
                    "box_small", "box_small_missed", "box_false")


def _box_recall_rows(boxes, lang=DEFAULT_LANG):
    rows = []
    for name, b in boxes["recall"].items():
        rows.append([name + (" *" if b["inferred"] else ""), str(b["people"]), str(b["found"]), str(b["missed"]),
                     _pct(_rate(b["found"], b["people"])), str(b["small"]),
                     str(b["small_missed"]), str(b["false_boxes"])])
    return rows


def _box_recall_note(boxes, lang=DEFAULT_LANG):
    p = boxes["params"]
    if any(b["inferred"] for b in boxes["recall"].values()):
        return tr(lang, "box_recall_note", score=p["score"], iou=p["iou"],
                  small=p["small_height"]) + " " + tr(lang, "box_recall_inflated")
    return tr(lang, "box_recall_note", score=p["score"], iou=p["iou"], small=p["small_height"])


def _box_summary(boxes, lang=DEFAULT_LANG):
    return tr(lang, "box_summary", frames=boxes["frames"])


def _day_night_row(name, best, lang=DEFAULT_LANG):
    def cell(value):
        return "-" if value is None else str(value)

    return (name, str(best["n"]), str(best["person"]), str(best["no_person"]),
            "n/a" if best["threshold"] is None else f"{best['threshold']:.2f}",
            cell(best["errors"]), cell(best["false_alarms"]), cell(best["misses"]),
            "" if best["supported"] else tr(lang, "too_few"))


def _day_night_rows(stats, lang=DEFAULT_LANG):
    parts = stats["day_night"]
    rows = [_day_night_row(tr(lang, "r_all"), stats["threshold"], lang)]
    rows += [_day_night_row(_part(name, lang), parts[name]["threshold"], lang)
             for name in DAY_NIGHT if name != "unknown" or parts[name]["counts"]["total"]]
    for cam, by_part in parts["cameras"].items():
        rows += [_day_night_row(tr(lang, "r_camera_part", cam=cam, name=_part(name, lang)),
                                by_part[name]["threshold"], lang)
                 for name in ("day", "night") if by_part[name]["counts"]["total"]]
    return rows


def _day_night_summary(stats, lang=DEFAULT_LANG):
    parts = stats["day_night"]
    counts = ", ".join(f"{parts[name]['counts']['total']} {_part(name, lang)}"
                       for name in DAY_NIGHT)
    return tr(lang, "day_night_summary", counts=counts)


def _day_night_note(lang=DEFAULT_LANG):
    return tr(lang, "day_night_note", too_few=tr(lang, "too_few"),
              decided=MIN_SUPPORT_DECIDED, per_class=MIN_SUPPORT_PER_CLASS)


def _table(headers, rows):
    widths = [max(len(headers[i]), *(len(r[i]) for r in rows)) for i in range(len(headers))]

    def line(values):
        return "  ".join(v.ljust(widths[i]) for i, v in enumerate(values)).rstrip()

    return [line(headers), line(tuple("-" * w for w in widths))] + [line(r) for r in rows]


def _seconds(value):
    return "-" if value is None else f"{value:.0f} s"


def _incident_row(name, block):
    miss, fa, delay = block["missed"], block["false_alarms"], block["delay"]
    return (name, str(block["total"]), str(block["labeled"]), str(block["counts"]["person"]),
            str(block["person_alerted"]),
            f"{miss['count']}/{miss['person']} ({_pct(miss['rate'])})",
            f"{fa['count']}/{fa['decided']} ({_pct(fa['rate'])})",
            _seconds(delay["median"]), _seconds(delay["p90"]))


def _incident_rows(section, lang=DEFAULT_LANG):
    rows = [_incident_row(tr(lang, "r_all"), section["all"])]
    rows += [_incident_row(tr(lang, "r_camera", name=cam), block)
             for cam, block in section["cameras"].items()]
    parts = section.get("day_night") or {}
    rows += [_incident_row(_part(name, lang), parts[name]) for name in DAY_NIGHT
             if name in parts and (name != "unknown" or parts[name]["total"])]
    return rows


def _incident_summary(section, lang=DEFAULT_LANG):
    block = section["all"]
    return tr(lang, "incident_summary", total=block["total"], frames=section["frames"],
              gap=section["gap_seconds"], labeled=block["labeled"])


def _incident_notes(section, lang=DEFAULT_LANG):
    """Explanations and the verdicts of missed incidents, one line each."""
    block = section["all"]
    delay = block["delay"]
    out = [tr(lang, "incident_note_1"),
           tr(lang, "incident_note_delay", n=delay["n"], timed=delay["from_event_start"])]
    verdicts = block["missed_verdicts"]
    if verdicts:
        parts = []
        for name, entry in verdicts.items():
            if name == "none":
                parts.append(tr(lang, "missed_none", incidents=entry["incidents"]))
            else:
                parts.append(tr(lang, "missed_verdict", name=name,
                                incidents=entry["incidents"],
                                person=entry["person_incidents"]))
        out.append(tr(lang, "missed_head") + ", ".join(parts))
    return out


def _first_alert_rows(section, lang=DEFAULT_LANG):
    """``(group, path, incidents, share, n, median, p90)`` rows; groups without an alert
    are left out."""
    groups = [(tr(lang, "r_all"), section["all"])]
    groups += [(tr(lang, "r_camera", name=cam), block)
               for cam, block in section["cameras"].items()]
    parts = section.get("day_night") or {}
    groups += [(_part(name, lang), parts[name]) for name in DAY_NIGHT if name in parts]
    rows = []
    for name, block in groups:
        for path, entry in block.get("first_alert", {}).items():
            delay = entry["delay"]
            rows.append((name, path, str(entry["incidents"]), _pct(entry["share"]),
                         str(delay["n"]), _seconds(delay["median"]), _seconds(delay["p90"])))
    return rows


def _first_alert_summary(lang=DEFAULT_LANG):
    return tr(lang, "first_alert_summary")


def format_incidents(section, lang=DEFAULT_LANG):
    out = [_incident_summary(section, lang) + ":"]
    if not section["all"]["labeled"]:
        out.append(tr(lang, "no_incident_text"))
    else:
        out += _table(incident_headers(lang), _incident_rows(section, lang))
        out += _incident_notes(section, lang)
    rows = _first_alert_rows(section, lang)
    if rows:
        out += ["", _first_alert_summary(lang) + ":"]
        out += _table(first_alert_headers(lang), rows)
    return out


def format_stats(stats, lang=DEFAULT_LANG):
    out = _table(stats_headers(lang), _stats_rows(stats, lang))
    by = stats.get("by") or {}
    out += ["", tr(lang, "labels_by", human=by.get("human", 0), auto=by.get("auto", 0)),
            _threshold_line(stats["threshold"], lang),
            tr(lang, "stats_footnote_text")]
    out += _verdict_lines(stats, lang)
    if "boxes" in stats:
        out += ["", _box_summary(stats["boxes"], lang) + ":"]
        out += _table(_box_headers(lang), _box_rows(stats["boxes"], lang))
        if stats["boxes"]["recall"]:
            out += ["", tr(lang, "box_recall_head") + ":"]
            out += _table(_box_recall_headers(lang), _box_recall_rows(stats["boxes"], lang))
            out.append(_box_recall_note(stats["boxes"], lang))
    if "day_night" in stats:
        out += ["", _day_night_summary(stats, lang) + ":"]
        out += _table(day_night_headers(lang), _day_night_rows(stats, lang))
        out.append(_day_night_note(lang))
    if "incidents" in stats:
        out += [""] + format_incidents(stats["incidents"], lang)
    return "\n".join(out)
