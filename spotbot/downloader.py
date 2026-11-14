from __future__ import annotations

import asyncio
from pathlib import Path

from .commands import CommandError, CommandRunner
from .config import Settings
from .detector import MusicRequest, SourceKind
from .progress import TelegramProgress, format_file_count


class DownloadService:
    def __init__(self, settings: Settings, runner: CommandRunner) -> None:
        self.settings = settings
        self.runner = runner

    async def download(
        self,
        request: MusicRequest,
        work_dir: Path,
        progress: TelegramProgress,
    ) -> None:
        if request.source_kind == SourceKind.YTDLP:
            await self._download_with_ytdlp([request.raw_text], work_dir, progress)
        else:
            await self._download_with_spotdl([request.raw_text], work_dir, progress)

    async def download_spotdl_urls(
        self,
        urls: list[str],
        work_dir: Path,
        progress: TelegramProgress,
        *,
        detail: str | None = None,
    ) -> None:
        if not urls:
            raise RuntimeError("No Spotify URLs to download")
        await self._download_with_spotdl(urls, work_dir, progress, detail=detail)

    async def _download_with_spotdl(
        self,
        targets: list[str],
        work_dir: Path,
        progress: TelegramProgress,
        *,
        detail: str | None = None,
    ) -> None:
        await self.runner.require_binary(self.settings.spotdl_binary)
        output = str(work_dir / self.settings.spotdl_output_template)
        argv = [
            self.settings.spotdl_binary,
            "download",
            *targets,
            "--output",
            output,
            "--format",
            self.settings.spotdl_format,
        ]
        if self.settings.spotdl_bitrate:
            argv.extend(["--bitrate", self.settings.spotdl_bitrate])
        argv.extend(self.settings.spotdl_extra_args)
        # Keep after extra args so re-downloads never force-overwrite local skips.
        if "--overwrite" not in argv:
            argv.extend(["--overwrite", "skip"])

        await progress.update(
            stage="Скачивание через spotdl",
            detail=detail or "альбомы, треки и плейлисты обрабатываются как отдельные композиции",
            force=True,
        )
        result = await _run_with_heartbeat(
            self.runner,
            argv,
            work_dir,
            progress,
            stage="Скачивание через spotdl",
        )
        if not result.ok:
            raise CommandError(argv, result)

    async def _download_with_ytdlp(
        self,
        targets: list[str],
        work_dir: Path,
        progress: TelegramProgress,
    ) -> None:
        await self.runner.require_binary(self.settings.ytdlp_binary)
        output = str(
            work_dir
            / "%(artist,uploader|Unknown Artist)s"
            / "%(album,playlist_title|YouTube)s"
            / "%(playlist_index|)s - %(title)s.%(ext)s"
        )
        argv = [
            self.settings.ytdlp_binary,
            "-f",
            "ba",
            "-x",
            "--audio-format",
            self.settings.ytdlp_audio_format,
            "--audio-quality",
            self.settings.ytdlp_audio_quality,
            "--embed-thumbnail",
            "--embed-metadata",
            "--no-overwrites",
            "-o",
            output,
            *targets,
        ]
        argv.extend(self.settings.ytdlp_extra_args)

        await progress.update(
            stage="Скачивание через yt-dlp",
            detail="режим для одиночных YouTube/Youtube Music ссылок",
            force=True,
        )
        result = await _run_with_heartbeat(
            self.runner,
            argv,
            work_dir,
            progress,
            stage="Скачивание через yt-dlp",
        )
        if not result.ok:
            raise CommandError(argv, result)


async def _run_with_heartbeat(
    runner: CommandRunner,
    argv: list[str],
    work_dir: Path,
    progress: TelegramProgress,
    *,
    stage: str,
):
    async def heartbeat() -> None:
        while True:
            await asyncio.sleep(progress.interval)
            await progress.update(stage=stage, detail=format_file_count(work_dir))

    task = asyncio.create_task(heartbeat())
    try:
        return await runner.run(
            argv,
            on_output=lambda line: progress.update(
                stage=stage,
                detail=format_file_count(work_dir),
                last_output=line,
            ),
        )
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
