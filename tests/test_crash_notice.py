"""What the owner reads on Telegram when the bot starts after a crash.

The tests run the bot's real `main_async()`, with Telegram faked at the HTTP level.
`python -m tests.test_crash_notice` is a process that can't write to any file, as on a full
disk. It has to be a separate one because pytest writes files too.
"""

import asyncio
import json
import os
import resource
import signal
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import timedelta
from http import HTTPStatus
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qs

import httpx
import pytest
from curl_cffi.requests import Session

import main
from knowledger import crash_notice
from knowledger.config import (
    ClaudeSettings,
    Config,
    LoggerConfig,
    PollerSettings,
    StorageSettings,
    TelegramSettings,
)
from knowledger.persistence import CorruptDataError

ROOT = Path(__file__).resolve().parents[1]


@dataclass(slots=True)
class FakeTelegram:
    messages: list[str] = field(default_factory=list)
    command_menus: list[list[dict[str, str]]] = field(default_factory=list)  # one for each set
    is_down: bool = False

    async def handle(self, _transport: object, request: httpx.Request) -> httpx.Response:
        if self.is_down:
            raise httpx.ConnectError("Telegram is down")
        result: object = True
        match request.url.path.rsplit("/", 1)[-1]:
            case "getMe":
                result = {"id": 1, "is_bot": True, "first_name": "Fake", "username": "fake_bot"}
            case "setMyCommands":
                sent = parse_qs(request.content.decode())["commands"][0]
                self.command_menus.append(json.loads(sent))
            case "getUpdates":
                await asyncio.sleep(0.01)
                result = []
            case "sendMessage":
                self.messages.append(parse_qs(request.content.decode())["text"][0])
                result = {"message_id": 1, "date": 0, "chat": {"id": 1, "type": "private"}}
            case _:
                pass
        return httpx.Response(HTTPStatus.OK, json={"ok": True, "result": result})


@dataclass(slots=True)
class Bot:
    """The bot on one data folder. Each call below is one run of it, from start to end."""

    config: Config
    telegram: FakeTelegram

    def run_until_stopped(self) -> None:
        self._run(lambda: os.kill(os.getpid(), signal.SIGTERM))

    def run_until_crash(self) -> None:
        def crash() -> None:
            raise RuntimeError("made-up crash")

        with pytest.raises(ExceptionGroup):
            self._run(crash)

    def _run(self, end: Callable[[], None]) -> None:
        async def end_once_running(app: SimpleNamespace, _config: Config) -> None:
            async with asyncio.timeout(10):
                while not app.running:  # noqa: ASYNC110 - a flag, with no event to wait for
                    await asyncio.sleep(0.01)
            end()

        # In the place of the pending-transcript retrier. The poller, which would reach
        # YouTube, waits forever.
        with (
            mock.patch.object(main, "run_pending_transcript_retrier", end_once_running),
            mock.patch("knowledger.poller.run_poller", _wait_forever),
        ):
            asyncio.run(main.main_async(self.config))


async def _wait_forever(*_args: object) -> None:
    await asyncio.Event().wait()


@contextmanager
def _bot(data_dir: Path) -> Iterator[Bot]:
    config = Config(
        logger=LoggerConfig(),
        telegram=TelegramSettings(bot_token="123:made-up", allowed_user_ids=frozenset({1})),
        claude=ClaudeSettings(session_token="made-up"),
        poller=PollerSettings(
            auto_transcript_project="Reviews",
            channels_path=data_dir / "channels.json",
        ),
        storage=StorageSettings(data_dir=data_dir),
    )
    telegram = FakeTelegram()

    async def handle(transport: object, request: httpx.Request) -> httpx.Response:
        return await telegram.handle(transport, request)

    # Here and not in a fixture: the separate process has no fixtures.
    with (
        mock.patch.object(httpx.AsyncHTTPTransport, "handle_async_request", handle),
        mock.patch.object(Session, "request", _refuse_request),
        mock.patch.object(main, "run_queue_processor", _wait_forever),
    ):
        yield Bot(config, telegram)


def _refuse_request(_session: Session, method: str, url: str, **_options: object) -> None:
    """claude.ai and YouTube. The bot has a video waiting here, and may try to save it."""
    raise AssertionError(f"this test must not reach the network: {method} {url}")


@pytest.fixture
def bot(tmp_path: Path) -> Iterator[Bot]:
    with _bot(tmp_path) as bot:
        yield bot


def _video(video_id: str) -> dict[str, object]:
    return {"video_id": video_id, "channel_name": "Channel"}


