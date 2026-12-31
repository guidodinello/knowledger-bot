"""One rule for everything that waits, whichever list it's in: when it's worth a message, that the
message goes out once, and that a restart repeats nothing (#140, #148, #175).

The loops run for real, as in test_one_bad_video.py, with a clock that can be moved."""

import asyncio
import json
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from pathlib import Path
from typing import NoReturn
from unittest.mock import patch

import pytest
from claude_client import AuthError, CloudflareChallengeError, ForbiddenError
from curl_cffi.requests.exceptions import HTTPError, RequestException

from knowledger.pending_transcripts import DropResult, drop_video
from knowledger.poller import Channel, PendingVideo, save_channels
from knowledger.reported import CheckProblem, ListedVideo, ListName, ReportedFailures
from knowledger.transcript import (
    FailureReason,
    TranscriptError,
    TranscriptTransportError,
    TranscriptUnavailable,
    TranscriptUnexpectedError,
    TranscriptUnplayable,
)
from knowledger.waiting import EXPLANATIONS, RULES, Clock, Reason, Verdict, WaitReason
from knowledger.youtube import build_doc_name
from tests.conftest import http_response
from tests.test_one_bad_video import (
    BlockedListLoop,
    Killed,
    Loop,
    PollerLoop,
    QueueLoop,
    World,
    _ago,
)
from tests.test_one_bad_video import blocked_list as blocked_list  # fixtures
from tests.test_one_bad_video import loop as loop
from tests.test_one_bad_video import poller as poller
from tests.test_one_bad_video import world as world

A_MOMENT = timedelta(minutes=5)
BLOCK = CloudflareChallengeError("no", status_code=403)
AnyLoop = PollerLoop | BlockedListLoop | QueueLoop


def _check(loop: AnyLoop) -> None:
    """A whole check, with what it saves at the end."""
    if isinstance(loop, PollerLoop):
        asyncio.run(loop.poller._check())
    else:
        loop.check()


def _restart[L: AnyLoop](loop: L) -> L:
    """The same loop in a new process, which only has the files."""
    loop.world.restart()
    return type(loop)(loop.world)


# --- The table -----------------------------------------------------------------------


@pytest.mark.parametrize("reason", [*FailureReason, *WaitReason], ids=lambda r: r.name)
def test_every_reason_has_a_rule_and_an_explanation(reason: Reason) -> None:
    assert reason in RULES
    assert EXPLANATIONS[reason]
    assert not EXPLANATIONS[reason].endswith(".")


def test_reasons_have_different_names() -> None:
    """The file tells them apart by name."""
    names = [reason.name for reason in (*FailureReason, *WaitReason)]
    assert len(set(names)) == len(names)


# --- When it's worth a message -------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "limit", "words"),
    [
        (TranscriptTransportError("v"), timedelta(days=2), "YouTube blocked"),
        (
            TranscriptTransportError("v", FailureReason.NO_ANSWER),
            timedelta(days=2),
            EXPLANATIONS[FailureReason.NO_ANSWER],
        ),
        (TranscriptUnplayable("v", "Private"), timedelta(days=3), "Private"),
        (TranscriptUnavailable("v"), timedelta(days=3), "Still no captions after 3 days"),
        (
            TranscriptUnavailable("v", FailureReason.VIDEO_GONE),
            timedelta(days=3),
            "I waited 3 days",
        ),
    ],
    ids=["blocked", "no-answer", "unplayable", "no-captions", "video-gone"],
)
def test_both_lists_speak_at_the_same_time_and_once(
    world: World,
    loop: Loop,
    error: TranscriptError,
    limit: timedelta,
    words: str,
) -> None:
    loop.put("v", waiting_since=_ago())
    world.errors["v"] = error
    _check(loop)

    world.clock.wait(days=limit.days - 1, hours=23, minutes=55)
    _check(loop)
    assert world.app.bot.texts == []
    assert loop.waiting == ["v"]

    world.clock.ahead += A_MOMENT
    for _ in range(3):
        _check(loop)
    [text] = world.app.bot.texts
    assert words in text


@pytest.mark.parametrize("before", ["unplayable", "bot-is-off", "worked-meanwhile"])
def test_one_block_of_an_old_entry_is_not_a_warning(
    world: World,
    loop: Loop,
    before: str,
) -> None:
    """Blocks are routine: only one that lasts is worth a message."""
    loop.put("v", waiting_since=_ago())
    if before == "worked-meanwhile":
        world.errors["v"] = TranscriptTransportError("v")
        _check(loop)
    if before != "bot-is-off":
        world.errors["v"] = TranscriptUnplayable("v", "Premieres soon")
        world.clock.wait(days=1)
        _check(loop)
    world.clock.wait(days=2, hours=12)
    world.errors["v"] = TranscriptTransportError("v")

    _check(loop)

    assert world.app.bot.texts == []


def test_a_block_that_lasts_is_reported_despite_restarts(world: World, loop: Loop) -> None:
    loop.put("v", waiting_since=_ago())
    world.errors["v"] = TranscriptTransportError("v")
    for _ in range(3):
        _check(loop)
        world.clock.wait(days=1)
        loop = _restart(loop)

    [text] = world.app.bot.texts
    assert "YouTube blocked" in text


def test_a_failed_upload_after_a_block_starts_its_own_wait(world: World, loop: Loop) -> None:
    loop.put("v", waiting_since=_ago())
    world.errors["v"] = TranscriptTransportError("v")
    _check(loop)
    world.clock.wait(days=1, hours=22)
    _check(loop)
    del world.errors["v"]
    world.client.uploads_fail = True

    _check(loop)

    assert world.app.bot.texts == []


def test_a_fetch_that_works_ends_the_block(world: World, loop: Loop) -> None:
    loop.put("v", waiting_since=_ago())
    world.errors["v"] = TranscriptTransportError("v")
    _check(loop)
    world.clock.wait(days=1)
    del world.errors["v"]
    world.client.uploads_fail = True
    _check(loop)
    world.clock.wait(days=1, hours=1)
    world.errors["v"] = TranscriptTransportError("v")

    _check(loop)

    assert world.app.bot.texts == []


