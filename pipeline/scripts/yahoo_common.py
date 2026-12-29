#!/usr/bin/env python3
"""Shared helpers for Yahoo Finance QQQ / Liquid / ETF production pulls.

Universe lists come from a --tickers file (written by the bot from a TradingView
call). If that file is missing or invalid, fall back to the last-good tickers
in the current production JSON. All market data is fetched from Yahoo.

Unofficial Yahoo endpoints via yfinance. Yahoo's TOS bars automated collection
without permission.
"""
from __future__ import annotations

import json
import math
import os
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

VENV_PY = Path("/workspace/artifacts/yahoo_test/venv/bin/python")

def ensure_venv() -> None:
    if VENV_PY.exists() and Path(sys.executable).resolve() != VENV_PY.resolve():
        os.execv(str(VENV_PY), [str(VENV_PY), *sys.argv])

# Switch before importing pandas/yfinance so scripts can be launched with system Python.
ensure_venv()

import pandas as pd

ART = Path("/workspace/artifacts")
TZ = ZoneInfo("America/Chicago")
QUADS = [
    "Momentum Up",
    "Sideways in Uptrend",
    "Sideways in Downtrend",
    "Momentum Down",
]
REQ = ["close", "EMA20", "EMA60", "ATRP"]
TFS = ("1h", "2h", "4h", "d", "w", "m")

QUOTE_BATCH = 50
HIST_BATCH = 80
VOL_MIN = 1_000_000  # Nov 24 2026 (Nerav): avg vol 60D > 1M
DOLLAR_VOL_MIN = 100_000_000
ATRP_MIN = 2.5
LISTED_EXCHANGES = ["NMS", "NYQ", "ASE", "NCM", "NGM"]
SCREEN_PAGE_SIZE = 250

EXCHANGE_PREFIX = {
    "NMS": "NASDAQ", "NCM": "NASDAQ", "NGM": "NASDAQ", "NASDAQ": "NASDAQ",
    "NYQ": "NYSE", "NYE": "NYSE", "NYS": "NYSE", "NYSE": "NYSE",
    "ASE": "AMEX", "AMX": "AMEX", "AMEX": "AMEX",
    "CBOE": "CBOE", "PCX": "AMEX", "BTS": "CBOE", "BATS": "CBOE",
}


def now_iso() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def fail(msg: str, **extra) -> None:
    print(json.dumps({"ok": False, "error": msg, **extra}))
    sys.exit(1)


def num(x):
    if x is None:
        return None
    try:
        if pd.isna(x):
            return None
    except Exception:
        pass
    try:
        if hasattr(x, "item"):
            x = x.item()
        v = float(x)
        if math.isnan(v) or math.isinf(v):
            return None
        return v
    except (TypeError, ValueError):
        return None


def is_num(x) -> bool:
    return isinstance(num(x), float)


def atomic_write(path: str | Path, text: str, prefix: str = ".tmp_") -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=prefix, suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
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


def maybe_write_done(out_path: Path, production_path: Path, ts: str) -> None:
    """Only write a .done sidecar when replacing the production file."""
    if Path(out_path).resolve() != Path(production_path).resolve():
        return
    done = production_path.with_suffix(production_path.suffix + ".done")
    if production_path.suffix == ".json":
        done = Path(str(production_path)[:-5] + ".done") if str(production_path).endswith(".data.json") else production_path.with_name(production_path.stem + ".done")
    # qqq_data.json -> qqq_data.done
    done = production_path.with_name(production_path.name.replace(".json", ".done"))
    atomic_write(done, ts + "\n", prefix=".done_")


def quadrant(close, e20, e60):
    if None in (close, e20, e60):
        return None
    if e20 > e60:
        return "Momentum Up" if close > e20 else "Sideways in Uptrend"
    return "Sideways in Downtrend" if close > e20 else "Momentum Down"


