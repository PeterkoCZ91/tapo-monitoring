"""Command-line entry point for tapo-monitor.

Usage:
  tapo-monitor run [cameras.yaml]       # start the config-driven daemon
  tapo-monitor check [cameras.yaml]     # validate the config and print a summary
  tapo-monitor status [health.json]     # show observed camera uptime/outages
  tapo-monitor twin-status [twin.json]  # show layered health and configuration drift
  tapo-monitor probe [cameras.yaml]     # one-shot camera probe (own authenticated session)
  tapo-monitor report --host IP [--out FILE] [--watch S] [--rtsp]  # anonymized camera report
  tapo-monitor report --summarize FILE  # offline digest of a camera report
  tapo-monitor shadow-record ...        # ingest an independent local observation
  tapo-monitor shadow-report ...        # compare camera and shadow observations
  tapo-monitor shadow-scan ...          # nightly recorder audit batch
  tapo-monitor replay [cameras.yaml] .. # replay ledger events through the alert gates
  tapo-monitor learn-face <name>        # capture face ID from camera events and output FACE_ID_NAMES
  tapo-monitor audit-log [logfile|-]    # summarize scorer/Telegram audit lines
  tapo-monitor incident <id>            # everything recorded for one incident ID
  tapo-monitor autolabel <dataset> --model M  # teacher auto-labels frames it agrees on
  tapo-monitor label <dataset_dir>      # label collected alert frames in a local web page
  tapo-monitor label-stats <dataset_dir> [--config cameras.yaml] # ... best threshold, by day/night
  tapo-monitor version                  # release plus a fingerprint of the deployed package
  tapo-monitor selfcheck [cameras.yaml] # is this host able to run? (imports, config, deps)

Every command is also reachable as ``python -m tapo_monitor ...``: the console script
exists only where pip generated it, and a release directory is an extracted archive, so
that is the spelling the systemd unit uses.
"""

import argparse
import hashlib
import importlib
import json
import math
import os
import pkgutil
import shutil
import sys
import time
import types


def package_fingerprint(package_dir=None):
    """Short digest over every module in the package directory.

    Deploys are rsync/tar copies, not git checkouts, so "which version is this host
    running" has no answer on the host itself. Hashing the module set answers it without
    anyone having to remember to bump a version string: a half-copied package gets a
    different fingerprint than the tree it was copied from.
    """
    package_dir = package_dir or os.path.dirname(os.path.abspath(__file__))
    digest = hashlib.sha256()
    names = []
    for root, dirs, files in os.walk(package_dir):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for file_name in files:
            if file_name.endswith(".py"):
                rel = os.path.relpath(os.path.join(root, file_name), package_dir)
                names.append(rel.replace(os.sep, "/"))
    # A flat package yields bare file names in the same sorted order as before, so the
    # value other hosts and tools/*.sh compare against does not change; nested modules
    # are hashed under their relative path.
    for name in sorted(names):
        with open(os.path.join(package_dir, name), "rb") as module_file:
            digest.update(name.encode())
            digest.update(module_file.read())
    return digest.hexdigest()[:12]


def _version():
    from . import __version__

    print(f"tapo-monitor {__version__}")
    print(f"package {package_fingerprint()}")
    print(f"python {sys.version.split()[0]}")
    return 0


RUN_JOURNAL_DIR = "/run/log/journal"
VAR_JOURNAL_DIR = "/var/log/journal"


def _journal_bytes(root):
    """``(any_found, total_bytes)`` for the journal files under one journal root."""
    found, total = False, 0
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            if not name.endswith((".journal", ".journal~")):
                continue
            found = True
            try:
                total += os.path.getsize(os.path.join(dirpath, name))
            except OSError:  # rotated away mid-walk; the verdict does not depend on it
                pass
    return found, total