def test_an_overwrite_that_waits_for_a_token_is_only_in_the_message_about_it(world: World) -> None:
    """The old copy is still there, so nothing is lost."""
    queue = QueueLoop(world)
    queue.put("a", "v", overwrite_doc_uuid="old copy")
    world.client.refuses_with = AuthError("expired")
    for _ in range(3):
        _check(queue)
        world.clock.wait(days=1)

    [text] = world.app.bot.texts
    assert "session token" in text
    assert "Title" not in text


# --- A project list that couldn't be asked for -------------------------------------------


def _lose_the_list(world: World) -> None:
    """claude.ai can't be reached, and no project list is in memory, as after a restart."""
    world.client.has_projects = False
    world.client.listing_fails_with = RequestException("timed out")


def _get_the_list_back(world: World) -> None:
    world.client.has_projects = True
    world.client.listing_fails_with = None


def test_a_list_that_works_ends_what_a_failed_one_counted(
    world: World,
    blocked_list: BlockedListLoop,
) -> None:
    blocked_list.put("v")
    _lose_the_list(world)
    _check(blocked_list)
    _get_the_list_back(world)
    world.errors["v"] = TranscriptTransportError("v")
    _check(blocked_list)
    world.clock.wait(hours=25)

    _lose_the_list(world)
    _check(blocked_list)

    assert world.app.bot.texts == []


def test_a_second_outage_of_the_list_is_reported_too(
    world: World,
    blocked_list: BlockedListLoop,
) -> None:
    """Nothing is uploaded in between, and the video stays in the list."""
    blocked_list.put("v")
    world.errors["v"] = TranscriptTransportError("v")
    for _ in range(2):
        _lose_the_list(world)
        _check(blocked_list)
        world.clock.wait(hours=25)
        _check(blocked_list)
        _get_the_list_back(world)
        _check(blocked_list)

    assert len(world.app.bot.texts) == 2
    assert all("keeps failing" in text for text in world.app.bot.texts)


@pytest.mark.parametrize("tried_before", [True, False], ids=["before", "with-the-old-list"])
def test_a_list_that_works_does_not_end_an_upload_that_failed(
    world: World,
    blocked_list: BlockedListLoop,
    tried_before: bool,
) -> None:
    blocked_list.put("v")
    world.client.uploads_fail = True
    if tried_before:
        _check(blocked_list)
        _lose_the_list(world)
        _check(blocked_list)
    else:
        _lose_the_list(world)
        _check(blocked_list)
        world.client.has_projects = True  # something else loaded it, and then it's gone again
        _check(blocked_list)
    _get_the_list_back(world)
    world.clock.wait(hours=25)

    _check(blocked_list)

    [text] = world.app.bot.texts
    assert "keeps failing" in text


def test_video_dropped_while_the_list_cannot_be_asked_for(
    world: World,
    blocked_list: BlockedListLoop,
) -> None:
    blocked_list.put("v1", "v2")
    _lose_the_list(world)
    _check(blocked_list)
    dropped = asyncio.run(
        drop_video(
            blocked_list.store,
            world.queue,
            world.processor,
            world.reported,
            "p",
            "v1",
            overwrite_mentioned=False,
        ),
    )
    assert dropped is DropResult.DROPPED
    _get_the_list_back(world)

    _check(blocked_list)

    assert world.client.saved == ["text of v2"]


def test_queued_upload_that_keeps_failing_is_reported_after_a_day(world: World) -> None:
    queue = QueueLoop(world)
    queue.put("v")
    world.client.uploads_fail = True
    _check(queue)
    world.clock.wait(hours=23, minutes=55)
    _check(queue)
    assert world.app.bot.texts == []

    world.clock.ahead += A_MOMENT
    for _ in range(3):
        _check(queue)

    [text] = world.app.bot.texts
    assert "The upload to claude.ai keeps failing" in text


def test_an_overwrite_that_cannot_be_uploaded_is_reported_like_any_upload(world: World) -> None:
    queue = QueueLoop(world)
    queue.put("v", overwrite_doc_uuid="old copy")
    world.client.doc_names["p"] = ["old copy"]
    world.client.uploads_fail = True
    _check(queue)
    world.clock.wait(hours=23, minutes=55)
    _check(queue)
    assert world.app.bot.texts == []

    world.clock.ahead += A_MOMENT
    for _ in range(3):
        _check(queue)

    [text] = world.app.bot.texts
    assert "The upload to claude.ai keeps failing" in text
    assert "is full" not in text
    assert "couldn't delete the old one" not in text


@pytest.mark.parametrize("docs", [["old copy"], ["another"]], ids=["old-there", "old-gone"])
def test_an_overwrite_that_claude_refuses_may_need_the_old_copy_deleted(
    world: World,
    docs: list[str],
) -> None:
    """If it's gone, the owner could take another document for it."""
    queue = QueueLoop(world)
    queue.put("v", overwrite_doc_uuid="old copy")
    world.client.doc_names["p"] = docs
    too_large = http_response(HTTPStatus.CONTENT_TOO_LARGE)
    refusal = HTTPError("HTTP Error 413", response=too_large)
    with patch.object(world.client, "upload_content", side_effect=refusal):
        _check(queue)
        world.clock.wait(hours=24)
        _check(queue)

    [text] = world.app.bot.texts
    assert "The upload to claude.ai keeps failing" in text
    advice = "If the project is full, delete the old copy in claude.ai"
    assert (advice in text) is (docs == ["old copy"])


@pytest.mark.parametrize(
    ("docs", "said"),
    [
        pytest.param(["old copy"], "The old one is still there", id="old-there"),
        pytest.param([], "the project may have no copy. I still have its text", id="old-gone"),
    ],
)
def test_a_new_copy_that_claude_does_not_list_is_reported_after_six_hours(
    world: World,
    docs: list[str],
    said: str,
) -> None:
    queue = QueueLoop(world)
    queue.put("v", overwrite_doc_uuid="old copy")
    world.client.doc_names["p"] = docs
    with patch.object(world.client, "upload_content", return_value=None) as upload:
        _check(queue)
        world.clock.wait(hours=5, minutes=55)
        _check(queue)
        assert world.app.bot.texts == []
        world.clock.ahead += A_MOMENT
        for _ in range(3):
            _check(queue)

    assert upload.call_count == 1
    [text] = world.app.bot.texts
    assert "I couldn't finish replacing this video" in text
    assert "claude.ai accepted the new copy but doesn't list it" in text
    assert said in text
    assert ("/drop" in text) is bool(docs)  # the bot may have the only text


