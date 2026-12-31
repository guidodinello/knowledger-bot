import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from dotenv import load_dotenv
from logger import LogLevel, get_logger

from .claude_client import Project
from .persistence import CorruptDataError, load_json

logger = get_logger(__name__)


def _load_persisted_token(data_dir: Path) -> str | None:
    """Read a token written by ClaudeClient.update_token() on a prior run — takes priority
    over CLAUDE_SESSION_TOKEN so a live token update survives the next restart instead of
    being silently reverted to whatever's baked into the env var.

    A missing file is a valid first-run state (falls back to CLAUDE_SESSION_TOKEN). An
    existing but corrupt/unreadable file fails closed (raises) instead of silently
    falling back — that would risk reactivating a stale, possibly-revoked env token
    without anyone noticing the persisted one couldn't be read."""
    path = data_dir / "session_token.json"
    raw = load_json(path)
    if raw is None:
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("token"), str):
        raise CorruptDataError(path, "expected a JSON object with a string 'token' field")
    token = raw["token"].strip()
    return token or None


def load_persisted_projects(data_dir: Path) -> list[Project] | None:
    """Read the project list cache written by ClaudeClient.list_projects() on its last
    successful fetch — a fallback for callers hitting AuthError before any project
    list is available in memory (e.g. right after the session token goes bad, before
    /refresh or a token update repopulates the in-process cache). The result may be
    stale (missing projects created since the last successful fetch).

    A missing file is a valid state (no successful fetch has happened yet). An
    existing but corrupt file fails closed, same rationale as `_load_persisted_token`."""
    path = data_dir / "projects_cache.json"
    raw = load_json(path)
    if raw is None:
        return None
    if not isinstance(raw, list) or not all(
        isinstance(p, dict) and isinstance(p.get("uuid"), str) and isinstance(p.get("name"), str)
        for p in raw
    ):
        raise CorruptDataError(path, "expected a JSON array of {uuid, name} project objects")
    return cast(list[Project], raw)


@dataclass(frozen=True, slots=True)
class ProxyConfig:
    url: str


@dataclass(frozen=True, slots=True)
class LoggerConfig:
    level: LogLevel = "INFO"
    file: Path = field(default_factory=lambda: Path("logs/knowledger.log"))


@dataclass(frozen=True, slots=True)
class TelegramSettings:
    bot_token: str
    allowed_user_ids: frozenset[int]
    project_whitelist: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class ClaudeSettings:
    session_token: str


@dataclass(frozen=True, slots=True)
class TranscriptSettings:
    proxy: ProxyConfig | None = None
    youtube_cookies_path: Path | None = None


@dataclass(frozen=True, slots=True)
class TokenServerSettings:
    port: int | None = None
    secret: str | None = None
    personal_org_id: str | None = None
    cors_allowed_origin: str = "*"
    tls_cert_path: Path | None = None
    tls_key_path: Path | None = None

    def __post_init__(self) -> None:
        if self.port is not None and self.secret is None:
            raise ValueError("TOKEN_UPDATE_SECRET must be set when TOKEN_SERVER_PORT is configured")
        # Fail closed: half a TLS config must not quietly fall back to plain HTTP.
        if (self.tls_cert_path is None) != (self.tls_key_path is None):
            raise ValueError(
                "TOKEN_SERVER_TLS_CERT and TOKEN_SERVER_TLS_KEY must be set together",
            )


@dataclass(frozen=True, slots=True)
class PollerSettings:
    auto_transcript_project: str | None = None
    channels_path: Path = field(default_factory=lambda: Path("channels.json"))
    poll_interval: int = 3600


@dataclass(frozen=True, slots=True)
class StorageSettings:
    data_dir: Path = field(default_factory=lambda: Path("."))

    @property
    def queue_file(self) -> Path:
        return self.data_dir / "petition_queue.json"

    @property
    def pending_transcripts_file(self) -> Path:
        return self.data_dir / "pending_transcripts.json"

    @property
    def poller_state_file(self) -> Path:
        return self.data_dir / "poller_state.json"

    @property
    def reported_file(self) -> Path:
        return self.data_dir / "reported.json"


