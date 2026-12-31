"""The error rules of the two background loops (#157).

A surprise error doesn't stop a loop: the next check carries on. A data file that can't be
trusted does: the loop ends with PersistenceError, which takes the bot down (see main.py).
The loops run for real, from their entry points, and each pause between checks is replaced.
"""

import asyncio
from collections.abc import Callable, Coroutine, Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

import pytest

from knowledger.bot import BotApp
from knowledger.claude_access import WakeUps
from knowledger.config import Config
from knowledger.pending_transcripts import PendingTranscriptStore, run_pending_transcript_retrier
from knowledger.persistence import PersistenceError
from knowledger.poller import run_poller
from tests.test_one_bad_video import BlockedListLoop, PollerLoop, World


class _EndOfTest(Exception):
    """Ends an endless loop."""


def _raise_first_time(monkeypatch: pytest.MonkeyPatch, target: object, name: str) -> None:
    real = getattr(target, name)
    errors = [RuntimeError("a bug nobody expected")]

    def flaky(*args: object) -> object:
        if errors:
            raise errors.pop()
        return real(*args)

    monkeypatch.setattr(target, name, flaky)


def _run(
    start: Callable[[BotApp, Config], Coroutine[Any, Any, None]],
    world: World,
    *between_checks: Callable[[], object],
) -> None:
    """Run a loop, and stop it after one check more than `between_checks`, each of which runs
    in the pause after a check."""
    steps = iter(between_checks)

    async def pause(_wake_up: asyncio.Event, _seconds: float) -> None:
        step = next(steps, None)
        if step is None:
            raise _EndOfTest
        step()

    app = SimpleNamespace(
        bot=world.app.bot,
        bot_data={
            "claude_client": world.client,
            "queue": world.queue,
            "queue_processor": world.processor,
            "reported_failures": world.reported,
            "wake_ups": WakeUps(),
            "pending_transcripts": PendingTranscriptStore(
                path=world.config.storage.pending_transcripts_file,
            ),
        },
    )
    # The poller is off without a project.
    poller = replace(world.config.poller, auto_transcript_project="Proj")
    with (
        patch("knowledger.poller.wait_for_next_check", pause),
        patch("knowledger.pending_transcripts.wait_for_next_check", pause),
    ):
        asyncio.run(start(cast(BotApp, app), replace(world.config, poller=poller)))


class Poller:
    def __init__(self, world: World) -> None:
        self.world = world
        self.data_file: Path = world.config.storage.poller_state_file

    def leave_a_video_waiting(self) -> None:
        loop = PollerLoop(self.world)
        loop.put("v1")
        loop.state.save()

    def fail_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _raise_first_time(monkeypatch, self.world.client, "fetch_projects")

    def spoil_data_file(self) -> None:
        """A folder in its place, so that the next save fails."""
        self.data_file.unlink(missing_ok=True)
        self.data_file.mkdir()

    def run(self, *between_checks: Callable[[], object]) -> None:
        _run(run_poller, self.world, *between_checks)


class BlockedList:
    def __init__(self, world: World) -> None:
        self.world = world
        self.data_file: Path = world.config.storage.pending_transcripts_file

    def leave_a_video_waiting(self) -> None:
        BlockedListLoop(self.world).put("v1")

    def fail_once(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Reading the list is outside the guard around each video, so only the loop's is left.
        _raise_first_time(monkeypatch, PendingTranscriptStore, "load")

    def spoil_data_file(self) -> None:
        self.data_file.write_text("[oops")

    def run(self, *between_checks: Callable[[], object]) -> None:
        _run(run_pending_transcript_retrier, self.world, *between_checks)


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    world = World(tmp_path)
    with (
        patch("knowledger.poller.fetch_transcript", world.fetch),
        patch("knowledger.pending_transcripts.fetch_transcript", world.fetch),
    ):
        yield world


@pytest.fixture(params=[Poller, BlockedList], ids=["poller", "blocked-list"])
def loop(request: pytest.FixtureRequest, world: World) -> Poller | BlockedList:
    return request.param(world)


def test_a_surprise_error_does_not_stop_the_loop(
    world: World,
    loop: Poller | BlockedList,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop.leave_a_video_waiting()
    loop.fail_once(monkeypatch)
    saved_by_the_first_check: list[str] = []

    with pytest.raises(_EndOfTest):
        loop.run(lambda: saved_by_the_first_check.extend(world.client.saved))

    assert saved_by_the_first_check == []
    assert world.client.saved == ["text of v1"]


def test_a_data_file_that_cannot_be_trusted_stops_the_loop(loop: Poller | BlockedList) -> None:
    """It goes bad while the loop runs: at startup, the poller would fail before its loop."""
    checks: list[str] = []

    def spoil() -> None:
        checks.append("first check done")
        loop.spoil_data_file()

    with pytest.raises(PersistenceError, match=loop.data_file.name):
        loop.run(spoil)

    assert checks == ["first check done"]