def _two_copies(world: World, video_id: str = "v") -> QueueLoop:
    """The new copy is saved, and from now on the old one can't be deleted."""
    queue = QueueLoop(world)
    queue.put(video_id, overwrite_doc_uuid="old copy")
    world.client.doc_names["p"] = ["old copy"]
    world.client.deletes_fail_with = RequestException("claude.ai is having a bad day")
    _check(queue)
    assert world.client.doc_names["p"] == ["old copy", f"Queued Title {video_id}"]
    return queue


@pytest.mark.parametrize(
    "error",
    [RequestException("no"), ForbiddenError("no"), BLOCK],
    ids=["fails", "forbidden", "blocked"],
)
def test_two_copies_are_reported_once_six_hours_after_the_first_failed_delete(
    world: World,
    error: Exception,
) -> None:
    queue = QueueLoop(world)
    queue.put("v", overwrite_doc_uuid="old copy")
    world.client.doc_names["p"] = ["old copy"]
    world.client.token_is_dead = True
    _check(queue)
    world.clock.wait(days=3)  # it doesn't count: nothing had failed for this video
    world.client.token_is_dead = False
    world.client.deletes_fail_with = error
    _check(queue)
    world.clock.wait(hours=5, minutes=55)
    _check(queue)
    assert not any("delete" in text for text in world.app.bot.texts)

    world.clock.ahead += A_MOMENT
    for _ in range(3):
        _check(queue)
        queue = _restart(queue)

    [text] = [text for text in world.app.bot.texts if "delete" in text]
    assert "I couldn't finish replacing this video" in text
    assert "The new copy is saved, but I couldn't delete the old one yet" in text
    assert "Title v" in text
    assert len(world.client.saved) == 1

    world.client.deletes_fail_with = None
    _check(queue)
    assert world.client.doc_names["p"] == ["Queued Title v"]
    assert queue.waiting == []


def test_two_copies_are_reported_apart_from_the_videos_that_are_not_saved(world: World) -> None:
    queue = _two_copies(world)
    queue.put("other")
    world.client.uploads_fail = True
    _check(queue)
    world.clock.wait(hours=24)

    _check(queue)

    replacing, saving = sorted(world.app.bot.texts)
    assert "I couldn't finish replacing this video" in replacing
    assert "Title v" in replacing
    assert "Title other" not in replacing
    assert "I couldn't save this video" in saving
    assert "Title other" in saving
    assert "Title v" not in saving


def test_two_copies_are_reported_even_if_the_version_before_reported_the_overwrite(
    world: World,
) -> None:
    """It used the same name for another problem: that there may be no copy."""
    video = ListedVideo(ListName.QUEUE, "v", "p")
    world.reported.note(video, WaitReason.OVERWRITE_UNFINISHED, datetime.now(UTC))
    world.reported.delivered(world.reported.mark(WaitReason.OVERWRITE_UNFINISHED, video))
    world.restart()
    queue = _two_copies(world)
    world.clock.wait(hours=6)

    _check(queue)

    assert any("I couldn't delete the old one yet" in text for text in world.app.bot.texts)


CANNOT_LIST = pytest.mark.parametrize(
    "error",
    [RequestException("no"), ForbiddenError("no"), BLOCK],
    ids=["fails", "forbidden", "blocked"],
)
OLD_COPY = {"uuid": "old copy", "file_name": "Queued Title v"}


@CANNOT_LIST
def test_a_sent_copy_that_cannot_be_checked_is_not_an_upload_that_fails(
    world: World,
    error: Exception,
) -> None:
    queue = QueueLoop(world)
    queue.put("v", overwrite_doc_uuid="old copy")
    with patch.object(world.client, "list_docs", side_effect=[[OLD_COPY], *[error] * 4]):
        _check(queue)
        world.clock.wait(hours=5, minutes=55)
        _check(queue)
        assert world.app.bot.texts == []
        world.clock.ahead += A_MOMENT
        _check(queue)
        world.clock.wait(days=2)
        _check(queue)

    [text] = world.app.bot.texts
    assert "I sent the new copy, but I can't read the project to check it" in text
    assert "couldn't save" not in text
    assert world.client.saved == ["text of v"]


@CANNOT_LIST
def test_a_project_that_is_gone_after_the_copy_was_sent_is_reported(
    world: World,
    error: Exception,
) -> None:
    queue = QueueLoop(world)
    queue.put("v", overwrite_doc_uuid="old copy")
    elsewhere = [{"uuid": "another", "name": "Another"}]
    with (
        patch.object(world.client, "list_docs", side_effect=[[OLD_COPY], error]),
        patch.object(world.client, "fetch_projects", return_value=elsewhere),
    ):
        _check(queue)

    [text] = world.app.bot.texts
    assert "Its project isn't in your Claude account" in text


def test_two_copies_are_reported_after_another_problem_of_the_same_overwrite(
    world: World,
) -> None:
    """Their advice is different."""
    queue = QueueLoop(world)
    queue.put("v", overwrite_doc_uuid="old copy")
    world.client.doc_names["p"] = ["old copy"]
    with patch.object(world.client, "upload_content", return_value=None):
        _check(queue)
        world.clock.wait(hours=6)
        _check(queue)
    world.client.upload_content("p", "text of v", "Queued Title v")  # now it's listed
    world.client.deletes_fail_with = RequestException("no")

    _check(queue)

    not_listed, two_copies = world.app.bot.texts
    assert "doesn't list it" in not_listed
    assert "I couldn't delete the old one yet" in two_copies


def test_poller_saves_no_third_copy_between_the_two(world: World, poller: PollerLoop) -> None:
    queue = _two_copies(world)
    poller.put("v")

    _check(poller)
    world.client.deletes_fail_with = None
    _check(queue)

    assert world.client.saved == ["text of v"]
    assert world.client.doc_names["p"] == ["Queued Title v"]


