"""Configuration model for tapo_monitor.

A single ``cameras.yaml`` drives the whole stack: shared location/secrets plus a list
of cameras, each opting into capabilities (detection sources, tracking, scheduling,
weather gating, enrichment, coordination). Parsing is pure and fully validated so the
daemon never starts with a malformed config.

No personal data lives here — coordinates and secrets come from the config file the
operator keeps outside the repository.
"""

from __future__ import annotations

import difflib
import logging
import math
import os
import re
from dataclasses import dataclass, field, fields, is_dataclass

from . import detection as event_detection
from . import reliability, scheduling
from .macresolve import normalize_mac, valid_ssh_host

log = logging.getLogger(__name__)

ROLES = {"tracking", "static"}
SCHEDULES = {"astral", "always_night", "always_day"}
WEATHER_STRATEGIES = {"none", "disable_tracking", "lower_sensitivity"}
DETECTION_SOURCES = {"onvif", "getevents", "motion", "hubpoll", "lastalarm", "reolink",
                     "batterywake"}
# The sources the daemon actually reads events from; onvif and motion are research-only.
EVENT_SOURCES = {"getevents", "hubpoll", "lastalarm", "reolink", "batterywake"}
SMARTTRACK_KINDS = {"people", "vehicle", "pet", "baby"}
SNAPSHOT_SOURCES = {"rtsp", "sd"}
LIGHT_TRIGGER_TYPES = {"person", "motion", "pet", "tamper", "vehicle"}
LIGHT_TRIGGER_MODES = ("software", "firmware")
LIGHT_TRIGGER_WEATHER = ("off", "veto")
LIGHT_TRIGGER_DAYLIGHT = ("off", "veto")
LIGHT_TRIGGER_CANCEL = ("off", "drop")
HOLD_EXPIRY_POLICIES = {"off", "observe", "send"}
FEATURE_MODES = {"enforce", "observe"}
SD_FRAME_PICKS = {"sharpest", "largest", "tallest"}


class ConfigError(ValueError):
    """Raised when a configuration is malformed."""


@dataclass
class Location:
    lat: float | None = None
    lon: float | None = None
    tz: str | None = None


@dataclass
class WeatherConfig:
    strategy: str = "none"
    motion_normal: int = 60
    motion_rain: int = 20
    precip_threshold: float = 0.1
    clear_delay: int = 1800
    poll_interval: int = 900
    storm_park: bool = False


@dataclass
class DetectionConfig:
    sources: list[str] = field(default_factory=lambda: ["getevents"])
    strict_people: bool = True


@dataclass
class TrackingConfig:
    smarttrack: list[str] = field(default_factory=lambda: ["people"])
    # No implicit default: a camera without the preset (or a fixed lens) would be asked
    # to recall it every control tick and log the refusal each time.
    day_preset: str | None = None
    night_preset: str | None = None
    # How long the camera keeps looking where auto-track took it, in seconds. Two halves
    # of one dwell, both needed: back_time is the firmware's own return timer (30 s on the
    # C560WS) and track_hold suppresses our preset recall for the same stretch. Raising
    # either alone changes nothing — whichever is shorter still pulls the lens home.
    # None/0 keep today's behaviour. Night only: see plan_camera.
    back_time: int | None = None
    track_hold: int = 0
    # Fixed local clock end of the tracking night, in minutes after midnight, instead of
    # the sunrise that moves through the year. None keeps the shared night. Tracking and
    # its presets only: see plan_camera.
    night_end: int | None = None


@dataclass
class EnrichConfig:
    snapshot: str = "rtsp"
    groq: bool = True
    # Query the camera's white lamp (full-color night-vision light) status at alert
    # time and note it in the Telegram caption. Off by default: it costs one extra API
    # call per alert and only means anything on a camera with that hardware/feature.
    light_status: bool = False


@dataclass
class SamplerConfig:
    """Follow-up frame sampling across one event group. Off by default."""
    enabled: bool = False
    interval: int = 30      # seconds between follow-up grabs
    max_frames: int = 6     # follow-up grabs per group (interval*max_frames = window)
    group_gap: int = 90     # events closer than this belong to the same group
    stream: str | None = None  # RTSP stream for follow-up grabs; None = camera default
    # Close a motion-only group after this many consecutive frames scoring below
    # low_score (0 = off). Person/PIR-confirmed groups always run the full window.
    low_score_exit: int = 0
    low_score: float = 0.15
    # What an expiring corroboration hold does when no pan_limit recall explains it:
    # "off" drops it as hold_expired (legacy), "observe" audits what "send" would have
    # sent, "send" delivers the archived held frame. Needs scorer.motion_send_threshold.
    hold_expiry: str = "off"
    # Least held score the expiry policy acts on; None = the camera's scorer threshold
    # in force at expiry (night_threshold during its night).
    hold_expiry_min_score: float | None = None
    # A camera-confirmed person whose live frame scores below the threshold is queued for
    # the SD/recording follow-up and arms the confirmed cooldown. False (legacy): the
    # defer also closes this burst for the sampler. True: the sampler keeps sampling and
    # a person photo of the passage may pass the cooldown; the follow-up is skipped once
    # one was delivered. Needs a scorer.
    keep_sampling_on_defer: bool = False
    # Loitering: a person on this many consecutive follow-up frames of one group sends a
    # single "lingering" notice for that group (0 = off). With interval 30 s, 4 = ~2 min.
    # A sent group keeps sampling for it. Needs a scorer and loiter_frames <= max_frames.
    loiter_frames: int = 0
    # Frames without a person the streak survives (a PTZ move or a missed detection);
    # 0 = strictly consecutive.
    loiter_miss_tolerance: int = 0
    # ``observe``: the streak is counted and ``loiter_sent`` set as usual, but the notice
    # is only audited (``would_loiter``) and nothing is sent. Needs ``loiter_frames``.
    loiter_mode: str = "enforce"


@dataclass
class ScorerConfig:
    """Local object-detection scoring service. Disabled when url is None."""
    url: str | None = None
    # Opt-in failover candidates (``url:`` given as a list): ``url`` stays the first one,
    # ``urls`` holds all of them, empty for the usual string. Which one is in use is runtime
    # state read through ``scorer.active_url`` / ``scorer.score``.
    urls: tuple[str, ...] = field(default=(), metadata={"runtime_only": True})
    threshold: float = 0.4  # min subject confidence to send a frame
    timeout: int = 10       # seconds per scoring request
    # Score the whole frame plus a tiles×tiles grid and keep the best. >1 rescues distant
    # subjects that vanish once a wide frame is downscaled to the model input. 1 = off.
    tiles: int = 1
    # NAME of the env var holding the scoring service's shared token (never the token
    # itself); ``<NAME>_FILE`` may name a file with it instead. None = no authentication.
    token_env: str | None = None
    # Bare (non-PIR) motion is not alerted on a single marginal frame: a frame >= this
    # sends immediately, a frame in [threshold, motion_send_threshold) needs a second
    # corroborating frame within the sampler window. None = feature off (legacy behaviour).
    motion_send_threshold: float | None = None
    # Let a live motion frame whose event carries events_1 bit 5 (alarm code 6, the
    # camera's person class; the default profile still calls it PIR) skip that hold, as
    # the sampler already does for such a burst: at or above ``threshold`` it sends.
    person_bit_skips_hold: bool = False
    # What a frame the scorer could not score does at the camera's night: "send" passes it
    # through unverified (as always); "hold" sends nothing unverified at night - a camera
    # with a card hands the event to its follow-up, which scores it again later.
    unscored_at_night: str = "send"
    # Rects ``[x1, y1, x2, y2]`` as fractions of the frame whose people are ignored: a
    # static person-shaped object there stops counting (see scorer.apply_ignore_zones).
    ignore_zones: tuple = ()
    # Per-lens ``ignore_zones`` of a dual-lens camera, ``{"wide": (rects...), "pan_tilt":
    # (rects...)}``: a frame with a known lens is scored with ``ignore_zones`` plus its
    # lens's rects, a frame without one (SD card, recording) with ``ignore_zones`` only.
    lens_ignore_zones: dict = field(default_factory=dict)
    # Fraction (0, 1] of the frame: a person whose box exceeds it in BOTH width and height
    # is dropped (see scorer.apply_max_person_box). None = off.
    max_person_box: float | None = None
    # Rects ``[x1, y1, x2, y2]`` (fractions of the frame) of static boxes the model reports
    # as a person: a person whose box matches one in size and place (IoU) is dropped, a
    # person in front of it is not (see scorer.apply_ignore_boxes). Empty = off.
    ignore_boxes: tuple = ()
    # ``observe``: ``ignore_boxes`` drop nothing; a sent frame whose person one would have
    # dropped is audited (``would_drop_ignore_box``). Needs ``ignore_boxes``.
    ignore_boxes_mode: str = "enforce"
    # Polygons (tuples of ``(x, y)`` fractions): only people whose feet (box bottom centre)
    # stand in one count, after ``ignore_zones``. Empty = off. Fixed-view cameras only.
    alert_zones: tuple = ()
    # ``observe``: ``alert_zones`` filter nothing; a frame whose person a zone would have
    # dropped is audited (``would_drop_outside_alert_zone``). Needs ``alert_zones``.
    alert_zones_mode: str = "enforce"
    # ``observe``: a vehicle that would alert is audited (``would_send``, etype vehicle)
    # instead; nothing is sent and no cooldown armed. Needs ``alert_vehicles``.
    vehicle_mode: str = "enforce"

    # Alert on a vehicle (car/motorcycle/bus/truck) the scoring service finds at or above
    # ``vehicle_threshold``. Off by default; see detection.vehicle_alert.
    alert_vehicles: bool = False
    vehicle_threshold: float = 0.5
    # Threshold while the camera's night is on (its schedule applied to the astral night):
    # IR scenes score differently from daylight ones. None = ``threshold`` around the clock.
    night_threshold: float | None = None
    # What a sampler follow-up frame does when the scorer cannot be reached after earlier
    # frames of the same group already scored below threshold: "hold" waits for the next
    # interval (the group stays open), "open" passes the unscored frame through as before.
    # Live frames and a group's first frames always fail open.
    on_error: str = "hold"


@dataclass
class PanLimitConfig:
    """Soft pan-limit via ONVIF: keep auto-track within the span of the camera's presets."""
    enabled: bool = False
    margin: float = 0.01          # slack (ONVIF pan units) so tracking near a bound is stable
    poll_interval: int = 6        # seconds between ONVIF position polls
    onvif_port: int = 2020
    onvif_user_env: str | None = None       # names of env vars, not the secrets themselves
    onvif_password_env: str | None = None
    # Tilt is opt-in per camera: derived from presets it is only meaningful when the
    # presets sit at sensible heights, and one aimed at the sky makes the bound inert.
    tilt: bool = False
    tilt_min: float | None = None           # ignore presets outside this tilt window
    tilt_max: float | None = None
    # While a track_hold keeps the lens on a subject, the guard waits this long of
    # continuous out-of-bounds before recalling (0 = recall at once, as before).
    hold_grace: int = 20
    # Most seconds the recall waits for its evidence frame. None waits for the grab as
    # before, which is up to rtsp_timeout when the stream hangs.
    evidence_budget: float | None = None
    # False = recall first: GotoPreset goes out with no evidence grab in front of it (and
    # none after, which would show the swing back). Recall mode only; stop mode ignores it.
    recall_evidence: bool = True
    # Opt-in predictive stop: explicit presets define each restricted side; an omitted
    # side is unrestricted. Separate from the legacy span-and-recall guard.
    mode: str = "recall"
    right_preset: str | None = None
    left_preset: str | None = None
    stop_margin: float = 0.15
    stop_poll_interval: float = 0.15
    stop_cooldown: float = 30.0
    # Seconds the stop guard must stay armed without a trip before a control pass may
    # switch native tracking back ON (0 = at the first pass after a rearm, as before).
    stop_rearm_quiet_s: float = 0.0


@dataclass
class LightTriggerConfig:
    enabled: bool = False
    window: tuple[int, int] | None = None  # (start_minute, end_minute)
    types: tuple[str, ...] = ("person", "motion")
    # "software": the daemon toggles the lamp when a polled event arrives (getEvents lags
    # the event by ~20 s, so a passer-by is usually gone). "firmware": inside the window
    # the camera runs smart night vision and lights the lamp itself on detection.
    mode: str = "software"
    # "veto": while it rains, snows or is foggy (and for the weather ``clear_delay`` after) the
    # software trigger does not light the lamp, because the lamp then only lights falling
    # drops. Needs ``location:``; without coordinates the weather is unknown and nothing is
    # vetoed. Software mode only (the firmware lights the lamp itself).
    weather: str = "off"
    # "veto": the software trigger never lights the lamp between sunrise and sunset (the
    # astral night of the NIGHT_* settings / ``location:``, the same one ``night_only``
    # uses), whatever the motion. Software mode only.
    daylight: str = "off"
    # "drop": the software trigger lights the lamp on the camera's own flag, before the
    # scorer has decided; when the scorer then drops that same incident (person events, live
    # or SD path) the lamp is switched off again, ``cancel_grace`` seconds later. Software
    # mode only. "off" keeps the lamp lit for its whole on-time.
    cancel_on_drop: str = "off"
    cancel_grace: float = 0.0


@dataclass
class CoordinatorConfig:
    group: str | None = None
    handoff_preset: str | None = None
    scene_window: int = 15
    # Explicit operator-measured sequence used only for scene direction; empty means unknown.
    camera_order: tuple[str, ...] = ()


@dataclass
class BatteryWakeConfig:
    """Opt-in ``batterywake`` source: a sleeping battery camera that is never woken.

    Its own wake-up (a visitor, a press) is noticed by pinging it; ``ping_interval`` is
    the seconds between pings, ``event_wait`` how long after waking to wait for the
    recording to show up, ``frames`` how many frames to cut from it and ``send_clip``
    whether the clip is sent along with the photo.
    """
    ping_interval: float = 1.0
    event_wait: int = 75
    frames: int = 6
    send_clip: bool = True
    # Hours without any wake-up before a "silent" notice; 0 turns the notice off.
    silent_hours: float = 48.0


