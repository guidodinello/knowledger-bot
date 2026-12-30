#!/usr/bin/env bash
set -euo pipefail

# shellcheck source=/dev/null
[[ -f deploy.env ]] && source deploy.env

HOST="${DEPLOY_HOST:?set DEPLOY_HOST in deploy.env}"
SSH_KEY="${DEPLOY_SSH_KEY:-$HOME/.ssh/oracle}"
REMOTE_DIR=knowledger-bot
SSH="ssh -i $SSH_KEY $HOST"

# Must match the image deploy.yml builds and pushes. A bare local tag here is what let
# `docker run knowledger` silently resurrect a stale locally-built image after a CI deploy.
IMAGE_OWNER="$(git remote get-url origin | sed -E 's#^(https://github\.com/|git@github\.com:)([^/]+)/.*$#\2#')"
IMAGE_REPO="ghcr.io/$IMAGE_OWNER/knowledger"

usage() {
    echo "Usage: $0 <command>"
    echo "  env      — sync .env.oracle to server and restart container (same image)"
    echo "  cookies  — sync cookies.txt to server and restart container (same image)"
    echo "  channels — seed server's data/channels.json (refuses if it already exists; no restart)"
    echo "  update   — deploy the image CI built for origin/main"
    echo "  logs     — follow the running container's logs"
    echo "  history  — print the end of the log file, which survives deploys"
    echo "  restart  — restart container"
    echo "  inspect  — print the retry queue, channel/video poller state, and watch list"
}

sync_env() {
    rsync -e "ssh -i $SSH_KEY" .env.oracle "$HOST:$REMOTE_DIR/.env"
}

sync_cookies() {
    rsync -e "ssh -i $SSH_KEY" cookies.txt "$HOST:$REMOTE_DIR/cookies.txt"
}

# Seeds the host watch list. Deliberately *not* a general sync: unlike cookies.txt (mounted
# :ro and never rewritten), data/channels.json is runtime-mutated state — /subscribe appends
# to it and the poller backfills channel_id — so the host copy is the authority. Overwriting
# it from a stale local file would silently drop live subscriptions and resolved ids.
# Read the host copy with `./deploy.sh inspect`.
sync_channels() {
    if [[ ! -f channels.json ]]; then
        echo "error: no local channels.json — start from the schema:" >&2
        echo "         cp channels.example.json channels.json" >&2
        exit 1
    fi
    # Before the existence test and the rsync, and before `recreate`'s own mkdir: on a host
    # that has never been provisioned there is no data/ for either to work in.
    $SSH "mkdir -p $REMOTE_DIR/data"
    if $SSH "test -e $REMOTE_DIR/data/channels.json"; then
        echo "error: $HOST:$REMOTE_DIR/data/channels.json already exists." >&2
        echo "       It is the authority — /subscribe and the channel_id backfill write it." >&2
        echo "       Read it with './deploy.sh inspect'; remove it on the host to re-seed." >&2
        exit 1
    fi
    rsync -e "ssh -i $SSH_KEY" channels.json "$HOST:$REMOTE_DIR/data/channels.json"
}

_print_remote_json() {
    local label="$1" remote_path="$2" content
    echo "--- $label ---"
    content="$($SSH "cat $remote_path 2>/dev/null" || true)"
    if [[ -z "$content" ]]; then
        echo "(empty — no file)"
    else
        echo "$content" | python3 -m json.tool
    fi
}

inspect() {
    _print_remote_json "petition_queue.json (retry/upload queue)" "$REMOTE_DIR/data/petition_queue.json"
    echo
    _print_remote_json "poller_state.json (seen + pending videos)" "$REMOTE_DIR/data/poller_state.json"
    echo
    _print_remote_json "channels.json (watch list)" "$REMOTE_DIR/data/channels.json"
}

# The image `recreate` should run. `env`/`cookies`/`channels`/`restart` are config syncs,
# not deploys: they must put back exactly the image that was already running, never pick a
# different one. So the running container is the source of truth, and the origin/main tag is
# only the fallback for when nothing is running (first provision, or after a crash+prune).
resolve_image() {
    local running
    running="$($SSH "docker inspect knowledger --format '{{.Config.Image}}'" || true)"
    if [[ -n "$running" && "$running" == "$IMAGE_REPO":* ]]; then
        echo "$running"
        return
    fi
    # A bare `knowledger` tag lands here too: it is the stale-local-build case, and pinning
    # to origin/main is the recovery, not something to preserve.
    git fetch origin --quiet
    echo "$IMAGE_REPO:$(git rev-parse --short origin/main)"
}

# recreate [image] — with no argument, keeps whatever is already running (config syncs).
# `update` passes the origin/main tag explicitly, because upgrading is its whole job.
recreate() {
    local image="${1:-$(resolve_image)}"
    echo "Image: $image"

    # Fails, and puts the previous bot back, if the new one doesn't stay up.
    $SSH "IMAGE=$image sh -s" < scripts/remote_deploy.sh
}

case "${1:-}" in
    env)
        echo "Syncing .env.oracle..."
        sync_env
        echo "Recreating container..."
        recreate
        $SSH "docker logs --tail 20 knowledger"
        ;;
    cookies)
        echo "Syncing cookies.txt..."
        sync_cookies
        echo "Recreating container..."
        recreate
        $SSH "docker logs --tail 20 knowledger"
        ;;
    channels)
        # No recreate: sync_channels() re-reads the watch list every tick (poller.py), so the
        # seed takes effect within one POLL_INTERVAL_SECONDS on its own. Restarting bought
        # nothing and cost a container bounce.
        echo "Seeding data/channels.json..."
        sync_channels
        echo "Seeded. The poller picks it up on its next tick — no restart needed."
        ;;
    update)
        # Deploys the image CI already built for origin/main rather than building a second,
        # divergent one on the VPS. The old local `docker build -t knowledger .` is exactly
        # what recreate used to resurrect after a CI deploy.
        echo "Deploying origin/main..."
        git fetch origin --quiet
        recreate "$IMAGE_REPO:$(git rev-parse --short origin/main)"
        $SSH "docker logs --tail 20 knowledger"
        ;;
    logs)
        $SSH "docker logs -f knowledger"
        ;;
    history)
        # The value stays on the server: nothing from .env is printed.
        if $SSH "grep -Eq '^[[:space:]]*LOG_FILE=.' $REMOTE_DIR/.env"; then
            echo "error: the server's .env sets LOG_FILE, so the log is there and not in data/logs." >&2
            exit 1
        fi
        $SSH "tail -n 200 $REMOTE_DIR/data/logs/knowledger.log"
        ;;
    restart)
        recreate
        $SSH "docker logs --tail 20 knowledger"
        ;;
    inspect)
        inspect
        ;;
    *)
        usage
        exit 1
        ;;
esac
