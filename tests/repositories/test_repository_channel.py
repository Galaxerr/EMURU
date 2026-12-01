import os
import socket
import time

import pytest

from emuru.projects import repository_channel
from emuru.projects.repository_channel import RepositoryChannel


def test_repository_channel_authenticates_both_ends_and_exchanges_messages():
    owner, coder = socket.socketpair()
    with owner, coder:
        deadline = time.monotonic() + 1
        with pytest.raises(PermissionError):
            RepositoryChannel(owner, os.getuid() + 1, os.getgid(), deadline)
        with pytest.raises(PermissionError):
            RepositoryChannel(coder, os.getuid(), os.getgid() + 1, deadline)
        client = RepositoryChannel(owner, os.getuid(), os.getgid(), deadline)
        server = RepositoryChannel(coder, os.getuid(), os.getgid(), deadline)
        client.send({"goal": "Fix the π calculation."})
        assert server.receive() == {"goal": "Fix the π calculation."}
        server.send({"exit": 0})
        assert client.receive() == {"exit": 0}


@pytest.mark.parametrize("frame", [b'{"x":1,"x":2}\n', b'{"x":NaN}\n', b"[]\n", b"{}"])
def test_repository_channel_refuses_ambiguous_or_incomplete_frames(frame):
    owner, coder = socket.socketpair()
    with owner, coder:
        channel = RepositoryChannel(
            owner, os.getuid(), os.getgid(), time.monotonic() + 1
        )
        coder.sendall(frame)
        coder.shutdown(socket.SHUT_WR)
        with pytest.raises(ValueError):
            channel.receive()


def test_repository_channel_rejects_an_expired_attempt_before_sending():
    owner, coder = socket.socketpair()
    with owner, coder:
        channel = RepositoryChannel(owner, os.getuid(), os.getgid(), time.monotonic())
        with pytest.raises(TimeoutError):
            channel.send({"goal": "Fix the calculation."})


def test_repository_channel_enforces_frame_limit_in_both_directions(monkeypatch):
    monkeypatch.setattr(repository_channel, "MAX_FRAME", 2)
    owner, coder = socket.socketpair()
    with owner, coder:
        channel = RepositoryChannel(
            owner, os.getuid(), os.getgid(), time.monotonic() + 1
        )
        with pytest.raises(ValueError, match="size limit"):
            channel.send({"goal": "Fix the calculation."})
        coder.sendall(b"{}\n{} \n")
        assert channel.receive() == {}
        with pytest.raises(ValueError, match="size limit"):
            channel.receive()


def test_repository_channel_times_out_on_an_incomplete_frame():
    owner, coder = socket.socketpair()
    with owner, coder:
        channel = RepositoryChannel(
            owner, os.getuid(), os.getgid(), time.monotonic() + 0.1
        )
        coder.sendall(b"{")
        with pytest.raises(TimeoutError):
            channel.receive()
