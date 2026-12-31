#!/usr/bin/env bash
# Runs the deploy script against tiny local images: two that stay up, one that exits at once,
# one that exits after 3 seconds, and `docker run` failures. Needs only Docker.
#
#   DOCKER_CONTEXT=desktop-linux scripts/rehearse_deploy.sh [script to rehearse]
#
# Every container and image it creates has a name of its own and is removed at the end, also
# after a failure. It never removes anyone else's: the images it builds carry a label of their
# own, and the stand-in for docker refuses to let the deploy remove any other image.
# The containers can't use --rm: Docker refuses it together with --restart, and
# restarts are part of what the deploy looks at.
set -euo pipefail

script="$(realpath "${1:-"$(dirname "$0")/remote_deploy.sh"}")"
run="rehearsal-$$"
label="knowledger-rehearsal=$run"
work="$(mktemp -d)"

cleanup() {
    local ids
    # A scenario still running could create a container after this looked for them.
    wait || true
    ids="$(docker ps -aq --filter "name=^/$run-")"
    # Unquoted on purpose: one argument per container id.
    # shellcheck disable=SC2086
    [[ -z "$ids" ]] || docker rm -f $ids >/dev/null || true
    ids="$(docker images -aq --filter "label=$label" | sort -u)"
    # shellcheck disable=SC2086
    [[ -z "$ids" ]] || docker rmi -f $ids >/dev/null 2>&1 || true
    rm -rf "$work"
}
trap cleanup EXIT
trap 'exit 1' INT TERM

build_image() {
    local tag="$1" command="$2"
    docker build -q -t "$run:$tag" - >/dev/null <<DOCKERFILE
FROM busybox:1.37
LABEL $label
CMD $command
DOCKERFILE
}

# An image built on one of the shared ones, with a label that gives it an id of its own.
build_variant() {
    local from="$1" name="$2"
    printf 'FROM %s\nLABEL fixture=%s\n' "$run:$from" "$name" | docker build -q -t "$name" - >/dev/null
}

# The deploy runs the real docker, except for what would reach outside this rehearsal: a pull
# from the registry, and removing images that aren't the scenario's own.
write_stand_ins() {
    local docker_path
    docker_path="$(command -v docker)"
    mkdir -p "$work/bin"
    cat >"$work/bin/docker" <<STUB
#!/bin/sh
# Runs the real docker \$1 seconds late, with \$2 for what being asked to stop does. In one
# process, as the docker command is, so that killing it leaves nothing behind.
late() {
    seconds="\$1" on_term="\$2"
    shift 2
    exec perl -e '\$SIG{TERM} = shift; sleep shift; exec @ARGV' \
        "\$on_term" "\$seconds" "$docker_path" "\$@"
}
case "\$1 \$2" in
    "pull "*)
        [ -z "\${FAIL_PULL:-}" ] || exit 1
        # As a registry would: each scenario has a repository and images of its own, so that
        # one scenario's cleanup can't remove what another still needs.
        "$docker_path" image inspect "\$2" >/dev/null 2>&1 && exit 0
        printf 'FROM %s\\nLABEL scenario=%s\\n' "$run:\${2##*:}" "\$BOT_NAME" |
            "$docker_path" build -q -t "\$2" - >/dev/null
        exit
        ;;
    *" prune")
        # This runs against a real Docker, so it never prunes, and the scenario fails.
        echo "\$*" >>"\$HOME/outside"
        exit 0
        ;;
    "rmi "* | "image rm" | "image remove")
        # The same for removing an image that isn't this scenario's own, or forcing it.
        for arg; do
            case "\$arg" in
                rmi | image | rm | remove | "\$BOT_NAME":*) ;;
                *)
                    echo "\$*" >>"\$HOME/outside"
                    exit 1
                    ;;
            esac
        done
        [ "\${FAIL_CLEANUP:-}" != remove ] || exit 1
        # A helper that stays behind after the call, holding whatever it was given.
        [ -z "\${LEAVE_CHILD:-}" ] || sleep 30 >/dev/null 2>&1 &
        [ "\${HANG_CLEANUP:-}" != remove ] || late 60 IGNORE "\$@"
        [ -z "\${SLOW_REMOVE:-}" ] || late "\$SLOW_REMOVE" DEFAULT "\$@"
        ;;
    "ps -aq")
        [ "\${FAIL_CLEANUP:-}" != list ] || exit 1
        [ "\${HANG_CLEANUP:-}" != list ] || late 60 IGNORE "\$@"
        ;;
    "images "*)
        [ "\${HANG_CLEANUP:-}" != images ] || late 60 IGNORE "\$@"
        case "\${FAIL_CLEANUP:-}" in
            images) exit 1 ;;
            # As if the two commands didn't write image ids the same way.
            ids)
                "$docker_path" "\$@" | sed 's/sha256:/other:/'
                exit
                ;;
        esac
        ;;
    "container inspect" | "ps -a")
        case "\$*" in
            *.Config.Image*)
                [ "\${FAIL_CLEANUP:-}" != inspect ] || exit 1
                [ "\${HANG_CLEANUP:-}" != inspect ] || late 60 IGNORE "\$@"
                ;;
        esac
        # The first time the script looks for a container, as if Docker had a hiccup.
        if [ -n "\${FAIL_FIRST_LOOKUP:-}" ] && mkdir "\$HOME/failed-lookup" 2>/dev/null; then
            echo "docker failed" >&2
            exit 1
        fi
        ;;
