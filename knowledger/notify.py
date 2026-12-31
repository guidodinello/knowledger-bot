from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from logger import get_logger
from telegram import Bot

from .config import Config
from .reported import CheckProblem, ListedVideo, ReportedFailures
from .telegram_format import (
    NO_PREVIEW,
    PARSE_MODE,
    cap_entries,
    cap_message,
    cap_plain_message,
    esc,
    fmt_days,
)
from .transcript import SETUP_REASONS
from .waiting import EXPLANATIONS, RULES, Reason, Scope, Verdict, WaitReason, parse_date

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


async def report_check_problem(
    app: BotApp,
    config: Config,
    reported: ReportedFailures,
    problem: CheckProblem,
    text: str,
    details: str = "",
) -> None:
    """One message until it's solved, or until its details change. A message that reached
    nobody is sent again at the next check.

    Marked before sending, so that loops that find the same problem together send it once."""
    if not reported.add_check_problem(problem, details):
        return
    if await notify(app, config, text):
        reported.delivered({problem})
    else:
        reported.discard_check_problem(problem)


@dataclass(frozen=True, slots=True)
class Failure:
    """One video that couldn't be saved in this check."""

    video: ListedVideo
    subject_line: str  # HTML, from telegram_format.subject()
    saved_date: str  # when it joined its list, as the file has it
    reason: Reason
    explanation: str  # plain text with no final period
    about: str = ""  # which project or document, for the reasons about one
    chat_id: int | None = None  # who asked for it; None if it wasn't a chat


def _waiting_time(failure: Failure, now: datetime) -> str:
    """Only for the reasons that are reported late: for the others it says nothing useful. It
    doesn't say how long the problem has lasted, which the date can't tell."""
    since = parse_date(failure.saved_date)
    if since is None:
        return " — I can't read since when it waits"
    return f" — waiting for {fmt_days(now - since)}" if RULES[failure.reason].warn_after else ""


def _is_about_a_replacement(failure: Failure) -> bool:
    """These have a message of their own, because the video may be saved."""
    return failure.reason is WaitReason.OVERWRITE_UNFINISHED


def _videos_message(failures: list[Failure], now: datetime) -> str:
    """All of them about a replacement, or none."""
    by_explanation: dict[tuple[Reason, str], list[Failure]] = defaultdict(list)
    for failure in failures:
        by_explanation[failure.reason, failure.explanation].append(failure)
    one = len(failures) == 1
    verb = "finish replacing" if _is_about_a_replacement(failures[0]) else "save"
    lines = [f"⚠️ I couldn't {verb} {'this video' if one else 'these videos'}"]
    has_no_limit = False
    for (reason, explanation), group in by_explanation.items():
        limit = RULES[reason].give_up_after
        if limit is None or any(parse_date(f.saved_date) is None for f in group):
            has_no_limit = True
            keep_trying = ""
        else:
            keep_trying = f" I'll keep trying for up to {fmt_days(limit)}."
        entries = [[f"• {f.subject_line}{_waiting_time(f, now)}"] for f in group]
        lines += ["", f"{esc(explanation)}.{keep_trying}"]
        lines += cap_entries(entries, _MAX_VIDEOS_PER_EXPLANATION)
    if has_no_limit:
        subject_and_verb = "It stays" if one else "They stay"
        lines += ["", f"{subject_and_verb} queued and I'll keep trying."]
    if len(failures) > _MAX_VIDEOS_PER_EXPLANATION:
        lines.append("See /inqueue for everything that waits.")
    return "\n".join(lines)


async def report_failures(
    app: BotApp,
    config: Config,
    reported: ReportedFailures,
    failures: list[Failure],
) -> None:
    """Report the failures of a check that waited long enough and that the user doesn't know
    about, in as few messages as possible. A message that reached nobody is sent again by the
    next check.

    A problem of one video goes to the chat that asked for it. The ones that several videos
    share, whoever asked for them, go to every user."""
    now = datetime.now(UTC)
    new = [
        f
        for f in failures
        if reported.verdict(f.video, f.reason, f.saved_date, now) is not Verdict.KEEP
        and not reported.is_reported(f.reason, f.video, f.about)
    ]
    messages: list[tuple[list[Failure], str, int | None]] = []  # None: every user
    # Broken settings are not about the videos that ran into them, so these aren't named.
    for reason in dict.fromkeys(f.reason for f in new if f.reason in SETUP_REASONS):
        text = f"⚠️ {esc(EXPLANATIONS[reason])}. Nothing is lost, and I'll carry on once it's fixed."
        messages.append(([f for f in new if f.reason is reason], text, None))
    by_chat: dict[tuple[int | None, bool], list[Failure]] = defaultdict(list)
    for failure in new:
        if failure.reason not in SETUP_REASONS:
            is_about_one = RULES[failure.reason].scope is Scope.VIDEO
            chat_id = failure.chat_id if is_about_one else None
            by_chat[chat_id, _is_about_a_replacement(failure)].append(failure)
    for (chat_id, _), group in by_chat.items():
        messages.append((group, cap_message(_videos_message(group, now)), chat_id))

    # All of them before the first message goes out, because the other loops run meanwhile.
    marked = [
        ({m for f in group for m in reported.mark(f.reason, f.video, f.about)}, text, chat_id)
        for group, text, chat_id in messages
    ]
    for marks, text, chat_id in marked:
        if await (
            notify(app, config, text) if chat_id is None else notify_chat(app, chat_id, text)
        ):
            reported.delivered(marks)
        else:
            reported.undelivered(marks)