def journal_storage(run_dir=RUN_JOURNAL_DIR, var_dir=VAR_JOURNAL_DIR):
    """``(state, bytes)`` saying whether the systemd journal survives a reboot.

    ``state`` is "persistent" (files under /var), "volatile" (only under /run, a tmpfs)
    or "absent" (no journal at all — a container, or a host not running journald).
    Reading the directories is enough: journald removes the runtime copy once it has
    flushed to /var, so the presence of on-disk files is the answer, and no subprocess
    is needed in a check that is meant to stay offline and fast.
    """
    on_disk, disk_bytes = _journal_bytes(var_dir)
    if on_disk:
        return "persistent", disk_bytes
    in_ram, ram_bytes = _journal_bytes(run_dir)
    if in_ram:
        return "volatile", ram_bytes
    return "absent", 0


def _selfcheck(path):
    """Answer "can this host run the code that was just copied onto it?".

    Deliberately offline and fast: it imports every module (a partial copy fails here,
    the way the daemon would but before the restart), loads the config, asserts the
    credential env vars named by that config are actually set, and looks for ffmpeg —
    the four ways a deploy has silently produced a running-but-useless daemon.

    It also reports where the journal is written, as a warning rather than a failure.
    That one is about observability, not runnability: a journal held in RAM does not
    stop the daemon, it stops anyone investigating the daemon a day later, so failing
    the check would break rollouts over a host that runs perfectly well.
    """
    failures = []
    warnings = []
    print(f"tapo-monitor {package_fingerprint()} selfcheck")

    package = os.path.dirname(os.path.abspath(__file__))
    broken = []
    for module in pkgutil.iter_modules([package]):
        try:
            importlib.import_module(f"{__package__}.{module.name}")
        except Exception as exc:  # noqa: BLE001 - report every broken module, not the first
            broken.append(f"{module.name}: {type(exc).__name__}")
    if broken:
        failures.append("modules")
        print("  modules: FAILED")
        for line in broken:
            print(f"    {line}")
    else:
        print("  modules: ok")

    app = None
    try:
        from .config import load_config

        app = load_config(path)
        print(f"  config: ok ({len(app.cameras)} camera(s))")
    except Exception as exc:  # noqa: BLE001 - a config error is a finding, not a crash
        failures.append("config")
        # Only the messages this package and the YAML parser write are safe to show; any
        # other exception may carry a host or a path, so it stays class-only.
        from .config import ConfigError
        try:
            import yaml
            yaml_error = yaml.YAMLError
        except ImportError:
            yaml_error = ()
        if isinstance(exc, ConfigError):
            detail = f": {exc}"
        elif yaml_error and isinstance(exc, yaml_error):
            line = getattr(getattr(exc, "problem_mark", None), "line", None)
            at = f" at line {line + 1}" if line is not None else ""
            detail = f": {getattr(exc, 'problem', None) or 'invalid YAML'}{at}"
        else:
            detail = ""
        print(f"  config: FAILED ({type(exc).__name__}{detail})")

    if app is not None:
        from .config import resolve_camera_credentials

        missing = []
        for cam in app.cameras:
            user, password, _cloud = resolve_camera_credentials(cam)
            # Only a camera that names an env var is asserted: a battery camera read
            # through a hub has no stok login of its own and names none.
            names = [name for name, value in ((cam.user_env, user),
                                              (cam.password_env, password))
                     if name and not value]
            if names:
                # Names only: the whole point of the env indirection is that secrets
                # never appear in output that gets pasted into a report.
                missing.append(f"{cam.name}: {', '.join(names)}")
        if missing:
            failures.append("credentials")
            print("  credentials: FAILED")
            for line in missing:
                print(f"    {line}")
        else:
            print("  credentials: ok")

    if app is not None and app.mqtt.enabled:
        from . import mqtt

        # The daemon only logs this and runs on without MQTT, so a deploy is where it has
        # to be caught: the operator asked for the bridge and would silently not get it.
        if mqtt.paho_available():
            print("  mqtt: ok (paho-mqtt importable)")
        else:
            failures.append("mqtt")
            print(f"  mqtt: FAILED (paho-mqtt not installed: {mqtt.INSTALL_HINT})")

    if shutil.which("ffmpeg"):
        print("  ffmpeg: ok")
    else:
        # A cron/systemd PATH without ffmpeg already cost two days of missing alerts.
        failures.append("ffmpeg")
        print("  ffmpeg: FAILED (not on PATH)")

    # Passed explicitly rather than left to the defaults: a default argument binds
    # at import time, which would make the paths unreachable for a test.
    state, retained = journal_storage(RUN_JOURNAL_DIR, VAR_JOURNAL_DIR)
    megabytes = retained // (1024 * 1024)
    if state == "volatile":
        # Found on two hosts on 2026-08-29, one of them keeping thirteen hours of
        # history. Nothing announces this: journald decides at start-up, so creating
        # /var/log/journal on a running host changes nothing, and drop-ins merge by
        # filename across directories, so a vendor Storage=volatile outranks an /etc
        # drop-in that sorts before it. Both hosts had passed every earlier selfcheck.
        warnings.append("journal")
        print(f"  journal: WARNING held in RAM ({megabytes} MB), cleared on every reboot")
        print("    see docs/operations.md - 'Make sure the journal survives'")
    elif state == "persistent":
        print(f"  journal: ok (on disk, {megabytes} MB)")
    else:
        print("  journal: skipped (no systemd journal on this host)")

    if failures:
        print(f"selfcheck FAILED: {', '.join(failures)}")
        return 1
    if warnings:
        print(f"selfcheck ok, with warning(s): {', '.join(warnings)}")
        return 0
    print("selfcheck ok")
    return 0


