from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

from aiogram import types


MEDIA_EXTENSIONS = {
    ".aac",
    ".alac",
    ".flac",
    ".m4a",
    ".mp3",
    ".ogg",
    ".opus",
    ".wav",
}


@dataclass
class StageState:
    name: str
    detail: str = ""
    last_output: str = ""


class TelegramProgress:
    def __init__(
        self,
        message: types.Message,
        *,
        interval: float,
        reply_markup: types.InlineKeyboardMarkup | None = None,
    ) -> None:
        self.message = message
        self.interval = interval
        # Kept on every progress edit (e.g. the cancel button); dropped by finish().
        self.reply_markup = reply_markup
        self._started_at = time.monotonic()
        self._last_edit_at = 0.0
        self._state = StageState(name="Подготовка")

    async def update(
        self,
        *,
        stage: str | None = None,
        detail: str | None = None,
        last_output: str | None = None,
        force: bool = False,
    ) -> None:
        if stage is not None:
            self._state.name = stage
        if detail is not None:
            self._state.detail = detail
        if last_output is not None:
            self._state.last_output = last_output[-700:]

        now = time.monotonic()
        if not force and now - self._last_edit_at < self.interval:
            return

        text = self._render()
        try:
            await self.message.edit_text(text, reply_markup=self.reply_markup)
            self._last_edit_at = now
        except Exception:
            # Telegram can reject duplicate text or very old edits; progress is helpful, not critical.
            pass

    async def finish(self, text: str) -> None:
        try:
            await self.message.edit_text(text)
        except Exception:
            await self.message.answer(text)

    def _render(self) -> str:
        elapsed = int(time.monotonic() - self._started_at)
        lines = [
            f"Статус: {self._state.name}",
            f"Время: {elapsed}s",
        ]
        if self._state.detail:
            lines.append(f"Детали: {self._state.detail}")
        if self._state.last_output:
            lines.extend(["", "Последний вывод:", _clip(self._state.last_output, 900)])
        return "\n".join(lines)


def count_media_files(path: Path) -> int:
    if not path.exists():
        return 0
    return sum(1 for item in path.rglob("*") if item.is_file() and item.suffix.lower() in MEDIA_EXTENSIONS)


def format_file_count(path: Path) -> str:
    count = count_media_files(path)
    if count == 1:
        return "найден 1 аудиофайл"
    return f"найдено аудиофайлов: {count}"


def _clip(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    return "..." + value[-limit:]
