"""Contract test for the /update-token endpoint consumed by the browser extension at
https://github.com/guidodinello/knowledger-token-updater. The extension POSTs
{"secret": ..., "token": ...} and branches on status code — if this endpoint's request/
response shape drifts, that repo breaks silently with no signal here, so this test pins
the exact payload and status codes the extension relies on. The extension is updated in
lockstep when this contract changes — both repos are ours, so the endpoint gets the shape
it should have rather than one carrying compatibility shims.

Most tests stub ClaudeClient.check_token: the endpoint probes the live token before adopting
a posted one, and these tests must never reach the real claude.ai. The ones that need the
real probe answer it through the claude_http fixture."""

import asyncio
import json
import os
from http import HTTPStatus
from pathlib import Path
from typing import cast
from unittest import mock

import pytest
from aiohttp.test_utils import TestClient, TestServer
from telegram.ext import Application

from knowledger.claude_access import WakeUps
from knowledger.claude_client import ClaudeClient, TokenStatus
from knowledger.config import (
    ClaudeSettings,
    Config,
    LoggerConfig,
    TelegramSettings,
    TokenServerSettings,
    load_config,
)
from knowledger.http_server import build_aiohttp_app
from knowledger.pending_transcripts import PendingTranscriptStore
from knowledger.queue import Queue, QueueEntry
from knowledger.queue_processor import QueueProcessor
from knowledger.reported import ReportedFailures
from tests.conftest import (
    FIRST_ORG_UNREADABLE,
    ONE_ORG,
    ORG_ID,
    FakeClaudeHttp,
    SentRequest,
    http_response,
)


def _config(**token_server_overrides) -> Config:
    return Config(
        logger=LoggerConfig(),
        telegram=TelegramSettings(bot_token="x", allowed_user_ids=frozenset({1})),
        claude=ClaudeSettings(session_token="x"),
        token_server=TokenServerSettings(port=8080, secret="s3cr3t", **token_server_overrides),
    )


# Kept before _stub_token_check replaces it, for the tests that need the real probe.
_REAL_CHECK_TOKEN = ClaudeClient.check_token


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def send_message(self, chat_id: int, text: str, **_options: object) -> None:
        self.sent.append(text)


class FakeTelegramApp:
    """Records what the queue drain that follows an adopted token tells the user. Closing
    the test server waits for that drain."""

    def __init__(self) -> None:
        self.bot = FakeBot()


async def _post(
    config: Config,
    payload: dict,
    client: ClaudeClient | None = None,
    telegram_app: FakeTelegramApp | None = None,
    wake_ups: WakeUps | None = None,
) -> tuple[int, dict]:
    client = client if client is not None else ClaudeClient("initial-token")
    processor = QueueProcessor(
        Queue(),
        ReportedFailures(config.storage.reported_file),
        PendingTranscriptStore(path=config.storage.pending_transcripts_file),
    )
    telegram_app = telegram_app if telegram_app is not None else FakeTelegramApp()
    app = build_aiohttp_app(
        client,
        processor,
        cast(Application, telegram_app),
        config,
        wake_ups or WakeUps(),
    )
    server = TestServer(app)
    async with (
        TestClient(server) as test_client,
        test_client.post("/update-token", json=payload) as resp,
    ):
        return resp.status, await resp.json()


