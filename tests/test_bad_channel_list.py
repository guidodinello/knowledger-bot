"""A wrong value in channels.json, as the owner sees it (#160).

The poller runs for real, from `run_poller()` to the message on Telegram. YouTube, claude.ai
and Telegram are replaced by small fakes, and the pause between checks is where each test
edits the file. A video counts as saved when it reaches a project in the fake claude.ai.
"""

import asyncio
import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

import pytest

from knowledger.bot import BotApp
from knowledger.claude_access import WakeUps
from knowledger.config import (
    ClaudeSettings,
    Config,
    LoggerConfig,
    PollerSettings,
    StorageSettings,
    TelegramSettings,
)
from knowledger.pending_transcripts import PendingTranscriptStore
from knowledger.persistence import CorruptDataError, PersistenceIOError
from knowledger.poller import PendingVideo, PollerState, run_poller
from knowledger.queue import Queue
from knowledger.reported import ReportedFailures
from knowledger.subscriptions import ResolvedChannel, add_subscription, remove_subscription

GOOD = {"handle": "@good", "name": "Good", "channel_id": "UC-good"}
OTHER = {"handle": "@other", "name": "Other", "channel_id": "UC-other", "project": "Reviews"}
WRONG_PROJECT = OTHER | {"project": 123}

BAD_ROWS = [
    pytest.param(
        {"handle": None, "name": "Other"},
        'Row 2: "handle" must be text',
        id="null-handle",
    ),
    pytest.param(WRONG_PROJECT, 'Row 2 (@other): "project" must be text', id="project-number"),
    pytest.param(
        OTHER | {"project": ["A"]},
        'Row 2 (@other): "project" must be text',
        id="project-list",
    ),
    pytest.param(
        OTHER | {"channel_id": 5},
        'Row 2 (@other): "channel_id" must be text',
        id="id-number",
    ),
    pytest.param({"handle": "@other"}, 'Row 2 (@other): "name" is missing', id="missing-name"),
    pytest.param(
        OTHER | {"<b>": 1},
        'Row 2 (@other): "&lt;b&gt;" is not a known field',
        id="unknown-field",
    ),
    pytest.param("@other", "Row 2: it isn't an object", id="not-an-object"),
]

EDIT_REFUSED = "I can't use the last edit of channels.json"
NOT_ALL_WATCHED = "I'm not watching every channel in channels.json"
CHECK_FAILED = "I couldn't finish checking for new videos"


class _EndOfTest(Exception):
    """Ends the poller's endless loop."""


class FakeBot:
    def __init__(self) -> None:
        self.texts: list[str] = []
        self.is_down = False

    async def send_message(self, chat_id: int, text: str, **_options: object) -> None:
        if self.is_down:
            raise RuntimeError("Telegram is not ready")
        self.texts.append(text)


class FakeClaudeClient:
    def __init__(self) -> None:
        self.saved: dict[str, list[str]] = {"default-id": [], "reviews-id": []}
        self.listing_error: Exception | None = None

    def fetch_projects(self) -> list[dict]:
        return self.list_projects()

    def list_projects(self) -> list[dict]:
        if self.listing_error is not None:
            raise self.listing_error
        return [
            {"uuid": "default-id", "name": "Default"},
            {"uuid": "reviews-id", "name": "Reviews"},
        ]

    def list_docs(self, project_id: str) -> list[dict]:
        return [{"uuid": name, "file_name": name} for name in self.saved[project_id]]

    def upload_content(self, project_id: str, content: str, file_name: str) -> None:
        self.saved[project_id].append(content)


