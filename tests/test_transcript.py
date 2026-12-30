import socket
import traceback
from pathlib import Path
from unittest.mock import MagicMock, create_autospec, patch

import pytest
import requests
from requests import exceptions as request_errors
from youtube_transcript_api import NoTranscriptFound, TranscriptsDisabled
from youtube_transcript_api._errors import (
    AgeRestricted,
    CookieInvalid,
    CookiePathInvalid,
    FailedToCreateConsentCookie,
    InvalidVideoId,
    IpBlocked,
    NotTranslatable,
    PoTokenRequired,
    RequestBlocked,
    TranslationLanguageNotAvailable,
    VideoUnavailable,
    VideoUnplayable,
    YouTubeDataUnparsable,
    YouTubeRequestFailed,
)

from knowledger.config import ProxyConfig
from knowledger.transcript import (
    FailureReason,
    Snippet,
    TranscriptError,
    TranscriptSetupError,
    TranscriptTransportError,
    TranscriptUnavailable,
    TranscriptUnexpectedError,
    TranscriptUnplayable,
    _pick_transcript,
    fetch_transcript,
    fetch_transcript_snippets,
)


def _track(language_code: str, *, is_generated: bool, text: str = "hello") -> MagicMock:
    track = MagicMock(language_code=language_code, is_generated=is_generated)
    track.fetch.return_value = MagicMock(snippets=[MagicMock(text=text)])
    return track


def _fake_list(*tracks: MagicMock) -> MagicMock:
    """A TranscriptList stand-in iterating like the real one: manual tracks first."""
    transcript_list = MagicMock(video_id="vid")
    ordered = [t for t in tracks if not t.is_generated] + [t for t in tracks if t.is_generated]
    transcript_list.__iter__.side_effect = lambda: iter(ordered)
    return transcript_list


def _caption_track(language_code: str, *, asr: bool) -> dict:
    track = {
        "baseUrl": f"https://www.youtube.com/api/timedtext?lang={language_code}",
        "name": {"runs": [{"text": language_code}]},
        "languageCode": language_code,
    }
    return track | {"kind": "asr"} if asr else track


# The shape YouTube returned for an auto-dubbed DR LA ROSA video (6Icu5UcUNr0): one
# ASR track per dubbed language, Arabic listed first, and the default audio track
# recorded in Spanish.
DUBBED_CAPTIONS_JSON = {
    "captionTracks": [_caption_track(code, asr=True) for code in ("ar", "en", "pt", "es")],
    "audioTracks": [
        {"audioTrackId": "es-US.4"},
        {"audioTrackId": "en-US.10"},
        {"audioTrackId": "ar.10"},
        {"audioTrackId": "pt-BR.10"},
    ],
    "defaultAudioTrackIndex": 0,
}

SINGLE_AUDIO_CAPTIONS_JSON = {
    "captionTracks": [_caption_track("en", asr=True)],
    "audioTracks": [{"captionTrackIndices": [0]}],
    "defaultAudioTrackIndex": 0,
}


def _fake_api(effect, captions_json: dict = SINGLE_AUDIO_CAPTIONS_JSON) -> MagicMock:
    """A YouTubeTranscriptApi stand-in whose private fetcher either raises `effect` or
    returns `captions_json`, with every track's text fetching as "<lang>: hello"."""
    api = MagicMock()
    fetcher = api._fetcher
    if isinstance(effect, Exception):
        fetcher._fetch_captions_json.side_effect = effect
    else:
        fetcher._fetch_captions_json.return_value = captions_json
    fetcher._http_client.get.side_effect = lambda url: MagicMock(
        status_code=200,
        text=f'<transcript><text start="0" dur="1">{url.split("lang=")[1]}: hello</text>'
        "</transcript>",
    )
    return api


def test_success_returns_text() -> None:
    api = _fake_api(None)
    with patch("knowledger.transcript.YouTubeTranscriptApi", return_value=api):
        assert fetch_transcript("vid") == "en: hello"


