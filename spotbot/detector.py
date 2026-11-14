from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from urllib.parse import urlparse


class SourceKind(str, Enum):
    SPOTDL = "spotdl"
    YTDLP = "yt-dlp"


@dataclass(frozen=True)
class MusicRequest:
    raw_text: str
    source_kind: SourceKind
    label: str


def detect_request(text: str) -> MusicRequest:
    value = text.strip()
    if _is_youtube_url(value):
        return MusicRequest(raw_text=value, source_kind=SourceKind.YTDLP, label="YouTube")

    if _looks_like_url(value):
        return MusicRequest(raw_text=value, source_kind=SourceKind.SPOTDL, label="Spotify/URL")

    return MusicRequest(raw_text=value, source_kind=SourceKind.SPOTDL, label="search")


def _looks_like_url(value: str) -> bool:
    parsed = urlparse(value)
    return parsed.scheme in {"http", "https"} and bool(parsed.netloc)


def _is_youtube_url(value: str) -> bool:
    parsed = urlparse(value)
    host = parsed.netloc.lower()
    return host in {"youtu.be", "youtube.com", "www.youtube.com", "music.youtube.com", "m.youtube.com"}
