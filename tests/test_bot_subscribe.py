import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from curl_cffi.requests.exceptions import RequestException
from telegram import InlineKeyboardMarkup

from knowledger.bot import (
    cmd_subscribe,
    cmd_subscribed,
    cmd_unsubscribe,
    handle_subscribe_selection,
    handle_unsubscribe_selection,
)
from knowledger.claude_client import AuthError
from knowledger.config import (
    ClaudeSettings,
    Config,
    LoggerConfig,
    PollerSettings,
    StorageSettings,
    TelegramSettings,
)
from knowledger.subscriptions import ResolvedChannel

PROJECTS = [
    {"uuid": "inv-uuid", "name": "Investments"},
    {"uuid": "gym-uuid", "name": "Exercise"},
]


class FakeMessage:
    def __init__(self, message_id: int = 7) -> None:
        self.message_id = message_id
        self.replies: list[str] = []
        self.markups: list[InlineKeyboardMarkup | None] = []

    async def reply_text(
        self,
        text: str,
        parse_mode: str | None = None,
        reply_markup: InlineKeyboardMarkup | None = None,
        **kwargs: Any,
    ) -> "FakeMessage":
        self.replies.append(text)
        self.markups.append(reply_markup)
        # Handlers now send one status message and edit it in place, so reply_text must
        # hand back something editable. Edits land in the same lists, keeping `replies`
        # a record of everything the user saw, in order.
        return self

    async def edit_text(
        self,
        text: str,
        parse_mode: str | None = None,
        reply_markup: InlineKeyboardMarkup | None = None,
        **kwargs: Any,
    ) -> None:
        self.replies.append(text)
        self.markups.append(reply_markup)


