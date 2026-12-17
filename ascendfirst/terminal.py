"""A disposable shell child with bounded, independently drained pipes."""

from collections import deque
import codecs
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time

from .eval import WINDOWS_BOOTSTRAP, WindowsJob, terminate


MAX_OUTPUT_BYTES = 64 * 1024  # Per stream; retain the most recent unread output.
MAX_INPUT_BYTES = 64 * 1024   # Includes bytes in a blocked operating-system write.
MAX_WAIT_MS = 30_000


class TerminalProcess:
    def __init__(self, command: str, cwd: str, *, idle_seconds=1800):
        if not isinstance(command, str) or not command.strip():
            raise ValueError("A terminal command is required")
        if (type(idle_seconds) not in (int, float) or not math.isfinite(idle_seconds) or idle_seconds <= 0):
            raise ValueError("Terminal idle timeout must be positive")
        self._changed = threading.Condition()
        self._idle_seconds = idle_seconds
        self._activity = time.monotonic()
        self._closing = False
        self._finished = False
        self._input_closed = False
        self._input = deque()
        self._pending_bytes = 0
        self._buffers = [bytearray(), bytearray()]
        self._truncated = [False, False]
        self._decoders = [codecs.getincrementaldecoder("utf-8")("replace") for _ in self._buffers]
        self._job = None
        self._assigned = False
        self._gate = None
        self._process = None
        try:
            self._launch(command, cwd)
            streams = (self._process.stdout, self._process.stderr)
            self._readers = [threading.Thread(target=self._read, args=(index, stream), daemon=True)
                             for index, stream in enumerate(streams)]
            self._writer = threading.Thread(target=self._write, daemon=True)
            for worker in (*self._readers, self._writer):
                worker.start()
            self._watcher = threading.Thread(target=self._watch, daemon=True)
            self._watcher.start()
        except BaseException:
            with self._changed:
                self._closing = True
                self._input_closed = True
                self._changed.notify_all()
            self._terminate()
            if self._process is not None:
                for stream in (self._process.stdin, self._process.stdout, self._process.stderr):
                    stream.close()
            raise

    def _launch(self, command, cwd):
        pipes = {"stdin": subprocess.PIPE, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "bufsize": 0}
        if os.name == "nt":
            self._job = WindowsJob()
            self._gate = tempfile.TemporaryDirectory(prefix="terminal-start-")
            ready = Path(self._gate.name) / "ready"
            launch = [sys.executable, "-I", "-S", "-c", WINDOWS_BOOTSTRAP, str(ready), json.dumps(command)]
            self._process = subprocess.Popen(launch, cwd=cwd, creationflags=subprocess.CREATE_NO_WINDOW, **pipes)
            self._job.assign(self._process)
            self._assigned = True
            ready.touch()
        else:
            self._process = subprocess.Popen(command, cwd=cwd, shell=True, start_new_session=True, **pipes)

    def _read(self, index, stream):
        try:
            with stream:
                while chunk := stream.read(4096):
                    with self._changed:
                        buffer = self._buffers[index]
                        buffer.extend(chunk)
                        if len(buffer) > MAX_OUTPUT_BYTES:
                            del buffer[:-MAX_OUTPUT_BYTES]
                            self._truncated[index] = True
                        self._changed.notify_all()
        except OSError:
            pass

    def _write(self):
        try:
            with self._process.stdin as stream:
                while True:
                    with self._changed:
                        self._changed.wait_for(lambda: self._input or self._input_closed)
                        if self._input_closed:
                            return
                        data = self._input.popleft()
                    rest = memoryview(data)
                    while rest:
                        written = stream.write(rest)
                        if not written:
                            return
                        rest = rest[written:]
                    with self._changed:
                        self._pending_bytes -= len(data)
        except OSError:
            pass
        finally:
            with self._changed:
                self._input_closed = True
                self._input.clear()
                self._pending_bytes = 0
                self._changed.notify_all()

    def _terminate(self):
        process, job = self._process, self._job
        try:
            if process is not None:
                if not self._assigned:
                    terminate(process)
                else:
                    try:
                        job.terminate()
                    except OSError:
                        terminate(process)
                process.wait(timeout=5)
        finally:
            if job is not None:
                job.close()
            if self._gate is not None:
                self._gate.cleanup()

    def _watch(self):
        try:
            with self._changed:
                while not self._closing and self._process.poll() is None:
                    remaining = self._activity + self._idle_seconds - time.monotonic()
                    if remaining <= 0:
                        self._closing = True
                        break
                    self._changed.wait(min(remaining, 0.05))
                self._input_closed = True
                self._changed.notify_all()
            self._terminate()
        finally:
            # Normally termination closes every child pipe writer. Keep cleanup bounded.
            for thread in (*self._readers, self._writer):
                thread.join(timeout=0.5)
            with self._changed:
                self._finished = True
                self._changed.notify_all()

    @property
    def expired(self):
        with self._changed:
            return self._closing and self._finished

    @property
    def running(self):
        with self._changed:
            return not self._closing and not self._finished and self._process.poll() is None

    def exchange(self, text: str, wait_ms: int, *, page_bytes=MAX_OUTPUT_BYTES) -> dict:
        if not isinstance(text, str) or type(wait_ms) is not int or wait_ms < 0:
            raise ValueError("Terminal exchange requires text and a nonnegative wait in milliseconds")
        data = text.encode("utf-8")
        if len(data) > MAX_INPUT_BYTES:
            raise ValueError("Terminal input exceeds the write limit")
        timeout = min(wait_ms, MAX_WAIT_MS) / 1000
        with self._changed:
            if data and (self._closing or self._finished or self._input_closed or self._process.poll() is not None):
                raise BrokenPipeError("Terminal input closed. Read any remaining output before starting a new session.")
            if not self._closing and not self._finished:
                self._activity = time.monotonic()
                if data and not self._input_closed:
                    if self._pending_bytes + len(data) > MAX_INPUT_BYTES:
                        raise BufferError("The terminal has not consumed its pending input")
                    self._input.append(data)
                    self._pending_bytes += len(data)
                self._changed.notify_all()
            self._changed.wait_for(lambda: any(self._buffers) or self._finished, timeout=timeout)
            items = []
            truncated = any(self._truncated)
            for index, buffer in enumerate(self._buffers):
                decoder = self._decoders[index]
                if self._truncated[index]:
                    decoder.reset()
                    self._truncated[index] = False
                chunk = bytes(buffer[:page_bytes])
                del buffer[:page_bytes]
                items.append(decoder.decode(chunk, final=self._finished and not buffer))
            result = {"stdout": items[0], "stderr": items[1], "exit_code": self._process.returncode if self._finished
                      else None, "running": not self._finished}
            if truncated:
                result["truncated"] = True
            if any(self._buffers):
                result["has_more"] = True
            return result

    def close(self):
        with self._changed:
            self._closing = True
            self._changed.notify_all()
        self._watcher.join()
