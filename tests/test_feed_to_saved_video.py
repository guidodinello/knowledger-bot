"""From a channel's feed to a saved document, as the deployed bot does it.

Each test reads the config from environment variables with `load_config()` and runs the real
`main_async()`. claude.ai, YouTube and Telegram are faked at the HTTP level. Also replaced:
`load_dotenv`, the weekly recap's schedule and the wait between feed retries. The channels,
feeds and captions are made up.
"""

import asyncio
import json
import os
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import requests
from curl_cffi.requests import Response, Session
from requests.adapters import HTTPAdapter
from telegram.ext import Application

import main
from knowledger import bot, config, poller, weekly_recap
from tests.conftest import API, ORG_ID, FakeClaudeHttp, http_response
from tests.test_crash_notice import FakeTelegram

REVIEWS = "p-reviews"
# The configured project is the second one, so taking the first one doesn't pass.
PROJECTS = [{"uuid": "p-archive", "name": "Archive"}, {"uuid": REVIEWS, "name": "Reviews"}]

CHANNEL_ID = "UCmadeup-channel"
OTHER_CHANNEL_ID = "UCmadeup-other"
# A real channel page names other channels too, sometimes before its own.
CHANNEL_PAGE = f'{{"channelId":"UCmadeup-recommended"}}{{"externalId":"{CHANNEL_ID}"}}'


def _docs_path(project_id: str) -> str:
    return f"/organizations/{ORG_ID}/projects/{project_id}/docs"


def _captions(video_id: str) -> str:
    return f"Captions of {video_id}\nThe end"


@dataclass(frozen=True, slots=True)
class Video:
    video_id: str
    title: str
    published: str

    @classmethod
    def made_up(cls, video_id: str, title: str, age: timedelta) -> Video:
        return cls(video_id, title, (datetime.now(UTC) - age).isoformat())


def _feed(*videos: Video) -> tuple[HTTPStatus, str]:
    """A channel's Atom feed with only the fields the bot reads."""
    entries = "".join(
        f"<entry><yt:videoId>{v.video_id}</yt:videoId><title>{v.title}</title>"
        f"<published>{v.published}</published>"
        "<author><name>Made Up Channel</name></author></entry>"
        for v in videos
    )
    return HTTPStatus.OK, (
        '<feed xmlns="http://www.w3.org/2005/Atom" '
        f'xmlns:yt="http://www.youtube.com/xml/schemas/2015">{entries}</feed>'
    )


@dataclass(slots=True)
class FakeYouTube:
    pages: dict[str, str] = field(default_factory=dict)  # channel page path -> HTML
    # channel id -> one answer for each read of its feed, then the last one again
    feeds: dict[str, list[tuple[HTTPStatus, str]]] = field(default_factory=dict)
    feed_reads: list[str] = field(default_factory=list)
    unexpected: list[str] = field(default_factory=list)  # requests with no answer here

    def page_or_feed(self, url: str, params: dict[str, str]) -> Response:
        """What the bot reads with `curl_cffi`."""
        path = urlsplit(url).path
        channel_id = params.get("channel_id", "")
        if path == "/feeds/videos.xml" and channel_id in self.feeds:
            self.feed_reads.append(channel_id)
            answers = self.feeds[channel_id]
            status, body = answers.pop(0) if len(answers) > 1 else answers[0]
            return http_response(status, body)
        if path in self.pages:
            return http_response(body=self.pages[path])
        self.unexpected.append(f"{url} {params}")
        return http_response(HTTPStatus.NOT_FOUND, "")

    def transcript(self, request: requests.PreparedRequest) -> requests.Response:
        """What `youtube-transcript-api` reads with `requests`: the watch page, then the
        player's list of caption tracks, then one track."""
        url = urlsplit(request.url or "")
        query = {name: values[0] for name, values in parse_qs(str(url.query)).items()}
        match request.method, url.path:
            case "GET", "/watch":
                body = '{"INNERTUBE_API_KEY": "made-up-key"}'
            case "POST", "/youtubei/v1/player":
                video_id = json.loads(request.body or b"")["videoId"]
                track = {
                    "baseUrl": f"https://www.youtube.com/api/timedtext?v={video_id}",
                    "name": {"runs": [{"text": "English"}]},
                    "languageCode": "en",
                }
                captions = {"playerCaptionsTracklistRenderer": {"captionTracks": [track]}}
                body = json.dumps({"playabilityStatus": {"status": "OK"}, "captions": captions})
            case "GET", "/api/timedtext":
                lines = _captions(query["v"]).splitlines()
                texts = "".join(
                    f'<text start="{n}" dur="1">{t}</text>' for n, t in enumerate(lines)
                )
                body = f"<transcript>{texts}</transcript>"
            case _:
                self.unexpected.append(f"{request.method} {request.url}")
                body = ""
        response = requests.Response()
        response.status_code = HTTPStatus.OK
        response.url = request.url or ""
        response.request = request
        response.encoding = "utf-8"
        response._content = body.encode()
        return response


