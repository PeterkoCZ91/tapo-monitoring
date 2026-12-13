"""ONNX scoring: YOLOX output decoding, preprocessing, tiling and the score function."""

import logging
import os

log = logging.getLogger("tapo_monitor.scorer_service")


PERSON_CLASS = 0
# COCO ids: bird, cat, dog, horse, sheep, cow, bear
ANIMAL_CLASSES = (14, 15, 16, 17, 18, 19, 21)
# COCO ids: car, motorcycle, bus, truck
VEHICLE_CLASSES = (2, 3, 5, 7)
# ``person_scores``: every separate person over this floor, at most this many, with
# anchors of one person merged at this IoU. The floor sits well under any configured
# threshold, so the daemon can count at its own (day or night) value.
PERSON_LIST_FLOOR = 0.10
PERSON_LIST_LIMIT = 10
PERSON_NMS_IOU = 0.45
COCO_NAMES = (
    "person", "bicycle", "car", "motorbike", "aeroplane", "bus", "train", "truck",
    "boat", "traffic light", "fire hydrant", "stop sign", "parking meter", "bench",
    "bird", "cat", "dog", "horse", "sheep", "cow", "elephant", "bear", "zebra",
    "giraffe", "backpack", "umbrella", "handbag", "tie", "suitcase", "frisbee",
    "skis", "snowboard", "sports ball", "kite", "baseball bat", "baseball glove",
    "skateboard", "surfboard", "tennis racket", "bottle", "wine glass", "cup",
    "fork", "knife", "spoon", "bowl", "banana", "apple", "sandwich", "orange",
    "broccoli", "carrot", "hot dog", "pizza", "donut", "cake", "chair", "sofa",
    "pottedplant", "bed", "diningtable", "toilet", "tvmonitor", "laptop", "mouse",
    "remote", "keyboard", "cell phone", "microwave", "oven", "toaster", "sink",
    "refrigerator", "book", "clock", "vase", "scissors", "teddy bear", "hair drier",
    "toothbrush",
)


def scores_from_output(output, num_classes=80, floor=0.01):
    """Max person/animal and per-class confidence from a raw YOLOX head output. Pure."""
    preds = output[0]                      # (N, 5+C)
    if not len(preds):
        return {"person": 0.0, "animal": 0.0, "vehicle": 0.0, "classes": {}}
    obj = preds[:, 4]
    cls = preds[:, 5:5 + num_classes]
    conf = obj[:, None] * cls              # (N, C)
    per_class = conf.max(axis=0)
    person = float(per_class[PERSON_CLASS])
    animal = float(conf[:, list(ANIMAL_CLASSES)].max())
    vehicle = float(conf[:, list(VEHICLE_CLASSES)].max()) if num_classes > max(VEHICLE_CLASSES) \
        else 0.0
    named = {
        COCO_NAMES[i]: round(float(score), 4)
        for i, score in enumerate(per_class[:min(num_classes, len(COCO_NAMES))])
        if float(score) >= floor
    }
    return {"person": round(person, 4), "animal": round(animal, 4),
            "vehicle": round(vehicle, 4), "classes": named}


def _grids_and_strides(input_size, strides):
    """YOLOX anchor grid centres and per-anchor stride for a square input. Pure (numpy)."""
    import numpy as np

    grids, expanded = [], []
    for s in strides:
        hw = input_size // s
        xv, yv = np.meshgrid(np.arange(hw), np.arange(hw))
        grids.append(np.stack((xv, yv), 2).reshape(-1, 2))
        expanded.append(np.full((hw * hw, 1), s))
    return np.concatenate(grids, 0), np.concatenate(expanded, 0)


def best_person_box(output, input_size=640, strides=(8, 16, 32), floor=0.05):
    """Input-coord xyxy box of the highest-confidence person anchor, or None.

    This YOLOX export applies sigmoid to obj/class but leaves the box head **raw**, so the
    anchor's ``(x, y, w, h)`` must be decoded against its grid cell and stride:
    ``xy = (raw_xy + grid) * stride``, ``wh = exp(raw_wh) * stride`` (input pixels). We pick
    the anchor with the top person confidence (obj * person class); ``None`` when it fails
    ``floor``. If the anchor count doesn't match the grid (a different/pre-decoded export),
    fall back to treating the head as already-decoded ``cx,cy,w,h``. Pure.
    """
    import numpy as np

    preds = output[0]
    if not len(preds):
        return None
    conf = preds[:, 4] * preds[:, 5 + PERSON_CLASS]
    i = int(conf.argmax())
    if float(conf[i]) < floor:
        return None
    grids, expanded = _grids_and_strides(input_size, strides)
    if len(grids) == len(preds):
        s = float(expanded[i, 0])
        cx = (float(preds[i, 0]) + float(grids[i, 0])) * s
        cy = (float(preds[i, 1]) + float(grids[i, 1])) * s
        w = float(np.exp(preds[i, 2])) * s
        h = float(np.exp(preds[i, 3])) * s
    else:
        cx, cy, w, h = (float(v) for v in preds[i, :4])
    return (cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2)


