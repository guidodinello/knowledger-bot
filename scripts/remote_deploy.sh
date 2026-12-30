#!/bin/sh
# Replaces the running bot with $IMAGE. If the new one doesn't stay up, puts the old one back
# and exits with an error.
#
# Runs on the server. deploy.yml and `./deploy.sh` both send this file over SSH, so nothing
# has to be installed there. The image carries no deployment data: .env, cookies.txt, tls/ and
# data/ live in ~/knowledger-bot and are managed with `./deploy.sh`, never through CI.
#
# The repo is public and so are its Actions logs: never print the bot's own output here, and
# always give `docker inspect` a --format, because the full output includes the secrets in .env.
set -eu

# scripts/rehearse_deploy.sh overrides these two.
BOT="${BOT_NAME:-knowledger}"
WATCH_SECONDS="${WATCH_SECONDS:-90}"
WATCH_INTERVAL=2

# The container to go back to. Empty until this script is about to stop it.
old_id=""

# The SSH connection may be gone by the time this prints. In a subshell because old versions of
# bash keep the text that couldn't be printed, and add it to the next $(...).
say() {
    (echo "$*") 2>/dev/null || :
}

container_id() {
    docker container inspect --format '{{.Id}}' "$1" 2>/dev/null || :
}

# A bot that dies and is restarted looks "running" most of the time, so its restarts count too.
stays_up() {
    watched=0
    while [ "$watched" -lt "$WATCH_SECONDS" ]; do
        sleep "$WATCH_INTERVAL"
        watched=$((watched + WATCH_INTERVAL))
        state="$(docker container inspect --format '{{.State.Status}} {{.RestartCount}}' "$BOT")" || return 1
        [ "$state" = "running 0" ] || return 1
    done
}

put_old_back() {
    failed_id="$(container_id "$BOT")"
    if [ -n "$failed_id" ] && [ "$failed_id" != "$old_id" ]; then
        docker rm -f "$BOT-failed" >/dev/null 2>&1
        docker stop -t 30 "$failed_id" >/dev/null
        docker rename "$failed_id" "$BOT-failed"
        say "The new container is stopped and kept: docker logs $BOT-failed"
    fi
    if [ "$(container_id "$BOT")" != "$old_id" ]; then
        docker rename "$old_id" "$BOT"
    fi
    if docker start "$old_id" >/dev/null && stays_up; then
        say "The previous bot is back and running."
    else
        say "The previous bot did NOT stay up either. No working bot is running."
    fi
}

on_exit() {
    status=$?
    trap - EXIT
    set +e
    if [ "$status" -ne 0 ]; then
        say "Deploy failed."
        if [ -n "$old_id" ]; then
            put_old_back
        fi
    fi
    exit "$status"
}

main() {
    trap on_exit EXIT
    trap 'exit 1' INT TERM
    # Losing the connection must not stop this halfway, with no bot running.
    trap '' HUP PIPE

    cd "$HOME/knowledger-bot"
    docker pull "$IMAGE"

    current_id="$(container_id "$BOT")"
    if [ -n "$current_id" ]; then
        docker rm -f "$BOT-previous" >/dev/null 2>&1 || :
        old_id="$current_id"
        say "Stopping the current bot..."
        docker stop -t 30 "$old_id" >/dev/null
        docker rename "$old_id" "$BOT-previous"
    else
        # Only there without a current bot if an earlier deploy was cut off.
        old_id="$(container_id "$BOT-previous")"
    fi

    # The chown comes after the stop: an old container running as root would keep creating
    # files that the new one, uid 1001, can't write.
    mkdir -p data
    sudo chown -R 1001:1001 data
    docker run -d --name "$BOT" \
        --restart unless-stopped \
        --network=host \
        --env-file .env \
        -v "$PWD/cookies.txt:/app/cookies.txt:ro" \
        -v "$PWD/data:/app/data" \
        -v "$PWD/tls:/app/tls:ro" \
        --log-opt max-size=10m --log-opt max-file=3 \
        "$IMAGE" >/dev/null

    say "Watching the new bot for $WATCH_SECONDS seconds..."
    if ! stays_up; then
        # A running container has no exit code yet, and Docker shows 0 for it.
        say "The new bot didn't stay up: $(docker container inspect --format \
            '{{.State.Status}}, {{.RestartCount}} restarts{{if ne .State.Status "running"}}, exit code {{.State.ExitCode}}{{end}}' \
            "$BOT" 2>&1)"
        exit 1
    fi
    old_id=""
    say "The new bot is up."
    # Keeps the image of the previous container: Docker never prunes one a container uses.
    docker image prune -f || :
}

# Called on the last line, so the whole file is read before anything runs.
main