@pytest.fixture(autouse=True)
def _files_in_a_temporary_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Queue() and the default DATA_DIR mean the current folder, which is where a bot run
    locally keeps its real files."""
    monkeypatch.chdir(tmp_path)


@pytest.fixture(autouse=True)
def _stub_token_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """Default to INVALID — i.e. the bot's token is dead, so a posted one gets adopted.
    That's the pre-existing behaviour the extension was written against; tests that care
    about the live-token gate override this explicitly."""
    monkeypatch.setattr(ClaudeClient, "check_token", lambda self: TokenStatus.INVALID)


def test_missing_secret_is_forbidden() -> None:
    status, body = asyncio.run(_post(_config(), {"token": "abc"}))
    assert status == 403
    assert body == {"error": "forbidden"}


def test_wrong_secret_is_forbidden() -> None:
    status, _ = asyncio.run(_post(_config(), {"secret": "wrong", "token": "abc"}))
    assert status == 403


def test_empty_token_is_rejected() -> None:
    status, body = asyncio.run(_post(_config(), {"secret": "s3cr3t", "token": "  "}))
    assert status == 400
    assert body == {"error": "'token' must be a non-empty string"}


def test_valid_secret_and_token_updates(claude_http: FakeClaudeHttp) -> None:
    client = ClaudeClient("initial-token")

    status, body = asyncio.run(
        _post(_config(), {"secret": "s3cr3t", "token": "new-token"}, client),
    )

    assert status == 200
    assert body == {"outcome": "adopted"}
    assert claude_http.token_used_by(client) == "new-token"


def _leave_a_video_waiting(claude_http: FakeClaudeHttp) -> None:
    Queue().enqueue(
        QueueEntry(
            project_id="p1",
            video_id="v1",
            file_name="Youtube - Ch - Waiting",
            transcript="the transcript",
            chat_id=1,
            video_title="Waiting",
            queued_at="2026-01-01T00:00:00+00:00",
            channel_name="Ch",
        ),
    )
    docs = f"/organizations/{ORG_ID}/projects/p1/docs"
    claude_http.reply("GET", docs, http_response(body=[]))
    claude_http.reply("POST", docs, http_response(HTTPStatus.CREATED, {}))


def _uploads(claude_http: FakeClaudeHttp) -> list[SentRequest]:
    return [request for request in claude_http.sent if request.method == "POST"]


def test_an_adopted_token_uploads_what_was_waiting(claude_http: FakeClaudeHttp) -> None:
    _leave_a_video_waiting(claude_http)
    telegram_app = FakeTelegramApp()

    asyncio.run(
        _post(_config(), {"secret": "s3cr3t", "token": "new-token"}, telegram_app=telegram_app),
    )

    [upload] = _uploads(claude_http)
    assert upload.token == "new-token"
    assert json.loads(upload.body or "")["file_name"] == "Youtube - Ch - Waiting"
    [message] = telegram_app.bot.sent
    assert "Saved" in message


def _woken(wake_ups: WakeUps) -> tuple[bool, bool]:
    return wake_ups.poller.is_set(), wake_ups.blocked_list.is_set()


def test_only_an_adopted_token_wakes_the_loops_that_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {"secret": "s3cr3t", "token": "new-token"}
    wake_ups = WakeUps()
    monkeypatch.setattr(ClaudeClient, "check_token", lambda self: TokenStatus.VALID)
    asyncio.run(_post(_config(), payload, wake_ups=wake_ups))
    assert _woken(wake_ups) == (False, False)

    monkeypatch.setattr(ClaudeClient, "check_token", lambda self: TokenStatus.INVALID)
    asyncio.run(_post(_config(), payload, wake_ups=wake_ups))
    assert _woken(wake_ups) == (True, True)


def test_live_token_is_not_replaced(
    monkeypatch: pytest.MonkeyPatch,
    claude_http: FakeClaudeHttp,
) -> None:
    """The whole point of the dedicated-session setup: logging into Claude anywhere must
    not clobber a token that still works with a browser cookie that dies on logout."""
    monkeypatch.setattr(ClaudeClient, "check_token", lambda self: TokenStatus.VALID)
    client = ClaudeClient("dedicated-token")

    status, body = asyncio.run(
        _post(_config(), {"secret": "s3cr3t", "token": "browser-token"}, client),
    )

    assert status == 200
    assert body == {"outcome": "ignored", "reason": "current token still valid"}
    assert claude_http.token_used_by(client) == "dedicated-token"


def test_unverifiable_token_is_not_replaced(
    monkeypatch: pytest.MonkeyPatch,
    claude_http: FakeClaudeHttp,
) -> None:
    """Fail closed: Claude being unreachable is not evidence the current token is dead."""
    monkeypatch.setattr(ClaudeClient, "check_token", lambda self: TokenStatus.UNKNOWN)
    client = ClaudeClient("dedicated-token")

    status, body = asyncio.run(
        _post(_config(), {"secret": "s3cr3t", "token": "browser-token"}, client),
    )

    assert status == 503
    assert body == {"error": "could not verify current token"}
    assert claude_http.token_used_by(client) == "dedicated-token"


def test_a_token_claude_calls_invalid_is_replaced(
    monkeypatch: pytest.MonkeyPatch,
    claude_http: FakeClaudeHttp,
) -> None:
    """The real answer to a dead session is a 403, not a 401. If it stopped counting as
    dead, the extension could never bring the bot back."""
    monkeypatch.setattr(ClaudeClient, "check_token", _REAL_CHECK_TOKEN)
    dead = {"error": {"details": {"error_code": "account_session_invalid"}}}
    claude_http.reply("GET", "/organizations", http_response(HTTPStatus.FORBIDDEN, dead))
    client = ClaudeClient("dead-token")

    status, body = asyncio.run(
        _post(_config(), {"secret": "s3cr3t", "token": "browser-token"}, client),
    )

    assert status == 200
    assert body == {"outcome": "adopted"}
    claude_http.reply("GET", "/organizations", ONE_ORG)
    assert claude_http.token_used_by(client) == "browser-token"


def test_a_cloudflare_block_does_not_replace_the_token(
    monkeypatch: pytest.MonkeyPatch,
    claude_http: FakeClaudeHttp,
) -> None:
    """A block never reached claude.ai, so it's no evidence that the token is dead. The
    extension only reads `outcome: adopted` as success, so the answer must not carry one."""
    monkeypatch.setattr(ClaudeClient, "check_token", _REAL_CHECK_TOKEN)
    challenge = http_response(HTTPStatus.FORBIDDEN, "<title>Just a moment...</title>")
    claude_http.reply("GET", "/organizations", challenge)
    client = ClaudeClient("dedicated-token")

    status, body = asyncio.run(
        _post(_config(), {"secret": "s3cr3t", "token": "browser-token"}, client),
    )

    assert status == 503
    assert body == {"error": "could not verify current token"}
    claude_http.reply("GET", "/organizations", ONE_ORG)
    assert claude_http.token_used_by(client) == "dedicated-token"


def test_an_organization_that_is_not_an_object_does_not_replace_the_token(
    monkeypatch: pytest.MonkeyPatch,
    claude_http: FakeClaudeHttp,
) -> None:
    """An answer that can't be read says nothing about the bot's own token."""
    monkeypatch.setattr(ClaudeClient, "check_token", _REAL_CHECK_TOKEN)
    claude_http.reply("GET", "/organizations", http_response(body=["not an object"]))
    client = ClaudeClient("dedicated-token")

    status, body = asyncio.run(
        _post(_config(), {"secret": "s3cr3t", "token": "browser-token"}, client),
    )

    assert status == 503
    assert body == {"error": "could not verify current token"}
    claude_http.reply("GET", "/organizations", ONE_ORG)
    assert claude_http.token_used_by(client) == "dedicated-token"


def test_force_replaces_a_live_token(
    monkeypatch: pytest.MonkeyPatch,
    claude_http: FakeClaudeHttp,
) -> None:
    """The manual escape hatch — without it, a working-but-unwanted token could never be
    rotated by hand."""
    monkeypatch.setattr(ClaudeClient, "check_token", lambda self: TokenStatus.VALID)
    client = ClaudeClient("dedicated-token")

    status, body = asyncio.run(
        _post(_config(), {"secret": "s3cr3t", "token": "chosen-token", "force": True}, client),
    )

    assert status == 200
    assert body == {"outcome": "adopted"}
    assert claude_http.token_used_by(client) == "chosen-token"


def test_live_token_short_circuits_before_org_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ordering matters: a token we've already decided not to adopt must never be forwarded
    to Claude just to identify which account it belongs to."""
    monkeypatch.setattr(ClaudeClient, "check_token", lambda self: TokenStatus.VALID)
    calls: list[str] = []
    monkeypatch.setattr(
        "knowledger.http_server.get_org_id_for_token",
        lambda token: calls.append(token) or "some-other-org",
    )

    status, body = asyncio.run(
        _post(
            _config(personal_org_id="personal-org"),
            {"secret": "s3cr3t", "token": "work-account-token"},
        ),
    )

    assert status == 200
    assert body["outcome"] == "ignored"
    assert calls == []


