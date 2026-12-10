import json
import stat
import types

import pytest

from tapo_monitor import drift, twin


def _plan(**overrides):
    values = {"motion_sensitivity": 60, "autotrack_on": True}
    values.update(overrides)
    return types.SimpleNamespace(**values)


def _snapshot(person="on", vehicle="off", motion="60", auto="on", privacy="off",
              motion_enabled=None):
    def available(value):
        return {"state": "available", "value": value}

    return {"schema_version": 1, "groups": {
        "privacy": {"lens_mask": available({"enabled": privacy})},
        "detection": {
            "person": available({"enabled": person}),
            "vehicle": available({"enabled": vehicle}),
            "motion": available({"digital_sensitivity": motion,
                                 **({} if motion_enabled is None else {"enabled": motion_enabled})}),
        },
        "track": {"auto_target": available({"enabled": auto})},
    }}


def test_evaluate_snapshot_matches_controlled_state():
    evaluation = twin.evaluate_snapshot("camera-a", _plan(), _snapshot())

    assert evaluation["drift"]["clean"] is True
    assert twin.alertable_keys(evaluation) == set()


def test_evaluate_snapshot_reports_critical_and_warning_drift():
    evaluation = twin.evaluate_snapshot(
        "camera-a", _plan(), _snapshot(person="off", vehicle="on", auto="off"))

    results = {item["path"]: item for item in twin.alertable_results(evaluation)}
    assert results["detection.person.enabled"]["severity"] == "critical"
    assert results["detection.vehicle.enabled"]["severity"] == "warning"
    assert results["tracking.auto.enabled"]["severity"] == "critical"
    assert len(twin.alertable_keys(evaluation)) == 3


def test_disabled_motion_detection_is_critical_drift():
    evaluation = twin.evaluate_snapshot(
        "camera-a", _plan(), _snapshot(motion_enabled="off"))

    results = {item["path"]: item for item in twin.alertable_results(evaluation)}
    assert results["detection.motion.enabled"]["severity"] == "critical"
    assert len(twin.alertable_keys(evaluation)) == 1


def test_enabled_motion_detection_is_not_drift():
    evaluation = twin.evaluate_snapshot(
        "camera-a", _plan(), _snapshot(motion_enabled="on"))

    assert evaluation["drift"]["clean"] is True


def test_privacy_mode_is_critical_drift():
    # Privacy mode parks the lens: the camera records nothing, detects nothing and
    # refuses every motor call. Two cameras sat like that for nine
    # hours on 2026-08-29 and nothing in the system could say so, because nothing
    # read the setting. Somebody switching it on is legitimate — being unable to
    # tell that they did is not.
    evaluation = twin.evaluate_snapshot("camera-a", _plan(), _snapshot(privacy="on"))

    results = {item["path"]: item for item in twin.alertable_results(evaluation)}
    assert results["privacy.enabled"]["severity"] == "critical"
    assert len(twin.alertable_keys(evaluation)) == 1


def test_privacy_mode_off_is_not_drift():
    evaluation = twin.evaluate_snapshot("camera-a", _plan(), _snapshot(privacy="off"))

    assert evaluation["drift"]["clean"] is True


def test_a_camera_that_cannot_report_privacy_mode_is_not_drift():
    # Older firmware without getPrivacyMode must not be reported as switched off.
    snapshot = _snapshot()
    snapshot["groups"]["privacy"]["lens_mask"] = {
        "state": "unknown", "reason": "missing_method"}

    evaluation = twin.evaluate_snapshot("camera-a", _plan(), snapshot)
    statuses = {item["path"]: item["status"] for item in evaluation["drift"]["results"]}

    assert statuses["privacy.enabled"] == "unsupported"
    assert twin.alertable_keys(evaluation) == set()


