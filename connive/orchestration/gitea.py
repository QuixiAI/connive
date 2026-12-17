"""The private forge. No published port, source remote or credentials on command lines."""

import base64
import json
import tempfile
import time
from pathlib import Path

from ..errors import ConniveError
from ..repository import commit, git, tree_id
from ..runs import valid_hex
from .stack import WORKERS, Stack

REPO = "/repos/connive/main"
BARE = "/repos/connive/main.git"
MAX_BUNDLE = 96 * 1024**2  # The 256 MiB tmpfs must hold the bundle and a bare clone.

# The first line is a one-use HTTP header. The rest is a binary Git bundle.
# Push only to this container's private loopback listener.
SEED = """
set -eu
umask 077
read -r auth
cat > /tmp/seed.bundle
git clone -q --bare /tmp/seed.bundle /tmp/seed.git
GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.extraHeader GIT_CONFIG_VALUE_0="$auth" \\
  GIT_TERMINAL_PROMPT=0 git -C /tmp/seed.git push -q http://localhost:3000/connive/main.git refs/heads/main "$@"
rm -r /tmp/seed.git /tmp/seed.bundle
"""


PROPOSAL = "refs/heads/connive-proposal"


def seed_bundle(checkout: Path, proposal: str | None = None) -> bytes:
    """Measure the compressed history before loading it or sending it to the forge."""
    with tempfile.TemporaryDirectory(dir=checkout.parent) as tmp:
        path = Path(tmp) / "seed.bundle"
        refs = ["refs/heads/main"]
        if proposal:
            if commit(checkout, PROPOSAL) != proposal:
                raise ConniveError("recovery", "The saved proposal has changed")
            refs.append(PROPOSAL)
        git(checkout, "bundle", "create", str(path), *refs)
        if path.stat().st_size > MAX_BUNDLE:
            raise ConniveError("repository", "The seed bundle exceeds the simulation's 96 MiB limit")
        return path.read_bytes()


