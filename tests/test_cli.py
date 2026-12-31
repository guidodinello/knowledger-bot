from pathlib import Path

import pytest

from cli import CliArgs, parse_args

URL = "https://youtu.be/x"


@pytest.fixture(autouse=True)
def _no_cookies_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("YOUTUBE_COOKIES_PATH", raising=False)


def test_only_the_url_is_needed() -> None:
    assert parse_args([URL]) == CliArgs(url=URL, project=None, cookies_path=None)


def test_project_and_cookies_are_read_from_the_command_line() -> None:
    args = parse_args([URL, "--project", "My Project", "--cookies", "mine.txt"])
    assert args == CliArgs(url=URL, project="My Project", cookies_path=Path("mine.txt"))


def test_cookies_variable_is_used_without_the_option(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("YOUTUBE_COOKIES_PATH", "variable.txt")
    assert parse_args([URL]).cookies_path == Path("variable.txt")


def test_cookies_option_wins_over_the_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("YOUTUBE_COOKIES_PATH", "variable.txt")
    assert parse_args([URL, "--cookies", "option.txt"]).cookies_path == Path("option.txt")


def test_empty_cookies_variable_means_no_cookies(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("YOUTUBE_COOKIES_PATH", "")
    assert parse_args([URL]).cookies_path is None


def test_a_missing_url_is_refused(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        parse_args([])
    assert "url" in capsys.readouterr().err
