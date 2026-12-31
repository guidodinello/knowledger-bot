"""Shared "store a transcript as a Claude project doc" decision logic — list the
project's docs, detect a duplicate, upload or overwrite, and classify auth/transient
failures — reused by every entry point that stores a transcript (Telegram's normal
upload and its interactive overwrite, the durable-queue processor's retries, the
poller's auto-upload, and the CLI) instead of five independent copies of the same
list_docs -> dedupe -> upload/overwrite -> classify workflow.

Deliberately synchronous (this only calls ClaudeClient's own synchronous methods) —
async callers wrap the whole call in asyncio.to_thread, same as they already do for
the individual client calls this replaces. Telegram text, poller notifications, and
CLI output all stay outside this module; callers translate the returned outcome into
whatever their own adapter needs to say or do."""

import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum, auto
from pathlib import Path

from claude_client import CloudflareChallengeError, ForbiddenError
from curl_cffi.requests.exceptions import RequestException
from logger import get_logger

from .claude_client import AuthError, ClaudeClient, Doc
from .history import UploadRecord, find_upload, record_upload

logger = get_logger(__name__)

# One upload at a time in the whole process: every caller builds its own service, and several
# of them can hold the same video. See TranscriptUploadService.upload().
_upload_lock = threading.Lock()


@dataclass(frozen=True, slots=True)
class Video:
    """What the upload history keeps about the video behind a transcript."""

    video_id: str
    title: str
    channel_name: str


@dataclass(frozen=True, slots=True)
class Uploaded:
    """The transcript was uploaded (or the overwrite's replacement landed) just now."""


@dataclass(frozen=True, slots=True)
class AlreadyExists:
    """A doc with this file_name already exists — nothing was uploaded this call."""


class Refusal(Enum):
    """What an AuthError was really about. Only TOKEN is solved by a new token."""

    TOKEN = auto()
    PROJECT = auto()  # claude.ai refused this project; others may still work
    BLOCK = auto()  # Cloudflare or a proxy answered, and not claude.ai


# How the messages about one refused upload start. A refused project list has its own words, in
# claude_access.py.
REFUSAL_HEADLINES = {
    Refusal.TOKEN: "Waiting on a valid token",
    Refusal.PROJECT: "claude.ai refused this project",
    Refusal.BLOCK: "Something blocked the way to claude.ai",
}


@dataclass(frozen=True, slots=True)
class DeferredForAuth:
    """The upload was refused, usually because the Claude session token is invalid or
    expired: see `refusal`. Nothing was uploaded; the caller decides how to persist this
    for retry (a fresh queue entry, or releasing one already claimed) — that's
    adapter-specific, not this module's concern."""

    step: str  # e.g. "listing project documents", "deleting the old document", "uploading..."
    error: str
    refusal: Refusal


@dataclass(frozen=True, slots=True)
class RetryPending:
    """A transient request failure (list/delete/upload). Nothing was uploaded; same
    step/retry-persistence notes as DeferredForAuth."""

    step: str
    error: str


UploadOutcome = Uploaded | AlreadyExists | DeferredForAuth | RetryPending


def refusal_of(error: AuthError) -> Refusal:
    match error:
        case ForbiddenError():
            return Refusal.PROJECT
        case CloudflareChallengeError():
            return Refusal.BLOCK
        case _:
            return Refusal.TOKEN


def _deferred(step: str, error: AuthError) -> DeferredForAuth:
    return DeferredForAuth(step, str(error), refusal_of(error))


