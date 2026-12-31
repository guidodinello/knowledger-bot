"""What the loops do when claude.ai turns the bot away: look before paying for a transcript,
tell the user once, and start again as soon as there's a new token."""

import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from curl_cffi.requests.exceptions import RequestException
from logger import get_logger

from .claude_client import AuthError, ClaudeClient, Project, UnreadableOrgError
from .config import Config
from .notify import notify, report_check_problem
from .reported import CheckProblem, ReportedFailures
from .telegram_format import code
from .upload_service import Refusal, refusal_of
from .waiting import WaitReason

if TYPE_CHECKING:
    from .bot import BotApp

logger = get_logger(__name__)

_DEAD_TOKEN_MESSAGE = (
    "⚠️ Saving is paused: your Claude session token has expired.\n\n"
    f"Send a new one to {code('POST /update-token')} and I'll carry on by myself. Nothing is "
    "lost in the meantime: everything that's waiting stays queued (see /inqueue)."
)

# Why a video waits when claude.ai refuses the project list. That isn't about one project.
LISTING_REFUSALS = {
    Refusal.PROJECT: WaitReason.LISTING_REFUSED,
    Refusal.BLOCK: WaitReason.CLAUDE_BLOCKED,
}


@dataclass(frozen=True, slots=True)
class Look:
    """What look_before_fetching() found out."""

    refusal: Refusal | None = None  # fetch nothing in this check
    # A project that isn't here doesn't exist. None if claude.ai didn't answer.
    fresh_projects: list[Project] | None = None


async def report_dead_token(
    app: BotApp,
    config: Config,
    client: ClaudeClient,
    reported: ReportedFailures,
) -> None:
    """One message, whichever loop finds out first. None if a new token has arrived since the
    request that was refused: it has already started another check."""
    if not client.current_token_was_refused:
        logger.info("The refused token has been replaced; not reporting it")
        return
    await report_check_problem(app, config, reported, CheckProblem.TOKEN_DEAD, _DEAD_TOKEN_MESSAGE)


async def listing_refused(
    app: BotApp,
    config: Config,
    client: ClaudeClient,
    reported: ReportedFailures,
    error: AuthError,
) -> Look:
    """Reports a dead token. The caller reports any other refusal, because only it knows how long
    its videos have been waiting."""
    refusal = refusal_of(error)
    logger.warning("claude.ai refused the project list (%s); fetching nothing", refusal.name)
    if refusal is Refusal.TOKEN:
        await report_dead_token(app, config, client, reported)
    return Look(refusal)


async def look_before_fetching(
    app: BotApp,
    config: Config,
    client: ClaudeClient,
    reported: ReportedFailures,
    *,
    is_anything_due: bool,
) -> Look:
    """Ask claude.ai for the project list, so that no transcript is paid for while it can't be
    saved. For a refusal, see listing_refused().

    With nothing due it only asks if the user was told that the token is dead. Without that,
    the next dead token would look like the one already reported.

    When claude.ai can't be reached, the check goes on with the last project list, unless the
    token was dead the last time. With no list either, the RequestException propagates, because
    asking again would be a second request.

    An UnreadableOrgError is claude.ai answering, so it ends a dead token. There's no list to go
    on with then."""
    if not is_anything_due and not reported.has_check_problem(CheckProblem.TOKEN_DEAD):
        return Look()
    try:
        projects = await asyncio.to_thread(client.fetch_projects)
    except AuthError as e:
        return await listing_refused(app, config, client, reported, e)
    except UnreadableOrgError:
        # The token works, but nothing can be saved, so "Token accepted" would be untrue.
        if reported.has_check_problem(CheckProblem.TOKEN_DEAD):
            reported.discard_check_problem(CheckProblem.TOKEN_DEAD)
            reported.save()
        if not is_anything_due:
            return Look()
        raise  # a failed check like any other
    except RequestException:
        if reported.has_check_problem(CheckProblem.TOKEN_DEAD):
            logger.warning("Could not reach claude.ai, and the token was dead; fetching nothing")
            return Look(Refusal.TOKEN)
        if not client.has_projects:
            raise
        logger.warning("Could not reach claude.ai; going on with the last project list")
        return Look()
    reported.listing_works()
    if reported.has_check_problem(CheckProblem.TOKEN_DEAD):
        reported.discard_check_problem(CheckProblem.TOKEN_DEAD)
        reported.save()  # before the message, so that a crash can't repeat it
        await notify(app, config, "✅ Token accepted — saving has resumed.")
    return Look(fresh_projects=projects)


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