def test_force_does_not_skip_the_secret_check(
    monkeypatch: pytest.MonkeyPatch,
    claude_http: FakeClaudeHttp,
) -> None:
    monkeypatch.setattr(ClaudeClient, "check_token", lambda self: TokenStatus.VALID)
    client = ClaudeClient("dedicated-token")

    status, _ = asyncio.run(
        _post(_config(), {"secret": "wrong", "token": "attacker-token", "force": True}, client),
    )

    assert status == 403
    assert claude_http.token_used_by(client) == "dedicated-token"


ANOTHER_ORG = http_response(body=[{"uuid": "someone-elses-org", "capabilities": ["chat"]}])


@pytest.fixture
def one_account_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    """The config as the bot reads it, with PERSONAL_ORG_ID naming the fake claude.ai's org."""
    monkeypatch.setattr("knowledger.config.load_dotenv", lambda **_options: None)
    env = {
        "TELEGRAM_BOT_TOKEN": "123:made-up",
        "CLAUDE_SESSION_TOKEN": "initial-token",
        "ALLOWED_USER_IDS": "1",
        "DATA_DIR": str(tmp_path),
        "TOKEN_SERVER_PORT": "8080",
        "TOKEN_UPDATE_SECRET": "s3cr3t",
        "PERSONAL_ORG_ID": ORG_ID,
    }
    with mock.patch.dict(os.environ, env, clear=True):
        return load_config()


