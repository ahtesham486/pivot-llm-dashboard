#!/usr/bin/env bash
set -u

# End-to-end Stage 0-3 smoke/timing flow. OAuth approval is manual:
# open /api/v1/auth/connect's authorization_url, then pass the returned session id.

BASE="${BASE:-https://pivot-api.duckdns.org}"
SESSION_ID="${SESSION_ID:-}"
INFLUENCER_ID="${INFLUENCER_ID:-}"
TOKEN="${TOKEN:-}"
if [ -z "$TOKEN" ] && [ -z "$SESSION_ID" ]; then
  read -rp "OAuth session_id paste karo: " SESSION_ID
fi

RUN_DIR="${TMPDIR:-/tmp}/pivot-flow-$(date +%s)"
mkdir -p "$RUN_DIR"

now_ms() { date +%s%3N; }
json_value() {
  KEY="$1"
  printf '%s' "$2" | python3 -c "import json,sys
try:
    print(json.load(sys.stdin).get('$KEY',''))
except Exception:
    print('')"
}
show_time() {
  ms=$(( $3 - $2 ))
  printf '%s | %s ms | %.3f seconds | %.3f minutes\n' "$1" "$ms" "$(awk "BEGIN{print $ms/1000}")" "$(awk "BEGIN{print $ms/60000}")"
}

echo "===== PIVOT FULL FLOW TIMING ====="

if [ -z "$TOKEN" ]; then
  START=$(now_ms)
  CLAIM=$(curl -fsS "$BASE/api/v1/auth/session/$SESSION_ID") || { echo "OAuth session claim failed"; exit 1; }
  TOKEN=$(json_value access_token "$CLAIM")
  END=$(now_ms); show_time "OAuth session claim" "$START" "$END"
  [ -n "$TOKEN" ] || { echo "$CLAIM"; exit 1; }
else
  echo "Using existing access token; OAuth session claim skipped"
fi

get_api() {
  name="$1"; url="$2"; start=$(now_ms)
  body=$(curl -fsS "$url" -H "Authorization: Bearer $TOKEN")
  end=$(now_ms); show_time "$name" "$start" "$end"; echo "$body" | head -c 250; echo
}

put_questionnaire() {
  start=$(now_ms)
  body=$(curl -fsS -X PUT "$BASE/api/v1/questionnaire" \
    -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
    -d '{"niche":"Online earning and freelancing","category":"Education","target_audience":{"age":"18-40","gender":"All","location":"Pakistan","language":"Roman Urdu"},"goals":["followers","leads"],"monetization_status":"Affiliate and educational income","posts_per_week":5,"tone":"Friendly, practical and trustworthy","camera_boundaries":"Face and screen recording allowed","cta_preference":"follow"}')
  end=$(now_ms); show_time "Questionnaire save" "$start" "$end"; echo "$body" | head -c 250; echo
}

async_post() {
  name="$1"; url="$2"; shift 2; start=$(now_ms)
  create=$(curl -fsS -X POST "$url" -H "Authorization: Bearer $TOKEN" "$@") || { echo "$name queue request failed"; return 1; }
  job=$(json_value job_id "$create")
  echo "$name queued: $job"
  [ -n "$job" ] || { echo "$create"; return 1; }
  while :; do
    result=$(curl -fsS "$BASE/api/v1/analysis/$job" -H "Authorization: Bearer $TOKEN") || result='{}'
    status=$(json_value status "$result")
    case "$status" in
      completed|failed|cancelled)
        end=$(now_ms)
        show_time "$name ($status)" "$start" "$end"
        printf '%s' "$result" > "$RUN_DIR/$name.json"
        echo "$result" | head -c 500
        echo
        LAST_RESULT="$result"
        [ "$status" = "completed" ]
        return $?
        ;;
    esac
    sleep 2
  done
}

get_api "Instagram account" "$BASE/api/v1/instagram/account"
get_api "Questionnaire read" "$BASE/api/v1/questionnaire"
put_questionnaire

if ! async_post "instagram_sync" "$BASE/api/v1/instagram/sync" \
  -H "Content-Type: application/json" -H "Idempotency-Key: flow-sync-$(date +%s)" -d '{}'
then echo "FLOW_FAILED: Instagram sync"; exit 1; fi
get_api "Instagram sync status" "$BASE/api/v1/instagram/sync"

if ! async_post "suggest" "$BASE/api/v1/influencers/suggest" \
  -H "Idempotency-Key: flow-suggest-$(date +%s)"
then echo "FLOW_FAILED: influencer suggestion"; exit 1; fi
SUGGESTIONS=$(python3 -c 'import json,sys
try:
 d=json.load(sys.stdin); s=d.get("result",{}).get("analysis",{}).get("suggestions",[])
 for x in s[:3]:
  u=x.get("username","")
  if u: print(u)
except Exception: pass' <<< "$LAST_RESULT")

INFLUENCER_ID="${INFLUENCER_ID:-}"
LEADER_OK=0
while IFS= read -r SUGGESTED; do
  [ -n "$SUGGESTED" ] || continue
  echo "Trying suggested leader: $SUGGESTED"
  if ! async_post "influencer_add" "$BASE/api/v1/influencers" \
    -H "Content-Type: application/json" -d "{\"username\":\"$SUGGESTED\"}"; then
    echo "Leader add failed; trying next suggestion"
    continue
  fi
  # The add job result contains the authoritative UUID.
  CANDIDATE_ID=$(python3 -c 'import json,sys
try: print(json.load(sys.stdin).get("result",{}).get("id", ""))
except Exception: print("")' <<< "$LAST_RESULT")
  [ -n "$CANDIDATE_ID" ] || continue
  if async_post "influencer_analysis" "$BASE/api/v1/influencers/$CANDIDATE_ID/analyze" \
    -H "Content-Type: application/json" -d '{"force_refresh":true}'; then
    INFLUENCER_ID="$CANDIDATE_ID"
    LEADER_OK=1
    break
  fi
  echo "Leader scrape unavailable; removing failed candidate and trying next"
  curl -fsS -X DELETE "$BASE/api/v1/influencers/$CANDIDATE_ID" \
    -H "Authorization: Bearer $TOKEN" >/dev/null || true
done <<< "$SUGGESTIONS"

[ "$LEADER_OK" -eq 1 ] || { echo "FLOW_FAILED: no suggested leader could be analyzed"; exit 1; }

get_api "Creator DNA" "$BASE/api/v1/creator/dna"
if ! async_post "daily3" "$BASE/api/v1/daily3/generate" \
  -H "Content-Type: application/json" -H "Idempotency-Key: flow-daily3-$(date +%s)" -d '{}'
then echo "FLOW_FAILED: Daily 3"; exit 1; fi
get_api "Daily 3 result" "$BASE/api/v1/daily3"

echo "===== FLOW COMPLETE; raw job results: $RUN_DIR ====="