def assign_top15(rows: list[dict], key: str) -> None:
    ranked = sorted(rows, key=lambda r: r.get(key) or 0, reverse=True)
    top = {id(r) for r in ranked[:15]}
    for r in rows:
        r["is_top15"] = id(r) in top


def quad_stats(rows: list[dict]) -> tuple[dict, dict]:
    n = len(rows) or 1
    counts = {q: sum(1 for r in rows if r.get("quadrant") == q) for q in QUADS}
    pct = {q: round(100.0 * counts[q] / len(rows), 1) if rows else 0.0 for q in QUADS}
    return counts, pct


def split_symbol(raw: str) -> tuple[str | None, str]:
    s = (raw or "").strip()
    if ":" in s:
        exch, name = s.split(":", 1)
        return exch.strip() or None, name.strip()
    return None, s


def prefix_for_exchange(exchange: str | None, fallback: str | None = None) -> str | None:
    if fallback:
        return fallback
    if not exchange:
        return None
    return EXCHANGE_PREFIX.get(str(exchange).upper(), str(exchange).upper())


def parse_tickers_payload(raw) -> list[dict]:
    """Accept a JSON list of names / EXCHANGE:TICKER strings, or a TV-like object."""
    items = None
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, dict):
        for key in ("tickers", "names", "symbols", "rows"):
            if isinstance(raw.get(key), list) and raw[key]:
                items = raw[key]
                break
    if not items:
        return []
    out = []
    seen = set()
    for it in items:
        exch = name = symbol = None
        if isinstance(it, str):
            exch, name = split_symbol(it)
            symbol = it if ":" in it else None
        elif isinstance(it, dict):
            symbol = it.get("symbol")
            name = (it.get("name") or "").strip() or None
            if symbol:
                exch, sym_name = split_symbol(str(symbol))
                name = name or sym_name
            elif name and ":" in name:
                exch, name = split_symbol(name)
                symbol = f"{exch}:{name}" if exch else name
        else:
            continue
        name = (name or "").strip().upper()
        if not name or name in seen:
            continue
        seen.add(name)
        if exch and not symbol:
            symbol = f"{exch}:{name}"
        out.append({"name": name, "symbol": symbol, "prefix": exch})
    return out


def load_tickers(tickers_path: str | None, last_good_path: Path, kind: str) -> tuple[list[dict], str]:
    """Return (tickers, origin). origin is 'tickers_file' or 'last_good'."""
    if tickers_path:
        p = Path(tickers_path)
        try:
            if not p.exists():
                raise FileNotFoundError(str(p))
            items = parse_tickers_payload(json.loads(p.read_text()))
            if not items:
                raise ValueError("no tickers in file")
            return items, "tickers_file"
        except Exception as e:
            print(json.dumps({
                "warning": f"--tickers missing or invalid ({e}); falling back to last-good list in {last_good_path}",
            }), flush=True)
    return load_last_good(last_good_path, kind), "last_good"


def load_last_good(path: Path, kind: str) -> list[dict]:
    if not path.exists():
        fail(f"last-good production file missing: {path}")
    try:
        raw = json.loads(path.read_text())
    except Exception as e:
        fail(f"could not read last-good list from {path}: {e}")
    if kind == "liquid":
        rows = raw.get("rows") or []
        items = []
        seen = set()
        for r in rows:
            if not isinstance(r, dict):
                continue
            name = (r.get("name") or "").strip().upper()
            symbol = r.get("symbol")
            prefix = None
            if symbol:
                prefix, sym_name = split_symbol(str(symbol))
                name = name or sym_name
            if not name or name in seen:
                continue
            seen.add(name)
            items.append({"name": name, "symbol": symbol, "prefix": prefix})
        if items:
            return items
    # QQQ (and liquid fallback if rows were empty)
    rows = raw.get("tickers") or raw.get("rows") or []
    items = parse_tickers_payload(rows)
    if not items:
        fail(f"last-good list in {path} has no tickers")
    return items


