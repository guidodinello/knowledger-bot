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
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from enum import Enum, StrEnum, auto
from http import HTTPStatus
from pathlib import Path

from claude_client import CloudflareChallengeError, ForbiddenError
from curl_cffi.requests.exceptions import HTTPError, RequestException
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


@dataclass(slots=True)
class Overwrite:
    """A document to replace, and what has been done about it. The caller passes the same one at
    every attempt: a copy that claude.ai accepted isn't sent again while the bot runs."""

    old_doc_uuid: str
    is_sent: bool = False  # claude.ai accepted the new copy
    new_doc_uuid: str | None = None  # None also if claude.ai accepted it without saying its id


@dataclass(frozen=True, slots=True)
class Uploaded:
    """The transcript was uploaded, or an overwrite was finished, just now."""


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


class Step(StrEnum):
    """Where an upload stopped. The value is for the log."""

    LISTING = "listing project documents"
    UPLOADING = "uploading the document"
    UPLOAD_REFUSED = "uploading the document, which claude.ai refused"
    # From here on, only an overwrite whose new copy was accepted.
    CHECKING = "listing project documents to look for the new copy"
    NOT_LISTED = "looking for the new copy"
    NOTHING_LISTED = "looking for the new copy, with the old one gone"
    DELETING = "deleting the old document"  # so the new copy was seen
    UNEXPECTED = "doing something unexpected"


@dataclass(frozen=True, slots=True)
class DeferredForAuth:
    """A step was refused, usually because the Claude session token is invalid or expired: see
    `refusal`. The caller decides how to persist this for retry (a fresh queue entry, or
    releasing one already claimed) — that's adapter-specific, not this module's concern."""

    step: Step
    error: str
    refusal: Refusal


@dataclass(frozen=True, slots=True)
class RetryPending:
    """A transient request failure (list/delete/upload). Same notes as DeferredForAuth."""

    step: Step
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


def _failed(step: Step, error: AuthError | RequestException) -> DeferredForAuth | RetryPending:
    if isinstance(error, AuthError):
        return DeferredForAuth(step, str(error), refusal_of(error))
    return RetryPending(step, str(error))


def _is_refused(error: AuthError | RequestException) -> bool:
    """Whether claude.ai itself said no to an upload, as it may do for a full project."""
    if isinstance(error, HTTPError) and error.response is not None:
        status = error.response.status_code
        return 400 <= status < 500 and status != HTTPStatus.TOO_MANY_REQUESTS
    return isinstance(error, ForbiddenError)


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
        overwrite: Overwrite | None = None,
        video: Video | None = None,
    ) -> UploadOutcome:
        """Store `transcript` as `file_name` in `project_id`.

        `video`, when given, widens duplicate detection beyond an exact name match (see
        `find_existing`), and is recorded in the upload history.

        With `overwrite`, the old document is deleted once the new copy is in the project's
        list, so the project always has one of them. An attempt that stopped can be made again,
        and only does what is left.

        Several loops can hold the same video, so everything from reading the project's
        documents to writing the history happens under one lock. With a list read earlier,
        or a history written later, two of them could each save a copy."""
        with _upload_lock:
            try:
                docs = self._client.list_docs(project_id)
            except (AuthError, RequestException) as e:
                is_sent = overwrite is not None and overwrite.is_sent
                return _failed(Step.CHECKING if is_sent else Step.LISTING, e)
            if overwrite is not None:
                return self._replace(project_id, transcript, file_name, overwrite, video, docs)
            video_id = video.video_id if video is not None else None
            if self.find_existing(project_id, file_name, docs, video_id=video_id) is not None:
                return AlreadyExists()
            return self._create(project_id, transcript, file_name, video) or Uploaded()

    def _create(
        self,
        project_id: str,
        transcript: str,
        file_name: str,
        video: Video | None,
        overwrite: Overwrite | None = None,
    ) -> DeferredForAuth | RetryPending | None:
        """None if claude.ai accepted it."""
        try:
            new_doc_uuid = self._client.upload_content(project_id, transcript, file_name)
        except (AuthError, RequestException) as e:
            return _failed(Step.UPLOAD_REFUSED if _is_refused(e) else Step.UPLOADING, e)
        if overwrite is not None:  # before anything else can fail
            overwrite.is_sent, overwrite.new_doc_uuid = True, new_doc_uuid
        if video is not None and self._data_dir is not None:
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
        return None

    def _replace(
        self,
        project_id: str,
        transcript: str,
        file_name: str,
        overwrite: Overwrite,
        video: Video | None,
        docs: list[Doc],
    ) -> UploadOutcome:
        def is_new_copy(doc: Doc) -> bool:
            """By its id, or by name and text if this process doesn't know that it sent it."""
            return doc["uuid"] != overwrite.old_doc_uuid and (
                doc["uuid"] == overwrite.new_doc_uuid
                or (doc["file_name"] == file_name and doc.get("content") == transcript)
            )

        old_is_there = any(d["uuid"] == overwrite.old_doc_uuid for d in docs)
        if not overwrite.is_sent and not any(is_new_copy(d) for d in docs):
            failure = self._create(project_id, transcript, file_name, video, overwrite)
            if failure is not None:
                # UPLOAD_REFUSED tells the owner to delete the old copy, so it has to be there.
                return failure if old_is_there else replace(failure, step=Step.UPLOADING)
            try:
                docs = self._client.list_docs(project_id)
            except (AuthError, RequestException) as e:
                return _failed(Step.CHECKING, e)
            old_is_there = any(d["uuid"] == overwrite.old_doc_uuid for d in docs)

        if not any(is_new_copy(d) for d in docs):
            step = Step.NOT_LISTED if old_is_there else Step.NOTHING_LISTED
            return RetryPending(step, "claude.ai accepted the new copy and doesn't list it")
        if not old_is_there:
            return Uploaded() if overwrite.is_sent else AlreadyExists()
        try:
            self._client.delete_doc(project_id, overwrite.old_doc_uuid)
        except (AuthError, RequestException) as e:
            return _failed(Step.DELETING, e)
        return Uploaded()
