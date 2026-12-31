import asyncio
from pathlib import Path
from types import SimpleNamespace

from knowledger.bot import cmd_version
from knowledger.config import (
    Change,
    ClaudeSettings,
    Config,
    LoggerConfig,
    StorageSettings,
    TelegramSettings,
    VersionSettings,
)
from knowledger.telegram_format import TELEGRAM_MAX_MESSAGE_LENGTH, tg_len


class FakeMessage:
    def __init__(self) -> None:
        self.replies: list[str] = []

    async def reply_text(self, text: str, parse_mode: str | None = None, **kwargs: object) -> None:
        self.replies.append(text)


class FakeUpdate:
    def __init__(self, message: FakeMessage, user_id: int = 1) -> None:
        self.message = message
        self.effective_user = SimpleNamespace(id=user_id)


class FakeContext:
    def __init__(self, bot_data: dict) -> None:
        self.bot_data = bot_data


def _config(data_dir: Path, version: VersionSettings) -> Config:
    return Config(
        logger=LoggerConfig(),
        telegram=TelegramSettings(bot_token="x", allowed_user_ids=frozenset({1})),
        claude=ClaudeSettings(session_token="x"),
        storage=StorageSettings(data_dir=data_dir),
        version=version,
    )


def test_version_reports_baked_sha_and_date(tmp_path: Path) -> None:
    config = _config(
        tmp_path,
        VersionSettings(commit_sha="a1b2c3d", commit_date="2026-07-24T21:36:16-03:00"),
    )
    message = FakeMessage()
    update = FakeUpdate(message)
    context = FakeContext({"config": config})

    asyncio.run(cmd_version(update, context))  # type: ignore[arg-type]

    assert len(message.replies) == 1
    reply = message.replies[0]
    assert "a1b2c3d" in reply
    # Humanised, not the raw ISO string with its timezone offset.
    assert "2026-07-24 21:36" in reply
    assert "T21:36:16-03:00" not in reply


def test_version_says_so_plainly_when_the_build_was_never_stamped(tmp_path: Path) -> None:
    """An unstamped build has no sha to report, so "Running unknown, committed unknown"
    told the reader nothing. Name the actual situation instead."""
    config = _config(tmp_path, VersionSettings())
    message = FakeMessage()
    update = FakeUpdate(message)
    context = FakeContext({"config": config})

    asyncio.run(cmd_version(update, context))  # type: ignore[arg-type]

    assert len(message.replies) == 1
    assert "unknown" not in message.replies[0]
    assert "wasn't stamped" in message.replies[0]


def _reply_with(tmp_path: Path, *changes: Change) -> str:
    version = VersionSettings(commit_sha="a1b2c3d", changes=changes)
    message = FakeMessage()
    context = FakeContext({"config": _config(tmp_path, version)})

    asyncio.run(cmd_version(FakeUpdate(message), context))  # type: ignore[arg-type]

    [reply] = message.replies
    return reply


_FIRST_LINE = (
    'Running <a href="https://github.com/guidodinello/knowledger-bot/commit/a1b2c3d">a1b2c3d</a>.'
)


def test_version_lists_the_latest_changes_with_their_pull_requests(tmp_path: Path) -> None:
    reply = _reply_with(
        tmp_path,
        Change("Keep going when one video can't be fetched", 146),
        Change("Pushed without a pull request", None),
    )

    assert reply.split("\n") == [
        _FIRST_LINE,
        "",
        "<b>Latest changes</b>",
        (
            "• Keep going when one video can't be fetched "
            '(<a href="https://github.com/guidodinello/knowledger-bot/pull/146">#146</a>)'
        ),
        "• Pushed without a pull request",
    ]


def test_version_without_a_list_is_only_the_first_line(tmp_path: Path) -> None:
    assert _reply_with(tmp_path) == _FIRST_LINE


def test_version_shows_a_title_as_text(tmp_path: Path) -> None:
    title = """Handle <b> & "quotes" 'and' `ticks` $(whoami) ${{ github.token }}"""

    reply = _reply_with(tmp_path, Change(title, None))

    assert reply.endswith(
        """\n• Handle &lt;b&gt; &amp; "quotes" 'and' `ticks` $(whoami) ${{ github.token }}""",
    )


def test_version_with_long_titles_fits_in_one_telegram_message(tmp_path: Path) -> None:
    changes = [Change(f"Change {n} " + "&" * 500, n) for n in range(5)]

    reply = _reply_with(tmp_path, *changes)

    assert tg_len(reply) <= TELEGRAM_MAX_MESSAGE_LENGTH
    assert reply.startswith(_FIRST_LINE + "\n\n<b>Latest changes</b>\n• Change 0 ")