def _box_iou(box, boxes):
    """IoU of one xyxy box against an (N, 4) array of them. Pure (numpy)."""
    import numpy as np

    x1 = np.maximum(box[0], boxes[:, 0])
    y1 = np.maximum(box[1], boxes[:, 1])
    x2 = np.minimum(box[2], boxes[:, 2])
    y2 = np.minimum(box[3], boxes[:, 3])
    inter = np.clip(x2 - x1, 0, None) * np.clip(y2 - y1, 0, None)
    area = (box[2] - box[0]) * (box[3] - box[1])
    areas = (boxes[:, 2] - boxes[:, 0]) * (boxes[:, 3] - boxes[:, 1])
    return inter / np.maximum(area + areas - inter, 1e-9)


def _scores_and_boxes(output, conf, input_size, strides, floor, iou, limit, with_boxes):
    """Anchors of ``conf`` over ``floor``, decoded and thinned by greedy NMS. Pure.

    Shared by :func:`person_scores` and :func:`vehicle_scores`: ``conf`` is the per-anchor
    confidence of whichever class set the caller counts.
    """
    import numpy as np

    preds = output[0]
    keep = np.flatnonzero(conf >= floor)
    if not len(keep):
        return ([], []) if with_boxes else []
    grids, expanded = _grids_and_strides(input_size, strides)
    if len(grids) == len(preds):
        s = expanded[keep, 0].astype(np.float64)
        cx = (preds[keep, 0] + grids[keep, 0]) * s
        cy = (preds[keep, 1] + grids[keep, 1]) * s
        w = np.exp(preds[keep, 2]) * s
        h = np.exp(preds[keep, 3]) * s
    else:
        cx, cy, w, h = (preds[keep, k].astype(np.float64) for k in range(4))
    boxes = np.stack((cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2), axis=1)
    order = np.argsort(-conf[keep], kind="stable")
    boxes, scores = boxes[order], conf[keep][order]
    found, found_boxes = [], []
    while len(scores) and len(found) < limit:
        found.append(round(float(scores[0]), 4))
        found_boxes.append(tuple(float(v) for v in boxes[0]))
        rest = _box_iou(boxes[0], boxes[1:]) < iou
        boxes, scores = boxes[1:][rest], scores[1:][rest]
    return (found, found_boxes) if with_boxes else found


def person_scores(output, input_size=640, strides=(8, 16, 32), floor=PERSON_LIST_FLOOR,
                  iou=PERSON_NMS_IOU, limit=PERSON_LIST_LIMIT, with_boxes=False):
    """Confidence of each separate person in a raw YOLOX head output, highest first. Pure.

    One person lights up many neighbouring anchors, so the anchors over ``floor`` are
    decoded (as in :func:`best_person_box`) and thinned by greedy non-maximum suppression
    at ``iou``: what survives is one entry per person. The first entry is the ``person``
    score itself. The caller counts the entries at its own threshold; the list is capped
    at ``limit`` so a crowd cannot bloat the response. ``with_boxes`` also returns each
    person's ``(x1, y1, x2, y2)`` in model-input pixels, parallel to the scores.
    """
    preds = output[0]
    if not len(preds):
        return ([], []) if with_boxes else []
    conf = preds[:, 4] * preds[:, 5 + PERSON_CLASS]
    return _scores_and_boxes(output, conf, input_size, strides, floor, iou, limit, with_boxes)


def vehicle_scores(output, input_size=640, strides=(8, 16, 32), floor=PERSON_LIST_FLOOR,
                   iou=PERSON_NMS_IOU, limit=PERSON_LIST_LIMIT, with_boxes=False):
    """Like :func:`person_scores`, for vehicles (car, motorcycle, bus, truck). Pure.

    An anchor's vehicle confidence is its objectness times its best vehicle class, so a
    van that is half "car", half "truck" is one vehicle, not two.
    """
    preds = output[0]
    if not len(preds):
        return ([], []) if with_boxes else []
    conf = preds[:, 4] * preds[:, 5:][:, list(VEHICLE_CLASSES)].max(axis=1)
    return _scores_and_boxes(output, conf, input_size, strides, floor, iou, limit, with_boxes)


