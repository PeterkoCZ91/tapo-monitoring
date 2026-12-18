import os
import pathlib
import sys
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tapo_monitor import recclip


def _name(dt):
    return f"zaznam_{dt.strftime('%Y%m%dT%H%M%S')}.mkv"


# ── segment location ─────────────────────────────────────────────────────────

def test_parse_segment_start_roundtrips_local_wallclock():
    dt = datetime(2026, 7, 11, 22, 45, 4)
    ts = recclip.parse_segment_start("/x/" + _name(dt))
    assert datetime.fromtimestamp(ts) == dt


def test_parse_segment_start_rejects_bad_name():
    with pytest.raises(ValueError):
        recclip.parse_segment_start("/x/notasegment.mkv")


def test_segment_for_picks_covering_segment():
    day = datetime(2026, 7, 11, 22, 45, 4)              # covers 22:45:04..23:00:04
    event = (day + timedelta(seconds=200)).timestamp()  # 22:48:24
    files = {
        "/r/HOST/2026-07-11/22": [
            "/r/HOST/2026-07-11/22/" + _name(day),
            "/r/HOST/2026-07-11/22/" + _name(day - timedelta(minutes=15)),
        ],
    }
    got = recclip.segment_for("/r", "HOST", event, lister=lambda d: files.get(d, []))
    assert got is not None and got[0].endswith(_name(day))


def test_segment_for_none_when_no_cover():
    day = datetime(2026, 7, 11, 22, 45, 4)
    event = (day - timedelta(seconds=10)).timestamp()   # before the only segment
    def lister(d):
        return ["/r/HOST/2026-07-11/22/" + _name(day)] if d.endswith("/22") else []
    assert recclip.segment_for("/r", "HOST", event, lister=lister) is None


# ── blur scoring + sharpest selection ────────────────────────────────────────

def test_blur_score_parses_ffmpeg_output():
    out = "frame stuff\n[Parsed_blurdetect_0 @ 0x1] blur mean: 4.6165748\nmore\n"
    assert abs(recclip.blur_score("/x.jpg", runner=lambda p: out) - 4.6165748) < 1e-6


def test_blur_score_none_when_no_match():
    assert recclip.blur_score("/x.jpg", runner=lambda p: "no metric here") is None


def test_select_sharpest_picks_lowest_blur():
    cands = [("a.jpg", 9.0), ("b.jpg", 3.0), ("c.jpg", 7.0)]
    assert recclip.select_sharpest(cands) == "b.jpg"


def test_select_sharpest_falls_back_to_first_when_no_blur():
    assert recclip.select_sharpest([("a.jpg", None), ("b.jpg", None)]) == "a.jpg"


def test_select_sharpest_empty_is_none():
    assert recclip.select_sharpest([]) is None


def _box(h, w=40):
    return [100, 100, 100 + w, 100 + h]


def test_select_largest_prefers_the_bigger_subject_within_the_blur_guard():
    # The motivating clip: +4 s is 1.16x taller than +6 s and 2.5x blurrier than the
    # sharpest (+10 s, a small far-away subject); the guard is 3x.
    cands = [("+6", 0.112, [1026, 270, 1070, 364]), ("+4", 0.260, [1074, 311, 1115, 421]),
             ("+8", 0.120, [1030, 280, 1061, 359]), ("+10", 0.104, [1020, 290, 1047, 357])]
    assert recclip.select_sharpest([(f, b) for f, b, _ in cands]) == "+10"
    assert recclip.select_largest(cands) == "+4"


def test_select_largest_skips_a_candidate_much_blurrier_than_the_sharpest():
    cands = [("sharp", 0.10, _box(100)), ("smeared", 0.31, _box(300)),
             ("ok", 0.29, _box(200))]
    assert recclip.select_largest(cands) == "ok"
    assert recclip.select_largest(cands, max_blur_ratio=4.0) == "smeared"


def test_select_largest_keeps_the_sharpest_on_a_near_tie():
    # 10 % more area is not worth a softer frame (often one cut at the frame edge).
    cands = [("sharp", 0.01, _box(100)), ("bigger", 0.015, _box(110))]
    assert recclip.select_largest(cands) == "sharp"
    assert recclip.select_largest(cands, min_gain=1.0) == "bigger"


def test_select_largest_falls_back_to_sharpest_without_every_box():
    cands = [("big", 0.5, _box(300)), ("sharp", 0.1, None)]
    assert recclip.select_largest(cands) == "sharp"
    assert recclip.select_largest([("a", 0.2, "junk"), ("b", 0.1, _box(10))]) == "b"


