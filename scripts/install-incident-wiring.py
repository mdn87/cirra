"""Build or stage the managed Cirra incident overlay. Applying is explicit and restart-free."""

import argparse
import io
import json
import os
import re
import subprocess
import tempfile
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
UNITS = Path("etc/systemd/system")
GLAS = Path("srv/lugos/runtimes/glas/config")
LIB = Path("usr/local/libexec/cirra-ha")
BUNDLE = LIB / "incident.pyz"
PRODUCERS = (
    "cirra-health.service",
    "cirra-standby-refresh.service",
    "cirra-private-backup.service",
    "cirra-private-backup@.service",
)
TEMPLATES = (
    "cirra-health-alert@.service",
    "cirra-health-resolve@.service",
    "cirra-incident-deliver@.service",
)
MODULES = (
    "__init__",
    "domain",
    "locking",
    "incident_state",
    "incidents",
    "health_notify",
    "backup_observation",
    "release_readiness",
)


def old_wiring_paths():
    return [
        UNITS / PRODUCERS[0],
        UNITS / (PRODUCERS[0] + ".d") / "alert.conf",
        *(UNITS / (n + ".d") / "95-health-alert.conf" for n in PRODUCERS[1:]),
    ]


def bundle():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        files = [("__main__.py", REPO / "scripts/incident-entry.py")]
        files += [(f"cirra/{m}.py", REPO / f"src/cirra/{m}.py") for m in MODULES]
        for name, path in files:
            info = zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0))
            archive.writestr(
                info, path.read_bytes().replace(b"\r\n", b"\n"), compress_type=zipfile.ZIP_DEFLATED
            )
    return buf.getvalue()


def plan(root):
    files = {BUNDLE: bundle()}
    managed = REPO / "examples/systemd/ha"
    for name in TEMPLATES:
        files[UNITS / name] = (managed / name).read_bytes()
    for name in PRODUCERS:
        relative = Path(name + ".d") / "zzzzz-incident.conf"
        files[UNITS / relative] = (managed / relative).read_bytes()
    # systemd dependencies are cumulative. Remove only the two obsolete edges at their origins.
    obsolete = {"OnFailure=cirra-health-alert.service", "OnSuccess=cirra-health-resolve.service"}
    for relative in old_wiring_paths():
        old = root / relative
        if old.is_file():
            files[relative] = "".join(
                line
                for line in old.read_text().splitlines(keepends=True)
                if line.strip() not in obsolete
            ).encode()
    route_name = "70-event-route.conf"
    route = (root / UNITS / "cirra-health-alert.service.d" / route_name).read_bytes()
    lines = {
        line.strip()
        for line in route.decode().splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    if (
        not lines
        or "[Service]" not in lines
        or not all(
            line == "[Service]"
            or re.fullmatch(r"Environment=LUGOS_EVENT_(?:HOST|SCHEME|PORT)=[\w.:-]+", line)
            for line in lines
        )
    ):
        raise ValueError("unexpected event route; preserve the installed credential boundary")
    if route != (root / UNITS / "cirra-health-resolve.service.d" / route_name).read_bytes():
        raise ValueError("alert and resolve route differ")
    files[UNITS / "cirra-incident-deliver@.service.d" / route_name] = route
    for mode, original in (("alert", "cirra-health"), ("resolve", "cirra-health-resolve")):
        cfg = json.loads((root / GLAS / (original + ".json")).read_bytes())
        expected = [
            "/srv/lugos/services/cirra/ha-current/.venv/bin/python",
            "-m",
            "cirra.health_notify",
            mode,
            "/srv/lugos/state/glas/cirra-health/health-alert.pending",
        ]
        if (
            cfg.get("command") != expected
            or set(cfg) != {"home", "manifest", "command"}
            or cfg["manifest"] != "/" + str((GLAS / (original + ".manifest.json")).as_posix())
            or not isinstance(cfg["home"], str)
            or not cfg["home"].startswith("/srv/lugos/")
        ):
            raise ValueError("installed Glas command changed; check before migrating")
        cfg["command"] = ["/usr/bin/python3", "-I", "-B", "/" + BUNDLE.as_posix(), "post", mode]
        files[GLAS / f"cirra-incident-{mode}.json"] = (json.dumps(cfg, indent=2) + "\n").encode()
    script = LIB / "managed-linux-state.sh"
    current = (root / script).read_bytes()
    updated = (REPO / "scripts/managed-linux-state.sh").read_bytes().replace(b"\r\n", b"\n")
    if current != updated:
        old = b'    /usr/bin/systemctl start "cirra-private-backup@$version.service"\n'
        start = updated.index(b'    if [[ -n "${CIRRA_BACKUP_OBSERVER')
        end = updated.index(b"    fi\n", start) + len(b"    fi\n")
        block = updated[start:end]
        if current.count(block) == 1:
            updated = current
        elif current.count(old) == 1 and b"CIRRA_BACKUP_OBSERVER" not in current:
            updated = current.replace(old, block, 1)
        else:
            raise ValueError("installed backup launcher differs")
    files[script] = updated
    return files


def atomic(path, data, mode):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.chmod(temp, mode)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("/"))
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument(
        "--check", action="store_true", help="Compare installed files without writing or reloading"
    )
    actions.add_argument("--stage", type=Path)
    actions.add_argument("--apply", type=Path, metavar="NEW_ROLLBACK_DIRECTORY")
    actions.add_argument("--restore", type=Path, metavar="ROLLBACK_DIRECTORY")
    args = parser.parse_args()
    root = args.root.resolve()
    if not (args.stage or args.check) and (os.name != "posix" or os.geteuid() != 0):
        parser.error("applying or restoring requires the Linux operator")
    if args.restore:
        restore(root, args.restore)
        return
    files = plan(root)
    if args.stage:
        for path, data in files.items():
            atomic(args.stage / path, data, 0o755 if path.name.endswith(".sh") else 0o644)
        return
    changed = {
        p: data
        for p, data in files.items()
        if not (root / p).is_file() or (root / p).read_bytes() != data
    }
    if args.check:
        if changed:
            parser.exit(1, f"Incident overlay drift: {len(changed)} files missing or changed.\n")
        print("Incident overlay matches the staged files")
        return
    if not changed:
        print("Already installed")
        return
    backup = args.apply.resolve()
    backup.mkdir(mode=0o700, parents=False, exist_ok=False)
    manifest = {}
    for p in changed:
        live = root / p
        if live.is_symlink():
            raise ValueError("refusing to replace a symlink")
        mode = live.stat().st_mode & 0o777 if live.exists() else None
        manifest[p.as_posix()] = mode
        if mode is not None:
            atomic(backup / p, live.read_bytes(), 0o600)
    atomic(backup / "files.json", json.dumps(manifest, indent=2).encode(), 0o600)
    try:
        for p, data in changed.items():
            mode = manifest[p.as_posix()]
            atomic(root / p, data, mode if mode is not None else 0o644)
        verify_and_reload(root)
    except BaseException:
        restore(root, backup)
        raise


