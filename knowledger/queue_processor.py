"""Single durable-queue processor shared by every drain trigger (/refresh, the
HTTP token-update endpoint, and the poller's auth-fallback retries all enqueue into the
same Queue) so overlapping drains cannot upload the same entry twice — the asyncio.Lock
makes the whole batch's network calls single-flight, while individual claim/ack/release
calls stay atomic on their own (see queue.py)."""

import asyncio
from dataclasses import dataclass
from typing import TYPE_CHECKING

from logger import get_logger

from .claude_client import ClaudeClient
from .config import Config
from .notify import notify, notify_chat
from .queue import Queue, QueueEntry
from .telegram_format import cap_message, subject
from .upload_service import (
    AlreadyExists,
    DeferredForAuth,
    RetryPending,
    TranscriptUploadService,
    Uploaded,
    Video,
)

if TYPE_CHECKING:
    from .bot import BotApp

logger = get_logger(__name__)

MAX_UPLOAD_ATTEMPTS = 5  # non-auth upload failures before alerting; also the re-alert cooldown


@dataclass(slots=True)
class DrainResult:
    uploaded: int = 0
    already_existed: int = 0
    failed_auth: int = 0
    failed_other: int = 0


class QueueProcessor:
    def __init__(self, queue: Queue) -> None:
        self._queue = queue
        self._lock = asyncio.Lock()

    async def drain(
        self,
        telegram_app: BotApp,
        config: Config,
        client: ClaudeClient,
    ) -> DrainResult:
        """Attempt every currently-queued entry once. Serialized by the lock so two
        concurrent triggers (e.g. /refresh and a token-update drain) never process the
        queue at the same time — the second call simply waits for the first to finish."""
        async with self._lock:
            return await self._drain_locked(telegram_app, config, client)

    async def _drain_locked(
        self,
        telegram_app: BotApp,
        config: Config,
        client: ClaudeClient,
    ) -> DrainResult:
        service = TranscriptUploadService(client, config.storage.data_dir)
        result = DrainResult()
        attempted: set[str] = set()
        while True:
            entry = self._queue.claim(exclude=frozenset(attempted))
            if entry is None:
                break
            attempted.add(entry.id)
            await self._process_entry(
                entry,
                telegram_app,
                config,
                service,
                result,
            )
        return result

    async def _process_entry(
        self,
        entry: QueueEntry,
        telegram_app: BotApp,
        config: Config,
        service: TranscriptUploadService,
        result: DrainResult,
    ) -> None:
        # `entry.file_name` is uploaded as-is, unlike pending_transcripts._drain_one,
        # which re-resolves a degraded (dateless) name before uploading. Deliberate:
        # an entry is in *this* queue because Claude's token expired, not because
        # YouTube blocked us, so its name carries no particular bias toward the
        # dateless form — while a pending-transcript entry is queued by the very block
        # that also denies the watch page its upload date. The entries that do arrive
        # here from a YouTube-blocked origin are handed over by _drain_one, already
        # re-resolved. Re-fetching metadata here would spend a round trip per entry on
        # every /refresh drain, and these entries sit queued across many drains.
        outcome = await asyncio.to_thread(
            service.upload,
            entry.project_id,
            entry.transcript,
            entry.file_name,
            overwrite_doc_uuid=entry.overwrite_doc_uuid,
            video=Video(entry.video_id, entry.video_title, entry.channel_name),
        )

        match outcome:
            case Uploaded():
                self._queue.ack(entry.id)
                result.uploaded += 1
                await notify_chat(
                    telegram_app,
                    entry.chat_id,
                    "✅ Saved, after waiting on your token\n"
                    + subject(entry.video_title, entry.channel_name, entry.video_id),
                )
            case AlreadyExists():
                logger.info("Queued entry already uploaded, skipping: %s", entry.file_name)
                self._queue.ack(entry.id)
                result.already_existed += 1
            case DeferredForAuth():
                self._queue.release(entry.id)
                result.failed_auth += 1
            case RetryPending(step=step, error=error):
                logger.warning(
                    "Queue retry failed for %s while %s: %s",
                    entry.file_name,
                    step,
                    error,
                )
                await self._release_with_alert(
                    telegram_app,
                    config,
                    entry,
                    result,
                    "the upload keeps failing",
                )

    async def _release_with_alert(
        self,
        telegram_app: BotApp,
        config: Config,
        entry: QueueEntry,
        result: DrainResult,
        reason: str,
    ) -> None:
        """Release with an incremented attempt count, and alert every MAX_UPLOAD_ATTEMPTS
        attempts so a genuinely broken entry doesn't fail invisibly forever.

        `reason` is a plain-language clause, not a format template: this used to take a
        pre-interpolated string with a literal `{attempts}` placeholder and `.format()`
        it here, which raised on any video title containing a brace — silently losing
        the very alert that was supposed to surface a stuck entry."""
        self._queue.release(entry.id, increment_attempts=True)
        attempts = entry.upload_attempts + 1
        if attempts % MAX_UPLOAD_ATTEMPTS == 0:
            await notify(
                telegram_app,
                config,
                cap_message(
                    f"🛑 Stuck after {attempts} attempts — {reason}.\n"
                    + subject(entry.video_title, entry.channel_name, entry.video_id)
                    + "\n\nIt stays queued and keeps retrying; check the logs if it "
                    "doesn't clear.",
                ),
            )
        result.failed_other += 1