def _write_state(data_dir: Path) -> None:
    """Two channels, and three videos waiting: one of them is in two of the lists."""
    channels = [{"handle": f"@{n}", "name": n, "channel_id": n} for n in ("one", "two")]
    polled = {"channel_id": "one", "title": "T", "published": "", "first_seen": ""}
    saved = {"chat_id": 1, "project_id": "p", "file_name": "f", "video_title": "T", "queued_at": ""}
    files = {
        "channels.json": channels,
        "poller_state.json": {"seen": [], "pending": [_video("a") | polled, _video("b") | polled]},
        "pending_transcripts.json": [_video("c") | saved],
        "petition_queue.json": {
            "version": 2,
            "entries": [_video("b") | saved | {"transcript": "text", "id": "1"}],
        },
    }
    for name, content in files.items():
        (data_dir / name).write_text(json.dumps(content))


def test_no_message_on_the_first_start_or_after_a_clean_stop(bot: Bot) -> None:
    bot.run_until_stopped()
    bot.run_until_stopped()

    assert bot.telegram.messages == []


def test_message_after_a_crash(bot: Bot, tmp_path: Path) -> None:
    _write_state(tmp_path)

    bot.run_until_crash()
    bot.run_until_stopped()

    assert bot.telegram.messages == [
        (
            "⚠️ The bot stopped unexpectedly and is starting again.\n"
            "Watching 2 channels, 3 videos waiting.\n"
            "If it keeps stopping, I'll write again in 6 hours. Check the logs for the cause."
        ),
    ]


def test_an_empty_data_folder_shows_as_zeros(bot: Bot) -> None:
    bot.run_until_crash()
    bot.run_until_stopped()

    assert "Watching 0 channels, 0 videos waiting." in bot.telegram.messages[0]


def test_channels_are_left_out_when_the_bot_watches_none(bot: Bot, tmp_path: Path) -> None:
    _write_state(tmp_path)
    bot.config = replace(bot.config, poller=PollerSettings())

    bot.run_until_crash()
    bot.run_until_stopped()

    assert "\n2 videos waiting.\n" in bot.telegram.messages[0]


def test_crash_loop_sends_one_message_every_6_hours(
    bot: Bot,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = SimpleNamespace(now=1_000_000_000.0)
    monkeypatch.setattr(crash_notice, "time", SimpleNamespace(time=lambda: clock.now))

    for _ in range(5):
        bot.run_until_crash()
        clock.now += 60
    assert len(bot.telegram.messages) == 1

    clock.now += timedelta(hours=6).total_seconds()
    bot.run_until_crash()
    bot.run_until_crash()
    assert len(bot.telegram.messages) == 2


def test_message_nobody_received_is_sent_on_the_next_start(bot: Bot) -> None:
    bot.run_until_crash()
    bot.telegram.is_down = True
    with pytest.raises(ExceptionGroup):
        asyncio.run(main.main_async(bot.config))
    bot.telegram.is_down = False
    bot.run_until_stopped()

    assert len(bot.telegram.messages) == 1


def test_unreadable_file_is_named_and_still_stops_the_bot(bot: Bot, tmp_path: Path) -> None:
    _write_state(tmp_path)
    bot.run_until_crash()
    (tmp_path / "petition_queue.json").write_text("not json")

    with pytest.raises(CorruptDataError):
        asyncio.run(main.main_async(bot.config))

    [message] = bot.telegram.messages
    assert "Watching 2 channels.\n" in message
    assert "Couldn't read petition_queue.json, so the bot may stop again." in message


def test_a_bad_channel_row_is_not_counted_and_does_not_stop_the_bot(
    bot: Bot,
    tmp_path: Path,
) -> None:
    _write_state(tmp_path)
    channels_file = tmp_path / "channels.json"
    rows = json.loads(channels_file.read_text())
    channels_file.write_text(json.dumps([*rows, {"handle": None, "name": "three"}]))

    bot.run_until_crash()
    bot.run_until_stopped()

    [message] = bot.telegram.messages
    assert "Watching 2 channels, 3 videos waiting.\n" in message
    assert "may stop again" not in message


def test_no_message_if_the_limit_cannot_be_kept(bot: Bot) -> None:
    bot.run_until_crash()

    with mock.patch.object(os, "utime", side_effect=OSError("Read-only file system")):
        bot.run_until_stopped()

    assert bot.telegram.messages == []


def test_limit_holds_when_no_file_can_be_written(tmp_path: Path) -> None:
    process = subprocess.run(
        [sys.executable, "-m", "tests.test_crash_notice", str(tmp_path)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert process.stdout == "1 message\n", process.stderr


def _crash_without_writing(data_dir: Path) -> None:
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
    try:
        (data_dir / "probe").write_text("x")
    except OSError:
        pass
    else:
        raise AssertionError("this process can still write files")
    with _bot(data_dir) as bot:
        for _ in range(4):
            bot.run_until_crash()
    print(len(bot.telegram.messages), "message")


if __name__ == "__main__":
    _crash_without_writing(Path(sys.argv[1]))