def _check(path):
    from .config import load_config

    app = load_config(path)
    print(f"OK: {len(app.cameras)} camera(s)")
    for cam in app.cameras:
        print(f"  - {cam.name} @ {cam.host} "
              f"[{cam.role}, schedule={cam.schedule}, weather={cam.weather.strategy}]")
    return 0


def _use_saved_host(cfg):
    """Point ``cfg`` at the address the daemon failed over or moved to (saved health state)."""
    from . import camera as camera_mod
    from . import health, rediscover

    if len(camera_mod.candidate_hosts(cfg)) < 2 and not getattr(cfg, "mac", None):
        return
    state = types.SimpleNamespace(active_hosts={}, active_scorers={}, discovered_hosts={})
    try:
        health.load_state(health.default_state_path(), state)
    except Exception:  # noqa: BLE001 - an unreadable state file means "use the primary"
        return
    # An address found by MAC rediscovery is an extra candidate (same ``mac:`` only).
    rediscover.restore(cfg, state.discovered_hosts.get(cfg.name))
    saved = state.active_hosts.get(cfg.name)
    if saved in camera_mod.candidate_hosts(cfg):
        cfg.active_host = saved


def _status(path=None, *, now=None):
    from . import health, notify

    path = path or health.default_state_path()
    state = types.SimpleNamespace(**{name: {} for name in health.PERSISTED_FIELDS})
    if not health.load_state(path, state):
        print(f"No readable health state at {path}", file=sys.stderr)
        return 1
    rows = health.status_rows(state, time.time() if now is None else now)
    if not rows:
        print("No camera health observations yet")
        return 0

    rendered = []
    for row in rows:
        current_for = ("unknown" if row["current_for"] is None
                       else notify.format_duration(row["current_for"]))
        last_outage = ("-" if row["last_outage"] is None
                       else notify.format_duration(row["last_outage"]))
        availability = ("-" if row["availability"] is None
                        else f'{row["availability"]:.2f}%')
        rendered.append((row["camera"], row["state"], current_for,
                         availability, last_outage, str(row["reconnects"])))
    headers = ("camera", "state", "current", "availability", "last outage", "reconnects")
    widths = [max(len(headers[i]), *(len(row[i]) for row in rendered))
              for i in range(len(headers))]

    def line(values):
        return "  ".join(value.ljust(widths[i]) for i, value in enumerate(values)).rstrip()

    print(line(headers))
    print(line(tuple("-" * width for width in widths)))
    for row in rendered:
        print(line(row))
    return 0


