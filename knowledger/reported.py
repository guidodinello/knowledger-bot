"""What the user has already been told, and what has to be remembered about each problem to
decide the next message. Saved in `reported.json`, so that a restart repeats nothing.

It's a file of its own because the previous version refuses a list with a field it doesn't
know. It holds ids, reasons and dates, and never a title, a transcript or an error text.

Losing it costs a repeated message or a longer wait, so no problem with it ever stops the bot."""

import hashlib
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum, StrEnum, auto
from pathlib import Path
from typing import Any

from logger import get_logger

from .persistence import PersistenceError, atomic_write_json, load_json
from .transcript import SETUP_REASONS, FailureReason
from .waiting import RULES, Clock, Reason, Scope, Verdict, WaitReason, judge, parse_date

logger = get_logger(__name__)

_REASONS_BY_NAME: dict[str, Reason] = {reason.name: reason for reason in RULES}

# Failures that are YouTube's own answer about a video, so it isn't blocking.
_YOUTUBE_ANSWERED = frozenset(
    {
        FailureReason.NO_CAPTIONS,
        FailureReason.VIDEO_GONE,
        FailureReason.AGE_RESTRICTED,
        FailureReason.UNPLAYABLE,
    },
)

# What a fetch that works says nothing about.
_NOT_ABOUT_THE_FETCH = frozenset({*WaitReason, FailureReason.PROCESSING_CRASHED})


class ListName(StrEnum):
    POLLER = "poller"
    BLOCKED = "blocked"
    QUEUE = "queue"


@dataclass(frozen=True, slots=True)
class ListedVideo:
    """A video in one list. The same video can wait in several lists and for several
    projects, and each of those is reported on its own."""

    list_name: ListName
    video_id: str
    project_id: str = ""  # empty in the poller's list, which holds each video once


class CheckProblem(Enum):
    """A problem that belongs to no video and isn't a wait."""

    LIST_REFUSED = auto()  # channels.json, or some of its rows, can't be used
    CHECK_FAILED = auto()  # the poller's check stopped halfway
    TOKEN_DEAD = auto()


@dataclass(frozen=True, slots=True)
class Mark:
    """Something the user was told."""

    reason: Reason
    # None for the cause itself: while it's marked, no other video is reported for it.
    video: ListedVideo | None = None
    about: str = ""  # which project, channel or document, for the reasons that have one


@dataclass(slots=True)
class _Memory:
    """What is known about a video that is still waiting."""

    last_problem: Reason | None = None
    upload_fails_since: datetime | None = None
    no_transcript_since: datetime | None = None
    blocked_since: datetime | None = None


def fingerprint(text: str) -> str:
    """Tells two texts apart without saving either."""
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _kind(reason: Reason) -> Reason:
    """YouTube refusing and YouTube not answering are the same outage."""
    return FailureReason.BLOCKED if reason is FailureReason.NO_ANSWER else reason


