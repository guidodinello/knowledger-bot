"""The one owner of the retry queue's entries: only this module claims, finishes or releases
them. Its own timer, /refresh, an adopted token and the overwrite button all go through the
same QueueProcessor, so an entry is never uploaded twice at once or left claimed.

Everybody else only adds entries, with Queue.enqueue()."""

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum, auto
from typing import TYPE_CHECKING

from curl_cffi.requests.exceptions import RequestException
from logger import get_logger

from .claude_access import report_dead_token
from .claude_client import AuthError, ClaudeClient
from .config import Config
from .notify import Failure, notify_chat, report_failures
from .persistence import PersistenceError
from .queue import Queue, QueueEntry
from .reported import ListName, ReportedFailures
from .telegram_format import subject
from .upload_service import (
    AlreadyExists,
    DeferredForAuth,
    Overwrite,
    Refusal,
    RetryPending,
    Step,
    TranscriptUploadService,
    Uploaded,
    UploadOutcome,
    Video,
)
from .waiting import EXPLANATIONS, RULES, Scope, WaitReason

if TYPE_CHECKING:
    from .bot import BotApp
    from .pending_transcripts import PendingTranscriptStore

logger = get_logger(__name__)

# What the user can do about each of these. The others pass, or the message says it already.
_ADVICE = {
    WaitReason.PROJECT_GONE: (
        ". To save it in another project, /drop it and send its link again. If a watched channel "
        "uses that project, /unsubscribe from the channel and /subscribe to it again"
    ),
    WaitReason.PROJECT_REFUSED: ". If you no longer have access to it, /drop the video",
}
# How a full project answers isn't known. This is only said when claude.ai refused the upload
# itself, because an owner who follows it has no copy until the next upload works.
IF_FULL = (
    "If the project is full, delete the old copy in claude.ai and I'll save the new one by myself"
)
# For an overwrite whose new copy was accepted. Plain text with no final period.
UNFINISHED_EXPLANATIONS = {
    Step.CHECKING: (
        "I sent the new copy, but I can't read the project to check it. I'll delete the old one "
        "once I see the new one"
    ),
    Step.NOT_LISTED: (
        "claude.ai accepted the new copy but doesn't list it. The old one is still there. I'll "
        "keep looking, or you can /drop this video and send its link again"
    ),
    Step.NOTHING_LISTED: (
        "claude.ai accepted the new copy but doesn't list it, and the old one is gone, so the "
        "project may have no copy. I still have its text, and I'll keep looking"
    ),
    # Maybe only the answer was lost, so the owner mustn't be told to delete anything.
    Step.DELETING: (
        "The new copy is saved, but I couldn't delete the old one yet. I'll keep trying"
    ),
}
# With one of these, the project list would be refused too, or claude.ai has just answered.
_SAY_NOTHING_OF_THE_PROJECT = frozenset(
    {WaitReason.CLAUDE_BLOCKED, WaitReason.OVERWRITE_UNFINISHED},
)


class OverwriteRequest(Enum):
    """What became of a request to replace a document."""

    QUEUED = auto()
    ALREADY_REPLACED = auto()
    NO_COPY = auto()  # the document is gone, and there's no other copy, here or in the queue


@dataclass(slots=True)
class DrainResult:
    uploaded: int = 0
    already_existed: int = 0
    failed_auth: int = 0  # waiting for a valid token, whether this run got to them or not
    failed_other: int = 0  # also those not tried because everything is being blocked


