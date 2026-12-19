"""Adapt a selected Linux backup unit's systemd credentials to private_transfer."""

import json
import os
import stat
import sys
import tempfile
from pathlib import Path

from cirra.backup_observation import GENERATION
from cirra.data_authority import HEX
from cirra.private_transfer import _cli

STATE = Path("/srv/lugos/state/cirra-ha")
MOUNTS = Path("/run/credentials")
LIMIT = 65536


def read_native(source):
    with os.fdopen(os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        meta = os.fstat(stream.fileno())
        if not (
            stat.S_ISREG(meta.st_mode)
            and meta.st_uid == meta.st_gid == 0
            and stat.S_IMODE(meta.st_mode) in (0o400, 0o440)
            and meta.st_nlink == 1
        ):
            raise ValueError("unexpected systemd credential metadata")
        data = stream.read(LIMIT + 1)
        if not 0 < len(data) <= LIMIT:
            raise ValueError("invalid systemd credential size")
        return data


def backup(version, expected):
    if not GENERATION.fullmatch(version) or not HEX.fullmatch(expected):
        raise ValueError("invalid backup identity")
    credentials = MOUNTS / f"cirra-private-backup@{version}.service"
    if (
        os.environ.get("CREDENTIALS_DIRECTORY") != str(credentials)
        or credentials.resolve(strict=True) != credentials
    ):
        raise ValueError("wrong unit credential directory")
    state = STATE / "current.restores" / version
    if not state.is_dir() or (STATE / "current").resolve(strict=True) != state:
        raise ValueError("backup version is no longer selected")
    with tempfile.TemporaryDirectory(prefix="cirra-backup-credentials-") as scratch:
        args = ["backup", "--state-dir", str(state), "--expected-host", expected]
        for name, option in (
            ("witness", "--witness-credential"),
            ("repository", "--repository-env"),
            ("approval", "--approval-file"),
        ):
            value = read_native(credentials / name)
            target = Path(scratch) / name
            with os.fdopen(
                os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb"
            ) as out:
                out.write(value)
            args.extend((option, str(target)))
        return _cli(args)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        print(json.dumps(backup(*sys.argv[1:])))
    except Exception:
        sys.exit("Cirra backup failed. Check unit, state and credential bindings.")
