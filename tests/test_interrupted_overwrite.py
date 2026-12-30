"""An overwrite deletes the old copy first, so a bot killed halfway can leave the project with
none. It has to finish by itself after a restart, with no command from the owner (#139).

The overwrite goes through the bot's real application and is killed at one step. The restart is
the real `main_async()` on the same files. claude.ai, Telegram and the calls to YouTube are
faked as in test_queue_through_the_app.py, with a project that keeps its documents."""

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from http import HTTPStatus
from itertools import count

import httpx
import pytest
from curl_cffi.requests import Response
from telegram import CallbackQuery

from knowledger import upload_service
from knowledger.config import Config
from knowledger.history import load_history
from knowledger.queue import Queue
from tests.conftest import FakeClaudeHttp, http_response
from tests.test_feed_to_saved_video import run_until
from tests.test_queue_through_the_app import DOC_NAME, DOCS, LINK, Chat, FakeTelegram

# These two are applied to every test here, like in the file they come from.
from tests.test_queue_through_the_app import _claude as _claude
from tests.test_queue_through_the_app import _youtube as _youtube
from tests.test_queue_through_the_app import config as config
from tests.test_queue_through_the_app import start_bot as start_bot

NEW_TEXT = "the text"  # what _youtube answers
CONFIRMATION = "✅ Saved, after waiting in the queue"


class Killed(BaseException):
    """The process is gone. Not an Exception, so nothing in the bot gets to react to it."""


def _killed(*_args: object, **_kwargs: object) -> Response:
    raise Killed


@dataclass(slots=True)
class FakeProject:
    """A claude.ai project that remembers its documents."""

    http: FakeClaudeHttp
    contents: dict[str, str] = field(default_factory=dict)  # by document uuid
    names: dict[str, str] = field(default_factory=dict)
    _ids: count[int] = field(default_factory=lambda: count(1))

    def __post_init__(self) -> None:
        self.work()

    def work(self) -> None:
        self.http.reply("GET", DOCS, self._list)
        self.http.reply("POST", DOCS, self._create)
        for uuid in self.names:
            self.http.reply("DELETE", f"{DOCS}/{uuid}", lambda _body, uuid=uuid: self._delete(uuid))

    def die_on(self, method: str) -> None:
        path = f"{DOCS}/{next(iter(self.names))}" if method == "DELETE" else DOCS
        self.http.reply(method, path, _killed)

    def _list(self, _body: str | None) -> Response:
        listed = [{"uuid": uuid, "file_name": name} for uuid, name in self.names.items()]
        return http_response(body=listed)

    def _create(self, body: str | None) -> Response:
        doc = json.loads(body or "")
        uuid = f"doc-{next(self._ids)}"
        self.names[uuid], self.contents[uuid] = doc["file_name"], doc["content"]
        self.work()
        return http_response(HTTPStatus.CREATED, {})

    def _delete(self, uuid: str) -> Response:
        del self.names[uuid], self.contents[uuid]
        return http_response(HTTPStatus.NO_CONTENT, {})


@pytest.fixture
def project(claude_http: FakeClaudeHttp, _claude: None) -> FakeProject:
    project = FakeProject(claude_http)
    project._create(json.dumps({"file_name": DOC_NAME, "content": "the old text"}))
    return project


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


_KILLED_AT: dict[str, Callable[[pytest.MonkeyPatch, FakeProject], None]] = {
    "recorded": lambda patch, _project: _die_in(patch, Queue, "claim_by_id"),
    "claimed": lambda _patch, project: project.die_on("GET"),
    "listed": lambda _patch, project: project.die_on("DELETE"),
    "old-copy-deleted": lambda _patch, project: project.die_on("POST"),
    "new-copy-created": lambda patch, _project: _die_in(patch, upload_service, "record_upload"),
    "history-written": lambda patch, _project: _die_in(patch, Queue, "ack"),
}


def _ask_to_overwrite(chat: Chat) -> None:
    chat.send(LINK)
    assert "Already in <b>Reviews</b>" in chat.tap("Reviews")


@pytest.mark.parametrize("step", _KILLED_AT)
def test_overwrite_killed_after_a_step_is_finished_by_the_restart(
    start_bot: Callable[[Config], Chat],
    config: Config,
    project: FakeProject,
    monkeypatch: pytest.MonkeyPatch,
    step: str,
) -> None:
    chat = start_bot(config)
    _ask_to_overwrite(chat)
    with monkeypatch.context() as kill:
        _KILLED_AT[step](kill, project)
        with pytest.raises(Killed):
            chat.tap("Overwrite")
    project.work()

    messages = _restart(config, monkeypatch)

    assert list(project.contents.values()) == [NEW_TEXT]
    assert [CONFIRMATION in message for message in messages] == [True]
    # Killed between the two, the upload is missing from the weekly recap. Known and accepted.
    in_history = 0 if step == "new-copy-created" else 1
    assert len(load_history(config.storage.data_dir)) == in_history


def test_overwrite_killed_before_its_last_message_is_already_done(
    start_bot: Callable[[Config], Chat],
    config: Config,
    project: FakeProject,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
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
    assert list(project.contents.values()) == [NEW_TEXT]


def test_first_start_finishes_what_the_version_before_left_claimed(
    config: Config,
    project: FakeProject,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The file as that version writes it, after a deploy killed it past the delete."""
    [old_doc] = project.names
    project._delete(old_doc)
    entry = {
        "project_id": "p1",
        "video_id": "abc123",
        "file_name": DOC_NAME,
        "transcript": NEW_TEXT,
        "chat_id": 1,
        "video_title": "A made-up talk",
        "queued_at": "2026-01-01T00:00:00+00:00",
        "channel_name": "Some Channel",
        "upload_attempts": 0,
        "overwrite_doc_uuid": old_doc,
        "id": "11111111-1111-4111-8111-111111111111",
        "state": "in_flight",
        "claimed_at": "2026-01-01T00:00:01+00:00",
    }
    config.storage.queue_file.write_text(json.dumps({"version": 2, "entries": [entry]}))

    messages = _restart(config, monkeypatch)

    assert list(project.contents.values()) == [NEW_TEXT]
    assert [CONFIRMATION in message for message in messages] == [True]
