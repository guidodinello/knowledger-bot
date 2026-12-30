import http.cookiejar
import warnings
from dataclasses import dataclass
from datetime import timedelta
from enum import Enum, auto
from pathlib import Path

import requests
from logger import get_logger
from youtube_transcript_api import (
    NoTranscriptFound,
    Transcript,
    TranscriptList,
    TranscriptsDisabled,
    YouTubeTranscriptApi,
)
from youtube_transcript_api._errors import (
    AgeRestricted,
    InvalidVideoId,
    RequestBlocked,
    VideoUnavailable,
    VideoUnplayable,
    YouTubeRequestFailed,
)
from youtube_transcript_api.proxies import GenericProxyConfig, InvalidProxyConfig

from .config import ProxyConfig

logger = get_logger(__name__)

# For each connection attempt and each silence while reading, not for the whole request.
REQUEST_TIMEOUT_SECONDS = 20

# How long the retry lists keep trying a TranscriptUnplayable video.
UNPLAYABLE_GIVE_UP_AFTER = timedelta(days=14)

# Tried after the video's original language, before falling back to any track at all.
FALLBACK_LANGUAGES = ("en", "es")


@dataclass(frozen=True, slots=True)
class Snippet:
    """One caption line: its text and when it starts, in seconds from the video start."""

    start: float
    text: str


class FailureReason(Enum):
    """Why a transcript couldn't be saved. The exception type says what to do about it."""

    NO_CAPTIONS = auto()
    VIDEO_GONE = auto()
    AGE_RESTRICTED = auto()
    BLOCKED = auto()
    NO_ANSWER = auto()
    UNPLAYABLE = auto()
    UNEXPECTED = auto()
    BAD_COOKIES = auto()
    BAD_PROXY = auto()
    # Never raised here: a retry loop's catch-all, for a crash before or after the fetch.
    PROCESSING_CRASHED = auto()


# Reasons that stop every video, not just the one being fetched.
SETUP_REASONS = frozenset({FailureReason.BAD_COOKIES, FailureReason.BAD_PROXY})

# Plain text with no final period, so callers can continue the sentence. Escape before HTML.
EXPLANATIONS = {
    FailureReason.NO_CAPTIONS: "This video has no captions",
    FailureReason.VIDEO_GONE: "YouTube says this video is no longer available",
    FailureReason.AGE_RESTRICTED: "YouTube won't give me the captions of an age-restricted video",
    FailureReason.BLOCKED: "YouTube blocked the transcript request — usually temporary",
    FailureReason.NO_ANSWER: "YouTube didn't answer the transcript request — usually temporary",
    FailureReason.UNPLAYABLE: "YouTube won't play this video",
    FailureReason.UNEXPECTED: "Something unexpected went wrong while fetching the transcript",
    FailureReason.BAD_COOKIES: (
        "I can't fetch any transcript: my YouTube cookies file is missing or can't be read"
    ),
    FailureReason.BAD_PROXY: "I can't fetch any transcript: my proxy address can't be used",
    FailureReason.PROCESSING_CRASHED: "Something unexpected went wrong with this video",
}


class TranscriptError(Exception):
    """Every error `fetch_transcript` raises is one of the subclasses below."""

    def __init__(self, video_id: str, reason: FailureReason) -> None:
        super().__init__(f"video {video_id}: {reason.name}")
        self.video_id = video_id
        self.reason = reason

    @property
    def explanation(self) -> str:
        return EXPLANATIONS[self.reason]


class TranscriptUnavailable(TranscriptError):
    """Authoritative: there is no transcript to get (no captions, or no such video).
    Safe to permanently give up on."""

    def __init__(
        self,
        video_id: str,
        reason: FailureReason = FailureReason.NO_CAPTIONS,
    ) -> None:
        super().__init__(video_id, reason)


class TranscriptTransportError(TranscriptError):
    """Transient: the request was blocked, rate-limited, or the connection failed.
    Must NOT be treated the same as TranscriptUnavailable — it should stay retryable."""

    def __init__(self, video_id: str, reason: FailureReason = FailureReason.BLOCKED) -> None:
        super().__init__(video_id, reason)


