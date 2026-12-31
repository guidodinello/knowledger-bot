"""Watch designated YouTube channels and auto-upload transcripts of new videos.

Runs as an in-process asyncio task inside the bot (see ``main.py``). Every
``config.poller.poll_interval`` seconds it polls each channel's Atom feed, enqueues
newly published videos, and once a video is 24h old fetches its transcript and uploads
it as a doc into ``config.poller.auto_transcript_project`` (or a channel's own
``project`` override in ``channels.json``) — reusing the shared
``TranscriptUploadService`` and the ``Queue`` auth-fallback.
"""

import asyncio
import fcntl
import re
import time
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from dataclasses import MISSING, asdict, dataclass, field, fields, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from curl_cffi import requests
from curl_cffi.requests.exceptions import RequestException
from defusedxml import ElementTree as ET
from logger import get_logger

from .claude_access import (
    LISTING_REFUSALS,
    WakeUps,
    listing_refused,
    look_before_fetching,
    report_dead_token,
    wait_for_next_check,
)
from .claude_client import AuthError, ClaudeClient, Project
from .config import Config, ProxyConfig
from .notify import Failure, notify, report_check_problem, report_failures
from .pending_transcripts import PendingTranscriptStore, VideoWork
from .persistence import (
    CorruptDataError,
    PersistenceError,
    atomic_write_json,
    atomic_write_json_if_exists,
    load_json,
)
from .project_names import project_names
from .queue import Queue, QueueEntry, build_auth_fallback_entry
from .queue_processor import queue_failure, refusal_reason
from .reported import CheckProblem, ListedVideo, ListName, ReportedFailures, fingerprint
from .telegram_format import bold, cap_entries, cap_message, esc, fmt_days, subject
from .transcript import (
    FailureReason,
    TranscriptError,
    fetch_transcript,
)
from .upload_service import (
    AlreadyExists,
    DeferredForAuth,
    Refusal,
    RetryPending,
    TranscriptUploadService,
    Uploaded,
    Video,
)
from .waiting import EXPLANATIONS, Reason, Verdict, WaitReason, farewell, judge
from .youtube import build_doc_name

if TYPE_CHECKING:
    from .bot import BotApp

logger = get_logger(__name__)

FEED_URL = "https://www.youtube.com/feeds/videos.xml"
DIRECT_FETCH_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 2.0
ATOM_NS = "{http://www.w3.org/2005/Atom}"
YT_NS = "{http://www.youtube.com/xml/schemas/2015}"

UPLOAD_DELAY = timedelta(hours=24)  # wait for YouTube's polished captions to replace the draft

_MAX_ROWS_PER_MESSAGE = 10  # also channels


def _video_subject(video: PendingVideo) -> str:
    """Every notification about a pending video names it the same way."""
    return subject(video.title, video.channel_name, video.video_id)


# Priority order: a channel page carries its OWN id as "externalId" / the canonical
# /channel/ link, but also embeds OTHER channels' "channelId" (recommendations, etc.) —
# so match the authoritative fields first and fall back to a bare channelId only last.
_CHANNEL_ID_PATTERNS = (
    re.compile(r'"externalId":"(UC[\w-]+)"'),
    re.compile(r'<link rel="canonical" href="https://www\.youtube\.com/channel/(UC[\w-]+)"'),
    re.compile(r'"channelId":"(UC[\w-]+)"'),
)


@dataclass(slots=True)
class Channel:
    handle: str  # e.g. "@NeuronaFinanciera"
    name: str
    channel_id: str | None = None
    project: str | None = None  # overrides PollerSettings.auto_transcript_project; name or uuid


@dataclass(frozen=True, slots=True)
class PendingVideo:
    channel_id: str
    video_id: str
    title: str
    channel_name: str
    published: str  # ISO-8601, tz-aware (from the feed)
    first_seen: str  # ISO-8601 UTC, when the poller first enqueued it; its wait counts from here
    upload_attempts: int = 0  # failed uploads; only the previous version reads it

    @property
    def listed(self) -> ListedVideo:
        return ListedVideo(ListName.POLLER, self.video_id)


@dataclass(slots=True)
class PollerState:
    path: Path
    seen: set[str] = field(default_factory=set)
    pending: list[PendingVideo] = field(default_factory=list)
    baseline_seeded: set[str] = field(default_factory=set)  # channel_ids already baseline-seeded
    # Channel ids that channels.json may still have although the loaded list doesn't show
    # them: the file was refused, and they haven't been in a usable one since. In memory only.
    in_doubt: set[str] = field(default_factory=set)

    @classmethod
    def load(cls, path: Path) -> PollerState:
        """Load state. A missing file is a valid first-run/empty state. A corrupt or
        unreadable existing file fails closed (raises) instead of silently resetting —
        that would re-run baseline seeding for every channel and re-detect every
        pending video as brand new."""
        raw = load_json(path)
        if raw is None:
            return cls(path=path)
        try:
            return cls(
                path=path,
                seen=set(raw["seen"]),
                pending=[PendingVideo(**p) for p in raw["pending"]],
                # Missing key: pre-existing state file from before per-channel baseline
                # seeding existed. Defaulting to empty re-seeds every channel it's
                # already tracking exactly once after upgrading, which is harmless —
                # baseline seeding only adds already-`seen` video ids back to `seen`.
                baseline_seeded=set(raw.get("baseline_seeded", [])),
            )
        except (KeyError, TypeError) as e:
            raise CorruptDataError(path, f"malformed poller state: {e}") from e

    def save(self) -> None:
        payload = {
            "seen": sorted(self.seen),
            "pending": [asdict(v) for v in self.pending],
            "baseline_seeded": sorted(self.baseline_seeded),
        }
        atomic_write_json(self.path, payload)


