#!/bin/bash
# Kalshi paper run control.
# V4 active paper accounts: computer_one, computer_two.
# V3 paper accounts: v3_revised, v3_weather, v3_favorites, v3_underdog_weather.
# Archived Dec 16-22 accounts (untouched on disk): consensus, refined, blend, weather, ingame, fade, fav65.
#   ./run.sh start computer_one computer_two
#   ./run.sh status
#   ./run.sh once computer_one
# Paper only: reads public Kalshi data, never places orders, needs no account or keys.
cd "$(dirname "$0")"
PY=/workspace/kalshi-desk/.venv/bin/python
UNTIL_TS=2026-12-22T09:00:00-05:00
UNTIL_V3=2026-12-29T09:00:00-05:00
UNTIL_V4=2026-12-31T23:59:00-05:00
UNTIL_V5=2027-01-31T23:59:00-05:00
CODE=$(pwd)
if [ "$1" = "status" ] && [ -z "$2" ]; then
  ACCTS="computer_one computer_two v3_revised v3_weather v3_favorites v3_underdog_weather favorites_big_bets v5_weather_no v5_weather_locked v5_spreads_hold v5_favorites_hold consensus refined blend weather ingame fade fav65"
elif [ -z "$2" ]; then
  ACCTS="computer_one computer_two"
else
  ACCTS="${@:2}"
fi
running() { [ -f live/$1/state/supervisor.pid ] && kill -0 "$(cat live/$1/state/supervisor.pid)" 2>/dev/null; }
for A in $ACCTS; do
  H=$CODE/live/$A; mkdir -p $H/state $H/logs
  MOD=paper.engine
  U=$UNTIL_TS
  case "$A" in
    computer_one) MOD=paper.v4_computer_one; U=$UNTIL_V4 ;;
    computer_two) MOD=paper.v4_computer_two; U=$UNTIL_V4 ;;
    v3_revised)   MOD=paper.v3_revised;   U=$UNTIL_V3 ;;
    v3_weather)   MOD=paper.v3_weather;   U=$UNTIL_V3 ;;
    v3_favorites) MOD=paper.v3_favorites; U=$UNTIL_V3 ;;
    v3_underdog_weather) MOD=paper.v3_underdog_weather; U=$UNTIL_V3 ;;
    favorites_big_bets) MOD=paper.favorites_big_bets; U=$UNTIL_V5 ;;
    v5_favorites_hold) MOD=paper.v5_favorites_hold; U=$UNTIL_V5 ;;
    v5_spreads_hold) MOD=paper.v5_spreads_hold; U=$UNTIL_V5 ;;
    v5_weather_no) MOD=paper.v5_weather; U=$UNTIL_V5 ;;
    v5_weather_locked) MOD=paper.v5_weather; U=$UNTIL_V5 ;;
    weather)      MOD=paper.weather_engine ;;
    ingame)       MOD=paper.ingame_engine ;;
    fade)         MOD=paper.fade_engine ;;
    fav65)        MOD=paper.fav65_engine ;;
  esac
  case "$1" in
    start)
      if running $A; then echo "$A: already running, PID $(cat $H/state/supervisor.pid)"; continue; fi
      rm -f $H/STOP
      (cd $CODE && PAPER_HOME=$H setsid nohup bash -c "echo \$\$ > $H/state/supervisor.pid; while true; do $PY -m $MOD --until $U >> $H/logs/engine.log 2>&1; [ -f $H/state/FINISHED ] && break; [ -f $H/STOP ] && break; echo \$(date -Is) engine exited, restarting in 15s >> $H/logs/supervisor.log; sleep 15; done" > /dev/null 2>&1 < /dev/null &); sleep 1
      echo "$A: started, supervisor PID $(cat $H/state/supervisor.pid)" ;;
    stop)
      touch $H/STOP
      if running $A; then kill -TERM -- -"$(ps -o pgid= -p "$(cat $H/state/supervisor.pid)" | tr -d ' ')"; fi
      echo "$A: stopped (STOP file left; start removes it)" ;;
    status)
      if running $A; then echo "$A: RUNNING, supervisor PID $(cat $H/state/supervisor.pid)"; else echo "$A: NOT RUNNING"; fi
      tail -n 1 $H/ledger/cycles.jsonl 2>/dev/null ;;
    once)
      (cd $CODE && PAPER_HOME=$H $PY -m $MOD --once --until $U) ;;
    *) echo "usage: $0 start|stop|status|once [computer_one|computer_two|v3_revised|...]"; exit 1 ;;
  esac
done
