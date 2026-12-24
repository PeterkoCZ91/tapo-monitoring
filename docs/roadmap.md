# Roadmap

tapo-monitor aims to be a local, privacy-first person alert system for Tapo and Reolink
cameras. Frames are scored on hardware you own, and nothing goes to a cloud service
except the alert you asked for. Each camera has a digital twin: the monitor knows how it
should be configured, notices when it drifts and says when it stops watching. Detection
quality is measured and improved from the operator's own labelled frames, not from
generic benchmarks. Home Assistant sees the cameras over MQTT discovery.

This page is the forward plan. The phase-by-phase record up to 2026-11-17, with every
measurement and decision, is in the [roadmap history](roadmap-history.md). Old item
numbers appear as "(was 10.15)", so references in the changelog, issues and code still
lead to their history entry.

## Safety and privacy boundaries

- Read-only introspection is the default. Probes use verified pytapo getters on the
  daemon's existing session and never start a second login loop. Raw bulk
  `performRequest` probing stays out of production: it has made a camera API unavailable.
- An empty getter result means `unknown` or `unsupported`, never a fault and never a
  reason to enable a feature automatically.
- The event ledger stores timestamps, sources, event types, decisions and confidences;
  no frames, credentials, device IDs, MAC addresses or face IDs.
- Camera writes are explicit, allow-listed, auditable and bounded. Calibration, firmware
  upgrades and destructive storage actions are never automatic.
- Interpretations are scoped to model and firmware. Unknown event bits get no public
  meaning without repeatable ground truth.

## How a change is accepted

Implemented, released and accepted are three separate milestones. A release does not
mean acceptance, and a checked implementation item does not close its trial.

A candidate needs a real soak of at least 24 hours with its own code and configuration:
useful activity, no unexplained scorer failures, tracebacks, unscored deliveries or
duplicate incidents. A simulated soak or a quiet period cannot replace it. New behaviour
ships opt-in and the default changes only on its own evidence. Site details stay in
private operator notes.

## Where it stands

The latest release is **0.16.7** (2026-12-24); 0.15 and 0.16.5 were never published and their changes are in 0.16.0 and 0.16.6. Details per version are in the
[changelog](../CHANGELOG.md).