class FakeQuery:
    def __init__(self, data: str) -> None:
        self.data = data
        self.answers: list[str | None] = []
        self.edits: list[str] = []
        self.markups: list[InlineKeyboardMarkup | None] = []

    async def answer(self, text: str | None = None) -> None:
        self.answers.append(text)

    async def edit_message_text(
        self,
        text: str,
        parse_mode: str | None = None,
        **kwargs: Any,
    ) -> None:
        self.edits.append(text)

    async def edit_message_reply_markup(
        self,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> None:
        self.markups.append(reply_markup)


class FakeUpdate:
    def __init__(
        self,
        message: FakeMessage | None = None,
        query: FakeQuery | None = None,
        user_id: int = 1,
    ) -> None:
        self.message = message
        self.callback_query = query
        self.effective_user = SimpleNamespace(id=user_id)


class FakeClient:
    def list_projects(self) -> list[dict]:
        return PROJECTS


class FakeContext:
    def __init__(self, config: Config, args: list[str] | None = None) -> None:
        self.bot_data = {"config": config, "claude_client": FakeClient()}
        self.user_data: dict[str, Any] = {}
        self.args = args


def _config(
    tmp_path: Path,
    *,
    whitelist: frozenset[str] = frozenset(),
    **poller_kwargs: Any,
) -> Config:
    poller_kwargs.setdefault("channels_path", tmp_path / "channels.json")
    return Config(
        logger=LoggerConfig(),
        telegram=TelegramSettings(
            bot_token="x",
            allowed_user_ids=frozenset({1}),
            project_whitelist=whitelist,
        ),
        claude=ClaudeSettings(session_token="x"),
        storage=StorageSettings(data_dir=tmp_path),
        poller=PollerSettings(**poller_kwargs),
    )


def _write_channels(config: Config, entries: list[dict]) -> None:
    config.poller.channels_path.write_text(json.dumps(entries))


def _callbacks(markup: InlineKeyboardMarkup | None) -> list[str]:
    assert markup is not None
    return [str(button.callback_data) for row in markup.inline_keyboard for button in row]


# --- /subscribed ---------------------------------------------------------------------


def test_subscribed_reports_an_empty_watch_list(tmp_path: Path) -> None:
    message = FakeMessage()
    context = FakeContext(_config(tmp_path, auto_transcript_project="Investments"))

    asyncio.run(cmd_subscribed(FakeUpdate(message), context))  # type: ignore[arg-type]

    assert "Not watching any channels yet" in message.replies[0]


def test_subscribed_lists_channels_with_resolved_project_names(tmp_path: Path) -> None:
    config = _config(tmp_path, auto_transcript_project="inv-uuid", poll_interval=3600)
    _write_channels(
        config,
        [
            {"handle": "@Cava", "name": "José Luis Cava", "channel_id": "UC1"},
            {"handle": "@Rosa", "name": "Dr. La Rosa", "channel_id": "UC2", "project": "gym-uuid"},
        ],
    )
    message = FakeMessage()

    asyncio.run(cmd_subscribed(FakeUpdate(message), FakeContext(config)))  # type: ignore[arg-type]

    text = message.replies[0]
    assert "Watching 2 channels" in text
    # One heading per project, with its channels under it — rather than repeating the
    # destination on its own line beneath every single channel.
    assert "<b>Investments (default) — 1</b>" in text  # AUTO_TRANSCRIPT_PROJECT, by name
    assert "<b>Exercise — 1</b>" in text  # per-channel override, uuid resolved to its name
    # Names are links, which is what lets the listing drop the "(@handle)" suffix.
    assert '• <a href="https://www.youtube.com/channel/UC1">José Luis Cava</a>' in text
    assert '• <a href="https://www.youtube.com/channel/UC2">Dr. La Rosa</a>' in text
    assert "(@Cava)" not in text
    assert "Checked every 1h" in text


def test_subscribed_links_a_legacy_handle_without_encoding_its_separator(
    tmp_path: Path,
) -> None:
    """An entry with no backfilled channel_id falls back to linking its handle, and a
    handle is not always an `@name` — `extract_channel_handle` also yields the legacy
    `channel/UC…`, `c/Name` and `user/Name` forms. quote()'s `safe` replaces its "/"
    default rather than adding to it, so percent-encoding that separator produced a
    404, and on an un-backfilled entry this link is the channel's only identity here."""
    config = _config(tmp_path, auto_transcript_project="inv-uuid")
    _write_channels(
        config,
        [
            {"handle": "channel/UCabc123", "name": "Legacy Id"},
            {"handle": "user/SomeName", "name": "Legacy User"},
            {"handle": "@Modern", "name": "Modern Handle"},
        ],
    )
    message = FakeMessage()

    asyncio.run(cmd_subscribed(FakeUpdate(message), FakeContext(config)))  # type: ignore[arg-type]

    text = message.replies[0]
    assert "%2F" not in text
    assert '"https://www.youtube.com/channel/UCabc123"' in text
    assert '"https://www.youtube.com/user/SomeName"' in text
    assert '"https://www.youtube.com/@Modern"' in text


def test_subscribed_groups_channels_sharing_a_project_however_it_was_configured(
    tmp_path: Path,
) -> None:
    """A project named by uuid on one channel and by name on another is one project —
    grouping on the raw setting would file them under two identical-looking headings."""
    config = _config(tmp_path, auto_transcript_project="inv-uuid")
    _write_channels(
        config,
        [
            {"handle": "@a", "name": "A", "channel_id": "UC1", "project": "gym-uuid"},
            {"handle": "@b", "name": "B", "channel_id": "UC2", "project": "Exercise"},
            {"handle": "@c", "name": "C", "channel_id": "UC3"},  # inherits the default
        ],
    )
    message = FakeMessage()

    asyncio.run(cmd_subscribed(FakeUpdate(message), FakeContext(config)))  # type: ignore[arg-type]

    text = message.replies[0]
    assert "<b>Exercise — 2</b>" in text
    assert "<b>Investments (default) — 1</b>" in text
    # Biggest group first, so the largest destination leads.
    assert text.index("Exercise — 2") < text.index("Investments (default) — 1")


def test_subscribed_lists_unrouted_channels_last_under_their_own_heading(
    tmp_path: Path,
) -> None:
    """With no default configured, a channel without an override goes nowhere. It's the
    entry needing attention, so it sorts last — where a reader stops."""
    config = _config(tmp_path)  # no auto_transcript_project
    _write_channels(
        config,
        [
            {"handle": "@a", "name": "A", "channel_id": "UC1"},
            {"handle": "@b", "name": "B", "channel_id": "UC2", "project": "gym-uuid"},
        ],
    )
    message = FakeMessage()

    asyncio.run(cmd_subscribed(FakeUpdate(message), FakeContext(config)))  # type: ignore[arg-type]

    text = message.replies[0]
    assert "<b>No project — 1</b>" in text
    assert text.index("Exercise — 1") < text.index("No project — 1")


def test_subscribed_warns_when_auto_upload_is_off(tmp_path: Path) -> None:
    config = _config(tmp_path)  # no auto_transcript_project
    _write_channels(config, [{"handle": "@Cava", "name": "Cava", "channel_id": "UC1"}])
    message = FakeMessage()

    asyncio.run(cmd_subscribed(FakeUpdate(message), FakeContext(config)))  # type: ignore[arg-type]

    assert "AUTO_TRANSCRIPT_PROJECT" in message.replies[0]


def test_subscribed_reports_a_corrupt_watch_list_instead_of_crashing(tmp_path: Path) -> None:
    config = _config(tmp_path)
    config.poller.channels_path.write_text("{not json")
    message = FakeMessage()

    asyncio.run(cmd_subscribed(FakeUpdate(message), FakeContext(config)))  # type: ignore[arg-type]

    assert "Couldn't read the list of watched channels" in message.replies[0]


def test_subscribed_survives_an_unusable_project_list(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Naming projects is display-only: a dead token downgrades to raw uuids rather
    than refusing to show which channels are watched."""
    config = _config(tmp_path, auto_transcript_project="inv-uuid")
    _write_channels(config, [{"handle": "@Cava", "name": "Cava", "channel_id": "UC1"}])
    context = FakeContext(config)
    monkeypatch.setattr(
        context.bot_data["claude_client"],
        "list_projects",
        lambda: (_ for _ in ()).throw(AuthError("no token")),
    )
    message = FakeMessage()

    asyncio.run(cmd_subscribed(FakeUpdate(message), context))  # type: ignore[arg-type]

    text = message.replies[0]
    assert '<a href="https://www.youtube.com/channel/UC1">Cava</a>' in text
    assert "<b>inv-uuid (default) — 1</b>" in text  # unresolvable, so the raw value stands in


# --- /subscribe ----------------------------------------------------------------------


def test_subscribe_without_arguments_explains_itself(tmp_path: Path) -> None:
    message = FakeMessage()
    context = FakeContext(_config(tmp_path), args=[])

    asyncio.run(cmd_subscribe(FakeUpdate(message), context))  # type: ignore[arg-type]

    assert "/subscribe @veritasium" in message.replies[0]


def test_subscribe_rejects_a_link_that_isnt_youtube(tmp_path: Path) -> None:
    message = FakeMessage()
    context = FakeContext(_config(tmp_path), args=["https://example.com/x"])

    asyncio.run(cmd_subscribe(FakeUpdate(message), context))  # type: ignore[arg-type]

    assert "doesn't look like a YouTube link" in message.replies[-1]


def test_subscribe_reports_a_project_list_network_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(tmp_path)
    _patch_resolution(monkeypatch, ResolvedChannel("@Cava", "José Luis Cava", "UC1"))
    message = FakeMessage()
    context = FakeContext(config, args=["https://www.youtube.com/watch?v=abc"])

    def fail() -> list[dict]:
        raise RequestException("Claude unavailable")

    monkeypatch.setattr(context.bot_data["claude_client"], "list_projects", fail)

    asyncio.run(cmd_subscribe(FakeUpdate(message), context))  # type: ignore[arg-type]

    assert "Couldn't reach Claude to load your projects" in message.replies[-1]
    assert "subscribe_7" not in context.user_data


def _patch_resolution(monkeypatch: pytest.MonkeyPatch, resolved: ResolvedChannel) -> None:
    monkeypatch.setattr("knowledger.bot.resolve_subscription", lambda url, proxy: resolved)


def test_subscribe_offers_a_project_picker_with_a_default_row(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(tmp_path, auto_transcript_project="inv-uuid")
    _patch_resolution(monkeypatch, ResolvedChannel("@Cava", "José Luis Cava", "UC1"))
    message = FakeMessage(message_id=42)
    context = FakeContext(config, args=["https://www.youtube.com/watch?v=abc"])

    asyncio.run(cmd_subscribe(FakeUpdate(message), context))  # type: ignore[arg-type]

    assert "José Luis Cava" in message.replies[-1]
    assert _callbacks(message.markups[-1]) == [
        "sub:default:42",
        "sub:inv-uuid:42",
        "sub:gym-uuid:42",
    ]
    assert context.user_data["subscribe_42"].channel_id == "UC1"


def test_subscribe_recognises_a_channel_already_watched(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = _config(tmp_path, auto_transcript_project="inv-uuid")
    _write_channels(config, [{"handle": "@Cava", "name": "Cava", "channel_id": "UC1"}])
    _patch_resolution(monkeypatch, ResolvedChannel("@Cava", "José Luis Cava", "UC1"))
    message = FakeMessage()
    context = FakeContext(config, args=["https://www.youtube.com/watch?v=abc"])

    asyncio.run(cmd_subscribe(FakeUpdate(message), context))  # type: ignore[arg-type]

    assert "Already watching <b>Cava</b> (@Cava)" in message.replies[-1]
    assert message.markups[-1] is None  # no picker; nothing to choose


# --- picker callback ------------------------------------------------------------------


def _select(config: Config, choice: str, resolved: ResolvedChannel) -> FakeQuery:
    query = FakeQuery(f"sub:{choice}:42")
    context = FakeContext(config)
    context.user_data["subscribe_42"] = resolved
    asyncio.run(handle_subscribe_selection(FakeUpdate(query=query), context))  # type: ignore[arg-type]
    return query


def test_selecting_a_project_writes_the_channel(tmp_path: Path) -> None:
    config = _config(tmp_path, auto_transcript_project="inv-uuid", poll_interval=1800)

    query = _select(config, "gym-uuid", ResolvedChannel("@Rosa", "Dr. La Rosa", "UC2"))

    assert json.loads(config.poller.channels_path.read_text()) == [
        {"handle": "@Rosa", "name": "Dr. La Rosa", "channel_id": "UC2", "project": "gym-uuid"},
    ]
    assert "✅ Watching <b>Dr. La Rosa</b> (@Rosa)." in query.edits[-1]
    assert "New videos go to <b>Exercise</b>" in query.edits[-1]
    assert "within 30 min" in query.edits[-1]


def test_selecting_the_default_inherits_the_global_project(tmp_path: Path) -> None:
    config = _config(tmp_path, auto_transcript_project="inv-uuid")

    query = _select(config, "default", ResolvedChannel("@Rosa", "Dr. La Rosa", "UC2"))

    assert json.loads(config.poller.channels_path.read_text()) == [
        {"handle": "@Rosa", "name": "Dr. La Rosa", "channel_id": "UC2"},
    ]
    assert "New videos go to <b>Investments</b>" in query.edits[-1]


def test_selection_appends_to_an_existing_watch_list(tmp_path: Path) -> None:
    config = _config(tmp_path, auto_transcript_project="inv-uuid")
    _write_channels(config, [{"handle": "@Cava", "name": "Cava", "channel_id": "UC1"}])

    _select(config, "default", ResolvedChannel("@Rosa", "Dr. La Rosa", "UC2"))

    assert [c["handle"] for c in json.loads(config.poller.channels_path.read_text())] == [
        "@Cava",
        "@Rosa",
    ]


def test_selecting_a_project_still_warns_when_auto_upload_is_off(tmp_path: Path) -> None:
    """Without AUTO_TRANSCRIPT_PROJECT the poller task never starts, so picking an
    explicit project for the channel doesn't get it uploaded either."""
    config = _config(tmp_path)  # no auto_transcript_project

    query = _select(config, "gym-uuid", ResolvedChannel("@Rosa", "Dr. La Rosa", "UC2"))

    assert "✅ Watching <b>Dr. La Rosa</b> (@Rosa)." in query.edits[-1]
    assert "AUTO_TRANSCRIPT_PROJECT" in query.edits[-1]


def test_selection_after_a_restart_asks_for_the_command_again(tmp_path: Path) -> None:
    """user_data is in-memory only, so a tap on yesterday's picker has nothing to add."""
    query = FakeQuery("sub:gym-uuid:42")
    context = FakeContext(_config(tmp_path))

    asyncio.run(handle_subscribe_selection(FakeUpdate(query=query), context))  # type: ignore[arg-type]

    assert "older message" in query.edits[-1]
    assert not (tmp_path / "channels.json").exists()


def test_more_reveals_every_project_without_writing_anything(tmp_path: Path) -> None:
    config = _config(
        tmp_path,
        auto_transcript_project="inv-uuid",
        whitelist=frozenset({"Investments"}),
    )
    query = FakeQuery("sub:more:42")
    context = FakeContext(config)
    context.user_data["subscribe_42"] = ResolvedChannel("@Rosa", "Dr. La Rosa", "UC2")

    asyncio.run(handle_subscribe_selection(FakeUpdate(query=query), context))  # type: ignore[arg-type]

    assert _callbacks(query.markups[-1]) == ["sub:default:42", "sub:inv-uuid:42", "sub:gym-uuid:42"]
    assert not config.poller.channels_path.exists()
    assert "subscribe_42" in context.user_data  # still waiting for a real choice


def test_more_reports_a_project_list_network_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    query = FakeQuery("sub:more:42")
    context = FakeContext(_config(tmp_path))

    def fail() -> list[dict]:
        raise RequestException("Claude unavailable")

    monkeypatch.setattr(context.bot_data["claude_client"], "list_projects", fail)

    asyncio.run(handle_subscribe_selection(FakeUpdate(query=query), context))  # type: ignore[arg-type]

    assert "Couldn't reach Claude to load your projects" in query.edits[-1]
    assert query.markups == []


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))