# Every commit title on main, newest first. deploy.yml writes it and the Dockerfile copies it
# next to the package. CI's test image and local builds don't have it.
CHANGES_FILE = Path(__file__).resolve().parents[1] / "changes.txt"
_CHANGES_LISTED = 5
# `feat: x`, `fix(scope): x`, `feat!: x`.
_LISTED_TITLE = re.compile(r"(?:feat|fix)(?:\((?P<scope>[^()]*)\))?!?:\s+(?P<title>\S.*)")
# Only at the end, where GitHub puts it when it squash-merges.
_PR_SUFFIX = re.compile(r"\s+\(#(?P<pr>[0-9]+)\)$")
_DEPENDENCY_SCOPES = {"deps", "deps-dev"}


@dataclass(frozen=True, slots=True)
class Change:
    title: str
    pr: int | None


def parse_changes(log: str) -> tuple[Change, ...]:
    """The latest features and fixes in the output of `git log --format=%s`."""
    changes: list[Change] = []
    # Not splitlines(), which also splits on characters that a title can contain.
    for line in log.split("\n"):
        match = _LISTED_TITLE.fullmatch(line.rstrip())
        if match is None or match["scope"] in _DEPENDENCY_SCOPES:
            continue
        title = match["title"]
        pr = None
        if suffix := _PR_SUFFIX.search(title):
            title = title[: suffix.start()]
            pr = int(suffix["pr"])
        changes.append(Change(title[:1].upper() + title[1:], pr))
        if len(changes) == _CHANGES_LISTED:
            break
    return tuple(changes)


def load_changes(path: Path) -> tuple[Change, ...]:
    """The list is only information, so a problem reading it never stops the bot."""
    try:
        log = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return ()
    except OSError as e:
        logger.warning("Can't read the list of changes at %s: %s", path, e)
        return ()
    return parse_changes(log)


@dataclass(frozen=True, slots=True)
class VersionSettings:
    commit_sha: str | None = None
    commit_date: str | None = None
    changes: tuple[Change, ...] = ()


# Single source of truth for the weekly recap's day-code -> UTC weekday mapping —
# used both to validate WEEKLY_RECAP_DAY here and to compute the next occurrence in
# weekly_recap.py.
DAY_CODES = {"MON": 0, "TUE": 1, "WED": 2, "THU": 3, "FRI": 4, "SAT": 5, "SUN": 6}


@dataclass(frozen=True, slots=True)
class WeeklyRecapSettings:
    enabled: bool = False
    day: str = "FRI"  # 3-letter code from DAY_CODES, UTC
    hour: int = 18  # UTC

    def __post_init__(self) -> None:
        if self.day not in DAY_CODES:
            raise ValueError(
                f"WEEKLY_RECAP_DAY must be one of {sorted(DAY_CODES)}, got {self.day!r}",
            )
        if not 0 <= self.hour <= 23:
            raise ValueError(f"WEEKLY_RECAP_HOUR must be between 0 and 23, got {self.hour}")


@dataclass(frozen=True, slots=True)
class Config:
    telegram: TelegramSettings
    claude: ClaudeSettings
    logger: LoggerConfig
    transcript: TranscriptSettings = field(default_factory=TranscriptSettings)
    token_server: TokenServerSettings = field(default_factory=TokenServerSettings)
    poller: PollerSettings = field(default_factory=PollerSettings)
    storage: StorageSettings = field(default_factory=StorageSettings)
    weekly_recap: WeeklyRecapSettings = field(default_factory=WeeklyRecapSettings)
    version: VersionSettings = field(default_factory=VersionSettings)


