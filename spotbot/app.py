from __future__ import annotations

import asyncio
import secrets
import time
from dataclasses import dataclass

from aiogram import Bot, Dispatcher, F, types
from aiogram.filters import Command, CommandStart
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .commands import CommandError, CommandRunner
from .config import Settings
from .detector import MusicRequest, detect_request
from .downloader import DownloadService
from .library import LibraryService
from .navidrome import NavidromeClient
from .pipeline import ImportPipeline
from .progress import TelegramProgress
from .spotify import SearchKind, SpotifyCandidate, SpotifySearchClient, split_prefixed_query
from .uploader import RcloneUploader


HELP_TEXT = """Отправь Spotify-ссылку на трек, альбом или плейлист - начну импорт сразу.
YouTube-ссылки тоже принимаются, но они идут через yt-dlp и лучше подходят для одиночных видео.

Обычный текст ищу как альбом и перед скачиванием показываю варианты.
Можно уточнить тип: album:artist album, track:artist title или playlist:name.

Повторная отправка того же альбома/плейлиста: бот сверит Teldrive и докачает только отсутствующие треки.
Если всё уже на месте - скачивание пропускается.

Команды:
/start - краткая справка
/help - подробности
/album запрос - найти альбом
/track запрос - найти трек
/playlist запрос - найти плейлист
/cancel - отменить свои задачи (текущую и ожидающие в очереди)

Идущую задачу можно отменить и кнопкой «Отменить» под её сообщением.
"""


@dataclass
class Job:
    user_id: int
    task: asyncio.Task[None]
    cancel_requested: bool = False


@dataclass
class PendingSelection:
    user_id: int
    query: str
    kind: SearchKind
    candidates: list[SpotifyCandidate]
    created_at: float