def tile_rects(width, height, tiles, overlap=0.15):
    """Original-coord ``(x0, y0, x1, y1)`` rects: the whole frame plus a tiles×tiles grid.

    Scoring each grid cell separately lets a distant person — a few pixels once the whole
    frame is letterboxed to the model's small input — fill a cell and register. The whole
    frame stays in the list so a close, large subject is still caught. ``overlap`` widens
    each cell so a subject on a seam isn't split. Pure.
    """
    rects = [(0.0, 0.0, float(width), float(height))]
    n = int(tiles)
    if n <= 1:
        return rects
    tw, th = width / n, height / n
    ox, oy = tw * overlap, th * overlap
    for j in range(n):
        for i in range(n):
            x0 = max(0.0, i * tw - ox)
            y0 = max(0.0, j * th - oy)
            x1 = min(float(width), (i + 1) * tw + ox)
            y1 = min(float(height), (j + 1) * th + oy)
            rects.append((x0, y0, x1, y1))
    return rects


def scale_box(box, ratio, off_x, off_y):
    """Map a tile-input-coord xyxy box to full-image original coords. Pure.

    ``ratio`` is the letterbox scale used for that tile (original->input); dividing undoes
    it, then the tile's top-left ``(off_x, off_y)`` offset places it in the full frame.
    """
    x1, y1, x2, y2 = box
    return (x1 / ratio + off_x, y1 / ratio + off_y, x2 / ratio + off_x, y2 / ratio + off_y)


ARTIFACT_GREY = 128
ARTIFACT_GREY_BAND = 4          # |luma - 128| <= 4 counts as the flat grey base
ARTIFACT_GREY_SHARE = 0.6       # share of grey pixels; real scenes in the data stay under 0.13
ARTIFACT_MEAN_LOW, ARTIFACT_MEAN_HIGH = 120.0, 136.0
ARTIFACT_SIZE = (160, 90)


def artifact_filter_enabled(env=None):
    """``TAPO_SCORER_ARTIFACT_FILTER=0`` (or off/false/no) turns the filter off; default on."""
    env = os.environ if env is None else env
    value = (env.get("TAPO_SCORER_ARTIFACT_FILTER") or "").strip().lower()
    return value not in ("0", "off", "false", "no")


def is_decode_artifact(jpeg_bytes):
    """True for a partially decoded video frame: a flat luma-128 base with a few real blocks.

    A damaged HEVC decode leaves most of the picture mid-grey and only some intra-coded
    blocks with content; the detector then "finds" a person in those blocks. Judged on a
    small luma copy: at least ``ARTIFACT_GREY_SHARE`` of the pixels within
    ``ARTIFACT_GREY_BAND`` of 128 and a mean luma of 120-136. Night IR, dark and foggy
    frames are textured or off 128 and never match. Anything undecodable is not an artifact.
    """
    try:

        import numpy as np

        img = open_image(jpeg_bytes)
        img.draft("L", (320, 320))
        luma = np.asarray(img.convert("L").resize(ARTIFACT_SIZE), dtype=np.float32)
    except Exception:  # noqa: BLE001 - the scorer itself reports undecodable input
        return False
    share = float(np.mean(np.abs(luma - ARTIFACT_GREY) <= ARTIFACT_GREY_BAND))
    return share >= ARTIFACT_GREY_SHARE and ARTIFACT_MEAN_LOW <= float(luma.mean()) <= ARTIFACT_MEAN_HIGH


def artifact_result():
    """Reply for a decode artifact: nothing detected, flagged for newer clients."""
    return {"person": 0, "animal": 0, "vehicle": 0, "classes": {}, "box": None,
            "person_scores": [], "person_boxes": [], "vehicle_scores": [],
            "vehicle_boxes": [], "artifact": True}


def preprocess_image(img, input_size):
    """PIL RGB image -> (1,3,S,S) float32 letterboxed BGR array + used ratio."""
    import numpy as np
    from PIL import Image

    ratio = min(input_size / img.width, input_size / img.height)
    resized = img.resize((max(1, int(img.width * ratio)), max(1, int(img.height * ratio))),
                         Image.BILINEAR)
    canvas = Image.new("RGB", (input_size, input_size), (114, 114, 114))
    canvas.paste(resized, (0, 0))
    arr = np.asarray(canvas, dtype=np.float32)[:, :, ::-1]   # RGB -> BGR (YOLOX convention)
    return arr.transpose(2, 0, 1)[None].copy(), ratio


