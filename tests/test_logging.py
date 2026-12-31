"""The bot's logging, seen from outside its real startup path.

pytest runs the tests. `python -m tests.test_logging` is the process they observe: the real
`main()` and token server, with Telegram and claude.ai faked. It has to be a separate
process because redaction changes the handlers pytest installs for good, and because what
Python prints to stderr on its own is part of what is under test.
"""

import asyncio
import os
import signal
import socket
import subprocess
import sys
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path
from unittest import mock

import httpx
import pytest
from curl_cffi.requests import Session
from logger import get_logger

import main
from knowledger import config as bot_config

ROOT = Path(__file__).resolve().parents[1]


def _session_token(secret: str) -> str:
    # Joined on purpose: a made-up token written whole would trip secret scanners.
    return "-".join(("sk", "ant", "sid01", secret))  # noqa: FLY002


# All made up, and assembled so that secret scanners don't flag the source.
BOT_SECRET = "x" * 35
BOT_TOKEN = f"123456789:{BOT_SECRET}"  # the only one the fake Telegram accepts
REJECTED_SECRET = "w" * 35
REJECTED_TOKEN = f"987654321:{REJECTED_SECRET}"
STARTUP_SESSION_SECRET = "y" * 40
SENT_SESSION_SECRET = "z" * 40  # posted to the token server, unknown at startup
UPDATE_SECRET = "made.up+update.secret"  # regex metacharacters, on purpose
PROXY_PASSWORD = "made/up=proxy"  # percent-encoded inside the URL
PROXY_URL_PASSWORD = "made%2Fup%3Dproxy"
PROXY_URL = f"http://someone:{PROXY_URL_PASSWORD}@proxy.example:10001"
SECRETS = (
    BOT_SECRET,
    REJECTED_SECRET,
    STARTUP_SESSION_SECRET,
    SENT_SESSION_SECRET,
    UPDATE_SECRET,
    PROXY_PASSWORD,
    PROXY_URL_PASSWORD,
)


# --- The observed process ------------------------------------------------------------------

_polled = asyncio.Event()
_get_updates_calls = 0


async def _fake_telegram(_transport: object, request: httpx.Request) -> httpx.Response:
    global _get_updates_calls
    if f"/bot{BOT_TOKEN}/" not in request.url.path:
        status = HTTPStatus.UNAUTHORIZED
        error = {"ok": False, "error_code": status, "description": status.phrase}
        return httpx.Response(status, json=error)

    result: object = True
    match request.url.path.rsplit("/", 1)[-1]:
        case "getMe":
            result = {"id": 1, "is_bot": True, "first_name": "Fake", "username": "fake_bot"}
        case "getUpdates":
            _get_updates_calls += 1
            # By the second call, httpx has logged the first one.
            if _get_updates_calls > 1:
                _polled.set()
            await asyncio.sleep(0.05)
            result = []
        case "sendMessage":
            result = {"message_id": 1, "date": 0, "chat": {"id": 1, "type": "private"}}
        case _:
            pass
    return httpx.Response(HTTPStatus.OK, json={"ok": True, "result": result})


def _post(path: str, *headers: str, body: str = "") -> bytes:
    lines = [f"POST {path} HTTP/1.1", "Host: localhost", "Connection: close", *headers]
    return ("\r\n".join(lines) + f"\r\n\r\n{body}").encode()


async def _send_to_token_server(request: bytes) -> None:
    """Send raw bytes to the bot's real token server and wait for it to hang up."""
    port = int(os.environ["TOKEN_SERVER_PORT"])
    async with asyncio.timeout(10):
        while True:
            try:
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                break
            except ConnectionRefusedError:
                await asyncio.sleep(0.01)
        writer.write(request)
        await writer.drain()
        await reader.read()
        writer.close()
        await writer.wait_closed()


async def _scenario(app, _config) -> None:
    """Takes the place of the pending-transcript retrier.

    With a rejected token, startup fails and cancels this while it waits."""
    async with asyncio.timeout(30):
        await _polled.wait()
        while not app.running:  # noqa: ASYNC110 - a flag, with no event to wait for
            await asyncio.sleep(0.01)

    logger = get_logger("fake_bot")
    await app.bot.send_message(chat_id=1, text="hi")
    logger.info("token: %s", BOT_TOKEN)
    try:
        raise RuntimeError(f"failed with {BOT_TOKEN}")
    except RuntimeError:
        logger.exception("Request failed")

    logger.info("proxy url: %s", PROXY_URL)
    logger.info("proxy password: %s", PROXY_PASSWORD)

    session = _session_token(SENT_SESSION_SECRET)
    empty = "Content-Length: 0"
    await _send_to_token_server(_post(f"/update-token?token={session}", empty))
    referer = f"Referer: https://claude.example/referer-case?key={session}"
    await _send_to_token_server(_post("/update-token", referer, empty))
    # A bad chunk size: aiohttp logs the offending line.
    chunk = f'ZZ{{"secret":"{UPDATE_SECRET}","token":"{session}"}}\r\n'
    await _send_to_token_server(_post("/update-token", "Transfer-Encoding: chunked", body=chunk))

    logger.info("%d", BOT_TOKEN)  # bad arguments
    os.kill(os.getpid(), signal.SIGTERM)


