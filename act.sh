#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
STATE_DIR="$HOME/.local/state/maestro"
PID_FILE="$STATE_DIR/maestro.pid"
LOG_FILE="$STATE_DIR/maestro.log"

cd "$SCRIPT_DIR"

pid_alive() {
    local check_pid="$1"
    if ! kill -0 "$check_pid" 2>/dev/null; then
        return 1
    fi
    local proc_stat
    proc_stat="$(ps -o stat= -p "$check_pid" 2>/dev/null || true)"
    if [ -z "$proc_stat" ]; then
        return 1
    fi
    case "$proc_stat" in
        *Z*)
            return 1
            ;;
    esac
    return 0
}

is_running() {
    if [ ! -f "$PID_FILE" ]; then
        return 1
    fi
    local target_pid
    target_pid="$(cat "$PID_FILE")"
    if [ -z "$target_pid" ]; then
        return 1
    fi
    pid_alive "$target_pid"
}

start_bg() {
    if is_running; then
        local existing_pid
        existing_pid="$(cat "$PID_FILE")"
        echo "Maestro is already running in the background (PID $existing_pid)"
        return 0
    fi

    mkdir -p "$STATE_DIR"
    rm -f "$PID_FILE"

    setsid uv run maestro "$@" > "$LOG_FILE" 2>&1 < /dev/null &
    local bg_pid="$!"
    echo "$bg_pid" > "$PID_FILE"

    sleep 0.5
    if ! pid_alive "$bg_pid"; then
        rm -f "$PID_FILE"
        echo "Maestro failed to start. Check log: $LOG_FILE" >&2
        return 1
    fi

    echo "Maestro started in background (PID $bg_pid)"
    echo "Log: $LOG_FILE"
}

stop_bg() {
    if ! is_running; then
        rm -f "$PID_FILE"
        echo "Maestro is not running in the background"
        return 0
    fi

    local target_pid
    target_pid="$(cat "$PID_FILE")"

    kill -TERM -- "-$target_pid" 2>/dev/null || kill -TERM "$target_pid" 2>/dev/null || true

    for ii in $(seq 1 50); do
        if ! pid_alive "$target_pid"; then
            rm -f "$PID_FILE"
            echo "Maestro stopped (PID $target_pid)"
            return 0
        fi
        sleep 0.1
    done

    kill -KILL -- "-$target_pid" 2>/dev/null || kill -KILL "$target_pid" 2>/dev/null || true
    rm -f "$PID_FILE"
    echo "Maestro killed (PID $target_pid)"
}

if [ "$#" -eq 0 ]; then
    exec uv run maestro
fi

case "$1" in
    start)
        shift
        start_bg "$@"
        ;;
    kill)
        stop_bg
        ;;
    inspect)
        shift
        exec uv run python -m maestro.inspect_models "$@"
        ;;
    -*)
        exec uv run maestro "$@"
        ;;
    *)
        echo "Usage: ./act.sh [bg|kill|inspect] [args...]" >&2
        exit 1
        ;;
esac
