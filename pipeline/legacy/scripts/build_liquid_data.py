#!/usr/bin/env python3
"""Build /workspace/artifacts/liquid_data.json from TradingView america screener."""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime
from zoneinfo import ZoneInfo

ARTIFACTS = "/workspace/artifacts"
RAW_PATH = os.path.join(ARTIFACTS, "raw", "screener_raw.json")
OUT_PATH = os.path.join(ARTIFACTS, "liquid_data.json")
DONE_PATH = os.path.join(ARTIFACTS, "liquid_data.done")
QUERY_PATH = os.path.join(ARTIFACTS, "liquid_query.json")
TZ = ZoneInfo("America/Chicago")

COLUMNS = [
    "name",
    "description",
    "close",
    "EMA20",
    "EMA60",
    "ATRP",
    "market_cap_basic",
    "sector",
    "industry",
    "average_volume_60d_calc",
    "AvgValue.Traded_60d",
]

FILTERS = {
    "AvgValue.Traded_60d": {"gt": 100_000_000},
    "average_volume_60d_calc": {"gt": 4_990_000},
    "ATRP": {"gt": 2.5},
}

SCAN_BODY = {
    "markets": ["america"],
    "filter": [
        {"left": "type", "operation": "equal", "right": "stock"},
        {"left": "average_volume_60d_calc", "operation": "greater", "right": 4_990_000},
        {"left": "AvgValue.Traded_60d", "operation": "greater", "right": 100_000_000},
        {"left": "ATRP", "operation": "greater", "right": 2.5},
    ],
    "options": {"lang": "en"},
    "symbols": {"query": {"types": ["stock"]}, "tickers": []},
    "columns": COLUMNS,
    "sort": {"sortBy": "average_volume_60d_calc", "sortOrder": "desc"},
    "range": [0, 600],
}

MCP_PARAMS = {
    "market": "america",
    "symbol_types": ["stock"],
    "sort_by": "average_volume_60d_calc",
    "sort_order": "desc",
    "limit": 600,
    "filters": {
        "AvgValue.Traded_60d": [100_000_000, None],
        "average_volume_60d_calc": [4_990_000, None],
        "ATRP": [2.5, None],
    },
    "columns": COLUMNS,
    "notes": (
        "MCP mcp-tv-run-screener ignores ATRP and AvgValue.Traded_60d filters "
        "and truncates large payloads; production pull uses scanner.tradingview.com "
        "with SCAN_BODY below, then identical post-processing."
    ),
}


def quadrant(close, ema20, ema60):
    if close is None or ema20 is None or ema60 is None:
        return None, False, False
    ema20_above = ema20 > ema60
    price_above = close > ema20
    if ema20_above and price_above:
        q = "Momentum Up"
    elif ema20_above and not price_above:
        q = "Sideways in Uptrend"
    elif (not ema20_above) and price_above:
        q = "Sideways in Downtrend"
    else:
        q = "Momentum Down"
    return q, ema20_above, price_above


def passes_filters(row: dict) -> bool:
    try:
        return (
            (row.get("AvgValue.Traded_60d") or 0) > 100_000_000
            and (row.get("average_volume_60d_calc") or 0) > 4_990_000
            and (row.get("ATRP") or 0) > 2.5
        )
    except TypeError:
        return False


def rows_from_scanner(payload: dict) -> list[dict]:
    out = []
    for item in payload.get("data", []):
        vals = item.get("d", [])
        row = {"symbol": item.get("s")}
        for i, col in enumerate(COLUMNS):
            row[col] = vals[i] if i < len(vals) else None
        out.append(row)
    return out