@dataclass
class CameraConfig:
    name: str
    host: str
    # Opt-in failover candidates (``host:`` given as a list): ``host`` stays the first
    # one, ``hosts`` holds all of them, empty for the usual scalar. ``active_host`` is the
    # address currently in use; set only at runtime, read through ``camera.active_host``.
    hosts: tuple[str, ...] = field(default=(), metadata={"runtime_only": True})
    active_host: str | None = field(default=None, repr=False, compare=False,
                                    metadata={"runtime_only": True})
    # Opt-in MAC rediscovery: the camera's MAC (lowercase, colon-separated). A camera that
    # stays unreachable is looked up by it on the LAN; the address found there becomes the
    # runtime-only ``discovered_host`` candidate (see tapo_monitor.rediscover).
    mac: str | None = None
    discovered_host: str | None = field(default=None, repr=False, compare=False,
                                        metadata={"runtime_only": True})
    # Opt-in, needs ``mac``: ssh destinations on the camera's own LAN whose neighbour
    # table is read when the local one has no entry (ARP does not cross a subnet route).
    mac_helper: tuple[str, ...] = ()
    role: str = "tracking"
    schedule: str = "astral"
    # Names of env vars holding the camera credentials (never the secrets themselves).
    user_env: str | None = None
    password_env: str | None = None
    cloud_password_env: str | None = None
    # RTSP/ONVIF credentials are often a separate account from the pytapo login, so
    # they get their own env-var-name fields. Values below name env vars, not secrets.
    rtsp_user_env: str | None = None
    rtsp_password_env: str | None = None
    rtsp_port: int = 554
    # Opt-in "tcp" drops the ICMP probe from the main loop (no CAP_NET_RAW needed)
    # and uses a TCP connect to the camera API port instead. Default "ping"
    # keeps today's behavior.
    reachability: str = "ping"
    rtsp_stream: str = "stream1"
    # Grab only a keyframe for the alert photo (``-skip_frame nokey``): a stream joined
    # mid-GOP otherwise yields a flat gray first frame. On by default for source reolink.
    rtsp_keyframes_only: bool = False
    # detection source "reolink": the camera states that start an event (motion, people,
    # vehicle, dog_cat). Empty = all of them.
    reolink_triggers: tuple[str, ...] = ()
    rtsp_timeout: int = 15  # seconds; slow cameras/Pis need >8s for the first keyframe
    # Clockwise rotation (0/90/180/270) applied at frame capture across all sources when the
    # camera is physically mounted rotated. 0 = off. Fixes the frame for the scorer, crop and
    # Telegram alike (the C560WS firmware does not expose a flip setting over the local API).
    rotate: int = 0
    sd_snapshot: bool = False  # pull the event-time frame from SD instead of live RTSP
    # Optional per-camera ceiling (seconds) for the SD follow-up window. None uses the
    # package default (Pi Zero-safe). Camera events run ~2 min; hardware that can afford
    # the download (Pi 4) may raise this to scan the whole event for the subject.
    sd_span_cap: int | None = None
    # Optional shorter first window for unconfirmed motion/PIR. A second pass can
    # expand to sd_span_cap when the short window contains no subject.
    sd_motion_span_cap: int | None = None

    # Opt-in SD follow-up for PIR-backed bare motion whose live frame was empty (people
    # the camera never confirmed as person). Costs an SD download per motion burst, so
    # keep it off on weak hardware; never sends without a subject-bearing frame.
    sd_motion: bool = False
    # Optional per-camera backpressure for slow hosts: process at most this many due
    # SD follow-ups for this camera per daemon loop. None drains all due work.
    sd_jobs_per_tick: int | None = None
    # How the follow-up picks among its above-threshold frames: "sharpest" (lowest subject
    # blur), "largest" (biggest person box among frames not much blurrier than the
    # sharpest) or "tallest" (tallest box, edge-clear first); sharpest again without boxes.
    sd_frame_pick: str = "sharpest"
    # Minimum person box height as a fraction of the frame. A live frame whose
    # subject is smaller is deferred to the SD follow-up; a sequence whose boxes
    # are all too small is audited as too_far. None (default) keeps score-only.
    min_person_height: float | None = None
    # With min_person_height: send the best small frame when no close one exists.
    # Off by default — cameras that can get a close view should not send tiny ones.
    min_person_height_fallback: bool = False
    # Extra frames every 2 s over the event's first 12 s of the follow-up window. Unset in
    # the YAML it follows sd_frame_pick: on for "largest", off for "sharpest".
    sd_dense_start: bool = False
    # Upload one follow-up frame at a time on slow links; fast links can opt into 2–4.
    sd_score_parallel: int = 1
    # Ask the scorer for faces (``?faces=1``) and, among the follow-up's above-threshold
    # frames, pick only from those with a face on the chosen person when any has one. Needs
    # a scorer with TAPO_SCORER_FACE_MODEL; without faces in the answers nothing changes.
    sd_prefer_face: bool = False
    # Camera card only: read the event's first 18 s as soon as they clear pytapo's
    # freshness guard, and the rest of the window only when that look shows nobody.
    sd_early_look: bool = False
    # Seconds of the early look (needs sd_early_look); a shorter look is due no sooner but
    # downloads faster. 18 keeps the frames at 0, 6 and 12 s.
    sd_early_span: int = 18
    # snapshot_source: recording only: the first look's length and how long after a window's
    # end it is read (recclip.RECORDING_EARLY_SPAN / RECORDING_READY_MARGIN, the defaults).
    recording_early_span: int = 24
    recording_ready_margin: int = 15
    # Camera card only: seconds a window's end must be in the past before pytapo downloads
    # it (its FRESH_RECORDING_TIME_SECONDS). The due time of every card read follows it.
    sd_fresh_guard: int = 60
    # Opt-in: after a delivered alert photo, read clip_pre_roll s before to clip_seconds s
    # after the event start from the card and send it as an H.264 clip_height-p video
    # replying to the photo (tapo_monitor.alertclip). Needs a card camera (getevents).
    clip_video: bool = False
    clip_seconds: int = 30
    clip_pre_roll: int = 2
    clip_height: int = 720
    # A recorder that serves the clip over HTTP instead of the card (a camera without a
    # readable card, e.g. source reolink): GET clip_url?start=&pre=&seconds= -> mp4, with
    # an optional bearer token from the env var clip_token_env.
    clip_url: str | None = None
    clip_token_env: str | None = None
    # "reolink_sd": a Reolink camera's clip comes from its SD card over Baichuan (the card
    # has audio, RTSP has none); clip_url, when set, is the fallback. Needs source reolink.
    clip_source: str | None = None
    # False records every alert decision exactly as if it went out (sent log, cooldowns,
    # audit) but sends no photo to Telegram: a camera that is only collecting data. System
    # notices (privacy, outage, drift) still go out.
    telegram_alerts: bool = True
    # "camera unreachable / back online" notices. False leaves them to an external watch
    # (a VPS that pings every site), so a site-wide link failure is one message from
    # that watch instead of one per camera. The outage is still tracked and logged.
    outage_notices: bool = True
    # Read the privacy switch on every control pass and tell Telegram once when the camera
    # enters or leaves privacy mode (it is not watching while the lens is parked).
    privacy_notice: bool = False
    # Read motion and person detection on every control pass and tell Telegram once when
    # either is switched off (in the Tapo app) and once when it is back on. Person
    # detection is read BEFORE the daemon re-asserts it, so a switch the self-heal flips
    # back is still reported (at most once a day), instead of never being seen.
    detection_notice: bool = False
    # Follow the Tapo app's notification switch for this camera (getMsgPushConfig): while
    # the app's notifications are off, alert photos are recorded but not sent, exactly as
    # with telegram_alerts: false. System notices still go out. An unreadable switch
    # never silences anything.
    follow_app_notifications: bool = False
    # Announce changes to the app notification switch without changing photo delivery.
    app_notifications_notice: bool = False
    # Optional AI person-detection sensitivity (0-100) re-asserted every control tick.
    # None leaves the camera's value unchanged; lower = fewer false AI-person detections.
    person_sensitivity: int | None = None
    # Detect/alert only during the astral night window. Camera control (tracking/presets)
    # still runs 24/7; during the day detection is muted (events drained silently so the
    # backlog doesn't replay at nightfall) and all Telegram — including camera-down
    # notices — is suppressed. For sites that only care about after-hours intruders.
    night_only: bool = False
    # Mute INSIDE this fixed local clock window (e.g. "00:30-04:30"); the camera reports
    # outside it (inverse of night_only, which mutes outside the astral night). Muted =
    # events drained silently, no detections and no camera-down/back-up notices.
    # Mutually exclusive with night_only: two conflicting definitions of the same gate.
    # None leaves the camera unmuted.
    quiet_hours: tuple[int, int] | None = None
    # Force IR night vision on the astral night schedule. "ir" makes the daemon set the
    # camera to inf_night_vision (B&W, faster shutter -> less motion blur) at night and
    # back to day/colour mode by day; "auto" re-asserts the camera's own auto switch each
    # tick. None leaves the camera's day/night mode untouched (its current default).
    night_vision: str | None = None
    # Where the alert snapshot's candidate frames come from: "sd" (download the event
    # segment from the camera SD, default) or "recording" (extract from a local 24/7
    # recorder mkv — full stream1, picks the sharpest above-threshold frame). "recording"
    # reuses the SD follow-up queue, so it requires sd_snapshot: true.
    snapshot_source: str = "sd"
    # Crop the alert photo to the detected person (a zoom) before sending. Needs a scorer
    # that returns a box (scorer.tiles>1 also rescues distant subjects). Off = full frame.
    crop_to_subject: bool = False
    # Take that crop from a native-resolution grab instead of the downscaled one. Off by
    # default: measured within one stream it costs about +0.5s on a slow Pi, plus a size
    # probe and a reduction per frame, so it is opt-in per camera. A stream already at
    # delivery width is detected after the grab and keeps no native original.
    crop_from_native: bool = False
    # A vehicle alert is not quieted by a person alert's wall-clock cooldown, and vice
    # versa. Event-time dedupe still applies.
    separate_vehicle_cooldown: bool = False
    # Smallest crop the zoom may produce, as a fraction of the frame. The floor keeps a
    # distant subject from arriving as a postage stamp, but it also caps the zoom: where
    # people are small and far, 0.22 surrounds them with scene they did not need. Lower it
    # per camera, and only as far as the delivered pixels allow — with crop_from_native the
    # crop is cut from a frame several times wider, so it can go lower there.
    crop_min_frac: float = 0.22
    # A crop narrower than this many source pixels is mush once delivered, so the whole
    # frame is sent as the alert and the crop only follows as a second photo. 0 = off.
    crop_min_px: int = 400
    # The same floor for a crop cut from the delivery-width frame (SD clip frames, no
    # native grab), in delivered pixels. Narrower than this, the zoom is dropped and the
    # whole frame is the only photo. 0 = off (the crop is sent however small).
    crop_min_px_delivery: int = 0
    # How this model's getEvents fields are read (detection.EVENT_PROFILES). "default" is
    # the C560WS/C260 table every camera had before; "c545d" reads alarm_type 6 / bit 32
    # as a person (no PIR on that model) and knows its pan/tilt lens moves on its own.
    event_profile: str = "default"
    # Dual-lens cameras only: a second RTSP stream (the other lens, e.g. "stream7") grabbed
    # next to rtsp_stream when an event fired on the profile's pan/tilt lens; the scorer
    # picks the better of the two frames. None (default) grabs one frame, as always.
    lens_pick_stream: str | None = None
    # With lens_pick_stream: when both lens frames show a person and the scorer counts a
    # different number of people in each, send both as one Telegram album instead of the
    # picked frame alone. Off (default): one photo, as always.
    lens_album: bool = False
    # ── hubpoll cameras (battery, hub-backed) ────────────────────────────────
    # A battery camera keeps no usable index of its own: its recordings — and therefore
    # its detections — live on the hub it is bound to, and the camera sleeps between
    # events. So the event source is the hub, and the alert frame comes from a go2rtc
    # sidecar that speaks the camera's native protocol. All unset on a normal camera.
    hub_host: str | None = None
    # Hub-side addressing. Left unset in config: the hub's own paired-device list hands
    # both out at startup, so nothing has to be transcribed by hand.
    hub_device_id: str | None = None
    hub_device_mac: str | None = None
    go2rtc_src: str | None = None       # go2rtc stream name for the snapshot
    hub_poll_interval: int = 20         # seconds between hub polls
    # Download hub clips and cut their frames on a background thread instead of the loop.
    hub_clip_worker: bool = False
    # Name the camera at the front of its alert captions ("👤 front · 23:14"). Off by
    # default: the caption stays exactly as it was.
    caption_camera: bool = False
    battery_wake: BatteryWakeConfig = field(default_factory=BatteryWakeConfig)
    # Days without a hub clip after which one Telegram notice is sent; None = off.
    inactivity_alert_days: int | None = None
    # The hub authenticates against the Tapo *account* (e-mail + account password), not a
    # camera account, so it gets its own env-var-name pair. Values name env vars.
    hub_user_env: str | None = None
    hub_password_env: str | None = None
    detection: DetectionConfig = field(default_factory=DetectionConfig)
    tracking: TrackingConfig = field(default_factory=TrackingConfig)
    weather: WeatherConfig = field(default_factory=WeatherConfig)
    enrich: EnrichConfig = field(default_factory=EnrichConfig)
    sampler: SamplerConfig = field(default_factory=SamplerConfig)
    scorer: ScorerConfig = field(default_factory=ScorerConfig)
    coordinator: CoordinatorConfig = field(default_factory=CoordinatorConfig)
    pan_limit: PanLimitConfig = field(default_factory=PanLimitConfig)
    light_trigger: LightTriggerConfig = field(default_factory=LightTriggerConfig)
    # Dual-lens cameras: False = the lens linkage was switched off on purpose, so the
    # twin expects it off. Drift check only; the daemon never writes the setting.
    lens_linkage: bool = True
    ldc: bool | None = None
    tamper_detection: bool | None = None
    tamper_sensitivity: str | None = None
    whitelamp_force_time: int | None = None
    whitelamp_intensity: int | None = None
    # Desired firmware auto-upgrade switch, reported as drift when the camera differs;
    # None = not checked. Read only: the monitor never writes it.
    firmware_auto_upgrade: bool | None = None


