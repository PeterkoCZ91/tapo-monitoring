# Camera observability: Digital Twin and Shadow Detection Auditor

The first health implementation answered a necessary but narrow question: can the host
reach the camera, and how long has that network observation stayed up or down? That is
still the correct outage signal—an unplugged cable should be diagnosed without attempting
camera authentication—but it cannot prove that the camera is useful. A reachable camera
may have a broken API, stale `getEvents`, failed RTSP, unhealthy storage or a silently
disabled person detector.

The current design therefore keeps the simple uptime monitor and builds two opt-in layers
above it:

- the **Camera Digital Twin** answers “is each service layer healthy, and does observed
  camera state match the control plan?”;
- the **Shadow Detection Auditor** answers “how do camera events compare with observations
  made independently from the camera event trigger?”

Neither subsystem changes detector thresholds or camera settings. Both are observation
tools first.

## Configuration and rollout

All features default off. Start with persistence and CLI inspection, then enable alerts
only after the observed state is understood:

```yaml
observability:
  digital_twin: true
  probe_interval: 900
  drift_alerts: false
  ledger: true
  ledger_retention_days: 30
  shadow_match_window: 20
```

`probe_interval` has a 60-second minimum and should normally remain much wider than the
event poll. The daemon probes only clients it already connected during its control pass;
it does not create a second login loop. A failing or unsupported getter is isolated and
cannot stop event polling or Telegram delivery.

Recommended rollout:

1. enable `digital_twin` and inspect several probe cycles;
2. verify unknown/unsupported fields on every model and firmware;
3. enable `ledger` and confirm retention and disk growth;
4. feed shadow observations from a local worker;
5. enable `drift_alerts` only when desired/actual mappings are stable.

## Digital Twin data and commands

The snapshot uses a fixed allow-list of public read-only getters. Each probe is recorded
as `available`, `unknown` or `error`, and the payload is recursively redacted before it is
persisted. Raw transport/module enumeration is deliberately disabled because it has been
unsafe on tested firmware. Empty or missing methods are evidence of unknown/unsupported
capability, not permission to guess or mutate camera state.

Health is reported independently for:

| Layer | Evidence |
| --- | --- |
| network | unauthenticated reachability observation |
| API | results from isolated safe getters |
| events | latest `getEvents` poll outcome |
| RTSP | latest event-triggered snapshot outcome |
| storage | safe SD-card status getter |

The desired-state comparison validates hardware state against policy every control tick:

| Drift Path | Severity | Expected / Policy |
| --- | --- | --- |
| `privacy.enabled` | `critical` | Privacy mode off (camera unparked and reporting). |
| `detection.tamper.enabled` | `critical` | Tamper detection active (`tamper_detection: true`). |
| `detection.person.enabled` | `critical` | On-device person detection active. |
| `detection.vehicle.enabled` | `warning` | On-device vehicle detection state matches policy. |
| `video.ldc.enabled` | `warning` | Lens Distortion Correction matches `ldc` setting. |
| `light.whitelamp.force_time`| `warning` | Floodlight duration matches `whitelamp_force_time`. |
| `tracking.smart.pet_enabled` | `warning` | SmartTrack pet filter matches `smarttrack` policy. |
| `tracking.smart.vehicle_enabled` | `warning` | SmartTrack vehicle filter matches `smarttrack` policy. |
| `motion.sensitivity` | `warning` | Digital motion sensitivity matches weather plan. |
| `autotrack.enabled` | `warning` | PTZ tracking master switch matches role and day/night schedule. |
| `clock.synchronized` | `warning` | Camera clock within skew tolerance (≤5.0 s). |
| `firmware.auto_upgrade.enabled` | `warning` | Firmware auto-upgrade matches `firmware_auto_upgrade` (opt-in, report only — never written). |
| `light.night_vision.mode` | `warning` | Night-vision mode is the expected one (see below). Report only — never written by the twin. |