def test_snippets_keep_start_times_and_join_to_the_text() -> None:
    api = _fake_api(None)
    response = create_autospec(requests.Response, instance=True)
    response.status_code = 200
    response.text = (
        '<transcript><text start="0.5" dur="2"> first line </text>'
        '<text start="61.25" dur="2">second line</text></transcript>'
    )
    api._fetcher._http_client.get.side_effect = lambda url: response
    with patch("knowledger.transcript.YouTubeTranscriptApi", return_value=api):
        snippets = fetch_transcript_snippets("vid")
        text = fetch_transcript("vid")
    assert snippets == [
        Snippet(start=0.5, text="first line"),
        Snippet(start=61.25, text="second line"),
    ]
    assert text == "first line\nsecond line"


def test_snippets_raise_like_the_text_variant() -> None:
    api = _fake_api(RequestBlocked("vid"))
    with (
        patch("knowledger.transcript.YouTubeTranscriptApi", return_value=api),
        pytest.raises(TranscriptTransportError),
    ):
        fetch_transcript_snippets("vid")


def test_auto_dubbed_video_uses_original_audio_language() -> None:
    # The reported bug: an auto-dubbed Spanish video came back in Arabic, because its
    # first ASR track is the Arabic dub's.
    api = _fake_api(None, DUBBED_CAPTIONS_JSON)
    with patch("knowledger.transcript.YouTubeTranscriptApi", return_value=api):
        assert fetch_transcript("vid") == "es: hello"


def test_original_language_beats_first_generated_track() -> None:
    arabic = _track("ar", is_generated=True)
    spanish = _track("es", is_generated=True)
    assert _pick_transcript(_fake_list(arabic, spanish), "es") is spanish


def test_prefers_original_language_over_manual_foreign_track() -> None:
    # The reported bug: a Spanish video with a manual Arabic track came back in Arabic.
    arabic = _track("ar", is_generated=False)
    spanish = _track("es", is_generated=True)
    assert _pick_transcript(_fake_list(arabic, spanish)) is spanish


def test_prefers_original_language_over_english() -> None:
    english = _track("en", is_generated=False)
    spanish = _track("es", is_generated=True)
    assert _pick_transcript(_fake_list(english, spanish)) is spanish


def test_manual_track_wins_within_original_language() -> None:
    manual = _track("es-419", is_generated=False)
    generated = _track("es", is_generated=True)
    assert _pick_transcript(_fake_list(manual, generated)) is manual


def test_without_generated_track_falls_back_to_english_then_spanish() -> None:
    arabic = _track("ar", is_generated=False)
    spanish = _track("es", is_generated=False)
    english = _track("en-US", is_generated=False)
    assert _pick_transcript(_fake_list(arabic, spanish, english)) is english
    assert _pick_transcript(_fake_list(arabic, spanish)) is spanish


def test_falls_back_to_any_track() -> None:
    arabic = _track("ar", is_generated=False)
    french = _track("fr", is_generated=False)
    assert _pick_transcript(_fake_list(arabic, french)) is arabic


def test_empty_list_raises_unavailable() -> None:
    api = _fake_api(None, {"captionTracks": []})
    with (
        patch("knowledger.transcript.YouTubeTranscriptApi", return_value=api),
        pytest.raises(TranscriptUnavailable),
    ):
        fetch_transcript("vid")


def test_transcripts_disabled_raises_unavailable() -> None:
    api = _fake_api(TranscriptsDisabled("vid"))
    with (
        patch("knowledger.transcript.YouTubeTranscriptApi", return_value=api),
        pytest.raises(TranscriptUnavailable),
    ):
        fetch_transcript("vid")


def test_no_transcript_found_at_list_stage_raises_unavailable() -> None:
    api = _fake_api(NoTranscriptFound("vid", ["en"], MagicMock()))
    with (
        patch("knowledger.transcript.YouTubeTranscriptApi", return_value=api),
        pytest.raises(TranscriptUnavailable),
    ):
        fetch_transcript("vid")


def test_request_blocked_raises_transport_error() -> None:
    api = _fake_api(RequestBlocked("vid"))
    with (
        patch("knowledger.transcript.YouTubeTranscriptApi", return_value=api),
        pytest.raises(TranscriptTransportError),
    ):
        fetch_transcript("vid")


COOKIES_HEADER = "# Netscape HTTP Cookie File\n"
GOOD_COOKIES = COOKIES_HEADER + ".youtube.com\tTRUE\t/\tFALSE\t0\tname\tvalue\n"


