#!/usr/bin/env python3
"""[Trade Suggestions variant — adds ema20/ema60/atrp/trend_quad/open_*/close_* per ticker]
Data-only refresh of Nerav's RSI dashboard (user version).

Reads the read-only master HTML and replaces ONLY two data blocks:
  1. the `const TS = {...};` line (per-tab display timestamps)
  2. the JSON between /*DATASETS_START*/ and /*DATASETS_END*/
  3. (Daily Prep v2) the JSON between /*HIST_START*/ and /*HIST_END*/, if the
     master has it: breadth history, previous-session states, economic events.
     Also keeps tabs.QQQLL, the combined QQQ + Liquid Leaders history used by
     the Daily Prep combined view.
     Skipped for the older master, so rolling back only needs the old template.
Everything else (HTML/CSS/JS/text) is copied byte-for-byte.

Per-ticker shape reverse-engineered from the master (Nov 16 data):
  ticker,name,close,industry,mcap,volume,symbol,is_top15,is_crypto,quad,
  rsi_d,rsi_w,rsi_m,rsi_1h,rsi_2h,rsi_4h,open_d,close_d,signal
Derived fields (all verified against the master's own values):
  quad   = weekly RSI zone (>=60 Bullish, <=40 Bearish, else Sideways; null if no rsi_w)
  signal = (quad Bullish & 40<=rsi_d<=45 & green daily candle) or
           (quad Bearish & 55<=rsi_d<=60 & red daily candle); crypto: RSI only
  is_top15 = top 15 by mcap (ETF: mcap missing -> by volume)
Per-tab: tickers,total,n_weekly,timestamp,has_rsi,missing_rsi_w,note
Ticker order = source JSON order.

Usage: refresh_user_rsi.py [--master PATH] [--out PATH]
"""
import argparse, json, math, re, sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ART = Path("/workspace/artifacts")
MASTER = ART / "rsi/user_version/rsi_dashboard_user_20261117.html"  # Trade Suggestions on hold per Nerav Nov 18 12:11 PM
OUT = ART / "rsi/rsi_dashboard_live.html"
SOURCES = {"QQQ": ART / "qqq_data.json", "LIQUID": ART / "liquid_data.json",
           "CRYPTO": ART / "crypto_data.json", "ETF": ART / "etf_data.json"}
EVENTS = ART / "econ_events.json"  # optional: [{"t": ISO time, "n": name, "f": forecast, "p": prior, "hi": bool}]
TABS = ["QQQ", "LIQUID", "CRYPTO", "ETF"]
TFS = ["1h", "2h", "4h", "d", "w", "m"]

TS_RE = re.compile(r'^const TS = \{.*\};$', re.M)
DS_RE = re.compile(r'(/\*DATASETS_START\*/\n)(.*?)(\n/\*DATASETS_END\*/)', re.S)


HIST_RE = re.compile(r'(/\*HIST_START\*/)(.*?)(/\*HIST_END\*/)', re.S)
HIST_DAYS = 30
# NYSE full-day closures. Keep in step with HOL in the template.
HOLIDAYS = set("""2026-01-01 2026-01-19 2026-02-16 2026-04-03 2026-05-25 2026-06-19 2026-07-03 2026-09-07
2026-11-26 2026-12-25 2027-01-01 2027-01-18 2027-02-15 2027-03-26 2027-05-31 2027-06-18 2027-07-05
2027-09-06 2027-11-25 2027-12-24""".split())


def session_date(ts, crypto=False):
    """Trading session a pull belongs to (after 3 PM CT = that day). Crypto uses the calendar day."""
    d = datetime.fromisoformat(str(ts)).astimezone(ZoneInfo("America/Chicago"))
    day = d.date()
    if crypto:
        return day.isoformat()
    ok = lambda x: x.weekday() < 5 and x.isoformat() not in HOLIDAYS
    if not (ok(day) and d.hour >= 15):
        day -= timedelta(days=1)
        while not ok(day):
            day -= timedelta(days=1)
    return day.isoformat()


