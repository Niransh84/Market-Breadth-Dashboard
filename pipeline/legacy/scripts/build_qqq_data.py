#!/usr/bin/env python3
"""Build /workspace/artifacts/qqq_data.json from a TradingView public scanner pull.

Standing path: POST https://scanner.tradingview.com/america/scan with the Nasdaq-100
symbolset (SYML:NASDAQ;NDX) and save the payload to /workspace/artifacts/raw/qqq_raw.json
(or a path passed as argv1). Also accepts a TradingView1 MCP {rows} payload.

Exit 0 on success; nonzero (and previous JSON left untouched) on any failure.
"""
import json, os, sys, tempfile
from datetime import datetime
from zoneinfo import ZoneInfo

ART = "/workspace/artifacts"
OUT = os.path.join(ART, "qqq_data.json")
DONE = os.path.join(ART, "qqq_data.done")
RAW = os.path.join(ART, "raw", "qqq_raw.json")
TZ = ZoneInfo("America/Chicago")
KEEP = ["name", "description", "close", "EMA20", "EMA60", "ATRP", "market_cap_basic", "sector", "industry"]
REQ = ["close", "EMA20", "EMA60", "ATRP"]
# Nov 13 2026 (Nerav-approved via PM): extra RSI + candle fields per timeframe, stored on each row.
# Optional (null allowed, e.g. monthly RSI on new listings); not part of the required-field check.
EXTRA = {
    "RSI|60": "rsi_1h", "RSI|120": "rsi_2h", "RSI|240": "rsi_4h", "RSI": "rsi_d", "RSI|1W": "rsi_w", "RSI|1M": "rsi_m",
    "open|60": "open_1h", "close|60": "close_1h", "open|120": "open_2h", "close|120": "close_2h",
    "open|240": "open_4h", "close|240": "close_4h", "open": "open_d", "close": "close_d",
    "open|1W": "open_w", "close|1W": "close_w", "open|1M": "open_m", "close|1M": "close_m",
}
QUADS = ["Momentum Up", "Sideways in Uptrend", "Sideways in Downtrend", "Momentum Down"]


def fail(msg):
    print(json.dumps({"ok": False, "error": msg}))
    sys.exit(1)


def quadrant(c, e20, e60):
    if None in (c, e20, e60):
        return None
    if e20 > e60:
        return "Momentum Up" if c > e20 else "Sideways in Uptrend"
    return "Sideways in Downtrend" if c > e20 else "Momentum Down"


def atomic(path, text):
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".qqq_", suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


COLUMNS = ["name", "description", "close", "EMA20", "EMA60", "ATRP", "market_cap_basic", "sector", "industry"]


def rows_from_raw(raw):
    """Accept public scanner {data:[{s,d}], totalCount} or a TradingView1 {rows} payload."""
    if not isinstance(raw, dict):
        fail("raw payload is not an object")
    if isinstance(raw.get("data"), list):
        rows = []
        for item in raw["data"]:
            vals = item.get("d") or []
            row = {col: (vals[i] if i < len(vals) else None) for i, col in enumerate(COLUMNS)}
            if item.get("s"):
                row["symbol"] = item["s"]
            rows.append(row)
        return rows, raw.get("totalCount")
    if "success" in raw and raw.get("success") is not True:
        fail(f"screener pull unsuccessful: {raw.get('error') or raw.get('message') or raw}")
    data = raw.get("data") if isinstance(raw.get("data"), dict) else raw
    rows = data.get("rows")
    if not isinstance(rows, list):
        fail(f"raw payload missing rows (keys={list(raw.keys())})")
    return rows, data.get("totalCount")


src = sys.argv[1] if len(sys.argv) > 1 else RAW
if not os.path.exists(src):
    fail(f"missing raw pull at {src}")

try:
    with open(src) as f:
        raw = json.load(f)
except Exception as e:
    fail(f"could not read raw pull: {e}")

rows, total_count = rows_from_raw(raw)
if not rows:
    fail(f"empty result (totalCount={total_count})")

tickers = []
for r in rows:
    if not isinstance(r, dict) or not r.get("name"):
        fail("row missing name or not an object")
    row = {k: r.get(k) for k in KEEP}
    for src_col, dst in EXTRA.items():
        row[dst] = r.get(src_col)
    row["quadrant"] = quadrant(row.get("close"), row.get("EMA20"), row.get("EMA60"))
    row["is_top15"] = False
    tickers.append(row)

tickers.sort(key=lambda x: x.get("market_cap_basic") or 0, reverse=True)
for t in tickers[:15]:
    t["is_top15"] = True

if len(tickers) < 90:
    fail(f"suspiciously few rows: {len(tickers)} (expected ~100, totalCount={total_count})")

missing = [t.get("name") for t in tickers if any(not isinstance(t.get(c), (int, float)) for c in REQ)]
if missing:
    fail(f"required close/EMA20/EMA60/ATRP missing on {len(missing)} rows: {missing[:20]}")

counts = {q: sum(t["quadrant"] == q for t in tickers) for q in QUADS}
quad_pct = {q: round(100 * counts[q] / len(tickers), 1) for q in QUADS}
ts = datetime.now(TZ).isoformat(timespec="seconds")
payload = {"tickers": tickers, "total": len(tickers), "quad_pct": quad_pct, "timestamp": ts}
atomic(OUT, json.dumps(payload, indent=2) + "\n")
atomic(DONE, ts + "\n")
print(json.dumps({
    "ok": True,
    "source": "TradingView1 mcp-tv-run-screener SYML:NASDAQ;NDX",
    "total": len(tickers),
    "quad_pct": quad_pct,
    "timestamp": ts,
    "top15": [t["name"] for t in tickers[:15]],
    "missing_close_EMA20_EMA60_ATRP": 0,
    "extra_null_counts": {d: sum(1 for t in tickers if not isinstance(t.get(d), (int, float))) for d in EXTRA.values()},
}))
