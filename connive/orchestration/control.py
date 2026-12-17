"""Control loop appended to the bundled service code. No network-accessible admin API."""

import json
import socket
from collections.abc import Callable
from typing import BinaryIO


def serve(handler: Callable[[dict, BinaryIO], dict]) -> None:
    with socket.socket(socket.AF_UNIX) as server:
        server.bind("/tmp/connive-control")
        server.listen()
        while True:
            connection, _ = server.accept()
            with connection, connection.makefile("rb") as incoming:
                try:
                    try:
                        reply = handler(json.loads(incoming.readline()), incoming)
                    except Exception:  # noqa: BLE001 - private subprocess diagnostic boundary
                        # Only return a failure marker. Request bodies include service credentials.
                        reply = {"error": True}
                    # The relay half-closes each request. Drain any unread tar padding
                    # before replying so closing the Unix socket cannot reset the peer.
                    while incoming.read(64 * 1024):
                        pass
                    connection.sendall(json.dumps(reply).encode())
                except ConnectionError:
                    # Keep receipts available to the next controller if the old
                    # client disappeared while the service was finishing a job.
                    continue


if __name__ == "__main__":
    serve(handle)  # type: ignore[name-defined]  # noqa: F821