class TranscriptUnplayable(TranscriptError):
    """YouTube won't play the video now. A scheduled stream will play later and a private
    or removed one may never, and only YouTube's wording tells them apart. So retry, but
    give up after UNPLAYABLE_GIVE_UP_AFTER."""

    def __init__(self, video_id: str, youtube_words: str | None) -> None:
        super().__init__(video_id, FailureReason.UNPLAYABLE)
        self.youtube_words = " ".join((youtube_words or "").split()).rstrip(".")

    @property
    def explanation(self) -> str:
        explanation = super().explanation
        return f"{explanation}: “{self.youtube_words}”" if self.youtube_words else explanation


class TranscriptUnexpectedError(TranscriptError):
    """Nothing this module knows about. Retry, and tell someone."""

    def __init__(self, video_id: str) -> None:
        super().__init__(video_id, FailureReason.UNEXPECTED)


class TranscriptSetupError(TranscriptError):
    """Our own settings are broken, so every video fails until someone fixes them. Raised
    without its cause, whose message can quote a cookie or the proxy password."""


class _TimeoutSession(requests.Session):
    """A session whose requests have a time limit, which `requests` leaves out by default
    and the transcript library never sets."""

    def request(self, *args, **kwargs) -> requests.Response:
        kwargs.setdefault("timeout", REQUEST_TIMEOUT_SECONDS)
        return super().request(*args, **kwargs)


# How `requests` and the library reject a proxy address, most of them on the first request.
_BAD_PROXY_ERRORS = (
    InvalidProxyConfig,
    requests.exceptions.InvalidURL,
    requests.exceptions.InvalidSchema,
)


def _load_cookies(video_id: str, path: Path) -> http.cookiejar.MozillaCookieJar:
    # For a malformed line, the parser also prints a warning that can quote part of it.
    warnings.filterwarnings("ignore", message="http.cookiejar bug!")
    jar = http.cookiejar.MozillaCookieJar(str(path))
    try:
        jar.load(ignore_discard=True, ignore_expires=True)
    except (OSError, ValueError) as e:  # ValueError: the file isn't text
        # The type only: LoadError's message quotes the malformed line.
        logger.error("Could not load the YouTube cookies file %s: %s", path, type(e).__name__)
        raise TranscriptSetupError(video_id, FailureReason.BAD_COOKIES) from None
    return jar


def _base_language(language_code: str) -> str:
    return language_code.split("-")[0].lower()


def _original_audio_language(captions_json: dict) -> str | None:
    """The base language of the video's default audio track, or None when YouTube
    doesn't name it.

    Only videos with several audio tracks (auto-dubs) carry an `audioTrackId` such as
    "es-US.4"; the default track is the one the video was recorded in."""
    tracks = captions_json.get("audioTracks", [])
    index = captions_json.get("defaultAudioTrackIndex", 0)
    if index >= len(tracks):
        return None
    track_id = tracks[index].get("audioTrackId")
    return _base_language(track_id.split(".")[0]) if track_id else None


def _list_transcripts(
    api: YouTubeTranscriptApi,
    video_id: str,
) -> tuple[TranscriptList, str | None]:
    """`api.list(video_id)` plus the video's original audio language.

    TranscriptList drops the audio-track info from YouTube's captions JSON, so this
    does what `api.list` does internally — same single request — and keeps the JSON.
    Uses the library's private fetcher; the version range in pyproject.toml guards it."""
    fetcher = api._fetcher
    captions_json = fetcher._fetch_captions_json(video_id)
    transcript_list = TranscriptList.build(fetcher._http_client, video_id, captions_json)
    return transcript_list, _original_audio_language(captions_json)


