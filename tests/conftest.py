"""No internet for any test, and a fake claude.ai at the HTTP boundary for those that ask.

The fake, `claude_http`, replaces `curl_cffi.requests.Session.request`, which every curl_cffi
call goes through, so the claude-client package runs for real and nothing here depends on its
internals."""

import ipaddress
import json
import socket
import sys
from collections.abc import Callable, Generator, Mapping
from dataclasses import dataclass, field
from http import HTTPStatus
from itertools import count
from typing import Any, NoReturn
from urllib.parse import urlsplit

import pytest
from curl_cffi import Curl, CurlOpt
from curl_cffi.requests import Headers, Response, Session

from knowledger.claude_client import ClaudeClient

# --- No test reaches the internet (#158) -------------------------------------------------
#
# Python's sockets and curl_cffi are watched separately: libcurl opens its own connections,
# which Python never sees. A blocked attempt raises and is also recorded, so the test fails
# even if the code under test swallows the error. Bots that tests start as separate processes
# don't load this file, so they aren't covered.

_SOCKET_SENDS = frozenset({"socket.connect", "socket.sendto", "socket.sendmsg"})
_NAME_LOOKUPS = frozenset({"socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"})
_GUARDED_EVENTS = _SOCKET_SENDS | _NAME_LOOKUPS

# What has been blocked and not reported yet.
_blocked: list[str] = []


class InternetBlockedError(Exception):
    """Not an OSError, so that nothing retries it as a network blip."""


def _is_local(host: object) -> bool:
    if isinstance(host, bytes):
        host = host.decode(errors="replace")
    if host is None or host == "":  # this machine, to getaddrinfo() and bind()
        return True
    if not isinstance(host, str):
        return False
    if host.lower() == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host.partition("%")[0])
    except ValueError:
        return False
    return address.is_loopback or address.is_unspecified


def _block(destination: str) -> NoReturn:
    _blocked.append(destination)
    raise InternetBlockedError(f"Tests can't reach the internet: {destination}")


def _guard_socket(event: str, args: tuple[Any, ...]) -> None:
    # Runs on every audit event of the process, so leave early.
    if event not in _GUARDED_EVENTS:
        return
    if event in _NAME_LOOKUPS:
        if not _is_local(args[0]):
            _block(f"name lookup of {args[0]!r}")
        return
    sock, address = args
    # No address: sendmsg() on a socket that connect() already checked.
    if address is None or sock.family == socket.AF_UNIX:
        return
    if not _is_local(address[0]):
        _block(f"{event} to {address!r}")


_real_setopt = Curl.setopt


def _guarded_setopt(self: Curl, option: CurlOpt, value: Any) -> int:
    if option == CurlOpt.URL:
        url = value.decode() if isinstance(value, bytes) else value
        host = urlsplit(url if "://" in url else f"//{url}").hostname
        if host is None or not _is_local(host):
            _block(f"curl_cffi to {url}")
    return _real_setopt(self, option, value)


# Once per process, and for as long as it lasts: an audit hook can't be removed.
sys.addaudithook(_guard_socket)
Curl.setopt = _guarded_setopt


def _fail_if_blocked() -> Generator[None, object, object]:
    try:
        return (yield)
    finally:
        if _blocked:
            destinations = "; ".join(dict.fromkeys(_blocked))
            _blocked.clear()
            pytest.fail(f"The test tried to reach the internet: {destinations}", pytrace=False)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_setup() -> Generator[None, object, object]:
    return (yield from _fail_if_blocked())


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_call() -> Generator[None, object, object]:
    return (yield from _fail_if_blocked())


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown() -> Generator[None, object, object]:
    """Outermost, so it looks after every fixture has cleaned up."""
    return (yield from _fail_if_blocked())


# --- A fake claude.ai ------------------------------------------------------------------------

API = "https://claude.ai/api"
ORG_ID = "org-1"


def http_response(
    status: int = HTTPStatus.OK,
    body: object = None,
    headers: Mapping[str, str] | None = None,
) -> Response:
    """A real curl_cffi response. A `str` body is sent as HTML, anything else as JSON.

    claude.ai sits behind Cloudflare, so `server: cloudflare` is on every answer by default."""
    is_html = isinstance(body, str)
    response = Response()
    response.status_code = status
    response.reason = HTTPStatus(status).phrase
    # curl_cffi fills this in from the status. Left at its default, raise_for_status()
    # would accept a 500.
    response.ok = HTTPStatus.OK <= status < HTTPStatus.BAD_REQUEST
    response.content = (body if isinstance(body, str) else json.dumps(body)).encode()
    response.headers = Headers(
        {
            "server": "cloudflare",
            "content-type": "text/html" if is_html else "application/json",
            **(headers or {}),
        },
    )
    return response


SECOND_ORG_ID = "org-2"
_FIRST = {"uuid": ORG_ID, "capabilities": ["chat"]}
_SECOND = {"uuid": SECOND_ORG_ID, "capabilities": ["chat"]}
TWO_ORGS = http_response(body=[_FIRST, _SECOND])
FIRST_ORG_UNREADABLE = http_response(body=[{"uuid": ORG_ID}, _SECOND])
SECOND_ORG_UNREADABLE = http_response(body=[_FIRST, {"uuid": SECOND_ORG_ID}])