async def run_bot(settings: Settings) -> None:
    bot = Bot(token=settings.bot_token)
    dispatcher = Dispatcher()
    runner = CommandRunner()
    spotify = SpotifySearchClient(settings)
    uploader = RcloneUploader(settings, runner)
    pipeline = ImportPipeline(
        settings=settings,
        downloader=DownloadService(settings, runner),
        uploader=uploader,
        navidrome=NavidromeClient(settings),
        library=LibraryService(settings, spotify, uploader, runner),
    )
    await asyncio.to_thread(pipeline.cleanup_stale_workdirs)
    semaphore = asyncio.Semaphore(settings.max_concurrent_jobs)
    pending: dict[str, PendingSelection] = {}
    jobs: dict[str, Job] = {}

    def is_allowed(message: types.Message) -> bool:
        user = message.from_user
        return bool(user and user.id in settings.allowed_user_ids)

    @dispatcher.message(CommandStart())
    async def start(message: types.Message) -> None:
        if not is_allowed(message):
            return
        await message.answer(HELP_TEXT)

    @dispatcher.message(Command("help"))
    async def help_command(message: types.Message) -> None:
        if not is_allowed(message):
            return
        await message.answer(HELP_TEXT)

    @dispatcher.message(Command("album"))
    async def album_command(message: types.Message) -> None:
        await handle_search_command(message, SearchKind.ALBUM)

    @dispatcher.message(Command("track"))
    async def track_command(message: types.Message) -> None:
        await handle_search_command(message, SearchKind.TRACK)

    @dispatcher.message(Command("playlist"))
    async def playlist_command(message: types.Message) -> None:
        await handle_search_command(message, SearchKind.PLAYLIST)

    @dispatcher.message(Command("cancel"))
    async def cancel_command(message: types.Message) -> None:
        if not is_allowed(message):
            return
        own = [job for job in jobs.values() if job.user_id == message.from_user.id and not job.cancel_requested]
        if not own:
            await message.answer("Нет активных задач.")
            return
        for job in own:
            job.cancel_requested = True
            job.task.cancel()
        await message.answer(f"Отменяю задач: {len(own)}")

    @dispatcher.callback_query(F.data.startswith("stop:"))
    async def stop_job(callback: types.CallbackQuery) -> None:
        if not callback.from_user or callback.from_user.id not in settings.allowed_user_ids:
            await callback.answer("Доступ закрыт.", show_alert=True)
            return

        _, job_id = callback.data.split(":", 1)
        job = jobs.get(job_id)
        if job is None:
            await callback.answer("Задача уже завершена.")
            if callback.message:
                try:
                    await callback.message.edit_reply_markup(reply_markup=None)
                except Exception:
                    pass
            return
        if job.user_id != callback.from_user.id:
            await callback.answer("Это чужая задача.", show_alert=True)
            return

        job.cancel_requested = True
        job.task.cancel()
        await callback.answer("Отменяю")

    @dispatcher.message(F.text)
    async def handle_text(message: types.Message) -> None:
        if not is_allowed(message):
            await message.answer("Доступ закрыт.")
            return

        text = (message.text or "").strip()
        if not text:
            return

        request = detect_request(text)
        if request.label in {"Spotify/URL", "YouTube"}:
            await start_import(message, request)
            return

        kind, query = split_prefixed_query(text, settings.default_search_kind)
        await show_search_results(message, message.from_user.id, kind, query)

    @dispatcher.callback_query(F.data.startswith("pick:"))
    async def pick_candidate(callback: types.CallbackQuery) -> None:
        if not callback.message or not callback.from_user:
            await callback.answer()
            return
        if callback.from_user.id not in settings.allowed_user_ids:
            await callback.answer("Доступ закрыт.", show_alert=True)
            return

        _, selection_id, index_value = callback.data.split(":", 2)
        selection = pending.get(selection_id)
        if not selection or selection.user_id != callback.from_user.id:
            await callback.answer("Этот выбор устарел.", show_alert=True)
            return

        try:
            candidate = selection.candidates[int(index_value)]
        except (ValueError, IndexError):
            await callback.answer("Не нашел такой вариант.", show_alert=True)
            return

        pending.pop(selection_id, None)
        await callback.answer("Запускаю импорт")
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        request = detect_request(candidate.url)
        request = type(request)(
            raw_text=request.raw_text,
            source_kind=request.source_kind,
            label=f"Spotify {candidate.kind.value}: {candidate.title}",
        )
        await start_import(callback.message, request, user_id=callback.from_user.id, selected=candidate)

    @dispatcher.callback_query(F.data.startswith("mode:"))
    async def change_search_mode(callback: types.CallbackQuery) -> None:
        if not callback.message or not callback.from_user:
            await callback.answer()
            return
        if callback.from_user.id not in settings.allowed_user_ids:
            await callback.answer("Доступ закрыт.", show_alert=True)
            return

        _, selection_id, kind_value = callback.data.split(":", 2)
        selection = pending.get(selection_id)
        if not selection or selection.user_id != callback.from_user.id:
            await callback.answer("Этот поиск устарел.", show_alert=True)
            return

        try:
            kind = SearchKind(kind_value)
        except ValueError:
            await callback.answer("Неизвестный режим поиска.", show_alert=True)
            return
        await callback.answer("Ищу")

        await show_search_results(callback.message, callback.from_user.id, kind, selection.query, edit=True, selection_id=selection_id)

    @dispatcher.callback_query(F.data.startswith("cancel:"))
    async def cancel_selection(callback: types.CallbackQuery) -> None:
        if not callback.message or not callback.from_user:
            await callback.answer()
            return

        if callback.from_user.id not in settings.allowed_user_ids:
            await callback.answer("Доступ закрыт.", show_alert=True)
            return

        _, selection_id = callback.data.split(":", 1)
        selection = pending.get(selection_id)
        if selection and selection.user_id != callback.from_user.id:
            await callback.answer("Доступ закрыт.", show_alert=True)
            return

        pending.pop(selection_id, None)
        await callback.answer("Отменено")
        await callback.message.edit_text("Поиск отменен.")

    async def handle_search_command(message: types.Message, kind: SearchKind) -> None:
        if not is_allowed(message):
            await message.answer("Доступ закрыт.")
            return

        query = _command_args(message.text or "")
        if not query:
            await message.answer(f"Напиши запрос после команды, например: /{kind.value} Radiohead In Rainbows")
            return

        await show_search_results(message, message.from_user.id, kind, query)

    async def show_search_results(
        message: types.Message,
        user_id: int,
        kind: SearchKind,
        query: str,
        *,
        edit: bool = False,
        selection_id: str | None = None,
    ) -> None:
        cleanup_pending(pending)
        query = query.strip()
        if not query:
            await _reply_or_edit(message, "Пустой запрос. Напиши название альбома, трека или плейлиста.", edit=edit)
            return

        if not settings.spotify_search_enabled:
            await _reply_or_edit(
                message,
                "Текстовый поиск с выбором требует Spotify Web API credentials.\n"
                "Добавь SPOTIFY_CLIENT_ID и SPOTIFY_CLIENT_SECRET в env. Прямые Spotify-ссылки уже можно отправлять без этого.",
                edit=edit,
            )
            return

        target_message = await _send_or_edit(message, f"Ищу {kind.value}: {query}", edit=edit)
        try:
            candidates = await spotify.search(kind, query)
        except Exception as exc:
            await target_message.edit_text(f"Не удалось выполнить поиск Spotify: {exc}")
            return

        if not candidates:
            await target_message.edit_text(f"Ничего не нашел по запросу: {query}")
            return

        selection_id = selection_id or secrets.token_urlsafe(6)
        pending[selection_id] = PendingSelection(
            user_id=user_id,
            query=query,
            kind=kind,
            candidates=candidates,
            created_at=time.monotonic(),
        )
        await target_message.edit_text(
            _render_candidates(kind, query, candidates),
            reply_markup=_selection_keyboard(selection_id, kind, candidates),
        )

    async def start_import(
        message: types.Message,
        request: MusicRequest,
        *,
        user_id: int | None = None,
        selected: SpotifyCandidate | None = None,
    ) -> None:
        user_id = user_id or message.from_user.id
        selected_line = f"Выбор: {selected.title}\n" if selected else ""
        job_id = secrets.token_urlsafe(6)
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="Отменить", callback_data=f"stop:{job_id}")]]
        )
        status = await message.answer(
            "Задача принята.\n"
            f"Источник: {request.label}\n"
            f"{selected_line}"
            "Если сейчас уже идет импорт, этот запрос подождет свободный слот.",
            reply_markup=keyboard,
        )
        progress = TelegramProgress(status, interval=settings.status_update_interval, reply_markup=keyboard)

        async def run_job() -> None:
            try:
                async with semaphore:
                    try:
                        await pipeline.run(request, user_id, progress)
                    except CommandError as exc:
                        await progress.finish(
                            "Ошибка внешней команды.\n"
                            f"Команда: {' '.join(exc.argv[:4])}\n"
                            f"Код выхода: {exc.result.returncode}\n\n"
                            f"{_clip(exc.result.output_tail)}"
                        )
                    except Exception as exc:
                        await progress.finish(f"Ошибка: {exc}")
            except asyncio.CancelledError:
                if not job.cancel_requested:
                    raise  # bot shutdown, not a user request
                await progress.finish(
                    f"Отменено.\nИсточник: {request.label}\nВсё, что не успело загрузиться в Teldrive, удалено."
                )
            finally:
                jobs.pop(job_id, None)

        job = Job(user_id=user_id, task=asyncio.create_task(run_job()))
        jobs[job_id] = job
        await job.task

    await dispatcher.start_polling(bot)


