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
from .waiting import parse_date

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
class Overwrite:
    """The document to replace, and what tells an earlier attempt's upload from the others."""

    old_doc_uuid: str
    queued_at: str  # ISO-8601; what the history has of this video since then is this overwrite's
    has_failed_before: bool = False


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


class Leftover(Enum):
    """What an overwrite that couldn't be finished leaves in the project. Only OLD_COPY is proof
    that the new copy is saved, so only then can the owner be told to delete the old one."""

    OLD_COPY = auto()  # the new copy was seen in the project, and the old one is still there
    # It was uploaded, and there's a document with its name, but that one has another text.
    UNRECOGNISED = auto()
    # Several documents have the name, and nothing tells whether one of them is the new copy.
    UNKNOWN = auto()


@dataclass(frozen=True, slots=True)
class DeferredForAuth:
    """A step was refused, usually because the Claude session token is invalid or expired: see
    `refusal`. For a plain upload, nothing was uploaded; the caller decides how to persist
    this for retry (a fresh queue entry, or releasing one already claimed) — that's
    adapter-specific, not this module's concern."""

    step: str  # e.g. "listing project documents", "deleting the old document", "uploading..."
    error: str
    refusal: Refusal
    leftover: Leftover | None = None  # only for an overwrite


@dataclass(frozen=True, slots=True)
class RetryPending:
    """A transient request failure (list/delete/upload). Same notes as DeferredForAuth."""

    step: str
    error: str
    leftover: Leftover | None = None


UploadOutcome = Uploaded | AlreadyExists | DeferredForAuth | RetryPending


def refusal_of(error: AuthError) -> Refusal:
    match error:
        case ForbiddenError():
            return Refusal.PROJECT
        case CloudflareChallengeError():
            return Refusal.BLOCK
        case _:
            return Refusal.TOKEN


def _failed(
    step: str,
    error: AuthError | RequestException,
    leftover: Leftover | None = None,
) -> DeferredForAuth | RetryPending:
    if isinstance(error, AuthError):
        return DeferredForAuth(step, str(error), refusal_of(error), leftover)
    return RetryPending(step, str(error), leftover)


def _has_text(doc: Doc, text: str) -> bool:
    """Whitespace doesn't count, in case claude.ai changes line endings or trims the text."""
    return "content" in doc and doc["content"].split() == text.split()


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
        list, so the project always has one of them. It can be called again wherever an earlier
        attempt stopped, and only does what is left.

        Several loops can hold the same video, so everything from reading the project's
        documents to writing the history happens under one lock. With a list read earlier,
        or a history written later, two of them could each save a copy."""
        with _upload_lock:
            try:
                docs = self._client.list_docs(project_id)
            except (AuthError, RequestException) as e:
                return _failed("listing project documents", e)
            if overwrite is not None:
                return self._replace(project_id, transcript, file_name, overwrite, video, docs)
            video_id = video.video_id if video is not None else None
            if self.find_existing(project_id, file_name, docs, video_id=video_id) is not None:
                return AlreadyExists()
            return self._create(project_id, transcript, file_name, video)

    def _create(
        self,
        project_id: str,
        transcript: str,
        file_name: str,
        video: Video | None,
    ) -> Uploaded | DeferredForAuth | RetryPending:
        try:
            self._client.upload_content(project_id, transcript, file_name)
        except (AuthError, RequestException) as e:
            return _failed("uploading the document", e)
        self._record(project_id, file_name, video)
        return Uploaded()

    def _record(self, project_id: str, file_name: str, video: Video | None) -> None:
        if video is None or self._data_dir is None:
            return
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

    def _replace(
        self,
        project_id: str,
        transcript: str,
        file_name: str,
        overwrite: Overwrite,
        video: Video | None,
        docs: list[Doc],
    ) -> UploadOutcome:
        """The new copy is recognised by its name and its text. If claude.ai changed the text,
        the history says whether this overwrite uploaded it. The history can be missing too, as
        writing it is best effort, so the documents with the name are also counted: otherwise a
        delete that keeps failing could leave one more copy at every check."""

        def is_new_copy(doc: Doc) -> bool:
            return (
                doc["uuid"] != overwrite.old_doc_uuid
                and doc["file_name"] == file_name
                and _has_text(doc, transcript)
            )

        old_is_there = any(d["uuid"] == overwrite.old_doc_uuid for d in docs)
        others = [d for d in docs if d["uuid"] != overwrite.old_doc_uuid]
        same_name = [d for d in others if d["file_name"] == file_name]
        record = self._own_record(project_id, overwrite, video)

        if any(is_new_copy(d) for d in others):
            if record is None and parse_date(overwrite.queued_at) is not None:
                self._record(project_id, file_name, video)  # it stopped before writing it
            if not old_is_there:
                return AlreadyExists()
            return self._delete_old(project_id, overwrite)

        if record is not None:
            if not old_is_there and any(d["file_name"] == record.file_name for d in others):
                return AlreadyExists()
            if old_is_there and same_name:
                # Probably the new copy, but the old one isn't deleted on a guess.
                return RetryPending(
                    "looking for the new copy",
                    "a document has its name and another text",
                    Leftover.UNRECOGNISED,
                )
        elif len(same_name) > 1 and overwrite.has_failed_before:
            return RetryPending(
                "looking for the new copy",
                f"{len(same_name)} documents have its name and another text",
                Leftover.UNKNOWN,
            )

        created = self._create(project_id, transcript, file_name, video)
        if not isinstance(created, Uploaded) or not old_is_there:
            return created

        try:
            docs_now = self._client.list_docs(project_id)
        except (AuthError, RequestException) as e:
            return _failed("looking for the new copy", e)
        uuids_before = {d["uuid"] for d in docs}
        if not any(
            is_new_copy(d) or (d["file_name"] == file_name and d["uuid"] not in uuids_before)
            for d in docs_now
        ):
            return RetryPending("looking for the new copy", "claude.ai doesn't list it")
        if all(d["uuid"] != overwrite.old_doc_uuid for d in docs_now):
            return created  # somebody else deleted it meanwhile
        return self._delete_old(project_id, overwrite)

    def _own_record(
        self,
        project_id: str,
        overwrite: Overwrite,
        video: Video | None,
    ) -> UploadRecord | None:
        """The upload of the new copy by an earlier attempt, if the history has it."""
        if video is None or self._data_dir is None:
            return None
        record = find_upload(self._data_dir, project_id, video.video_id)
        queued_at = parse_date(overwrite.queued_at)
        if record is None or queued_at is None:
            return None
        uploaded_at = parse_date(record.uploaded_at)
        return record if uploaded_at is not None and uploaded_at >= queued_at else None

    def _delete_old(self, project_id: str, overwrite: Overwrite) -> UploadOutcome:
        """Only call it once the new copy was in the project's list."""
        try:
            self._client.delete_doc(project_id, overwrite.old_doc_uuid)
        except (AuthError, RequestException) as e:
            return _failed("deleting the old document", e, Leftover.OLD_COPY)
        return Uploaded()
