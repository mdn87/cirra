"""Exercise HA file switches and rollback against disposable native filesystem state."""

import base64
import hashlib
import io
import json
import runpy
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

DEPLOY = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/deploy-ha.py"))


@pytest.mark.parametrize("legacy", [False, True])
def test_switch_can_resume_workers_when_admission_is_full(monkeypatch, legacy):
    import urllib.error
    import urllib.request
    from contextlib import nullcontext

    seen = []

    def get(url, timeout):
        seen.append(url)
        assert timeout == 3
        if legacy and url.endswith("/startupz"):
            raise urllib.error.HTTPError(url, 404, "unknown", {}, io.BytesIO())
        return nullcontext(SimpleNamespace(status=200))

    monkeypatch.setattr(urllib.request, "urlopen", get)
    DEPLOY["Controller"](SimpleNamespace(mac=False)).ready()
    assert seen == ["http://127.0.0.1:18796/startupz"] + (
        ["http://127.0.0.1:18796/healthz"] if legacy else []
    ) + ["http://127.0.0.1:8797/healthz"]


@pytest.mark.parametrize(
    "state,busy",
    [
        ("active", True),
        ("activating", True),
        ("deactivating", True),
        ("reloading", True),
        ("maintenance", True),
        ("inactive", False),
        ("failed", False),
    ],
)
def test_transitional_systemd_states_are_not_a_paused_worker(monkeypatch, state, busy):
    controller = DEPLOY["Controller"](SimpleNamespace(mac=False))
    monkeypatch.setitem(
        controller.active.__globals__,
        "run",
        lambda *args, **kwargs: f"LoadState=loaded\nActiveState={state}\n".encode(),
    )
    assert controller.active("worker") is busy


@pytest.mark.parametrize(
    "properties",
    [b"LoadState=not-found\nActiveState=inactive\n", b"LoadState=loaded\nActiveState=unknown\n"],
)
def test_unknown_systemd_state_cannot_authorize_a_switch(monkeypatch, properties):
    controller = DEPLOY["Controller"](SimpleNamespace(mac=False))
    monkeypatch.setitem(controller.active.__globals__, "run", lambda *args, **kwargs: properties)
    with pytest.raises(ValueError, match="establish"):
        controller.active("worker")


@pytest.mark.parametrize("failure", [None, "stop", "activation"])
def test_ingress_rejoins_after_origin_switch_or_failure(monkeypatch, failure):
    control = DEPLOY["Controller"](SimpleNamespace(mac=False))
    evidence = {"ready": True, "tunnel_id": "3f9f067c-c96f-4e4a-b25c-e3da3ba86ab2"}
    calls = []
    monkeypatch.setattr(control, "ingress", lambda: evidence)
    monkeypatch.setattr(control, "ready", lambda: calls.append("ready"))

    def connector(start):
        calls.append("start" if start else "stop")
        if not start and failure == "stop":
            raise RuntimeError("stop failed after disconnect")

    monkeypatch.setattr(control, "connector", connector)

    def switch():
        with control.origin_drained(evidence):
            calls.append("activate")
            if failure == "activation":
                raise RuntimeError("activation failed")

    if failure:
        with pytest.raises(RuntimeError, match=failure):
            switch()
    else:
        switch()
    assert calls == (
        ["stop", "ready", "start"] if failure == "stop" else ["stop", "activate", "ready", "start"]
    )


def test_failed_origin_does_not_rejoin_the_tunnel(monkeypatch):
    control = DEPLOY["Controller"](SimpleNamespace(mac=False))
    evidence = {"ready": True, "tunnel_id": "same"}
    calls = []
    monkeypatch.setattr(control, "ingress", lambda: evidence)
    monkeypatch.setattr(control, "connector", calls.append)

    def unavailable():
        raise RuntimeError("origin did not recover")

    monkeypatch.setattr(control, "ready", unavailable)
    with pytest.raises(RuntimeError, match="origin did not recover"):
        with control.origin_drained(evidence):
            pass
    assert calls == [False]


@pytest.mark.parametrize(
    "peer", [None, {"ready": False, "tunnel_id": "same"}, {"ready": True, "tunnel_id": "other"}]
)
def test_ingress_drain_refuses_an_unverified_or_different_peer(monkeypatch, peer):
    control = DEPLOY["Controller"](SimpleNamespace(mac=False))
    monkeypatch.setattr(control, "ingress", lambda: {"ready": True, "tunnel_id": "same"})
    monkeypatch.setattr(control, "connector", lambda start: pytest.fail("connector was changed"))
    with pytest.raises(ValueError, match="same tunnel"):
        with control.origin_drained(peer):
            pytest.fail("origin was changed")


