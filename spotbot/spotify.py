from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Awaitable, Callable
from urllib.parse import urlparse

import aiohttp

from .config import Settings
from .keyless import KeylessSpotify


KEYLESS_TIMEOUT = 45
# The most items spotapi asks for at once.
KEYLESS_PAGE = 343


class SearchKind(str, Enum):
    ALBUM = "album"
    TRACK = "track"
    PLAYLIST = "playlist"


@dataclass(frozen=True)
class SpotifyCandidate:
    kind: SearchKind
    title: str
    subtitle: str
    url: str


@dataclass(frozen=True)
class SpotifyRef:
    kind: SearchKind
    spotify_id: str


@dataclass(frozen=True)
class SpotifyTrackInfo:
    spotify_id: str
    url: str
    title: str
    artists: tuple[str, ...]
    album: str
    track_number: int | None
    album_id: str = ""
    # Metadata in the format of .spotdl files. Given this, spotdl does not ask Spotify about the
    # track, which otherwise takes it 3 slow lookups per track.
    song: dict | None = field(default=None, compare=False, repr=False)

    @property
    def artist(self) -> str:
        return self.artists[0] if self.artists else "Unknown Artist"


class SpotifySearchError(RuntimeError):
    pass


class SpotifySearchClient:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._token: str | None = None
        self._token_expires_at = 0.0
        self._keyless: KeylessSpotify | None = None

    async def search(self, kind: SearchKind, query: str) -> list[SpotifyCandidate]:
        # Spotify caps search at 10 results since the February 2026 API changes.
        limit = max(1, min(self.settings.spotify_search_limit, 10))
        if not self.settings.spotify_api_enabled:
            return await self._search_without_key(kind, query, limit)

        token = await self._get_token()
        params = {
            "q": query,
            "type": kind.value,
            "limit": str(limit),
        }
        if self.settings.spotify_market:
            params["market"] = self.settings.spotify_market

        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                "https://api.spotify.com/v1/search",
                params=params,
                headers={"Authorization": f"Bearer {token}"},
            ) as response:
                payload = await response.json(content_type=None)
                if response.status >= 400:
                    message = _spotify_error_message(payload)
                    raise SpotifySearchError(f"Spotify search failed: HTTP {response.status}: {message}")

        return _parse_candidates(kind, payload)

    async def _search_without_key(self, kind: SearchKind, query: str, limit: int) -> list[SpotifyCandidate]:
        data = await self._keyless_query(
            "searchDesktop",
            {
                "searchTerm": query,
                "offset": 0,
                # Album results lose their singles in parsing, so ask for plenty.
                "limit": max(limit, 30) if kind == SearchKind.ALBUM else limit,
                "numberOfTopResults": 5,
                "includeAudiobooks": True,
                "includeArtistHasConcertsField": False,
                "includePreReleases": True,
                "includeLocalConcertsField": False,
            },
        )
        return _parse_keyless_candidates(kind, data)[:limit]

    async def _keyless_query(self, operation: str, variables: dict) -> dict:
        # The session is taken out for the call and put back only on success: after a
        # timeout its thread may still be running, so the next call must not share it.
        keyless, self._keyless = self._keyless or KeylessSpotify(), None
        try:
            data = await asyncio.wait_for(asyncio.to_thread(keyless.query, operation, variables), KEYLESS_TIMEOUT)
        except asyncio.TimeoutError as exc:
            raise SpotifySearchError(f"no answer from Spotify in {KEYLESS_TIMEOUT}s, try again") from exc
        except Exception as exc:
            # spotapi keeps the reason (HTTP status, curl error) in .error, sometimes with a whole page.
            reason = str(getattr(exc, "error", None) or "")[:200]
            raise SpotifySearchError(
                f"request without an API key failed: {type(exc).__name__}: {exc} {reason}".rstrip()
            ) from exc
        self._keyless = keyless
        return data

    async def _keyless_list(self, operation: str, variables: dict, root: str, section: str) -> tuple[dict, list[dict]]:
        """Load an album or a playlist together with all of its items."""
        items: list[dict] = []
        while True:
            data = await self._keyless_query(operation, {**variables, "offset": len(items), "limit": KEYLESS_PAGE})
            found = data.get(root) or {}
            page = found.get(section) or {}
            items.extend(page.get("items") or [])
            if not page.get("items") or len(items) >= (page.get("totalCount") or 0):
                return found, items

    async def _list_tracks_without_key(self, ref: SpotifyRef) -> list[SpotifyTrackInfo]:
        if ref.kind == SearchKind.ALBUM:
            return await self._album_tracks_without_key(ref.spotify_id)
        if ref.kind == SearchKind.TRACK:
            # Only the album has everything the tags need, so take the track from there.
            data = await self._keyless_query("getTrack", {"uri": f"spotify:track:{ref.spotify_id}"})
            album_id = _uri_id((data.get("trackUnion") or {}).get("albumOfTrack"))
            tracks = await self._album_tracks_without_key(album_id) if album_id else []
            return [track for track in tracks if track.spotify_id == ref.spotify_id]
        _, items = await self._keyless_list(
            "fetchPlaylist",
            {"uri": f"spotify:playlist:{ref.spotify_id}", "enableWatchFeedEntrypoint": False},
            "playlistV2",
            "content",
        )
        return _tracks_from_keyless_playlist(items)

    async def _album_tracks_without_key(self, album_id: str) -> list[SpotifyTrackInfo]:
        album, items = await self._keyless_list(
            "getAlbum", {"locale": "", "uri": f"spotify:album:{album_id}"}, "albumUnion", "tracksV2"
        )
        return _tracks_from_keyless_album(album, items)

    async def add_songs(
        self,
        tracks: list[SpotifyTrackInfo],
        on_progress: Callable[[int, int], Awaitable[None]],
    ) -> list[SpotifyTrackInfo]:
        """Fill in `song` for keyless playlist tracks: a playlist says too little about their albums."""
        album_ids = list(dict.fromkeys(track.album_id for track in tracks if track.album_id and not track.song))
        songs: dict[str, dict | None] = {}
        failures = 0
        for index, album_id in enumerate(album_ids, start=1):
            await on_progress(index, len(album_ids))
            try:
                album_tracks = await self._album_tracks_without_key(album_id)
            except Exception:
                # Not fatal: spotdl looks up tracks without a song itself, just slower.
                failures += 1
                if failures == 3:
                    break
                continue
            failures = 0
            songs.update((track.spotify_id, track.song) for track in album_tracks)
        return [replace(track, song=track.song or songs.get(track.spotify_id)) for track in tracks]

    async def list_tracks(self, url: str) -> list[SpotifyTrackInfo]:
        ref = parse_spotify_url(url)
        if ref is None:
            raise SpotifySearchError(f"Not a Spotify album/track/playlist URL: {url}")
        if not self.settings.spotify_api_enabled:
            return await self._list_tracks_without_key(ref)

        if ref.kind == SearchKind.ALBUM:
            return await self._list_album_tracks(ref.spotify_id)
        if ref.kind == SearchKind.TRACK:
            track = await self._get_track(ref.spotify_id)
            return [track] if track else []
        return await self._list_playlist_tracks(ref.spotify_id)

    async def _list_album_tracks(self, album_id: str) -> list[SpotifyTrackInfo]:
        album = await self._api_get(f"https://api.spotify.com/v1/albums/{album_id}")
        album_name = album.get("name") or "Unknown Album"
        album_artists = _name_list(album.get("artists"))

        tracks: list[SpotifyTrackInfo] = []
        for item in await self._paginate(album.get("tracks", {})):
            track = _track_from_album_item(item, album_name=album_name, album_artists=album_artists)
            if track:
                tracks.append(track)
        return tracks

    async def _list_playlist_tracks(self, playlist_id: str) -> list[SpotifyTrackInfo]:
        # February 2026 API: /tracks was replaced by /items and the entry field
        # "track" was renamed to "item". Try the new route first, then the old one.
        base = f"https://api.spotify.com/v1/playlists/{playlist_id}"
        try:
            payload = await self._api_get(f"{base}/items", params={"limit": "50"})
        except SpotifySearchError:
            payload = await self._api_get(f"{base}/tracks", params={"limit": "100"})
        tracks: list[SpotifyTrackInfo] = []
        for item in await self._paginate(payload):
            raw = (item.get("item") or item.get("track")) if isinstance(item, dict) else None
            track = _track_from_full_item(raw)
            if track:
                tracks.append(track)
        return tracks

    async def _get_track(self, track_id: str) -> SpotifyTrackInfo | None:
        payload = await self._api_get(f"https://api.spotify.com/v1/tracks/{track_id}")
        return _track_from_full_item(payload)

    async def _paginate(self, first_page: dict) -> list[dict]:
        items = list(first_page.get("items") or [])
        next_url = first_page.get("next")
        while next_url:
            page = await self._api_get(next_url)
            items.extend(page.get("items") or [])
            next_url = page.get("next")
        return [item for item in items if item]

    async def _api_get(self, url: str, params: dict[str, str] | None = None) -> dict:
        token = await self._get_token()
        timeout = aiohttp.ClientTimeout(total=30)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                url,
                params=params,
                headers={"Authorization": f"Bearer {token}"},
            ) as response:
                payload = await response.json(content_type=None)
                if response.status >= 400:
                    message = _spotify_error_message(payload)
                    raise SpotifySearchError(f"Spotify API failed: HTTP {response.status}: {message}")
                if not isinstance(payload, dict):
                    raise SpotifySearchError("Spotify API returned an unexpected payload")
                return payload

    async def _get_token(self) -> str:
        now = time.monotonic()
        if self._token and now < self._token_expires_at - 60:
            return self._token

        assert self.settings.spotify_client_id is not None
        assert self.settings.spotify_client_secret is not None

        timeout = aiohttp.ClientTimeout(total=20)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                "https://accounts.spotify.com/api/token",
                data={"grant_type": "client_credentials"},
                auth=aiohttp.BasicAuth(self.settings.spotify_client_id, self.settings.spotify_client_secret),
            ) as response:
                payload = await response.json(content_type=None)
                if response.status >= 400:
                    message = _spotify_error_message(payload)
                    raise SpotifySearchError(f"Spotify token request failed: HTTP {response.status}: {message}")

        self._token = payload["access_token"]
        self._token_expires_at = now + int(payload.get("expires_in", 3600))
        return self._token


