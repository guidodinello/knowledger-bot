"""Durable retry list for the interactive upload flow's transcript fetch, kept
separate from ``petition_queue.json``'s ``Queue`` (see the open question in
docs/bugs/transcript-blocked-not-queued.md): that queue's claim/ack/release model
exists for entries that already have a transcript in hand and are only paused on
upload auth. A ``TranscriptTransportError`` happens earlier — there is no transcript
yet, so it gets its own small durable list instead of widening ``QueueEntry`` with an
optional transcript.

A periodic task (``run_pending_transcript_retrier``, started unconditionally in
main.py — this retry must work whether or not the auto-transcript poller feature is
enabled) drains the list by retrying ``fetch_transcript`` and, on success, falling
into the same ``TranscriptUploadService.upload()`` outcome handling already used by
the interactive flow and the poller.
"""

import asyncio
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import Enum, auto
from pathlib import Path
from typing import TYPE_CHECKING
from weakref import WeakValueDictionary

from curl_cffi.requests.exceptions import RequestException
from logger import get_logger

from .claude_access import (
    LISTING_REFUSALS,
    Look,
    WakeUps,
    look_before_fetching,
    report_dead_token,
    wait_for_next_check,
)
from .claude_client import ClaudeClient
from .config import Config
from .notify import Failure, notify_chat, report_failures
from .persistence import CorruptDataError, PersistenceError, atomic_write_json, load_json
from .project_names import project_names
from .queue import Queue, QueueEntry, build_auth_fallback_entry
from .queue_processor import QueueProcessor, queue_failure, refusal_reason
from .reported import ListedVideo, ListName, ReportedFailures
from .telegram_format import bold, esc, subject
from .transcript import (
    FailureReason,
    TranscriptError,
    fetch_transcript,
)
from .upload_service import (
    AlreadyExists,
    DeferredForAuth,
    Refusal,
    RetryPending,
    TranscriptUploadService,
    Uploaded,
    Video,
)
from .waiting import EXPLANATIONS, Reason, Verdict, WaitReason, farewell
from .youtube import build_doc_name, fetch_video_metadata, is_undated_doc_name, watch_url

if TYPE_CHECKING:
    from .bot import BotApp

logger = get_logger(__name__)


@dataclass(frozen=True, slots=True)
class PendingTranscript:
    chat_id: int
    project_id: str
    video_id: str
    file_name: str
    video_title: str
    queued_at: str  # ISO-8601; how long it has waited counts from here
    channel_name: str  # for the weekly recap; required — see scripts/backfill_channel_name.py
    overwrite_doc_uuid: str | None = None  # set for a blocked overwrite retry

    @property
    def listed(self) -> ListedVideo:
        # The store holds one entry per project and video.
        return ListedVideo(ListName.BLOCKED, self.video_id, self.project_id)

    @property
    def subject_line(self) -> str:
        return subject(self.video_title, self.channel_name, self.video_id)


