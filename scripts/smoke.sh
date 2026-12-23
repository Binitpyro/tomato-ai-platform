#!/usr/bin/env bash
# Is this deployment alive? Run it after every deploy:
#   scripts/smoke.sh http://localhost
# Needs only bash and curl. It never looks for an exact answer, so it also works with real
# providers, where one run costs three small requests and two more for every provider.
set -u

base="${1:?usage: scripts/smoke.sh <base-url>}"
base="${base%/}"
json='Content-Type: application/json'
failed=0
problem=FAIL

# check <name> <regular expression the answer must match> <curl arguments>...
# Prints one line, and leaves what the first (group) matched in $found.
check() {
  local name="$1" wanted="$2" answer status
  shift 2
  found=""
  answer="$(curl -sS --max-time 90 -w '\n%{http_code}' "$@" 2>&1)"
  status="${answer##*$'\n'}"
  # A stream can fail after its 200, so an error inside the body counts as well.
  if [[ $status == 2* && $answer =~ $wanted && $answer != *'"error"'* ]]; then
    found="${BASH_REMATCH[1]:-}"
    echo "PASS $name"
  else
    echo "$problem $name: ${answer:0:400}"
    [[ $problem == WARN ]] || failed=1
  fi
}

# ask <name> <regular expression> <body> [curl arguments]...
ask() {
  # Without no-cache, the stream could be a replay of the plain answer.
  check "$1" "$2" "$base/v1/chat/completions" -H "$json" -H "Authorization: Bearer $key" \
    -H 'Cache-Control: no-cache' -d "$3" "${@:4}"
}

check "team" '"api_key": ?"([^"]+)"' -X POST "$base/api/eval/team" -H "$json" -d '{}'
[[ $failed == 0 ]] || exit 1 # nothing else can work without a key
key="$found"

check "providers" '"providers": ?\[([^]]+)\]' "$base/api/eval/providers"
IFS=', ' read -r -a providers <<< "${found//\"/}"

text='"content": ?"[^"]'
hello='"model": "auto", "messages": [{"role": "user", "content": "Say hello in five words."}]'
order='"model": "auto", "messages": [{"role": "user", "content": "What is the status of order TMT-104233? Use the tool."}]'
tool='"tools": [{"type": "function", "function": {"name": "get_order_status", "description": "Look up the status of one order.", "parameters": {"type": "object", "properties": {"order_id": {"type": "string"}}, "required": ["order_id"]}}}]'

ask "plain" "$text" "{$hello}"
ask "stream" "$text.*data: \[DONE\]" "{$hello, \"stream\": true}"
ask "tool" '"name": ?"get_order_status"' "{$order, $tool}"
for name in "${providers[@]}"; do
  others=""
  for other in "${providers[@]}"; do [[ $other == "$name" ]] || others+="|$other"; done
  # Another provider must have answered. Our model names start with the provider's name.
  ask "chaos (fail-provider=$name)" "\"model\": ?\"(${others#|})/.*$text" "{$hello}" \
    -H "X-Tomato-Chaos: fail-provider=$name"
done

# Does every provider work on its own? A wrong key stays unnoticed above, because the others step in.
# Only a warning: visitors still get answers, and a free tier can be busy for a moment.
problem=WARN
for name in "${providers[@]}"; do
  others=""
  for other in "${providers[@]}"; do [[ $other == "$name" ]] || others+="$other,"; done
  ask "only $name" "\"model\": ?\"$name/.*$text" "{$hello}" \
    -H "X-Tomato-Chaos: fail-provider=${others%,}"
done

exit "$failed"
