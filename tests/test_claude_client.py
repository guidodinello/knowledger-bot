"""What the bot's adapter promises its callers, with claude.ai faked at the HTTP boundary (see
conftest.py) and the real claude-client package in between."""

import json
import logging
from collections.abc import Callable
from contextlib import suppress
from http import HTTPStatus
from pathlib import Path

import pytest
from curl_cffi.requests import Response
from curl_cffi.requests.exceptions import ConnectionError as CurlConnectionError
from curl_cffi.requests.exceptions import HTTPError, RequestException, Timeout

from knowledger.claude_client import AuthError, ClaudeClient, TokenStatus, get_org_id_for_token
from knowledger.upload_service import (
    AlreadyExists,
    Overwrite,
    RetryPending,
    TranscriptUploadService,
    Uploaded,
)
from tests.conftest import (
    API,
    FIRST_ORG_UNREADABLE,
    ONE_ORG,
    ORG_ID,
    SECOND_ORG_ID,
    SECOND_ORG_UNREADABLE,
    TWO_ORGS,
    FakeClaudeHttp,
    http_response,
)

TOKEN = "sk-ant-sid01-synthetic"
PROJECT = f"/organizations/{ORG_ID}/projects/p1"

INVALID_SESSION = http_response(
    HTTPStatus.FORBIDDEN,
    {
        "type": "error",
        "error": {
            "type": "permission_error",
            "details": {"error_code": "account_session_invalid"},
        },
    },
)
FORBIDDEN = http_response(
    HTTPStatus.FORBIDDEN,
    {"type": "error", "error": {"type": "permission_error"}},
)
CHALLENGE_HTML = "<title>Just a moment...</title>"
NOT_AN_ORGANIZATION = http_response(body=["not an object"])
UNRECOGNISED_403 = http_response(HTTPStatus.FORBIDDEN, "<h1>Blocked</h1>", {"server": "proxy"})

ASKS_FOR_A_NEW_TOKEN = [
    pytest.param(http_response(HTTPStatus.UNAUTHORIZED, {}), id="401"),
    pytest.param(INVALID_SESSION, id="403-invalid-session"),
    pytest.param(FORBIDDEN, id="403-other"),
    pytest.param(http_response(HTTPStatus.FORBIDDEN, CHALLENGE_HTML), id="403-cloudflare"),
    pytest.param(UNRECOGNISED_403, id="403-unrecognised"),
]
IS_RETRIED = [
    pytest.param(http_response(HTTPStatus.NOT_FOUND, {}), HTTPError, id="404"),
    pytest.param(http_response(HTTPStatus.CONTENT_TOO_LARGE, {}), HTTPError, id="413"),
    pytest.param(http_response(HTTPStatus.TOO_MANY_REQUESTS, {}), HTTPError, id="429"),
    pytest.param(http_response(HTTPStatus.INTERNAL_SERVER_ERROR, {}), HTTPError, id="500"),
    pytest.param(http_response(HTTPStatus.SERVICE_UNAVAILABLE, {}), HTTPError, id="503"),
    pytest.param(
        http_response(HTTPStatus.TOO_MANY_REQUESTS, CHALLENGE_HTML),
        HTTPError,
        id="429-cloudflare",
    ),
    pytest.param(
        http_response(HTTPStatus.SERVICE_UNAVAILABLE, CHALLENGE_HTML),
        HTTPError,
        id="503-cloudflare",
    ),
    pytest.param(Timeout("timed out"), Timeout, id="timeout"),
    pytest.param(CurlConnectionError("reset"), RequestException, id="network"),
]

# The operations that read what claude.ai answers.
LISTINGS = [
    pytest.param("GET", "/organizations", ClaudeClient.get_org_id, id="get_org_id"),
    pytest.param(
        "GET",
        f"/organizations/{ORG_ID}/projects",
        ClaudeClient.list_projects,
        id="list_projects",
    ),
    pytest.param("GET", f"{PROJECT}/docs", lambda c: c.list_docs("p1"), id="list_docs"),
]
OPERATIONS = [
    *LISTINGS,
    pytest.param("DELETE", f"{PROJECT}/docs/d1", lambda c: c.delete_doc("p1", "d1"), id="delete"),
    pytest.param(
        "POST", f"{PROJECT}/docs", lambda c: c.upload_content("p1", "x", "n"), id="upload"
    ),
]