@dataclass(frozen=True, slots=True)
class Network:
    claude: FakeClaudeHttp
    youtube: FakeYouTube
    telegram: FakeTelegram
    # claude.ai or YouTube requests that had no answer. The bot survives most errors, so
    # they are only noticed here.
    unexpected: list[str]

    def saved(self) -> bool:
        return any("Auto-saved" in message for message in self.telegram.messages)

    def uploads(self) -> list[tuple[str, object]]:
        return [(r.url, json.loads(r.body or "")) for r in self.claude.sent if r.method == "POST"]


@pytest.fixture
def network(monkeypatch: pytest.MonkeyPatch, claude_http: FakeClaudeHttp) -> Network:
    unexpected: list[str] = []
    youtube = FakeYouTube(unexpected=unexpected)
    telegram = FakeTelegram()
    claude_http.reply("GET", f"/organizations/{ORG_ID}/projects", http_response(body=PROJECTS))
    for project in PROJECTS:
        claude_http.reply("GET", _docs_path(project["uuid"]), http_response(body=[]))
        claude_http.reply(
            "POST", _docs_path(project["uuid"]), http_response(HTTPStatus.CREATED, {})
        )

    # claude.ai, the feeds and the channel pages go through curl_cffi, transcripts through
    # requests.
    claude_request = Session.request

    def curl_request(session: Session, method: str, url: str, **options: object) -> Response:
        if urlsplit(url).hostname == "www.youtube.com":
            params = options.get("params")
            return youtube.page_or_feed(url, params if isinstance(params, dict) else {})
        try:
            return claude_request(session, method, url, **options)  # type: ignore[arg-type]
        except AssertionError:
            unexpected.append(f"{method} {url}")
            raise

    def send(_adapter: object, request: requests.PreparedRequest, **_options: object):
        return youtube.transcript(request)

    async def handle(transport: object, request: httpx.Request) -> httpx.Response:
        return await telegram.handle(transport, request)

    monkeypatch.setattr(Session, "request", curl_request)
    monkeypatch.setattr(HTTPAdapter, "send", send)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    # A developer's .env must not reach the test.
    monkeypatch.setattr(config, "load_dotenv", lambda **_options: None)
    return Network(claude_http, youtube, telegram, unexpected)


async def _run_until(settings: config.Config, done: Callable[[], bool]) -> None:
    apps: list[Application] = []
    build_application = main.build_application

    def build(config_: config.Config) -> Application:
        apps.append(build_application(config_))
        return apps[-1]

    with mock.patch.object(main, "build_application", build):
        bot = asyncio.create_task(main.main_async(settings))
        try:
            async with asyncio.timeout(10):
                # Cancelling while polling is still starting would fail on the way out.
                while not (apps and apps[0].running and done()):
                    assert not bot.done(), "the bot stopped"
                    await asyncio.sleep(0.01)
        finally:
            bot.cancel()
            with suppress(asyncio.CancelledError):
                await bot


def _run_bot(data_dir: Path, network: Network, done: Callable[[], bool], **env: str) -> None:
    env |= {
        "TELEGRAM_BOT_TOKEN": "123:made-up",
        "CLAUDE_SESSION_TOKEN": "made-up",
        "ALLOWED_USER_IDS": "1",
        "DATA_DIR": str(data_dir),
    }
    try:
        with mock.patch.dict(os.environ, env, clear=True):
            asyncio.run(_run_until(config.load_config(), done))
    finally:
        assert network.unexpected == []


