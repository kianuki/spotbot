from __future__ import annotations

import asyncio
import json
import secrets
from dataclasses import dataclass, replace
from pathlib import PurePosixPath

from .commands import CommandError, CommandRunner
from .config import Settings
from .detector import MusicRequest, SourceKind
from .paths import (
    album_dir_from_relative,
    format_relative_path,
    normalize_for_match,
    split_track_prefix,
    strip_media_ext,
    template_is_predictable,
)
from .progress import MEDIA_EXTENSIONS, TelegramProgress
from .spotify import SpotifySearchClient, SpotifyTrackInfo, parse_spotify_url
from .uploader import RcloneUploader


# Tiny/corrupt leftovers should not count as "already downloaded".
MIN_PRESENT_BYTES = 10_000
# Parallel rclone listings (playlists touch many album folders).
LIST_CONCURRENCY = 4
SPOTDL_SAVE_TIMEOUT = 600


@dataclass(frozen=True)
class ExpectedLibraryTrack:
    track: SpotifyTrackInfo
    relative_path: str

    @property
    def url(self) -> str:
        return self.track.url

    @property
    def filename(self) -> str:
        return PurePosixPath(self.relative_path).name

    def matches_filename(self, name: str) -> bool:
        """True if `name` looks like this track's audio file (exact or loosely equal)."""
        if name == self.filename:
            return True
        if PurePosixPath(name).suffix.lower() not in MEDIA_EXTENSIONS:
            return False

        stem = strip_media_ext(name)
        stem_norm = normalize_for_match(stem)
        if stem_norm and stem_norm == normalize_for_match(strip_media_ext(self.filename)):
            return True

        # "<track number> <separator> <title>" regardless of the exact template.
        number, rest = split_track_prefix(stem)
        if number is None or not self.track.track_number or number != self.track.track_number:
            return False
        rest_norm = normalize_for_match(rest)
        return bool(rest_norm) and rest_norm == normalize_for_match(self.track.title)


@dataclass(frozen=True)
class LibraryStatus:
    expected: tuple[ExpectedLibraryTrack, ...]
    present: tuple[ExpectedLibraryTrack, ...]
    missing: tuple[ExpectedLibraryTrack, ...]

    @property
    def complete(self) -> bool:
        return bool(self.expected) and not self.missing


