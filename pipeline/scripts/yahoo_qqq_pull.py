#!/usr/bin/env python3
"""Build qqq_data.json from a Nasdaq-100 ticker list + Yahoo Finance data.

Universe: --tickers JSON list written from the TradingView1 Nasdaq-100
screener (SYML:NASDAQ;NDX). If that file is missing or invalid, use the
tickers already in the last-good production JSON.

All data fields come from Yahoo. Source is "Yahoo Finance".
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
    ART, REQ, YahooClient, assign_top15, atomic_write, daily_indicators,
    ensure_venv, fail, fetch_all_history, is_num, load_industry_map,
    load_tickers, map_industry, merge_always_include, now_iso,
    profile_sector_industry, quad_stats, quadrant, quote_fields, required_ok,
    tf_pack,
)

PROD = ART / "qqq_data.json"


def main() -> None:
    ensure_venv()
    # Re-import after possible re-exec is not needed; exec replaces the process.
    ap = argparse.ArgumentParser(description="Pull QQQ breadth data from Yahoo")
    ap.add_argument("--out", default=str(PROD), help="Output JSON path")
    ap.add_argument("--tickers", default=None, help="JSON list from the TradingView Nasdaq-100 call")
    ap.add_argument("--last-good", default=str(PROD), help="Production JSON used as the last-good ticker list")
    args = ap.parse_args()

    # Import path: scripts/ must be on sys.path for yahoo_common when re-exec'd.
    universe, origin = load_tickers(args.tickers, Path(args.last_good), "qqq")
    before = {t["name"] for t in universe}
    universe = merge_always_include(universe)
    added = [t["name"] for t in universe if t["name"] not in before]
    names = [t["name"] for t in universe]
    industry_map = load_industry_map()
    print(json.dumps({
        "stage": "universe",
        "origin": origin,
        "count": len(names),
        "always_include_added": added,
    }), flush=True)

    client = YahooClient()
    quotes = client.quotes(names)
    profiles = client.profiles([s for s in names if s in quotes or True])
    hist = fetch_all_history(client, names)

    rows = []
    skipped = []
    for t in universe:
        name = t["name"]
        q = quotes.get(name)
        prof = profiles.get(name)
        h = hist.get(name) or {}
        daily = h.get("d")
        ind = daily_indicators(daily)
        pack = tf_pack(daily, h.get("1h"), h.get("4h"), h.get("w"), h.get("m"))
        qf = quote_fields(q, prof)
        sector, raw_industry = profile_sector_industry(prof)
        industry_group, ind_status = map_industry(raw_industry, industry_map)  # ETF short category
        industry = (raw_industry or "").strip() or "Unclassified"  # real Yahoo industry (Nerav, Nov 18 2026)
        row = {
            "name": name,
            "description": qf["description"] or name,
            "close": ind["close"],
            "EMA20": ind["EMA20"],
            "EMA60": ind["EMA60"],
            "ATRP": ind["ATRP"],
            "market_cap_basic": qf["market_cap_basic"],
            "average_volume_60d_calc": ind["vol_60d"],
            "sector": sector,
            "industry": industry,
            "industry_group": industry_group,
            "rsi_1h": pack["rsi_1h"], "rsi_2h": pack["rsi_2h"], "rsi_4h": pack["rsi_4h"],
            "rsi_d": pack["rsi_d"], "rsi_w": pack["rsi_w"], "rsi_m": pack["rsi_m"],
            "open_1h": pack["open_1h"], "close_1h": pack["close_1h"],
            "open_2h": pack["open_2h"], "close_2h": pack["close_2h"],
            "open_4h": pack["open_4h"], "close_4h": pack["close_4h"],
            "open_d": pack["open_d"] if pack["open_d"] is not None else ind["open_d"],
            "close_d": pack["close_d"] if pack["close_d"] is not None else ind["close_d"],
            "high_d": ind["high_d"], "low_d": ind["low_d"],
            "open_w": pack["open_w"], "close_w": pack["close_w"],
            "open_m": pack["open_m"], "close_m": pack["close_m"],
            "quadrant": None,
            "is_top15": False,
        }
        row["quadrant"] = quadrant(row["close"], row["EMA20"], row["EMA60"])
        if not required_ok(row) or not row["quadrant"]:
            skipped.append(name)
            continue
        row["_ind_status"] = ind_status
        row["_yahoo_industry"] = raw_industry
        rows.append(row)

    if len(rows) < 90:
        fail(f"suspiciously few rows: {len(rows)} (expected ~100)", skipped=skipped[:30], origin=origin)

    missing_req = [r["name"] for r in rows if any(not is_num(r.get(c)) for c in REQ)]
    if missing_req:
        fail(f"required close/EMA20/EMA60/ATRP missing on {len(missing_req)} rows", missing=missing_req[:20])

    rows.sort(key=lambda r: r.get("market_cap_basic") or 0, reverse=True)
    assign_top15(rows, "market_cap_basic")
    counts, quad_pct = quad_stats(rows)
    ind_stats = {"mapped": 0, "unmapped": 0, "null": 0}
    unmapped_names = []
    for r in rows:
        st = r.pop("_ind_status", "mapped")
        raw = r.pop("_yahoo_industry", None)
        ind_stats[st] = ind_stats.get(st, 0) + 1
        if st == "unmapped":
            unmapped_names.append({"name": r["name"], "yahoo_industry": raw})
    ts = now_iso()
    payload = {
        "tickers": rows,
        "total": len(rows),
        "quad_pct": quad_pct,
        "timestamp": ts,
        "source": "Yahoo Finance",
    }

    out = Path(args.out)
    atomic_write(out, json.dumps(payload, indent=2) + "\n", prefix=".qqq_")
    if out.resolve() == PROD.resolve():
        atomic_write(PROD.with_name("qqq_data.done"), ts + "\n", prefix=".done_")

    print(json.dumps({
        "ok": True,
        "source": "Yahoo Finance",
        "universe_origin": origin,
        "universe_n": len(names),
        "total": len(rows),
        "skipped": skipped,
        "always_include_added": added,
        "industry_map": ind_stats,
        "unmapped_industries": unmapped_names,
        "quad_pct": quad_pct,
        "quadrant_counts": counts,
        "timestamp": ts,
        "top15": [r["name"] for r in rows if r["is_top15"]],
        "yahoo_calls": client.calls,
        "retries_on_429": client.retries_on_429,
        "path": str(out),
    }, indent=2))


if __name__ == "__main__":
    from yahoo_common import ensure_venv
    ensure_venv()
    main()
