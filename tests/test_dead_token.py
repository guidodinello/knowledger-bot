"""A dead token is one message and no paid requests, and a new one gets everything saved (#141).

The three loops run for real against the fakes of test_one_bad_video.py, where the project list
is cached, as in a bot that has been running for a while."""

import asyncio
import threading
from collections.abc import Callable, Coroutine
from contextlib import suppress
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, cast

import pytest
from claude_client import CloudflareChallengeError, ForbiddenError
from curl_cffi.requests.exceptions import RequestException

from knowledger.bot import BotApp
from knowledger.claude_access import WakeUps
from knowledger.claude_client import AuthError
from knowledger.config import Config
from knowledger.pending_transcripts import run_pending_transcript_retrier
from knowledger.poller import run_poller
from knowledger.queue_processor import run_queue_processor
from knowledger.transcript import (
    TranscriptUnavailable,
    TranscriptUnexpectedError,
    TranscriptUnplayable,
)
from tests.test_one_bad_video import (
    BlockedListLoop,
    Loop,
    PollerLoop,
    QueueLoop,
    World,
    _ago,
)
from tests.test_one_bad_video import blocked_list as blocked_list  # fixtures
from tests.test_one_bad_video import loop as loop
from tests.test_one_bad_video import poller as poller
from tests.test_one_bad_video import world as world

BLOCK = CloudflareChallengeError("no", status_code=403)
LISTING_REFUSALS = [
    pytest.param(
        BLOCK,
        "Something blocked the way to claude.ai",
        timedelta(days=2),
        id="block",
    ),
    pytest.param(ForbiddenError("no"), "claude.ai refused", timedelta(0), id="refused"),
]


def _dead_token_messages(world: World) -> list[str]:
    return [text for text in world.app.bot.texts if "session token has expired" in text]


def _accepted_messages(world: World) -> list[str]:
    return [text for text in world.app.bot.texts if "Token accepted" in text]


def _token_dies_on_the_first_upload(world: World) -> None:
    """After the look, which still finds it working."""

    def upload(project_id: str, content: str, file_name: str) -> None:
        world.client.token_is_dead = True
        raise AuthError("expired")

    world.client.upload_content = upload


# --- While it's dead -----------------------------------------------------------------


def test_dead_token_fetches_nothing_and_is_said_once(world: World, loop: Loop) -> None:
    loop.put("v1", "v2")
    world.client.token_is_dead = True

    for _ in range(3):
        loop.check()

    assert world.fetched == []
    assert loop.waiting == ["v1", "v2"]
    assert QueueLoop(world).waiting == []
    assert len(world.app.bot.sent) == 1
    assert len(_dead_token_messages(world)) == 1


def test_three_loops_that_find_out_together_say_it_once(
    world: World,
    poller: PollerLoop,
    blocked_list: BlockedListLoop,
) -> None:
    queue = QueueLoop(world)
    loops = (poller, blocked_list, queue)
    for n, each in enumerate(loops):
        each.put(f"v{n}")
    world.client.token_is_dead = True

    async def together() -> None:
        await asyncio.gather(*(each.run_once() for each in loops))

    for _ in range(3):
        asyncio.run(together())

    assert world.fetched == []
    assert [each.waiting for each in loops] == [["v0"], ["v1"], ["v2"]]
    assert len(world.app.bot.sent) == 1


def test_queue_alone_reports_a_dead_token(world: World) -> None:
    queue = QueueLoop(world)
    queue.put("v1", "v2")
    world.client.token_is_dead = True

    queue.check()
    queue.check()

    assert queue.waiting == ["v1", "v2"]
    assert len(world.app.bot.sent) == 1
    assert len(_dead_token_messages(world)) == 1


def test_dead_token_message_that_never_arrived_is_sent_again(world: World, loop: Loop) -> None:
    loop.put("v")
    world.client.token_is_dead = True
    world.app.bot.is_down = True
    loop.check()
    world.app.bot.is_down = False

    loop.check()
    loop.check()

    assert len(world.app.bot.sent) == 1


def test_token_that_dies_during_a_check_stops_it_and_loses_nothing(
    world: World,
    loop: Loop,
) -> None:
    loop.put("v1", "v2", "v3")
    _token_dies_on_the_first_upload(world)

    loop.check()
    loop.check()

    assert world.fetched == ["v1"]
    assert [e.transcript for e in world.queue.peek()] == ["text of v1"]
    assert loop.waiting == ["v2", "v3"]
    assert len(world.app.bot.sent) == 1
    assert len(_dead_token_messages(world)) == 1


