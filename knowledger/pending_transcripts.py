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
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING

from curl_cffi.requests.exceptions import RequestException
from logger import get_logger

from .claude_access import (
    WakeUps,
    look_before_fetching,
    report_dead_token,
    wait_for_next_check,
)
from .claude_client import ClaudeClient
from .config import Config
from .notify import ListedVideo, NewFailure, ReportedFailures, notify_chat, report_failures
from .persistence import CorruptDataError, PersistenceError, atomic_write_json, load_json
from .project_names import project_names
from .queue import Queue, QueueEntry, build_auth_fallback_entry
from .queue_processor import QueueProcessor
from .telegram_format import bold, esc, fmt_days, subject
from .transcript import (
    EXPLANATIONS,
    UNPLAYABLE_GIVE_UP_AFTER,
    FailureReason,
    TranscriptError,
    TranscriptSetupError,
    TranscriptTransportError,
    TranscriptUnavailable,
    TranscriptUnplayable,
    fetch_transcript,
)
from .upload_service import (
    REFUSAL_HEADLINES,
    AlreadyExists,
    DeferredForAuth,
    Refusal,
    RetryPending,
    TranscriptUploadService,
    Uploaded,
    Video,
)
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
    queued_at: str  # ISO-8601; also when the wait for an unplayable video starts
    channel_name: str  # for the weekly recap; required — see scripts/backfill_channel_name.py
    overwrite_doc_uuid: str | None = None  # set for a blocked overwrite retry

    @property
    def listed(self) -> ListedVideo:
        # The store holds one entry per project and video.
        return ListedVideo(f"project {self.project_id}", self.video_id)

    @property
    def subject_line(self) -> str:
        return subject(self.video_title, self.channel_name, self.video_id)


@dataclass(slots=True)
class PendingTranscriptStore:
    """Same load/mutate-in-place/save-atomically shape as ``Queue`` and
    ``PollerState``, minus their claim/ack semantics — a fetch retry has no in-flight
    state to protect, only pending-or-gone."""

    path: Path = field(default_factory=lambda: Path("pending_transcripts.json"))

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
        existing = next(
            (
                e
                for e in entries
                if e.project_id == entry.project_id and e.video_id == entry.video_id
            ),
            None,
        )
        if existing is not None:
            if entry.overwrite_doc_uuid in (None, existing.overwrite_doc_uuid):
                return False
            self._save([entry if e is existing else e for e in entries])
            return True
        self._save(entries + [entry])
        return True

    def remove(self, project_id: str, video_id: str) -> None:
        entries = self.load()
        remaining = [
            e for e in entries if not (e.project_id == project_id and e.video_id == video_id)
        ]
        if len(remaining) != len(entries):
            self._save(remaining)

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


def _waited(entry: PendingTranscript, now: datetime) -> timedelta:
    """How long the entry has been queued. Zero when its date can't be read, so that a bad
    date keeps the video instead of dropping it."""
    try:
        queued_at = datetime.fromisoformat(entry.queued_at)
    except ValueError:
        return timedelta(0)
    if queued_at.tzinfo is None:
        queued_at = queued_at.replace(tzinfo=UTC)
    return now - queued_at


def _final_words(error: TranscriptError, entry: PendingTranscript) -> str | None:
    """How to end the message that drops the entry, or None if it should be retried."""
    match error:
        case TranscriptUnavailable():
            return ", so there's nothing to save. I've stopped retrying it."
        case TranscriptUnplayable() if (
            _waited(entry, datetime.now(UTC)) >= UNPLAYABLE_GIVE_UP_AFTER
        ):
            return f". I waited {fmt_days(UNPLAYABLE_GIVE_UP_AFTER)}, so I've stopped trying."
        case _:
            return None


# What to do about a queued video when the token is dead, and what happens then.
HOW_TO_RESUME = (
    "Update your Claude session token and I'll save it by myself. /refresh does it right away."
)


def refused_message(subject_line: str, refusal: Refusal, *, newly_queued: bool) -> str:
    """The shared copy for every refused transcript that made it into Queue. Only promises
    that a new token will help when the token is what was refused."""
    next_steps = HOW_TO_RESUME if refusal is Refusal.TOKEN else "I'll try again by myself."
    queued = "The transcript is queued." if newly_queued else "The transcript was already queued."
    return f"⏳ {REFUSAL_HEADLINES[refusal]}\n{subject_line}\n\n{queued} {next_steps}"


