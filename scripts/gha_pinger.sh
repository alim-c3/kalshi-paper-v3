#!/usr/bin/env bash
# Free 5-minute workflow_dispatch pinger for alim-c3/kalshi-paper-v3 (kalshi-v3-cron.yml).
# v2 (Dec 30, 2026): every gh call has a hard timeout, every iteration is logged (including SKIP/heartbeat),
# a single-instance lock prevents duplicate loops, and a watchdog restarts the loop if its heartbeat
# goes stale (> 12 min) or the process dies.
# Usage: scripts/gha_pinger.sh start|stop|status|once|loop|watchdog
set -u
REPO="alim-c3/kalshi-paper-v3"
WF="kalshi-v3-cron.yml"
INTERVAL="${GHA_PINGER_INTERVAL:-300}"
GH_TIMEOUT="${GHA_PINGER_GH_TIMEOUT:-60}"
STALE_S="${GHA_PINGER_STALE_S:-720}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LOG="$ROOT/reports/gha_pinger.log"
PIDF="$ROOT/reports/gha_pinger.pid"
WDPIDF="$ROOT/reports/gha_pinger_watchdog.pid"
HB="$ROOT/reports/gha_pinger.heartbeat"
LOCKF="$ROOT/reports/gha_pinger.lock"
mkdir -p "$ROOT/reports"

ts() { date -u '+%Y-%m-%d %H:%M:%S UTC'; }
logline() { echo "$(ts) $*" >> "$LOG"; }

tick() {
  local busy rc loops
  logline "TICK begin pid=$$"
  loops="$(timeout -k 5 "$GH_TIMEOUT" bash -c '
    set -euo pipefail
    total=0
    for status in in_progress queued pending waiting requested; do
      n=$(gh api "repos/alim-c3/kalshi-paper-v3/actions/workflows/kalshi-v3-loop.yml/runs?status=$status&per_page=1" --jq .total_count)
      total=$((total + n))
    done
    echo "$total"
  ' 2>>"$LOG")"
  rc=$?
  if [ $rc -ne 0 ]; then
    logline "ERROR could not list loop runs rc=$rc (timeout=${GH_TIMEOUT}s); skipping this tick"
    date +%s > "$HB"
    logline "TICK end pid=$$"
    return
  elif [ "${loops:-0}" != "0" ]; then
    logline "SKIP loop_active runs=$loops"
    date +%s > "$HB"
    logline "TICK end pid=$$"
    return
  fi
  busy="$(timeout -k 5 "$GH_TIMEOUT" gh run list -R "$REPO" --workflow "$WF" --limit 15 --json status \
    --jq '[.[] | select(.status=="queued" or .status=="in_progress" or .status=="waiting" or .status=="pending" or .status=="requested")] | length' 2>>"$LOG")"
  rc=$?
  if [ $rc -ne 0 ]; then
    logline "ERROR could not list runs rc=$rc (timeout=${GH_TIMEOUT}s); skipping this tick"
  elif [ "${busy:-0}" != "0" ]; then
    logline "SKIP busy_runs=$busy"
  else
    timeout -k 5 "$GH_TIMEOUT" gh workflow run "$WF" -R "$REPO" --ref main -f source=backup >>"$LOG" 2>&1
    rc=$?
    if [ $rc -eq 0 ]; then
      logline "DISPATCHED $WF ref=main"
    else
      logline "ERROR dispatch failed rc=$rc"
    fi
  fi
  date +%s > "$HB"
  logline "TICK end pid=$$"
}

loop_alive() {
  if [ -f "$PIDF" ]; then
    local p
    p="$(cat "$PIDF" 2>/dev/null || true)"
    if [ -n "$p" ] && kill -0 "$p" 2>/dev/null && tr '\0' ' ' < "/proc/$p/cmdline" 2>/dev/null | grep -q "gha_pinger.sh loop"; then
      echo "$p"; return 0
    fi
  fi
  return 1
}