def state_code(t):
    """B/S/R zone plus 1 if a pullback/bounce setup is active. Mirrors stCode() in the template."""
    v = [x for x in (t["rsi_d"], t["rsi_w"]) if x is not None]
    if not v:
        return None
    up, dn = any(x >= 60 for x in v), any(x <= 40 for x in v)
    z = "S" if up == dn else "B" if up else "R"
    lo, hi = (40, 50) if z == "B" else (50, 60)
    s = z != "S" and any(t[k] is not None and lo <= t[k] <= hi for k in ("rsi_1h", "rsi_2h", "rsi_4h"))
    return z + ("1" if s else "0")


def update_hist(hist, DS):
    """Add this pull to the history. Re-running the same session replaces it."""
    tabs = hist.setdefault("tabs", {})
    for tab, ds in DS.items():
        day = session_date(ds["timestamp"], tab == "CRYPTO")
        st = {t["ticker"]: c for t in ds["tickers"] if (c := state_code(t))}
        n = [sum(c[0] == z for c in st.values()) for z in "BSR"]
        h = tabs.setdefault(tab, {"days": [], "last": None, "prev": None})
        last = h.get("last")
        if last and day < last["date"]:
            continue
        if last and day > last["date"]:
            h["prev"] = last
        h["last"] = {"date": day, "st": st}
        h["days"] = ([x for x in h["days"] if x[0] != day] + [[day] + n])[-HIST_DAYS:]
    return hist


COMBINED = "QQQLL"  # Daily Prep combined QQQ + Liquid Leaders universe (history key only)


def hist_of(path):
    try:
        m = HIST_RE.search(Path(path).read_text(encoding="utf-8"))
        return json.loads(m.group(2)) if m else {}
    except (OSError, ValueError, TypeError):
        return {}


def combined_state(DS):
    """State codes for the union of QQQ and Liquid Leaders, each ticker once (QQQ row wins an overlap)."""
    st = {}
    for tab in ("LIQUID", "QQQ"):
        for t in DS[tab]["tickers"]:
            c = state_code(t)
            if c:
                st[t["ticker"]] = c
    return st


def update_combined(hist, DS, master):
    """Keep the combined universe's history in step with this pull.

    The stored per-tab history only keeps daily counts, not which names were in
    both lists, so past combined days cannot be rebuilt from it. The master
    template carries a seed (tabs.QQQLL) recomputed from the saved snapshots of
    past publishes, counting each ticker once. It is used only while the history
    being updated has no combined entry yet. After that, each refresh adds or
    replaces the current session exactly like the per-tab history does.
    """
    tabs = hist.setdefault("tabs", {})
    if COMBINED not in tabs:
        seed = (hist_of(master).get("tabs") or {}).get(COMBINED)
        if seed:
            tabs[COMBINED] = json.loads(json.dumps(seed))
    day = max(session_date(DS["QQQ"]["timestamp"]), session_date(DS["LIQUID"]["timestamp"]))
    st = combined_state(DS)
    n = [sum(c[0] == z for c in st.values()) for z in "BSR"]
    h = tabs.setdefault(COMBINED, {"days": [], "last": None, "prev": None})
    last = h.get("last")
    if last and day < last["date"]:
        return hist
    if last and day > last["date"]:
        h["prev"] = last
    h["last"] = {"date": day, "st": st}
    h["days"] = ([x for x in h["days"] if x[0] != day] + [[day] + n])[-HIST_DAYS:]
    return hist


def read_hist(*paths):
    """Newest history found in the given HTML files (last build, then master)."""
    best, key = {}, ""
    for p in paths:
        try:
            m = HIST_RE.search(Path(p).read_text(encoding="utf-8"))
            h = json.loads(m.group(2)) if m else {}
        except (OSError, ValueError):
            continue
        k = max([(t.get("last") or {}).get("date", "") for t in h.get("tabs", {}).values()] or [""])
        if h and k >= key and (k > key or not best):
            best, key = h, k
    return best


def num(v):
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def zone(v):
    if v is None:
        return None
    return "Bullish" if v >= 60 else "Bearish" if v <= 40 else "Sideways"