def ema_sma_seed(series: pd.Series, period: int) -> pd.Series:
    s = series.dropna()
    if len(s) < period:
        return pd.Series(dtype=float)
    out = pd.Series(index=s.index, dtype=float)
    out.iloc[period - 1] = float(s.iloc[:period].mean())
    alpha = 2.0 / (period + 1)
    for i in range(period, len(s)):
        out.iloc[i] = out.iloc[i - 1] + alpha * (float(s.iloc[i]) - out.iloc[i - 1])
    return out


def rma_wilder(series: pd.Series, period: int) -> pd.Series:
    s = series.dropna()
    if len(s) < period:
        return pd.Series(dtype=float)
    out = pd.Series(index=s.index, dtype=float)
    out.iloc[period - 1] = float(s.iloc[:period].mean())
    alpha = 1.0 / period
    for i in range(period, len(s)):
        out.iloc[i] = out.iloc[i - 1] + alpha * (float(s.iloc[i]) - out.iloc[i - 1])
    return out


def rsi_wilder(close: pd.Series, period: int = 14) -> pd.Series:
    s = close.dropna()
    if len(s) < period + 1:
        return pd.Series(dtype=float)
    delta = s.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = rma_wilder(gain.iloc[1:], period)
    avg_loss = rma_wilder(loss.iloc[1:], period)
    rs = avg_gain / avg_loss.replace(0, pd.NA)
    return 100.0 - (100.0 / (1.0 + rs))


def atr_wilder(df: pd.DataFrame, period: int = 14) -> pd.Series:
    high, low, close = df["High"], df["Low"], df["Close"]
    prev = close.shift(1)
    tr = pd.concat([(high - low), (high - prev).abs(), (low - prev).abs()], axis=1).max(axis=1)
    return rma_wilder(tr.iloc[1:], period) if len(tr.dropna()) > period else rma_wilder(tr, period)


def last_num(series: pd.Series | None):
    if series is None:
        return None
    s = series.dropna()
    if s.empty:
        return None
    return num(s.iloc[-1])


def last_ohlc(df: pd.DataFrame | None) -> tuple:
    if df is None or df.empty:
        return None, None
    return last_num(df["Open"]) if "Open" in df.columns else None, last_num(df["Close"]) if "Close" in df.columns else None


def flatten_download(df: pd.DataFrame, sym: str) -> pd.DataFrame | None:
    if df is None or getattr(df, "empty", True):
        return None
    if isinstance(df.columns, pd.MultiIndex):
        lvl0 = set(map(str, df.columns.get_level_values(0)))
        lvl1 = set(map(str, df.columns.get_level_values(1)))
        if sym in lvl0:
            part = df[sym].copy()
        elif sym in lvl1:
            part = df.xs(sym, axis=1, level=1).copy()
        else:
            return None
    else:
        part = df.copy()
    part.columns = [
        str(c).title() if str(c).lower() in ("open", "high", "low", "close", "volume", "adj close") else c
        for c in part.columns
    ]
    part = part.dropna(how="all")
    return part if not part.empty else None


def resample_2h(df_1h: pd.DataFrame | None) -> pd.DataFrame | None:
    if df_1h is None or df_1h.empty:
        return None
    cols = {}
    if "Open" in df_1h.columns:
        cols["Open"] = "first"
    if "High" in df_1h.columns:
        cols["High"] = "max"
    if "Low" in df_1h.columns:
        cols["Low"] = "min"
    if "Close" in df_1h.columns:
        cols["Close"] = "last"
    if "Volume" in df_1h.columns:
        cols["Volume"] = "sum"
    if not cols:
        return None
    out = df_1h.resample("2h").agg(cols).dropna(how="all")
    return out if not out.empty else None