type Operation = Callable[[ClaudeClient], object]


# --- which errors the callers see --------------------------------------------------


@pytest.mark.parametrize(("method", "path", "operation"), OPERATIONS)
@pytest.mark.parametrize("answer", ASKS_FOR_A_NEW_TOKEN)
def test_a_refused_request_raises_auth_error(
    claude_http: FakeClaudeHttp,
    method: str,
    path: str,
    operation: Operation,
    answer: Response,
) -> None:
    claude_http.reply(method, path, answer)

    with pytest.raises(AuthError):
        operation(ClaudeClient(TOKEN))


@pytest.mark.parametrize(("method", "path", "operation"), OPERATIONS)
@pytest.mark.parametrize(("answer", "error"), IS_RETRIED)
def test_any_other_failure_raises_the_request_exception_that_callers_retry(
    claude_http: FakeClaudeHttp,
    method: str,
    path: str,
    operation: Operation,
    answer: Response | Exception,
    error: type[RequestException],
) -> None:
    claude_http.reply(method, path, answer)

    with pytest.raises(error):
        operation(ClaudeClient(TOKEN))


ODD_ANSWERS = [
    pytest.param(http_response(body={}), id="object-instead-of-list"),
    pytest.param(http_response(body="<html>"), id="not-json"),
]
ODD_ORGANIZATIONS = [
    *ODD_ANSWERS,
    pytest.param(NOT_AN_ORGANIZATION, id="not-an-object"),
    pytest.param(http_response(body=[{"capabilities": ["chat"]}]), id="no-id"),
    pytest.param(http_response(body=[{"uuid": ORG_ID}]), id="no-capabilities"),
    pytest.param(http_response(body=[{"uuid": ORG_ID, "capabilities": None}]), id="null"),
]


# The organization is looked up first, so an odd list of them reaches every operation.
@pytest.mark.parametrize(("method", "path", "operation"), OPERATIONS)
@pytest.mark.parametrize("answer", ODD_ORGANIZATIONS)
def test_an_odd_list_of_organizations_is_retried(
    claude_http: FakeClaudeHttp,
    method: str,
    path: str,
    operation: Operation,
    answer: Response,
) -> None:
    claude_http.reply("GET", "/organizations", answer)

    with pytest.raises(RequestException):
        operation(ClaudeClient(TOKEN))


@pytest.mark.parametrize(("method", "path", "operation"), LISTINGS[1:])
@pytest.mark.parametrize("answer", ODD_ANSWERS)
def test_an_odd_listing_is_retried(
    claude_http: FakeClaudeHttp,
    method: str,
    path: str,
    operation: Operation,
    answer: Response,
) -> None:
    claude_http.reply(method, path, answer)

    with pytest.raises(RequestException):
        operation(ClaudeClient(TOKEN))


# --- check_token -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("answer", "status"),
    [
        pytest.param(http_response(body=[]), TokenStatus.VALID, id="200"),
        pytest.param(http_response(HTTPStatus.UNAUTHORIZED, {}), TokenStatus.INVALID, id="401"),
        pytest.param(INVALID_SESSION, TokenStatus.INVALID, id="403-invalid-session"),
        pytest.param(FORBIDDEN, TokenStatus.INVALID, id="403-other"),
        pytest.param(
            http_response(HTTPStatus.FORBIDDEN, CHALLENGE_HTML),
            TokenStatus.UNKNOWN,
            id="403-cloudflare",
        ),
        pytest.param(UNRECOGNISED_403, TokenStatus.UNKNOWN, id="403-unrecognised"),
        pytest.param(
            http_response(HTTPStatus.SERVICE_UNAVAILABLE, CHALLENGE_HTML),
            TokenStatus.UNKNOWN,
            id="503-cloudflare",
        ),
        pytest.param(
            http_response(HTTPStatus.INTERNAL_SERVER_ERROR, {}),
            TokenStatus.UNKNOWN,
            id="500",
        ),
        pytest.param(http_response(body="<html>"), TokenStatus.UNKNOWN, id="200-not-json"),
        pytest.param(http_response(body={}), TokenStatus.UNKNOWN, id="200-not-a-list"),
        pytest.param(Timeout("timed out"), TokenStatus.UNKNOWN, id="timeout"),
        pytest.param(CurlConnectionError("reset"), TokenStatus.UNKNOWN, id="network"),
    ],
)
def test_check_token_reports_a_dead_token_only_when_claude_refuses_it(
    claude_http: FakeClaudeHttp,
    answer: Response | Exception,
    status: TokenStatus,
) -> None:
    claude_http.reply("GET", "/organizations", answer)

    assert ClaudeClient(TOKEN).check_token() is status


