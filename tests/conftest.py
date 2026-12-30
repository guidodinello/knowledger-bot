"""A fake claude.ai at the HTTP boundary.

It replaces `curl_cffi.requests.Session.request`, which every curl_cffi call goes through, so
the claude-client package runs for real and nothing here depends on its internals."""

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from http import HTTPStatus

import pytest
from curl_cffi.requests import Headers, Response, Session

from knowledger.claude_client import ClaudeClient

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