def daily_indicators(df: pd.DataFrame | None) -> dict:
    empty = {"close": None, "EMA20": None, "EMA60": None, "ATRP": None, "open_d": None, "close_d": None, "high_d": None, "low_d": None, "vol_60d": None}
    if df is None or df.empty or "Close" not in df.columns:
        return empty
    close = df["Close"]
    e20 = ema_sma_seed(close, 20)
    e60 = ema_sma_seed(close, 60)
    atr = atr_wilder(df, 14)
    last_close = last_num(close)
    last_atr = last_num(atr)
    atrp = (last_atr / last_close * 100.0) if last_atr is not None and last_close else None
    vol_60d = None
    if "Volume" in df.columns:
        v = df["Volume"].dropna()
        if len(v) >= 20:
            vol_60d = num(v.tail(60).mean())
    o, c = last_ohlc(df)
    return {
        "close": last_close,
        "EMA20": last_num(e20),
        "EMA60": last_num(e60),
        "ATRP": atrp,
        "open_d": o,
        "close_d": c if c is not None else last_close,
        "high_d": last_num(df["High"]) if "High" in df.columns else None,
        "low_d": last_num(df["Low"]) if "Low" in df.columns else None,
        "vol_60d": vol_60d,
    }


def tf_pack(daily, h1, h4, weekly, monthly) -> dict:
    h2 = resample_2h(h1)
    frames = {"1h": h1, "2h": h2, "4h": h4, "d": daily, "w": weekly, "m": monthly}
    out = {}
    for tf, df in frames.items():
        o, c = last_ohlc(df)
        rsi = last_num(rsi_wilder(df["Close"])) if df is not None and not df.empty and "Close" in df.columns else None
        out[f"rsi_{tf}"] = rsi
        out[f"open_{tf}"] = o
        out[f"close_{tf}"] = c
    return out


def required_ok(row: dict) -> bool:
    return all(is_num(row.get(k)) for k in REQ)


class YahooClient:
    def __init__(self):
        import yfinance as yf
        self.yf = yf
        self.probe = yf.Ticker("AAPL")
        self.data = self.probe._data
        self.calls = 0
        self.retries_on_429 = 0

    def _get(self, url: str, params: dict | None = None, where: str = ""):
        last_exc = None
        for attempt, wait in enumerate((0, 30, 60, 120)):
            if wait:
                print(f"backoff {wait}s before retry {attempt} {where}", flush=True)
                time.sleep(wait)
            try:
                self.calls += 1
                resp = self.data.get(url, params=params)
                status = getattr(resp, "status_code", None)
                text = getattr(resp, "text", "") or ""
                if status == 429 or "Too Many Requests" in text[:200]:
                    self.retries_on_429 += 1
                    last_exc = RuntimeError("429 Too Many Requests")
                    continue
                if status in (401, 403):
                    last_exc = RuntimeError(f"HTTP {status}")
                    continue
                if status and status >= 400:
                    last_exc = RuntimeError(f"HTTP {status}: {text[:200]}")
                    return resp
                return resp
            except Exception as e:
                msg = str(e)
                if "429" in msg or "Too Many" in msg or "Rate" in msg:
                    self.retries_on_429 += 1
                    last_exc = e
                    continue
                if "crumb" in msg.lower():
                    last_exc = e
                    continue
                raise
        if last_exc:
            raise last_exc
        return None

    def quotes(self, symbols: list[str]) -> dict:
        url = "https://query2.finance.yahoo.com/v7/finance/quote"
        by = {}
        for i in range(0, len(symbols), QUOTE_BATCH):
            batch = symbols[i : i + QUOTE_BATCH]
            resp = self._get(url, params={"symbols": ",".join(batch), "formatted": "false"}, where=f"v7 n={len(batch)}")
            payload = resp.json() if resp is not None else {}
            results = (payload.get("quoteResponse") or {}).get("result") or []
            for q in results:
                if q.get("symbol"):
                    by[q["symbol"]] = q
        return by

    def profiles(self, symbols: list[str]) -> dict:
        by = {}
        for i, sym in enumerate(symbols):
            try:
                resp = self._get(
                    f"https://query2.finance.yahoo.com/v10/finance/quoteSummary/{sym}",
                    params={"modules": "assetProfile,price", "formatted": "false"},
                    where=f"quoteSummary:{sym}",
                )
                payload = resp.json() if resp is not None else {}
                result = (payload.get("quoteSummary") or {}).get("result") or []
                if result:
                    by[sym] = result[0]
            except Exception as e:
                print(f"quoteSummary failed {sym}: {e}", flush=True)
            if i and i % 50 == 0:
                print(f"quoteSummary {i}/{len(symbols)}", flush=True)
            time.sleep(0.05)
        return by

    def download(self, symbols: list[str], interval: str, period: str) -> dict:
        out = {}
        for i in range(0, len(symbols), HIST_BATCH):
            batch = symbols[i : i + HIST_BATCH]
            last_exc = None
            for attempt, wait in enumerate((0, 30, 60, 120)):
                if wait:
                    print(f"backoff {wait}s before yf.download retry {attempt} {interval} n={len(batch)}", flush=True)
                    time.sleep(wait)
                try:
                    self.calls += 1
                    df = self.yf.download(
                        batch,
                        interval=interval,
                        period=period,
                        group_by="ticker",
                        auto_adjust=False,
                        threads=True,
                        progress=False,
                    )
                    for sym in batch:
                        part = flatten_download(df, sym)
                        if part is not None:
                            out[sym] = part
                    last_exc = None
                    break
                except Exception as e:
                    msg = str(e)
                    if "429" in msg or "Too Many" in msg or "Rate" in msg:
                        self.retries_on_429 += 1
                        last_exc = e
                        continue
                    print(f"yf.download failed {interval} n={len(batch)}: {e}", flush=True)
                    last_exc = e
                    break
            if last_exc and "429" in str(last_exc):
                print(f"yf.download gave up after 429s: {interval} n={len(batch)}", flush=True)
        missing = [s for s in symbols if s not in out]
        for sym in missing:
            try:
                self.calls += 1
                df = self.yf.download(
                    sym,
                    interval=interval,
                    period=period,
                    group_by="ticker",
                    auto_adjust=False,
                    threads=False,
                    progress=False,
                )
                part = flatten_download(df, sym)
                if part is not None:
                    out[sym] = part
                    print(f"retry download ok {sym} {interval}", flush=True)
                else:
                    print(f"retry download empty {sym} {interval}", flush=True)
            except Exception as e:
                print(f"retry download failed {sym} {interval}: {e}", flush=True)
        return out


