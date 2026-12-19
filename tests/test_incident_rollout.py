import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "installer", ROOT / "scripts/install-incident-wiring.py"
)
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)


def test_overlay_preserves_unrelated_configuration(tmp_path, monkeypatch):
    root = tmp_path / "host"
    original = (
        b'#!/bin/bash\n    /usr/bin/systemctl start "cirra-private-backup@$version.service"\n'
    )

    def write(p, data):
        path = root / p
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    write(installer.LIB / "managed-linux-state.sh", original)
    for mode, name in (("alert", "cirra-health"), ("resolve", "cirra-health-resolve")):
        write(
            installer.GLAS / (name + ".json"),
            json.dumps(
                {
                    "home": "/srv/lugos/state/glas/" + name,
                    "manifest": "/" + (installer.GLAS / (name + ".manifest.json")).as_posix(),
                    "command": [
                        "/srv/lugos/services/cirra/ha-current/.venv/bin/python",
                        "-m",
                        "cirra.health_notify",
                        mode,
                        "/srv/lugos/state/glas/cirra-health/health-alert.pending",
                    ],
                }
            ).encode(),
        )
        write(
            installer.UNITS / f"cirra-health-{mode}.service.d/70-event-route.conf",
            b"[Service]\nEnvironment=LUGOS_EVENT_HOST=127.0.0.1\n",
        )
    base = installer.UNITS / "cirra-health.service"
    write(
        base,
        b"[Unit]\nOnFailure=other.service\nOnFailure=cirra-health-alert.service\n"
        b"OnSuccess=cirra-health-resolve.service\n[Service]\nExecStart=/usr/bin/true\n",
    )
    result = installer.plan(root)
    assert b"OnFailure=other.service" in result[base] and b"cirra-health-" not in result[base]
    assert b"CIRRA_BACKUP_OBSERVER" in result[installer.LIB / "managed-linux-state.sh"]
    assert all(b"LUGOS_EVENT_AUTH_TOKEN=" not in data for data in result.values())
    for item, data in result.items():
        write(item, data)
    assert installer.plan(root) == result
    monkeypatch.setattr(sys, "argv", [installer.__file__, "--check", "--root", str(root)])
    installer.main()
    delivery = installer.UNITS / "cirra-incident-deliver@.service"
    write(delivery, b"stale definition")
    with pytest.raises(SystemExit) as drift:
        installer.main()
    assert drift.value.code == 1
    assert (root / delivery).read_bytes() == b"stale definition"
    cli = root / installer.BUNDLE
    # Run the exact isolated Python bundle without touching systemd or any network transport.
    got = subprocess.run(
        [sys.executable, "-I", "-B", str(cli), "alert", "unknown"], capture_output=True, check=False
    )
    assert got.returncode == 2 and b"Traceback" not in got.stderr


def test_verification_reload_and_restore_are_bounded(monkeypatch, tmp_path):
    commands = []

    def run(cmd, **kwargs):
        assert 0 < kwargs["timeout"] <= 120
        commands.append(cmd[0])

    monkeypatch.setattr(installer.subprocess, "run", run)
    installer.verify_and_reload(Path("/"))
    (tmp_path / "files.json").write_text("{}")
    installer.restore(Path("/"), tmp_path)
    assert commands == ["systemd-analyze", "systemctl", "systemctl"]
