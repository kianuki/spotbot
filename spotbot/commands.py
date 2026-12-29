from __future__ import annotations

import asyncio
import codecs
import os
import shutil
import signal
import time
from collections import deque
from dataclasses import dataclass
from typing import Awaitable, Callable


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    output_tail: str
    # Only filled when the command ran with merge_stderr=False.
    stderr_tail: str = ""

    @property
    def ok(self) -> bool:
        return self.returncode == 0


class CommandError(RuntimeError):
    def __init__(self, argv: list[str], result: CommandResult) -> None:
        message = f"{' '.join(argv[:3])} failed with exit code {result.returncode}"
        if result.output_tail:
            # The last line is usually the reason.
            message += f": {result.output_tail.splitlines()[-1].strip()[:300]}"
        super().__init__(message)
        self.argv = argv
        self.result = result


class CommandRunner:
    def __init__(self, tail_limit: int = 5000, *, max_line_chars: int = 64_000) -> None:
        self.tail_limit = tail_limit
        self.max_line_chars = max_line_chars

    async def require_binary(self, binary: str) -> None:
        found = await asyncio.to_thread(shutil.which, binary)
        if not found:
            raise RuntimeError(f"Command not found: {binary}")

    async def run(
        self,
        argv: list[str],
        *,
        on_output: Callable[[str], Awaitable[None]] | None = None,
        capture_limit: int | None = None,
        merge_stderr: bool = True,
    ) -> CommandResult:
        """Run a command.

        merge_stderr=False keeps stdout clean (needed when stdout is parsed, e.g. JSON):
        warnings printed to stderr are collected separately into stderr_tail.
        """
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.DEVNULL,
            # Own process group: cancelling must also stop children (ffmpeg, yt-dlp).
            start_new_session=True,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT if merge_stderr else asyncio.subprocess.PIPE,
        )

        assert process.stdout is not None
        stderr_task: asyncio.Task[str] | None = None
        if not merge_stderr:
            assert process.stderr is not None
            stderr_task = asyncio.create_task(_drain_tail(process.stderr, self.tail_limit))
        # Chunks can end in the middle of a multi-byte character; decode incrementally
        # so non-ASCII output (file names!) is never corrupted at chunk borders.
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        limit = self.tail_limit if capture_limit is None else capture_limit
        # Rolling window: never keep multi‑GB process logs in RAM.
        soft_cap = 2_000_000 if limit <= 0 else limit
        tail_parts: deque[str] = deque()
        tail_size = 0
        buffer = ""
        last_emit = 0.0

        def append_tail(text: str) -> None:
            nonlocal tail_size
            if not text:
                return
            if limit > 0:
                current = "".join(tail_parts) + text
                current = current[-limit:]
                tail_parts.clear()
                tail_parts.append(current)
                tail_size = len(current)
                return
            tail_parts.append(text)
            tail_size += len(text)
            while tail_size > soft_cap and tail_parts:
                dropped = tail_parts.popleft()
                tail_size -= len(dropped)

        try:
            while True:
                chunk = await process.stdout.read(65536)
                if not chunk:
                    text = decoder.decode(b"", final=True)
                    if text:
                        append_tail(text)
                        buffer += text
                    break

                text = decoder.decode(chunk)
                if not text:
                    continue
                append_tail(text)
                buffer += text
                if len(buffer) > self.max_line_chars:
                    # Progress spam / huge single lines must not grow forever.
                    buffer = buffer[-self.max_line_chars :]

                parts = buffer.replace("\r", "\n").split("\n")
                buffer = parts.pop()
                if len(buffer) > self.max_line_chars:
                    buffer = buffer[-self.max_line_chars :]
                for part in parts:
                    line = _clean_output(part)
                    if not line or on_output is None:
                        continue

                    now = time.monotonic()
                    if now - last_emit >= 0.5:
                        await on_output(line)
                        last_emit = now

            if buffer and on_output is not None:
                line = _clean_output(buffer)
                if line:
                    await on_output(line)

            stderr_tail = (await stderr_task).strip() if stderr_task is not None else ""
            returncode = await process.wait()
        except asyncio.CancelledError:
            if stderr_task is not None:
                stderr_task.cancel()
            _signal_group(process, signal.SIGTERM)
            try:
                await asyncio.wait_for(process.wait(), timeout=10)
            except asyncio.TimeoutError:
                _signal_group(process, signal.SIGKILL)
                await process.wait()
            raise

        return CommandResult(
            returncode=returncode,
            output_tail="".join(tail_parts).strip(),
            stderr_tail=stderr_tail,
        )


def _signal_group(process: asyncio.subprocess.Process, sig: int) -> None:
    if process.returncode is not None:
        return
    try:
        os.killpg(process.pid, sig)
    except ProcessLookupError:
        pass
    except OSError:
        process.send_signal(sig)


async def _drain_tail(stream: asyncio.StreamReader, limit: int) -> str:
    """Read a stream to EOF, keeping only the last `limit` bytes."""
    tail = b""
    while True:
        chunk = await stream.read(65536)
        if not chunk:
            break
        tail = (tail + chunk)[-max(limit, 1) * 4 :]
    return tail.decode(errors="replace")[-max(limit, 1) :]


def _clean_output(value: str) -> str:
    value = value.strip()
    if not value:
        return ""
    return " ".join(value.split())