def fetch_all_history(client: YahooClient, symbols: list[str]) -> dict:
    """Download 1d / 1h / 4h / 1wk / 1mo history keyed by yahoo symbol."""
    daily = client.download(symbols, "1d", "1y")
    h1 = client.download(symbols, "1h", "60d")
    h4 = client.download(symbols, "4h", "1y")
    weekly = client.download(symbols, "1wk", "2y")
    monthly = client.download(symbols, "1mo", "5y")
    out = {}
    for sym in symbols:
        out[sym] = {
            "d": daily.get(sym),
            "1h": h1.get(sym),
            "4h": h4.get(sym),
            "w": weekly.get(sym),
            "m": monthly.get(sym),
        }
    return out


def profile_sector_industry(prof: dict | None) -> tuple:
    if not prof:
        return None, None
    ap = prof.get("assetProfile") or {}
    return ap.get("sector") or None, ap.get("industry") or None


def quote_fields(q: dict | None, prof: dict | None = None) -> dict:
    q = q or {}
    price = (prof or {}).get("price") or {}
    desc = q.get("longName") or q.get("shortName") or price.get("longName") or price.get("shortName") or ""
    mcap = num(q.get("marketCap") if q.get("marketCap") is not None else price.get("marketCap"))
    vol = num(q.get("regularMarketVolume") if q.get("regularMarketVolume") is not None else q.get("volume"))
    if vol is not None and vol == int(vol):
        vol = int(vol)
    return {
        "description": desc or "",
        "market_cap_basic": mcap,
        "volume": vol,
        "exchange": q.get("exchange") or price.get("exchange") or q.get("fullExchangeName"),
    }

