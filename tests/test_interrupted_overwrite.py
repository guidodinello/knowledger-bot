"""An overwrite uploads the new copy, sees it in the project's list, and only then deletes the
old one (#171). Wherever it stops, the project has a copy. After a restart it has exactly one,
with the new text and with no command from the owner (#139).

The overwrite goes through the bot's real application and is stopped at one step. The restart is
the real `main_async()` on the same files. claude.ai, Telegram and the calls to YouTube are
faked as in test_queue_through_the_app.py, with a project that keeps its documents."""

import asyncio
import json
from collections.abc import Callable, Iterator
from http import HTTPStatus
from itertools import count
from pathlib import Path

import httpx
import pytest
from curl_cffi.requests import Response
from curl_cffi.requests.exceptions import Timeout
from telegram import CallbackQuery

from knowledger import upload_service
from knowledger.config import Config
from knowledger.history import UploadRecord, load_history, record_upload
from knowledger.persistence import PersistenceIOError
from knowledger.queue import Queue
from tests.conftest import (
    FIRST_ORG_UNREADABLE,
    ONE_ORG,
    Document,
    FakeClaudeHttp,
    FakeProject,
    http_response,
)
from tests.test_feed_to_saved_video import run_until
from tests.test_queue_through_the_app import (
    BROKEN,
    CLOUDFLARE_BLOCK,
    DEAD_TOKEN,
    DOC_NAME,
    DOCS,
    FORBIDDEN_PROJECT,
    LINK,
    Chat,
    FakeTelegram,
)

# These two are applied to every test here, like in the file they come from.
from tests.test_queue_through_the_app import _claude as _claude
from tests.test_queue_through_the_app import _youtube as _youtube
from tests.test_queue_through_the_app import config as config
from tests.test_queue_through_the_app import start_bot as start_bot

OLD_TEXT = "the old text"
NEW_TEXT = "the text"  # what _youtube answers
UNDATED_NAME = "Youtube - Some Channel - A made-up talk"
CONFIRMATION = "✅ Saved, after waiting in the queue"
QUEUED_AT = "2026-01-01T00:00:00+00:00"
TOO_LARGE = http_response(HTTPStatus.CONTENT_TOO_LARGE, {})

type StartBot = Callable[[Config], Chat]


class Killed(BaseException):
    """The process is gone. Not an Exception, so nothing in the bot gets to react to it."""


def _killed(*_args: object, **_kwargs: object) -> Response:
    raise Killed


def _lost(*_args: object) -> Response:
    raise Timeout("no answer")


@pytest.fixture
def empty_project(claude_http: FakeClaudeHttp, _claude: None) -> Iterator[FakeProject]:
    project = FakeProject(claude_http, DOCS)
    yield project
    assert project.emptied_by == [], "the bot deleted the only copy"


@pytest.fixture
def project(empty_project: FakeProject) -> FakeProject:
    """With the old copy, `doc-1`."""
    empty_project.put(DOC_NAME, OLD_TEXT)
    return empty_project


OLD_COPY = "doc-1"


