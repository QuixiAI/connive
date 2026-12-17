#!/usr/bin/env bash
# Explicit networked setup, separate from running an offline project.
set -euo pipefail
python3 -I - <<'PY'
import subprocess
from connive.errors import ConniveError
from connive.orchestration.stack import GITEA, PYTHON, docker_env, local_socket

try:
    host = local_socket()
except ConniveError as error:
    raise SystemExit(str(error)) from None
for image in (GITEA, PYTHON):
    result = subprocess.run(["docker", "--host", host, "pull", image], env=docker_env())
    if result.returncode:
        raise SystemExit(result.returncode)
PY