# Shared stock/ETF industry vocabulary (approved 2026-11-18).
# Dashboard By Industry grouping reads the `industry` field (Combine, Focus, RSI).
INDUSTRY_MAP_PATH = ART / "scripts" / "industry_map_yahoo.json"
NULL_INDUSTRY = "Unclassified"  # Combine / Focus / RSI fallback when industry is missing
QQQ_ALWAYS_INCLUDE = ["ARM", "ASML", "PDD"]

_industry_map_cache = None


def load_industry_map(path: Path | None = None) -> dict:
    """Return yahoo_industry -> ETF short-category mapping."""
    global _industry_map_cache
    p = Path(path) if path else INDUSTRY_MAP_PATH
    if _industry_map_cache is not None and path is None:
        return _industry_map_cache
    if not p.exists():
        fail(f"industry map missing: {p}")
    raw = json.loads(p.read_text())
    mapping = raw.get("yahoo_to_etf_category") or {}
    if not isinstance(mapping, dict):
        fail(f"industry map has no yahoo_to_etf_category object: {p}")
    if path is None:
        _industry_map_cache = mapping
    return mapping


def map_industry(yahoo_industry: str | None, mapping: dict | None = None) -> tuple[str, str]:
    """Map a raw Yahoo industry to the shared ETF vocabulary.

    Returns (dashboard_industry, status) where status is 'mapped', 'unmapped', or 'null'.
    Unmapped names fall back to the raw Yahoo industry. Null/blank becomes Unclassified.
    """
    mapping = mapping if mapping is not None else load_industry_map()
    if yahoo_industry is None:
        return NULL_INDUSTRY, "null"
    name = str(yahoo_industry).strip()
    if not name:
        return NULL_INDUSTRY, "null"
    mapped = mapping.get(name)
    if mapped:
        return str(mapped), "mapped"
    return name, "unmapped"


def merge_always_include(universe: list[dict], extras: list[str] | None = None) -> list[dict]:
    """Append always-include names (deduped, case-insensitive) to a ticker universe."""
    extras = extras if extras is not None else QQQ_ALWAYS_INCLUDE
    seen = {t["name"].upper() for t in universe}
    out = list(universe)
    for raw in extras:
        name = str(raw).strip().upper()
        if not name or name in seen:
            continue
        seen.add(name)
        out.append({"name": name, "symbol": None, "prefix": None})
    return out


def norm_ticker_key(name: str) -> str:
    """Dedupe key for class shares (BRK.B and BRK-B are the same name)."""
    return (name or "").strip().upper().replace(".", "-")


def yahoo_ticker_name(name: str) -> str:
    """Yahoo's class-share form uses a hyphen (BRK-B), not a dot."""
    return norm_ticker_key(name)


def ticker_name_variants(name: str) -> list[str]:
    n = (name or "").strip().upper()
    if not n:
        return []
    out = []
    for v in (n.replace(".", "-"), n.replace("-", "."), n):
        if v not in out:
            out.append(v)
    return out


def try_load_tickers_file(tickers_path: str | None) -> tuple[list[dict] | None, str | None]:
    """Return (items, None) on success, or (None, error) if missing/invalid."""
    if not tickers_path:
        return None, "no --tickers path"
    p = Path(tickers_path)
    try:
        if not p.exists():
            raise FileNotFoundError(str(p))
        items = parse_tickers_payload(json.loads(p.read_text()))
        if not items:
            raise ValueError("no tickers in file")
        return items, None
    except Exception as e:
        return None, str(e)


def try_load_last_good(path: Path, kind: str) -> tuple[list[dict] | None, str | None]:
    try:
        return load_last_good(path, kind), None
    except SystemExit:
        return None, f"last-good unavailable: {path}"
    except Exception as e:
        return None, str(e)


