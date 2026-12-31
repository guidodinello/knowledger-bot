"""The overwrite button, /refresh and a restart, as the owner uses them, and what a stranger
gets from the same messages and buttons.

Messages and button taps go through the bot's real application, with Telegram and claude.ai
faked at the HTTP level. Only the calls to YouTube are replaced. A video counts as
"still waiting" when a later /refresh saves it.
"""

import asyncio
import json
import threading
from collections.abc import Callable, Iterator
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from http import HTTPStatus
from itertools import count
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
from curl_cffi.requests import Response
from telegram import Update
from telegram.ext import Application

from knowledger.bot import _COMMANDS, build_application
from knowledger.config import (
    ClaudeSettings,
    Config,
    LoggerConfig,
    PollerSettings,
    StorageSettings,
    TelegramSettings,
)
from knowledger.pending_transcripts import (
    PendingTranscript,
    PendingTranscriptStore,
    drain_pending_transcripts,
)
from knowledger.persistence import PersistenceIOError
from knowledger.poller import Channel, PendingVideo, PollerState, run_poller, save_channels
from knowledger.queue import Queue, QueueEntry
from knowledger.subscriptions import ResolvedChannel
from knowledger.transcript import (
    TranscriptError,
    TranscriptUnavailable,
    TranscriptUnexpectedError,
    TranscriptUnplayable,
)
from knowledger.waiting import WaitReason
from knowledger.youtube import VideoMetadata
from tests.conftest import (
    API,
    FIRST_ORG_UNREADABLE,
    ONE_ORG,
    ORG_ID,
    SECOND_ORG_ID,
    TWO_ORGS,
    FakeClaudeHttp,
    FakeProject,
    http_response,
)

LINK = "https://youtu.be/abc123"
DOC_NAME = "Youtube - Some Channel - A made-up talk - 2026-01-01"
PROJECTS = [{"uuid": "p1", "name": "Reviews"}, {"uuid": "p2", "name": "Archive"}]
PROJECT_LIST = f"/organizations/{ORG_ID}/projects"
DOCS = f"/organizations/{ORG_ID}/projects/p1/docs"
OLD_DOC = {"uuid": "old-doc", "file_name": DOC_NAME}

CREATED = http_response(HTTPStatus.CREATED, {})
BROKEN = http_response(HTTPStatus.INTERNAL_SERVER_ERROR, {})
# Neither comes from claude.ai itself, so neither says anything about the token.
CLOUDFLARE_BLOCK = http_response(HTTPStatus.FORBIDDEN, "<title>Just a moment...</title>")
UNRECOGNISED_BLOCK = http_response(HTTPStatus.FORBIDDEN, "<h1>Blocked</h1>", {"server": "proxy"})
FORBIDDEN_PROJECT = http_response(HTTPStatus.FORBIDDEN, {"error": {}})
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
    refuses: str | None = None  # a message with this text is answered with an error
    popups: list[str] = field(default_factory=list)  # the bot's answers to button taps

    async def handle(self, _transport: object, request: httpx.Request) -> httpx.Response:
        params = {name: values[0] for name, values in parse_qs(request.content.decode()).items()}
        if self.refuses is not None and self.refuses in params.get("text", ""):
            raise httpx.ConnectError("Telegram is down")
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
            case "getUpdates":
                await asyncio.sleep(0.01)
                result = []
            case "answerCallbackQuery":
                self.popups.append(params.get("text", ""))
            case "deleteWebhook" | "setMyCommands":
                pass
            case method:
                raise AssertionError(f"Unexpected Telegram call: {method}")
        return httpx.Response(HTTPStatus.OK, json={"ok": True, "result": result})


@dataclass(slots=True)
class Chat:
    """Someone talking to one run of the bot, the owner unless `user_id` says otherwise. Each
    call returns once the bot is done."""

    app: Application
    telegram: FakeTelegram
    runner: asyncio.Runner
    _ids: Iterator[int] = field(default_factory=lambda: count(1000))
    user_id: int = 1

    def send(self, text: str) -> str:
        """Type `text`, and return the bot's reply to it as it reads in the end."""
        reply_id = len(self.telegram.messages) + 1
        self.type(text)
        return self.telegram.messages[reply_id].text

    def type(self, text: str) -> None:
        """Type `text`, which the bot may leave unanswered."""
        command = text.split()[0]
        entities = [{"type": "bot_command", "offset": 0, "length": len(command)}]
        message = _telegram_message(next(self._ids)) | {
            "from": self._sender(),
            "text": text,
            "entities": entities if text.startswith("/") else [],
        }
        self._deliver({"message": message})

    def tap(self, label: str) -> str:
        """Tap the newest button called `label`, and return how its message reads in the end."""
        message_id, update = self.tap_update(label)
        self.runner.run(self.app.process_update(update))
        return self.telegram.messages[message_id].text

    def tap_update(self, label: str) -> tuple[int, Update]:
        """What Telegram sends for that tap, and the id of the message with the button."""
        message_id, data = next(
            (message_id, message.buttons[label])
            for message_id, message in reversed(self.telegram.messages.items())
            if label in message.buttons
        )
        query = {
            "id": str(next(self._ids)),
            "from": self._sender(),
            "chat_instance": "1",
            "data": data,
            "message": _telegram_message(message_id),
        }
        return message_id, self._update({"callback_query": query})

    def buttons(self) -> list[str]:
        """The buttons under the bot's newest message."""
        return list(self.telegram.messages[max(self.telegram.messages)].buttons)

    def _sender(self) -> dict[str, object]:
        return {"id": self.user_id, "is_bot": False, "first_name": f"User {self.user_id}"}

    def _deliver(self, content: dict[str, object]) -> None:
        self.runner.run(self.app.process_update(self._update(content)))

    def _update(self, content: dict[str, object]) -> Update:
        return Update.de_json({"update_id": next(self._ids)} | content, self.app.bot)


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