@dataclass
class AlertsConfig:
    cooldown: int = 120         # min seconds between detection alerts per camera
    outage_threshold: int = 900  # seconds a camera must be unreachable before alerting
    stall_threshold: int = 900  # seconds of failing daemon ticks before alerting
    event_failure_threshold: int = 300  # seconds getEvents may fail before alerting
    event_restart_threshold: int = 900  # seconds of getEvents failure before API reboot
    event_restart_enabled: bool = True  # one reboot per failure episode


@dataclass
class LoopConfig:
    # How often to poll getEvents for new detections. Kept small (seconds) so the live
    # snapshot is taken while the person is still in frame — the wide control interval
    # used to mean the snapshot was a near-minute-stale empty scene.
    event_interval: int = 4
    # How often to reconnect and re-apply camera control (tracking/sensitivity/preset).
    # Wide on purpose: these change slowly and frequent re-logins risk the C560WS lockout.
    control_interval: int = 60


@dataclass
class ObservabilityConfig:
    """Opt-in Camera Digital Twin and Shadow Detection Auditor settings."""
    digital_twin: bool = False
    probe_interval: int = 900
    drift_alerts: bool = False
    ledger: bool = False
    ledger_retention_days: int = 30
    shadow_match_window: int = 20
    # JSON status endpoint (GET /status). 0 = off, the default. It binds to
    # ``status_bind``, localhost on purpose: the endpoint is unauthenticated, so
    # exposing it beyond the host must be the operator's explicit choice.
    status_port: int = 0
    status_bind: str = "127.0.0.1"


@dataclass
class MqttConfig:
    """Opt-in outbound MQTT bridge with Home Assistant discovery (see tapo_monitor.mqtt).

    Off unless the ``mqtt:`` block is present, and then ``host`` is required. Publish-only:
    nothing is ever read back from the broker.
    """
    host: str | None = None
    port: int | None = None             # None = 8883 with tls, else 1883
    # Names of env vars holding the broker login, never the secrets themselves.
    user_env: str | None = None
    password_env: str | None = None
    tls: bool = False
    discovery_prefix: str = "homeassistant"
    base_topic: str = "tapo_monitor"
    # Off by default: alert photos show people, and they reach a broker only when asked.
    publish_images: bool = False
    # Seconds the person/motion binary sensors stay on after the last alert/detection.
    motion_off_after: int = 60
    # Off by default: true adds a Vehicle sensor and keeps pet and tamper alerts off Person.
    separate_event_types: bool = False

    @property
    def enabled(self) -> bool:
        return self.host is not None

    @property
    def effective_port(self) -> int:
        if self.port is not None:
            return self.port
        return 8883 if self.tls else 1883


@dataclass
class OutboxConfig:
    """Opt-in persistent outbox for alerts Telegram did not take (see tapo_monitor.outbox).

    Off by default, so a host without the block behaves exactly as before: a failed send
    is retried in memory for about ten minutes and then lost.
    """
    enabled: bool = False
    # None = ``outbox/`` beside the daemon's state files (health.json, runtime.json).
    dir: str | None = None
    max_age: int = 24 * 3600            # seconds; older entries are dropped, not sent
    max_entries: int = 300              # oldest dropped beyond this
    max_bytes: int = 64 * 1024 * 1024    # total stored JPEG and sidecar bytes
    max_photos: int = 10                # late photos per camera per drain
    summary: bool = True                # one "outage" text before the late photos
    lang: str = "en"                    # language of the outage text and late captions


@dataclass
class ReliabilityConfig:
    """Operational health and bounded camera self-healing policy."""
    enabled: bool = False
    auto_fix: bool = True
    allowed_repairs: tuple[str, ...] = reliability.DEFAULT_REPAIRS
    storage_health: bool = True
    latency_metrics: bool = True
    recorder_max_age: int = 300


@dataclass
class AppConfig:
    location: Location = field(default_factory=Location)
    telegram: dict = field(default_factory=dict)
    groq: dict = field(default_factory=dict)
    # Optional face-id labelling. ``names_env`` names an env var holding
    # "face_id:name,face_id:name"; absent it, recognized faces show as "unknown face".
    faces: dict = field(default_factory=dict)
    alerts: AlertsConfig = field(default_factory=AlertsConfig)
    loop: LoopConfig = field(default_factory=LoopConfig)
    observability: ObservabilityConfig = field(default_factory=ObservabilityConfig)
    reliability: ReliabilityConfig = field(default_factory=ReliabilityConfig)
    mqtt: MqttConfig = field(default_factory=MqttConfig)
    outbox: OutboxConfig = field(default_factory=OutboxConfig)
    cameras: list[CameraConfig] = field(default_factory=list)


def resolve_camera_credentials(cfg: CameraConfig):
    """Read (user, password, cloud_password) from the env vars named in ``cfg``.

    Pure-ish (env read only). Missing/unset env vars resolve to "" so callers never
    crash. ``cloud_password`` falls back to ``password`` when its env var is unset.
    """
    def env(name):
        return os.environ.get(name, "") if name else ""

    user = env(cfg.user_env)
    password = env(cfg.password_env)
    cloud = env(cfg.cloud_password_env) or password
    return user, password, cloud


def resolve_rtsp_credentials(cfg: CameraConfig):
    """Read (user, password) for RTSP from the env vars named in ``cfg``.

    Pure-ish (env read only). Missing/unset env vars resolve to "" so callers never
    crash. These are independent from the pytapo login credentials.
    """
    def env(name):
        return os.environ.get(name, "") if name else ""

    return env(cfg.rtsp_user_env), env(cfg.rtsp_password_env)


def resolve_hub_credentials(cfg: CameraConfig):
    """Read (email, password) for the camera's hub from the env vars named in ``cfg``.

    Pure-ish (env read only). Missing/unset env vars resolve to "" so callers never crash;
    the hub client then simply fails its handshake and backs off.
    """
    def env(name):
        return os.environ.get(name, "") if name else ""

    return env(cfg.hub_user_env), env(cfg.hub_password_env)


def _require(mapping, key, where):
    if key not in mapping or mapping[key] in (None, ""):
        raise ConfigError(f"{where}: missing required field '{key}'")
    return mapping[key]


def _hosts(value, where):
    """``(primary, candidates)`` from a scalar ``host`` or a list of candidates.

    A scalar gives ``(host, ())`` and behaves exactly as before; a list gives its first
    entry as the primary and every entry as a candidate (see ``camera.active_host``).
    """
    if isinstance(value, str):
        return value, ()
    if (isinstance(value, list) and value
            and all(isinstance(h, str) and h.strip() for h in value)):
        hosts = tuple(h.strip() for h in value)
        if len(set(hosts)) != len(hosts):
            raise ConfigError(f"{where}: 'host' lists the same address twice")
        return hosts[0], hosts
    raise ConfigError(f"{where}: 'host' must be an address or a non-empty list of addresses")


def _check_enum(value, allowed, key, where):
    if value not in allowed:
        opts = ", ".join(sorted(allowed))
        raise ConfigError(f"{where}: '{key}' must be one of [{opts}], got {value!r}")
    return value


def _check_bool(value, key, where):
    if not isinstance(value, bool):
        raise ConfigError(f"{where}: '{key}' must be true or false")
    return value


def _int_in_range(value, key, where, minimum=None, maximum=None):
    """An integer option: refuse bools, NaN/inf, fractions (2.9 would become 2) and values
    outside ``minimum``..``maximum``. A numeric string such as ``"554"`` is still read as
    the number it spells."""
    if isinstance(value, bool):
        raise ConfigError(f"{where}: '{key}' must be an integer, got {value!r}")
    if isinstance(value, float):
        if not math.isfinite(value) or value != int(value):
            raise ConfigError(f"{where}: '{key}' must be a whole number, got {value!r}")
        value = int(value)
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        raise ConfigError(f"{where}: '{key}' must be an integer, got {value!r}") from None
    if minimum is not None and number < minimum:
        raise ConfigError(f"{where}: '{key}' must be >= {minimum}, got {number}")
    if maximum is not None and number > maximum:
        raise ConfigError(f"{where}: '{key}' must be <= {maximum}, got {number}")
    return number


def _check_number(section, key, default, where, minimum=1):
    """Integer option of a section: reject non-numbers, bools and values below ``minimum``."""
    value = section.get(key, default)
    if isinstance(value, bool):
        raise ConfigError(f"{where}.{key} must be an integer")
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        raise ConfigError(f"{where}.{key} must be an integer, got {value!r}") from None
    if number < minimum:
        raise ConfigError(f"{where}.{key} must be >= {minimum}")
    return number


def _section(data, key):
    """Top-level mapping section (``None`` -> empty); anything else is a config error."""
    value = data.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"'{key}' must be a mapping")
    return value


def _check_subset(values, allowed, key, where):
    if not isinstance(values, list):
        raise ConfigError(f"{where}: '{key}' must be a list")
    bad = [v for v in values if v not in allowed]
    if bad:
        opts = ", ".join(sorted(allowed))
        raise ConfigError(f"{where}: '{key}' has invalid {bad}; allowed: [{opts}]")
    return values


def _field_names(cls):
    """The set of keys a section's dataclass actually reads — never a hand-kept list."""
    return frozenset(f.name for f in fields(cls)
                     if not f.metadata.get("runtime_only"))


# Renamed keys, ``{old_path: new_path}``. Paths use ``cameras[]`` for any camera index
# (``cameras[].scorer.old_name``) and both sides must share a parent section: the key is
# only renamed in place, never carried between parsers. An entry lives for one release —
# a deployed cameras.yaml keeps loading with a warning instead of the unknown-key check
# refusing the daemon start on upgrade day — and is then deleted, after which the old
# name is an ordinary unknown key again.
RENAMED_KEYS: dict[str, str] = {}


def _migrate_renamed_keys(mapping, where):
    """Return ``mapping`` with deprecated keys moved to their new names.

    Each rename warns once per occurrence with its full path. Setting both the old and
    the new key is an error rather than a silent pick, because the two values may
    differ and neither choice is safe to guess. The caller's dict is never mutated; a
    copy is returned only when something was renamed.
    """
    if not isinstance(mapping, dict) or not RENAMED_KEYS:
        return mapping
    section = re.sub(r"\[\d+\]", "[]", where)
    migrated = mapping
    for key in mapping:
        new_path = RENAMED_KEYS.get(f"{section}.{key}" if section else str(key))
        if new_path is None:
            continue
        new_key = new_path.rpartition(".")[2]
        path = f"{where}.{key}" if where else str(key)
        if new_key in mapping:
            raise ConfigError(f"{path}: renamed to {new_key!r}, which is also set; "
                              "remove the old key")
        log.warning("%s: renamed to %r; accepted for now, update the config", path, new_key)
        if migrated is mapping:
            migrated = dict(mapping)
        migrated[new_key] = migrated.pop(key)
    return migrated


def _check_keys(data, cls, where):
    """Migrate renamed keys, then reject unknown ones, in ``data`` and its sections.

    Every dataclass-typed field of ``cls`` is a nested section (a camera's scorer,
    sampler, coordinator, ...; the top level's location, alerts, loop, ...); walking the
    fields keeps this in lockstep with the schema instead of a second list of section
    names. Returns the (possibly copied) mapping the parsers must read from, so a
    renamed key reaches them under its new name.
    """
    data = _migrate_renamed_keys(data, where)
    _reject_unknown_keys(data, _field_names(cls), where)
    for f in fields(cls):
        if not is_dataclass(f.default_factory):
            continue
        path = f"{where}.{f.name}" if where else f.name
        section = _migrate_renamed_keys(data.get(f.name), path)
        if section is not data.get(f.name):
            data = {**data, f.name: section}
        _reject_unknown_keys(section, _field_names(f.default_factory), path)
    return data


def _reject_unknown_keys(mapping, known, where):
    """Reject keys in ``mapping`` that no parser reads.

    A mistyped key silently takes its default — a dropped ``rotate`` costs about a third
    of the person score — so every parse site names the stray key with its full path
    (``cameras[0].scorer.tresh``) and, when ``difflib`` finds one, the real key it
    resembles. ``known`` is derived from the section's dataclass fields via
    :func:`_field_names`, so the check cannot rot behind the schema.

    Intentionally free-form sections are exempt and never routed through here:
    ``telegram``, ``groq`` and ``faces`` are pass-through dicts on :class:`AppConfig`
    (their consumers pick the env-var-name entries they need and ignore the rest),
    so there is no schema to hold their contents against.
    """
    if not isinstance(mapping, dict):
        return
    unknown = []
    for key in mapping:
        if key in known:
            continue
        path = f"{where}.{key}" if where else str(key)
        matches = difflib.get_close_matches(str(key), sorted(known), n=1)
        hint = f" (did you mean {matches[0]!r}?)" if matches else ""
        message = f"{path}: unknown key{hint}"
        log.warning("%s", message)
        unknown.append(message)
    if unknown:
        raise ConfigError("; ".join(unknown))


def _weather(data, where):
    d = data or {}
    strategy = _check_enum(d.get("strategy", "none"), WEATHER_STRATEGIES, "weather.strategy", where)
    return WeatherConfig(
        strategy=strategy,
        motion_normal=int(d.get("motion_normal", 60)),
        motion_rain=int(d.get("motion_rain", 20)),
        precip_threshold=float(d.get("precip_threshold", 0.1)),
        clear_delay=int(d.get("clear_delay", 1800)),
        poll_interval=_int_in_range(d.get("poll_interval", 900), "weather.poll_interval",
                                    where, minimum=1),
        storm_park=_check_bool(d.get("storm_park", False), "weather.storm_park", where),
    )