def test_failure_found_before_the_token_died_is_still_reported(world: World, loop: Loop) -> None:
    loop.put("bad", "v1")
    world.errors["bad"] = TranscriptUnexpectedError("bad")
    _token_dies_on_the_first_upload(world)

    loop.check()

    assert loop.waiting == ["bad"]
    assert any("Title bad" in text for text in world.app.bot.texts)


def test_overwrite_met_by_a_token_that_just_died_waits_in_the_queue(
    world: World,
    blocked_list: BlockedListLoop,
) -> None:
    world.client.doc_names["p"] = ["old copy"]
    blocked_list.put("v1", overwrite_doc_uuid="old copy")
    blocked_list.put("v2")
    world.client.refuses_with = AuthError("expired")

    blocked_list.check()

    [entry] = world.queue.peek()
    assert (entry.video_id, entry.overwrite_doc_uuid) == ("v1", "old copy")
    assert world.client.doc_names["p"] == ["old copy"]
    assert blocked_list.waiting == ["v2"]
    assert len(_dead_token_messages(world)) == len(world.app.bot.sent) == 1


def test_token_that_is_replaced_during_an_upload_is_not_reported_as_dead(
    world: World,
    poller: PollerLoop,
    blocked_list: BlockedListLoop,
) -> None:
    """claude.ai still answers for the old one, and the user has just sent the new one."""
    queue = QueueLoop(world)
    queue.put("v0")
    poller.put("v1")
    blocked_list.put("v2")

    def upload(project_id: str, content: str, file_name: str) -> None:
        raise AuthError("expired")  # and token_is_dead stays False

    world.client.upload_content = upload

    for each in (queue, poller, blocked_list):
        each.check()

    assert world.app.bot.sent == []
    assert queue.waiting == ["v0", "v1", "v2"]


@pytest.mark.parametrize(
    ("refusal", "reason", "said_after"),
    [
        pytest.param(AuthError("expired"), "session token has expired", timedelta(0), id="dead"),
        *LISTING_REFUSALS,
    ],
)
def test_refusal_right_after_the_look_is_reported_like_one_during_it(
    world: World,
    poller: PollerLoop,
    monkeypatch: pytest.MonkeyPatch,
    refusal: AuthError,
    reason: str,
    said_after: timedelta,
) -> None:
    """/refresh can empty the cached project list at any moment, so the poller asks again."""
    poller.put("v")

    def list_projects() -> list[dict]:
        world.client.refuses_with = refusal
        raise refusal

    monkeypatch.setattr(world.client, "fetch_projects", list)
    monkeypatch.setattr(world.client, "list_projects", list_projects)

    asyncio.run(poller.poller._check())
    if said_after:
        assert world.app.bot.texts == []
        world.clock.ahead += said_after
        asyncio.run(poller.poller._check())

    [text] = world.app.bot.texts
    assert reason in text
    assert world.fetched == []
    assert poller.waiting == ["v"]


# --- A stream that airs while it's dead ----------------------------------------------


@pytest.mark.parametrize("restarts", [False, True], ids=["same-process", "restart"])
@pytest.mark.parametrize("refusal", [AuthError("expired"), BLOCK], ids=["dead", "block"])
def test_stream_that_airs_during_a_long_outage_still_gets_time_for_its_captions(
    world: World,
    loop: Loop,
    refusal: AuthError,
    restarts: bool,
) -> None:
    """Nothing is fetched meanwhile, so nobody sees that it still can't be played."""
    clock = world.clock
    loop.put("live", waiting_since=_ago(days=6))
    world.errors["live"] = TranscriptUnplayable("live", "This live event will begin in 3 days.")
    loop.check()
    world.client.listing_fails_with = refusal
    if restarts:
        world.reported.save()
        world.restart()
        loop = type(loop)(world)
    for _ in range(4):
        clock.wait(hours=24)
        loop.check()
    world.client.listing_fails_with = None
    world.errors["live"] = TranscriptUnavailable("live")

    clock.wait(hours=1)
    loop.check()
    assert loop.waiting == ["live"]

    clock.wait(hours=72)
    loop.check()
    assert loop.waiting == []
    assert "Still no captions after 3 days" in world.app.bot.texts[-1]


