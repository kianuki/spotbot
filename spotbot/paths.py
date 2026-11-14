from __future__ import annotations

import re
import unicodedata
from pathlib import PurePosixPath

# Variables we can predict without a full spotdl Song object.
SUPPORTED_TEMPLATE_VARS = {
    "{title}",
    "{artists}",
    "{artist}",
    "{album}",
    "{track-number}",
    "{output-ext}",
}

_ALL_TEMPLATE_VARS = {
    "{title}",
    "{artists}",
    "{artist}",
    "{album}",
    "{album-artist}",
    "{genre}",
    "{disc-number}",
    "{disc-count}",
    "{duration}",
    "{year}",
    "{original-date}",
    "{track-number}",
    "{tracks-count}",
    "{isrc}",
    "{track-id}",
    "{publisher}",
    "{list-length}",
    "{list-position}",
    "{list-name}",
    "{output-ext}",
}

_MEDIA_EXT_RE = re.compile(r"\.(aac|alac|flac|m4a|mp3|ogg|opus|wav)$", re.IGNORECASE)
_TRACK_PREFIX_RE = re.compile(r"^(\d{1,3})\s*[-_. ]\s*(?=\S)")


def sanitize_string(value: str) -> str:
    """Match spotdl.utils.formatter.sanitize_string for path compatibility."""
    output = "".join(char for char in value if char not in "/?\\*|<>")
    output = re.sub(r"\s{2,}", " ", output)
    return output.replace('"', "'").replace(":", "-")


def _sanitize_part(part: str) -> str:
    """Match spotdl.utils.formatter.create_path_object: trims leading/trailing dots."""
    match = re.search(r"[^\.*](.*)[^\.*$]", part)
    return match.group(0) if match else part


def template_is_predictable(template: str) -> bool:
    used = {var for var in _ALL_TEMPLATE_VARS if var in template}
    return used.issubset(SUPPORTED_TEMPLATE_VARS)


def format_relative_path(
    template: str,
    *,
    artists: tuple[str, ...] | list[str],
    album: str,
    title: str,
    track_number: int | None,
    output_ext: str,
) -> str:
    """Build a relative path the same way spotdl would for the default template vars."""
    artist_list = [name for name in artists if name] or ["Unknown Artist"]
    track_number_value = f"{int(track_number):02d}" if track_number else ""
    values = {
        "{title}": sanitize_string(title),
        "{artists}": sanitize_string(", ".join(artist_list)),
        "{artist}": sanitize_string(artist_list[0]),
        "{album}": sanitize_string(album),
        "{track-number}": track_number_value,
        "{output-ext}": output_ext,
    }

    formatted = template
    if not any(var in formatted for var in _ALL_TEMPLATE_VARS):
        formatted += "/{artists} - {title}.{output-ext}"
    if formatted.endswith("/"):
        formatted += "/{artists} - {title}.{output-ext}"
    if not formatted.endswith(".{output-ext}"):
        formatted += ".{output-ext}"

    for key, value in values.items():
        formatted = formatted.replace(key, value)

    parts = [_sanitize_part(part) for part in PurePosixPath(formatted).parts]
    return str(PurePosixPath(*parts))


def album_dir_from_relative(relative_path: str) -> str:
    parent = PurePosixPath(relative_path).parent
    return "" if parent == PurePosixPath(".") else str(parent)


def normalize_for_match(value: str) -> str:
    """Loose comparison key: letters and digits of any script, case-insensitive."""
    value = unicodedata.normalize("NFKC", value).casefold()
    return "".join(char for char in value if char.isalnum())


def strip_media_ext(name: str) -> str:
    return _MEDIA_EXT_RE.sub("", name)


def split_track_prefix(stem: str) -> tuple[int | None, str]:
    """'07 - Title' -> (7, 'Title'); no leading number -> (None, stem)."""
    match = _TRACK_PREFIX_RE.match(stem)
    if not match:
        return None, stem
    return int(match.group(1)), stem[match.end() :]
