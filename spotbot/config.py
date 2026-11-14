from __future__ import annotations

import os
import shlex
from dataclasses import dataclass
from pathlib import Path


def _get_required(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Environment variable {name} is required")
    return value


def _split_ints(value: str) -> set[int]:
    ids: set[int] = set()
    for item in value.replace(";", ",").split(","):
        item = item.strip()
        if item:
            ids.add(int(item))
    return ids


@dataclass(frozen=True)
class Settings:
    bot_token: str
    allowed_user_ids: set[int]

    downloads_dir: Path = Path("/tmp/spotbot-downloads")
    keep_workdir: bool = False
    max_concurrent_jobs: int = 1
    status_update_interval: float = 4.0

    spotdl_binary: str = "spotdl"
    spotdl_format: str = "mp3"
    spotdl_bitrate: str | None = None
    spotdl_output_template: str = "{artist}/{album}/{track-number} - {title}.{output-ext}"
    spotdl_extra_args: tuple[str, ...] = ()

    ytdlp_binary: str = "yt-dlp"
    ytdlp_audio_format: str = "mp3"
    ytdlp_audio_quality: str = "0"
    ytdlp_extra_args: tuple[str, ...] = ()

    rclone_binary: str = "rclone"
    rclone_remote: str = "teldrive:Music"
    rclone_transfers: int = 4
    rclone_checkers: int = 8
    rclone_extra_args: tuple[str, ...] = ()
    rclone_rc_addr: str | None = None
    rclone_rc_user: str | None = None
    rclone_rc_pass: str | None = None
    rclone_refresh_dir: str | None = None
    rclone_refresh_recursive: bool = True

    navidrome_url: str | None = None
    navidrome_user: str | None = None
    navidrome_password: str | None = None
    navidrome_client_name: str = "spotbot"
    navidrome_api_version: str = "1.16.1"

    spotify_client_id: str | None = None
    spotify_client_secret: str | None = None
    spotify_market: str | None = None
    spotify_search_limit: int = 5
    default_search_kind: str = "album"

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            bot_token=_get_required("BOT_TOKEN"),
            allowed_user_ids=_split_ints(_get_required("ALLOWED_USER_IDS")),
            downloads_dir=Path(os.getenv("DOWNLOADS_DIR", "/tmp/spotbot-downloads")),
            keep_workdir=os.getenv("KEEP_WORKDIR", "").lower() in {"1", "true", "yes"},
            max_concurrent_jobs=int(os.getenv("MAX_CONCURRENT_JOBS", "1")),
            status_update_interval=float(os.getenv("STATUS_UPDATE_INTERVAL", "4")),
            spotdl_binary=os.getenv("SPOTDL_BINARY", "spotdl"),
            spotdl_format=os.getenv("SPOTDL_FORMAT", "mp3"),
            spotdl_bitrate=os.getenv("SPOTDL_BITRATE") or None,
            spotdl_output_template=os.getenv(
                "SPOTDL_OUTPUT_TEMPLATE",
                "{artist}/{album}/{track-number} - {title}.{output-ext}",
            ),
            spotdl_extra_args=tuple(shlex.split(os.getenv("SPOTDL_EXTRA_ARGS", ""))),
            ytdlp_binary=os.getenv("YTDLP_BINARY", "yt-dlp"),
            ytdlp_audio_format=os.getenv("YTDLP_AUDIO_FORMAT", "mp3"),
            ytdlp_audio_quality=os.getenv("YTDLP_AUDIO_QUALITY", "0"),
            ytdlp_extra_args=tuple(shlex.split(os.getenv("YTDLP_EXTRA_ARGS", ""))),
            rclone_binary=os.getenv("RCLONE_BINARY", "rclone"),
            rclone_remote=os.getenv("RCLONE_REMOTE", "teldrive:Music"),
            rclone_transfers=int(os.getenv("RCLONE_TRANSFERS", "4")),
            rclone_checkers=int(os.getenv("RCLONE_CHECKERS", "8")),
            rclone_extra_args=tuple(shlex.split(os.getenv("RCLONE_EXTRA_ARGS", ""))),
            rclone_rc_addr=os.getenv("RCLONE_RC_ADDR") or None,
            rclone_rc_user=os.getenv("RCLONE_RC_USER") or None,
            rclone_rc_pass=os.getenv("RCLONE_RC_PASS") or None,
            rclone_refresh_dir=os.getenv("RCLONE_REFRESH_DIR") or None,
            rclone_refresh_recursive=os.getenv("RCLONE_REFRESH_RECURSIVE", "1").lower() in {"1", "true", "yes"},
            navidrome_url=os.getenv("NAVIDROME_URL") or None,
            navidrome_user=os.getenv("NAVIDROME_USER") or None,
            navidrome_password=os.getenv("NAVIDROME_PASSWORD") or None,
            navidrome_client_name=os.getenv("NAVIDROME_CLIENT_NAME", "spotbot"),
            navidrome_api_version=os.getenv("NAVIDROME_API_VERSION", "1.16.1"),
            spotify_client_id=os.getenv("SPOTIFY_CLIENT_ID") or None,
            spotify_client_secret=os.getenv("SPOTIFY_CLIENT_SECRET") or None,
            spotify_market=os.getenv("SPOTIFY_MARKET") or None,
            spotify_search_limit=int(os.getenv("SPOTIFY_SEARCH_LIMIT", "5")),
            default_search_kind=os.getenv("DEFAULT_SEARCH_KIND", "album").lower(),
        )

    @property
    def navidrome_enabled(self) -> bool:
        return bool(self.navidrome_url and self.navidrome_user and self.navidrome_password)

    @property
    def spotify_search_enabled(self) -> bool:
        return bool(self.spotify_client_id and self.spotify_client_secret)

    @property
    def rclone_refresh_enabled(self) -> bool:
        return bool(self.rclone_rc_addr)
