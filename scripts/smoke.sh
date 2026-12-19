#!/usr/bin/env bash
# End-to-end smoke test for a running stack.
# Upload -> wait for INDEXED -> replay -> hybrid search -> one Jaeger trace.
set -euo pipefail

API_URL="${API_URL:-http://localhost:8080}"
JAEGER_URL="${JAEGER_URL:-http://localhost:16686}"
API_KEY="${API_KEY:-dev-key-stratum}"
IDEMPOTENCY_KEY="smoke-$(date +%s)-$$"
REFERENCE="ref$(date +%s)$$"

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

cat >"$WORK/doc.txt" <<TEXT
The invoice total for Acme Corp is forty two euros. The order shipped from
Berlin on Monday. Reference code $REFERENCE.
TEXT

json() { python3 -c "import sys,json; print(json.load(sys.stdin)$1)"; }

echo "1. upload"
UPLOAD="$(curl -fsS --max-time 15 -w '\n%{http_code}' -X POST "$API_URL/v1/documents" \
  -H "X-API-Key: $API_KEY" \
  -H "Idempotency-Key: $IDEMPOTENCY_KEY" \
  -F "file=@$WORK/doc.txt;type=text/plain")"
CODE="$(printf '%s' "$UPLOAD" | tail -n1)"
BODY="$(printf '%s' "$UPLOAD" | sed '$d')"
[ "$CODE" = "202" ] || { echo "upload returned $CODE: $BODY"; exit 1; }
DOCUMENT_ID="$(printf '%s' "$BODY" | json '["document_id"]')"
echo "   document_id=$DOCUMENT_ID reference=$REFERENCE"

echo "2. wait for INDEXED"
STATUS=""
for _ in $(seq 1 60); do
  if STATUS_BODY="$(curl -fsS --max-time 5 "$API_URL/v1/documents/$DOCUMENT_ID" -H "X-API-Key: $API_KEY")"; then
    STATUS="$(printf '%s' "$STATUS_BODY" | json '.get("status","")')"
  else
    curl_status=$?
    if [ "$curl_status" -eq 28 ]; then
      STATUS=""
    else
      exit "$curl_status"
    fi
  fi
  [ "$STATUS" = "INDEXED" ] && break
  [ "$STATUS" = "FAILED" ] && { echo "document FAILED"; exit 1; }
  sleep 2
done
[ "$STATUS" = "INDEXED" ] || { echo "document stayed $STATUS"; exit 1; }
echo "   status=INDEXED"

echo "3. replay"
REPLAY="$(curl -fsS --max-time 15 -w '\n%{http_code}' -X POST "$API_URL/v1/documents" \
  -H "X-API-Key: $API_KEY" \
  -H "Idempotency-Key: $IDEMPOTENCY_KEY" \
  -F "file=@$WORK/doc.txt;type=text/plain")"
CODE="$(printf '%s' "$REPLAY" | tail -n1)"
BODY="$(printf '%s' "$REPLAY" | sed '$d')"
[ "$CODE" = "200" ] || { echo "replay returned $CODE: $BODY"; exit 1; }
[ "$(printf '%s' "$BODY" | json '["replayed"]')" = "True" ] || { echo "replay not flagged: $BODY"; exit 1; }
[ "$(printf '%s' "$BODY" | json '["document_id"]')" = "$DOCUMENT_ID" ] || { echo "replay changed the document"; exit 1; }
echo "   replayed=true"

echo "4. hybrid search"
FOUND="$(curl -fsS --max-time 30 -X POST "$API_URL/v1/search" \
  -H "X-API-Key: $API_KEY" -H 'Content-Type: application/json' \
  -d "{\"query\":\"Reference code $REFERENCE\",\"limit\":5}" \
  | DOC="$DOCUMENT_ID" python3 -c 'import os,sys,json; data=json.load(sys.stdin); print(any(r["document_id"]==os.environ["DOC"] for r in data["results"]))')"
[ "$FOUND" = "True" ] || { echo "search did not return $DOCUMENT_ID"; exit 1; }
echo "   result found"

echo "5. one trace"
# The collector and Jaeger batch spans, so poll briefly for the complete trace.
TRACE_OK=0
for _ in $(seq 1 20); do
  if TRACE_BODY="$(curl -fsS --max-time 5 -G "$JAEGER_URL/api/traces" \
    --data-urlencode "service=stratum-ai-worker" \
    --data-urlencode "tags={\"document.id\":\"$DOCUMENT_ID\"}" \
    --data-urlencode "limit=5")"; then
    if printf '%s' "$TRACE_BODY" | python3 -c '
import json, sys
data = json.load(sys.stdin)["data"]
if not data:
    raise SystemExit(1)
spans = {span["operationName"] for span in data[0]["spans"]}
need = {"POST /v1/documents", "outbox.publish", "document.process"}
if need - spans:
    raise SystemExit(1)
print("   spans:", ", ".join(sorted(spans)))
'; then
      TRACE_OK=1
      break
    fi
  else
    curl_status=$?
    if [ "$curl_status" -ne 28 ]; then
      exit "$curl_status"
    fi
  fi
  sleep 1
done
[ "$TRACE_OK" = "1" ] || { echo "no complete trace for $DOCUMENT_ID after 20 attempts"; exit 1; }

echo "smoke passed"