@dataclass(frozen=True, slots=True)
class BadRow:
    """A row of channels.json that can't be used."""

    number: int  # as a person counts them, from 1
    handle: str | None  # None if the row has no usable one
    problem: str


class BadRowsError(CorruptDataError):
    def __init__(self, path: Path, rows: tuple[BadRow, ...]) -> None:
        super().__init__(path, "; ".join(f"row {r.number}: {r.problem}" for r in rows))
        self.rows = rows


def _row_problem(row: object) -> str | None:
    """Why `row` can't be a Channel, or None if it can. Only field names and types: an empty
    text is accepted."""
    if not isinstance(row, dict):
        return "it isn't an object"
    problems = []
    for f in fields(Channel):
        is_required = f.default is MISSING
        if f.name not in row:
            if is_required:
                problems.append(f'"{f.name}" is missing')
        elif not isinstance(row[f.name], str) and (is_required or row[f.name] is not None):
            problems.append(f'"{f.name}" must be text')
    known = {f.name for f in fields(Channel)}
    problems += [f'"{name}" is not a known field' for name in row if name not in known]
    return ", ".join(problems) or None


def load_usable_channels(path: Path) -> tuple[list[Channel], tuple[BadRow, ...]]:
    """The channels that can be watched, and the rows that can't be used. Never save this
    list: that would delete the bad rows. A missing file is a valid empty state (poller
    idle), and one that isn't a JSON array raises."""
    raw = load_json(path)
    if raw is None:
        logger.warning("Channels file %s not found; poller has nothing to watch", path)
        return [], ()
    if not isinstance(raw, list):
        raise CorruptDataError(path, "expected a JSON array of channels")
    channels: list[Channel] = []
    bad_rows: list[BadRow] = []
    for number, row in enumerate(raw, start=1):
        problem = _row_problem(row)
        if problem is None:
            channels.append(Channel(**row))
            continue
        handle = row.get("handle") if isinstance(row, dict) else None
        bad_rows.append(BadRow(number, handle if isinstance(handle, str) else None, problem))
    return channels, tuple(bad_rows)


def load_channels(path: Path) -> list[Channel]:
    """Like `load_usable_channels`, but a single bad row raises BadRowsError, so the result
    is the whole file and is safe to change and save."""
    channels, bad_rows = load_usable_channels(path)
    if bad_rows:
        raise BadRowsError(path, bad_rows)
    return channels


def _channel_dicts(channels: list[Channel]) -> list[dict[str, str | None]]:
    """Serialize channels, omitting a null project so absence means inherit default."""
    channel_dicts = []
    for channel in channels:
        data = asdict(channel)
        if data["project"] is None:
            del data["project"]
        channel_dicts.append(data)
    return channel_dicts


def save_channels(path: Path, channels: list[Channel]) -> None:
    atomic_write_json(path, _channel_dicts(channels))


def _save_existing_channels(path: Path, channels: list[Channel]) -> bool:
    """Persist only if channels.json still exists at the atomic replacement point."""
    return atomic_write_json_if_exists(path, _channel_dicts(channels))