def test_select_largest_without_blur_values_takes_the_largest():
    cands = [("a", None, _box(100)), ("b", None, _box(200))]
    assert recclip.select_largest(cands) == "b"
    assert recclip.select_largest([]) is None


def test_box_area():
    assert recclip.box_area([10, 20, 30, 60]) == 800
    assert recclip.box_area([30, 60, 10, 20]) == 800
    assert recclip.box_area(None) is None
    assert recclip.box_area(["x", 1, 2, 3]) is None


# ── extraction + fetch + delay ───────────────────────────────────────────────

def test_fresh_delay_has_no_pytapo_guard():
    assert recclip.fresh_delay(48) == 48 + recclip.RECORDING_READY_MARGIN


def test_extract_frames_seeks_from_event_offset(tmp_path):
    calls = []
    def runner(args):
        calls.append(args)
        open(args[-1], "w").write("x")   # simulate ffmpeg writing the output file
    out = recclip.extract_frames("/seg.mkv", seg_start=1000.0, event_start=1030.0,
                                 span=12, every=4, out_dir=str(tmp_path), base="rec_1",
                                 runner=runner)
    ss_values = [a[a.index("-ss") + 1] for a in calls]
    assert ss_values == ["30", "34", "38"]   # offset 30 (=1030-1000), +every up to span
    assert len(out) == 3
    assert all(a[a.index("-vf") + 1] == "scale=1280:-1" for a in calls)   # no rotation


def test_extract_frames_applies_rotation(tmp_path):
    calls = []
    def runner(args):
        calls.append(args)
        open(args[-1], "w").write("x")
    recclip.extract_frames("/seg.mkv", seg_start=1000.0, event_start=1000.0,
                           span=4, every=4, out_dir=str(tmp_path), base="rec_r",
                           runner=runner, rotate=180)
    assert calls[0][calls[0].index("-vf") + 1] == "hflip,vflip,scale=1280:-1"


def test_fetch_recording_frames_empty_when_no_segment():
    got = recclip.fetch_recording_frames(
        cfg=None, event_start=1000.0, span=12, out_dir="/tmp",
        base_dir="/r", segment_for=lambda *a, **k: None)
    assert got == []


def test_fetch_recording_frames_empty_when_no_root(monkeypatch):
    monkeypatch.delenv("RECORDING_ROOT", raising=False)
    called = []
    got = recclip.fetch_recording_frames(
        cfg=None, event_start=1000.0, span=12, out_dir="/tmp",
        segment_for=lambda *a, **k: called.append(1))   # must NOT be reached
    assert got == [] and called == []


def test_fetch_recording_frames_defaults_base_dir_from_env(monkeypatch):
    class Cfg:
        host = "HOST"
    monkeypatch.setenv("RECORDING_ROOT", "/envroot")
    seen = {}
    def seg(base_dir, host, ev, **k):
        seen["base_dir"] = base_dir
        return ("/envroot/HOST/x.mkv", 1000.0)
    recclip.fetch_recording_frames(
        cfg=Cfg(), event_start=1010.0, span=8, out_dir="/tmp",
        segment_for=seg, extract=lambda *a, **k: [])
    assert seen["base_dir"] == "/envroot"


def test_fetch_recording_frames_uses_segment(tmp_path):
    class Cfg:
        host = "HOST"
    seg = ("/r/HOST/2026-07-11/22/zaznam_20260711T224504.mkv", 1000.0)
    captured = {}
    def fake_extract(mkv, seg_start, event_start, span, every, out_dir, base, **k):
        captured.update(mkv=mkv, seg_start=seg_start, event_start=event_start)
        return ["/tmp/rec_0.jpg"]
    got = recclip.fetch_recording_frames(
        cfg=Cfg(), event_start=1030.0, span=12, out_dir=str(tmp_path),
        base_dir="/r", segment_for=lambda *a, **k: seg, extract=fake_extract)
    assert got == ["/tmp/rec_0.jpg"]
    assert captured["mkv"] == seg[0] and captured["seg_start"] == 1000.0


def test_recording_capture_times_follow_seek_offsets_even_after_failed_frame(tmp_path):
    from tapo_monitor.sdclip import frame_capture_time

    def runner(args):
        offset = int(args[args.index("-ss") + 1])
        if offset == 34:
            raise RuntimeError("frame unavailable")
        with open(args[-1], "w") as image:
            image.write("frame")

    frames = recclip.extract_frames(
        "/segment.mkv", seg_start=1000, event_start=1030.9, span=12,
        every=4, out_dir=str(tmp_path), base="rec_event", runner=runner,
    )

    assert [frame_capture_time(frame) for frame in frames] == [1030, 1038]


