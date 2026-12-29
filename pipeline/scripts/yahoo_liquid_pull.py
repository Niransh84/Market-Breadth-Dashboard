#!/usr/bin/env python3
"""Build liquid_data.json from a candidate ticker list + Yahoo Finance data.

Universe is the union of:
  1) --tickers JSON list from the TradingView1 America-stocks screener
     (60d avg volume > 1M, paged by volume window: [5M,null], [2M,5M], [1M,2M], each limit 1000), and
  2) the Yahoo EquityQuery pre-filter (avgdailyvol3m > 1M, US-listed
     EQUITY on NMS/NYQ/ASE/NCM/NGM, paged at 250).

Deduped by symbol, normalizing class shares (BRK.B == BRK-B). If either
source fails, use the other plus the last-good production list. If both
fail, use the last-good list.

Yahoo supplies all data fields. Post-filters applied on Yahoo values:
  60d avg volume > 1M, close * 60d avg vol > $100M, ATRP > 2.5.
Names Yahoo does not recognize (or that lack required fields) are dropped,
including any ADRs Yahoo cannot fetch. Industry names are mapped to the
shared ETF vocabulary.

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
    ART, ATRP_MIN, DOLLAR_VOL_MIN, VOL_MIN, YahooClient, assign_top15,
    atomic_write, daily_indicators, fail, fetch_all_history, is_num,
    load_industry_map, map_industry, now_iso, prefix_for_exchange,
    profile_sector_industry, quad_stats, quadrant, quote_fields, required_ok,
    screen_liquid_prefilter, ticker_name_variants, try_load_last_good,
    try_load_tickers_file, union_ticker_lists, tf_pack,
)

PROD = ART / "liquid_data.json"
FILTERS = {
    "screener": {"average_volume_60d_calc": [VOL_MIN, None]},
    "post_filter": {
        "average_volume_60d_calc": {"gt": VOL_MIN},
        "close_times_average_volume_60d_calc": {"gt": DOLLAR_VOL_MIN},
        "ATRP": {"gt": ATRP_MIN},
    },
}


def main() -> None:
    ap = argparse.ArgumentParser(description="Pull Liquid Leaders data from Yahoo")
    ap.add_argument("--out", default=str(PROD), help="Output JSON path")
    ap.add_argument("--tickers", default=None, help="JSON list from the TradingView America-stocks call")
    ap.add_argument("--last-good", default=str(PROD), help="Production JSON used as the last-good ticker list")
    args = ap.parse_args()

    last_good_path = Path(args.last_good)
    tv_list, tv_err = try_load_tickers_file(args.tickers)
    tv_n = len(tv_list) if tv_list else 0
    if tv_err:
        print(json.dumps({"warning": f"TradingView --tickers failed: {tv_err}"}), flush=True)

    client = YahooClient()
    yahoo_list = None
    yahoo_err = None
    yahoo_meta = {}
    try:
        yahoo_list, yahoo_meta = screen_liquid_prefilter(client)
        if not yahoo_list:
            yahoo_err = "Yahoo screener returned 0 rows"
            yahoo_list = None
    except Exception as e:
        yahoo_err = f"{type(e).__name__}: {e}"
        yahoo_list = None
        print(json.dumps({"warning": f"Yahoo screener pre-filter failed: {yahoo_err}"}), flush=True)
    yahoo_n = len(yahoo_list) if yahoo_list else 0

    sources_used = []
    if tv_list:
        sources_used.append("tv")
    if yahoo_list:
        sources_used.append("yahoo")

    last_good = None
    last_good_err = None
    if not tv_list or not yahoo_list:
        last_good, last_good_err = try_load_last_good(last_good_path, "liquid")
        if last_good:
            sources_used.append("last_good")
        elif last_good_err and not (tv_list or yahoo_list):
            fail(
                "both universe sources failed and last-good is unavailable",
                tv_error=tv_err,
                yahoo_error=yahoo_err,
                last_good_error=last_good_err,
            )

    parts = []
    if tv_list:
        parts.append(tv_list)
    if yahoo_list:
        parts.append(yahoo_list)
    if (not tv_list or not yahoo_list) and last_good:
        parts.append(last_good)
    if not parts:
        fail(
            "no universe sources available",
            tv_error=tv_err,
            yahoo_error=yahoo_err,
            last_good_error=last_good_err,
        )

    universe = union_ticker_lists(*parts)
    origin = "+".join(sources_used)
    names = [t["name"] for t in universe]
    by_name = {t["name"]: t for t in universe}
    industry_map = load_industry_map()
    print(json.dumps({
        "stage": "universe",
        "origin": origin,
        "tv": tv_n,
        "yahoo_screener": yahoo_n,
        "yahoo_screener_meta": yahoo_meta,
        "last_good": len(last_good) if last_good else 0,
        "union": len(names),
        "tv_error": tv_err,
        "yahoo_error": yahoo_err,
    }), flush=True)

    quotes = client.quotes(names)
    unrecognized = [n for n in names if n not in quotes]
    retry = []
    retry_map = {}
    for n in unrecognized:
        for v in ticker_name_variants(n):
            if v != n and v not in quotes and v not in retry:
                retry.append(v)
                retry_map[v] = n
    if retry:
        extra = client.quotes(retry)
        for v, q in extra.items():
            orig = retry_map.get(v, v)
            if orig not in quotes:
                quotes[orig] = q
    recognized = [n for n in names if n in quotes]
    unrecognized = [n for n in names if n not in quotes]
    profiles = client.profiles(recognized)
    hist = fetch_all_history(client, recognized)

    rows = []
    dropped = {"unrecognized": 0, "volume": 0, "dollar_volume_close_times_avg_vol": 0, "ATRP": 0, "missing_required": 0}
    unrecognized_names = list(unrecognized)
    for name in recognized:
        q = quotes.get(name)
        prof = profiles.get(name)
        h = hist.get(name) or {}
        daily = h.get("d")
        ind = daily_indicators(daily)
        if not all(is_num(ind.get(k)) for k in ("close", "EMA20", "EMA60", "ATRP")):
            dropped["missing_required"] += 1
            continue
        vol = ind.get("vol_60d")
        if vol is None or vol <= VOL_MIN:
            dropped["volume"] += 1
            continue
        dollar = ind["close"] * vol
        if dollar <= DOLLAR_VOL_MIN:
            dropped["dollar_volume_close_times_avg_vol"] += 1
            continue
        if ind["ATRP"] <= ATRP_MIN:
            dropped["ATRP"] += 1
            continue
        pack = tf_pack(daily, h.get("1h"), h.get("4h"), h.get("w"), h.get("m"))
        qf = quote_fields(q, prof)
        sector, raw_industry = profile_sector_industry(prof)
        industry_group, ind_status = map_industry(raw_industry, industry_map)  # ETF short category
        industry = (raw_industry or "").strip() or "Unclassified"  # real Yahoo industry (Nerav, Nov 18 2026)
        src = by_name.get(name) or {}
        prefix = prefix_for_exchange(qf.get("exchange"), src.get("prefix"))
        symbol = src.get("symbol") or (f"{prefix}:{name}" if prefix else name)
        e20, e60, close = ind["EMA20"], ind["EMA60"], ind["close"]
        qname = quadrant(close, e20, e60)
        if not qname:
            dropped["missing_required"] += 1
            continue
        row = {
            "symbol": symbol,
            "name": name,
            "description": qf["description"] or name,
            "close": close,
            "EMA20": e20,
            "EMA60": e60,
            "ATRP": ind["ATRP"],
            "market_cap_basic": qf["market_cap_basic"],
            "sector": sector,
            "industry": industry,
            "industry_group": industry_group,
            "average_volume_60d_calc": vol,
            "quadrant": qname,
            "ema20_above_ema60": bool(e20 > e60),
            "price_above_ema20": bool(close > e20),
            "is_top15": False,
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
        }
        row["_ind_status"] = ind_status
        row["_yahoo_industry"] = raw_industry
        rows.append(row)

    dropped["unrecognized"] = len(unrecognized_names)

    if not rows:
        fail("zero kept rows after Yahoo post-filters", dropped=dropped, unrecognized=unrecognized_names[:30], origin=origin)
    bad = [r["name"] for r in rows if not required_ok(r)]
    if bad:
        fail(f"required fields missing on {len(bad)} kept rows", missing=bad[:20])

    rows.sort(key=lambda r: r.get("average_volume_60d_calc") or 0, reverse=True)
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
    meta_dropped = {
        "volume": dropped["volume"],
        "dollar_volume_close_times_avg_vol": dropped["dollar_volume_close_times_avg_vol"],
        "ATRP": dropped["ATRP"],
    }
    payload = {
        "generated_at": ts,
        "source": "Yahoo Finance",
        "filters": FILTERS,
        "count": len(rows),
        "quadrant_counts": counts,
        "rows": rows,
        "tickers": [r["name"] for r in rows],
        "total": len(rows),
        "quad_pct": quad_pct,
        "timestamp": ts,
        "screener_meta": {
            "totalCount": len(names),
            "rows_returned": len(names),
            "ignored_filters": [],
            "dropped": meta_dropped,
            "universe": {
                "origin": origin,
                "tv": tv_n,
                "yahoo_screener": yahoo_n,
                "union": len(names),
            },
        },
        "rsi_source": "Yahoo Finance: yf.download 1h/1d/1wk/1mo; 2h resampled from 1h",
    }

    out = Path(args.out)
    atomic_write(out, json.dumps(payload, indent=2) + "\n", prefix=".liq_")
    if out.resolve() == PROD.resolve():
        atomic_write(PROD.with_name("liquid_data.done"), ts + "\n", prefix=".done_")

    print(json.dumps({
        "ok": True,
        "source": "Yahoo Finance",
        "universe_origin": origin,
        "universe": {"tv": tv_n, "yahoo_screener": yahoo_n, "union": len(names)},
        "universe_n": len(names),
        "count": len(rows),
        "dropped": dropped,
        "unrecognized_sample": unrecognized_names[:20],
        "industry_map": ind_stats,
        "unmapped_industries": unmapped_names,
        "quadrant_counts": counts,
        "quad_pct": quad_pct,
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