**White lamp in bad weather.** A software `light_trigger` can carry `weather: veto`. The control
pass refreshes the weather (at most every `weather.poll_interval`, 15 minutes by default, with
`weather.precip_threshold`; fog counts as wet) and an event only reads the result, so a slow
weather service never delays an alert. While the weather source reports rain, snow or fog, and
for the weather `clear_delay` after the last time it did, the lamp is not lit and the journal says `light_trigger: white lamp for <camera> not lit (<type> event): rain,
snow or fog`. It needs `location.lat` and `location.lon` (the config is refused without them); a camera in `mode: firmware` cannot be vetoed
(the camera lights the lamp itself) and the combination is rejected. Pair it with `types: [person]`
so insects and bare motion never reach the lamp.

**White lamp only in the dark.** `light_trigger.daylight: veto` keeps a software trigger from
lighting the lamp between sunrise and sunset, whatever the motion. It uses the same astral night
as `night_only` (`location:` plus the `NIGHT_*` offsets, with the HH:MM fallback), so it follows
the seasons, unlike a fixed `window`. The journal says `... not lit (<type> event): daylight`.
It can be combined with `window` and `weather: veto`, and `mode: firmware` rejects it.

**Night-vision mode.** A camera with no enabled `light_trigger` and no `night_vision:` key is
expected to sit in plain IR (`inf_night_vision`): white light only when something lights
it. With a firmware `light_trigger` the expectation follows the planned mode (smart inside
the window, IR outside). An explicit `night_vision: ir|auto` or a software `light_trigger`
is a deliberate exception and nothing is checked. An empty, unreadable or channel-keyed
answer is `unknown`, not drift. The probe costs one extra read (`getNightVisionModeConfig`,
no `chn_id`) per probe per camera; it answers for the first lens of a dual-lens camera.

**Lamp and mode history.** When the lamp status (`getWhitelampStatus`, already part of the
probe, never with `chn_id`) or the night-vision mode differs from the previous probe, the
change is written once to the event ledger (`state_changes` table, with the lamp's
`rest_time` at that moment). Nothing is written while the state stays the same, and no
extra camera calls are made for it. The probe interval (default 900 s) is the resolution:
a 60 s lamp can fall between two probes, so this shows long or permanent lighting, not
every short one.

**Lamp without cause.** When a probe finds the lamp lit with no explanation, one `WARNING`
line is written per episode (grep `lamp without cause:`): `camera`, `night_vision_mode`,
`expected`, `status`, `rest_time`, `reason`, `detection_in_window`. The same start is stored
in the event ledger (`state_changes`, key `lamp_without_cause`, value = reason), so counts
and durations can be worked out afterwards. It is log and ledger only: no Telegram notice
and nothing is ever written to the camera. A lamp counts as unexplained when the camera is
in plain IR (the lamp should stay dark; detections are irrelevant), or, in the smart mode of
a firmware `light_trigger`, when the ledger has no camera `person`/`motion` detection in the
lamp's on-time plus 90 s before the probe (getEvents lags 13-20 s). Every camera whose
`getWhitelampStatus` answered is judged; cameras with an explicit `night_vision:` key or a
software `light_trigger` are skipped, and so is the smart-mode check when there is no
ledger. Limit: the probe runs about every 900 s, so a 60 s light usually falls between two
probes and only a long or permanent light is caught; the episode is recorded when first
seen, not when it began. Denser night sampling of `getWhitelampStatus` is not implemented.

Latest state is stored atomically with mode `0600` at
`$XDG_STATE_HOME/tapo-monitor/twin.json` (normally
`~/.local/state/tapo-monitor/twin.json`). Override it with `TAPO_TWIN_STATE_FILE`.
Inspection is offline and never contacts a camera:

```bash
tapo-monitor twin-status
tapo-monitor twin-status --json
tapo-monitor twin-status /path/to/twin.json
```