def test_unknown_and_missing_probes_do_not_create_drift():
    snapshot = _snapshot()
    snapshot["groups"]["detection"]["person"] = {
        "state": "unknown", "reason": "empty_response"}
    snapshot["groups"]["track"]["auto_target"] = {
        "state": "unknown", "reason": "missing_method"}

    evaluation = twin.evaluate_snapshot("camera-a", _plan(), snapshot)
    statuses = {item["path"]: item["status"] for item in evaluation["drift"]["results"]}

    assert statuses["detection.person.enabled"] == "unknown"
    assert statuses["tracking.auto.enabled"] == "unsupported"
    assert twin.alertable_keys(evaluation) == set()


@pytest.mark.parametrize("firmware,error,status", [
    ("1.3.2 Build 260820 Rel.65461n", {"error_code": -40101}, "unsupported"),
    ("1.3.3", {"error_code": -40101}, "unknown"),
    ("1.3.2 Build 260820 Rel.65461n", {"error_type": "TimeoutError"}, "unknown"),
    ("1.3.2 Build 260820 Rel.65461n", {"error_code": -40401}, "unknown"),
])
def test_vehicle_probe_preserves_unsupported_or_unknown_semantics(firmware, error, status):
    snapshot = _snapshot()
    snapshot["groups"]["basic"] = {"info": {"state": "available", "value": {
        "device_info": {"basic_info": {
            "device_model": "C216", "hw_version": "1.0", "sw_version": firmware,
        }},
    }}}
    snapshot["groups"]["detection"]["vehicle"] = {"state": "error", **error}
    evaluation = twin.evaluate_snapshot("camera-a", _plan(), snapshot)
    result = next(item for item in evaluation["drift"]["results"]
                  if item["path"] == "detection.vehicle.enabled")
    assert result["status"] == status
    assert result["expected"] is False
    assert evaluation["actual"]["detection.vehicle.enabled"] == status
    # A future positive detection goal must remain visible as unmet/unverified too.
    report = drift.evaluate_drift(
        {"detection.vehicle.enabled": True},
        {"detection.vehicle.enabled": twin._probe_value(snapshot, "detection", "vehicle")},
    )
    assert report.results[0].status == status
    assert report.results[0].expected is True


def test_state_round_trip_is_private_and_redacted(tmp_path):
    path = tmp_path / "state" / "twin.json"
    cameras = {"camera-a": {
        "captured_at": 100,
        "snapshot": {"device_id": "private", "status": "ok"},
        "health": drift.aggregate_health({"network": "ok"}).to_dict(),
    }}

    assert twin.save_state(str(path), cameras) is True
    restored = twin.load_state(str(path))

    assert restored["camera-a"]["snapshot"]["device_id"] == "<redacted>"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    json.dumps(restored, allow_nan=False)


def test_default_state_path_honors_override_and_xdg():
    assert twin.default_state_path({"TAPO_TWIN_STATE_FILE": "/tmp/twin.json"}) == (
        "/tmp/twin.json")
    assert twin.default_state_path({"XDG_STATE_HOME": "/tmp/state"}) == (
        "/tmp/state/tapo-monitor/twin.json")


def test_transitions_records_a_health_status_change():
    previous = {"health": {"status": "ok"}, "drift": {"results": []}}
    current = {"health": {"status": "degraded"}, "drift": {"results": []}}
    changes = twin.transitions(previous, current, at=100.0)
    assert changes == ({"at": 100.0, "kind": "health", "from": "ok", "to": "degraded"},)


def test_transitions_is_silent_when_nothing_changed():
    entry = {"health": {"status": "ok"}, "drift": {"results": []}}
    assert twin.transitions(entry, entry, at=1.0) == ()


def test_transitions_records_drift_opening_and_clearing():
    drifted = {"health": {"status": "ok"}, "drift": {"results": [
        {"key": "drift:abc", "path": "tracking.auto.enabled", "alertable": True}]}}
    clean = {"health": {"status": "ok"}, "drift": {"results": [
        {"key": "drift:abc", "path": "tracking.auto.enabled", "alertable": False}]}}
    opened = twin.transitions(clean, drifted, at=5.0)
    assert opened == ({"at": 5.0, "kind": "drift", "event": "opened",
                       "path": "tracking.auto.enabled"},)
    cleared = twin.transitions(drifted, clean, at=6.0)
    assert cleared == ({"at": 6.0, "kind": "drift", "event": "cleared",
                        "path": "tracking.auto.enabled"},)


