"""Tiny HTTP scoring service: POST a JPEG, get person/animal confidence back.

Runs a YOLOX ONNX model (Apache-2.0, e.g. yolox_tiny.onnx) on the local CPU and
answers ``{"person": 0.87, "animal": 0.0, "person_scores": [0.87, 0.52]}`` — the daemon
compares ``person`` to a config threshold instead of asking a vision LLM whether the scene
is empty, and counts ``person_scores`` at that threshold for the caption. Heavy deps
(onnxruntime / numpy / Pillow) are imported lazily so the core package never needs
them; install with ``pip install tapo-monitor[scorer]``.

Model assets: https://github.com/Megvii-BaseDetection/YOLOX/releases (yolox_tiny.onnx,
input 416). The exported model applies sigmoid to objectness/class scores internally,
so confidence is simply objectness * class_score; box decoding is not needed for the
yes/no decision and is skipped entirely.
"""

import argparse
import hashlib as hashlib  # noqa: F401
import logging
import os
import queue as queue  # noqa: F401
import signal
import sys
import time as time  # noqa: F401

from .scorer_service_auth import (  # noqa: F401
    TokenConfigError,
    _authorized,
    _load_secret,
    load_token,
)
from .scorer_service_ensemble import (  # noqa: F401
    ENSEMBLE_BAND,
    ENSEMBLE_HIGH,
    ENSEMBLE_LOW,
    ENSEMBLE_TIMEOUT,
    EnsembleConfig,
    EnsembleConfigError,
    EnsembleGate,
    _remap_marginal,
    combine_ensemble,
    load_ensemble,
)
from .scorer_service_http import (  # noqa: F401
    MAX_BODY_BYTES,
    MAX_TILES,
    REQUEST_TIMEOUT,
    make_server,
)
from .scorer_service_inference import (  # noqa: F401
    ANIMAL_CLASSES,
    ARTIFACT_GREY,
    ARTIFACT_GREY_BAND,
    ARTIFACT_GREY_SHARE,
    ARTIFACT_SIZE,
    COCO_NAMES,
    ENV_PROVIDER,
    MAX_IMAGE_PIXELS,
    PERSON_CLASS,
    PERSON_LIST_FLOOR,
    PERSON_LIST_LIMIT,
    PERSON_NMS_IOU,
    VEHICLE_CLASSES,
    ImageTooLarge,
    _box_iou,
    _env_setting,
    _grids_and_strides,
    _open_session,
    _scores_and_boxes,
    artifact_filter_enabled,
    artifact_result,
    best_person_box,
    build_score_fn,
    combine_rect_scores,
    is_decode_artifact,
    load_threads,
    open_image,
    person_scores,
    preprocess,
    preprocess_image,
    scale_box,
    scores_from_output,
    select_providers,
    tile_rects,
    vehicle_scores,
)
from .scorer_service_metrics import (  # noqa: F401
    JOURNAL_STAMP,
    LATENCY_SAMPLE_LIMIT,
    METRICS_MAX_JOURNAL_BYTES,
    METRICS_PERSIST_SECONDS,
    METRICS_RETENTION_DAYS,
    METRICS_RETENTION_FILES,
    SOURCE_ID_LENGTHS,
    ScorerMetrics,
    _normalize_source_id,
    _parse_stamp,
    _percentile,
    _positive_score,
    _safe_exc_text,
)
from .scorer_service_shadow import (  # noqa: F401
    FACE_PERSON_FLOOR,
    MISSED_SOURCES_MAX,
    SHADOW2_NAME,
    SHADOW3_NAME,
    SHADOW4_NAME,
    SHADOW_DISAGREE_MAX,
    SHADOW_HIGH,
    SHADOW_LOG_BOXES,
    SHADOW_LOW,
    SHADOW_MISSED_GAP,
    SHADOW_MISSED_MAX,
    SHADOW_MISSED_PRIMARY,
    SHADOW_QUEUE_SIZE,
    SHADOW_TIMEOUT,
    SHADOW_WARN_SECONDS,
    ShadowConfig,
    ShadowRunner,
    _face_worthy,
    _load_named_shadow,
    _log_boxes,
    _score_or_none,
    _shadow_call,
    load_face_fn,
    load_shadow,
    load_shadow2,
    load_shadow3,
    load_shadow4,
)

log = logging.getLogger(__name__)






















def metrics_settings(env=None):
    """Durable-metrics options taken from the environment.

    Unset, blank and unparseable all mean the same thing here: keep the default.
    Metrics are observability, so a missing variable must never be the reason the
    scorer refuses to start — under ``Restart=always`` that is an invisible crash loop.
    """
    env = os.environ if env is None else env
    return {
        "metrics_file": (env.get("TAPO_SCORER_METRICS_FILE") or "").strip() or None,
        "metrics_persist_seconds": _env_setting(
            env, "TAPO_SCORER_METRICS_PERSIST_SECONDS", float, METRICS_PERSIST_SECONDS),
        "metrics_retention_days": _env_setting(
            env, "TAPO_SCORER_METRICS_RETENTION_DAYS", float, METRICS_RETENTION_DAYS),
        "metrics_retention_files": _env_setting(
            env, "TAPO_SCORER_METRICS_RETENTION_FILES", int, METRICS_RETENTION_FILES),
        "metrics_max_journal_bytes": _env_setting(
            env, "TAPO_SCORER_METRICS_MAX_JOURNAL_BYTES", int,
            METRICS_MAX_JOURNAL_BYTES),
    }