def test_unconfigured_ingress_needs_no_connector_action(monkeypatch, tmp_path):
    control = DEPLOY["Controller"](SimpleNamespace(mac=False, units=tmp_path))
    monkeypatch.setattr(control, "connector", lambda start: pytest.fail("connector was changed"))
    with control.origin_drained(None):
        pass


def test_ingress_evidence_checks_ready_connection_and_identity(monkeypatch, tmp_path):
    control = DEPLOY["Controller"](SimpleNamespace(mac=False, units=tmp_path))
    (tmp_path / "cirra-cloudflared.service").write_text("dedicated unit")
    payload = {
        "tunnelID": "3f9f067c-c96f-4e4a-b25c-e3da3ba86ab2",
        "connections": [{"isConnected": True}],
    }

    class Response(io.BytesIO):
        status = 200

    monkeypatch.setattr(
        "urllib.request.urlopen", lambda *args, **kwargs: Response(json.dumps(payload).encode())
    )
    assert control.ingress() == {"ready": True, "tunnel_id": payload["tunnelID"]}
    payload["connections"][0]["isConnected"] = False
    assert control.ingress()["ready"] is False
    payload["tunnelID"] = "invalid"
    assert control.ingress() == {"ready": False, "tunnel_id": None}


class Controller:
    def __init__(self):
        self.running = False
        self.restarts = 0
        self.fail = False

    def active(self, role):
        return self.running

    def restart_receivers(self):
        self.restarts += 1

    def ready(self):
        if self.fail and self.restarts == 1:
            raise RuntimeError("candidate cannot start")


@pytest.fixture
def installation(tmp_path):
    if sys.platform == "win32":
        pytest.skip("native symlink deployment runs on Linux and macOS")
    old, new = (tmp_path / name for name in ("old", "new"))
    old.mkdir()
    new.mkdir()
    config = tmp_path / "service.yaml"
    config.write_bytes(b"original config")
    wrapper = tmp_path / "wrapper.py"
    wrapper.write_text(f'RELEASE = Path("{old}")\n')
    p = SimpleNamespace(
        host="isolated",
        config=config,
        wrapper=wrapper,
        current=tmp_path / "current",
        journals=tmp_path / "journals",
    )
    files = {config: b"new config", wrapper: b"new wrapper", tmp_path / "intake.yaml": b"baseline"}
    checked = []

    def check(profile, release):
        checked.append(release)
        return {"state_version": "unchanged"}

    return p, old, new, files, Controller(), checked, check


def test_switch_and_rollback_preserve_config_and_retain_new_files(installation):
    p, old, new, files, control, checked, check = installation
    result = DEPLOY["activate"](p, new, files, control, peer_healthy=True, check=check)
    assert p.current.resolve() == new
    assert p.config.read_bytes() == b"new config"
    journal = p.journals / result["transaction"] / "transaction.json"
    assert json.loads(journal.read_bytes())["phase"] == "verified"
    DEPLOY["restore"](p, journal, control, check=check)
    assert p.config.read_bytes() == b"original config"
    assert not p.current.exists()
    assert (journal.parent / "retained-new-file-2").read_bytes() == b"baseline"
    assert checked == [new, old, old]
    assert control.restarts == 2


def test_failed_readiness_automatically_restores_previous_runtime(installation):
    p, old, new, files, control, checked, check = installation
    p.current.symlink_to(old, target_is_directory=True)
    control.fail = True
    with pytest.raises(RuntimeError, match="candidate cannot start"):
        DEPLOY["activate"](p, new, files, control, peer_healthy=True, check=check)
    assert p.current.resolve() == old
    assert p.config.read_bytes() == b"original config"
    assert control.restarts == 2
    journal = next(p.journals.glob("*/transaction.json"))
    assert json.loads(journal.read_bytes())["phase"] == "rolled_back"


@pytest.mark.parametrize("cause", ["peer", "worker", "schema", "unfinished"])
def test_activation_refuses_missing_safety_evidence_before_mutation(installation, cause):
    p, old, new, files, control, checked, check = installation
    control.running = cause == "worker"
    if cause == "schema":

        def check(*args):
            raise ValueError("incompatible schema")

    if cause == "unfinished":
        path = p.journals / "earlier" / "transaction.json"
        path.parent.mkdir(parents=True)
        path.write_text('{"phase":"applied"}')
    with pytest.raises(ValueError):
        DEPLOY["activate"](p, new, files, control, peer_healthy=cause != "peer", check=check)
    assert p.config.read_bytes() == b"original config"
    assert not p.current.exists()
    assert control.restarts == 0