@pytest.fixture
def closed_sessions(monkeypatch: pytest.MonkeyPatch) -> list[requests.Session]:
    closed: list[requests.Session] = []
    real_close = requests.Session.close

    def close(session: requests.Session) -> None:
        closed.append(session)
        real_close(session)

    monkeypatch.setattr(requests.Session, "close", close)
    return closed


def test_session_is_closed_on_success(tmp_path: Path, closed_sessions: list) -> None:
    cookies_path = tmp_path / "cookies.txt"
    cookies_path.write_text(GOOD_COOKIES)
    with patch("knowledger.transcript.YouTubeTranscriptApi", return_value=_fake_api(None)):
        fetch_transcript("vid", cookies_path=cookies_path)
    assert len(closed_sessions) == 1


def test_session_is_closed_on_failure(closed_sessions: list) -> None:
    api = _fake_api(TranscriptsDisabled("vid"))
    with (
        patch("knowledger.transcript.YouTubeTranscriptApi", return_value=api),
        pytest.raises(TranscriptUnavailable),
    ):
        fetch_transcript("vid")
    assert len(closed_sessions) == 1


class SomethingNew(Exception):
    """An error no version of the library or of this module knows about."""


@pytest.mark.parametrize(
    ("error", "expected_type", "expected_reason"),
    [
        # Final
        (TranscriptsDisabled("vid"), TranscriptUnavailable, FailureReason.NO_CAPTIONS),
        (VideoUnavailable("vid"), TranscriptUnavailable, FailureReason.VIDEO_GONE),
        (InvalidVideoId("vid"), TranscriptUnavailable, FailureReason.VIDEO_GONE),
        (AgeRestricted("vid"), TranscriptUnavailable, FailureReason.AGE_RESTRICTED),
        # Temporary, retried without limit
        (RequestBlocked("vid"), TranscriptTransportError, FailureReason.BLOCKED),
        (IpBlocked("vid"), TranscriptTransportError, FailureReason.BLOCKED),
        (
            YouTubeRequestFailed("vid", requests.HTTPError("503")),
            TranscriptTransportError,
            FailureReason.NO_ANSWER,
        ),
        (request_errors.RetryError(), TranscriptTransportError, FailureReason.NO_ANSWER),
        (request_errors.ConnectionError(), TranscriptTransportError, FailureReason.NO_ANSWER),
        (request_errors.ProxyError(), TranscriptTransportError, FailureReason.NO_ANSWER),
        (request_errors.ConnectTimeout(), TranscriptTransportError, FailureReason.NO_ANSWER),
        (request_errors.ReadTimeout(), TranscriptTransportError, FailureReason.NO_ANSWER),
        (request_errors.ChunkedEncodingError(), TranscriptTransportError, FailureReason.NO_ANSWER),
        (request_errors.ContentDecodingError(), TranscriptTransportError, FailureReason.NO_ANSWER),
        # Retried for a while
        (VideoUnplayable("vid", "Private", []), TranscriptUnplayable, FailureReason.UNPLAYABLE),
        # Anything else
        (YouTubeDataUnparsable("vid"), TranscriptUnexpectedError, FailureReason.UNEXPECTED),
        (PoTokenRequired("vid"), TranscriptUnexpectedError, FailureReason.UNEXPECTED),
        (FailedToCreateConsentCookie("vid"), TranscriptUnexpectedError, FailureReason.UNEXPECTED),
        (NotTranslatable("vid"), TranscriptUnexpectedError, FailureReason.UNEXPECTED),
        (
            TranslationLanguageNotAvailable("vid"),
            TranscriptUnexpectedError,
            FailureReason.UNEXPECTED,
        ),
        (CookiePathInvalid(Path("c")), TranscriptUnexpectedError, FailureReason.UNEXPECTED),
        (CookieInvalid(Path("c")), TranscriptUnexpectedError, FailureReason.UNEXPECTED),
        (request_errors.TooManyRedirects(), TranscriptUnexpectedError, FailureReason.UNEXPECTED),
        (request_errors.InvalidURL(), TranscriptUnexpectedError, FailureReason.UNEXPECTED),
        (SomethingNew(), TranscriptUnexpectedError, FailureReason.UNEXPECTED),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, Exception) else "",
)
def test_every_error_becomes_one_of_ours(
    error: Exception,
    expected_type: type[TranscriptError],
    expected_reason: FailureReason,
) -> None:
    with (
        patch("knowledger.transcript.YouTubeTranscriptApi", return_value=_fake_api(error)),
        pytest.raises(TranscriptError) as raised,
    ):
        fetch_transcript("vid")
    assert type(raised.value) is expected_type
    assert raised.value.reason is expected_reason
    assert raised.value.explanation


