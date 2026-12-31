"""One bad video must not stop the others, and must be reported once (#137).

Both retry loops run for real here, against a fake claude.ai and a fake Telegram. Only
`fetch_transcript` is scripted, per video. Rules both loops share run against each of them.
"""

import asyncio
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import cast
from unittest.mock import patch

import pytest
from claude_client import CloudflareChallengeError, ForbiddenError
from curl_cffi.requests.exceptions import RequestException
from telegram.ext import Application

from knowledger.claude_client import AuthError, ClaudeClient
from knowledger.config import (
    ClaudeSettings,
    Config,
    LoggerConfig,
    PollerSettings,
    StorageSettings,
    TelegramSettings,
)
from knowledger.pending_transcripts import (
    PendingTranscript,
    PendingTranscriptStore,
    drain_pending_transcripts,
)
from knowledger.persistence import PersistenceError
from knowledger.poller import PendingVideo, PollerState, TranscriptPoller
from knowledger.queue import Queue, build_auth_fallback_entry
from knowledger.queue_processor import QueueProcessor, check_queue
from knowledger.reported import ReportedFailures
from knowledger.transcript import (
    FailureReason,
    TranscriptSetupError,
    TranscriptTransportError,
    TranscriptUnavailable,
    TranscriptUnexpectedError,
    TranscriptUnplayable,
)

PRIVATE = "This video is private"


def _ago(**kwargs: float) -> str:
    return (datetime.now(UTC) - timedelta(**kwargs)).isoformat()