@dataclass(slots=True, weakref_slot=True)
class VideoWork:
    """The lock is held while a video is tried or dropped, so that one waits for the other."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    saved: bool = False  # for a drop that was waiting


@dataclass(slots=True)
class PendingTranscriptStore:
    """Same load/mutate-in-place/save-atomically shape as ``Queue`` and ``PollerState``. An
    entry has no in-flight state: whoever tries or drops it holds the lock of work_on()."""

    path: Path = field(default_factory=lambda: Path("pending_transcripts.json"))
    # By project and video. Each one is gone when nobody holds it.
    _works: WeakValueDictionary[tuple[str, str], VideoWork] = field(
        default_factory=WeakValueDictionary,
    )

    def work_on(self, project_id: str, video_id: str) -> VideoWork:
        return self._works.setdefault((project_id, video_id), VideoWork())

    def load(self) -> list[PendingTranscript]:
        raw = load_json(self.path)
        if raw is None:
            return []
        if not isinstance(raw, list):
            raise CorruptDataError(self.path, "expected a JSON array of pending transcripts")
        try:
            return [PendingTranscript(**p) for p in raw]
        except TypeError as e:
            raise CorruptDataError(
                self.path,
                f"malformed pending transcript entry: {e} — if this is a missing "
                "channel_name on an entry from before that field existed, run "
                "scripts/backfill_channel_name.py against this DATA_DIR",
            ) from e

    def add(self, entry: PendingTranscript) -> bool:
        """Persist entry, deduped on project_id+video_id. Returns False, without writing, if
        what is already waiting for the same video covers it.

        Same rule as Queue.enqueue: an overwrite takes the place of a plain upload, or of an
        overwrite of another document, and a plain upload never cancels an overwrite."""
        entries = self.load()
        existing = self.find(entry.project_id, entry.video_id)
        if existing is not None:
            if entry.overwrite_doc_uuid in (None, existing.overwrite_doc_uuid):
                return False
            self._save([entry if e == existing else e for e in entries])
            return True
        self._save(entries + [entry])
        return True

    def find(self, project_id: str, video_id: str) -> PendingTranscript | None:
        wanted = (project_id, video_id)
        return next((e for e in self.load() if (e.project_id, e.video_id) == wanted), None)

    def remove(self, entry: PendingTranscript) -> None:
        """Only this one, and not a newer request for the same video."""
        entries = self.load()
        remaining = [e for e in entries if e != entry]
        if len(remaining) != len(entries):
            self._save(remaining)

    def remove_plain(self, project_id: str, video_id: str, reported: ReportedFailures) -> None:
        """A plain request waits in one place only. Call it when the user is told that the video
        was saved or is in the retry queue: otherwise this entry is what tells them how it ends.
        An overwrite is another request, so it stays."""
        entry = self.find(project_id, video_id)
        if entry is not None and entry.overwrite_doc_uuid is None:
            self.remove(entry)
            reported.forget(entry.listed)

    def _save(self, entries: list[PendingTranscript]) -> None:
        atomic_write_json(self.path, [asdict(e) for e in entries])


def _resolve_doc_name(entry: PendingTranscript, config: Config) -> str:
    """The doc name to upload this entry under, re-resolved if the queued one is the
    degraded form.

    An entry lands here because YouTube blocked the transcript request — and that same
    block hits the watch page the interactive flow reads the upload date and the full
    (untruncated) title from, so the name frozen into the entry is very often the
    dateless `Youtube - {channel} - {title}` rather than the canonical
    `... - {date}` one. The poller, naming the same video from the channel feed, always
    has a date, so the two paths end up disagreeing about what the video is called.

    By the time a retry succeeds the block has lifted, so re-resolve the metadata and
    rebuild the name — the entry uploads as the canonical name both paths agree on.
    Best effort: if the fetch fails again, keep the name we already have (the upload
    still gets deduped by video id) rather than losing the retry over it."""
    if not is_undated_doc_name(entry.file_name, entry.channel_name, entry.video_title):
        return entry.file_name
    try:
        metadata = fetch_video_metadata(watch_url(entry.video_id), proxy=config.transcript.proxy)
    except RequestException, ValueError:
        logger.warning(
            "Could not re-resolve metadata for %s; keeping the queued doc name %r",
            entry.video_id,
            entry.file_name,
            exc_info=True,
        )
        return entry.file_name
    resolved = build_doc_name(metadata.channel_name, metadata.title, metadata.upload_date)
    if resolved != entry.file_name:
        logger.info(
            "Re-resolved doc name for %s: %r -> %r",
            entry.video_id,
            entry.file_name,
            resolved,
        )
    return resolved


def _move_to_retry_queue(
    queue: Queue,
    entry: PendingTranscript,
    transcript: str,
    file_name: str,
) -> QueueEntry | None:
    """The retried fetch succeeded, so hand the now-in-hand transcript to the existing
    petition_queue mechanism (same fallback the poller already uses) rather than losing it.
    Returns the persisted entry, or None if this project_id+video_id was already queued
    (e.g. by an earlier, still-unresolved auth failure for the same video) — the caller
    uses this to tell the user whether this is newly queued or was already pending."""
    queue_entry = build_auth_fallback_entry(
        project_id=entry.project_id,
        video_id=entry.video_id,
        file_name=file_name,
        transcript=transcript,
        chat_id=entry.chat_id,
        video_title=entry.video_title,
        channel_name=entry.channel_name,
        overwrite_doc_uuid=entry.overwrite_doc_uuid,
    )
    # Persistence failures propagate — silently discarding a fetched transcript here
    # would lose it with no record it ever existed.
    return queue.enqueue(queue_entry)


def _failure(
    entry: PendingTranscript,
    reason: Reason,
    explanation: str | None = None,
    about: str = "",
) -> Failure:
    return Failure(
        entry.listed,
        entry.subject_line,
        entry.queued_at,
        reason,
        explanation or EXPLANATIONS[reason],
        about,
        entry.chat_id,
    )


async def _drain_one(
    app: BotApp,
    config: Config,
    client: ClaudeClient,
    queue: Queue,
    processor: QueueProcessor,
    store: PendingTranscriptStore,
    entry: PendingTranscript,
    work: VideoWork,
    reported: ReportedFailures,
) -> Failure | Refusal | None:
    """Try one entry, with its lock held. Returns why it, or the queue entry it became, is still
    waiting, or None if there's nothing left to report.

    Returns Refusal.TOKEN if the token turned out to be dead. This entry is in the retry queue
    then, and trying the next ones would only pay for transcripts that can't be saved."""

    def leave_list(*, saved: bool = False) -> None:
        store.remove(entry)
        reported.forget(entry.listed)
        work.saved = saved

    def was_replaced() -> bool:
        """By another request for the same video, which can arrive during a request."""
        if entry in store.load():
            return False
        logger.info("%s was replaced while it was being fetched", entry.video_id)
        return True

    try:
        transcript = await asyncio.to_thread(
            fetch_transcript,
            entry.video_id,
            proxy=config.transcript.proxy,
            cookies_path=config.transcript.youtube_cookies_path,
        )
    except TranscriptError as e:
        reported.fetch_fails(e.reason)
        if was_replaced():
            return None
        verdict = reported.verdict(entry.listed, e.reason, entry.queued_at, datetime.now(UTC))
        if verdict is Verdict.GIVE_UP:
            logger.info("Giving up on %s: %s", entry.video_id, e.reason.name)
            leave_list()
            text = f"{entry.subject_line}\n\n{esc(farewell(e.reason, e.explanation))}"
            await notify_chat(app, entry.chat_id, text)
            return None
        logger.info("No transcript for %s (%s); will retry", entry.video_id, e.reason.name)
        return _failure(entry, e.reason, e.explanation)
    reported.fetch_works(entry.listed)

    file_name = await asyncio.to_thread(_resolve_doc_name, entry, config)
    if was_replaced():
        return None

    if entry.overwrite_doc_uuid is None:
        outcome = await asyncio.to_thread(
            TranscriptUploadService(client, config.storage.data_dir).upload,
            entry.project_id,
            transcript,
            file_name,
            video=Video(entry.video_id, entry.video_title, entry.channel_name),
        )
    else:
        # The queue finishes an overwrite wherever it stops, and for that the transcript has to
        # be on disk first. YouTube may not give it again.
        _move_to_retry_queue(queue, entry, transcript, file_name)
        leave_list()
        outcome = await processor.process_now(
            app,
            config,
            client,
            project_id=entry.project_id,
            video_id=entry.video_id,
        )
    match outcome:
        case Uploaded():
            leave_list(saved=True)
            reported.upload_works(entry.project_id)
            logger.info(
                "Retried upload succeeded: %s -> project %s",
                file_name,
                entry.project_id,
            )
            await notify_chat(
                app,
                entry.chat_id,
                f"✅ Saved — the transcript came through\n{entry.subject_line}",
            )
        case AlreadyExists():
            logger.info("Doc already exists, dropping pending transcript: %s", file_name)
            names = await project_names(client, config)
            leave_list(saved=True)
            project_name = bold(names.get(entry.project_id, entry.project_id))
            # The same words as the chat's own answers, which this one stands in for.
            text = (
                f"Already in {project_name}\n{entry.subject_line}\n\nNothing uploaded."
                if entry.overwrite_doc_uuid is None
                else f"✅ Already replaced in {project_name}\n{entry.subject_line}"
            )
            await notify_chat(app, entry.chat_id, text)
        case DeferredForAuth(refusal=refusal) if entry.overwrite_doc_uuid is None:
            # In this order: if the second write fails, the request is in both files, not in none.
            queued = _move_to_retry_queue(queue, entry, transcript, file_name)
            leave_list()
            if refusal is Refusal.TOKEN:
                return refusal  # reported once for all the loops, and not for each video
            if queued is not None:
                return queue_failure(queued, refusal_reason(refusal))
        case DeferredForAuth(refusal=Refusal.TOKEN):
            return Refusal.TOKEN
        case RetryPending(step=step, error=error) if entry.overwrite_doc_uuid is None:
            logger.warning(
                "Retried upload failed for %s while %s: %s; will retry",
                file_name,
                step,
                error,
            )
            return _failure(entry, WaitReason.UPLOAD_FAILING)
        case _:
            pass  # an overwrite, which process_now() has just reported
    return None


