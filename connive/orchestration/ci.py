"""Single-job CI service. Docker supplies a fresh offline, non-root tmpfs for every suite."""

import hashlib
import os
import subprocess
import tarfile
from pathlib import Path
from typing import BinaryIO


def verify_tree(root: Path, objects: dict[str, str]) -> None:
    # Git archive honors export-ignore and export-subst. Refuse an incomplete
    # or rewritten archive instead of accidentally passing a reduced suite.
    for name, expected in objects.items():
        path = root / name
        content = os.fsencode(os.readlink(path)) if path.is_symlink() else path.read_bytes()
        header = f"blob {len(content)}\0".encode()
        if hashlib.sha1(header + content, usedforsecurity=False).hexdigest() != expected:
            raise ValueError("Git blob mismatch")


def handle(request: dict, incoming: BinaryIO) -> dict:
    root = Path("/tmp/checkout")
    root.mkdir(mode=0o700)  # A second job cannot reuse this service.
    try:
        with tarfile.open(fileobj=incoming, mode="r|") as archive:
            archive.extractall(root, filter="data")
        verify_tree(root, request["objects"])
    except (OSError, ValueError, tarfile.TarError):
        return {"tree_verified": False}
    env = {
        "HOME": "/tmp",
        "PATH": os.defpath + ":/usr/local/bin",
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "CI": "true",
    }
    for index, command in enumerate(request["commands"], start=1):
        result = subprocess.run(
            ["/bin/bash", "-eo", "pipefail", "-c", command],
            cwd=root,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if result.returncode:
            return {"passed": False, "check": index, "exit_code": result.returncode}
    return {"passed": True, "checks": len(request["commands"])}