def test_a_blocked_upload_starts_counting_again_after_one_that_works(world: World) -> None:
    queue = QueueLoop(world)
    queue.put("a")
    world.client.refuses_with = BLOCK
    _check(queue)
    world.clock.wait(days=1)
    world.client.refuses_with = None
    _check(queue)
    queue.put("a")
    world.client.refuses_with = BLOCK
    _check(queue)
    world.clock.wait(days=1, hours=1)

    _check(queue)

    assert world.app.bot.texts == ["✅ Saved, after waiting in the queue\n" + _subject("a")]


def _subject(video_id: str) -> str:
    return f'<a href="https://youtu.be/{video_id}">Title {video_id}</a> — Ch'


@pytest.mark.parametrize("saved", ["soon", ""])
def test_a_date_that_cannot_be_read_is_said_once_and_loses_nothing(
    world: World,
    loop: Loop,
    saved: str,
) -> None:
    """The same answer in every list."""
    loop.put("v")
    loop.set_waiting_since(saved)
    world.errors["v"] = TranscriptUnavailable("v")

    for _ in range(3):
        _check(loop)

    assert loop.waiting == ["v"]
    [text] = world.app.bot.texts
    assert "I can't read since when it waits" in text


@pytest.mark.parametrize(
    "fetch_error",
    [None, TranscriptTransportError("v"), TranscriptUnplayable("v", None)],
    ids=["none", "blocked", "unplayable"],
)
def test_failed_fetches_do_not_put_off_the_warning_about_uploads(
    world: World,
    loop: Loop,
    fetch_error: TranscriptError | None,
) -> None:
    """Failed fetches are routine, and each check fetches again before uploading."""
    loop.put("v", waiting_since=_ago())
    world.client.uploads_fail = True
    _check(loop)
    for _ in range(3):
        world.clock.wait(hours=8)
        if fetch_error is not None:
            world.errors["v"] = fetch_error
        _check(loop)
        world.errors.clear()
        _check(loop)

    [text] = world.app.bot.texts
    assert "The upload to claude.ai keeps failing" in text


def test_a_transcript_that_arrived_ends_the_wait_for_captions(world: World, loop: Loop) -> None:
    """It could be uploaded any day, so the video isn't one without captions."""
    loop.put("v", waiting_since=_ago())
    world.errors["v"] = TranscriptUnavailable("v")
    _check(loop)
    world.clock.wait(days=2)
    world.errors.clear()
    world.client.uploads_fail = True
    _check(loop)
    world.clock.wait(days=2)
    world.errors["v"] = TranscriptUnavailable("v")

    _check(loop)

    assert loop.waiting == ["v"]


# --- What ends each clock ------------------------------------------------------------

FETCH_WORKS = "the fetch works"
OTHER_UPLOAD_WORKS = "another video's upload works"
LEFT_THE_LIST = "the video leaves its list"
ANSWERS = [*FailureReason, *WaitReason, FETCH_WORKS, OTHER_UPLOAD_WORKS, LEFT_THE_LIST]
NO_TRANSCRIPT = {
    FailureReason.NO_CAPTIONS,
    FailureReason.VIDEO_GONE,
    FailureReason.AGE_RESTRICTED,
}
# Which reason starts each clock, and all that ends it. Nothing else does.
ENDS = {
    Clock.SAVED_DATE: (FailureReason.UNPLAYABLE, set()),
    Clock.FIRST_NO_TRANSCRIPT: (
        FailureReason.NO_CAPTIONS,
        {FailureReason.UNPLAYABLE, FETCH_WORKS, LEFT_THE_LIST},
    ),
    Clock.FIRST_BLOCK: (
        FailureReason.BLOCKED,
        {*NO_TRANSCRIPT, FailureReason.UNPLAYABLE, FETCH_WORKS, LEFT_THE_LIST},
    ),
    # Not by an upload that works: the video leaves its list then.
    Clock.FIRST_FAILED_UPLOAD: (WaitReason.UPLOAD_FAILING, {LEFT_THE_LIST}),
}


def test_every_clock_is_in_the_table() -> None:
    assert set(ENDS) == set(Clock)
    assert all(RULES[starts].clock is clock for clock, (starts, _) in ENDS.items())


@pytest.mark.parametrize("answer", ANSWERS, ids=str)
@pytest.mark.parametrize("clock", Clock, ids=lambda c: c.name)
def test_what_ends_each_clock(tmp_path: Path, clock: Clock, answer: Reason | str) -> None:
    reason, ends = ENDS[clock]
    video = ListedVideo(ListName.POLLER, "v")
    reported = ReportedFailures(tmp_path / "reported.json")
    start = datetime.now(UTC)
    reported.note(video, reason, start)
    halfway = start + timedelta(hours=1)
    if answer == FETCH_WORKS:
        reported.fetch_works(video)
    elif answer == OTHER_UPLOAD_WORKS:
        reported.upload_works("p")
    elif answer == LEFT_THE_LIST:
        reported.forget(video)
    elif isinstance(answer, FailureReason | WaitReason):
        if isinstance(answer, FailureReason):
            reported.fetch_fails(answer)
        reported.note(video, answer, halfway)

    limit = RULES[reason].warn_after or RULES[reason].give_up_after
    assert limit is not None
    verdict = reported.verdict(video, reason, start.isoformat(), start + limit)

    assert (verdict is Verdict.KEEP) == (answer in ends)


# --- One message for one problem -----------------------------------------------------


def test_a_block_is_one_message_for_every_list(
    world: World,
    poller: PollerLoop,
    blocked_list: BlockedListLoop,
) -> None:
    """Also for a video that crosses the limit later, and when YouTube stops answering."""
    poller.put("a", "b")
    blocked_list.put("c")
    world.errors = {v: TranscriptTransportError(v) for v in "abcd"}
    _check(poller)
    _check(blocked_list)
    world.clock.wait(days=1)
    blocked_list.put("d")
    _check(blocked_list)
    world.clock.wait(days=1)
    _check(poller)
    _check(blocked_list)
    assert len(world.app.bot.texts) == 1
    world.clock.wait(days=1)
    world.errors = {v: TranscriptTransportError(v, FailureReason.NO_ANSWER) for v in "abcd"}

    _check(poller)
    _check(blocked_list)

    assert len(world.app.bot.texts) == 1


