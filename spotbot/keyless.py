from __future__ import annotations

import json
import re


# spotapi has no overall time limit of its own: on a bad network a request could hang for minutes.
HTTP_TIMEOUT = 8
SCRIPT_TIMEOUT = 20

_QUERY_URL = "https://api-partner.spotify.com/pathfinder/v1/query"
_SCRIPTS_URL = "https://open.spotifycdn.com/cdn/build/web-player/"
_QUERY_ID_RE = re.compile(r'"(\w+)","query","([0-9a-f]{64})"')


class KeylessError(RuntimeError):
    pass


class KeylessSpotify:
    """Spotify without an API key, as an anonymous visitor of the web player.

    spotdl opens links the same way and through the same library (spotapi). The access is
    unofficial: if Spotify changes it, both break and need newer spotapi/spotdl versions.
    Blocking and not thread-safe.
    """

    def __init__(self) -> None:
        self._session = None  # spotapi BaseClient: gets the anonymous tokens and keeps them fresh
        self._query_ids: dict[str, str] = {}
        self._scripts: list[str] = []

    def query(self, operation: str, variables: dict) -> dict:
        """Run one of the web player's own queries and return its `data`."""
        try:
            return self._query(operation, variables)
        except ImportError as exc:
            raise KeylessError(f"spotapi is missing, run pip install -r requirements.txt ({exc})") from exc
        except Exception:
            # Stale session, a new web player release or a network hiccup: retry once from scratch.
            self._session = None
            return self._query(operation, variables)

    def _query(self, operation: str, variables: dict) -> dict:
        if self._session is None:
            self._open_session()
        extensions = {"persistedQuery": {"version": 1, "sha256Hash": self._query_id(operation)}}
        response = self._session.client.post(
            _QUERY_URL,
            params={
                "operationName": operation,
                "variables": json.dumps(variables),
                "extensions": json.dumps(extensions),
            },
            authenticate=True,
        )
        payload = response.response
        if response.fail or not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
            # The payload may be a whole HTML page.
            raise KeylessError(f"{operation}: HTTP {response.status_code}: {str(payload)[:200]}")
        return payload["data"]

    def _open_session(self) -> None:
        # Imported here because it takes ~45 MB of RAM and is not needed with an API key.
        from spotapi.client import BaseClient
        from spotapi.http.request import TLSClient
        from spotapi.utils.strings import combine_chunks, extract_mappings

        client = TLSClient("chrome120", "", auto_retries=1)
        client.timeout = HTTP_TIMEOUT
        session = BaseClient(client)
        session.get_session()
        # The main script has the ids of most queries and the names of all other scripts.
        script = _load_script(session, str(session.js_pack))
        str_mapping, hash_mapping = extract_mappings(script)
        self._scripts = sorted(combine_chunks(hash_mapping, str_mapping), key=lambda name: "search" not in name)
        self._query_ids = dict(_QUERY_ID_RE.findall(script))
        self._session = session

    def _query_id(self, operation: str) -> str:
        # Left alone, spotapi downloads all ~70 scripts for every object it creates. Of the queries
        # used here only search is outside the main script, so the search page scripts go first.
        while operation not in self._query_ids and self._scripts:
            script = _load_script(self._session, _SCRIPTS_URL + self._scripts.pop(0))
            self._query_ids.update(_QUERY_ID_RE.findall(script))
        if operation not in self._query_ids:
            raise KeylessError(f"{operation} not found in the web player, spotapi may need an update")
        return self._query_ids[operation]


def _load_script(session, url: str) -> str:
    # The main script is over 1 MB, a slow link needs more than the usual timeout.
    return str(session.client.get(url, timeout=SCRIPT_TIMEOUT).response)
