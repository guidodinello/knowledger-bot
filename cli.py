"""One-shot CLI: fetch a YouTube transcript and upload it to a Claude project."""

import argparse
import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from curl_cffi.requests.exceptions import RequestException
from dotenv import load_dotenv

from knowledger.claude_client import AuthError, ClaudeClient
from knowledger.transcript import TranscriptError, fetch_transcript
from knowledger.upload_service import (
    AlreadyExists,
    DeferredForAuth,
    RetryPending,
    TranscriptUploadService,
    Uploaded,
)
from knowledger.youtube import build_doc_name, extract_video_id, fetch_video_metadata


@dataclass(frozen=True, slots=True)
class CliArgs:
    url: str
    project: str | None
    # From --cookies, or from YOUTUBE_COOKIES_PATH without it.
    cookies_path: Path | None


def parse_args(argv: Sequence[str] | None = None) -> CliArgs:
    parser = argparse.ArgumentParser(description="Upload a YouTube transcript to a Claude project")
    parser.add_argument("url", help="YouTube video URL")
    parser.add_argument(
        "--project",
        metavar="NAME",
        help="Claude project name (prompts if omitted)",
    )
    parser.add_argument("--cookies", metavar="PATH", help="Path to YouTube cookies file")
    args = parser.parse_args(argv)
    cookies = args.cookies or os.getenv("YOUTUBE_COOKIES_PATH")
    return CliArgs(
        url=args.url,
        project=args.project,
        cookies_path=Path(cookies) if cookies else None,
    )


def _pick_project(client: ClaudeClient, name: str | None) -> tuple[str, str]:
    try:
        projects = client.list_projects()
    except RequestException as e:
        print(f"Error fetching projects: {e}", file=sys.stderr)
        sys.exit(1)
    if not projects:
        print("No Claude projects found.", file=sys.stderr)
        sys.exit(1)

    if name:
        match = next((p for p in projects if p["name"].lower() == name.lower()), None)
        if match is None:
            print(f"Project '{name}' not found. Available projects:", file=sys.stderr)
            for p in projects:
                print(f"  - {p['name']}", file=sys.stderr)
            sys.exit(1)
        return match["uuid"], match["name"]

    print("\nAvailable projects:")
    for i, p in enumerate(projects, 1):
        print(f"  {i}. {p['name']}")

    while True:
        try:
            raw = input("\nSelect project number: ").strip()
        except EOFError, KeyboardInterrupt:
            print("\nAborted.", file=sys.stderr)
            sys.exit(1)
        try:
            idx = int(raw) - 1
            if 0 <= idx < len(projects):
                return projects[idx]["uuid"], projects[idx]["name"]
        except ValueError:
            pass
        print("Invalid selection, try again.")


def main() -> None:
    load_dotenv(override=True)

    options = parse_args()

    session_token = os.getenv("CLAUDE_SESSION_TOKEN")
    if not session_token:
        print("Error: CLAUDE_SESSION_TOKEN is not set.", file=sys.stderr)
        sys.exit(1)

    video_id = extract_video_id(options.url)
    if not video_id:
        print(f"Error: could not parse a video ID from '{options.url}'.", file=sys.stderr)
        sys.exit(1)

    cookies_path = options.cookies_path
    if cookies_path is not None and not cookies_path.exists():
        print(f"Error: cookies file not found: {cookies_path}", file=sys.stderr)
        sys.exit(1)

    client = ClaudeClient(session_token)

    print("Fetching video metadata...")
    try:
        metadata = fetch_video_metadata(options.url)
    except (RequestException, ValueError) as e:
        print(f"Error fetching video info: {e}", file=sys.stderr)
        sys.exit(1)

    print(f"Title:   {metadata.title}")
    print(f"Channel: {metadata.channel_name}")

    try:
        project_id, project_name = _pick_project(client, options.project)
    except AuthError as e:
        print(f"Auth error: {e}", file=sys.stderr)
        sys.exit(1)

    print("\nFetching transcript...")
    try:
        transcript = fetch_transcript(video_id, cookies_path=cookies_path)
    except TranscriptError as e:
        print(f"Error: {e.explanation}.", file=sys.stderr)
        sys.exit(1)

    file_name = build_doc_name(metadata.channel_name, metadata.title, metadata.upload_date)

    print(f"Uploading to '{project_name}'...")
    service = TranscriptUploadService(client)
    outcome = service.upload(project_id, transcript, file_name)
    match outcome:
        case Uploaded():
            print(f"Done. Saved as '{file_name}'.")
        case AlreadyExists():
            print(f"'{file_name}' already exists in this project — nothing uploaded.")
            sys.exit(1)
        case DeferredForAuth(step=step, error=error):
            print(f"Auth error while {step}: {error}", file=sys.stderr)
            sys.exit(1)
        case RetryPending(step=step, error=error):
            print(f"Upload failed while {step}: {error}", file=sys.stderr)
            sys.exit(1)


if __name__ == "__main__":
    main()