def search_kind_from_text(value: str, default: str = "album") -> SearchKind:
    normalized = value.lower().strip()
    aliases = {
        "album": SearchKind.ALBUM,
        "albums": SearchKind.ALBUM,
        "альбом": SearchKind.ALBUM,
        "track": SearchKind.TRACK,
        "tracks": SearchKind.TRACK,
        "song": SearchKind.TRACK,
        "песня": SearchKind.TRACK,
        "трек": SearchKind.TRACK,
        "playlist": SearchKind.PLAYLIST,
        "playlists": SearchKind.PLAYLIST,
        "плейлист": SearchKind.PLAYLIST,
    }
    return aliases.get(normalized, aliases.get(default.lower(), SearchKind.ALBUM))


def split_prefixed_query(text: str, default: str = "album") -> tuple[SearchKind, str]:
    value = text.strip()
    lowered = value.lower()
    for prefix in ("album:", "альбом:", "track:", "трек:", "song:", "песня:", "playlist:", "плейлист:"):
        if lowered.startswith(prefix):
            kind = search_kind_from_text(prefix[:-1], default)
            return kind, value[len(prefix) :].strip()
    return search_kind_from_text(default, "album"), value


def _parse_candidates(kind: SearchKind, payload: dict) -> list[SpotifyCandidate]:
    items = payload.get(f"{kind.value}s", {}).get("items", [])
    candidates: list[SpotifyCandidate] = []
    for item in items:
        if not item:
            continue
        url = item.get("external_urls", {}).get("spotify")
        if not url:
            continue

        if kind == SearchKind.ALBUM:
            artists = _names(item.get("artists", []))
            release_year = str(item.get("release_date", ""))[:4]
            tracks = item.get("total_tracks")
            parts = [artists, release_year, f"{tracks} tracks" if tracks else ""]
            subtitle = " · ".join(part for part in parts if part)
            title = item.get("name") or "Untitled album"
        elif kind == SearchKind.TRACK:
            artists = _names(item.get("artists", []))
            album = (item.get("album") or {}).get("name")
            parts = [artists, album]
            subtitle = " · ".join(part for part in parts if part)
            title = item.get("name") or "Untitled track"
        else:
            owner = (item.get("owner") or {}).get("display_name")
            tracks = (item.get("items") or item.get("tracks") or {}).get("total")
            parts = [f"by {owner}" if owner else "", f"{tracks} tracks" if tracks else ""]
            subtitle = " · ".join(part for part in parts if part)
            title = item.get("name") or "Untitled playlist"

        candidates.append(SpotifyCandidate(kind=kind, title=title, subtitle=subtitle, url=url))
    return candidates