def test_unplayable_carries_youtubes_own_words() -> None:
    api = _fake_api(VideoUnplayable("vid", "This live event will begin in 6 days.", []))
    with (
        patch("knowledger.transcript.YouTubeTranscriptApi", return_value=api),
        pytest.raises(TranscriptUnplayable) as raised,
    ):
        fetch_transcript("vid")
    assert "This live event will begin in 6 days" in raised.value.explanation


def test_unplayable_without_a_reason_still_explains_itself() -> None:
    explanation = TranscriptUnplayable("vid", None).explanation
    assert "None" not in explanation
    assert "won't play this video" in explanation


@pytest.mark.parametrize(
    "content",
    [
        b"",
        b"not a cookies file",
        COOKIES_HEADER.encode() + b"SECRET-COOKIE\n",
        COOKIES_HEADER.encode() + b".youtube.com\tTRUE\t/\tFALSE\tSECRET-COOKIE\tname\tvalue\n",
        b"\xff\xfe\x00SECRET-COOKIE",
        None,
    ],
    ids=["empty", "no-header", "short-line", "bad-expiry", "not-text", "missing"],
)
def test_bad_cookies_file_is_a_setup_error_and_never_leaks_its_contents(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    recwarn: pytest.WarningsRecorder,
    content: bytes | None,
) -> None:
    cookies_path = tmp_path / "cookies.txt"
    if content is not None:
        cookies_path.write_bytes(content)
    with pytest.raises(TranscriptSetupError) as raised:
        fetch_transcript("vid", cookies_path=cookies_path)
    assert raised.value.reason is FailureReason.BAD_COOKIES
    # What a caller logging this error would write, traceback included.
    logged = caplog.text + "".join(traceback.format_exception(raised.value))
    assert str(cookies_path) in caplog.text
    assert "SECRET-COOKIE" not in logged
    # Python's cookie parser also warns on stderr, quoting the field it choked on.
    assert not [w for w in recwarn if "cookiejar" in str(w.message)]


@pytest.mark.parametrize(
    "url",
    [
        "",
        "http://",
        "http://user:SECRET-PASSWORD@127.0.0.1:99999",
        "http://user:SECRET-PASSWORD@127.0.0.1:port",
        "ftp://user:SECRET-PASSWORD@127.0.0.1:1",
        "user:SECRET-PASSWORD@127.0.0.1:1",
    ],
)
def test_unusable_proxy_address_is_a_setup_error_and_never_leaks_its_password(
    caplog: pytest.LogCaptureFixture,
    url: str,
) -> None:
    with (
        patch("youtube_transcript_api._transcripts.WATCH_URL", "http://127.0.0.1:1/{video_id}"),
        pytest.raises(TranscriptSetupError) as raised,
    ):
        fetch_transcript("vid", proxy=ProxyConfig(url=url))
    assert raised.value.reason is FailureReason.BAD_PROXY
    logged = caplog.text + "".join(traceback.format_exception(raised.value))
    assert "SECRET-PASSWORD" not in logged


def test_server_that_never_answers_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """It accepts the connection and then says nothing, so only a read limit can end it."""
    monkeypatch.setattr("knowledger.transcript.REQUEST_TIMEOUT_SECONDS", 0.05)
    with socket.create_server(("127.0.0.1", 0)) as server:
        monkeypatch.setattr(
            "youtube_transcript_api._transcripts.WATCH_URL",
            f"http://127.0.0.1:{server.getsockname()[1]}/{{video_id}}",
        )
        with pytest.raises(TranscriptTransportError) as raised:
            fetch_transcript("vid")
    assert isinstance(raised.value.__cause__, request_errors.ReadTimeout)


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