@pytest.mark.parametrize(
    ("answer", "status"),
    [
        pytest.param(NOT_AN_ORGANIZATION, TokenStatus.UNKNOWN, id="not-an-object"),
        # claude.ai answered, so the token works, even if the organization can't be used.
        pytest.param(
            http_response(body=[{"uuid": ORG_ID}]),
            TokenStatus.VALID,
            id="no-capabilities",
        ),
    ],
)
def test_check_token_with_an_organization_that_cannot_be_read(
    claude_http: FakeClaudeHttp,
    answer: Response,
    status: TokenStatus,
) -> None:
    claude_http.reply("GET", "/organizations", answer)

    assert ClaudeClient(TOKEN).check_token() is status


def test_check_token_lets_programming_errors_surface(claude_http: FakeClaudeHttp) -> None:
    """UNKNOWN is for a Cloudflare block, a failed request or an answer that can't be read.
    Any other exception is a defect, and must propagate rather than become a 503 that reads
    as "Claude was unreachable"."""
    claude_http.reply("GET", "/organizations", AttributeError("typo in the request path"))

    with pytest.raises(AttributeError, match="typo in the request path"):
        ClaudeClient(TOKEN).check_token()


def test_check_token_asks_claude_even_when_the_org_is_cached(claude_http: FakeClaudeHttp) -> None:
    """Answering from the org cache would report a revoked token as VALID forever, because
    get_org_id() never touches the network again after its first success."""
    client = ClaudeClient(TOKEN)
    client.get_org_id()
    claude_http.reply("GET", "/organizations", INVALID_SESSION)

    assert client.check_token() is TokenStatus.INVALID


# --- orgs --------------------------------------------------------------------------


def test_an_account_with_several_orgs_always_uses_the_first_one_with_chats(
    claude_http: FakeClaudeHttp,
) -> None:
    claude_http.reply(
        "GET",
        "/organizations",
        http_response(
            body=[
                {"uuid": "api-only", "capabilities": ["api"]},
                {"uuid": ORG_ID, "capabilities": ["claude_pro"]},
                {"uuid": "org-2", "capabilities": ["chat"]},
            ],
        ),
    )
    projects = [{"uuid": "p1", "name": "Investments"}]
    claude_http.reply("GET", f"/organizations/{ORG_ID}/projects", http_response(body=projects))
    claude_http.reply("GET", f"{PROJECT}/docs", http_response(body=[]))
    claude_http.reply("DELETE", f"{PROJECT}/docs/d1", http_response(HTTPStatus.NO_CONTENT))
    claude_http.reply("POST", f"{PROJECT}/docs", http_response(HTTPStatus.CREATED, {}))
    client = ClaudeClient(TOKEN)

    # A request to any other org has no answer registered, so it would fail.
    assert client.list_projects() == projects
    assert client.list_docs("p1") == []
    client.delete_doc("p1", "d1")
    client.upload_content("p1", "text", "name")

    assert claude_http.calls("POST") == [f"{API}{PROJECT}/docs"]