def test_video_saved_by_the_poller_while_its_transcript_was_fetched_is_not_saved_again(
    chat: Chat,
    claude_http: FakeClaudeHttp,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fetch(*_args: object, **_kwargs: object) -> str:
        claude_http.reply("GET", DOCS, http_response(body=[OLD_DOC]))
        return "the text"

    monkeypatch.setattr("knowledger.bot.fetch_transcript", fetch)
    chat.send(LINK)

    status = chat.tap("Reviews")

    assert "Already in <b>Reviews</b>" in status
    assert _uploaded_names(claude_http) == []


# --- The overwrite button ------------------------------------------------------------


def test_queued_video_waits_while_an_organization_cannot_be_read(
    start_bot: Callable[[Config], Chat],
    config: Config,
    claude_http: FakeClaudeHttp,
) -> None:
    chat = start_bot(config)
    claude_http.reply("POST", DOCS, CLOUDFLARE_BLOCK)
    chat.send(LINK)
    chat.tap("Reviews")
    assert "A made-up talk" in chat.send("/inqueue")
    claude_http.reply("POST", DOCS, CREATED)
    # The second organization would take it.
    other = f"/organizations/{SECOND_ORG_ID}/projects"
    claude_http.reply("GET", other, http_response(body=PROJECTS))
    claude_http.reply("GET", f"{other}/p1/docs", http_response(body=[]))
    claude_http.reply("POST", f"{other}/p1/docs", CREATED)
    claude_http.reply("GET", "/organizations", FIRST_ORG_UNREADABLE)
    chat = start_bot(config)  # the organization isn't remembered any more

    assert "Couldn't reach Claude" in chat.send("/refresh")

    claude_http.reply("GET", "/organizations", TWO_ORGS)
    assert "1 queued upload(s) saved" in chat.send("/refresh")
    # The attempt that failed, and then the one that saved it.
    assert claude_http.calls("POST") == [f"{API}{DOCS}"] * 2
    assert "Nothing queued" in chat.send("/inqueue")


def _project_with_the_old_copy(claude_http: FakeClaudeHttp) -> FakeProject:
    project = FakeProject(claude_http, DOCS)
    project.put(DOC_NAME, "the old text", "old-doc")
    return project


def _ask_to_overwrite(chat: Chat, claude_http: FakeClaudeHttp) -> FakeProject:
    """Send a video the project already has, so that the bot shows the Overwrite button."""
    project = _project_with_the_old_copy(claude_http)
    chat.send(LINK)
    assert "Already in <b>Reviews</b>" in chat.tap("Reviews")
    return project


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
    project = _ask_to_overwrite(chat, claude_http)
    project.instead["POST"] = lambda: BROKEN

    status = chat.tap("Overwrite")

    assert "Couldn't replace it just now" in status
    assert claude_http.calls("DELETE") == []

    project.works_again()
    assert "1 queued upload(s) saved" in chat.send("/refresh")
    assert _uploaded_names(claude_http) == [DOC_NAME, DOC_NAME]  # the failed one, then this
    assert claude_http.calls("DELETE") == [f"{API}{DOCS}/old-doc"]


def test_overwrite_with_a_dead_token_waits_for_a_good_one(
    chat: Chat,
    claude_http: FakeClaudeHttp,
) -> None:
    project = _ask_to_overwrite(chat, claude_http)
    project.instead["GET"] = lambda: DEAD_TOKEN

    status = chat.tap("Overwrite")

    assert "Waiting on a valid token" in status
    assert claude_http.calls("DELETE") == []
    assert _uploaded_names(claude_http) == []

    project.works_again()
    assert "1 queued upload(s) saved" in chat.send("/refresh")
    assert claude_http.calls("DELETE") == [f"{API}{DOCS}/old-doc"]
    assert _uploaded_names(claude_http) == [DOC_NAME]


def test_overwrite_whose_delete_fails_only_has_the_delete_left(
    chat: Chat,
    claude_http: FakeClaudeHttp,
) -> None:
    project = _ask_to_overwrite(chat, claude_http)
    project.instead["DELETE"] = lambda: BROKEN

    status = chat.tap("Overwrite")

    assert "Couldn't finish replacing it" in status
    assert claude_http.calls("DELETE") == [f"{API}{DOCS}/old-doc"]
    assert _uploaded_names(claude_http) == [DOC_NAME]

    project.works_again()
    assert "1 queued upload(s) saved" in chat.send("/refresh")
    assert _uploaded_names(claude_http) == [DOC_NAME]


def test_overwrite_wins_over_an_upload_of_the_same_video_that_was_waiting(
    chat: Chat,
    config: Config,
    claude_http: FakeClaudeHttp,
) -> None:
    _write_queue(config, _saved_entry("abc123", file_name=DOC_NAME))
    _ask_to_overwrite(chat, claude_http)

    status = chat.tap("Overwrite")

    assert "✅ Replaced in <b>Reviews</b>" in status
    assert claude_http.calls("DELETE") == [f"{API}{DOCS}/old-doc"]
    assert _uploaded_names(claude_http) == [DOC_NAME]


def test_overwrite_with_no_message_from_telegram_records_nothing(
    chat: Chat,
    claude_http: FakeClaudeHttp,
) -> None:
    """The owner reads "I couldn't finish that", so it must not happen later either."""
    _ask_to_overwrite(chat, claude_http)
    chat.telegram.refuses = "Replacing the existing copy"

    chat.tap("Overwrite")

    assert "couldn't finish that" in chat.telegram.messages[max(chat.telegram.messages)].text
    assert claude_http.calls("DELETE") == []
    assert "Nothing queued" in chat.send("/inqueue")

    chat.telegram.refuses = None
    _ask_to_overwrite(chat, claude_http)
    assert "✅ Replaced in <b>Reviews</b>" in chat.tap("Overwrite")


def test_overwrite_whose_result_cannot_be_shown_is_not_reported_as_failed(
    chat: Chat,
    claude_http: FakeClaudeHttp,
) -> None:
    _ask_to_overwrite(chat, claude_http)
    chat.telegram.refuses = "✅ Replaced"

    chat.tap("Overwrite")

    assert _uploaded_names(claude_http) == [DOC_NAME]
    assert not any("couldn't finish" in m.text for m in chat.telegram.messages.values())


def test_overwrite_that_another_run_finishes_first_is_shown_as_done(
    chat: Chat,
    claude_http: FakeClaudeHttp,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ask_to_overwrite(chat, claude_http)
    enqueue = Queue.enqueue

    def finished_at_once(queue: Queue, entry: QueueEntry) -> QueueEntry | None:
        added = enqueue(queue, entry)
        assert added is not None
        queue.ack(added.id)
        return added

    monkeypatch.setattr(Queue, "enqueue", finished_at_once)

    assert "✅ Already replaced in <b>Reviews</b>" in chat.tap("Overwrite")
    assert claude_http.calls("DELETE") == []
    assert _uploaded_names(claude_http) == []


# --- Projects and answers that aren't as expected ------------------------------------

GONE_DOCS = f"/organizations/{ORG_ID}/projects/gone/docs"


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(http_response(HTTPStatus.NOT_FOUND, {"error": {}}), id="deleted-project"),
        pytest.param(FORBIDDEN_PROJECT, id="forbidden-project"),
        pytest.param(CLOUDFLARE_BLOCK, id="cloudflare-block"),
        pytest.param(UNRECOGNISED_BLOCK, id="unrecognised-block"),
        pytest.param(http_response(body={"not": "a list"}), id="odd-answer"),
        pytest.param(http_response(body="<html>not JSON"), id="not-json"),
    ],
)
def test_project_that_cannot_be_read_does_not_block_the_others(
    start_bot: Callable[[Config], Chat],
    config: Config,
    claude_http: FakeClaudeHttp,
    answer: Response,
) -> None:
    _write_queue(config, _saved_entry("a", project_id="gone"), _saved_entry("b"))
    claude_http.reply("GET", GONE_DOCS, answer)
    chat = start_bot(config)

    assert "1 queued upload(s) saved, 1 still failing" in chat.send("/refresh")
    assert _uploaded_names(claude_http) == ["Doc b"]
    [entry] = Queue(path=config.storage.queue_file).peek()
    assert (entry.video_id, entry.state, entry.upload_attempts) == ("a", "pending", 1)


