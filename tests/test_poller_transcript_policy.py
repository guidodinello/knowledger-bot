import asyncio
from datetime import UTC, datetime, timedelta
from typing import cast
from unittest.mock import AsyncMock, patch

import pytest
from telegram.ext import Application

from knowledger.claude_client import ClaudeClient, Project
from knowledger.config import ClaudeSettings, Config, LoggerConfig, TelegramSettings
from knowledger.pending_transcripts import PendingTranscriptStore
from knowledger.poller import PendingVideo, PollerState, TranscriptPoller
from knowledger.queue import Queue
from knowledger.reported import ReportedFailures
from knowledger.transcript import TranscriptTransportError, TranscriptUnavailable

# _process_video is handed the resolved project, not the raw setting — the whole point
# of the resolution being done once per tick in _tick.
_PROJECT: Project = {"uuid": "proj-id", "name": "Proj"}


NO_CAPTIONS_WAIT = timedelta(days=3)


def _config() -> Config:
    return Config(
        logger=LoggerConfig(),
        telegram=TelegramSettings(bot_token="x", allowed_user_ids=frozenset({1})),
        claude=ClaudeSettings(session_token="x"),
    )


def _video(first_seen: datetime) -> PendingVideo:
    return PendingVideo(
        channel_id="c",
        video_id="v",
        title="T",
        channel_name="Ch",
        published=first_seen.isoformat(),
        first_seen=first_seen.isoformat(),
    )


def _poller(tmp_path, client=None, queue=None) -> TranscriptPoller:
    return TranscriptPoller(
        app=cast(Application, object()),  # not touched by _process_video; used via notify()
        config=_config(),
        client=cast(ClaudeClient, client if client is not None else object()),
        queue=queue if queue is not None else Queue(path=tmp_path / "q.json"),
        channels=[],
        state=PollerState(path=tmp_path / "state.json"),
        default_project="proj",
        reported=ReportedFailures(tmp_path / "reported.json"),
        blocked_list=PendingTranscriptStore(path=tmp_path / "pending.json"),
        wake_up=asyncio.Event(),
    )


@pytest.fixture(autouse=True)
def notify():
    with patch("knowledger.poller.notify", autospec=True) as mock:
        yield mock


def test_transport_error_never_ages_into_give_up_even_past_the_window(tmp_path) -> None:
    """A transcript request that keeps getting blocked must stay retryable forever —
    it must never be reclassified as 'no captions' just because time has passed."""
    old_enough = datetime.now(UTC) - NO_CAPTIONS_WAIT - timedelta(hours=1)
    video = _video(old_enough)
    poller = _poller(tmp_path)  # client unused: fetch fails before any client call

    with patch("knowledger.poller.fetch_transcript", side_effect=TranscriptTransportError("v")):
        result = asyncio.run(poller._process_video(_PROJECT, video, datetime.now(UTC)))

    assert isinstance(result, PendingVideo)  # kept pending, not given up on
    assert result.video_id == "v"


def test_unavailable_gives_up_after_window(tmp_path, notify: AsyncMock) -> None:
    now = datetime.now(UTC)
    video = _video(now)
    poller = _poller(tmp_path)

    with patch("knowledger.poller.fetch_transcript", side_effect=TranscriptUnavailable("v")):
        first = asyncio.run(poller._process_video(_PROJECT, video, now))
        later = now + NO_CAPTIONS_WAIT + timedelta(hours=1)
        result = asyncio.run(poller._process_video(_PROJECT, video, later))

    assert first == video
    assert result is None  # given up
    notify.assert_called_once()
    assert "Still no captions after" in notify.call_args.args[2]


def test_unavailable_within_window_stays_pending(tmp_path) -> None:
    recent = datetime.now(UTC) - timedelta(hours=1)
    video = _video(recent)
    poller = _poller(tmp_path)

    with patch("knowledger.poller.fetch_transcript", side_effect=TranscriptUnavailable("v")):
        result = asyncio.run(poller._process_video(_PROJECT, video, datetime.now(UTC)))

    assert isinstance(result, PendingVideo)
    assert result.video_id == "v"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