def cleanup_pending(pending: dict[str, PendingSelection], max_age: float = 3600) -> None:
    now = time.monotonic()
    expired = [key for key, value in pending.items() if now - value.created_at > max_age]
    for key in expired:
        pending.pop(key, None)


def _selection_keyboard(
    selection_id: str,
    kind: SearchKind,
    candidates: list[SpotifyCandidate],
) -> InlineKeyboardMarkup:
    number_buttons = [
        InlineKeyboardButton(text=str(index + 1), callback_data=f"pick:{selection_id}:{index}")
        for index, _ in enumerate(candidates)
    ]
    mode_labels = {
        SearchKind.ALBUM: "Альбомы",
        SearchKind.TRACK: "Треки",
        SearchKind.PLAYLIST: "Плейлисты",
    }
    mode_buttons = []
    for mode, label in mode_labels.items():
        if mode == kind:
            label = f"[{label}]"
        mode_buttons.append(InlineKeyboardButton(text=label, callback_data=f"mode:{selection_id}:{mode.value}"))

    return InlineKeyboardMarkup(
        inline_keyboard=[
            number_buttons,
            mode_buttons,
            [InlineKeyboardButton(text="Отмена", callback_data=f"cancel:{selection_id}")],
        ]
    )


def _render_candidates(kind: SearchKind, query: str, candidates: list[SpotifyCandidate]) -> str:
    labels = {
        SearchKind.ALBUM: "альбомы",
        SearchKind.TRACK: "треки",
        SearchKind.PLAYLIST: "плейлисты",
    }
    lines = [
        f"Нашел {labels[kind]} по запросу:",
        query,
        "",
        "Выбери номер, чтобы скачать:",
    ]
    for index, candidate in enumerate(candidates, start=1):
        lines.append("")
        lines.append(f"{index}. {candidate.title}")
        if candidate.subtitle:
            lines.append(f"   {candidate.subtitle}")
    return "\n".join(lines)


def _command_args(text: str) -> str:
    parts = text.split(maxsplit=1)
    if len(parts) == 1:
        return ""
    return parts[1].strip()


async def _reply_or_edit(message: types.Message, text: str, *, edit: bool) -> None:
    await _send_or_edit(message, text, edit=edit)


async def _send_or_edit(message: types.Message, text: str, *, edit: bool) -> types.Message:
    if edit:
        return await message.edit_text(text)
    return await message.answer(text)


def _clip(value: str, limit: int = 1800) -> str:
    if len(value) <= limit:
        return value
    return "..." + value[-limit:]