def test_rollback_refuses_newer_state_without_touching_runtime(installation):
    p, old, new, files, control, checked, check = installation
    result = DEPLOY["activate"](p, new, files, control, peer_healthy=True, check=check)

    def incompatible(*args):
        raise ValueError("queue format exceeds release format")

    with pytest.raises(ValueError, match="queue format"):
        DEPLOY["restore"](
            p, p.journals / result["transaction"] / "transaction.json", control, check=incompatible
        )
    assert p.current.resolve() == new
    assert p.config.read_bytes() == b"new config"
    assert control.restarts == 1


def test_rollback_requires_latest_active_transaction_and_refuses_replay(installation):
    p, old, new, files, control, checked, check = installation
    first = DEPLOY["activate"](p, new, files, control, peer_healthy=True, check=check)
    third = new.with_name("third")
    third.mkdir()
    second = DEPLOY["activate"](p, third, files, control, peer_healthy=True, check=check)
    older = p.journals / first["transaction"] / "transaction.json"
    latest = p.journals / second["transaction"] / "transaction.json"
    with pytest.raises(ValueError, match="latest active"):
        DEPLOY["restore"](p, older, control, check=check)
    assert p.current.resolve() == third
    DEPLOY["restore"](p, latest, control, check=check)
    with pytest.raises(ValueError, match="not available"):
        DEPLOY["restore"](p, latest, control, check=check)
    assert p.current.resolve() == new
    DEPLOY["restore"](p, older, control, check=check)
    assert not p.current.exists()


def test_stage_rejects_archive_escape(tmp_path):
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as bundle:
        info = tarfile.TarInfo("../escape")
        info.size = 4
        bundle.addfile(info, io.BytesIO(b"nope"))
    raw = archive.getvalue()
    p = SimpleNamespace(releases=tmp_path, mac=False)
    with pytest.raises(ValueError, match="escaping path"):
        DEPLOY["stage"](p, "a" * 40, base64.b64encode(raw), hashlib.sha256(raw).hexdigest())
    assert not (tmp_path / "escape").exists()


@pytest.mark.parametrize("mismatch", [None, "invocation", "group", "command", "pid"])
def test_worker_drain_checks_native_process_identity(tmp_path, mismatch):
    folder = tmp_path / "123"
    folder.mkdir()
    group = "/system.slice/cirra-ha-worker.service"
    (folder / "cgroup").write_text("0::" + ("/other" if mismatch == "group" else group))
    command = b"python\0-m\0cirra\0worker\0--state-dir\0/state\0"
    (folder / "cmdline").write_bytes(b"unrelated\0" if mismatch == "command" else command)
    status = {
        "pid": "123" if mismatch == "pid" else 123,
        "invocation_id": "stale" if mismatch == "invocation" else "current",
    }
    properties = {"InvocationID": "current", "ControlGroup": group}
    if mismatch:
        with pytest.raises(ValueError):
            DEPLOY["verify_worker_pid"](status, properties, tmp_path)
    else:
        assert DEPLOY["verify_worker_pid"](status, properties, tmp_path) == 123


def test_all_maintenance_timers_are_resumed_after_one_start_fails(monkeypatch):
    control = DEPLOY["Controller"](SimpleNamespace(mac=False))
    namespace = control.maintenance_paused.__wrapped__.__globals__
    calls = []

    def run(command, *args, **kwargs):
        calls.append(command)
        if command == ["systemctl", "start", "cirra-private-backup.timer"]:
            raise RuntimeError("timer start failed")
        return b""

    monkeypatch.setitem(namespace, "run", run)
    monkeypatch.setattr(
        namespace["subprocess"], "run", lambda *args, **kwargs: SimpleNamespace(returncode=0)
    )
    with pytest.raises(RuntimeError, match="cirra-private-backup"):
        with control.maintenance_paused():
            pass
    assert [call for call in calls if call[1] == "start"] == [
        ["systemctl", "start", name + ".timer"]
        for name in ("cirra-private-backup", "cirra-standby-refresh", "cirra-health")
    ]


def test_optional_health_and_auth_files_join_deployment_journal(tmp_path):
    p = SimpleNamespace(
        mac=False, root=tmp_path, units=tmp_path / "units", wrapper=tmp_path / "run"
    )
    health = p.units / "cirra-health.service.d/zzz-kuma-push.conf"
    auth = p.units / "cirra-audit-reads.service.d/95-reader-auth.conf"
    for path in (health, auth):
        path.parent.mkdir(parents=True)
        path.write_text("managed optional integration")
    assert {health, auth} <= set(DEPLOY["deployment_paths"](p))