# ── subject-crop blur ────────────────────────────────────────────────────────

def test_crop_bounds_pads_and_clamps():
    assert recclip._crop_bounds([100, 100, 200, 300], 1280, 720) == (90, 80, 210, 320)
    assert recclip._crop_bounds([-50, -5, 1300, 900], 1280, 720) == (0, 0, 1280, 720)


@pytest.mark.parametrize("box", [[10, 10, 12, 12], [1, 2, 3], ["a", 1, 2, 3], [0, 0, float("nan"), 5]])
def test_crop_bounds_rejects_bad_box(box):
    assert recclip._crop_bounds(box, 1280, 720) is None


def test_blur_score_uses_subject_crop_when_box_given():
    called = []
    v = recclip.blur_score("/x.jpg", runner=lambda p: called.append(p) or "blur mean: 9",
                           box=[1, 2, 3, 4], variance=lambda p, b: 99.0)
    assert v == pytest.approx(1.0) and not called       # 100/(1+99), ffmpeg not touched


def test_blur_score_sharper_crop_scores_lower():
    lo = recclip.blur_score("/a", box=[0, 0, 9, 9], variance=lambda p, b: 400.0)
    hi = recclip.blur_score("/b", box=[0, 0, 9, 9], variance=lambda p, b: 5.0)
    assert lo < hi


def test_blur_score_falls_back_to_whole_frame_without_box_or_crop():
    out = "blur mean: 4.5\n"
    assert recclip.blur_score("/x", runner=lambda p: out) == 4.5
    assert recclip.blur_score("/x", runner=lambda p: out, box=[0, 0, 9, 9],
                              variance=lambda p, b: None) == 4.5

    def boom(p, b):
        raise ImportError("no PIL")
    assert recclip.blur_score("/x", runner=lambda p: out, box=[0, 0, 9, 9], variance=boom) == 4.5


def test_laplacian_variance_real_image(tmp_path):
    pil = pytest.importorskip("PIL.Image")
    np = pytest.importorskip("numpy")
    rng = np.random.default_rng(0)
    img = np.full((720, 1280), 128, dtype=np.uint8)
    img[:, :640] = rng.integers(0, 255, (720, 640))       # sharp static background left
    path = str(tmp_path / "a.png")
    pil.fromarray(img).save(path)
    sharp = recclip.blur_score(path, box=[100, 300, 200, 500])
    flat = recclip.blur_score(path, box=[800, 300, 900, 500])
    assert flat > sharp


def test_extract_frames_reports_each_frame_as_it_lands(tmp_path):
    seen = []
    def runner(args):
        pathlib.Path(args[-1]).write_bytes(b"\xff\xd8")
    paths = recclip.extract_frames("seg.mkv", 1000, 1010, 12, 4, str(tmp_path), "b",
                                   runner=runner, on_frame=seen.append)
    assert seen == paths and len(paths) == 3


def test_extract_frames_dense_start_adds_early_frames_with_parseable_names(tmp_path):
    from tapo_monitor import sdclip
    calls = []
    def runner(args):
        calls.append(args[args.index("-ss") + 1])
        pathlib.Path(args[-1]).write_bytes(b"\xff\xd8")
    seen = []
    paths = recclip.extract_frames("seg.mkv", 1000, 1010, 24, 4, str(tmp_path), "b",
                                   runner=runner, on_frame=seen.append, dense=(12, 2))
    assert calls == ["10", "12", "14", "16", "18", "20", "22", "26", "30"]
    assert seen == paths and len(set(paths)) == 9
    assert [sdclip.frame_capture_time(p) for p in paths] == [
        1010, 1012, 1014, 1016, 1018, 1020, 1022, 1026, 1030]
    assert paths == sorted(paths)                  # names order like the frames


def test_extract_frames_dense_start_stops_at_the_segment_end(tmp_path):
    calls = []
    def runner(args):
        calls.append(int(args[args.index("-ss") + 1]))
        pathlib.Path(args[-1]).write_bytes(b"\xff\xd8")
    recclip.extract_frames("seg.mkv", 0, recclip.SEGMENT_SECONDS - 5, 24, 4,
                           str(tmp_path), "b", runner=runner, dense=(12, 2))
    assert calls == [recclip.SEGMENT_SECONDS - 5, recclip.SEGMENT_SECONDS - 3,
                     recclip.SEGMENT_SECONDS - 1]