def preprocess(jpeg_bytes, input_size):
    """JPEG bytes -> (1,3,S,S) float32 letterboxed BGR array + used ratio."""


    img = open_image(jpeg_bytes).convert("RGB")
    return preprocess_image(img, input_size)


def combine_rect_scores(rect_results):
    """Fold per-rect scores (full frame first, then tiles) into one response. Pure.

    The decision-grade ``person``/``animal``/``classes`` come from the FULL FRAME only:
    a tile is a blown-up crop, and at night the upscaled IR grain hallucinates 0.3-0.6
    "person" scores — and taking a max over five crops turns that into a near-certain
    false alert per event. Tiles still earn their keep for localisation: ``box`` falls
    back to the best-person tile when the full frame has none (a distant subject the
    caller wants to crop to), and ``tile_person`` reports the best tile score for
    diagnostics. ``person_scores`` (one entry per person, see :func:`person_scores`)
    is the full frame's too, for the same reason: one person split across two
    overlapping tiles would otherwise count twice.
    """
    full = rect_results[0]
    combined = {"person": full["person"], "animal": full["animal"],
                "classes": full["classes"], "box": full["box"]}
    # ``vehicle*`` is optional: a rect from an older shape simply lacks it.
    for key in ("vehicle", "vehicle_scores", "vehicle_boxes", "person_scores", "person_boxes"):
        if key in full:
            combined[key] = full[key]
    tiles = rect_results[1:]
    if tiles:
        best_tile = max(tiles, key=lambda r: r["person"])
        combined["tile_person"] = best_tile["person"]
        if combined["box"] is None:
            combined["box"] = best_tile["box"]
    return combined


ENV_PROVIDER = "TAPO_SCORER_PROVIDER"


def load_threads(env=None):
    """Optional positive ONNX Runtime intra-op thread count; unset keeps its default."""
    env = os.environ if env is None else env
    value = (env.get("TAPO_SCORER_THREADS") or "").strip()
    if not value:
        return None
    try:
        threads = int(value)
    except ValueError:
        raise ValueError("TAPO_SCORER_THREADS must be a positive integer") from None
    if threads <= 0:
        raise ValueError("TAPO_SCORER_THREADS must be a positive integer")
    return threads


def select_providers(env=None):
    """ONNX Runtime ``(providers, provider_options)`` for the configured backend. Pure.

    ``TAPO_SCORER_PROVIDER=openvino-gpu`` runs on the Intel iGPU through OpenVINO,
    ``cuda`` on an NVIDIA GPU (onnxruntime-gpu); anything else, including unset, keeps
    the CPU provider so an unconfigured host behaves exactly as before.
    """
    env = os.environ if env is None else env
    provider = (env.get(ENV_PROVIDER) or "").strip().lower()
    if provider == "openvino-gpu":
        return ["OpenVINOExecutionProvider"], [{"device_type": "GPU"}]
    if provider == "cuda":
        # On a shared GPU cap the arena, so the scorer cannot grow into other users' memory
        mem_mb = _env_setting(env, "TAPO_SCORER_CUDA_MEM_MB", int, 0)
        if mem_mb > 0:
            return ["CUDAExecutionProvider"], [{"gpu_mem_limit": mem_mb * 1024 * 1024,
                                                "arena_extend_strategy": "kSameAsRequested"}]
        return ["CUDAExecutionProvider"], None
    return ["CPUExecutionProvider"], None


def _open_session(ort, model_path):
    """Create the inference session; a GPU that is missing must not take scoring down.

    A failed GPU start (no /dev/dri access, runtime not installed, provider not built
    in) falls back to CPU with a loud warning: a scorer that answers slowly beats one
    that does not answer, and the scorer being down blocks every camera's gating.
    """
    providers, options = select_providers()
    session_kwargs = {}
    threads = load_threads()
    if threads is not None:
        session_options = ort.SessionOptions()
        session_options.intra_op_num_threads = threads
        session_kwargs["sess_options"] = session_options
    if providers != ["CPUExecutionProvider"]:
        try:
            if providers == ["CUDAExecutionProvider"] and hasattr(ort, "preload_dlls"):
                # CUDA/cuDNN from the nvidia-* pip wheels, so no system CUDA install
                ort.preload_dlls()
            session = ort.InferenceSession(
                model_path, providers=providers, provider_options=options, **session_kwargs)
            if session.get_providers()[0] == providers[0]:
                log.info("scorer inference provider: %s", providers[0])
                return session
            log.warning("scorer provider %s not active (got %s); falling back to CPU",
                        providers[0], session.get_providers())
        except Exception as exc:  # noqa: BLE001 - any GPU start failure means CPU
            log.warning("scorer provider %s failed to start (%s: %s); falling back to CPU",
                        providers[0], type(exc).__name__, exc)
    return ort.InferenceSession(model_path, providers=["CPUExecutionProvider"], **session_kwargs)


