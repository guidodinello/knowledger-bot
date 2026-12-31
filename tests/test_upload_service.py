import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import cast

import pytest
from curl_cffi.requests.exceptions import RequestException

from knowledger.claude_client import AuthError, ClaudeClient, Doc
from knowledger.history import UploadRecord, load_history, record_upload
from knowledger.upload_service import (
    AlreadyExists,
    DeferredForAuth,
    Leftover,
    Overwrite,
    RetryPending,
    TranscriptUploadService,
    Uploaded,
    UploadOutcome,
    Video,
)


class FakeClient:
    """Minimal stand-in for ClaudeClient, mirroring the style of FakeClaudeClient in
    tests/test_bot_queue.py but scoped to just what TranscriptUploadService calls."""

    def __init__(self) -> None:
        self.docs: list[Doc] = []
        self.deleted: list[str] = []
        self.uploaded: list[tuple[str, str, str]] = []
        self.done: list[str] = []
        self.list_docs_error: Exception | None = None
        self.delete_doc_error: Exception | None = None
        self.upload_content_error: Exception | None = None

    def list_docs(self, project_id: str) -> list[Doc]:
        if self.list_docs_error is not None:
            raise self.list_docs_error
        self.done.append("list")
        return list(self.docs)

    def delete_doc(self, project_id: str, doc_uuid: str) -> None:
        if self.delete_doc_error is not None:
            raise self.delete_doc_error
        self.done.append(f"delete {doc_uuid}")
        self.deleted.append(doc_uuid)
        self.docs = [d for d in self.docs if d["uuid"] != doc_uuid]

    def upload_content(self, project_id: str, content: str, file_name: str) -> None:
        if self.upload_content_error is not None:
            raise self.upload_content_error
        self.done.append(f"upload {file_name}")
        self.uploaded.append((project_id, content, file_name))
        uuid = f"new-{len(self.uploaded)}"
        self.docs = [*self.docs, {"uuid": uuid, "file_name": file_name, "content": content}]


class SlowClient(FakeClient):
    """Leaves the other thread time to get in between the steps, if nothing stops it."""

    def __init__(self) -> None:
        super().__init__()
        self.uploading = threading.Event()

    def upload_content(self, project_id: str, content: str, file_name: str) -> None:
        self.uploading.set()
        time.sleep(0.1)
        super().upload_content(project_id, content, file_name)


def test_uploads_when_no_duplicate() -> None:
    client = FakeClient()
    service = TranscriptUploadService(cast(ClaudeClient, client))

    outcome = service.upload("proj", "transcript", "f.md")

    assert outcome == Uploaded()
    assert client.uploaded == [("proj", "transcript", "f.md")]


def test_already_exists_when_file_name_present() -> None:
    client = FakeClient()
    client.docs = [{"uuid": "u1", "file_name": "f.md"}]
    service = TranscriptUploadService(cast(ClaudeClient, client))

    outcome = service.upload("proj", "transcript", "f.md")

    assert outcome == AlreadyExists()
    assert client.uploaded == []


def test_deferred_for_auth_on_list_docs_auth_error() -> None:
    client = FakeClient()
    client.list_docs_error = AuthError("expired")
    service = TranscriptUploadService(cast(ClaudeClient, client))

    outcome = service.upload("proj", "transcript", "f.md")

    assert isinstance(outcome, DeferredForAuth)
    assert "expired" in outcome.error


def test_retry_pending_on_list_docs_transient_error() -> None:
    client = FakeClient()
    client.list_docs_error = RequestException("boom")
    service = TranscriptUploadService(cast(ClaudeClient, client))

    outcome = service.upload("proj", "transcript", "f.md")

    assert isinstance(outcome, RetryPending)
    assert "boom" in outcome.error


def test_deferred_for_auth_on_upload_auth_error() -> None:
    client = FakeClient()
    client.upload_content_error = AuthError("expired")
    service = TranscriptUploadService(cast(ClaudeClient, client))

    outcome = service.upload("proj", "transcript", "f.md")

    assert isinstance(outcome, DeferredForAuth)


