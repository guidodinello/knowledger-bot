"""The overwrite button, /refresh and a restart, as the owner uses them.

Messages and button taps go through the bot's real application, with Telegram and claude.ai
faked at the HTTP level. Only the two calls to YouTube are replaced. A video counts as
"still waiting" when a later /refresh saves it.
"""

import asyncio
import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from http import HTTPStatus
from itertools import count
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
from telegram import Update
from telegram.ext import Application

from knowledger.bot import build_application
from knowledger.config import (
    ClaudeSettings,
    Config,
    LoggerConfig,
    StorageSettings,
    TelegramSettings,
)
from knowledger.queue import Queue
from knowledger.youtube import VideoMetadata
from tests.conftest import API, ORG_ID, FakeClaudeHttp, http_response

LINK = "https://youtu.be/abc123"
DOC_NAME = "Youtube - Some Channel - A made-up talk - 2026-01-01"
PROJECTS = [{"uuid": "p1", "name": "Reviews"}, {"uuid": "p2", "name": "Archive"}]
DOCS = f"/organizations/{ORG_ID}/projects/p1/docs"
OLD_DOC = {"uuid": "old-doc", "file_name": DOC_NAME}

CREATED = http_response(HTTPStatus.CREATED, {})
DELETED = http_response(HTTPStatus.NO_CONTENT, {})
BROKEN = http_response(HTTPStatus.INTERNAL_SERVER_ERROR, {})
DEAD_TOKEN = http_response(
    HTTPStatus.FORBIDDEN,
    {"error": {"details": {"error_code": "account_session_invalid"}}},
)


@dataclass(slots=True)
class Message:
    text: str
    buttons: dict[str, str]  # label -> callback data


def _buttons(params: dict[str, str]) -> dict[str, str]:
    markup = json.loads(params.get("reply_markup", "{}"))
    rows = markup.get("inline_keyboard", [])
    return {button["text"]: button["callback_data"] for row in rows for button in row}


def _telegram_message(message_id: int) -> dict[str, object]:
    return {
        "message_id": message_id,
        "date": int(datetime.now(UTC).timestamp()),  # 0 would mean "too old to edit"
        "chat": {"id": 1, "type": "private"},
    }


@dataclass(slots=True)
class FakeTelegram:
    """The chat as the owner sees it: each of the bot's messages as it reads now."""

    messages: dict[int, Message] = field(default_factory=dict)

    async def handle(self, _transport: object, request: httpx.Request) -> httpx.Response:
        params = {name: values[0] for name, values in parse_qs(request.content.decode()).items()}
        result: object = True
        match request.url.path.rsplit("/", 1)[-1]:
            case "getMe":
                result = {"id": 9, "is_bot": True, "first_name": "Fake", "username": "fake_bot"}
            case "sendMessage":
                message_id = len(self.messages) + 1
                self.messages[message_id] = Message(params["text"], _buttons(params))
                result = _telegram_message(message_id)
            case "editMessageText":
                edited = Message(params["text"], _buttons(params))
                self.messages[int(params["message_id"])] = edited
            case "editMessageReplyMarkup":
                self.messages[int(params["message_id"])].buttons = _buttons(params)
            case "answerCallbackQuery":
                pass
            case method:
                raise AssertionError(f"Unexpected Telegram call: {method}")
        return httpx.Response(HTTPStatus.OK, json={"ok": True, "result": result})


