import json
import re
from pathlib import Path

import pytest
from curl_cffi.requests.exceptions import RequestException

from knowledger.poller import Channel, PendingVideo, load_channels
from knowledger.subscriptions import (
    ResolvedChannel,
    SubscriptionError,
    add_subscription,
    find_subscription,
    resolve_subscription,
)
from knowledger.youtube import (
    YOUTUBE_URL_PATTERN,
    VideoMetadata,
    extract_channel_handle,
    extract_video_id,
)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("@Foo", "@Foo"),
        ("  @Foo  ", "@Foo"),
        ("https://www.youtube.com/@Foo", "@Foo"),
        ("https://youtube.com/@Foo/videos", "@Foo"),
        ("youtube.com/@Foo", "@Foo"),
        ("https://m.youtube.com/@Foo", "@Foo"),
        ("https://www.youtube.com/channel/UCabc123", "channel/UCabc123"),
        ("https://www.youtube.com/user/Legacy", "user/Legacy"),
        ("https://www.youtube.com/c/Legacy", "c/Legacy"),
        # Not channel references.
        ("https://www.youtube.com/watch?v=abc", None),
        ("https://example.com/@Foo", None),
        ("https://www.youtube.com/", None),
        ("just some text", None),
        ("@Foo/bar", None),
    ],
)
def test_extract_channel_handle(text: str, expected: str | None) -> None:
    assert extract_channel_handle(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("https://www.youtube.com/watch?v=abc123", "abc123"),
        ("https://youtube.com/watch?v=abc123", "abc123"),
        # Mobile share links: what the YouTube app puts on the clipboard on a phone,
        # so /subscribe and the upload flow have to recognise them as video URLs.
        ("https://m.youtube.com/watch?v=abc123", "abc123"),
        ("https://m.youtube.com/shorts/abc123", "abc123"),
        ("https://youtu.be/abc123", "abc123"),
        # Channel references are not video URLs.
        ("https://m.youtube.com/@Foo", None),
    ],
)
def test_extract_video_id_accepts_every_youtube_host(text: str, expected: str | None) -> None:
    assert extract_video_id(text) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://m.youtube.com/watch?v=abc123",
        "https://m.youtube.com/shorts/abc123",
    ],
)
def test_mobile_video_urls_reach_the_upload_handler(url: str) -> None:
    assert re.fullmatch(YOUTUBE_URL_PATTERN, url)


def _first_link_id(message: str) -> str | None:
    """The video the upload flow finds in `message`, or None if it doesn't answer it."""
    link = re.search(YOUTUBE_URL_PATTERN, message)
    return extract_video_id(link.group()) if link else None


@pytest.mark.parametrize(
    "link",
    [
        "https://www.youtube.com/watch?v=abc123",
        "http://youtube.com/watch?v=abc123&t=10",
        "https://www.youtube.com/watch?app=desktop&v=abc123",
        "https://m.youtube.com/watch?v=abc123",
        "https://www.youtube.com/shorts/abc123",
        "https://youtu.be/abc123?si=made-up",
        "https://www.youtube.com/live/abc123?si=made-up",
        "https://music.youtube.com/watch?v=abc123",
        "youtube.com/watch?v=abc123",
        "www.youtube.com/live/abc123",
        "m.youtube.com/shorts/abc123",
        "youtu.be/abc123",
        # As a phone keyboard capitalises them. The parser reads a host in any case.
        "Youtube.com/watch?v=abc123",
        "WWW.youtube.com/watch?v=abc123",
        "Youtu.be/abc123",
        "HTTPS://Music.YouTube.com/shorts/abc123",
        "Https://youtu.be/abc123",
    ],
)
@pytest.mark.parametrize(
    "message",
    ["{}", "look at {} today", "({})", "{}, then", "see {}.", '"{}"', "first line\n{}"],
)
def test_a_video_link_is_found_in_a_message(message: str, link: str) -> None:
    assert _first_link_id(message.format(link)) == "abc123"


@pytest.mark.parametrize(
    "text",
    [
        "https://notyoutube.com/watch?v=abc123",
        "notyoutube.com/watch?v=abc123",
        "evil.youtube.com/watch?v=abc123",
        "https://example.com/youtube.com/watch?v=abc123",
        "example-youtu.be/abc123",
        "someone@youtu.be/abc123",
        "someone@youtube.com",
        "https://www.youtube.com/@Foo",
        "youtube.com/@Foo/live",
        "https://www.youtube.com/playlist?list=PLabc123",
        "youtube.com",
        "NotYoutube.com/watch?v=abc123",
        "youtube.com/WATCH?v=abc123",  # only the scheme and host are read in any case
        "@Foo[",
    ],
)
def test_other_text_is_not_a_video_link(text: str) -> None:
    assert re.search(YOUTUBE_URL_PATTERN, text) is None
    assert extract_video_id(text) is None


@pytest.mark.parametrize("before", ["this...", "-", "1.", "see/", "here"])
def test_a_full_link_is_found_even_without_a_space_before_it(before: str) -> None:
    assert _first_link_id(f"{before}https://youtu.be/abc123") == "abc123"