class TranscriptUploadService:
    def __init__(self, client: ClaudeClient, data_dir: Path | None = None) -> None:
        self._client = client
        # Where upload_history.json lives, for identity-based duplicate detection (see
        # find_existing). Optional: without it — cli.py, which has no DATA_DIR at all —
        # duplicate detection is by doc name only, as it was before.
        self._data_dir = data_dir

    def find_existing(
        self,
        project_id: str,
        file_name: str,
        docs: list[Doc],
        *,
        video_id: str | None = None,
    ) -> Doc | None:
        """The doc in `docs` that already holds this video's transcript, or None.

        A name match is the primary signal, but it is not sufficient on its own: the
        name a path builds depends on metadata that path happened to resolve. The
        interactive flow names a video from its watch page (`uploadDate`), and when
        YouTube blocks that request — the same block that stalls the transcript fetch,
        so the two go together — it falls back to a dateless
        `Youtube - {channel} - {title}`. The poller, reading the channel feed, always
        has a date and builds `... - {date}`. Same video, two names, so each path saw
        the other's upload as absent and stored a second copy of the transcript.

        So when the name doesn't match, fall back to the video id: if this video was
        already uploaded to this project under some other name, and a doc with that
        name is still there, that doc is the duplicate. Matching by id rather than by
        a dateless-name heuristic matters for channels that publish under a recurring
        title (a daily livestream), where the date is the *only* thing distinguishing
        two genuinely different videos — collapsing it would silently drop one.
        """
        by_name = next((d for d in docs if d["file_name"] == file_name), None)
        if by_name is not None or video_id is None or self._data_dir is None:
            return by_name

        record = find_upload(self._data_dir, project_id, video_id)
        if record is None or record.file_name == file_name:
            return None
        renamed = next((d for d in docs if d["file_name"] == record.file_name), None)
        if renamed is not None:
            logger.info(
                "Video %s is already in project %s as %r, not %r — skipping the upload",
                video_id,
                project_id,
                record.file_name,
                file_name,
            )
        return renamed

    def upload(
        self,
        project_id: str,
        transcript: str,
        file_name: str,
        *,
        overwrite_doc_uuid: str | None = None,
        video: Video | None = None,
    ) -> UploadOutcome:
        """Store `transcript` as `file_name` in `project_id`.

        `video`, when given, widens duplicate detection beyond an exact name match (see
        `find_existing`), and is recorded in the upload history.

        If `overwrite_doc_uuid` is given, delete that doc first (skipping the delete,
        idempotently, if it's already gone — e.g. a prior attempt's confirmation was
        lost) rather than uploading a second copy under the same name.

        Several loops can hold the same video, so everything from reading the project's
        documents to writing the history happens under one lock. With a list read earlier,
        or a history written later, two of them could each save a copy."""
        with _upload_lock:
            outcome = self._upload(project_id, transcript, file_name, overwrite_doc_uuid, video)
            if isinstance(outcome, Uploaded) and video is not None and self._data_dir is not None:
                record_upload(
                    self._data_dir,
                    UploadRecord(
                        project_id=project_id,
                        file_name=file_name,
                        video_title=video.title,
                        channel_name=video.channel_name,
                        uploaded_at=datetime.now(UTC).isoformat(),
                        video_id=video.video_id,
                    ),
                )
            return outcome

    def _upload(
        self,
        project_id: str,
        transcript: str,
        file_name: str,
        overwrite_doc_uuid: str | None,
        video: Video | None,
    ) -> UploadOutcome:
        try:
            docs = self._client.list_docs(project_id)
        except AuthError as e:
            return _deferred("listing project documents", e)
        except RequestException as e:
            return RetryPending(step="listing project documents", error=str(e))

        if overwrite_doc_uuid is not None and any(d["uuid"] == overwrite_doc_uuid for d in docs):
            try:
                self._client.delete_doc(project_id, overwrite_doc_uuid)
            except AuthError as e:
                return _deferred("deleting the old document", e)
            except RequestException as e:
                return RetryPending(step="deleting the old document", error=str(e))
        else:
            # For an overwrite, the old doc is already gone. If a copy of this video exists
            # too, a prior attempt landed and we just never saw the confirmation.
            video_id = video.video_id if video is not None else None
            if self.find_existing(project_id, file_name, docs, video_id=video_id) is not None:
                return AlreadyExists()

        try:
            self._client.upload_content(project_id, transcript, file_name)
        except AuthError as e:
            return _deferred("uploading the document", e)
        except RequestException as e:
            return RetryPending(step="uploading the document", error=str(e))
        return Uploaded()