def _location(data):
    """The ``location`` block: coordinates in range and a real IANA zone, or a ConfigError.

    A wrong value used to load and make every day/night decision silently fall back to
    the fixed clock hours.
    """
    if not isinstance(data, dict):
        raise ConfigError("'location' must be a mapping")
    values = {}
    for key, low, high in (("lat", -90, 90), ("lon", -180, 180)):
        value = data.get(key)
        if value is not None:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ConfigError(f"location.{key} must be a number, got {value!r}")
            if not low <= value <= high:
                raise ConfigError(f"location.{key} must be between {low} and {high}")
        values[key] = value
    tz = data.get("tz")
    if tz is not None:
        from zoneinfo import ZoneInfo

        try:
            ZoneInfo(str(tz))
        except Exception:  # noqa: BLE001 - ZoneInfo raises several types for a bad key
            raise ConfigError(f"location.tz must be an IANA zone name, got {tz!r}") from None
    return Location(lat=values["lat"], lon=values["lon"], tz=tz)


def _detection(data, where):
    d = data or {}
    sources = d.get("sources", ["getevents"])
    _check_subset(sources, DETECTION_SOURCES, "detection.sources", where)
    if not EVENT_SOURCES.intersection(sources):
        raise ConfigError(f"{where}: detection.sources needs at least one of "
                          f"{', '.join(sorted(EVENT_SOURCES))}; 'onvif' and 'motion' "
                          "raise no events on their own")
    if "batterywake" in sources and len(sources) > 1:
        raise ConfigError(f"{where}: detection source 'batterywake' (a sleeping camera "
                          "that is never woken) cannot be combined with other sources")
    if "lastalarm" in sources and "getevents" in sources:
        raise ConfigError(f"{where}: detection.sources: pick one of 'getevents' (SD card) "
                          "or 'lastalarm' (no card), not both")
    if "reolink" in sources and len(sources) > 1:
        raise ConfigError(f"{where}: detection source 'reolink' (a Reolink camera's push "
                          "events) cannot be combined with Tapo sources")
    # Do not coerce strings: bool("false") is True and would invert the policy.
    strict_people = d.get("strict_people", True)
    if not isinstance(strict_people, bool):
        raise ConfigError(f"{where}: detection.strict_people must be a boolean")
    return DetectionConfig(sources=list(sources), strict_people=strict_people)


def _battery_wake(data, where):
    d = data or {}
    ping = d.get("ping_interval", 1.0)
    if isinstance(ping, bool) or not isinstance(ping, (int, float)) or not ping > 0:
        raise ConfigError(f"{where}: battery_wake.ping_interval must be a number above 0")
    return BatteryWakeConfig(
        ping_interval=float(ping),
        event_wait=_check_number(d, "event_wait", 75, f"{where}: battery_wake", minimum=20),
        frames=_check_number(d, "frames", 6, f"{where}: battery_wake"),
        send_clip=_check_bool(d.get("send_clip", True), "battery_wake.send_clip", where),
        silent_hours=float(_check_number(d, "silent_hours", 48, f"{where}: battery_wake",
                                         minimum=0)),
    )


def sleeps(cam):
    """True for a camera that sleeps between events and must not be woken by polling."""
    sources = cam.detection.sources
    return "batterywake" in sources or ("hubpoll" in sources and "getevents" not in sources)


def _tracking(data, where):
    d = data or {}
    smarttrack = d.get("smarttrack", ["people"])
    _check_subset(smarttrack, SMARTTRACK_KINDS, "tracking.smarttrack", where)
    try:
        back_time = d.get("back_time")
        back_time = None if back_time is None else int(back_time)
        track_hold = int(d.get("track_hold") or 0)
    except (TypeError, ValueError):
        raise ConfigError(f"{where}: tracking back_time/track_hold must be whole seconds") from None
    if back_time is not None and back_time < 0:
        raise ConfigError(f"{where}: tracking.back_time must not be negative")
    if track_hold < 0:
        raise ConfigError(f"{where}: tracking.track_hold must not be negative")
    night_end = None
    if d.get("night_end") is not None:
        try:
            night_end = scheduling.parse_clock_time(d["night_end"])
        except ValueError as exc:
            raise ConfigError(f"{where}: tracking.night_end {exc}") from None
    return TrackingConfig(
        smarttrack=list(smarttrack),
        day_preset=d.get("day_preset"),
        night_preset=d.get("night_preset"),
        back_time=back_time,
        track_hold=track_hold,
        night_end=night_end,
    )


def _enrich(data, where):
    d = data or {}
    snapshot = _check_enum(d.get("snapshot", "rtsp"), SNAPSHOT_SOURCES, "enrich.snapshot", where)
    return EnrichConfig(snapshot=snapshot, groq=_check_bool(d.get("groq", True), "enrich.groq", where),
                        light_status=_check_bool(d.get("light_status", False),
                                                 "enrich.light_status", where))


def _sampler(data, where):
    d = data or {}
    try:
        interval = int(d.get("interval", 30))
        max_frames = int(d.get("max_frames", 6))
        group_gap = int(d.get("group_gap", 90))
    except (TypeError, ValueError):
        raise ConfigError(f"{where}: sampler interval/max_frames/group_gap must be integers") from None
    if interval < 1 or max_frames < 1 or group_gap < 1:
        raise ConfigError(f"{where}: sampler interval/max_frames/group_gap must be >= 1")
    try:
        low_score_exit = int(d.get("low_score_exit", 0))
        low_score = float(d.get("low_score", 0.15))
    except (TypeError, ValueError):
        raise ConfigError(f"{where}: sampler low_score_exit/low_score must be numbers") from None
    if low_score_exit < 0:
        raise ConfigError(f"{where}: sampler low_score_exit must be >= 0")
    if not 0.0 <= low_score <= 1.0:
        raise ConfigError(f"{where}: sampler low_score must be between 0 and 1")
    hold_expiry = d.get("hold_expiry", "off")
    if hold_expiry is False:
        hold_expiry = "off"          # YAML 1.1 reads a bare `off` as false
    hold_expiry = _check_enum(hold_expiry, HOLD_EXPIRY_POLICIES, "sampler.hold_expiry", where)
    hold_expiry_min_score = d.get("hold_expiry_min_score")
    if hold_expiry_min_score is not None:
        try:
            hold_expiry_min_score = float(hold_expiry_min_score)
        except (TypeError, ValueError):
            raise ConfigError(
                f"{where}: sampler hold_expiry_min_score must be a number") from None
        if not 0.0 <= hold_expiry_min_score <= 1.0:
            raise ConfigError(f"{where}: sampler hold_expiry_min_score must be between 0 and 1")
    loiter_frames = _check_int(d.get("loiter_frames", 0), "sampler.loiter_frames", where)
    loiter_miss_tolerance = _check_int(d.get("loiter_miss_tolerance", 0),
                                       "sampler.loiter_miss_tolerance", where)
    if loiter_frames < 0 or loiter_miss_tolerance < 0:
        raise ConfigError(f"{where}: sampler loiter_frames/loiter_miss_tolerance "
                          "must be >= 0")
    if loiter_frames > max_frames:
        raise ConfigError(f"{where}: sampler loiter_frames must be <= max_frames "
                          "(the group never samples more frames than that)")
    return SamplerConfig(
        enabled=_check_bool(d.get("enabled", False), "sampler.enabled", where),
        interval=interval,
        max_frames=max_frames,
        group_gap=group_gap,
        stream=d.get("stream"),
        low_score_exit=low_score_exit,
        low_score=low_score,
        hold_expiry=hold_expiry,
        hold_expiry_min_score=hold_expiry_min_score,
        keep_sampling_on_defer=_check_bool(d.get("keep_sampling_on_defer", False),
                                           "sampler.keep_sampling_on_defer", where),
        loiter_frames=loiter_frames,
        loiter_miss_tolerance=loiter_miss_tolerance,
        loiter_mode=_check_enum(d.get("loiter_mode", "enforce"), FEATURE_MODES,
                                "sampler.loiter_mode", where),
    )


def _check_int(value, key, where):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{where}: {key} must be an integer")
    return value


def _check_loiter(sampler, scorer, where):
    """Loitering judges person frames, so it cannot run without a scorer."""
    if sampler.loiter_frames and not scorer.url:
        raise ConfigError(f"{where}: sampler loiter_frames needs scorer url "
                          "(it counts scored person frames)")
    if sampler.loiter_mode == "observe" and not sampler.loiter_frames:
        raise ConfigError(f"{where}: sampler loiter_mode observe needs loiter_frames > 0")


def _check_hold_expiry(sampler, scorer, where):
    """Reject a hold expiry policy that can never act.

    Holds only exist in the ``[threshold, motion_send_threshold)`` band, so without
    ``scorer.motion_send_threshold`` nothing is ever held and ``observe``/``send`` would
    read as a switched-on policy that silently does nothing; a floor at or above that
    line can never be reached by a held score either. Both are errors, not warnings, like
    the other threshold orderings here: the config states an intent the daemon cannot
    honour. A disabled sampler is not checked — it idles every sampler key alike.
    """
    if sampler.hold_expiry == "off":
        return
    if scorer.motion_send_threshold is None:
        raise ConfigError(f"{where}: sampler hold_expiry={sampler.hold_expiry} needs "
                          "scorer motion_send_threshold (without it nothing is held)")
    floor = sampler.hold_expiry_min_score
    if floor is not None and floor >= scorer.motion_send_threshold:
        raise ConfigError(f"{where}: sampler hold_expiry_min_score must be < scorer "
                          "motion_send_threshold (a held score never reaches it)")


SCORER_ON_ERROR = ("open", "hold")


def _scorer_urls(value, where):
    """``(primary, candidates)`` from a scalar ``url`` (or None) or a list of candidates."""
    if value is None or isinstance(value, str):
        return value, ()
    if (isinstance(value, list) and value
            and all(isinstance(u, str) and u.strip() for u in value)):
        urls = tuple(u.strip() for u in value)
        if len(set(urls)) != len(urls):
            raise ConfigError(f"{where}: scorer url lists the same address twice")
        return urls[0], urls
    raise ConfigError(f"{where}: scorer url must be an address or a non-empty list of them")