def _twin_status(path=None, *, json_output=False):
    from . import twin

    path = path or twin.default_state_path()
    fleet = twin.load_state(path)
    if not fleet and not os.path.isfile(path):
        print(f"No readable digital twin state at {path}", file=sys.stderr)
        return 1
    if json_output:
        print(json.dumps(
            {"version": twin.SCHEMA_VERSION, "cameras": fleet},
            sort_keys=True,
            separators=(",", ":"),
        ))
        return 0
    if not fleet:
        print("No camera digital twin observations yet")
        return 0

    headers = ("camera", "health", "network", "api", "events", "rtsp", "storage",
               "drift", "unknown")
    rendered = []
    for camera in sorted(fleet):
        entry = fleet[camera]
        health = entry.get("health", {})
        layers = health.get("layers", {})
        counts = entry.get("drift", {}).get("counts", {})
        rendered.append((
            camera,
            str(health.get("status", "unknown")),
            *(str(layers.get(layer, "unknown"))
              for layer in ("network", "api", "events", "rtsp", "storage")),
            str(counts.get("drift", 0)),
            str(counts.get("unknown", 0)),
        ))
    _print_table(headers, rendered)
    _print_firmware_table(fleet)
    return 0


def _print_firmware_table(fleet):
    """Firmware version, auto-upgrade switch and last version change per camera.

    A camera that updates itself overnight may come back speaking a different login
    protocol, so the operator sees whether it is allowed to. Entries written before the
    twin read firmware are summarised from their snapshot; nothing is printed when no
    entry has any firmware information at all.
    """
    from . import twin

    rows = []
    for name in sorted(fleet):
        entry = fleet[name] if isinstance(fleet[name], dict) else {}
        info = entry.get("firmware")
        if not isinstance(info, dict):
            info = twin.firmware_info(entry.get("snapshot") or {})
        change = twin.last_firmware_change(entry)
        changed = ""
        if change is not None:
            when = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(change["at"])))
            changed = f"was {str(change.get('from') or '?').split()[0]} (changed by {when})"
        rows.append((name, str(info.get("version") or "unknown"),
                     twin.auto_upgrade_text(info), changed))
    if all(row[1] == "unknown" and row[2] == "unknown" for row in rows):
        return
    print()
    _print_table(("camera", "firmware", "auto-upgrade", "changed"), rows)


def _probe_camera(cfg, night):
    """Open ONE explicit session to a camera and return its twin evaluation.

    Separate from the daemon on purpose: this is the only path that creates an extra
    authenticated session, and the C560WS locks out a source IP after failed logins, so it
    has to be something an operator asks for rather than a background behaviour.
    """
    from . import camera as camera_mod
    from . import capabilities, daemon, detection, twin

    _use_saved_host(cfg)
    factory = camera_mod.tapo_factory(
        camera_mod.active_host(cfg),
        os.environ.get(cfg.user_env or "", ""),
        os.environ.get(cfg.password_env or "", ""),
        os.environ.get(cfg.cloud_password_env or "", "") or None,
    )
    client, error = camera_mod.connect(factory, retries=1)
    if client is None:
        raise RuntimeError(f"connect failed: {type(error).__name__ if error else 'unknown'}")
    lenses = detection.event_profile(getattr(cfg, "event_profile", None)).channels
    snapshot = (capabilities.collect_snapshot(client, channels=lenses) if lenses
                else capabilities.collect_snapshot(client))
    plan = daemon.plan_camera(cfg, daemon.effective_night(cfg, night), False)
    evaluation = twin.evaluate_snapshot(cfg.name, plan, snapshot)
    return twin.fleet_entry(
        captured_at=time.time(),
        snapshot=snapshot,
        health=capabilities.derive_health(snapshot),
        evaluation=evaluation,
    )


def _no_login_reason(cam):
    """Why an operator command must not open its own session to ``cam``, or None.

    The daemon never logs in to these cameras; a login from here would wake a battery
    camera, or talk the Tapo API to a hub child or a Reolink that does not speak it.
    """
    from . import reolink
    from .config import sleeps

    if sleeps(cam):
        return "it sleeps between events and a login would wake it"
    if "hubpoll" in cam.detection.sources:
        return "it is read through a hub and has no login of its own"
    if reolink.is_reolink(cam):
        return "it is a Reolink camera"
    return None