class LibraryService:
    def __init__(
        self,
        settings: Settings,
        spotify: SpotifySearchClient,
        uploader: RcloneUploader,
        runner: CommandRunner | None = None,
    ) -> None:
        self.settings = settings
        self.spotify = spotify
        self.uploader = uploader
        self.runner = runner

    async def check(self, request: MusicRequest, progress: TelegramProgress) -> LibraryStatus | None:
        if request.source_kind != SourceKind.SPOTDL:
            return None
        if parse_spotify_url(request.raw_text) is None:
            return None
        if not template_is_predictable(self.settings.spotdl_output_template):
            return None
        if any(arg.startswith(("--output", "--restrict", "--playlist-")) for arg in self.settings.spotdl_extra_args):
            return None

        await progress.update(
            stage="Проверка библиотеки",
            detail="получаю список треков",
            force=True,
        )
        tracks = await self._list_tracks(request.raw_text)
        if not tracks:
            return None

        # The same track can appear twice in a playlist; one file is enough.
        expected_by_path: dict[str, ExpectedLibraryTrack] = {}
        for track in tracks:
            item = self._expected_track(track)
            expected_by_path.setdefault(item.relative_path, item)
        expected = tuple(expected_by_path.values())

        await progress.update(
            stage="Проверка библиотеки",
            detail=f"сверяю {len(expected)} треков с Teldrive через rclone",
            force=True,
        )
        remote_index = await self._build_remote_index(expected)
        present: list[ExpectedLibraryTrack] = []
        missing: list[ExpectedLibraryTrack] = []
        for item in expected:
            if self._is_present(item, remote_index):
                present.append(item)
            else:
                missing.append(item)
        missing = await self._add_songs(missing, progress)

        return LibraryStatus(
            expected=expected,
            present=tuple(present),
            missing=tuple(missing),
        )

    async def _list_tracks(self, url: str) -> list[SpotifyTrackInfo]:
        """Spotify first, with or without an API key; spotdl's own metadata as a fallback.

        The fallback matters for playlists: since February 2026 the Web API only
        returns playlist contents to the playlist owner, so app credentials get nothing.
        """
        api_error: Exception | None = None
        try:
            tracks = await self.spotify.list_tracks(url)
            if tracks:
                return tracks
        except Exception as exc:
            api_error = exc

        try:
            return await self._list_tracks_with_spotdl(url)
        except Exception as exc:
            if api_error is not None:
                raise RuntimeError(f"Spotify API: {api_error}; spotdl save: {exc}") from exc
            raise

    async def _list_tracks_with_spotdl(self, url: str) -> list[SpotifyTrackInfo]:
        if self.runner is None:
            return []
        await self.runner.require_binary(self.settings.spotdl_binary)
        self.settings.downloads_dir.mkdir(parents=True, exist_ok=True)
        save_file = self.settings.downloads_dir / f"tracklist-{secrets.token_hex(6)}.spotdl"
        argv = [
            self.settings.spotdl_binary,
            "save",
            url,
            "--save-file",
            str(save_file),
            *self.settings.spotdl_extra_args,
        ]
        try:
            result = await asyncio.wait_for(self.runner.run(argv), timeout=SPOTDL_SAVE_TIMEOUT)
            if not result.ok:
                raise CommandError(argv, result)
            payload = json.loads(await asyncio.to_thread(save_file.read_text, "utf-8"))
        finally:
            await asyncio.to_thread(save_file.unlink, True)

        tracks: list[SpotifyTrackInfo] = []
        for song in payload if isinstance(payload, list) else []:
            if not isinstance(song, dict):
                continue
            song_url = song.get("url")
            title = song.get("name")
            if not song_url or not title:
                continue
            artists = tuple(str(name) for name in song.get("artists") or [] if name)
            if not artists and song.get("artist"):
                artists = (str(song["artist"]),)
            track_number = song.get("track_number")
            tracks.append(
                SpotifyTrackInfo(
                    spotify_id=str(song.get("song_id") or song_url),
                    url=str(song_url),
                    title=str(title),
                    artists=artists or ("Unknown Artist",),
                    album=str(song.get("album_name") or "Unknown Album"),
                    track_number=int(track_number) if track_number else None,
                )
            )
        return tracks

    async def _add_songs(
        self,
        missing: list[ExpectedLibraryTrack],
        progress: TelegramProgress,
    ) -> list[ExpectedLibraryTrack]:
        async def on_progress(done: int, total: int) -> None:
            await progress.update(stage="Проверка библиотеки", detail=f"получаю данные альбомов: {done} из {total}")

        tracks = await self.spotify.add_songs([item.track for item in missing], on_progress)
        return [replace(item, track=track) for item, track in zip(missing, tracks)]

    def _expected_track(self, track: SpotifyTrackInfo) -> ExpectedLibraryTrack:
        relative_path = format_relative_path(
            self.settings.spotdl_output_template,
            artists=track.artists,
            album=track.album,
            title=track.title,
            track_number=track.track_number,
            output_ext=self.settings.spotdl_format,
        )
        return ExpectedLibraryTrack(track=track, relative_path=relative_path)

    async def _build_remote_index(
        self,
        expected: tuple[ExpectedLibraryTrack, ...],
    ) -> dict[str, dict[str, int]]:
        """Map album_dir -> {filename: size_bytes}."""
        album_dirs = sorted({album_dir_from_relative(item.relative_path) for item in expected})
        semaphore = asyncio.Semaphore(LIST_CONCURRENCY)
        dir_cache: dict[str, asyncio.Task[list[str] | None]] = {}

        async def list_one(album_dir: str) -> dict[str, int]:
            async with semaphore:
                files = await self.uploader.list_remote_files(album_dir)
                if files is not None:
                    return files
                # The folder may exist under a slightly different name
                # (case, unicode form, punctuation). Look it up loosely.
                resolved = await self._resolve_dir(album_dir, dir_cache)
                if resolved is None or resolved == album_dir:
                    return {}
                return await self.uploader.list_remote_files(resolved) or {}

        listings = await asyncio.gather(*(list_one(album_dir) for album_dir in album_dirs))
        return dict(zip(album_dirs, listings))

    async def _resolve_dir(
        self,
        relative_dir: str,
        dir_cache: dict[str, asyncio.Task[list[str] | None]],
    ) -> str | None:
        current = ""
        for part in PurePosixPath(relative_dir).parts:
            task = dir_cache.get(current)
            if task is None:
                task = asyncio.ensure_future(self.uploader.list_remote_dirs(current))
                dir_cache[current] = task
            names = await task
            if not names:
                return None
            if part in names:
                match = part
            else:
                part_norm = normalize_for_match(part)
                candidates = [name for name in names if part_norm and normalize_for_match(name) == part_norm]
                if len(candidates) != 1:
                    return None
                match = candidates[0]
            current = f"{current}/{match}" if current else match
        return current

    def _is_present(
        self,
        item: ExpectedLibraryTrack,
        remote_index: dict[str, dict[str, int]],
    ) -> bool:
        files = remote_index.get(album_dir_from_relative(item.relative_path)) or {}
        return any(size >= MIN_PRESENT_BYTES and item.matches_filename(name) for name, size in files.items())
