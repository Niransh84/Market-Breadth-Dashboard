#!/usr/bin/env python3
"""Build the local RSI Market Breadth dashboard (review only — not published).

Usage:
    python3 /workspace/artifacts/rsi/build_rsi_dashboard.py

Reads production JSON from /workspace/artifacts/:
    qqq_data.json, liquid_data.json, crypto_data.json, etf_data.json
Writes:
    /workspace/artifacts/rsi/rsi_dashboard.html

Does not publish, does not modify /workspace/artifacts/market_breadth.html,
and does not message any bots. Re-run any time against whatever files are present.
Missing or null RSI is skipped in averages; a name missing rsi_w is excluded
from weekly-based counts and noted.

Focus-list sort: average of the six RSIs, nulls skipped (average over the
available timeframes only — e.g. 5 not 6 when rsi_m is null).
"""
from __future__ import annotations

import json
import math
import os
import sys
import tempfile
from collections import defaultdict
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from html import escape
from pathlib import Path
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
ART = Path("/workspace/artifacts")
OUT = HERE / "rsi_dashboard.html"
QC_OUT = HERE / "qc.json"
# Stable Nov 12 original (copied before tonight's Combine rewrite). Read-only reference.
REF_HTML = HERE / "market_breadth.nov12-ref.html"
ORIG_HTML = ART / "market_breadth.html"  # read-only; never written

TV_UP = "https://www.tradingview.com/chart/M0wj9TdJ/?symbol="
TV_DOWN = "https://www.tradingview.com/chart/NHRQIoVF/?symbol="

TABS = ["QQQ", "LIQUID", "CRYPTO", "ETF"]
TAB_LABEL = {"QQQ": "QQQ", "LIQUID": "LL", "CRYPTO": "Crypto", "ETF": "ETF"}
TAB_LONG = {
    "QQQ": "QQQ",
    "LIQUID": "Liquid Leaders",
    "CRYPTO": "Crypto",
    "ETF": "ETF",
}
SOURCES = {
    "QQQ": ART / "qqq_data.json",
    "LIQUID": ART / "liquid_data.json",
    "CRYPTO": ART / "crypto_data.json",
    "ETF": ART / "etf_data.json",
}

# Weekly (and daily) RSI zones. Edges: >=60 Bullish, <=40 Bearish, else Sideways.
ZN = ["Bullish", "Sideways", "Bearish"]
ZU, ZS, ZD = ZN
ZONE_CLS = {"Bullish": "q0", "Sideways": "qsw", "Bearish": "q3"}
ZONE_VAR = {"Bullish": "--mu", "Sideways": "--sw", "Bearish": "--md"}

TFS = ["1h", "2h", "4h", "d", "w"]          # buy/sell zone TFs (M never qualifies)
ALL_TFS = ["1h", "2h", "4h", "d", "w", "m"]
TF_LABEL = {"1h": "1h", "2h": "2h", "4h": "4h", "d": "D", "w": "W", "m": "M"}
NEXT_TF = {"1h": "2h", "2h": "4h", "4h": "d", "d": "w", "w": "m"}

# Trend-map 9-cell keys and colors (W weekly, D daily).
# HH both>=60 dark green; HM W>=60 D mid green; HL W>=60 D<=40 light yellow;
# MH W mid D>=60 light green; MM both mid gray; ML W mid D<=40 light red;
# LH W<=40 D>=60 light orange; LM W<=40 D mid light red; LL both<=40 dark red.
CELL_ORDER = ["HH", "HM", "HL", "MH", "MM", "ML", "LH", "LM", "LL"]
CELL_COLOR = {
    "HH": "#15803d",
    "HM": "#22c55e",
    "HL": "#fde047",
    "MH": "#86efac",
    "MM": "#94a3b8",
    "ML": "#fca5a5",
    "LH": "#fdba74",
    "LM": "#fca5a5",
    "LL": "#b91c1c",
}
CELL_LABEL = {
    "HH": "Both ≥60",
    "HM": "W ≥60 · D 40–60",
    "HL": "W ≥60 · D ≤40",
    "MH": "W 40–60 · D ≥60",
    "MM": "Both 40–60",
    "ML": "W 40–60 · D ≤40",
    "LH": "W ≤40 · D ≥60",
    "LM": "W ≤40 · D 40–60",
    "LL": "Both ≤40",
}


# ---- numeric helpers (JS-compatible where the dashboard displays a figure) --

def js_tofixed(x, n):
    """Number.prototype.toFixed: half away from zero (x>=0 here)."""
    return float(Decimal(x).quantize(Decimal(1).scaleb(-n), rounding=ROUND_HALF_UP))


def js_round(x):
    return math.floor(x + 0.5)


def js_pct_label(pct):
    """Match dashboard By Industry text: `${+(raw.toFixed(1))}%`."""
    if pct == int(pct):
        return "%d%%" % int(pct)
    return "%.1f%%" % pct


def safe_float(v):
    try:
        if v is None or v is False or v is True:
            return None
        f = float(v)
        if not math.isfinite(f):
            return None
        return f
    except (TypeError, ValueError):
        return None


def rsi_zone(v):
    """>=60 Bullish, <=40 Bearish, 40<v<60 Sideways. None if missing."""
    if v is None:
        return None
    if v >= 60:
        return ZU
    if v <= 40:
        return ZD
    return ZS


def cell_key(w, d):
    if w is None or d is None:
        return None
    wx = "H" if w >= 60 else ("L" if w <= 40 else "M")
    dx = "H" if d >= 60 else ("L" if d <= 40 else "M")
    return wx + dx


def candle_side(open_v, close_v):
    """'G' green, 'R' red, 'D' doji/flat, None if missing."""
    if open_v is None or close_v is None:
        return None
    if close_v > open_v:
        return "G"
    if close_v < open_v:
        return "R"
    return "D"


def avg_available(values):
    """Average of non-null values. Returns (avg, n_used) or (None, 0).

    Focus-list sort uses this over the six RSI timeframes: a null (e.g. rsi_m
    on a new listing) is skipped, and the average is over the remaining TFs
    (5, not 6).
    """
    xs = [v for v in values if v is not None]
    if not xs:
        return None, 0
    return sum(xs) / len(xs), len(xs)


# ---- load / normalize -------------------------------------------------------

def extract_raw_rows(raw):
    if not isinstance(raw, dict):
        return []
    for key in ("tickers", "rows", "data", "items"):
        v = raw.get(key)
        if isinstance(v, list) and v and all(isinstance(x, dict) for x in v):
            return v
    return []


def has_any_rsi(row):
    return any(safe_float(row.get("rsi_" + tf)) is not None for tf in ALL_TFS)


def normalize_ticker(row, tab):
    if not isinstance(row, dict):
        return None
    is_crypto = tab == "CRYPTO"
    if is_crypto:
        ticker = row.get("short_name") or row.get("ticker") or row.get("name")
    elif tab in ("QQQ", "ETF"):
        ticker = row.get("ticker") or row.get("name") or row.get("symbol")
    else:
        ticker = row.get("ticker") or row.get("name") or row.get("symbol")
    if isinstance(ticker, str) and ":" in ticker and tab != "CRYPTO":
        ticker = ticker.split(":")[-1]
    if not ticker:
        return None
    ticker = str(ticker)

    name = row.get("description") or row.get("name") or ticker
    if is_crypto and row.get("name") and row.get("name") != ticker:
        name = row.get("name")

    industry = row.get("industry")
    if not industry and isinstance(row.get("categories"), list) and row["categories"]:
        industry = row["categories"][0]
    if not industry:
        industry = row.get("sector") or "Unclassified"
    industry = str(industry)

    mcap = safe_float(
        row.get("mcap")
        if row.get("mcap") is not None
        else row.get("market_cap_basic")
        if row.get("market_cap_basic") is not None
        else row.get("market_cap")
        if row.get("market_cap") is not None
        else row.get("market_cap_calc")
    )
    volume = safe_float(row.get("volume") if row.get("volume") is not None
                        else row.get("average_volume_60d_calc"))

    symbol = row.get("symbol")
    if not symbol:
        if is_crypto:
            symbol = ("CRYPTO:%sUSD" % ticker) if not str(ticker).endswith("USD") else ("CRYPTO:%s" % ticker)
        else:
            symbol = ticker
    symbol = str(symbol)

    close = safe_float(row.get("close")) or 0.0

    out = {
        "ticker": ticker,
        "name": str(name),
        "close": close,
        "industry": industry,
        "mcap": float(mcap) if mcap is not None else 0.0,
        "volume": float(volume) if volume is not None else 0.0,
        "has_mcap": mcap is not None and mcap > 0,
        "symbol": symbol,
        "is_crypto": is_crypto,
        "is_top15": False,
        "quad": None,          # weekly RSI zone, or None if rsi_w missing
        "rsi_d": None,
        "rsi_w": None,
        "signal": False,
    }
    for tf in ALL_TFS:
        out["rsi_" + tf] = safe_float(row.get("rsi_" + tf))
        out["open_" + tf] = safe_float(row.get("open_" + tf))
        out["close_" + tf] = safe_float(row.get("close_" + tf))
    out["rsi_d"] = out["rsi_d"]
    out["rsi_w"] = out["rsi_w"]
    out["quad"] = rsi_zone(out["rsi_w"])
    # Daily signal (replaces ATR near-EMA dot). Crypto: RSI only, no candle.
    rd = out["rsi_d"]
    if out["quad"] == ZU and rd is not None and 40 <= rd <= 45:
        if is_crypto or candle_side(out["open_d"], out["close_d"]) == "G":
            out["signal"] = True
    elif out["quad"] == ZD and rd is not None and 55 <= rd <= 60:
        if is_crypto or candle_side(out["open_d"], out["close_d"]) == "R":
            out["signal"] = True
    # Average of available RSIs (nulls skipped) — used for Focus sort and QC.
    avg, n_used = avg_available([out["rsi_" + tf] for tf in ALL_TFS])
    out["rsi_avg"] = avg
    out["rsi_avg_n"] = n_used
    return out


