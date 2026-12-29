from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass
from enum import Enum
from urllib.parse import urlparse

import aiohttp

from .config import Settings


# spotapi has no overall time limit of its own: on a bad network a search could hang for minutes.
KEYLESS_HTTP_TIMEOUT = 8
KEYLESS_SCRIPT_TIMEOUT = 20
KEYLESS_SEARCH_TIMEOUT = 45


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
        self._keyless: _KeylessSearch | None = None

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
        # The session is taken out for the call and put back only on success: after a
        # timeout its thread may still be running, so the next search must not share it.
        keyless, self._keyless = self._keyless or _KeylessSearch(), None
        try:
            candidates = await asyncio.wait_for(
                asyncio.to_thread(keyless.search, kind, query, limit),
                timeout=KEYLESS_SEARCH_TIMEOUT,
            )
        except asyncio.TimeoutError as exc:
            raise SpotifySearchError(f"no answer from Spotify in {KEYLESS_SEARCH_TIMEOUT}s, try again") from exc
        except SpotifySearchError:
            raise
        except Exception as exc:
            # spotapi keeps the reason (HTTP status, curl error) in .error, sometimes with a whole page.
            reason = str(getattr(exc, "error", None) or "")[:200]
            raise SpotifySearchError(
                f"search without an API key failed: {type(exc).__name__}: {exc} {reason}".rstrip()
            ) from exc
        self._keyless = keyless
        return candidates

    async def list_tracks(self, url: str) -> list[SpotifyTrackInfo]:
        if not self.settings.spotify_api_enabled:
            raise SpotifySearchError("SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET are required for library checks")

        ref = parse_spotify_url(url)
        if ref is None:
            raise SpotifySearchError(f"Not a Spotify album/track/playlist URL: {url}")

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


class _KeylessSearch:
    """Search without an API key, as an anonymous visitor of the Spotify web player.

    spotdl opens links the same way and through the same library (spotapi). The access is
    unofficial: if Spotify changes it, both break and need newer spotapi/spotdl versions.
    Blocking and not thread-safe.
    """

    _SCRIPTS_URL = "https://open.spotifycdn.com/cdn/build/web-player/"
    _HASH_PREFIX = '"searchDesktop","query","'

    def __init__(self) -> None:
        self._song = None  # spotapi.Song: the only spotapi class with a raw search response

    def search(self, kind: SearchKind, query: str, limit: int) -> list[SpotifyCandidate]:
        try:
            return self._search(kind, query, limit)
        except ImportError as exc:
            raise SpotifySearchError(
                f"search without an API key needs spotapi, run pip install -r requirements.txt ({exc})"
            ) from exc
        except Exception:
            # Stale session, a new web player release or a network hiccup: retry once from scratch.
            self._song = None
            return self._search(kind, query, limit)

    def _search(self, kind: SearchKind, query: str, limit: int) -> list[SpotifyCandidate]:
        if self._song is None:
            self._song = self._open_session()
        payload = self._song.query_songs(query, limit=limit)
        return _parse_keyless_candidates(kind, payload)[:limit]

    def _open_session(self):
        # Imported here because it takes ~45 MB of RAM and is not needed with an API key.
        import spotapi
        from spotapi.http.request import TLSClient

        client = TLSClient("chrome120", "", auto_retries=1)
        client.timeout = KEYLESS_HTTP_TIMEOUT
        song = spotapi.Song(client=client)
        song.base.get_session()
        song.base.raw_hashes = f'{self._HASH_PREFIX}{self._find_query_hash(song.base)}"'
        return song

    def _find_query_hash(self, base) -> str:
        """Find the id of the search query in the web player scripts.

        Left alone, spotapi downloads all ~70 scripts for it, which takes 5 s at best.
        The id is in the script of the search page, so that one goes first.
        """
        from spotapi.utils.strings import combine_chunks, extract_mappings

        def load(url: str) -> str:
            # The main script is over 1 MB, a slow link needs more than the usual timeout.
            return str(base.client.get(url, timeout=KEYLESS_SCRIPT_TIMEOUT).response)

        script = load(str(base.js_pack))
        if self._HASH_PREFIX not in script:
            str_mapping, hash_mapping = extract_mappings(script)
            names = combine_chunks(hash_mapping, str_mapping)
            for name in sorted(names, key=lambda name: "search" not in name):
                script = load(self._SCRIPTS_URL + name)
                if self._HASH_PREFIX in script:
                    break
            else:
                raise SpotifySearchError("search query not found in the web player, spotapi may need an update")
        return script.split(self._HASH_PREFIX, 1)[1].split('"', 1)[0]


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


def _parse_keyless_candidates(kind: SearchKind, payload: dict) -> list[SpotifyCandidate]:
    found = (payload.get("data") or {}).get("searchV2")
    if not isinstance(found, dict):
        raise SpotifySearchError("Spotify returned an unexpected payload")

    section, typename = {
        SearchKind.ALBUM: ("albumsV2", "Album"),
        SearchKind.TRACK: ("tracksV2", "Track"),
        SearchKind.PLAYLIST: ("playlists", "Playlist"),
    }[kind]
    candidates: list[SpotifyCandidate] = []
    for item in (found.get(section) or {}).get("items") or []:
        data = (item.get("item") or item).get("data") or {}
        if data.get("__typename") != typename or not data.get("uri"):
            continue

        artists = _names([artist.get("profile") or {} for artist in (data.get("artists") or {}).get("items") or []])
        if kind == SearchKind.ALBUM:
            year = (data.get("date") or {}).get("year")
            # Track counts are not in this response; the type at least tells singles from albums.
            parts = [artists, str(year) if year else "", (data.get("type") or "").lower()]
        elif kind == SearchKind.TRACK:
            parts = [artists, (data.get("albumOfTrack") or {}).get("name")]
        else:
            owner = ((data.get("ownerV2") or {}).get("data") or {}).get("name")
            parts = [f"by {owner}" if owner else ""]

        spotify_id = data["uri"].rsplit(":", 1)[-1]
        candidates.append(
            SpotifyCandidate(
                kind=kind,
                title=data.get("name") or f"Untitled {kind.value}",
                subtitle=" · ".join(part for part in parts if part),
                url=f"https://open.spotify.com/{kind.value}/{spotify_id}",
            )
        )
    return candidates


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