def test_retry_pending_on_upload_transient_error() -> None:
    client = FakeClient()
    client.upload_content_error = RequestException("boom")
    service = TranscriptUploadService(cast(ClaudeClient, client))

    outcome = service.upload("proj", "transcript", "f.md")

    assert isinstance(outcome, RetryPending)


QUEUED_AT = "2026-08-04T00:00:00+00:00"
OLD = Overwrite("old", QUEUED_AT)


def test_overwrite_deletes_only_after_the_new_copy_is_listed() -> None:
    client = FakeClient()
    client.docs = [{"uuid": "old", "file_name": "f.md"}]
    service = TranscriptUploadService(cast(ClaudeClient, client))

    outcome = service.upload("proj", "new-transcript", "f.md", overwrite=OLD)

    assert outcome == Uploaded()
    assert client.done == ["list", "upload f.md", "list", "delete old"]


def test_overwrite_skips_delete_when_already_gone_and_replacement_missing() -> None:
    """Old doc already gone, no replacement yet: a fresh attempt should just upload,
    not error out trying to delete something that isn't there."""
    client = FakeClient()
    client.docs = []
    service = TranscriptUploadService(cast(ClaudeClient, client))

    outcome = service.upload("proj", "transcript", "f.md", overwrite=OLD)

    assert outcome == Uploaded()
    assert client.deleted == []
    assert client.uploaded == [("proj", "transcript", "f.md")]


@pytest.mark.parametrize("listed", ["transcript", " transcript\r\n"], ids=["same", "whitespace"])
def test_overwrite_already_landed_is_not_duplicated(listed: str) -> None:
    """Old doc gone AND the new text is there under this name: a prior attempt landed but its
    confirmation was lost. Must not upload again."""
    client = FakeClient()
    client.docs = [{"uuid": "landed", "file_name": "f.md", "content": listed}]
    service = TranscriptUploadService(cast(ClaudeClient, client))

    outcome = service.upload("proj", "transcript", "f.md", overwrite=OLD)

    assert outcome == AlreadyExists()
    assert client.uploaded == []


def test_overwrite_whose_delete_is_refused_says_that_the_old_copy_is_left() -> None:
    client = FakeClient()
    client.docs = [{"uuid": "old", "file_name": "f.md"}]
    client.delete_doc_error = AuthError("expired")
    service = TranscriptUploadService(cast(ClaudeClient, client))

    outcome = service.upload("proj", "transcript", "f.md", overwrite=OLD)

    assert isinstance(outcome, DeferredForAuth)
    assert outcome.leftover is Leftover.OLD_COPY
    assert len(client.docs) == 2


def test_the_same_text_under_another_name_is_not_the_new_copy() -> None:
    """Two videos can both be just "[Music]"."""
    client = FakeClient()
    client.docs = [
        {"uuid": "old", "file_name": "f.md"},
        {"uuid": "other", "file_name": "other.md", "content": "[Music]"},
    ]
    service = TranscriptUploadService(cast(ClaudeClient, client))

    assert service.upload("proj", "[Music]", "f.md", overwrite=OLD) == Uploaded()
    assert [d["file_name"] for d in client.docs] == ["other.md", "f.md"]


def test_another_document_is_not_called_the_new_copy_for_having_its_name(tmp_path: Path) -> None:
    """claude.ai took the upload and never listed it, and the history has it as done."""
    client = FakeClient()
    client.docs = [
        {"uuid": "old", "file_name": "f.md", "content": "old text"},
        {"uuid": "other", "file_name": "f.md", "content": "another text"},
    ]
    _record(tmp_path, "f.md", "vid1")
    service = TranscriptUploadService(cast(ClaudeClient, client), tmp_path)

    outcome = service.upload("proj", "text", "f.md", overwrite=OLD, video=_video("vid1"))

    assert isinstance(outcome, RetryPending)
    assert outcome.leftover is Leftover.UNRECOGNISED
    assert (client.uploaded, client.deleted) == ([], [])