def _parse_keyless_candidates(kind: SearchKind, data: dict) -> list[SpotifyCandidate]:
    found = data.get("searchV2")
    if not isinstance(found, dict):
        raise SpotifySearchError("Spotify returned an unexpected payload")

    section, typename = {
        SearchKind.ALBUM: ("albumsV2", "Album"),
        SearchKind.TRACK: ("tracksV2", "Track"),
        SearchKind.PLAYLIST: ("playlists", "Playlist"),
    }[kind]
    items = [(item.get("item") or item).get("data") or {} for item in (found.get(section) or {}).get("items") or []]
    items = [data for data in items if data.get("__typename") == typename and data.get("uri")]
    if kind == SearchKind.ALBUM:
        # Spotify files singles under albums, where they crowd out the real ones; songs have their
        # own search mode. Compilations stay: soundtracks and "best of" can only be found here.
        items = [data for data in items if data.get("type") != "SINGLE"] or items

    candidates: list[SpotifyCandidate] = []
    for data in items:
        artists = ", ".join(_keyless_artists(data))
        if kind == SearchKind.ALBUM:
            year = (data.get("date") or {}).get("year")
            label = {"SINGLE": "сингл", "EP": "EP", "COMPILATION": "сборник"}.get(data.get("type"), "")
            parts = [artists, str(year) if year else "", label]
        elif kind == SearchKind.TRACK:
            parts = [artists, (data.get("albumOfTrack") or {}).get("name")]
        else:
            owner = ((data.get("ownerV2") or {}).get("data") or {}).get("name")
            parts = [f"by {owner}" if owner else ""]

        candidates.append(
            SpotifyCandidate(
                kind=kind,
                title=data.get("name") or f"Untitled {kind.value}",
                subtitle=" · ".join(part for part in parts if part),
                url=f"https://open.spotify.com/{kind.value}/{_uri_id(data)}",
            )
        )
    return candidates