def test_transitions_treats_a_first_observation_as_no_history():
    current = {"health": {"status": "degraded"}, "drift": {"results": []}}
    assert twin.transitions(None, current, at=1.0) == ()


def test_extend_history_keeps_the_newest_entries_within_the_limit():
    history = [{"at": float(i), "kind": "health", "from": "ok", "to": "degraded"}
               for i in range(twin.HISTORY_LIMIT)]
    extended = twin.extend_history(history, [{"at": 999.0, "kind": "health",
                                              "from": "degraded", "to": "ok"}])
    assert len(extended) == twin.HISTORY_LIMIT
    assert extended[-1]["at"] == 999.0
    assert extended[0]["at"] == 1.0          # the oldest entry was dropped


def test_fleet_entry_carries_and_extends_the_previous_history():
    previous = {"health": {"status": "ok"}, "drift": {"results": []},
                "history": [{"at": 1.0, "kind": "health", "from": "unknown", "to": "ok"}]}
    entry = twin.fleet_entry(
        captured_at=2.0, snapshot={}, health={"status": "degraded"},
        evaluation={"desired": {}, "actual": {}, "drift": {"results": []}},
        previous=previous,
    )
    assert [item["at"] for item in entry["history"]] == [1.0, 2.0]
    assert entry["history"][-1] == {"at": 2.0, "kind": "health",
                                    "from": "ok", "to": "degraded"}


def test_cameras_in_privacy_reports_only_a_confirmed_parked_lens():
    # The control pass uses this to stop sending motor calls a parked lens will refuse,
    # so only a switch the twin actually read may count. "unknown" is what a camera the
    # probe never reached looks like, and treating that as privacy would silently stop
    # repairing the aim of a camera that is merely unreachable.
    fleet = {
        "yard": {"actual": {"privacy.enabled": True}},
        "gate": {"actual": {"privacy.enabled": False}},
        "lane": {"actual": {"privacy.enabled": "unknown"}},
        "shed": {"actual": {"privacy.enabled": "unsupported"}},
        "barn": {},
    }
    assert twin.cameras_in_privacy(fleet) == {"yard"}


def test_cameras_in_privacy_survives_a_missing_or_broken_fleet():
    assert twin.cameras_in_privacy(None) == set()
    assert twin.cameras_in_privacy({"yard": "not-a-mapping"}) == set()


def test_clock_synchronized_within_tolerance_is_clean():
    snapshot = _snapshot()
    snapshot["groups"]["basic"] = {"clock_correction": {"state": "available", "value": 2.1}}
    evaluation = twin.evaluate_snapshot("camera-a", _plan(), snapshot)
    assert evaluation["drift"]["clean"] is True
    assert evaluation["actual"]["clock.synchronized"] is True


def test_clock_skew_exceeding_tolerance_reports_warning_drift():
    snapshot = _snapshot()
    snapshot["groups"]["basic"] = {"clock_correction": {"state": "available", "value": 14.5}}
    evaluation = twin.evaluate_snapshot("camera-a", _plan(), snapshot)
    assert evaluation["drift"]["clean"] is False
    assert evaluation["actual"]["clock.synchronized"] is False
    results = {item["path"]: item for item in twin.alertable_results(evaluation)}
    assert "clock.synchronized" in results
    assert results["clock.synchronized"]["severity"] == "warning"