def ensure_top15(tickers, tab):
    """Top 15 by market cap; ETFs fall back to volume when mcap is missing."""
    for t in tickers:
        t["is_top15"] = False
    if tab == "ETF":
        def key(t):
            if t.get("has_mcap"):
                return (1, t["mcap"])
            return (0, t.get("volume") or 0)
    else:
        def key(t):
            return t.get("mcap") or 0
    ranked = sorted(tickers, key=key, reverse=True)
    for t in ranked[:15]:
        t["is_top15"] = True


def load_tab(tab):
    path = SOURCES[tab]
    info = {
        "tab": tab,
        "path": str(path),
        "exists": path.exists(),
        "has_rsi": False,
        "missing_rsi_w": [],
        "missing_rsi_fields": {},
        "timestamp": None,
        "stale_file": False,
        "note": "",
        "tickers": [],
        "total": 0,
        "n_weekly": 0,
    }
    if not path.exists():
        info["note"] = "file missing"
        return info
    try:
        raw = json.loads(path.read_text())
    except Exception as ex:
        info["note"] = "unreadable JSON: %s" % ex
        return info
    ts = raw.get("timestamp") or raw.get("generated_at") or raw.get("updated_at")
    info["timestamp"] = ts
    rows = extract_raw_rows(raw)
    tickers = []
    for r in rows:
        nt = normalize_ticker(r, tab)
        if nt:
            tickers.append(nt)
    ensure_top15(tickers, tab)
    info["tickers"] = tickers
    info["total"] = len(tickers)
    info["n_weekly"] = sum(1 for t in tickers if t["quad"] is not None)
    info["missing_rsi_w"] = [t["ticker"] for t in tickers if t["quad"] is None]
    info["has_rsi"] = any(has_any_rsi(t) or t["quad"] is not None for t in tickers)
    # Per-field null counts (for QC / notes)
    for tf in ALL_TFS:
        k = "rsi_" + tf
        info["missing_rsi_fields"][k] = [t["ticker"] for t in tickers if t.get(k) is None]
        if tab != "CRYPTO":
            info["missing_rsi_fields"]["open_" + tf] = [
                t["ticker"] for t in tickers if t.get("open_" + tf) is None
            ]
            info["missing_rsi_fields"]["close_" + tf] = [
                t["ticker"] for t in tickers if t.get("close_" + tf) is None
            ]
    if not info["has_rsi"]:
        info["note"] = "no RSI fields in this file"
        info["stale_file"] = True
    elif info["missing_rsi_w"]:
        info["note"] = "%d name(s) missing weekly RSI (excluded from weekly counts): %s" % (
            len(info["missing_rsi_w"]),
            ", ".join(info["missing_rsi_w"][:12])
            + ("…" if len(info["missing_rsi_w"]) > 12 else ""),
        )
    return info


# ---- tab-level calculations -------------------------------------------------

def dial_value(tickers, mcap=False):
    """Average weekly RSI of names that have rsi_w. Nulls skipped.

    Equal: simple mean. Mcap: market-cap-weighted mean (names with mcap>0).
    Returns (value_or_None, n_used).
    """
    if mcap:
        pairs = [(t["rsi_w"], t["mcap"]) for t in tickers
                 if t["rsi_w"] is not None and (t.get("mcap") or 0) > 0]
        tw = sum(m for _, m in pairs)
        if tw <= 0 or not pairs:
            return dial_value(tickers, mcap=False)
        return sum(v * m for v, m in pairs) / tw, len(pairs)
    xs = [t["rsi_w"] for t in tickers if t["rsi_w"] is not None]
    if not xs:
        return None, 0
    return sum(xs) / len(xs), len(xs)


def breadth_mix(tickers, mcap=False):
    """Share of names by weekly RSI zone. Names missing rsi_w excluded."""
    weekly = [t for t in tickers if t["quad"] is not None]
    counts = {z: 0 for z in ZN}
    if mcap:
        tm = sum((t.get("mcap") or 0) for t in weekly)
        weights = {z: 0.0 for z in ZN}
        for t in weekly:
            if tm > 0 and t.get("mcap"):
                weights[t["quad"]] += t["mcap"] / tm
        pct = {z: js_tofixed(weights[z] * 100, 1) if weekly else 0.0 for z in ZN}
        # Keep raw counts unweighted for the "N names" label
        for t in weekly:
            counts[t["quad"]] += 1
        return pct, counts, len(weekly)
    n = len(weekly) or 1
    for t in weekly:
        counts[t["quad"]] += 1
    pct = {z: js_tofixed(counts[z] / (len(weekly) or 1) * 100, 1) if weekly else 0.0 for z in ZN}
    return pct, counts, len(weekly)


def trend_map_counts(tickers):
    """9-cell counts for names with both rsi_w and rsi_d. % of that denominator."""
    pts = [t for t in tickers if t["rsi_w"] is not None and t["rsi_d"] is not None]
    counts = {k: 0 for k in CELL_ORDER}
    for t in pts:
        k = cell_key(t["rsi_w"], t["rsi_d"])
        if k:
            counts[k] += 1
    n = len(pts)
    pct = {k: (js_tofixed(counts[k] / n * 100, 1) if n else 0.0) for k in CELL_ORDER}
    return counts, pct, n


def group_industries(tickers):
    """Port of original groupIndustries, over weekly RSI zones.

    Names missing rsi_w are excluded. Dominant-zone share =
    count_in_dominant / industry_size * 100, toFixed(1).
    Tie-break adapted from the original 4-quadrant rule: if the max is tied,
    prefer the side (Bullish vs Bearish) with more names; if those are equal,
    prefer Sideways, else the first zone in ZN.
    """
    m = {}
    for t in tickers:
        if t["quad"] is None:
            continue
        m.setdefault(t.get("industry") or "Unclassified", []).append(t)
    out = {}
    for ind, names in m.items():
        c = {z: sum(1 for t in names if t["quad"] == z) for z in ZN}
        mx = max(c.values())
        tied = [z for z in ZN if c[z] == mx]
        d = tied[0]
        if len(tied) > 1:
            bu, be = c[ZU], c[ZD]
            if be > bu:
                d = ZD if ZD in tied else (ZS if ZS in tied else tied[0])
            elif bu > be:
                d = ZU if ZU in tied else (ZS if ZS in tied else tied[0])
            else:
                d = ZS if ZS in tied else tied[0]
        raw = c[d] / len(names) * 100
        pct = js_tofixed(raw, 1)
        out[ind] = {
            "dominant": d,
            "pct": pct,
            "display": js_pct_label(pct),
            "count": len(names),
            "counts": c,
            "names": names,
        }
    return out


# ---- Focus eligibility ------------------------------------------------------

def tf_qualifies(t, tf, side):
    """Buy-zone (side='long') or sell-zone (side='short') on one timeframe.

    Long: RSI 40–50 inclusive and next higher TF RSI >= 60 (no candle check).
    Short is the mirror (50–60, next <= 40). Candle is shown as a marker only.
    M never qualifies as the zone TF. Missing RSI on this or next TF → no.
    """
    if tf not in TFS:
        return False
    v = t.get("rsi_" + tf)
    nv = t.get("rsi_" + NEXT_TF[tf])
    if v is None or nv is None:
        return False
    is_crypto = t.get("is_crypto")
    if side == "long":
        if not (40 <= v <= 50):
            return False
        return nv >= 60
    else:
        if not (50 <= v <= 60):
            return False
        return nv <= 40


