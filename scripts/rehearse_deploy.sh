#!/usr/bin/env bash
# Runs the deploy script against tiny local images: one that stays up, one that exits at once,
# one that exits after 3 seconds, and `docker run` failures. Needs only Docker.
#
#   DOCKER_CONTEXT=desktop-linux scripts/rehearse_deploy.sh [script to rehearse]
#
# Every container and image it creates has a name of its own and is removed at the end, also
# after a failure. They can't use --rm: Docker refuses it together with --restart, and
# restarts are part of what the deploy looks at.
set -euo pipefail

script="$(realpath "${1:-"$(dirname "$0")/remote_deploy.sh"}")"
run="rehearsal-$$"
work="$(mktemp -d)"

cleanup() {
    local ids
    # A scenario still running could create a container after this looked for them.
    wait || true
    ids="$(docker ps -aq --filter "name=^/$run-")"
    # Unquoted on purpose: one argument per container id.
    # shellcheck disable=SC2086
    [[ -z "$ids" ]] || docker rm -f $ids >/dev/null || true
    docker rmi -f "$run:up" "$run:exits" "$run:exits-later" "$run:no-command" \
        >/dev/null 2>&1 || true
    rm -rf "$work"
}
trap cleanup EXIT
trap 'exit 1' INT TERM

build_image() {
    local tag="$1" command="$2"
    docker build -q -t "$run:$tag" - >/dev/null <<DOCKERFILE
FROM busybox:1.37
CMD $command
DOCKERFILE
}

# The deploy runs the real docker, except for what would reach outside this rehearsal: a pull
# from the registry, and a prune of every unused image on this machine.
write_stand_ins() {
    local docker_path
    docker_path="$(command -v docker)"
    mkdir -p "$work/bin"
    cat >"$work/bin/docker" <<STUB
#!/bin/sh
case "\$1 \$2" in
    "pull "*) exit "\${FAIL_PULL:-0}" ;;
    "image prune") exit 0 ;;
esac
exec "$docker_path" "\$@"
STUB
    cat >"$work/bin/sudo" <<STUB
#!/bin/sh
exit "\${FAIL_SUDO:-0}"
STUB
    chmod +x "$work/bin/docker" "$work/bin/sudo"
}

# --- Helpers. $bot, $home, $old_id, $status and $failures belong to the running scenario. ---

# Sends the script through stdin, as deploy.sh does.
run_script() {
    local tag="$1"
    shift
    env "$@" \
        PATH="$work/bin:$PATH" HOME="$home" DOCKER_CONFIG="${DOCKER_CONFIG:-$HOME/.docker}" \
        IMAGE="$run:$tag" BOT_NAME="$bot" WATCH_SECONDS=8 \
        sh -s <"$script" 2>&1
}

# Leaves the script's exit code in $status.
deploy() {
    status=0
    run_script "$@" >"$home/output" || status=$?
}

inspect() {
    local found
    found="$(docker container inspect --format "$1" "$2" 2>/dev/null)" || found="none"
    echo "$found"
}

clean_stops() {
    docker logs "$old_id" 2>&1 | grep -c 'clean stop' || true
}

check() {
    local what="$1" expected="$2" actual="$3"
    if [[ "$actual" == "$expected" ]]; then
        echo "  ok    $what"
    else
        echo "  FAIL  $what: expected '$expected', got '$actual'"
        sed 's/^/        | /' "$home/output"
        failures=$((failures + 1))
    fi
}

check_deploy_passes() {
    check "the deploy passes" 0 "$status"
    check "a bot is running" "running" "$(inspect '{{.State.Status}}' "$bot")"
}

check_deploy_fails() {
    check "the deploy fails" "yes" "$([[ "$status" -ne 0 ]] && echo yes || echo no)"
}

check_old_is_back() {
    check_deploy_fails
    check "the old bot is running again" "$old_id running" \
        "$(inspect '{{.Id}} {{.State.Status}}' "$bot")"
    check "the old bot was stopped cleanly" 1 "$(clean_stops)"
}