async def drain_pending_transcripts(
    app: BotApp,
    config: Config,
    client: ClaudeClient,
    queue: Queue,
    processor: QueueProcessor,
    store: PendingTranscriptStore,
    reported: ReportedFailures,
) -> None:
    entries = store.load()
    reported.keep_only(ListName.BLOCKED, {entry.listed for entry in entries})
    try:
        await _drain(app, config, client, queue, processor, store, entries, reported)
    finally:
        reported.save()


async def _drain(
    app: BotApp,
    config: Config,
    client: ClaudeClient,
    queue: Queue,
    processor: QueueProcessor,
    store: PendingTranscriptStore,
    entries: list[PendingTranscript],
    reported: ReportedFailures,
) -> None:
    waits_for: WaitReason | None = None  # why nothing is fetched in this check
    try:
        look = await look_before_fetching(
            app,
            config,
            client,
            reported,
            is_anything_due=bool(entries),
        )
    except RequestException:
        # claude.ai can't be used, and there's no project list to go on with.
        logger.warning("Can't use claude.ai; fetching nothing", exc_info=True)
        look, waits_for = Look(), WaitReason.UPLOAD_FAILING
    if look.refusal is Refusal.TOKEN:
        return
    if look.refusal is not None:
        waits_for = LISTING_REFUSALS[look.refusal]
    failures: list[Failure] = []
    left_before_failing: set[ListedVideo] = set()

    def note(failure: Failure) -> None:
        now = datetime.now(UTC)
        reported.note(failure.video, failure.reason, now, upload_tried=waits_for is None)
        failures.append(failure)

    projects: set[str] | None = None
    if look.fresh_projects is not None:
        projects = {project["uuid"] for project in look.fresh_projects}
        for project_id in projects:
            reported.project_found(project_id)
    for entry in entries:
        if waits_for is not None:
            note(_failure(entry, waits_for))
            continue
        work = store.work_on(entry.project_id, entry.video_id)
        async with work.lock:
            if entry not in store.load():
                continue  # dropped, or replaced by another request, since the check started
            if entry.overwrite_doc_uuid is None and queue.holds(entry.project_id, entry.video_id):
                continue  # its transcript is there already
            if projects is not None and entry.project_id not in projects:
                # Before fetching, or every check would pay for a transcript that can't be saved.
                note(_gone(entry))
                continue
            # One entry's failure must not reach the next one, whatever it is.
            try:
                result = await _drain_one(
                    app,
                    config,
                    client,
                    queue,
                    processor,
                    store,
                    entry,
                    work,
                    reported,
                )
            except PersistenceError:
                raise  # fatal: see run_pending_transcript_retrier
            except Exception:
                logger.exception(
                    "Could not process pending transcript %s; will retry",
                    entry.video_id,
                )
                result = _failure(entry, FailureReason.PROCESSING_CRASHED)
                if entry not in store.load():
                    left_before_failing.add(entry.listed)
        del work  # or a later drop would read what this check did
        if isinstance(result, Refusal):
            await report_dead_token(app, config, client, reported)
            break
        if result is not None:
            note(result)
    # A video can be dropped after it failed.
    expected = {e.listed for e in (*store.load(), *queue.peek())} | left_before_failing
    failures = [failure for failure in failures if failure.video in expected]
    await report_failures(app, config, reported, failures)