def test_an_account_without_chats_is_reported(claude_http: FakeClaudeHttp) -> None:
    claude_http.reply(
        "GET",
        "/organizations",
        http_response(body=[{"uuid": "api-only", "capabilities": ["api"]}]),
    )

    with pytest.raises(RequestException, match="No organization found"):
        ClaudeClient(TOKEN).get_org_id()


# --- uploads -----------------------------------------------------------------------


def _both_organizations_answer(claude_http: FakeClaudeHttp) -> None:
    """So that using the wrong one would work, and not fail for lack of an answer."""
    for org_id in (ORG_ID, SECOND_ORG_ID):
        project = f"/organizations/{org_id}/projects/p1"
        projects = [{"uuid": "p1", "name": f"Project of {org_id}"}]
        claude_http.reply("GET", f"/organizations/{org_id}/projects", http_response(body=projects))
        claude_http.reply("GET", f"{project}/docs", http_response(body=[]))
        claude_http.reply("DELETE", f"{project}/docs/d1", http_response(HTTPStatus.NO_CONTENT))
        claude_http.reply("POST", f"{project}/docs", http_response(HTTPStatus.CREATED, {}))


@pytest.mark.parametrize(("method", "path", "operation"), OPERATIONS)
@pytest.mark.parametrize(
    "organizations",
    [
        pytest.param(FIRST_ORG_UNREADABLE, id="first"),
        pytest.param(SECOND_ORG_UNREADABLE, id="second"),
    ],
)
def test_nothing_is_done_while_an_organization_cannot_be_read(
    claude_http: FakeClaudeHttp,
    organizations: Response,
    method: str,
    path: str,
    operation: Operation,
) -> None:
    _both_organizations_answer(claude_http)
    claude_http.reply("GET", "/organizations", organizations)

    with pytest.raises(RequestException):
        operation(ClaudeClient(TOKEN))

    assert [request.url for request in claude_http.sent] == [f"{API}/organizations"]


def test_the_first_organization_is_used_once_it_can_be_read(claude_http: FakeClaudeHttp) -> None:
    claude_http.reply("GET", "/organizations", FIRST_ORG_UNREADABLE, TWO_ORGS)
    client = ClaudeClient(TOKEN)

    with pytest.raises(RequestException):
        client.get_org_id()

    assert client.get_org_id() == ORG_ID


def test_a_remembered_organization_is_kept_through_an_odd_answer(
    claude_http: FakeClaudeHttp,
) -> None:
    claude_http.reply("GET", "/organizations", TWO_ORGS, FIRST_ORG_UNREADABLE)
    client = ClaudeClient(TOKEN)
    assert client.get_org_id() == ORG_ID

    assert client.check_token() is TokenStatus.VALID  # asks again, and gets the odd answer

    assert client.get_org_id() == ORG_ID


def test_the_saved_project_list_is_not_replaced_by_another_organizations(
    claude_http: FakeClaudeHttp,
    tmp_path: Path,
) -> None:
    _both_organizations_answer(claude_http)
    claude_http.reply("GET", "/organizations", FIRST_ORG_UNREADABLE)
    cache = tmp_path / "projects_cache.json"
    cache.write_text('[{"uuid": "p1", "name": "Investments"}]')
    before = cache.read_bytes()

    with pytest.raises(RequestException):
        ClaudeClient(TOKEN, projects_persist_path=cache).list_projects()

    assert cache.read_bytes() == before


def test_an_upload_is_a_single_post_that_replaces_nothing(claude_http: FakeClaudeHttp) -> None:
    """Listing or deleting has no answer registered, so either would fail the test."""
    claude_http.reply("POST", f"{PROJECT}/docs", http_response(HTTPStatus.CREATED, {"uuid": "d1"}))

    assert ClaudeClient(TOKEN).upload_content("p1", "the transcript", "Youtube - A - B") == "d1"

    org_lookup, post = claude_http.sent
    assert org_lookup.url == f"{API}/organizations"
    assert (post.method, post.url) == ("POST", f"{API}{PROJECT}/docs")
    assert json.loads(post.body or "") == {
        "file_name": "Youtube - A - B",
        "content": "the transcript",
    }


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(http_response(HTTPStatus.OK, {}), id="200"),
        pytest.param(http_response(HTTPStatus.CREATED, "<html>"), id="201-unreadable"),
    ],
)
def test_an_accepted_upload_with_an_odd_answer_counts_as_done(
    claude_http: FakeClaudeHttp,
    caplog: pytest.LogCaptureFixture,
    answer: Response,
) -> None:
    claude_http.reply("POST", f"{PROJECT}/docs", answer)

    assert ClaudeClient(TOKEN).upload_content("p1", "x", "name") is None

    assert [record.levelno for record in caplog.records] == [logging.WARNING]
    assert "Counting the upload as done" in caplog.text


