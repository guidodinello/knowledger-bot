import asyncio
import re
from collections import defaultdict
from collections.abc import Awaitable, Callable, Coroutine
from datetime import UTC, datetime
from functools import wraps
from typing import Any, TypedDict
from urllib.parse import quote

from curl_cffi.requests.exceptions import RequestException
from logger import get_logger
from telegram import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
    User,
)
from telegram.ext import (
    Application,
    CallbackContext,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    ExtBot,
    JobQueue,
    MessageHandler,
    filters,
)

from .claude_client import AuthError, ClaudeClient, Doc, Project
from .config import Config, load_persisted_projects
from .history import UploadRecord, record_upload
from .notify import ReportedFailures
from .pending_transcripts import (
    PendingTranscript,
    PendingTranscriptStore,
    token_expired_message,
)
from .persistence import PersistenceError
from .poller import UPLOAD_DELAY, Channel, PollerState, load_channels
from .queue import Queue, QueueEntry
from .queue_processor import DrainResult, QueueProcessor
from .subscriptions import (
    ResolvedChannel,
    SubscriptionError,
    add_subscription,
    find_subscription,
    remove_subscription,
    resolve_subscription,
    subscription_key,
)
from .telegram_format import (
    NO_PREVIEW,
    PARSE_MODE,
    blockquote,
    bold,
    cap_entries,
    cap_message,
    code,
    esc,
    fmt_age,
    fmt_days,
    fmt_ts,
    italic,
    link,
    subject,
    video_link,
)
from .transcript import (
    SETUP_REASONS,
    UNPLAYABLE_GIVE_UP_AFTER,
    TranscriptError,
    TranscriptUnavailable,
    TranscriptUnplayable,
    fetch_transcript,
)
from .upload_service import (
    AlreadyExists,
    DeferredForAuth,
    RetryPending,
    TranscriptUploadService,
    Uploaded,
)
from .youtube import (
    VideoMetadata,
    build_doc_name,
    extract_video_id,
    fetch_video_metadata,
    is_undated_doc_name,
)

logger = get_logger(__name__)


class BotData(TypedDict):
    config: Config
    claude_client: ClaudeClient
    queue: Queue
    queue_processor: QueueProcessor
    pending_transcripts: PendingTranscriptStore
    reported_failures: ReportedFailures


class PendingUpload(TypedDict):
    project_id: str
    file_name: str
    video_id: str
    channel_name: str
    video_title: str  # the real title; file_name is the derived doc name, not user-facing


CustomContext = CallbackContext[Any, dict[Any, Any], dict[Any, Any], BotData]
# What build_application() returns. With a bare Application, bot_data accepts any key.
BotApp = Application[
    ExtBot[None],
    CustomContext,
    dict[Any, Any],
    dict[Any, Any],
    BotData,
    JobQueue[Any],
]

# A video link, with or without "https://". Without it, the lookbehind leaves out hosts that only
# end like YouTube's, e-mail addresses and paths on other sites.
YOUTUBE_URL_PATTERN = (
    r"(?:https?://|(?<![\w.@/-]))"
    r"(?:(?:(?:www|m|music)\.)?youtube\.com/(?:watch|shorts/|live/)|youtu\.be/)\S+"
)


def _keyboard_for(
    projects: list[Project],
    msg_id: int | str,
    prefix: str = "",
) -> InlineKeyboardMarkup:
    """Every project, no "More..." row — used once the user has asked to see the full
    list, or when no whitelist is configured at all.

    `prefix` routes the callback to a different handler (see `_SUBSCRIBE_PREFIX`); the
    default empty prefix is the transcript-upload picker."""
    keyboard = [
        [InlineKeyboardButton(p["name"], callback_data=f"{prefix}{p['uuid']}:{msg_id}")]
        for p in projects
    ]
    return InlineKeyboardMarkup(keyboard)


def _build_keyboard(
    projects: list[Project],
    msg_id: int | str,
    whitelist: frozenset[str],
    prefix: str = "",
) -> InlineKeyboardMarkup:
    """Whitelist-filtered view, with a "More..." row when it hides any project — the
    caller wanting the unfiltered list uses `_keyboard_for` directly instead of passing
    an empty whitelist here."""
    if not whitelist:
        return _keyboard_for(projects, msg_id, prefix)
    visible = [p for p in projects if p["name"] in whitelist]
    keyboard = [
        [InlineKeyboardButton(p["name"], callback_data=f"{prefix}{p['uuid']}:{msg_id}")]
        for p in visible
    ]
    if len(visible) < len(projects):
        keyboard.append([InlineKeyboardButton("More...", callback_data=f"{prefix}more:{msg_id}")])
    return InlineKeyboardMarkup(keyboard)


# Shared error copy. These conditions surface from several handlers, and the recovery
# step is identical every time — stating it two different ways would be its own defect.
# The underlying exception is never shown: every site below already logs it, and a raw
# curl/HTTP string tells the reader nothing they can act on (UH33).
_AUTH_EXPIRED = (
    "Your Claude session token has expired, so I can't reach your projects. "
    "Update the token, then run /refresh."
)
_PROJECTS_UNREACHABLE = "Couldn't reach Claude to load your projects. Try again in a moment."
# Two variants rather than one shared string: the recovery step differs by flow, and
# telling someone in the subscribe flow to "send the link again" sends them somewhere
# that won't finish what they started.
_STALE_UPLOAD_SESSION = "That button belongs to an older message. Send the link again."
_STALE_SUBSCRIBE_SESSION = "That button belongs to an older message. Run /subscribe again."
_STALE_LIST_WARNING = (
    "⚠️ Your session token has expired, so this is the last project list I saw. "
    "Projects created since then won't be here."
)


async def _projects_for_picker(
    context: CustomContext,
    reply: Callable[[str], Awaitable[Any]],
) -> tuple[list[Project], str | None] | None:
    """The projects to offer in an inline picker, plus a caveat to show above it (None
    when the list is fresh). Returns None — after explaining why through `reply` — when
    there is nothing to show at all.

    The caveat is returned rather than sent here on purpose: callers render the picker
    by *editing* their status message, so a warning emitted as its own edit would be
    overwritten by the picker a moment later and the user would never see it."""
    try:
        projects = await asyncio.to_thread(context.bot_data["claude_client"].list_projects)
    except AuthError:
        try:
            projects = load_persisted_projects(context.bot_data["config"].storage.data_dir)
        except PersistenceError:
            logger.exception("Failed to load persisted project list")
            await reply(_AUTH_EXPIRED)
            return None
        if not projects:
            await reply(_AUTH_EXPIRED)
            return None
        return projects, _STALE_LIST_WARNING
    except RequestException:
        logger.exception("Failed to load project list for picker")
        await reply(_PROJECTS_UNREACHABLE)
        return None
    if not projects:
        await reply("No projects found. Run /refresh to reload them from Claude.")
        return None
    return projects, None