Alongside the latest fleet view and alert-deduplication keys, each camera carries a
**bounded transition history**: the aggregate health status changing, and each drift path
opening or clearing, with the timestamp it happened. A snapshot answers "what is wrong
now"; only the history answers "since when", which is what reconstructing an incident
needs. It keeps the newest 50 transitions per camera, so a flapping camera cannot grow the
file without limit, and a camera's first observation records nothing — there is no previous
state to have moved away from. A firmware version change is recorded there too
(`"kind": "firmware"`, with `from` and `to`); it is information, never drift.

Each entry also has a `firmware` block — the firmware version and the auto-upgrade switch
and time read by the last probe. `twin-status` and `probe` print it as a second table
(`firmware`, `auto-upgrade`: `on (03:00)` / `off` / `unknown`, and the previous version
after a change); the daily digest lists it as a detail line, plus any firmware change seen
in the last 24 hours, followed by a hint to refresh that model's camera report
(`tapo-monitor report --host <camera-ip>`, see [camera reports](camera-reports.md)). The
hint only names the command; nothing is run and no extra camera call is made.

When a probe reads a different version than the previous one, the daemon logs one INFO
line, `firmware changed <camera>: <old> -> <new>`. The first reading of a camera and an
unreadable version never count as a change, and the previous version is kept in the state
file, so a restart does not hide an update that happened while the daemon was down. There
is no Telegram message of its own.

### One-shot probe

`twin-status` reads the state file and never contacts a camera. When the daemon is not
running, or a camera's state must be checked right now, the probe reads it directly:

```bash
tapo-monitor probe                       # every camera in cameras.yaml
tapo-monitor probe --camera front        # just one
tapo-monitor probe --json
```

It is deliberately a separate command rather than a daemon behaviour, because it opens an
**additional authenticated session** per camera, and the C560WS locks out a source IP for
about 30 minutes after failed logins. The command says so on stderr before connecting, so
`--json` on stdout stays machine-readable. An unreachable camera is reported and the
remaining cameras are still probed; the exit status is non-zero only when no camera could
be probed at all.

## Shadow ledger and commands

When `ledger: true`, the daemon mirrors its existing structured audit records into SQLite:
camera detections plus send, defer, cooldown, scorer and Telegram decisions. The database
stores timestamps, local camera labels, event types, sources, confidence and a small
metadata allow-list. It stores no frames, video, stream URLs, credentials, device IDs,
MAC addresses or face IDs. The metadata sanitiser also drops any value that looks like
an IPv4 address or a session token (a long hex or base64 run), so an error text that
slips one in never reaches the database, whichever caller handed it over.

The path is `$XDG_STATE_HOME/tapo-monitor/events.sqlite3` by default and can be overridden
with `TAPO_LEDGER_FILE`. The file and containing state directory are private. Startup
cleanup applies `ledger_retention_days`; inserts are idempotent. Audit writes cross a
bounded background queue, so a locked or slow database cannot stall event polling or
Telegram delivery; saturation drops observability records instead of live alerts.

An independent recorder/scorer worker can use the Python API
`EventLedger.record_shadow_event(...)` or the stable CLI boundary:

```bash
tapo-monitor shadow-record front person 1710000000 --confidence 0.91 \
  --adapter local_scorer
tapo-monitor shadow-report front --hours 24 --window 20
tapo-monitor shadow-report front --hours 24 --window 20 --json
```

The report pairs same-type observations one-to-one within the symmetric time window:

- `matched`: both sources observed a compatible event;
- `camera_only`: the firmware emitted an event without matching shadow evidence;
- `shadow_only`: independent evidence had no matching camera event;
- `precision_like`, `recall_like`, `f1_like`: operational hints, not ground-truth model
  metrics.