def atomic_write(path: str, text: str):
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".liquid_", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def build(rows_in: list[dict], generated_at: str, source: str) -> dict:
    filtered = [r for r in rows_in if passes_filters(r)]
    enriched = []
    for r in filtered:
        q, ema_above, px_above = quadrant(r.get("close"), r.get("EMA20"), r.get("EMA60"))
        row = dict(r)
        row["quadrant"] = q
        row["ema20_above_ema60"] = ema_above
        row["price_above_ema20"] = px_above
        row["is_top15"] = False
        enriched.append(row)

    by_mcap = sorted(
        enriched,
        key=lambda x: (x.get("market_cap_basic") is not None, x.get("market_cap_basic") or 0),
        reverse=True,
    )
    for i, row in enumerate(by_mcap[:15]):
        row["is_top15"] = True

    # Keep original volume-desc order from screener for `rows`
    qcounts = {"Momentum Up": 0, "Sideways in Uptrend": 0, "Sideways in Downtrend": 0, "Momentum Down": 0}
    for row in enriched:
        if row["quadrant"] in qcounts:
            qcounts[row["quadrant"]] += 1

    return {
        "generated_at": generated_at,
        "source": source,
        "filters": FILTERS,
        "count": len(enriched),
        "quadrant_counts": qcounts,
        "rows": enriched,
        # QQQ-compatible keys for the combine step
        "tickers": enriched,
        "total": len(enriched),
        "quad_pct": {k: (round(100 * v / len(enriched), 1) if enriched else 0) for k, v in qcounts.items()},
        "timestamp": generated_at,
    }


def main():
    with open(RAW_PATH, encoding="utf-8") as f:
        raw = json.load(f)
    generated_at = datetime.now(TZ).isoformat()
    source = "tradingview:america/scan (stocks)"
    if not isinstance(raw, dict) or not raw.get("data"):
        raise SystemExit(f"ERROR: screener returned no data: {str(raw)[:300]}")
    rows = rows_from_scanner(raw)
    payload = build(rows, generated_at, source)
    if payload["count"] == 0 or any(r["quadrant"] is None for r in payload["rows"]):
        raise SystemExit("ERROR: zero rows after filter or missing EMA data; previous JSON kept")

    query_doc = {
        "generated_at": generated_at,
        "mcp_tv_run_screener": MCP_PARAMS,
        "scanner_http": {
            "method": "POST",
            "url": "https://scanner.tradingview.com/america/scan",
            "body": SCAN_BODY,
        },
        "post_filter": FILTERS,
        "quadrant_rules": {
            "Momentum Up": "EMA20>EMA60 and close>EMA20",
            "Sideways in Uptrend": "EMA20>EMA60 and close<=EMA20",
            "Sideways in Downtrend": "EMA20<=EMA60 and close>EMA20",
            "Momentum Down": "else",
        },
        "is_top15": "top 15 filtered rows by market_cap_basic",
        "script": "/workspace/artifacts/scripts/build_liquid_data.py",
        "fetch_script": "/workspace/artifacts/scripts/fetch_liquid_screener.sh",
    }
    atomic_write(QUERY_PATH, json.dumps(query_doc, indent=2) + "\n")
    atomic_write(OUT_PATH, json.dumps(payload, indent=2) + "\n")
    atomic_write(DONE_PATH, generated_at + "\n")

    top15 = [r for r in payload["rows"] if r["is_top15"]]
    top15_sorted = sorted(top15, key=lambda x: x.get("market_cap_basic") or 0, reverse=True)
    summary = {
        "count": payload["count"],
        "quadrant_counts": payload["quadrant_counts"],
        "top15": [
            {
                "symbol": r.get("symbol") or r.get("name"),
                "name": r.get("name"),
                "close": r.get("close"),
                "quadrant": r.get("quadrant"),
                "market_cap_basic": r.get("market_cap_basic"),
            }
            for r in top15_sorted
        ],
        "paths": {
            "liquid_data": OUT_PATH,
            "done": DONE_PATH,
            "query": QUERY_PATH,
        },
        "generated_at": generated_at,
        "raw_totalCount": raw.get("totalCount"),
        "unavailable_columns": [],
    }
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