def _authenticated_user(update: Update, config: Config) -> User | None:
    user = update.effective_user
    if user is None or user.id not in config.telegram.allowed_user_ids:
        logger.warning("Unauthorized access attempt from user %s", user)
        return None
    return user


_AuthedHandler = Callable[[Update, CustomContext, User], Coroutine[Any, Any, None]]
_Handler = Callable[[Update, CustomContext], Coroutine[Any, Any, None]]


def _require_auth(handler: _AuthedHandler) -> _Handler:
    """Wraps a handler so it only ever runs for an allowed user, and passes that user
    to the handler explicitly (rather than leaving it to re-derive `update.effective_user`
    as `User | None`, which is always non-None at that point but not statically so).

    Explicitly typed (rather than left for inference) so callers — both python-telegram-bot's
    handler registration and direct calls like cmd_help -> cmd_start — see the wrapped
    two-argument signature, not the inner handler's three-argument one."""

    @wraps(handler)
    async def wrapper(update: Update, context: CustomContext) -> None:
        user = _authenticated_user(update, context.bot_data["config"])
        if user is None:
            if update.callback_query:
                await update.callback_query.answer("Access denied.")
            return
        await handler(update, context, user)

    return wrapper


# Single source of truth for the command list: both the /help text and Telegram's
# native command menu are derived from it, so the two can never drift. `usage` is the
# argument hint shown in /help only — set_my_commands takes the bare name.
_COMMANDS: list[tuple[str, str, str]] = [
    ("subscribe", "<link>", "watch a channel for new uploads"),
    ("subscribed", "", "list watched channels"),
    ("unsubscribe", "", "stop watching a channel"),
    ("inqueue", "", "what's waiting to upload"),
    ("refresh", "", "reload projects and retry the queue"),
    ("version", "", "show the running build and latest changes"),
    ("help", "", "show this message"),
]


def _help_text() -> str:
    """Bulleted because entries wrap at phone width, and an unbulleted wrap is
    indistinguishable from the next command — the bullet is what marks where one entry
    ends. Descriptions stay verb phrases: the same strings are Telegram's native command
    menu (see register_commands), where a bare noun reads as a label, not an action."""
    lines = ["Send me a YouTube URL and I'll save its transcript to a Claude project.", ""]
    for name, usage, description in _COMMANDS:
        command = f"/{name} {usage}".rstrip()
        lines.append(f"• {esc(command)} — {esc(description)}")
    return "\n".join(lines)


@_require_auth
async def cmd_start(update: Update, context: CustomContext, user: User) -> None:
    if update.message is None:
        return
    await update.message.reply_text(_help_text(), parse_mode=PARSE_MODE)


@_require_auth
async def cmd_help(update: Update, context: CustomContext, user: User) -> None:
    await cmd_start(update, context)


# Hardcoded rather than baked in beside GIT_SHA: a third build arg would have to be
# passed by both build paths (CI and deploy.sh), and the one that forgot would silently
# ship a broken link. The repo this bot is built from is not a per-deployment fact.
_REPO_URL = "https://github.com/guidodinello/knowledger-bot"


@_require_auth
async def cmd_version(update: Update, context: CustomContext, user: User) -> None:
    if update.message is None:
        return
    version = context.bot_data["config"].version
    if version.commit_sha is None:
        await update.message.reply_text(
            "This build wasn't stamped with a commit — it was most likely run from a "
            "working copy rather than a release image.",
        )
        return
    line = f"Running {link(version.commit_sha, f'{_REPO_URL}/commit/{version.commit_sha}')}"
    if version.commit_date:
        age = fmt_age(version.commit_date)
        committed = fmt_ts(version.commit_date)
        line += f", committed {esc(committed)}"
        if age:
            line += f" ({esc(age)})"
    lines = [line + "."]
    if version.changes:
        lines += ["", bold("Latest changes")]
    for change in version.changes:
        entry = f"• {esc(change.title)}"
        if change.pr is not None:
            entry += f" ({link(f'#{change.pr}', f'{_REPO_URL}/pull/{change.pr}')})"
        lines.append(entry)
    await update.message.reply_text(
        cap_message("\n".join(lines)),
        parse_mode=PARSE_MODE,
        link_preview_options=NO_PREVIEW,
    )


@_require_auth
async def cmd_refresh(update: Update, context: CustomContext, user: User) -> None:
    if update.message is None:
        return
    # One status message, edited in place as the work progresses, rather than a new
    # message per stage — otherwise the chat accumulates dead "Refreshing..." lines.
    status = await update.message.reply_text("Reloading your projects…")
    client = context.bot_data["claude_client"]
    client.invalidate_projects()
    try:
        projects = await asyncio.to_thread(client.list_projects)
    except AuthError:
        await status.edit_text(_AUTH_EXPIRED)
        return
    except Exception:
        logger.exception("Failed to refresh project list")
        await status.edit_text(
            "Couldn't reach Claude to reload your projects. Try /refresh again in a moment.",
        )
        return
    await status.edit_text(f"{len(projects)} project(s) loaded. Retrying the queue…")

    try:
        result = await context.bot_data["queue_processor"].drain(
            context.application,
            context.bot_data["config"],
            client,
        )
    except Exception:
        logger.exception("Queue drain failed")
        await status.edit_text(
            f"{len(projects)} project(s) loaded, but the queued uploads couldn't be "
            "retried. They're still queued — run /refresh again in a moment.",
        )
        return
    if result.uploaded or result.already_existed or result.failed_auth or result.failed_other:
        parts = [f"{result.uploaded} queued upload(s) saved"]
        if result.already_existed:
            parts.append(f"{result.already_existed} already existed")
        if result.failed_auth:
            parts.append(f"{result.failed_auth} still waiting on a valid token")
        if result.failed_other:
            parts.append(f"{result.failed_other} still failing — see /inqueue")
        await status.edit_text(f"{len(projects)} project(s) loaded. " + ", ".join(parts) + ".")
    else:
        await status.edit_text(f"{len(projects)} project(s) loaded. Nothing was queued.")


async def drain_queue(
    telegram_app: BotApp,
    config: Config,
    client: ClaudeClient,
    queue: Queue,
    processor: QueueProcessor | None = None,
) -> DrainResult:
    """Attempt every currently-queued entry once via QueueProcessor. In the running
    application, /refresh and the HTTP token-update drain always pass the SAME shared
    processor (see build_application / bot_data["queue_processor"]) so overlapping
    triggers cannot double-upload; a fresh throwaway processor is used only when none is
    supplied (e.g. direct/manual calls in tests)."""
    proc = processor if processor is not None else QueueProcessor(queue)
    return await proc.drain(telegram_app, config, client)


_INQUEUE_MAX_ENTRIES = 10  # per-section cap before a "+N more" trailer
_STUCK_MARKER = "🛑 "  # prefix for entries with upload_attempts > 0; matches the stuck alert