@pytest.mark.parametrize("old_is_listed", [True, False], ids=["old-there", "old-gone"])
def test_overwrite_stops_when_it_cannot_tell_its_own_upload_apart(old_is_listed: bool) -> None:
    client = FakeClient()
    old: list[Doc] = [{"uuid": "old", "file_name": "f.md"}] if old_is_listed else []
    client.docs = [*old, *(Doc(uuid=u, file_name="f.md", content="?") for u in ("a", "b"))]
    service = TranscriptUploadService(cast(ClaudeClient, client))
    again = Overwrite("old", QUEUED_AT, has_failed_before=True)

    outcome = service.upload("proj", "transcript", "f.md", overwrite=again)

    assert isinstance(outcome, RetryPending)
    assert outcome.leftover is Leftover.UNKNOWN
    assert (client.uploaded, client.deleted) == ([], [])
    # The first attempt can't have uploaded anything, so there's nothing to tell apart.
    assert service.upload("proj", "transcript", "f.md", overwrite=OLD) == Uploaded()


@pytest.mark.parametrize("second", ["overwrite", "plain"])
def test_two_threads_with_the_same_video_leave_one_copy(tmp_path: Path, second: str) -> None:
    client = SlowClient()
    client.docs = [{"uuid": "old", "file_name": "f.md", "content": "old text"}]

    def upload(kind: str) -> UploadOutcome:
        service = TranscriptUploadService(cast(ClaudeClient, client), tmp_path)
        overwrite = OLD if kind == "overwrite" else None
        return service.upload("proj", "text", "f.md", overwrite=overwrite, video=_video("vid1"))

    with ThreadPoolExecutor(2) as threads:
        first_outcome = threads.submit(upload, "overwrite")
        assert client.uploading.wait(5)
        second_outcome = threads.submit(upload, second)

    assert first_outcome.result() == Uploaded()
    assert second_outcome.result() == AlreadyExists()
    assert [d.get("content") for d in client.docs] == ["text"]
    assert client.deleted == ["old"]
    assert len(load_history(tmp_path)) == 1


# --- duplicate detection by video id ------------------------------------------------
#
# The two upload paths name the same video differently when the interactive flow can't
# reach the watch page for its upload date: it stores
# "Youtube - Ch - Title", the poller stores "Youtube - Ch - Title - 2026-08-04". Name
# equality alone therefore misses the duplicate and the transcript lands twice.

DATED = "Youtube - Ch - Title - 2026-08-04"
DATELESS = "Youtube - Ch - Title"


def _record(tmp_path: Path, file_name: str, video_id: str, project_id: str = "proj") -> None:
    record_upload(
        tmp_path,
        UploadRecord(
            project_id=project_id,
            file_name=file_name,
            video_title="Title",
            channel_name="Ch",
            uploaded_at="2026-08-04T23:27:00+00:00",
            video_id=video_id,
        ),
    )


def _video(video_id: str) -> Video:
    return Video(video_id, title="Title", channel_name="Ch")


def test_already_uploaded_video_is_not_duplicated_under_a_different_name(tmp_path: Path) -> None:
    client = FakeClient()
    client.docs = [{"uuid": "u1", "file_name": DATELESS}]
    _record(tmp_path, DATELESS, "vid1")
    service = TranscriptUploadService(cast(ClaudeClient, client), tmp_path)

    outcome = service.upload("proj", "transcript", DATED, video=_video("vid1"))

    assert outcome == AlreadyExists()
    assert client.uploaded == []


def test_a_different_video_with_the_same_stem_still_uploads(tmp_path: Path) -> None:
    """A channel that publishes under a recurring title (a daily livestream) produces
    doc names differing only in the date. Those are genuinely different videos and both
    must be stored — the reason detection keys on the video id and not on a
    strip-the-date name comparison."""
    client = FakeClient()
    client.docs = [{"uuid": "u1", "file_name": "Youtube - Ch - Title - 2026-08-03"}]
    _record(tmp_path, "Youtube - Ch - Title - 2026-08-03", "yesterday")
    service = TranscriptUploadService(cast(ClaudeClient, client), tmp_path)

    outcome = service.upload("proj", "transcript", DATED, video=_video("today"))

    assert outcome == Uploaded()
    assert client.uploaded == [("proj", "transcript", DATED)]


