"""What a chat request answers when the transcript can't be fetched, and what the user sees
when a handler crashes."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from telegram import Chat, Message, MessageEntity, Update, User
from telegram.ext import Application

from knowledger.bot import (
    CustomContext,
    build_application,
    handle_duplicate_choice,
    handle_error,
    handle_project_selection,
)
from knowledger.claude_client import ClaudeClient
from knowledger.config import (
    ClaudeSettings,
    Config,
    LoggerConfig,
    StorageSettings,
    TelegramSettings,
)
from knowledger.pending_transcripts import PendingTranscriptStore, drain_pending_transcripts
from knowledger.persistence import PersistenceIOError
from knowledger.queue import Queue
from knowledger.queue_processor import QueueProcessor
from knowledger.reported import ReportedFailures
from knowledger.transcript import (
    FailureReason,
    TranscriptError,
    TranscriptSetupError,
    TranscriptTransportError,
    TranscriptUnavailable,
    TranscriptUnexpectedError,
    TranscriptUnplayable,
)
from knowledger.youtube import VideoMetadata
from tests.test_one_bad_video import Clock


class FakeQuery:
    def __init__(self, data: str) -> None:
        self.data = data
        self.edits: list[str] = []
        self.fails_on = ""

    async def answer(self, *_args: object, **_kwargs: object) -> None:
        pass

    async def edit_message_text(self, text: str, **_kwargs: object) -> None:
        if self.fails_on and self.fails_on in text:
            raise RuntimeError("Telegram is down")
        self.edits.append(text)


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []

    async def send_message(self, chat_id: int, text: str, **_kwargs: object) -> None:
        self.sent.append((chat_id, text))


class FakeClaudeClient:
    def list_projects(self) -> list[dict]:
        return [{"uuid": "p1", "name": "Investments"}]

    def fetch_projects(self) -> list[dict]:
        return self.list_projects()

    def list_docs(self, project_id: str) -> list[dict]:
        return []


def _config(tmp_path: Path) -> Config:
    return Config(
        logger=LoggerConfig(),
        telegram=TelegramSettings(bot_token="1:x", allowed_user_ids=frozenset({1, 2})),
        claude=ClaudeSettings(session_token="x"),
        storage=StorageSettings(data_dir=tmp_path),
    )


class Chatting:
    """One chat request at the point where the transcript is fetched."""

    def __init__(self, tmp_path: Path, handler, data: str) -> None:
        self.handler = handler
        self.query = FakeQuery(data)
        self.config = _config(tmp_path)
        self.store = PendingTranscriptStore(path=self.config.storage.pending_transcripts_file)
        self.reported = ReportedFailures(self.config.storage.reported_file)
        self.queue = Queue(path=self.config.storage.queue_file)
        self.context = SimpleNamespace(
            bot_data={
                "config": self.config,
                "claude_client": FakeClaudeClient(),
                "queue": self.queue,
                "pending_transcripts": self.store,
                "reported_failures": self.reported,
            },
            user_data={
                "video_1": VideoMetadata(
                    video_id="v1",
                    title="Title",
                    channel_name="Ch",
                    upload_date="2026-08-04",
                ),
                "pending_1": {
                    "project_id": "p1",
                    "file_name": "Doc",
                    "video_id": "v1",
                    "channel_name": "Ch",
                    "video_title": "Title",
                },
            },
        )

    def ask(self, chat_id: int = 1) -> str:
        update = SimpleNamespace(
            message=None,
            callback_query=self.query,
            effective_user=SimpleNamespace(id=1),
            effective_chat=SimpleNamespace(id=chat_id),
        )
        asyncio.run(self.handler(cast(Update, update), cast(CustomContext, self.context)))
        return self.query.edits[-1]

    def retry(self) -> list[tuple[int, str]]:
        bot = FakeBot()
        asyncio.run(
            drain_pending_transcripts(
                cast(Application, SimpleNamespace(bot=bot)),
                self.config,
                cast(ClaudeClient, FakeClaudeClient()),
                self.queue,
                QueueProcessor(self.queue, self.reported, self.store),
                self.store,
                self.reported,
            ),
        )
        return bot.sent


@pytest.fixture(
    params=[(handle_project_selection, "p1:1"), (handle_duplicate_choice, "overwrite:old:1")],
    ids=["new", "overwrite"],
)
def chatting(request: pytest.FixtureRequest, tmp_path: Path) -> Chatting:
    handler, data = request.param
    return Chatting(tmp_path, handler, data)


@pytest.fixture
def fetch_fails(monkeypatch: pytest.MonkeyPatch):
    def install(error: TranscriptError) -> None:
        def fetch(*_args: object, **_kwargs: object) -> str:
            raise error

        monkeypatch.setattr("knowledger.bot.fetch_transcript", fetch)
        monkeypatch.setattr("knowledger.pending_transcripts.fetch_transcript", fetch)

    return install


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        (FailureReason.NO_CAPTIONS, "This video has no captions, so there's nothing to"),
        (FailureReason.VIDEO_GONE, "no longer available, so there's nothing to"),
        (FailureReason.AGE_RESTRICTED, "age-restricted video, so there's nothing to"),
    ],
)
def test_final_answer_is_explained_and_not_queued(
    chatting: Chatting,
    fetch_fails,
    reason: FailureReason,
    expected: str,
) -> None:
    fetch_fails(TranscriptUnavailable("v1", reason))
    assert expected in chatting.ask()
    assert chatting.store.load() == []


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (TranscriptTransportError("v1"), "YouTube blocked the transcript request"),
        (TranscriptUnexpectedError("v1"), "Something unexpected went wrong"),
        (TranscriptUnplayable("v1", "Only in <there>"), "Only in &lt;there&gt;"),
    ],
    ids=["temporary", "unexpected", "unplayable"],
)
def test_retryable_failure_is_queued_explained_and_not_repeated(
    chatting: Chatting,
    fetch_fails,
    error: TranscriptError,
    expected: str,
) -> None:
    fetch_fails(error)

    answer = chatting.ask()

    assert "ueued for <b>Investments</b>" in answer
    assert expected in answer
    if isinstance(error, TranscriptUnplayable):
        # It may never become available, so no promise that it will land.
        assert "I'll keep trying for up to 14 days and tell you how it ends." in answer
    else:
        assert "I'll keep retrying and confirm when it lands." in answer
    assert [e.video_id for e in chatting.store.load()] == ["v1"]
    assert chatting.retry() == []


@pytest.mark.parametrize("days", [0, 2, None], ids=["today", "two-days-ago", "unknown"])
def test_recent_video_without_captions_is_tried_again(
    chatting: Chatting,
    fetch_fails,
    days: int | None,
) -> None:
    """YouTube can take a day or more to add them. The date is often unknown, because YouTube
    refuses it together with the transcript."""
    published = None if days is None else f"{datetime.now(UTC) - timedelta(days=days):%Y-%m-%d}"
    videos = chatting.context.user_data
    videos["video_1"] = replace(videos["video_1"], upload_date=published)
    fetch_fails(TranscriptUnavailable("v1"))

    answer = chatting.ask()

    assert "This video has no captions" in answer
    assert "a day or more" in answer
    assert "for up to 3 days" in answer
    assert [e.video_id for e in chatting.store.load()] == ["v1"]
    assert chatting.retry() == []


def test_recent_video_that_is_gone_is_a_final_answer(chatting: Chatting, fetch_fails) -> None:
    videos = chatting.context.user_data
    videos["video_1"] = replace(videos["video_1"], upload_date=f"{datetime.now(UTC):%Y-%m-%d}")
    fetch_fails(TranscriptUnavailable("v1", FailureReason.VIDEO_GONE))

    assert "nothing to" in chatting.ask()
    assert chatting.store.load() == []


def test_request_that_stays_blocked_for_two_days_gets_its_warning(
    chatting: Chatting,
    fetch_fails,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The answer in the chat said that it's blocked, and not that it would last."""
    fetch_fails(TranscriptTransportError("v1"))
    chatting.ask()
    assert chatting.retry() == []

    Clock(monkeypatch).wait(days=2)

    assert [chat_id for chat_id, _ in chatting.retry()] == [1, 2]
    assert chatting.retry() == []


