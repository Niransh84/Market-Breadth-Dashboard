#!/usr/bin/env python3
"""Combine Market Breadth tab JSON into market_breadth.html (DATASETS injection).

Produces the shape the user's dashboard expects:
  DATASETS.<TAB> = {
    tickers: [{ticker, name, close, ema_pct, price_ema_pct, atrp, industry,
               mcap, quad, is_top15, near_ema, symbol}, ...],
    total, quad_pct, timestamp
  }
Fallback per tab: fresh artifact → previous HTML DATASETS entry → last_good cache.

Stale rule (America/Chicago calendar date): a tab whose data timestamp is not on the
same local date as the combine run is marked status "stale" (not "fresh"), even if
the artifact file is valid. Stale artifacts are still embedded for UI continuity but
are NOT written to last_good (cache mtimes preserved). DATASETS entry gets
stale=true and stale_since=<data timestamp>.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

ARTIFACTS = Path("/workspace/artifacts")
CACHE = Path("/workspace/cache/last_good")
TEMPLATE = ARTIFACTS / "market_breadth.template.html"
DEFAULT_OUTPUT = ARTIFACTS / "market_breadth.html"
STATUS_PATH = ARTIFACTS / "combine_status.json"

TABS = ("QQQ", "LIQUID", "CRYPTO", "ETF")
TAB_FILES = {
    "QQQ": "qqq_data.json",
    "LIQUID": "liquid_data.json",
    "CRYPTO": "crypto_data.json",
    "ETF": "etf_data.json",
}

QN = (
    "Momentum Up",
    "Sideways in Uptrend",
    "Sideways in Downtrend",
    "Momentum Down",
)

# Crypto RRG-style → stock-style labels the UI hardcodes
CRYPTO_QUAD = {
    "Leading": "Momentum Up",
    "Improving": "Sideways in Uptrend",
    "Weakening": "Sideways in Downtrend",
    "Lagging": "Momentum Down",
}


def chicago_now_iso() -> str:
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/Chicago")).isoformat(timespec="seconds")
    except Exception:
        return datetime.now().astimezone().isoformat(timespec="seconds")


def chicago_now() -> datetime:
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/Chicago"))
    except Exception:
        return datetime.now().astimezone()


def parse_data_timestamp(ts: Any) -> datetime | None:
    """Parse ISO-ish timestamps into timezone-aware America/Chicago datetimes."""
    if ts is None:
        return None
    s = str(ts).strip()
    if not s:
        return None
    try:
        from zoneinfo import ZoneInfo
        chi = ZoneInfo("America/Chicago")
    except Exception:
        chi = None
    # Common forms: 2026-11-06T16:07:44-06:00, with fractional seconds, or Z
    try:
        if s.endswith("Z"):
            s2 = s[:-1] + "+00:00"
        else:
            s2 = s
        dt = datetime.fromisoformat(s2)
    except Exception:
        # Fallback: date-only
        try:
            dt = datetime.fromisoformat(s[:10])
        except Exception:
            return None
    if dt.tzinfo is None:
        if chi is not None:
            dt = dt.replace(tzinfo=chi)
        else:
            dt = dt.astimezone()
    if chi is not None:
        return dt.astimezone(chi)
    return dt


def is_stale_timestamp(ts: Any, now: datetime | None = None) -> bool:
    """True when data timestamp is missing or not on today's America/Chicago date.

    Rule: same calendar date in America/Chicago as the combine run ⇒ fresh;
    any other date (or unparseable/missing ts) ⇒ stale. Chosen over a rolling
    ~12h window so overnight EOD/same-session data stays fresh until midnight CST/CDT.
    """
    now = now or chicago_now()
    dt = parse_data_timestamp(ts)
    if dt is None:
        return True
    return dt.date() != now.date()


def load_json(path: Path) -> Any | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def extract_raw_rows(raw: dict) -> list:
    if not isinstance(raw, dict):
        return []
    # Prefer lists of row dicts; some producers put plain ticker strings under "tickers".
    for key in ("tickers", "rows", "data", "items"):
        v = raw.get(key)
        if isinstance(v, list) and v and all(isinstance(x, dict) for x in v):
            return v
    return []


def is_valid_payload(raw: Any) -> bool:
    return isinstance(raw, dict) and len(extract_raw_rows(raw)) > 0


def is_valid_tab_entry(entry: Any) -> bool:
    """Already-normalized DATASETS tab entry."""
    if not isinstance(entry, dict):
        return False
    tickers = entry.get("tickers")
    if not isinstance(tickers, list) or not tickers:
        return False
    # Prefer entries that already look like the UI schema
    sample = tickers[0]
    if isinstance(sample, dict) and ("quad" in sample or "quadrant" in sample) and (
        "ticker" in sample or "name" in sample or "symbol" in sample
    ):
        return True
    return False


def safe_float(v: Any) -> float | None:
    try:
        if v is None:
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def pct_change(a: float | None, b: float | None) -> float | None:
    """(a - b) / b * 100, rounded to 2 decimals."""
    if a is None or b is None or b == 0:
        return None
    return round((a - b) / b * 100.0, 2)


def map_quad(label: Any, tab: str) -> str | None:
    if label is None:
        return None
    s = str(label).strip()
    if s in QN:
        return s
    if tab == "CRYPTO" and s in CRYPTO_QUAD:
        return CRYPTO_QUAD[s]
    # case-insensitive
    low = {q.lower(): q for q in QN}
    if s.lower() in low:
        return low[s.lower()]
    if tab == "CRYPTO":
        clow = {k.lower(): v for k, v in CRYPTO_QUAD.items()}
        if s.lower() in clow:
            return clow[s.lower()]
    return None


def normalize_ticker(row: dict, tab: str) -> dict | None:
    if not isinstance(row, dict):
        return None

    # ticker short symbol
    if tab == "CRYPTO":
        ticker = row.get("short_name") or row.get("ticker") or row.get("name")
    elif tab in ("QQQ", "ETF"):
        ticker = row.get("ticker") or row.get("name") or row.get("symbol")
    else:  # LIQUID
        ticker = row.get("ticker") or row.get("name") or row.get("symbol")

    if isinstance(ticker, str) and ":" in ticker and tab != "CRYPTO":
        # NASDAQ:AAPL → AAPL if no better short name
        ticker = ticker.split(":")[-1]
    if not ticker:
        return None
    ticker = str(ticker)

    name = row.get("description") or row.get("name") or ticker
    if tab == "CRYPTO" and row.get("name") and row.get("name") != ticker:
        name = row.get("name")

    close = safe_float(row.get("close"))
    atrp = safe_float(row.get("atrp") if row.get("atrp") is not None else row.get("ATRP"))

    # EMAs: stocks/ETF use 20/60; crypto uses 50/200
    if tab == "CRYPTO":
        ema_fast = safe_float(row.get("ema50") or row.get("EMA50") or row.get("EMA20") or row.get("ema20"))
        ema_slow = safe_float(row.get("ema200") or row.get("EMA200") or row.get("EMA60") or row.get("ema60"))
    else:
        ema_fast = safe_float(row.get("EMA20") or row.get("ema20") or row.get("ema_fast"))
        ema_slow = safe_float(row.get("EMA60") or row.get("ema60") or row.get("ema_slow"))

    # Allow pre-computed fields from an already-normalized row
    ema_pct = safe_float(row.get("ema_pct"))
    if ema_pct is None:
        ema_pct = pct_change(ema_fast, ema_slow)
    price_ema_pct = safe_float(row.get("price_ema_pct"))
    if price_ema_pct is None:
        price_ema_pct = pct_change(close, ema_fast)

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
    if mcap is None:
        mcap = 0.0

    quad = map_quad(row.get("quad") if row.get("quad") is not None else row.get("quadrant"), tab)
    if quad is None:
        # keep row but skip if we truly can't classify? UI breaks on unknown quad filters.
        # Drop unclassifiable rows.
        return None

    near_ema = row.get("near_ema")
    if near_ema is None:
        if price_ema_pct is not None and atrp is not None:
            near_ema = abs(price_ema_pct) <= atrp
        else:
            near_ema = False
    else:
        near_ema = bool(near_ema)

    symbol = row.get("symbol")
    if not symbol:
        if tab == "CRYPTO":
            symbol = f"CRYPTO:{ticker}USD" if not str(ticker).endswith("USD") else f"CRYPTO:{ticker}"
        else:
            symbol = ticker
    symbol = str(symbol)

    # Defaults for required numeric fields the UI calls .toFixed on
    if ema_pct is None:
        ema_pct = 0.0
    if price_ema_pct is None:
        price_ema_pct = 0.0
    if atrp is None:
        atrp = 0.0
    if close is None:
        close = 0.0

    return {
        "ticker": ticker,
        "name": str(name),
        "close": close,
        "ema_pct": float(ema_pct),
        "price_ema_pct": float(price_ema_pct),
        "atrp": round(float(atrp), 2) if atrp is not None else 0.0,
        "industry": industry,
        "mcap": float(mcap),
        "quad": quad,
        "is_top15": bool(row.get("is_top15", False)),
        "near_ema": bool(near_ema),
        "symbol": symbol,
    }


def compute_quad_pct(tickers: list[dict]) -> dict:
    total = len(tickers) or 1
    counts = {q: 0 for q in QN}
    for t in tickers:
        q = t.get("quad")
        if q in counts:
            counts[q] += 1
    return {q: round(counts[q] / total * 100.0, 1) for q in QN}


def ensure_top15(tickers: list[dict]) -> None:
    if any(t.get("is_top15") for t in tickers):
        return
    ranked = sorted(tickers, key=lambda t: t.get("mcap") or 0, reverse=True)
    for t in ranked[:15]:
        t["is_top15"] = True


def normalize_dataset(raw: dict, tab: str, status: str, source_path: str | None) -> dict:
    rows_in = extract_raw_rows(raw)
    tickers: list[dict] = []
    for r in rows_in:
        nt = normalize_ticker(r, tab)
        if nt:
            tickers.append(nt)
    ensure_top15(tickers)

    ts = raw.get("timestamp") or raw.get("generated_at") or raw.get("updated_at")
    # Prefer source quad_pct if it has the four stock-style keys
    qp = raw.get("quad_pct")
    if isinstance(qp, dict) and all(q in qp for q in QN):
        quad_pct = {q: float(qp[q]) for q in QN}
    else:
        # Remap crypto summary counts if present
        summary = raw.get("summary") if isinstance(raw.get("summary"), dict) else {}
        cby = summary.get("count_by_quadrant") if isinstance(summary, dict) else None
        if tab == "CRYPTO" and isinstance(cby, dict):
            mapped = {CRYPTO_QUAD.get(k, k): v for k, v in cby.items()}
            total = sum(mapped.get(q, 0) for q in QN) or len(tickers) or 1
            quad_pct = {q: round(mapped.get(q, 0) / total * 100.0, 1) for q in QN}
        else:
            quad_pct = compute_quad_pct(tickers)

    entry = {
        "tickers": tickers,
        "total": len(tickers),
        "quad_pct": quad_pct,
        "timestamp": ts,
    }
    # Stale flag on DATASETS entry (UI may ignore; combine_status uses resolve_tab status)
    if status == "stale" or (status not in ("missing",) and is_stale_timestamp(ts)):
        entry["stale"] = True
        entry["stale_since"] = ts
    else:
        entry["stale"] = False
        entry["stale_since"] = None
    # Carry ETF diagnostics for status reporting (not required by UI)
    if tab == "ETF":
        entry["_etf_meta"] = {
            "expected": raw.get("expected"),
            "missing": raw.get("missing"),
            "failed_quad": raw.get("failed_quad"),
            "quadrant_counts": raw.get("quadrant_counts"),
        }
    entry["_combine"] = {"status": status, "source_path": source_path}
    return entry


def empty_dataset(tab: str) -> dict:
    return {
        "tickers": [],
        "total": 0,
        "quad_pct": {q: 0.0 for q in QN},
        "timestamp": None,
        "_combine": {"status": "missing", "source_path": None},
    }


def find_datasets_span(html: str) -> tuple[int, int] | None:
    start_marker = "/*DATASETS_START*/"
    end_marker = "/*DATASETS_END*/"
    if start_marker in html and end_marker in html:
        a = html.index(start_marker) + len(start_marker)
        b = html.index(end_marker)
        return a, b

    m = re.search(r"\b(?:const|let|var)\s+DATASETS\s*=\s*\{", html)
    if not m:
        m = re.search(r"\bDATASETS\s*=\s*\{", html)
    if not m:
        return None
    brace_start = html.index("{", m.start())
    depth = 0
    in_str = None
    escape = False
    i = brace_start
    while i < len(html):
        ch = html[i]
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == in_str:
                in_str = None
        else:
            if ch in ("'", '"', "`"):
                in_str = ch
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return brace_start, i + 1
        i += 1
    return None


def parse_existing_datasets(html: str) -> dict | None:
    span = find_datasets_span(html)
    if not span:
        return None
    a, b = span
    blob = html[a:b].strip()
    try:
        return json.loads(blob)
    except Exception:
        try:
            repaired = re.sub(r",\s*([}\]])", r"\1", blob)
            return json.loads(repaired)
        except Exception:
            return None


def replace_datasets(html: str, datasets: dict) -> str:
    # Strip internal-only keys from what we embed? Keep _combine/_etf_meta out of
    # the UI blob to match the user's clean shape — but status reporting needs them
    # from the in-memory object. Embed a clean copy.
    clean = {}
    for tab in TABS:
        src = datasets.get(tab) or empty_dataset(tab)
        clean[tab] = {
            "tickers": src.get("tickers") or [],
            "total": int(src.get("total") or len(src.get("tickers") or [])),
            "quad_pct": src.get("quad_pct") or {q: 0.0 for q in QN},
            "timestamp": src.get("timestamp"),
            "stale": bool(src.get("stale")),
            "stale_since": src.get("stale_since"),
        }

    literal = json.dumps(clean, ensure_ascii=False, separators=(",", ":"))
    start_marker = "/*DATASETS_START*/"
    end_marker = "/*DATASETS_END*/"

    if start_marker in html and end_marker in html:
        a = html.index(start_marker) + len(start_marker)
        b = html.index(end_marker)
        return html[:a] + "\n" + literal + "\n" + html[b:]

    span = find_datasets_span(html)
    if span:
        a, b = span
        replacement = f"{start_marker}\n{literal}\n{end_marker}"
        return html[:a] + replacement + html[b:]

    raise RuntimeError("Could not locate DATASETS literal in template/HTML")


def stamp_refreshed(html: str) -> str:
    """Set the UI 'Refreshed:' badge to this combine run's time in America/Chicago."""
    import re
    from datetime import datetime
    from zoneinfo import ZoneInfo
    now = datetime.now(ZoneInfo("America/Chicago"))
    tz = now.strftime("%Z")  # CST or CDT
    stamp = f"Refreshed: {now.strftime('%b')} {now.day}, {now.strftime('%I:%M %p').lstrip('0')} {tz}"
    new, n = re.subn(r"Refreshed:[^<\u00b7]*?(?=\s*\u00b7|\s*<)", stamp + " ", html, count=1)
    if n == 0:
        print("WARN: Refreshed badge not found; left unchanged")
        return html
    new = re.sub(re.escape(stamp) + r" \s*(\u00b7)", stamp + r" \1", new, count=1)
    return new


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".mb_", suffix=".html", dir=str(path.parent))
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


