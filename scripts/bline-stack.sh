#!/usr/bin/env bash
# bline-stack.sh — start/stop the full b-line stack, daemonized.
#
# Starts the engine (OpenAI-compatible API, default :8097) and the Basalt
# console/UI (default :8098) as background processes that keep running after
# you close SSH. Logs and pid files land in .stack/ at the repo root.
#
# Usage: scripts/bline-stack.sh {start|stop|restart|status|logs}
#
# Everything can be overridden via environment variables:
#   HOST=0.0.0.0               bind address for both services
#   ENGINE_PORT=8097           engine port
#   UI_PORT=8098               Basalt console port
#   SERVED_NAME=claude-bline   model name announced by the engine
#   SMALL=16                   card size class for serve-smallcard.sh (12|16)
#   MODEL=~/models/qwen4-35b-a3b-unc-w4
#                              the baked model folder (the uncensored re-bake is the default)
#   CONTEXT_1M=0               1 = the tiered 1M-context preset (serve-smallcard.sh's CONTEXT_1M)
#   KEY_FILE=                  API key file; empty disables key auth
#                              (default: ~/.local/share/bline/api-key if it exists)
#   WAIT_SECS=600              how long start waits for the engine to come up
#
# Note: a non-loopback HOST always uses the API key (serve-smallcard.sh
# refuses insecure binds without one); set KEY_FILE= to bind 127.0.0.1 only.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

HOST="${HOST:-0.0.0.0}"
ENGINE_PORT="${ENGINE_PORT:-8097}"
UI_PORT="${UI_PORT:-8098}"
SERVED_NAME="${SERVED_NAME:-claude-bline}"
SMALL="${SMALL:-16}"
MODEL="${MODEL:-$HOME/models/qwen4-35b-a3b-unc-w4}"
CONTEXT_1M="${CONTEXT_1M:-0}"
WAIT_SECS="${WAIT_SECS:-600}"

# Default to the production key file when it exists, otherwise no key.
if [ -z "${KEY_FILE-x}" ]; then
  if [ -f "$HOME/.local/share/bline/api-key" ]; then
    KEY_FILE="$HOME/.local/share/bline/api-key"
  else
    KEY_FILE=""
  fi
fi

RUN_DIR="$REPO_ROOT/.stack"
ENGINE_LOG="$RUN_DIR/engine.log"
UI_LOG="$RUN_DIR/ui.log"
ENGINE_PID="$RUN_DIR/engine.pid"
UI_PID="$RUN_DIR/ui.pid"

mkdir -p "$RUN_DIR"