@dataclass(slots=True)
class Chat:
    """The owner talking to one run of the bot. Each call returns once the bot is done."""

    app: Application
    telegram: FakeTelegram
    runner: asyncio.Runner
    _ids: Iterator[int] = field(default_factory=lambda: count(1000))

    def send(self, text: str) -> str:
        """Type `text`, and return the bot's reply to it as it reads in the end."""
        reply_id = len(self.telegram.messages) + 1
        self.type(text)
        return self.telegram.messages[reply_id].text

    def type(self, text: str) -> None:
        """Type `text`, which the bot may leave unanswered."""
        entities = [{"type": "bot_command", "offset": 0, "length": len(text)}]
        message = _telegram_message(next(self._ids)) | {
            "from": {"id": 1, "is_bot": False, "first_name": "Owner"},
            "text": text,
            "entities": entities if text.startswith("/") else [],
        }
        self._deliver({"message": message})

    def tap(self, label: str) -> str:
        """Tap the newest button called `label`, and return how its message reads in the end."""
        message_id, data = next(
            (message_id, message.buttons[label])
            for message_id, message in reversed(self.telegram.messages.items())
            if label in message.buttons
        )
        query = {
            "id": str(next(self._ids)),
            "from": {"id": 1, "is_bot": False, "first_name": "Owner"},
            "chat_instance": "1",
            "data": data,
            "message": _telegram_message(message_id),
        }
        self._deliver({"callback_query": query})
        return self.telegram.messages[message_id].text

    def buttons(self) -> list[str]:
        """The buttons under the bot's newest message."""
        return list(self.telegram.messages[max(self.telegram.messages)].buttons)

    def _deliver(self, content: dict[str, object]) -> None:
        update = Update.de_json({"update_id": next(self._ids)} | content, self.app.bot)
        self.runner.run(self.app.process_update(update))


@pytest.fixture(autouse=True)
def _youtube(monkeypatch: pytest.MonkeyPatch) -> None:
    metadata = VideoMetadata("abc123", "A made-up talk", "Some Channel", "2026-01-01")
    monkeypatch.setattr("knowledger.bot.fetch_video_metadata", lambda *_args: metadata)
    monkeypatch.setattr("knowledger.bot.fetch_transcript", lambda *_args, **_kwargs: "the text")


@pytest.fixture(autouse=True)
def _claude(claude_http: FakeClaudeHttp) -> None:
    claude_http.reply("GET", f"/organizations/{ORG_ID}/projects", http_response(body=PROJECTS))
    claude_http.reply("GET", DOCS, http_response(body=[]))
    claude_http.reply("POST", DOCS, CREATED)


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return Config(
        logger=LoggerConfig(),
        telegram=TelegramSettings(bot_token="123:made-up", allowed_user_ids=frozenset({1})),
        claude=ClaudeSettings(session_token="made-up"),
        storage=StorageSettings(data_dir=tmp_path),
    )