In particular, `shadow_only` is a review candidate, not an automatically proven camera
miss. Clock alignment, worker coverage and detector calibration must be checked first.
The independent worker is shipped: the nightly `tapo-monitor shadow-scan` batch is that
worker's v1 — it re-reads yesterday's segments on a single recorder host, scores motion
candidates through the same scoring service, and feeds the ledger through exactly this
ingestion, storage and reporting contract (see
[operations](operations.md#inspecting-alert-frames)).

Drop and defer audit lines carry a `reason`, for example `below_threshold` (the score is
under the gate) and `too_far` (with `min_person_height`: a person was found but the box is
smaller than the configured fraction of the frame). `too_far` is recorded for the live defer
and for an SD follow-up whose frames are all too small; the sampler path is not gated.

## Following one incident

Every audit line about a camera event carries `incident=<camera>-<event start>`, and the
sent-log and review-log indexes record the same ID, with the start as `event_start`, next
to each archived frame. The ID is derived from
the camera event itself, so the live pass, the SD follow-up, the sampler and a hub retry
of the same event all name the same incident without sharing any state, and the ID is
the same after a restart. To see everything recorded for one:

```bash
tapo-monitor incident front-1710003600            # ledger + TAPO_SENT_LOG_DIR
tapo-monitor incident front-1710003600 --json
tapo-monitor incident front-1710003600 --ledger /path/events.sqlite3 --sent-log /path/sent-log
```

```text
incident front-1710003600: camera front, event at 2024-03-09 17:00:00
      +4.0s  observed camera person (getevents)
      +6.0s  live send person score=0.71 telegram=yes
      +6.0s  sent log 20240309-170006.jpg (delivered): 👤 17:00:00 …
```

A sampler group is one incident, named after the event that opened it; a second camera
event of the same passage outside a group has its own ID. The Telegram caption is left
unchanged. The chain is only as complete as the ledger (`observability.ledger`) and the
sent log (`TAPO_SENT_LOG_DIR`) that are switched on.

## Replaying a night

`tapo-monitor replay` checks a gate-policy change against a real recorded night before it
ships. It reads the camera detections for a window from the ledger and pushes them, in the
order the daemon handled them, through the same production functions the live getEvents
path uses: `daemon.camera_muted` (`night_only` / `quiet_hours`), `daemon.alert_gate`
(per-type cooldown) and the scene coordinator's group gate. An event that clears all of
them counts as delivered, so it arms the cooldown and the group exactly as a sent alert
would.

```bash
tapo-monitor replay cameras.yaml --start 2026-09-20T18:00 --end 2026-09-21T07:00
tapo-monitor replay cameras.yaml --hours 12 --camera front --json
tapo-monitor replay cameras.yaml --start 2026-09-20T18:00 --end 2026-09-21T07:00 \
  --compare cameras.candidate.yaml
```

Each line shows `would_alert` or `suppressed(<reason>)` (`cooldown`, `scene_duplicate`,
`threshold`, `threshold_defer`, `hold`, `hold_expired`, `hold_expiry_floor`,
`hold_expiry_observe`, `night_only`, `quiet_hours`, `source_disabled`,
`unknown_camera`) next to the live action production actually recorded and its scorer
confidence, followed by a per-camera summary. `--compare` replays the same events under a
second config and lists only the events whose outcome changes. Times are Unix timestamps
or ISO local times; `--ledger` overrides the default path.

**Deliveries from the other paths.** An SD follow-up, sampler or hub-clip send that
reached Telegram (a `send` decision with `telegram=1` on path `sd`, `sampler` or
`hubpoll`) is replayed at the time it was recorded and shown as `delivered[sd]` (or
`[sampler]`, `[hubpoll]`). It arms the gates the way that path does in production — the
cooldown for its type, keyed by the camera event start for SD and hub clips, and a scene
delivery for the sampler — so a live event that production suppressed because an SD
rescue had just gone out is suppressed in the replay too. These are recorded facts, not
re-decisions: only the mute gate is re-applied to them. The summary counts them apart from
live events (`recorded non-live deliveries: sd=1`); a muted one is counted as
`sd:night_only` and arms nothing.

**Threshold what-ifs.** Where the live decision for an event carries a recorded score, the
replayed config's `scorer.threshold` is applied to it after the gates, as the live path
scores after them. A recorded send, or a `below_threshold` drop or defer, whose score
clears the threshold is `would_alert`; bare motion under it is `suppressed(threshold)`
and arms nothing; a confirmed type (person, pet) under it with `sd_snapshot` on is
`suppressed(threshold_defer)` and still arms the cooldown, because the live path defers it
to the SD follow-up; without an SD path the live safety net sends it anyway. Compare two
configs that differ only in `scorer.threshold` to see which recorded events move:

```bash
tapo-monitor replay cameras.yaml --hours 12 --compare cameras.threshold-0.55.yaml
```

A `scorer.night_threshold` is honoured the same way: an event the daemon handled while
the camera's night was on (the astral night at its `observed_at`, with the camera's
`schedule` applied) is held against `night_threshold`, any other against `threshold`. A
config that differs only in `night_threshold` therefore moves night events alone; the
`night` field of each JSON decision is the astral night the mute gate was given.

**Hold expiry what-ifs.** A live frame recorded as `hold` (bare motion in the
`motion_send_threshold` corroboration band) is `suppressed(hold)` and arms nothing, as
live: what became of it is recorded elsewhere — a later send once corroborated, a
`hold_rescue_recall` delivery, or the sampler's `hold_expired` drop when its group closed.
Its score is re-thresholded like any other: under the replayed `threshold` it is
`suppressed(threshold)`, and at or over the replayed `motion_send_threshold` (or with
corroboration off) it is `would_alert`. Each `hold_expired` drop — and the expiry policy's
own `hold_expiry_observe`/`hold_expiry_send` lines, one per group — is replayed at the
time it was recorded as a `[hold_expiry]` line carrying the held score and asks the
replayed config's `sampler.hold_expiry`: `off` keeps it `suppressed(hold_expired)`;
otherwise a score under the floor (`hold_expiry_min_score`, else the threshold in force)
is `suppressed(hold_expiry_floor)`, the motion cooldown and scene group are asked as for a
sampler send, and `observe` ends as `suppressed(hold_expiry_observe)` while `send` is
`would_alert` and arms the cooldown. The summary counts these apart from live events
(`held frames sent on expiry: 3`), so comparing a config with the policy on estimates the
alerts it adds per camera before a camera switches it on:

```bash
tapo-monitor replay cameras.yaml --start 2026-09-20T18:00 --end 2026-09-21T07:00 \
  --compare cameras.hold-expiry.yaml
```

The estimate assumes the held frame was still in the review log (the ledger does not say);
it counts alerts, not people — whether a sent held frame is a person is what the labelled
review log answers. A policy that sends a hold also arms a cooldown the recorded later
events did not see, and the replay follows that; it cannot add the corroborating frames a
changed `motion_send_threshold` would have produced, nor remove a hold a lowered one would
have sent at once from its group's later expiry.

**The scene gate's reach.** `--scene-reach` replays the window a second time with the
group gate switched off and reports, per camera, live `would_alert` without and with the
gate and how many alerts it removed — including its knock-on effect on cooldowns, which
the raw `scene_duplicate` count does not show. `--summary-only` drops the per-event lines
(and, with `--json`, the `decisions` and per-event differences), which is the form to
keep when this is re-measured. Do it whenever a delivery path is added or changes how
often it fires, on a night from each overlapping pair:

```bash
tapo-monitor replay cameras.yaml --start 2026-09-20T18:00 --end 2026-09-21T07:00 \
  --summary-only --scene-reach
```

It is read-only: the ledger is opened with SQLite `mode=ro` (a missing file is an error,
never a new database), and no camera, scorer or Telegram call is made. Limits to keep in
mind:

- Media and the scorer are out of scope. A frame that was never scored — a snapshot
  failure, a scorer outage, a camera without a scorer, a frame the daemon never grabbed —
  cannot be re-thresholded and keeps the gates-only answer, so for those `would_alert`
  stays an upper bound. The score is the one the live frame got: the burst check and a
  known-face cooldown override are not re-modelled, and `motion_send_threshold`
  corroboration only as far as described above.
- Non-live deliveries are only what production recorded. A replay under another config
  does not add the SD or sampler send that config might have produced, nor remove one it
  would have gated; the SD look a lowered threshold would skip still arms the cooldown.
- The window selects by camera event time, so a follow-up for an event that started just
  before `--start` is not seen even if it was delivered inside the window.
- The ledger only holds events the daemon did not mute, so loosening `night_only` or
  `quiet_hours` cannot resurrect events that were muted when recorded.
- Night comes from `scheduling.is_night` with the config's `location` (or the `NIGHT_*`
  environment), and `quiet_hours` from the host's local time, so run it with the site's
  environment and timezone.

