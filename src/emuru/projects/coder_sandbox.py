"""Fixed offline candidate execution; authoritative assertions stay outside it."""

import os
import selectors
import signal
import subprocess
import time

CASES = (([], 0), ([1, 2, 3], 6), ([-2, 5], 3), ([0, 0], 0), ([4, 4], 8))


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