def focus_side(t, side):
    """Long: at least one of D, W, M >= 60 AND at least one buy-zone TF.
    Short: at least one of D, W, M <= 40 AND at least one sell-zone TF.
    """
    moms = [t.get("rsi_d"), t.get("rsi_w"), t.get("rsi_m")]
    if side == "long":
        if not any(v is not None and v >= 60 for v in moms):
            return []
        return [tf for tf in TFS if tf_qualifies(t, tf, "long")]
    else:
        if not any(v is not None and v <= 40 for v in moms):
            return []
        return [tf for tf in TFS if tf_qualifies(t, tf, "short")]


def build_focus(datasets):
    """Per-tab Long (Up) and Short (Down) lists, sorted by avg RSI desc.

    Average skips nulls: if rsi_m (or any TF) is null, average over the
    available timeframes only (e.g. 5 not 6). Names with no qualifying zone
    are excluded.
    """
    lists = {}
    for tab in TABS:
        tk = datasets[tab]["tickers"]
        G = group_industries(tk)
        for side, key in (("long", "Up"), ("short", "Down")):
            rows = []
            for t in tk:
                zones = focus_side(t, side)
                if not zones:
                    continue
                ind = t.get("industry") or "Unclassified"
                g = G.get(ind) or {"display": "—", "pct": 0, "count": 0, "dominant": None}
                tv = (TV_UP if side == "long" else TV_DOWN) + quote(t["symbol"], safe="")
                rows.append({
                    "tab": tab,
                    "ticker": t["ticker"],
                    "name": t["name"],
                    "symbol": t["symbol"],
                    "industry": ind,
                    "zones": zones,
                    "candle_ok": [tf for tf in zones if candle_side(t.get("open_" + tf), t.get("close_" + tf)) == ("G" if side == "long" else "R")],
                    "side": side,
                    "rsi": {tf: t.get("rsi_" + tf) for tf in ALL_TFS},
                    "rsi_avg": t["rsi_avg"],
                    "rsi_avg_n": t["rsi_avg_n"],
                    "tv_url": tv,
                    "tab_pct": g["display"],
                    "tab_pct_num": g["pct"],
                    "tab_size": g["count"],
                })
            # Highest average first; ties by ticker. Null avg sorts last.
            # rsi_avg already skips null TFs (see avg_available).
            rows.sort(key=lambda r: (
                0 if r["rsi_avg"] is not None else 1,
                -(r["rsi_avg"] if r["rsi_avg"] is not None else 0),
                r["ticker"],
            ))
            lists["%s_%s" % (tab, key)] = rows
    return lists


# ---- timestamps -------------------------------------------------------------

def parse_iso(iso):
    if not iso:
        return None
    try:
        return datetime.fromisoformat(str(iso))
    except Exception:
        return None


