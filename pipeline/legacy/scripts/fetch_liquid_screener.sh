#!/usr/bin/env bash
# Fetch liquid leaders screener raw JSON, then build liquid_data.json
set -euo pipefail
ART="/workspace/artifacts"
RAW_DIR="$ART/raw"
mkdir -p "$RAW_DIR"
BODY=$(python3 - <<'PY'
import json
body = {
  "markets": ["america"],
  "filter": [
    {"left": "type", "operation": "equal", "right": "stock"},
    {"left": "average_volume_60d_calc", "operation": "greater", "right": 4990000},
    {"left": "AvgValue.Traded_60d", "operation": "greater", "right": 100000000},
    {"left": "ATRP", "operation": "greater", "right": 2.5},
  ],
  "options": {"lang": "en"},
  "symbols": {"query": {"types": ["stock"]}, "tickers": []},
  "columns": [
    "name","description","close","EMA20","EMA60","ATRP",
    "market_cap_basic","sector","industry",
    "average_volume_60d_calc","AvgValue.Traded_60d"
  ],
  "sort": {"sortBy": "average_volume_60d_calc", "sortOrder": "desc"},
  "range": [0, 600],
}
print(json.dumps(body))
PY
)
curl -sS -X POST 'https://scanner.tradingview.com/america/scan' \
  -H 'Content-Type: application/json' \
  -H 'User-Agent: Mozilla/5.0' \
  --data "$BODY" \
  --fail -o "$RAW_DIR/screener_raw.json.tmp" && mv "$RAW_DIR/screener_raw.json.tmp" "$RAW_DIR/screener_raw.json"
python3 "$ART/scripts/build_liquid_data.py"
