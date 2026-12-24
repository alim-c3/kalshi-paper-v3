#!/usr/bin/env bash
# Free 5-minute workflow_dispatch pinger for alim-c3/kalshi-paper-v3 (kalshi-v3-cron.yml).
# GitHub's native "*/5" schedule is heavily throttled, so this loop asks GitHub to run the
# paper-bot workflow every 300s, unless a run is already queued or in progress.
# No cron daemon exists on this box, so this runs as a detached background loop.
# Usage:
#   scripts/gha_pinger.sh start   # start detached loop (no-op if already running)
#   scripts/gha_pinger.sh stop
#   scripts/gha_pinger.sh status
#   scripts/gha_pinger.sh once    # single check + maybe dispatch
#   scripts/gha_pinger.sh loop    # foreground loop (used by start)
set -u
REPO="alim-c3/kalshi-paper-v3"
WF="kalshi-v3-cron.yml"
INTERVAL="${GHA_PINGER_INTERVAL:-300}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LOG="$ROOT/reports/gha_pinger.log"
PIDF="$ROOT/reports/gha_pinger.pid"
mkdir -p "$ROOT/reports"

ts() { date '+%Y-%m-%d %H:%M:%S %Z'; }

tick() {
  local busy
  busy="$(gh run list -R "$REPO" --workflow "$WF" --limit 15 --json status,databaseId \
    --jq '[.[] | select(.status=="queued" or .status=="in_progress" or .status=="waiting" or .status=="pending" or .status=="requested")] | length' 2>>"$LOG")" || {
    echo "$(ts) ERROR could not list runs; skipping this tick" >> "$LOG"
    return 0
  }
  if [ "${busy:-0}" != "0" ]; then
    echo "$(ts) SKIP busy_runs=$busy" >> "$LOG"
    return 0
  fi
  if gh workflow run "$WF" -R "$REPO" --ref main >>"$LOG" 2>&1; then
    echo "$(ts) DISPATCHED $WF ref=main" >> "$LOG"
  else
    echo "$(ts) ERROR dispatch failed" >> "$LOG"
  fi
}

running_pid() {
  if [ -f "$PIDF" ]; then
    local p
    p="$(cat "$PIDF" 2>/dev/null || true)"
    if [ -n "$p" ] && kill -0 "$p" 2>/dev/null && tr '\0' ' ' < "/proc/$p/cmdline" 2>/dev/null | grep -q gha_pinger; then
      echo "$p"
      return 0
    fi
  fi
  return 1
}

cmd="${1:-status}"
case "$cmd" in
  once)
    tick
    tail -n 3 "$LOG"
    ;;
  loop)
    echo $$ > "$PIDF"
    echo "$(ts) LOOP start pid=$$ interval=${INTERVAL}s" >> "$LOG"
    trap 'echo "$(ts) LOOP stop pid=$$" >> "$LOG"; rm -f "$PIDF"; exit 0' TERM INT
    while true; do
      tick
      sleep "$INTERVAL" &
      wait $!
    done
    ;;
  start)
    if p="$(running_pid)"; then
      echo "already running pid=$p"
      exit 0
    fi
    setsid nohup "$0" loop >>"$LOG" 2>&1 < /dev/null &
    sleep 1
    if p="$(running_pid)"; then
      echo "started pid=$p log=$LOG"
    else
      echo "failed to start; see $LOG"
      exit 1
    fi
    ;;
  stop)
    if p="$(running_pid)"; then
      kill "$p" 2>/dev/null || true
      echo "stopped pid=$p"
    else
      echo "not running"
    fi
    ;;
  status)
    if p="$(running_pid)"; then
      echo "running pid=$p"
    else
      echo "not running"
    fi
    [ -f "$LOG" ] && tail -n 8 "$LOG"
    ;;
  *)
    echo "usage: $0 start|stop|status|once|loop" >&2
    exit 2
    ;;
esac
