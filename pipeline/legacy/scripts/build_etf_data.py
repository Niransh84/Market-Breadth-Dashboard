#!/usr/bin/env python3
"""Rebuild /workspace/artifacts/etf_data.json from raw MCP batches + etf_universe.json.
Does NOT overwrite on failure (<60 rows).
Reads etf_batch_a.txt, etf_batch_b.txt, etf_batch_c.txt, and optional etf_batch_d.txt
(or any etf_batch_*.txt) under /workspace/artifacts/raw/.
Uses short industries from etf_universe.json (not TradingView industry).
"""
import json, os, tempfile, sys, glob
from datetime import datetime
from zoneinfo import ZoneInfo

ART = "/workspace/artifacts"
OUT = os.path.join(ART, "etf_data.json")
DONE = os.path.join(ART, "etf_data.done")
UNIV = os.path.join(ART, "scripts", "etf_universe.json")
RAW = os.path.join(ART, "raw")
TZ = ZoneInfo("America/Chicago")
QUADS = ["Momentum Up", "Sideways in Uptrend", "Sideways in Downtrend", "Momentum Down"]

def parse_batch(path):
    raw = open(path).read()
    start, end = raw.find("{"), raw.rfind("}")
    return json.loads(raw[start:end + 1])

TF_MAP = [("1h", "|60"), ("2h", "|120"), ("4h", "|240"), ("d", ""), ("w", "|1W"), ("m", "|1M")]

def quadrant(c, e20, e60):
    if None in (c, e20, e60):
        return None
    if e20 > e60:
        return "Momentum Up" if c > e20 else "Sideways in Uptrend"
    return "Sideways in Downtrend" if c > e20 else "Momentum Down"

def atomic(path, text):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=".etf_", suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        f.write(text); f.flush(); os.fsync(f.fileno())
    os.replace(tmp, path)

univ = json.load(open(UNIV))
industries = univ["industries"]
symbols = univ.get("symbols") or {}
expected = list(industries.keys())
merged = {}

# Prefer lettered batches a..d in order; fall back to any etf_batch_*.txt
batch_paths = []
for label in ("a", "b", "c", "d"):
    p = os.path.join(RAW, f"etf_batch_{label}.txt")
    if os.path.exists(p):
        batch_paths.append(p)
if not batch_paths:
    batch_paths = sorted(glob.glob(os.path.join(RAW, "etf_batch_*.txt")))
if not batch_paths:
    print(json.dumps({"ok": False, "error": "no etf_batch_*.txt under raw/"})); sys.exit(1)

for p in batch_paths:
    b = parse_batch(p)
    if not b.get("success"):
        print(json.dumps({"ok": False, "error": f"batch failed: {os.path.basename(p)}", "detail": b.get("error") or b.get("warnings")})); sys.exit(1)
    merged.update(b.get("data") or {})

by_name = {(row.get("name") or k.split(":")[-1]): (k, row) for k, row in merged.items()}
tickers, missing = [], []
for t in expected:
    pair = by_name.get(t)
    if not pair and symbols.get(t) in merged:
        pair = (symbols[t], merged[symbols[t]])
    if not pair:
        missing.append(t); continue
    full, row = pair
    q = quadrant(row.get("close"), row.get("EMA20"), row.get("EMA60"))
    if not q:
        missing.append(t); continue
    tickers.append({
        "name": t, "symbol": full or symbols.get(t), "description": row.get("description") or "",
        "close": row.get("close"), "EMA20": row.get("EMA20"), "EMA60": row.get("EMA60"),
        "ATRP": row.get("ATRP"), "industry": industries[t], "tv_industry": row.get("industry"),
        "sector": row.get("sector"), "market_cap_basic": row.get("market_cap_basic"),
        "volume": row.get("volume"), "quadrant": q, "is_top15": False,
    })
    _r = tickers[-1]
    for tf, sfx in TF_MAP:
        _r["rsi_" + tf] = row.get("RSI" + sfx)
        _r["open_" + tf] = row.get("open" + sfx)
        _r["close_" + tf] = row.get("close" + sfx)
if len(tickers) < 60:
    print(json.dumps({"ok": False, "error": f"only {len(tickers)}", "missing": missing})); sys.exit(2)

# is_top15 by market_cap_basic else volume
tickers.sort(key=lambda r: (1, r["market_cap_basic"]) if r.get("market_cap_basic") is not None else (0, r.get("volume") or 0), reverse=True)
for r in tickers[:15]:
    r["is_top15"] = True
n = len(tickers)
counts = {q: sum(t["quadrant"] == q for t in tickers) for q in QUADS}
quad_pct = {q: round(100.0 * counts[q] / n, 1) for q in QUADS}
ts = datetime.now(TZ).isoformat(timespec="seconds")
payload = {"generated_at": ts, "source": "TradingView1 (etf_universe)", "count": n, "quadrant_counts": counts,
           "quad_pct": quad_pct, "tickers": tickers, "timestamp": ts, "expected": len(expected), "missing": missing}
atomic(OUT, json.dumps(payload, indent=2) + "\n")
atomic(DONE, ts + "\n")
print(json.dumps({"ok": True, "count": n, "generated_at": ts, "quadrant_counts": counts, "missing": missing, "path": OUT}))
