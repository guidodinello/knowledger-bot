from collections import defaultdict
from collections.abc import Awaitable, Callable, Hashable
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import TYPE_CHECKING

from logger import get_logger
from telegram import Bot

from .config import Config
from .telegram_format import (
    NO_PREVIEW,
    PARSE_MODE,
    cap_entries,
    cap_message,
    cap_plain_message,
    esc,
    fmt_days,
)
from .transcript import SETUP_REASONS, UNPLAYABLE_GIVE_UP_AFTER, FailureReason

if TYPE_CHECKING:
    from .bot import BotApp

logger = get_logger(__name__)

# Per explanation, so one long group can't push the others out of a Telegram message.
_MAX_VIDEOS_PER_EXPLANATION = 5


async def notify(
    app: BotApp,
    config: Config,
    text: str,
    *,
    parse_mode: str | None = PARSE_MODE,
) -> bool:
    return await broadcast(app.bot, config, text, parse_mode=parse_mode)


async def broadcast(
    bot: Bot,
    config: Config,
    text: str,
    *,
    parse_mode: str | None = PARSE_MODE,
) -> bool:
    """Send to every allowed user, and return whether anyone received it. Defaults to HTML
    so callers get links and emphasis without restating the parse mode; pass None for text
    that was not built with the telegram_format helpers. Messages are capped here because
    send failures are intentionally best-effort and an over-long broadcast must not
    disappear."""
    text = cap_plain_message(text) if parse_mode is None else cap_message(text)
    received = False
    for uid in config.telegram.allowed_user_ids:
        try:
            await bot.send_message(
                chat_id=uid,
                text=text,
                parse_mode=parse_mode,
                # Broadcasts now carry video links; without this Telegram attaches a
                # preview card for the first one — a large thumbnail under the weekly
                # digest for whichever video happens to be listed first.
                link_preview_options=NO_PREVIEW,
            )
            received = True
        except Exception:
            logger.warning("Failed to notify user %d", uid, exc_info=True)
    return received


async def notify_chat(app: BotApp, chat_id: int, text: str) -> bool:
    """Tell one chat how its video ended. `text` is HTML, from telegram_format.

    Best effort, because the video is already dealt with by now: a message that can't be
    sent must not look like a failed upload, or stop the videos after it. Returns whether
    it was delivered."""
    try:
        await app.bot.send_message(
            chat_id,
            text,
            parse_mode=PARSE_MODE,
            link_preview_options=NO_PREVIEW,
        )
    except Exception:
        logger.warning("Failed to notify chat %d", chat_id, exc_info=True)
        return False
    return True


@dataclass(frozen=True, slots=True)
class ListedVideo:
    """A video in one retry list. The same video can wait in the poller's list and in the
    blocked list of several projects, and each of those is reported on its own."""

    list_name: str
    video_id: str


class CheckProblem(Enum):
    """A problem that belongs to no video."""

    LIST_REFUSED = auto()  # channels.json, or some of its rows, can't be used
    CHECK_FAILED = auto()  # the poller's check stopped halfway
    TOKEN_DEAD = auto()
    CLAUDE_REFUSED = auto()  # the project list was refused, and not because of the token