esac
for last; do :; done
case "\$1 \$last" in
    "stop "*-new) [ -z "\${FAIL_STOP_NEW:-}" ] || exit 1 ;;
    "rm "*-new) [ -z "\${FAIL_REMOVE_NEW:-}" ] || exit 1 ;;
esac
exec "$docker_path" "\$@"
STUB
    cat >"$work/bin/sudo" <<STUB
#!/bin/sh
exit "\${FAIL_SUDO:-0}"
STUB
    chmod +x "$work/bin/docker" "$work/bin/sudo"

    # Only what a server without flock would still have, as far as the script should get.
    mkdir -p "$work/bin-without-flock"
    ln -s "$work/bin/docker" "$(command -v sh)" "$work/bin-without-flock/"

    # macOS has no flock command, but it has the same kind of lock.
    if ! command -v flock >/dev/null; then
        cat >"$work/bin/flock" <<'STUB'
#!/bin/sh
# flock -n <file descriptor>
exec perl -e 'open(my $f, ">&=", $ARGV[1]) or exit 2; exit(flock($f, 2 | 4) ? 0 : 1)' -- "$@"
STUB
        chmod +x "$work/bin/flock"
    fi
}

# --- Helpers. $bot, $home, $old_id, $status and $failures belong to the running scenario. ---

# Sends the script through stdin, as deploy.sh does.
run_script() {
    local tag="$1"
    shift
    env PATH="$work/bin:$PATH" "$@" \
        HOME="$home" DOCKER_CONFIG="${DOCKER_CONFIG:-$HOME/.docker}" \
        IMAGE="$bot:$tag" BOT_NAME="$bot" WATCH_SECONDS=8 \
        sh -s <"$script" 2>&1
}

# Leaves the script's exit code in $status.
deploy() {
    status=0
    run_script "$@" >"$home/output" || status=$?
}