def _scorer(data, where):
    d = data or {}
    url, urls = _scorer_urls(d.get("url"), where)
    try:
        threshold = float(d.get("threshold", 0.4))
        timeout = int(d.get("timeout", 10))
    except (TypeError, ValueError):
        raise ConfigError(f"{where}: scorer threshold/timeout/tiles must be numbers") from None
    if not 0.0 <= threshold <= 1.0:
        raise ConfigError(f"{where}: scorer threshold must be between 0 and 1")
    tiles = _int_in_range(d.get("tiles", 1), "scorer.tiles", where, minimum=1, maximum=8)
    if timeout < 1:
        raise ConfigError(f"{where}: scorer timeout must be >= 1 second")
    token_env = d.get("token_env")
    if token_env is not None and not (isinstance(token_env, str)
                                      and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", token_env)):
        raise ConfigError(f"{where}: scorer token_env must be the NAME of an environment "
                          "variable (letters, digits, underscore), not the token")
    motion_send_threshold = d.get("motion_send_threshold")
    if motion_send_threshold is not None:
        try:
            motion_send_threshold = float(motion_send_threshold)
        except (TypeError, ValueError):
            raise ConfigError(f"{where}: scorer motion_send_threshold must be a number") from None
        if not threshold < motion_send_threshold <= 1.0:
            raise ConfigError(
                f"{where}: scorer motion_send_threshold must be > threshold and <= 1.0")
    night_threshold = d.get("night_threshold")
    if night_threshold is not None:
        try:
            night_threshold = float(night_threshold)
        except (TypeError, ValueError):
            raise ConfigError(f"{where}: scorer night_threshold must be a number") from None
        if not 0.0 <= night_threshold <= 1.0:
            raise ConfigError(f"{where}: scorer night_threshold must be between 0 and 1")
        # At night the corroboration band is [night_threshold, motion_send_threshold).
        if motion_send_threshold is not None and not night_threshold < motion_send_threshold:
            raise ConfigError(
                f"{where}: scorer motion_send_threshold must be > night_threshold")
    person_bit_skips_hold = _check_bool(d.get("person_bit_skips_hold", False),
                                        "person_bit_skips_hold", f"{where}: scorer")
    unscored_at_night = d.get("unscored_at_night", "send")
    if unscored_at_night not in ("send", "hold"):
        raise ConfigError(f"{where}: scorer unscored_at_night must be 'send' or 'hold'")
    ignore_zones = _ignore_zones(d.get("ignore_zones"), where)
    lens_ignore_zones = _lens_ignore_zones(d.get("lens_ignore_zones"), where)
    max_person_box = d.get("max_person_box")
    if max_person_box is not None:
        if isinstance(max_person_box, bool):
            raise ConfigError(f"{where}: scorer max_person_box must be a number")
        try:
            max_person_box = float(max_person_box)
        except (TypeError, ValueError):
            raise ConfigError(f"{where}: scorer max_person_box must be a number") from None
        if not 0.0 < max_person_box <= 1.0:
            raise ConfigError(f"{where}: scorer max_person_box must be > 0 and <= 1")
    ignore_boxes = _ignore_zones(d.get("ignore_boxes"), where, name="ignore_boxes")
    ignore_boxes_mode = _check_enum(d.get("ignore_boxes_mode", "enforce"), FEATURE_MODES,
                                    "scorer.ignore_boxes_mode", where)
    if ignore_boxes_mode == "observe" and not ignore_boxes:
        raise ConfigError(f"{where}: scorer ignore_boxes_mode observe needs ignore_boxes")
    alert_vehicles = _check_bool(d.get("alert_vehicles", False), "alert_vehicles",
                                 f"{where}: scorer")
    alert_zones_mode = _check_enum(d.get("alert_zones_mode", "enforce"), FEATURE_MODES,
                                   "scorer.alert_zones_mode", where)
    vehicle_mode = _check_enum(d.get("vehicle_mode", "enforce"), FEATURE_MODES,
                               "scorer.vehicle_mode", where)
    if vehicle_mode == "observe" and not alert_vehicles:
        raise ConfigError(f"{where}: scorer vehicle_mode observe needs alert_vehicles: true")
    try:
        vehicle_threshold = float(d.get("vehicle_threshold", 0.5))
    except (TypeError, ValueError):
        raise ConfigError(f"{where}: scorer vehicle_threshold must be a number") from None
    if not 0.0 < vehicle_threshold <= 1.0:
        raise ConfigError(f"{where}: scorer vehicle_threshold must be > 0 and <= 1")
    alert_zones = _alert_zones(d.get("alert_zones"), where)
    if alert_zones_mode == "observe" and not alert_zones:
        raise ConfigError(f"{where}: scorer alert_zones_mode observe needs alert_zones")
    on_error = _check_enum(d.get("on_error", "hold"), SCORER_ON_ERROR, "scorer.on_error",
                           where)
    return ScorerConfig(url=url, urls=urls, threshold=threshold, timeout=timeout, tiles=tiles,
                        token_env=token_env,
                        motion_send_threshold=motion_send_threshold,
                        person_bit_skips_hold=person_bit_skips_hold,
                        unscored_at_night=unscored_at_night,
                        ignore_zones=ignore_zones, lens_ignore_zones=lens_ignore_zones,
                        max_person_box=max_person_box,
                        ignore_boxes=ignore_boxes, ignore_boxes_mode=ignore_boxes_mode,
                        alert_zones=alert_zones, alert_zones_mode=alert_zones_mode,
                        vehicle_mode=vehicle_mode,
                        alert_vehicles=alert_vehicles, vehicle_threshold=vehicle_threshold,
                        night_threshold=night_threshold, on_error=on_error)


def _ignore_zones(value, where, name="ignore_zones"):
    """``scorer.ignore_zones``: a list of ``[x1, y1, x2, y2]`` fractions, x1<x2, y1<y2."""
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ConfigError(f"{where}: scorer {name} must be a list of [x1, y1, x2, y2]")
    zones = []
    for zone in value:
        try:
            if isinstance(zone, (str, bytes)) or len(zone) != 4:
                raise ValueError
            x1, y1, x2, y2 = (float(v) for v in zone)
        except (TypeError, ValueError):
            raise ConfigError(f"{where}: scorer {name} entries must be "
                              "[x1, y1, x2, y2] numbers") from None
        if not (0.0 <= x1 < x2 <= 1.0 and 0.0 <= y1 < y2 <= 1.0):
            raise ConfigError(f"{where}: scorer {name} entries are fractions of the "
                              "frame with x1 < x2 and y1 < y2")
        zones.append((x1, y1, x2, y2))
    return tuple(zones)


def _lens_ignore_zones(value, where):
    """``scorer.lens_ignore_zones``: ``{lens: [[x1, y1, x2, y2], ...]}`` (lens names are
    checked against the event profile by the camera parser)."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ConfigError(f"{where}: scorer lens_ignore_zones must map a lens name to a "
                          "list of [x1, y1, x2, y2]")
    out = {}
    for lens, zones in value.items():
        parsed = _ignore_zones(zones if zones is not None else [],
                               f"{where}: lens_ignore_zones[{lens}]")
        if parsed:
            out[str(lens)] = parsed
    return out


def _alert_zones(value, where):
    """``scorer.alert_zones``: a list of polygons, each >= 3 ``[x, y]`` fraction points."""
    if value is None:
        return ()
    msg = f"{where}: scorer alert_zones must be a list of polygons of >= 3 [x, y] points"
    if not isinstance(value, list):
        raise ConfigError(msg)
    zones = []
    for polygon in value:
        if not isinstance(polygon, list) or len(polygon) < 3:
            raise ConfigError(msg)
        points = []
        for point in polygon:
            try:
                if isinstance(point, (str, bytes)) or len(point) != 2:
                    raise ValueError
                x, y = (float(v) for v in point)
            except (TypeError, ValueError):
                raise ConfigError(msg) from None
            if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
                raise ConfigError(f"{where}: scorer alert_zones points are fractions of the "
                                  "frame (0 to 1)")
            points.append((x, y))
        n = len(points)
        area2 = sum(points[i][0] * points[(i + 1) % n][1] - points[(i + 1) % n][0] * points[i][1]
                    for i in range(n))
        if abs(area2) < 1e-9:
            raise ConfigError(f"{where}: scorer alert_zones polygons must enclose an area")
        zones.append(tuple(points))
    return tuple(zones)


def _pan_limit(data, where):
    d = data or {}
    try:
        margin = float(d.get("margin", 0.01))
        poll_interval = int(d.get("poll_interval", 6))
        onvif_port = int(d.get("onvif_port", 2020))
        hold_grace = int(d.get("hold_grace", 20))
    except (TypeError, ValueError):
        raise ConfigError(f"{where}: pan_limit margin/poll_interval/onvif_port/hold_grace "
                          "must be numbers") from None
    if poll_interval < 1:
        raise ConfigError(f"{where}: pan_limit poll_interval must be >= 1")
    if hold_grace < 0:
        raise ConfigError(f"{where}: pan_limit hold_grace must be >= 0")
    tilt_min = d.get("tilt_min")
    tilt_max = d.get("tilt_max")
    try:
        tilt_min = None if tilt_min is None else float(tilt_min)
        tilt_max = None if tilt_max is None else float(tilt_max)
    except (TypeError, ValueError):
        raise ConfigError(f"{where}: pan_limit tilt_min/tilt_max must be numbers") from None
    if tilt_min is not None and tilt_max is not None and tilt_min >= tilt_max:
        raise ConfigError(f"{where}: pan_limit tilt_min must be below tilt_max")
    evidence_budget = d.get("evidence_budget")
    if evidence_budget is not None:
        if (isinstance(evidence_budget, bool) or not isinstance(evidence_budget, (int, float))
                or not math.isfinite(evidence_budget) or evidence_budget <= 0):
            raise ConfigError(f"{where}: pan_limit evidence_budget must be a positive "
                              "number of seconds")
        evidence_budget = float(evidence_budget)
    recall_evidence = _check_bool(d.get("recall_evidence", True), "recall_evidence",
                                  f"{where}: pan_limit")
    if not recall_evidence and evidence_budget is not None:
        raise ConfigError(f"{where}: pan_limit evidence_budget has no frame to wait for "
                          "when recall_evidence is false; drop one of them")
    mode = d.get("mode", "recall")
    if mode not in ("recall", "stop"):
        raise ConfigError(f"{where}: pan_limit mode must be recall or stop")
    sides = {}
    for key in ("right_preset", "left_preset"):
        value = d.get(key)
        if value is not None and (isinstance(value, bool) or not str(value).strip()):
            raise ConfigError(f"{where}: pan_limit {key} must be a preset token")
        sides[key] = None if value is None else str(value).strip()
    try:
        stop_margin = float(d.get("stop_margin", 0.15))
        stop_poll_interval = float(d.get("stop_poll_interval", 0.15))
        stop_cooldown = float(d.get("stop_cooldown", 30))
    except (TypeError, ValueError):
        raise ConfigError(f"{where}: pan_limit stop settings must be numbers") from None
    if not math.isfinite(stop_margin) or not 0 < stop_margin < 1:
        raise ConfigError(f"{where}: pan_limit stop_margin must be between 0 and 1")
    if not math.isfinite(stop_poll_interval) or not 0.05 <= stop_poll_interval <= 1:
        raise ConfigError(f"{where}: pan_limit stop_poll_interval must be 0.05..1 seconds")
    if not math.isfinite(stop_cooldown) or stop_cooldown < 1:
        raise ConfigError(f"{where}: pan_limit stop_cooldown must be >= 1 second")
    stop_rearm_quiet_s = d.get("stop_rearm_quiet_s", 0)
    if isinstance(stop_rearm_quiet_s, bool) or not isinstance(stop_rearm_quiet_s, (int, float)):
        raise ConfigError(f"{where}: pan_limit stop_rearm_quiet_s must be a number of seconds")
    stop_rearm_quiet_s = float(stop_rearm_quiet_s)
    if not math.isfinite(stop_rearm_quiet_s) or not 0 <= stop_rearm_quiet_s <= 3600:
        raise ConfigError(f"{where}: pan_limit stop_rearm_quiet_s must be 0..3600 seconds")
    if mode == "stop":
        if sides["right_preset"] is None:
            raise ConfigError(f"{where}: pan_limit stop mode needs right_preset")
        if sides["right_preset"] == sides["left_preset"]:
            raise ConfigError(f"{where}: pan_limit stop presets must differ")
        if d.get("tilt", False):
            raise ConfigError(f"{where}: pan_limit stop mode currently supports pan only")
    return PanLimitConfig(
        enabled=_check_bool(d.get("enabled", False), "enabled", f"{where}: pan_limit"),
        margin=margin,
        poll_interval=poll_interval,
        onvif_port=onvif_port,
        onvif_user_env=d.get("onvif_user_env"),
        onvif_password_env=d.get("onvif_password_env"),
        tilt=_check_bool(d.get("tilt", False), "tilt", f"{where}: pan_limit"),
        tilt_min=tilt_min,
        tilt_max=tilt_max,
        hold_grace=hold_grace,
        evidence_budget=evidence_budget,
        recall_evidence=recall_evidence,
        mode=mode,
        **sides,
        stop_margin=stop_margin,
        stop_poll_interval=stop_poll_interval,
        stop_cooldown=stop_cooldown,
        stop_rearm_quiet_s=stop_rearm_quiet_s,
    )


def _light_trigger(data, where):
    if data is None:
        return LightTriggerConfig()
    if isinstance(data, LightTriggerConfig):
        return data
    if isinstance(data, str):
        try:
            window = scheduling.parse_clock_window(data)
        except ValueError as exc:
            raise ConfigError(f"{where}: 'light_trigger' {exc}") from None
        return LightTriggerConfig(enabled=True, window=window, types=("person", "motion"))
    if isinstance(data, dict):
        raw_window = data.get("window")
        window = None
        if raw_window is not None:
            try:
                window = scheduling.parse_clock_window(raw_window)
            except ValueError as exc:
                raise ConfigError(f"{where}: 'light_trigger.window' {exc}") from None
        enabled = (_check_bool(data["enabled"], "light_trigger.enabled", where)
                   if "enabled" in data else (window is not None))
        raw_types = data.get("types", ("person", "motion"))
        if not isinstance(raw_types, (list, tuple)):
            raise ConfigError(f"{where}: 'light_trigger.types' must be a list")
        for t in raw_types:
            if not isinstance(t, str) or t not in LIGHT_TRIGGER_TYPES:
                opts = ", ".join(sorted(LIGHT_TRIGGER_TYPES))
                raise ConfigError(f"{where}: 'light_trigger.types' has invalid {t!r}; allowed: [{opts}]")
        mode = data.get("mode", "software")
        if mode not in LIGHT_TRIGGER_MODES:
            raise ConfigError(f"{where}: 'light_trigger.mode' must be one of "
                              f"{', '.join(LIGHT_TRIGGER_MODES)}")
        weather_mode = data.get("weather", "off")
        if weather_mode is False or weather_mode is None:   # YAML 1.1 reads a bare `off` as False
            weather_mode = "off"
        if weather_mode not in LIGHT_TRIGGER_WEATHER:
            raise ConfigError(f"{where}: 'light_trigger.weather' must be one of "
                              f"{', '.join(LIGHT_TRIGGER_WEATHER)}")
        if weather_mode == "veto" and mode != "software":
            raise ConfigError(f"{where}: 'light_trigger.weather: veto' needs mode: software "
                              "(in firmware mode the camera lights the lamp itself)")
        daylight_mode = data.get("daylight", "off")
        if daylight_mode is False or daylight_mode is None:
            daylight_mode = "off"
        if daylight_mode not in LIGHT_TRIGGER_DAYLIGHT:
            raise ConfigError(f"{where}: 'light_trigger.daylight' must be one of "
                              f"{', '.join(LIGHT_TRIGGER_DAYLIGHT)}")
        if daylight_mode == "veto" and mode != "software":
            raise ConfigError(f"{where}: 'light_trigger.daylight: veto' needs mode: software "
                              "(in firmware mode the camera lights the lamp itself)")
        cancel_mode = data.get("cancel_on_drop", "off")
        if cancel_mode is False or cancel_mode is None:
            cancel_mode = "off"
        if cancel_mode not in LIGHT_TRIGGER_CANCEL:
            raise ConfigError(f"{where}: 'light_trigger.cancel_on_drop' must be one of "
                              f"{', '.join(LIGHT_TRIGGER_CANCEL)}")
        if cancel_mode == "drop" and mode != "software":
            raise ConfigError(f"{where}: 'light_trigger.cancel_on_drop: drop' needs mode: software "
                              "(in firmware mode the camera lights the lamp itself)")
        cancel_grace = _check_number(data, "cancel_grace", 0, "light_trigger", minimum=0)
        if cancel_grace > 300:
            raise ConfigError(f"{where}: 'light_trigger.cancel_grace' must be at most 300 seconds")
        return LightTriggerConfig(enabled=enabled, window=window, types=tuple(raw_types),
                                  mode=mode, weather=weather_mode, daylight=daylight_mode,
                                  cancel_on_drop=cancel_mode, cancel_grace=float(cancel_grace))
    raise ConfigError(f"{where}: 'light_trigger' must be a string or mapping")


def _reliability(data, where):
    d = data or {}
    try:
        recorder_max_age = int(d.get("recorder_max_age", 300))
    except (TypeError, ValueError):
        raise ConfigError(f"{where}: reliability.recorder_max_age must be an integer") from None
    if recorder_max_age < 1:
        raise ConfigError(f"{where}: reliability.recorder_max_age must be >= 1")
    try:
        allowed_repairs = reliability.normalize_repairs(
            d.get("allowed_repairs", reliability.DEFAULT_REPAIRS)
        )
    except (TypeError, ValueError) as exc:
        raise ConfigError(str(exc)) from None
    return ReliabilityConfig(
        enabled=_check_bool(d.get("enabled", False), "enabled", "reliability"),
        auto_fix=_check_bool(d.get("auto_fix", True), "auto_fix", "reliability"),
        allowed_repairs=allowed_repairs,
        storage_health=_check_bool(d.get("storage_health", True), "storage_health",
                                   "reliability"),
        latency_metrics=_check_bool(d.get("latency_metrics", True), "latency_metrics",
                                    "reliability"),
        recorder_max_age=recorder_max_age,
    )


def _topic_part(value, key):
    """A topic prefix from the config: non-empty text without wildcards or empty levels."""
    where = f"mqtt.{key}"
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where} must be a non-empty string")
    if any(ch in value for ch in "+#\0") or any(ch.isspace() for ch in value):
        raise ConfigError(f"{where} must not contain '+', '#', NUL or whitespace")
    if any(not level for level in value.split("/")):
        raise ConfigError(f"{where} must not start or end with '/' or contain '//'")
    return value


def mqtt_slug(name) -> str:
    """A camera name as one topic level and id fragment: [A-Za-z0-9_-] only. Pure."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(name))


def _mqtt(data, cameras):
    """Parse the optional ``mqtt:`` block; absent (or null) keeps the bridge off."""
    if data is None:
        return MqttConfig()
    if not isinstance(data, dict):
        raise ConfigError("mqtt must be a mapping")
    host = data.get("host")
    if not isinstance(host, str) or not host.strip():
        raise ConfigError("mqtt: missing required field 'host' (remove the block to turn MQTT off)")
    port = data.get("port")
    if port is not None:
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ConfigError("mqtt.port must be an integer between 1 and 65535")
    for key in ("user_env", "password_env"):
        value = data.get(key)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ConfigError(f"mqtt.{key} must name an environment variable")
    if data.get("password_env") and not data.get("user_env"):
        raise ConfigError("mqtt.password_env needs mqtt.user_env as well")
    tls = _check_bool(data.get("tls", False), "tls", "mqtt")
    publish_images = _check_bool(data.get("publish_images", False), "publish_images", "mqtt")
    separate_event_types = _check_bool(data.get("separate_event_types", False),
                                       "separate_event_types", "mqtt")
    off_after = data.get("motion_off_after", 60)
    if isinstance(off_after, bool) or not isinstance(off_after, int) or off_after < 1:
        raise ConfigError("mqtt.motion_off_after must be an integer >= 1 (seconds)")
    slugs = {}
    for cam in cameras:
        slug = mqtt_slug(cam.name)
        if slug in slugs:
            raise ConfigError(f"mqtt: cameras {slugs[slug]!r} and {cam.name!r} map to the same "
                              f"topic level {slug!r}; rename one")
        slugs[slug] = cam.name
    return MqttConfig(
        host=host.strip(),
        port=port,
        user_env=data.get("user_env"),
        password_env=data.get("password_env"),
        tls=tls,
        discovery_prefix=_topic_part(data.get("discovery_prefix", "homeassistant"),
                                     "discovery_prefix"),
        base_topic=_topic_part(data.get("base_topic", "tapo_monitor"), "base_topic"),
        publish_images=publish_images,
        motion_off_after=off_after,
        separate_event_types=separate_event_types,
    )


def _mac(value, where):
    """The optional ``mac:`` in lowercase colon form; ``-``/``:`` and any case accepted."""
    if value is None:
        return None
    mac = normalize_mac(value) if isinstance(value, str) else None
    if mac is None:
        raise ConfigError(f"{where}: 'mac' must be a MAC address like 02:00:00:aa:bb:cc")
    return mac


MAX_MAC_HELPERS = 4


def _mac_helper(value, mac, where):
    """The optional ``mac_helper`` (an ssh destination or a list) as a tuple."""
    if value is None:
        return ()
    items = [value] if isinstance(value, str) else value
    if (not isinstance(items, list) or not items or len(items) > MAX_MAC_HELPERS
            or not all(valid_ssh_host(h) for h in items) or len(set(items)) != len(items)):
        raise ConfigError(f"{where}: 'mac_helper' must be an ssh host (letters, digits, "
                          f"'.', '_', '@', '-'; not starting with '-') or a list of up to "
                          f"{MAX_MAC_HELPERS} different ones")
    if not mac:
        raise ConfigError(f"{where}: 'mac_helper' needs 'mac' (the MAC it looks up)")
    return tuple(items)


def _coerced_int(data, key, default, where):
    """``int()`` of an option that may be written as a number or a numeric string."""
    try:
        return int(data.get(key, default))
    except (TypeError, ValueError):
        raise ConfigError(f"{where}: '{key}' must be an integer") from None


def _coordinator_options(data, where):
    """Parse the ``coordinator`` block."""
    coord = data.get("coordinator") or {}
    try:
        scene_window = int(coord.get("scene_window", 15))
    except (TypeError, ValueError):
        raise ConfigError(f"{where}: 'coordinator.scene_window' must be an integer") from None
    if scene_window < 1:
        raise ConfigError(f"{where}: 'coordinator.scene_window' must be >= 1")
    raw_camera_order = coord.get("camera_order", ())
    if raw_camera_order is None:
        raw_camera_order = ()
    if not isinstance(raw_camera_order, (list, tuple)):
        raise ConfigError(f"{where}: 'coordinator.camera_order' must be a list")
    if any(not isinstance(item, str) or not item.strip() for item in raw_camera_order):
        raise ConfigError(f"{where}: 'coordinator.camera_order' entries must be non-empty strings")
    camera_order = tuple(item.strip() for item in raw_camera_order)
    if len(set(camera_order)) != len(camera_order):
        raise ConfigError(f"{where}: 'coordinator.camera_order' must not contain duplicates")
    return CoordinatorConfig(
        group=coord.get("group"),
        handoff_preset=coord.get("handoff_preset"),
        scene_window=scene_window,
        camera_order=camera_order,
    )


def _rtsp_options(data, where):
    """Validate reachability and the RTSP port/timeout."""
    reachability = _check_enum(data.get("reachability", "ping"),
                               {"ping", "tcp"}, "reachability", where)
    rtsp_port = _int_in_range(data.get("rtsp_port", 554), "rtsp_port", where,
                              minimum=1, maximum=65535)
    rtsp_timeout = _coerced_int(data, "rtsp_timeout", 15, where)
    if rtsp_timeout < 1:
        raise ConfigError(f"{where}: 'rtsp_timeout' must be >= 1 second")
    return {"reachability": reachability, "rtsp_port": rtsp_port, "rtsp_timeout": rtsp_timeout}


def _sd_options(data, where):
    """Validate the SD-card sampling options; returns CameraConfig kwargs."""
    sd_jobs_per_tick = None
    if data.get("sd_jobs_per_tick") is not None:
        try:
            sd_jobs_per_tick = int(data["sd_jobs_per_tick"])
        except (TypeError, ValueError):
            raise ConfigError(f"{where}: 'sd_jobs_per_tick' must be an integer") from None
        if sd_jobs_per_tick < 1:
            raise ConfigError(f"{where}: 'sd_jobs_per_tick' must be >= 1")
    sd_frame_pick = _check_enum(data.get("sd_frame_pick", "sharpest"), SD_FRAME_PICKS,
                                "sd_frame_pick", where)
    min_person_height = data.get("min_person_height")
    if min_person_height is not None:
        if isinstance(min_person_height, bool):
            raise ConfigError(f"{where}: min_person_height must be a number")
        try:
            min_person_height = float(min_person_height)
        except (TypeError, ValueError):
            raise ConfigError(f"{where}: min_person_height must be a number") from None
        if not 0.0 <= min_person_height <= 1.0:
            raise ConfigError(f"{where}: min_person_height must be between 0 and 1")
    min_person_height_fallback = _check_bool(
        data.get("min_person_height_fallback", False), "min_person_height_fallback", where)
    sd_dense_start = data.get("sd_dense_start")
    if sd_dense_start is None:
        sd_dense_start = sd_frame_pick in ("largest", "tallest")
    elif not isinstance(sd_dense_start, bool):
        raise ConfigError(f"{where}: 'sd_dense_start' must be true or false")
    sd_score_parallel = _clip_int(data, "sd_score_parallel", 1, 1, 4, where)
    sd_prefer_face = data.get("sd_prefer_face", False)
    if not isinstance(sd_prefer_face, bool):
        raise ConfigError(f"{where}: 'sd_prefer_face' must be true or false")
    sd_fresh_guard = _coerced_int(data, "sd_fresh_guard", 60, where)
    if not 10 <= sd_fresh_guard <= 120:
        raise ConfigError(f"{where}: 'sd_fresh_guard' must be between 10 and 120")
    sd_early_span = _clip_int(data, "sd_early_span", 18, 6, 30, where)
    recording_early_span = _clip_int(data, "recording_early_span", 24, 6, 60, where)
    recording_ready_margin = _clip_int(data, "recording_ready_margin", 15, 5, 60, where)
    return {
        "sd_jobs_per_tick": sd_jobs_per_tick,
        "sd_frame_pick": sd_frame_pick,
        "min_person_height": min_person_height,
        "min_person_height_fallback": min_person_height_fallback,
        "sd_dense_start": sd_dense_start,
        "sd_score_parallel": sd_score_parallel,
        "sd_prefer_face": sd_prefer_face,
        "sd_fresh_guard": sd_fresh_guard,
        "sd_early_span": sd_early_span,
        "recording_early_span": recording_early_span,
        "recording_ready_margin": recording_ready_margin,
    }


def _clip_options(data, where):
    """Validate the clip_* options; returns CameraConfig kwargs."""
    clip_video = _check_bool(data.get("clip_video", False), "clip_video", where)
    clip_seconds = _clip_int(data, "clip_seconds", 30, 5, 60, where)
    clip_pre_roll = _clip_int(data, "clip_pre_roll", 2, 0, 10, where)
    clip_height = _clip_int(data, "clip_height", 720, 240, 1080, where)
    clip_url = data.get("clip_url")
    if clip_url is not None and not (isinstance(clip_url, str)
                                     and clip_url.startswith(("http://", "https://"))):
        raise ConfigError(f"{where}: 'clip_url' must be an http:// or https:// URL")
    clip_token_env = data.get("clip_token_env")
    if clip_token_env is not None and not isinstance(clip_token_env, str):
        raise ConfigError(f"{where}: 'clip_token_env' must be an environment variable name")
    clip_source = data.get("clip_source")
    if clip_source is not None and clip_source != "reolink_sd":
        raise ConfigError(f"{where}: 'clip_source' must be 'reolink_sd'")
    return {
        "clip_video": clip_video,
        "clip_seconds": clip_seconds,
        "clip_pre_roll": clip_pre_roll,
        "clip_height": clip_height,
        "clip_url": clip_url,
        "clip_token_env": clip_token_env,
        "clip_source": clip_source,
    }


def _crop_options(data, where):
    """Validate the crop_* options; returns CameraConfig kwargs."""
    # Without a crop to spend it on, a native grab is pure cost — several seconds per frame
    # on a slow Pi — and nothing would ever use the detail.
    crop_from_native = _check_bool(data.get("crop_from_native", False), "crop_from_native", where)
    crop_to_subject = _check_bool(data.get("crop_to_subject", False), "crop_to_subject", where)
    if crop_from_native and not crop_to_subject:
        raise ConfigError(f"{where}: crop_from_native requires crop_to_subject: true")
    try:
        crop_min_frac = float(data.get("crop_min_frac", 0.22))
    except (TypeError, ValueError):
        raise ConfigError(f"{where}: 'crop_min_frac' must be a number") from None
    # A floor of 0 disables the postage-stamp guard entirely; above 1 it cannot fit.
    if not 0 < crop_min_frac <= 1:
        raise ConfigError(f"{where}: 'crop_min_frac' must be greater than 0 and at most 1")
    try:
        if isinstance(data.get("crop_min_px"), bool):
            raise ValueError
        crop_min_px = int(data.get("crop_min_px", 400))
    except (TypeError, ValueError):
        raise ConfigError(f"{where}: 'crop_min_px' must be a whole number") from None
    if crop_min_px < 0:
        raise ConfigError(f"{where}: 'crop_min_px' must be 0 or more")
    try:
        if isinstance(data.get("crop_min_px_delivery"), bool):
            raise ValueError
        crop_min_px_delivery = int(data.get("crop_min_px_delivery", 0))
    except (TypeError, ValueError):
        raise ConfigError(f"{where}: 'crop_min_px_delivery' must be a whole number") from None
    if crop_min_px_delivery < 0:
        raise ConfigError(f"{where}: 'crop_min_px_delivery' must be 0 or more")
    return {
        "crop_min_frac": crop_min_frac,
        "crop_min_px": crop_min_px,
        "crop_min_px_delivery": crop_min_px_delivery,
    }


def _check_source_limits(data, detection, mac, where):
    """Reject options the detection sources cannot serve (mac, SD card)."""
    if mac and ("reolink" in detection.sources or "getevents" not in detection.sources
                and "hubpoll" in detection.sources):
        raise ConfigError(f"{where}: 'mac' (rediscovery) needs a Tapo camera polled over "
                          f"the network, not a Reolink or hub-only camera")
    if "lastalarm" in detection.sources and (
            data.get("sd_snapshot") or data.get("sd_motion")
            or data.get("snapshot_source") == "recording"):
        raise ConfigError(f"{where}: detection source 'lastalarm' is for cameras without an "
                          "SD card; sd_snapshot / sd_motion / recording are not allowed")
    if "reolink" in detection.sources and (
            data.get("sd_snapshot") or data.get("sd_motion")
            or data.get("snapshot_source") == "recording"):
        raise ConfigError(f"{where}: detection source 'reolink' has no SD-card path; "
                          "sd_snapshot / sd_motion / recording are not allowed")


def _check_source_clip_rules(data, detection, clip_video, clip_url, clip_source, mac, where):
    """Cross-check batterywake / clip options against the detection sources."""
    if "batterywake" in detection.sources:
        if data.get("sd_snapshot") or clip_video or mac:
            raise ConfigError(f"{where}: detection source 'batterywake' has no SD-card or "
                              "network-polled path; sd_snapshot, clip_video and mac are "
                              "not allowed")
    elif data.get("battery_wake") is not None:
        raise ConfigError(f"{where}: 'battery_wake' requires detection source 'batterywake'")
    if clip_source and "reolink" not in detection.sources:
        raise ConfigError(f"{where}: 'clip_source: reolink_sd' needs detection source "
                          "'reolink'")
    if (clip_video and not clip_url and not clip_source
            and "getevents" not in detection.sources):
        raise ConfigError(f"{where}: clip_video reads the camera's SD card and needs "
                          "detection source 'getevents', or a recorder in 'clip_url'")


def _hub_options(data, detection, rotate, where):
    """Validate the hub-poll options; returns CameraConfig kwargs."""
    hub_poll_interval = _coerced_int(data, "hub_poll_interval", 20, where)
    if hub_poll_interval < 1:
        raise ConfigError(f"{where}: 'hub_poll_interval' must be >= 1")
    hub_clip_worker = _check_bool(data.get("hub_clip_worker", False), "hub_clip_worker", where)
    caption_camera = _check_bool(data.get("caption_camera", False), "caption_camera", where)
    inactivity_alert_days = data.get("inactivity_alert_days")
    if inactivity_alert_days is not None:
        if (isinstance(inactivity_alert_days, bool)
                or not isinstance(inactivity_alert_days, int)
                or not 1 <= inactivity_alert_days <= 90):
            # 90 is the widest clip-index window the hub answers before timing out.
            raise ConfigError(
                f"{where}: 'inactivity_alert_days' must be an integer from 1 to 90")
        if "hubpoll" not in detection.sources:
            raise ConfigError(
                f"{where}: 'inactivity_alert_days' requires detection source 'hubpoll'")
    if "hubpoll" in detection.sources:
        # Both are load-bearing: the hub is the only event source such a camera has, and
        # go2rtc the only way to a frame (no usable RTSP). Missing either means a camera
        # that could never produce an alert, so refuse at startup rather than at 3 a.m.
        if not data.get("hub_host"):
            raise ConfigError(f"{where}: detection source 'hubpoll' requires 'hub_host'")
        if not data.get("go2rtc_src"):
            raise ConfigError(f"{where}: detection source 'hubpoll' requires 'go2rtc_src'")
        if rotate:
            # go2rtc hands over a finished JPEG; there is no capture-time filter behind it,
            # so a rotation set here would be silently dropped and the scorer would see the
            # scene sideways. Refuse rather than pretend.
            raise ConfigError(f"{where}: 'rotate' is not supported with detection source "
                              f"'hubpoll' (frames come from go2rtc)")
        if _check_bool(data.get("crop_from_native", False), "crop_from_native", where):
            # Neither frame path carries a native original to crop from — the hub clip and
            # the sidecar both deliver one finished JPEG — so the flag would cost the crop
            # its detail while buying nothing.
            raise ConfigError(f"{where}: 'crop_from_native' is not supported with detection "
                              f"source 'hubpoll' (no native frame is grabbed)")
    return {
        "hub_poll_interval": hub_poll_interval,
        "hub_clip_worker": hub_clip_worker,
        "caption_camera": caption_camera,
        "inactivity_alert_days": inactivity_alert_days,
    }


def _device_options(data, where):
    """Validate the camera-setting passthroughs; returns CameraConfig kwargs."""
    ldc = data.get("ldc")
    if ldc is not None and not isinstance(ldc, bool):
        raise ConfigError(f"{where}: 'ldc' must be a boolean")
    firmware_auto_upgrade = data.get("firmware_auto_upgrade")
    if firmware_auto_upgrade is not None and not isinstance(firmware_auto_upgrade, bool):
        raise ConfigError(f"{where}: 'firmware_auto_upgrade' must be a boolean")
    tamper_detection = data.get("tamper_detection")
    if tamper_detection is not None and not isinstance(tamper_detection, bool):
        raise ConfigError(f"{where}: 'tamper_detection' must be a boolean")
    tamper_sensitivity = data.get("tamper_sensitivity")
    if tamper_sensitivity is not None and tamper_sensitivity not in ("low", "normal", "high"):
        raise ConfigError(f"{where}: 'tamper_sensitivity' must be one of 'low', 'normal', 'high'")
    whitelamp_force_time = data.get("whitelamp_force_time")
    if whitelamp_force_time is not None:
        try:
            whitelamp_force_time = int(whitelamp_force_time)
        except (TypeError, ValueError):
            raise ConfigError(f"{where}: 'whitelamp_force_time' must be an integer") from None
        if not 5 <= whitelamp_force_time <= 300:
            raise ConfigError(f"{where}: 'whitelamp_force_time' must be between 5 and 300 seconds")
    whitelamp_intensity = data.get("whitelamp_intensity")
    if whitelamp_intensity is not None:
        try:
            whitelamp_intensity = int(whitelamp_intensity)
        except (TypeError, ValueError):
            raise ConfigError(f"{where}: 'whitelamp_intensity' must be an integer") from None
        if not 1 <= whitelamp_intensity <= 100:
            raise ConfigError(f"{where}: 'whitelamp_intensity' must be between 1 and 100")
    return {
        "ldc": ldc,
        "firmware_auto_upgrade": firmware_auto_upgrade,
        "tamper_detection": tamper_detection,
        "tamper_sensitivity": tamper_sensitivity,
        "whitelamp_force_time": whitelamp_force_time,
        "whitelamp_intensity": whitelamp_intensity,
    }


def _check_zone_lenses(scorer, event_profile, where):
    """Check scorer zones against the event_profile's lenses."""
    if scorer.alert_zones and event_detection.event_profile(event_profile).pt_channel is not None:
        # A zone is drawn on one view; a second lens or a moving pan/tilt lens has another.
        raise ConfigError(f"{where}: scorer alert_zones need a fixed view; this event_profile "
                          f"has a pan/tilt lens (use ignore_zones or no zones)")
    if scorer.lens_ignore_zones:
        lens_names = {lens.replace("/", "_")
                      for lens in event_detection.event_profile(event_profile)
                      .stream_lenses.values()}
        if not lens_names:
            raise ConfigError(f"{where}: scorer lens_ignore_zones need an event_profile with "
                              f"a pan/tilt lens (e.g. c545d); use ignore_zones instead")
        for lens in scorer.lens_ignore_zones:
            if lens not in lens_names:
                raise ConfigError(f"{where}: scorer lens_ignore_zones has unknown lens "
                                  f"{lens!r} (known: {', '.join(sorted(lens_names))})")


def _lens_options(data, scorer, event_profile, where):
    """Validate lens_pick_stream / lens_album / lens_linkage."""
    lens_linkage = _check_bool(data.get("lens_linkage", True), "lens_linkage", where)
    if not lens_linkage and event_detection.event_profile(event_profile).pt_channel is None:
        raise ConfigError(f"{where}: 'lens_linkage' needs an event_profile with a "
                          f"pan/tilt lens (e.g. c545d)")
    lens_pick_stream = data.get("lens_pick_stream")
    if lens_pick_stream is not None:
        if not isinstance(lens_pick_stream, str) or not lens_pick_stream.strip():
            raise ConfigError(f"{where}: 'lens_pick_stream' must be an RTSP stream name")
        lens_pick_stream = lens_pick_stream.strip()
        # Both halves are load-bearing: without a pan/tilt channel in the profile no
        # event ever asks for the second lens, and without a scorer nothing can pick.
        if event_detection.event_profile(event_profile).pt_channel is None:
            raise ConfigError(f"{where}: 'lens_pick_stream' needs an event_profile with a "
                              f"pan/tilt lens (e.g. c545d)")
        if not scorer.url:
            raise ConfigError(f"{where}: 'lens_pick_stream' requires scorer.url "
                              f"(the scorer picks between the two frames)")
        if lens_pick_stream == data.get("rtsp_stream", "stream1"):
            raise ConfigError(f"{where}: 'lens_pick_stream' must differ from rtsp_stream")
    lens_album = data.get("lens_album", False)
    if not isinstance(lens_album, bool):
        raise ConfigError(f"{where}: 'lens_album' must be true or false")
    if lens_album and lens_pick_stream is None:
        raise ConfigError(f"{where}: 'lens_album' requires lens_pick_stream "
                          f"(the album is made of the two grabbed lens frames)")
    return lens_pick_stream, lens_album, lens_linkage


_CAMERA_SECTIONS = ("sampler", "scorer", "weather", "tracking", "enrich", "pan_limit",
                    "detection", "coordinator", "battery_wake")


def _camera(data, index):
    """Parse one camera; a type slip anywhere in it is a ConfigError naming the camera."""
    try:
        return _camera_body(data, index)
    except ConfigError:
        raise
    except (TypeError, ValueError, AttributeError, OverflowError) as exc:
        name = data.get("name") if isinstance(data, dict) else None
        place = f"camera {name!r}" if isinstance(name, str) else f"cameras[{index}]"
        # Not a mapping is the usual cause of an AttributeError here; say which section.
        for section in _CAMERA_SECTIONS:
            if (isinstance(data, dict) and data.get(section) is not None
                    and not isinstance(data[section], dict)):
                raise ConfigError(f"{place}: '{section}' must be a mapping") from None
        raise ConfigError(f"{place}: invalid value ({type(exc).__name__}: {exc})") from None


def _camera_body(data, index):
    if not isinstance(data, dict):
        raise ConfigError(f"cameras[{index}]: must be a mapping")
    for section in _CAMERA_SECTIONS:
        # A truthy non-mapping fails later with an AttributeError (reported by _camera);
        # an empty one (``[]``, ``""``, ``false``) would be silently read as "no section".
        if data.get(section) is not None and not data[section] and not isinstance(
                data[section], dict):
            label = data.get("name")
            place = f"camera {label!r}" if isinstance(label, str) else f"cameras[{index}]"
            raise ConfigError(f"{place}: '{section}' must be a mapping")
    data = _check_keys(data, CameraConfig, f"cameras[{index}]")
    name = _require(data, "name", f"cameras[{index}]")
    where = f"camera {name!r}"
    host, hosts = _hosts(_require(data, "host", where), where)
    mac = _mac(data.get("mac"), where)
    mac_helper = _mac_helper(data.get("mac_helper"), mac, where)
    role = _check_enum(data.get("role", "tracking"), ROLES, "role", where)
    schedule = _check_enum(data.get("schedule", "astral"), SCHEDULES, "schedule", where)
    if schedule == "always_day" and data.get("night_only") is True:
        raise ConfigError(f"{where}: 'night_only' can never alert with schedule: always_day "
                          "(it is never night); use another schedule or drop night_only")
    coordinator = _coordinator_options(data, where)
    rtsp = _rtsp_options(data, where)
    sd = _sd_options(data, where)
    clip = _clip_options(data, where)
    night_vision = data.get("night_vision")
    if night_vision is not None and night_vision not in ("ir", "auto"):
        raise ConfigError(f"{where}: 'night_vision' must be 'ir' or 'auto'")
    quiet_hours_raw = data.get("quiet_hours")
    quiet_hours = None
    if quiet_hours_raw is not None:
        try:
            quiet_hours = scheduling.parse_clock_window(quiet_hours_raw)
        except ValueError as exc:
            raise ConfigError(f"{where}: 'quiet_hours' {exc}") from None
        if _check_bool(data.get("night_only", False), "night_only", where):
            raise ConfigError(f"{where}: 'quiet_hours' and 'night_only' are mutually "
                              f"exclusive (both mute the same Telegram traffic)")
    rotate = _coerced_int(data, "rotate", 0, where)
    if rotate not in (0, 90, 180, 270):
        raise ConfigError(f"{where}: 'rotate' must be one of 0, 90, 180, 270")
    snapshot_source = data.get("snapshot_source", "sd")
    if snapshot_source not in ("sd", "recording"):
        raise ConfigError(f"{where}: 'snapshot_source' must be 'sd' or 'recording'")
    if snapshot_source == "recording" and not _check_bool(data.get("sd_snapshot", False), "sd_snapshot", where):
        raise ConfigError(f"{where}: snapshot_source 'recording' requires sd_snapshot: true")
    crop = _crop_options(data, where)
    detection = _detection(data.get("detection"), where)
    _check_source_limits(data, detection, mac, where)
    battery_wake = _battery_wake(data.get("battery_wake"), where)
    _check_source_clip_rules(data, detection, clip["clip_video"], clip["clip_url"],
                             clip["clip_source"], mac, where)
    rtsp_keyframes_only = _check_bool(
        data.get("rtsp_keyframes_only", "reolink" in detection.sources),
        "rtsp_keyframes_only", where)
    reolink_triggers = tuple(data.get("reolink_triggers") or ())
    _check_subset(list(reolink_triggers), {"motion", "people", "vehicle", "dog_cat"},
                  "reolink_triggers", where)
    hub = _hub_options(data, detection, rotate, where)
    device = _device_options(data, where)
    sampler = _sampler(data.get("sampler"), where)
    scorer = _scorer(data.get("scorer"), where)
    _check_hold_expiry(sampler, scorer, where)
    _check_loiter(sampler, scorer, where)
    event_profile = _check_enum(str(data.get("event_profile", "default")).lower(),
                                set(event_detection.EVENT_PROFILES), "event_profile", where)
    _check_zone_lenses(scorer, event_profile, where)
    pan_limit = _pan_limit(data.get("pan_limit"), where)
    tracking_cfg = _tracking(data.get("tracking"), where)
    if tracking_cfg.night_end is not None and schedule != "astral":
        raise ConfigError(f"{where}: tracking.night_end needs schedule: astral, because "
                          f"schedule: {schedule} already fixes the night")
    weather_cfg = _weather(data.get("weather"), where)
    rain_parks = weather_cfg.storm_park or weather_cfg.strategy == "disable_tracking"
    if rain_parks and tracking_cfg.day_preset is None:
        # Not an error: rain still switches auto-track off, the lens just stays wherever
        # the last track left it instead of returning to a known view.
        log.warning("%s: weather parks this camera in rain (storm_park or disable_tracking) but "
                    "tracking.day_preset is unset, so rain "
                    "stops tracking without parking the lens; set tracking.day_preset "
                    "(e.g. \"2\") to park it", where)
    if scorer.alert_zones and (role != "static" or pan_limit.enabled):
        # Not an error: the zones still work while the lens is parked, but auto-track or
        # a pan-limit recall changes the framing they were drawn on.
        log.warning("%s: scorer alert_zones are drawn on one framing, but this camera may move "
                    "(%s); use role: static or keep it on a single preset, or the zones will "
                    "not match the picture", where,
                    "role is not static" if role != "static" else "pan_limit is enabled")
    lens_pick_stream, lens_album, lens_linkage = _lens_options(data, scorer, event_profile, where)
    return CameraConfig(
        name=name,
        host=host,
        hosts=hosts,
        mac=mac,
        mac_helper=mac_helper,
        role=role,
        schedule=schedule,
        user_env=data.get("user_env"),
        password_env=data.get("password_env"),
        cloud_password_env=data.get("cloud_password_env"),
        rtsp_user_env=data.get("rtsp_user_env"),
        rtsp_password_env=data.get("rtsp_password_env"),
        **rtsp,
        sd_motion_span_cap=(_int_in_range(data["sd_motion_span_cap"], "sd_motion_span_cap",
                                          where, minimum=1)
                            if data.get("sd_motion_span_cap") is not None else None),
        rtsp_stream=data.get("rtsp_stream", "h264Preview_01_main"
                             if "reolink" in detection.sources else "stream1"),
        rtsp_keyframes_only=rtsp_keyframes_only,
        reolink_triggers=reolink_triggers,
        rotate=rotate,
        sd_snapshot=_check_bool(data.get("sd_snapshot", False), "sd_snapshot", where),
        sd_span_cap=(_int_in_range(data["sd_span_cap"], "sd_span_cap", where, minimum=1)
                     if data.get("sd_span_cap") is not None else None),
        sd_motion=_check_bool(data.get("sd_motion", False), "sd_motion", where),
        telegram_alerts=_check_bool(data.get("telegram_alerts", True), "telegram_alerts", where),
        outage_notices=_check_bool(data.get("outage_notices", True), "outage_notices", where),
        privacy_notice=_check_bool(data.get("privacy_notice", False), "privacy_notice", where),
        detection_notice=_check_bool(data.get("detection_notice", False),
                                     "detection_notice", where),
        app_notifications_notice=_check_bool(data.get("app_notifications_notice", False),
                                              "app_notifications_notice", where),
        follow_app_notifications=_check_bool(data.get("follow_app_notifications", False),
                                             "follow_app_notifications", where),
        sd_early_look=_check_bool(data.get("sd_early_look", False), "sd_early_look", where),
        **sd,
        **clip,
        person_sensitivity=(_int_in_range(data["person_sensitivity"], "person_sensitivity",
                                          where, minimum=0, maximum=100)
                            if data.get("person_sensitivity") is not None else None),
        night_only=_check_bool(data.get("night_only", False), "night_only", where),
        quiet_hours=quiet_hours,
        night_vision=night_vision,
        snapshot_source=snapshot_source,
        crop_to_subject=_check_bool(data.get("crop_to_subject", False), "crop_to_subject", where),
        crop_from_native=_check_bool(data.get("crop_from_native", False), "crop_from_native", where),
        separate_vehicle_cooldown=_check_bool(data.get("separate_vehicle_cooldown", False),
                                              "separate_vehicle_cooldown", where),
        **crop,
        event_profile=event_profile,
        lens_pick_stream=lens_pick_stream,
        lens_album=lens_album,
        lens_linkage=lens_linkage,
        hub_host=data.get("hub_host"),
        hub_device_id=data.get("hub_device_id"),
        hub_device_mac=data.get("hub_device_mac"),
        go2rtc_src=data.get("go2rtc_src"),
        **hub,
        battery_wake=battery_wake,
        hub_user_env=data.get("hub_user_env"),
        hub_password_env=data.get("hub_password_env"),
        detection=detection,
        tracking=tracking_cfg,
        weather=weather_cfg,
        enrich=_enrich(data.get("enrich"), where),
        sampler=sampler,
        scorer=scorer,
        pan_limit=pan_limit,
        light_trigger=_light_trigger(data.get("light_trigger"), where),
        coordinator=coordinator,
        **device,
    )


def load_camera_config(data, index=0) -> CameraConfig:
    """Parse a single camera configuration dictionary into CameraConfig."""
    return _camera(data, index)


def _check_camera_order(cameras):
    """Reject a ``coordinator.camera_order`` naming cameras outside its own group.

    The scene coordinator only ever sees deliveries from one group, so a name from
    another group (or a typo) can never match and scene direction stays unknown
    forever with nothing saying why. Only the whole camera list can tell, hence here
    rather than in _camera.
    """
    members: dict[str, list[str]] = {}
    for cam in cameras:
        if cam.coordinator.group:
            members.setdefault(cam.coordinator.group, []).append(cam.name)
    for cam in cameras:
        order = cam.coordinator.camera_order
        if not order:
            continue
        group = cam.coordinator.group
        if not group:
            raise ConfigError(f"camera {cam.name!r}: 'coordinator.camera_order' requires "
                              "'coordinator.group'")
        stray = [name for name in order if name not in members[group]]
        if stray:
            raise ConfigError(
                f"camera {cam.name!r}: 'coordinator.camera_order' names "
                f"{', '.join(map(repr, stray))} outside coordinator group {group!r} "
                f"(members: {', '.join(map(repr, members[group]))})")


def _outbox(data):
    """Parse the optional ``outbox:`` block; absent (or null) keeps it off."""
    if data is None:
        return OutboxConfig()
    if not isinstance(data, dict):
        raise ConfigError("outbox must be a mapping")
    enabled = _check_bool(data.get("enabled", False), "enabled", "outbox")
    summary = _check_bool(data.get("summary", True), "summary", "outbox")
    lang = data.get("lang", "en")
    if lang not in ("en", "cs"):
        raise ConfigError("outbox.lang must be 'en' or 'cs'")
    directory = data.get("dir")
    if directory is not None and (not isinstance(directory, str) or not directory.strip()):
        raise ConfigError("outbox.dir must be a non-empty path (or omitted for the default)")
    ints = {}
    for key, default, low in (("max_age", 24 * 3600, 600), ("max_entries", 300, 1),
                              ("max_bytes", 64 * 1024 * 1024, 1),
                              ("max_photos", 10, 1)):
        value = data.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int) or value < low:
            raise ConfigError(f"outbox.{key} must be an integer >= {low}")
        ints[key] = value
    return OutboxConfig(enabled=enabled,
                        dir=os.path.expanduser(directory.strip()) if directory else None,
                        summary=summary, lang=lang, **ints)


