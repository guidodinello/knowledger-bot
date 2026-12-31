"""No test reaches the internet, even if the code under test swallows the error (#158).

A made-up suite runs in its own pytest process, which gets the guard the way every test does:
from `tests/conftest.py`. It only aims at an address reserved for documentation and at names
under `.invalid`, so nothing real is contacted even with the guard broken."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from defusedxml import ElementTree

REPO = Path(__file__).parent.parent

MADE_UP_SUITE = """
import asyncio
import socket
import threading
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from curl_cffi import requests

OUTSIDE = "192.0.2.1"
URL = f"http://{OUTSIDE}/"


def swallowed(call):
    with suppress(Exception):
        call()


def use_a_socket():
    socket.create_connection((OUTSIDE, 80), timeout=1).close()


def use_curl():
    requests.get(URL, timeout=1)


def test_socket_in_the_body():
    swallowed(use_a_socket)


def test_name_lookup():
    swallowed(lambda: socket.getaddrinfo("made-up.invalid", 443))


def test_socket_in_a_worker_thread():
    worker = threading.Thread(target=swallowed, args=(use_a_socket,))
    worker.start()
    worker.join()


# connect(), sendto() and sendmsg() on an address look no name up first, unlike
# create_connection() above, so nothing but their own check can stop them.
def on_a_raw_socket(kind, send):
    with socket.socket(socket.AF_INET, kind) as sock:
        sock.settimeout(1)
        send(sock)


def test_raw_connect():
    swallowed(lambda: on_a_raw_socket(socket.SOCK_STREAM, lambda s: s.connect((OUTSIDE, 80))))


def test_raw_sendto():
    swallowed(lambda: on_a_raw_socket(socket.SOCK_DGRAM, lambda s: s.sendto(b"x", (OUTSIDE, 9))))


def test_raw_sendmsg():
    def send(sock):
        sock.sendmsg([b"x"], [], 0, (OUTSIDE, 9))

    swallowed(lambda: on_a_raw_socket(socket.SOCK_DGRAM, send))


def test_curl_in_the_body():
    swallowed(use_curl)


def test_curl_streamed():
    with requests.Session() as session:
        swallowed(lambda: session.get(URL, stream=True, timeout=1))


def test_curl_async():
    async def get():
        async with requests.AsyncSession() as session:
            await session.get(URL, timeout=1)

    swallowed(lambda: asyncio.run(get()))


@pytest.fixture
def socket_at_cleanup():
    yield
    swallowed(use_a_socket)


@pytest.fixture
def curl_at_cleanup():
    yield
    swallowed(use_curl)


def test_socket_in_cleanup(socket_at_cleanup):
    pass


def test_curl_in_cleanup(curl_at_cleanup):
    pass


class Hello(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"hello")

    def log_message(self, *args):
        pass


@pytest.fixture
def port():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Hello)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    yield server.server_port
    server.shutdown()
    server.server_close()
    thread.join()


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_local_socket(port, host):
    socket.create_connection((host, port), timeout=5).close()


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost"])
def test_local_curl(port, host):
    assert requests.get(f"http://{host}:{port}/", timeout=5).text == "hello"
"""

BLOCKED_IN_THE_BODY = (
    "test_socket_in_the_body",
    "test_name_lookup",
    "test_socket_in_a_worker_thread",
    "test_curl_in_the_body",
    "test_curl_streamed",
    "test_curl_async",
)
RAW_SENDS = {
    "test_raw_connect": "socket.connect to ('192.0.2.1', 80)",
    "test_raw_sendto": "socket.sendto to ('192.0.2.1', 9)",
    "test_raw_sendmsg": "socket.sendmsg to ('192.0.2.1', 9)",
}
BLOCKED_IN_CLEANUP = ("test_socket_in_cleanup", "test_curl_in_cleanup")
ALLOWED = (
    "test_local_socket[127.0.0.1]",
    "test_local_socket[localhost]",
    "test_local_curl[127.0.0.1]",
    "test_local_curl[localhost]",
)


@pytest.fixture(scope="module")
def results(tmp_path_factory: pytest.TempPathFactory) -> dict[str, list[tuple[str, str]]]:
    """What went wrong in each made-up test: `failure` is its body, `error` is around it."""
    folder = tmp_path_factory.mktemp("made_up")
    (folder / "test_made_up.py").write_text(MADE_UP_SUITE)
    report = folder / "report.xml"
    # A proxy from the developer's shell would take the local requests elsewhere.
    env = {
        name: value
        for name, value in os.environ.items()
        if not name.lower().endswith("_proxy") and name != "PYTEST_ADDOPTS"
    }
    run = subprocess.run(
        [sys.executable, "-m", "pytest", str(folder), f"--rootdir={folder}"]
        + ["-p", "tests.conftest", "-p", "no:cacheprovider", f"--junitxml={report}"],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert report.exists(), run.stdout + run.stderr
    return {
        case.attrib["name"]: [
            (problem.tag, problem.get("message", ""))
            for problem in case
            if problem.tag in ("failure", "error")
        ]
        for case in ElementTree.parse(report).iter("testcase")
    }


@pytest.mark.parametrize("name", BLOCKED_IN_THE_BODY)
def test_reaching_out_fails_the_test(results: dict[str, list[tuple[str, str]]], name: str) -> None:
    [(kind, message)] = results[name]
    assert kind == "failure"
    assert "tried to reach the internet" in message


@pytest.mark.parametrize(("name", "blocked"), RAW_SENDS.items())
def test_a_raw_send_is_blocked_by_its_own_check(
    results: dict[str, list[tuple[str, str]]],
    name: str,
    blocked: str,
) -> None:
    [(kind, message)] = results[name]
    assert kind == "failure"
    assert blocked in message


@pytest.mark.parametrize("name", BLOCKED_IN_CLEANUP)
def test_reaching_out_in_cleanup_fails_the_test(
    results: dict[str, list[tuple[str, str]]],
    name: str,
) -> None:
    [(kind, message)] = results[name]
    assert kind == "error"
    # A block that leaked into the next test's setup is an error too.
    assert message.startswith("failed on teardown")
    assert "tried to reach the internet" in message


@pytest.mark.parametrize("name", ALLOWED)
def test_this_machine_stays_reachable(
    results: dict[str, list[tuple[str, str]]],
    name: str,
) -> None:
    assert results[name] == []
