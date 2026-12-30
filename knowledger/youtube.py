import logging
import re
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlparse

from curl_cffi import requests
from curl_cffi.requests.exceptions import RequestException

from .config import ProxyConfig

if TYPE_CHECKING:
    from curl_cffi.requests.session import ProxySpec

logger = logging.getLogger(__name__)

OEMBED_URL = "https://www.youtube.com/oembed"
WATCH_URL = "https://www.youtube.com/watch"


class _OgTitleParser(HTMLParser):
    """Extract <meta property="og:title" content="..."> — tolerant of attribute order,
    case, and extra attributes, unlike an exact-order regex."""

    def __init__(self) -> None:
        super().__init__()
        self.title: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.title is not None or tag != "meta":
            return
        attr_map = dict(attrs)
        if attr_map.get("property") == "og:title" and attr_map.get("content") is not None:
            self.title = attr_map["content"]


def _extract_og_title(html_text: str) -> str | None:
    parser = _OgTitleParser()
    parser.feed(html_text)
    return parser.title


@dataclass(frozen=True, slots=True)
class VideoMetadata:
    video_id: str
    title: str
    channel_name: str
    upload_date: str | None
    # oEmbed's `author_url` — the channel the video belongs to (e.g.
    # "https://www.youtube.com/@Foo"). Optional because nothing in the upload path needs
    # it; /subscribe uses it to derive the channel to watch from a single video link.
    channel_url: str | None = None


# The links the bot accepts. Both the parser and YOUTUBE_URL_PATTERN are built from these.
_SHORT_HOST = "youtu.be"
_YOUTUBE_HOSTS = ("www.youtube.com", "youtube.com", "m.youtube.com", "music.youtube.com")
_WATCH_PATH = "/watch"
_ID_PATH_PREFIXES = ("/shorts/", "/live/")


def _any_of(texts: tuple[str, ...]) -> str:
    return "|".join(map(re.escape, texts))


# A video link as typed in a message, with or without "https://". The scheme and host match in
# any case and the paths don't, as in extract_video_id. Without a scheme, the lookbehind leaves
# out hosts that only end like YouTube's, e-mail addresses and paths on other sites.
YOUTUBE_URL_PATTERN = (
    r"(?:(?i:https?://)|(?<![\w.@/-]))"
    rf"(?:(?i:{_any_of(_YOUTUBE_HOSTS)})(?:{_any_of((_WATCH_PATH, *_ID_PATH_PREFIXES))})"
    rf"|(?i:{re.escape(_SHORT_HOST)})/)\S+"
)

# A link's id ends at the first other character, such as a comma or bracket typed after it.
_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]+")


def extract_video_id(url: str) -> str | None:
    """The video id in a link, with or without "https://", or None if it isn't a video's."""
    try:
        parsed = urlparse(url)
        if not parsed.scheme:
            parsed = urlparse(f"https://{url}")
            if parsed.username is not None:  # an e-mail address
                return None
    except ValueError:  # an unmatched "[", for one
        return None

    candidate = ""
    if parsed.hostname == _SHORT_HOST:
        candidate = parsed.path.removeprefix("/")
    elif parsed.hostname in _YOUTUBE_HOSTS:
        if parsed.path == _WATCH_PATH:
            candidate = parse_qs(parsed.query).get("v", [""])[0]
        for prefix in _ID_PATH_PREFIXES:
            if parsed.path.startswith(prefix):
                candidate = parsed.path.removeprefix(prefix)

    video_id = _VIDEO_ID.match(candidate)
    return video_id.group() if video_id else None