@pytest.mark.parametrize(
    "answer",
    [http_response(HTTPStatus.NOT_FOUND, {"error": {}}), FORBIDDEN_PROJECT],
    ids=["not-found", "forbidden"],
)
def test_entry_whose_project_is_gone_is_said_once_and_can_be_dropped(
    start_bot: Callable[[Config], Chat],
    config: Config,
    claude_http: FakeClaudeHttp,
    answer: Response,
) -> None:
    """Whichever way claude.ai answers for a deleted project."""
    _write_queue(config, _saved_entry("a", project_id="gone"))
    claude_http.reply("GET", GONE_DOCS, answer)
    chat = start_bot(config)
    for _ in range(3):
        chat.send("/refresh")
    restarted = start_bot(config)
    restarted.send("/refresh")

    texts = [m.text for m in chat.telegram.messages.values()]
    [message] = [text for text in texts if "isn't in your Claude account" in text]
    assert "Title a" in message
    assert "/drop" in message


def test_overwrite_in_a_forbidden_project_does_not_ask_for_a_token(
    chat: Chat,
    claude_http: FakeClaudeHttp,
) -> None:
    _ask_to_overwrite(chat, claude_http)
    claude_http.reply("GET", DOCS, FORBIDDEN_PROJECT)

    assert "Couldn't replace it just now" in chat.tap("Overwrite")


@pytest.mark.parametrize("answer", [FORBIDDEN_PROJECT, BROKEN], ids=str)
def test_tapping_overwrite_can_be_the_attempt_that_reports_two_copies(
    start_bot: Callable[[Config], Chat],
    config: Config,
    claude_http: FakeClaudeHttp,
    answer: Response,
) -> None:
    """The delete has been failing since long ago."""
    _write_queue(config, _saved_entry("abc123", overwrite_doc_uuid="old-doc"))
    chat = start_bot(config)
    reported = chat.app.bot_data["reported_failures"]
    [entry] = chat.app.bot_data["queue"].peek()
    long_ago = datetime(2026, 1, 1, tzinfo=UTC)
    reported.note(entry.listed, WaitReason.OVERWRITE_UNFINISHED, long_ago)
    project = _ask_to_overwrite(chat, claude_http)
    project.instead["DELETE"] = lambda: answer

    chat.tap("Overwrite")

    [message] = [m.text for m in chat.telegram.messages.values() if m.text.startswith("⚠️ I")]
    assert "I couldn't finish replacing this video" in message
    assert "I couldn't delete the old one yet" in message


ODD_ANSWERS = [
    pytest.param(http_response(body={}), id="object-instead-of-list"),
    pytest.param(http_response(body="<html>"), id="not-json"),
]


@pytest.mark.parametrize(
    "answer",
    [*ODD_ANSWERS, pytest.param(http_response(body=[{"file_name": "no id"}]), id="no-id")],
)
def test_odd_answer_is_one_failed_attempt_and_the_run_goes_on(
    start_bot: Callable[[Config], Chat],
    config: Config,
    claude_http: FakeClaudeHttp,
    caplog: pytest.LogCaptureFixture,
    answer: Response,
) -> None:
    _write_queue(config, _saved_entry("a", project_id="odd"), _saved_entry("b"))
    odd_docs = f"/organizations/{ORG_ID}/projects/odd/docs"
    claude_http.reply("GET", odd_docs, answer)

    assert "1 queued upload(s) saved, 1 still failing" in start_bot(config).send("/refresh")

    assert _uploaded_names(claude_http) == ["Doc b"]
    assert claude_http.calls("GET").count(f"{API}{odd_docs}") == 1
    [entry] = Queue(path=config.storage.queue_file).peek()
    assert (entry.state, entry.claimed_at, entry.upload_attempts) == ("pending", None, 1)
    # The client reports it as a failed request. It isn't the queue's net for bugs that
    # catches it.
    assert "Doc a, listing project documents:" in caplog.text
    assert "Unexpected error" not in caplog.text


@pytest.mark.parametrize("answer", ODD_ANSWERS)
def test_odd_list_of_organizations_is_one_failed_attempt_for_each_entry(
    start_bot: Callable[[Config], Chat],
    config: Config,
    claude_http: FakeClaudeHttp,
    answer: Response,
) -> None:
    """Every upload needs the organization, so this one reaches them all."""
    _write_queue(config, *(_saved_entry(v) for v in ("a", "b", "c")))
    chat = start_bot(config)
    client = chat.app.bot_data["claude_client"]
    claude_http.reply("GET", "/organizations", answer)

    result = chat.runner.run(
        chat.app.bot_data["queue_processor"].drain(chat.app, config, client),
    )

    assert (result.failed_other, result.failed_auth) == (3, 0)
    waiting = Queue(path=config.storage.queue_file).peek()
    assert [(e.state, e.upload_attempts) for e in waiting] == [("pending", 1)] * 3
    claude_http.reply("GET", "/organizations", ONE_ORG)
    assert "3 queued upload(s) saved." in chat.send("/refresh")


def _block_uploads_of(claude_http: FakeClaudeHttp, *video_ids: str) -> None:
    """As a firewall rule that matches something in those transcripts would."""
    names = {f"Doc {video_id}" for video_id in video_ids}

    def answer(body: str | None) -> Response:
        return CLOUDFLARE_BLOCK if json.loads(body or "")["file_name"] in names else CREATED

    claude_http.reply("POST", DOCS, answer)


def test_blocked_uploads_do_not_hold_up_the_ones_between_them(
    start_bot: Callable[[Config], Chat],
    config: Config,
    claude_http: FakeClaudeHttp,
) -> None:
    _write_queue(config, *(_saved_entry(v) for v in ("a", "b", "c", "d")))
    _block_uploads_of(claude_http, "a", "c")

    assert "2 queued upload(s) saved, 2 still failing" in start_bot(config).send("/refresh")
    waiting = Queue(path=config.storage.queue_file).peek()
    assert [(e.video_id, e.upload_attempts) for e in waiting] == [("a", 1), ("c", 1)]


@pytest.mark.parametrize("block", [CLOUDFLARE_BLOCK, UNRECOGNISED_BLOCK], ids=["cf", "other"])
def test_general_block_stops_the_run_at_the_second_entry(
    start_bot: Callable[[Config], Chat],
    config: Config,
    claude_http: FakeClaudeHttp,
    block: Response,
) -> None:
    _write_queue(config, *(_saved_entry(v) for v in ("a", "b", "c", "d")))
    claude_http.reply("GET", DOCS, block)

    status = start_bot(config).send("/refresh")

    assert "0 queued upload(s) saved, 4 still failing" in status
    assert "token" not in status
    assert claude_http.calls("GET").count(f"{API}{DOCS}") == 2
    waiting = Queue(path=config.storage.queue_file).peek()
    assert [(e.state, e.upload_attempts) for e in waiting] == [
        ("pending", 1),
        ("pending", 1),
        ("pending", 0),
        ("pending", 0),
    ]