def rows_of(raw):
    for k in ("tickers", "rows", "data", "items"):
        v = raw.get(k)
        if isinstance(v, list) and v and all(isinstance(x, dict) for x in v):
            return v
    return []


def norm(row, tab):
    crypto = tab == "CRYPTO"
    if crypto:
        tk = row.get("short_name") or row.get("ticker") or row.get("name")
    else:
        tk = row.get("ticker") or row.get("name") or row.get("symbol")
        if isinstance(tk, str) and ":" in tk:
            tk = tk.split(":")[-1]
    if not tk:
        return None
    tk = str(tk)
    name = (row.get("name") if crypto and row.get("name") else None) or row.get("description") or row.get("name") or tk
    ind = row.get("industry") or (row.get("categories") or [None])[0] or row.get("sector") or "Unclassified"
    mc = None
    for k in ("mcap", "market_cap_basic", "market_cap", "market_cap_calc"):
        if row.get(k) is not None:
            mc = num(row.get(k)); break
    vol = num(row.get("volume") if row.get("volume") is not None else row.get("average_volume_60d_calc"))
    sym = row.get("symbol") or (("CRYPTO:%sUSD" % tk) if crypto else tk)
    r = {tf: num(row.get("rsi_" + tf)) for tf in TFS}
    od, cd = num(row.get("open_d")), num(row.get("close_d"))
    q = zone(r["w"])
    rd = r["d"]
    sig = False
    if q == "Bullish" and rd is not None and 40 <= rd <= 45:
        sig = crypto or (od is not None and cd is not None and cd > od)
    elif q == "Bearish" and rd is not None and 55 <= rd <= 60:
        sig = crypto or (od is not None and cd is not None and cd < od)
    t = {"ticker": tk, "name": str(name), "close": num(row.get("close")) or 0.0,
         "industry": str(ind), "industry_group": str(row.get("industry_group") or ind), "mcap": mc if mc is not None else 0.0,
         "volume": vol if vol is not None else 0.0, "symbol": str(sym),
         "is_top15": False, "is_crypto": crypto, "quad": q,
         "rsi_d": r["d"], "rsi_w": r["w"], "rsi_m": r["m"],
         "rsi_1h": r["1h"], "rsi_2h": r["2h"], "rsi_4h": r["4h"],
         "open_d": od, "close_d": cd, "signal": bool(sig)}
    # Trade Suggestions extras (additive; existing tabs ignore unknown keys)
    t["ema20"] = num(row.get("EMA20") if row.get("EMA20") is not None else row.get("ema20"))
    t["ema60"] = num(row.get("EMA60") if row.get("EMA60") is not None else row.get("ema60"))
    t["atrp"] = num(row.get("ATRP") if row.get("ATRP") is not None else row.get("atrp"))
    t["trend_quad"] = row.get("quadrant") if isinstance(row.get("quadrant"), str) else None
    t["high_d"], t["low_d"] = num(row.get("high_d")), num(row.get("low_d"))
    for tf in ("1h", "2h", "4h", "w", "m"):
        t["open_" + tf] = num(row.get("open_" + tf))
        t["close_" + tf] = num(row.get("close_" + tf))
    return t, (mc is not None and mc > 0)


def iso_seconds(ts):
    try:
        d = datetime.fromisoformat(str(ts))
        return d.replace(microsecond=0).isoformat(), d
    except Exception:
        return ts, None


