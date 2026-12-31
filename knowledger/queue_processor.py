"""The one owner of the retry queue's entries: only this module claims, finishes or releases
them. Its own timer, /refresh, an adopted token and the overwrite button all go through the
same QueueProcessor, so an entry is never uploaded twice at once or left claimed.

Everybody else only adds entries, with Queue.enqueue()."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING

from logger import get_logger

from .claude_access import report_dead_token
from .claude_client import ClaudeClient
from .config import Config
from .notify import ReportedFailures, notify, notify_chat
from .persistence import PersistenceError
from .queue import Queue, QueueEntry
from .telegram_format import cap_message, subject
from .upload_service import (
    AlreadyExists,
    DeferredForAuth,
    Refusal,
    RetryPending,
    TranscriptUploadService,
    Uploaded,
    UploadOutcome,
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
    failed_auth: int = 0  # waiting for a valid token, whether this run got to them or not
    failed_other: int = 0  # also those not tried because everything is being blocked


class QueueProcessor:
    def __init__(self, queue: Queue) -> None:
        self._queue = queue
        # Held for one entry at a time and not for a whole run, so that the overwrite button
        # waits for one upload at most.
        self._lock = asyncio.Lock()

    async def drain(
        self,
        telegram_app: BotApp,
        config: Config,
        client: ClaudeClient,
    ) -> DrainResult:
        """Try every queued entry once. Stop at the first sign of a dead token, or when two
        entries in a row are blocked on the way to claude.ai: one could be blocked for what
        it contains, but two mean that the rest would be blocked too."""
        service = TranscriptUploadService(client, config.storage.data_dir)
        result = DrainResult()
        attempted: set[str] = set()
        last_was_blocked = False

        def claim_next() -> QueueEntry | None:
            return self._queue.claim(exclude=frozenset(attempted))

        while (tried := await self._try_one(service, claim_next)) is not None:
            entry, outcome = tried
            attempted.add(entry.id)
            is_blocked = isinstance(outcome, DeferredForAuth) and outcome.refusal is Refusal.BLOCK
            match outcome:
                case Uploaded():
                    result.uploaded += 1
                    await _confirm(telegram_app, entry)
                case AlreadyExists():
                    logger.info("Queued entry already uploaded, skipping: %s", entry.file_name)
                    result.already_existed += 1
                    # The user is still waiting to hear about an overwrite: its upload landed,
                    # but the bot stopped before it could say so.
                    if entry.overwrite_doc_uuid is not None:
                        await _confirm(telegram_app, entry)
                case DeferredForAuth(refusal=Refusal.TOKEN):
                    result.failed_auth = 1 + self._count_not_in(attempted)
                    break
                case DeferredForAuth() | RetryPending():
                    result.failed_other += 1
                    await _alert_if_stuck(telegram_app, config, entry)
            if is_blocked and last_was_blocked:
                logger.warning("Two entries in a row were blocked; leaving the rest for later")
                result.failed_other += self._count_not_in(attempted)
                break
            last_was_blocked = is_blocked
        return result

    def _count_not_in(self, attempted: set[str]) -> int:
        return sum(e.id not in attempted for e in self._queue.peek())

    async def process_now(
        self,
        telegram_app: BotApp,
        config: Config,
        client: ClaudeClient,
        *,
        project_id: str,
        video_id: str,
    ) -> UploadOutcome:
        """Try one entry that was just queued. The caller tells the user how it went, except
        when it's stuck. If it fails, it stays queued.

        AlreadyExists also means that another run finished the entry first."""

        def claim_requested() -> QueueEntry | None:
            for e in self._queue.peek():
                if e.project_id == project_id and e.video_id == video_id:
                    return self._queue.claim_by_id(e.id)
            return None

        service = TranscriptUploadService(client, config.storage.data_dir)
        tried = await self._try_one(service, claim_requested)
        if tried is None:
            return AlreadyExists()
        entry, outcome = tried
        match outcome:
            case DeferredForAuth(refusal=Refusal.PROJECT | Refusal.BLOCK) | RetryPending():
                await _alert_if_stuck(telegram_app, config, entry)
            case _:
                pass
        return outcome

    async def _try_one(
        self,
        service: TranscriptUploadService,
        claim: Callable[[], QueueEntry | None],
    ) -> tuple[QueueEntry, UploadOutcome] | None:
        """Claim an entry, upload it, and finish or release it. None if there's nothing to
        claim.

        A dead token isn't the entry's fault. Anything else that may be about this entry
        alone counts as a failed attempt, so that it ends in a message.

        A PersistenceError propagates and can leave the entry claimed, as a crash does.
        Whoever runs next recovers it."""
        async with self._lock:
            # Nobody else claims, so with the lock held any claim found here is abandoned.
            if self._queue.recover_abandoned():
                logger.warning("Recovered queue entries left claimed by an earlier run")
            entry = claim()
            if entry is None:
                return None
            outcome = await self._upload(service, entry)
            match outcome:
                case Uploaded() | AlreadyExists():
                    self._queue.ack(entry.id)
                case DeferredForAuth(refusal=Refusal.TOKEN):
                    self._queue.release(entry.id)
                case DeferredForAuth(step=step, error=error) | RetryPending(step=step, error=error):
                    logger.warning("Queue retry failed: %s, %s: %s", entry.file_name, step, error)
                    self._queue.release(entry.id, increment_attempts=True)
            return entry, outcome

    @staticmethod
    async def _upload(service: TranscriptUploadService, entry: QueueEntry) -> UploadOutcome:
        """An unexpected error is a failed attempt, so that it doesn't hold up the entries
        behind this one."""
        # `entry.file_name` is uploaded as-is, unlike pending_transcripts._drain_one,
        # which re-resolves a degraded (dateless) name before uploading. Deliberate:
        # an entry is in *this* queue because Claude's token expired, not because
        # YouTube blocked us, so its name carries no particular bias toward the
        # dateless form — while a pending-transcript entry is queued by the very block
        # that also denies the watch page its upload date. The entries that do arrive
        # here from a YouTube-blocked origin are handed over by _drain_one, already
        # re-resolved. Re-fetching metadata here would spend a round trip per entry on
        # every run, and these entries sit queued across many runs.
        try:
            return await asyncio.to_thread(
                service.upload,
                entry.project_id,
                entry.transcript,
                entry.file_name,
                overwrite_doc_uuid=entry.overwrite_doc_uuid,
                video=Video(entry.video_id, entry.video_title, entry.channel_name),
            )
        except Exception as e:
            logger.exception("Unexpected error while uploading %s", entry.file_name)
            return RetryPending(step="unexpected error", error=repr(e))


def _subject(entry: QueueEntry) -> str:
    return subject(entry.video_title, entry.channel_name, entry.video_id)


async def _confirm(telegram_app: BotApp, entry: QueueEntry) -> None:
    text = f"✅ Saved, after waiting in the queue\n{_subject(entry)}"
    await notify_chat(telegram_app, entry.chat_id, text)


async def _alert_if_stuck(telegram_app: BotApp, config: Config, entry: QueueEntry) -> None:
    """Every MAX_UPLOAD_ATTEMPTS failed attempts, so a genuinely broken entry doesn't fail
    invisibly forever. `entry` is as it was before this attempt."""
    attempts = entry.upload_attempts + 1
    if attempts % MAX_UPLOAD_ATTEMPTS != 0:
        return
    text = (
        f"🛑 Stuck after {attempts} attempts — the upload keeps failing.\n{_subject(entry)}\n\n"
        "It stays queued and keeps retrying; check the logs if it doesn't clear."
    )
    await notify(telegram_app, config, cap_message(text))


async def check_queue(
    app: BotApp,
    config: Config,
    processor: QueueProcessor,
    client: ClaudeClient,
    reported: ReportedFailures,
) -> None:
    result = await processor.drain(app, config, client)
    if result != DrainResult():
        logger.info("Retry queue run: %s", result)
    # Not in drain(), because /refresh says it in its own answer.
    if result.failed_auth:
        await report_dead_token(app, config, reported)


async def run_queue_processor(app: BotApp, config: Config) -> None:
    """Run the retry queue at startup and then at every check. Started unconditionally, like
    the blocked-transcript retrier: the chat's uploads and overwrites end up here too, and a
    restart in the middle of an overwrite can leave a project without its copy."""
    processor: QueueProcessor = app.bot_data["queue_processor"]
    client: ClaudeClient = app.bot_data["claude_client"]
    reported: ReportedFailures = app.bot_data["reported_failures"]
    logger.info("Retry queue started: interval %ds", config.poller.poll_interval)
    while True:
        try:
            await check_queue(app, config, processor, client, reported)
        except PersistenceError:
            # Fatal: the queue file can no longer be trusted. Propagate so main.py's
            # structured supervision terminates the process visibly, as the poller does.
            raise
        except Exception:
            logger.exception("Retry queue run failed; continuing")
        await asyncio.sleep(config.poller.poll_interval)