def test_history_for_another_project_does_not_block_the_upload(tmp_path: Path) -> None:
    client = FakeClient()
    client.docs = [{"uuid": "u1", "file_name": DATELESS}]
    _record(tmp_path, DATELESS, "vid1", project_id="other-project")
    service = TranscriptUploadService(cast(ClaudeClient, client), tmp_path)

    outcome = service.upload("proj", "transcript", DATED, video=_video("vid1"))

    assert outcome == Uploaded()


def test_history_record_whose_doc_was_deleted_does_not_block_the_upload(tmp_path: Path) -> None:
    """The video was uploaded once and the user has since removed the doc — history
    still remembers it, but the project doesn't have it any more, so re-uploading is
    exactly right. Only a doc that is actually still there counts as a duplicate."""
    client = FakeClient()
    client.docs = []
    _record(tmp_path, DATELESS, "vid1")
    service = TranscriptUploadService(cast(ClaudeClient, client), tmp_path)

    outcome = service.upload("proj", "transcript", DATED, video=_video("vid1"))

    assert outcome == Uploaded()


def test_unreadable_history_falls_back_to_name_matching(tmp_path: Path) -> None:
    """History is best-effort. A corrupt file degrades detection to what it was before
    identity matching existed; it must never fail the upload."""
    (tmp_path / "upload_history.json").write_text("{ not json")
    client = FakeClient()
    client.docs = [{"uuid": "u1", "file_name": DATELESS}]
    service = TranscriptUploadService(cast(ClaudeClient, client), tmp_path)

    assert service.upload("proj", "transcript", DATED, video=_video("vid1")) == Uploaded()
    assert service.upload("proj", "transcript", DATELESS, video=_video("vid1")) == AlreadyExists()


def test_without_a_data_dir_detection_is_by_name_only(tmp_path: Path) -> None:
    """cli.py has no DATA_DIR to read a history from — it keeps the original behaviour
    rather than gaining a half-working identity check."""
    client = FakeClient()
    client.docs = [{"uuid": "u1", "file_name": DATELESS}]
    _record(tmp_path, DATELESS, "vid1")
    service = TranscriptUploadService(cast(ClaudeClient, client))

    assert service.upload("proj", "transcript", DATED, video=_video("vid1")) == Uploaded()


def test_overwrite_that_already_landed_under_a_different_name_is_not_duplicated(
    tmp_path: Path,
) -> None:
    """Same lost-confirmation case as the name-matched one, but the replacement landed
    under the re-resolved canonical name while this retry still carries the old one."""
    client = FakeClient()
    client.docs = [{"uuid": "landed", "file_name": DATED}]
    _record(tmp_path, DATED, "vid1")
    service = TranscriptUploadService(cast(ClaudeClient, client), tmp_path)

    outcome = service.upload("proj", "transcript", DATELESS, overwrite=OLD, video=_video("vid1"))

    assert outcome == AlreadyExists()
    assert client.uploaded == []


def test_find_existing_returns_the_doc_stored_under_the_other_name(tmp_path: Path) -> None:
    """bot.py's pre-upload check needs the doc itself, not just a boolean: its uuid is
    what the Overwrite button deletes."""
    client = FakeClient()
    docs: list[Doc] = [{"uuid": "u1", "file_name": DATELESS}]
    _record(tmp_path, DATELESS, "vid1")
    service = TranscriptUploadService(cast(ClaudeClient, client), tmp_path)

    assert service.find_existing("proj", DATED, docs, video_id="vid1") == docs[0]
    assert service.find_existing("proj", DATED, docs, video_id="other") is None
    assert service.find_existing("proj", DATED, docs) is None


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