def test_setup_problem_found_in_a_chat_is_still_announced_to_everyone(
    chatting: Chatting,
    fetch_fails,
) -> None:
    """It stops every video, and only the chat that asked has heard about it."""
    fetch_fails(TranscriptSetupError("v1", FailureReason.BAD_COOKIES))

    assert "my YouTube cookies file" in chatting.ask()

    assert [chat_id for chat_id, _ in chatting.retry()] == [1, 2]
    assert chatting.retry() == []


def test_request_already_waiting_says_so_and_promises_no_new_time_limit(
    chatting: Chatting,
    fetch_fails,
) -> None:
    fetch_fails(TranscriptUnplayable("v1", "This video is private"))
    chatting.ask()
    before = chatting.store.load()

    answer = chatting.ask()

    assert "lready queued for <b>Investments</b>" in answer  # "Already" or "Overwrite already"
    assert "This video is private" in answer
    assert "14 days" not in answer
    assert chatting.store.load() == before


def test_answer_in_one_chat_does_not_hide_the_failure_from_the_chat_that_is_waiting(
    chatting: Chatting,
    fetch_fails,
) -> None:
    fetch_fails(TranscriptTransportError("v1"))
    chatting.ask(chat_id=1)
    fetch_fails(TranscriptUnexpectedError("v1"))
    chatting.ask(chat_id=2)

    assert [chat_id for chat_id, _ in chatting.retry()] == [1]