def _tracks_from_keyless_album(album: dict, items: list[dict]) -> list[SpotifyTrackInfo]:
    if album.get("__typename") != "Album":
        raise SpotifySearchError("Spotify album not found")

    album_id = _uri_id(album)
    album_name = album.get("name") or "Unknown Album"
    album_artists = _keyless_artists(album)
    date = ((album.get("date") or {}).get("isoString") or "").split("T")[0]
    covers = (album.get("coverArt") or {}).get("sources") or []
    copyrights = (album.get("copyright") or {}).get("items") or []

    tracks: list[SpotifyTrackInfo] = []
    for item in items:
        track = item.get("track") or {}
        spotify_id, title = _uri_id(track), track.get("name")
        if not spotify_id or not title:
            continue
        url = f"https://open.spotify.com/track/{spotify_id}"
        artists = _keyless_artists(track) or album_artists or ("Unknown Artist",)
        track_number = track.get("trackNumber")
        tracks.append(
            SpotifyTrackInfo(
                spotify_id=spotify_id,
                url=url,
                title=title,
                artists=artists,
                album=album_name,
                track_number=track_number,
                album_id=album_id,
                # Same values spotdl would find itself; it looks a track up again if any of
                # genres, disc_count, tracks_count, track_number, album_id, album_artist is None.
                song={
                    "name": title,
                    "artists": list(artists),
                    "artist": artists[0],
                    "genres": [],
                    "disc_number": track.get("discNumber") or 1,
                    "disc_count": (album.get("discs") or {}).get("totalCount") or 1,
                    "album_name": album_name,
                    "album_artist": (album_artists or artists)[0],
                    "duration": ((track.get("duration") or {}).get("totalMilliseconds") or 0) // 1000,
                    "year": int(date[:4] or 0),
                    "date": date,
                    "track_number": track_number,
                    "tracks_count": len(items),
                    "song_id": spotify_id,
                    "explicit": (track.get("contentRating") or {}).get("label") == "EXPLICIT",
                    "publisher": album.get("label") or "",
                    "url": url,
                    "isrc": "",
                    "cover_url": max(covers, key=lambda cover: cover.get("width") or 0)["url"] if covers else None,
                    "copyright_text": copyrights[0].get("text") if copyrights else None,
                    "album_id": album_id,
                    "album_type": (album.get("type") or "album").lower(),
                },
            )
        )
    return tracks