port_open() { (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; }

pid_alive() { [ -f "$1" ] && kill -0 "$(cat "$1")" 2>/dev/null; }

# Daemonize a command: detaches from the terminal so it survives SSH exit.
daemonize() {
  local log="$1"; shift
  if command -v setsid >/dev/null 2>&1; then
    setsid nohup "$@" >>"$log" 2>&1 </dev/null &
  else
    nohup "$@" >>"$log" 2>&1 </dev/null &
  fi
  echo $!
}

wait_for_port() {
  local port="$1" pidfile="$2" waited=0
  while ! port_open "$port"; do
    if ! pid_alive "$pidfile"; then
      echo "process died before opening :$port — check the log" >&2
      return 1
    fi
    sleep 2
    waited=$((waited + 2))
    if [ "$waited" -ge "$WAIT_SECS" ]; then
      echo "port :$port not open within ${WAIT_SECS}s — check the log" >&2
      return 1
    fi
  done
}

start_engine() {
  if port_open "$ENGINE_PORT"; then
    echo "engine already listening on :$ENGINE_PORT — leaving it alone"
    return 0
  fi
  if pid_alive "$ENGINE_PID"; then
    echo "engine (pid $(cat "$ENGINE_PID")) is still running — use 'stop' first" >&2
    return 1
  fi
  local key_args=()
  if [ -n "$KEY_FILE" ]; then
    if [ ! -f "$KEY_FILE" ]; then
      echo "KEY_FILE=$KEY_FILE does not exist — set KEY_FILE= to run without a key" >&2
      return 1
    fi
    key_args=(--api-key-file "$KEY_FILE")
  fi
  echo "starting engine on :$ENGINE_PORT (small-card preset $SMALL, served name '$SERVED_NAME')…"
  local pid
  pid="$(daemonize "$ENGINE_LOG" \
    env SMALL="$SMALL" MODEL="$MODEL" CONTEXT_1M="$CONTEXT_1M" HOST="$HOST" PORT="$ENGINE_PORT" XEN_SERVED_NAME="$SERVED_NAME" \
    scripts/b70/serve-smallcard.sh "${key_args[@]}")"
  echo "$pid" > "$ENGINE_PID"
  echo "waiting for the engine to come up (weights loading can take minutes)…"
  wait_for_port "$ENGINE_PORT" "$ENGINE_PID" || return 1
  echo "engine is up: http://127.0.0.1:$ENGINE_PORT"
}

start_ui() {
  if port_open "$UI_PORT"; then
    echo "Basalt console already listening on :$UI_PORT — leaving it alone"
    return 0
  fi
  if pid_alive "$UI_PID"; then
    echo "Basalt console (pid $(cat "$UI_PID")) is still running — use 'stop' first" >&2
    return 1
  fi
  local key_args=()
  [ -n "$KEY_FILE" ] && key_args=(--key-file "$KEY_FILE")
  echo "starting Basalt console on :$UI_PORT…"
  local pid
  pid="$(daemonize "$UI_LOG" \
    python3 -I scripts/bline-router.py \
    --listen "$HOST:$UI_PORT" --backend "http://127.0.0.1:$ENGINE_PORT" \
    --served-model "$SERVED_NAME" "${key_args[@]}")"
  echo "$pid" > "$UI_PID"
  wait_for_port "$UI_PORT" "$UI_PID" || return 1
  echo "Basalt console is up: http://$HOST:$UI_PORT"
}

stop_one() {
  local name="$1" pidfile="$2"
  if ! pid_alive "$pidfile"; then
    echo "$name: not running"
    rm -f "$pidfile"
    return 0
  fi
  local pid; pid="$(cat "$pidfile")"
  echo "stopping $name (pid $pid)…"
  kill "$pid" 2>/dev/null || true
  local waited=0
  while kill -0 "$pid" 2>/dev/null; do
    sleep 1
    waited=$((waited + 1))
    if [ "$waited" -ge 15 ]; then
      echo "  still alive after 15s — sending SIGKILL"
      kill -9 "$pid" 2>/dev/null || true
      break
    fi
  done
  rm -f "$pidfile"
}

cmd_start() {
  start_engine
  start_ui
  echo
  echo "Stack is running. You can close this SSH session now."
  echo "  Basalt console : http://$HOST:$UI_PORT"
  echo "  Engine API     : http://$HOST:$ENGINE_PORT/v1"
  echo "  Logs           : $ENGINE_LOG, $UI_LOG"
  echo "  Stop           : scripts/bline-stack.sh stop"
}

cmd_stop() {
  stop_one "Basalt console" "$UI_PID"
  stop_one "engine" "$ENGINE_PID"
}

cmd_status() {
  local rc=0
  for entry in "engine:$ENGINE_PID:$ENGINE_PORT" "Basalt console:$UI_PID:$UI_PORT"; do
    local name="${entry%%:*}" rest="${entry#*:}" pidfile="${rest%%:*}" port="${rest##*:}"
    if pid_alive "$pidfile"; then
      echo "$name: running (pid $(cat "$pidfile"), :$port)"
    else
      echo "$name: not running"
      rc=1
    fi
  done
  return $rc
}

case "${1:-start}" in
  start)   cmd_start ;;
  stop)    cmd_stop ;;
  restart) cmd_stop; cmd_start ;;
  status)  cmd_status ;;
  logs)    tail -n 80 -f "$ENGINE_LOG" "$UI_LOG" ;;
  *)       echo "usage: scripts/bline-stack.sh {start|stop|restart|status|logs}" >&2; exit 2 ;;
esac