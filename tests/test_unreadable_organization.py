"""While claude.ai lists an organization that can't be read, the loops wait, and don't use the
next one (#177).

The three loops run for real with the real client, against the fake claude.ai of conftest.py. The
account has two organizations, and both would take an upload.
"""

import asyncio
from http import HTTPStatus
from typing import cast

import pytest

from knowledger.claude_client import ClaudeClient
from knowledger.reported import CheckProblem
from tests.conftest import (
    API,
    FIRST_ORG_UNREADABLE,
    ORG_ID,
    SECOND_ORG_ID,
    TWO_ORGS,
    FakeClaudeHttp,
    http_response,
)
from tests.test_one_bad_video import (
    BlockedListLoop,
    FakeClaudeClient,
    PollerLoop,
    QueueLoop,
    World,
)
from tests.test_one_bad_video import world as world  # fixtures

DEAD_TOKEN = http_response(
    HTTPStatus.FORBIDDEN,
    {"error": {"details": {"error_code": "account_session_invalid"}}},
)
NEW_TOKEN = "sk-ant-sid01-new-synthetic"
LOOPS = [PollerLoop, BlockedListLoop, QueueLoop]
type AnyLoop = PollerLoop | BlockedListLoop | QueueLoop


def _docs(org_id: str) -> str:
    return f"/organizations/{org_id}/projects/p/docs"


@pytest.fixture(autouse=True)
def _real_client(world: World, claude_http: FakeClaudeHttp) -> None:
    """One that knows no organization yet, as after a restart. A loop has to be made after
    this."""
    for org_id in (ORG_ID, SECOND_ORG_ID):
        projects = http_response(body=[{"uuid": "p", "name": "Proj"}])
        claude_http.reply("GET", f"/organizations/{org_id}/projects", projects)
        claude_http.reply("GET", _docs(org_id), http_response(body=[]))
        claude_http.reply("POST", _docs(org_id), http_response(HTTPStatus.CREATED, {}))
    claude_http.reply("GET", "/organizations", FIRST_ORG_UNREADABLE)
    world.client = _client("sk-ant-sid01-synthetic")


def _client(token: str) -> FakeClaudeClient:
    """A real client, where the harness has the type of its fake."""
    return cast(FakeClaudeClient, ClaudeClient(token))


def _check(loop: AnyLoop) -> None:
    """The poller's whole check, which is what sends its message."""
    if isinstance(loop, PollerLoop):
        asyncio.run(loop.poller._check())
    else:
        loop.check()


@pytest.mark.parametrize("make_loop", LOOPS)
def test_a_loop_waits_for_the_first_organization(
    world: World,
    claude_http: FakeClaudeHttp,
    make_loop: type[AnyLoop],
) -> None:
    loop = make_loop(world)
    loop.put("v")

    _check(loop)

    assert loop.waiting == ["v"]
    assert world.fetched == []
    assert {request.url for request in claude_http.sent} == {f"{API}/organizations"}

    claude_http.reply("GET", "/organizations", TWO_ORGS)
    _check(loop)

    assert loop.waiting == []
    assert claude_http.calls("POST") == [f"{API}{_docs(ORG_ID)}"]


def test_the_poller_says_at_once_that_it_could_not_check(world: World) -> None:
    poller = PollerLoop(world)
    poller.put("v")

    _check(poller)
    _check(poller)

    [text] = world.app.bot.texts
    assert "finish checking" in text


@pytest.mark.parametrize("make_loop", [BlockedListLoop, QueueLoop])
def test_a_long_wait_is_said_once(
    world: World,
    make_loop: type[BlockedListLoop | QueueLoop],
) -> None:
    make_loop(world).put("v1", "v2")
    _check(make_loop(world))
    assert world.app.bot.texts == []

    world.restart()
    world.clock.wait(hours=25)
    for _ in range(2):
        _check(make_loop(world))

    [text] = world.app.bot.texts
    assert "The upload to claude.ai keeps failing" in text
    assert "Title v1" in text and "Title v2" in text
    assert make_loop(world).waiting == ["v1", "v2"]


@pytest.mark.parametrize("restarts", [False, True], ids=["same-process", "restart"])
@pytest.mark.parametrize(
    ("make_loop", "problem"),
    [
        (PollerLoop, "finish checking"),
        (BlockedListLoop, "upload to claude.ai keeps failing"),
    ],
)
def test_a_new_token_does_not_hide_an_organization_that_cannot_be_read(
    world: World,
    claude_http: FakeClaudeHttp,
    make_loop: type[PollerLoop | BlockedListLoop],
    problem: str,
    restarts: bool,
) -> None:
    def next_check() -> None:
        if restarts:
            world.restart()
            world.client = _client(NEW_TOKEN)
        _check(make_loop(world))

    claude_http.reply("GET", "/organizations", DEAD_TOKEN)
    loop = make_loop(world)
    loop.put("v")
    _check(loop)
    [dead] = world.app.bot.texts
    assert "session token has expired" in dead

    claude_http.reply("GET", "/organizations", FIRST_ORG_UNREADABLE)
    cast(ClaudeClient, world.client).update_token(NEW_TOKEN)
    next_check()
    world.clock.wait(hours=25)
    next_check()
    next_check()

    [_, said] = world.app.bot.texts  # and no "Token accepted", because nothing can be saved
    assert problem in said
    assert world.fetched == []

    claude_http.reply("GET", "/organizations", TWO_ORGS)
    next_check()

    assert make_loop(world).waiting == []
    assert claude_http.calls("POST") == [f"{API}{_docs(ORG_ID)}"]
    assert not any("Token accepted" in text for text in world.app.bot.texts)


@pytest.mark.parametrize("make_loop", [PollerLoop, BlockedListLoop])
def test_with_nothing_waiting_a_replaced_token_is_no_failed_check(
    world: World,
    claude_http: FakeClaudeHttp,
    make_loop: type[PollerLoop | BlockedListLoop],
) -> None:
    world.reported.add_check_problem(CheckProblem.TOKEN_DEAD)

    _check(make_loop(world))

    assert claude_http.sent != []
    assert world.app.bot.texts == []
    assert not world.reported.has_check_problem(CheckProblem.TOKEN_DEAD)
