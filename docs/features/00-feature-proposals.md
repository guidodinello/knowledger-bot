# Feature Proposals

**Status legend:** ⬜ Proposed (unclaimed) · ✅ Implemented

## Implemented

| Feature | Summary | Done in |
|---------|---------|---------|
| [Chrome extension: automatic token updater](chrome-extension-spec.md) | WXT/TypeScript extension that POSTs the new `sessionKey` to the bot whenever the user logs into claude.ai | #7, #55 |
| [Duplicate detection before upload](duplicate-detection.md) | Checks for an existing doc with the same filename before uploading; prompts Skip or Overwrite | #3, #69 |
| [Persistent upload queue on token failure](persistent-upload-queue.md) | On `AuthError`, serializes the already-fetched transcript to a JSON queue; `/refresh` drains and retries it | #4, replaced in #36 |
| [Auto-transcript on new upload](auto-transcript-on-upload.md) | In-process poller watches channel RSS feeds; 24h after a new video it fetches the transcript and uploads it to a designated project automatically | #27 |
| [Persist poller/queue state across restarts](persist-poller-state-volume.md) | Mounts a persistent data directory so `poller_state.json` and `petition_queue.json` survive container restarts instead of resetting | #29, #30 |
| [Redesign `/inqueue` output for readability](inqueue-redesign.md) | Human section labels + emoji, counts in headers, absolute timestamps, per-section cap with a `+N more` trailer, and empty-section collapse. Ended up covering three sections (retry queue, poller pending, and blocked transcripts — the last one added after the spec was written), not the two in the original mockup. | #48 |
| [Instagram Reel support](instagram-reel-support.md) | Extends `scripts/transcribe.py` (offline, manual) to download Instagram Reels via yt-dlp cookies auth and transcribe them (with CrisperWhisper since #129), with a configurable `--language` flag replacing the old Spanish hardcode | #32, #129 |
| [Weekly upload recap](weekly-recap.md) | Friday summary of what was uploaded that week, per project, backed by a new append-only `upload_history.json` | #49 |
| [Per-channel Claude project + baseline seeding](per-channel-project-and-baseline-seed.md) | Lets each watched YouTube channel target its own Claude project (investments vs. exercise, etc.) instead of one global project, and seeds new channels without flooding their back-catalogue | #50 |
| [`/version` command](version-command.md) | Reports the git SHA and commit date of the running build, baked in at image build time, so production's actual version is visible from Telegram | #53 |
| [Dedicated bot session](dedicated-bot-session.md) | Decouples the bot's auth from the browser's login state: stops `/update-token` from overwriting a token that still works | #55 |
| [Message hierarchy pass](message-hierarchy-pass.md) | Readability pass over the five most-read messages: a tappable commit SHA in `/version`, bulleted `/help`, blockquoted sections in `/inqueue`, the auto-save notification naming its project instead of echoing a uuid, and `/subscribed` grouped by project with linked channel names | #68 |
| [`/subscribed` and `/subscribe` commands](subscribe-commands.md) | Lists the watched channels and adds new ones from a link to any of their videos, with a project picker — and makes the poller re-read `channels.json` every tick so a new channel is watched without a restart | #57 |
| [Watch list out of git](channels-json-out-of-git.md) | Keeps `channels.json` in the data folder instead of the repo, so a redeploy no longer wipes `/subscribe` edits | #66 |
| [Python code standards plan](python-code-standards-implementation-plan.md) | The findings of the July standards audit. Fetching inside the upload service is #142; the token-update service and forced disk writes were dropped (#136) | #36, #37, #146, #172 |

## Proposed

None.
