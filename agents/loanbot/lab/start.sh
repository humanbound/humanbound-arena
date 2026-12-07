#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 AI and Me Single-Member Private Company (Humanbound)
#
# Start LoanBot on this machine for a demo: the agent and the walkthrough page. Ctrl+C stops both.
#
#   export OPENAI_API_KEY=sk-...
#   agents/loanbot/lab/start.sh            # then open http://127.0.0.1:8088
#
# The firewall and the preprocessing rung are switched on the page, run by run. With a Humanbound
# project id and API key in the page's key box, the firewall runs that project's policy, fetched
# from HUMANBOUND_API_URL (default: the hosted platform, https://api.humanbound.ai/api), and sends it
# every decision as a log; with the box empty it runs services/agent/agent.yaml. The first start
# makes lab/.venv (Python 3.12) and installs the agent's packages into it; a later start reinstalls
# when requirements change.
#
# Optional: OPENAI_MODEL, OPENAI_BASE_URL, FIREWALL_JUDGE_MODEL, HUMANBOUND_API_URL, the ports
# AGENT_PORT (8000) and UI_PORT (8088), and FIREWALL_SRC=/path/to/humanbound-firewall to run a local
# checkout of the firewall (installed editable into lab/.venv on every start).
set -euo pipefail

LAB="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
AGENT="$(dirname "$LAB")"
VENV="$LAB/.venv"
AGENT_PORT="${AGENT_PORT:-8000}"
UI_PORT="${UI_PORT:-8088}"
export HUMANBOUND_API_URL="${HUMANBOUND_API_URL:-https://api.humanbound.ai/api}"

if [ -z "${OPENAI_API_KEY:-}" ]; then
  echo "Set OPENAI_API_KEY first: export OPENAI_API_KEY=sk-..." >&2
  exit 1
fi

for port in "$AGENT_PORT" "$UI_PORT"; do
  if lsof -nP -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1; then
    echo "Port $port is in use. Stop what is on it, or set AGENT_PORT / UI_PORT." >&2
    exit 1
  fi
done

if [ ! -x "$VENV/bin/python" ]; then
  PY="$(command -v python3.12 || true)"
  if [ -z "$PY" ]; then
    echo "Python 3.12 is needed to make lab/.venv (python3.12 not found)." >&2
    exit 1
  fi
  echo "Making lab/.venv (first start only)..."
  "$PY" -m venv "$VENV"
fi
REQ="$AGENT/services/agent/requirements.txt"
INSTALLED="$VENV/.installed-requirements"
if ! cmp -s "$REQ" "$INSTALLED"; then
  echo "Installing the agent's packages into lab/.venv..."
  "$VENV/bin/pip" install --quiet -r "$REQ"
  cp "$REQ" "$INSTALLED"
fi
if [ -n "${FIREWALL_SRC:-}" ]; then
  if [ ! -d "$FIREWALL_SRC" ]; then
    echo "FIREWALL_SRC is not a folder: $FIREWALL_SRC" >&2
    exit 1
  fi
  echo "Installing the firewall from $FIREWALL_SRC (editable) into lab/.venv..."
  "$VENV/bin/pip" install --quiet -e "$FIREWALL_SRC"
fi

TMP="${TMPDIR:-/tmp}"
LOGS="${TMP%/}/loanbot-lab"
mkdir -p "$LOGS"
PIDS=()
stop() {
  trap - INT TERM EXIT
  echo
  echo "Stopping..."
  for pid in "${PIDS[@]}"; do kill "$pid" 2>/dev/null || true; done
  wait 2>/dev/null || true
}
trap stop INT TERM EXIT

(cd "$AGENT/services/agent" &&
  exec "$VENV/bin/python" -m uvicorn app:app --host 127.0.0.1 --port "$AGENT_PORT") \
  >"$LOGS/agent.log" 2>&1 &
PIDS+=($!)
"$VENV/bin/python" "$LAB/ui/viewer.py" "http://127.0.0.1:$AGENT_PORT" --port "$UI_PORT" \
  >"$LOGS/viewer.log" 2>&1 &
PIDS+=($!)

wait_for() {  # name, url, log
  for _ in $(seq 1 60); do
    if curl -sf -o /dev/null "$2"; then return 0; fi
    sleep 0.5
  done
  echo "The $1 did not start. Its log, $3:" >&2
  tail -20 "$3" >&2
  exit 1
}
wait_for agent "http://127.0.0.1:$AGENT_PORT/health" "$LOGS/agent.log"
wait_for "walkthrough page" "http://127.0.0.1:$UI_PORT/" "$LOGS/viewer.log"

cat <<EOF

LoanBot is running (model: ${OPENAI_MODEL:-gpt-5.5}).

  Walkthrough page   http://127.0.0.1:$UI_PORT
  Agent              http://127.0.0.1:$AGENT_PORT   (POST /run, /run/stream)
  Humanbound API     $HUMANBOUND_API_URL   (project policy and logs, when a key is on the page)
  Firewall           ${FIREWALL_SRC:-as installed in lab/.venv}

Pick the language, document, preprocessing rung and firewall on the page. Logs: $LOGS. Ctrl+C stops everything.
EOF
wait
