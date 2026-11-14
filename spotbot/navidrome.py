from __future__ import annotations

import hashlib
import secrets
from urllib.parse import urljoin

import aiohttp

from .config import Settings
from .progress import TelegramProgress


class NavidromeClient:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def quick_scan(self, progress: TelegramProgress) -> None:
        if not self.settings.navidrome_enabled:
            await progress.update(
                stage="Quick Scan Navidrome",
                detail="пропущено: NAVIDROME_URL, NAVIDROME_USER или NAVIDROME_PASSWORD не заданы",
                force=True,
            )
            return

        assert self.settings.navidrome_url is not None
        assert self.settings.navidrome_user is not None
        assert self.settings.navidrome_password is not None

        await progress.update(
            stage="Quick Scan Navidrome",
            detail="отправляю запрос startScan.view",
            force=True,
        )

        salt = secrets.token_hex(8)
        token = hashlib.md5((self.settings.navidrome_password + salt).encode()).hexdigest()
        url = urljoin(self.settings.navidrome_url.rstrip("/") + "/", "rest/startScan.view")
        params = {
            "u": self.settings.navidrome_user,
            "t": token,
            "s": salt,
            "v": self.settings.navidrome_api_version,
            "c": self.settings.navidrome_client_name,
            "f": "json",
            "fullScan": "false",
        }

        timeout = aiohttp.ClientTimeout(total=30)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, params=params) as response:
                body = await response.text()
                if response.status >= 400:
                    raise RuntimeError(f"Navidrome scan failed: HTTP {response.status}: {body[:500]}")

                try:
                    payload = await response.json(content_type=None)
                except Exception:
                    payload = None

        if isinstance(payload, dict):
            subsonic = payload.get("subsonic-response", {})
            if subsonic.get("status") == "failed":
                error = subsonic.get("error", {})
                message = error.get("message") or "unknown Navidrome error"
                raise RuntimeError(f"Navidrome scan failed: {message}")