def _clip_int(data, key, default, low, high, where):
    """A whole number from ``low`` to ``high`` for one of the ``clip_*`` options."""
    value = data.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{where}: '{key}' must be an integer")
    if not low <= value <= high:
        raise ConfigError(f"{where}: '{key}' must be between {low} and {high}")
    return value


# The keys the daemon actually reads from each pass-through block (daemon.resolve_secrets,
# the groq call and the ignore_known switch), with their types. Other keys are tolerated on
# purpose (operators keep notes in these blocks; test_free_form_sections_stay_opaque), so
# only the listed ones are type-checked.
_PASS_THROUGH_KEYS = {
    "telegram": {"token_env": str, "chat_id_env": str},
    "groq": {"api_key_env": str, "base_url": str, "model": str, "prompt": str,
             "max_tokens": int, "timeout": int, "json_mode": bool},
    "faces": {"names_env": str, "ignore_known": bool, "from_camera": bool},
}


def _pass_through(data, name):
    """``telegram`` / ``groq`` / ``faces``: a mapping whose known keys have the right types."""
    section = _section(data, name)
    for key, value in section.items():
        kind = _PASS_THROUGH_KEYS[name].get(key)
        if kind is None or value is None:
            continue
        if kind is bool:
            _check_bool(value, key, name)
        elif kind is int:
            _int_in_range(value, key, name, minimum=1)
        elif not isinstance(value, str):
            raise ConfigError(f"{name}: '{key}' must be a string")
    return section