# --- /unsubscribe --------------------------------------------------------------------

_BEN = {"handle": "@BenFelixCSI", "name": "Ben Felix", "channel_id": "UCben", "project": "inv-uuid"}
_DAN = {"handle": "@DanBacon_", "name": "Dan Bacon", "channel_id": "UCdan"}
_HAND_ADDED = {"handle": "@NewOne", "name": "New One", "channel_id": None}


def test_unsubscribe_reports_an_empty_watch_list(tmp_path: Path) -> None:
    message = FakeMessage()
    asyncio.run(cmd_unsubscribe(FakeUpdate(message), FakeContext(_config(tmp_path))))  # type: ignore[arg-type]

    assert message.replies == ["Not watching any channels."]
    assert message.markups == [None]


def test_unsubscribe_offers_one_button_per_channel_sorted_by_name(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _write_channels(config, [_DAN, _HAND_ADDED, _BEN])
    message = FakeMessage()

    asyncio.run(cmd_unsubscribe(FakeUpdate(message), FakeContext(config)))  # type: ignore[arg-type]

    markup = message.markups[0]
    assert markup is not None
    assert [row[0].text for row in markup.inline_keyboard] == ["Ben Felix", "Dan Bacon", "New One"]
    # An entry without a backfilled id is still removable, by its handle.
    assert _callbacks(markup) == ["unsub:UCben", "unsub:UCdan", "unsub:@NewOne"]


def test_unsubscribe_tap_removes_only_that_channel(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _write_channels(config, [_BEN, _DAN, _HAND_ADDED])
    query = FakeQuery("unsub:UCdan")

    asyncio.run(handle_unsubscribe_selection(FakeUpdate(query=query), FakeContext(config)))  # type: ignore[arg-type]

    # Untouched entries round-trip exactly, including the null id of the hand-added one.
    assert json.loads(config.poller.channels_path.read_text()) == [_BEN, _HAND_ADDED]
    assert "Stopped watching" in query.edits[0]
    assert "Dan Bacon" in query.edits[0]


def test_unsubscribe_tap_removes_a_channel_by_handle_when_it_has_no_id(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _write_channels(config, [_BEN, _HAND_ADDED])

    update = FakeUpdate(query=FakeQuery("unsub:@NewOne"))

    asyncio.run(handle_unsubscribe_selection(update, FakeContext(config)))  # type: ignore[arg-type]

    assert json.loads(config.poller.channels_path.read_text()) == [_BEN]


def test_unsubscribe_second_tap_on_the_same_picker_changes_nothing(tmp_path: Path) -> None:
    config = _config(tmp_path)
    _write_channels(config, [_BEN])
    query = FakeQuery("unsub:UCdan")

    asyncio.run(handle_unsubscribe_selection(FakeUpdate(query=query), FakeContext(config)))  # type: ignore[arg-type]

    assert json.loads(config.poller.channels_path.read_text()) == [_BEN]
    assert query.edits == ["That channel is no longer on the watch list."]


def test_unsubscribe_reports_a_corrupt_watch_list_instead_of_crashing(tmp_path: Path) -> None:
    config = _config(tmp_path)
    config.poller.channels_path.write_text("{ not json")
    query = FakeQuery("unsub:UCdan")

    asyncio.run(handle_unsubscribe_selection(FakeUpdate(query=query), FakeContext(config)))  # type: ignore[arg-type]

    assert "check the logs" in query.edits[0]
    assert config.poller.channels_path.read_text() == "{ not json"