@dataclass(slots=True)
class World:
    config: Config
    bot: FakeBot = field(default_factory=FakeBot)
    claude: FakeClaudeClient = field(default_factory=FakeClaudeClient)
    published: dict[str, list[str]] = field(default_factory=dict)  # channel id -> video ids
    channel_ids: dict[str, str] = field(default_factory=dict)  # what YouTube knows, by handle

    @property
    def channels_file(self) -> Path:
        return self.config.poller.channels_path

    def write_channels(self, *rows: object) -> None:
        self.channels_file.write_text(json.dumps(rows))

    def already_watching(self, *channel_ids: str) -> None:
        """The state left by an earlier run that watched these channels."""
        path = self.config.storage.poller_state_file
        PollerState(path=path, baseline_seeded=set(channel_ids)).save()

    def run(self, *between_checks: Callable[[], object]) -> None:
        """Start the poller, and stop it after one check more than `between_checks`, each of
        which runs in the pause after a check."""
        steps = iter(between_checks)

        async def pause(_wake_up: asyncio.Event, _seconds: float) -> None:
            step = next(steps, None)
            if step is None:
                raise _EndOfTest
            step()

        with patch("knowledger.poller.wait_for_next_check", pause), pytest.raises(_EndOfTest):
            self.start()

    def start(self) -> None:
        app = SimpleNamespace(
            bot=self.bot,
            bot_data={
                "claude_client": self.claude,
                "queue": Queue(path=self.config.storage.queue_file),
                "reported_failures": ReportedFailures(self.config.storage.reported_file),
                "wake_ups": WakeUps(),
                "pending_transcripts": PendingTranscriptStore(
                    path=self.config.storage.pending_transcripts_file,
                ),
            },
        )
        asyncio.run(run_poller(cast(BotApp, app), self.config))

    def feed(self, channel_id: str, _proxy: object = None) -> list[PendingVideo]:
        long_ago = (datetime.now(UTC) - timedelta(days=2)).isoformat()
        return [
            PendingVideo(channel_id, video_id, f"Title {video_id}", "Ch", long_ago, long_ago)
            for video_id in self.published.get(channel_id, [])
        ]

    def messages(self, about: str) -> list[str]:
        return [text for text in self.bot.texts if about in text]


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    world = World(
        Config(
            logger=LoggerConfig(),
            telegram=TelegramSettings(bot_token="x", allowed_user_ids=frozenset({1})),
            claude=ClaudeSettings(session_token="x"),
            storage=StorageSettings(data_dir=tmp_path),
            poller=PollerSettings(
                auto_transcript_project="Default",
                channels_path=tmp_path / "channels.json",
            ),
        ),
    )
    with (
        patch("knowledger.poller.fetch_feed", world.feed),
        patch("knowledger.poller.fetch_transcript", lambda video_id, *_args: video_id),
        patch(
            "knowledger.poller.resolve_channel_id",
            lambda handle, _proxy=None: world.channel_ids.get(handle),
        ),
    ):
        yield world


def _nothing() -> None:
    pass


# --- A bad edit while the bot runs ---------------------------------------------------


@pytest.mark.parametrize(("bad_row", "problem"), BAD_ROWS)
def test_bad_edit_keeps_the_old_list_and_is_reported_once(
    world: World,
    bad_row: object,
    problem: str,
) -> None:
    world.write_channels(GOOD, OTHER)
    world.already_watching("UC-good", "UC-other")

    def bad_edit() -> None:
        world.write_channels(GOOD, bad_row)
        world.published = {"UC-good": ["from-good"], "UC-other": ["from-other"]}

    world.run(bad_edit, _nothing, _nothing)

    assert world.claude.saved == {"default-id": ["from-good"], "reviews-id": ["from-other"]}
    [message] = world.messages("channels.json")
    assert EDIT_REFUSED in message
    assert f"• {problem}" in message.splitlines()


def test_every_bad_row_is_named_in_one_message(world: World) -> None:
    world.write_channels(GOOD)
    world.already_watching("UC-good")

    world.run(lambda: world.write_channels({"handle": "@a"}, GOOD, WRONG_PROJECT))

    [message] = world.messages(EDIT_REFUSED)
    assert '• Row 1 (@a): "name" is missing\n• Row 3 (@other): "project" must be text' in message


def test_a_list_that_is_not_json_is_reported_once_too(world: World) -> None:
    world.write_channels(GOOD)
    world.already_watching("UC-good")

    world.run(lambda: world.channels_file.write_text("[oops"), _nothing)

    [message] = world.bot.texts
    assert EDIT_REFUSED in message
    assert "before the next restart" in message


def test_a_different_problem_is_a_new_message_and_so_is_the_same_one_after_a_fix(
    world: World,
) -> None:
    world.write_channels(GOOD, OTHER)
    world.already_watching("UC-good", "UC-other")

    world.run(
        lambda: world.write_channels(GOOD, WRONG_PROJECT),
        lambda: world.write_channels(GOOD, OTHER | {"name": None}),
        lambda: world.write_channels(GOOD, OTHER),
        lambda: world.write_channels(GOOD, OTHER | {"name": None}),
    )

    assert len(world.messages(EDIT_REFUSED)) == 3