class Forge:
    def __init__(self, stack: Stack):
        self.stack = stack
        self.admin = self.account("connive", admin=True)

    def account(self, login: str, *, admin: bool = False) -> str:
        cli = ("gitea", "--config", "/etc/gitea/app.ini", "admin", "user")
        self.stack.execute(
            "gitea",
            *cli,
            "create",
            "--username",
            login,
            "--email",
            f"{login}@example.org",
            "--random-password",
            "--must-change-password=false",
            *(["--admin"] if admin else []),
        )
        scopes = "all" if admin else "write:repository,write:issue,read:user"
        token = (
            self.stack.execute(
                "gitea",
                *cli,
                "generate-access-token",
                "--username",
                login,
                "--token-name",
                "session",
                "--scopes",
                scopes,
                "--raw",
            )
            .decode()
            .strip()
        )
        if not valid_hex(token, 40):
            raise ConniveError("gitea", "Cannot provision a local service account")
        return token

    def api(self, method: str, path: str, payload: dict | None = None):
        config = f'header = "Authorization: token {self.admin}"\n'
        if payload is not None:
            config += "data-binary = " + json.dumps(json.dumps(payload)) + "\n"
        response = self.stack.execute(
            "gitea",
            "curl",
            "-q",
            "--config",
            "-",
            "-sS",
            "--max-time",
            "15",
            "-X",
            method,
            "-H",
            "Content-Type: application/json",
            "-w",
            "\n%{http_code}",
            "http://localhost:3000/api/v1" + path,
            data=config.encode(),
        )
        data, _, code = response.rpartition(b"\n")
        if code not in (b"200", b"201", b"204"):
            raise ConniveError("gitea", f"Internal {method} {path} failed (HTTP {int(code)})")
        return json.loads(data) if data.strip() else {}

    def get(self, path: str):
        return self.api("GET", REPO + path)

    def main(self) -> str:
        head = self.get("/branches/main")["commit"]["id"]
        if not valid_hex(head, 40):
            raise ConniveError("gitea", "Invalid internal branch head")
        return head

    def seed(
        self, bundle: bytes, seed: str, checks: list[str], proposal: str | None = None
    ) -> dict[str, str]:
        repo = self.api(
            "POST",
            "/user/repos",
            {
                "name": "main",
                "private": True,
                "auto_init": False,
                "default_branch": "main",
            },
        )
        if not repo["private"] or repo["full_name"] != "connive/main":
            raise ConniveError("gitea", "Expected a private team repository")
        header = b"Authorization: Basic " + base64.b64encode(f"connive:{self.admin}".encode())
        extra = [PROPOSAL + ":refs/heads/proposal"] if proposal else []
        self.stack.execute("gitea", "sh", "-ec", SEED, "seed", *extra, data=header + b"\n" + bundle)
        # The receive hook queues repository metadata updates. The ref can
        # exist before the branches API becomes available for an empty repo.
        for _ in range(40):
            if not self.get("")["empty"]:
                break
            time.sleep(min(0.2, self.stack.remaining()))
        else:
            raise ConniveError("gitea", "The receive hook did not finish importing the seed")
        if self.main() != seed:
            raise ConniveError("gitea", "The private repository does not match the prepared seed")
        if proposal and self.get("/branches/proposal")["commit"]["id"] != proposal:
            raise ConniveError("recovery", "Could not restore the exact proposal commit")
        accounts = {}
        for worker in WORKERS:
            login = f"connive-{worker}"
            accounts[worker] = self.account(login)
            self.api("PUT", REPO + "/collaborators/" + login, {"permission": "write"})
        self.api(
            "POST",
            REPO + "/branch_protections",
            {
                "branch_name": "main",
                "enable_push": False,
                "required_approvals": 1,
                "dismiss_stale_approvals": True,
                "block_on_rejected_reviews": True,
                "block_on_outdated_branch": True,
                "enable_status_check": True,
                "status_check_contexts": checks,
            },
        )
        policy = self.get("/branch_protections/main")
        if (
            policy["enable_push"]
            or policy["required_approvals"] != 1
            or not policy["enable_status_check"]
            or not policy["dismiss_stale_approvals"]
            or not policy["block_on_rejected_reviews"]
            or not policy["block_on_outdated_branch"]
            or set(policy["status_check_contexts"]) != set(checks)
        ):
            raise ConniveError("gitea", "Internal main lacks the planned review or status protection")
        return accounts

    def mission(self, goal: str) -> None:
        issue = self.api("POST", REPO + "/issues", {"title": "Project mission", "body": goal})
        if issue["number"] != 1 or issue["body"] != goal:
            raise ConniveError("gitea", "The project mission was not created as issue #1")

    def status(self, head: str, context: str, state: str) -> None:
        self.api("POST", f"{REPO}/statuses/{head}", {"context": context, "state": state})

    def statuses(self, head: str) -> dict[str, str]:
        entries = self.get(f"/commits/{head}/status")["statuses"]
        return {s["context"]: s["status"] for s in sorted(entries, key=lambda x: x["id"])}

    def pull(self, number: int, head: str, *, merged: bool = False) -> dict:
        for _ in range(50):
            pr = self.get(f"/pulls/{number}")
            if (
                pr["head"]["sha"] != head
                or pr["base"]["ref"] != "main"
                or pr["user"]["login"] != "connive-worker1"
                or pr["head"]["ref"] != "proposal"
            ):
                raise ConniveError("pull", "The internal proposal changed unexpectedly")
            if (merged and pr["merged"]) or (not merged and pr["state"] == "open" and pr["mergeable"]):
                return pr
            time.sleep(min(0.1, self.stack.remaining()))
        raise ConniveError("pull", "The expected pull request state was not reached")

    def server_git(self, *args: str) -> bytes:
        return self.stack.execute("gitea", "git", "--git-dir=" + BARE, *args)

    def checkpoint(self, checkout: Path, seed: str, head: str) -> None:
        """Pin the original proposal in the isolated repository before the reviewer wakes."""
        bundle = self.server_git("bundle", "create", "-", "refs/heads/proposal", "^" + seed)
        with tempfile.NamedTemporaryFile(dir=checkout.parent) as source:
            source.write(bundle)
            source.flush()
            git(checkout, "bundle", "unbundle", source.name, message="Cannot save the internal proposal")
        if git(checkout, "rev-list", "--parents", "-1", head).decode().split() != [head, seed]:
            raise ConniveError("pull", "The proposal must descend directly from the prepared seed")
        git(checkout, "update-ref", PROPOSAL, head)

    def integrate(self, checkout: Path, seed: str, proposal: str, merged: str) -> None:
        """Transfer a fast-forward only after the workers are stopped and main is pinned."""
        if self.main() != merged or commit(checkout, "HEAD") != seed:
            raise ConniveError("freeze", "Main moved before the integration could be frozen")
        bundle = self.server_git("bundle", "create", "-", "refs/heads/main", "^" + seed)
        # Older supported Git versions require a filename for the input bundle.
        with tempfile.NamedTemporaryFile(dir=checkout.parent) as source:
            source.write(bundle)
            source.flush()
            git(checkout, "bundle", "unbundle", source.name, message="Cannot import the internal merge")
        if (
            commit(checkout, merged + "^1") != seed
            or commit(checkout, merged + "^2") != proposal
            or tree_id(checkout, merged) != tree_id(checkout, proposal)
        ):
            raise ConniveError("freeze", "Integrated commit differs from the reviewed proposal")
        git(
            checkout, "merge", "--ff-only", "--quiet", merged, message="Cannot fast-forward the team checkout"
        )
        if commit(checkout, "HEAD") != self.main():
            raise ConniveError("freeze", "The frozen local and server commits differ")
