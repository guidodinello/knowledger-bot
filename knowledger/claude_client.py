"""The bot's adapter over the claude-client package, which owns everything about talking to
claude.ai: HTTP calls, headers, org listing and error rules. A fix for a claude.ai change
goes there. This module adds only what the bot needs on top: the token on disk, the project
cache and its file, and TokenStatus."""

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from enum import StrEnum
from http import HTTPStatus
from pathlib import Path
from typing import NotRequired, TypedDict, TypeGuard

from claude_client import AuthError, CloudflareChallengeError, ForbiddenError, UploadError
from claude_client import ClaudeClient as PackageClient
from curl_cffi.requests.exceptions import HTTPError, RequestException
from logger import get_logger

from .persistence import PersistenceError, PersistenceIOError, atomic_write_json, load_json

logger = get_logger(__name__)


class Project(TypedDict):
    uuid: str
    name: str


class Doc(TypedDict):
    uuid: str
    file_name: str  # "" for a document whose name is null, which never matches a name
    content: NotRequired[str]  # the whole text; missing if claude.ai didn't list one


class UnreadableOrgError(RequestException):
    """claude.ai listed an organization that can't be read. It answered, so the token works,
    and the bot still can't tell which organization is its own."""


def _is_project(entry: object) -> TypeGuard[Project]:
    return (
        isinstance(entry, dict)
        and isinstance(entry.get("uuid"), str)
        and isinstance(entry.get("name"), str)
    )


def _doc(entry: object) -> Doc:
    """Raises RequestException, which every caller retries, for a document that can't be
    identified. It could be a copy of the video being saved, so skipping it could upload a
    second one."""
    match entry:
        case {"uuid": str(uuid), "file_name": str() | None as file_name, **rest}:
            doc = Doc(uuid=uuid, file_name=file_name or "")
            # Not an error if it's missing: only an overwrite needs it.
            if isinstance(content := rest.get("content"), str):
                doc["content"] = content
            return doc
        case _:
            raise RequestException("claude.ai listed a document without a usable id or name")


# A Cloudflare block with one of these is temporary, so the caller should retry. The package
# raises it as an AuthError, which would ask for a new token instead.
_TEMPORARY_BLOCK_STATUSES = (HTTPStatus.TOO_MANY_REQUESTS, HTTPStatus.SERVICE_UNAVAILABLE)


class TokenStatus(StrEnum):
    """Outcome of probing the live session cookie. UNKNOWN is deliberately distinct from
    INVALID: callers deciding whether to *replace* a token must not treat "Claude was
    unreachable", or "Cloudflare blocked the request", as "this token is dead"."""

    VALID = "valid"
    INVALID = "invalid"
    UNKNOWN = "unknown"