def _tracks_from_keyless_playlist(items: list[dict]) -> list[SpotifyTrackInfo]:
    tracks: list[SpotifyTrackInfo] = []
    for item in items:
        track = (item.get("itemV2") or {}).get("data") or {}
        spotify_id, title = _uri_id(track), track.get("name")
        # Playlists may also hold podcast episodes, local files and removed tracks.
        if track.get("__typename") != "Track" or not spotify_id or not title:
            continue
        album = track.get("albumOfTrack") or {}
        tracks.append(
            SpotifyTrackInfo(
                spotify_id=spotify_id,
                url=f"https://open.spotify.com/track/{spotify_id}",
                title=title,
                artists=_keyless_artists(track) or ("Unknown Artist",),
                album=album.get("name") or "Unknown Album",
                track_number=track.get("trackNumber"),
                album_id=_uri_id(album),
            )
        )
    return tracks


def _keyless_artists(entity: dict) -> tuple[str, ...]:
    return _name_list([artist.get("profile") or {} for artist in (entity.get("artists") or {}).get("items") or []])


def _uri_id(entity: dict | None) -> str:
    return ((entity or {}).get("uri") or "").rsplit(":", 1)[-1]


def parse_spotify_url(value: str) -> SpotifyRef | None:
    text = value.strip()
    uri_match = re.fullmatch(r"spotify:(album|track|playlist):([A-Za-z0-9]+)", text)
    if uri_match:
        return SpotifyRef(kind=SearchKind(uri_match.group(1)), spotify_id=uri_match.group(2))

    parsed = urlparse(text)
    host = parsed.netloc.lower()
    if host not in {"open.spotify.com", "play.spotify.com"}:
        return None

    parts = [part for part in parsed.path.split("/") if part]
    if parts and parts[0].startswith("intl-"):
        parts = parts[1:]
    if len(parts) < 2:
        return None

    kind_raw, spotify_id = parts[0], parts[1]
    if kind_raw not in {"album", "track", "playlist"}:
        return None
    if not re.fullmatch(r"[A-Za-z0-9]+", spotify_id):
        return None
    return SpotifyRef(kind=SearchKind(kind_raw), spotify_id=spotify_id)


def _track_from_album_item(
    item: dict | None,
    *,
    album_name: str,
    album_artists: tuple[str, ...],
) -> SpotifyTrackInfo | None:
    if not item or item.get("is_local"):
        return None
    spotify_id = item.get("id")
    url = (item.get("external_urls") or {}).get("spotify")
    title = item.get("name")
    if not spotify_id or not url or not title:
        return None
    track_number = item.get("track_number")
    return SpotifyTrackInfo(
        spotify_id=spotify_id,
        url=url,
        title=title,
        artists=_name_list(item.get("artists")) or album_artists or ("Unknown Artist",),
        album=album_name,
        track_number=int(track_number) if track_number else None,
    )


def _track_from_full_item(item: dict | None) -> SpotifyTrackInfo | None:
    if not item or item.get("is_local"):
        return None
    item_type = item.get("type")
    if item_type and item_type != "track":
        return None

    spotify_id = item.get("id")
    url = (item.get("external_urls") or {}).get("spotify")
    title = item.get("name")
    if not spotify_id or not url or not title:
        return None

    album = item.get("album") or {}
    album_name = album.get("name") or "Unknown Album"
    track_number = item.get("track_number")
    return SpotifyTrackInfo(
        spotify_id=spotify_id,
        url=url,
        title=title,
        artists=_name_list(item.get("artists")) or ("Unknown Artist",),
        album=album_name,
        track_number=int(track_number) if track_number else None,
    )


def _name_list(items: list[dict] | None) -> tuple[str, ...]:
    return tuple(item["name"] for item in items or [] if item and item.get("name"))


def _names(items: list[dict]) -> str:
    return ", ".join(item.get("name", "") for item in items if item.get("name"))


def _spotify_error_message(payload: object) -> str:
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, dict):
            return str(error.get("message") or error)
        if error:
            return str(error)
    return "unknown Spotify error"
