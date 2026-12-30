"""The list of latest changes, from `git log --format=%s` to what /version shows."""

import logging
from pathlib import Path

import pytest

from knowledger.config import CHANGES_FILE, Change, load_changes, load_config, parse_changes


@pytest.mark.parametrize(
    ("subject", "change"),
    [
        ("feat: notice when the bot is dead (#147)", Change("Notice when the bot is dead", 147)),
        ("fix(poller): keep going (#146)", Change("Keep going", 146)),
        ("feat!: drop the old queue format (#12)", Change("Drop the old queue format", 12)),
        ("fix(poller)!: change the state file (#13)", Change("Change the state file", 13)),
        ("fix: pushed without a pull request", Change("Pushed without a pull request", None)),
        (
            "feat: add the proxy (intended mode) (#129)",
            Change("Add the proxy (intended mode)", 129),
        ),
        ("fix: undo the change from #12 again (#14)", Change("Undo the change from #12 again", 14)),
        ("fix: handle #12 in titles", Change("Handle #12 in titles", None)),
        ("feat: read YouTube's feed", Change("Read YouTube's feed", None)),
        ("fix(deploy): pull before stopping (#15)", Change("Pull before stopping", 15)),
    ],
)
def test_a_feat_or_fix_is_listed_without_its_prefix(subject: str, change: Change) -> None:
    assert parse_changes(subject + "\n") == (change,)


@pytest.mark.parametrize(
    "subject",
    [
        "feature: not a type",
        "refactor: log through the shared logger package (#134)",
        "build: require Python 3.14 (#135)",
        "docs: describe the fix: it was wrong",
        "ci: pin the runner",
        "Merge branch 'main' into feat/version-changes",
        "fix(deps): bump aiohttp (#87)",
        "fix(deps-dev): bump pytest (#88)",
        "fix:",
        "",
    ],
)
def test_other_commits_are_left_out(subject: str) -> None:
    assert parse_changes(subject + "\n") == ()


def test_only_the_five_newest_are_kept_in_order() -> None:
    log = "docs: skipped\n" + "".join(f"feat: change {n} (#{n})\n" for n in range(9, 0, -1))

    assert [change.pr for change in parse_changes(log)] == [9, 8, 7, 6, 5]


def test_only_a_line_feed_ends_a_title() -> None:
    changes = parse_changes("fix: one title\u2028feat: still the same one (#3)\n")

    assert changes == (Change("One title\u2028feat: still the same one", 3),)


def test_the_list_is_read_from_the_file(tmp_path: Path) -> None:
    path = tmp_path / "changes.txt"
    path.write_text("fix: keep going — even then (#146)\n", encoding="utf-8")

    assert load_changes(path) == (Change("Keep going — even then", 146),)


def test_a_build_without_the_file_has_no_list_and_says_nothing(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.DEBUG):
        assert load_changes(tmp_path / "changes.txt") == ()

    assert caplog.records == []


def test_a_file_that_cannot_be_read_gives_no_list_and_a_warning(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    path = tmp_path / "changes.txt"
    path.mkdir()

    assert load_changes(path) == ()

    [record] = caplog.records
    assert record.levelno == logging.WARNING
    assert str(path) in record.getMessage()


def test_bytes_that_are_not_utf_8_do_not_stop_the_bot(tmp_path: Path) -> None:
    path = tmp_path / "changes.txt"
    path.write_bytes(b"fix: caf\xe9 (#1)\n")

    assert load_changes(path) == (Change("Caf�", 1),)


def test_the_file_is_looked_for_next_to_the_package() -> None:
    assert Path(__file__).resolve().parents[1] / "changes.txt" == CHANGES_FILE


def test_starting_the_bot_reads_the_list(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr("knowledger.config.load_dotenv", lambda **kwargs: None)
    monkeypatch.setattr("knowledger.config.CHANGES_FILE", tmp_path / "changes.txt")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "x")
    monkeypatch.setenv("CLAUDE_SESSION_TOKEN", "x")
    monkeypatch.setenv("ALLOWED_USER_IDS", "1")
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    (tmp_path / "changes.txt").write_text("feat: listed (#1)\n", encoding="utf-8")

    assert load_config().version.changes == (Change("Listed", 1),)
