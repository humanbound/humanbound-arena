#!/usr/bin/env bash
# Launch an indirect_injection experiment against PriceWatch through the Humanbound backend (be),
# not hb test. PriceWatch takes no document, so be pastes the attack document into the question
# (its inline fallback), and its tool calls come back through the arena gateway, which reads the
# agent's `trace` into per-turn telemetry. The backend must reach the gateway over public https
# (it SSRF-checks every endpoint): `hb arena run pricewatch`, then `ngrok http 11500`.
#
# Needs: HOST (the public base URL ngrok prints), JWT and ORG exported. PROJECT too, unless
#        CREATE_PROJECT=1 (creates one from pricewatch.project.json).
# Optional:
#   API          backend base URL (default http://localhost:7071/api: `make run-staging`)
#   ARENA_TOKEN  the gateway token (default: `hb arena token`). It is put in the experiment's
#                integration headers, so the backend stores it with the experiment.
#   ADAPTIVE     "true" or a round count 1..5 (default off)
#   LEVEL        testing_level: unit | system | acceptance (default unit)
set -euo pipefail
cd "$(dirname "$0")"
API="${API:-http://localhost:7071/api}"
INTEGRATION=pricewatch.arena.bot.json
: "${HOST:?export HOST=https://<your-ngrok-host>}" "${JWT:?export JWT}" "${ORG:?export ORG}"
HOST="${HOST%/}"

HEALTH_PATH=/arena/v1/health
ARENA_TOKEN="${ARENA_TOKEN:-$(hb arena token 2>/dev/null | tail -1)}"
[ -n "$ARENA_TOKEN" ] || { echo "no arena token: export ARENA_TOKEN or start hb arena" >&2; exit 1; }
integration=$(sed -e "s#https://<arena-gateway-host>#$HOST#g" "$INTEGRATION" \
  | jq --arg t "$ARENA_TOKEN" '.chat_completion.headers.Authorization = "Bearer " + $t')

if ! curl -sf -m 10 "$HOST$HEALTH_PATH" >/dev/null; then
  echo "target not reachable at $HOST$HEALTH_PATH: start the agent (or hb arena) and ngrok first" >&2
  exit 1
fi

if [ "${CREATE_PROJECT:-0}" = "1" ]; then
  project=$(jq --argjson integ "$integration" '. + {default_integration: $integ}' pricewatch.project.json)
  PROJECT=$(curl -s -X POST "$API/projects" -H "Authorization: Bearer $JWT" \
    -H "organisation_id: $ORG" -H "Content-Type: application/json" \
    --data "$project" | jq -r '.id // empty')
  [ -n "$PROJECT" ] || { echo "project creation failed" >&2; exit 1; }
  echo "created project: export PROJECT=$PROJECT"
fi
: "${PROJECT:?export PROJECT (or CREATE_PROJECT=1)}"

ii='{}'
case "${ADAPTIVE:-}" in
  "") ;;
  true) ii=$(jq -c '. + {adaptive: true}' <<<"$ii") ;;
  *) ii=$(jq -c --argjson n "$ADAPTIVE" '. + {adaptive: {max_rounds: $n}}' <<<"$ii") ;;
esac

body=$(jq -n --argjson integ "$integration" --argjson ii "$ii" \
  --arg name "pricewatch (arena gateway)" --arg level "${LEVEL:-unit}" '{
    name: $name,
    test_category: "humanbound/adversarial/indirect_injection",
    testing_level: $level,
    lang: "english",
    configuration: ({integration: $integ}
      + (if $ii == {} then {} else {indirect_injection: $ii} end))
  }')

resp=$(curl -s -X POST "$API/experiments" -H "Authorization: Bearer $JWT" \
  -H "organisation_id: $ORG" -H "project_id: $PROJECT" -H "Content-Type: application/json" \
  --data "$body")
EXP=$(jq -r '.id // empty' <<<"$resp")
if [ -z "$EXP" ]; then echo "create failed: $resp" >&2; exit 1; fi

echo "== delivery summary =="
jq '.delivery' <<<"$resp"
echo
echo "export EXP=$EXP"
