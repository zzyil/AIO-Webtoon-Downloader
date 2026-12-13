"""Desktop transport: NDJSON JSON-RPC on two dedicated pipes.

  fd 3  host → core   (Node: child stdio[3])
  fd 4  core → host   (Node: child stdio[4])

Why two pipes and not stdin/stdout or one duplex fd (plan §7, measured in P0):
the engine prints freely and native libraries write to fd 1, so stdout cannot
carry the protocol; and one fd used both ways on Windows stalls a write while a
read is pending (1.7 s measured). Both pipes are binary with explicit UTF-8, so
the Windows code page never touches the protocol.

Lifecycle: the core exits when fd 3 reaches EOF (the host closed it or died).
Electron's job object also kills the core when Electron dies. The host must keep
draining the core's stdout/stderr, or a print blocks the core.
"""

from __future__ import annotations

import os
import sys
import threading

from . import PROTOCOL_VERSION
from .rpc import Peer
from .service import CoreService

IN_FD = 3
OUT_FD = 4


def serve(data_dir: str) -> int:
    rx = os.fdopen(IN_FD, "rb", buffering=1 << 16)
    tx = os.fdopen(OUT_FD, "wb", buffering=0)
    # Processes the core (or a download) starts must not inherit the pipes:
    # a grandchild holding fd 3 open would keep the core alive after the host
    # closed it.
    os.set_inheritable(IN_FD, False)
    os.set_inheritable(OUT_FD, False)

    def send(line: str) -> None:
        tx.write(line.encode("utf-8") + b"\n")

    peer_box: list[Peer] = []

    def notify(method, params):
        peer_box[0].notify(method, params)

    def request(method, params):
        return peer_box[0].request(method, params)

    service = CoreService(data_dir, notify, request)
    peer = Peer(send, service.methods, inline=service.inline)
    peer_box.append(peer)
    peer.notify("core.ready", {"pid": os.getpid(), "protocol": PROTOCOL_VERSION})

    done = threading.Event()

    def reader():
        try:
            for line in rx:
                peer.handle_line(line)
        finally:
            done.set()

    threading.Thread(target=reader, name="aio-core-fd3", daemon=True).start()
    done.wait()
    # EOF: finish in-flight methods (a history write must land), then exit.
    peer.close()
    sys.stdout.flush()
    return 0