# What a request gets: always the same, or worked out from the body that was sent.
type Answer = Response | Exception | Callable[[str | None], Response]

ONE_ORG = http_response(body=[{"uuid": ORG_ID, "capabilities": ["chat"]}])


@dataclass(frozen=True, slots=True)
class SentRequest:
    method: str
    url: str
    token: str  # the sessionKey in the Cookie header that went out
    body: str | None


@dataclass(slots=True)
class FakeClaudeHttp:
    sent: list[SentRequest] = field(default_factory=list)
    _routes: dict[tuple[str, str], list[Answer]] = field(default_factory=dict)

    def reply(self, method: str, path: str, *answers: Answer) -> None:
        """Answer `method path` with each of `answers` in turn, then keep giving the last."""
        self._routes[method, f"{API}{path}"] = list(answers)

    def handle(self, method: str, url: str, headers: dict[str, str], data: str | None) -> Response:
        token = headers["Cookie"].removeprefix("sessionKey=")
        self.sent.append(SentRequest(method, url, token, data))
        answers = self._routes.get((method, url))
        if answers is None:
            raise AssertionError(f"Unexpected request, no answer registered: {method} {url}")
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, Response) else answer(data)

    def calls(self, method: str) -> list[str]:
        return [request.url for request in self.sent if request.method == method]

    def token_used_by(self, client: ClaudeClient) -> str:
        """The token `client` really sends, read off a request instead of its attributes."""
        self.reply("GET", f"/organizations/{ORG_ID}/projects/probe/docs", http_response(body=[]))
        client.list_docs("probe")
        return self.sent[-1].token


@pytest.fixture
def claude_http(monkeypatch: pytest.MonkeyPatch) -> FakeClaudeHttp:
    """claude.ai with a single org, ORG_ID. Any request without a registered answer fails."""
    fake = FakeClaudeHttp()
    fake.reply("GET", "/organizations", ONE_ORG)

    def request(
        _session: Session,
        method: str,
        url: str,
        headers: dict[str, str],
        data: str | None = None,
        **_options: object,
    ) -> Response:
        return fake.handle(method, url, headers, data)

    monkeypatch.setattr(Session, "request", request)
    return fake


@dataclass(frozen=True, slots=True)
class Document:
    name: str
    text: str


@dataclass(slots=True)
class FakeProject:
    """A claude.ai project that remembers its documents."""

    http: FakeClaudeHttp
    docs_path: str
    documents: dict[str, Document] = field(default_factory=dict)  # by uuid, oldest first
    # What a kind of request gets instead of being done.
    instead: dict[str, Callable[[], Response]] = field(default_factory=dict)
    # What happens right after a kind of request was done, instead of its answer if it raises.
    after: dict[str, Callable[[], object]] = field(default_factory=dict)
    hidden: set[str] = field(default_factory=set)  # there, but not listed yet
    newest_first: bool = False
    # Called after each request with how many there have been, also the ones not done.
    after_request: Callable[[int], object] = lambda _count: None
    requests: int = 0
    uploads: int = 0  # the ones that arrived
    # Uuids whose delete left the project with no document. Raising there would prove nothing,
    # because the retry queue takes any exception for a failed attempt.
    emptied_by: list[str] = field(default_factory=list)
    _ids: count[int] = field(default_factory=lambda: count(1))

    def __post_init__(self) -> None:
        self.http.reply("GET", self.docs_path, lambda _body: self._answer("GET", self.listing))
        self.http.reply("POST", self.docs_path, self.create)

    def _answer(self, method: str, do: Callable[[], Response]) -> Response:
        try:
            return self.instead.get(method, do)()
        finally:
            self.requests += 1
            self.after_request(self.requests)

    def works_again(self) -> None:
        self.instead.clear()
        self.after.clear()
        self.hidden.clear()
        self.after_request = lambda _count: None

    def put(self, name: str, text: str, uuid: str = "") -> str:
        uuid = uuid or f"doc-{next(self._ids)}"
        self.documents[uuid] = Document(name, text)
        self.http.reply(
            "DELETE",
            f"{self.docs_path}/{uuid}",
            lambda _body: self._answer("DELETE", lambda: self._delete(uuid)),
        )
        return uuid

    @property
    def texts(self) -> list[str]:
        return [document.text for document in self.documents.values()]

    def listing(self) -> Response:
        listed = [
            {"uuid": uuid, "file_name": document.name, "content": document.text}
            for uuid, document in self.documents.items()
            if uuid not in self.hidden
        ]
        return http_response(body=listed[::-1] if self.newest_first else listed)

    def create(self, body: str | None) -> Response:
        return self._answer("POST", lambda: self._create(json.loads(body or "")))

    def _create(self, sent: dict[str, str]) -> Response:
        self.uploads += 1
        uuid = self.put(sent["file_name"], sent["content"])
        self.after.get("POST", lambda: None)()
        return http_response(HTTPStatus.CREATED, {"uuid": uuid})

    def _delete(self, uuid: str) -> Response:
        self.delete_by_hand(uuid)
        if not self.documents:
            self.emptied_by.append(uuid)
        self.after.get("DELETE", lambda: None)()
        return http_response(HTTPStatus.NO_CONTENT, {})

    def delete_by_hand(self, uuid: str) -> None:
        """As the owner does in claude.ai."""
        del self.documents[uuid]