@contextmanager
def channels_file_lock(path: Path) -> Iterator[None]:
    """Serialize channels.json read-modify-write transactions across worker threads."""
    lock_path = path.with_name(f"{path.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _proxies(proxy: ProxyConfig | None) -> dict[str, str] | None:
    return {"http": proxy.url, "https": proxy.url} if proxy else None


def _get_direct_with_retries(url: str, params: dict[str, str]) -> str:
    """YouTube's RSS endpoint answers a random ~10-15% of requests with 404 or 500 (seen
    from the VPS on 2026-11-16: a different channel failed each round, and the same URL
    succeeded seconds later). Without retries, every such blip skipped that channel until
    the next hourly tick. Callers run in a worker thread, so sleeping here is fine."""
    for attempt in range(1, DIRECT_FETCH_ATTEMPTS + 1):
        try:
            response = requests.get(url, params=params, impersonate="chrome110")
            response.raise_for_status()
            return response.text
        except RequestException as exc:
            if attempt == DIRECT_FETCH_ATTEMPTS:
                raise
            delay = RETRY_DELAY_SECONDS * attempt
            # One line per retry, so `grep "retrying direct fetch"` shows how often YouTube blips.
            logger.info(
                "Direct fetch of %s %s failed (%s); retrying direct fetch %d/%d in %.0fs",
                url,
                params,
                exc,
                attempt + 1,
                DIRECT_FETCH_ATTEMPTS,
                delay,
            )
            time.sleep(delay)
    raise AssertionError("unreachable: the last attempt returns or raises")


def _http_get(url: str, params: dict[str, str], proxy: ProxyConfig | None) -> str:
    """GET as a browser. Try direct first; fall back to the proxy only if direct fails.

    YouTube blocks Oracle datacenter IPs for the transcript API, but the RSS feed and
    channel pages often work direct — so we avoid paid proxy bandwidth unless we must.
    """
    try:
        return _get_direct_with_retries(url, params)
    except RequestException:
        if proxy is None:
            raise
        logger.info("Direct fetch failed for %s; retrying via proxy", url)
        response = requests.get(
            url,
            params=params,
            impersonate="chrome110",
            proxies=_proxies(proxy),  # type: ignore[arg-type]
        )
        response.raise_for_status()
        return response.text


def resolve_channel_id(handle: str, proxy: ProxyConfig | None = None) -> str | None:
    """Resolve an ``@handle`` to its ``UCxxxx`` channel id by scraping the channel page."""
    url = f"https://www.youtube.com/{handle.lstrip('/')}"
    try:
        html = _http_get(url, {}, proxy)
    except RequestException:
        logger.warning("Failed to fetch channel page for %s", handle, exc_info=True)
        return None
    for pattern in _CHANNEL_ID_PATTERNS:
        match = pattern.search(html)
        if match is not None:
            return match.group(1)
    logger.warning("Could not resolve channel_id for %s", handle)
    return None


def fetch_feed(channel_id: str, proxy: ProxyConfig | None = None) -> list[PendingVideo]:
    """Fetch and parse a channel's Atom feed into PendingVideo entries (first_seen = now)."""
    xml = _http_get(FEED_URL, {"channel_id": channel_id}, proxy)
    root = ET.fromstring(xml)
    now = datetime.now(UTC).isoformat()
    videos: list[PendingVideo] = []
    for entry in root.findall(f"{ATOM_NS}entry"):
        video_id = entry.findtext(f"{YT_NS}videoId")
        title = entry.findtext(f"{ATOM_NS}title")
        published = entry.findtext(f"{ATOM_NS}published")
        author = entry.find(f"{ATOM_NS}author")
        channel_name = author.findtext(f"{ATOM_NS}name") if author is not None else None
        if not (video_id and title and published):
            continue
        videos.append(
            PendingVideo(
                channel_id=channel_id,
                video_id=video_id,
                title=title,
                channel_name=channel_name or "",
                published=published,
                first_seen=now,
            ),
        )
    return videos


def _resolve_missing_ids(channels: list[Channel], path: Path, proxy: ProxyConfig | None) -> None:
    """Backfill any null channel_id from its handle and persist the result.

    Resolution is network-bound and takes seconds per channel, during which `/subscribe`
    can append to the same file. The final re-read and save share a filesystem lock with
    that command's whole mutation transaction, so neither writer can drop the other's
    changes. If the file disappeared during resolution, it is deliberately not recreated;
    the caller's in-memory list still gets the resolved ids either way. The same goes for a
    file that a bad edit made unusable: it's left alone, for sync_channels to report."""
    resolved: dict[str, str] = {}
    for ch in channels:
        if ch.channel_id:
            continue
        cid = resolve_channel_id(ch.handle, proxy)
        if cid:
            ch.channel_id = cid
            resolved[ch.handle.lower()] = cid
            logger.info("Resolved %s -> %s", ch.handle, cid)
    if not resolved:
        return
    with channels_file_lock(path):
        try:
            latest = load_channels(path)
        except PersistenceError:
            logger.warning("Can't use %s; not saving the resolved ids", path, exc_info=True)
            return
        for ch in latest:
            if not ch.channel_id:
                ch.channel_id = resolved.get(ch.handle.lower())
        if not _save_existing_channels(path, latest):
            logger.warning(
                "Channels file %s disappeared during id resolution; not recreating it",
                path,
            )


def _published_before(video: PendingVideo, moment: datetime) -> bool:
    """False if the date can't be read: a video left unseen is queued and reported, while one
    marked as seen is lost."""
    try:
        return datetime.fromisoformat(video.published) < moment
    except ValueError, TypeError:  # TypeError: a date without a time zone
        return False


def _baseline_seed(
    channels: list[Channel],
    state: PollerState,
    proxy: ProxyConfig | None,
    unread_since: dict[str, datetime],
) -> set[str]:
    """Mark every current feed video of the given channels as seen WITHOUT enqueueing it,
    so the poller only ever processes videos published after a channel starts being
    watched (no back-catalogue storm). Called both on first run (all channels) and
    whenever a channel is newly added to channels.json (just that channel).

    If earlier reads of a channel failed, only what was published before the first failure
    is marked: what came later is left for detection to enqueue. `unread_since` has the date of
    that failure, by lowercase handle.

    Returns the ids of the channels whose feed was actually read. A channel whose fetch
    failed is deliberately left out: marking it seeded anyway would make the next tick
    treat its whole back catalogue as new — the exact flood this seeding prevents — and
    YouTube blocking a datacenter IP makes that failure routine, not exceptional."""
    seeded: set[str] = set()
    for ch in channels:
        if not ch.channel_id:
            continue
        try:
            videos = fetch_feed(ch.channel_id, proxy)
        except Exception:
            logger.warning("Baseline fetch failed for %s", ch.handle, exc_info=True)
            continue
        # An empty feed is a successful read (a channel with no videos yet) — seeded.
        since = unread_since.get(ch.handle.lower())
        for video in videos:
            if since is None or _published_before(video, since):
                state.seen.add(video.video_id)
        seeded.add(ch.channel_id)
    logger.info("Baseline-seeded %d of %d channels", len(seeded), len(channels))
    return seeded


@dataclass(frozen=True, slots=True)
class RefusedList:
    """channels.json can't be used as it is. `bad_rows` is empty when the whole file is the
    problem, such as invalid JSON."""

    bad_rows: tuple[BadRow, ...] = ()


@dataclass(frozen=True, slots=True)
class SyncedChannels:
    channels: list[Channel]
    is_from_file: bool  # False if the file is missing or refused, so the old list was kept
    refused: RefusedList | None = None


async def sync_channels(
    path: Path,
    state: PollerState,
    proxy: ProxyConfig | None,
    current: list[Channel],
    reported: ReportedFailures,
) -> SyncedChannels:
    """Load the watch list, backfill any missing `channel_id`, and baseline-seed channels
    that have never been seeded. This is the poller's startup sequence, re-run at the top
    of every tick so a channel added by `/subscribe` starts being watched without a
    restart — and so it goes through the same baseline seeding as any other new channel,
    rather than flooding the queue with its back catalogue.

    An unusable watch list (missing file, corrupt JSON, a bad row) keeps `current` instead
    of clearing it: losing the file is a reason to keep watching what we already loaded, not
    to silently stop watching everything. A file that legitimately parses to an empty
    list *does* clear the watch list — that's an edit, not a failure."""
    started = datetime.now(UTC)
    if not path.exists():
        if current:
            logger.warning("Channels file %s disappeared; keeping the loaded channels", path)
        return SyncedChannels(current, is_from_file=False)
    refused: RefusedList | None = None
    try:
        channels = load_channels(path)
    except PersistenceError as e:
        logger.exception("Could not reload %s; keeping the loaded channels", path)
        channels = current
        refused = RefusedList(e.rows if isinstance(e, BadRowsError) else ())

    await asyncio.to_thread(_resolve_missing_ids, channels, path, proxy)

    # Drop seeded-markers for channels no longer watched. A channel removed with /unsubscribe
    # or by hand can be added again later, and a stale marker would skip seeding on the way
    # back in — uploading the whole gap period.
    # The marker of a channel left out by a bad row has to stay: seeding it again once the
    # row is fixed would mark what it posted meanwhile as seen.
    watched = {ch.channel_id for ch in channels if ch.channel_id}
    if refused is not None:
        # The markers are the channels of the last usable list: any other lost its marker.
        state.in_doubt |= state.baseline_seeded
    elif all(ch.channel_id for ch in channels):
        state.in_doubt.clear()
    else:  # a channel whose id is still being looked up could be one of those in doubt
        state.in_doubt -= watched
    pruned = state.baseline_seeded - watched - state.in_doubt
    if pruned:
        logger.info("Dropping baseline markers for %d unwatched channels", len(pruned))
        state.baseline_seeded -= pruned

    unseeded = [
        ch for ch in channels if ch.channel_id and ch.channel_id not in state.baseline_seeded
    ]
    if unseeded:
        since = reported.feeds_fail_since
        state.baseline_seeded |= await asyncio.to_thread(
            _baseline_seed,
            unseeded,
            state,
            proxy,
            since,
        )
    # A prune alone changes state without producing anything to seed — still persist it.
    if unseeded or pruned:
        state.save()
    # A channel that has been read, or has left the list, starts afresh. A channel without an
    # id is unread too. After the state: a channel must not lose its date and still be unread.
    if refused is None:  # or a channel whose row is broken for a while would lose its date
        reported.keep_only_feeds([ch.handle for ch in channels])
    for ch in channels:
        if ch.channel_id not in state.baseline_seeded:
            reported.feed_fails(ch.handle, started)
        elif ch in unseeded:
            reported.feed_works(ch.handle)
    # Now, because a restart before the next successful read has to find the date.
    reported.save()
    return SyncedChannels(channels, is_from_file=refused is None, refused=refused)


def _resolve_project(client: ClaudeClient, name_or_uuid: str) -> Project | None:
    """Resolve AUTO_TRANSCRIPT_PROJECT — accepts either a project uuid or a project name.

    Returns the whole project, not just its uuid: the configured value may be either
    form, so it is not something to show a user. Echoing it verbatim is what put a bare
    uuid in the "Auto-saved to …" notification, and the resolved name was right here
    all along."""
    target = name_or_uuid.lower()
    match = next(
        (
            p
            for p in client.list_projects()
            if name_or_uuid == p["uuid"] or target == p["name"].lower()
        ),
        None,
    )
    if match is None:
        logger.error("Auto-transcript project '%s' not found in Claude account", name_or_uuid)
        return None
    return match


def _is_old_enough(video: PendingVideo, now: datetime) -> bool:
    return now - datetime.fromisoformat(video.published) >= UPLOAD_DELAY


def _enqueue_auth_fallback(
    queue: Queue,
    project_id: str,
    video: PendingVideo,
    transcript: str,
    file_name: str,
    config: Config,
) -> QueueEntry | None:
    """Park a refused transcript in petition_queue.json so the retry queue uploads it. None if
    it was already there."""
    entry = build_auth_fallback_entry(
        project_id=project_id,
        video_id=video.video_id,
        file_name=file_name,
        transcript=transcript,
        chat_id=next(iter(config.telegram.allowed_user_ids), 0),
        video_title=video.title,
        channel_name=video.channel_name,
    )
    # Persistence failures propagate rather than being logged and swallowed — silently
    # discarding a fetched transcript here would lose it with no record it ever existed.
    return queue.enqueue(entry)


def _refused_list_message(refused: RefusedList, *, rows_left_out: bool) -> str:
    rows = [
        [f"• Row {row.number}{f' ({esc(row.handle)})' if row.handle else ''}: {esc(row.problem)}"]
        for row in refused.bad_rows
    ]
    if rows_left_out:
        headline = "I'm not watching every channel in channels.json"
        status = (
            "The other channels work as usual, and videos already waiting from the ones left "
            "out stay queued. Once it's fixed, I'll catch up from their latest videos."
        )
    else:
        headline = "I can't use the last edit of channels.json"
        status = (
            "I'm still watching the channels I had. Once it's fixed, I'll use it from the "
            "next check."
        )
    lines = [
        f"⚠️ {headline}",
        *(cap_entries(rows, _MAX_ROWS_PER_MESSAGE) or ["• I can't read it as a list of channels"]),
        "",
        f"{status} Until then, /subscribe, /unsubscribe and /subscribed won't work.",
    ]
    if not rows:
        lines += ["", "Fix it before the next restart or deploy, because I can't start with it."]
    return "\n".join(lines)


def _gone_project_text(setting: str) -> str:
    return (
        f"“{setting}” isn't a project in your Claude account. To save these videos in another one, "
        "/unsubscribe from the channel and /subscribe to it again. If it's the default project, "
        "change AUTO_TRANSCRIPT_PROJECT"
    )


_CHECK_FAILED_MESSAGE = (
    "⚠️ I couldn't finish checking for new videos. Nothing is lost, and I'll try again at the "
    "next check.\n\nIf it keeps failing, I won't repeat this message. The logs have the cause."
)


class TranscriptPoller:
    """Holds the poller's stable dependencies for its whole run — replaces threading
    app/config/client/queue/channels/state/default_project through every call as
    positional arguments."""

    def __init__(
        self,
        app: BotApp,
        config: Config,
        client: ClaudeClient,
        queue: Queue,
        channels: list[Channel],
        state: PollerState,
        default_project: str,
        reported: ReportedFailures,
        *,
        blocked_list: PendingTranscriptStore,
        wake_up: asyncio.Event,
        rows_left_out: bool = False,
    ) -> None:
        self._app = app
        self._config = config
        self._client = client
        self._queue = queue
        self._service = TranscriptUploadService(client, config.storage.data_dir)
        self._channels = channels
        self._state = state
        # The raw AUTO_TRANSCRIPT_PROJECT setting: a name *or* a uuid, and never shown
        # to a user — only fed to _resolve_project, which yields both.
        self._default_project = default_project
        self._reported = reported
        self._blocked_list = blocked_list
        self._wake_up = wake_up
        self._failures: list[Failure] = []  # to report at the end of this check
        # The bot started without the bad rows of channels.json, and the file still has some.
        self._rows_left_out = rows_left_out
        self._refused_list: RefusedList | None = None  # as of the last check

    def _note_failure(
        self,
        video: PendingVideo,
        reason: Reason,
        explanation: str | None = None,
        about: str = "",
    ) -> None:
        """Remember why the video still waits, for /inqueue and for this check's message."""
        self._note(
            Failure(
                video.listed,
                _video_subject(video),
                video.first_seen,
                reason,
                explanation or EXPLANATIONS[reason],
                about,
            ),
        )

    def _note(self, failure: Failure) -> None:
        self._reported.note(failure.video, failure.reason, datetime.now(UTC))
        self._failures.append(failure)

    async def _report_failures(self) -> None:
        failures, self._failures = self._failures, []
        # They can be dropped meanwhile, also from the retry queue.
        waiting = {entry.listed for entry in (*self._state.pending, *self._queue.peek())}
        failures = [failure for failure in failures if failure.video in waiting]
        await report_failures(self._app, self._config, self._reported, failures)

    async def _report_feeds(self) -> None:
        """One message for the channels that have been unreadable for too long."""
        now = datetime.now(UTC)
        fail_since = self._reported.feeds_fail_since
        reason = WaitReason.FEED_FAILING
        channels: dict[str, str] = {}  # by lowercase handle, as shown in the message
        for ch in self._channels:
            handle = ch.handle.lower()
            since = fail_since.get(handle)
            if (
                since is not None
                and judge(reason, since, now) is Verdict.WARN
                and not self._reported.is_reported(reason, about=handle)
            ):
                shown = f"• {bold(ch.name)} ({esc(ch.handle)}) — for {fmt_days(now - since)}"
                channels[handle] = shown
        if not channels:
            return
        marks = {m for handle in channels for m in self._reported.mark(reason, about=handle)}
        one = len(channels) == 1
        lines = [
            f"⚠️ I can't read the feed of {'a watched channel' if one else 'some channels'}",
            "",
            *cap_entries([[shown] for shown in channels.values()], _MAX_ROWS_PER_MESSAGE),
            "",
            "I won't see new videos there until it works, and I'll keep trying. If the channel "
            "was deleted or changed its handle, /unsubscribe from it.",
        ]
        if await notify(self._app, self._config, cap_message("\n".join(lines))):
            self._reported.delivered(marks)
        else:
            self._reported.undelivered(marks)

    async def _handle_fetch_error(
        self,
        video: PendingVideo,
        error: TranscriptError,
        now: datetime,
    ) -> PendingVideo | None:
        """Returns the video to keep it pending, or None to give up on it."""
        self._reported.fetch_fails(error.reason)
        verdict = self._reported.verdict(video.listed, error.reason, video.first_seen, now)
        if verdict is Verdict.GIVE_UP:
            logger.info("Giving up on %s: %s", video.video_id, error.reason.name)
            text = f"{_video_subject(video)}\n\n{esc(farewell(error.reason, error.explanation))}"
            await notify(self._app, self._config, text)
            return None
        logger.info("No transcript for %s (%s); will retry", video.video_id, error.reason.name)
        self._note_failure(video, error.reason, error.explanation)
        return video

    async def _process_video(
        self,
        project: Project,
        video: PendingVideo,
        now: datetime,
    ) -> PendingVideo | Refusal | None:
        """Fetch + upload one due video. Returns the (possibly updated) video to keep
        it in the pending list, or None once it's done — confirmed uploaded, handed to the
        retry queue, or permanently given up on.

        Returns Refusal.TOKEN if the token turned out to be dead. The video is in the retry
        queue then too, but the next ones would only be fetched for nothing."""
        project_id = project["uuid"]
        if self._queue.holds(project_id, video.video_id):
            logger.info("The retry queue already has %s; leaving it to it", video.video_id)
            return None
        try:
            transcript = await asyncio.to_thread(
                fetch_transcript,
                video.video_id,
                self._config.transcript.proxy,
                self._config.transcript.youtube_cookies_path,
            )
        except TranscriptError as e:
            return await self._handle_fetch_error(video, e, now)
        self._reported.fetch_works(video.listed)

        work = self._blocked_list.work_on(project_id, video.video_id)
        async with work.lock:
            if video not in self._state.pending:
                logger.info("%s was dropped while it was being fetched", video.video_id)
                return None
            return await self._save(project, video, transcript, work)

    async def _save(
        self,
        project: Project,
        video: PendingVideo,
        transcript: str,
        work: VideoWork,
    ) -> PendingVideo | Refusal | None:
        # With the lock of `work` held, so that a drop waits for the upload.
        project_id, project_name = project["uuid"], project["name"]
        file_name = build_doc_name(video.channel_name, video.title, video.published[:10])
        outcome = await asyncio.to_thread(
            self._service.upload,
            project_id,
            transcript,
            file_name,
            video=Video(video.video_id, video.title, video.channel_name),
        )
        if isinstance(outcome, Uploaded | AlreadyExists):
            work.saved = True
            self._blocked_list.remove_plain(project_id, video.video_id, self._reported)
        match outcome:
            case Uploaded():
                self._reported.upload_works(project_id)
                logger.info("Auto-uploaded %s to project %s", file_name, project_id)
                await notify(
                    self._app,
                    self._config,
                    f"✅ Auto-saved to {bold(project_name)}\n{_video_subject(video)}",
                )
                return None
            case AlreadyExists():
                logger.info("Doc already exists, skipping: %s", file_name)
                return None
            case DeferredForAuth(refusal=refusal):
                # On disk before the video leaves this list, so that it's never in neither.
                added = _enqueue_auth_fallback(
                    self._queue,
                    project_id,
                    video,
                    transcript,
                    file_name,
                    self._config,
                )
                self._blocked_list.remove_plain(project_id, video.video_id, self._reported)
                if refusal is Refusal.TOKEN:
                    await report_dead_token(self._app, self._config, self._client, self._reported)
                    return refusal
                if added is not None:
                    self._note(queue_failure(added, refusal_reason(refusal)))
                return None
            case RetryPending(step=step, error=error):
                # Covers both a failed doc listing and a failed upload.
                logger.warning(
                    "Upload attempt failed for %s while %s: %s; will retry",
                    file_name,
                    step,
                    error,
                )
                self._note_failure(video, WaitReason.UPLOAD_FAILING)
                return replace(video, upload_attempts=video.upload_attempts + 1)

    def _use_channels(self, synced: SyncedChannels) -> None:
        self._channels = synced.channels
        self._refused_list = synced.refused
        if synced.is_from_file:
            self._rows_left_out = False
            self._reported.discard_check_problem(CheckProblem.LIST_REFUSED)

    async def _report_check_problem(
        self,
        problem: CheckProblem,
        text: str,
        details: str = "",
    ) -> None:
        await report_check_problem(self._app, self._config, self._reported, problem, text, details)

    def _waits_for_its_channel(self, video: PendingVideo, watched: Collection[str]) -> bool:
        """The default project may not be the one its channel uses."""
        return video.channel_id in self._state.in_doubt and video.channel_id not in watched

    def _project_settings(self) -> dict[str, str]:
        """By channel id. A channel with no `project` of its own uses the global default."""
        return {
            ch.channel_id: ch.project or self._default_project
            for ch in self._channels
            if ch.channel_id
        }

    async def drop(self, project_id: str, video_id: str) -> None:
        """Stop waiting for a video, if it's for this project. Call it with the video's lock
        held. It stays in `seen`, so its channel's feed doesn't bring it back."""
        names = await project_names(self._client, self._config)
        settings = self._project_settings()
        for video in list(self._state.pending):
            setting = settings.get(video.channel_id, self._default_project)
            if (
                video.video_id == video_id
                and not self._waits_for_its_channel(video, settings)
                and setting.lower() in (project_id.lower(), names.get(project_id, "").lower())
            ):
                self._state.pending.remove(video)
                self._state.save()
                self._reported.forget(video.listed)

    def _is_due(self, video: PendingVideo, now: datetime, watched: Collection[str]) -> bool:
        """False if its date can't be read: processing it will only report that."""
        try:
            is_old_enough = _is_old_enough(video, now)
        except ValueError, TypeError:  # TypeError: a date without a time zone
            return False
        return is_old_enough and not self._waits_for_its_channel(video, watched)

    async def _check(self) -> None:
        """One check, and then a message for each new problem with the check itself. Last, so
        that it covers every way out of _tick()."""
        try:
            await self._tick()
        except PersistenceError:
            # Fatal: state/queue can no longer be trusted. Let this propagate out
            # of the poller task so structured supervision (see main.py)
            # terminates the whole process visibly instead of continuing to run on
            # unreliable persistence.
            raise
        except Exception:
            # The message never quotes the error, which can contain the proxy password.
            logger.exception("Poller tick failed; continuing")
            await self._report_check_problem(CheckProblem.CHECK_FAILED, _CHECK_FAILED_MESSAGE)
        else:
            self._reported.discard_check_problem(CheckProblem.CHECK_FAILED)
        if self._refused_list is not None:
            text = _refused_list_message(self._refused_list, rows_left_out=self._rows_left_out)
            # The message is different after a restart, which leaves the bad rows out.
            details = fingerprint(repr((self._refused_list, self._rows_left_out)))
            await self._report_check_problem(CheckProblem.LIST_REFUSED, text, details)
        self._reported.save()

    async def _tick(self) -> None:
        # 0. Re-read the watch list so channels added since the last tick (via
        # /subscribe, or by editing channels.json directly) are picked up — seeded
        # first, so this tick treats their back catalogue as already seen.
        synced = await sync_channels(
            self._config.poller.channels_path,
            self._state,
            self._config.transcript.proxy,
            self._channels,
            self._reported,
        )
        self._use_channels(synced)

        # 1. Detect new videos across all channels. A channel whose baseline seed failed
        # above is skipped: its feed has never been read, so every entry would look new
        # and its back catalogue would be enqueued wholesale. Seeding is retried next tick.
        for ch in self._channels:
            if not ch.channel_id:
                continue
            if ch.channel_id not in self._state.baseline_seeded:
                logger.info("Skipping %s until its baseline seed succeeds", ch.handle)
                continue
            try:
                videos = await asyncio.to_thread(
                    fetch_feed,
                    ch.channel_id,
                    self._config.transcript.proxy,
                )
            except Exception:
                logger.warning(
                    "Feed fetch failed for %s; skipping this tick",
                    ch.handle,
                    exc_info=True,
                )
                self._reported.feed_fails(ch.handle, datetime.now(UTC))
                continue
            self._reported.feed_works(ch.handle)
            for video in videos:
                if video.video_id not in self._state.seen:
                    self._state.seen.add(video.video_id)
                    self._state.pending.append(video)
                    logger.info("Detected new video %s (%s)", video.video_id, video.channel_name)
        self._state.save()
        await self._report_feeds()

        # 2. Resolve each distinct configured project setting once per tick (cached on
        # the client), then map each channel to its resolved project.
        channel_project_setting = self._project_settings()
        # The global default is always resolved, even when every channel overrides it —
        # it's the fallback for a pending video whose channel is no longer configured.
        settings = set(channel_project_setting.values()) | {self._default_project}
        now = datetime.now(UTC)
        self._reported.keep_only(ListName.POLLER, {v.listed for v in self._state.pending})
        due = [v for v in self._state.pending if self._is_due(v, now, channel_project_setting)]
        look = await look_before_fetching(
            self._app,
            self._config,
            self._client,
            self._reported,
            is_anything_due=bool(due),
        )
        projects: dict[str, Project | None] = {}
        if look.refusal is None and due:  # only a due video needs its project
            try:
                projects = await self._resolve_projects(settings)
            except AuthError as e:
                look = await listing_refused(
                    self._app,
                    self._config,
                    self._client,
                    self._reported,
                    e,
                )
        if look.refusal is not None:
            if look.refusal is not Refusal.TOKEN:
                for video in due:
                    self._note_failure(video, LISTING_REFUSALS[look.refusal])
                await self._report_failures()
            return
        for setting, project in projects.items():
            if project is not None:
                self._reported.project_found(fingerprint(setting))

        # 3. Process every pending video whose publish time is at least UPLOAD_DELAY
        # ago. Persist after each video so a crash/exception mid-batch can't discard
        # already-confirmed progress on videos processed earlier in the same tick.
        for video in list(self._state.pending):
            if video not in self._state.pending:
                continue  # dropped since the check started
            # One video's failure must not reach the next one, whatever it is.
            try:
                if not _is_old_enough(video, now):
                    continue
                if self._waits_for_its_channel(video, channel_project_setting):
                    logger.info(
                        "%s waits, its channel isn't in the list and may still be watched: %s",
                        video.video_id,
                        "a channel's id hasn't been found yet"
                        if self._refused_list is None
                        else "channels.json can't be used as it is",
                    )
                    continue
                # A pending video whose channel has since been removed from channels.json
                # still gets uploaded, to the global default project — it was already
                # detected and paid for, and dropping it here would be a silent data loss.
                setting = channel_project_setting.get(video.channel_id, self._default_project)
                project = projects.get(setting)
                if project is None:
                    # Misconfigured project name (typo, wrong org) — leave it pending,
                    # don't drop it; _resolve_project already logged the error. An old list
                    # can't tell whether the project exists.
                    if look.fresh_projects is not None:
                        self._note_failure(
                            video,
                            WaitReason.PROJECT_GONE,
                            _gone_project_text(setting),
                            about=fingerprint(setting),
                        )
                    continue
                result = await self._process_video(project, video, now)
            except PersistenceError:
                raise  # fatal: see _check()
            except Exception:
                logger.exception("Could not process %s; will retry", video.video_id)
                self._note_failure(video, FailureReason.PROCESSING_CRASHED)
                result = video
            kept = [result] if isinstance(result, PendingVideo) else []
            if not kept:
                self._reported.forget(video.listed)
            if video in self._state.pending:  # or it was dropped meanwhile, and stays out
                i = self._state.pending.index(video)
                self._state.pending[i : i + 1] = kept
            self._state.save()
            if result is Refusal.TOKEN:
                break  # the videos after this one are still in state.pending
        await self._report_failures()

    async def _resolve_projects(self, settings: set[str]) -> dict[str, Project | None]:
        """One _resolve_project call per distinct configured project setting, keyed by
        that setting so callers can look up by whatever channels.json holds.
        Each call uses the client's cached project list, which look_before_fetching() has just
        read. claude.ai is only asked again if /refresh empties that cache in between."""
        return {
            setting: await asyncio.to_thread(_resolve_project, self._client, setting)
            for setting in settings
        }

    async def run(self) -> None:
        logger.info(
            "Poller started: %d channel(s), interval %ds",
            len(self._channels),
            self._config.poller.poll_interval,
        )
        while True:
            self._wake_up.clear()
            await self._check()
            await wait_for_next_check(self._wake_up, self._config.poller.poll_interval)


async def run_poller(app: BotApp, config: Config) -> None:
    default_project = config.poller.auto_transcript_project
    if not default_project:
        logger.info("AUTO_TRANSCRIPT_PROJECT not set; poller disabled")
        return

    client: ClaudeClient = app.bot_data["claude_client"]
    queue: Queue = app.bot_data["queue"]
    reported: ReportedFailures = app.bot_data["reported_failures"]
    wake_ups: WakeUps = app.bot_data["wake_ups"]

    config.storage.data_dir.mkdir(parents=True, exist_ok=True)
    state_path = config.storage.poller_state_file
    state = PollerState.load(state_path)

    # Startup stays fail-closed on a file that isn't a list at all — that's a configuration
    # error, and starting up watching nothing would hide it. With a bad row, the bot starts
    # with the others: refusing would stop the chat and every good channel too. The first
    # check finds the bad row again and reports it.
    channels, bad_rows = load_usable_channels(config.poller.channels_path)
    poller = TranscriptPoller(
        app,
        config,
        client,
        queue,
        channels,
        state,
        default_project,
        reported,
        blocked_list=app.bot_data["pending_transcripts"],
        wake_up=wake_ups.poller,
        rows_left_out=bool(bad_rows),
    )
    app.bot_data["poller"] = poller  # for /drop, already while the channels are being read
    synced = await sync_channels(
        config.poller.channels_path,
        state,
        config.transcript.proxy,
        channels,
        reported,
    )
    if not synced.channels:
        # Not fatal any more: every tick re-reads the file, so a watch list that is
        # empty (or missing) at startup starts working the moment /subscribe writes one.
        logger.warning(
            "No channels configured (%s); poller idle until one is added",
            config.poller.channels_path,
        )

    poller._use_channels(synced)
    await poller.run()
