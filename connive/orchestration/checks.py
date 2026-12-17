"""Check one exact Git tree in a dedicated CI daemon and evaluate the inherited merge gates."""

import os

from ..errors import ConniveError
from ..preflight import invoke_pack
from .gitea import Forge


def archive_objects(listing: bytes) -> dict[str, str]:
    """Describe the complete tree independently of git archive's export attributes."""
    objects = {}
    size = 0
    for entry in listing.split(b"\0"):
        if not entry:
            continue
        metadata, path = entry.split(b"\t", 1)
        mode, kind, oid, length = metadata.split()
        if kind != b"blob":
            raise ConniveError("ci", "The offline CI service does not initialize submodules")
        objects[os.fsdecode(path)] = (mode + b":" + oid).decode("ascii")
        size += int(length)
    if size > 128 * 1024**2:
        raise ConniveError("ci", "The checked tree exceeds the offline CI service's 128 MiB limit")
    return objects


def suite(forge: Forge, head: str, commands: list[str]) -> dict:
    objects = archive_objects(forge.server_git("ls-tree", "-rlz", head))
    archive = forge.server_git("archive", "--format=tar", head)
    forge.stack.start("ci")
    reply = forge.stack.request("ci", {"commands": commands, "objects": objects}, archive)
    forge.stack.stop("ci")
    if reply.get("tree_verified") is False:
        raise ConniveError("ci", "Cannot verify the archived Git tree. Check .gitattributes and symlinks")
    if reply.get("passed") is True and reply.get("checks") == len(commands):
        return {"passed": True, "checks": len(commands)}
    if (
        reply.get("passed") is False
        and type(reply.get("check")) is int
        and type(reply.get("exit_code")) is int
    ):
        return {"passed": False, "check": reply["check"], "exit_code": reply["exit_code"]}
    raise ConniveError("ci", "The CI service did not verify the entire pinned tree and suite")


def gates(forge: Forge, params: dict, pull: dict, elapsed: float) -> dict:
    branch = forge.get("/branches/main")
    sha = branch["commit"]["id"]
    number = pull["number"]
    if sha != pull["base"]["sha"]:
        raise ConniveError("pull", "Main has moved since the proposal was opened")
    paths = [f"/commits/{sha}/status", f"/pulls/{number}/files", f"/pulls/{number}/reviews"]
    responses = {"pull": pull, "/branches/main": branch, **{path: forge.get(path) for path in paths}}
    result = invoke_pack(
        forge.stack.directory,
        {
            "operation": "gates",
            "params": params,
            "responses": responses,
            "elapsed": elapsed,
        },
    )
    for context, state in result["statuses"].items():
        forge.status(pull["head"]["sha"], context, state)
    return result