def test_overwrite_whose_upload_is_blocked_is_finished_by_the_next_run(
    start_bot: Callable[[Config], Chat],
    config: Config,
    claude_http: FakeClaudeHttp,
) -> None:
    _write_queue(config, _saved_entry("a", overwrite_doc_uuid="old-doc"), _saved_entry("b"))
    project = _project_with_the_old_copy(claude_http)
    _block_uploads_of(claude_http, "a")
    chat = start_bot(config)
    assert "1 queued upload(s) saved, 1 still failing" in chat.send("/refresh")
    assert claude_http.calls("DELETE") == []

    claude_http.reply("POST", DOCS, project.create)

    assert "1 queued upload(s) saved." in chat.send("/refresh")
    assert _uploaded_names(claude_http) == ["Doc a", "Doc b", "Doc a"]
    assert claude_http.calls("DELETE") == [f"{API}{DOCS}/old-doc"]
    assert Queue(path=config.storage.queue_file).peek() == []


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        pytest.param(FORBIDDEN_PROJECT, "claude.ai refused this project", id="project"),
        pytest.param(CLOUDFLARE_BLOCK, "Something blocked the way to claude.ai", id="block"),
    ],
)
def test_upload_refused_for_another_reason_is_not_blamed_on_the_token(
    chat: Chat,
    config: Config,
    claude_http: FakeClaudeHttp,
    monkeypatch: pytest.MonkeyPatch,
    answer: Response,
    reason: str,
) -> None:
    claude_http.reply("GET", DOCS, answer)

    chat.send(LINK)
    queued = chat.tap("Reviews")

    assert reason in queued
    assert "The transcript is queued" in queued
    assert "token" not in queued

    def disk_full(*_args: object) -> None:
        raise PersistenceIOError(Path("q.json"), "disk full")

    _write_queue(config)  # or it would be waiting already
    monkeypatch.setattr(Queue, "enqueue", disk_full)
    chat.send(LINK)
    lost = chat.tap("Reviews")

    assert "send the link again" in lost
    assert "token" not in lost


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


def test_refresh_wakes_the_loops_only_once_the_token_works(
    chat: Chat,
    claude_http: FakeClaudeHttp,
) -> None:
    wake_ups = chat.app.bot_data["wake_ups"]
    claude_http.reply("GET", PROJECT_LIST, DEAD_TOKEN)
    assert "session token has expired" in chat.send("/refresh")
    assert not wake_ups.poller.is_set()
    assert not wake_ups.blocked_list.is_set()

    claude_http.reply("GET", PROJECT_LIST, http_response(body=PROJECTS))
    chat.send("/refresh")
    assert wake_ups.poller.is_set()
    assert wake_ups.blocked_list.is_set()


# --- The project list is refused, and not because of the token -----------------------

LISTING_REFUSALS = [
    pytest.param(FORBIDDEN_PROJECT, "claude.ai refused to list your projects", id="refused"),
    pytest.param(CLOUDFLARE_BLOCK, "Something blocked the way to claude.ai", id="block"),
]


@pytest.mark.parametrize(("answer", "reason"), LISTING_REFUSALS)
def test_refused_list_is_not_blamed_on_the_token(
    chat: Chat,
    config: Config,
    claude_http: FakeClaudeHttp,
    answer: Response,
    reason: str,
) -> None:
    claude_http.reply("GET", PROJECT_LIST, answer)

    without_a_saved_list = chat.send(LINK)
    refresh = chat.send("/refresh")
    (config.storage.data_dir / "projects_cache.json").write_text(json.dumps(PROJECTS))
    with_a_saved_list = chat.send(LINK)

    for text in (without_a_saved_list, refresh, with_a_saved_list):
        assert reason in text
        assert "token" not in text
    assert "Which project?" in with_a_saved_list


@pytest.mark.parametrize(("answer", "reason"), LISTING_REFUSALS)
@pytest.mark.parametrize("bring_up", ["link", "subscribe"])
def test_more_button_does_not_blame_the_token_for_a_refused_list(
    start_bot: Callable[[Config], Chat],
    config: Config,
    claude_http: FakeClaudeHttp,
    monkeypatch: pytest.MonkeyPatch,
    answer: Response,
    reason: str,
    bring_up: str,
) -> None:
    channel = ResolvedChannel("@made-up", "Made Up", "UC-made-up")
    monkeypatch.setattr("knowledger.bot.resolve_subscription", lambda *_args: channel)
    whitelist = replace(config.telegram, project_whitelist=frozenset({"Reviews"}))
    chat = start_bot(replace(config, telegram=whitelist))
    chat.send(LINK if bring_up == "link" else "/subscribe @made-up")
    chat.app.bot_data["claude_client"].invalidate_projects()  # as a /refresh in between does
    claude_http.reply("GET", PROJECT_LIST, answer)

    text = chat.tap("More...")

    assert reason in text
    assert "token" not in text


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


# --- /drop ---------------------------------------------------------------------------


def _blocked_store(
    config: Config,
    *video_ids: str,
    project_id: str = "0123abcd-0123-4567-89ab-0123456789ab",  # as long as a real one
    overwrite_doc_uuid: str | None = None,
) -> PendingTranscriptStore:
    store = PendingTranscriptStore(path=config.storage.pending_transcripts_file)
    for video_id in video_ids:
        store.add(
            PendingTranscript(
                chat_id=1,
                project_id=project_id,
                video_id=video_id,
                file_name="Doc",
                video_title=f"Title {video_id}",
                queued_at="2026-01-01T00:00:00+00:00",
                channel_name="Some Channel",
                overwrite_doc_uuid=overwrite_doc_uuid,
            ),
        )
    return store


async def _check_blocked_list(chat: Chat, config: Config) -> None:
    data = chat.app.bot_data
    await drain_pending_transcripts(
        chat.app,
        config,
        data["claude_client"],
        data["queue"],
        data["queue_processor"],
        data["pending_transcripts"],
        data["reported_failures"],
    )