def _section_header(emoji: str, label: str, summary: str) -> str:
    """A section title that outranks the entries beneath it.

    HTML parse mode has no font sizes, so "make the header bigger" has to be spent on
    the two signals that do exist: caps on the label, and bold across the line. Caps are
    confined to the label — a shouted "1 WAITING TO UPLOAD" reads as an alarm."""
    return f"{emoji} {bold(f'{label.upper()} — {summary}')}"


@_require_auth
async def cmd_inqueue(update: Update, context: CustomContext, user: User) -> None:
    if update.message is None:
        return

    sections: list[list[str]] = []  # one block per non-empty subsystem
    footers: list[str] = []  # standing facts that are true even when nothing is queued
    problems: list[str] = []  # subsystems whose state we couldn't read at all

    # 🔁 Retry queue — QueueEntry: has upload_attempts and is the only section /refresh drains.
    queue: Queue = context.bot_data["queue"]
    retry_entries = queue.peek()
    if retry_entries:
        block = [_section_header("🔁", "Retry queue", f"{len(retry_entries)} queued")]
        entry_lines = []
        for e in retry_entries:
            marker = _STUCK_MARKER if e.upload_attempts else ""
            title = video_link(e.video_title, e.video_id)
            attempts = f" — {e.upload_attempts} failed attempts" if e.upload_attempts else ""
            detail = f"queued {fmt_ts(e.queued_at)}"
            if e.upload_attempts:
                detail += " — run /refresh to retry"
            entry_lines.append([f"• {marker}{title}{attempts}", f"  {italic(detail)}"])
        block.extend(blockquote(cap_entries(entry_lines, _INQUEUE_MAX_ENTRIES)))
        sections.append(block)

    # ⏳ Poller pending — PendingVideo: has upload_attempts and channel_name, no /refresh.
    state_path = context.bot_data["config"].storage.poller_state_file
    try:
        state = PollerState.load(state_path)
    except PersistenceError:
        logger.exception("Failed to read poller state")
        problems.append("⏳ Couldn't read the poller's state — check the logs.")
    else:
        if state.pending:
            block = [_section_header("⏳", "Poller", f"{len(state.pending)} waiting to upload")]
            entry_lines = []
            for v in state.pending:
                marker = _STUCK_MARKER if v.upload_attempts else ""
                title = video_link(v.title, v.video_id)
                attempts = f" — {v.upload_attempts} failed attempts" if v.upload_attempts else ""
                detail = f"  {italic(f'seen {fmt_ts(v.first_seen)}')}"
                entry_lines.append([f"• {marker}{title} — {esc(v.channel_name)}{attempts}", detail])
            block.extend(blockquote(cap_entries(entry_lines, _INQUEUE_MAX_ENTRIES)))
            sections.append(block)
        if state.seen:
            footers.append(f"{len(state.seen)} videos seen since the poller started.")

    # 📥 Transcripts to retry — PendingTranscript: has channel_name, no upload_attempts, no
    # /refresh hint (drained automatically by the periodic retrier, not by /refresh).
    try:
        pending_transcripts = context.bot_data["pending_transcripts"].load()
    except PersistenceError:
        logger.exception("Failed to read pending transcripts")
        problems.append("📥 Couldn't read the list of transcripts to retry — check the logs.")
    else:
        if pending_transcripts:
            block = [
                _section_header("📥", "Transcripts to retry", str(len(pending_transcripts))),
                # Outside the quote below: this is the section's standing instruction,
                # not one of the entries.
                "Retrying automatically; nothing to do.",
            ]
            block.extend(
                blockquote(
                    cap_entries(
                        [
                            [
                                f"• {video_link(t.video_title, t.video_id)} — "
                                f"{esc(t.channel_name)}",
                                f"  {italic(f'queued {fmt_ts(t.queued_at)}')}",
                            ]
                            for t in pending_transcripts
                        ],
                        _INQUEUE_MAX_ENTRIES,
                    ),
                ),
            )
            sections.append(block)

    # Empty state (UH35): say the useful thing once instead of printing three headers
    # whose only content is the word "empty".
    blocks = [*sections, *([p] for p in problems)]
    if not blocks:
        lines = ["✅ Nothing queued — everything's up to date."]
    else:
        # "Queue status" earns its place only as an umbrella over several sections. Above
        # a lone "⏳ POLLER — 1 waiting to upload" it's a second title for one thing.
        lines = ["📊 " + bold("Queue status")] if len(blocks) > 1 else []
        for block in blocks:
            if lines:
                lines.append("")  # one blank line between blocks, never two
            lines.extend(block)
    if footers:
        lines.append("")
        lines.extend(footers)

    await update.message.reply_text(
        cap_message("\n".join(lines).strip()),
        parse_mode=PARSE_MODE,
        link_preview_options=NO_PREVIEW,
    )


_SUBSCRIBE_PREFIX = "sub:"  # routes a project-picker callback to the subscribe handler
_SUBSCRIBE_DEFAULT = "default"  # picker choice: inherit AUTO_TRANSCRIPT_PROJECT


def _project_label(value: str, names: dict[str, str]) -> str:
    """Channel entries and AUTO_TRANSCRIPT_PROJECT may hold either a project name or a
    uuid — show the name where we can resolve one, the raw value otherwise.

    Name matching is case-insensitive, mirroring the poller's `_resolve_project`: two
    channels configured as "investments" and "Investments" resolve to the same project
    there, so they must land under the same heading here too."""
    if value in names:
        return names[value]
    target = value.lower()
    return next((name for name in names.values() if name.lower() == target), value)


async def _project_names(context: CustomContext) -> dict[str, str]:
    """uuid -> project name, best effort. Display-only, so every failure degrades to an
    empty mapping (callers fall back to printing the raw value) rather than an error:
    not being able to name a project is no reason to refuse to list the channels."""
    projects: list[Project] | None
    try:
        projects = await asyncio.to_thread(context.bot_data["claude_client"].list_projects)
    except AuthError, RequestException:
        logger.warning("Could not load the live project list for display", exc_info=True)
        try:
            projects = load_persisted_projects(context.bot_data["config"].storage.data_dir)
        except PersistenceError:
            logger.exception("Could not load the cached project list for display")
            projects = None
    return {p["uuid"]: p["name"] for p in projects or []}


def _channel_link(ch: Channel) -> str:
    """A watched channel, tappable — which is what lets the listing drop the `(@handle)`
    suffix that doubled every line's width. Prefers the canonical /channel/ URL; the
    handle is only a fallback for an entry whose id hasn't been backfilled yet.

    `safe="@/"` and not `safe="@"`: quote()'s `safe` *replaces* its `"/"` default rather
    than adding to it, and a handle is not always an `@name` — `extract_channel_handle`
    also yields the legacy `channel/UC…`, `c/Name` and `user/Name` forms, which
    `resolve_channel_id` stores verbatim. Percent-encoding that separator produces
    `youtube.com/channel%2FUC…`, a 404 — and on an un-backfilled entry this link is the
    only identity the channel has in the listing."""
    path = f"channel/{ch.channel_id}" if ch.channel_id else quote(ch.handle, safe="@/")
    return link(ch.name, f"https://www.youtube.com/{path}")