class Clock:
    """The bot's idea of now. Saved dates don't move with it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        clock = self
        self.ahead = timedelta(0)

        class Now(datetime):
            @classmethod
            def now(cls, tz: tzinfo | None = None) -> datetime:  # type: ignore[override]
                return datetime.now(tz) + clock.ahead

        for module in ("bot", "notify", "pending_transcripts", "poller", "queue_processor"):
            monkeypatch.setattr(f"knowledger.{module}.datetime", Now)

    def wait(self, **kwargs: float) -> None:
        self.ahead += timedelta(**kwargs)


class FakeBot:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []
        self.is_down = False

    async def send_message(self, chat_id: int, text: str, **_options: object) -> None:
        if self.is_down:
            raise RuntimeError("Telegram is not ready")
        self.sent.append((chat_id, text))

    @property
    def texts(self) -> list[str]:
        return [text for _, text in self.sent]


class FakeApp:
    def __init__(self) -> None:
        self.bot = FakeBot()


class FakeClaudeClient:
    has_projects = True

    def __init__(self) -> None:
        self.saved: list[str] = []
        self.doc_names: dict[str, list[str]] = {}  # by project
        self.texts: dict[str, str] = {}  # by document name, for the ones that have one
        self.deletes_fail_with: Exception | None = None
        self.crashes_on = ""
        self.uploads_fail = False
        self.token_is_dead = False
        self.refuses_with: AuthError | None = None  # what every project answers
        self.listing_fails_with: Exception | None = None
        self.looks = 0  # requests for the project list
        self.projects = [
            {"uuid": "p", "name": "Proj"},
            {"uuid": "p1", "name": "One"},
            {"uuid": "p2", "name": "Two"},
        ]

    @property
    def current_token_was_refused(self) -> bool:
        return self.token_is_dead or type(self.refuses_with) is AuthError

    def list_projects(self) -> list[dict]:
        # Answers with a dead token too: a running bot has the list cached.
        return self.projects

    def fetch_projects(self) -> list[dict]:
        self.looks += 1
        if self.token_is_dead:
            raise AuthError("expired")
        if self.listing_fails_with is not None:
            raise self.listing_fails_with
        return self.list_projects()

    def list_docs(self, project_id: str) -> list[dict]:
        self._check_token()
        return [
            {"uuid": name, "file_name": name, "content": self.texts.get(name)}
            for name in self.doc_names.get(project_id, [])
        ]

    def upload_content(self, project_id: str, content: str, file_name: str) -> None:
        self._check_token()
        if self.uploads_fail:
            raise RequestException("claude.ai is having a bad day")
        if self.crashes_on and self.crashes_on in file_name:
            raise KeyError("a bug nobody expected")
        self.saved.append(content)
        self.doc_names.setdefault(project_id, []).append(file_name)
        self.texts[file_name] = content

    def delete_doc(self, project_id: str, doc_uuid: str) -> None:
        self._check_token()
        if self.deletes_fail_with is not None:
            raise self.deletes_fail_with
        self.doc_names[project_id].remove(doc_uuid)

    def _check_token(self) -> None:
        if self.token_is_dead:
            raise AuthError("expired")
        if self.refuses_with is not None:
            raise self.refuses_with


@dataclass(slots=True)
class World:
    tmp_path: Path
    clock: Clock
    app: FakeApp = field(default_factory=FakeApp)
    client: FakeClaudeClient = field(default_factory=FakeClaudeClient)
    reported: ReportedFailures = field(init=False)
    # What fetching each video raises; a video that isn't here has a transcript.
    errors: dict[str, Exception] = field(default_factory=dict)
    fetched: list[str] = field(default_factory=list)  # each request to YouTube
    # One of each for every loop, as in the bot.
    processor: QueueProcessor = field(init=False)
    blocked_list: PendingTranscriptStore = field(init=False)

    def __post_init__(self) -> None:
        self.restart()

    def restart(self) -> None:
        """What a new process finds: only the files."""
        self.reported = ReportedFailures.load(self.config.storage.reported_file)
        self.blocked_list = PendingTranscriptStore(
            path=self.config.storage.pending_transcripts_file,
        )
        self.processor = QueueProcessor(self.queue, self.reported, self.blocked_list)

    @property
    def config(self) -> Config:
        return Config(
            logger=LoggerConfig(),
            telegram=TelegramSettings(bot_token="x", allowed_user_ids=frozenset({1})),
            claude=ClaudeSettings(session_token="x"),
            storage=StorageSettings(data_dir=self.tmp_path),
            poller=PollerSettings(channels_path=self.tmp_path / "channels.json"),
        )

    def fetch(self, video_id: str, *_args: object, **_kwargs: object) -> str:
        self.fetched.append(video_id)
        if video_id in self.errors:
            raise self.errors[video_id]
        return f"text of {video_id}"

    @property
    def queue(self) -> Queue:
        return Queue(path=self.config.storage.queue_file)


class PollerLoop:
    def __init__(self, world: World) -> None:
        self.world = world
        self.state = PollerState.load(world.config.storage.poller_state_file)
        self.poller = TranscriptPoller(
            app=cast(Application, world.app),
            config=world.config,
            client=cast(ClaudeClient, world.client),
            queue=world.queue,
            channels=[],
            state=self.state,
            default_project="Proj",
            reported=world.reported,
            blocked_list=world.blocked_list,
            wake_up=asyncio.Event(),
        )

    def put(self, *video_ids: str, waiting_since: str | None = None) -> None:
        since = waiting_since or _ago(hours=30)
        self.state.pending += [
            PendingVideo(
                channel_id="c",
                video_id=v,
                title=f"Title {v}",
                channel_name="Ch",
                published=_ago(days=30),
                first_seen=since,
            )
            for v in video_ids
        ]
        self.state.save()  # or a restart before the first check would find nothing

    def set_waiting_since(self, when: str) -> None:
        self.state.pending = [replace(v, first_seen=when) for v in self.state.pending]

    async def run_once(self) -> None:
        await self.poller._tick()

    def check(self) -> None:
        asyncio.run(self.run_once())

    @property
    def waiting(self) -> list[str]:
        # From the file: that's what a restart would find.
        return [v.video_id for v in PollerState.load(self.state.path).pending]


class BlockedListLoop:
    def __init__(self, world: World) -> None:
        self.world = world
        self.store = world.blocked_list

    def put(
        self,
        *video_ids: str,
        waiting_since: str | None = None,
        chat_id: int = 1,
        project_id: str = "p",
        file_name: str | None = None,
        overwrite_doc_uuid: str | None = None,
    ) -> None:
        for v in video_ids:
            self.store.add(
                PendingTranscript(
                    chat_id=chat_id,
                    project_id=project_id,
                    video_id=v,
                    file_name=file_name or f"Doc Title {v}",
                    video_title=f"Title {v}",
                    queued_at=waiting_since or _ago(hours=30),
                    channel_name="Ch",
                    overwrite_doc_uuid=overwrite_doc_uuid,
                ),
            )

    def set_waiting_since(self, when: str) -> None:
        entries = self.store.load()
        self.store._save([replace(e, queued_at=when) for e in entries])

    async def run_once(self) -> None:
        await drain_pending_transcripts(
            cast(Application, self.world.app),
            self.world.config,
            cast(ClaudeClient, self.world.client),
            self.world.queue,
            self.world.processor,
            self.store,
            self.world.reported,
        )

    def check(self) -> None:
        asyncio.run(self.run_once())

    @property
    def waiting(self) -> list[str]:
        return [e.video_id for e in self.store.load()]


class QueueLoop:
    def __init__(self, world: World) -> None:
        self.world = world

    def put(
        self,
        *video_ids: str,
        file_name: str | None = None,
        overwrite_doc_uuid: str | None = None,
    ) -> None:
        for v in video_ids:
            self.world.queue.enqueue(
                build_auth_fallback_entry(
                    project_id="p",
                    video_id=v,
                    file_name=file_name or f"Queued Title {v}",
                    transcript=f"text of {v}",
                    chat_id=1,
                    video_title=f"Title {v}",
                    channel_name="Ch",
                    overwrite_doc_uuid=overwrite_doc_uuid,
                ),
            )

    async def run_once(self) -> None:
        await check_queue(
            cast(Application, self.world.app),
            self.world.config,
            self.world.processor,
            cast(ClaudeClient, self.world.client),
            self.world.reported,
        )

    def check(self) -> None:
        asyncio.run(self.run_once())

    @property
    def waiting(self) -> list[str]:
        return [e.video_id for e in self.world.queue.peek()]


Loop = PollerLoop | BlockedListLoop


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    world = World(tmp_path, Clock(monkeypatch))
    with (
        patch("knowledger.poller.fetch_transcript", world.fetch),
        patch("knowledger.pending_transcripts.fetch_transcript", world.fetch),
    ):
        yield world


@pytest.fixture
def poller(world: World) -> PollerLoop:
    return PollerLoop(world)


@pytest.fixture
def blocked_list(world: World) -> BlockedListLoop:
    return BlockedListLoop(world)


@pytest.fixture(params=[PollerLoop, BlockedListLoop], ids=["poller", "blocked-list"])
def loop(request: pytest.FixtureRequest, world: World) -> Loop:
    make: Callable[[World], Loop] = request.param
    return make(world)


# --- Both loops ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [TranscriptUnexpectedError("bad"), RuntimeError("not even a TranscriptError")],
    ids=["ours", "unknown"],
)
def test_bad_video_does_not_stop_the_later_ones(world: World, loop: Loop, error: Exception) -> None:
    loop.put("bad", "good1", "good2")
    world.errors["bad"] = error

    loop.check()

    assert world.client.saved == ["text of good1", "text of good2"]
    assert loop.waiting == ["bad"]


def test_repeating_failure_is_reported_once(world: World, loop: Loop) -> None:
    loop.put("bad")
    world.errors["bad"] = TranscriptUnexpectedError("bad")

    for _ in range(3):
        loop.check()

    assert len(world.app.bot.sent) == 1
    text = world.app.bot.texts[0]
    assert "I couldn't save this video" in text
    assert "Title bad" in text
    assert "It stays queued and I'll keep trying." in text


def test_videos_failing_together_share_one_message(world: World, loop: Loop) -> None:
    loop.put("bad1", "bad2")
    world.errors = {v: TranscriptUnexpectedError(v) for v in ("bad1", "bad2")}

    loop.check()

    assert len(world.app.bot.sent) == 1
    text = world.app.bot.texts[0]
    assert "I couldn't save these videos" in text
    assert "Title bad1" in text
    assert "Title bad2" in text
    assert text.count("Something unexpected") == 1


def test_failure_that_comes_back_is_reported_again(world: World, loop: Loop) -> None:
    """The fetch worked in between, so this is news. The upload fails then, or the video
    would have left the list."""
    loop.put("bad")
    world.errors["bad"] = TranscriptUnexpectedError("bad")
    loop.check()
    del world.errors["bad"]
    world.client.crashes_on = "Title bad"
    loop.check()
    world.app.bot.sent.clear()
    world.errors["bad"] = TranscriptUnexpectedError("bad")

    loop.check()

    assert len(world.app.bot.sent) == 1


def test_crash_while_saving_is_reported_once_and_skips_nobody(world: World, loop: Loop) -> None:
    """The fetch works at every check here, which must not count as "fixed"."""
    loop.put("bad", "good")
    world.client.crashes_on = "Title bad"

    for _ in range(3):
        loop.check()

    assert world.client.saved == ["text of good"]
    assert loop.waiting == ["bad"]
    assert len([t for t in world.app.bot.texts if "went wrong with this video" in t]) == 1


def test_report_that_never_arrived_is_sent_again(world: World, loop: Loop) -> None:
    loop.put("bad")
    world.errors["bad"] = TranscriptUnexpectedError("bad")
    world.app.bot.is_down = True
    loop.check()
    world.app.bot.is_down = False

    loop.check()
    loop.check()

    assert len(world.app.bot.sent) == 1


def test_bad_cookies_file_is_one_message_and_loses_nothing(world: World, loop: Loop) -> None:
    videos = ["v1", "v2", "v3"]
    loop.put(*videos)
    world.errors = {v: TranscriptSetupError(v, FailureReason.BAD_COOKIES) for v in videos}

    loop.check()
    loop.check()

    assert loop.waiting == videos
    assert len(world.app.bot.sent) == 1
    assert "cookies file" in world.app.bot.texts[0]

    world.errors.clear()
    loop.check()
    assert loop.waiting == []
    assert len(world.client.saved) == 3


REFUSALS = [
    pytest.param(
        ForbiddenError("no"),
        "claude.ai refused this project",
        timedelta(0),
        id="project",
    ),
    pytest.param(
        CloudflareChallengeError("no", status_code=403),
        "Something blocked the way to claude.ai",
        timedelta(days=2),
        id="block",
    ),
]


@pytest.mark.parametrize(("refusal", "reason", "said_after"), REFUSALS)
def test_refusal_that_is_not_about_the_token_does_not_ask_for_one(
    world: World,
    loop: Loop,
    refusal: AuthError,
    reason: str,
    said_after: timedelta,
) -> None:
    loop.put("v")
    world.client.refuses_with = refusal

    loop.check()

    queue = QueueLoop(world)
    assert queue.waiting == ["v"]
    assert len(world.app.bot.texts) == (0 if said_after else 1)

    world.clock.ahead += said_after
    queue.check()
    queue.check()

    [text] = world.app.bot.texts
    assert reason in text
    assert "Title v" in text
    assert "It stays queued and I'll keep trying." in text
    assert "token" not in text


def test_persistence_error_is_still_fatal(world: World, loop: Loop) -> None:
    loop.put("v1", "v2")
    world.errors["v1"] = PersistenceError(Path("state.json"), "disk full")

    with pytest.raises(PersistenceError):
        loop.check()

    assert world.client.saved == []


def test_blocked_video_is_never_given_up_on(world: World, loop: Loop) -> None:
    """A block must not be mistaken for a video without captions."""
    loop.put("v", waiting_since=_ago(days=90))
    world.errors["v"] = TranscriptTransportError("v")

    for _ in range(3):
        loop.check()
        world.clock.wait(days=30)

    assert loop.waiting == ["v"]
    [text] = world.app.bot.texts
    assert "YouTube blocked the transcript request" in text
    assert "I'll keep trying" in text


def test_video_that_no_longer_exists_leaves_with_a_message(world: World, loop: Loop) -> None:
    loop.put("gone")
    world.errors["gone"] = TranscriptUnavailable("gone", FailureReason.VIDEO_GONE)
    loop.check()
    world.clock.wait(days=3)

    loop.check()

    assert loop.waiting == []
    assert len(world.app.bot.sent) == 1
    assert "no longer available" in world.app.bot.texts[0]
    assert "captions" not in world.app.bot.texts[0]


def test_private_video_is_one_warning_and_then_one_goodbye(world: World, loop: Loop) -> None:
    loop.put("private", waiting_since=_ago(days=4))
    world.errors["private"] = TranscriptUnplayable("private", PRIVATE)

    loop.check()
    loop.check()
    assert loop.waiting == ["private"]
    assert len(world.app.bot.sent) == 1
    assert PRIVATE in world.app.bot.texts[0]
    assert "for up to 14 days" in world.app.bot.texts[0]

    loop.set_waiting_since(_ago(days=14, minutes=1))
    loop.check()
    loop.check()
    assert loop.waiting == []
    assert len(world.app.bot.sent) == 2
    assert "I waited 14 days, so I've stopped trying." in world.app.bot.texts[1]


def test_changing_youtube_words_are_not_a_new_failure(world: World, loop: Loop) -> None:
    loop.put("live", waiting_since=_ago(days=4))
    for days in (6, 5, 4):
        words = f"This live event will begin in {days} days."
        world.errors["live"] = TranscriptUnplayable("live", words)
        loop.check()

    assert len(world.app.bot.sent) == 1


def test_youtube_words_cannot_break_the_message_markup(world: World, loop: Loop) -> None:
    loop.put("v", waiting_since=_ago(days=4))
    world.errors["v"] = TranscriptUnplayable("v", "Blocked in <country> by A&B")

    loop.check()

    assert "Blocked in &lt;country&gt; by A&amp;B" in world.app.bot.texts[0]


def test_many_failures_still_fit_with_their_closing_line(world: World, loop: Loop) -> None:
    videos = [f"v{i}" for i in range(60)]
    loop.put(*videos)
    world.errors = {v: TranscriptUnexpectedError(v) for v in videos}

    loop.check()

    text = world.app.bot.texts[0]
    assert "+55 more" in text
    assert text.endswith("I'll keep trying.\nSee /inqueue for everything that waits.")


def test_video_whose_upload_failed_is_saved_once_uploads_work(world: World, loop: Loop) -> None:
    loop.put("v")
    world.client.uploads_fail = True
    loop.check()
    world.client.uploads_fail = False

    loop.check()
    loop.check()

    assert world.client.saved == ["text of v"]


# --- The poller ----------------------------------------------------------------------


def test_scheduled_stream_that_airs_in_time_is_saved_without_a_warning(
    world: World,
    poller: PollerLoop,
) -> None:
    poller.put("live", waiting_since=_ago(hours=48))
    world.errors["live"] = TranscriptUnplayable("live", "This live event will begin in 1 day.")
    poller.check()
    assert world.app.bot.sent == []
    del world.errors["live"]

    poller.check()

    assert world.client.saved == ["text of live"]
    assert len(world.app.bot.sent) == 1
    assert "Auto-saved" in world.app.bot.texts[0]


def test_stream_first_seen_days_ago_still_gets_time_for_its_captions(
    world: World,
    poller: PollerLoop,
) -> None:
    """Counting only from first_seen, the 72h for captions would be over before it airs."""
    poller.put("live", waiting_since=_ago(days=6))
    world.errors["live"] = TranscriptUnplayable("live", "This live event will begin in 1 hour.")
    poller.check()
    world.errors["live"] = TranscriptUnavailable("live")
    poller.check()
    assert poller.waiting == ["live"]
    del world.errors["live"]

    poller.check()

    assert world.client.saved == ["text of live"]


def test_unreadable_publish_date_does_not_stop_the_others(
    world: World,
    poller: PollerLoop,
) -> None:
    poller.put("bad", "good")
    poller.state.pending[0] = replace(poller.state.pending[0], published="not a date")

    poller.check()
    poller.check()

    assert world.client.saved == ["text of good"]
    assert poller.waiting == ["bad"]
    about_the_bad_one = [t for t in world.app.bot.texts if "Title bad" in t]
    assert len(about_the_bad_one) == 1
    # Its transcript was never fetched, so the message can't say that saving it failed.
    assert "went wrong with this video" in about_the_bad_one[0]


# --- The blocked list ----------------------------------------------------------------


@pytest.mark.parametrize("queued_at", ["now", ""])
def test_unreadable_queue_date_keeps_retrying(
    world: World,
    blocked_list: BlockedListLoop,
    queued_at: str,
) -> None:
    blocked_list.put("private")
    blocked_list.set_waiting_since(queued_at)
    world.errors["private"] = TranscriptUnplayable("private", PRIVATE)

    blocked_list.check()

    assert blocked_list.waiting == ["private"]


def test_queue_date_without_a_timezone_still_counts(
    world: World,
    blocked_list: BlockedListLoop,
) -> None:
    long_ago = datetime.now(UTC).replace(tzinfo=None) - timedelta(days=20)
    blocked_list.put("private", waiting_since=long_ago.isoformat())
    world.errors["private"] = TranscriptUnplayable("private", PRIVATE)

    blocked_list.check()

    assert blocked_list.waiting == []


def test_each_chat_hears_about_its_own_videos(
    world: World,
    blocked_list: BlockedListLoop,
) -> None:
    """Same video, asked for in two chats and two projects: neither report hides the other."""
    blocked_list.put("bad", chat_id=1, project_id="p1")
    blocked_list.put("bad", chat_id=2, project_id="p2")
    world.errors["bad"] = TranscriptUnexpectedError("bad")

    blocked_list.check()
    blocked_list.check()

    assert sorted(chat_id for chat_id, _ in world.app.bot.sent) == [1, 2]


class Killed(BaseException):
    """The process is gone. Not an Exception, so nothing in the bot gets to react to it."""


@pytest.mark.parametrize("failure", [RequestException("claude.ai is down"), Killed()], ids=repr)
def test_overwrite_whose_upload_failed_does_not_need_youtube_again(
    world: World,
    blocked_list: BlockedListLoop,
    failure: BaseException,
) -> None:
    """The video can be gone by then."""
    world.client.doc_names["p"] = ["old copy"]
    blocked_list.put("v", overwrite_doc_uuid="old copy")
    with (
        patch.object(world.client, "upload_content", side_effect=failure),
        suppress(Killed),
    ):
        blocked_list.check()
    assert world.client.doc_names["p"] == ["old copy"]
    world.errors["v"] = TranscriptUnavailable("v", FailureReason.VIDEO_GONE)

    blocked_list.check()
    QueueLoop(world).check()

    assert world.client.saved == ["text of v"]
    assert not any("nothing to save" in text for text in world.app.bot.texts)


def test_blocked_overwrite_is_confirmed_once(world: World, blocked_list: BlockedListLoop) -> None:
    world.client.doc_names["p"] = ["old copy"]
    blocked_list.put("v", overwrite_doc_uuid="old copy")

    blocked_list.check()
    QueueLoop(world).check()

    assert world.client.doc_names["p"] == ["Doc Title v"]
    assert blocked_list.waiting == []
    [text] = world.app.bot.texts
    assert "Saved — the transcript came through" in text


@pytest.mark.parametrize(("refusal", "reason", "said_after"), REFUSALS)
def test_blocked_overwrite_that_is_refused_says_why(
    world: World,
    blocked_list: BlockedListLoop,
    refusal: AuthError,
    reason: str,
    said_after: timedelta,
) -> None:
    blocked_list.put("v", overwrite_doc_uuid="old copy")
    world.client.refuses_with = refusal

    blocked_list.check()

    [entry] = world.queue.peek()
    assert (entry.overwrite_doc_uuid, entry.upload_attempts) == ("old copy", 1)

    if said_after:  # as for a new video, because the old copy is still there
        world.clock.ahead += said_after - timedelta(minutes=5)
        QueueLoop(world).check()
        assert world.app.bot.texts == []
        world.clock.wait(minutes=5)
        QueueLoop(world).check()

    [text] = world.app.bot.texts
    assert reason in text
    assert "copies" not in text
    assert "token" not in text


@pytest.mark.parametrize(
    ("overwrite_doc_uuid", "confirmation"),
    [(None, "Already in <b>Proj</b>"), ("gone", "Already replaced in <b>Proj</b>")],
    ids=["new", "overwrite"],
)
def test_blocked_video_that_is_already_there_is_confirmed(
    world: World,
    blocked_list: BlockedListLoop,
    overwrite_doc_uuid: str | None,
    confirmation: str,
) -> None:
    world.client.upload_content("p", "text of v", "Doc Title v")
    blocked_list.put("v", overwrite_doc_uuid=overwrite_doc_uuid)

    blocked_list.check()
    blocked_list.check()

    [text] = world.app.bot.texts
    assert confirmation in text
    assert "Title v" in text
    assert blocked_list.waiting == []


@pytest.mark.parametrize("list_fails", [False, True])
def test_blocked_overwrite_of_a_copy_that_is_gone_does_not_cancel_a_pending_delete(
    world: World,
    blocked_list: BlockedListLoop,
    list_fails: bool,
) -> None:
    """The transcript of an old request arrives while the copy after it can't be deleted."""
    QueueLoop(world).put("v", overwrite_doc_uuid="second copy")
    world.client.doc_names["p"] = ["second copy", "Doc Title v"]
    blocked_list.put("v", overwrite_doc_uuid="first copy")
    if list_fails:
        no_list = patch.object(world.client, "list_docs", side_effect=RequestException("no"))
        with no_list:
            blocked_list.check()
    else:
        blocked_list.check()

    [entry] = world.queue.peek()
    assert entry.overwrite_doc_uuid == "second copy"
    assert world.client.saved == []