def _no_network(*_args: object, **_kwargs: object) -> None:
    raise OSError("tests must not reach the network")


def _run_faked_bot() -> None:
    with (
        # IP literals, all the token server needs, are not resolved.
        mock.patch.object(socket, "getaddrinfo", _no_network),
        mock.patch.object(Session, "request", _no_network),  # libcurl does its own DNS
        mock.patch.object(httpx.AsyncHTTPTransport, "handle_async_request", _fake_telegram),
        # A local .env must not replace the fake values.
        mock.patch.object(bot_config, "load_dotenv", lambda **_kwargs: False),
        mock.patch.object(main, "run_pending_transcript_retrier", _scenario),
    ):
        main.main()


# --- The tests -----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Run:
    returncode: int
    stdout: str
    stderr: str
    log_file: str


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _run_bot(tmp_path: Path, bot_token: str, **env: str) -> Run:
    log_file = Path(env.get("LOG_FILE", tmp_path / "logs" / "knowledger.log"))
    process = subprocess.run(
        [sys.executable, "-m", "tests.test_logging"],
        cwd=ROOT,
        env={
            "TELEGRAM_BOT_TOKEN": bot_token,
            "CLAUDE_SESSION_TOKEN": _session_token(STARTUP_SESSION_SECRET),
            "ALLOWED_USER_IDS": "1",
            "DATA_DIR": str(tmp_path),
            "HOME": str(tmp_path),
            "PYTHONUTF8": "1",
            **env,
        },
        capture_output=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )
    return Run(
        process.returncode,
        process.stdout,
        process.stderr,
        log_file.read_text(encoding="utf-8") if log_file.exists() else "",
    )


def _assert_no_secrets(run: Run) -> None:
    for output in (run.stdout, run.stderr, run.log_file):
        for secret in SECRETS:
            assert secret not in output


def _normal_run(data_dir: Path) -> Run:
    return _run_bot(
        data_dir,
        BOT_TOKEN,
        TOKEN_SERVER_PORT=str(_free_port()),
        TOKEN_UPDATE_SECRET=UPDATE_SECRET,
        YOUTUBE_PROXY_URL=PROXY_URL,
    )


@pytest.fixture(scope="module")
def normal_run(tmp_path_factory: pytest.TempPathFactory) -> Run:
    return _normal_run(tmp_path_factory.mktemp("normal"))


def test_bot_runs_and_stops_cleanly(normal_run: Run) -> None:
    assert normal_run.returncode == 0, normal_run.stderr


@pytest.mark.parametrize(
    "redacted_text",
    [
        "/bot<redacted>/sendMessage",
        "token: <redacted>",
        "RuntimeError: failed with <redacted>",
        "proxy url: <redacted>",
        "proxy password: <redacted>",
        '"POST /update-token?token=<redacted> HTTP/1.1"',
        'referer-case?key=<redacted>"',
        'ZZ{"secret":"<redacted>","token":"<redacted>"}',
    ],
    ids=[
        "request-url",
        "message",
        "traceback",
        "proxy-url",
        "proxy-password",
        "query-string",
        "referer",
        "malformed-body",
    ],
)
def test_line_is_logged_redacted(normal_run: Run, redacted_text: str) -> None:
    assert redacted_text in normal_run.stdout
    assert redacted_text in normal_run.log_file


def test_no_secret_reaches_any_output(normal_run: Run) -> None:
    _assert_no_secrets(normal_run)


def test_log_call_with_bad_arguments_drops_the_line(normal_run: Run) -> None:
    assert "logger: dropped a line after TypeError: INFO fake_bot" in normal_run.stderr


def test_polling_requests_are_not_logged(normal_run: Run) -> None:
    for output in (normal_run.stdout, normal_run.log_file):
        assert "/getMe" in output  # request lines are logged at all
        assert "getUpdates" not in output


def test_shutdown_is_in_the_log_file(normal_run: Run) -> None:
    assert "Shutdown signal received" in normal_run.log_file


def test_next_run_adds_to_the_same_log_file(tmp_path: Path) -> None:
    _normal_run(tmp_path)
    second = _normal_run(tmp_path)

    assert second.log_file.count("Starting knowledger bot") == 2
    assert [path.name for path in (tmp_path / "logs").iterdir()] == ["knowledger.log"]


def test_bot_runs_without_a_log_file_if_it_cannot_write_one(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(mode=0o555)

    run = _normal_run(data_dir)

    assert run.returncode == 0, run.stderr
    assert "Can't write the log file" in run.stdout
    assert "Shutdown signal received" in run.stdout


def test_rejected_token_does_not_reach_the_uncaught_traceback(tmp_path: Path) -> None:
    run = _run_bot(tmp_path, REJECTED_TOKEN, LOG_FILE=str(tmp_path / "elsewhere.log"))

    assert run.returncode == 1
    _assert_no_secrets(run)
    for output in (run.stdout, run.log_file):
        assert "Uncaught exception" in output
        assert "InvalidToken: The token `<redacted>` was rejected by the server." in output


if __name__ == "__main__":
    _run_faked_bot()