def _fmt_interval(seconds: float) -> str:
    minutes = max(1, round(seconds / 60))
    return f"{minutes // 60}h" if minutes >= 60 and minutes % 60 == 0 else f"{minutes} min"


def _fmt_upload_delay() -> str:
    """The poller's UPLOAD_DELAY is the authoritative definition — never restate it as a
    literal in user-facing copy, or the bot starts lying when the delay changes."""
    return _fmt_interval(UPLOAD_DELAY.total_seconds())


@_require_auth
async def cmd_subscribed(update: Update, context: CustomContext, user: User) -> None:
    if update.message is None:
        return

    config = context.bot_data["config"]
    try:
        channels = load_channels(config.poller.channels_path)
    except PersistenceError:
        logger.exception("Failed to read the channel list")
        await update.message.reply_text(
            "Couldn't read the list of watched channels — check the logs.",
        )
        return

    if not channels:
        await update.message.reply_text(
            "Not watching any channels yet.\n\n"
            "Add one with /subscribe followed by a link to any of its videos.",
        )
        return

    names = await _project_names(context)
    default = config.poller.auto_transcript_project
    default_label = _project_label(default, names) if default else None

    # Grouped by the *resolved* label, not the raw setting: one channel routed by uuid
    # and another by name to the same project belong under one heading, not under two
    # that happen to name the same place.
    groups: dict[str | None, list[Channel]] = defaultdict(list)
    for ch in channels:
        setting = ch.project or default
        groups[_project_label(setting, names) if setting else None].append(ch)

    plural = "" if len(channels) == 1 else "s"
    lines = [f"📺 {bold(f'Watching {len(channels)} channel{plural}')}", ""]
    # Biggest group first, alphabetical within a tie, unrouted channels last — they're
    # the ones needing attention, and last is where a reader stops.
    ordered = sorted(groups.items(), key=lambda g: (g[0] is None, -len(g[1]), g[0] or ""))
    for label, members in ordered:
        heading = "No project" if label is None else label
        if label is not None and label == default_label:
            heading += " (default)"
        lines.append(bold(f"{heading} — {len(members)}"))
        lines.extend(f"• {_channel_link(ch)}" for ch in members)
        lines.append("")
    if default:
        lines.append(
            f"Checked every {_fmt_interval(config.poller.poll_interval)}; "
            f"transcripts upload {_fmt_upload_delay()} after a video is published.",
        )
    else:
        lines.append(
            "⚠️ Auto-upload is off: no default project is configured "
            f"({code('AUTO_TRANSCRIPT_PROJECT')} is unset), so nothing here is being "
            "picked up.",
        )

    await update.message.reply_text(
        cap_message("\n".join(lines)),
        parse_mode=PARSE_MODE,
        # The channel names are links now, so without this Telegram hangs a preview
        # card for whichever channel happens to be listed first under the listing.
        link_preview_options=NO_PREVIEW,
    )


def _with_subscribe_default(
    keyboard: InlineKeyboardMarkup,
    projects: list[Project],
    msg_id: int | str,
    config: Config,
) -> InlineKeyboardMarkup:
    """Top a subscribe-flow project keyboard with the global-default choice."""
    rows = [list(row) for row in keyboard.inline_keyboard]
    default = config.poller.auto_transcript_project
    if default:
        names = {p["uuid"]: p["name"] for p in projects}
        rows.insert(
            0,
            [
                InlineKeyboardButton(
                    f"Default ({_project_label(default, names)})",
                    callback_data=f"{_SUBSCRIBE_PREFIX}{_SUBSCRIBE_DEFAULT}:{msg_id}",
                ),
            ],
        )
    return InlineKeyboardMarkup(rows)


def _subscribe_keyboard(
    projects: list[Project],
    msg_id: int | str,
    config: Config,
) -> InlineKeyboardMarkup:
    """Whitelist-filtered subscribe picker, including the global-default choice."""
    keyboard = _build_keyboard(
        projects,
        msg_id,
        config.telegram.project_whitelist,
        _SUBSCRIBE_PREFIX,
    )
    return _with_subscribe_default(keyboard, projects, msg_id, config)


def _all_subscribe_keyboard(
    projects: list[Project],
    msg_id: int | str,
    config: Config,
) -> InlineKeyboardMarkup:
    """Unfiltered subscribe picker shown after the user taps “More…”."""
    keyboard = _keyboard_for(projects, msg_id, _SUBSCRIBE_PREFIX)
    return _with_subscribe_default(keyboard, projects, msg_id, config)


@_require_auth
async def cmd_subscribe(update: Update, context: CustomContext, user: User) -> None:
    if update.message is None or context.user_data is None:
        return

    args = context.args or []
    if not args:
        await update.message.reply_text(
            "Send a link to any video from the channel — or the channel's @handle — and "
            "I'll watch it for new uploads.\n\n"
            "For example: /subscribe @veritasium",
        )
        return

    config = context.bot_data["config"]
    # One status message, edited in place through the lookup and into the picker, so the
    # chat doesn't accumulate a dead "Looking up..." line on every subscribe.
    status = await update.message.reply_text("Looking up the channel…")
    try:
        resolved = await asyncio.to_thread(resolve_subscription, args[0], config.transcript.proxy)
    except SubscriptionError as e:
        # SubscriptionError messages are written as user-facing copy (see subscriptions.py).
        await status.edit_text(esc(str(e)), parse_mode=PARSE_MODE)
        return

    try:
        channels = load_channels(config.poller.channels_path)
    except PersistenceError:
        logger.exception("Failed to read the channel list")
        await status.edit_text("Couldn't read the list of watched channels — check the logs.")
        return
    existing = find_subscription(channels, resolved)
    if existing is not None:
        await status.edit_text(
            f"Already watching {bold(existing.name)} ({esc(existing.handle)}).\n"
            "See /subscribed for where its transcripts go.",
            parse_mode=PARSE_MODE,
        )
        return

    picker = await _projects_for_picker(context, status.edit_text)
    if picker is None:
        return
    projects, warning = picker

    msg_id = update.message.message_id
    context.user_data[f"subscribe_{msg_id}"] = resolved
    prefix = f"{esc(warning)}\n\n" if warning else ""
    await status.edit_text(
        f"{prefix}Found {bold(resolved.name)} ({esc(resolved.handle)}).\n\n"
        "Where should its transcripts go?",
        parse_mode=PARSE_MODE,
        reply_markup=_subscribe_keyboard(projects, msg_id, config),
    )