def test_the_first_video_link_of_a_message_is_the_one_used() -> None:
    assert _first_link_id("youtu.be/first1 and https://youtu.be/second2") == "first1"


def test_resolve_subscription_from_video_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """The documented path: any video link identifies the channel that published it."""
    monkeypatch.setattr(
        "knowledger.subscriptions.fetch_video_metadata",
        lambda url, proxy: VideoMetadata(
            video_id="v1",
            title="T",
            channel_name="Neurona Financiera",
            upload_date="2026-07-01",
            channel_url="https://www.youtube.com/@NeuronaFinancieraOK",
        ),
    )
    monkeypatch.setattr("knowledger.subscriptions.resolve_channel_id", lambda h, p: "UCabc")

    resolved = resolve_subscription("https://www.youtube.com/watch?v=v1")

    assert resolved == ResolvedChannel(
        handle="@NeuronaFinancieraOK",
        name="Neurona Financiera",
        channel_id="UCabc",
    )


def test_resolve_subscription_from_handle_names_the_channel_from_its_feed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("knowledger.subscriptions.resolve_channel_id", lambda h, p: "UCabc")
    monkeypatch.setattr(
        "knowledger.subscriptions.fetch_feed",
        lambda channel_id, proxy: [
            PendingVideo(
                channel_id=channel_id,
                video_id="v1",
                title="T",
                channel_name="On Chain Mind",
                published="2026-07-01T00:00:00+00:00",
                first_seen="2026-07-01T00:00:00+00:00",
            ),
        ],
    )

    assert resolve_subscription("@OnChainMind").name == "On Chain Mind"


def test_resolve_subscription_falls_back_to_the_handle_when_the_feed_is_unreadable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(channel_id: str, proxy: object) -> list[PendingVideo]:
        raise RequestException("feed down")

    monkeypatch.setattr("knowledger.subscriptions.resolve_channel_id", lambda h, p: "UCabc")
    monkeypatch.setattr("knowledger.subscriptions.fetch_feed", boom)

    resolved = resolve_subscription("@OnChainMind")

    assert resolved.name == "OnChainMind"
    assert resolved.channel_id == "UCabc"


def test_resolve_subscription_channel_id_url_needs_no_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*args: object, **kwargs: object) -> None:
        raise AssertionError("the id is already in the URL; no lookup should happen")

    monkeypatch.setattr("knowledger.subscriptions.resolve_channel_id", fail)
    monkeypatch.setattr("knowledger.subscriptions.fetch_feed", lambda channel_id, proxy: [])

    resolved = resolve_subscription("https://www.youtube.com/channel/UCabc")

    assert resolved.channel_id == "UCabc"


def test_resolve_subscription_rejects_a_non_youtube_link() -> None:
    with pytest.raises(SubscriptionError, match="doesn't look like a YouTube link"):
        resolve_subscription("https://example.com/whatever")


def test_resolve_subscription_reports_an_unresolvable_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("knowledger.subscriptions.resolve_channel_id", lambda h, p: None)

    with pytest.raises(SubscriptionError, match="Couldn't find the channel id"):
        resolve_subscription("@Ghost")


def _resolved(handle: str = "@Foo", channel_id: str = "UCabc") -> ResolvedChannel:
    return ResolvedChannel(handle=handle, name="Foo", channel_id=channel_id)


def test_add_subscription_appends_to_the_watch_list(tmp_path: Path) -> None:
    path = tmp_path / "channels.json"
    path.write_text(json.dumps([{"handle": "@Old", "name": "Old", "channel_id": "UCold"}]))

    added = add_subscription(path, _resolved(), project="proj-uuid")

    assert added == Channel(handle="@Foo", name="Foo", channel_id="UCabc", project="proj-uuid")
    assert load_channels(path) == [
        Channel(handle="@Old", name="Old", channel_id="UCold"),
        Channel(handle="@Foo", name="Foo", channel_id="UCabc", project="proj-uuid"),
    ]


def test_add_subscription_omits_the_project_key_when_inheriting_the_default(
    tmp_path: Path,
) -> None:
    """A channel on the default project must not write "project": null — poller entries
    distinguish "no override" by the key being absent."""
    path = tmp_path / "channels.json"

    add_subscription(path, _resolved(), project=None)

    assert json.loads(path.read_text()) == [
        {"handle": "@Foo", "name": "Foo", "channel_id": "UCabc"},
    ]


@pytest.mark.parametrize(
    "existing",
    [
        {"handle": "@Other", "name": "Other", "channel_id": "UCabc"},  # same id
        {"handle": "@foo", "name": "Foo", "channel_id": None},  # same handle, id not resolved yet
    ],
)
def test_add_subscription_refuses_duplicates(tmp_path: Path, existing: dict) -> None:
    path = tmp_path / "channels.json"
    path.write_text(json.dumps([existing]))

    assert add_subscription(path, _resolved(), project=None) is None
    assert len(load_channels(path)) == 1


def test_find_subscription_ignores_unrelated_channels() -> None:
    channels = [Channel(handle="@Other", name="Other", channel_id="UCother")]
    assert find_subscription(channels, _resolved()) is None


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
