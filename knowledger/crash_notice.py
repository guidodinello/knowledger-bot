"""Tells the owner on Telegram that the bot is starting again after a crash.

The file `running` in the data folder exists while the bot runs, and a clean stop deletes it.
Finding it at startup means that the last run crashed, or that the server went down.

Its modification time is when the last message went out, which is what keeps a crash loop from
sending one per restart. Nothing is ever written into the file, so that this also works on a
full disk.
"""

import os
import time
from collections.abc import Callable, Sequence
from datetime import timedelta
from pathlib import Path

from logger import get_logger
from telegram import Bot

from .config import Config
from .notify import broadcast
from .pending_transcripts import PendingTranscript, PendingTranscriptStore
from .persistence import PersistenceError
from .poller import PendingVideo, PollerState, load_usable_channels
from .queue import Queue, QueueEntry

logger = get_logger(__name__)

REPEAT_AFTER = timedelta(hours=6)
_NEVER = 0.0


def _running_file(config: Config) -> Path:
    return config.storage.data_dir / "running"


async def report_crash(config: Config) -> None:
    """Call at startup, before the queue and the poller state are loaded, because a corrupt
    one stops the bot. A corrupt session_token.json isn't covered: load_config() reads it.
    Never raises: a problem here must not keep the bot from starting."""
    try:
        await _report_crash(config)
    except Exception:
        logger.exception("Couldn't check or report whether the last run crashed")


def mark_stopped(config: Config) -> None:
    """Call when the bot is asked to stop."""
    try:
        _running_file(config).unlink(missing_ok=True)
    except OSError:
        logger.exception("Couldn't record the clean stop; the next start will look like a crash")


async def _report_crash(config: Config) -> None:
    running = _running_file(config)
    try:
        last_sent = running.stat().st_mtime
    except FileNotFoundError:
        running.touch()
        _set_last_sent(running, _NEVER)
        return

    logger.warning("The last run didn't stop cleanly")
    now = time.time()
    # A time in the future means the clock was changed, so it doesn't count.
    if 0 <= now - last_sent < REPEAT_AFTER.total_seconds():
        return
    # Before sending: if this fails there would be no limit, so nothing is sent.
    _set_last_sent(running, now)
    if not await _send(config, _message(config)):
        _set_last_sent(running, last_sent)


def _set_last_sent(running: Path, when: float) -> None:
    os.utime(running, (when, when))


async def _send(config: Config, text: str) -> bool:
    try:
        async with Bot(config.telegram.bot_token) as bot:
            return await broadcast(bot, config, text, parse_mode=None)
    except Exception:
        logger.warning("Couldn't reach Telegram to report the crash", exc_info=True)
        return False


def _message(config: Config) -> str:
    hours = int(REPEAT_AFTER.total_seconds() // 3600)
    return "\n".join(
        [
            "⚠️ The bot stopped unexpectedly and is starting again.",
            *_status(config),
            (
                f"If it keeps stopping, I'll write again in {hours} hours. "
                "Check the logs for the cause."
            ),
        ],
    )


def _status(config: Config) -> list[str]:
    """How many channels and videos the bot has, and which files it can't read."""
    counts: list[str] = []
    problems: list[str] = []

    def read[T](load: Callable[[], T]) -> T | None:
        try:
            return load()
        except PersistenceError as e:
            logger.warning("Couldn't read a file for the crash message", exc_info=True)
            problems.append(f"Couldn't read {e.path.name}, so the bot may stop again.")
            return None

    waiting: list[Sequence[QueueEntry | PendingTranscript | PendingVideo] | None] = [
        read(Queue(config.storage.queue_file).peek),
        read(PendingTranscriptStore(config.storage.pending_transcripts_file).load),
    ]
    if config.poller.auto_transcript_project is not None:
        # A bad row doesn't stop the bot, and the poller reports it.
        loaded = read(lambda: load_usable_channels(config.poller.channels_path))
        if loaded is not None:
            channels, _bad_rows = loaded
            counts.append(f"Watching {_count(channels, 'channel')}")
        state = read(lambda: PollerState.load(config.storage.poller_state_file))
        waiting.append(None if state is None else state.pending)

    # A list that can't be read would make the total wrong.
    known = [videos for videos in waiting if videos is not None]
    if len(known) == len(waiting):
        # The same video can be in more than one list.
        video_ids = {video.video_id for videos in known for video in videos}
        counts.append(f"{_count(video_ids, 'video')} waiting")

    return [", ".join(counts) + ".", *problems] if counts else problems


def _count(items: Sequence[object] | set[str], noun: str) -> str:
    return f"{len(items)} {noun}{'' if len(items) == 1 else 's'}"
