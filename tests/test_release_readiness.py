import json

import pytest

from cirra import release_readiness as ready


@pytest.mark.parametrize("code", [ready.BINDINGS_OK, "blocked/routing", "check-error/transport"])
def test_only_unchanged_success_is_quiet(tmp_path, monkeypatch, capsys, code):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ready, "schedule_workspace", lambda thread: tmp_path.resolve())
    monkeypatch.setattr(ready, "remote_probe", lambda: code)
    for run in ("first", "second"):
        monkeypatch.setenv("CODEX_THREAD_ID", run)
        assert ready.main([]) == 0
        output = capsys.readouterr().out.strip()
        if run == "second" and code == ready.BINDINGS_OK:
            assert output == ready.QUIET
        else:
            status = json.loads(output)
            assert status["current"] == code
            assert status["changed"] is (run == "first")


def test_readiness_changes_only_on_evidence(tmp_path):
    path = tmp_path / "status.json"
    calls = []

    def cycle(code, work=""):
        def probe():
            calls.append(1)
            return code

        return ready.evaluate(path, probe, work)

    result = cycle(ready.BINDINGS_OK)
    assert result["changed"] and result["previous"] == ready.LEGACY
    assert result["current"] == "bindings-ok/dispatch-unverified"
    assert not cycle(ready.BINDINGS_OK)["changed"]
    assert cycle("blocked/routing")["changed"]
    assert not cycle("blocked/routing")["changed"]
    assert cycle("blocked/bindings")["changed"]
    assert cycle(ready.BINDINGS_OK)["changed"]
    assert cycle("check-error/transport")["changed"]
    assert not cycle("check-error/transport")["changed"]
    assert cycle(ready.BINDINGS_OK)["changed"]
    assert cycle(ready.BINDINGS_OK, "completed/123abcd")["changed"]
    assert not cycle(ready.BINDINGS_OK, "completed/123abcd")["changed"]
    path.write_text("{broken")
    assert cycle(ready.BINDINGS_OK)["changed"]
    assert not cycle(ready.BINDINGS_OK)["changed"]
    assert len(calls) == 13


def test_native_probe_is_fixed_and_read_only():
    cmd = ready.native_command()
    assert cmd[:5] == ["systemd-run", "--quiet", "--collect", "--wait", "--pipe"]
    assert "ReadOnlyPaths=/srv/lugos/state/cirra-ha" in cmd
    assert "ProtectSystem=strict" in cmd
    assert "Environment=GLAS_DB=/tmp/cirra-preflight-metadata.sqlite3" in cmd
    assert not any("ReadWritePaths=" in arg or "dispatch" in arg for arg in cmd)
    assert cmd[-1] == "/srv/lugos/services/cirra/ha-launch/worker.check.json"


def test_same_thread_finishing_work_keeps_original_credential_transition(tmp_path):
    path = tmp_path / "checkpoint"
    ready.evaluate(path, lambda: ready.BINDINGS_OK, thread="scheduled-1")
    done = ready.evaluate(path, lambda: ready.BINDINGS_OK, "completed/123abc", thread="scheduled-1")
    assert done["previous"] == ready.LEGACY and done["previous_work"] == ""
    following = ready.evaluate(path, lambda: ready.BINDINGS_OK, thread="scheduled-2")
    assert not following["changed"] and following["previous_work"] == "completed/123abc"