def test_a_second_block_of_claude_is_reported_if_the_project_list_worked_in_between(
    world: World,
    blocked_list: BlockedListLoop,
) -> None:
    """Nothing was uploaded between them, and the video named the first time is still there."""
    queue = QueueLoop(world)
    world.client.refuses_with = BLOCK
    for video in "ab":
        queue.put(video)
        _check(queue)
        world.clock.wait(days=2)
        _check(queue)
        assert f"Title {video}" in world.app.bot.texts[-1]
        blocked_list.put("c", waiting_since=_ago())
        world.errors["c"] = TranscriptUnavailable("c")
        _check(blocked_list)  # gets the project list

    assert len(world.app.bot.texts) == 2


def test_the_project_list_of_the_queue_also_ends_a_block_of_claude(world: World) -> None:
    queue = QueueLoop(world)
    for video in "ab":
        world.client.refuses_with = BLOCK
        queue.put(video)
        _check(queue)
        world.clock.wait(days=2)
        _check(queue)
        assert f"Title {video}" in world.app.bot.texts[-1]
        world.client.refuses_with = ForbiddenError("no")  # so it asks for the list
        _check(queue)


def test_a_video_is_named_once_when_the_block_comes_and_goes(
    world: World,
    poller: PollerLoop,
) -> None:
    poller.put("v", waiting_since=_ago())
    for _ in range(2):
        world.errors["v"] = TranscriptUnplayable("v", None)  # YouTube answers
        _check(poller)
        world.errors["v"] = TranscriptTransportError("v")
        _check(poller)
        world.clock.wait(days=2)
        _check(poller)

    assert len(world.app.bot.texts) == 1


def test_a_video_left_out_of_the_message_is_reported_if_only_the_others_recover(
    world: World,
    poller: PollerLoop,
) -> None:
    world.errors = {v: TranscriptTransportError(v) for v in "ab"}
    poller.put("a")
    _check(poller)
    world.clock.wait(days=1)
    poller.put("b")
    _check(poller)
    world.clock.wait(days=1)
    _check(poller)
    assert len(world.app.bot.texts) == 1
    del world.errors["a"]
    _check(poller)
    world.app.bot.sent.clear()
    world.clock.wait(days=1)

    _check(poller)

    [text] = world.app.bot.texts
    assert "Title b" in text


# --- A project that is gone ----------------------------------------------------------


def test_nothing_is_fetched_for_a_project_that_is_gone(world: World, loop: Loop) -> None:
    loop.put("a", "b")
    world.client.projects = [{"uuid": "other", "name": "Other"}]

    for _ in range(3):
        _check(loop)

    assert world.fetched == []
    assert loop.waiting == ["a", "b"]
    [text] = world.app.bot.texts
    assert "Title a" in text
    assert "Title b" in text
    assert ("/unsubscribe" if isinstance(loop, PollerLoop) else "/drop") in text


def test_an_old_project_list_does_not_say_that_a_project_is_gone(world: World, loop: Loop) -> None:
    loop.put("v")
    world.client.projects = []
    world.client.listing_fails_with = RequestException("timed out")

    _check(loop)

    assert not any("isn't" in text for text in world.app.bot.texts)


@pytest.mark.parametrize("meanwhile", ["project-gone", "youtube-blocks", "bot-is-off"])
def test_a_stream_that_airs_while_nobody_can_ask_still_gets_its_captions(
    world: World,
    loop: Loop,
    meanwhile: str,
) -> None:
    loop.put("live")
    world.errors["live"] = TranscriptUnplayable("live", "Premieres soon")
    _check(loop)
    projects = world.client.projects
    if meanwhile == "project-gone":
        world.client.projects = []
    world.errors["live"] = TranscriptTransportError("live")
    for _ in range(4):
        world.clock.wait(days=1)
        if meanwhile != "bot-is-off":
            _check(loop)
    world.client.projects = projects
    world.errors["live"] = TranscriptUnavailable("live")

    _check(loop)

    assert loop.waiting == ["live"]


def test_blocks_and_restarts_do_not_extend_the_wait_for_captions(world: World, loop: Loop) -> None:
    """Both are routine, so a video without captions would never be given up on."""
    loop.put("v")
    for _ in range(3):
        loop = _restart(loop)
        world.errors["v"] = TranscriptUnavailable("v")
        _check(loop)
        world.clock.wait(hours=12)
        world.errors["v"] = TranscriptTransportError("v")
        _check(loop)
        world.clock.wait(hours=12)
    world.errors["v"] = TranscriptUnavailable("v")

    _check(loop)

    assert loop.waiting == []


def test_the_wait_for_captions_starts_again_if_the_video_stops_playing(
    world: World,
    loop: Loop,
) -> None:
    loop.put("v")
    for answer in (TranscriptUnavailable("v"), TranscriptUnplayable("v", "Premieres soon")):
        world.errors["v"] = answer
        _check(loop)
        world.clock.wait(days=2)
    world.errors["v"] = TranscriptUnavailable("v")

    _check(loop)

    assert loop.waiting == ["v"]


def test_a_project_that_goes_away_again_is_reported_again(world: World, loop: Loop) -> None:
    loop.put("v")
    projects = world.client.projects
    world.client.projects = []
    _check(loop)
    world.client.projects = projects
    world.errors["v"] = TranscriptUnplayable("v", None)
    _check(loop)
    loop.put("w")
    world.client.projects = []

    _check(loop)

    assert len(world.app.bot.texts) == 2
    assert "Title w" in world.app.bot.texts[1]


def test_the_queue_asks_for_the_project_list_once_and_only_after_a_failure(world: World) -> None:
    queue = QueueLoop(world)
    queue.put("a", "b")
    _check(queue)
    assert world.client.looks == 0
    queue.put("a", "b")
    world.client.refuses_with = ForbiddenError("no")

    _check(queue)

    assert world.client.looks == 1


# --- Restarts ------------------------------------------------------------------------


def _fail_in_the_loop(world: World, loop: AnyLoop) -> None:
    loop.put("bad")
    world.errors["bad"] = TranscriptUnexpectedError("bad")


def test_several_restarts_with_a_failing_video_are_one_report(world: World, loop: Loop) -> None:
    _fail_in_the_loop(world, loop)
    current: AnyLoop = loop

    for _ in range(4):
        _check(current)
        current = _restart(current)

    assert len(world.app.bot.texts) == 1