def _blank_tolerant(cast, default):
    """argparse type that reads a quoted-empty ${VAR} expansion as "use the default"."""
    def convert(value):
        text = str(value).strip()
        if not text:
            return default
        try:
            return cast(text)
        except (TypeError, ValueError):
            raise argparse.ArgumentTypeError(
                f"expected {cast.__name__}, got {value!r}") from None
    return convert


def build_parser(env=None):
    """CLI parser whose metrics defaults come from the environment.

    The metrics flags accept a missing value (``nargs="?"``) as well as an empty one,
    because a unit file that interpolates an undefined ``${VAR}`` outside quotes drops
    the word entirely and argparse would otherwise exit 2 before the model ever loads.
    """
    settings = metrics_settings(env)
    parser = argparse.ArgumentParser(description="tapo-monitor scoring service")
    parser.add_argument("--model", required=True,
                        help="path to .onnx weights (family: TAPO_SCORER_ARCH)")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--input-size", nargs="?", const=None,
                        type=_blank_tolerant(int, None), default=None,
                        help="model input side; default TAPO_SCORER_INPUT_SIZE, else the "
                             "detector family's default (yolox 416, detr 640)")
    parser.add_argument("--metrics-file", nargs="?", const=None,
                        type=_blank_tolerant(str, None),
                        default=settings["metrics_file"],
                        help="JSONL aggregate metrics journal path")
    for flag, key, cast in (
        ("--metrics-persist-seconds", "metrics_persist_seconds", float),
        ("--metrics-retention-days", "metrics_retention_days", float),
        ("--metrics-retention-files", "metrics_retention_files", int),
        ("--metrics-max-journal-bytes", "metrics_max_journal_bytes", int),
    ):
        parser.add_argument(flag, nargs="?", const=settings[key],
                            type=_blank_tolerant(cast, settings[key]),
                            default=settings[key])
    return parser


def main(argv=None):  # pragma: no cover - thin entry point, needs model weights
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    from . import detectors
    try:
        token = load_token()
    except TokenConfigError as exc:
        print(f"scorer config error: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    try:
        config = detectors.detector_config(os.environ, args.input_size)
    except detectors.DetectorConfigError as exc:
        print(f"scorer config error: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    try:
        load_threads()
        shadow = load_shadow()
        shadow2 = load_shadow2()
        shadow3 = load_shadow3()
        shadow4 = load_shadow4()
        ensemble = load_ensemble(os.environ, shadow)
        face_fn = load_face_fn()
    except (TokenConfigError, EnsembleConfigError, ValueError) as exc:
        print(f"scorer config error: {exc}", file=sys.stderr)
        raise SystemExit(2) from None
    decoder = detectors.build_decoder(config)
    score_fn = build_score_fn(args.model, config.input_size, decoder)
    server = make_server(
        score_fn,
        arch=decoder.name,
        token=token,
        shadow=shadow,
        shadow2=shadow2,
        shadow3=shadow3,
        shadow4=shadow4,
        ensemble=ensemble,
        face_fn=face_fn,
        port=args.port,
        metrics_file=args.metrics_file,
        metrics_persist_seconds=args.metrics_persist_seconds,
        metrics_retention_days=args.metrics_retention_days,
        metrics_retention_files=args.metrics_retention_files,
        metrics_max_journal_bytes=args.metrics_max_journal_bytes,
    )
    log.info("scorer listening on :%d (model=%s, arch=%s, input=%d, auth=%s)",
             args.port, args.model, decoder.name, config.input_size,
             "token" if token else "off")
    if shadow is not None:
        log.info("shadow scoring on (disagreement images %s)",
                 "kept" if shadow.disagree_dir else "off")
    if shadow2 is not None:
        log.info("second shadow '%s' on (disagreement images %s)", shadow2.name,
                 "kept" if shadow2.disagree_dir else "off")
    if shadow3 is not None:
        log.info("third shadow '%s' on (disagreement images %s)", shadow3.name,
                 "kept" if shadow3.disagree_dir else "off")
    if shadow4 is not None:
        log.info("fourth shadow '%s' on (tiles %s, disagreement images %s)", shadow4.name,
                 shadow4.tiles or "as sent", "kept" if shadow4.disagree_dir else "off")
    if face_fn is not None:
        log.info("face detection on (?faces=1, person >= %.2f)", FACE_PERSON_FLOOR)
    if ensemble is not None:
        log.info("ensemble %s on (low %.2f, trust %.2f, host %.2f, band %.2f, timeout %.1fs)",
                 ensemble.mode, ensemble.low, ensemble.trust, ensemble.host, ensemble.band,
                 ensemble.timeout)

    def stop(_signum, _frame):
        raise SystemExit(0)

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    try:
        server.serve_forever()
    finally:
        server.metrics.flush()
        if server.shadow is not None:
            server.shadow.close()
        if server.shadow2 is not None:
            server.shadow2.close()
        if server.shadow3 is not None:
            server.shadow3.close()
        if server.shadow4 is not None:
            server.shadow4.close()
        server.server_close()


if __name__ == "__main__":  # pragma: no cover
    main()
