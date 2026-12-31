# knowledger

Telegram bot that saves YouTube video transcripts to Claude project knowledge bases.

**Workflow:** send a YouTube URL → tap a project button → done.

## Setup

### 1. Prerequisites

- [uv](https://docs.astral.sh/uv/)
- A Telegram bot token from [@BotFather](https://t.me/BotFather)
- Your Telegram user ID from [@userinfobot](https://t.me/userinfobot)
- A `sessionKey` cookie from claude.ai (open DevTools → Application → Cookies while logged in)

### 2. Install dependencies

```bash
uv sync
```

### 3. Configure environment

```bash
cp .env.example .env
```

Edit `.env`:

```
TELEGRAM_BOT_TOKEN=your-token-from-botfather
CLAUDE_SESSION_TOKEN=sk-ant-sid01-...
ALLOWED_USER_IDS=your-telegram-user-id
```

### 4. Run

```bash
uv run python main.py
```

Send the bot a YouTube URL. It will show your Claude projects as buttons — tap one to save the transcript.

## Commands

| Command | Description |
|---|---|
| `/start` | Welcome message |
| `/help` | Show help |
| `/inqueue` | Show queued/pending uploads and the last problem of each; 🛑 marks the ones worth a look |
| `/drop` | Stop trying to save a waiting video — pick it from a list; it says what is lost and asks first |
| `/subscribed` | List the channels watched for auto-upload |
| `/subscribe <link>` | Watch a channel — send a link to any of its videos (or its `@handle`), then pick a project |
| `/unsubscribe` | Stop watching a channel — pick it from a list; videos already detected still upload |
| `/refresh` | Reload Claude project list, retry everything that is waiting and check the watched channels right away |
| `/version` | Show the running build (commit SHA and date) and the latest features and fixes |

## Token management

The Claude session token is a `sessionKey` cookie from claude.ai. Logging out of the browser session it came from invalidates it (e.g. when switching accounts). Update it without restarting via the HTTP endpoint: set `TOKEN_SERVER_PORT` and `TOKEN_UPDATE_SECRET` to enable a `POST /update-token` endpoint. Intended for automated flows like the [Chrome extension](docs/features/chrome-extension-spec.md), which updates the token silently whenever you log back into your personal Claude account on desktop.

```bash
curl -X POST http://localhost:8080/update-token \
  -H 'Content-Type: application/json' \
  -d '{"token": "sk-ant-sid01-...", "secret": "your-secret"}'
```

While the token is dead, the background checks (watched channels, blocked transcripts and the retry queue) say so once and fetch no transcripts, because they couldn't save them. A link sent in chat still gets its transcript, which is queued, and each answer says that it's waiting on a valid token. Everything that was waiting is retried right after a successful token update, with no command.

**A posted token is only adopted when the bot's current one has stopped working.** The endpoint probes the live token first and answers `{"outcome": "ignored", "reason": "current token still valid"}` if it's still good, leaving it untouched; a token that is taken up answers `{"outcome": "adopted"}`. Add `"force": true` to replace a working token deliberately. If the current token can't be verified at all (Claude unreachable, or Cloudflare blocking the request), the endpoint fails closed with `503` rather than risk replacing a token that may be fine.

That check exists so the bot can hold a session of its own instead of borrowing the browser's — see [dedicated bot session](docs/features/dedicated-bot-session.md). Log into claude.ai once in an incognito window, give the bot that `sessionKey`, and close the window without logging out: your day-to-day account switching stops affecting the bot, and the extension becomes a fallback that only fires when the bot's token is genuinely dead. Claude has never been seen renewing that cookie, so expect the dedicated session to have a fixed lifetime; when it ends, the extension's next post replaces it.

### Environment variables

| Variable | Required | Description |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | Yes | Token from @BotFather |
| `CLAUDE_SESSION_TOKEN` | Yes | Initial `sessionKey` cookie from claude.ai |
| `ALLOWED_USER_IDS` | Yes | Comma-separated Telegram user IDs |
| `PROJECT_WHITELIST` | No | Comma-separated project names to show (shows all if unset) |
| `TOKEN_SERVER_PORT` | No | Port for the HTTP token update endpoint (disabled if unset) |
| `TOKEN_UPDATE_SECRET` | If `TOKEN_SERVER_PORT` is set | Shared secret to protect the HTTP endpoint |
| `TOKEN_SERVER_TLS_CERT`, `TOKEN_SERVER_TLS_KEY` | No (set both or neither) | Certificate and key paths; when set, the endpoint serves HTTPS. Without them it is plain HTTP, which sends the secret and session token in clear text |
| `CORS_ALLOWED_ORIGIN` | No | Allowed CORS origin for the HTTP endpoint (e.g. `chrome-extension://<id>`); defaults to `*` |
| `PERSONAL_ORG_ID` | No | Claude org UUID; if set, the HTTP endpoint rejects tokens from other accounts (prevents work-account tokens from being accepted) |
| `AUTO_TRANSCRIPT_PROJECT` | No | Claude project name for new videos of watched channels (disabled if unset) |
| `POLL_INTERVAL_SECONDS` | No | How often watched channels are checked and queued uploads retried; defaults to `3600` |
| `WEEKLY_RECAP_ENABLED` | No | `true` sends a weekly message with what was saved in the last 7 days; off by default |
| `WEEKLY_RECAP_DAY`, `WEEKLY_RECAP_HOUR` | No | When the recap is sent, in UTC: `MON` to `SUN`, and `0` to `23`; defaults to `FRI` at `18` |
| `YOUTUBE_PROXY_URL` | No | Proxy for YouTube requests, for servers whose IP YouTube blocks |
| `YOUTUBE_COOKIES_PATH` | No | Netscape-format cookies file for transcript requests |
| `DATA_DIR` | No | Folder for the state files and logs; defaults to the current folder. The Docker image sets `/app/data` |
| `LOG_LEVEL` | No | `DEBUG`, `INFO` (default), `WARNING`, `ERROR` or `CRITICAL` |
| `LOG_FILE` | No | Log file; defaults to `logs/knowledger.log` under `DATA_DIR` |
| `GIT_SHA`, `GIT_COMMIT_DATE` | No | Set by the image build and shown by `/version`; don't set them |

To find your `PERSONAL_ORG_ID`: while logged into your personal claude.ai account, visit `https://claude.ai/api/organizations` — grab the `uuid` from the entry with `"claude_pro"` in its `capabilities`.

## Notes

- The project list is cached at startup; use `/refresh` to pick up new projects without restarting.
- The auto-upload watch list (`channels.json` under `DATA_DIR`) is re-read on every poll, so `/subscribe` — or an edit by hand — takes effect within one `POLL_INTERVAL_SECONDS` without a restart. A newly watched channel is baseline-seeded: its existing videos are marked as seen, so only what it posts from then on gets uploaded.
- A row of `channels.json` that can't be used (a missing or unknown field, or a value that isn't text) never stops the bot. While it runs, it refuses the edit, keeps the list it had and tells you which row is wrong. If it starts with a bad row, it watches the other channels, and the videos already waiting from the one left out stay queued. Either way, `/subscribe`, `/unsubscribe` and `/subscribed` don't work until the row is fixed. A file that isn't a valid JSON list does stop the bot at startup.
- What can't be saved yet is retried at every check. After the time in the table, the bot sends one message with the reason, and a restart doesn't repeat it. If the problem ends and comes back, a video already named for that reason isn't named again, unless its transcript could be read in between and the reason is about getting it. A replacement that isn't finished is named again if what's left to do changes. Broken settings, a feed or a dead token are reported each time:

  | What is failing | Message | Given up on |
  |---|---|---|
  | No captions, or the video no longer exists | when it gives up | 3 days after YouTube first says so |
  | YouTube won't play it (private, removed, or a stream that hasn't started) | after 3 days | after 14 days |
  | YouTube blocks the requests or doesn't answer | after 2 days | never |
  | Something blocks the way to claude.ai | 2 days after the first time it kept the video from being saved, if it happens again | never |
  | The upload to claude.ai fails | 24 hours after the video's first failed upload, if it fails again | never |
  | claude.ai accepted an overwrite's new copy, and the bot can't find it in the project or can't delete the old one | 6 hours after the video's first failed attempt, if it fails again | never |
  | The project is gone or refused, broken settings, or an unexpected error | at once | never |
  | A watched channel's feed can't be read | after 24 hours | never |

- A link sent in chat gets its answer right away. If the video has no captions and was published in the last 3 days, or its date isn't known, it's retried like the ones from watched channels. An older one isn't.
- One failing video never stops the others. The times above are counted from the dates in the state files and from `reported.json`, also under `DATA_DIR`, which holds what was already said. At most, deleting it repeats a message, makes a video without captions wait 3 more days, or skips the videos that a new channel published before its feed could first be read.
- Failed uploads (e.g. due to an expired token) are queued and retried when the bot starts, every `POLL_INTERVAL_SECONDS`, and right after a successful token update or `/refresh`. An overwrite uploads the new copy, checks that it's in the project, and only then deletes the old one, so the project always has a copy. If the bot stops halfway, it finishes when it starts again. If claude.ai refuses the upload because the project is full, delete the old copy in claude.ai and the bot saves the new one by itself.

### Upgrading to the durable queue (breaking change)

The upload queue's on-disk format (`petition_queue.json` under `DATA_DIR`) changed from a
plain JSON array to a versioned object with per-entry claim state, to make queue draining
crash-safe and immune to double-uploads. **There is no automatic migration.** If the file
exists in the old array format, the new version will fail to start (a clear, path-specific
error) rather than silently discarding it.

Before deploying this version, drain the queue to empty on the version currently running —
repeat `/refresh` from Telegram (or wait for a token-update-triggered drain) until it
reports nothing left to upload, then confirm on the host:

```bash
cat "$DATA_DIR/petition_queue.json"   # safe to deploy once this is missing or an empty array
```

If the file doesn't exist, or is already `[]`, there is nothing to convert and you can
deploy normally.
