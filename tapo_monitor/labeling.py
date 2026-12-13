"""Local frame-labeling tool: ground truth for the alert frames the fleet kept.

The sent log keeps what went out and the review log what corroboration held back
(:mod:`tapo_monitor.sentlog`), but neither says whether a person was really in the
frame. ``tapo-monitor label <dataset_dir>`` serves one page that shows those frames
one at a time and records a human verdict; ``tapo-monitor label-stats`` turns the
verdicts into a false-alarm rate, a miss count and the threshold that would have
separated the labeled frames best.

The dataset is whatever was copied off the hosts: every ``index.jsonl`` under
``dataset_dir`` (searched recursively) is read, a record with a ``verdict`` is a review
frame, anything else a sent frame. Images are only ever read. Verdicts are appended to
``<dataset_dir>/labels.jsonl`` keyed by the image's SHA-256, so the same frame copied
twice or re-collected later keeps its label; the latest line per hash wins, and undo is
one more line, never an edit.

The server binds ``127.0.0.1`` by default: it has no authentication, so serving it
beyond the host is the operator's explicit choice, as with the status endpoint. Only
frames listed in an index and resolving inside ``dataset_dir`` are ever served.
"""

from __future__ import annotations

import argparse
import json
import os
import sys

from . import scorer  # noqa: F401  (the tests patch labeling.scorer)
from .labeling_i18n import DEFAULT_LANG, STRINGS, tr  # noqa: F401
from .labeling_page import (  # noqa: F401
    JS_KEYS,
    PAGE,
    PAGE_TEMPLATE,
    _html_table,
    page,
    stats_page,
)
from .labeling_report import (  # noqa: F401
    _box_headers,
    _box_recall_headers,
    _box_recall_note,
    _box_recall_rows,
    _box_rows,
    _box_summary,
    _day_night_note,
    _day_night_row,
    _day_night_rows,
    _day_night_summary,
    _first_alert_rows,
    _first_alert_summary,
    _headers,
    _incident_notes,
    _incident_row,
    _incident_rows,
    _incident_summary,
    _part,
    _pct,
    _seconds,
    _stats_rows,
    _table,
    _threshold_line,
    _verdict_lines,
    day_night_headers,
    first_alert_headers,
    format_incidents,
    format_stats,
    incident_headers,
    stats_headers,
)
from .labeling_server import (  # noqa: F401
    _CSP,
    _LOOPBACK_NAMES,
    MAX_BODY,
    REQUEST_TIMEOUT,
    _is_ip,
    _split_host,
    make_server,
    serve,
)
from .labeling_stats import (  # noqa: F401
    _CAPTION_TIME,
    BOX_IOU,
    BOX_SCORE,
    CAPTION_START_MAX_AGE,
    DAY_NIGHT,
    INCIDENT_GAP,
    INCIDENT_STATUSES,
    MIN_SUPPORT_DECIDED,
    MIN_SUPPORT_PER_CLASS,
    REVIEW_VERDICTS,
    SMALL_HEIGHT,
    UNKNOWN_PATH,
    _aliased,
    _best,
    _camera,
    _daypart,
    _delay_block,
    _first_alert_block,
    _incident_block,
    _incident_start,
    _path_order,
    _percentile,
    _rate,
    _recall_block,
    _slice,
    _summarize,
    _verdict_block,
    best_threshold,
    box_stats,
    caption_start,
    compute_stats,
    group_incidents,
    incident_frames,
    incident_stats,
    iou,
    night_classifier,
    parse_camera_aliases,
    summarize_incident,
)
from .labeling_store import (  # noqa: F401
    BANDS,
    BOX_LABELS,
    BOX_SOURCES,
    DEFAULT_BIND,
    DEFAULT_PORT,
    GRAY_HIGH,
    GRAY_LOW,
    INDEX_NAME,
    LABELS,
    LABELS_NAME,
    MAX_BOXES,
    MAX_MODEL_LEN,
    TEACHER_NAME,
    UNLABELED,
    Frame,
    LabelSession,
    _frame_view,
    _index_records,
    _inside,
    _norm_box,
    _number,
    _read_jsonl,
    _sample_rate,
    _sha256,
    _unit,
    _verdict,
    band,
    build_queue,
    clean_box_labels,
    index_meta,
    latest_labels,
    load_frames,
    parse_index_boxes,
    parse_index_models,
    suggest_label,
    teacher_scores,
)