| Capability | State |
|---|---|
| Person alerts to Telegram from camera events: live frame, sampler, SD card, recorder and hub clips | Released; scored by a local detector (RF-DETR Medium 896 in production, YOLOX as fallback) |
| Reolink cameras as a detection source | Released opt-in (0.12.0) |
| Photo selection and one message per visit | Released (0.10.0–0.10.2, 0.13.0); incident-level review open |
| Alert clips sent as a reply to the photo | Released opt-in (0.12.0) |
| Outbox: alerts that survive an internet outage | Released opt-in (0.9.0, byte budget 0.12.0); first real outage not yet reviewed |
| Camera digital twin, drift detection, self-heal (per lens on dual-lens cameras), privacy and detection-off notices | Released (since 0.2.0) |
| Shadow ledger, labelling, `label-stats`, `replay` and the detector comparison tools | Released |
| Watch zones, loitering and vehicle alerts | Released opt-in (0.9.0); MQTT Vehicle sensor 0.14.0 |
| Home Assistant over MQTT discovery | Released (0.8.0) |
| Network history, network diagnosis lines, camera address failover and MAC rediscovery | Released (0.13.0 for diagnosis and MAC rediscovery); helper-host MAC lookup across a subnet route (`mac_helper`) released opt-in in 0.16.0 |
| Virtual PTZ endstops (stop guard) | Released through 0.16.0 (immediate Stop on uncommanded motion, `stop_rearm_quiet_s`, `recall_evidence`), **not accepted**: a 24 h soak of 0.16.0 still showed about 40 % failed Stop calls on a weak link, without an observed limit crossing. A six-day read of the one site that ran stop mode (2026-12-02) showed two thirds of the Stop calls failing and tracking held off for most of every day, again without a limit crossing, so recall mode is the recommended setting and stop mode is best-effort (see theme C) |
| Problems-only daily digest | Released opt-in (0.11.0); soak open |
| Night-vision mode drift and a log of a white lamp lit for no cause | Released in 0.16.0 (log and ledger only), **not accepted** (see theme C) |
| Battery doorbell without a hub (`batterywake` source, Tapo D205) | Released opt-in in 0.16.0; soaked on one doorbell outside the fleet. A real doorbell press was answered end to end (ring detected, clip fetched, sharpest frame picked, Telegram delivery about a minute after the press); not accepted until the candidate below has soaked |
| White lamp `weather: veto` and `daylight: veto`, battery level and silence notices for `batterywake`, grouped host-watch messages (`WATCH_CONTROL`, `requires=`) and `outage_notices` | Released in 0.16.1 after a soak on the fleet; not accepted yet. The lamp veto now counts snow (WMO snow codes or non-zero snowfall) as wet, a failed battery or silence notice is retried, and Reolink alert photos skip to a keyframe |
| Any OpenAI-compatible vision endpoint for captions | Released opt-in in 0.16.0 (contributed in issue 9) |
| A vision model as a scorer shadow target (`tools/vision_shadow.py`) | Released in 0.16.0; a local model runs as a shadow on one scorer host, a week of shadow runs next to the production detector (RF-DETR Medium 896) with Qwen3-VL 8B (on the detector box crop) and 4B (whole frame), CPU only. The 4B on the whole frame often says no where the detector saw a real person, so it is not usable for vetoes. The 8B confirms detector boxes well, but its extra yes answers are not reliable (hand-labelled samples vary widely by scene and day), so there is no precision figure. Latency is about 12 s, so shadow or async only. A small model never vetoes alerts. Open: whole frame against crop on identical frames (running) |
| Small persons below the detector threshold | Research, not scheduled. Hand labels show real small, distant persons scored low by the detector. A small crop classifier prototype (MobileNetV3-small on detector boxes, about 1-2 ms on CPU, 6 MB) helps in some runs but varies strongly between seeds with 26 positives, so it is not usable yet; it needs more per-box hand labels (target 60+) and more training data |
| Reolink alert clips with audio (`clip_source: reolink_sd`) | Released opt-in in 0.16.4; ran on one Reolink camera, HEVC recordings only (an H.264 one is not remuxed), sound not yet confirmed on a real alert. The RTSP stream carries no audio, the SD card recording does; the recorder URL stays as the fallback if the card read fails. Not yet confirmed on a real alert (audio in the clip, delivery time) |
| Minimum person size (`min_person_height`): a live person frame smaller than a fraction of the frame height is deferred to the SD follow-up; `min_person_height_fallback` sends the best small frame instead of nothing | Released in 0.16.3; off by default. The first soak at a high threshold deferred nothing in two days (very few person alerts), so the threshold is still being measured on more alerts |
| White lamp `light_trigger.cancel_on_drop` (switch the lamp off again when the scorer finds nobody) | Released opt-in in 0.16.4 after a soak on one site with three software lamps; not accepted, not yet confirmed on a real night activation |
| Daily review digest to the log only (`TAPO_REVIEW_DIGEST_LOG_ONLY`) | Released opt-in in 0.16.0 |
| Face names from the camera's own gallery (`faces.from_camera`) | Released opt-in in 0.16.7; the gallery is read once an hour per camera, read-only, and `names_env` wins over it. Tried on one C560WS (firmware 1.2.4); not accepted |
| Tapo C100 4.0 | Documented in 0.16.0 ([notes](c100.md)); ran overnight in the daemon with Telegram alerts |

## Themes

The four themes below are ordered A to D. The order is a proposal for the owner, not a
decision. Inside each theme, open items are listed in the suggested order of work.

### A. Detection quality and the data loop

**Why it matters.** Misses and false alarms are what the owner notices. Moving the
threshold changes little; knowing where the detector fails, per camera and day or night,
is what improves it.