@pytest.mark.parametrize("body", [{}, [], {"uuid": 7}], ids=["empty", "list", "not-text"])
def test_an_accepted_upload_with_no_id_counts_as_done(
    claude_http: FakeClaudeHttp,
    body: object,
) -> None:
    claude_http.reply("POST", f"{PROJECT}/docs", http_response(HTTPStatus.CREATED, body))

    assert ClaudeClient(TOKEN).upload_content("p1", "x", "name") is None


def test_an_upload_that_landed_but_timed_out_is_not_uploaded_again(
    claude_http: FakeClaudeHttp,
) -> None:
    claude_http.reply(
        "GET",
        f"{PROJECT}/docs",
        http_response(body=[]),
        http_response(body=[{"uuid": "d1", "file_name": "name"}]),
    )
    claude_http.reply("POST", f"{PROJECT}/docs", Timeout("timed out"))
    service = TranscriptUploadService(ClaudeClient(TOKEN))

    assert isinstance(service.upload("p1", "x", "name"), RetryPending)
    assert service.upload("p1", "x", "name") == AlreadyExists()

    assert len(claude_http.calls("POST")) == 1


# --- listings with odd entries -----------------------------------------------------


@pytest.mark.parametrize(
    "odd",
    [
        pytest.param({"uuid": "odd", "name": None}, id="null-name"),
        pytest.param({"uuid": "odd"}, id="no-name"),
        pytest.param({"uuid": None, "name": "Odd"}, id="null-uuid"),
        pytest.param({"name": "Odd"}, id="no-uuid"),
        pytest.param("odd", id="not-an-object"),
    ],
)
def test_a_project_without_an_id_or_a_name_is_left_out(
    claude_http: FakeClaudeHttp,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    odd: object,
) -> None:
    good = {"uuid": "p1", "name": "Investments", "description": "kept as it came"}
    claude_http.reply(
        "GET",
        f"/organizations/{ORG_ID}/projects",
        http_response(body=[odd, good]),
    )
    cache = tmp_path / "projects_cache.json"

    projects = ClaudeClient(TOKEN, projects_persist_path=cache).list_projects()

    assert projects == [good]
    assert json.loads(cache.read_text()) == [good]
    assert "Skipping 1 project" in caplog.text


@pytest.mark.parametrize(
    "odd",
    [
        pytest.param({"file_name": "Other"}, id="no-uuid"),
        pytest.param({"uuid": None, "file_name": "Other"}, id="null-uuid"),
        pytest.param({"uuid": "d1"}, id="no-file-name"),
        pytest.param({"uuid": "d1", "file_name": 5}, id="file-name-not-text"),
        pytest.param("odd", id="not-an-object"),
    ],
)
def test_nothing_is_uploaded_while_a_document_cannot_be_identified(
    claude_http: FakeClaudeHttp,
    odd: object,
) -> None:
    """It could be a copy of the video, so skipping it could upload a second one."""
    good = {"uuid": "d2", "file_name": "Another"}
    claude_http.reply("GET", f"{PROJECT}/docs", http_response(body=[good, odd]))

    outcome = TranscriptUploadService(ClaudeClient(TOKEN)).upload("p1", "x", "name")

    assert isinstance(outcome, RetryPending)
    assert outcome.step == "listing project documents"
    assert claude_http.calls("POST") == []