@pytest.fixture
def start_bot(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[Config], Chat]]:
    """Start the bot on a data folder. Calling it again is a restart."""
    telegram = FakeTelegram()

    async def handle(transport: object, request: httpx.Request) -> httpx.Response:
        return await telegram.handle(transport, request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    started: list[Application] = []
    with asyncio.Runner() as runner:

        def start(config: Config) -> Chat:
            app = build_application(config)
            runner.run(app.initialize())
            started.append(app)
            return Chat(app, telegram, runner)

        yield start
        for app in started:
            runner.run(app.shutdown())


@pytest.fixture
def chat(start_bot: Callable[[Config], Chat], config: Config) -> Chat:
    return start_bot(config)


def _uploaded_names(claude_http: FakeClaudeHttp) -> list[str]:
    """The name of each document the bot tried to create."""
    posts = [request for request in claude_http.sent if request.method == "POST"]
    return [json.loads(post.body or "")["file_name"] for post in posts]


# --- The overwrite button ------------------------------------------------------------


def _ask_to_overwrite(chat: Chat, claude_http: FakeClaudeHttp) -> None:
    """Send a video the project already has, so that the bot shows the Overwrite button."""
    claude_http.reply("GET", DOCS, http_response(body=[OLD_DOC]))
    claude_http.reply("DELETE", f"{DOCS}/old-doc", DELETED)
    chat.send(LINK)
    assert "Already in <b>Reviews</b>" in chat.tap("Reviews")


def test_overwrite_replaces_the_saved_copy(chat: Chat, claude_http: FakeClaudeHttp) -> None:
    _ask_to_overwrite(chat, claude_http)

    status = chat.tap("Overwrite")

    assert "✅ Replaced in <b>Reviews</b>" in status
    assert claude_http.calls("DELETE") == [f"{API}{DOCS}/old-doc"]
    assert _uploaded_names(claude_http) == [DOC_NAME]
    assert "Nothing queued" in chat.send("/inqueue")


def test_overwrite_whose_upload_fails_is_finished_by_refresh(
    chat: Chat,
    claude_http: FakeClaudeHttp,
) -> None:
    _ask_to_overwrite(chat, claude_http)
    claude_http.reply("POST", DOCS, BROKEN)

    status = chat.tap("Overwrite")

    assert "Couldn't replace it just now" in status
    assert claude_http.calls("DELETE") == [f"{API}{DOCS}/old-doc"]

    claude_http.reply("GET", DOCS, http_response(body=[]))  # the old copy is gone
    claude_http.reply("POST", DOCS, CREATED)
    assert "1 queued upload(s) saved" in chat.send("/refresh")
    assert _uploaded_names(claude_http) == [DOC_NAME, DOC_NAME]  # the failed one, then this
    assert claude_http.calls("DELETE") == [f"{API}{DOCS}/old-doc"]


def test_overwrite_with_a_dead_token_waits_for_a_good_one(
    chat: Chat,
    claude_http: FakeClaudeHttp,
) -> None:
    _ask_to_overwrite(chat, claude_http)
    claude_http.reply("GET", DOCS, DEAD_TOKEN)

    status = chat.tap("Overwrite")

    assert "Waiting on a valid token" in status
    assert claude_http.calls("DELETE") == []
    assert _uploaded_names(claude_http) == []

    claude_http.reply("GET", DOCS, http_response(body=[OLD_DOC]))
    assert "1 queued upload(s) saved" in chat.send("/refresh")
    assert claude_http.calls("DELETE") == [f"{API}{DOCS}/old-doc"]
    assert _uploaded_names(claude_http) == [DOC_NAME]


def test_overwrite_whose_delete_fails_uploads_nothing(
    chat: Chat,
    claude_http: FakeClaudeHttp,
) -> None:
    _ask_to_overwrite(chat, claude_http)
    claude_http.reply("DELETE", f"{DOCS}/old-doc", BROKEN)

    status = chat.tap("Overwrite")

    assert "Couldn't replace it just now" in status
    assert claude_http.calls("DELETE") == [f"{API}{DOCS}/old-doc"]
    assert _uploaded_names(claude_http) == []

    claude_http.reply("DELETE", f"{DOCS}/old-doc", DELETED)
    assert "1 queued upload(s) saved" in chat.send("/refresh")
    assert _uploaded_names(claude_http) == [DOC_NAME]


# --- What gets the retry queue moving ------------------------------------------------
# The third, a new token, is in test_http_server_contract.py.


def _queue_behind_a_dead_token(chat: Chat, claude_http: FakeClaudeHttp) -> None:
    """Ask for a video while the token is dead, then make the token work again."""
    claude_http.reply("GET", DOCS, DEAD_TOKEN)
    chat.send(LINK)
    assert "Waiting on a valid token" in chat.tap("Reviews")
    claude_http.reply("GET", DOCS, http_response(body=[]))


def test_refresh_saves_what_was_waiting(chat: Chat, claude_http: FakeClaudeHttp) -> None:
    _queue_behind_a_dead_token(chat, claude_http)

    status = chat.send("/refresh")

    assert "1 queued upload(s) saved" in status
    assert _uploaded_names(claude_http) == [DOC_NAME]


def test_upload_left_half_done_by_a_restart_is_saved_by_refresh(
    start_bot: Callable[[Config], Chat],
    config: Config,
    claude_http: FakeClaudeHttp,
) -> None:
    _queue_behind_a_dead_token(start_bot(config), claude_http)
    # What a bot that dies in the middle of an upload leaves behind.
    assert Queue(path=config.storage.queue_file).claim() is not None

    status = start_bot(config).send("/refresh")

    assert "1 queued upload(s) saved" in status
    assert _uploaded_names(claude_http) == [DOC_NAME]


def test_refresh_that_meets_an_odd_answer_leaves_the_upload_for_the_next_one(
    chat: Chat,
    claude_http: FakeClaudeHttp,
) -> None:
    _queue_behind_a_dead_token(chat, claude_http)
    claude_http.reply("GET", DOCS, http_response(body={}), http_response(body=[]))

    assert "1 still failing" in chat.send("/refresh")
    assert _uploaded_names(claude_http) == []

    assert "1 queued upload(s) saved" in chat.send("/refresh")
    assert _uploaded_names(claude_http) == [DOC_NAME]


# --- A queue file with odd values ----------------------------------------------------


def _saved_entry(video_id: str, **fields: object) -> dict[str, object]:
    """An entry as the bot writes it. `fields` change or add to it."""
    return {
        "project_id": "p1",
        "video_id": video_id,
        "file_name": f"Doc {video_id}",
        "transcript": "the text",
        "chat_id": 1,
        "video_title": f"Title {video_id}",
        "queued_at": "2026-01-01T00:00:00+00:00",
        "channel_name": "Some Channel",
        "upload_attempts": 0,
        "overwrite_doc_uuid": None,
        "id": f"id-{video_id}",
        "state": "pending",
        "claimed_at": None,
    } | fields


def _without_id(video_id: str) -> dict[str, object]:
    return {name: value for name, value in _saved_entry(video_id).items() if name != "id"}


def _write_queue(config: Config, *entries: dict[str, object]) -> None:
    config.storage.queue_file.write_text(json.dumps({"version": 2, "entries": entries}))


@pytest.mark.parametrize(
    "entries",
    [
        pytest.param(
            [_saved_entry("a", state="uploading"), _saved_entry("b")],
            id="unknown-state",
        ),
        pytest.param([_saved_entry("a", state=None), _saved_entry("b")], id="null-state"),
        pytest.param([_without_id("a"), _without_id("b")], id="missing-ids"),
        pytest.param([_saved_entry("a", id="x"), _saved_entry("b", id="x")], id="repeated-id"),
        pytest.param([_saved_entry("a", id=["x"]), _saved_entry("b", id=None)], id="ids-not-text"),
    ],
)
def test_odd_entries_are_each_saved_once_after_a_restart(
    start_bot: Callable[[Config], Chat],
    config: Config,
    claude_http: FakeClaudeHttp,
    entries: list[dict[str, object]],
) -> None:
    _write_queue(config, *entries)

    chat = start_bot(config)

    assert "2 queued upload(s) saved" in chat.send("/refresh")
    assert _uploaded_names(claude_http) == ["Doc a", "Doc b"]
    assert "Nothing queued" in chat.send("/inqueue")


# --- Which messages are answered -----------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "have a look: https://youtu.be/abc123 what do you think?",
        "youtube.com/live/abc123",
        "https://music.youtube.com/watch?v=abc123&si=made-up",
        "(youtu.be/abc123)",
        "Youtube.com/watch?v=abc123",
        "WWW.youtube.com/watch?v=abc123",
    ],
)
def test_a_video_link_is_offered_for_saving(chat: Chat, text: str) -> None:
    assert "Which project?" in chat.send(text)


@pytest.mark.parametrize(
    "text",
    [
        "notyoutube.com/watch?v=abc123",
        "write to someone@youtube.com",
        "https://www.youtube.com/@SomeChannel",
        "https://www.youtube.com/playlist?list=PLabc123",
        "youtube.com",
    ],
)
def test_a_message_without_a_video_link_gets_no_reply(chat: Chat, text: str) -> None:
    chat.type(text)

    assert chat.telegram.messages == {}


# --- The project picker --------------------------------------------------------------


def test_more_button_shows_every_project(
    start_bot: Callable[[Config], Chat],
    config: Config,
) -> None:
    whitelist = replace(config.telegram, project_whitelist=frozenset({"Reviews"}))
    chat = start_bot(replace(config, telegram=whitelist))
    chat.send(LINK)
    assert chat.buttons() == ["Reviews", "More..."]

    chat.tap("More...")

    assert chat.buttons() == ["Reviews", "Archive"]