def _watch(data_dir: Path, *channels: dict[str, str | None]) -> None:
    (data_dir / "channels.json").write_text(json.dumps(channels))


def test_new_video_in_the_feed_is_saved(tmp_path: Path, network: Network) -> None:
    old = Video.made_up("old-video", "An old video", timedelta(days=30))
    new = Video.made_up("new-video", "A made-up video", timedelta(days=2))
    _watch(tmp_path, {"handle": "@MadeUpChannel", "name": "Made Up Channel", "channel_id": None})
    network.youtube.pages["/@MadeUpChannel"] = CHANNEL_PAGE
    # The bot marks what is there when it starts as seen. The new video appears after that,
    # listed last, so that an old one wrongly taken as new would be saved first.
    network.youtube.feeds[CHANNEL_ID] = [_feed(old), _feed(old, new)]

    _run_bot(tmp_path, network, network.saved, AUTO_TRANSCRIPT_PROJECT="Reviews")

    file_name = f"Youtube - Made Up Channel - A made-up video - {new.published[:10]}"
    assert network.uploads() == [
        (
            f"{API}{_docs_path(REVIEWS)}",
            {"file_name": file_name, "content": _captions("new-video")},
        ),
    ]
    [message] = network.telegram.messages
    assert message.startswith("✅ Auto-saved to <b>Reviews</b>\n")
    assert "A made-up video" in message


_ERROR_500 = (HTTPStatus.INTERNAL_SERVER_ERROR, "")


# The bot reads a feed once when it starts and then at each check, on separate code paths.
@pytest.mark.parametrize(
    ("broken_feed", "startup_reads"),
    [
        ([_feed(), _ERROR_500], 1),
        ([_feed(), (HTTPStatus.OK, "<html>not a feed")], 1),
        # A 500 is asked again before the bot gives up on it.
        ([_ERROR_500], poller.DIRECT_FETCH_ATTEMPTS),
    ],
    ids=["error-500", "not-xml", "down-since-startup"],
)
def test_failing_first_channel_does_not_stop_the_second(
    tmp_path: Path,
    network: Network,
    monkeypatch: pytest.MonkeyPatch,
    broken_feed: list[tuple[HTTPStatus, str]],
    startup_reads: int,
) -> None:
    monkeypatch.setattr(poller, "RETRY_DELAY_SECONDS", 0)
    new = Video.made_up("new-video", "A made-up video", timedelta(days=2))
    _watch(
        tmp_path,
        {"handle": "@Broken", "name": "Broken", "channel_id": OTHER_CHANNEL_ID},
        {"handle": "@MadeUpChannel", "name": "Made Up Channel", "channel_id": CHANNEL_ID},
    )
    network.youtube.feeds[OTHER_CHANNEL_ID] = list(broken_feed)
    network.youtube.feeds[CHANNEL_ID] = [_feed(), _feed(new)]

    _run_bot(tmp_path, network, network.saved, AUTO_TRANSCRIPT_PROJECT="Reviews")

    assert network.youtube.feed_reads.count(OTHER_CHANNEL_ID) > startup_reads
    [(_url, doc)] = network.uploads()
    assert doc == {
        "file_name": f"Youtube - Made Up Channel - A made-up video - {new.published[:10]}",
        "content": _captions("new-video"),
    }


def test_running_bot_shows_the_command_menu(tmp_path: Path, network: Network) -> None:
    def shown() -> bool:
        return bool(network.telegram.command_menus)

    _run_bot(tmp_path, network, shown)

    [menu] = network.telegram.command_menus
    assert menu == [
        {"command": name, "description": description} for name, _usage, description in bot._COMMANDS
    ]


def test_weekly_recap_is_sent_when_enabled(
    tmp_path: Path,
    network: Network,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    waits = iter([timedelta(0), timedelta(days=7)])  # due now, then next week
    monkeypatch.setattr(
        weekly_recap,
        "_next_occurrence",
        lambda _day, _hour, now: now + next(waits),
    )

    def sent() -> bool:
        return any("Weekly recap" in message for message in network.telegram.messages)

    _run_bot(tmp_path, network, sent, WEEKLY_RECAP_ENABLED="1")

    [message] = network.telegram.messages
    assert "Nothing was uploaded this week." in message
