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

# scripts/rehearse_deploy.sh overrides the name and the times, except the interval.
BOT="${BOT_NAME:-knowledger}"
WATCH_SECONDS="${WATCH_SECONDS:-90}"
WATCH_INTERVAL=2
# The longest that removing old images may take, and that one Docker call in it may.
CLEANUP_SECONDS="${CLEANUP_SECONDS:-300}"
CALL_SECONDS="${CALL_SECONDS:-60}"

# A new container is called $NEW until it has passed the watch, and only then becomes $BOT. So
# $BOT is always one that worked, even if this script is killed halfway.
NEW="$BOT-new"

# Whether $BOT has to be started again if this fails.
restore=no

# The SSH connection may be gone by the time this prints. In a subshell because old versions of
# bash keep the text that couldn't be printed, and add it to the next $(...).
say() {
    (echo "$*") 2>/dev/null || :
}

# Empty if there is no such container. Fails if Docker can't answer.
container_id() {
    docker ps -a --no-trunc --filter "name=^/$1\$" --format '{{.ID}}'
}

# Ends the script if Docker can't answer, so that it isn't taken for "no such container".
exists() {
    found="$(container_id "$1")" || exit 1
    [ -n "$found" ]
}

# A bot that dies and is restarted looks "running" most of the time, so its restarts count too.
stays_up() {
    watched=0
    while [ "$watched" -lt "$WATCH_SECONDS" ]; do
        sleep "$WATCH_INTERVAL"
        watched=$((watched + WATCH_INTERVAL))
        state="$(docker container inspect --format '{{.State.Status}} {{.RestartCount}}' "$1")" || return 1
        [ "$state" = "running 0" ] || return 1
    done
}

# Fails if there may still be a new bot running. Two bots at once would share the Telegram
# token and data/.
set_new_aside() {
    new_id="$(container_id "$NEW")" || return 1
    if [ -z "$new_id" ]; then
        return 0
    fi
    if docker stop -t 30 "$NEW" >/dev/null; then
        docker rm -f "$BOT-failed" >/dev/null 2>&1 || :
        if docker rename "$NEW" "$BOT-failed"; then
            say "The new container is stopped and kept: docker logs $BOT-failed"
        fi
    else
        docker rm -f "$NEW" >/dev/null || return 1
        say "The new container couldn't be stopped, so it was removed."
    fi
}

on_exit() {
    status=$?
    trap - EXIT
    set +e
    if [ "$status" -ne 0 ]; then
        if [ "$restore" = no ]; then
            say "Deploy failed. The running bot was left alone."
        else
            say "Deploy failed."
            if ! set_new_aside; then
                say "The new bot may still be running, so the previous one was NOT started. On the server:"
                say "docker rm -f $NEW && docker start $BOT"
            elif docker start "$BOT" >/dev/null && stays_up "$BOT"; then
                say "The previous bot is back and running."
            else
                say "There is no previous bot, or it did NOT stay up either. No working bot is running."
            fi
        fi
    fi
    exit "$status"
}

# One deploy at a time. The lock lasts until this script and the command it is running end.
take_lock() {
    if ! command -v flock >/dev/null; then
        say "flock isn't installed on this server."
        exit 1
    fi
    exec 9>deploy.lock
    if ! flock -n 9; then
        say "Another deploy is running."
        exit 1
    fi
}

# There is no $BOT if an earlier run was killed between the two renames in promote_new, or if
# someone stopped halfway through going back by hand.
recover_bot() {
    if exists "$BOT"; then
        return
    fi
    for name in "$BOT-replaced" "$BOT-previous"; do
        if exists "$name"; then
            docker rename "$name" "$BOT"
            return
        fi
    done
}

start_new() {
    docker run -d --name "$NEW" \
        --restart unless-stopped \
        --network=host \
        --env-file .env \
        -v "$PWD/cookies.txt:/app/cookies.txt:ro" \
        -v "$PWD/data:/app/data" \
        -v "$PWD/tls:/app/tls:ro" \
        --log-opt max-size=10m --log-opt max-file=3 \
        "$IMAGE" >/dev/null
}

# $BOT-previous is the last different image that worked. So a deploy of the same image, like
# `./deploy.sh env`, leaves it alone and doesn't keep the container it replaces.
promote_new() {
    if exists "$BOT"; then
        old_image="$(docker container inspect --format '{{.Image}}' "$BOT")"
        new_image="$(docker container inspect --format '{{.Image}}' "$NEW")"
        if [ "$old_image" = "$new_image" ]; then
            aside="$BOT-replaced"
        else
            aside="$BOT-previous"
        fi
        docker rm -f "$BOT-replaced" "$aside" >/dev/null 2>&1 || :
        docker rename "$BOT" "$aside"
    fi
    docker rename "$NEW" "$BOT"
    docker rm -f "$BOT-replaced" >/dev/null 2>&1 || :
}