def verify_and_reload(root):
    if root == Path("/"):
        instances = [
            name.replace("@.", f"@{source}.")
            for name in TEMPLATES
            for source in ("health", "standby-refresh", "private-backup")
        ]
        subprocess.run(
            [
                "systemd-analyze",
                "--man=no",
                "--generators=no",
                "--recursive-errors=no",
                "verify",
                *instances,
                *(n.replace("@.", "@seed.") for n in PRODUCERS),
            ],
            check=True,
            timeout=90,
        )
        subprocess.run(["systemctl", "daemon-reload"], check=True, timeout=30)


def restore(root, backup):
    manifest = json.loads((backup / "files.json").read_bytes())
    allowed = {
        BUNDLE,
        LIB / "managed-linux-state.sh",
        *old_wiring_paths(),
        *(UNITS / n for n in TEMPLATES),
        *(UNITS / (n + ".d") / "zzzzz-incident.conf" for n in PRODUCERS),
        UNITS / "cirra-incident-deliver@.service.d/70-event-route.conf",
        *(GLAS / f"cirra-incident-{mode}.json" for mode in ("alert", "resolve")),
    }
    if not all(
        Path(name) in allowed and (mode is None or type(mode) is int and 0 <= mode <= 0o777)
        for name, mode in manifest.items()
    ):
        raise ValueError("unexpected rollback manifest")
    for name, mode in reversed(manifest.items()):
        p = Path(name)
        if mode is None:
            (root / p).unlink(missing_ok=True)
        else:
            atomic(root / p, (backup / p).read_bytes(), mode)
    if root == Path("/"):
        subprocess.run(["systemctl", "daemon-reload"], check=True, timeout=30)


if __name__ == "__main__":
    main()