check_bad_image() {
    local tag="$1"
    deploy "$tag"
    check_old_is_back
    check "the failed one is kept, stopped" "$run:$tag exited" \
        "$(inspect '{{.Config.Image}} {{.State.Status}}' "$bot-failed")"
    check "the bot's own output isn't printed" 0 "$(grep -c bot-output "$home/output" || true)"
    deploy up
    check_deploy_passes
}

# --- Scenarios. Each one starts with a good image deployed and running. ---

good_image() {
    check "the first install passes" 0 "$status"
    deploy up
    check_deploy_passes
    check "the old bot is kept, stopped" "$old_id exited" \
        "$(inspect '{{.Id}} {{.State.Status}}' "$bot-previous")"
    check "the old bot was stopped cleanly" 1 "$(clean_stops)"
}

image_that_exits_at_once() {
    check_bad_image exits
}

image_that_exits_after_3_seconds() {
    check_bad_image exits-later
}

docker_run_leaves_a_dead_container() {
    deploy no-command
    check_old_is_back
}

docker_run_leaves_no_container() {
    rm "$home/knowledger-bot/.env"
    deploy up
    check_old_is_back
}

chown_fails() {
    deploy up FAIL_SUDO=1
    check_old_is_back
}

pull_fails() {
    deploy up FAIL_PULL=1
    check_deploy_fails
    check "the old bot is still running" "$old_id running" \
        "$(inspect '{{.Id}} {{.State.Status}}' "$bot")"
    check "the old bot was never stopped" 0 "$(clean_stops)"
}

earlier_deploy_was_cut_off() {
    docker stop "$bot" >/dev/null
    docker rename "$bot" "$bot-previous"
    deploy exits
    check_old_is_back
}

# Nobody reads the script's output after its first line, "Stopping the current bot...".
connection_is_lost() {
    run_script exits | head -n 1 >/dev/null || true
    check "the old bot is running again" "$old_id running" \
        "$(inspect '{{.Id}} {{.State.Status}}' "$bot")"
    run_script up | head -n 1 >/dev/null || true
    check "a good image still replaces it" "$old_id exited, running" \
        "$(inspect '{{.Id}} {{.State.Status}}' "$bot-previous"), $(inspect '{{.State.Status}}' "$bot")"
}

bad_first_install() {
    docker rm -f "$bot" >/dev/null
    deploy exits
    check_deploy_fails
}

run_scenario() {
    local scenario="$1" failures=0 status=0 bot home old_id
    bot="$run-$scenario"
    home="$work/$scenario"
    mkdir -p "$home/knowledger-bot/tls" "$home/knowledger-bot/data"
    touch "$home/knowledger-bot/cookies.txt" "$home/knowledger-bot/.env"
    deploy up
    old_id="$(inspect '{{.Id}}' "$bot")"
    "$scenario"
    [[ "$failures" -eq 0 ]]
}

main() {
    write_stand_ins
    build_image up "trap 'echo clean stop; exit 0' TERM; while :; do sleep 1; done"
    build_image exits "echo bot-output; exit 1"
    build_image exits-later "sleep 3; exit 1"
    build_image no-command '["/does-not-exist"]'

    local scenarios=(
        good_image
        image_that_exits_at_once
        image_that_exits_after_3_seconds
        docker_run_leaves_a_dead_container
        docker_run_leaves_no_container
        chown_fails
        pull_fails
        earlier_deploy_was_cut_off
        connection_is_lost
        bad_first_install
    )
    # At the same time, because most of each one is waiting.
    local scenario pids=() failed=0 i
    for scenario in "${scenarios[@]}"; do
        run_scenario "$scenario" >"$work/$scenario.log" 2>&1 &
        pids+=("$!")
    done
    for i in "${!scenarios[@]}"; do
        wait "${pids[i]}" || failed=$((failed + 1))
        echo "${scenarios[i]//_/ }"
        cat "$work/${scenarios[i]}.log"
    done

    if [[ "$failed" -gt 0 ]]; then
        echo "$failed scenarios failed"
        exit 1
    fi
    echo "All scenarios passed"
}

main