def test_tamper_detection_drift_reports_critical():
    snapshot = _snapshot()
    snapshot["groups"]["detection"]["tamper"] = {"state": "available", "value": {"enabled": "off"}}
    plan = _plan(tamper_detection=True)
    evaluation = twin.evaluate_snapshot("camera-a", plan, snapshot)
    assert evaluation["drift"]["clean"] is False
    results = {item["path"]: item for item in twin.alertable_results(evaluation)}
    assert "detection.tamper.enabled" in results
    assert results["detection.tamper.enabled"]["severity"] == "critical"
    assert results["detection.tamper.enabled"]["actual"] is False


def test_ldc_drift_reports_warning():
    snapshot = _snapshot()
    snapshot["groups"]["video"] = {"ldc": {"state": "available", "value": False}}
    plan = _plan(ldc=True)
    evaluation = twin.evaluate_snapshot("camera-a", plan, snapshot)
    assert evaluation["drift"]["clean"] is False
    results = {item["path"]: item for item in twin.alertable_results(evaluation)}
    assert "video.ldc.enabled" in results
    assert results["video.ldc.enabled"]["severity"] == "warning"
    assert results["video.ldc.enabled"]["actual"] is False


def test_smarttrack_pet_drift_reports_warning():
    snapshot = _snapshot()
    snapshot["groups"]["track"]["smart_config"] = {
        "state": "available",
        "value": {"smart_track_info": {"people_enabled": "on", "pet_enabled": "on"}},
    }
    plan = _plan(smarttrack=("people",))
    evaluation = twin.evaluate_snapshot("camera-a", plan, snapshot)
    assert evaluation["drift"]["clean"] is False
    results = {item["path"]: item for item in twin.alertable_results(evaluation)}
    assert "tracking.smart.pet_enabled" in results
    assert results["tracking.smart.pet_enabled"]["severity"] == "warning"
    assert results["tracking.smart.pet_enabled"]["actual"] is True


def test_whitelamp_force_time_drift_reports_warning():
    snapshot = _snapshot()
    snapshot["groups"]["light"] = {
        "whitelamp_config": {"state": "available", "value": {"wtl_force_time": "300"}},
    }
    plan = _plan(whitelamp_force_time=60)
    evaluation = twin.evaluate_snapshot("camera-a", plan, snapshot)
    assert evaluation["drift"]["clean"] is False
    results = {item["path"]: item for item in twin.alertable_results(evaluation)}
    assert "light.whitelamp.force_time" in results
    assert results["light.whitelamp.force_time"]["severity"] == "warning"
    assert results["light.whitelamp.force_time"]["actual"] == 300
    assert results["light.whitelamp.force_time"]["expected"] == 60
    assert evaluation["desired"]["light.whitelamp.force_time"] == 60



# -- night-vision mode drift and lamp state changes -------------------------------------

def _light_snapshot(mode=None, lamp=None, rest=0):
    groups = {"light": {}}
    if mode is not None:
        groups["light"]["night_vision_mode"] = {
            "state": "available",
            "value": {"image": {"switch": {"night_vision_mode": mode}}}}
    if lamp is not None:
        groups["light"]["whitelamp_status"] = {
            "state": "available", "value": {"status": lamp, "rest_time": rest}}
    return {"schema_version": 1, "groups": groups}


def _nv_results(plan, snapshot):
    evaluation = twin.evaluate_snapshot("camera-a", plan, snapshot)
    return evaluation, {i["path"]: i for i in evaluation["drift"]["results"]}


def test_night_vision_mode_drift_is_a_warning():
    plan = _plan(night_vision_expect="inf_night_vision")
    evaluation, results = _nv_results(plan, _light_snapshot(mode="md_night_vision"))
    item = results["light.night_vision.mode"]
    assert item["severity"] == "warning"
    assert item["expected"] == "inf_night_vision"
    assert item["actual"] == "md_night_vision"
    assert "light.night_vision.mode" in {i["path"] for i in twin.alertable_results(evaluation)}


def test_night_vision_mode_matching_is_clean():
    plan = _plan(night_vision_expect="inf_night_vision")
    evaluation, results = _nv_results(plan, _light_snapshot(mode="inf_night_vision"))
    assert results["light.night_vision.mode"]["status"] != "drift"
    assert twin.alertable_keys(evaluation) == set()