def build_score_fn(model_path, input_size=416, decoder=None):
    """Load the ONNX model once and return score_fn(jpeg_bytes, tiles=1) -> dict.

    ``decoder`` (see :mod:`tapo_monitor.detectors`) owns the model-specific preprocessing
    and output decoding; the default is the YOLOX decoder at ``input_size``, i.e. the
    behaviour from before detectors were pluggable. The returned function carries the
    family name as ``score_fn.arch``.

    ``tiles > 1`` also scores a tiles×tiles grid (see :func:`tile_rects`), but the
    grid only refines localisation — see :func:`combine_rect_scores` for why the
    send-decision scores stay full-frame. The response gains a ``box`` (full-image
    xyxy in original pixels) for the winning person detection, so a caller can
    crop/zoom to it; ``box`` is ``None`` when no person.
    """

    import onnxruntime as ort

    from . import detectors

    decoder = decoder or detectors.YoloxDecoder(input_size)
    session = _open_session(ort, model_path)
    input_name = session.get_inputs()[0].name

    def _run(img, full):
        tensor, ctx = decoder.preprocess(img)
        outputs = session.run(None, {input_name: tensor})
        return decoder.decode(outputs, ctx, full)

    def _shift(box, x0, y0):
        return [box[0] + x0, box[1] + y0, box[2] + x0, box[3] + y0]

    def score_fn(jpeg_bytes, tiles=1):
        img = open_image(jpeg_bytes).convert("RGB")
        rects = tile_rects(img.width, img.height, tiles)
        results = []
        for (x0, y0, x1, y1) in rects:
            crop = img if len(rects) == 1 else img.crop((int(x0), int(y0), int(x1), int(y1)))
            full = not results      # full frame only, like the decision scores
            decoded = _run(crop, full)
            box = decoded["box"]
            entry = {"person": decoded["person"], "animal": decoded["animal"],
                     "vehicle": decoded["vehicle"],
                     "classes": decoded["classes"],
                     "box": _shift(box, x0, y0) if box else None}
            if full:
                entry["person_scores"] = decoded["person_scores"]
                # Parallel to person_scores, in original pixels: lets a camera ignore a
                # static person-shaped object (an ignore zone) without losing the others.
                entry["person_boxes"] = [[round(v, 1) for v in _shift(b, x0, y0)]
                                         for b in decoded["person_boxes"]]
                # Same for vehicles; older clients ignore these fields.
                entry["vehicle_scores"] = decoded["vehicle_scores"]
                entry["vehicle_boxes"] = [[round(v, 1) for v in _shift(b, x0, y0)]
                                          for b in decoded["vehicle_boxes"]]
            results.append(entry)
        combined = combine_rect_scores(results)
        combined["w"], combined["h"] = img.width, img.height
        return combined

    score_fn.arch = decoder.name
    return score_fn


MAX_IMAGE_PIXELS = 64_000_000   # decoded size cap: a small body can still expand to gigabytes
try:    # Pillow's own bomb guard (warns at this size, errors at twice it)
    from PIL import Image as _PILImage
    _PILImage.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
except ImportError:     # pragma: no cover - the service needs Pillow to score anyway
    pass


class ImageTooLarge(ValueError):
    """The JPEG header declares more than ``MAX_IMAGE_PIXELS`` pixels."""


def open_image(jpeg_bytes):
    """``Image.open`` on JPEG bytes, refusing oversized images before any pixel decode."""
    import io

    from PIL import Image

    img = Image.open(io.BytesIO(jpeg_bytes))
    if img.width * img.height > MAX_IMAGE_PIXELS:
        raise ImageTooLarge(f"{img.width}x{img.height} exceeds {MAX_IMAGE_PIXELS} pixels")
    return img


def _env_setting(env, name, cast, default):
    raw = env.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        return cast(str(raw).strip())
    except (TypeError, ValueError):
        log.warning("ignoring unparseable %s, using %s", name, default)
        return default