def load_config() -> Config:
    load_dotenv(override=True)

    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        raise ValueError("TELEGRAM_BOT_TOKEN is required")

    data_dir = Path(os.getenv("DATA_DIR", "."))
    session = _load_persisted_token(data_dir) or os.getenv("CLAUDE_SESSION_TOKEN")
    if not session:
        raise ValueError("CLAUDE_SESSION_TOKEN is required (or a persisted token in DATA_DIR)")

    raw_ids = os.getenv("ALLOWED_USER_IDS")
    if not raw_ids:
        raise ValueError("ALLOWED_USER_IDS is required")

    try:
        allowed = frozenset(int(uid.strip()) for uid in raw_ids.split(",") if uid.strip())
    except ValueError as e:
        raise ValueError(f"ALLOWED_USER_IDS must be comma-separated integers: {e}") from e

    if not allowed:
        raise ValueError("ALLOWED_USER_IDS must contain at least one user ID")

    raw_whitelist = os.getenv("PROJECT_WHITELIST", "")

    proxy_url = os.getenv("YOUTUBE_PROXY_URL")

    raw_port = os.getenv("TOKEN_SERVER_PORT")
    token_server_port: int | None = None
    if raw_port:
        try:
            token_server_port = int(raw_port)
        except ValueError as e:
            raise ValueError("TOKEN_SERVER_PORT must be an integer") from e

    raw_poll_interval = os.getenv("POLL_INTERVAL_SECONDS")
    poll_interval = 3600
    if raw_poll_interval:
        try:
            poll_interval = int(raw_poll_interval)
        except ValueError as e:
            raise ValueError("POLL_INTERVAL_SECONDS must be an integer") from e

    weekly_recap_enabled = os.getenv("WEEKLY_RECAP_ENABLED", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }

    recap_defaults = WeeklyRecapSettings()
    raw_recap_day = os.getenv("WEEKLY_RECAP_DAY", recap_defaults.day).strip().upper()

    raw_recap_hour = os.getenv("WEEKLY_RECAP_HOUR")
    recap_hour = recap_defaults.hour
    if raw_recap_hour:
        try:
            recap_hour = int(raw_recap_hour)
        except ValueError as e:
            raise ValueError("WEEKLY_RECAP_HOUR must be an integer") from e

    raw_log_file = os.getenv("LOG_FILE")
    raw_log_level = os.getenv("LOG_LEVEL")
    logger_defaults = LoggerConfig()
    logger_config = LoggerConfig(
        level=cast(LogLevel, raw_log_level.upper()) if raw_log_level else logger_defaults.level,
        # In the data folder, so that a deploy doesn't delete it. One fixed name, because
        # the size limit applies to each name.
        file=Path(raw_log_file) if raw_log_file else data_dir / logger_defaults.file,
    )

    return Config(
        telegram=TelegramSettings(
            bot_token=token,
            allowed_user_ids=allowed,
            project_whitelist=frozenset(
                name.strip() for name in raw_whitelist.split(",") if name.strip()
            ),
        ),
        claude=ClaudeSettings(session_token=session),
        transcript=TranscriptSettings(
            proxy=ProxyConfig(url=proxy_url) if proxy_url else None,
            youtube_cookies_path=(
                Path(raw_cookies) if (raw_cookies := os.getenv("YOUTUBE_COOKIES_PATH")) else None
            ),
        ),
        token_server=TokenServerSettings(
            port=token_server_port,
            secret=os.getenv("TOKEN_UPDATE_SECRET") or None,
            personal_org_id=os.getenv("PERSONAL_ORG_ID") or None,
            cors_allowed_origin=os.getenv("CORS_ALLOWED_ORIGIN") or "*",
            tls_cert_path=Path(cert) if (cert := os.getenv("TOKEN_SERVER_TLS_CERT")) else None,
            tls_key_path=Path(key) if (key := os.getenv("TOKEN_SERVER_TLS_KEY")) else None,
        ),
        poller=PollerSettings(
            auto_transcript_project=os.getenv("AUTO_TRANSCRIPT_PROJECT") or None,
            channels_path=data_dir / "channels.json",
            poll_interval=poll_interval,
        ),
        storage=StorageSettings(data_dir=data_dir),
        weekly_recap=WeeklyRecapSettings(
            enabled=weekly_recap_enabled,
            day=raw_recap_day,
            hour=recap_hour,
        ),
        logger=logger_config,
        version=VersionSettings(
            commit_sha=os.getenv("GIT_SHA") or None,
            commit_date=os.getenv("GIT_COMMIT_DATE") or None,
            changes=load_changes(CHANGES_FILE),
        ),
    )