def test_blocked_overwrite_with_no_copy_left_is_saved(
    world: World,
    blocked_list: BlockedListLoop,
) -> None:
    blocked_list.put("v", overwrite_doc_uuid="gone")

    blocked_list.check()

    assert world.client.saved == ["text of v"]
    [text] = world.app.bot.texts
    assert "✅ Saved" in text
    assert world.queue.peek() == []


# --- The two loops together ----------------------------------------------------------


def test_bad_cookies_file_is_one_message_across_both_loops(
    world: World,
    poller: PollerLoop,
    blocked_list: BlockedListLoop,
) -> None:
    poller.put("v1")
    blocked_list.put("v2")
    world.errors = {v: TranscriptSetupError(v, FailureReason.BAD_COOKIES) for v in ("v1", "v2")}

    for _ in range(2):
        poller.check()
        blocked_list.check()

    assert len(world.app.bot.sent) == 1


def test_cookies_file_breaking_a_second_time_is_reported_again(
    world: World,
    poller: PollerLoop,
) -> None:
    poller.put("v")
    broken = TranscriptSetupError("v", FailureReason.BAD_COOKIES)
    world.errors["v"] = broken
    poller.check()
    world.errors["v"] = TranscriptTransportError("v")  # the file loads again
    poller.check()
    world.errors["v"] = broken

    poller.check()

    assert len(world.app.bot.sent) == 2