@_require_auth
async def handle_subscribe_selection(update: Update, context: CustomContext, user: User) -> None:
    query = update.callback_query
    if query is None or context.user_data is None or query.data is None:
        return

    await query.answer()

    parts = query.data.removeprefix(_SUBSCRIBE_PREFIX).split(":", 1)
    if len(parts) != 2:
        await query.edit_message_text(_STALE_SUBSCRIBE_SESSION)
        return
    choice, msg_id_str = parts
    config = context.bot_data["config"]

    if choice == "more":
        try:
            projects = await asyncio.to_thread(context.bot_data["claude_client"].list_projects)
        except AuthError:
            # Not query.answer(): the handler already answered above, and Telegram
            # delivers only the first answer — a second one is silently dropped, so a
            # dead-token tap would appear to do nothing. Report in the message instead.
            await query.edit_message_text(_AUTH_EXPIRED)
            return
        except RequestException:
            logger.exception("Failed to load full project list for subscribe picker")
            await query.edit_message_text(_PROJECTS_UNREACHABLE)
            return
        await query.edit_message_reply_markup(
            reply_markup=_all_subscribe_keyboard(projects, msg_id_str, config),
        )
        return

    resolved: ResolvedChannel | None = context.user_data.get(f"subscribe_{msg_id_str}")
    if resolved is None:
        await query.edit_message_text(_STALE_SUBSCRIBE_SESSION)
        return

    project = None if choice == _SUBSCRIBE_DEFAULT else choice
    try:
        added = await asyncio.to_thread(
            add_subscription,
            config.poller.channels_path,
            resolved,
            project,
        )
    except PersistenceError:
        logger.exception("Failed to add %s to the channel list", resolved.handle)
        await query.edit_message_text(
            "Couldn't save the subscription — check the logs, then try /subscribe again.",
        )
        return

    context.user_data.pop(f"subscribe_{msg_id_str}", None)
    if added is None:
        # Someone (or something) added the same channel between the /subscribe check
        # and this tap — the end state is what the user wanted either way.
        await query.edit_message_text(
            f"Already watching {bold(resolved.name)}.",
            parse_mode=PARSE_MODE,
        )
        return

    logger.info(
        "Subscribed to %s (%s) -> project %s",
        added.name,
        added.channel_id,
        project or "default",
    )
    lines = [f"✅ Watching {bold(added.name)} ({esc(added.handle)})."]
    default = config.poller.auto_transcript_project
    if default is None:
        # Without it the poller task never starts at all (see main.py), so a per-channel
        # project of its own wouldn't get this channel uploaded either.
        lines.append(
            f"⚠️ Nothing will upload yet: {code('AUTO_TRANSCRIPT_PROJECT')} is unset, which "
            "keeps the poller switched off entirely.",
        )
    else:
        names = await _project_names(context)
        lines.append(
            f"New videos go to {bold(_project_label(project or default, names))}, "
            f"picked up within {_fmt_interval(config.poller.poll_interval)} and uploaded "
            f"{_fmt_upload_delay()} after publication.",
        )
    await query.edit_message_text("\n".join(lines), parse_mode=PARSE_MODE)


_UNSUBSCRIBE_PREFIX = "unsub:"  # routes a channel-picker callback to the unsubscribe handler


@_require_auth
async def cmd_unsubscribe(update: Update, context: CustomContext, user: User) -> None:
    """Offers the watched channels as buttons. No lookup by link: the user is picking
    from a list they already have, and a tap is unambiguous where a pasted link may not
    be (a video from a channel that renamed its handle)."""
    if update.message is None:
        return

    try:
        channels = load_channels(context.bot_data["config"].poller.channels_path)
    except PersistenceError:
        logger.exception("Failed to read the channel list")
        await update.message.reply_text(
            "Couldn't read the list of watched channels — check the logs.",
        )
        return

    if not channels:
        await update.message.reply_text("Not watching any channels.")
        return

    keyboard = [
        [
            InlineKeyboardButton(
                ch.name,
                callback_data=f"{_UNSUBSCRIBE_PREFIX}{subscription_key(ch)}",
            ),
        ]
        for ch in sorted(channels, key=lambda c: c.name.lower())
    ]
    await update.message.reply_text(
        "Which channel should I stop watching?",
        reply_markup=InlineKeyboardMarkup(keyboard),
    )


@_require_auth
async def handle_unsubscribe_selection(
    update: Update,
    context: CustomContext,
    user: User,
) -> None:
    query = update.callback_query
    if query is None or query.data is None:
        return

    await query.answer()

    key = query.data.removeprefix(_UNSUBSCRIBE_PREFIX)
    try:
        removed = await asyncio.to_thread(
            remove_subscription,
            context.bot_data["config"].poller.channels_path,
            key,
        )
    except PersistenceError:
        logger.exception("Failed to remove %s from the channel list", key)
        await query.edit_message_text(
            "Couldn't update the list of watched channels — check the logs, then try "
            "/unsubscribe again.",
        )
        return

    if removed is None:
        # Removed by an earlier tap on the same picker, or by hand — the end state is
        # what the user wanted either way.
        await query.edit_message_text("That channel is no longer on the watch list.")
        return

    logger.info("Unsubscribed from %s (%s)", removed.name, removed.channel_id)
    await query.edit_message_text(
        f"🗑 Stopped watching {bold(removed.name)} ({esc(removed.handle)}).\n"
        "Videos already detected still upload; nothing new is picked up.",
        parse_mode=PARSE_MODE,
    )


@_require_auth
async def handle_youtube_url(update: Update, context: CustomContext, user: User) -> None:
    if update.message is None or update.message.text is None or context.user_data is None:
        return

    link = re.search(YOUTUBE_URL_PATTERN, update.message.text)
    if link is None:
        return
    url = link.group()
    if not extract_video_id(url):
        await update.message.reply_text(
            "I couldn't find a video ID in that link. Send a normal youtube.com/watch, "
            "youtu.be, /shorts or /live link.",
        )
        return

    logger.info("New request from user %s: %s", user.id, url)
    # This status message becomes the project picker below — one message for the whole
    # interaction, instead of leaving a stale "Fetching..." line behind in the chat.
    status = await update.message.reply_text("Reading the video's details…")

    try:
        metadata = await asyncio.to_thread(
            fetch_video_metadata,
            url,
            context.bot_data["config"].transcript.proxy,
        )
    except RequestException, ValueError:
        logger.exception("Failed to fetch metadata for %s", url)
        await status.edit_text(
            "Couldn't read that video's details. It may be private, deleted or "
            "region-locked — check the link and try again.",
        )
        return

    picker = await _projects_for_picker(context, status.edit_text)
    if picker is None:
        return
    projects, warning = picker

    msg_id = update.message.message_id
    context.user_data[f"video_{msg_id}"] = metadata

    keyboard = _build_keyboard(
        projects,
        msg_id,
        context.bot_data["config"].telegram.project_whitelist,
    )

    prefix = f"{esc(warning)}\n\n" if warning else ""
    await status.edit_text(
        f"{prefix}{bold(metadata.title)}\n{esc(metadata.channel_name)}\n\nWhich project?",
        parse_mode=PARSE_MODE,
        reply_markup=keyboard,
    )