@dataclass(slots=True)
class ReportedFailures:
    """One instance is shared by the three loops and the chat handlers.

    A video isn't named again for the same reason, unless it left its list or, for a reason about
    getting its transcript, a fetch worked. A problem that several videos share is one message
    while it lasts. A claude.ai block counts as over once claude.ai lists the projects, also if
    uploads are still blocked. So does what was counted as a failed upload only because the list
    couldn't be asked for. The videos that message didn't name can still be reported later, if
    the problem ends for the others and not for them.

    A report is marked before it's sent, so that two loops can't both send it. It's only
    written once it was delivered, so that a crash in between can't swallow it."""

    path: Path
    _marks: set[Mark] = field(default_factory=set)
    _being_sent: set[Mark | CheckProblem] = field(default_factory=set)
    _check_problems: dict[CheckProblem, str] = field(default_factory=dict)  # with their details
    _memory: dict[ListedVideo, _Memory] = field(default_factory=dict)
    _feeds_fail_since: dict[str, datetime] = field(default_factory=dict)  # by lowercase handle
    _written: dict[str, Any] | None = None
    # Videos whose failed uploads are counted from a check that couldn't ask for the project
    # list, so nothing was tried. Not saved: after a restart they count like any other.
    _counted_without_an_upload: set[ListedVideo] = field(default_factory=set)

    # --- The file ---

    @classmethod
    def load(cls, path: Path) -> ReportedFailures:
        reported = cls(path)
        try:
            raw = load_json(path)
            if raw is not None:
                reported._read(raw)
        except PersistenceError, AttributeError, KeyError, TypeError, ValueError:
            logger.exception("Can't use %s; some problems may be reported again", path)
            return cls(path)
        return reported

    def _read(self, raw: dict[str, Any]) -> None:
        for mark in raw["reported"]:
            video = None if mark["video"] is None else _read_video(mark["video"])
            self._marks.add(Mark(_REASONS_BY_NAME[mark["reason"]], video, mark["about"]))
        for name, details in raw["check_problems"].items():
            self._check_problems[CheckProblem[name]] = details
        for entry in raw["waiting"]:
            last_problem = entry["last_problem"]
            self._memory[_read_video(entry["video"])] = _Memory(
                None if last_problem is None else _REASONS_BY_NAME[last_problem],
                _read_date(entry["upload_fails_since"]),
                _read_date(entry["no_transcript_since"]),
                _read_date(entry["blocked_since"]),
            )
        for handle, since in raw["feeds_fail_since"].items():
            date = _read_date(since)
            if date is not None:
                self._feeds_fail_since[handle] = date

    def _payload(self) -> dict[str, Any]:
        marks = [
            {
                "reason": mark.reason.name,
                "about": mark.about,
                "video": None if mark.video is None else _video_json(mark.video),
            }
            for mark in self._marks - self._being_sent
        ]
        return {
            "reported": sorted(marks, key=str),
            "check_problems": {
                problem.name: details
                for problem, details in self._check_problems.items()
                if problem not in self._being_sent
            },
            "waiting": [
                {
                    "video": _video_json(video),
                    "last_problem": m.last_problem.name if m.last_problem else None,
                    "upload_fails_since": _date_json(m.upload_fails_since),
                    "no_transcript_since": _date_json(m.no_transcript_since),
                    "blocked_since": _date_json(m.blocked_since),
                }
                for video, m in self._memory.items()
            ],
            "feeds_fail_since": {
                handle: since.isoformat() for handle, since in self._feeds_fail_since.items()
            },
        }

    def save(self) -> None:
        """Write what changed. Only call it from the event loop: every write uses the same
        temporary file."""
        payload = self._payload()
        if payload == self._written:
            return
        try:
            atomic_write_json(self.path, payload)
        except PersistenceError:
            logger.exception("Can't save what was reported; a restart may report it again")
        else:
            self._written = payload

    # --- Problems that belong to no video ---

    def add_check_problem(self, problem: CheckProblem, details: str = "") -> bool:
        """Mark as reported. False if it already was with the same details. Finish with
        delivered() or discard_check_problem()."""
        if self._check_problems.get(problem) == details:
            return False
        self._check_problems[problem] = details
        self._being_sent.add(problem)
        return True

    def has_check_problem(self, problem: CheckProblem) -> bool:
        return problem in self._check_problems

    def discard_check_problem(self, problem: CheckProblem) -> None:
        """It's solved, or its message reached nobody."""
        self._check_problems.pop(problem, None)
        self._being_sent.discard(problem)

    # --- What was reported ---

    def is_reported(
        self,
        reason: Reason,
        video: ListedVideo | None = None,
        about: str = "",
    ) -> bool:
        reason = _kind(reason)
        if video is not None and Mark(reason, video, about) in self._marks:
            return True
        return RULES[reason].scope is not Scope.VIDEO and Mark(reason, None, about) in self._marks

    def mark(
        self,
        reason: Reason,
        video: ListedVideo | None = None,
        about: str = "",
    ) -> frozenset[Mark]:
        """Mark as reported, before sending. Finish with delivered() or undelivered()."""
        reason = _kind(reason)
        marks: set[Mark] = set()
        # Broken settings belong to no video: the next time they break is news for all of them.
        if video is not None and reason not in SETUP_REASONS:
            marks.add(Mark(reason, video, about))
        if RULES[reason].scope is not Scope.VIDEO:
            marks.add(Mark(reason, None, about))
        self._marks |= marks
        self._being_sent |= marks
        return frozenset(marks)

    def delivered(self, marks: Collection[Mark | CheckProblem]) -> None:
        self._being_sent.difference_update(marks)
        self.save()

    def undelivered(self, marks: Collection[Mark]) -> None:
        """Nobody received it, so the next check reports it again."""
        self._marks.difference_update(marks)
        self._being_sent.difference_update(marks)

    # --- What ends a problem ---

    def _end_causes(self, reasons: Collection[Reason], about: str | None = None) -> None:
        self._unmark(
            {
                mark
                for mark in self._marks
                if mark.video is None
                and mark.reason in reasons
                and (about is None or mark.about == about)
            },
        )

    def _unmark(self, marks: set[Mark]) -> None:
        self._marks -= marks
        self._being_sent -= marks

    def fetch_fails(self, reason: FailureReason) -> None:
        """A failure can still show that something else works again."""
        if reason not in SETUP_REASONS:
            self._end_causes(SETUP_REASONS)  # it got as far as asking YouTube
        if reason in _YOUTUBE_ANSWERED:
            self._end_causes({FailureReason.BLOCKED})

    def fetch_works(self, video: ListedVideo) -> None:
        """Keeps what is about the steps after the fetch: when one of those fails at every
        check, the fetch works at every check."""
        self._end_causes({*SETUP_REASONS, FailureReason.BLOCKED})
        if video in self._memory:
            self._memory[video].blocked_since = None
            self._memory[video].no_transcript_since = None
        self._unmark(
            {m for m in self._marks if m.video == video and m.reason not in _NOT_ABOUT_THE_FETCH},
        )

    def listing_works(self) -> None:
        self._end_causes({WaitReason.LISTING_REFUSED, WaitReason.CLAUDE_BLOCKED})
        self._end_what_was_counted_without_an_upload()

    def _end_what_was_counted_without_an_upload(self) -> None:
        videos = self._counted_without_an_upload
        if not videos:
            return
        failing = WaitReason.UPLOAD_FAILING
        for video in videos:
            self._memory[video].upload_fails_since = None
        self._unmark({m for m in self._marks if m.reason is failing and m.video in videos})
        if not any(m.reason is failing and m.video is not None for m in self._marks):
            self._end_causes({failing})
        videos.clear()

    def project_found(self, about: str) -> None:
        """In a fresh project list."""
        self._end_causes({WaitReason.PROJECT_GONE}, about)

    def upload_works(self, project_id: str) -> None:
        self._end_causes({WaitReason.CLAUDE_BLOCKED, WaitReason.UPLOAD_FAILING})
        self._end_causes({WaitReason.PROJECT_GONE, WaitReason.PROJECT_REFUSED}, project_id)

    def forget(self, video: ListedVideo) -> None:
        """The video left its list."""
        self._memory.pop(video, None)
        self._counted_without_an_upload.discard(video)
        gone = {mark for mark in self._marks if mark.video == video}
        self._unmark(gone)
        # With nobody left waiting for a cause, nothing would ever show that it ended.
        still_waiting = {(m.reason, m.about) for m in self._marks if m.video is not None}
        for mark in gone:
            if (mark.reason, mark.about) not in still_waiting:
                self._unmark({Mark(mark.reason, None, mark.about)})

    def keep_only(self, list_name: ListName, videos: Collection[ListedVideo]) -> None:
        """Forget what left the list unnoticed, such as while the previous version ran."""
        known = {*self._memory, *(mark.video for mark in self._marks if mark.video is not None)}
        for video in known.difference(videos):
            if video.list_name is list_name:
                self.forget(video)

    # --- How long a video has been waiting ---

    def note(
        self,
        video: ListedVideo,
        reason: Reason,
        now: datetime,
        *,
        upload_tried: bool = True,
    ) -> None:
        """Remember the last problem of a video, whether or not it's worth a message."""
        memory = self._memory.setdefault(video, _Memory())
        memory.last_problem = reason
        if reason is WaitReason.UPLOAD_FAILING:
            if upload_tried:
                self._counted_without_an_upload.discard(video)
            elif memory.upload_fails_since is None:
                self._counted_without_an_upload.add(video)
        clock = RULES[reason].clock
        if clock is Clock.FIRST_FAILED_UPLOAD and memory.upload_fails_since is None:
            memory.upload_fails_since = now
        if reason in _YOUTUBE_ANSWERED:
            memory.blocked_since = None
        elif clock is Clock.FIRST_BLOCK and memory.blocked_since is None:
            memory.blocked_since = now
        if reason is FailureReason.UNPLAYABLE:
            memory.no_transcript_since = None
        elif clock is Clock.FIRST_NO_TRANSCRIPT and memory.no_transcript_since is None:
            memory.no_transcript_since = now

    def last_problem(self, video: ListedVideo) -> Reason | None:
        memory = self._memory.get(video)
        return memory.last_problem if memory else None

    def verdict(
        self,
        video: ListedVideo,
        reason: Reason,
        saved_date: str,
        now: datetime,
    ) -> Verdict:
        """`saved_date` is when the video joined its list, as its file has it. If that can't be
        read, the video is never given up on."""
        memory = self._memory.get(video, _Memory())
        since = parse_date(saved_date)
        match RULES[reason].clock:
            case Clock.FIRST_FAILED_UPLOAD:
                since = memory.upload_fails_since or now
            case Clock.FIRST_BLOCK:
                since = memory.blocked_since or now
            case Clock.FIRST_NO_TRANSCRIPT if since is not None:
                since = memory.no_transcript_since or now
            case _:
                pass
        return judge(reason, since, now)

    # --- The feeds of the watched channels ---

    def feed_fails(self, handle: str, since: datetime) -> None:
        """`since` only counts for the first failure in a row."""
        self._feeds_fail_since.setdefault(handle.lower(), since)

    def feed_works(self, handle: str) -> None:
        self._feeds_fail_since.pop(handle.lower(), None)
        self._end_causes({WaitReason.FEED_FAILING}, handle.lower())

    @property
    def feeds_fail_since(self) -> dict[str, datetime]:
        """By lowercase handle."""
        return dict(self._feeds_fail_since)

    def keep_only_feeds(self, handles: Collection[str]) -> None:
        """A channel that left the list starts afresh if it comes back."""
        for handle in self._feeds_fail_since.keys() - {h.lower() for h in handles}:
            self.feed_works(handle)


def _video_json(video: ListedVideo) -> dict[str, str]:
    return {"list": video.list_name, "video": video.video_id, "project": video.project_id}


def _read_video(raw: dict[str, str]) -> ListedVideo:
    return ListedVideo(ListName(raw["list"]), raw["video"], raw["project"])


def _date_json(date: datetime | None) -> str | None:
    return date.isoformat() if date else None


def _read_date(saved: str | None) -> datetime | None:
    if saved is None:
        return None
    date = parse_date(saved)
    if date is None:
        raise ValueError("not a date")
    return date
