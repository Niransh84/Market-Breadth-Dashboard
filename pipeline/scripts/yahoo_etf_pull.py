#!/usr/bin/env python3
"""Build etf_data.json from the static etf_universe.json + Yahoo Finance data.

Short industry categories still come from etf_universe.json, not Yahoo.
tv_industry, sector, and market_cap_basic stay null (top 15 is by volume).
Writes atomically; on failure exits nonzero and leaves the destination untouched.
"""
from __future__ import annotations

import sys
from pathlib import Path as _Path
sys.path.insert(0, str(_Path(__file__).resolve().parent))

import argparse
import json
import sys
from pathlib import Path

from yahoo_common import (
    ART, YahooClient, assign_top15, atomic_write, daily_indicators, fail,
    fetch_all_history, now_iso, quad_stats, quadrant, quote_fields,
    required_ok, tf_pack,
)

PROD = ART / "etf_data.json"
UNIV = ART / "scripts" / "etf_universe.json"


def main() -> None:
    ap = argparse.ArgumentParser(description="Pull ETF breadth data from Yahoo")
    ap.add_argument("--out", default=str(PROD), help="Output JSON path")
    ap.add_argument("--universe", default=str(UNIV), help="Static ETF universe JSON")
    args = ap.parse_args()

    univ_path = Path(args.universe)
    if not univ_path.exists():
        fail(f"missing ETF universe: {univ_path}")
    univ = json.loads(univ_path.read_text())
    industries = univ["industries"]
    symbols = univ.get("symbols") or {}
    expected = list(industries.keys())
    yahoo_names = list(expected)

    print(json.dumps({"stage": "universe", "origin": "etf_universe", "count": len(expected)}), flush=True)

    client = YahooClient()
    quotes = client.quotes(yahoo_names)
    hist = fetch_all_history(client, yahoo_names)

    tickers = []
    missing = []
    for name in expected:
        q = quotes.get(name)
        h = hist.get(name) or {}
        daily = h.get("d")
        ind = daily_indicators(daily)
        qname = quadrant(ind.get("close"), ind.get("EMA20"), ind.get("EMA60"))
        row_probe = {"close": ind["close"], "EMA20": ind["EMA20"], "EMA60": ind["EMA60"], "ATRP": ind["ATRP"]}
        if not required_ok(row_probe) or not qname:
            missing.append(name)
            continue
        pack = tf_pack(daily, h.get("1h"), h.get("4h"), h.get("w"), h.get("m"))
        qf = quote_fields(q, None)
        full = symbols.get(name)
        tickers.append({
            "name": name,
            "symbol": full,
            "description": qf["description"] or name,
            "close": ind["close"],
            "EMA20": ind["EMA20"],
            "EMA60": ind["EMA60"],
            "ATRP": ind["ATRP"],
            "industry": industries[name],
            "tv_industry": None,
            "sector": None,
            "market_cap_basic": None,
            "volume": qf["volume"],
            "quadrant": qname,
            "is_top15": False,
            "rsi_1h": pack["rsi_1h"], "open_1h": pack["open_1h"], "close_1h": pack["close_1h"],
            "rsi_2h": pack["rsi_2h"], "open_2h": pack["open_2h"], "close_2h": pack["close_2h"],
            "rsi_4h": pack["rsi_4h"], "open_4h": pack["open_4h"], "close_4h": pack["close_4h"],
            "rsi_d": pack["rsi_d"], "open_d": pack["open_d"] if pack["open_d"] is not None else ind["open_d"],
            "close_d": pack["close_d"] if pack["close_d"] is not None else ind["close_d"],
            "high_d": ind["high_d"], "low_d": ind["low_d"],
            "rsi_w": pack["rsi_w"], "open_w": pack["open_w"], "close_w": pack["close_w"],
            "rsi_m": pack["rsi_m"], "open_m": pack["open_m"], "close_m": pack["close_m"],
        })

    if len(tickers) < 60:
        fail(f"only {len(tickers)} ETFs filled (need >= 60)", missing=missing)

    tickers.sort(key=lambda r: r.get("volume") or 0, reverse=True)
    assign_top15(tickers, "volume")
    counts, quad_pct = quad_stats(tickers)
    ts = now_iso()
    payload = {
        "generated_at": ts,
        "source": "Yahoo Finance",
        "count": len(tickers),
        "quadrant_counts": counts,
        "quad_pct": quad_pct,
        "tickers": tickers,
        "timestamp": ts,
        "expected": len(expected),
        "missing": missing,
    }

    out = Path(args.out)
    atomic_write(out, json.dumps(payload, indent=2) + "\n", prefix=".etf_")
    if out.resolve() == PROD.resolve():
        atomic_write(PROD.with_name("etf_data.done"), ts + "\n", prefix=".done_")

    print(json.dumps({
        "ok": True,
        "source": "Yahoo Finance",
        "count": len(tickers),
        "expected": len(expected),
        "missing": missing,
        "quadrant_counts": counts,
        "quad_pct": quad_pct,
        "timestamp": ts,
        "top15": [r["name"] for r in tickers if r["is_top15"]],
        "yahoo_calls": client.calls,
        "retries_on_429": client.retries_on_429,
        "path": str(out),
    }, indent=2))


if __name__ == "__main__":
    from yahoo_common import ensure_venv
    ensure_venv()
    main()