def _drop_during_a_check(
    chat: Chat,
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
    *,
    tapped: str = "a",
    working_on: str = "a",
    fails_with: Exception | None = None,
    others_fail_with: Exception | None = None,
) -> tuple[str, Message]:
    """Tap "Drop it" for one video while the check is fetching the transcript of another, or
    of the same one. Returns the bot's answer, and how that message read before the fetch
    ended."""
    fetching, tap_seen = threading.Event(), threading.Event()

    def fetch(video_id: str, *_args: object, **_kwargs: object) -> str:
        if video_id == working_on:
            fetching.set()
            assert tap_seen.wait(5)
        error = fails_with if video_id == working_on else others_fail_with
        if error is not None:
            raise error
        return "the text"

    monkeypatch.setattr("knowledger.pending_transcripts.fetch_transcript", fetch)
    chat.send("/drop")
    chat.tap(f"Title {tapped}")
    message_id, update = chat.tap_update("Drop it")

    async def both() -> Message:
        check = asyncio.create_task(_check_blocked_list(chat, config))
        assert await asyncio.to_thread(fetching.wait, 5)
        tap = asyncio.create_task(chat.app.process_update(update))
        await asyncio.wait({tap}, timeout=0.2)
        meanwhile = replace(chat.telegram.messages[message_id])
        tap_seen.set()
        await asyncio.gather(check, tap)
        return meanwhile

    meanwhile = chat.runner.run(both())
    return chat.telegram.messages[message_id].text, meanwhile


# --- One plain request waits in one place --------------------------------------------


@pytest.mark.parametrize(
    ("docs", "words"),
    [
        (http_response(body=[]), "⏳ Already queued for <b>Reviews</b>"),
        (DEAD_TOKEN, "The transcript was already queued. Update your Claude session token"),
    ],
    ids=["live-token", "dead-token"],
)
def test_a_link_whose_transcript_is_queued_is_not_fetched_again(
    chat: Chat,
    config: Config,
    claude_http: FakeClaudeHttp,
    monkeypatch: pytest.MonkeyPatch,
    docs: Response,
    words: str,
) -> None:
    fetched: list[str] = []

    def fetch(video_id: str, **_kwargs: object) -> str:
        fetched.append(video_id)
        raise TranscriptUnexpectedError(video_id)

    monkeypatch.setattr("knowledger.bot.fetch_transcript", fetch)
    _write_queue(config, _saved_entry("abc123"))
    claude_http.reply("GET", DOCS, docs)
    chat.send(LINK)

    assert words in chat.tap("Reviews")

    assert fetched == []
    assert _blocked_store(config).load() == []