def fmt_ts(d):
    off = d.utcoffset()
    z = {-6: "CST", -5: "CDT"}.get(int(off.total_seconds() // 3600) if off is not None else 99, "")
    h = d.hour % 12 or 12
    return "%s %d, %d %d:%02d:%02d %s %s" % (d.strftime("%b"), d.day, d.year, h, d.minute,
                                             d.second, "AM" if d.hour < 12 else "PM", z)


def load(tab):
    raw = json.loads(SOURCES[tab].read_text())
    ts = raw.get("timestamp") or raw.get("generated_at") or raw.get("updated_at")
    ts_iso, ts_dt = iso_seconds(ts)
    items = [x for x in (norm(r, tab) for r in rows_of(raw)) if x]
    T = [x[0] for x in items]
    hasm = {id(x[0]): x[1] for x in items}
    if tab == "ETF":
        key = lambda t: (1, t["mcap"]) if hasm[id(t)] else (0, t["volume"] or 0)
    else:
        key = lambda t: t["mcap"] or 0
    for t in sorted(T, key=key, reverse=True)[:15]:
        t["is_top15"] = True
    miss = [t["ticker"] for t in T if t["quad"] is None]
    has_rsi = any(t["quad"] is not None or any(t[k] is not None for k in
                  ("rsi_d", "rsi_w", "rsi_m", "rsi_1h", "rsi_2h", "rsi_4h")) for t in T)
    note = ""
    if not has_rsi:
        note = "no RSI fields in this file"
    elif miss:
        note = "%d name(s) missing weekly RSI (excluded from weekly counts): %s" % (
            len(miss), ", ".join(miss[:12]) + ("…" if len(miss) > 12 else ""))
    ds = {"tickers": T, "total": len(T), "n_weekly": len(T) - len(miss),
          "timestamp": ts_iso, "has_rsi": has_rsi, "missing_rsi_w": miss, "note": note}
    return ds, (fmt_ts(ts_dt) if ts_dt else str(ts or "n/a")), raw


def strip_data(html):
    """Master/output with both data blocks replaced by fixed placeholders."""
    h = TS_RE.sub("const TS = <TS>;", html, count=1)
    h = HIST_RE.sub(lambda m: m.group(1) + "<HIST>" + m.group(3), h, count=1)
    return DS_RE.sub(lambda m: m.group(1) + "<DATASETS>" + m.group(3), h, count=1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--master", default=str(MASTER))
    ap.add_argument("--out", default=str(OUT))
    a = ap.parse_args()
    html = Path(a.master).read_text(encoding="utf-8")
    if len(TS_RE.findall(html)) != 1 or len(DS_RE.findall(html)) != 1:
        sys.exit("master data markers not found exactly once")
    DS, TS, report = {}, {}, {}
    for tab in TABS:
        ds, ts_disp, raw = load(tab)
        DS[tab], TS[tab] = ds, ts_disp
        expected = raw.get("total") or raw.get("count") or raw.get("total_count")
        report[tab] = {"rows": ds["total"], "json_count_field": expected, "timestamp": ds["timestamp"],
                       "ts_display": ts_disp, "n_weekly": ds["n_weekly"], "missing_rsi_w": ds["missing_rsi_w"],
                       "rsi_m_null": [t["ticker"] for t in ds["tickers"] if t["rsi_m"] is None],
                       "top15": sum(t["is_top15"] for t in ds["tickers"]),
                       "signal": [t["ticker"] for t in ds["tickers"] if t["signal"]]}
    ts_line = "const TS = " + json.dumps(TS) + ";"
    ds_json = json.dumps(DS, separators=(",", ":"), ensure_ascii=False).replace("</", "<\\/")
    out = TS_RE.sub(lambda m: ts_line, html, count=1)
    out = DS_RE.sub(lambda m: m.group(1) + ds_json + m.group(3), out, count=1)
    if HIST_RE.search(html):
        hist = update_hist(read_hist(a.out, a.master), DS)
        hist = update_combined(hist, DS, a.master)
        if EVENTS.exists():
            hist["events"] = json.loads(EVENTS.read_text())
        hs = json.dumps(hist, separators=(",", ":"), ensure_ascii=False).replace("</", "<\\/")
        out = HIST_RE.sub(lambda m: m.group(1) + hs + m.group(3), out, count=1)
    if strip_data(out) != strip_data(html):
        sys.exit("non-data portion changed — aborting")
    tmp = Path(a.out + ".tmp")
    tmp.write_text(out, encoding="utf-8")
    tmp.replace(a.out)
    report["_out"] = {"path": a.out, "bytes": len(out.encode()), "non_data_identical": True}
    print(json.dumps(report, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