def fmt_ts(iso, seconds=True):
    d = parse_iso(iso)
    if d is None:
        return escape(str(iso or "n/a"))
    off = d.utcoffset()
    z = {-6: "CST", -5: "CDT"}.get(int(off.total_seconds() // 3600) if off is not None else 99, "")
    h12 = d.hour % 12 or 12
    if seconds:
        return "%s %d, %d %d:%02d:%02d %s %s" % (
            d.strftime("%b"), d.day, d.year, h12, d.minute, d.second,
            "AM" if d.hour < 12 else "PM", z,
        )
    return "%s %d, %d:%02d %s %s" % (
        d.strftime("%b"), d.day, h12, d.minute,
        "AM" if d.hour < 12 else "PM", z,
    )


def fmt_ts_short(iso):
    return fmt_ts(iso, seconds=False)


# ---- CSS --------------------------------------------------------------------

def extract_css():
    """Pull original (and Focus) CSS from the stable Nov 12 snapshot, read-only."""
    src = REF_HTML if REF_HTML.exists() else ORIG_HTML
    text = src.read_text(encoding="utf-8")
    s = text.find("<style>")
    e = text.find("/*FOCUS_CSS_START*/")
    if s < 0 or e < 0:
        raise SystemExit("could not extract CSS from %s" % src)
    base = text[s + len("<style>"):e]
    fs = text.find("/*FOCUS_CSS_START*/")
    fe = text.find("/*FOCUS_CSS_END*/")
    focus = text[fs:fe + len("/*FOCUS_CSS_END*/")]
    extras = r"""
/* RSI dashboard extras — 3 weekly-RSI zones, 9-cell map, Focus dots */
:root{--sw:#64748b;--sw-t:#e8edf3}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--sw:#94a3b8;--sw-t:#1e293b}}
:root[data-theme="dark"]{--sw:#94a3b8;--sw-t:#1e293b}
.qsw{--c:var(--sw);--t:var(--sw-t)}
.groups{grid-template-columns:repeat(3,minmax(0,1fr))}
@media (max-width:1280px){.groups{grid-template-columns:repeat(3,minmax(0,1fr))}}
@media (max-width:780px){.groups{grid-template-columns:minmax(0,1fr)}}
#rsi-note{display:none;margin-top:4px;font-size:11px;color:var(--sd)}
#focusView table.fl th.tf,#focusView table.fl td.tf{text-align:center;width:3.4em;padding-left:4px;padding-right:4px}
#focusView .fl-rsi{display:inline-flex;align-items:center;justify-content:center;min-width:28px;height:28px;padding:0 3px;border-radius:50%;font-size:10px;font-weight:700;font-variant-numeric:tabular-nums;line-height:1;position:relative;vertical-align:middle}
#focusView .fl-rsi.z-bull{background:var(--mu);color:#fff}
#focusView .fl-rsi.z-side{background:#94a3b8;color:#0f172a}
#focusView .fl-rsi.z-bear{background:var(--md);color:#fff}
#focusView .fl-rsi.z-null{background:var(--line);color:var(--mut)}
#focusView .fl-rsi.zone-ring{box-shadow:0 0 0 2px var(--sf),0 0 0 4.5px var(--hi)}
#focusView .fl-cdot{display:block;width:7px;height:7px;border-radius:50%;margin:5px auto 0}
#focusView .fl-cdot.cd-g{background:#16a34a}
#focusView .fl-cdot.cd-r{background:#dc2626}
#focusView .sec-label:first-of-type{margin-top:8px}
#focusView table.fl .tkc{padding-right:12px}
#focusView .dial-val{font-variant-numeric:tabular-nums}
"""
    return base + focus + extras



# ---- HTML rendering ---------------------------------------------------------

E = lambda s: escape(str(s), quote=True)


def rsi_dot_html(value, ring=False, cdot=None):
    if value is None:
        return '<span class="fl-rsi z-null" title="n/a">—</span>'
    z = rsi_zone(value)
    cls = {"Bullish": "z-bull", "Sideways": "z-side", "Bearish": "z-bear"}[z]
    if ring:
        cls += " zone-ring"
    shown = js_round(value)
    title = "%.2f · %s" % (value, z) + (" · zone" if ring else "")
    if cdot:
        title += " · %s candle" % ("green" if cdot == "G" else "red")
    span = '<span class="fl-rsi %s" title="%s">%d</span>' % (cls, E(title), shown)
    if cdot:
        span += '<span class="fl-cdot %s"></span>' % ("cd-g" if cdot == "G" else "cd-r")
    return span


def chips_html(rows):
    if not rows:
        return '<div class="fl-ind-counts" hidden></div>\n      '
    c = {}
    meta = {}
    for r in rows:
        i = r["industry"]
        c[i] = c.get(i, 0) + 1
        meta[i] = (r["tab_pct"], r["tab_pct_num"], r["tab_size"])
    items = []
    for ind, n in c.items():
        disp, pct, size = meta[ind]
        items.append((pct, n, ind, disp, size))
    items.sort(key=lambda x: (-x[0], -x[1], x[2].casefold()))
    parts = []
    for _pct, n, ind, disp, size in items:
        parts.append(
            '<button type="button" class="fl-chip" data-industry="%s" data-count="%d" '
            'data-tab-pct="%s" data-tab-size="%d" aria-pressed="false" '
            'aria-label="Filter Focus List by %s">'
            '<span class="fl-chip-name">%s</span>'
            '<span class="fl-chip-pct">%s</span>'
            '<span class="fl-chip-counts">· <b class="fl-chip-n">%d</b> '
            '<span class="fl-chip-size">(%d)</span></span></button>'
            % (E(ind), n, E(disp), size, E(ind), E(ind), E(disp), n, size)
        )
    return '<div class="fl-ind-counts" aria-label="Industry counts">%s</div>\n      ' % "".join(parts)


def row_html(r, vis_n, focus_n):
    ind_label = "%s %s · %d (%d)" % (E(r["industry"]), E(r["tab_pct"]), focus_n, r["tab_size"])
    dots = "".join(
        '<td class="tf">%s</td>' % rsi_dot_html(r["rsi"][tf], ring=(tf in r["zones"]), cdot=(("G" if r["side"] == "long" else "R") if tf in r.get("candle_ok", []) else None))
        for tf in ALL_TFS
    )
    return (
        '<tr data-industry="%s">\n'
        '              <td class="fl-num">%d</td>\n'
        '              <td class="tkc"><a href="%s" target="_blank" rel="noopener">%s</a></td>\n'
        '              <td class="ind" title="%s" data-tab-pct="%s" data-tab-size="%d">'
        '%s %s · <span class="fl-ind-n">%d</span> (%d)</td>\n'
        '              %s\n'
        '            </tr>'
    ) % (
        E(r["industry"]), vis_n,
        E(r["tv_url"]), E(r["ticker"]),
        ind_label, E(r["tab_pct"]), r["tab_size"],
        E(r["industry"]), E(r["tab_pct"]), focus_n, r["tab_size"],
        dots,
    )


HEAD = (
    '<th class="fl-num">#</th><th>Ticker</th><th>Industry</th>'
    + "".join('<th class="tf">%s</th>' % TF_LABEL[tf] for tf in ALL_TFS)
)


def section_html(tab, side, rows):
    key = "%s_%s" % (tab, side)
    n = len(rows)
    title = "%s %s" % (TAB_LABEL[tab], "Up" if side == "Up" else "Down")
    qcls = "up-sec q0" if side == "Up" else "dn-sec q3"
    sub = (
        '<span class="fl-list-n">%d %s</span> · sorted by average RSI '
        "(nulls skipped) · highest first"
        % (n, "name" if n == 1 else "names")
    )
    if n == 0:
        body = (
            '<tr class="fl-empty-base"><td colspan="9" class="empty">'
            "No names in this list</td></tr>"
        )
    else:
        # focus_n = count of this industry in this list (for initial render)
        c = {}
        for r in rows:
            c[r["industry"]] = c.get(r["industry"], 0) + 1
        body = "\n".join(row_html(r, i + 1, c[r["industry"]]) for i, r in enumerate(rows))
    return (
        '<section class="panel sec list-sec %s" data-fl-list="%s" data-fl-total="%d">\n'
        '      <div class="ph"><h2>%s</h2>\n'
        '        <span class="sub">%s</span>\n'
        "      </div>\n"
        "      %s"
        '<div class="table-wrap"><table class="fl"><thead><tr>\n'
        "      %s\n"
        "    </tr></thead><tbody>%s</tbody></table></div>\n"
        "</section>\n"
        % (qcls, key, n, E(title), sub, chips_html(rows), HEAD, body)
    )


def focus_view_html(datasets, lists, qc):
    # Industry dropdown: Focus industries only (union of all 8 lists), alpha.
    inds = sorted({r["industry"] for rows in lists.values() for r in rows}, key=str.casefold)
    opts = '<option value="">All industries</option>' + "".join(
        '<option value="%s">%s</option>' % (E(i), E(i)) for i in inds
    )
    # Tab dials and lists: QQQ, LL, ETF, Crypto (spec list order)
    dial_order = ["QQQ", "LIQUID", "ETF", "CRYPTO"]
    dial_rows = []
    for tab in dial_order:
        ev = qc["tabs"][tab]
        dv = ev["dial"]
        label = ev["dial_zone"] or "n/a"
        color = ZONE_VAR.get(ev["dial_zone"], "--mut")
        shown = "—" if dv is None else "%.1f" % dv
        note = ""
        if not ev["has_rsi"]:
            note = " · no RSI in file"
        elif ev["missing_rsi_w"]:
            note = " · %d missing rsi_w" % ev["missing_rsi_w"]
        ts = fmt_ts(datasets[tab]["timestamp"])
        dial_rows.append(
            '<div class="kr" style="border:0;padding:4px 0">'
            '<i style="background:var(%s)"></i>'
            '<span>%s<small>Weekly RSI · %s%s</small></span>'
            '<b class="dial-val" style="color:var(%s)">%s</b></div>'
            % (color, TAB_LONG[tab], ts, note, color, shown)
        )
    n_focus = sum(len(v) for v in lists.values())
    meta_parts = []
    for tab in dial_order:
        ev = qc["tabs"][tab]
        miss = ev["missing_rsi_fields"].get("rsi_m") or 0
        extra = ""
        if not ev["has_rsi"]:
            extra = " · <span style=\"color:var(--sd)\">no RSI</span>"
        elif miss:
            extra = " · rsi_m null %d" % miss
        meta_parts.append("%s %s%s" % (TAB_LABEL[tab], fmt_ts(datasets[tab]["timestamp"]), extra))
    # Layout: all Up (Long) first in QQQ, LL, ETF, Crypto order, then all Down.
    up_order = ["QQQ", "LIQUID", "ETF", "CRYPTO"]
    sections = ['<div class="sec-label">Up (Long)</div>\n']
    for tab in up_order:
        sections.append(section_html(tab, "Up", lists[tab + "_Up"]))
    sections.append('<div class="sec-label">Down (Short)</div>\n')
    for tab in up_order:
        sections.append(section_html(tab, "Down", lists[tab + "_Down"]))

    footer = (
        '<section class="panel sec">\n'
        '  <div class="footer-note">\n'
        "    RSI(14) zones: ≥60 Bullish · 40–60 Sideways · ≤40 Bearish. "
        "Dial and Breadth Mix use weekly RSI. Trend map is weekly (X) vs daily (Y), "
        "lines at 40 and 60. Focus Long: at least one of D, W or M at ≥60, and a "
        "buy-zone TF (1h, 2h, 4h, D or W — M never) with RSI 40–50 "
        "and the next higher TF at ≥60 (small green dot under the ring = green candle). Short is the mirror (≤40 momentum, RSI 50–60, "
        "next TF ≤40; small red dot = red candle). Crypto has no candle dot. "
        "Lists are sorted by the average of the six RSIs, nulls skipped "
        "(average over available timeframes only), highest first. "
        "This is a local review build and has not been published.\n"
        "    <div style=\"margin-top:4px\">%s</div>\n"
        "  </div>\n"
        "</section>\n"
        % " · ".join(meta_parts)
    )
    return (
        '<!--FOCUS_VIEW_START-->\n'
        '<div id="focusView">\n'
        '<section class="panel dial-panel">\n'
        '  <div class="ph"><h2>Tab dials (weekly RSI)</h2>'
        '<span class="sub">Average weekly RSI of each tab · single dial, equal weight</span>'
        '<label class="fl-ind-filter" for="fl-industry-filter">Industry'
        '<select id="fl-industry-filter" aria-label="Filter Focus List by industry">%s</select>'
        '</label></div>\n'
        "  %s\n"
        '  <div class="sub fl-meta">Focus List · <b>%d</b> names · QQQ / LL / ETF / Crypto · '
        "Up then Down</div>\n"
        "</section>\n\n"
        "%s"
        "%s"
        "</div>\n"
        "<!--FOCUS_VIEW_END-->"
        % (opts, "\n  ".join(dial_rows), n_focus, "".join(sections), footer)
    )


def datasets_for_js(datasets):
    """Compact per-tab payload the front-end render() consumes."""
    out = {}
    for tab in TABS:
        info = datasets[tab]
        tickers = []
        for t in info["tickers"]:
            tickers.append({
                "ticker": t["ticker"],
                "name": t["name"],
                "close": t["close"],
                "industry": t["industry"],
                "mcap": t["mcap"],
                "volume": t["volume"],
                "symbol": t["symbol"],
                "is_top15": t["is_top15"],
                "is_crypto": t["is_crypto"],
                "quad": t["quad"],
                "rsi_d": t["rsi_d"],
                "rsi_w": t["rsi_w"],
                "rsi_m": t["rsi_m"],
                "rsi_1h": t["rsi_1h"],
                "rsi_2h": t["rsi_2h"],
                "rsi_4h": t["rsi_4h"],
                "open_d": t["open_d"],
                "close_d": t["close_d"],
                "signal": t["signal"],
            })
        out[tab] = {
            "tickers": tickers,
            "total": info["total"],
            "n_weekly": info["n_weekly"],
            "timestamp": info["timestamp"],
            "has_rsi": info["has_rsi"],
            "missing_rsi_w": info["missing_rsi_w"],
            "note": info["note"],
        }
    return out


def latest_ts(datasets):
    times = [parse_iso(datasets[t]["timestamp"]) for t in TABS]
    times = [t for t in times if t is not None]
    if not times:
        return None
    return max(times).isoformat()


# ---- front-end JS (port of original render/plot/groupIndustries to RSI) ----

MAIN_JS = r"""
let current = "QQQ";
let TICKERS = DATASETS.QQQ.tickers;
let searchTerm = "";
const Q=[["Bullish","q0","--mu"],["Sideways","qsw","--sw"],["Bearish","q3","--md"]];
const QN=Q.map(q=>q[0]);
const CELLS=__CELLS__;
let sel=null;
const $=id=>document.getElementById(id);
const cv=n=>getComputedStyle(document.documentElement).getPropertyValue(n).trim();
const esc=s=>String(s).replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const hexA=(h,a)=>{h=h.replace("#","");return `rgba(${parseInt(h.slice(0,2),16)},${parseInt(h.slice(2,4),16)},${parseInt(h.slice(4,6),16)},${a})`};
const WK=t=>t.quad!==null&&t.quad!==undefined;   // has weekly RSI zone
const r1=v=>v===null||v===undefined?"—":(+v).toFixed(1);
const r0=v=>v===null||v===undefined?"—":String(Math.round(v));
const cellKey=(w,d)=>{if(w==null||d==null)return null;const a=w>=60?"H":w<=40?"L":"M",b=d>=60?"H":d<=40?"L":"M";return a+b};

// Port of original groupIndustries() over weekly RSI zones (names missing rsi_w excluded).
function groupIndustries(tk){
  const m=new Map();tk.filter(WK).forEach(t=>{const k=t.industry||"Unclassified";(m.get(k)||m.set(k,[]).get(k)).push(t)});
  const g=Object.fromEntries(QN.map(q=>[q,[]]));
  m.forEach((names,industry)=>{
    const c=Object.fromEntries(QN.map(q=>[q,names.filter(t=>t.quad===q).length]));
    const mx=Math.max(...Object.values(c));let tied=QN.filter(q=>c[q]===mx),d=tied[0];
    if(tied.length>1){
      const bu=c["Bullish"],be=c["Bearish"];
      if(be>bu){d=tied.includes("Bearish")?"Bearish":(tied.includes("Sideways")?"Sideways":tied[0])}
      else if(bu>be){d=tied.includes("Bullish")?"Bullish":(tied.includes("Sideways")?"Sideways":tied[0])}
      else d=tied.includes("Sideways")?"Sideways":tied[0];
    }
    g[d].push({industry,names,count:names.length,pct:+(c[d]/names.length*100).toFixed(1)});
  });
  return g;
}

// Gauge: 0–100 RSI scale, bands Bearish 0–40, Sideways 40–60, Bullish 60–100.
function zoneOf(v){return v===null?-1:v>=60?0:v<=40?2:1}
function drawGauge(v){
  const cx=120,cy=118,r=90,P=(x,rad)=>{const a=x/100*Math.PI;return[cx-rad*Math.cos(a),cy-rad*Math.sin(a)]};
  const z=zoneOf(v),zc=z<0?"var(--mut)":`var(${Q[z][2]})`;
  const bands=[[0,40,2],[40,60,1],[60,100,0]];
  let s="";
  bands.forEach(([lo,hi,qi])=>{
    const a=lo+.8,b=hi-.8,[x1,y1]=P(a,r),[x2,y2]=P(b,r),large=(b-a)>100?1:0;
    s+=`<path d="M${x1} ${y1}A${r} ${r} 0 ${large} 1 ${x2} ${y2}" fill="none" stroke="var(${Q[qi][2]})" stroke-width="16" opacity="${qi===z?1:.28}"${qi===z?` style="filter:drop-shadow(0 0 6px var(${Q[qi][2]}))"`:""}/>`;
  });
  [0,40,60,100].forEach(t=>{const[x,y]=P(t,r+17);s+=`<text x="${x}" y="${y}" text-anchor="middle" dominant-baseline="middle" font-size="10" fill="var(--mut)">${t}</text>`});
  const vv=v===null?50:v;
  s+=`<g class="nd" style="transform-origin:${cx}px ${cy}px;transform:rotate(${(vv-50)*1.8}deg)"><line x1="${cx}" y1="${cy}" x2="${cx}" y2="${cy-(r-22)}" stroke="var(--ink)" stroke-width="3.5" stroke-linecap="round"/></g><circle cx="${cx}" cy="${cy}" r="7" fill="var(--ink)"/><circle cx="${cx}" cy="${cy}" r="2.5" fill="var(--sf)"/>`;
  $("gauge").innerHTML=s;
  const label=z<0?"No RSI":QN[z];
  $("gv").innerHTML=`<b style="color:${zc}">${v===null?"—":v.toFixed(1)}</b><span style="--c:${zc}">${label}</span>`;
}

let weightMode = "equal"; // "equal" or "mcap"

function switchTab(idx) {
  document.getElementById("ll-note").style.display = idx === "LIQUID" ? "block" : "none";
  document.getElementById("crypto-note").style.display = idx === "CRYPTO" ? "block" : "none";
  const wt = document.getElementById("weightToggle");
  if (wt) wt.style.display = (idx === "ETF") ? "none" : "flex";
  current = idx;
  TICKERS = DATASETS[idx].tickers;
  document.querySelectorAll(".btn").forEach(b => b.classList.toggle("active", b.dataset.idx === idx));
  sel = null;
  render();
}

function render(){
  const W=TICKERS.filter(WK),total=TICKERS.length,nw=W.length,pct={};
  const useMcap = weightMode === "mcap" && current !== "ETF";
  let dial=null;
  if (useMcap) {
    const mw=W.filter(t=>t.mcap>0),tm=mw.reduce((s,t)=>s+t.mcap,0);
    if (tm>0){
      dial=mw.reduce((s,t)=>s+t.rsi_w*t.mcap,0)/tm;
      QN.forEach(q=>pct[q]=+(mw.filter(t=>t.quad===q).reduce((s,t)=>s+t.mcap,0)/tm*100).toFixed(1));
    }
  }
  if (dial===null) {
    dial = nw ? W.reduce((s,t)=>s+t.rsi_w,0)/nw : null;
    QN.forEach(q=>pct[q]=nw?+(W.filter(t=>t.quad===q).length/nw*100).toFixed(1):0);
  }
  const D=DATASETS[current];
  const miss=total-nw;
  const note=!D.has_rsi?" · <span style=\"color:var(--sd)\">no RSI in source file</span>":(miss?` · <span style="color:var(--sd)">${miss} missing weekly RSI (excluded)</span>`:"");
  $("sub").innerHTML=`Weekly RSI zones · Weekly vs daily RSI · <span style="color:var(--hi);font-weight:700;font-size:14px;">${total}</span> names${current==="LIQUID" ? " (Liquid Leaders)" : current==="CRYPTO" ? " (Crypto)" : ""} · Data ${esc(TS[current]||"n/a")}${note}`;
  drawGauge(dial===null?null:dial);
  $("stack").innerHTML=Q.map(q=>`<i class="${q[1]}" style="width:${pct[q[0]]}%" title="${q[0]} ${pct[q[0]]}%"></i>`).join("");
  $("kpis").innerHTML=Q.map(q=>{
    const n=W.filter(t=>t.quad===q[0]).length;
    if (useMcap) {
      const tm=W.reduce((s,t)=>s+(t.mcap||0),0);
      const wCount=W.filter(t=>t.quad===q[0]).reduce((s,t)=>s+(tm?(t.mcap/tm)*nw:0),0);
      return `<div class="kr ${q[1]}"><i></i><span>${q[0]}<small>${wCount.toFixed(1)} wtd</small></span><b>${pct[q[0]]}%</b></div>`;
    }
    return `<div class="kr ${q[1]}"><i></i><span>${q[0]}<small>${n} names</small></span><b>${pct[q[0]]}%</b></div>`;
  }).join("");

  $("glance").innerHTML=Q.map(q=>{
    const a=W.filter(t=>t.quad===q[0]).sort((x,y)=>(y.rsi_d??-1)-(x.rsi_d??-1));
    return `<div class="${q[1]}"><div class="gh">${q[0]} <span>(${a.length})</span></div><div class="tiles">${a.map(t=>{
      const isMatch = searchTerm && t.ticker.toLowerCase().includes(searchTerm.toLowerCase());
      return `<a class="tile${sel&&t.industry!==sel?" dim":""}${isMatch?" hl":""}" href="https://www.tradingview.com/chart/M0wj9TdJ/?symbol=${encodeURIComponent(t.symbol||t.ticker)}" target="_blank" rel="noopener" title="${esc(t.name)} · ${esc(t.industry)} · W ${r1(t.rsi_w)} · D ${r1(t.rsi_d)}${t.signal?" · signal":""}">${t.ticker}${t.signal?'<i class="ndot"></i>':''}<small>${r1(t.rsi_d)}</small></a>`;
    }).join("")}</div></div>`}).join("");

  const gr=groupIndustries(TICKERS),gs=$("groups"),sc=[...gs.querySelectorAll(".g")].map(e=>e.scrollTop);
  gs.innerHTML=Q.map(q=>{
    const items=gr[q[0]].sort((a,b)=>b.pct-a.pct||b.count-a.count||a.industry.localeCompare(b.industry));
    return `<div class="g ${q[1]}"><h3>${q[0]} <span>${items.length} industries</span></h3>`+items.map(i=>
      `<div class="it${sel===i.industry?" sel":""}" data-ind="${encodeURIComponent(i.industry)}"><span>${esc(i.industry)} <em>${i.count} stk</em></span><b>${i.pct}%</b><div class="tk">${i.names.slice().sort((a,b)=>QN.indexOf(a.quad)-QN.indexOf(b.quad)||a.ticker.localeCompare(b.ticker)).map(t=>{
        const isMatch = searchTerm && t.ticker.toLowerCase().includes(searchTerm.toLowerCase());
        return `<span class="${Q[QN.indexOf(t.quad)][1]}${isMatch?" hl":""}">${t.ticker}${t.signal?'<i class="ndot"></i>':''}</span>`;
      }).join("")}</div></div>`).join("")+"</div>"}).join("");
  gs.querySelectorAll(".g").forEach((e,i)=>{if(sc[i])e.scrollTop=sc[i]});

  $("chipbox").innerHTML=sel?`<button class="chip" id="clr">${esc(sel)} ✕</button>`:`<span class="sub">All names</span>`;
  if($("clr"))$("clr").onclick=()=>{sel=null;render()};
  plot();
}

function plot(){
  const f0=sel?TICKERS.filter(t=>t.industry===sel):TICKERS;
  const f=f0.filter(t=>t.rsi_w!=null&&t.rsi_d!=null);
  const xs=f.map(t=>t.rsi_w),ys=f.map(t=>t.rsi_d);
  const x0=-2,x1=102,y0=-2,y1=102;
  const ink=cv("--ink"),mut=cv("--mut"),line=cv("--line"),hi=cv("--hi"),hl=cv("--hl"),sf=cv("--sf");
  const isMatch = t => searchTerm && t.ticker.toLowerCase().includes(searchTerm.toLowerCase());
  const tr={x:xs,y:ys,type:"scatter",mode:"markers+text",text:f.map(t=>(sel||t.is_top15||isMatch(t))?t.ticker:""),textposition:"top center",textfont:{size:10,color:ink},
    marker:{size:f.map(t=>isMatch(t)?14:(t.is_top15?10:7)),color:f.map(t=>isMatch(t)?hl:(t.is_top15?hi:mut)),opacity:.9,line:{width:1,color:sf},
      symbol:f.map(t=>sel&&t.signal?"circle-dot":"circle")},
    customdata:f.map(t=>`${t.ticker} · ${t.name}<br>${t.industry}<br>Weekly RSI: ${r1(t.rsi_w)} · Daily RSI: ${r1(t.rsi_d)}${t.signal?" · signal":""}`),hovertemplate:"%{customdata}<extra></extra>"};
  const n=f.length,cnt={};Object.keys(CELLS).forEach(k=>cnt[k]=0);
  f.forEach(t=>{const k=cellKey(t.rsi_w,t.rsi_d);if(k)cnt[k]++});
  const xb={L:[x0,40],M:[40,60],H:[60,x1]},yb={L:[y0,40],M:[40,60],H:[60,y1]};
  const shapes=[],ann=[];
  Object.keys(CELLS).forEach(k=>{
    const [a,b]=xb[k[0]],[c,d]=yb[k[1]];
    if(b<=a||d<=c)return;
    shapes.push({type:"rect",x0:a,x1:b,y0:c,y1:d,fillcolor:hexA(CELLS[k].color,.22),line:{width:0},layer:"below"});
    const p=n?+(cnt[k]/n*100).toFixed(1):0;
    ann.push({x:b-(b-a)*.04,y:d-(d-c)*.05,xanchor:"right",yanchor:"top",showarrow:false,text:`<b>${cnt[k]}</b> · ${p}%`,font:{size:11,color:ink},bgcolor:"rgba(255,255,255,.82)",borderpad:3});
  });
  [40,60].forEach(v=>{
    shapes.push({type:"line",x0:v,x1:v,y0:y0,y1:y1,line:{color:mut,width:1}});
    shapes.push({type:"line",x0:x0,x1:x1,y0:v,y1:v,line:{color:mut,width:1}});
  });
  Plotly.react("plot",[tr],{autosize:true,paper_bgcolor:"rgba(0,0,0,0)",plot_bgcolor:"rgba(0,0,0,0)",font:{family:"IBM Plex Sans,sans-serif",color:ink},
    xaxis:{title:{text:"Weekly RSI (14)",font:{size:11,color:mut}},range:[x0,x1],gridcolor:line,zeroline:false,tickvals:[0,20,40,60,80,100],tickfont:{size:10,color:mut}},
    yaxis:{title:{text:"Daily RSI (14)",font:{size:11,color:mut}},range:[y0,y1],gridcolor:line,zeroline:false,tickvals:[0,20,40,60,80,100],tickfont:{size:10,color:mut}},
    shapes:shapes,annotations:ann,
    margin:{t:8,b:44,l:52,r:12},hovermode:"closest",showlegend:false},{responsive:true,displayModeBar:false});
}

$("groups").addEventListener("click",e=>{const it=e.target.closest(".it");if(!it)return;const n=decodeURIComponent(it.dataset.ind);sel=sel===n?null:n;render()});
matchMedia("(prefers-color-scheme: dark)").addEventListener("change",render);
$("tickerSearch").addEventListener("input", e => {
  searchTerm = e.target.value.trim();
  render();
});
$("weightToggle").addEventListener("click", e => {
  const btn = e.target.closest(".wt-btn");
  if (!btn) return;
  weightMode = btn.dataset.mode;
  $("weightToggle").querySelectorAll(".wt-btn").forEach(b => {
    const on = b.dataset.mode === weightMode;
    b.classList.toggle("active", on);
    b.style.background = on ? "var(--hi)" : "transparent";
    b.style.color = on ? "#fff" : "var(--mut)";
    b.style.fontWeight = on ? "600" : "500";
  });
  render();
});
render();
"""

FOCUS_JS = r"""
(function(){
  if (typeof switchTab !== "function") return;
  const base = switchTab;
  const show = on => document.body.classList.toggle("focus-mode", on);
  window.switchTab = switchTab = function(idx){
    if (idx === "FOCUS") {
      show(true);
      ["ll-note","crypto-note"].forEach(id => { const e = document.getElementById(id); if (e) e.style.display = "none"; });
      const wt = document.getElementById("weightToggle"); if (wt) wt.style.display = "none";
      document.querySelectorAll(".btn").forEach(b => b.classList.toggle("active", b.dataset.idx === "FOCUS"));
      const s = document.getElementById("sub"); if (s) s.innerHTML = "Focus List \u00b7 <span style=\"color:var(--hi);font-weight:700;font-size:14px;\">__NFOCUS__</span> names \u00b7 QQQ / LL / ETF / Crypto \u00b7 Up &amp; Down";
      try { history.replaceState(null, "", "#focus"); } catch (e) {}
      return;
    }
    show(false);
    if (location.hash === "#focus") { try { history.replaceState(null, "", location.pathname + location.search); } catch (e) {} }
    return base(idx);
  };
  if (location.hash === "#focus") switchTab("FOCUS");
})();
(function(){
  const sel = document.getElementById("fl-industry-filter");
  if (!sel || sel.dataset.flBound === "1") return;
  sel.dataset.flBound = "1";
  const nameKey = function(chip){ return (chip.getAttribute("data-industry") || "").toLowerCase(); };
  const sortChips = function(container){
    const chips = Array.prototype.slice.call(container.querySelectorAll(".fl-chip"));
    chips.sort(function(a, b){
      const pa = parseFloat(a.getAttribute("data-tab-pct") || "0");
      const pb = parseFloat(b.getAttribute("data-tab-pct") || "0");
      if (pb !== pa) return pb - pa;
      const na = parseInt(a.getAttribute("data-count") || "0", 10);
      const nb = parseInt(b.getAttribute("data-count") || "0", 10);
      if (nb !== na) return nb - na;
      const ka = nameKey(a), kb = nameKey(b);
      if (ka < kb) return -1;
      if (ka > kb) return 1;
      return 0;
    });
    chips.forEach(function(ch){ container.appendChild(ch); });
  };
  const apply = function(){
    const val = sel.value;
    document.querySelectorAll("#focusView .list-sec").forEach(function(sec){
      const tbody = sec.querySelector("table.fl tbody");
      if (!tbody) return;
      const stale = tbody.querySelector("tr.fl-no-match");
      if (stale) stale.remove();
      const counts = {};
      let vis = 0;
      tbody.querySelectorAll("tr[data-industry]").forEach(function(tr){
        const ind = tr.getAttribute("data-industry") || "";
        const show = !val || ind === val;
        tr.hidden = !show;
        const num = tr.querySelector(".fl-num");
        if (show) { vis += 1; if (num) num.textContent = String(vis); counts[ind] = (counts[ind] || 0) + 1; }
        else if (num) { num.textContent = ""; }
      });
      const baseEmpty = tbody.querySelector("tr.fl-empty-base");
      if (baseEmpty) baseEmpty.hidden = !!val;
      if (vis === 0 && (val || !baseEmpty)) {
        const tr = document.createElement("tr");
        tr.className = "fl-no-match";
        const td = document.createElement("td");
        td.colSpan = 9;
        td.className = "empty";
        td.textContent = "No matches";
        tr.appendChild(td);
        tbody.appendChild(tr);
      }
      const total = parseInt(sec.getAttribute("data-fl-total") || "0", 10);
      const nEl = sec.querySelector(".fl-list-n");
      if (nEl) {
        const unit = vis === 1 ? "name" : "names";
        nEl.textContent = (!val || vis === total) ? (vis + " " + unit) : (vis + " of " + total + " names");
      }
      const box = sec.querySelector(".fl-ind-counts");
      if (box) {
        box.querySelectorAll(".fl-chip").forEach(function(ch){
          const ind = ch.getAttribute("data-industry") || "";
          const n = counts[ind] || 0;
          ch.setAttribute("data-count", String(n));
          const nb = ch.querySelector(".fl-chip-n");
          if (nb) nb.textContent = String(n);
          ch.hidden = n === 0;
          const on = !!val && ind === val;
          ch.classList.toggle("fl-chip-active", on);
          ch.setAttribute("aria-pressed", on ? "true" : "false");
        });
        sortChips(box);
        box.hidden = vis === 0;
      }
      tbody.querySelectorAll("tr[data-industry]").forEach(function(tr){
        const ind = tr.getAttribute("data-industry") || "";
        const n = counts[ind] || 0;
        const td = tr.querySelector("td.ind");
        if (!td) return;
        const nEl = td.querySelector(".fl-ind-n");
        if (nEl) nEl.textContent = String(n);
        const pct = td.getAttribute("data-tab-pct") || "";
        const size = td.getAttribute("data-tab-size") || "";
        td.setAttribute("title", ind + " " + pct + " · " + n + " (" + size + ")");
      });
    });
  };
  const setFilter = function(val){ sel.value = val; apply(); };
  const onChip = function(ch){
    const ind = ch.getAttribute("data-industry") || "";
    if (!ind) return;
    setFilter(sel.value === ind ? "" : ind);
  };
  const root = document.getElementById("focusView");
  if (root) {
    root.addEventListener("click", function(e){
      const ch = e.target.closest(".fl-chip");
      if (!ch || !root.contains(ch)) return;
      onChip(ch);
    });
    root.addEventListener("keydown", function(e){
      if (e.key !== "Enter" && e.key !== " ") return;
      const ch = e.target.closest(".fl-chip");
      if (!ch || !root.contains(ch)) return;
      e.preventDefault();
      onChip(ch);
    });
  }
  sel.addEventListener("change", apply);
})();
"""



# ---- QC + HTML assembly -----------------------------------------------------

def compute_qc(datasets, lists):
    tabs = {}
    for tab in TABS:
        info = datasets[tab]
        tk = info["tickers"]
        dial, n_dial = dial_value(tk, mcap=False)
        dial_m, n_dial_m = (None, 0) if tab == "ETF" else dial_value(tk, mcap=True)
        pct, counts, nw = breadth_mix(tk, mcap=False)
        tcounts, tpct, tn = trend_map_counts(tk)
        miss_fields = {k: len(v) for k, v in info["missing_rsi_fields"].items() if v}
        # Null-skip average samples (e.g. SPCX/HONA on QQQ: rsi_m null → avg of 5)
        null_avg = []
        for t in tk:
            if t["rsi_avg_n"] < 6 and t["rsi_avg_n"] > 0:
                nulls = [tf for tf in ALL_TFS if t.get("rsi_" + tf) is None]
                null_avg.append({
                    "ticker": t["ticker"],
                    "null_tfs": nulls,
                    "n_used": t["rsi_avg_n"],
                    "avg": t["rsi_avg"],
                    "values": {tf: t.get("rsi_" + tf) for tf in ALL_TFS},
                })
        tabs[tab] = {
            "total": info["total"],
            "has_rsi": info["has_rsi"],
            "note": info["note"],
            "timestamp": info["timestamp"],
            "timestamp_fmt": fmt_ts(info["timestamp"]),
            "dial": None if dial is None else round(dial, 10),
            "dial_display": None if dial is None else js_tofixed(dial, 1),
            "dial_zone": rsi_zone(dial) if dial is not None else None,
            "dial_n": n_dial,
            "dial_mcap": None if dial_m is None else js_tofixed(dial_m, 1),
            "breadth": pct,
            "breadth_counts": counts,
            "n_weekly": nw,
            "missing_rsi_w": len(info["missing_rsi_w"]),
            "missing_rsi_w_names": info["missing_rsi_w"],
            "trend_map": tcounts,
            "trend_map_pct": tpct,
            "trend_map_n": tn,
            "focus_long": len(lists[tab + "_Up"]),
            "focus_short": len(lists[tab + "_Down"]),
            "missing_rsi_fields": miss_fields,
            "null_avg_samples": null_avg,
        }
    # QQQ spot-check vs raw JSON
    qqq_raw_ok = True
    qqq_notes = []
    qpath = SOURCES["QQQ"]
    if qpath.exists() and datasets["QQQ"]["has_rsi"]:
        raw = json.loads(qpath.read_text())
        rows = extract_raw_rows(raw)
        rsw = [safe_float(r.get("rsi_w")) for r in rows]
        avail = [v for v in rsw if v is not None]
        expect_dial = sum(avail) / len(avail) if avail else None
        got = tabs["QQQ"]["dial"]
        if expect_dial is None or got is None or abs(expect_dial - got) > 1e-9:
            qqq_raw_ok = False
            qqq_notes.append("dial mismatch: raw %s vs %s" % (expect_dial, got))
        # breadth counts
        zc = {z: 0 for z in ZN}
        for v in avail:
            zc[rsi_zone(v)] += 1
        if zc != tabs["QQQ"]["breadth_counts"]:
            qqq_raw_ok = False
            qqq_notes.append("breadth counts mismatch: raw %s vs %s" % (zc, tabs["QQQ"]["breadth_counts"]))
        # trend map
        mc = {k: 0 for k in CELL_ORDER}
        for r in rows:
            k = cell_key(safe_float(r.get("rsi_w")), safe_float(r.get("rsi_d")))
            if k:
                mc[k] += 1
        if mc != tabs["QQQ"]["trend_map"]:
            qqq_raw_ok = False
            qqq_notes.append("trend map mismatch: raw %s vs %s" % (mc, tabs["QQQ"]["trend_map"]))
        # SPCX / HONA null-skip average
        for want in ("SPCX", "HONA"):
            row = next((r for r in rows if (r.get("name") or r.get("ticker")) == want), None)
            sample = next((s for s in tabs["QQQ"]["null_avg_samples"] if s["ticker"] == want), None)
            if row is None:
                qqq_notes.append("%s not in QQQ raw" % want)
                continue
            vals = [safe_float(row.get("rsi_" + tf)) for tf in ALL_TFS]
            avg, n = avg_available(vals)
            if sample is None:
                qqq_raw_ok = False
                qqq_notes.append("%s: expected null-avg sample (rsi_m is %s, n=%d)" % (want, row.get("rsi_m"), n))
            elif sample["n_used"] != n or (avg is not None and abs(sample["avg"] - avg) > 1e-9) or n == 6:
                qqq_raw_ok = False
                qqq_notes.append("%s avg check failed: sample=%s raw_avg=%s n=%s" % (want, sample, avg, n))
            else:
                qqq_notes.append(
                    "%s: rsi_m=null, average over %d TFs (not 6) = %.4f  [OK]" % (want, n, avg)
                )
    lacked = [t for t in TABS if not datasets[t]["has_rsi"]]
    return {
        "tabs": tabs,
        "qqq_spotcheck_ok": qqq_raw_ok,
        "qqq_spotcheck_notes": qqq_notes,
        "tabs_lacking_rsi": lacked,
        "focus_total": sum(len(v) for v in lists.values()),
        "built_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }


def assemble_html(datasets, lists, qc, css):
    ds = datasets_for_js(datasets)
    cells_js = json.dumps(
        {k: {"color": CELL_COLOR[k], "label": CELL_LABEL[k]} for k in CELL_ORDER},
        separators=(",", ":"),
    )
    ts_js = json.dumps({t: fmt_ts(datasets[t]["timestamp"]) for t in TABS})
    main_js = (
        MAIN_JS.replace("__CELLS__", cells_js)
        .replace("const CELLS=__CELLS__;", "const CELLS=%s;" % cells_js)
    )
    # The first replace already happens if the token is there; keep both safe.
    main_js = MAIN_JS.replace("__CELLS__", cells_js)
    nfocus = qc["focus_total"]
    focus_js = FOCUS_JS.replace("__NFOCUS__", str(nfocus))

    latest = latest_ts(datasets)
    pill = "Refreshed: %s · Source: TradingView · Local RSI review (not published)" % (
        fmt_ts_short(latest) if latest else "n/a"
    )
    ds_json = json.dumps(ds, separators=(",", ":"), ensure_ascii=False)

    # Open the requested tab from ?tab= or #hash (for screenshots).
    boot = r"""
(function(){
  const q = new URLSearchParams(location.search);
  const t = (q.get("tab") || (location.hash||"").replace(/^#/,"")).toUpperCase();
  const ok = {QQQ:"QQQ",LIQUID:"LIQUID",LL:"LIQUID",CRYPTO:"CRYPTO",ETF:"ETF",FOCUS:"FOCUS"};
  if (ok[t] && ok[t] !== "QQQ") { try { switchTab(ok[t]); } catch(e) {} }
})();
"""

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>Market Breadth — RSI</title>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Sans:wght@400;500;600;700&amp;display=swap" rel="stylesheet">
<style>
{css}
</style>
</head>
<body>
<div class="app">
<header>
  <div>
    <div class="eyebrow"><span class="live"></span>Overview</div>
    <h1>Market Breadth — RSI</h1>
    <div class="sub" id="sub"></div>
<div id="ll-note" class="sub" style="display:none;margin-top:4px;font-size:11px;color:var(--mut)">Criteria: Price×avg vol 60D > $100M · Avg vol 60D > 4.99M · ATR(14) > 2.5%</div>
<div id="crypto-note" class="sub" style="display:none;margin-top:4px;font-size:11px;color:var(--mut)">Criteria: Market cap > $1B</div>
<div id="rsi-note" class="sub"></div>
  </div>

<div class="controls" style="display:flex;gap:4px;background:#f1f3f9;padding:3px;border-radius:999px;border:1px solid var(--line)">
  <button class="btn active" data-idx="QQQ" onclick="switchTab('QQQ')">QQQ</button>
  <button class="btn" data-idx="LIQUID" onclick="switchTab('LIQUID')">Liquid Leaders</button>
  <button class="btn" data-idx="CRYPTO" onclick="switchTab('CRYPTO')">Crypto</button>
  <button class="btn" data-idx="ETF" onclick="switchTab('ETF')">ETF</button><!--FOCUS_NAV_START-->
  <button class="btn" data-idx="FOCUS" onclick="switchTab('FOCUS')">Focus List</button><!--FOCUS_NAV_END-->
</div>
  <div class="live-pill"><i></i>{E(pill)}</div>
</header>
<div class="main">
  <div class="left">
    <section class="panel"><div class="ph"><h2>Weekly RSI</h2>
      <div id="weightToggle" style="margin-left:auto;display:flex;background:var(--line);border-radius:999px;padding:2px;font-size:11px;">
        <button data-mode="equal" class="wt-btn active" style="border:0;background:var(--hi);padding:3px 10px;border-radius:999px;cursor:pointer;font-family:inherit;font-weight:600;color:#fff;">Equal</button>
        <button data-mode="mcap" class="wt-btn" style="border:0;background:transparent;padding:3px 10px;border-radius:999px;cursor:pointer;font-family:inherit;font-weight:500;color:var(--mut);">Mcap</button>
      </div>
    </div>
      <svg id="gauge" viewBox="0 0 240 140" role="img"></svg>
      <div class="gv" id="gv"></div></section>
    <section class="panel"><div class="ph"><h2>Breadth Mix%</h2></div><div class="stack" id="stack"></div><div id="kpis"></div></section>
    <div style="margin-top:8px;"><input id="tickerSearch" type="search" placeholder="Search ticker (highlight)" autocomplete="off" style="width:100%;padding:6px 12px;border:1px solid var(--line);border-radius:10px;background:var(--sf);color:var(--ink);font:inherit;font-size:12.5px;"></div>
  </div>
  <section class="panel plotp">
    <div class="ph"><h2>Trend map</h2><span id="chipbox"></span></div>
    <div class="sub" style="margin:-6px 0 6px">X: Weekly RSI. Y: Daily RSI. Lines at 40 and 60. <span class="legend"><i></i>Top 15 by market cap</span></div>
    <div id="plot"></div>
  </section>
  <section class="panel gl-p"><div class="ph"><h2>All at a glance</h2><span class="sub">Daily RSI · ranked high to low · grouped by weekly zone</span></div><div class="gl" id="glance"></div></section>
</div>
<section class="panel sec"><div class="ph"><h2>Industry breakdown</h2><span class="sub">Each industry sits in its dominant weekly-RSI zone, ranked by its % in that zone. <span style="color:var(--hi);font-weight:600;">Select one to filter the trend map and glance.</span></span></div><div class="groups" id="groups"></div></section>
{focus_view_html(datasets, lists, qc)}
</div>
<script src="https://cdnjs.cloudflare.com/ajax/libs/plotly.js/2.27.0/plotly.min.js"></script>
<script>
const TS = {ts_js};
const DATASETS = /*DATASETS_START*/
{ds_json}
/*DATASETS_END*/;
{main_js}
</script>
<!--FOCUS_JS_START--><script>
{focus_js}
</script>
<!--FOCUS_JS_END-->
<script>{boot}</script>
</body>
</html>
"""
    return html


def atomic_write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".rsi_", suffix=".tmp")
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


def print_qc(qc, out_path, size):
    print("=" * 64)
    print("RSI dashboard  %s  (%d bytes)" % (out_path, size))
    print("Built at %s" % qc["built_at"])
    print("QQQ spot-check vs raw JSON:", "PASS" if qc["qqq_spotcheck_ok"] else "FAIL")
    for n in qc["qqq_spotcheck_notes"]:
        print("  ·", n)
    lacked = qc["tabs_lacking_rsi"]
    print("Tabs lacking RSI at build time:", ", ".join(lacked) if lacked else "(none)")
    for tab in TABS:
        ev = qc["tabs"][tab]
        print("-" * 64)
        print("%s  n=%d  weekly=%d  has_rsi=%s  %s" % (
            tab, ev["total"], ev["n_weekly"], ev["has_rsi"], ev["timestamp_fmt"]))
        if ev["note"]:
            print("  note:", ev["note"])
        d = ev["dial_display"]
        print("  dial (avg weekly RSI): %s  zone=%s  (n=%d)%s" % (
            d if d is not None else "—", ev["dial_zone"], ev["dial_n"],
            ("" if ev["dial_mcap"] is None else "  mcap-wtd=%s" % ev["dial_mcap"]),
        ))
        parts = ["%s %s%% (%d)" % (z, ev["breadth"][z], ev["breadth_counts"][z]) for z in ZN]
        print("  Breadth Mix:", " · ".join(parts), "  denom=%d" % ev["n_weekly"])
        cells = "  ".join("%s %d (%s%%)" % (k, ev["trend_map"][k], ev["trend_map_pct"][k]) for k in CELL_ORDER)
        print("  Trend Map (n=%d): %s" % (ev["trend_map_n"], cells))
        print("  Focus Long=%d  Short=%d" % (ev["focus_long"], ev["focus_short"]))
        if ev["missing_rsi_fields"]:
            print("  null fields:", ev["missing_rsi_fields"])
        if ev["null_avg_samples"]:
            for s in ev["null_avg_samples"]:
                print("  avg-skip-null %s: null=%s  n_used=%d  avg=%.4f" % (
                    s["ticker"], s["null_tfs"], s["n_used"], s["avg"]))
    print("=" * 64)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    datasets = {tab: load_tab(tab) for tab in TABS}
    lists = build_focus(datasets)
    qc = compute_qc(datasets, lists)
    css = extract_css()
    html = assemble_html(datasets, lists, qc, css)
    atomic_write(OUT, html)
    atomic_write(QC_OUT, json.dumps(qc, indent=2, default=str) + "\n")
    size = OUT.stat().st_size
    print_qc(qc, OUT, size)
    if not qc["qqq_spotcheck_ok"]:
        print("WARNING: QQQ spot-check failed", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
