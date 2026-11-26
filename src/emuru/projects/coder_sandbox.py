"""Fixed offline candidate execution; authoritative assertions stay outside it."""

import os
import selectors
import signal
import subprocess
import sys
import time

CASES = (([], 0), ([1, 2, 3], 6), ([-2, 5], 3), ([0, 0], 0), ([4, 4], 8))


def install_exec_guard():
    """Irreversibly deny execve/execveat in the qualified Linux x86-64 process."""
    import ctypes
    import errno

    if sys.platform != "linux" or os.uname().machine != "x86_64":
        raise RuntimeError(
            "Coding syscall confinement is unqualified on this platform."
        )

    class Filter(ctypes.Structure):
        _fields_ = [
            ("code", ctypes.c_ushort),
            ("jt", ctypes.c_ubyte),
            ("jf", ctypes.c_ubyte),
            ("k", ctypes.c_uint),
        ]

    class Program(ctypes.Structure):
        _fields_ = [("length", ctypes.c_ushort), ("filters", ctypes.POINTER(Filter))]

    # Linux seccomp_data offsets and UAPI constants; reject alternate syscall ABIs.
    rules = (Filter * 9)(
        Filter(0x20, 0, 0, 4),
        Filter(0x15, 1, 0, 0xC000003E),
        Filter(0x06, 0, 0, 0x80000000),
        Filter(0x20, 0, 0, 0),
        Filter(0x15, 3, 0, 59),
        Filter(0x15, 2, 0, 322),
        Filter(0x45, 1, 0, 0x40000000),
        Filter(0x06, 0, 0, 0x7FFF0000),
        Filter(0x06, 0, 0, 0x00050000 | errno.EACCES),
    )
    program = Program(len(rules), rules)
    libc = ctypes.CDLL(None, use_errno=True)
    libc.prctl.argtypes = [ctypes.c_int] + [ctypes.c_ulong] * 4
    if libc.prctl(38, 1, 0, 0, 0) or libc.prctl(22, 2, ctypes.addressof(program), 0, 0):
        error = ctypes.get_errno()
        raise OSError(error, "Coding syscall confinement unavailable.")


def bounded_process(
    command,
    payload,
    seconds,
    output_bytes,
    *,
    env=None,
    stopped=None,
    process_event=None,
):
    """Stop overflowing producers while they run; never buffer unlimited output."""
    try:
        if seconds <= 0 or output_bytes <= 0 or len(payload) > 4096:
            raise ValueError("Invalid coding process bounds.")
        if stopped is not None and stopped():
            raise InterruptedError("Coder stop requested; effects remain uncertain.")
        deadline = time.monotonic() + seconds
        streams = {"stdout": bytearray(), "stderr": bytearray()}
        process = subprocess.Popen(
            command,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
            env=env,
        )
    except BaseException:
        if process_event is not None:
            process_event(None, "unstarted")
        raise
    try:
        if process_event is not None:
            process_event(process, "bound")
        process.stdin.write(payload)
        process.stdin.close()
        with selectors.DefaultSelector() as poller:
            poller.register(process.stdout, selectors.EVENT_READ, "stdout")
            poller.register(process.stderr, selectors.EVENT_READ, "stderr")
            while poller.get_map() or process.poll() is None:
                if stopped is not None and stopped():
                    raise InterruptedError(
                        "Coder stop requested; effects remain uncertain."
                    )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Coding process exceeded its deadline.")
                if not poller.get_map():
                    time.sleep(min(remaining, 0.1))
                for key, _ in poller.select(min(remaining, 0.1)):
                    chunk = os.read(key.fileobj.fileno(), 16384)
                    if not chunk:
                        poller.unregister(key.fileobj)
                        continue
                    if sum(map(len, streams.values())) + len(chunk) > output_bytes:
                        raise ValueError("Coding process output limit exceeded.")
                    streams[key.data].extend(chunk)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Coding process exceeded its deadline.")
        code = process.wait(timeout=remaining)
        return {
            "exit_code": code,
            **{name: bytes(data).decode() for name, data in streams.items()},
        }
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=5)
        process.stdout.close()
        process.stderr.close()
        process.stdin.close()
        if process_event is not None:
            process_event(process, "stopped")