def test_a_document_with_a_null_name_does_not_block_uploads(claude_http: FakeClaudeHttp) -> None:
    unnamed = {"uuid": "d1", "file_name": None}
    claude_http.reply("GET", f"{PROJECT}/docs", http_response(body=[unnamed]))
    claude_http.reply("POST", f"{PROJECT}/docs", http_response(HTTPStatus.CREATED, {}))
    service = TranscriptUploadService(ClaudeClient(TOKEN))

    assert service.upload("p1", "x", "name") == Uploaded()


def test_a_document_with_a_null_name_can_still_be_replaced(claude_http: FakeClaudeHttp) -> None:
    unnamed = {"uuid": "d1", "file_name": None}
    new = {"uuid": "d2", "file_name": "name", "content": "x"}
    claude_http.reply(
        "GET",
        f"{PROJECT}/docs",
        http_response(body=[unnamed]),
        http_response(body=[unnamed, new]),
    )
    claude_http.reply("DELETE", f"{PROJECT}/docs/d1", http_response(HTTPStatus.NO_CONTENT))
    claude_http.reply("POST", f"{PROJECT}/docs", http_response(HTTPStatus.CREATED, {}))
    service = TranscriptUploadService(ClaudeClient(TOKEN))

    assert service.upload("p1", "x", "name", overwrite=Overwrite("d1")) == Uploaded()
    assert claude_http.calls("DELETE") == [f"{API}{PROJECT}/docs/d1"]


# --- the token ---------------------------------------------------------------------


def test_a_new_token_is_used_by_the_next_call_and_looks_up_its_own_org(
    claude_http: FakeClaudeHttp,
) -> None:
    client = ClaudeClient("old-token")
    client.get_org_id()
    claude_http.reply(
        "GET",
        "/organizations",
        http_response(body=[{"uuid": "other-org", "capabilities": ["chat"]}]),
    )

    client.update_token("new-token")

    assert client.get_org_id() == "other-org"
    assert claude_http.sent[-1].token == "new-token"


def test_a_pasted_token_is_validated_with_that_token(claude_http: FakeClaudeHttp) -> None:
    assert get_org_id_for_token("pasted") == ORG_ID
    assert [request.token for request in claude_http.sent] == ["pasted"]


def test_an_empty_token_never_falls_back_to_the_environment(
    claude_http: FakeClaudeHttp,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The package reads CLAUDE_SESSION_TOKEN when it gets no token, which would validate
    the bot's token in place of the pasted one."""
    monkeypatch.setenv("CLAUDE_SESSION_TOKEN", "token-from-env")

    with pytest.raises(AuthError, match="empty"):
        get_org_id_for_token("")

    assert claude_http.sent == []


@pytest.mark.parametrize(("method", "path", "operation"), OPERATIONS)
@pytest.mark.parametrize(
    "answer",
    [*ASKS_FOR_A_NEW_TOKEN, *(pytest.param(p.values[0], id=p.id) for p in IS_RETRIED)],
)
def test_a_failure_never_shows_the_token(
    claude_http: FakeClaudeHttp,
    caplog: pytest.LogCaptureFixture,
    method: str,
    path: str,
    operation: Operation,
    answer: Response | Exception,
) -> None:
    caplog.set_level(logging.DEBUG)
    claude_http.reply(method, path, answer)
    client = ClaudeClient(TOKEN)

    with pytest.raises((AuthError, RequestException)) as raised:
        operation(client)
    client.check_token()
    logging.getLogger(__name__).error("call failed", exc_info=raised.value)

    assert claude_http.sent[-1].token == TOKEN
    assert "call failed" in caplog.text
    assert TOKEN not in caplog.text


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))


def test_fetching_the_projects_skips_the_cache_and_a_failure_keeps_it(
    claude_http: FakeClaudeHttp,
) -> None:
    path = f"/organizations/{ORG_ID}/projects"
    first, second = [{"uuid": "p1", "name": "Old"}], [{"uuid": "p2", "name": "New"}]
    claude_http.reply(
        "GET",
        path,
        http_response(body=first),
        http_response(body=second),
        CurlConnectionError("timed out"),
    )
    client = ClaudeClient(TOKEN)
    assert not client.has_projects

    assert client.list_projects() == first
    assert client.fetch_projects() == second
    with pytest.raises(RequestException):
        client.fetch_projects()

    assert client.has_projects
    assert client.list_projects() == second
    assert claude_http.calls("GET").count(f"{API}{path}") == 3