# --- A dead token, then a good one ---------------------------------------------------


def _everything_the_bot_does_by_itself(poller: PollerLoop, blocked_list: BlockedListLoop) -> None:
    """With no command from the owner."""
    QueueLoop(poller.world).check()
    poller.check()
    blocked_list.check()


def _run_retry_queue(world: World) -> None:
    """What /refresh and a new token do."""
    QueueLoop(world).check()


def _meet_a_dead_token(world: World, poller: PollerLoop) -> None:
    """One poller check of a due video while the token is dead. It works again afterwards."""
    poller.put("v")
    world.client.token_is_dead = True
    poller.check()
    world.client.token_is_dead = False


def test_video_met_with_a_dead_token_is_saved_without_a_command(
    world: World,
    poller: PollerLoop,
    blocked_list: BlockedListLoop,
) -> None:
    _meet_a_dead_token(world, poller)

    _everything_the_bot_does_by_itself(poller, blocked_list)
    assert world.client.saved == ["text of v"]

    _run_retry_queue(world)
    assert world.client.saved == ["text of v"]


def test_video_met_with_a_dead_token_is_saved_once_when_refresh_comes_first(
    world: World,
    poller: PollerLoop,
    blocked_list: BlockedListLoop,
) -> None:
    _meet_a_dead_token(world, poller)

    _run_retry_queue(world)
    _everything_the_bot_does_by_itself(poller, blocked_list)

    assert world.client.saved == ["text of v"]


def test_poller_does_not_cancel_an_overwrite_that_is_waiting(
    world: World,
    poller: PollerLoop,
) -> None:
    """The poller finds the copy to be replaced, which isn't the new one."""
    name = f"Youtube - Ch - Title v - {_ago(days=30)[:10]}"
    world.client.doc_names["p"] = [name]
    queue = QueueLoop(world)
    queue.put("v", file_name=name, overwrite_doc_uuid=name)
    poller.put("v")

    poller.check()

    assert poller.waiting == []
    assert queue.waiting == ["v"]


def test_upload_that_keeps_failing_ends_in_one_message(world: World, loop: Loop) -> None:
    """However many checks fail before that: what counts is the time."""
    loop.put("v", waiting_since=_ago(days=1))
    world.client.uploads_fail = True

    for _ in range(30):
        loop.check()
    assert world.app.bot.texts == []

    world.clock.wait(hours=24)
    loop.check()
    loop.check()

    [text] = world.app.bot.texts
    assert "The upload to claude.ai keeps failing" in text
    assert "Title v" in text