def _probe(argv):
    from . import scheduling, twin
    from .config import load_config

    parser = argparse.ArgumentParser(
        prog="tapo-monitor probe",
        description="One-shot explicit camera probe (opens its own authenticated session)",
    )
    parser.add_argument("config", nargs="?", default="cameras.yaml")
    parser.add_argument("--camera", dest="camera")
    parser.add_argument("--json", action="store_true", dest="json_output")
    args = parser.parse_args(argv)

    app = load_config(args.config)
    cameras = app.cameras
    if args.camera:
        cameras = [cam for cam in cameras if cam.name == args.camera]
        if not cameras:
            print(f"No camera named {args.camera!r} in {args.config}", file=sys.stderr)
            return 2
    reachable = []
    for cam in cameras:
        reason = _no_login_reason(cam)
        if reason is None:
            reachable.append(cam)
        elif args.camera:
            print(f"{cam.name}: not probed, {reason}", file=sys.stderr)
            return 2
        else:
            print(f"{cam.name}: skipped, {reason}", file=sys.stderr)
    cameras = reachable
    print(f"Probing {len(cameras)} camera(s); each opens one additional "
          f"authenticated session.", file=sys.stderr)

    night = scheduling.is_night(location=app.location)
    fleet, failed = {}, []
    for cam in cameras:
        try:
            fleet[cam.name] = _probe_camera(cam, night)
        except Exception as exc:  # noqa: BLE001 - one unreachable camera must not hide the rest
            failed.append(cam.name)
            # Class only: the text of a pytapo/requests failure carries the camera address.
            print(f"{cam.name}: probe failed: {type(exc).__name__}", file=sys.stderr)

    if args.json_output:
        print(json.dumps({"version": twin.SCHEMA_VERSION, "cameras": fleet},
                         sort_keys=True, separators=(",", ":")))
        return 1 if failed and not fleet else 0
    if fleet:
        headers = ("camera", "health", "network", "api", "events", "rtsp", "storage",
                   "drift", "unknown")
        rows = []
        for name in sorted(fleet):
            entry = fleet[name]
            layers = entry.get("health", {}).get("layers", {})
            counts = entry.get("drift", {}).get("counts", {})
            rows.append((
                name,
                str(entry.get("health", {}).get("status", "unknown")),
                *(str(layers.get(layer, "unknown"))
                  for layer in ("network", "api", "events", "rtsp", "storage")),
                str(counts.get("drift", 0)),
                str(counts.get("unknown", 0)),
            ))
        _print_table(headers, rows)
        _print_firmware_table(fleet)
    return 1 if failed and not fleet else 0


def _shadow_record(argv):
    from . import ledger

    parser = argparse.ArgumentParser(
        prog="tapo-monitor shadow-record",
        description="Store one media-free independent detector observation",
    )
    parser.add_argument("camera")
    parser.add_argument("event_type")
    parser.add_argument("event_at", type=float, help="Unix event timestamp")
    parser.add_argument("--confidence", type=float)
    parser.add_argument("--adapter", choices=("local_scorer", "recorder"),
                        default="local_scorer")
    parser.add_argument("--ledger", dest="ledger_path")
    args = parser.parse_args(argv)
    events = ledger.EventLedger(args.ledger_path)
    row_id = events.record_shadow_event(
        camera=args.camera,
        event_type=args.event_type,
        event_at=args.event_at,
        confidence=args.confidence,
        adapter=args.adapter,
    )
    print(f"Recorded shadow observation {row_id}")
    return 0


