"""Two loops holding the same video must leave one document (#139).

The retry queue, the poller and the blocked list run for real, in one event loop as in the bot,
against the fakes of test_one_bad_video.py."""

import asyncio
import threading
from collections.abc import Callable
from itertools import permutations
from typing import cast

import pytest
from telegram.ext import Application

from knowledger.claude_client import ClaudeClient
from knowledger.upload_service import AlreadyExists, UploadOutcome
from tests.test_one_bad_video import BlockedListLoop, PollerLoop, QueueLoop, World
from tests.test_one_bad_video import world as world  # a fixture

VIDEO = "v"
WAIT_SECONDS = 5  # for something that will happen; only a failing test takes this long
# For something that must not happen. If it's too short on a slow machine the test passes
# without having checked anything, but it never fails for that.
GRACE_SECONDS = 0.1

LOOPS = {"queue": QueueLoop, "poller": PollerLoop, "blocked-list": BlockedListLoop}


class PausedUpload:
    """The first upload to claude.ai stops halfway until `resume()`."""

    def __init__(self, world: World) -> None:
        self._started = threading.Event()
        self._resumed = threading.Event()
        self._upload = world.client.upload_content
        world.client.upload_content = self._pause_first

    def _pause_first(self, project_id: str, content: str, file_name: str) -> None:
        is_first = not self._started.is_set()
        self._started.set()
        if is_first and not self._resumed.wait(WAIT_SECONDS):
            raise TimeoutError("nobody resumed the upload")
        self._upload(project_id, content, file_name)

    async def reached(self) -> None:
        assert await asyncio.to_thread(self._started.wait, WAIT_SECONDS)

    def resume(self) -> None:
        self._resumed.set()


def _put_in_each_list(
    world: World,
    *,
    same_name: bool,
) -> dict[str, tuple[QueueLoop | PollerLoop | BlockedListLoop, Callable[[], None]]]:
    """Each loop, and what puts VIDEO in its list."""
    poller = PollerLoop(world)
    poller.put(VIDEO)
    [pending] = poller.state.pending
    poller_name = f"Youtube - Ch - Title {VIDEO} - {pending.published[:10]}"
    file_name = poller_name if same_name else None  # None: each loop has its own
    queue = QueueLoop(world)
    blocked_list = BlockedListLoop(world)
    return {
        "queue": (queue, lambda: queue.put(VIDEO, file_name=file_name)),
        "poller": (poller, lambda: None),  # it's there already, for the date in its name
        "blocked-list": (blocked_list, lambda: blocked_list.put(VIDEO, file_name=file_name)),
    }


@pytest.mark.parametrize("same_name", [True, False], ids=["same-name", "different-names"])
@pytest.mark.parametrize(("first", "second"), list(permutations(LOOPS, 2)))
def test_two_loops_with_the_same_video_save_it_once(
    world: World,
    first: str,
    second: str,
    same_name: bool,
) -> None:
    """The second loop gets the video, and starts, while the first one is halfway through its
    upload. Earlier, the poller would leave a video that is in the queue to the queue."""
    lists = _put_in_each_list(world, same_name=same_name)
    first_loop, put_in_first = lists[first]
    second_loop, put_in_second = lists[second]
    put_in_first()
    upload = PausedUpload(world)

    async def overlap() -> None:
        async with asyncio.timeout(2 * WAIT_SECONDS), asyncio.TaskGroup() as tasks:
            try:
                tasks.create_task(first_loop.run_once())
                await upload.reached()
                put_in_second()
                late = tasks.create_task(second_loop.run_once())
                await asyncio.wait({late}, timeout=GRACE_SECONDS)
            finally:
                upload.resume()

    asyncio.run(overlap())

    assert world.client.saved == [f"text of {VIDEO}"]
    assert first_loop.waiting == []
    assert second_loop.waiting == []


@pytest.mark.parametrize("make_loop", [QueueLoop, BlockedListLoop], ids=["queue", "blocked-list"])
def test_video_saved_by_another_loop_during_a_long_run_is_not_saved_again(
    world: World,
    make_loop: Callable[[World], QueueLoop | BlockedListLoop],
) -> None:
    """The run has read the project's documents for "a" when somebody else saves "b"."""
    loop = make_loop(world)
    loop.put("a", file_name="Doc a")
    loop.put("b", file_name="Doc b")
    upload = world.client.upload_content

    def save_b_meanwhile(project_id: str, content: str, file_name: str) -> None:
        upload(project_id, content, file_name)
        if file_name == "Doc a":
            upload(project_id, "saved by another loop", "Doc b")

    world.client.upload_content = save_b_meanwhile

    loop.check()

    assert world.client.saved == ["text of a", "saved by another loop"]
    assert loop.waiting == []


def test_overwrite_button_and_queue_run_replace_the_copy_once(world: World) -> None:
    world.client.doc_names["p"] = ["old copy"]
    loop = QueueLoop(world)
    loop.put(VIDEO, overwrite_doc_uuid="old copy")
    upload = PausedUpload(world)

    async def overlap() -> UploadOutcome:
        async with asyncio.timeout(2 * WAIT_SECONDS), asyncio.TaskGroup() as tasks:
            try:
                tasks.create_task(loop.run_once())
                await upload.reached()
                button = tasks.create_task(
                    world.processor.process_now(
                        cast(Application, world.app),
                        world.config,
                        cast(ClaudeClient, world.client),
                        project_id="p",
                        video_id=VIDEO,
                    ),
                )
                await asyncio.wait({button}, timeout=GRACE_SECONDS)
            finally:
                upload.resume()
        return button.result()

    assert asyncio.run(overlap()) == AlreadyExists()
    assert world.client.saved == [f"text of {VIDEO}"]
    assert loop.waiting == []