# --- How often claude.ai is asked ----------------------------------------------------


def test_claude_is_asked_once_per_check_and_not_when_nothing_is_due(
    world: World,
    loop: Loop,
) -> None:
    loop.check()
    assert world.client.looks == 0

    loop.put("v1", "v2", "v3")
    loop.check()
    assert world.client.looks == 1

    loop.check()
    assert world.client.looks == 1


def test_video_too_recent_to_save_is_not_a_reason_to_ask(world: World, poller: PollerLoop) -> None:
    poller.put("new")
    [video] = poller.state.pending
    poller.state.pending = [replace(video, published="2999-01-01T00:00:00+00:00")]

    poller.check()

    assert world.client.looks == 0
    assert poller.state.pending != []


def test_claude_that_cannot_be_reached_does_not_stop_the_check(world: World, loop: Loop) -> None:
    """It may be back by the time the transcript is here."""
    loop.put("v")
    world.client.listing_fails_with = RequestException("timed out")

    loop.check()

    assert world.fetched == ["v"]
    assert world.client.saved == ["text of v"]


def test_claude_unreachable_right_after_a_restart_is_asked_once_and_nothing_is_fetched(
    world: World,
    loop: Loop,
) -> None:
    """There's no project list to go on with, and asking again would be a second request."""
    loop.put("v")
    world.client.has_projects = False
    world.client.listing_fails_with = RequestException("timed out")

    if isinstance(loop, PollerLoop):
        with pytest.raises(RequestException):  # _check() reports it
            loop.check()
    else:
        loop.check()  # it reports the videos itself, once they've waited long enough

    assert world.client.looks == 1
    assert world.fetched == []
    assert loop.waiting == ["v"]


# --- A block isn't a dead token ------------------------------------------------------


@pytest.mark.parametrize(("refusal", "reason", "said_after"), LISTING_REFUSALS)
def test_refused_project_list_fetches_nothing_and_does_not_blame_the_token(
    world: World,
    loop: Loop,
    refusal: AuthError,
    reason: str,
    said_after: timedelta,
) -> None:
    loop.put("v")
    world.client.listing_fails_with = refusal

    loop.check()
    assert len(world.app.bot.texts) == (0 if said_after else 1)
    world.clock.ahead += said_after
    for _ in range(3):
        loop.check()

    assert world.fetched == []
    assert loop.waiting == ["v"]
    [text] = world.app.bot.texts
    assert reason in text
    assert "token" not in text

    world.client.listing_fails_with = None
    loop.check()
    assert world.client.saved == ["text of v"]
    assert _accepted_messages(world) == []


@pytest.mark.parametrize("answer", [BLOCK, RequestException("timed out")], ids=["block", "down"])
def test_no_answer_from_claude_does_not_count_as_a_working_token(
    world: World,
    loop: Loop,
    answer: Exception,
) -> None:
    loop.put("v")
    world.client.token_is_dead = True
    loop.check()
    world.client.token_is_dead = False
    world.client.listing_fails_with = answer

    loop.check()

    assert _accepted_messages(world) == []
    assert world.fetched == []  # the token is still known to be dead
    assert loop.waiting == ["v"]


# --- When it works again -------------------------------------------------------------


def test_everything_is_saved_once_and_the_token_is_accepted_once(
    world: World,
    poller: PollerLoop,
    blocked_list: BlockedListLoop,
) -> None:
    loops = (QueueLoop(world), poller, blocked_list)
    for n, each in enumerate(loops):
        each.put(f"v{n}")
    world.client.token_is_dead = True
    for each in loops:
        each.check()
    world.client.token_is_dead = False

    for _ in range(2):
        for each in loops:
            each.check()

    assert sorted(world.client.saved) == ["text of v0", "text of v1", "text of v2"]
    assert [each.waiting for each in loops] == [[], [], []]
    assert len(_accepted_messages(world)) == 1


def test_second_dead_token_is_reported_even_if_nothing_was_waiting_in_between(
    world: World,
    loop: Loop,
) -> None:
    queue = QueueLoop(world)
    queue.put("v1")
    world.client.token_is_dead = True
    queue.check()
    world.client.token_is_dead = False
    loop.check()  # nothing of its own is due

    world.client.token_is_dead = True
    queue.check()

    assert len(_accepted_messages(world)) == 1
    assert len(_dead_token_messages(world)) == 2