# --- An empty project list ---------------------------------------------------------------

PROJECT_LIST = f"/organizations/{ORG_ID}/projects"
OLD_LIST = [{"uuid": "p1", "name": "Reviews"}]


def _client_with_cache(path: Path) -> ClaudeClient:
    return ClaudeClient(TOKEN, projects_persist_path=path)


@pytest.mark.parametrize(
    "empty",
    [[], [{"uuid": "p1"}, {"name": "no id"}]],
    ids=["empty", "none-usable"],
)
@pytest.mark.parametrize("forgets", ["nothing", "refresh", "restart"])
def test_empty_project_list_does_not_replace_the_old_one(
    claude_http: FakeClaudeHttp,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    empty: list[dict[str, str]],
    forgets: str,
) -> None:
    claude_http.reply("GET", "/organizations", ONE_ORG)
    claude_http.reply("GET", PROJECT_LIST, http_response(body=OLD_LIST))
    path = tmp_path / "projects_cache.json"
    client = _client_with_cache(path)
    client.fetch_projects()
    claude_http.reply("GET", PROJECT_LIST, http_response(body=empty))
    if forgets == "refresh":
        client.invalidate_projects()
    elif forgets == "restart":
        client = _client_with_cache(path)

    assert client.fetch_projects() == OLD_LIST

    assert client.list_projects() == OLD_LIST
    assert json.loads(path.read_text()) == OLD_LIST
    assert "no projects" in caplog.text


@pytest.mark.parametrize("on_disk", [None, "[]", "[oops"], ids=["missing", "empty", "unusable"])
def test_empty_project_list_stands_when_there_is_no_old_one(
    claude_http: FakeClaudeHttp,
    tmp_path: Path,
    on_disk: str | None,
) -> None:
    claude_http.reply("GET", "/organizations", ONE_ORG)
    claude_http.reply("GET", PROJECT_LIST, http_response(body=[]))
    path = tmp_path / "projects_cache.json"
    if on_disk is not None:
        path.write_text(on_disk)
    client = _client_with_cache(path)

    assert client.fetch_projects() == []
    assert client.has_projects


# --- Whose refusal it was ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("answer", "refused"),
    [
        pytest.param(http_response(HTTPStatus.UNAUTHORIZED, {}), True, id="401"),
        pytest.param(INVALID_SESSION, True, id="invalid-session"),
        pytest.param(FORBIDDEN, False, id="forbidden-project"),
        pytest.param(UNRECOGNISED_403, False, id="block"),
        pytest.param(http_response(body=[]), False, id="works"),
    ],
)
def test_only_an_answer_about_the_token_refuses_it(
    claude_http: FakeClaudeHttp,
    answer: Response,
    refused: bool,
) -> None:
    claude_http.reply("GET", "/organizations", ONE_ORG)
    claude_http.reply("GET", f"{PROJECT}/docs", answer)
    client = ClaudeClient(TOKEN)

    with suppress(AuthError):
        client.list_docs("p1")

    assert client.current_token_was_refused is refused


def test_refusal_of_a_token_that_was_replaced_meanwhile_is_not_about_the_new_one(
    claude_http: FakeClaudeHttp,
) -> None:
    client = ClaudeClient(TOKEN)

    def new_token_arrives(_body: str | None) -> Response:
        client.update_token("sk-ant-sid01-another-synthetic")
        return INVALID_SESSION

    claude_http.reply("GET", "/organizations", ONE_ORG)
    claude_http.reply("GET", f"{PROJECT}/docs", new_token_arrives)

    with pytest.raises(AuthError):
        client.list_docs("p1")

    assert not client.current_token_was_refused


def test_empty_token_counts_as_refused() -> None:
    client = ClaudeClient("")
    with pytest.raises(AuthError):
        client.get_org_id()
    assert client.current_token_was_refused