## JSON status endpoint

The daemon can serve the state it already holds as one machine-readable page, so a
dashboard, a health check or a colleague's script can ask "how is this host doing"
without parsing logs or reading state files. It is off by default; a non-zero
`observability.status_port` starts a small HTTP server on a daemon thread at startup:

```yaml
observability:
  status_port: 8730
  # status_bind: 127.0.0.1   # the default; widen deliberately, e.g. to a VPN address
```

`GET /status` answers with a single JSON object: the running package version and
fingerprint, the process start time, the current time, the last tick's outcome, and a
per-camera summary reduced from the redacted Digital Twin state — layered health, the
open drift count, the latest reachability observation and the motor moves the motion
arbiter refused (`<requester>:<reason>`, e.g. the pan-limit guard waiting out a hold):

```json
{
  "package": {"version": "0.4.0", "fingerprint": "1a2b3c4d5e6f"},
  "started_at": 1710000000.0,
  "now": 1710003600.0,
  "tick": {"ok": true, "at": 1710003598.0},
  "cameras": {
    "front": {
      "reachable": true,
      "health": {"status": "ok", "layers": {"network": "ok", "api": "ok",
                 "events": "ok", "rtsp": "ok", "storage": "ok"}},
      "drift_count": 0,
      "probed_at": 1710003300.0,
      "motion_refusals": {"pan_limit:hold": 3}
    }
  }
}
```

