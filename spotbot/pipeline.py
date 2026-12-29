from __future__ import annotations

import asyncio
import re
import secrets
import shutil
import time
from pathlib import Path

from .commands import CommandError
from .config import Settings
from .detector import MusicRequest
from .downloader import DownloadService
from .library import LibraryService, LibraryStatus
from .navidrome import NavidromeClient
from .progress import MEDIA_EXTENSIONS, TelegramProgress, count_media_files
from .uploader import RcloneUploader


class ImportPipeline:
    def __init__(
        self,
        settings: Settings,
        downloader: DownloadService,
        uploader: RcloneUploader,
        navidrome: NavidromeClient,
        library: LibraryService | None = None,
    ) -> None:
        self.settings = settings
        self.downloader = downloader
        self.uploader = uploader
        self.navidrome = navidrome
        self.library = library

    async def run(self, request: MusicRequest, user_id: int, progress: TelegramProgress) -> None:
        work_dir = self._make_work_dir(user_id)
        work_dir.mkdir(parents=True, exist_ok=False)

        try:
            await progress.update(
                stage="Подготовка",
                detail=f"источник: {request.label}; рабочая папка: {work_dir}",
                force=True,
            )

            status = await self._check_library(request, progress)
            if status and status.complete:
                await progress.finish(
                    "Уже в библиотеке — скачивание не нужно.\n"
                    f"Найдено треков: {len(status.present)}/{len(status.expected)}"
                )
                return

            download_error: CommandError | None = None
            try:
                missing = [item.track for item in status.missing] if status else []
                if status and status.present and missing:
                    await self.downloader.download_tracks(
                        missing,
                        work_dir,
                        progress,
                        detail=(
                            f"докачиваю недостающие треки: "
                            f"{len(status.missing)} из {len(status.expected)} "
                            f"(уже есть: {len(status.present)})"
                        ),
                    )
                elif any(track.song for track in missing):
                    await self.downloader.download_tracks(missing, work_dir, progress)
                else:
                    await self.downloader.download(request, work_dir, progress)
            except CommandError as exc:
                # Do not throw away what was already downloaded: upload it, so the
                # next attempt only has to fetch the rest.
                download_error = exc
                await asyncio.to_thread(_discard_unfinished_files, work_dir)

            file_count = count_media_files(work_dir)
            if file_count == 0:
                if download_error:
                    raise download_error
                raise RuntimeError("Download finished, but no audio files were found")

            await self.uploader.upload(work_dir, progress)
            # Files are already in Teldrive at this point; a failed cache refresh
            # must not cancel the Navidrome scan.
            refresh_warning: str | None = None
            try:
                await self.uploader.refresh_mount(progress)
            except Exception as exc:
                refresh_warning = str(exc)
            await self.navidrome.quick_scan(progress)

            lines = [
                "Готово." if not download_error else "Скачивание оборвалось, загрузил то, что успело скачаться.",
                f"Загружено аудиофайлов: {file_count}",
                "Navidrome Quick Scan запрошен.",
            ]
            if refresh_warning:
                lines.append(
                    "Не удалось обновить кэш rclone mount — Navidrome может увидеть файлы с задержкой.\n"
                    f"  {refresh_warning}"
                )
            if status and status.present:
                lines.append(f"Уже были в библиотеке: {len(status.present)}")
            if status:
                local_names = await asyncio.to_thread(_media_file_names, work_dir)
                failed = [
                    item
                    for item in status.missing
                    if not any(item.matches_filename(name) for name in local_names)
                ]
                if failed:
                    lines.append(f"Не скачались: {len(failed)} из {len(status.missing)}")
                    shown = failed[:10]
                    lines.extend(f"  - {item.track.artist} - {item.track.title}" for item in shown)
                    if len(failed) > len(shown):
                        lines.append(f"  ... и ещё {len(failed) - len(shown)}")
            if download_error:
                lines.append(
                    f"\nКод выхода {Path(download_error.argv[0]).name}: {download_error.result.returncode}. "
                    "Отправь ссылку ещё раз — докачаю только недостающее."
                )
                tail = download_error.result.output_tail[-400:]
                if tail:
                    lines.append(f"Последний вывод:\n{tail}")
            await progress.finish("\n".join(lines))
        finally:
            if not self.settings.keep_workdir:
                await asyncio.to_thread(shutil.rmtree, work_dir, True)

    def cleanup_stale_workdirs(self) -> None:
        """Remove work dirs left behind by a previous crashed/killed run."""
        if self.settings.keep_workdir or not self.settings.downloads_dir.is_dir():
            return
        for entry in self.settings.downloads_dir.iterdir():
            if entry.is_dir() and _WORKDIR_RE.fullmatch(entry.name):
                shutil.rmtree(entry, ignore_errors=True)
            elif entry.is_file() and entry.name.startswith("tracklist-") and entry.suffix == ".spotdl":
                entry.unlink(missing_ok=True)

    async def _check_library(
        self,
        request: MusicRequest,
        progress: TelegramProgress,
    ) -> LibraryStatus | None:
        if self.library is None:
            return None
        try:
            return await self.library.check(request, progress)
        except Exception as exc:
            await progress.update(
                stage="Проверка библиотеки",
                detail=f"не удалось сверить с Teldrive, качаю как обычно: {exc}",
                force=True,
            )
            return None

    def _make_work_dir(self, user_id: int) -> Path:
        stamp = int(time.time())
        return self.settings.downloads_dir / f"{user_id}-{stamp}-{secrets.token_hex(3)}"


_WORKDIR_RE = re.compile(r"\d+-\d+(-[0-9a-f]+)?")
# A file still being written when the downloader died is likely truncated.
_UNFINISHED_WINDOW_SECONDS = 30


def _media_file_names(path: Path) -> list[str]:
    return [item.name for item in path.rglob("*") if item.is_file() and item.suffix.lower() in MEDIA_EXTENSIONS]


def _discard_unfinished_files(path: Path) -> None:
    threshold = time.time() - _UNFINISHED_WINDOW_SECONDS
    for item in path.rglob("*"):
        try:
            if item.is_file() and item.stat().st_mtime > threshold:
                item.unlink()
        except OSError:
            pass