def _shadow_report(argv, *, now=None):
    from . import ledger

    parser = argparse.ArgumentParser(
        prog="tapo-monitor shadow-report",
        description="Correlate camera events with independent local observations",
    )
    parser.add_argument("camera")
    parser.add_argument("--hours", type=float, default=24.0)
    parser.add_argument("--end", type=float)
    parser.add_argument("--window", type=float, default=20.0)
    parser.add_argument("--event-type")
    parser.add_argument("--ledger", dest="ledger_path")
    parser.add_argument("--json", action="store_true", dest="json_output")
    args = parser.parse_args(argv)
    if args.hours <= 0:
        parser.error("--hours must be greater than zero")
    if not math.isfinite(args.window) or args.window <= 0:
        parser.error("--window must be a finite number greater than zero")
    end = args.end if args.end is not None else (time.time() if now is None else now)
    start = max(0.0, end - args.hours * 3600)
    events = ledger.EventLedger(args.ledger_path)
    report = events.correlation_report(
        camera=args.camera,
        start=start,
        end=end,
        window_seconds=args.window,
        event_type=args.event_type,
    )
    if args.json_output:
        print(json.dumps(report, sort_keys=True, separators=(",", ":")))
        return 0
    print(
        f"{report['camera']}: camera={report['camera_events']} "
        f"shadow={report['shadow_events']} matched={report['matched']} "
        f"camera_only={report['camera_only']} shadow_only={report['shadow_only']}"
    )
    print(
        "  precision-like={} recall-like={} f1-like={} window={}s".format(
            _metric(report["precision_like"]),
            _metric(report["recall_like"]),
            _metric(report["f1_like"]),
            report["window_seconds"],
        )
    )
    return 0


def _metric(value):
    return "n/a" if value is None else f"{value:.3f}"


def _print_table(headers, rows):
    widths = [max(len(headers[i]), *(len(row[i]) for row in rows))
              for i in range(len(headers))]

    def line(values):
        return "  ".join(value.ljust(widths[i]) for i, value in enumerate(values)).rstrip()

    print(line(headers))
    print(line(tuple("-" * width for width in widths)))
    for row in rows:
        print(line(row))