@pytest.mark.parametrize("queue_first", [True, False], ids=["queue-first", "poller-first"])
def test_video_left_in_both_lists_by_the_previous_version_is_saved_once(
    world: World,
    poller: PollerLoop,
    queue_first: bool,
) -> None:
    queue = QueueLoop(world)
    queue.put("v")
    poller.put("v")

    for each in (queue, poller) if queue_first else (poller, queue):
        each.check()

    assert world.client.saved == ["text of v"]
    assert queue.waiting == poller.waiting == []


def test_poller_does_not_pay_for_a_video_that_the_queue_holds(
    world: World,
    poller: PollerLoop,
) -> None:
    QueueLoop(world).put("v")
    poller.put("v")

    poller.check()

    assert world.fetched == []
    assert poller.waiting == []
    assert QueueLoop(world).waiting == ["v"]


def test_refused_video_is_only_in_the_queue(world: World, poller: PollerLoop) -> None:
    poller.put("v")
    world.client.refuses_with = ForbiddenError("no")

    for _ in range(3):
        poller.check()

    assert world.fetched == ["v"]
    assert poller.waiting == []
    assert QueueLoop(world).waiting == ["v"]
    assert len(world.app.bot.sent) == 1


# --- What wakes the loops ------------------------------------------------------------


def _start(world: World, wake_ups: WakeUps) -> list[Coroutine[Any, Any, None]]:
    """The three loops from their entry points, with an hour between checks."""
    config = world.config
    config = replace(config, poller=replace(config.poller, auto_transcript_project="Proj"))
    bot_data = {
        "claude_client": world.client,
        "queue": world.queue,
        "queue_processor": world.processor,
        "pending_transcripts": BlockedListLoop(world).store,
        "reported_failures": world.reported,
        "wake_ups": wake_ups,
    }
    app = cast(BotApp, SimpleNamespace(bot=world.app.bot, bot_data=bot_data))
    runs: list[Callable[[BotApp, Config], Coroutine[Any, Any, None]]] = [
        run_queue_processor,
        run_pending_transcript_retrier,
        run_poller,
    ]
    return [run(app, config) for run in runs]


async def _until(done: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not done():  # noqa: ASYNC110 - any condition, so no event to wait for
            await asyncio.sleep(0.005)


async def _stop(tasks: list[asyncio.Task[None]]) -> None:
    for task in tasks:
        task.cancel()
    for task in tasks:
        with suppress(asyncio.CancelledError):
            await task


def test_new_token_wakes_the_two_loops_that_fetch(
    world: World,
    poller: PollerLoop,
    blocked_list: BlockedListLoop,
) -> None:
    poller.put("watched")
    poller.state.save()
    blocked_list.put("asked")
    world.client.token_is_dead = True

    async def scenario() -> None:
        wake_ups = WakeUps()
        tasks = [asyncio.create_task(loop) for loop in _start(world, wake_ups)]
        try:
            await _until(lambda: world.client.looks == 2)
            assert world.fetched == []
            world.client.token_is_dead = False
            wake_ups.wake_all()
            await _until(lambda: poller.waiting == blocked_list.waiting == [])
        finally:
            await _stop(tasks)

    asyncio.run(scenario())

    assert sorted(world.client.saved) == ["text of asked", "text of watched"]
    assert len(_dead_token_messages(world)) == len(_accepted_messages(world)) == 1


def test_token_that_arrives_during_a_check_causes_another_one(
    world: World,
    loop: Loop,
) -> None:
    loop.put("v")
    if isinstance(loop, PollerLoop):
        loop.state.save()
    wake_ups = WakeUps()
    look = world.client.fetch_projects

    async def scenario() -> None:
        running = asyncio.get_running_loop()
        arrived = threading.Event()

        def arrive() -> None:
            wake_ups.wake_all()
            arrived.set()

        def token_arrives_just_too_late() -> list[dict]:
            if world.client.looks == 0:
                world.client.looks += 1
                running.call_soon_threadsafe(arrive)
                assert arrived.wait(5)  # or the check could end before it arrives
                raise AuthError("expired")
            return look()

        world.client.fetch_projects = token_arrives_just_too_late
        tasks = [asyncio.create_task(run) for run in _start(world, wake_ups)]
        try:
            await _until(lambda: loop.waiting == [])
        finally:
            await _stop(tasks)

    asyncio.run(scenario())

    assert world.client.saved == ["text of v"]