async def _queue_for_retry(
    query: CallbackQuery,
    context: CustomContext,
    entry: PendingTranscript,
    error: TranscriptError,
    project_name: str,
) -> None:
    """Put a video whose transcript can't be fetched now in the blocked list, and say why."""
    explanation = esc(error.explanation)
    try:
        is_new = context.bot_data["pending_transcripts"].add(entry)
    except PersistenceError:
        logger.exception("Failed to persist pending transcript for %s", entry.file_name)
        await query.edit_message_text(
            f"{explanation}. I couldn't queue a retry either. "
            "Send the link again in a few minutes.",
            parse_mode=PARSE_MODE,
        )
        return
    queued = "queued" if is_new else "already queued"
    headline = queued.capitalize() if entry.overwrite_doc_uuid is None else f"Overwrite {queued}"
    if not is_new:
        # The waiting entry keeps its date, so its time limit isn't a full one from now.
        next_steps = "I'm still trying."
    elif isinstance(error, TranscriptUnplayable):
        limit = fmt_days(UNPLAYABLE_GIVE_UP_AFTER)
        next_steps = f"I'll keep trying for up to {limit} and tell you how it ends."
    else:
        next_steps = "I'll keep retrying and confirm when it lands."

    # This message is the report, so the retrier doesn't need to send its own. That isn't so
    # when others have to hear it too: everyone for a setup problem, and maybe another chat
    # for an entry that was already waiting.
    reported = context.bot_data["reported_failures"]
    is_the_report = is_new and error.reason not in SETUP_REASONS
    if is_the_report:
        reported.add(entry.listed, error.reason)
    try:
        await query.edit_message_text(
            f"⏳ {headline} for {bold(project_name)}\n{entry.subject_line}\n\n"
            f"{explanation}. {next_steps}",
            parse_mode=PARSE_MODE,
            link_preview_options=NO_PREVIEW,
        )
    except Exception:
        if is_the_report:
            reported.discard(entry.listed, error.reason)
        raise


@_require_auth
async def handle_project_selection(update: Update, context: CustomContext, user: User) -> None:
    query = update.callback_query
    if query is None or context.user_data is None:
        return

    await query.answer()

    if query.data is None:
        return
    parts = query.data.split(":", 1)
    if len(parts) != 2:
        await query.edit_message_text(_STALE_UPLOAD_SESSION)
        return

    project_id, msg_id_str = parts

    if project_id == "more":
        try:
            projects = await asyncio.to_thread(context.bot_data["claude_client"].list_projects)
        except AuthError:
            await query.edit_message_text(_AUTH_EXPIRED)
            return
        except RequestException:
            logger.exception("Failed to load full project list for upload picker")
            await query.edit_message_text(_PROJECTS_UNREACHABLE)
            return
        keyboard = _keyboard_for(projects, msg_id_str)
        await query.edit_message_reply_markup(reply_markup=keyboard)
        return

    metadata: VideoMetadata | None = context.user_data.get(f"video_{msg_id_str}")

    if metadata is None:
        await query.edit_message_text(_STALE_UPLOAD_SESSION)
        return

    file_name = build_doc_name(metadata.channel_name, metadata.title, metadata.upload_date)
    project_name = _project_label(project_id, await _project_names(context))
    subject_line = subject(metadata.title, metadata.channel_name, metadata.video_id)

    await query.edit_message_text("Checking the project for a copy…")

    service = TranscriptUploadService(
        context.bot_data["claude_client"],
        context.bot_data["config"].storage.data_dir,
    )
    docs: list[Doc] | None
    try:
        docs = await asyncio.to_thread(
            context.bot_data["claude_client"].list_docs,
            project_id,
        )
    except AuthError:
        # Can't dedupe right now — fall through to fetch + service.upload, which will
        # hit the same AuthError again via its own internal list_docs(docs=None) call
        # and correctly return DeferredForAuth for the queuing logic below, instead of
        # dead-ending here before a transcript was ever fetched.
        docs = None
    except Exception:
        logger.exception("Failed to list docs for project %s", project_id)
        await query.edit_message_text(
            "Couldn't reach Claude to check whether this is already saved. "
            "Send the link again in a moment.",
        )
        return

    # Identity-aware, so a copy stored under a different name — the poller's, built from
    # the channel feed's publish date — is still recognised as this video (see
    # TranscriptUploadService.find_existing) instead of being uploaded a second time.
    existing = (
        service.find_existing(project_id, file_name, docs, video_id=metadata.video_id)
        if docs is not None
        else None
    )
    if existing:
        # Overwrite replaces `existing` — so it must write the name that doc already
        # carries, not the one computed above. The two are identical when `existing`
        # was matched by name; they diverge only on an id match, and then the existing
        # doc is very likely the poller's, named canonically from the feed's publish
        # date, while this flow's name may be the dateless fallback. The one exception
        # is the mirror case (a dateless doc from an earlier blocked attempt, and a
        # real upload date in hand now): there the replacement is the chance to heal
        # the name, so this flow's wins.
        overwrite_name = (
            file_name
            if metadata.upload_date
            and is_undated_doc_name(
                existing["file_name"],
                metadata.channel_name,
                metadata.title,
            )
            else existing["file_name"]
        )
        context.user_data[f"pending_{msg_id_str}"] = PendingUpload(
            project_id=project_id,
            file_name=overwrite_name,
            video_id=metadata.video_id,
            channel_name=metadata.channel_name,
            video_title=metadata.title,
        )
        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("Skip", callback_data=f"skip:{msg_id_str}"),
                    InlineKeyboardButton(
                        "Overwrite",
                        callback_data=f"overwrite:{existing['uuid']}:{msg_id_str}",
                    ),
                ],
            ],
        )
        await query.edit_message_text(
            f"⚠️ Already in {bold(project_name)}\n{subject_line}\n\n"
            "Overwrite it with a fresh transcript, or skip?",
            parse_mode=PARSE_MODE,
            reply_markup=keyboard,
            link_preview_options=NO_PREVIEW,
        )
        return

    await query.edit_message_text("Fetching the transcript…")

    logger.info("Fetching transcript for %s", file_name)
    try:
        transcript = await asyncio.to_thread(
            fetch_transcript,
            metadata.video_id,
            proxy=context.bot_data["config"].transcript.proxy,
            cookies_path=context.bot_data["config"].transcript.youtube_cookies_path,
        )
    except TranscriptUnavailable as e:
        await query.edit_message_text(
            f"{subject_line}\n\n{esc(e.explanation)}, so there's nothing to save.",
            parse_mode=PARSE_MODE,
            link_preview_options=NO_PREVIEW,
        )
        return
    except TranscriptError as e:
        if update.effective_chat is None:
            return
        entry = PendingTranscript(
            chat_id=update.effective_chat.id,
            project_id=project_id,
            video_id=metadata.video_id,
            file_name=file_name,
            video_title=metadata.title,
            queued_at=datetime.now(UTC).isoformat(),
            channel_name=metadata.channel_name,
        )
        await _queue_for_retry(query, context, entry, e, project_name)
        return

    logger.info("Uploading %s to project %s", file_name, project_id)
    # `docs` was just fetched above (for the duplicate check) and no upload happens
    # here unless that check found nothing — reuse it instead of listing again.
    outcome = await asyncio.to_thread(
        service.upload,
        project_id,
        transcript,
        file_name,
        docs=docs,
        video_id=metadata.video_id,
    )

    match outcome:
        case Uploaded():
            context.user_data.pop(f"video_{msg_id_str}", None)
            logger.info("Upload complete: %s -> project %s", file_name, project_id)
            record_upload(
                context.bot_data["config"].storage.data_dir,
                UploadRecord(
                    project_id=project_id,
                    file_name=file_name,
                    video_title=metadata.title,
                    channel_name=metadata.channel_name,
                    uploaded_at=datetime.now(UTC).isoformat(),
                    video_id=metadata.video_id,
                ),
            )
            await query.edit_message_text(
                f"✅ Saved to {bold(project_name)}\n{subject_line}",
                parse_mode=PARSE_MODE,
                link_preview_options=NO_PREVIEW,
            )
        case AlreadyExists():
            # Rare race: a doc with this name appeared between the check above and
            # this upload attempt. Same "nothing to do" outcome as the check finding
            # it up front.
            await query.edit_message_text(
                f"Already in {bold(project_name)}\n{subject_line}\n\nNothing uploaded.",
                parse_mode=PARSE_MODE,
                link_preview_options=NO_PREVIEW,
            )
        case DeferredForAuth():
            if update.effective_chat is None:
                return
            entry = QueueEntry(
                project_id=project_id,
                video_id=metadata.video_id,
                file_name=file_name,
                transcript=transcript,
                chat_id=update.effective_chat.id,
                video_title=metadata.title,
                queued_at=datetime.now(UTC).isoformat(),
                channel_name=metadata.channel_name,
            )
            try:
                added = context.bot_data["queue"].enqueue(entry)
            except PersistenceError:
                logger.exception("Failed to enqueue %s", file_name)
                await query.edit_message_text(
                    "Your session token has expired and I couldn't hold the transcript "
                    "for later. Update the token and send the link again.",
                )
                return
            await query.edit_message_text(
                token_expired_message(subject_line, newly_queued=added is not None),
                parse_mode=PARSE_MODE,
                link_preview_options=NO_PREVIEW,
            )
        case RetryPending(step=step, error=error):
            logger.warning("Upload failed for %s while %s: %s", file_name, step, error)
            await query.edit_message_text(
                f"Couldn't save this to {bold(project_name)}.\n{subject_line}\n\n"
                "Nothing was queued — send the link again to retry.",
                parse_mode=PARSE_MODE,
                link_preview_options=NO_PREVIEW,
            )