**Current state.** RF-DETR Medium 896 ranked first on a labelled week and runs in
production with threshold 0.35. The 2026-11-17 split showed that one camera holds about
half of the misses and false alarms, recall is 80 % by day and 62 % at night, and many
misses are small persons; a night threshold for that camera was rejected in favour of a
zone. The labelled data is still biased toward model disagreements.

- [ ] Collect unbiased data: the random sample of dropped frames
  (`TAPO_REVIEW_DROP_SAMPLE`) now runs on the busy cameras with a per-camera hourly cap, so
  weigh each sample by its hour rather than by 1/rate. A first hand-labelled set of 156
  samples held 5 persons, all scored 0.18–0.32, and was biased by snow days: gather more
  varied weather before touching any threshold (was 10.14). Review and sent frames
  already outlive the hosts' 14-day retention: a nightly `tools/collect_frames.sh` run
  copies them into one labelling set and pre-labels them.
- [ ] Review production quality on the remaining cameras, per camera and day or night:
  misses, false alerts, latency and fallback use; confirm the fallback before retiring
  any serving path. Label high-mounted night views, where clearly visible people scored
  0.09–0.17 (was 10.14).
- [ ] Run a recording audit on a stratified, unbiased sample of recorded windows to
  estimate the persons that neither model catches (was 10.14).
- [ ] With a few weeks of sampled night frames, set `night_threshold` only on a camera
  whose night cut differs from the day's, checked with `replay --compare` (was 9.2).
- [ ] Enable `scorer.unscored_at_night: hold` on the card sites and read the first scorer
  outage that falls at night (was 10.14).
- [ ] Trial hold expiry in `observe` mode to the end, label what it would have sent and
  promote to `send` only from incident-level numbers (was 10.2).
- [ ] Trial `sampler.keep_sampling_on_defer` and `scorer.person_bit_skips_hold` on the
  busiest recording-source camera, then re-run the replay on that week (was 10.10).
- [ ] Trial zones, loitering and vehicle alerts in observe mode on one fixed camera for
  five days (vehicle threshold 0.5 is untested). Gate: alert volume within 30 % of the
  baseline, no unexpected restart or traceback (was 10.12, 10.13).
- [ ] Night live photos from a tracking camera can be smeared by the lens motion (the whole
  frame, background included, blurs) while the alert clip of the same event is sharp. The
  live path sends the first frame above the threshold and does not choose by sharpness.
  A first measurement on one tracking camera (Laplacian variance of 466 sent frames over
  ten days) found such a frame rare: the reported one sat among the blurriest
  2 % of night frames, and night live and card frames had a similar median (about
  1000 against 4700 by day). Keep measuring on the other cameras and tie it to the lens
  state when the frame was grabbed, and only if it stays common trial an opt-in remedy:
  pick a frame while the lens is still, or follow the live photo with a sharp frame taken
  from the clip. Do not add latency to the first alert for it.
- [ ] Review delivered photos and first-alert latency after the frame-selection rollout,
  per camera and day or night, including card-source photo quality against each camera's
  own clips. Keep face preference opt-in until clips show a gain (was 10.5).
- [ ] Only if labelled residual errors justify it: train a small person/no-person
  verifier on scorer-box crops (`tools/build_verifier_dataset.py` builds the data),
  shadow-run it for a week, promote only with a measured gain. On a shared GPU host keep
  to one directory, check disk and GPU first and clean up after (was 9.3, 9.4).

### B. Reach: Home Assistant OS and docs

**Why it matters.** Home Assistant OS users have no place to run the monitor without a
second machine; forum feedback asked for exactly this.

**Current state.** The monitor runs as a service or container and talks MQTT only.

- [ ] A Home Assistant app (formerly add-on) built on the published container image: app
  options map to `cameras.yaml` and the environment, credentials use the app's secret
  options, state lives in the app's data folder, and the Mosquitto app is found through
  the Supervisor's MQTT service (was Phase 11).
