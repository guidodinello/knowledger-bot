"""Covers probing whether claude.ai still accepts the bot's current cookie, without
mistaking an outage for a revoked token."""

from http import HTTPStatus
from types import SimpleNamespace

import pytest
from curl_cffi.requests.exceptions import RequestException

from knowledger.claude_client import AuthError, ClaudeClient, TokenStatus


def _response(status: HTTPStatus) -> SimpleNamespace:
    return SimpleNamespace(status_code=status)


def test_check_token_valid_on_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    client = ClaudeClient("token")
    monkeypatch.setattr(
        ClaudeClient,
        "_request",
        lambda *a, **kw: _response(status=HTTPStatus.OK),
    )

    assert client.check_token() is TokenStatus.VALID


def test_check_token_invalid_on_auth_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise(*_args, **_kwargs):
        raise AuthError("expired")

    monkeypatch.setattr(ClaudeClient, "_request", _raise)

    assert ClaudeClient("token").check_token() is TokenStatus.INVALID


def test_check_token_unknown_on_network_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unreachable Claude must not be reported as a dead token — callers use the
    distinction to decide whether replacing the token is safe."""

    def _raise(*_args, **_kwargs):
        raise RequestException("connection reset")

    monkeypatch.setattr(ClaudeClient, "_request", _raise)

    assert ClaudeClient("token").check_token() is TokenStatus.UNKNOWN


def test_check_token_lets_programming_errors_surface(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only transport failures mean UNKNOWN. A defect in the request path must propagate
    rather than be laundered into a 503 that reads as "Claude was unreachable"."""

    def _raise(*_args, **_kwargs):
        raise AttributeError("typo in the request path")

    monkeypatch.setattr(ClaudeClient, "_request", _raise)

    with pytest.raises(AttributeError):
        ClaudeClient("token").check_token()


def test_check_token_unknown_on_server_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        ClaudeClient,
        "_request",
        lambda *a, **kw: _response(status=HTTPStatus.INTERNAL_SERVER_ERROR),
    )

    assert ClaudeClient("token").check_token() is TokenStatus.UNKNOWN


def test_check_token_ignores_cached_org_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """The bug this guards against: answering from _org_id_cache would report a revoked
    token as VALID forever, because get_org_id() never touches the network again after
    its first success."""
    client = ClaudeClient("token")
    client._org_id_cache = "org-uuid"

    def _raise(*_args, **_kwargs):
        raise AuthError("expired")

    monkeypatch.setattr(ClaudeClient, "_request", _raise)

    assert client.check_token() is TokenStatus.INVALID


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