def resolve_tab(tab: str, existing: dict | None) -> tuple[dict, dict]:
    fname = TAB_FILES[tab]
    art = ARTIFACTS / fname
    cache = CACHE / fname
    now = chicago_now()

    def _etf_fields(ds: dict, st: dict) -> dict:
        if tab == "ETF":
            meta = ds.get("_etf_meta") or {}
            st["expected"] = meta.get("expected")
            st["missing"] = meta.get("missing")
            st["failed_quad"] = meta.get("failed_quad")
            st["quadrant_counts"] = meta.get("quadrant_counts")
        return st

    # 1) Artifact on disk (may be same-day fresh or cross-day stale)
    if art.is_file():
        raw = load_json(art)
        if is_valid_payload(raw):
            ts_hint = (
                raw.get("timestamp")
                or raw.get("generated_at")
                or raw.get("updated_at")
            )
            stale = is_stale_timestamp(ts_hint, now)
            status = "stale" if stale else "fresh"
            if not stale:
                # Only refresh last_good for same-day fresh data
                CACHE.mkdir(parents=True, exist_ok=True)
                try:
                    cache.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
                except Exception as e:
                    print(f"warn: could not cache {tab}: {e}", file=sys.stderr)
            ds = normalize_dataset(raw, tab, status, str(art))
            st = {
                "status": status,
                "rows": ds["total"],
                "timestamp": ds["timestamp"],
                "source": str(art),
            }
            if stale:
                st["stale"] = True
                st["stale_since"] = ds["timestamp"]
            return ds, _etf_fields(ds, st)

    # 2) Previous DATASETS entry from existing HTML
    if existing and is_valid_tab_entry(existing.get(tab)):
        prev = existing[tab]
        ts_hint = prev.get("timestamp")
        stale = is_stale_timestamp(ts_hint, now)
        status = "stale" if stale else "previous"
        ds = normalize_dataset(
            {
                "tickers": prev.get("tickers"),
                "total": prev.get("total"),
                "quad_pct": prev.get("quad_pct"),
                "timestamp": prev.get("timestamp"),
            },
            tab,
            status,
            "existing HTML DATASETS",
        )
        if ds["total"] == 0 and prev.get("tickers"):
            ds = {
                "tickers": prev["tickers"],
                "total": prev.get("total") or len(prev["tickers"]),
                "quad_pct": prev.get("quad_pct") or compute_quad_pct(prev["tickers"]),
                "timestamp": prev.get("timestamp"),
                "stale": stale,
                "stale_since": prev.get("timestamp") if stale else None,
                "_combine": {"status": status, "source_path": "existing HTML DATASETS"},
            }
        st = {
            "status": status,
            "rows": ds["total"],
            "timestamp": ds["timestamp"],
            "source": "existing HTML DATASETS",
        }
        if stale:
            st["stale"] = True
            st["stale_since"] = ds["timestamp"]
        return ds, _etf_fields(ds, st)

    # 3) last_good cache (do not rewrite; may still be date-stale)
    if cache.is_file():
        raw = load_json(cache)
        if is_valid_payload(raw):
            ts_hint = (
                raw.get("timestamp")
                or raw.get("generated_at")
                or raw.get("updated_at")
            )
            stale = is_stale_timestamp(ts_hint, now)
            status = "stale" if stale else "cached"
            ds = normalize_dataset(raw, tab, status, str(cache))
            st = {
                "status": status,
                "rows": ds["total"],
                "timestamp": ds["timestamp"],
                "source": str(cache),
            }
            if stale:
                st["stale"] = True
                st["stale_since"] = ds["timestamp"]
            return ds, _etf_fields(ds, st)

    ds = empty_dataset(tab)
    return ds, {
        "status": "missing",
        "rows": 0,
        "timestamp": None,
        "source": None,
    }