def _client_with_a_saved_token(tmp_path: Path) -> tuple[ClaudeClient, Path]:
    saved = tmp_path / "session_token.json"
    saved.write_text(json.dumps({"token": "initial-token"}))
    return ClaudeClient("initial-token", persist_path=saved), saved


@pytest.mark.parametrize("force", [False, True], ids=["plain", "forced"])
def test_another_accounts_token_is_refused_and_changes_nothing(
    one_account_config: Config,
    claude_http: FakeClaudeHttp,
    tmp_path: Path,
    force: bool,
) -> None:
    _leave_a_video_waiting(claude_http)
    # The posted token's account first. The bot's own from then on, so that a token taken by
    # mistake would get as far as uploading.
    claude_http.reply("GET", "/organizations", ANOTHER_ORG, ONE_ORG)
    client, saved = _client_with_a_saved_token(tmp_path)
    before = saved.read_bytes()

    status, body = asyncio.run(
        _post(
            one_account_config,
            {"secret": "s3cr3t", "token": "other-token", "force": force},
            client,
        ),
    )

    assert status == HTTPStatus.FORBIDDEN
    assert body == {"error": "token belongs to wrong account"}
    assert [request.token for request in claude_http.sent] == ["other-token"]
    assert saved.read_bytes() == before
    assert claude_http.token_used_by(client) == "initial-token"


def test_a_token_is_not_adopted_while_an_organization_cannot_be_read(
    one_account_config: Config,
    claude_http: FakeClaudeHttp,
    tmp_path: Path,
) -> None:
    """There's no telling whose token it is, so the next login has to post it again."""
    claude_http.reply("GET", "/organizations", FIRST_ORG_UNREADABLE)
    client, saved = _client_with_a_saved_token(tmp_path)
    before = saved.read_bytes()

    status, body = asyncio.run(
        _post(one_account_config, {"secret": "s3cr3t", "token": "new-token"}, client),
    )

    assert status == HTTPStatus.INTERNAL_SERVER_ERROR
    assert body == {"error": "validation failed"}
    assert saved.read_bytes() == before


def test_the_configured_accounts_token_is_adopted(
    one_account_config: Config,
    claude_http: FakeClaudeHttp,
    tmp_path: Path,
) -> None:
    client, saved = _client_with_a_saved_token(tmp_path)

    status, body = asyncio.run(
        _post(one_account_config, {"secret": "s3cr3t", "token": "new-token"}, client),
    )

    assert status == HTTPStatus.OK
    assert body == {"outcome": "adopted"}
    assert json.loads(saved.read_text()) == {"token": "new-token"}
    assert claude_http.token_used_by(client) == "new-token"


def test_a_token_that_cannot_be_saved_is_not_used(
    claude_http: FakeClaudeHttp,
    tmp_path: Path,
) -> None:
    _leave_a_video_waiting(claude_http)
    in_the_way = tmp_path / "session_token.json"
    in_the_way.mkdir()  # nothing can be written over a folder, not even by root
    client = ClaudeClient("initial-token", persist_path=in_the_way)

    status, body = asyncio.run(
        _post(_config(), {"secret": "s3cr3t", "token": "new-token"}, client),
    )

    assert status == HTTPStatus.INTERNAL_SERVER_ERROR
    assert body == {"error": "failed to persist token"}
    assert _uploads(claude_http) == []
    assert claude_http.token_used_by(client) == "initial-token"