def test_several_restarts_with_a_failing_upload_are_one_report(world: World) -> None:
    """The limit counts from before the restarts."""
    current: AnyLoop = QueueLoop(world)
    current.put("v")
    world.client.uploads_fail = True

    for _ in range(6):
        _check(current)
        current = _restart(current)
        world.clock.wait(hours=8)

    assert len(world.app.bot.texts) == 1


def test_a_dead_token_is_said_once_across_restarts_and_so_is_the_new_one(
    world: World,
    loop: Loop,
) -> None:
    loop.put("v")
    world.client.token_is_dead = True
    _check(loop)
    loop = _restart(loop)  # type: ignore[assignment]
    _check(loop)
    assert len(world.app.bot.texts) == 1
    world.client.token_is_dead = False
    world.errors["v"] = TranscriptTransportError("v")

    _check(_restart(loop))
    _check(_restart(loop))

    assert [text for text in world.app.bot.texts if "Token accepted" in text] != []
    assert len(world.app.bot.texts) == 2


def test_a_report_that_was_never_delivered_goes_out_after_the_restart(
    world: World,
    loop: Loop,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Killed while sending it, right after another loop saved the file."""
    _fail_in_the_loop(world, loop)

    async def save_and_die(*_args: object, **_kwargs: object) -> NoReturn:
        world.reported.add_check_problem(CheckProblem.CHECK_FAILED)
        world.reported.delivered({CheckProblem.CHECK_FAILED})
        raise Killed

    with monkeypatch.context() as patched:
        patched.setattr(world.app.bot, "send_message", save_and_die)
        with pytest.raises(Killed):
            _check(loop)
    assert world.config.storage.reported_file.exists()

    _check(_restart(loop))

    assert len(world.app.bot.texts) == 1


@pytest.mark.parametrize(
    "content",
    ["[oops", "[]", "{}", '{"reported": [{"reason": "FROM_A_LATER_VERSION"}]}', "null", "7"],
)
def test_a_file_that_cannot_be_used_costs_one_repeated_message(
    world: World,
    loop: Loop,
    content: str,
) -> None:
    _fail_in_the_loop(world, loop)
    _check(loop)
    world.config.storage.reported_file.write_text(content)

    restarted = _restart(loop)
    _check(restarted)
    _check(_restart(restarted))

    assert len(world.app.bot.texts) == 2


def test_a_file_that_cannot_be_written_stops_nothing(world: World, loop: Loop) -> None:
    loop.put("bad", "good")
    world.errors["bad"] = TranscriptUnexpectedError("bad")
    world.config.storage.reported_file.mkdir()  # a file can't take the place of a folder

    _check(loop)
    _check(loop)

    assert world.client.saved == ["text of good"]
    assert len([text for text in world.app.bot.texts if "Title bad" in text]) == 1


def test_the_file_holds_no_title_no_text_and_no_error(
    world: World,
    poller: PollerLoop,
    blocked_list: BlockedListLoop,
) -> None:
    poller.put("a", waiting_since=_ago(days=4))
    blocked_list.put("b", waiting_since=_ago(days=4))
    world.errors["a"] = TranscriptUnplayable("a", "private words")
    world.client.refuses_with = ForbiddenError("a secret in an error")
    world.config.poller.channels_path.write_text('[{"handle": "@someone"}, 7]')

    _check(poller)
    _check(blocked_list)
    _check(QueueLoop(world))

    saved = world.config.storage.reported_file.read_text()
    assert set(json.loads(saved)) == {"reported", "check_problems", "waiting", "feeds_fail_since"}
    assert "UNPLAYABLE" in saved
    for private in ("Title", "text of", "words", "secret", "Ch", "@someone", "row"):
        assert private not in saved


def test_what_left_the_lists_is_forgotten(world: World, loop: Loop) -> None:
    _fail_in_the_loop(world, loop)
    _check(loop)
    del world.errors["bad"]

    _check(loop)

    saved = json.loads(world.config.storage.reported_file.read_text())
    assert (saved["reported"], saved["waiting"]) == ([], [])


# --- The feeds -----------------------------------------------------------------------


def _watch(world: World, *channels: Channel) -> None:
    save_channels(world.config.poller.channels_path, list(channels))


CHANNEL = Channel(handle="@Chan", name="Chan <3", channel_id="c")


class Feed:
    """What the channel's feed answers."""

    def __init__(self) -> None:
        self.videos: list[PendingVideo] = []
        self.is_down = False

    def __call__(self, *_args: object) -> list[PendingVideo]:
        if self.is_down:
            raise RequestException("YouTube blocked us")
        return self.videos

    def publish(self, video_id: str) -> None:
        """Now."""
        now = datetime.now(UTC).isoformat()
        self.videos = [*self.videos, PendingVideo("c", video_id, "T", "Ch", now, now)]


@pytest.fixture
def feed(monkeypatch: pytest.MonkeyPatch) -> Feed:
    feed = Feed()
    monkeypatch.setattr("knowledger.poller.fetch_feed", feed)
    return feed


@pytest.mark.parametrize("was_read_before", [True, False])
def test_a_feed_that_keeps_failing_is_reported_once_after_a_day(
    world: World,
    poller: PollerLoop,
    feed: Feed,
    was_read_before: bool,
) -> None:
    _watch(world, CHANNEL)
    if was_read_before:
        _check(poller)
    feed.is_down = True
    _check(poller)
    world.clock.wait(hours=23, minutes=55)
    _check(poller)
    assert world.app.bot.texts == []

    world.clock.ahead += A_MOMENT
    _check(poller)
    _check(poller)
    _check(_restart(poller))

    [text] = world.app.bot.texts
    assert "I can't read the feed" in text
    assert "Chan &lt;3" in text


def test_a_feed_that_fails_again_after_working_is_reported_again(
    world: World,
    poller: PollerLoop,
    feed: Feed,
) -> None:
    _watch(world, CHANNEL)
    for _ in range(2):
        feed.is_down = True
        _check(poller)
        world.clock.wait(days=1)
        _check(poller)
        feed.is_down = False
        _check(poller)

    assert len(world.app.bot.texts) == 2


def test_a_channel_whose_id_is_never_found_is_reported(
    world: World,
    poller: PollerLoop,
    feed: Feed,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("knowledger.poller.resolve_channel_id", lambda *_args: None)
    _watch(world, replace(CHANNEL, channel_id=None))
    _check(poller)
    world.clock.wait(days=1)

    _check(poller)
    _check(poller)

    [text] = world.app.bot.texts
    assert "I can't read the feed" in text


def test_a_restart_before_the_first_read_does_not_skip_the_videos_in_between(
    world: World,
    poller: PollerLoop,
    feed: Feed,
) -> None:
    feed.publish("before")
    _watch(world, CHANNEL)
    feed.is_down = True
    _check(poller)
    feed.publish("during")
    restarted = _restart(poller)
    assert isinstance(restarted, PollerLoop)
    feed.is_down = False

    _check(restarted)

    assert restarted.waiting == ["during"]
    assert "before" in restarted.state.seen


def test_without_the_file_the_first_read_after_a_restart_marks_everything_as_seen(
    world: World,
    poller: PollerLoop,
    feed: Feed,
) -> None:
    """As before there was a file. The other way round it would save the whole back catalogue."""
    _watch(world, CHANNEL)
    feed.is_down = True
    _check(poller)
    feed.publish("during")
    world.config.storage.reported_file.write_text("[oops")
    restarted = _restart(poller)
    feed.is_down = False

    _check(restarted)

    assert restarted.waiting == []


@pytest.mark.parametrize(
    ("meanwhile", "queued"),
    [("[oops", ["during"]), ("[]", [])],
    ids=["unusable-list", "unsubscribed"],
)
def test_only_a_usable_list_without_the_channel_drops_its_date(
    world: World,
    poller: PollerLoop,
    feed: Feed,
    meanwhile: str,
    queued: list[str],
) -> None:
    _watch(world, CHANNEL)
    feed.is_down = True
    _check(poller)
    world.config.poller.channels_path.write_text(meanwhile)
    restarted = _restart(poller)  # or it would still have the channel from the last usable list
    _check(restarted)
    feed.publish("during")
    _watch(world, CHANNEL)
    feed.is_down = False

    _check(restarted)

    assert restarted.waiting == queued


def test_a_video_published_during_the_read_that_fails_is_not_skipped(
    world: World,
    poller: PollerLoop,
    feed: Feed,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail_slowly(*_args: object) -> NoReturn:
        feed.publish("during")
        raise RequestException("timed out")

    _watch(world, CHANNEL)
    with monkeypatch.context() as patched:
        patched.setattr("knowledger.poller.fetch_feed", fail_slowly)
        _check(poller)

    _check(poller)

    assert poller.waiting == ["during"]


def test_the_date_survives_a_check_that_was_killed(
    world: World,
    poller: PollerLoop,
    feed: Feed,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A check can take long after reading the feeds."""
    _watch(world, CHANNEL)
    poller.put("v")
    feed.is_down = True

    def die() -> NoReturn:
        raise Killed

    with monkeypatch.context() as patched:
        patched.setattr(world.client, "fetch_projects", die)
        with pytest.raises(Killed):
            _check(poller)
    feed.publish("during")
    feed.is_down = False
    restarted = _restart(poller)

    _check(restarted)

    assert "during" in restarted.waiting


# --- /drop, while a check is running -------------------------------------------------


def test_a_request_dropped_while_it_is_fetched_is_not_saved(
    world: World,
    blocked_list: BlockedListLoop,
) -> None:
    blocked_list.put("v")

    def fetch(*_args: object, **_kwargs: object) -> str:
        blocked_list.store.remove(blocked_list.store.load()[0])
        return "the text"

    with patch("knowledger.pending_transcripts.fetch_transcript", fetch):
        _check(blocked_list)

    assert world.client.saved == []
    assert world.app.bot.texts == []


def test_a_request_replaced_while_its_fetch_fails_keeps_the_new_one(
    world: World,
    blocked_list: BlockedListLoop,
) -> None:
    blocked_list.put("v", waiting_since=_ago(days=20))

    def fetch(*_args: object, **_kwargs: object) -> str:
        blocked_list.put("v", overwrite_doc_uuid="old copy")
        raise TranscriptUnplayable("v", "Private")  # for so long that it would be given up on

    with patch("knowledger.pending_transcripts.fetch_transcript", fetch):
        _check(blocked_list)

    [entry] = blocked_list.store.load()
    assert entry.overwrite_doc_uuid == "old copy"
    assert world.app.bot.texts == []


def test_a_watched_video_dropped_from_the_retry_queue_is_not_reported(
    world: World,
    poller: PollerLoop,
) -> None:
    """The poller moves it there, and reports at the end of its check."""
    poller.put("a", "b")
    world.client.refuses_with = ForbiddenError("no")

    def fetch(video_id: str, *_args: object, **_kwargs: object) -> str:
        if video_id == "b":  # "a" is done, and in the queue
            [queued] = world.queue.peek()
            assert asyncio.run(world.processor.drop(queued.id))
        return "the text"

    with patch("knowledger.poller.fetch_transcript", fetch):
        _check(poller)

    [text] = world.app.bot.texts
    assert "Title a" not in text
    assert "Title b" in text


def test_both_kinds_of_request_for_a_queued_video(
    world: World,
    blocked_list: BlockedListLoop,
) -> None:
    """A plain one is left to the queue. An overwrite is another request."""
    QueueLoop(world).put("plain", "overwrite")
    blocked_list.put("plain")
    blocked_list.put("overwrite", overwrite_doc_uuid="old copy")
    world.errors["overwrite"] = TranscriptTransportError("overwrite")

    _check(blocked_list)

    assert world.fetched == ["overwrite"]
    assert blocked_list.waiting == ["plain", "overwrite"]
    assert QueueLoop(world).waiting == ["plain", "overwrite"]


@pytest.mark.parametrize(
    ("saved_already", "overwrite", "stays"),
    [(False, None, False), (True, None, True), (False, "old copy", True)],
    ids=["saved", "was-there-already", "overwrite"],
)
def test_the_poller_ends_a_plain_request_only_if_it_says_that_it_saved_the_video(
    world: World,
    poller: PollerLoop,
    blocked_list: BlockedListLoop,
    *,
    saved_already: bool,
    overwrite: str | None,
    stays: bool,
) -> None:
    poller.put("v")
    blocked_list.put("v", overwrite_doc_uuid=overwrite)
    if saved_already:
        world.client.doc_names["p"] = [build_doc_name("Ch", "Title v", _ago(days=30)[:10])]

    _check(poller)

    assert poller.waiting == []
    assert (len(world.app.bot.texts) == 0) == saved_already
    assert blocked_list.waiting == (["v"] if stays else [])


def test_a_drop_does_not_say_dropped_if_the_queue_saved_the_video_while_it_waited(
    world: World,
    blocked_list: BlockedListLoop,
) -> None:
    blocked_list.put("v")
    fetching, saved = threading.Event(), threading.Event()

    def fetch(*_args: object, **_kwargs: object) -> str:
        QueueLoop(world).put("v")
        fetching.set()
        assert saved.wait(5)
        raise TranscriptTransportError("v")

    async def all_three() -> DropResult | None:
        check = asyncio.create_task(blocked_list.run_once())
        assert await asyncio.to_thread(fetching.wait, 5)
        drop = asyncio.create_task(_drop(world, blocked_list))
        await asyncio.sleep(0)
        await QueueLoop(world).run_once()
        saved.set()
        await check
        return await drop

    with patch("knowledger.pending_transcripts.fetch_transcript", fetch):
        assert asyncio.run(all_three()) is None

    assert world.client.saved == ["text of v"]


async def _drop(world: World, blocked_list: BlockedListLoop) -> DropResult | None:
    return await drop_video(
        blocked_list.store,
        world.queue,
        world.processor,
        world.reported,
        "p",
        "v",
        overwrite_mentioned=True,
    )


@pytest.mark.parametrize("refusal", [None, AuthError("expired")], ids=["saved", "moved"])
def test_an_overwrite_asked_for_during_an_upload_stays(
    world: World,
    blocked_list: BlockedListLoop,
    monkeypatch: pytest.MonkeyPatch,
    refusal: AuthError | None,
) -> None:
    blocked_list.put("v")

    def list_docs(_project_id: str) -> list[dict]:
        blocked_list.put("v", overwrite_doc_uuid="old copy")
        if refusal is not None:
            raise refusal
        return []

    monkeypatch.setattr(world.client, "list_docs", list_docs)
    _check(blocked_list)

    [entry] = blocked_list.store.load()
    assert entry.overwrite_doc_uuid == "old copy"


def test_a_drop_does_not_answer_with_an_upload_that_ended_before_it(
    world: World,
    blocked_list: BlockedListLoop,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The check has saved "v" and is still sending its report about "bad"."""
    blocked_list.put("bad", "v")
    world.errors["bad"] = TranscriptUnexpectedError("bad")
    results: list[DropResult | None] = []

    async def send_message(_chat_id: int, text: str, **_options: object) -> None:
        if "Title bad" in text:
            QueueLoop(world).put("v", overwrite_doc_uuid="old copy")
            results.append(await _drop(world, blocked_list))

    monkeypatch.setattr(world.app.bot, "send_message", send_message)
    _check(blocked_list)

    assert world.client.saved == ["text of v"]
    assert results == [DropResult.DROPPED_WITH_TRANSCRIPT]


def test_a_crash_after_the_video_left_the_blocked_list_is_reported(
    world: World,
    blocked_list: BlockedListLoop,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Nothing else would say what became of it: it's in no list any more."""
    blocked_list.put("v", overwrite_doc_uuid="old copy")
    world.client.upload_content("p", "text of v", "Doc Title v")

    def crash(*_args: object) -> NoReturn:
        raise KeyError("a bug nobody expected")

    monkeypatch.setattr("knowledger.pending_transcripts.project_names", crash)
    _check(blocked_list)

    assert blocked_list.waiting == []
    assert world.queue.peek() == []
    [text] = world.app.bot.texts
    assert "went wrong with this video" in text


def test_a_queued_video_dropped_before_the_report_is_not_in_it(
    world: World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    queue = QueueLoop(world)
    queue.put("a", "b")
    world.client.refuses_with = ForbiddenError("no")

    def fetch_projects() -> list[dict]:  # between the uploads and the report
        world.queue.ack(world.queue.peek()[0].id)
        return world.client.projects

    monkeypatch.setattr(world.client, "fetch_projects", fetch_projects)
    _check(queue)

    [text] = world.app.bot.texts
    assert "Title a" not in text
    assert "Title b" in text


# --- The other files -----------------------------------------------------------------


def test_the_state_files_keep_the_fields_that_the_previous_version_knows(
    world: World,
    poller: PollerLoop,
    blocked_list: BlockedListLoop,
) -> None:
    """It refuses a file with any other field, and that would stop the bot after going back."""
    poller.put("a", waiting_since=_ago(days=4))
    blocked_list.put("b", waiting_since=_ago(days=4))
    queue = QueueLoop(world)
    queue.put("c")
    world.errors = {v: TranscriptTransportError(v) for v in "ab"}
    world.client.uploads_fail = True

    for each in (poller, blocked_list, queue):
        _check(each)

    storage = world.config.storage
    state = json.loads(storage.poller_state_file.read_text())
    assert set(state) == {"seen", "pending", "baseline_seeded"}
    assert set(state["pending"][0]) == {
        "channel_id",
        "video_id",
        "title",
        "channel_name",
        "published",
        "first_seen",
        "upload_attempts",
    }
    assert set(json.loads(storage.pending_transcripts_file.read_text())[0]) == {
        "chat_id",
        "project_id",
        "video_id",
        "file_name",
        "video_title",
        "queued_at",
        "channel_name",
        "overwrite_doc_uuid",
    }
    [entry] = json.loads(storage.queue_file.read_text())["entries"]
    assert set(entry) == {
        "project_id",
        "video_id",
        "file_name",
        "transcript",
        "chat_id",
        "video_title",
        "queued_at",
        "channel_name",
        "upload_attempts",
        "overwrite_doc_uuid",
        "id",
        "state",
        "claimed_at",
    }
    assert entry["upload_attempts"] == 1