def load_base_html(prefer_existing: Path | None) -> str:
    """Prefer user's template; if --out is not default and template missing, fall back."""
    if TEMPLATE.is_file():
        return TEMPLATE.read_text(encoding="utf-8")
    if prefer_existing and prefer_existing.is_file():
        return prefer_existing.read_text(encoding="utf-8")
    if DEFAULT_OUTPUT.is_file():
        return DEFAULT_OUTPUT.read_text(encoding="utf-8")
    raise FileNotFoundError(
        f"No template at {TEMPLATE} and no existing HTML to use as base"
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Combine Market Breadth DATASETS into HTML")
    ap.add_argument(
        "--out",
        type=Path,
        default=DEFAULT_OUTPUT,
        help=f"Output HTML path (default: {DEFAULT_OUTPUT})",
    )
    ap.add_argument(
        "--base",
        type=Path,
        default=None,
        help="Base HTML to inject into (default: template, else existing --out/html)",
    )
    args = ap.parse_args(argv)
    out_path: Path = args.out

    # Existing DATASETS for fallback: prefer current market_breadth.html, else template
    existing_ds = None
    for candidate in (DEFAULT_OUTPUT, out_path, TEMPLATE):
        if candidate.is_file():
            existing_ds = parse_existing_datasets(candidate.read_text(encoding="utf-8"))
            if existing_ds:
                break

    try:
        if args.base and args.base.is_file():
            html = args.base.read_text(encoding="utf-8")
        else:
            html = load_base_html(out_path)
    except FileNotFoundError as e:
        status = {
            "ok": False,
            "overall": "failed",
            "error": str(e),
            "timestamp": chicago_now_iso(),
            "tabs": {},
        }
        STATUS_PATH.write_text(json.dumps(status, indent=2), encoding="utf-8")
        print(json.dumps(status, indent=2))
        return 1

    datasets: dict[str, Any] = {}
    tab_status: dict[str, Any] = {}
    for tab in TABS:
        ds, st = resolve_tab(tab, existing_ds)
        datasets[tab] = ds
        tab_status[tab] = st

    try:
        new_html = replace_datasets(html, datasets)
    except Exception as e:
        status = {
            "ok": False,
            "overall": "failed",
            "error": f"replace failed: {e}",
            "timestamp": chicago_now_iso(),
            "tabs": tab_status,
        }
        STATUS_PATH.write_text(json.dumps(status, indent=2), encoding="utf-8")
        print(json.dumps(status, indent=2))
        return 1

    new_html = stamp_refreshed(new_html)
    atomic_write(out_path, new_html)

    statuses = [tab_status[t]["status"] for t in TABS]
    if all(s == "missing" for s in statuses):
        overall, ok = "failed", False
    elif any(s != "fresh" for s in statuses):
        overall, ok = "partial", True
    else:
        overall, ok = "success", True

    status = {
        "ok": ok,
        "overall": overall,
        "timestamp": chicago_now_iso(),
        "output": str(out_path),
        "tabs": tab_status,
        "notes": [],
        "quad_mapping": {
            "ui_labels": list(QN),
            "crypto": CRYPTO_QUAD,
            "gauge": "raw=pct[MU]+pct[SU]-pct[SD]-pct[MD]; val=round(clamp(raw/2+50,0,100))",
        },
    }
    status["stale_rule"] = (
        "America/Chicago calendar date: data timestamp date != combine date => stale; "
        "stale artifacts are embedded but not written to last_good"
    )
    for t in TABS:
        s = tab_status[t]["status"]
        if s == "missing":
            status["notes"].append(f"{t}: no artifact, no previous HTML entry, no cache")
        elif s == "stale":
            status["notes"].append(
                f"{t}: stale (data ts {tab_status[t].get('timestamp')} not today America/Chicago); last_good not refreshed"
            )
        elif s == "cached":
            status["notes"].append(f"{t}: used /workspace/cache/last_good/")
        elif s == "previous":
            status["notes"].append(f"{t}: kept previous DATASETS entry from existing HTML")
    if tab_status.get("ETF", {}).get("missing"):
        status["notes"].append(f"ETF missing symbols: {tab_status['ETF']['missing']}")
    if tab_status.get("ETF", {}).get("failed_quad"):
        status["notes"].append(f"ETF failed_quad: {tab_status['ETF']['failed_quad']}")

    STATUS_PATH.write_text(json.dumps(status, indent=2), encoding="utf-8")
    print(json.dumps(status, indent=2))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