# Starts a deploy, and returns once it is watching the new bot. Leaves its process in $pid.
start_deploy() {
    run_script "$@" >"$home/background-output" &
    pid=$!
    until grep -q "Watching" "$home/background-output"; do sleep 0.2; done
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

check_old_was_left_alone() {
    check_deploy_fails
    check "the old bot is still running" "$old_id running" \
        "$(inspect '{{.Id}} {{.State.Status}}' "$bot")"
    check "the old bot was never stopped" 0 "$(clean_stops)"
}

check_previous_is_old() {
    check "the previous bot is still the old one" "$old_id exited" \
        "$(inspect '{{.Id}} {{.State.Status}}' "$bot-previous")"
}

# The tags in this scenario's repository, e.g. "other third".
tags() {
    docker images --format '{{.Tag}}' "$bot" | sort | tr '\n' ' ' | sed 's/ $//'
}

has_image() {
    docker image inspect "$1" >/dev/null 2>&1 && echo yes || echo no
}

said() {
    grep -c "$1" "$home/output" || true
}

check_bad_image() {
    local tag="$1"
    deploy "$tag"
    check_old_is_back
    check "the failed one is kept, stopped" "$bot:$tag exited" \
        "$(inspect '{{.Config.Image}} {{.State.Status}}' "$bot-failed")"
    check "the bot's own output isn't printed" 0 "$(grep -c bot-output "$home/output" || true)"
    deploy up
    check_deploy_passes
}

# --- Scenarios. Each one starts with a good image deployed and running. ---

good_image() {
    check "the first install passes" 0 "$status"
    deploy other
    check_deploy_passes
    check_previous_is_old
    check "the old bot was stopped cleanly" 1 "$(clean_stops)"
}

# What `./deploy.sh env`, `cookies` and `restart` do.
same_image_keeps_the_previous_bot() {
    deploy other
    deploy other
    check_deploy_passes
    check_previous_is_old
    check "no other container is left" 2 "$(docker ps -aq --filter "name=^/$bot" | wc -l | tr -d ' ')"

    local current_id
    current_id="$(inspect '{{.Id}}' "$bot")"
    echo "BREAK=1" >"$home/knowledger-bot/.env"
    deploy other
    check_deploy_fails
    check "the bot from before is running again" "$current_id running" \
        "$(inspect '{{.Id}} {{.State.Status}}' "$bot")"
    check_previous_is_old
}

# The commands in docs/hosting/oracle-migration.md, and then the next deploys.
going_back_by_hand() {
    deploy other
    docker rm -f "$bot-failed" >/dev/null 2>&1 || true
    docker stop -t 30 "$bot" >/dev/null && docker rename "$bot" "$bot-failed"
    docker rename "$bot-previous" "$bot" && docker start "$bot" >/dev/null
    check "the old bot is running again" "$old_id running" \
        "$(inspect '{{.Id}} {{.State.Status}}' "$bot")"
    deploy exits
    check_deploy_fails
    check "the old bot is running again" "$old_id running" \
        "$(inspect '{{.Id}} {{.State.Status}}' "$bot")"
    deploy other
    check_deploy_passes
    check_previous_is_old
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
    check "the failed one is kept" "$bot:no-command" "$(inspect '{{.Config.Image}}' "$bot-failed")"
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
    check_old_was_left_alone
}

docker_fails_once() {
    deploy other
    old_id="$(inspect '{{.Id}}' "$bot")"
    deploy up FAIL_FIRST_LOOKUP=1
    check_old_was_left_alone
}

new_bot_cannot_be_stopped() {
    deploy exits-later FAIL_STOP_NEW=1
    check_old_is_back
    check "the new one was removed" "none" "$(inspect '{{.State.Status}}' "$bot-new")"

    # The second time, with a $bot-new left by the first.
    local attempt
    for attempt in 1 2; do
        deploy exits-later FAIL_STOP_NEW=1 FAIL_REMOVE_NEW=1
        check_deploy_fails
        check "attempt $attempt: the old bot isn't started next to it" "$old_id exited" \
            "$(inspect '{{.Id}} {{.State.Status}}' "$bot")"
        check "attempt $attempt: it says so" 1 \
            "$(grep -c "may still be running" "$home/output" || true)"
    done

    deploy other
    check_deploy_passes
    check_previous_is_old
}

flock_is_missing() {
    deploy up PATH="$work/bin-without-flock"
    check_old_was_left_alone
}

another_deploy_is_running() {
    start_deploy other
    deploy exits
    check_deploy_fails
    check "it says why" 1 "$(grep -c "Another deploy is running" "$home/output" || true)"
    status=0
    wait "$pid" || status=$?
    check_deploy_passes
    check_previous_is_old
    deploy up
    check "the next deploy passes" 0 "$status"
}

deploy_is_killed_while_watching() {
    start_deploy exits-later
    pkill -9 -P "$pid"
    wait "$pid" || true
    # The `sleep` it was in keeps the lock until it ends.
    sleep 3
    deploy exits
    check_old_is_back
    deploy other
    check_deploy_passes
    check_previous_is_old
}

deploy_is_killed_while_renaming() {
    docker stop "$bot" >/dev/null
    docker rename "$bot" "$bot-previous"
    docker run -d --name "$bot-new" "$run:other" >/dev/null
    deploy exits
    check_old_is_back
}

# Nobody reads the script's output after its first line, "Stopping the current bot...".
connection_is_lost() {
    run_script exits | head -n 1 >/dev/null || true
    check "the old bot is running again" "$old_id running" \
        "$(inspect '{{.Id}} {{.State.Status}}' "$bot")"
    run_script other | head -n 1 >/dev/null || true
    check "a good image still replaces it" "$old_id exited, running" \
        "$(inspect '{{.Id}} {{.State.Status}}' "$bot-previous"), $(inspect '{{.State.Status}}' "$bot")"
}

bad_first_install() {
    docker rm -f "$bot" >/dev/null
    deploy exits
    check_deploy_fails
}

# --- Scenarios for removing old images. They run one at a time. ---

old_images_are_removed() {
    deploy other
    deploy third
    check_deploy_passes
    check "only the running and previous images are left" "other third" "$(tags)"
    check "it says how many" 1 "$(said "Removing 1 old images of this bot, keeping 2")"
    check "no image name is printed" 0 "$(said "$bot:")"
    deploy up
    check "and after the next one" "third up" "$(tags)"
    # What `./deploy.sh env` does.
    deploy up
    check "and after the same image again" "third up" "$(tags)"
    check "the previous bot can still be started" "$run-old_images_are_removed:third exited" \
        "$(inspect '{{.Config.Image}} {{.State.Status}}' "$bot-previous")"
}

others_images_survive() {
    local others=("$bot-extra:up" "$bot/tool:up" "registry.invalid/$bot:up") name untagged
    for name in "${others[@]}"; do
        build_variant up "$name"
    done
    untagged="$(printf 'FROM %s\nLABEL fixture=untagged-%s\n' "$run:up" "$bot" | docker build -q -)"
    # One of this bot's old images that someone also gave a name of their own.
    docker tag "$bot:up" "$bot-kept:mine"
    deploy other
    deploy third
    check "the old image lost the bot's name" "other third" "$(tags)"
    for name in "${others[@]}" "$bot-kept:mine"; do
        check "${name//$bot/bot} is still there" yes "$(has_image "$name")"
    done
    check "an image with no name is still there" yes "$(has_image "$untagged")"
}

another_container_uses_an_old_image() {
    docker create --name "$bot-bystander" "$bot:up" >/dev/null
    deploy other
    deploy third
    check_deploy_passes
    check "the image it uses stays" "other third up" "$(tags)"
}

cleanup_fails() {
    build_variant up "$bot:stale"
    deploy other
    build_variant up "$bot:stale"
    local failure
    for failure in list inspect images ids remove; do
        deploy other "FAIL_CLEANUP=$failure"
        check_deploy_passes
        check "$failure: the old image is still there" yes "$(has_image "$bot:stale")"
        check "$failure: it says so" 1 "$(said "old images weren't removed")"
    done
    deploy other
    check "it goes once Docker answers again" no "$(has_image "$bot:stale")"
}

cleanup_hangs() {
    deploy other
    local call before took
    for call in list inspect images remove; do
        build_variant up "$bot:stale"
        before="$SECONDS"
        deploy other "HANG_CLEANUP=$call" CALL_SECONDS=8
        took=$((SECONDS - before))
        check_deploy_passes
        check "$call hangs: the deploy doesn't wait out the minute" yes \
            "$([[ "$took" -lt 50 ]] && echo yes || echo "no, ${took}s")"
        check "$call hangs: the old image is still there" yes "$(has_image "$bot:stale")"
        check "$call hangs: it says so" 1 "$(said "old images weren't removed")"
    done
    deploy other
    check "it goes once Docker answers again" no "$(has_image "$bot:stale")"
}

cleanup_call_leaves_a_process_behind() {
    build_variant up "$bot:stale"
    deploy other LEAVE_CHILD=1
    check_deploy_passes
    check "the old image is gone" no "$(has_image "$bot:stale")"
    deploy other
    check "the next deploy isn't refused" 0 "$status"
}

cleanup_runs_out_of_time() {
    local name left
    for name in 1 2 3; do
        build_variant up "$bot:stale-$name"
    done
    # Three removals of 10 seconds don't fit in 16.
    deploy other SLOW_REMOVE=10 CLEANUP_SECONDS=16
    check_deploy_passes
    check "it says so" 1 "$(said "old images weren't removed")"
    left="$(tags | tr ' ' '\n' | grep -c stale || true)"
    check "some were removed and some are left" yes \
        "$([[ "$left" -ge 1 && "$left" -le 2 ]] && echo yes || echo "no, $left left")"
    deploy other
    check "the next deploy removes the rest" "other up" "$(tags)"
}

failed_deploy_removes_nothing() {
    build_variant up "$bot:stale"
    deploy exits
    check_old_is_back
    check "the old image is still there" yes "$(has_image "$bot:stale")"
}

run_scenario() {
    local scenario="$1" failures=0 status=0 bot home old_id pid
    bot="$run-$scenario"
    home="$work/$scenario"
    mkdir -p "$home/knowledger-bot/tls" "$home/knowledger-bot/data"
    touch "$home/knowledger-bot/cookies.txt" "$home/knowledger-bot/.env"
    deploy up
    old_id="$(inspect '{{.Id}}' "$bot")"
    "$scenario"
    if [[ -e "$home/outside" ]]; then
        echo "  FAIL  it tried to prune, or to remove an image that isn't its own:"
        sed 's/^/        | /' "$home/outside"
        failures=$((failures + 1))
    fi
    [[ "$failures" -eq 0 ]]
}

main() {
    write_stand_ins
    local stay_up="trap 'echo clean stop; exit 0' TERM; while :; do sleep 1; done"
    build_image up "test -z \$BREAK || exit 1; $stay_up"
    build_image other ": another image; test -z \$BREAK || exit 1; $stay_up"
    build_image third ": a third image; test -z \$BREAK || exit 1; $stay_up"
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
        same_image_keeps_the_previous_bot
        going_back_by_hand
        docker_fails_once
        new_bot_cannot_be_stopped
        flock_is_missing
        another_deploy_is_running
        deploy_is_killed_while_watching
        deploy_is_killed_while_renaming
        connection_is_lost
        bad_first_install
    )
    # These check what was removed, and nothing is removed if a container disappears while the
    # deploy is looking at them, as they do all the time with scenarios side by side.
    local one_at_a_time=(
        old_images_are_removed
        others_images_survive
        another_container_uses_an_old_image
        cleanup_fails
        cleanup_hangs
        cleanup_runs_out_of_time
        cleanup_call_leaves_a_process_behind
        failed_deploy_removes_nothing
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
    for scenario in "${one_at_a_time[@]}"; do
        run_scenario "$scenario" >"$work/$scenario.log" 2>&1 &
        wait "$!" || failed=$((failed + 1))
        echo "${scenario//_/ }"
        cat "$work/$scenario.log"
    done

    if [[ "$failed" -gt 0 ]]; then
        echo "$failed scenarios failed"
        exit 1
    fi
    echo "All scenarios passed"
}

main