@dataclass(slots=True)
class ReportedFailures:
    """What the user has already been told, so that a failure repeating at every check is
    one message and not one per check. In memory only: after a restart, a problem that is
    still there is reported once more.

    One instance is shared by the three loops and the chat handlers. A setup problem
    belongs to no video, so it is reported once for all of them."""

    _marks: set[tuple[ListedVideo | None, FailureReason]] = field(default_factory=set)
    # Apart from the marks above, because a fetch that works says nothing about these.
    _check_problems: dict[CheckProblem, Hashable] = field(default_factory=dict)

    def add_check_problem(self, problem: CheckProblem, details: Hashable = None) -> bool:
        """Mark as reported. False if it already was with the same details."""
        if problem in self._check_problems and self._check_problems[problem] == details:
            return False
        self._check_problems[problem] = details
        return True

    def has_check_problem(self, problem: CheckProblem) -> bool:
        return problem in self._check_problems

    def discard_check_problem(self, problem: CheckProblem) -> None:
        """It's solved, or its message reached nobody."""
        self._check_problems.pop(problem, None)

    @staticmethod
    def _mark_for(
        video: ListedVideo,
        reason: FailureReason,
    ) -> tuple[ListedVideo | None, FailureReason]:
        return (None if reason in SETUP_REASONS else video, reason)

    def add(self, video: ListedVideo, reason: FailureReason) -> bool:
        """Mark as reported. False if it already was, so there's nothing to send."""
        mark = self._mark_for(video, reason)
        if mark in self._marks:
            return False
        self._marks.add(mark)
        return True

    def discard(self, video: ListedVideo, reason: FailureReason) -> None:
        self._marks.discard(self._mark_for(video, reason))

    def setup_works(self) -> None:
        """A fetch got as far as asking YouTube, whatever the answer was."""
        self._marks = {mark for mark in self._marks if mark[1] not in SETUP_REASONS}

    def fetch_works(self, video: ListedVideo) -> None:
        """Keeps PROCESSING_CRASHED: when the step after the fetch crashes at every check,
        the fetch works at every check."""
        self.setup_works()
        self._marks = {
            mark
            for mark in self._marks
            if mark[0] != video or mark[1] is FailureReason.PROCESSING_CRASHED
        }

    def forget(self, video: ListedVideo) -> None:
        """The video left its list."""
        self._marks = {mark for mark in self._marks if mark[0] != video}


async def report_check_problem(
    app: BotApp,
    config: Config,
    reported: ReportedFailures,
    problem: CheckProblem,
    text: str,
    details: Hashable = None,
) -> None:
    """One message until it's solved, or until its details change. A message that reached
    nobody is sent again at the next check.

    Marked before sending, so that loops that find the same problem together send it once."""
    if reported.add_check_problem(problem, details) and not await notify(app, config, text):
        reported.discard_check_problem(problem)


@dataclass(frozen=True, slots=True)
class NewFailure:
    """A failure marked in ReportedFailures whose message is still to be sent."""

    video: ListedVideo
    subject_line: str  # HTML, from telegram_format.subject()
    reason: FailureReason
    explanation: str  # plain text


def _videos_message(failures: list[NewFailure]) -> str:
    by_explanation: dict[tuple[FailureReason, str], list[list[str]]] = defaultdict(list)
    for failure in failures:
        key = (failure.reason, failure.explanation)
        by_explanation[key].append([f"• {failure.subject_line}"])
    one = len(failures) == 1
    lines = [f"⚠️ I couldn't save {'this video' if one else 'these videos'}"]
    for (reason, explanation), entries in by_explanation.items():
        limit = (
            f" I'll keep trying for up to {fmt_days(UNPLAYABLE_GIVE_UP_AFTER)}."
            if reason is FailureReason.UNPLAYABLE
            else ""
        )
        lines += ["", f"{esc(explanation)}.{limit}"]
        lines += cap_entries(entries, _MAX_VIDEOS_PER_EXPLANATION)
    if any(reason is not FailureReason.UNPLAYABLE for reason, _ in by_explanation):
        subject_and_verb = "It stays" if one else "They stay"
        lines += ["", f"{subject_and_verb} queued and I'll keep trying."]
    return "\n".join(lines)


async def report_failures(
    app: BotApp,
    config: Config,
    reported: ReportedFailures,
    failures: list[NewFailure],
    send: Callable[[str], Awaitable[bool]],
) -> None:
    """One message for all the videos that started failing in a check, through `send`. A
    setup problem isn't about one chat's videos, so it goes to every user instead.

    A message that reached nobody is unmarked, so the next check reports it again."""
    setup = [f for f in failures if f.reason in SETUP_REASONS]
    videos = [f for f in failures if f.reason not in SETUP_REASONS]
    for failure in setup:
        text = f"⚠️ {esc(failure.explanation)}. Nothing is lost, and I'll carry on once it's fixed."
        if not await notify(app, config, text):
            reported.discard(failure.video, failure.reason)
    if videos and not await send(cap_message(_videos_message(videos))):
        for failure in videos:
            reported.discard(failure.video, failure.reason)