def _restart(
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
) -> list[str]:
    """Run the deployed bot until its retry queue is empty. Returns what it told the owner."""
    telegram = FakeTelegram()

    async def handle(transport: object, request: httpx.Request) -> httpx.Response:
        return await telegram.handle(transport, request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    queue = Queue(path=config.storage.queue_file)
    settled_checks = count()

    def done() -> bool:
        # A little longer than the queue, for a message that comes after the last write.
        return not queue.peek() and next(settled_checks) > 10

    asyncio.run(run_until(config, done))
    return [message.text for message in telegram.messages.values()]


def _die_in(monkeypatch: pytest.MonkeyPatch, owner: object, name: str) -> None:
    monkeypatch.setattr(owner, name, _killed)


def _ask_to_overwrite(chat: Chat) -> None:
    chat.send(LINK)
    assert "Already in <b>Reviews</b>" in chat.tap("Reviews")


def _new_records(config: Config) -> list[UploadRecord]:
    """What the history has under the new copy's name."""
    return [r for r in load_history(config.storage.data_dir) if r.file_name == DOC_NAME]


# --- Every place where it can stop ---------------------------------------------------

type Stop = Callable[[pytest.MonkeyPatch, FakeProject], None]


def _hide_the_new_copy(project: FakeProject) -> None:
    project.after["POST"] = lambda: project.hidden.add(list(project.documents)[-1])


def _in_the_first_list(project: FakeProject, answer: Callable[[], Response]) -> None:
    """The one before it is the button's own, which checks that the old copy is there."""
    project.after_request = lambda count: count > 1 or project.instead.update(GET=answer)
    project.requests = 0


def _after_the_upload(project: FakeProject, answer: Callable[[], Response]) -> None:
    project.after["POST"] = lambda: project.instead.update(GET=answer)


# By the row of the table in the pull request.
_KILLED_AT: dict[str, Stop] = {
    "2-recorded": lambda patch, _project: _die_in(patch, Queue, "claim_by_id"),
    "3-first-list": lambda _patch, project: _in_the_first_list(project, _killed),
    "4-before-the-upload": lambda _patch, project: project.instead.update(POST=_killed),
    "5-upload-landed": lambda _patch, project: project.after.update(POST=_killed),
    "5-before-the-history": lambda patch, _project: _die_in(patch, upload_service, "record_upload"),
    "6-second-list": lambda _patch, project: _after_the_upload(project, _killed),
    "8-before-the-delete": lambda _patch, project: project.instead.update(DELETE=_killed),
    "9-delete-landed": lambda _patch, project: project.after.update(DELETE=_killed),
    "10-before-the-entry-is-removed": lambda patch, _project: _die_in(patch, Queue, "ack"),
}
_FAILS_AT: dict[str, Stop] = {
    "3-first-list": lambda _patch, project: _in_the_first_list(project, lambda: BROKEN),
    "4-upload-refused": lambda _patch, project: project.instead.update(POST=lambda: BROKEN),
    "4-upload-never-arrived": lambda _patch, project: project.instead.update(POST=_lost),
    "5-answer-lost": lambda _patch, project: project.after.update(POST=_lost),
    "6-second-list": lambda _patch, project: _after_the_upload(project, lambda: BROKEN),
    "6-token-dies": lambda _patch, project: _after_the_upload(project, lambda: DEAD_TOKEN),
    "7-not-listed-yet": lambda _patch, project: _hide_the_new_copy(project),
    "8-delete-fails": lambda _patch, project: project.instead.update(DELETE=lambda: BROKEN),
    "8-delete-refused": lambda _patch, project: project.instead.update(
        DELETE=lambda: FORBIDDEN_PROJECT,
    ),
    "8-token-dies": lambda _patch, project: project.instead.update(DELETE=lambda: DEAD_TOKEN),
    "9-delete-answer-lost": lambda _patch, project: project.after.update(DELETE=_lost),
}


@pytest.mark.parametrize(
    ("old_name", "old_text"),
    [(DOC_NAME, OLD_TEXT), (UNDATED_NAME, OLD_TEXT), (DOC_NAME, NEW_TEXT)],
    ids=["same-name", "other-name", "same-name-and-text"],
)
@pytest.mark.parametrize(
    ("stop", "is_killed"),
    [
        *(pytest.param(stop, True, id=f"killed-{step}") for step, stop in _KILLED_AT.items()),
        *(pytest.param(stop, False, id=f"fails-{step}") for step, stop in _FAILS_AT.items()),
    ],
)
def test_overwrite_that_stops_at_a_step_is_finished_by_the_restart(
    request: pytest.FixtureRequest,
    start_bot: StartBot,
    config: Config,
    empty_project: FakeProject,
    monkeypatch: pytest.MonkeyPatch,
    stop: Stop,
    is_killed: bool,
    old_name: str,
    old_text: str,
) -> None:
    project = empty_project
    old_copy = project.put(old_name, old_text)
    if old_name != DOC_NAME:  # what tells the bot that it's the same video
        record_upload(config.storage.data_dir, _record(old_name, "2025-12-31T00:00:00+00:00"))
    chat = start_bot(config)
    _ask_to_overwrite(chat)
    with monkeypatch.context() as patch:
        stop(patch, project)
        if is_killed:
            with pytest.raises(Killed):
                chat.tap("Overwrite")
        else:
            assert "✅" not in chat.tap("Overwrite")
    assert project.documents, "stopped with no copy"
    project.works_again()

    messages = _restart(config, monkeypatch)

    assert list(project.documents.values()) == [Document(DOC_NAME, NEW_TEXT)]
    assert old_copy not in project.documents
    assert project.uploads == 1
    assert [CONFIRMATION in message for message in messages] == [True]
    # As with any upload whose answer never came, the history doesn't have the ones of row 5.
    is_row_5 = "-5-" in request.node.name
    assert len(_new_records(config)) == (0 if is_row_5 else 1)


def _record(file_name: str, uploaded_at: str) -> UploadRecord:
    return UploadRecord("p1", file_name, "A made-up talk", "Some Channel", uploaded_at, "abc123")


def test_overwrite_that_cannot_be_recorded_leaves_the_old_copy(
    start_bot: StartBot,
    config: Config,
    project: FakeProject,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Row 1."""

    def disk_full(*_args: object) -> None:
        raise PersistenceIOError(Path("q.json"), "disk full")

    chat = start_bot(config)
    _ask_to_overwrite(chat)
    monkeypatch.setattr(Queue, "enqueue", disk_full)

    assert "It's untouched" in chat.tap("Overwrite")
    assert project.texts == [OLD_TEXT]


@pytest.mark.parametrize(
    ("requests", "status"),
    [
        pytest.param(1, "Couldn't replace it just now", id="3-first-list"),
        pytest.param(2, "Couldn't replace it just now", id="4-upload"),
        pytest.param(3, "I sent the new copy", id="6-second-list"),
        pytest.param(4, "I couldn't delete the old one yet", id="8-delete"),
    ],
)
def test_overwrite_waits_while_an_organization_cannot_be_read(
    start_bot: StartBot,
    config: Config,
    project: FakeProject,
    claude_http: FakeClaudeHttp,
    monkeypatch: pytest.MonkeyPatch,
    requests: int,
    status: str,
) -> None:
    """It's like any other request that fails there. The organization is remembered, so it's only
    asked for again halfway if a new token arrives."""
    chat = start_bot(config)
    _ask_to_overwrite(chat)

    def new_token(count: int) -> None:
        if count == requests:
            claude_http.reply("GET", "/organizations", FIRST_ORG_UNREADABLE)
            chat.app.bot_data["claude_client"].update_token("sk-ant-sid01-new-synthetic")

    project.after_request, project.requests = new_token, 0

    answer = chat.tap("Overwrite")

    assert status in answer
    assert "is full" not in answer
    claude_http.reply("GET", "/organizations", ONE_ORG)
    project.works_again()
    _restart(config, monkeypatch)
    assert project.texts == [NEW_TEXT]
    assert project.uploads == 1


def test_overwrite_killed_before_its_last_message_is_already_done(
    start_bot: StartBot,
    config: Config,
    project: FakeProject,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Row 11."""
    chat = start_bot(config)
    _ask_to_overwrite(chat)
    show = CallbackQuery.edit_message_text

    async def die_when_done(query: CallbackQuery, text: str, *args: object, **kwargs: object):
        if "Replaced" in text:
            raise Killed
        return await show(query, text, *args, **kwargs)  # type: ignore[arg-type]

    with monkeypatch.context() as kill:
        kill.setattr(CallbackQuery, "edit_message_text", die_when_done)
        with pytest.raises(Killed):
            chat.tap("Overwrite")

    assert _restart(config, monkeypatch) == []
    assert project.texts == [NEW_TEXT]


# --- The delete keeps failing --------------------------------------------------------


def test_a_delete_that_keeps_failing_never_uploads_again(
    start_bot: StartBot,
    config: Config,
    project: FakeProject,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chat = start_bot(config)
    _ask_to_overwrite(chat)
    project.instead["DELETE"] = lambda: BROKEN

    status = chat.tap("Overwrite")

    assert "I couldn't delete the old one yet" in status
    assert "I'll keep trying" in status
    assert "is full" not in status
    for _ in range(3):
        chat = start_bot(config)
        chat.send("/refresh")
        chat.send("/refresh")
    assert project.texts == [OLD_TEXT, NEW_TEXT]
    assert project.uploads == 1
    assert len(_new_records(config)) == 1

    project.works_again()
    _restart(config, monkeypatch)
    assert project.texts == [NEW_TEXT]


@pytest.mark.parametrize("landed", [True, False])
def test_a_delete_that_fails_never_asks_the_owner_to_delete(
    start_bot: StartBot,
    config: Config,
    project: FakeProject,
    landed: bool,
) -> None:
    """Row 9: maybe only the answer was lost, and then the only copy left is the new one."""
    chat = start_bot(config)
    _ask_to_overwrite(chat)
    (project.after if landed else project.instead)["DELETE"] = _lost

    status = chat.tap("Overwrite")

    assert "The new copy is saved, but I couldn't delete the old one yet" in status
    assert "I'll keep trying" in status
    assert "copies" not in status
    assert "claude.ai" not in status


def test_a_token_that_dies_before_the_delete_is_asked_for(
    start_bot: StartBot,
    config: Config,
    project: FakeProject,
) -> None:
    chat = start_bot(config)
    _ask_to_overwrite(chat)
    project.instead["DELETE"] = lambda: DEAD_TOKEN

    status = chat.tap("Overwrite")

    assert "Waiting on a valid token" in status
    assert "The new copy is saved" in status


def _crash() -> Response:
    raise KeyError("a bug nobody expected")


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        pytest.param(lambda: BROKEN, "I sent the new copy", id="error"),
        pytest.param(lambda: CLOUDFLARE_BLOCK, "I sent the new copy", id="block"),
        pytest.param(lambda: DEAD_TOKEN, "I sent the new copy", id="token"),
        pytest.param(_crash, "It's queued", id="crash"),
    ],
)
def test_a_new_copy_that_was_not_seen_is_not_called_saved_and_not_sent_again(
    start_bot: StartBot,
    config: Config,
    project: FakeProject,
    answer: Callable[[], Response],
    said: str,
) -> None:
    """Row 6. Otherwise the owner could delete the only copy that is known to be there."""
    chat = start_bot(config)
    _ask_to_overwrite(chat)
    _after_the_upload(project, answer)

    status = chat.tap("Overwrite")

    assert said in status
    assert "is saved" not in status
    assert "copies" not in status
    assert "is full" not in status
    for _ in range(3):
        chat.send("/refresh")
    project.works_again()
    assert "1 queued upload(s) saved" in chat.send("/refresh")
    assert project.texts == [NEW_TEXT]
    assert project.uploads == 1


# --- claude.ai accepts the new copy and doesn't list it ------------------------------


@pytest.mark.parametrize("old_is_there", [True, False], ids=["old-there", "old-gone"])
def test_a_copy_that_is_never_listed_is_sent_once_by_each_process(
    start_bot: StartBot,
    config: Config,
    project: FakeProject,
    old_is_there: bool,
) -> None:
    """Row 7."""
    chat = start_bot(config)
    _ask_to_overwrite(chat)
    _hide_the_new_copy(project)

    status = chat.tap("Overwrite")

    assert "claude.ai accepted the new copy but doesn't list it" in status
    assert "The old one is still there" in status
    assert "is full" not in status
    if not old_is_there:
        project.delete_by_hand(OLD_COPY)
    for _ in range(4):
        assert "1 still failing" in chat.send("/refresh")
    assert project.uploads == 1

    chat = start_bot(config)
    for _ in range(4):
        chat.send("/refresh")
    assert project.uploads == 2
    assert (OLD_COPY in project.documents) is old_is_there

    project.works_again()
    chat.send("/refresh")
    assert "Nothing queued" in chat.send("/inqueue")
    assert OLD_COPY not in project.documents


def test_a_document_that_appears_meanwhile_is_not_the_new_copy(
    start_bot: StartBot,
    config: Config,
    project: FakeProject,
) -> None:
    """claude.ai creates nothing, and somebody adds a document with the same name."""
    chat = start_bot(config)
    _ask_to_overwrite(chat)

    def swap() -> None:
        project.delete_by_hand(list(project.documents)[-1])
        project.put(DOC_NAME, "another text")

    project.after["POST"] = swap

    assert "doesn't list it" in chat.tap("Overwrite")
    project.delete_by_hand(OLD_COPY)  # as the owner could do then
    chat.send("/refresh")

    assert project.texts == ["another text"]
    assert "A made-up talk" in chat.send("/inqueue")  # so the new text isn't lost


# --- Other documents with the same name ----------------------------------------------


@pytest.mark.parametrize("others", [1, 2])
@pytest.mark.parametrize("newest_first", [False, True])
def test_only_the_copy_that_the_owner_chose_is_deleted(
    start_bot: StartBot,
    config: Config,
    project: FakeProject,
    newest_first: bool,
    others: int,
) -> None:
    for n in range(others):
        project.put(DOC_NAME, f"another text {n}")
    project.newest_first = newest_first
    chat = start_bot(config)
    _ask_to_overwrite(chat)
    [button] = [m.buttons["Overwrite"] for m in chat.telegram.messages.values() if m.buttons]
    chosen = button.split(":")[1]
    before = dict(project.documents)

    assert "✅ Replaced" in chat.tap("Overwrite")

    assert before.keys() - project.documents.keys() == {chosen}
    assert project.texts.count(NEW_TEXT) == 1


def test_documents_with_the_same_name_do_not_stop_a_first_upload_that_failed_once(
    start_bot: StartBot,
    config: Config,
    project: FakeProject,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project.put(DOC_NAME, "another text")
    chat = start_bot(config)
    _ask_to_overwrite(chat)
    project.instead["POST"] = lambda: BROKEN
    chat.tap("Overwrite")
    project.works_again()

    _restart(config, monkeypatch)

    assert project.texts == ["another text", NEW_TEXT]


def test_an_old_button_does_not_cancel_a_delete_that_is_pending(
    start_bot: StartBot,
    config: Config,
    project: FakeProject,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Two questions about the first copy. The second one is answered, and then its new copy is
    replaced too, with a delete that fails."""

    def newest_text(text: str) -> None:
        monkeypatch.setattr("knowledger.bot.fetch_transcript", lambda *_a, **_k: text)

    chat = start_bot(config)
    _ask_to_overwrite(chat)
    _ask_to_overwrite(chat)
    newest_text("the second text")
    assert "✅ Replaced" in chat.tap("Overwrite")
    _ask_to_overwrite(chat)
    newest_text("the third text")
    project.instead["DELETE"] = lambda: BROKEN
    assert "I couldn't delete the old one yet" in chat.tap("Overwrite")

    assert "✅ Already replaced" in chat.tap("Overwrite")  # the only button left is the first

    assert project.uploads == 2
    project.works_again()
    assert "1 queued upload(s) saved" in chat.send("/refresh")
    assert project.texts == ["the third text"]


def test_an_old_button_with_no_copy_left_asks_for_the_link(
    start_bot: StartBot,
    config: Config,
    project: FakeProject,
) -> None:
    chat = start_bot(config)
    _ask_to_overwrite(chat)
    project.delete_by_hand(OLD_COPY)

    assert "Send the link again" in chat.tap("Overwrite")
    assert "Nothing queued" in chat.send("/inqueue")
    assert project.uploads == 0


def test_an_old_button_with_no_copy_left_finishes_what_is_queued(
    start_bot: StartBot,
    config: Config,
    project: FakeProject,
) -> None:
    """Two questions about one copy. The owner answers one, the project is full, and they delete
    the old copy as they were told."""
    chat = start_bot(config)
    _ask_to_overwrite(chat)
    _ask_to_overwrite(chat)
    project.instead["POST"] = lambda: TOO_LARGE
    assert "If the project is full" in chat.tap("Overwrite")
    project.delete_by_hand(OLD_COPY)

    status = chat.tap("Overwrite")

    assert "It's queued" in status
    assert "Send the link again" not in status
    assert "is full" not in status  # there's no old copy to delete any more
    project.works_again()
    chat.send("/refresh")
    assert project.texts == [NEW_TEXT]


@pytest.mark.parametrize("answer", [BROKEN, DEAD_TOKEN], ids=["error", "token"])
def test_an_old_button_that_cannot_be_checked_does_not_cancel_a_pending_delete(
    start_bot: StartBot,
    config: Config,
    project: FakeProject,
    answer: Response,
) -> None:
    _write_entry(config, overwrite_doc_uuid="doc-2", state="pending", claimed_at=None)
    chat = start_bot(config)
    chat.app.bot_data["queue"].ack("11111111-1111-4111-8111-111111111111")
    _ask_to_overwrite(chat)
    _write_entry(config, overwrite_doc_uuid="doc-2", state="pending", claimed_at=None)
    project.instead["GET"] = lambda: answer

    chat.tap("Overwrite")

    [entry] = chat.app.bot_data["queue"].peek()
    assert entry.overwrite_doc_uuid == "doc-2"


@pytest.mark.parametrize("newest_first", [False, True])
def test_the_link_sent_again_between_the_two_copies_replaces_the_old_one(
    start_bot: StartBot,
    config: Config,
    project: FakeProject,
    newest_first: bool,
) -> None:
    """Replacing the new one would leave the old one there for good."""
    chat = start_bot(config)
    _ask_to_overwrite(chat)
    project.instead["DELETE"] = lambda: BROKEN
    chat.tap("Overwrite")
    project.newest_first = newest_first

    _ask_to_overwrite(chat)
    assert project.uploads == 1  # sending the link saves no third copy
    project.works_again()

    assert "✅ Replaced" in chat.tap("Overwrite")
    assert project.texts == [NEW_TEXT]
    assert project.uploads == 1
    assert "Nothing queued" in chat.send("/inqueue")


# --- Entries from the version before, which deleted first ----------------------------


def _write_entry(config: Config, **changes: object) -> None:
    """As that version writes it, after a deploy killed it halfway."""
    entry = {
        "project_id": "p1",
        "video_id": "abc123",
        "file_name": DOC_NAME,
        "transcript": NEW_TEXT,
        "chat_id": 1,
        "video_title": "A made-up talk",
        "queued_at": QUEUED_AT,
        "channel_name": "Some Channel",
        "upload_attempts": 0,
        "overwrite_doc_uuid": OLD_COPY,
        "id": "11111111-1111-4111-8111-111111111111",
        "state": "in_flight",
        "claimed_at": "2026-01-01T00:00:01+00:00",
    }
    config.storage.queue_file.write_text(json.dumps({"version": 2, "entries": [entry | changes]}))


@pytest.mark.parametrize(
    ("texts", "uploads"),
    [
        pytest.param([OLD_TEXT], 1, id="12-old-copy-there"),
        pytest.param([], 1, id="13-no-copy"),
        pytest.param([None, NEW_TEXT], 0, id="14-new-copy-there"),
    ],
)
def test_first_start_finishes_what_the_version_before_left(
    config: Config,
    empty_project: FakeProject,
    monkeypatch: pytest.MonkeyPatch,
    texts: list[str | None],
    uploads: int,
) -> None:
    project = empty_project
    for text in texts:
        uuid = project.put(DOC_NAME, text or OLD_TEXT)
        if text is None:
            project.delete_by_hand(uuid)
    if not texts:
        project.delete_by_hand(project.put(DOC_NAME, OLD_TEXT))
    _write_entry(config)

    messages = _restart(config, monkeypatch)

    assert project.texts == [NEW_TEXT]
    assert project.uploads == uploads
    assert [CONFIRMATION in message for message in messages] == [True]


@pytest.mark.parametrize("is_in_the_history", [True, False])
@pytest.mark.parametrize("name", [DOC_NAME, UNDATED_NAME])
def test_another_document_is_not_taken_for_the_new_copy(
    config: Config,
    project: FakeProject,
    monkeypatch: pytest.MonkeyPatch,
    is_in_the_history: bool,
    name: str,
) -> None:
    """Row 15: the old copy is gone, and a document of this video has another text. Two that the
    owner can see are better than saying "saved" and losing the new text."""
    project.delete_by_hand(OLD_COPY)
    project.put(name, "another text")
    if is_in_the_history:  # which only says that claude.ai accepted something
        record_upload(config.storage.data_dir, _record(name, "2026-01-01T00:00:02+00:00"))
    _write_entry(config)

    messages = _restart(config, monkeypatch)

    assert project.texts == ["another text", NEW_TEXT]
    assert [CONFIRMATION in message for message in messages] == [True]


def test_what_the_version_before_noted_is_not_read_as_two_copies(
    start_bot: StartBot,
    config: Config,
    project: FakeProject,
) -> None:
    """With a dead token it noted every queued overwrite as unfinished. Nothing was uploaded,
    so the owner mustn't be told to delete the old copy."""
    _write_entry(config, state="pending", claimed_at=None)
    video = {"list": "queue", "video": "abc123", "project": "p1"}
    noted = {
        "video": video,
        "last_problem": "OVERWRITE_UNFINISHED",
        "upload_fails_since": None,
        "no_transcript_since": None,
        "blocked_since": None,
    }
    config.storage.reported_file.write_text(
        json.dumps(
            {
                "reported": [{"reason": "OVERWRITE_UNFINISHED", "about": "", "video": video}],
                "check_problems": {},
                "waiting": [noted],
                "feeds_fail_since": {},
            },
        ),
    )
    project.instead["GET"] = lambda: DEAD_TOKEN
    chat = start_bot(config)

    chat.send("/refresh")
    status = chat.send("/inqueue")

    assert "The replacement isn't finished" in status
    assert not any("is saved" in m.text for m in chat.telegram.messages.values())
    assert project.texts == [OLD_TEXT]


# --- A project that takes no more documents ------------------------------------------


@pytest.mark.parametrize("refusal", [TOO_LARGE, FORBIDDEN_PROJECT], ids=["4xx", "forbidden"])
def test_a_full_project_keeps_the_old_copy_and_says_what_to_do(
    start_bot: StartBot,
    config: Config,
    project: FakeProject,
    monkeypatch: pytest.MonkeyPatch,
    refusal: Response,
) -> None:
    chat = start_bot(config)
    _ask_to_overwrite(chat)
    project.instead["POST"] = lambda: refusal

    status = chat.tap("Overwrite")

    assert "Couldn't replace it just now" in status
    assert "If the project is full, delete the old copy in claude.ai" in status
    assert project.texts == [OLD_TEXT]

    project.delete_by_hand(OLD_COPY)
    project.works_again()
    _restart(config, monkeypatch)
    assert project.texts == [NEW_TEXT]


_CHALLENGE = "<title>Just a moment...</title>"


@pytest.mark.parametrize(
    ("method", "answer"),
    [
        pytest.param("POST", lambda: CLOUDFLARE_BLOCK, id="block"),
        pytest.param(
            "POST",
            lambda: http_response(HTTPStatus.SERVICE_UNAVAILABLE, _CHALLENGE),
            id="passing-block",
        ),
        pytest.param(
            "POST",
            lambda: http_response(HTTPStatus.TOO_MANY_REQUESTS, {}),
            id="too-many-requests",
        ),
        pytest.param("POST", lambda: BROKEN, id="claude-is-down"),
        pytest.param("POST", _lost, id="no-answer"),
        pytest.param("POST", lambda: DEAD_TOKEN, id="token"),
        pytest.param("GET", lambda: BROKEN, id="list"),
        pytest.param("GET", lambda: FORBIDDEN_PROJECT, id="list-refused"),
    ],
)
def test_nothing_else_is_taken_for_a_full_project(
    start_bot: StartBot,
    config: Config,
    project: FakeProject,
    method: str,
    answer: Callable[[], Response],
) -> None:
    """An owner who deletes the old copy then has none until the next upload works."""
    chat = start_bot(config)
    _ask_to_overwrite(chat)
    project.instead[method] = answer

    assert "is full" not in chat.tap("Overwrite")
    assert project.texts == [OLD_TEXT]


# --- Dropping it ---------------------------------------------------------------------


def test_drop_with_both_copies_there_says_so_and_leaves_them(
    start_bot: StartBot,
    config: Config,
    project: FakeProject,
) -> None:
    chat = start_bot(config)
    _ask_to_overwrite(chat)
    project.instead["DELETE"] = lambda: BROKEN
    chat.tap("Overwrite")
    chat.send("/drop")

    assert "the old copy, the new one, both or none" in chat.tap("A made-up talk")
    assert "🗑 Dropped" in chat.tap("Drop it")
    assert project.texts == [OLD_TEXT, NEW_TEXT]