class DropResult(Enum):
    DROPPED = auto()
    DROPPED_WITH_TRANSCRIPT = auto()
    SAVED = auto()


async def drop_video(
    store: PendingTranscriptStore,
    queue: Queue,
    processor: QueueProcessor,
    reported: ReportedFailures,
    project_id: str,
    video_id: str,
    *,
    overwrite_mentioned: bool,
) -> DropResult | None:
    """Remove a video for good from the blocked list and the retry queue, once nothing is working
    on it. None if it removed nothing: the video isn't there any more, or there's an unfinished
    overwrite that the user wasn't told about."""
    work = store.work_on(project_id, video_id)
    async with work.lock:
        queued = queue.find(project_id, video_id)
        if queued is not None and queued.overwrite_doc_uuid is not None and not overwrite_mentioned:
            return None
        blocked = store.find(project_id, video_id)
        if blocked is not None:
            store.remove(blocked)
            reported.forget(blocked.listed)
        # The queue's own run can be uploading it. Then this waits, and there may be nothing left.
        saved_by_queue = queued is not None and await processor.drop(queued.id) is None
        if saved_by_queue or (work.saved and blocked is None):
            return DropResult.SAVED
        if queued is not None:
            return DropResult.DROPPED_WITH_TRANSCRIPT
        return None if blocked is None else DropResult.DROPPED