- [ ] Ship it from a separate app repository with the same release gate as the package: a
  tagged image and a real overnight soak on one Home Assistant OS install (was Phase 11).
- [x] An opt-in OpenAI-compatible vision endpoint for the optional captions (released in 0.16.0), so a local
  server (llama.cpp, vLLM, Ollama, LM Studio) or any hosted provider can replace Groq:
  configurable base URL, model and key variable, the same JSON reply contract, and the
  same fail-closed behaviour on any error. Default stays Groq; frames then go only to the
  endpoint the operator chose (offered upstream in issue 9).
- [ ] Update the README and [getting started](getting-started.md) once the app exists.
- [ ] Only after the app has users: decide whether a custom integration (config flow,
  device registry, re-park service) is worth a second code path (was Phase 11).

### C. Reliability and safety

**Why it matters.** An alert that arrives late, twice or not at all erodes trust faster
than a false alarm. A pan/tilt camera that drives past its configured limit can point
somewhere it must not.

**Current state.** The stop guard is a deployed candidate, not accepted. Stop calls failed
31–38 % of the time. On 2026-11-16 a read-outage tolerance was rejected (the lens moved
during read outages, once past the limit), and the firmware tracker crossed the limit
39–64 s after a verified tracking OFF. The one site that ran stop mode again for the 0.16.0 soak went back to recall mode on 2026-12-02 (see the decision below). 0.16.0
stops the lens at once on uncommanded motion and adds opt-in
`stop_rearm_quiet_s`. Recall mode has an opt-in recall first
(`recall_evidence: false`) that sends `GotoPreset` without the 3 s evidence grab. See [stop guard safety](stop-guard-safety.md).

Endstops (was 10.15):

- [ ] Recall mode leaves a blind gap: on one night the tracker drove past the limit to a
  nearby wall, the infrared reflection blinded the camera, and the recall came about 30 s
  later (`hold_grace` 20 s plus the poll). A trial with `hold_grace: 5` on that camera
  runs; check the time from leaving the span to the recall, and whether the earlier recall
  breaks tracking too often.
- [ ] Test at night whether also switching smart tracking off stops the motor after a
  verified OFF, then soak the local candidate in stop mode.
- [ ] Explain the observed limit crossings from natural episodes (a Stop acknowledgement
  does not prove the tracker stopped), then accept only after 24 hours with several real
  boundary interventions, no crossing and confirmed Stop and OFF in every episode.
- [x] Decide the stop guard's status from the soak evidence (2026-12-02): over six days
  about two thirds of the Stop calls failed and every episode was a lost position read
  with the lens standing still, with no real limit crossing, while tracking was held off
  for most of each day. The cause is the camera's ONVIF service (no link to Wi-Fi level or
  to the monitor's own jobs). Recall mode is the recommended setting and stop mode is
  best-effort, instead of another round of tuning. Open: why the failures step up and
  down at fixed hours of the day, and whether a verified OFF physically stops the motor
  (needs a night test).

Alert delivery:

- [ ] Outbox: review the first real outage against the review log, and run a controlled
  send-failure and restart trial before enabling it on other hosts (was 10.9).
- [ ] Validate late-event deduplication against real delayed events and check duplicates
  across delivery paths at incident level (was 10.6).
- [ ] Latency: card follow-ups take about 150 s. Trial `sd_early_look`, then
  `sd_early_span: 12`, and `hub_clip_worker` on a hub site; consider a lower freshness
  guard or a local recorder (was 10.4).
- [ ] Alert clips: confirm night playback on a phone, card follow-ups no slower, a clean
  recorder-backed soak; reuse an SD follow-up's card read for the clip (was 10.17).
- [ ] Problems-only digest: finish the soak and verify degraded and unknown health in
  normal operation before recommending it (was 10.16).