def load_config_from_dict(data) -> AppConfig:
    """Validate a parsed config mapping and return an AppConfig. Pure (no I/O)."""
    if not isinstance(data, dict):
        raise ConfigError("config root must be a mapping")
    # Dataclass-typed top-level fields are the checked sections (location, alerts, loop,
    # observability, reliability, mqtt, outbox); telegram/groq/faces are plain dicts and stay opaque,
    # and the cameras list is checked entry by entry in _camera.
    data = _check_keys(data, AppConfig, "")
    raw_cameras = data.get("cameras")
    if not raw_cameras or not isinstance(raw_cameras, list):
        raise ConfigError("config must define a non-empty 'cameras' list")

    cameras = [_camera(c, i) for i, c in enumerate(raw_cameras)]

    seen = set()
    for cam in cameras:
        if cam.name in seen:
            raise ConfigError(f"duplicate camera name {cam.name!r}")
        seen.add(cam.name)
    _check_camera_order(cameras)

    location = _location(_section(data, "location"))
    if location.lat is None or location.lon is None:
        for cam in cameras:
            if cam.light_trigger.enabled and cam.light_trigger.weather == "veto":
                raise ConfigError(f"camera {cam.name!r}: 'light_trigger.weather: veto' needs "
                                  "location.lat and location.lon")

    alerts_raw = _section(data, "alerts")
    alerts = AlertsConfig(
        cooldown=_check_number(alerts_raw, "cooldown", 120, "alerts", minimum=0),
        outage_threshold=_check_number(alerts_raw, "outage_threshold", 900, "alerts",
                                       minimum=0),
        stall_threshold=_check_number(alerts_raw, "stall_threshold", 900, "alerts",
                                     minimum=0),
        event_failure_threshold=_check_number(alerts_raw, "event_failure_threshold", 300,
                                              "alerts", minimum=-10**9),
        event_restart_threshold=_check_number(alerts_raw, "event_restart_threshold", 900,
                                              "alerts", minimum=-10**9),
        event_restart_enabled=_check_bool(alerts_raw.get("event_restart_enabled", True),
                                          "event_restart_enabled", "alerts"),
    )
    if alerts.event_failure_threshold < 1:
        raise ConfigError("alerts.event_failure_threshold must be >= 1")
    if alerts.event_restart_threshold < alerts.event_failure_threshold:
        raise ConfigError(
            "alerts.event_restart_threshold must be >= event_failure_threshold"
        )

    loop_raw = _section(data, "loop")
    loop = LoopConfig(
        event_interval=_check_number(loop_raw, "event_interval", 4, "loop", minimum=1),
        control_interval=_check_number(loop_raw, "control_interval", 60, "loop", minimum=1),
    )

    obs_raw = _section(data, "observability")
    try:
        probe_interval = int(obs_raw.get("probe_interval", 900))
        retention_days = int(obs_raw.get("ledger_retention_days", 30))
        match_window = int(obs_raw.get("shadow_match_window", 20))
    except (TypeError, ValueError):
        raise ConfigError(
            "observability probe_interval/ledger_retention_days/shadow_match_window "
            "must be integers"
        ) from None
    if probe_interval < 60:
        raise ConfigError("observability.probe_interval must be >= 60")
    if retention_days < 1:
        raise ConfigError("observability.ledger_retention_days must be >= 1")
    if match_window < 1:
        raise ConfigError("observability.shadow_match_window must be >= 1")
    try:
        status_port = int(obs_raw.get("status_port", 0))
    except (TypeError, ValueError):
        raise ConfigError("observability.status_port must be an integer") from None
    if not 0 <= status_port <= 65535:
        raise ConfigError("observability.status_port must be between 0 and 65535")
    status_bind = obs_raw.get("status_bind", "127.0.0.1")
    if not isinstance(status_bind, str) or not status_bind.strip():
        raise ConfigError("observability.status_bind must be a non-empty string")
    if status_bind.strip() not in ("127.0.0.1", "localhost", "::1"):
        log.warning("observability.status_bind %r is not loopback: the unauthenticated "
                    "/status endpoint is reachable from the network", status_bind)
    observability = ObservabilityConfig(
        digital_twin=_check_bool(obs_raw.get("digital_twin", False), "digital_twin",
                                 "observability"),
        probe_interval=probe_interval,
        drift_alerts=_check_bool(obs_raw.get("drift_alerts", False), "drift_alerts",
                                "observability"),
        ledger=_check_bool(obs_raw.get("ledger", False), "ledger", "observability"),
        ledger_retention_days=retention_days,
        shadow_match_window=match_window,
        status_port=status_port,
        status_bind=status_bind,
    )

    reliability_config = _reliability(data.get("reliability"), "config")
    return AppConfig(
        location=location,
        telegram=_pass_through(data, "telegram"),
        groq=_pass_through(data, "groq"),
        faces=_pass_through(data, "faces"),
        alerts=alerts,
        loop=loop,
        reliability=reliability_config,
        observability=observability,
        mqtt=_mqtt(data.get("mqtt"), cameras),
        outbox=_outbox(data.get("outbox")),
        cameras=cameras,
    )


def load_config(path) -> AppConfig:
    """Load and validate a YAML config file."""
    import yaml

    class UniqueKeyLoader(yaml.SafeLoader):
        """SafeLoader that refuses a repeated key instead of keeping the last one."""

    def construct_mapping(loader, node, deep=False):
        seen = set()
        for key_node, _ in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":
                continue
            key = loader.construct_object(key_node, deep=True)
            try:
                if key in seen:
                    raise ConfigError(f"{path}: duplicate key {key!r} "
                                      f"(line {key_node.start_mark.line + 1}); the last "
                                      "one would silently replace the first")
                seen.add(key)
            except TypeError:
                pass        # an unhashable key: let the normal constructor report it
        return yaml.SafeLoader.construct_mapping(loader, node, deep)

    UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
                                    construct_mapping)
    with open(path) as f:
        data = yaml.load(f, Loader=UniqueKeyLoader)  # noqa: S506 - SafeLoader subclass
    return load_config_from_dict(data)
