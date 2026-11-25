"""Bounded messages on the dedicated owner-to-coder Unix socket."""

import json
import select
import socket
import struct
import time

from emuru.projects.reviewer import unique_fields

MAX_FRAME = 8 * 1024 * 1024
PEER = struct.Struct("iII")


class RepositoryChannel:
    def __init__(self, connection, uid, gid, deadline):
        _, peer_uid, peer_gid = PEER.unpack(
            connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, PEER.size)
        )
        if (peer_uid, peer_gid) != (uid, gid):
            raise PermissionError("Unexpected repository socket peer credentials.")
        self.connection = connection
        self.deadline = deadline
        self.pending = bytearray()
        self.guard = None

    def _set_timeout(self):
        timeout = self.deadline - time.monotonic()
        if not 0 < timeout <= 600:
            raise TimeoutError("Repository socket deadline unavailable or expired.")
        self.connection.settimeout(timeout)

    def send(self, message):
        if not isinstance(message, dict):
            raise TypeError("Repository socket message must be an object.")
        frame = json.dumps(message, ensure_ascii=False, allow_nan=False).encode()
        if len(frame) > MAX_FRAME:
            raise ValueError("Repository socket message exceeds the size limit.")
        self._set_timeout()
        self.connection.sendall(frame + b"\n")

    def receive(self):
        self._set_timeout()
        scanned = 0
        while True:
            if self.guard is not None:
                self.guard()
            newline = self.pending.find(b"\n", scanned)
            if newline >= 0:
                frame = self.pending[:newline]
                del self.pending[: newline + 1]
                message = json.loads(
                    frame.decode(),
                    object_pairs_hook=unique_fields,
                    parse_constant=_invalid_constant,
                )
                if not isinstance(message, dict):
                    raise ValueError("Repository socket message must be an object.")
                return message
            if len(self.pending) > MAX_FRAME:
                raise ValueError("Repository socket message exceeds the size limit.")
            scanned = len(self.pending)
            self._set_timeout()
            if (
                self.guard is not None
                and not select.select(
                    [self.connection], [], [], min(self.connection.gettimeout(), 0.2)
                )[0]
            ):
                continue
            chunk = self.connection.recv(min(65536, MAX_FRAME + 1 - len(self.pending)))
            if not chunk:
                raise ValueError("Repository socket message ended without a delimiter.")
            self.pending.extend(chunk)


def _invalid_constant(value):
    raise ValueError(f"Invalid repository socket JSON constant: {value}")