wd_alive() {
  if [ -f "$WDPIDF" ]; then
    local p
    p="$(cat "$WDPIDF" 2>/dev/null || true)"
    if [ -n "$p" ] && kill -0 "$p" 2>/dev/null && tr '\0' ' ' < "/proc/$p/cmdline" 2>/dev/null | grep -q "gha_pinger.sh watchdog"; then
      echo "$p"; return 0
    fi
  fi
  return 1
}

start_loop() {
  if p="$(loop_alive)"; then echo "loop already running pid=$p"; return 0; fi
  setsid nohup "$0" loop >>"$LOG" 2>&1 < /dev/null &
  sleep 1
  if p="$(loop_alive)"; then echo "loop started pid=$p"; else echo "loop failed to start"; return 1; fi
}

cmd="${1:-status}"
case "$cmd" in
  once)
    tick; tail -n 4 "$LOG" ;;
  loop)
    exec 9>"$LOCKF"
    if ! flock -n 9; then logline "LOOP exit: another loop holds $LOCKF"; exit 0; fi
    echo $$ > "$PIDF"
    logline "LOOP start pid=$$ interval=${INTERVAL}s gh_timeout=${GH_TIMEOUT}s v2"
    trap 'logline "LOOP stop pid=$$"; rm -f "$PIDF"; exit 0' TERM INT
    while true; do
      tick
      # If the previous run was still busy, re-check in 60s instead of waiting a full interval.
      nap="$INTERVAL"
      if tail -n 2 "$LOG" | grep -q "SKIP busy_runs"; then nap=60; fi
      sleep "$nap" 9>&- &
      wait $!
    done ;;
  watchdog)
    echo $$ > "$WDPIDF"
    logline "WATCHDOG start pid=$$ stale_s=$STALE_S"
    trap 'logline "WATCHDOG stop pid=$$"; rm -f "$WDPIDF"; exit 0' TERM INT
    while true; do
      now=$(date +%s)
      if [ ! -f "$HB" ]; then sleep 60 9>&- & wait $!; continue; fi
      hb=$(cat "$HB" 2>/dev/null || echo "$now")
      age=$((now - hb))
      if ! p="$(loop_alive)"; then
        logline "WATCHDOG loop not running; starting"
        start_loop >> "$LOG" 2>&1
      elif [ "$age" -gt "$STALE_S" ]; then
        logline "WATCHDOG heartbeat stale age=${age}s; restarting loop pid=$p"
        pkill -TERM -P "$p" 2>/dev/null || true
        kill -TERM "$p" 2>/dev/null || true
        sleep 2
        kill -KILL "$p" 2>/dev/null || true
        rm -f "$PIDF"
        start_loop >> "$LOG" 2>&1
      fi
      sleep 60 9>&- &
      wait $!
    done ;;
  start)
    start_loop
    if p="$(wd_alive)"; then echo "watchdog already running pid=$p"; else
      setsid nohup "$0" watchdog >>"$LOG" 2>&1 < /dev/null &
      sleep 1
      if p="$(wd_alive)"; then echo "watchdog started pid=$p"; else echo "watchdog failed"; fi
    fi ;;
  stop)
    if p="$(wd_alive)"; then kill "$p" 2>/dev/null || true; echo "watchdog stopped pid=$p"; fi
    if p="$(loop_alive)"; then kill "$p" 2>/dev/null || true; echo "loop stopped pid=$p"; else echo "loop not running"; fi ;;
  status)
    if p="$(loop_alive)"; then echo "loop running pid=$p"; else echo "loop not running"; fi
    if p="$(wd_alive)"; then echo "watchdog running pid=$p"; else echo "watchdog not running"; fi
    [ -f "$HB" ] && echo "heartbeat age $(( $(date +%s) - $(cat "$HB") ))s"
    [ -f "$LOG" ] && tail -n 8 "$LOG" ;;
  *)
    echo "usage: $0 start|stop|status|once|loop|watchdog" >&2; exit 2 ;;
esac