async def _drain_one(
    app: BotApp,
    config: Config,
    client: ClaudeClient,
    queue: Queue,
    processor: QueueProcessor,
    store: PendingTranscriptStore,
    entry: PendingTranscript,
    reported: ReportedFailures,
) -> TranscriptError | Refusal | None:
    """Try one entry. Returns the error if the user should hear about it; the entry stays
    in the list then, and also after the failures that are only logged.

    Returns Refusal.TOKEN if the token turned out to be dead. This entry is in the retry queue
    then, and trying the next ones would only pay for transcripts that can't be saved."""

    def leave_list() -> None:
        store.remove(entry.project_id, entry.video_id)
        reported.forget(entry.listed)

    try:
        transcript = await asyncio.to_thread(
            fetch_transcript,
            entry.video_id,
            proxy=config.transcript.proxy,
            cookies_path=config.transcript.youtube_cookies_path,
        )
    except TranscriptSetupError as e:
        return e
    except TranscriptError as e:
        reported.setup_works()
        ending = _final_words(e, entry)
        if ending is not None:
            logger.info("Giving up on %s: %s", entry.video_id, e.reason.name)
            leave_list()
            await notify_chat(
                app,
                entry.chat_id,
                f"{entry.subject_line}\n\n{esc(e.explanation)}{ending}",
            )
            return None
        if isinstance(e, TranscriptTransportError):
            logger.info("Transcript request still failing for %s; will retry", entry.video_id)
            return None
        return e
    reported.fetch_works(entry.listed)

    file_name = await asyncio.to_thread(_resolve_doc_name, entry, config)

    queued: QueueEntry | None = None
    if entry.overwrite_doc_uuid is None:
        outcome = await asyncio.to_thread(
            TranscriptUploadService(client, config.storage.data_dir).upload,
            entry.project_id,
            transcript,
            file_name,
            video=Video(entry.video_id, entry.video_title, entry.channel_name),
        )
    else:
        # This deletes the old copy before uploading the new one, so the transcript has to
        # be on disk first. YouTube may not give it again.
        queued = _move_to_retry_queue(queue, entry, transcript, file_name)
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
            leave_list()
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
            leave_list()
            project_name = bold(names.get(entry.project_id, entry.project_id))
            # The same words as the chat's own answers, which this one stands in for.
            text = (
                f"Already in {project_name}\n{entry.subject_line}\n\nNothing uploaded."
                if entry.overwrite_doc_uuid is None
                else f"✅ Already replaced in {project_name}\n{entry.subject_line}"
            )
            await notify_chat(app, entry.chat_id, text)
        case DeferredForAuth(refusal=refusal):
            # In this order: if the second write fails, the request is in both files, not in none.
            added = queued or _move_to_retry_queue(queue, entry, transcript, file_name)
            leave_list()
            if refusal is Refusal.TOKEN:
                return refusal  # reported once for all the loops, and not for each video
            await notify_chat(
                app,
                entry.chat_id,
                refused_message(
                    entry.subject_line,
                    refusal,
                    newly_queued=added is not None,
                ),
            )
        case RetryPending(step=step, error=error):
            logger.warning(
                "Retried upload failed for %s while %s: %s; will retry",
                file_name,
                step,
                error,
            )
            reported.discard(entry.listed, FailureReason.PROCESSING_CRASHED)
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
    refusal = await look_before_fetching(
        app,
        config,
        client,
        reported,
        is_anything_due=bool(entries),
    )
    if refusal is not None:
        return
    new_failures: dict[int, list[NewFailure]] = defaultdict(list)  # by chat
    for entry in entries:
        # One entry's failure must not reach the next one, whatever it is.
        try:
            error = await _drain_one(
                app,
                config,
                client,
                queue,
                processor,
                store,
                entry,
                reported,
            )
        except PersistenceError:
            raise  # fatal: see run_pending_transcript_retrier
        except Exception:
            logger.exception("Could not process pending transcript %s; will retry", entry.video_id)
            reason = FailureReason.PROCESSING_CRASHED
            explanation = EXPLANATIONS[reason]
        else:
            if error is None:
                continue
            if isinstance(error, Refusal):
                await report_dead_token(app, config, client, reported)
                break
            reason, explanation = error.reason, error.explanation
        # A setup reason is shared with the poller, which could report it too if the mark
        # waited until the message is sent.
        if reported.add(entry.listed, reason):
            new_failures[entry.chat_id].append(
                NewFailure(entry.listed, entry.subject_line, reason, explanation),
            )
    for chat_id, failures in new_failures.items():
        send = partial(notify_chat, app, chat_id)
        await report_failures(app, config, reported, failures, send)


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