def _pick_transcript(
    transcript_list: TranscriptList,
    original_language: str | None = None,
) -> Transcript:
    """Pick the transcript in the video's original language, else English, else
    Spanish, else whatever track exists.

    `original_language` comes from the default audio track when YouTube names it.
    Without it, the auto-generated (ASR) track's language stands in: it's transcribed
    from the audio. That only holds for a single audio track — an auto-dubbed video has
    one ASR track per dubbed language, in no useful order. Manually uploaded tracks can
    be in any language (translations), so iteration order alone isn't a safe signal.
    Within a language a manual track wins over the ASR one, and regional variants
    ("es-419") count as the base language."""
    transcripts = list(transcript_list)
    if not transcripts:
        raise NoTranscriptFound(transcript_list.video_id, [], transcript_list)
    original = original_language or next(
        (t.language_code for t in transcripts if t.is_generated),
        None,
    )
    preferred = [_base_language(original)] if original is not None else []
    preferred += [lang for lang in FALLBACK_LANGUAGES if lang not in preferred]
    for language in preferred:
        matches = [t for t in transcripts if _base_language(t.language_code) == language]
        if matches:
            # Manual tracks first; sorted() is stable so list order breaks ties.
            return sorted(matches, key=lambda t: t.is_generated)[0]
    return transcripts[0]


def fetch_transcript(
    video_id: str,
    proxy: ProxyConfig | None = None,
    cookies_path: Path | None = None,
) -> str:
    """Fetch a transcript's plain text, one caption line per line. Every
    failure is a TranscriptError, whose type says whether and how long to retry."""
    snippets = fetch_transcript_snippets(video_id, proxy=proxy, cookies_path=cookies_path)
    return "\n".join(snippet.text for snippet in snippets)


def fetch_transcript_snippets(
    video_id: str,
    proxy: ProxyConfig | None = None,
    cookies_path: Path | None = None,
) -> list[Snippet]:
    """Fetch a transcript as timed caption lines, for callers that link into the video
    at a moment. Picks the track and raises exactly as `fetch_transcript` does."""
    try:
        with _TimeoutSession() as session:
            if cookies_path is not None:
                session.cookies = _load_cookies(video_id, cookies_path)  # type: ignore[assignment]
            proxy_config = GenericProxyConfig(http_url=proxy.url) if proxy is not None else None
            api = YouTubeTranscriptApi(proxy_config=proxy_config, http_client=session)
            transcript_list, original_language = _list_transcripts(api, video_id)
            chosen = _pick_transcript(transcript_list, original_language)
            transcript = chosen.fetch()
            snippets = [Snippet(start=s.start, text=s.text.strip()) for s in transcript.snippets]
    except TranscriptSetupError:
        raise
    except RequestBlocked as e:
        logger.warning("YouTube blocked transcript request for %s", video_id)
        raise TranscriptTransportError(video_id) from e
    except (
        YouTubeRequestFailed,
        requests.exceptions.RetryError,
        requests.exceptions.ConnectionError,
        requests.exceptions.Timeout,
        requests.exceptions.ChunkedEncodingError,
        requests.exceptions.ContentDecodingError,
    ) as e:
        logger.warning("Transcript request failed for %s: %s", video_id, type(e).__name__)
        raise TranscriptTransportError(video_id, FailureReason.NO_ANSWER) from e
    except (TranscriptsDisabled, NoTranscriptFound) as e:
        logger.info("No transcript available for video %s", video_id)
        raise TranscriptUnavailable(video_id) from e
    except (VideoUnavailable, InvalidVideoId) as e:
        logger.info("Video %s is not available on YouTube", video_id)
        raise TranscriptUnavailable(video_id, FailureReason.VIDEO_GONE) from e
    except AgeRestricted as e:
        logger.info("Video %s is age-restricted", video_id)
        raise TranscriptUnavailable(video_id, FailureReason.AGE_RESTRICTED) from e
    except VideoUnplayable as e:
        logger.info("YouTube won't play video %s: %s", video_id, e.reason)
        raise TranscriptUnplayable(video_id, e.reason) from e
    except Exception as e:
        if proxy is not None and isinstance(e, _BAD_PROXY_ERRORS):
            # The type only: the message can quote the whole address, password included.
            logger.error("The YouTube proxy address can't be used: %s", type(e).__name__)
            raise TranscriptSetupError(video_id, FailureReason.BAD_PROXY) from None
        logger.warning("Unexpected transcript error for %s", video_id, exc_info=True)
        raise TranscriptUnexpectedError(video_id) from e
    logger.info(
        "Fetched %s%s transcript via YouTube API for %s",
        chosen.language_code,
        " (auto-generated)" if chosen.is_generated else "",
        video_id,
    )
    return snippets
