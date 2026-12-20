#!/usr/bin/env bash
# Start the Agents Board server in the background (run as root to read /root/.claude).
set -euo pipefail
cd "$(dirname "$0")"
# user-approved: read local session messaging auth keys
# (/proc/<pid>/environ tokens + ~/.claude/sessions/<pid>.*.key peerToken)
# so the board can inject commands into existing interactive/background sessions
export AGENTS_BOARD_ALLOW_PROC_TOKENS="${AGENTS_BOARD_ALLOW_PROC_TOKENS:-1}"
export AGENTS_BOARD_PORT="${AGENTS_BOARD_PORT:-8788}"
if [ -f server.pid ] && kill -0 "$(cat server.pid)" 2>/dev/null; then
  echo "Agents Board already running: pid $(cat server.pid)"
  exit 0
fi
setsid python3 server.py >> server.log 2>&1 < /dev/null &
echo $! > server.pid
sleep 1
if kill -0 "$(cat server.pid)" 2>/dev/null; then
  echo "Agents Board started: pid $(cat server.pid)"
  echo "URL: http://127.0.0.1:${AGENTS_BOARD_PORT}/?token=$(cat data/board_token.txt)"
else
  echo "Agents Board failed to start; see server.log" >&2
  exit 1
fi
