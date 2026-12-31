"""The one rule for unfinished work: given why something waits and since when, keep waiting,
warn, or give up. Every time limit is here. The retry queue, the blocked list, the poller's list
and /inqueue all ask it."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum, auto

from .telegram_format import fmt_days
from .transcript import EXPLANATIONS as FETCH_EXPLANATIONS
from .transcript import FailureReason


class WaitReason(Enum):
    """Why something waits, when it isn't about getting a transcript."""

    PROJECT_GONE = auto()  # a fresh project list doesn't have it
    PROJECT_REFUSED = auto()
    LISTING_REFUSED = auto()  # claude.ai refused the project list itself
    CLAUDE_BLOCKED = auto()  # Cloudflare or a proxy answered, and not claude.ai
    UPLOAD_FAILING = auto()
    # claude.ai accepted the new copy, and it can't be found or the old one can't be deleted. The
    # version before used this name for any overwrite that was waiting.
    OVERWRITE_UNFINISHED = auto()
    FEED_FAILING = auto()  # a watched channel's feed, or its id, can't be read


Reason = FailureReason | WaitReason


class Verdict(Enum):
    KEEP = auto()
    WARN = auto()
    GIVE_UP = auto()


class Scope(Enum):
    """What one message covers while the problem lasts."""

    VIDEO = auto()
    PROJECT = auto()
    CHANNEL = auto()
    EVERYTHING = auto()


class Clock(Enum):
    """What the limits are counted from."""

    SAVED_DATE = auto()  # when the entry joined its list
    # YouTube's first answer that there's no transcript, since the last time it gave one or
    # wouldn't play the video. A scheduled stream's captions can only come after it airs, and that
    # can happen while the bot is off, blocked or without a token. The saved date would leave it
    # no time then.
    FIRST_NO_TRANSCRIPT = auto()
    # The next two are for problems that can start when the entry is already days old. Its own
    # date would turn one bad answer into a warning.
    FIRST_BLOCK = auto()  # by YouTube, since its last answer about the video
    # Until the video leaves its list, so the failures needn't be in a row. Every check fetches
    # again before uploading, so if a failed fetch ended it, it could start over forever.
    FIRST_FAILED_UPLOAD = auto()


@dataclass(frozen=True, slots=True)
class Rule:
    warn_after: timedelta | None  # None: only the end is worth a message
    give_up_after: timedelta | None = None  # None: never
    scope: Scope = Scope.VIDEO
    clock: Clock = Clock.SAVED_DATE


_AT_ONCE = timedelta(0)
# Captions can take a day or more, and a deleted video can be a passing wrong answer.
_NO_TRANSCRIPT = Rule(
    warn_after=None,
    give_up_after=timedelta(days=3),
    clock=Clock.FIRST_NO_TRANSCRIPT,
)
# Never given up on: a temporary block must not be mistaken for a video without captions.
_YOUTUBE_BLOCK = Rule(timedelta(days=2), scope=Scope.EVERYTHING, clock=Clock.FIRST_BLOCK)

RULES: dict[Reason, Rule] = {
    FailureReason.NO_CAPTIONS: _NO_TRANSCRIPT,
    FailureReason.VIDEO_GONE: _NO_TRANSCRIPT,
    FailureReason.AGE_RESTRICTED: _NO_TRANSCRIPT,
    FailureReason.BLOCKED: _YOUTUBE_BLOCK,
    FailureReason.NO_ANSWER: _YOUTUBE_BLOCK,
    # Every scheduled stream starts out like this.
    FailureReason.UNPLAYABLE: Rule(timedelta(days=3), give_up_after=timedelta(days=14)),
    FailureReason.UNEXPECTED: Rule(_AT_ONCE),
    FailureReason.PROCESSING_CRASHED: Rule(_AT_ONCE),
    FailureReason.BAD_COOKIES: Rule(_AT_ONCE, scope=Scope.EVERYTHING),
    FailureReason.BAD_PROXY: Rule(_AT_ONCE, scope=Scope.EVERYTHING),
    WaitReason.PROJECT_GONE: Rule(_AT_ONCE, scope=Scope.PROJECT),
    WaitReason.PROJECT_REFUSED: Rule(_AT_ONCE, scope=Scope.PROJECT),
    WaitReason.LISTING_REFUSED: Rule(_AT_ONCE, scope=Scope.EVERYTHING),
    WaitReason.CLAUDE_BLOCKED: Rule(
        timedelta(days=2),
        scope=Scope.EVERYTHING,
        clock=Clock.FIRST_FAILED_UPLOAD,
    ),
    WaitReason.UPLOAD_FAILING: Rule(
        timedelta(hours=24),
        scope=Scope.EVERYTHING,
        clock=Clock.FIRST_FAILED_UPLOAD,
    ),
    # Sooner than the others, because Claude may be reading both copies meanwhile.
    WaitReason.OVERWRITE_UNFINISHED: Rule(timedelta(hours=6), clock=Clock.FIRST_FAILED_UPLOAD),
    WaitReason.FEED_FAILING: Rule(timedelta(hours=24), scope=Scope.CHANNEL),
}

# Like the ones for a transcript: plain text with no final period.
EXPLANATIONS: dict[Reason, str] = {
    **FETCH_EXPLANATIONS,
    WaitReason.PROJECT_GONE: "Its project isn't in your Claude account",
    WaitReason.PROJECT_REFUSED: "claude.ai refused this project",
    WaitReason.LISTING_REFUSED: "claude.ai refused to list your projects",
    WaitReason.CLAUDE_BLOCKED: "Something blocked the way to claude.ai",
    WaitReason.UPLOAD_FAILING: "The upload to claude.ai keeps failing",
    # Says no more than this because /inqueue also shows it for what the version before noted.
    WaitReason.OVERWRITE_UNFINISHED: "The replacement isn't finished",
    WaitReason.FEED_FAILING: "The channel's feed can't be read",
}


def farewell(reason: Reason, explanation: str) -> str:
    """How the message that gives up on a video explains it. Plain text."""
    limit = RULES[reason].give_up_after
    if limit is None:
        raise ValueError(f"{reason.name} is never given up on")
    waited = fmt_days(limit)
    if reason is FailureReason.NO_CAPTIONS:
        return f"Still no captions after {waited}, so I've stopped waiting for them."
    return f"{explanation}. I waited {waited}, so I've stopped trying."


def parse_date(saved: str) -> datetime | None:
    """A date from one of the lists, or None if it can't be read. UTC if it has no time zone."""
    try:
        date = datetime.fromisoformat(saved)
    except ValueError, TypeError:  # TypeError: the file has something other than text
        return None
    return date.replace(tzinfo=UTC) if date.tzinfo is None else date


def judge(reason: Reason, since: datetime | None, now: datetime) -> Verdict:
    """With no date there's no telling how long it has been: say so, and never give up."""
    if since is None:
        return Verdict.WARN
    rule = RULES[reason]
    waited = max(now - since, timedelta(0))  # negative if the clock was changed
    if rule.give_up_after is not None and waited >= rule.give_up_after:
        return Verdict.GIVE_UP
    if rule.warn_after is not None and waited >= rule.warn_after:
        return Verdict.WARN
    return Verdict.KEEP