def test_fetch_recording_frames_passes_dense_only_when_set():
    seen = []
    def extract(*a, **k):
        seen.append(k)
        return []
    for dense in (None, (12, 2)):
        recclip.fetch_recording_frames(
            cfg=None, event_start=1000.0, span=24, out_dir="/tmp", base_dir="/r",
            segment_for=lambda *a, **k: ("/r/x.mkv", 900.0), extract=extract, dense=dense)
    assert "dense" not in seen[0] and seen[1]["dense"] == (12, 2)


def _tbox(h, w=40, x=100, y=100):
    return [x, y, x + w, y + h]


def test_select_tallest_ranks_by_height_not_area():
    # "wide" has the bigger area (side-on, mid-stride) but "tall" is the taller person.
    cands = [("wide", 0.1, _tbox(100, w=120)), ("tall", 0.1, _tbox(130, w=40))]
    assert recclip.select_largest(cands, min_gain=1.0) == "wide"
    assert recclip.select_tallest(cands) == "tall"


def test_select_tallest_prefers_boxes_not_touching_the_frame_edge():
    size = (1000, 600)
    cands = [("clean", 0.1, _tbox(120, y=100)), ("cut", 0.1, _tbox(200, y=400))]  # y2 == 600
    assert recclip.select_tallest(cands, frame_size=size) == "clean"
    assert recclip.select_tallest(cands) == "cut"          # size unknown: no edge rule


def test_select_tallest_uses_the_cut_frames_when_all_touch_the_edge():
    size = (1000, 600)
    cands = [("a", 0.1, _tbox(100, y=500)), ("b", 0.1, _tbox(150, y=450))]
    assert recclip.select_tallest(cands, frame_size=size) == "b"


def test_select_tallest_keeps_the_sharpest_on_a_near_tie_and_honours_the_blur_guard():
    cands = [("sharp", 0.01, _tbox(100)), ("taller", 0.015, _tbox(105))]
    assert recclip.select_tallest(cands) == "sharp"
    assert recclip.select_tallest(cands, min_gain=1.0) == "taller"
    cands = [("sharp", 0.10, _tbox(100)), ("smeared", 0.50, _tbox(300))]
    assert recclip.select_tallest(cands) == "sharp"


def test_select_tallest_falls_back_to_sharpest_without_every_box():
    assert recclip.select_tallest([("big", 0.5, _tbox(300)), ("sharp", 0.1, None)]) == "sharp"
    assert recclip.select_tallest([]) is None


def test_smeared_frames_marks_the_camera_swing_against_the_clip_median():
    detail = {"a": 1000, "b": 980, "pan": 350, "c": 1020, "walker": 900}.get
    frames = ["a", "b", "pan", "c", "walker"]
    assert recclip.smeared_frames(frames, detail=detail) == {"pan"}


def test_smeared_frames_needs_enough_measured_frames():
    assert recclip.smeared_frames(["a", "pan"], detail={"a": 1000, "pan": 10}.get) == set()
    detail = {"a": 1000, "b": None, "c": None, "pan": 10}.get
    assert recclip.smeared_frames(["a", "b", "c", "pan"], detail=detail) == set()


def test_frame_detail_is_none_when_it_cannot_be_measured():
    def boom(path):
        raise OSError("unreadable")
    assert recclip.frame_detail("x.jpg", variance=boom) is None
    assert recclip.frame_detail("x.jpg", variance=lambda p: float("nan")) is None
    assert recclip.frame_detail("x.jpg", variance=lambda p: 12.5) == 12.5


def test_box_height():
    assert recclip.box_height([10, 20, 30, 60]) == 40
    assert recclip.box_height(None) is None
    assert recclip.box_height(["x", 1, 2, 3]) is None


def test_fetch_recording_frames_continues_into_the_next_segment():
    seg_a = ("/r/a.mkv", 1000.0)
    seg_b = ("/r/b.mkv", 1000.0 + recclip.SEGMENT_SECONDS)
    calls = []

    def seg_for(base, host, ts):
        return seg_a if ts < seg_b[1] else seg_b

    def extract(mkv, seg_start, event_start, span, every, out_dir, base, **k):
        calls.append((mkv, seg_start, event_start, span, base))
        return [f"/tmp/{len(calls)}.jpg"]

    got = recclip.fetch_recording_frames(
        cfg=None, event_start=1000.0 + 880, span=36, out_dir="/tmp", base_dir="/r",
        segment_for=seg_for, extract=extract)
    assert [c[0] for c in calls] == ["/r/a.mkv", "/r/b.mkv"]
    assert calls[1][2] == seg_b[1] and calls[1][3] == 880 + 36 - recclip.SEGMENT_SECONDS
    assert calls[0][4] != calls[1][4]
    assert got == ["/tmp/1.jpg", "/tmp/2.jpg"]
