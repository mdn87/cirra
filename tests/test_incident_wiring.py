from pathlib import Path

import pytest

BASE = Path(__file__).resolve().parents[1] / "examples/systemd/ha"


@pytest.mark.parametrize(
    ("unit", "source", "resolves"),
    [
        ("cirra-health.service", "health", True),
        ("cirra-standby-refresh.service", "standby-refresh", True),
        ("cirra-private-backup.service", "private-backup", True),
        ("cirra-private-backup@.service", "private-backup", False),
    ],
)
def test_managed_wiring(unit, source, resolves):
    dropin = next((BASE / (unit + ".d")).glob("*incident.conf")).read_text()
    assert f"OnFailure=cirra-health-alert@{source}.service" in dropin
    assert "OnSuccess=" not in dropin
    assert "LoadCredential" not in dropin
    if resolves:
        assert "ExecStartPost=-+" in dropin
        if source != "private-backup":
            assert "/usr/bin/timeout -k 3s 15s /usr/bin/systemctl start" in dropin
        assert f"cirra-health-resolve@{source}" in dropin or "backup resolve" in dropin
    else:
        assert "backup success %i" in dropin and "resolve" not in dropin


def test_delivery_isolated_from_producers_and_skips():
    for mode in ("alert", "resolve"):
        unit = (BASE / f"cirra-health-{mode}@.service").read_text()
        assert "OnSuccess=cirra-incident-deliver@%i.service" in unit
        assert "OnFailure=" not in unit
        assert "LoadCredential" not in unit
    delivery = (BASE / "cirra-incident-deliver@.service").read_text()
    assert "LoadCredentialEncrypted=glas-bws-token:" in delivery
    assert "ProtectSystem=strict" in delivery and "User=cirra-ha" in delivery
    assert "Restart=on-failure" in delivery and "OnFailure=" not in delivery
    assert "RestartPreventExitStatus=78" in delivery
    assert "TimeoutStartSec=20min" in delivery