class QueueProcessor:
    def __init__(
        self,
        queue: Queue,
        reported: ReportedFailures,
        blocked_list: PendingTranscriptStore,
    ) -> None:
        self._queue = queue
        self._reported = reported
        self._blocked_list = blocked_list
        self._overwrites: dict[str, Overwrite] = {}  # by entry id
        # Held for one entry at a time, so that the overwrite button doesn't wait for a whole run.
        # The button takes it twice, to queue and to upload, and a run can get in between.
        self._lock = asyncio.Lock()

    async def drain(
        self,
        telegram_app: BotApp,
        config: Config,
        client: ClaudeClient,
    ) -> DrainResult:
        """Try every queued entry once. Stop at the first sign of a dead token, or when two
        entries in a row are blocked on the way to claude.ai: one could be blocked for what
        it contains, but two mean that the rest would be blocked too.

        Reports the entries that have been failing for too long, but not a dead token."""
        service = TranscriptUploadService(client, config.storage.data_dir)
        result = DrainResult()
        attempted: set[str] = set()
        last_was_blocked = False
        failed: list[tuple[QueueEntry, WaitReason, Step | None]] = []
        self._reported.keep_only(ListName.QUEUE, {entry.listed for entry in self._queue.peek()})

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
                    result.failed_auth = 1 + len(self._not_in(attempted))
                    break
                case DeferredForAuth() | RetryPending():
                    result.failed_other += 1
                    failed.append((entry, _reason(outcome), outcome.step))
            if is_blocked and last_was_blocked:
                logger.warning("Two entries in a row were blocked; leaving the rest for later")
                rest = self._not_in(attempted)
                result.failed_other += len(rest)
                failed += [(e, WaitReason.CLAUDE_BLOCKED, None) for e in rest]
                break
            last_was_blocked = is_blocked
        await self._report(telegram_app, config, client, failed)
        return result

    def _not_in(self, attempted: set[str]) -> list[QueueEntry]:
        return [e for e in self._queue.peek() if e.id not in attempted]

    async def _report(
        self,
        telegram_app: BotApp,
        config: Config,
        client: ClaudeClient,
        failed: Sequence[tuple[QueueEntry, WaitReason, Step | None]],
    ) -> None:
        """Note why each entry is still here, and tell the user about the new problems."""
        if not failed:
            self._reported.save()
            return
        # Whether claude.ai answers 403 or 404 for a project that is gone isn't known, so the
        # project list decides. One request for all the entries, and only after a failure.
        projects: set[str] | None = None
        if any(
            step is Step.CHECKING or reason not in _SAY_NOTHING_OF_THE_PROJECT
            for _, reason, step in failed
        ):
            projects = await _fresh_project_ids(client)
            if projects is not None:
                self._reported.listing_works()
        now = datetime.now(UTC)
        still_queued = {entry.id for entry in self._queue.peek()}
        failures: list[Failure] = []
        for entry, reason, step in failed:
            if entry.id not in still_queued:
                continue
            if projects is not None and entry.project_id not in projects:
                reason, step = WaitReason.PROJECT_GONE, None
            failure = queue_failure(entry, reason, step)
            self._reported.note(failure.video, failure.reason, now)
            failures.append(failure)
        await report_failures(telegram_app, config, self._reported, failures)
        self._reported.save()

    async def queue_overwrite(
        self,
        config: Config,
        client: ClaudeClient,
        entry: QueueEntry,
    ) -> OverwriteRequest:
        """Queue it if the document to replace is still in the project, or if claude.ai doesn't
        say. It can be an old button, and must not cancel a replacement that is still pending."""
        async with self._lock:  # or a run could delete the document meanwhile
            try:
                docs = await asyncio.to_thread(client.list_docs, entry.project_id)
            except AuthError, RequestException:
                logger.warning("Could not check the document to replace", exc_info=True)
                queued = self._queue.find(entry.project_id, entry.video_id)
                if queued is None or queued.overwrite_doc_uuid is None:
                    self._queue.enqueue(entry)
                return OverwriteRequest.QUEUED
            if any(doc["uuid"] == entry.overwrite_doc_uuid for doc in docs):
                self._queue.enqueue(entry)
                return OverwriteRequest.QUEUED
        existing = TranscriptUploadService(client, config.storage.data_dir).find_existing(
            entry.project_id,
            entry.file_name,
            docs,
            video_id=entry.video_id,
        )
        if existing is not None:
            return OverwriteRequest.ALREADY_REPLACED
        is_queued = self._queue.holds(entry.project_id, entry.video_id)
        return OverwriteRequest.QUEUED if is_queued else OverwriteRequest.NO_COPY

    async def process_now(
        self,
        telegram_app: BotApp,
        config: Config,
        client: ClaudeClient,
        *,
        project_id: str,
        video_id: str,
    ) -> UploadOutcome:
        """Try one entry that was just queued. The caller tells the user how it went. If it
        fails, it stays queued, and it's reported by the same rule as in drain().

        AlreadyExists also means that another run finished the entry first."""

        def claim_requested() -> QueueEntry | None:
            queued = self._queue.find(project_id, video_id)
            return None if queued is None else self._queue.claim_by_id(queued.id)

        service = TranscriptUploadService(client, config.storage.data_dir)
        tried = await self._try_one(service, claim_requested)
        if tried is None:
            return AlreadyExists()
        entry, outcome = tried
        match outcome:
            case DeferredForAuth(refusal=Refusal.PROJECT | Refusal.BLOCK) | RetryPending():
                failed = [(entry, _reason(outcome), outcome.step)]
                await self._report(telegram_app, config, client, failed)
            case _:
                pass
        return outcome

    async def drop(self, entry_id: str) -> QueueEntry | None:
        """Remove an entry for good, with its transcript. None if it isn't there any more, which
        includes the case where it was being uploaded and that has just worked."""
        async with self._lock:
            self._queue.recover_abandoned()
            entry = self._queue.claim_by_id(entry_id)
            if entry is not None:
                self._queue.ack(entry.id)
                self._overwrites.pop(entry.id, None)
                self._reported.forget(entry.listed)
            return entry

    async def _try_one(
        self,
        service: TranscriptUploadService,
        claim: Callable[[], QueueEntry | None],
    ) -> tuple[QueueEntry, UploadOutcome] | None:
        """Claim an entry, upload it, and finish or release it. None if there's nothing to
        claim.

        A dead token isn't the entry's fault. Anything else counts as a failed attempt. Only the
        previous version reads that count, but it needs it after going back.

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
                    self._overwrites.pop(entry.id, None)
                    self._reported.forget(entry.listed)
                    self._reported.upload_works(entry.project_id)
                    # Nobody is told that a plain one was there already, so the blocked list has to.
                    if isinstance(outcome, Uploaded) or entry.overwrite_doc_uuid is not None:
                        # Without the video's lock: a drop holds it while it waits for this one.
                        self._blocked_list.remove_plain(
                            entry.project_id,
                            entry.video_id,
                            self._reported,
                        )
                case DeferredForAuth(refusal=Refusal.TOKEN):
                    self._queue.release(entry.id)
                case DeferredForAuth(step=step, error=error) | RetryPending(step=step, error=error):
                    logger.warning("Queue retry failed: %s, %s: %s", entry.file_name, step, error)
                    self._queue.release(entry.id, increment_attempts=True)
            return entry, outcome

    async def _upload(self, service: TranscriptUploadService, entry: QueueEntry) -> UploadOutcome:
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
        overwrite = None
        if entry.overwrite_doc_uuid is not None:
            overwrite = self._overwrites.setdefault(entry.id, Overwrite(entry.overwrite_doc_uuid))
        try:
            return await asyncio.to_thread(
                service.upload,
                entry.project_id,
                entry.transcript,
                entry.file_name,
                overwrite=overwrite,
                video=Video(entry.video_id, entry.video_title, entry.channel_name),
            )
        except Exception as e:
            logger.exception("Unexpected error while uploading %s", entry.file_name)
            return RetryPending(Step.UNEXPECTED, repr(e))


def _subject(entry: QueueEntry) -> str:
    return subject(entry.video_title, entry.channel_name, entry.video_id)


async def _confirm(telegram_app: BotApp, entry: QueueEntry) -> None:
    text = f"✅ Saved, after waiting in the queue\n{_subject(entry)}"
    await notify_chat(telegram_app, entry.chat_id, text)


def _reason(outcome: DeferredForAuth | RetryPending) -> WaitReason:
    match outcome:
        case DeferredForAuth(step=step, refusal=refusal) if step not in UNFINISHED_EXPLANATIONS:
            return refusal_reason(refusal)
        case _ if outcome.step in UNFINISHED_EXPLANATIONS:
            return WaitReason.OVERWRITE_UNFINISHED
        case _:
            return WaitReason.UPLOAD_FAILING


def refusal_reason(refusal: Refusal) -> WaitReason:
    """For the upload of one video. A dead token isn't a reason of its own: it's reported once
    for everything."""
    return WaitReason.PROJECT_REFUSED if refusal is Refusal.PROJECT else WaitReason.CLAUDE_BLOCKED


def queue_failure(entry: QueueEntry, reason: WaitReason, step: Step | None = None) -> Failure:
    explanation = EXPLANATIONS[reason] + _ADVICE.get(reason, "")
    about = entry.project_id if RULES[reason].scope is Scope.PROJECT else ""
    if reason is WaitReason.OVERWRITE_UNFINISHED and step is not None:
        explanation = UNFINISHED_EXPLANATIONS[step]
        about = f"{step.name} {entry.overwrite_doc_uuid}"  # each step has its own advice
    elif step is Step.UPLOAD_REFUSED and entry.overwrite_doc_uuid is not None:
        explanation += f". {IF_FULL}"
    return Failure(
        entry.listed,
        _subject(entry),
        entry.queued_at,
        reason,
        explanation,
        about=about,
    )


async def _fresh_project_ids(client: ClaudeClient) -> set[str] | None:
    """None if claude.ai doesn't say."""
    try:
        projects = await asyncio.to_thread(client.fetch_projects)
    except AuthError, RequestException:
        logger.warning("Could not check whether a project still exists", exc_info=True)
        return None
    return {project["uuid"] for project in projects}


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
        await report_dead_token(app, config, client, reported)


async def run_queue_processor(app: BotApp, config: Config) -> None:
    """Run the retry queue at startup and then at every check. Started unconditionally, like
    the blocked-transcript retrier: the chat's uploads and overwrites end up here too, and a
    restart in the middle of an overwrite can leave a project with two copies."""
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
