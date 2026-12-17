"""Single-job CI service. Docker supplies a fresh offline, non-root tmpfs for every suite."""

import base64
import hashlib
import json
import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import BinaryIO


def verify_tree(root: Path, objects: dict[str, str]) -> None:
    # Git archive honors export-ignore and export-subst. Refuse an incomplete
    # or rewritten archive instead of accidentally passing a reduced suite.
    for name, entry in objects.items():
        path = root / name
        mode, expected = entry.split(":")
        actual = "120000" if path.is_symlink() else ("100755" if path.stat().st_mode & 0o100 else "100644")
        content = os.fsencode(os.readlink(path)) if path.is_symlink() else path.read_bytes()
        header = f"blob {len(content)}\0".encode()
        algorithm = "sha1" if len(expected) == 40 else "sha256"
        digest = hashlib.new(algorithm, header + content, usedforsecurity=False).hexdigest()
        if mode != actual or digest != expected:
            raise ValueError("Git blob mismatch")


def unique_keys(pairs: list[tuple[str, object]]) -> dict:
    if len(dict(pairs)) != len(pairs):
        raise ValueError("duplicate key")
    return dict(pairs)


def valid_metric(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 2**53 - 1


def measurement(raw: bytes, metric: str) -> int | float | None:
    """Return only a bounded, nonnegative numeric field. Never forward raw output."""
    if len(raw) > 65536:
        return None
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_keys)
    except (ValueError, RecursionError):
        return None
    value = data.get(metric) if isinstance(data, dict) else None
    return value if valid_metric(value) else None


def evaluate(request: dict, root: Path, env: dict) -> dict:
    # The script arrives separately from the Git archive. Isolated Python
    # cannot import a module from the candidate by accident. The trusted
    # entry point receives the exact checkout as its only argument.
    script = base64.b64decode(request["script"], validate=True)
    if hashlib.sha256(script).hexdigest() != request["sha256"]:
        raise ValueError("script mismatch")
    metric = request["metric"]
    with tempfile.TemporaryFile() as output:
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-", str(root)],
            input=script,
            cwd=root,
            env=env,
            stdout=output if metric else subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        value = None
        if metric and result.returncode == 0:
            output.seek(0)
            value = measurement(output.read(65537), metric)
        return {"exit_code": result.returncode, "value": value}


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
    if "script" in request:
        return evaluate(request, root, env)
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