def union_ticker_lists(*lists: list[dict]) -> list[dict]:
    """Dedupe by normalized symbol (BRK.B == BRK-B). Prefer hyphen names and listed prefixes."""
    by_key: dict[str, dict] = {}
    listed = {"NASDAQ", "NYSE", "AMEX"}
    for lst in lists:
        if not lst:
            continue
        for raw in lst:
            name = (raw.get("name") or "").strip().upper()
            if not name:
                continue
            key = norm_ticker_key(name)
            yahoo_name = yahoo_ticker_name(name)
            prefix = raw.get("prefix")
            symbol = raw.get("symbol")
            if prefix and not symbol:
                symbol = f"{prefix}:{name}"
            item = {
                "name": yahoo_name,
                "symbol": symbol,
                "prefix": prefix,
                "orig_name": name,
            }
            prev = by_key.get(key)
            if prev is None:
                by_key[key] = item
                continue
            # Prefer a listed exchange prefix over OTC / missing.
            prev_listed = (prev.get("prefix") or "").upper() in listed
            new_listed = (prefix or "").upper() in listed
            if new_listed and not prev_listed:
                item["name"] = prev["name"] if prev["name"] else item["name"]
                by_key[key] = item
            elif not prev.get("symbol") and item.get("symbol"):
                prev["symbol"] = item["symbol"]
                if not prev.get("prefix"):
                    prev["prefix"] = item.get("prefix")
    return list(by_key.values())


def screen_liquid_prefilter(client: "YahooClient") -> tuple[list[dict], dict]:
    """Yahoo EquityQuery pre-filter: US-listed EQUITY on NMS/NYQ/ASE/NCM/NGM, avgdailyvol3m > 1M.

    Pages at 250. Returns (tickers, meta). Raises on hard failure.
    """
    from yfinance import EquityQuery

    query = EquityQuery("and", [
        EquityQuery("eq", ["region", "us"]),
        EquityQuery("is-in", ["exchange", *LISTED_EXCHANGES]),
        EquityQuery("gt", ["avgdailyvol3m", VOL_MIN]),
    ])
    offset = 0
    total = None
    out: list[dict] = []
    seen: set[str] = set()
    pages = 0
    while True:
        batch = None
        last_exc = None
        for attempt, wait in enumerate((0, 30, 60, 120)):
            if wait:
                print(f"backoff {wait}s before screener retry {attempt} offset={offset}", flush=True)
                time.sleep(wait)
            try:
                client.calls += 1
                resp = client.yf.screen(
                    query,
                    size=SCREEN_PAGE_SIZE,
                    offset=offset,
                    sortField="avgdailyvol3m",
                    sortAsc=False,
                )
                batch = resp.get("quotes") or []
                total = resp.get("total")
                last_exc = None
                break
            except Exception as e:
                msg = str(e)
                if "429" in msg or "Too Many" in msg or "Rate" in msg:
                    client.retries_on_429 += 1
                    last_exc = e
                    continue
                raise
        if last_exc:
            raise last_exc
        pages += 1
        for q in batch or []:
            sym = (q.get("symbol") or "").strip().upper()
            if not sym:
                continue
            key = norm_ticker_key(sym)
            if key in seen:
                continue
            seen.add(key)
            exch = q.get("exchange")
            prefix = prefix_for_exchange(exch)
            yahoo_name = yahoo_ticker_name(sym)
            out.append({
                "name": yahoo_name,
                "symbol": f"{prefix}:{yahoo_name}" if prefix else yahoo_name,
                "prefix": prefix,
                "orig_name": sym,
            })
        if not batch:
            break
        offset += SCREEN_PAGE_SIZE
        if total is not None and offset >= total:
            break
        if len(batch) < SCREEN_PAGE_SIZE:
            break
    meta = {
        "total": total,
        "rows": len(out),
        "pages": pages,
        "page_size": SCREEN_PAGE_SIZE,
        "exchanges": LISTED_EXCHANGES,
        "filter": "region=us, exchange in NMS/NYQ/ASE/NCM/NGM, avgdailyvol3m > 1M, quoteType=EQUITY",
    }
    return out, meta
