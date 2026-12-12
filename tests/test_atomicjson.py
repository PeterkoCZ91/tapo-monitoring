import json
import logging
import os
import stat

from tapo_monitor.atomicjson import write_json_atomic


def test_writes_private_file_and_leaves_no_temp(tmp_path):
    path = tmp_path / "sub" / "state.json"
    assert write_json_atomic(path, lambda: {"a": 1}, prefix=".t-", newline=True, sort_keys=True)
    assert json.loads(path.read_text()) == {"a": 1}
    assert path.read_text().endswith("\n")
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert [p.name for p in path.parent.iterdir()] == ["state.json"]


def test_failed_build_keeps_the_old_file_and_logs(tmp_path, caplog):
    path = tmp_path / "state.json"
    path.write_text('{"old": true}')

    def boom():
        raise ValueError("nope")

    with caplog.at_level(logging.WARNING):
        ok = write_json_atomic(path, boom, prefix=".t-", logger=logging.getLogger("t"),
                               failure="save failed")
    assert ok is False
    assert json.loads(path.read_text()) == {"old": True}
    assert "save failed: nope" in caplog.text
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]