def test_a_link_that_gets_queued_while_it_is_fetched_joins_no_other_list(
    chat: Chat,
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The poller can queue it meanwhile."""

    def fetch(video_id: str, **_kwargs: object) -> str:
        _write_queue(config, _saved_entry(video_id))
        raise TranscriptUnexpectedError(video_id)

    monkeypatch.setattr("knowledger.bot.fetch_transcript", fetch)
    chat.send(LINK)

    assert "⏳ Already queued for <b>Reviews</b>" in chat.tap("Reviews")

    assert _blocked_store(config).load() == []


def test_an_overwrite_that_cannot_be_fetched_waits_next_to_a_queued_upload(
    chat: Chat,
    config: Config,
    claude_http: FakeClaudeHttp,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fetch(video_id: str, **_kwargs: object) -> str:
        raise TranscriptUnexpectedError(video_id)

    monkeypatch.setattr("knowledger.bot.fetch_transcript", fetch)
    _write_queue(config, _saved_entry("abc123"))
    _ask_to_overwrite(chat, claude_http)

    assert "Overwrite queued" in chat.tap("Overwrite")

    [entry] = _blocked_store(config).load()
    assert entry.overwrite_doc_uuid == "old-doc"


@pytest.mark.parametrize("answer", [CREATED, DEAD_TOKEN], ids=["saved", "queued"])
@pytest.mark.parametrize("overwrite", [None, "old-doc"], ids=["plain", "overwrite"])
def test_a_link_that_gets_its_transcript_leaves_only_an_overwrite_in_the_blocked_list(
    chat: Chat,
    config: Config,
    claude_http: FakeClaudeHttp,
    answer: Response,
    overwrite: str | None,
) -> None:
    store = _blocked_store(config, "abc123", project_id="p1", overwrite_doc_uuid=overwrite)
    claude_http.reply("POST", DOCS, answer)
    chat.send(LINK)

    chat.tap("Reviews")

    assert len(store.load()) == (0 if overwrite is None else 1)
    assert len(Queue(path=config.storage.queue_file).peek()) == (0 if answer is CREATED else 1)


@pytest.mark.parametrize(
    ("answer", "words"),
    [(CREATED, "✅ Saved to <b>Reviews</b>"), (DEAD_TOKEN, "The transcript is queued.")],
    ids=["saved", "queued"],
)
def test_a_blocked_list_that_cannot_be_written_does_not_change_the_answer(
    chat: Chat,
    claude_http: FakeClaudeHttp,
    monkeypatch: pytest.MonkeyPatch,
    answer: Response,
    words: str,
) -> None:
    def disk_full(*_args: object) -> None:
        raise PersistenceIOError(Path("p.json"), "disk full")

    monkeypatch.setattr(PendingTranscriptStore, "remove_plain", disk_full)
    claude_http.reply("POST", DOCS, answer)
    chat.send(LINK)

    assert words in chat.tap("Reviews")


def test_a_copy_that_was_there_already_is_said_by_the_blocked_list(
    chat: Chat,
    config: Config,
    claude_http: FakeClaudeHttp,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The queue says nothing then, so the request that is still in the blocked list has to."""
    monkeypatch.setattr(
        "knowledger.pending_transcripts.fetch_transcript",
        lambda *_args, **_kwargs: "the text",
    )
    _write_queue(config, _saved_entry("a"))
    store = _blocked_store(config, "a", project_id="p1")
    claude_http.reply("GET", DOCS, http_response(body=[{"uuid": "x", "file_name": "Doc a"}]))
    chat.runner.run(_check_blocked_list(chat, config))  # leaves it to the queue
    chat.send("/refresh")
    assert "Already in" not in _texts(chat)
    claude_http.reply("GET", DOCS, http_response(body=[{"uuid": "x", "file_name": "Doc"}]))

    chat.runner.run(_check_blocked_list(chat, config))

    assert "Already in <b>Reviews</b>" in _texts(chat)
    assert store.load() == []


def test_an_overwrite_that_had_landed_ends_the_plain_request_too(
    chat: Chat,
    config: Config,
    claude_http: FakeClaudeHttp,
) -> None:
    entry = _saved_entry("a", overwrite_doc_uuid="old-doc")
    _write_queue(config, entry)
    store = _blocked_store(config, "a", project_id="p1")
    FakeProject(claude_http, DOCS).put("Doc a", str(entry["transcript"]))

    chat.send("/refresh")

    assert "✅ Saved, after waiting in the queue" in _texts(chat)
    assert store.load() == []


def test_refresh_ends_a_block_of_claude(chat: Chat) -> None:
    """Its project list worked, so the next block is news."""
    reported = chat.app.bot_data["reported_failures"]
    reported.mark(WaitReason.CLAUDE_BLOCKED)

    chat.send("/refresh")

    assert not reported.is_reported(WaitReason.CLAUDE_BLOCKED)


# --- /drop, and a followed channel that waits for the same video ---------------------


@dataclass(slots=True)
class Watching:
    """The real poller, on one channel. Each check() is a whole one."""

    chat: Chat
    config: Config
    answers: dict[str, str | TranscriptError]  # from YouTube, by video
    feed: list[PendingVideo] = field(default_factory=list)
    _task: asyncio.Task[None] | None = None
    _idle: asyncio.Event = field(default_factory=asyncio.Event)
    _go: asyncio.Event = field(default_factory=asyncio.Event)

    async def check(self) -> None:
        self._idle.clear()
        if self._task is None:
            self._task = asyncio.create_task(run_poller(self.chat.app, self.config))
        self._go.set()
        await self._idle.wait()

    async def wait_for_next_check(self, *_args: object) -> None:
        self._go.clear()
        self._idle.set()
        await self._go.wait()

    @property
    def waiting(self) -> list[str]:
        """What a restart would find."""
        state = PollerState.load(self.config.storage.poller_state_file)
        return [video.video_id for video in state.pending]


def _watched(video_id: str) -> PendingVideo:
    return PendingVideo(
        channel_id="c",
        video_id=video_id,
        title=f"Title {video_id}",
        channel_name="Some Channel",
        published="2026-01-01T00:00:00+00:00",
        first_seen=datetime.now(UTC).isoformat(),
    )


@pytest.fixture
def watch(
    chat: Chat,
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
) -> Callable[..., Watching]:
    """Watch a channel that is already waiting for "b" and "a". Only "a" was also sent in chat."""

    def start(answer: str | TranscriptError, project: str | None = None) -> Watching:
        poller = PollerSettings(
            auto_transcript_project="Reviews",
            channels_path=config.storage.data_dir / "channels.json",
        )
        answers = {"b": TranscriptUnavailable("b"), "a": answer}
        watching = Watching(chat, replace(config, poller=poller), answers)
        save_channels(poller.channels_path, [Channel("@c", "Some Channel", "c", project)])
        PollerState(
            config.storage.poller_state_file,
            seen={"a", "b"},
            pending=[_watched("b"), _watched("a")],
            baseline_seeded={"c"},
        ).save()
        _blocked_store(config, "a", project_id="p1")

        def fetch(video_id: str, *_args: object, **_kwargs: object) -> str:
            result = watching.answers[video_id]
            if isinstance(result, TranscriptError):
                raise result
            return result

        monkeypatch.setattr("knowledger.poller.fetch_transcript", fetch)
        monkeypatch.setattr("knowledger.poller.fetch_feed", lambda *_args: watching.feed)
        monkeypatch.setattr("knowledger.poller.wait_for_next_check", watching.wait_for_next_check)
        return watching

    return start


ALSO_FOLLOWED = (
    "You follow Some Channel, which is also waiting for this video, so I may still save it from "
    "there."
)


@pytest.mark.parametrize("project", [None, "Archive"], ids=["same-project", "another"])
def test_drop_leaves_what_a_followed_channel_waits_for_and_says_so(
    chat: Chat,
    claude_http: FakeClaudeHttp,
    watch: Callable[..., Watching],
    project: str | None,
) -> None:
    docs = f"/organizations/{ORG_ID}/projects/p2/docs"
    claude_http.reply("GET", docs, http_response(body=[]))
    claude_http.reply("POST", docs, CREATED)
    watching = watch(TranscriptUnavailable("a"), project)
    chat.runner.run(watching.check())
    chat.send("/drop")
    chat.tap("Title a")

    answer = chat.tap("Drop it")

    assert "🗑 Dropped" in answer
    assert ALSO_FOLLOWED in answer
    assert watching.waiting == ["b", "a"]
    watching.answers["a"] = "the text"
    chat.runner.run(watching.check())
    [saved] = _uploaded_names(claude_http)
    assert "Title a" in saved


def test_drop_says_nothing_of_a_followed_channel_that_waits_for_other_videos(
    chat: Chat,
    config: Config,
    watch: Callable[..., Watching],
) -> None:
    watch(TranscriptUnavailable("a"))
    _write_queue(config, _saved_entry("c"))
    chat.send("/drop")
    chat.tap("Title c")

    assert "You follow" not in chat.tap("Drop it")


def test_drop_answers_even_if_the_list_of_the_followed_channels_cannot_be_read(
    chat: Chat,
    config: Config,
) -> None:
    store = _blocked_store(config, "a", project_id="p1")
    config.storage.poller_state_file.write_text("not json")
    chat.send("/drop")
    chat.tap("Title a")

    answer = chat.tap("Drop it")

    assert "🗑 Dropped" in answer
    assert "You follow" not in answer
    assert store.load() == []


def test_drop_with_nothing_waiting(chat: Chat) -> None:
    assert chat.send("/drop") == "There's nothing to drop."


def test_drop_removes_the_video_it_was_asked_about_and_no_other(
    chat: Chat,
    config: Config,
    claude_http: FakeClaudeHttp,
) -> None:
    _write_queue(config, _saved_entry("a"), _saved_entry("b"))
    store = _blocked_store(config, "0123456789c", "0123456789d")
    chat.send("/drop")
    assert set(chat.buttons()) == {"Title a", "Title b", "Title 0123456789c", "Title 0123456789d"}

    assert "YouTube may not give it again" in chat.tap("Title a")
    assert "🗑 Dropped" in chat.tap("Drop it")
    chat.send("/drop")
    assert "I never got its transcript" in chat.tap("Title 0123456789c")
    assert "🗑 Dropped" in chat.tap("Drop it")

    assert [entry.video_id for entry in store.load()] == ["0123456789d"]
    assert "1 queued upload(s) saved" in chat.send("/refresh")
    assert _uploaded_names(claude_http) == ["Doc b"]


def test_drop_says_that_an_unfinished_overwrite_can_leave_two_copies(
    chat: Chat,
    config: Config,
) -> None:
    _write_queue(config, _saved_entry("a", overwrite_doc_uuid="old-doc"))
    chat.send("/drop")

    assert "the old copy, the new one, both or none" in chat.tap("Title a")
    assert chat.tap("Keep it") == "Nothing was dropped."
    assert "Title a" in chat.send("/inqueue")


@pytest.mark.parametrize("label", ["Title a", "Drop it"])
def test_drop_of_a_video_that_was_saved_meanwhile_says_so(
    chat: Chat,
    config: Config,
    label: str,
) -> None:
    _write_queue(config, _saved_entry("a"))
    chat.send("/drop")
    if label == "Drop it":
        chat.tap("Title a")
    chat.send("/refresh")

    assert "It isn't waiting any more" in chat.tap(label)


def test_drop_after_the_queue_saved_the_video_does_not_say_dropped(
    chat: Chat,
    config: Config,
) -> None:
    """It was in both files when this version started."""
    _write_queue(config, _saved_entry("a"))
    store = _blocked_store(config, "a", project_id="p1")
    chat.send("/drop")
    chat.tap("Title a")
    chat.send("/refresh")

    answer = chat.tap("Drop it")

    assert "It isn't waiting any more" in answer
    assert "https://youtu.be/a" in answer
    assert store.load() == []


@pytest.mark.parametrize("asked_while_in", ["retry-queue", "blocked-list"])
def test_a_dropped_video_leaves_both_lists(
    chat: Chat,
    config: Config,
    claude_http: FakeClaudeHttp,
    monkeypatch: pytest.MonkeyPatch,
    asked_while_in: str,
) -> None:
    """Its link was sent again while it was in the queue, and YouTube was blocking then."""
    monkeypatch.setattr(
        "knowledger.pending_transcripts.fetch_transcript",
        lambda *_args, **_kwargs: "the text",
    )
    if asked_while_in == "retry-queue":
        _write_queue(config, _saved_entry("a"))
    else:
        _blocked_store(config, "a", project_id="p1")
    chat.send("/drop")
    chat.tap("Title a")
    _write_queue(config, _saved_entry("a"))
    _blocked_store(config, "a", project_id="p1")

    assert "🗑 Dropped, with its transcript" in chat.tap("Drop it")

    assert "nothing to drop" in chat.send("/drop")
    chat.send("/refresh")
    chat.runner.run(_check_blocked_list(chat, config))
    assert _uploaded_names(claude_http) == []


def test_a_video_in_both_lists_is_one_button_and_the_question_says_the_worst(
    chat: Chat,
    config: Config,
) -> None:
    _write_queue(config, _saved_entry("a"))
    _blocked_store(config, "a", project_id="p1")
    chat.send("/drop")

    assert chat.buttons() == ["Title a"]
    assert "YouTube may not give it again" in chat.tap("Title a")


def test_drop_while_the_queue_saves_the_other_copy_says_that_it_was_saved(
    chat: Chat,
    config: Config,
    claude_http: FakeClaudeHttp,
) -> None:
    _write_queue(config, _saved_entry("a"))
    store = _blocked_store(config, "a", project_id="p1")
    PollerState(config.storage.poller_state_file, pending=[_watched("a")]).save()
    uploading, tap_seen = threading.Event(), threading.Event()

    def create(_data: str | None) -> Response:
        uploading.set()
        assert tap_seen.wait(5)
        return CREATED

    claude_http.reply("POST", DOCS, create)
    chat.send("/drop")
    chat.tap("Title a")
    message_id, update = chat.tap_update("Drop it")
    data = chat.app.bot_data

    async def both() -> None:
        run = asyncio.create_task(
            data["queue_processor"].drain(chat.app, config, data["claude_client"]),
        )
        assert await asyncio.to_thread(uploading.wait, 5)
        tap = asyncio.create_task(chat.app.process_update(update))
        await asyncio.wait({tap}, timeout=0.2)
        tap_seen.set()
        await asyncio.gather(run, tap)

    chat.runner.run(both())

    assert "it's saved now" in chat.telegram.messages[message_id].text
    assert "You follow" not in _texts(chat)  # nothing was dropped
    assert store.load() == []
    assert _uploaded_names(claude_http) == ["Doc a"]


def test_an_unfinished_overwrite_that_the_question_did_not_mention_is_asked_about(
    chat: Chat,
    config: Config,
) -> None:
    store = _blocked_store(config, "a", project_id="p1")
    chat.send("/drop")
    chat.tap("Title a")
    _write_queue(config, _saved_entry("a", overwrite_doc_uuid="old-doc"))

    assert "the old copy, the new one, both or none" in chat.tap("Drop it")
    assert chat.tap("Keep it") == "Nothing was dropped."

    assert len(store.load()) == 1
    assert len(Queue(path=config.storage.queue_file).peek()) == 1


def _texts(chat: Chat) -> str:
    return "\n".join(message.text for message in chat.telegram.messages.values())


def test_drop_of_a_video_that_is_being_saved_says_that_it_was_saved(
    chat: Chat,
    config: Config,
    claude_http: FakeClaudeHttp,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _blocked_store(config, "a", project_id="p1")

    answer, meanwhile = _drop_during_a_check(chat, config, monkeypatch)

    assert meanwhile == Message("Dropping…", {})  # nothing left to tap
    assert "it's saved now" in answer
    assert "Dropped" not in _texts(chat)
    assert store.load() == []
    assert _uploaded_names(claude_http) == ["Doc"]


@pytest.mark.parametrize("refusal", [DEAD_TOKEN, CLOUDFLARE_BLOCK], ids=["token", "block"])
def test_drop_of_a_video_that_moves_to_the_retry_queue_drops_it_there(
    chat: Chat,
    config: Config,
    claude_http: FakeClaudeHttp,
    monkeypatch: pytest.MonkeyPatch,
    refusal: Response,
) -> None:
    store = _blocked_store(config, "a", project_id="p1")
    claude_http.reply("GET", DOCS, refusal)

    answer, _ = _drop_during_a_check(chat, config, monkeypatch)

    assert "🗑 Dropped" in answer
    assert "its transcript" in answer
    assert store.load() == []
    assert Queue(path=config.storage.queue_file).peek() == []
    claude_http.reply("GET", DOCS, http_response(body=[]))
    chat.send("/refresh")
    assert _uploaded_names(claude_http) == []


def test_drop_of_an_overwrite_that_moves_to_the_retry_queue_asks_again(
    chat: Chat,
    config: Config,
    claude_http: FakeClaudeHttp,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """There may be two copies by then, and the first question didn't say so."""
    _blocked_store(config, "a", project_id="p1", overwrite_doc_uuid="old-doc")
    _project_with_the_old_copy(claude_http).instead["DELETE"] = lambda: BROKEN

    answer, _ = _drop_during_a_check(chat, config, monkeypatch)

    assert "the old copy, the new one, both or none" in answer
    assert "🗑 Dropped" in chat.tap("Drop it")
    assert Queue(path=config.storage.queue_file).peek() == []


def test_drop_of_a_video_that_is_given_up_on_says_so(
    chat: Chat,
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _blocked_store(config, "a", project_id="p1")
    error = TranscriptUnplayable("a", "Private")

    answer, _ = _drop_during_a_check(chat, config, monkeypatch, fails_with=error)

    assert "given up on" in answer
    assert store.load() == []


def test_drop_of_a_video_whose_fetch_fails(
    chat: Chat,
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _blocked_store(config, "a", project_id="p1")
    error = TranscriptUnexpectedError("a")

    answer, _ = _drop_during_a_check(chat, config, monkeypatch, fails_with=error)

    assert "🗑 Dropped" in answer
    assert store.load() == []


def test_a_video_dropped_after_its_fetch_failed_is_not_reported(
    chat: Chat,
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The report goes out at the end of the check, when the other videos are done."""
    _blocked_store(config, "a", "b", project_id="p1")
    error = TranscriptUnexpectedError("a")

    answer, meanwhile = _drop_during_a_check(
        chat,
        config,
        monkeypatch,
        working_on="b",
        others_fail_with=error,
    )

    assert meanwhile.text == answer
    assert "🗑 Dropped" in answer
    assert "I couldn't save" not in _texts(chat)


def test_drop_does_not_wait_for_another_video(
    chat: Chat,
    config: Config,
    claude_http: FakeClaudeHttp,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _blocked_store(config, "a", "b", project_id="p1")

    answer, meanwhile = _drop_during_a_check(chat, config, monkeypatch, tapped="b")

    assert meanwhile.text == answer
    assert "🗑 Dropped" in answer
    assert _uploaded_names(claude_http) == ["Doc"]


def test_the_button_of_a_video_that_moved_asks_about_what_is_lost_now(
    chat: Chat,
    config: Config,
    claude_http: FakeClaudeHttp,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _blocked_store(config, "a", project_id="p1")
    chat.send("/drop")
    claude_http.reply("GET", DOCS, CLOUDFLARE_BLOCK)
    monkeypatch.setattr(
        "knowledger.pending_transcripts.fetch_transcript",
        lambda *_args, **_kwargs: "the text",
    )
    chat.runner.run(_check_blocked_list(chat, config))

    assert "I have its transcript" in chat.tap("Title a")
    assert "🗑 Dropped" in chat.tap("Drop it")
    assert Queue(path=config.storage.queue_file).peek() == []


def test_drop_names_the_project_of_a_video_that_waits_twice(chat: Chat, config: Config) -> None:
    _write_queue(config, _saved_entry("a", project_id="p1"), _saved_entry("b"))
    store = _blocked_store(config, "a", project_id="p2")
    chat.send("/drop")
    assert set(chat.buttons()) == {"Title a → Reviews", "Title b", "Title a → Archive"}

    question = chat.tap("Title a → Archive")
    answer = chat.tap("Drop it")

    assert "Archive" in question
    assert "Archive" in answer
    assert store.load() == []
    assert len(Queue(path=config.storage.queue_file).peek()) == 2


def test_drop_offers_no_more_than_telegram_can_show(chat: Chat, config: Config) -> None:
    _write_queue(config, *(_saved_entry(f"v{n}") for n in range(120)))

    text = chat.send("/drop")

    assert len(chat.buttons()) <= 100
    assert f"{120 - len(chat.buttons())} more not shown" in text


def test_a_dropped_video_that_is_asked_for_again_is_reported_afresh(
    chat: Chat,
    config: Config,
    claude_http: FakeClaudeHttp,
) -> None:
    claude_http.reply("GET", GONE_DOCS, http_response(HTTPStatus.NOT_FOUND, {"error": {}}))
    for _ in range(2):
        _write_queue(config, _saved_entry("a", project_id="gone"))
        chat.send("/refresh")
        chat.send("/drop")
        chat.tap("Title a")
        chat.tap("Drop it")

    texts = [message.text for message in chat.telegram.messages.values()]
    assert len([text for text in texts if "isn't in your Claude account" in text]) == 2


# --- A stranger ----------------------------------------------------------------------

STRANGER = 2  # not in allowed_user_ids
WATCHED = {"handle": "@watched", "name": "Watched", "channel_id": "UC-watched"}


@pytest.fixture
def channels_file(config: Config) -> Path:
    path = config.storage.data_dir / "channels.json"
    path.write_text(json.dumps([WATCHED]))
    return path


@pytest.fixture
def watching_chat(
    start_bot: Callable[[Config], Chat],
    config: Config,
    channels_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Chat:
    """A bot with one watched channel, so that every command has something to act on."""
    channel = ResolvedChannel("@made-up", "Made Up", "UC-made-up")
    monkeypatch.setattr("knowledger.bot.resolve_subscription", lambda *_args: channel)
    return start_bot(replace(config, poller=PollerSettings(channels_path=channels_file)))


@pytest.mark.parametrize(
    "text",
    [
        "/start",
        *(f"/{name} @made-up" if usage else f"/{name}" for name, usage, _ in _COMMANDS),
        LINK,
    ],
)
def test_a_strangers_message_gets_nothing(
    watching_chat: Chat,
    claude_http: FakeClaudeHttp,
    text: str,
) -> None:
    replace(watching_chat, user_id=STRANGER).type(text)

    assert watching_chat.telegram.messages == {}
    assert claude_http.sent == []
    assert watching_chat.send(text)  # the owner gets a reply to the same words


def _bring_up_projects(chat: Chat, _claude_http: FakeClaudeHttp) -> None:
    chat.send(LINK)


def _bring_up_subscribe(chat: Chat, _claude_http: FakeClaudeHttp) -> None:
    chat.send("/subscribe @made-up")


def _bring_up_unsubscribe(chat: Chat, _claude_http: FakeClaudeHttp) -> None:
    chat.send("/unsubscribe")


def _bring_up_drop(chat: Chat, _claude_http: FakeClaudeHttp) -> None:
    chat.app.bot_data["queue"].enqueue(QueueEntry(**_saved_entry("a")))  # type: ignore[arg-type]
    chat.send("/drop")


def _bring_up_drop_question(chat: Chat, claude_http: FakeClaudeHttp) -> None:
    _bring_up_drop(chat, claude_http)
    chat.tap("Title a")


@pytest.mark.parametrize(
    ("bring_up", "label", "owners_result"),
    [
        pytest.param(_bring_up_projects, "Reviews", "Saved to", id="project"),
        pytest.param(_ask_to_overwrite, "Overwrite", "Replaced in", id="overwrite"),
        pytest.param(_ask_to_overwrite, "Skip", "Skipped", id="skip"),
        pytest.param(_bring_up_subscribe, "Archive", "Watching", id="subscribe"),
        pytest.param(_bring_up_unsubscribe, "Watched", "Stopped watching", id="unsubscribe"),
        pytest.param(_bring_up_drop, "Title a", "Stop trying", id="drop"),
        pytest.param(_bring_up_drop_question, "Drop it", "Dropped", id="drop-confirm"),
    ],
)
def test_a_strangers_tap_does_nothing(
    watching_chat: Chat,
    claude_http: FakeClaudeHttp,
    channels_file: Path,
    bring_up: Callable[[Chat, FakeClaudeHttp], object],
    label: str,
    owners_result: str,
) -> None:
    bring_up(watching_chat, claude_http)
    telegram = watching_chat.telegram
    messages = deepcopy(telegram.messages)
    popups = len(telegram.popups)
    requests = len(claude_http.sent)
    channels = channels_file.read_text()

    replace(watching_chat, user_id=STRANGER).tap(label)

    assert telegram.popups[popups:] == ["Access denied."]
    assert telegram.messages == messages
    assert len(claude_http.sent) == requests
    assert channels_file.read_text() == channels
    assert owners_result in watching_chat.tap(label)  # the button was live