A camera the twin has not probed yet reports `null` for the twin-derived fields. The
server never reads the loop's live state: the main thread publishes a detached copy after
every tick and requests are served from that, so the view is at most one tick old and
never half-updated; before the first tick it reports `null` everywhere. Every
other path is 404 and only GET is answered. The payload is assembled from state the
daemon already maintains: a request triggers no camera probe, and no secret, token,
URL or camera address is ever included.

A peer's host watch can use `/status` to detect a frozen loop (`,health=<url>,fresh=<seconds>`
in `WATCH_TARGETS`, see `docs/operations.md`); for that the endpoint must be reachable from the
peer, so set `status_bind` to a VPN address rather than leaving the loopback default.

The server binds `127.0.0.1` unless `status_bind` says otherwise, and that default is
deliberate — the endpoint has no authentication, so making it reachable beyond the
host must be the operator's explicit decision (a VPN interface address, say), not
something the package does on its own. A `status_bind` other than `127.0.0.1`, `localhost` or `::1` logs a warning at
load saying the unauthenticated endpoint is reachable from the network. The endpoint also cannot cost the monitor loop
anything: a port that will not bind is a startup warning, and a request that fails is
a logged 500, never a dead server or a crashed daemon.

## Development hand-off

The architecture is split deliberately so later work does not require camera hardware:

- `capabilities.py`: safe getter manifest, probe isolation and redaction;
- `drift.py`: pure desired/actual comparison and layered-health aggregation;
- `twin.py`: desired-state mapping and atomic latest-state persistence;
- `ledger.py`: SQLite observations, decisions, retention and correlation;
- `daemon.py` and `daemon_*.py`: opt-in scheduling using already-connected clients;
- `statusd.py`: the opt-in JSON status endpoint over already-held state;
- `cli.py`: offline/operator and external-worker interfaces.

The implementation sequence, remaining gaps and longer research tracks are maintained in
[`roadmap.md`](roadmap.md). Tests cover redaction, unsupported/error behavior, deterministic
matching, retention, callback health, interval throttling, drift deduplication/recovery,
failure isolation, persistence and CLI output.