def _learn_face(argv):
    from . import camera as camera_mod
    from . import monitor
    from .config import load_config

    parser = argparse.ArgumentParser(
        prog="tapo-monitor learn-face",
        description="Capture face ID from camera events and output FACE_ID_NAMES entry",
    )
    parser.add_argument("name", help="Name to assign to the detected face (e.g. petr)")
    parser.add_argument("--camera", dest="camera", default=None, help="Camera name in cameras.yaml")
    parser.add_argument("--config", dest="config", default="cameras.yaml", help="Path to cameras.yaml")
    parser.add_argument("--timeout", type=int, default=20, help="Listening timeout in seconds (default: 20)")
    args = parser.parse_args(argv)

    try:
        app = load_config(args.config)
    except Exception as exc:  # noqa: BLE001 - any config load failure is reported to the user as an exit code
        print(f"Error loading {args.config}: {exc}", file=sys.stderr)
        return 2

    cameras = app.cameras
    if args.camera:
        selected = [c for c in cameras if c.name == args.camera]
        if not selected:
            print(f"No camera named {args.camera!r} in {args.config}", file=sys.stderr)
            return 2
        cam_cfg = selected[0]
        reason = _no_login_reason(cam_cfg)
        if reason:
            print(f"{cam_cfg.name}: not used, {reason}", file=sys.stderr)
            return 2
    elif cameras:
        usable = [c for c in cameras if _no_login_reason(c) is None]
        if not usable:
            print(f"No camera in {args.config} can be logged in to from here", file=sys.stderr)
            return 2
        cam_cfg = usable[0]
    else:
        print(f"No cameras defined in {args.config}", file=sys.stderr)
        return 2

    print(f"Connecting to {cam_cfg.name} ({cam_cfg.host})...", file=sys.stderr)
    _use_saved_host(cam_cfg)
    factory = camera_mod.tapo_factory(
        camera_mod.active_host(cam_cfg),
        os.environ.get(cam_cfg.user_env or "", ""),
        os.environ.get(cam_cfg.password_env or "", ""),
        os.environ.get(cam_cfg.cloud_password_env or "", "") or None,
    )
    client, error = camera_mod.connect(factory, retries=1)
    if client is None:
        print(f"Connection failed: {error}", file=sys.stderr)
        return 1

    print(f"Listening for face on {cam_cfg.name} for {args.timeout}s...", file=sys.stderr)
    print("Please look directly into the camera lens.", file=sys.stderr)
    start = time.time()
    seen_fid = None
    try:
        while time.time() - start < args.timeout:
            now_ts = int(time.time())
            try:
                events = client.getEvents(startTime=int(start) - 1, endTime=now_ts + 15)
                for ev in (events if isinstance(events, list) else []):
                    # Only a face seen after the command started: an earlier visitor
                    # would otherwise be enrolled under the operator's name.
                    try:
                        if float(ev.get("start_time")) < start - 1:
                            continue
                    except (TypeError, ValueError):
                        continue
                    fids = monitor.face_ids(ev)
                    if fids:
                        seen_fid = fids[0]
                        break
            except Exception:  # noqa: BLE001 - best-effort diagnostic probe; keep listening
                pass
            if seen_fid is not None:
                break
            time.sleep(1.0)
    finally:
        camera_mod.close_client(client)

    if seen_fid is not None:
        print(f"SUCCESS: Captured face ID {seen_fid} for '{args.name}'")
        print(f"FACE_ID_NAMES={seen_fid}:{args.name}")
        return 0
    print(f"No face detected within {args.timeout}s timeout.", file=sys.stderr)
    print("Ensure face detection is enabled in Tapo app and lighting is adequate.", file=sys.stderr)
    return 1


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv[0] if argv else "run"
    path = argv[1] if len(argv) > 1 else "cameras.yaml"

    # The path-taking commands would otherwise read the flag as a file name.
    if cmd in ("--help", "-h") or (
            cmd in ("run", "check", "selfcheck", "status", "twin-status")
            and path in ("--help", "-h")):
        print(__doc__)
        return 0

    if cmd == "run" and not os.path.isfile(path):
        print(f"Error loading {path}: no such config file", file=sys.stderr)
        return 2
    if cmd == "check":
        import yaml

        from .config import ConfigError
        try:
            return _check(path)
        except (OSError, ConfigError, yaml.YAMLError) as exc:
            print(f"Error loading {path}: {exc}", file=sys.stderr)
            return 2
    if cmd == "version":
        return _version()
    if cmd == "selfcheck":
        return _selfcheck(path)
    if cmd == "run":
        from .daemon import main as daemon_main
        daemon_main([path])
        return 0
    if cmd == "audit-log":
        from .audit import main as audit_main
        return audit_main(argv[1:])
    if cmd == "autolabel":
        from .autolabel import main as autolabel_main
        return autolabel_main(argv[1:])
    if cmd == "incident":
        from .incident import main as incident_main
        return incident_main(argv[1:])
    if cmd == "status":
        return _status(argv[1] if len(argv) > 1 else None)
    if cmd == "twin-status":
        args = argv[1:]
        json_output = "--json" in args
        args = [arg for arg in args if arg != "--json"]
        if len(args) > 1:
            print(__doc__)
            return 2
        return _twin_status(args[0] if args else None, json_output=json_output)
    if cmd == "probe":
        return _probe(argv[1:])
    if cmd == "report":
        from .report import main as report_main
        return report_main(argv[1:])
    if cmd == "shadow-record":
        return _shadow_record(argv[1:])
    if cmd == "shadow-report":
        return _shadow_report(argv[1:])
    if cmd == "shadow-scan":
        from .shadowscan import main as shadow_scan_main
        return shadow_scan_main(argv[1:])
    if cmd == "replay":
        from .replay import main as replay_main
        return replay_main(argv[1:])
    if cmd == "label":
        from .labeling import label_main
        return label_main(argv[1:])
    if cmd == "label-stats":
        from .labeling import stats_main
        return stats_main(argv[1:])
    if cmd == "learn-face":
        return _learn_face(argv[1:])
    print(__doc__)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