@pytest.mark.parametrize("value", [
    None, {}, {"image": {}}, {"image": {"switch": {}}},
    {"image": {"switch": {"night_vision_mode": ""}}},
    {"image": {"switch": {"night_vision_mode": 3}}},
    {"1": {"night_vision_mode": "md_night_vision"}},
])
def test_night_vision_mode_empty_or_unreadable_is_unknown_not_drift(value):
    snapshot = {"schema_version": 1, "groups": {"light": {"night_vision_mode": {
        "state": "available", "value": value}}}}
    evaluation, results = _nv_results(
        _plan(night_vision_expect="inf_night_vision"), snapshot)
    assert twin.alertable_keys(evaluation) == set()
    assert results["light.night_vision.mode"]["status"] == "unknown"


def test_night_vision_mode_missing_probe_is_not_drift():
    evaluation, _ = _nv_results(_plan(night_vision_expect="inf_night_vision"),
                                {"schema_version": 1, "groups": {}})
    assert twin.alertable_keys(evaluation) == set()


def test_night_vision_mode_not_checked_without_an_expectation():
    plan = _plan()
    evaluation, results = _nv_results(plan, _light_snapshot(mode="md_night_vision"))
    assert "light.night_vision.mode" not in results
    assert "light.night_vision.mode" not in evaluation["desired"]


def test_night_vision_mode_reads_flat_dual_lens_answer():
    snapshot = {"schema_version": 1, "groups": {"light": {"night_vision_mode": {
        "state": "available",
        "value": {"night_vision_mode": "wtl_night_vision", "wtl_intensity_level": "80"}}}}}
    _, results = _nv_results(_plan(night_vision_expect="inf_night_vision"), snapshot)
    assert results["light.night_vision.mode"]["actual"] == "wtl_night_vision"


def _entry(snapshot):
    return {"snapshot": snapshot}


def test_state_changes_report_only_transitions():
    before = _entry(_light_snapshot(mode="inf_night_vision", lamp=0))
    same = _entry(_light_snapshot(mode="inf_night_vision", lamp=0))
    assert twin.state_changes(before, same, at=10) == ()
    after = _entry(_light_snapshot(mode="md_night_vision", lamp=1, rest=58))
    changes = {c["key"]: c for c in twin.state_changes(before, after, at=10)}
    assert changes["night_vision_mode"]["from"] == "inf_night_vision"
    assert changes["night_vision_mode"]["to"] == "md_night_vision"
    assert changes["whitelamp_status"]["from"] == 0
    assert changes["whitelamp_status"]["to"] == 1
    # rest_time rides along with the lamp transition, it is never a trigger by itself.
    assert changes["whitelamp_status"]["rest_time"] == 58
    assert changes["night_vision_mode"]["at"] == 10.0


def test_state_changes_ignore_rest_time_countdown():
    lit = _entry(_light_snapshot(lamp=1, rest=50))
    later = _entry(_light_snapshot(lamp=1, rest=20))
    assert twin.state_changes(lit, later, at=1) == ()


def test_state_changes_need_two_known_values():
    known = _entry(_light_snapshot(mode="inf_night_vision", lamp=0))
    unreadable = _entry({"schema_version": 1, "groups": {"light": {
        "night_vision_mode": {"state": "unknown", "reason": "empty_response"},
        "whitelamp_status": {"state": "unknown", "reason": "empty_response"}}}})
    assert twin.state_changes(known, unreadable, at=1) == ()
    assert twin.state_changes(unreadable, known, at=1) == ()
    assert twin.state_changes(None, known, at=1) == ()


def test_state_changes_do_not_touch_history_transitions():
    before = {**_entry(_light_snapshot(lamp=0)), "health": {"status": "ok"}}
    after = {**_entry(_light_snapshot(lamp=1)), "health": {"status": "ok"}}
    assert twin.transitions(before, after, at=1) == ()
