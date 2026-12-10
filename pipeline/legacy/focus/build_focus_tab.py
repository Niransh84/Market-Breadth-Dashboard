#!/usr/bin/env python3
"""Inject the Focus List tab (approved spec: sample v7) as the LAST tab of a
Market Breadth dashboard HTML.

LOCAL ONLY: reads the dashboard's embedded DATASETS; no network, no data pulls.

Usage:
  python3 build_focus_tab.py --input market_breadth.html --output out.html [--json evidence.json]
  python3 build_focus_tab.py --input market_breadth.html --in-place [--backup] [--json evidence.json]

Idempotent: any existing Focus injection (marker-delimited) is removed first and
rebuilt from the (unchanged) embedded data. Atomic write via temp file + os.replace.
On any error: nonzero exit and nothing written.
"""
import argparse, csv, hashlib, html, json, math, os, shutil, sys, tempfile
from urllib.parse import quote
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP

VERSION = "focus-tab v1 (spec v7)"
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_MAP = os.path.join(HERE, "etf_industry_map.csv")
TV_UP = "https://www.tradingview.com/chart/M0wj9TdJ/?symbol="
TV_DOWN = "https://www.tradingview.com/chart/NHRQIoVF/?symbol="

QN = ["Momentum Up", "Sideways in Uptrend", "Sideways in Downtrend", "Momentum Down"]
MU, SU, SD, MD = QN
SIGN = {MU: 1.0, SU: 0.5, SD: -0.5, MD: -1.0}
TABS = ["QQQ", "LIQUID", "ETF"]           # CRYPTO excluded
LBL = {"QQQ": "QQQ", "LIQUID": "LL", "ETF": "ETF"}
LONG = {"QQQ": "QQQ", "LIQUID": "Liquid Leaders", "ETF": "ETF"}
W_MKT, W_IND, W_STK, W_TRD = 0.40, 0.30, 0.15, 0.15
ATR_MAX, PRIORITY_ATR, TREND_FULL_ATR = 1.5, 0.5, 3.0

# ---- injection markers / anchors -------------------------------------------
DS_START, DS_END = "/*DATASETS_START*/", "/*DATASETS_END*/"
CSS_S, CSS_E = "/*FOCUS_CSS_START*/", "/*FOCUS_CSS_END*/"
NAV_S, NAV_E = "<!--FOCUS_NAV_START-->", "<!--FOCUS_NAV_END-->"
VIEW_S, VIEW_E = "<!--FOCUS_VIEW_START-->", "<!--FOCUS_VIEW_END-->"
JS_S, JS_E = "<!--FOCUS_JS_START-->", "<!--FOCUS_JS_END-->"
ETF_BTN = """<button class="btn" data-idx="ETF" onclick="switchTab('ETF')">ETF</button>"""
PLOTLY_TAG = '<script src="https://cdnjs.cloudflare.com/ajax/libs/plotly.js/'


class BuildError(Exception):
    pass


# ---- JS-compatible helpers ---------------------------------------------------
def js_tofixed(x, n):
    """Number.prototype.toFixed: exact binary value, ties away from zero (x>=0 here)."""
    return float(Decimal(x).quantize(Decimal(1).scaleb(-n), rounding=ROUND_HALF_UP))


def js_round(x):
    return math.floor(x + 0.5)


def js_pct_label(pct):
    """Match dashboard By Industry text: `${+(raw.toFixed(1))}%`."""
    if pct == int(pct):
        return "%d%%" % int(pct)
    return "%.1f%%" % pct


def num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


# ---- dashboard logic reproduced --------------------------------------------
def group_industries(tk, ind_rounding):
    """Port of dashboard groupIndustries(): dominant quadrant + tie rules."""
    m = {}
    for t in tk:
        m.setdefault(t.get("industry") or "Unclassified", []).append(t)
    out = {}
    for ind, names in m.items():
        c = {q: sum(1 for t in names if t.get("quad") == q) for q in QN}
        mx = max(c.values())
        tied = [q for q in QN if c[q] == mx]
        d = tied[0]
        if len(tied) > 1:
            bu, be = c[MU] + c[SU], c[SD] + c[MD]
            if be > bu:
                d = SD if SD in tied else (MD if MD in tied else tied[0])
            elif bu > be:
                d = SU if SU in tied else (MU if MU in tied else tied[0])
            else:
                d = SU if SU in tied else (SD if SD in tied else tied[0])
        raw = c[d] / len(names) * 100
        # v7 rounding = Python round() half-even (approved sample); "js" = dashboard toFixed(1)
        pct = js_tofixed(raw, 1) if ind_rounding == "js" else round(raw, 1)
        out[ind] = {"dominant": d, "pct": pct, "count": len(names), "counts": c,
                    "score": SIGN[d] * pct}
    return out