def extract_channel_handle(url: str) -> str | None:
    """Return the channel-identifying path segment of a YouTube channel URL, in the form
    `resolve_channel_id` expects to append to `https://www.youtube.com/`: `"@handle"`,
    or the legacy/id forms `"channel/UC..."`, `"c/Name"`, `"user/Name"`.

    A bare `"@handle"` (no URL around it) is accepted too — that's what a user is most
    likely to type. Returns None for anything that isn't a channel reference, including
    video URLs (use `extract_video_id` for those)."""
    text = url.strip()
    if text.startswith("@"):
        return text if "/" not in text else None

    parsed = urlparse(text if "//" in text else f"https://{text}")
    if parsed.hostname not in _YOUTUBE_HOSTS:
        return None
    parts = [p for p in parsed.path.split("/") if p]
    if not parts:
        return None
    if parts[0].startswith("@"):
        return parts[0]
    if len(parts) >= 2 and parts[0] in ("channel", "c", "user"):
        return f"{parts[0]}/{parts[1]}"
    return None


def _fetch_page_data(
    video_id: str,
    proxy: ProxyConfig | None = None,
) -> tuple[str | None, str | None]:
    """Return (title, upload_date) from the watch page. oEmbed truncates long titles."""
    proxies: ProxySpec | None = {"http": proxy.url, "https": proxy.url} if proxy else None
    response = requests.get(
        WATCH_URL,
        params={"v": video_id},
        impersonate="chrome110",
        proxies=proxies,
    )
    response.raise_for_status()
    title = _extract_og_title(response.text)
    date_match = re.search(r'"uploadDate"\s*:\s*"(\d{4}-\d{2}-\d{2})', response.text)
    upload_date = date_match.group(1) if date_match else None
    return title, upload_date


def fetch_video_metadata(url: str, proxy: ProxyConfig | None = None) -> VideoMetadata:
    video_id = extract_video_id(url)
    if not video_id:
        raise ValueError(f"Could not extract video ID from URL: {url}")

    response = requests.get(
        OEMBED_URL,
        params={"url": watch_url(video_id), "format": "json"},
        impersonate="chrome110",
    )
    if response.status_code == 401:
        raise ValueError("This video is private, age-restricted, or unavailable.")
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict):
        raise ValueError("YouTube returned malformed video metadata.")
    oembed_title = data.get("title")
    channel_name = data.get("author_name")
    if not isinstance(oembed_title, str) or not isinstance(channel_name, str):
        raise ValueError("YouTube returned incomplete video metadata.")

    try:
        page_title, upload_date = _fetch_page_data(video_id, proxy=proxy)
        title = page_title or oembed_title
    except RequestException, ValueError:
        logger.exception("Could not fetch full page title for %s, using oEmbed title", video_id)
        title = oembed_title
        upload_date = None

    channel_url = data.get("author_url")
    return VideoMetadata(
        video_id=video_id,
        title=title,
        channel_name=channel_name,
        upload_date=upload_date,
        channel_url=channel_url if isinstance(channel_url, str) else None,
    )


def watch_url(video_id: str) -> str:
    """The canonical watch URL for a video id — for callers that hold an id (a feed
    entry, a queued retry) and need the URL form `fetch_video_metadata` takes."""
    return f"{WATCH_URL}?v={video_id}"


def sanitize_filename(text: str) -> str:
    return re.sub(r'[\\/:*?"<>|]', "", text).strip()


def build_doc_name(channel_name: str, title: str, upload_date: str | None) -> str:
    """Build the canonical doc name: ``Youtube - {channel} - {title} - {date}``."""
    date_suffix = f" - {upload_date}" if upload_date else ""
    return f"Youtube - {sanitize_filename(channel_name)} - {sanitize_filename(title)}{date_suffix}"


def is_undated_doc_name(doc_name: str, channel_name: str, title: str) -> bool:
    """Whether `doc_name` is the dateless form `build_doc_name` falls back to for this
    channel and title — the degraded name produced when `upload_date` came back None,
    and the reason two upload paths for the same video can disagree on what to call it
    (see `pending_transcripts._resolve_doc_name`).

    Rebuilding the dateless name and comparing, rather than pattern-matching the doc
    name for a trailing ` - YYYY-MM-DD`: a *title* can end in a date too. A video
    called `Mercados - 2026-08-04` builds the dateless
    `Youtube - Ch - Mercados - 2026-08-04`, which no regex can tell apart from a dated
    name — and reading it as already-dated would skip the re-resolution that name
    needs most."""
    return doc_name == build_doc_name(channel_name, title, None)
