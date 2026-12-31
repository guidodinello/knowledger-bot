"""What the loops do when claude.ai turns the bot away: look before paying for a transcript,
tell the user once, and start again as soon as there's a new token."""

import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from curl_cffi.requests.exceptions import RequestException
from logger import get_logger

from .claude_client import AuthError, ClaudeClient
from .config import Config
from .notify import CheckProblem, ReportedFailures, notify, report_check_problem
from .telegram_format import code
from .upload_service import REFUSAL_HEADLINES, Refusal, refusal_of

if TYPE_CHECKING:
    from .bot import BotApp

logger = get_logger(__name__)

_DEAD_TOKEN_MESSAGE = (
    "⚠️ Saving is paused: your Claude session token has expired.\n\n"
    f"Send a new one to {code('POST /update-token')} and I'll carry on by myself. Nothing is "
    "lost in the meantime: everything that's waiting stays queued (see /inqueue)."
)


# The list isn't about one project, so REFUSAL_HEADLINES doesn't fit when it is refused.
LISTING_REFUSED_HEADLINES = {
    Refusal.PROJECT: "claude.ai refused to list your projects",
    Refusal.BLOCK: REFUSAL_HEADLINES[Refusal.BLOCK],
}


async def report_dead_token(app: BotApp, config: Config, reported: ReportedFailures) -> None:
    """One message, whichever loop finds out first."""
    await report_check_problem(app, config, reported, CheckProblem.TOKEN_DEAD, _DEAD_TOKEN_MESSAGE)


async def look_before_fetching(
    app: BotApp,
    config: Config,
    client: ClaudeClient,
    reported: ReportedFailures,
    *,
    is_anything_due: bool,
) -> Refusal | None:
    """Ask claude.ai for the project list, so that no transcript is paid for while it can't be
    saved. Returns why claude.ai refused, which the user knows by then, or None to go on.

    With nothing due it only asks if the user was told that the token is dead. Without that,
    the next dead token would look like the one already reported.

    When claude.ai can't be reached, the check goes on with the last project list. With no list
    either, the RequestException propagates, because asking again would be a second request."""
    if not is_anything_due and not reported.has_check_problem(CheckProblem.TOKEN_DEAD):
        return None
    try:
        await asyncio.to_thread(client.fetch_projects)
    except AuthError as e:
        refusal = refusal_of(e)
        logger.warning("claude.ai refused the project list (%s); fetching nothing", refusal.name)
        if refusal is Refusal.TOKEN:
            await report_dead_token(app, config, reported)
        else:
            text = (
                f"⚠️ {LISTING_REFUSED_HEADLINES[refusal]}\n\nSaving is paused. Nothing is lost, and "
                "I'll try again by myself at every check."
            )
            problem = CheckProblem.CLAUDE_REFUSED
            await report_check_problem(app, config, reported, problem, text, refusal)
        return refusal
    except RequestException:
        if not client.has_projects:
            raise
        logger.warning("Could not reach claude.ai; going on with the last project list")
        return None
    reported.discard_check_problem(CheckProblem.CLAUDE_REFUSED)
    if reported.has_check_problem(CheckProblem.TOKEN_DEAD):
        reported.discard_check_problem(CheckProblem.TOKEN_DEAD)
        await notify(app, config, "✅ Token accepted — saving has resumed.")
    return None


@dataclass(frozen=True, slots=True)
class WakeUps:
    """Starts the next check of the loops that fetch transcripts right away. One event for each
    loop, because each clears its own."""

    poller: asyncio.Event = field(default_factory=asyncio.Event)
    blocked_list: asyncio.Event = field(default_factory=asyncio.Event)

    def wake_all(self) -> None:
        self.poller.set()
        self.blocked_list.set()


async def wait_for_next_check(wake_up: asyncio.Event, seconds: float) -> None:
    """Clear `wake_up` before a check and not after it, so that a token arriving in the middle
    causes another check."""
    with suppress(TimeoutError):
        await asyncio.wait_for(wake_up.wait(), seconds)