def dial(tk, mcap):
    """Port of dashboard render() gauge value (equal or mcap weighting)."""
    total = len(tk)
    if not total:
        raise BuildError("empty tab")
    pct = {}
    if mcap:
        tm = sum((t.get("mcap") or 0) for t in tk)
        cnt = {q: 0.0 for q in QN}
        for t in tk:
            if tm > 0 and t.get("mcap"):
                cnt[t["quad"]] = cnt.get(t["quad"], 0) + t["mcap"] / tm * 100 / 100 * total
        for q in QN:
            pct[q] = js_tofixed(cnt[q] / total * 100, 1)
    else:
        for q in QN:
            pct[q] = js_tofixed(sum(1 for t in tk if t.get("quad") == q) / total * 100, 1)
    raw = pct[MU] + pct[SU] - pct[SD] - pct[MD]
    return js_round(max(0, min(100, raw / 2 + 50)))


def load_map(path):
    rows = []
    with open(path, newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            if (r.get("confidence") or "").strip().lower() in ("high", "medium"):
                sp = lambda s: [a.strip() for a in (s or "").split(";") if a.strip()]
                rows.append({"etf": r["etf_industry"].strip(),
                             "QQQ": sp(r.get("mapped_qqq_industries")),
                             "LIQUID": sp(r.get("mapped_ll_industries"))})
    if not rows:
        raise BuildError("ETF map has no high/medium rows: %s" % path)
    return rows


def extract_datasets(doc):
    if doc.count(DS_START) != 1 or doc.count(DS_END) != 1:
        raise BuildError("DATASETS markers not found exactly once")
    s = doc.index(DS_START) + len(DS_START)
    e = doc.index(DS_END)
    try:
        D = json.loads(doc[s:e])
    except Exception as ex:
        raise BuildError("embedded DATASETS not valid JSON: %s" % ex)
    for t in TABS:
        if t not in D or not isinstance(D[t].get("tickers"), list) or not D[t]["tickers"]:
            raise BuildError("DATASETS missing/empty tab %s" % t)
    return D


def compute(D, etf_map, ind_rounding="v7"):
    G = {t: group_industries(D[t]["tickers"], ind_rounding) for t in TABS}
    dials, mkt, dial_check = {}, {}, {}
    for t in TABS:
        tk = D[t]["tickers"]
        eq = dial(tk, False)
        mc = None if t == "ETF" else dial(tk, True)
        dials[t] = {"equal": eq, "mcap": mc}
        mkt[t] = ((eq + mc) / 2 - 50) * 2 if t != "ETF" else (eq - 50) * 2
        # cross-check equal dial against embedded quad_pct
        qp = D[t].get("quad_pct") or {}
        if all(num(qp.get(q)) for q in QN):
            raw = qp[MU] + qp[SU] - qp[SD] - qp[MD]
            dial_check[t] = js_round(max(0, min(100, raw / 2 + 50))) == eq
        else:
            dial_check[t] = None

    def other_match(tab, ind, dom):
        res = []
        for o in TABS:
            if o == tab:
                continue
            if tab != "ETF" and o != "ETF":
                cands = [ind]
            elif tab == "ETF":
                cands = [x for r in etf_map if r["etf"] == ind for x in r[o]]
            else:
                cands = [r["etf"] for r in etf_map if ind in r[tab]]
            if any(G[o].get(c, {}).get("dominant") == dom for c in cands):
                res.append(LBL[o])
        return res

    lists, pre, missing, conflicts, zeros, cap_pre = {}, {}, {}, [], [], 0
    for tab in TABS:
        up, dn, miss = [], [], []
        for t in D[tab]["tickers"]:
            if not (num(t.get("close")) and t["close"] > 0 and num(t.get("price_ema_pct"))
                    and num(t.get("ema_pct")) and num(t.get("atrp")) and t["atrp"] > 0):
                miss.append(t.get("ticker"))
                continue
            ind = t.get("industry") or "Unclassified"
            g = G[tab][ind]
            q = t.get("quad")
            if q not in (MU, MD) or g["dominant"] != q:
                continue
            c = float(t["close"])
            e20 = c / (1 + t["price_ema_pct"] / 100)
            e60 = e20 / (1 + t["ema_pct"] / 100)
            atr = t["atrp"] / 100 * c
            gap_atr = (e20 - e60) / atr
            atr_to = (c - e20) / atr
            trend = max(-100.0, min(100.0, gap_atr * 100 / TREND_FULL_ATR))
            stock = 100.0 if q == MU else -100.0
            total = W_MKT * mkt[tab] + W_IND * g["score"] + W_STK * stock + W_TRD * trend
            if total == 0:
                zeros.append(t["ticker"]); continue
            side = "Up" if total > 0 else "Down"
            conflict = ""
            if (side == "Up") != (q == MU):
                conflict = "%s stock but Total %s" % ("MU" if q == MU else "MD", side)
                conflicts.append({"tab": LBL[tab], "ticker": t["ticker"], "note": conflict})
            hit_cap = abs(gap_atr) >= TREND_FULL_ATR
            cap_pre += hit_cap
            sym = t.get("symbol") or t["ticker"]
            r = {"tab": LBL[tab], "industry": ind, "ticker": t["ticker"], "symbol": sym,
                 "rank": None, "score": round(abs(total), 1), "ind_score": round(g["score"], 1),
                 "pct_to_ema": t["price_ema_pct"], "atr_to_ema": round(atr_to, 2),
                 "gap_pct": t["ema_pct"], "gap_atr": round(gap_atr, 2), "trend": round(trend, 2),
                 "hit_cap": hit_cap, "priority": False, "ind_match": other_match(tab, ind, q),
                 "direction_conflict": conflict, "total": round(total, 6),
                 "market_score": mkt[tab], "stock_score": stock, "stock_quad": q,
                 "industry_dominant": g["dominant"],
                 "tv_url": (TV_UP + sym) if side == "Up" else (TV_DOWN + quote(sym, safe="")),
                 "_atr": atr_to, "_tot": total, "_ind": g["score"]}
            (up if side == "Up" else dn).append(r)
        pre[tab] = {"Up": len(up), "Down": len(dn)}
        missing[tab] = miss
        up = [r for r in up if 0 <= r["_atr"] <= ATR_MAX]
        dn = [r for r in dn if -ATR_MAX <= r["_atr"] <= 0]
        for L in (up, dn):
            L.sort(key=lambda r: (-abs(r["_tot"]), -abs(r["_ind"]), abs(r["_atr"])))
            for i, r in enumerate(L):
                r["rank"] = i + 1
                r["priority"] = abs(r["_atr"]) <= PRIORITY_ATR
        lists[tab + "_Up"], lists[tab + "_Down"] = up, dn

    clean = {k: [{f: v for f, v in r.items() if not f.startswith("_")} for r in L]
             for k, L in lists.items()}
    keys = [t + s for t in TABS for s in ("_Up", "_Down")]
    ev = {
        "version": VERSION,
        "ind_rounding": ind_rounding,
        "timestamps": {t: D[t].get("timestamp") for t in TABS},
        "dials": dials, "dial_check": {"pass": all(v is not False for v in dial_check.values()),
                                       "by_tab": dial_check},
        "market_scores": mkt,
        "scoring": {"total": "0.40*Market + 0.30*Industry + 0.15*Stock + 0.15*Trend",
                    "trend": "clamp(GapATR * 100/3, -100, +100); |GapATR|>=3 -> +-100"},
        "etf_map_approved_count": len(etf_map),
        "counts_before_atr": {t + "_" + s: pre[t][s] for t in TABS for s in ("Up", "Down")},
        "counts_after_atr": {k: len(clean[k]) for k in keys},
        "priority_counts": {k: sum(r["priority"] for r in clean[k]) for k in keys},
        "ind_match_counts": {k: sum(bool(r["ind_match"]) for r in clean[k]) for k in keys},
        "trend_cap_hits": {"pre_atr_total": cap_pre,
                           "post_atr_total": sum(r["hit_cap"] for k in keys for r in clean[k]),
                           "post_atr_by_list": {k: sum(r["hit_cap"] for r in clean[k]) for k in keys}},
        "missing_atr_ema": {LBL[t]: {"count": len(missing[t]), "tickers": missing[t]} for t in TABS},
        "direction_conflicts": conflicts, "zero_totals": zeros,
        "lists": clean,
        # By Industry % as the dashboard tab displays it (toFixed(1), independent of scoring rounding)
        "industry_tab_pct": {
            t: {ind: {"pct": g["pct"], "display": js_pct_label(g["pct"]), "size": g["count"]}
                for ind, g in group_industries(D[t]["tickers"], "js").items()}
            for t in TABS
        },
    }
    return ev


# ---- rendering ----------------------------------------------------------------
E = lambda s: html.escape(str(s), quote=True)


def fmt_ts(iso):
    try:
        d = datetime.fromisoformat(iso)
    except Exception:
        return E(iso or "n/a")
    off = d.utcoffset()
    z = {-6: "CST", -5: "CDT"}.get(int(off.total_seconds() // 3600) if off is not None else 99, "")
    h12 = d.hour % 12 or 12
    return "%s %d, %d %d:%02d:%02d %s %s" % (d.strftime("%b"), d.day, d.year, h12, d.minute,
                                            d.second, "AM" if d.hour < 12 else "PM", z)


def sgn(x, nd, suffix=""):
    return ("%+." + str(nd) + "f%s") % (x, suffix)


def cls(x):
    return "pos" if x >= 0 else "neg"


def row_html(r, vis_n, pct_disp, focus_n, tab_size):
    cap = (' <span class="cap" title="Trend capped at ±100 (≥3 Gap ATR)">▾</span>'
           if r["hit_cap"] else "")
    conf = ("✅ " + ", ".join(r["ind_match"])) if r["ind_match"] else ""
    extras = ""
    if r["priority"]:
        extras += ' data-priority="1"'
    if r["ind_match"]:
        extras += ' data-ind-match="1"'
    if r["hit_cap"]:
        extras += ' data-hit-cap="1"'
    ind_label = "%s %s · %d (%d)" % (E(r["industry"]), E(pct_disp), focus_n, tab_size)
    return (
        '<tr data-industry="%s"%s>\n'
        '              <td class="fl-num">%d</td>\n'
        '              <td class="ind" title="%s" data-tab-pct="%s" data-tab-size="%d">%s %s · <span class="fl-ind-n">%d</span> (%d)</td>\n'
        '              <td class="tkc"><a href="%s" target="_blank" rel="noopener">%s</a>%s</td>\n'
        '              <td class="rank">%d</td>\n'
        '              <td class="score"><b>%.1f</b></td>\n'
        '              <td class="indsc %s">%s</td>\n'
        '              <td class="%s">%s</td>\n'
        '              <td class="%s">%s</td>\n'
        '              <td class="%s">%s</td>\n'
        '              <td class="%s">%s</td>\n'
        '              <td class="pri">%s</td>\n'
        '              <td class="conf">%s</td>\n'
        '            </tr>') % (
        E(r["industry"]), extras, vis_n,
        ind_label, E(pct_disp), tab_size, E(r["industry"]), E(pct_disp), focus_n, tab_size,
        E(r["tv_url"]), E(r["ticker"]), cap,
        r["rank"], r["score"], cls(r["ind_score"]), sgn(r["ind_score"], 1),
        cls(r["pct_to_ema"]), sgn(r["pct_to_ema"], 1, "%"),
        cls(r["atr_to_ema"]), sgn(r["atr_to_ema"], 2),
        cls(r["gap_pct"]), sgn(r["gap_pct"], 1, "%"),
        cls(r["gap_atr"]), sgn(r["gap_atr"], 2),
        "⭐" if r["priority"] else "", conf)


HEAD = ('<th class="fl-num">#</th><th>Industry</th><th>Ticker</th><th>Rank</th><th>Score</th><th>Ind Score</th>\n'
        '      <th>% to EMA</th><th>ATR to EMA</th><th>Gap %</th><th>Gap ATR</th><th>Priority</th><th>Ind Match</th>')


def chips_html(rows, tab, ev):
    c = {}
    for r in rows:
        i = r["industry"]
        c[i] = c.get(i, 0) + 1
    if not c:
        return '<div class="fl-ind-counts" hidden></div>\n      '
    tab_pcts = ev["industry_tab_pct"][tab]
    items = []
    for ind, n in c.items():
        info = tab_pcts[ind]
        items.append((info["pct"], n, ind, info["display"], info["size"]))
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
            % (E(ind), n, E(disp), size, E(ind), E(ind), E(disp), n, size))
    return '<div class="fl-ind-counts" aria-label="Industry counts">%s</div>\n      ' % "".join(parts)


def section_html(ev, tab, side):
    k = "%s_%s" % (tab, side)
    rows = ev["lists"][k]
    title = "%s %s" % (LONG[tab], side)
    tab_pcts = ev["industry_tab_pct"][tab]
    focus_n = {}
    for r in rows:
        focus_n[r["industry"]] = focus_n.get(r["industry"], 0) + 1
    body = "".join(
        row_html(r, i + 1, tab_pcts[r["industry"]]["display"],
                 focus_n[r["industry"]], tab_pcts[r["industry"]]["size"])
        for i, r in enumerate(rows)) or (
        '<tr class="fl-empty-base"><td colspan="12" class="empty">No eligible names</td></tr>')
    nlab = "%d name%s" % (len(rows), "" if len(rows) == 1 else "s")
    return """<section class="panel sec list-sec %s q%d" data-fl-list="%s" data-fl-total="%d">
      <div class="ph"><h2>%s</h2>
        <span class="sub"><span class="fl-list-n">%s</span> · Final desc · |Ind Score| · closer ATR · Trend ≥3 ATR = ±100</span>
      </div>
      %s<div class="table-wrap"><table class="fl"><thead><tr>
      %s
    </tr></thead><tbody>%s</tbody></table></div>
    </section>
""" % ("up-sec" if side == "Up" else "dn-sec", 0 if side == "Up" else 3,
       E(k), len(rows), E(title), E(nlab), chips_html(rows, tab, ev), HEAD, body)


def view_html(ev):
    d, m = ev["dials"], ev["market_scores"]
    dial_rows = []
    for t in TABS:
        if t == "ETF":
            small, big = "Equal %d · Market %.1f" % (d[t]["equal"], m[t]), "%d" % d[t]["equal"]
        else:
            small = "Equal %d · Mcap %d · Market %.1f" % (d[t]["equal"], d[t]["mcap"], m[t])
            big = "%d/%d" % (d[t]["equal"], d[t]["mcap"])
        dial_rows.append('<div class="kr" style="border:0;padding:4px 0"><i style="background:var(--hi)">'
                         '</i><span>%s<small>%s</small></span><b style="color:var(--ink)">%s</b></div>'
                         % (E(LONG[t]), small, big))
    ts = " · ".join("%s %s" % (LBL[t], fmt_ts(ev["timestamps"][t])) for t in TABS)
    chk = ev["dial_check"]["pass"]
    miss = ev["missing_atr_ema"]
    miss_txt = " · ".join(
        "%s %d%s" % (t, v["count"], (" (" + ", ".join(E(x) for x in v["tickers"]) + ")")
                     if 0 < v["count"] <= 12 else "")
        for t, v in miss.items())
    inds = sorted({r["industry"] for L in ev["lists"].values() for r in L}, key=str.casefold)
    opts = ['<option value="">All industries</option>']
    opts += ['<option value="%s">%s</option>' % (E(i), E(i)) for i in inds]
    filter_ctl = (
        '<label class="fl-ind-filter" for="fl-industry-filter">Industry'
        '<select id="fl-industry-filter" aria-label="Filter Focus List by industry">%s</select></label>'
    ) % "".join(opts)
    parts = ['<div id="focusView">\n',
             '<section class="panel dial-panel">\n  <div class="ph"><h2>Tab dials (own market score)</h2>'
             '<span class="sub">Total = 0.40×Market + 0.30×Industry + 0.15×Stock + 0.15×Trend</span>'
             '%s</div>\n  ' % filter_ctl,
             "".join(dial_rows),
             '\n  <div class="sub fl-meta">%s · <span style="color:var(--%s)">Dial check: %s</span>'
             ' · Missing ATR/EMA (excluded): %s</div>\n</section>\n'
             % (ts, "mu" if chk else "md", "PASS" if chk else "CHECK", miss_txt)]
    for t in TABS:
        parts.append('\n<div class="sec-label">%s</div>\n' % ("ETFs" if t == "ETF" else E(LONG[t])))
        parts.append(section_html(ev, t, "Up"))
        parts.append(section_html(ev, t, "Down"))
    th = ev["trend_cap_hits"]
    parts.append("""
<section class="panel sec">
  <div class="ph"><h2>Method notes</h2></div>
  <div class="footer-note">
    <b style="color:var(--ink)">Eligibility.</b> MU in MU-dominant industry or MD in MD-dominant industry. ATR pullback after list assignment: Up <code>0 ≤ ATRs ≤ 1.5</code>; Down <code>−1.5 ≤ ATRs ≤ 0</code>. CRYPTO out. Rows with missing/zero ATR, close or EMA fields are excluded (never scored 0 ATR).<br/><br/>
    <b style="color:var(--ink)">Scoring.</b> Market: QQQ/LL = ((Equal+Mcap)/2 − 50)×2; ETF = (Equal − 50)×2. Ind Score = signed dominant-quadrant %% share (MU +s, SU +s/2, SD −s/2, MD −s). Stock = MU +100 / MD −100.<br/>
    <b style="color:var(--ink)">Trend.</b> Gap %% = <code>ema_pct</code>. Gap ATR = (EMA20 − EMA60) / ATR$, with EMA20 = close/(1+price_ema_pct/100), EMA60 = EMA20/(1+ema_pct/100), ATR$ = atrp/100×close. Trend = clamp(Gap ATR × 100/3, −100, +100).<br/>
    Total = 0.40×Market + 0.30×Industry + 0.15×Stock + 0.15×Trend. Score = |Total|. Total&gt;0 → Up, &lt;0 → Down.<br/><br/>
    <b style="color:var(--ink)">Rank.</b> Score desc → higher |Ind Score| → smaller |ATR to EMA|. Priority ⭐ if |ATR to EMA| ≤ 0.5. Ind Match ✅ = same dominant MU/MD direction on another tab (exact industry name; ETF via approved high/medium map, %d rows). ▾ = Trend capped (|Gap ATR| ≥ 3).<br/><br/>
    This build: Trend cap hits pre-ATR %d, post-ATR %d · Direction conflicts %d · Zero totals %d. Snapshot data only (dashboard embedded values; no history). Not a win probability.
  </div>
</section>
</div>
""" % (ev["etf_map_approved_count"], th["pre_atr_total"], th["post_atr_total"],
       len(ev["direction_conflicts"]), len(ev["zero_totals"])))
    return "".join(parts)


FOCUS_CSS = r"""
#focusView{display:none}
body.focus-mode #focusView{display:block}
body.focus-mode .app>.main,body.focus-mode .app>section.sec{display:none}
#focusView .list-sec{margin-top:12px}
#focusView .table-wrap{overflow-x:auto;margin:0 -2px}
#focusView table.fl{width:100%;border-collapse:collapse;font-size:12.5px}
#focusView table.fl th{text-align:left;color:var(--mut);font-weight:600;font-size:10.5px;text-transform:uppercase;letter-spacing:.03em;padding:7px 8px;border-bottom:1px solid var(--line);white-space:nowrap}
#focusView table.fl td{padding:7px 8px;border-bottom:1px solid color-mix(in srgb,var(--line) 75%,transparent);vertical-align:middle}
#focusView table.fl tr:hover td{background:color-mix(in srgb,var(--hi) 10%,transparent)}
#focusView table.fl .rank{color:var(--mut);font-weight:600}
#focusView table.fl .fl-num{color:var(--mut);font-weight:600;text-align:right;width:2.25em;white-space:nowrap}
#focusView table.fl .tkc{white-space:nowrap}
#focusView table.fl .tkc a{color:var(--hl);font-weight:700;text-decoration:none}
#focusView table.fl .tkc a:hover{text-decoration:underline}
#focusView table.fl .ind{max-width:280px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
#focusView table.fl .score b{font-size:13px}
#focusView table.fl .indsc{font-weight:600}
#focusView table.fl .pos{color:var(--mu);font-weight:600}
#focusView table.fl .neg{color:var(--md);font-weight:600}
#focusView table.fl .pri{text-align:center}
#focusView table.fl .conf{color:var(--hi);font-size:12px;font-weight:600;white-space:nowrap}
#focusView table.fl .cap{color:var(--sd);font-size:10px}
#focusView table.fl .empty{color:var(--mut);text-align:center}
#focusView table.fl tr[hidden]{display:none!important}
#focusView .dial-panel .kr b{font-size:18px}
#focusView .dial-panel .ph{align-items:center}
#focusView .fl-meta{margin-top:6px;font-size:11px}
#focusView .fl-ind-filter{margin-left:auto;display:inline-flex;align-items:center;gap:8px;font-size:11px;font-weight:700;letter-spacing:.04em;text-transform:uppercase;color:var(--mut);white-space:nowrap}
#focusView .fl-ind-filter select{font-family:inherit;font-size:12.5px;font-weight:600;line-height:1.3;text-transform:none;letter-spacing:0;color:var(--ink);background:var(--sf);border:1px solid var(--line);border-radius:8px;padding:5px 10px;max-width:min(280px,70vw);cursor:pointer}
#focusView .fl-ind-filter select:focus{outline:2px solid color-mix(in srgb,var(--hi) 55%,transparent);outline-offset:1px}
#focusView .fl-ind-counts{display:flex;flex-wrap:wrap;gap:6px;margin:0 0 12px}
#focusView .fl-chip{display:inline-flex;align-items:center;gap:6px;border:1px solid var(--line);border-radius:999px;padding:3px 8px;font-size:11px;background:color-mix(in srgb,var(--sf) 88%,transparent);color:var(--ink);white-space:nowrap;cursor:pointer;font-family:inherit;line-height:inherit;margin:0;appearance:none;-webkit-appearance:none;text-align:left}
#focusView .fl-chip:hover{border-color:color-mix(in srgb,var(--hi) 55%,var(--line));background:color-mix(in srgb,var(--hi) 16%,var(--sf))}
#focusView .fl-chip:focus{outline:2px solid color-mix(in srgb,var(--hi) 55%,transparent);outline-offset:1px}
#focusView .fl-chip[aria-pressed="true"]{border-color:var(--hi);background:color-mix(in srgb,var(--hi) 22%,var(--sf));box-shadow:0 0 0 1px color-mix(in srgb,var(--hi) 45%,transparent)}
#focusView .fl-chip-name{max-width:16em;overflow:hidden;text-overflow:ellipsis}
#focusView .fl-chip-pct{font-weight:700;font-variant-numeric:tabular-nums}
#focusView .fl-chip-counts{color:var(--mut);font-weight:700;font-variant-numeric:tabular-nums}
#focusView .fl-chip .fl-chip-n{color:var(--ink);font-weight:700}
#focusView .fl-chip-size{font-weight:600}
#focusView .fl-chip[hidden]{display:none!important}
#focusView .footer-note{margin-top:4px;font-size:11.5px;color:var(--mut);line-height:1.55}
#focusView .footer-note code{font-size:11px;background:color-mix(in srgb,var(--line) 55%,transparent);padding:1px 5px;border-radius:4px;color:var(--ink)}
#focusView .sec-label{margin:18px 2px 0;font-size:11px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:var(--mut)}
"""

FOCUS_JS = r"""<script>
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
      const s = document.getElementById("sub"); if (s) s.innerHTML = %s;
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
  const nameKey = function(chip){
    return (chip.getAttribute("data-industry") || "").toLowerCase();
  };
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
        if (show) {
          vis += 1;
          if (num) num.textContent = String(vis);
          counts[ind] = (counts[ind] || 0) + 1;
        } else if (num) {
          num.textContent = "";
        }
      });
      const baseEmpty = tbody.querySelector("tr.fl-empty-base");
      if (baseEmpty) baseEmpty.hidden = !!val;
      if (vis === 0 && (val || !baseEmpty)) {
        const tr = document.createElement("tr");
        tr.className = "fl-no-match";
        const td = document.createElement("td");
        td.colSpan = 12;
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
  const setFilter = function(val){
    sel.value = val;
    apply();
  };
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
</script>"""

def strip_focus(doc):
    """Remove every marker-delimited Focus block (exact inverse of inject)."""
    for s, e in ((CSS_S, CSS_E), (NAV_S, NAV_E), (VIEW_S, VIEW_E), (JS_S, JS_E)):
        while True:
            i = doc.find(s)
            if i < 0:
                if e in doc:
                    raise BuildError("orphan end marker %s" % e)
                break
            j = doc.find(e, i)
            if j < 0:
                raise BuildError("unterminated marker %s" % s)
            doc = doc[:i] + doc[j + len(e):]
    return doc


def inject(base, ev):
    # anchors must each be unique in the clean base document
    for name, a in (("</style>", "</style>"), ("ETF nav button", ETF_BTN), ("plotly script", PLOTLY_TAG),
                    ("</body>", "</body>")):
        if base.count(a) != 1:
            raise BuildError("anchor %s found %d times (need 1)" % (name, base.count(a)))
    i = base.index(PLOTLY_TAG)
    j = base.rfind("</div>", 0, i)       # closing </div> of .app
    if j < 0 or base.rfind("</section>", 0, j) < 0:
        raise BuildError(".app closing div not found before plotly script")
    sub = json.dumps('Focus List · <span style="color:var(--hi);font-weight:700;font-size:14px;">%d</span> names · '
                     'QQQ / LL / ETF · Up &amp; Down' % sum(ev["counts_after_atr"].values()))
    doc = base
    # order: later positions first so earlier indices stay valid
    k = doc.index("</body>")
    doc = doc[:k] + JS_S + FOCUS_JS.replace("%s", sub) + "\n" + JS_E + doc[k:]
    doc = doc[:j] + VIEW_S + "\n" + view_html(ev) + VIEW_E + doc[j:]
    k = doc.index(ETF_BTN) + len(ETF_BTN)
    doc = doc[:k] + NAV_S + "\n  <button class=\"btn\" data-idx=\"FOCUS\" onclick=\"switchTab('FOCUS')\">Focus List</button>" + NAV_E + doc[k:]
    k = doc.index("</style>")
    doc = doc[:k] + CSS_S + FOCUS_CSS + CSS_E + doc[k:]
    return doc


def atomic_write(path, data, mode_from=None):
    d = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp = tempfile.mkstemp(prefix=".focus_tmp_", dir=d)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        src = path if os.path.exists(path) else mode_from
        if src and os.path.exists(src):
            os.chmod(tmp, os.stat(src).st_mode & 0o7777)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input", required=True)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--output")
    g.add_argument("--in-place", action="store_true")
    ap.add_argument("--json", help="write evidence JSON (same schema as sample v7 json)")
    ap.add_argument("--map", default=DEFAULT_MAP, help="ETF industry map CSV (high/medium rows used)")
    ap.add_argument("--backup", action="store_true", help="with --in-place: copy input to <input>.pre-focus.bak first")
    ap.add_argument("--ind-rounding", choices=["v7", "js"], default="v7",
                    help="v7 (default, matches approved sample: Python half-even) or js (dashboard toFixed)")
    a = ap.parse_args(argv)
    out = a.input if a.in_place else a.output
    try:
        raw = open(a.input, "rb").read()
        doc = raw.decode("utf-8")
        base = strip_focus(doc)
        D = extract_datasets(base)
        ev = compute(D, load_map(a.map), a.ind_rounding)
        ev["source"] = {"input": os.path.abspath(a.input),
                        "base_sha256": hashlib.sha256(base.encode()).hexdigest(),
                        "built_at": datetime.now().astimezone().isoformat(timespec="seconds")}
        new = inject(base, ev)
        # self-checks before any write
        if strip_focus(new) != base:
            raise BuildError("self-check failed: stripping injected blocks does not restore base")
        if inject(strip_focus(new), ev) != new:
            raise BuildError("self-check failed: not idempotent")
        extract_datasets(new)
        data = new.encode("utf-8")
        if a.json:
            jtxt = json.dumps(ev, indent=1, ensure_ascii=False).encode("utf-8")
        if a.in_place and a.backup:
            shutil.copy2(a.input, a.input + ".pre-focus.bak")
        atomic_write(out, data, mode_from=a.input)
        if a.json:
            atomic_write(a.json, jtxt)
    except (BuildError, OSError, ValueError, KeyError, TypeError, ZeroDivisionError) as ex:
        print("build_focus_tab: ERROR: %s (nothing written)" % ex, file=sys.stderr)
        return 2
    c = ev["counts_after_atr"]
    print("build_focus_tab: OK -> %s | %s | missing ATR/EMA %s" % (
        out, " ".join("%s=%d" % (k, v) for k, v in c.items()),
        {k: v["count"] for k, v in ev["missing_atr_ema"].items()}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