def _gone(entry: PendingTranscript) -> Failure:
    explanation = (
        f"{EXPLANATIONS[WaitReason.PROJECT_GONE]}. To save it in another project, /drop it and "
        "send its link again"
    )
    return _failure(entry, WaitReason.PROJECT_GONE, explanation, about=entry.project_id)


async def run_pending_transcript_retrier(app: BotApp, config: Config) -> None:
    """Started unconditionally alongside Telegram polling — unlike the auto-transcript
    poller, this retry backs the always-on interactive upload flow, not an opt-in
    feature, so it must not depend on AUTO_TRANSCRIPT_PROJECT being configured."""
    client: ClaudeClient = app.bot_data["claude_client"]
    queue: Queue = app.bot_data["queue"]
    processor: QueueProcessor = app.bot_data["queue_processor"]
    store: PendingTranscriptStore = app.bot_data["pending_transcripts"]
    reported: ReportedFailures = app.bot_data["reported_failures"]
    wake_ups: WakeUps = app.bot_data["wake_ups"]
    logger.info(
        "Pending-transcript retrier started: interval %ds",
        config.poller.poll_interval,
    )
    while True:
        wake_ups.blocked_list.clear()
        try:
            await drain_pending_transcripts(
                app,
                config,
                client,
                queue,
                processor,
                store,
                reported,
            )
        except asyncio.CancelledError:
            raise
        except PersistenceError:
            # Fatal: this store can no longer be trusted. Propagate so main.py's
            # structured supervision terminates the process visibly, same as the
            # poller does on its own PersistenceError.
            raise
        except Exception:
            logger.exception("Pending-transcript drain failed; continuing")
        await wait_for_next_check(wake_ups.blocked_list, config.poller.poll_interval)