def test_explanation_that_never_arrived_is_left_to_the_retrier(
    chatting: Chatting,
    fetch_fails,
) -> None:
    fetch_fails(TranscriptUnexpectedError("v1"))
    chatting.query.fails_on = "keep retrying"
    with pytest.raises(RuntimeError):
        chatting.ask()
    assert len(chatting.retry()) == 1


def test_failure_to_queue_gives_the_real_reason(
    chatting: Chatting,
    fetch_fails,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def add(*_args: object) -> bool:
        raise PersistenceIOError(Path("p.json"), "disk full")

    monkeypatch.setattr(PendingTranscriptStore, "add", add)
    fetch_fails(TranscriptUnplayable("v1", "This video is private"))

    answer = chatting.ask()

    assert "This video is private" in answer
    assert "couldn't queue a retry" in answer


# --- The error handler ---------------------------------------------------------------


def _inqueue_update(app: Application, user_id: int) -> Update:
    """/inqueue as Telegram sends it, so that the registered handlers run for real."""
    message = Message(
        message_id=1,
        date=datetime.now(UTC),
        chat=Chat(id=user_id, type="private"),
        from_user=User(id=user_id, first_name="U", is_bot=False),
        text="/inqueue",
        entities=[MessageEntity(MessageEntity.BOT_COMMAND, 0, len("/inqueue"))],
    )
    message.set_bot(app.bot)
    return Update(update_id=1, message=message)


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, str]]:
    sent: list[tuple[int, str]] = []

    async def send_message(_bot, chat_id: int, text: str, **_kwargs: object) -> None:
        sent.append((chat_id, text))

    monkeypatch.setattr("telegram.ext.ExtBot.send_message", send_message)
    return sent


def test_inqueue_with_a_corrupt_queue_file_is_logged_and_answered(
    tmp_path: Path,
    sent: list[tuple[int, str]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = _config(tmp_path)
    app = build_application(config)
    # What Application.initialize() would set, minus its request to Telegram.
    app._initialized = True
    app.bot._bot_user = User(id=9, first_name="Bot", is_bot=True, username="bot")
    config.storage.queue_file.write_text("not json")

    asyncio.run(app.process_update(_inqueue_update(app, 1)))

    assert len(sent) == 1
    assert "Something went wrong" in sent[0][1]
    assert "CorruptDataError" in caplog.text


def test_crash_on_a_strangers_update_is_not_answered(
    tmp_path: Path,
    sent: list[tuple[int, str]],
) -> None:
    app = build_application(_config(tmp_path))
    asyncio.run(app.process_error(_inqueue_update(app, 666), RuntimeError("boom")))
    assert sent == []


def test_error_without_an_update_answers_nobody(tmp_path: Path) -> None:
    bot = FakeBot()
    context = SimpleNamespace(
        bot=bot,
        bot_data={"config": _config(tmp_path)},
        error=RuntimeError("no connection"),
    )
    asyncio.run(handle_error(None, cast(CustomContext, context)))
    assert bot.sent == []