@_require_auth
async def handle_duplicate_choice(update: Update, context: CustomContext, user: User) -> None:
    query = update.callback_query
    if query is None or context.user_data is None:
        return

    await query.answer()

    if query.data is None:
        return
    action, *rest = query.data.split(":")

    if action == "skip":
        if not rest:
            await query.edit_message_text(_STALE_UPLOAD_SESSION)
            return
        msg_id_str = rest[0]
        context.user_data.pop(f"video_{msg_id_str}", None)
        context.user_data.pop(f"pending_{msg_id_str}", None)
        await query.edit_message_text("Skipped — the existing copy was left alone.")
        return

    if len(rest) < 2:
        await query.edit_message_text(_STALE_UPLOAD_SESSION)
        return
    doc_uuid, msg_id_str = rest[0], rest[1]
    pending: PendingUpload | None = context.user_data.get(f"pending_{msg_id_str}")
    if pending is None:
        await query.edit_message_text(_STALE_UPLOAD_SESSION)
        return

    subject_line = subject(pending["video_title"], pending["channel_name"], pending["video_id"])
    project_name = _project_label(pending["project_id"], await _project_names(context))

    await query.edit_message_text("Fetching the transcript…")

    logger.info("Fetching transcript for overwrite: %s", pending["file_name"])
    try:
        transcript = await asyncio.to_thread(
            fetch_transcript,
            pending["video_id"],
            proxy=context.bot_data["config"].transcript.proxy,
            cookies_path=context.bot_data["config"].transcript.youtube_cookies_path,
        )
    except TranscriptUnavailable as e:
        await query.edit_message_text(
            f"{subject_line}\n\n{esc(e.explanation)}, so there's nothing to "
            "overwrite the existing copy with.",
            parse_mode=PARSE_MODE,
            link_preview_options=NO_PREVIEW,
        )
        return
    except TranscriptError as e:
        if update.effective_chat is None:
            return
        entry = PendingTranscript(
            chat_id=update.effective_chat.id,
            project_id=pending["project_id"],
            video_id=pending["video_id"],
            file_name=pending["file_name"],
            video_title=pending["video_title"],
            queued_at=datetime.now(UTC).isoformat(),
            channel_name=pending["channel_name"],
            overwrite_doc_uuid=doc_uuid,
        )
        await _queue_for_retry(
            query,
            context,
            entry,
            e,
            project_name,
        )
        return

    if update.effective_chat is None:
        return

    # Durability fix (audit finding 1): record the replacement BEFORE deleting the old
    # doc. If the upload fails after the delete lands, the replacement stays durably
    # queued (claimed, then released rather than acked) instead of being lost — the
    # queue processor's own idempotency check (old doc already gone) picks it up later
    # without re-attempting the delete.
    draft = QueueEntry(
        project_id=pending["project_id"],
        video_id=pending["video_id"],
        file_name=pending["file_name"],
        transcript=transcript,
        chat_id=update.effective_chat.id,
        video_title=pending["video_title"],
        queued_at=datetime.now(UTC).isoformat(),
        channel_name=pending["channel_name"],
        overwrite_doc_uuid=doc_uuid,
    )
    queue: Queue = context.bot_data["queue"]
    try:
        persisted = queue.enqueue(draft)
    except PersistenceError:
        logger.exception("Failed to durably queue overwrite for %s", pending["file_name"])
        await query.edit_message_text(
            "I couldn't record the overwrite safely, so I stopped before touching the "
            "existing copy. It's untouched — send the link again to retry.",
        )
        return
    if persisted is None:
        await query.edit_message_text(
            f"{subject_line}\n\nThis overwrite is already queued — run /refresh once "
            "your token is valid again.",
            parse_mode=PARSE_MODE,
            link_preview_options=NO_PREVIEW,
        )
        return

    claimed = queue.claim_by_id(persisted.id)
    if claimed is None:
        # A concurrent /refresh or token-update drain already claimed it — it will
        # complete there; nothing left for this handler to do.
        await query.edit_message_text(
            f"{subject_line}\n\nThis overwrite is already running — I'll confirm shortly.",
            parse_mode=PARSE_MODE,
            link_preview_options=NO_PREVIEW,
        )
        return

    logger.info("Overwriting %s in project %s", pending["file_name"], pending["project_id"])
    await query.edit_message_text("Replacing the existing copy…")

    service = TranscriptUploadService(
        context.bot_data["claude_client"],
        context.bot_data["config"].storage.data_dir,
    )
    try:
        outcome = await asyncio.to_thread(
            service.upload,
            claimed.project_id,
            claimed.transcript,
            claimed.file_name,
            overwrite_doc_uuid=doc_uuid,
            video_id=claimed.video_id,
        )
        match outcome:
            case Uploaded():
                queue.ack(claimed.id)
                logger.info(
                    "Overwrite complete: %s -> project %s",
                    pending["file_name"],
                    pending["project_id"],
                )
                record_upload(
                    context.bot_data["config"].storage.data_dir,
                    UploadRecord(
                        project_id=claimed.project_id,
                        file_name=claimed.file_name,
                        video_title=claimed.video_title,
                        channel_name=claimed.channel_name,
                        uploaded_at=datetime.now(UTC).isoformat(),
                        video_id=claimed.video_id,
                    ),
                )
                await query.edit_message_text(
                    f"✅ Replaced in {bold(project_name)}\n{subject_line}",
                    parse_mode=PARSE_MODE,
                    link_preview_options=NO_PREVIEW,
                )
            case AlreadyExists():
                # Old doc already gone and a replacement already exists: a prior
                # attempt landed and we just never saw the confirmation.
                queue.ack(claimed.id)
                await query.edit_message_text(
                    f"✅ Already replaced in {bold(project_name)}\n{subject_line}",
                    parse_mode=PARSE_MODE,
                    link_preview_options=NO_PREVIEW,
                )
            case DeferredForAuth():
                queue.release(claimed.id)
                await query.edit_message_text(
                    f"⏳ Waiting on a valid token\n{subject_line}\n\n"
                    "The replacement is queued. Update your Claude session token, "
                    "then run /refresh.",
                    parse_mode=PARSE_MODE,
                    link_preview_options=NO_PREVIEW,
                )
            case RetryPending(step=step, error=error):
                logger.warning(
                    "Overwrite failed for %s while %s: %s",
                    claimed.file_name,
                    step,
                    error,
                )
                queue.release(claimed.id, increment_attempts=True)
                await query.edit_message_text(
                    f"⏳ Couldn't replace it just now\n{subject_line}\n\n"
                    "It's queued and will retry automatically.",
                    parse_mode=PARSE_MODE,
                    link_preview_options=NO_PREVIEW,
                )
    except Exception:
        # Anything unexpected (a programming error, a malformed API response) must
        # still release the claim — otherwise the entry is stuck in_flight until the
        # next process restart's recover_abandoned(), instead of being retried by the
        # very next drain.
        logger.exception("Unexpected error during overwrite for %s", claimed.file_name)
        queue.release(claimed.id, increment_attempts=True)
        await query.edit_message_text(
            "Something went wrong while replacing it. The replacement is queued and "
            "will retry automatically.",
        )
    finally:
        # The durable QueueEntry (not this dict) now owns retry state regardless of
        # outcome, so this Telegram-interaction bookkeeping is stale the moment we
        # reach here on any exit path — success, failure, or unexpected exception.
        context.user_data.pop(f"video_{msg_id_str}", None)
        context.user_data.pop(f"pending_{msg_id_str}", None)