def test_a_message_nobody_received_is_sent_at_the_next_check(world: World) -> None:
    world.write_channels(GOOD, WRONG_PROJECT)
    world.bot.is_down = True

    def telegram_comes_back() -> None:
        world.bot.is_down = False

    world.run(telegram_comes_back, _nothing)

    assert len(world.messages("channels.json")) == 1


def test_bad_edit_while_ids_are_looked_up_does_not_stop_the_bot(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world.write_channels({"handle": "@good", "name": "Good"})
    world.already_watching("UC-good")
    world.published = {"UC-good": ["v1"]}
    bad = json.dumps([GOOD, WRONG_PROJECT])

    def look_up(_handle: str, _proxy: object = None) -> str:
        world.channels_file.write_text(bad)
        return "UC-good"

    monkeypatch.setattr("knowledger.poller.resolve_channel_id", look_up)

    world.run(_nothing)

    assert world.claude.saved["default-id"] == ["v1"]
    assert world.channels_file.read_text() == bad


def test_a_watch_list_that_cannot_be_written_still_stops_the_bot(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world.write_channels({"handle": "@good", "name": "Good"})
    world.channel_ids = {"@good": "UC-good"}

    def full_disk(path: Path, _data: object) -> bool:
        raise PersistenceIOError(path, "disk full")

    monkeypatch.setattr("knowledger.poller.atomic_write_json_if_exists", full_disk)

    with pytest.raises(PersistenceIOError, match="disk full"):
        world.start()


# --- Starting with a bad row ---------------------------------------------------------


def _leave_a_video_waiting(world: World) -> None:
    """`waiting` was detected in the other channel by an earlier run."""
    state = PollerState(
        path=world.config.storage.poller_state_file,
        baseline_seeded={"UC-good", "UC-other"},
        seen={"waiting"},
    )
    world.published = {"UC-good": ["from-good"], "UC-other": ["waiting"]}
    state.pending = world.feed("UC-other")
    state.save()


@pytest.mark.parametrize(("bad_row", "problem"), BAD_ROWS)
def test_start_with_a_bad_row_works_for_the_other_channels(
    world: World,
    bad_row: object,
    problem: str,
) -> None:
    world.write_channels(GOOD, bad_row)
    _leave_a_video_waiting(world)

    world.run(_nothing, _nothing)

    # Not `waiting`: the default project may not be the one its channel uses.
    assert world.claude.saved == {"default-id": ["from-good"], "reviews-id": []}
    [message] = world.messages("channels.json")
    assert NOT_ALL_WATCHED in message
    assert f"• {problem}" in message.splitlines()


def test_nothing_is_lost_from_the_channel_left_out_once_its_row_is_fixed(world: World) -> None:
    world.write_channels(GOOD, WRONG_PROJECT)
    _leave_a_video_waiting(world)

    def fix() -> None:
        world.published["UC-other"].append("meanwhile")
        world.write_channels(GOOD, OTHER)

    world.run(fix)

    assert world.claude.saved == {
        "default-id": ["from-good"],
        "reviews-id": ["waiting", "meanwhile"],
    }


def test_nothing_is_lost_when_the_fix_leaves_the_id_to_be_looked_up(
    world: World,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The easy fix for a wrong channel_id is to remove it, and looking it up can fail."""
    caplog.set_level("INFO")
    world.write_channels(GOOD, OTHER | {"channel_id": 5})
    _leave_a_video_waiting(world)

    def fix() -> None:
        world.published["UC-other"].append("meanwhile")
        world.write_channels(GOOD, OTHER | {"channel_id": None})

    def youtube_answers() -> None:
        world.channel_ids = {"@other": "UC-other"}

    world.run(fix, youtube_answers)

    assert world.claude.saved == {
        "default-id": ["from-good"],
        "reviews-id": ["waiting", "meanwhile"],
    }
    waits = [r.getMessage() for r in caplog.records if "waiting waits" in r.getMessage()]
    assert "channels.json can't be used" in waits[0]
    assert "a channel's id hasn't been found yet" in waits[-1]


def test_nothing_is_lost_when_a_running_bot_gets_the_same_fix(world: World) -> None:
    world.write_channels(GOOD, OTHER)
    world.already_watching("UC-good", "UC-other")

    def fix() -> None:
        world.published["UC-other"] = ["meanwhile"]
        world.write_channels(GOOD, OTHER | {"channel_id": None})

    def youtube_answers() -> None:
        world.channel_ids = {"@other": "UC-other"}

    world.run(
        lambda: world.write_channels(GOOD, OTHER | {"channel_id": 5}),
        fix,
        youtube_answers,
    )

    assert world.claude.saved == {"default-id": [], "reviews-id": ["meanwhile"]}


def test_a_deleted_file_does_not_count_as_fixed(world: World) -> None:
    world.write_channels(GOOD, WRONG_PROJECT)
    _leave_a_video_waiting(world)

    world.run(world.channels_file.unlink, lambda: world.write_channels(GOOD, OTHER))

    assert world.claude.saved == {"default-id": ["from-good"], "reviews-id": ["waiting"]}


@pytest.mark.parametrize(
    "restored",
    [json.dumps([GOOD, WRONG_PROJECT]), "[oops"],
    ids=["bad-row", "not-json"],
)
def test_nothing_is_lost_when_a_file_missing_at_startup_comes_back_unusable(
    world: World,
    restored: str,
) -> None:
    world.already_watching("UC-good", "UC-other")

    def fix() -> None:
        world.published = {"UC-good": ["from-good"], "UC-other": ["from-other"]}
        world.write_channels(GOOD, OTHER)

    world.run(lambda: world.channels_file.write_text(restored), fix)

    assert world.claude.saved == {"default-id": ["from-good"], "reviews-id": ["from-other"]}


UNKNOWN_HANDLE = {"handle": "@typo", "name": "Typo"}  # its id is never found


def test_unsubscribing_works_as_usual_while_another_id_is_never_found(world: World) -> None:
    world.write_channels(GOOD, WRONG_PROJECT, UNKNOWN_HANDLE)
    world.already_watching("UC-good", "UC-other")
    world.published = {"UC-other": []}

    def unsubscribe() -> None:
        state = PollerState.load(world.config.storage.poller_state_file)
        assert state.baseline_seeded == {"UC-good", "UC-other"}
        remove_subscription(world.channels_file, "UC-other")

    def subscribe_again() -> None:
        world.published["UC-other"].append("while-unwatched")
        add_subscription(world.channels_file, ResolvedChannel("@other", "Other", "UC-other"), None)

    def publish() -> None:
        world.published["UC-other"].append("after")

    world.run(
        lambda: world.write_channels(GOOD, OTHER, UNKNOWN_HANDLE),
        unsubscribe,
        subscribe_again,
        publish,
    )

    assert world.claude.saved == {"default-id": ["after"], "reviews-id": []}


def test_a_waiting_video_of_an_unsubscribed_channel_is_saved_while_another_id_is_never_found(
    world: World,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("INFO")
    world.write_channels(GOOD, WRONG_PROJECT, UNKNOWN_HANDLE)
    _leave_a_video_waiting(world)
    # A project that can't be found, so that the video is still waiting after the fix.
    fixed = OTHER | {"project": "No such project"}

    world.run(
        lambda: world.write_channels(GOOD, fixed, UNKNOWN_HANDLE),
        lambda: remove_subscription(world.channels_file, "UC-other"),
    )

    assert world.claude.saved == {"default-id": ["from-good", "waiting"], "reviews-id": []}
    [reason] = [r.getMessage() for r in caplog.records if "waiting waits" in r.getMessage()]
    assert "channels.json can't be used" in reason


def test_unsubscribing_one_channel_loses_nothing_from_another_still_in_doubt(
    world: World,
) -> None:
    world.write_channels(GOOD, OTHER | {"channel_id": 5})
    _leave_a_video_waiting(world)

    def youtube_answers() -> None:
        world.published["UC-other"].append("meanwhile")
        world.channel_ids = {"@other": "UC-other"}

    world.run(
        lambda: world.write_channels(GOOD, OTHER | {"channel_id": None}),
        lambda: remove_subscription(world.channels_file, "UC-good"),
        youtube_answers,
    )

    assert world.claude.saved == {
        "default-id": ["from-good"],
        "reviews-id": ["waiting", "meanwhile"],
    }


def test_a_video_already_left_by_an_unsubscribed_channel_ignores_a_later_bad_edit(
    world: World,
) -> None:
    world.write_channels(GOOD, OTHER)
    _leave_a_video_waiting(world)
    world.claude.listing_error = RuntimeError("claude.ai is down")

    def bad_edit() -> None:
        world.claude.listing_error = None
        world.write_channels(GOOD, WRONG_PROJECT)

    world.run(lambda: remove_subscription(world.channels_file, "UC-other"), bad_edit)

    assert world.claude.saved == {"default-id": ["waiting", "from-good"], "reviews-id": []}


def test_a_deleted_file_that_comes_back_the_same_is_not_reported_again(world: World) -> None:
    world.write_channels(GOOD, WRONG_PROJECT)

    world.run(world.channels_file.unlink, lambda: world.write_channels(GOOD, WRONG_PROJECT))

    assert len(world.messages("channels.json")) == 1


def test_a_second_bad_edit_after_such_a_start_still_says_channels_are_missing(
    world: World,
) -> None:
    world.write_channels(GOOD, WRONG_PROJECT)

    world.run(lambda: world.write_channels(GOOD, OTHER | {"name": None}))

    assert len(world.messages(NOT_ALL_WATCHED)) == 2
    assert world.messages(EDIT_REFUSED) == []


def test_a_bad_edit_after_the_fix_says_the_old_list_is_still_watched(world: World) -> None:
    world.write_channels(GOOD, WRONG_PROJECT)

    world.run(
        lambda: world.write_channels(GOOD, OTHER),
        lambda: world.write_channels(GOOD, WRONG_PROJECT),
    )

    assert len(world.messages(NOT_ALL_WATCHED)) == 1
    assert len(world.messages(EDIT_REFUSED)) == 1


def test_removing_the_bad_row_sends_its_waiting_video_to_the_default_project(
    world: World,
) -> None:
    world.write_channels(GOOD, WRONG_PROJECT)
    _leave_a_video_waiting(world)

    world.run(lambda: world.write_channels(GOOD))

    assert world.claude.saved == {"default-id": ["from-good", "waiting"], "reviews-id": []}


def test_a_start_with_a_list_that_is_not_json_still_stops_the_bot(world: World) -> None:
    world.channels_file.write_text("[oops")

    with pytest.raises(CorruptDataError, match="not valid JSON"):
        world.start()


# --- Nothing rewrites a file with a bad row ------------------------------------------


def test_nothing_the_bot_does_rewrites_a_file_with_a_bad_row(world: World) -> None:
    no_id_yet = {"handle": "@new", "name": "New"}
    world.write_channels(GOOD, no_id_yet, WRONG_PROJECT)
    world.channel_ids = {"@new": "UC-new"}
    before = world.channels_file.read_bytes()

    world.run()
    with pytest.raises(CorruptDataError, match="row 3"):
        add_subscription(world.channels_file, ResolvedChannel("@x", "X", "UC-x"), None)
    with pytest.raises(CorruptDataError, match="row 3"):
        remove_subscription(world.channels_file, "UC-good")

    assert world.channels_file.read_bytes() == before


# --- A check that fails as a whole ---------------------------------------------------


def test_a_check_that_keeps_failing_is_reported_once_until_one_works(world: World) -> None:
    world.write_channels(GOOD)
    world.already_watching("UC-good")
    world.published = {"UC-good": ["v1"]}
    secret = "http://user:made-up-password@proxy"
    world.claude.listing_error = RuntimeError(secret)
    reported_after_three: list[int] = []

    def works_again() -> None:
        reported_after_three.append(len(world.messages(CHECK_FAILED)))
        world.claude.listing_error = None

    def fails_again() -> None:
        world.published["UC-good"].append("v2")
        world.claude.listing_error = RuntimeError(secret)

    world.run(_nothing, _nothing, works_again, fails_again, _nothing)

    assert reported_after_three == [1]
    assert len(world.messages(CHECK_FAILED)) == 2
    assert world.messages("password") == []
    assert world.claude.saved["default-id"] == ["v1"]


def test_a_bad_list_is_reported_even_if_the_same_check_fails(world: World) -> None:
    world.write_channels(GOOD, WRONG_PROJECT)
    world.already_watching("UC-good")
    world.published = {"UC-good": ["v1"]}
    world.claude.listing_error = RuntimeError("boom")

    world.run()

    assert len(world.messages(NOT_ALL_WATCHED)) == 1
    assert len(world.messages(CHECK_FAILED)) == 1


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