- [ ] Check that something outside the monitored hosts alerts when the whole fleet or its
  scorer goes silent (a dead-man's switch), not only per-host watchers.

Devices and network:

- [ ] Dual-lens camera (C545D): grow the event sample (night, pets, vehicles) and re-check
  the 180 s hold; compare `lens_pick_stream` photos with wide-lens ones and decide from
  per-lens scores whether the pan/tilt lens goes first or gets a lower threshold (was 8.6).
- [ ] Battery doorbell: after the first nights, check the battery readings the candidate
  stores (level per wake, drain per day, days left) and that no notice repeats after a
  restart. Decide whether `silent_hours: 48` fits a quiet entrance; a doorbell that is
  simply never used would otherwise report silence.
- [ ] White lamp and weather: with `weather: veto` on a software `light_trigger`, count per
  night the lamp lights and the `not lit ... rain, snow or fog` refusals, and check that
  insects and bare motion no longer light the lamp once the camera is on `person` only.
  Only then accept it. The same camera must have had its night-vision mode written once
  to plain IR, which software mode does not do on its own.
  In a first fleet soak no snow fell, so the snow veto was covered by tests only, and of four
  lamp activations two were followed by a drop; the lamp lighting before the scorer decides
  is a known weakness, addressed by the opt-in `light_trigger.cancel_on_drop` (0.16.4).
- [ ] Second doorbell: prefer a standalone Wi-Fi model. A battery model (D205 or D210) takes
  the existing `batterywake` path with one more camera block; a wired model (D130)
  could be polled like any camera, which removes the battery and the wake problem, but
  its `getEvents` and clip access must be tried on a real unit first. The hub-based D230
  has no known local API for events or clips and is out. One service per site holds every
  doorbell on that network; a doorbell is never put in a service that polls other
  cameras, because every login wakes it. Ring presses are not reliably reported as
  events on any model researched, so a ring is told from the recording or detection.
- [ ] White lamp: read the first week of `lamp without cause:` lines and the
  `night_vision` drift warnings per camera. The intended setup is IR at night and the
  white light only after a detection, unless a camera is configured otherwise. Then
  decide per camera whether the config needs an explicit mode, whether to add opt-in
  dense night sampling of `getWhitelampStatus` (15–60 s; the 15-minute probe sees only a
  long or permanent lit lamp, not a 60 s pulse) and a one-line digest count from the
  ledger's `state_changes`. Log only, no alerts and no camera writes.

### D. Maintenance

**Why it matters.** The monitor depends on unofficial camera APIs; a library or firmware
release can change behaviour without warning.

**Current state.** A daily workflow runs the test suite against a newer release and opens an issue when PyPI has a newer release than
`.github/tested-versions.txt`, which lists every camera library (pytapo, onvif-zeep,
reolink-aio); a release is soaked on real cameras before the line is bumped. The
[local API reference](tapo-local-api.md) is published (was 10.7); it records the tracker
moving after a verified OFF (was 10.15).

- [x] The contributor change for a minimum person size (`min_person_height`) shipped in
  0.16.3 (opt-in); a failed size lookup or a missing box never drops a person. Still open
  from the same issue: the thresholds on the two sites that use it need a decision from real data, and
  the live size gate has not yet logged a `too small` defer in production. Config-defined
  event profiles and an observe-only `camera_control` switch were not taken for now; the
  design from the issue stays valid. The TCP reachability probe and vehicle cropping
  shipped in 0.16.2.
- [ ] Add the C120, C110 and D130 reports as model fixtures only once their event bits are
  confirmed against the app; none has a built-in profile yet and only the D130 report
  carries events.
- [ ] Camera firmware watch: a changed version is logged and named in the digest (0.16.4);
  still open is re-running the camera report for that model so its fixture stays current.
- [x] Test a new camera library release without waiting for a person: check daily, run
  the test suite against it in CI and report the result on the dependency issue. A real
  camera soak still decides whether the tested version moves.
- [x] Face names without hand-editing `names_env`: opt-in `faces.from_camera` (0.16.7) reads the
  names from the camera's gallery hourly; `names_env` entries take precedence.
- [ ] Face gallery names: confirm on a second camera model and firmware, and read the first
  week of logs for refused reads and name changes before recommending it.
- [ ] Add confirmed device findings to the local API reference as they land.
- [x] Prove backup and restore of a host (see [operations](operations.md#back-up-and-restore-a-host)): back up `cameras.yaml` and the twin state, then
  restore onto a clean machine and confirm the same fingerprint, a passing `selfcheck` and the
  twin state (done offline on 2026-12-07; the daemon was not started against live cameras).
  The host backup was missing the scorer token file; fixed.
- [ ] Run [getting started](getting-started.md) once on a clean machine, as a new user
  would, and fix every step that needs unwritten knowledge.

## Later / parked

- [ ] Poor-link mode (designed, parked 2026-11-17): after repeated scorer transport
  failures, no clips, one card read, no retries, old alerts into the outbox summary.
  The weak-link site moved to a wired host and its failures stopped. Trigger: a site
  needs it again (design in the [history](roadmap-history.md#current-priorities--2026-11-16)).
- [ ] `pan_limit` `mode: stop` on a weak link. The read-outage tolerance it needed was
  rejected (2026-11-16); such sites stay on recall mode (was 10.15).
- [ ] Opt-in feedback buttons under each alert (built on a branch, parked 2026-11-17).
  Production false alarms are rare (one in 24 empty night frames on the busiest camera,
  none by day); the open question is missed persons, which a button on a delivered alert
  cannot reveal. The random drop sample answers that first (was 10.14).
- [ ] A local fallback scorer while the shared one is unreachable (was 10.9).
- [ ] Optional licence plate reading for vehicle alerts, only as an explicit opt-in and
  local-only: find the vehicle, then the plate, then read it with a local vision model
  and vote across frames of a parked car. Plates are personal data, so it ships off,
  stores nothing by default, never sends frames to a hosted provider and needs its own
  retention setting. An early offline test read a plate on well under half of the vehicle
  crops, so it stays parked until a fixed measurement on labelled plates shows it is
  reliable enough to be useful.
- [ ] Extend camera-address failover to recorder paths, MQTT and hub cameras (was 10.13).
- [ ] Dual-camera handoff through `HandoffManager`, observe-only at first, once a second
  overlapping camera is deployed (was 8.5, Phase 5).
- [ ] Re-measure the scene gate's reach whenever a new delivery path appears (was Phase 5).
- [ ] Fine-tune the detector with box-level labels, only if the verifier plateaus (was 9.4).
- [ ] The firmware smart lamp lights about 20 s late while the PTZ moves; trial a night
  without tracking on that camera.

## Research tracks

Out of production until evidence repeats ([details](roadmap-history.md#research-tracks)).

1. Meaning of unknown `events_1` bits, from deliberate ground-truth triggers.
2. ONVIF PullPoint as an event source (tested firmware sends mostly init messages).
3. Exposure profiles and headlight compensation for sharper night subjects.
4. Known/unknown-face alert policy. Local names (`names_env`, `learn-face`) and, opt-in since 0.16.7, names read from the camera's face gallery (`faces.from_camera`) are shipped; a policy that treats unknown faces differently from known ones is still open.
5. A capability manifest across models and firmware from anonymized
   `tapo-monitor report` submissions; TC46 tracking, lighting and SD still need checks.
6. Standalone battery camera onboarding without a hub (paused). The `batterywake` detection source for an already onboarded doorbell shipped in 0.16.0.

## Contributing

Land each change as a separately testable step: data model and redaction, then storage
and deterministic logic, then daemon integration behind an opt-in flag, then CLI and
reporting, then documentation with sanitized examples, then an observe-only trial, and
only then promotion of the proven policy. Before a public commit, run `pytest -q`,
`ruff check .` and the repository anonymization scan, and review every staged path. See
[CONTRIBUTING](../CONTRIBUTING.md).
