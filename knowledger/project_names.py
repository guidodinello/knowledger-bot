import asyncio

from curl_cffi.requests.exceptions import RequestException
from logger import get_logger

from .claude_client import AuthError, ClaudeClient, Project
from .config import Config, load_persisted_projects
from .persistence import PersistenceError

logger = get_logger(__name__)


async def project_names(client: ClaudeClient, config: Config) -> dict[str, str]:
    """uuid -> project name, best effort. Display-only, so every failure degrades to an
    empty mapping (callers fall back to printing the raw value) rather than an error:
    not being able to name a project is no reason to refuse to list the channels."""
    projects: list[Project] | None
    try:
        projects = await asyncio.to_thread(client.list_projects)
    except AuthError, RequestException:
        logger.warning("Could not load the live project list for display", exc_info=True)
        try:
            projects = load_persisted_projects(config.storage.data_dir)
        except PersistenceError:
            logger.exception("Could not load the cached project list for display")
            projects = None
    return {p["uuid"]: p["name"] for p in projects or []}