def _dataset_ok(prog, value):
    if os.path.isdir(value):
        return True
    print(f"{prog}: not a directory: {value}", file=sys.stderr)
    return False


def _night_from_config(prog, path):
    """The :func:`night_classifier` for ``--config``, or None after printing why not."""
    from .config import ConfigError, load_config

    try:
        app = load_config(path)
    except (OSError, ConfigError) as exc:
        print(f"{prog}: config: {exc}", file=sys.stderr)
        return None
    return night_classifier(app)


CONFIG_HELP = ("cameras.yaml: split the stats by day and night as the daemon judges it "
               "(location, per-camera schedule)")


def label_main(argv):
    parser = argparse.ArgumentParser(
        prog="tapo-monitor label",
        description="Label collected sent/review-log frames in a local web page")
    parser.add_argument("dataset_dir")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--bind", default=DEFAULT_BIND,
                        help="address to bind (default 127.0.0.1; the page has no auth)")
    parser.add_argument("--seed", type=int, default=None,
                        help="seed for the low-score sample order")
    parser.add_argument("--low-sample", type=int, default=None,
                        help="queue at most N low-score frames (default: all, shuffled)")
    parser.add_argument("--config", help=CONFIG_HELP + " on the /stats page")
    parser.add_argument("--lang", choices=sorted(STRINGS), default=DEFAULT_LANG,
                        help="language of the page and /stats (default: en)")
    parser.add_argument("--scorer-url", default=None,
                        help="scoring service URL: draw the person boxes it finds on "
                             "each frame (default: off)")
    parser.add_argument("--scorer-token-env", default="TAPO_SCORER_TOKEN", metavar="NAME",
                        help="NAME of the environment variable with the scoring service's "
                             "shared token (NAME_FILE may name a file); default "
                             "TAPO_SCORER_TOKEN; used only if the service requires one")
    args = parser.parse_args(argv)
    if not _dataset_ok(parser.prog, args.dataset_dir):
        return 2
    night = None
    if args.config:
        night = _night_from_config(parser.prog, args.config)
        if night is None:
            return 1
    session = LabelSession(args.dataset_dir, seed=args.seed, low_sample=args.low_sample,
                           night=night, scorer_url=args.scorer_url, lang=args.lang,
                           scorer_token_env=args.scorer_token_env)
    return serve(session, args.port, args.bind)


def stats_main(argv):
    parser = argparse.ArgumentParser(
        prog="tapo-monitor label-stats",
        description="Summarize labels.jsonl: false alarms, misses, best threshold, "
                    "missed incidents")
    parser.add_argument("dataset_dir")
    parser.add_argument("--json", action="store_true", dest="json_output")
    parser.add_argument("--config", help=CONFIG_HELP)
    parser.add_argument("--camera-alias", action="append", default=[], metavar="OLD=NEW",
                        help="count the records of camera OLD (renamed) under NEW in every "
                             "table; repeatable")
    parser.add_argument("--box-score", type=float, default=BOX_SCORE, metavar="S",
                        help="box labels: a model box counts as a detection from this score "
                             f"(default {BOX_SCORE})")
    parser.add_argument("--box-iou", type=float, default=BOX_IOU, metavar="IOU",
                        help="box labels: a drawn person is found when a detection overlaps "
                             f"it at least this much (default {BOX_IOU})")
    args = parser.parse_args(argv)
    if not _dataset_ok(parser.prog, args.dataset_dir):
        return 2
    if not 0 <= args.box_score <= 1 or not 0 < args.box_iou <= 1:
        print(f"{parser.prog}: --box-score must be 0-1 and --box-iou in (0, 1]",
              file=sys.stderr)
        return 2
    try:
        aliases = parse_camera_aliases(args.camera_alias)
    except ValueError as exc:
        print(f"{parser.prog}: {exc}", file=sys.stderr)
        return 2
    night = None
    if args.config:
        night = _night_from_config(parser.prog, args.config)
        if night is None:
            return 1
    stats = compute_stats(args.dataset_dir, night=night, aliases=aliases,
                          box_score=args.box_score, box_iou=args.box_iou)
    if args.json_output:
        print(json.dumps(stats, sort_keys=True))
    else:
        print(format_stats(stats))
    return 0