async def handle_error(update: object, context: CustomContext) -> None:
    """The last resort for an exception no handler caught: log it, and don't leave the
    user looking at a command that never answered."""
    # python-telegram-bot stops logging these itself once an error handler exists.
    logger.error("Unhandled error in a Telegram handler", exc_info=context.error)
    # Errors outside an update, such as a dropped connection to Telegram, answer nobody.
    if not isinstance(update, Update) or update.effective_chat is None:
        return
    if _authenticated_user(update, context.bot_data["config"]) is None:
        return
    try:
        # A new message: the step that failed may have been an edit of the old one.
        await context.bot.send_message(
            update.effective_chat.id,
            "Something went wrong and I couldn't finish that. Try again in a moment.",
        )
    except Exception:
        logger.warning("Could not report the error to the user", exc_info=True)


async def register_commands(app: BotApp) -> None:
    """Populate Telegram's native command menu, so the commands are discoverable and
    autocompleted in the client instead of only existing in the /help text.

    Best-effort: a failure here is cosmetic, and must not stop the bot from starting."""
    try:
        await app.bot.set_my_commands(
            [BotCommand(name, description) for name, _usage, description in _COMMANDS],
        )
    except Exception:
        logger.warning("Could not register the Telegram command menu", exc_info=True)


def build_application(config: Config) -> BotApp:
    app = (
        Application.builder()
        .token(config.telegram.bot_token)
        .context_types(ContextTypes(bot_data=BotData))
        .build()
    )
    app.bot_data["config"] = config
    app.bot_data["claude_client"] = ClaudeClient(
        config.claude.session_token,
        persist_path=config.storage.data_dir / "session_token.json",
        projects_persist_path=config.storage.data_dir / "projects_cache.json",
    )
    queue = Queue(path=config.storage.queue_file)
    recovered = queue.recover_abandoned()
    if recovered:
        logger.warning(
            "Repaired %d queue entr%s: an unfinished claim, an unknown state or an unusable id",
            recovered,
            "y" if recovered == 1 else "ies",
        )
    app.bot_data["queue"] = queue
    app.bot_data["queue_processor"] = QueueProcessor(queue)
    app.bot_data["pending_transcripts"] = PendingTranscriptStore(
        path=config.storage.pending_transcripts_file,
    )
    app.bot_data["reported_failures"] = ReportedFailures()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("inqueue", cmd_inqueue))
    app.add_handler(CommandHandler("refresh", cmd_refresh))
    app.add_handler(CommandHandler("version", cmd_version))
    app.add_handler(CommandHandler("subscribe", cmd_subscribe))
    app.add_handler(CommandHandler("subscribed", cmd_subscribed))
    app.add_handler(CommandHandler("unsubscribe", cmd_unsubscribe))
    app.add_handler(
        MessageHandler(filters.TEXT & filters.Regex(YOUTUBE_URL_PATTERN), handle_youtube_url),
    )
    # Both prefixed handlers must be registered before the catch-all project picker,
    # which matches any callback data.
    app.add_handler(CallbackQueryHandler(handle_duplicate_choice, pattern=r"^(skip|overwrite):"))
    app.add_handler(
        CallbackQueryHandler(handle_subscribe_selection, pattern=f"^{_SUBSCRIBE_PREFIX}"),
    )
    app.add_handler(
        CallbackQueryHandler(handle_unsubscribe_selection, pattern=f"^{_UNSUBSCRIBE_PREFIX}"),
    )
    app.add_handler(CallbackQueryHandler(handle_project_selection))
    app.add_error_handler(handle_error)

    return app