class ClaudeClient:
    def __init__(
        self,
        session_token: str,
        persist_path: Path | None = None,
        projects_persist_path: Path | None = None,
    ) -> None:
        self._session_token = session_token
        self._persist_path = persist_path
        self._projects_persist_path = projects_persist_path
        self._refused_token: str | None = None  # the last one that claude.ai turned down
        self._org_id_cache: str | None = None
        self._projects_cache: list[Project] | None = None
        # Two loops can ask for the list at once, and both would write the same temporary file.
        self._projects_file_lock = threading.Lock()

    @contextmanager
    def _api(self, org_id: str | None = None) -> Iterator[PackageClient]:
        """The one way to reach the package: a client on the current token, with its errors
        translated to the ones the bot's callers handle.

        Put only package calls inside: a ValueError from there means claude.ai sent an
        answer the package couldn't read, and is retried. One from the bot's own code would
        be a bug, and mustn't be hidden that way.

        The client is built per call because update_token() can run while a worker thread is
        mid-call; a stored one could keep using the old token. Pass `org_id` for anything
        inside an org: on an account with several, an unpinned client raises
        AmbiguousOrgError.

        An empty token is rejected here because the package would fall back to the
        CLAUDE_SESSION_TOKEN environment variable, and silently use a different token."""
        token = self._session_token
        if not token:
            self._refused_token = token
            raise AuthError("The Claude session token is empty.")
        client = PackageClient(token, org_id=org_id)
        try:
            yield client
        except ValueError as e:
            # The package's message is in its own words, without the answer's content.
            raise RequestException(f"claude.ai sent an answer that can't be read: {e}") from e
        except CloudflareChallengeError as e:
            if e.status_code in _TEMPORARY_BLOCK_STATUSES:
                raise HTTPError(f"HTTP Error {e.status_code}: blocked by Cloudflare") from e
            raise
        except ForbiddenError:
            raise  # about a project, and not about the token
        except AuthError:
            self._refused_token = token
            raise

    @property
    def current_token_was_refused(self) -> bool:
        """False if the refused token was replaced while the request was on its way."""
        return self._refused_token == self._session_token

    def check_token(self) -> TokenStatus:
        """Probe whether claude.ai still accepts the *current* cookie.

        Bypasses the org-id cache on purpose: get_org_id() answers from memory after its
        first success, so it would happily report a long-since-revoked token as fine."""
        try:
            with self._api() as api:
                api.orgs.list()
        except CloudflareChallengeError, RequestException:
            # Neither is claude.ai's verdict on the token: a block in front of it, or a
            # request that failed, which includes an answer that can't be read. The first is
            # an AuthError too, so this has to come before the clause below.
            logger.warning("Could not verify the current session token", exc_info=True)
            return TokenStatus.UNKNOWN
        except AuthError:
            return TokenStatus.INVALID
        return TokenStatus.VALID

    def get_org_id(self) -> str:
        """The account's first org with chats. An account can have several, and the bot has
        always used the first.

        While one of them can't be read, raises UnreadableOrgError: it could be the first, and
        the next one has other projects."""
        org_id = self._org_id_cache
        if org_id is None:
            with self._api() as api:
                org_ids = api.orgs.chat_capable_ids()
                unreadable = api.orgs.unreadable_ids()  # of the same listing, so no new request
            if unreadable:
                raise UnreadableOrgError("claude.ai listed an organization that can't be read")
            if not org_ids:
                # Retried: an account without chats and an odd answer look the same here.
                raise RequestException(
                    "No organization found with 'chat' or 'claude_pro' capabilities",
                )
            org_id = org_ids[0]
            self._org_id_cache = org_id
        return org_id

    @property
    def has_projects(self) -> bool:
        """Whether list_projects() can answer without asking claude.ai."""
        return self._projects_cache is not None

    def list_projects(self) -> list[Project]:
        projects = self._projects_cache
        return self.fetch_projects() if projects is None else projects

    def fetch_projects(self) -> list[Project]:
        """Ask claude.ai even if the list is cached. If that fails, the cache stays as it was.

        So does an old list if the new one is empty, because an odd answer is more likely than an
        account whose projects are all gone."""
        org_id = self.get_org_id()
        with self._api(org_id) as api:
            # Without org_id this would list the projects of every org on the account.
            listed = api.projects.list(org_id=org_id)
        projects = [project for _org_id, project in listed if _is_project(project)]
        if len(projects) < len(listed):
            logger.warning(
                "Skipping %d project(s) that claude.ai listed without an id or a name",
                len(listed) - len(projects),
            )
        if not projects and (old := self._projects_cache or self._persisted_projects()):
            logger.warning(
                "claude.ai listed no projects; keeping the %d it listed before",
                len(old),
            )
            self._projects_cache = old
            return old
        self._projects_cache = projects
        if self._projects_persist_path is not None:
            with self._projects_file_lock:
                self._persist_projects(self._projects_persist_path, projects)
        return projects

    def _persisted_projects(self) -> list[Project]:
        """Empty if there's no file, or if it can't be used."""
        if self._projects_persist_path is None:
            return []
        try:
            saved = load_json(self._projects_persist_path)
        except PersistenceError:
            logger.exception("Can't use the saved project list")
            return []
        return [p for p in saved if _is_project(p)] if isinstance(saved, list) else []

    @staticmethod
    def _persist_projects(path: Path, projects: list[Project]) -> None:
        """Best-effort cache, not a durability guarantee like the session token — a
        write failure here must not break the caller's already-successful fetch, so
        it's logged rather than raised."""
        try:
            atomic_write_json(path, projects)
        except PersistenceIOError:
            logger.exception("Failed to persist project list cache to %s", path)

    def invalidate_projects(self) -> None:
        self._projects_cache = None

    def update_token(self, session_token: str) -> None:
        """Persist-before-activate: a fresh token is written to durable storage FIRST.
        Only once that succeeds do the in-memory token and caches change — so a
        persistence failure (raised to the caller) leaves the old token fully active
        instead of running live on a token that a restart would silently revert."""
        if self._persist_path is not None:
            self._persist_token(self._persist_path, session_token)
        self._session_token = session_token
        self._org_id_cache = None
        self._projects_cache = None

    @staticmethod
    def _persist_token(path: Path, session_token: str) -> None:
        """Delegates to the shared atomic-JSON writer (owner-only permissions, since this
        is a credential) rather than reimplementing the temp-file-plus-replace pattern —
        one place owns the durable-write mechanics. Re-raised as OSError, matching the
        contract update_token() callers (e.g. the HTTP token endpoint) already expect."""
        try:
            atomic_write_json(path, {"token": session_token}, mode=0o600)
        except PersistenceIOError as e:
            raise OSError(str(e)) from e

    def list_docs(self, project_id: str) -> list[Doc]:
        with self._api(self.get_org_id()) as api:
            listed = api.docs.list(project_id)
        return [_doc(entry) for entry in listed]

    def delete_doc(self, project_id: str, doc_uuid: str) -> None:
        with self._api(self.get_org_id()) as api:
            api.docs.rm(project_id, doc_uuid)

    def upload_content(self, project_id: str, content: str, file_name: str) -> str | None:
        """Create the doc. Never replaces or deletes one with the same name: the bot has its
        own duplicate rules (see upload_service.py).

        Returns the new doc's id, or None if claude.ai accepted it with an answer that has none.

        Checked on the real claude.ai on 2026-12-31: the answer has the id, the next listing has
        the doc, and its text is exactly the one sent. Two docs can have the same name."""
        org_id = self.get_org_id()
        try:
            with self._api(org_id) as api:
                created: object = api.docs.create(project_id, content, file_name)
        except UploadError as e:
            # A 2xx, so the doc is probably there. No caller handles UploadError: raised, it
            # would leave the queue entry in_flight until a restart. The trade-off is that a
            # plain upload whose 2xx didn't create the doc is reported as saved. An overwrite
            # looks for the doc.
            logger.warning("Counting the upload as done: %s", e)
            return None
        except HTTPError as e:
            body = e.response.text if e.response is not None else ""
            logger.error("Upload failed: %s %s", e, body)
            raise
        match created:
            case {"uuid": str(uuid)}:
                return uuid
            case _:
                logger.warning("claude.ai accepted an upload without saying its id")
                return None


def get_org_id_for_token(token: str) -> str:
    """Return the org UUID for a session token. Raises AuthError if the token is invalid."""
    return ClaudeClient(token).get_org_id()