# Docker for remove_old_images: a call is given up after $CALL_SECONDS, and none goes on past
# $cleanup_end. One that ignores being asked to stop is killed. It doesn't get the deploy lock,
# fd 9, so that nothing it leaves running can block the next deploy. Its errors are thrown away:
# they name images and containers, and these logs are public.
cleanup_docker() {
    now="$(date +%s)" || return 1
    left=$((cleanup_end - now))
    [ "$left" -gt 0 ] || return 1
    [ "$left" -le "$CALL_SECONDS" ] || left="$CALL_SECONDS"
    timeout -k 5 "$left" docker "$@" 2>/dev/null 9>&-
}

# Removes the images of this bot that no container uses, so that they don't fill the disk. That
# keeps the images of $BOT and $BOT-previous. An image is this bot's only if its repository is
# exactly the one in $IMAGE.
#
# In any doubt it stays. `set -e` is off in here, because the caller has a `||`, so each step
# that can fail returns. It stops after $CLEANUP_SECONDS, and a later deploy goes on with the
# rest.
remove_old_images() {
    # Without a clear tag, $repo wouldn't be the repository.
    case "$IMAGE" in
        *@*) return 1 ;;
    esac
    repo="${IMAGE%:*}"
    case "${IMAGE#"$repo"}" in
        "" | */*) return 1 ;;
    esac

    cleanup_end=$(($(date +%s) + CLEANUP_SECONDS))
    # Every container on the server, running or not, so that no image in use is removed.
    containers="$(cleanup_docker ps -aq --no-trunc)" || return 1
    # Unquoted on purpose: one argument per container.
    # shellcheck disable=SC2086
    used="$(cleanup_docker container inspect --format '{{.Name}} {{.Image}} {{.Config.Image}}' \
        $containers)" || return 1
    images="$(cleanup_docker images --no-trunc --format '{{.ID}} {{.Repository}} {{.Tag}}')" ||
        return 1

    old=
    removing=0
    keeping=0
    running_stays=no
    nl='
'
    while read -r id name tag; do
        if [ "$name" != "$repo" ] || [ "$tag" = "<none>" ]; then
            continue
        fi
        case "$nl$used$nl" in
            *" $id "* | *" $name:$tag$nl"*)
                keeping=$((keeping + 1))
                case "$nl$used" in
                    *"$nl/$BOT $id "*) running_stays=yes ;;
                esac
                ;;
            *)
                old="$old $name:$tag"
                removing=$((removing + 1))
                ;;
        esac
    done <<EOF
$images
EOF

    # The running bot's image has to be among those that stay, found by its id. If it isn't,
    # Docker is being read wrong, for example if two commands write an id differently.
    [ "$running_stays" = yes ] || return 1
    [ "$removing" -gt 0 ] || return 0
    say "Removing $removing old images of this bot, keeping $keeping."
    failed=0
    # By name, never by id or with -f, so that another name for the same image survives.
    # Unquoted on purpose: one image per word.
    for ref in $old; do
        cleanup_docker rmi "$ref" >/dev/null || failed=$((failed + 1))
    done
    [ "$failed" -eq 0 ]
}

main() {
    trap on_exit EXIT
    trap 'exit 1' INT TERM
    # Losing the connection must not stop this halfway, with no bot running.
    trap '' HUP PIPE

    cd "$HOME/knowledger-bot"
    take_lock
    docker pull "$IMAGE"
    recover_bot

    restore=yes
    # There is one already if an earlier run was killed during the watch.
    set_new_aside
    if exists "$BOT"; then
        say "Stopping the current bot..."
        docker stop -t 30 "$BOT" >/dev/null
    fi

    # The chown comes after the stop: an old container running as root would keep creating
    # files that the new one, uid 1001, can't write.
    mkdir -p data
    sudo chown -R 1001:1001 data
    start_new

    say "Watching the new bot for $WATCH_SECONDS seconds..."
    if ! stays_up "$NEW"; then
        # A running container has no exit code yet, and Docker shows 0 for it.
        say "The new bot didn't stay up: $(docker container inspect --format \
            '{{.State.Status}}, {{.RestartCount}} restarts{{if ne .State.Status "running"}}, exit code {{.State.ExitCode}}{{end}}' \
            "$NEW" 2>&1)"
        exit 1
    fi
    # From here on the new bot is the good one, so a failure must not stop it.
    restore=no
    promote_new
    say "The new bot is up."
    remove_old_images || say "Some old images weren't removed. The deploy is fine."
}

# Called on the last line, so the whole file is read before anything runs.
main
