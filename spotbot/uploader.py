from __future__ import annotations

import asyncio
import json
from pathlib import Path, PurePosixPath

from .commands import CommandError, CommandResult, CommandRunner
from .config import Settings
from .progress import TelegramProgress, format_file_count


class RcloneUploader:
    def __init__(self, settings: Settings, runner: CommandRunner) -> None:
        self.settings = settings
        self.runner = runner

    def join_remote(self, *parts: str) -> str:
        base = self.settings.rclone_remote.rstrip("/")
        cleaned = [part.strip("/") for part in parts if part and part.strip("/")]
        if not cleaned:
            return base
        return "/".join([base, *cleaned])

    async def list_remote_files(self, relative_dir: str) -> dict[str, int] | None:
        """Return {filename: size_bytes} for files directly under relative_dir.

        None means the directory does not exist on the remote.
        """
        entries = await self._lsjson(relative_dir, "--files-only")
        if entries is None:
            return None
        files: dict[str, int] = {}
        for name, item in entries:
            try:
                size = int(item.get("Size") or 0)
            except (TypeError, ValueError):
                size = 0
            # Size -1 means "unknown" for some backends; treat it as a real file.
            files[name] = size if size >= 0 else 1 << 62
        return files

    async def list_remote_dirs(self, relative_dir: str) -> list[str] | None:
        """Return names of directories directly under relative_dir (None if it is missing)."""
        entries = await self._lsjson(relative_dir, "--dirs-only")
        if entries is None:
            return None
        return [name for name, _ in entries]

    async def _lsjson(self, relative_dir: str, *flags: str) -> list[tuple[str, dict]] | None:
        await self.runner.require_binary(self.settings.rclone_binary)
        remote = self.join_remote(relative_dir)
        argv = [
            self.settings.rclone_binary,
            "lsjson",
            remote,
            *flags,
            "--no-modtime",
            "--no-mimetype",
        ]
        # stderr is kept apart: rclone notices/warnings must not break the JSON on stdout.
        result = await self.runner.run(argv, capture_limit=0, merge_stderr=False)
        if not result.ok:
            # Missing album dirs are normal for first-time downloads.
            errors = result.stderr_tail.lower()
            if result.returncode in {3, 4} or "directory not found" in errors or "not found" in errors:
                return None
            raise CommandError(
                argv,
                CommandResult(returncode=result.returncode, output_tail=result.stderr_tail or result.output_tail),
            )

        try:
            payload = json.loads(result.output_tail or "[]")
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"rclone lsjson returned invalid JSON for {remote}") from exc

        entries: list[tuple[str, dict]] = []
        if not isinstance(payload, list):
            return entries
        for item in payload:
            if not isinstance(item, dict):
                continue
            name = PurePosixPath(str(item.get("Name") or item.get("Path") or "")).name
            if name:
                entries.append((name, item))
        return entries

    async def upload(self, source_dir: Path, progress: TelegramProgress) -> None:
        await self.runner.require_binary(self.settings.rclone_binary)
        argv = [
            self.settings.rclone_binary,
            "copy",
            str(source_dir),
            self.settings.rclone_remote,
            "--transfers",
            str(self.settings.rclone_transfers),
            "--checkers",
            str(self.settings.rclone_checkers),
            "--progress",
        ]
        argv.extend(self.settings.rclone_extra_args)

        await progress.update(
            stage="Перенос в Teldrive через rclone",
            detail=format_file_count(source_dir),
            force=True,
        )
        result = await _run_with_heartbeat(
            self.runner,
            argv,
            source_dir,
            progress,
            stage="Перенос в Teldrive через rclone",
        )
        if not result.ok:
            raise CommandError(argv, result)

    async def refresh_mount(self, progress: TelegramProgress) -> None:
        if not self.settings.rclone_refresh_enabled:
            return

        await self.runner.require_binary(self.settings.rclone_binary)
        await progress.update(
            stage="Обновление rclone mount",
            detail="сбрасываю VFS dir cache перед Quick Scan",
            force=True,
        )

        forget_argv = self._rc_argv("vfs/forget")
        if self.settings.rclone_refresh_dir:
            forget_argv.append(f"dir={self.settings.rclone_refresh_dir}")
        forget_result = await self.runner.run(
            forget_argv,
            on_output=lambda line: progress.update(
                stage="Обновление rclone mount",
                detail="vfs/forget",
                last_output=line,
            ),
        )
        if not forget_result.ok:
            raise CommandError(forget_argv, forget_result)

        refresh_argv = self._rc_argv("vfs/refresh")
        refresh_argv.append(f"recursive={str(self.settings.rclone_refresh_recursive).lower()}")
        if self.settings.rclone_refresh_dir:
            refresh_argv.append(f"dir={self.settings.rclone_refresh_dir}")
        refresh_result = await self.runner.run(
            refresh_argv,
            on_output=lambda line: progress.update(
                stage="Обновление rclone mount",
                detail="vfs/refresh",
                last_output=line,
            ),
        )
        if not refresh_result.ok:
            raise CommandError(refresh_argv, refresh_result)

    def _rc_argv(self, command: str) -> list[str]:
        # Not --rc-addr: rclone itself also reads RCLONE_RC_ADDR from the environment
        # and joins both values into one broken address.
        argv = [
            self.settings.rclone_binary,
            "rc",
            command,
            "--url",
            self.settings.rclone_rc_addr or "",
        ]
        if self.settings.rclone_rc_user:
            argv.extend(["--user", self.settings.rclone_rc_user])
        if self.settings.rclone_rc_pass:
            argv.extend(["--pass", self.settings.rclone_rc_pass])
        return argv


async def _run_with_heartbeat(
    runner: CommandRunner,
    argv: list[str],
    source_dir: Path,
    progress: TelegramProgress,
    *,
    stage: str,
):
    async def heartbeat() -> None:
        while True:
            await asyncio.sleep(progress.interval)
            await progress.update(stage=stage, detail=format_file_count(source_dir))

    task = asyncio.create_task(heartbeat())
    try:
        return await runner.run(
            argv,
            on_output=lambda line: progress.update(
                stage=stage,
                detail=format_file_count(source_dir),
                last_output=line,
            ),
        )
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
