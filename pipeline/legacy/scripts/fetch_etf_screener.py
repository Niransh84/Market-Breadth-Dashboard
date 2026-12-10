#!/usr/bin/env python3
"""Standing ETF Market Breadth pull: TradingView public scanner, static universe.

POST https://scanner.tradingview.com/america/scan with symbols.tickers from
etf_universe.json. Do not use the TradingView1 connector. Short industries
come from etf_universe.json, not TradingView industry.

Run only on a PM request. One pass, no retries. Leaves etf_data.json untouched
if the pull is incomplete or any close/EMA20/EMA60/ATRP value is missing.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

ART = "/workspace/artifacts"
RAW = os.path.join(ART, "raw")
UNIV = os.path.join(ART, "scripts", "etf_universe.json")
BUILDER = os.path.join(ART, "scripts", "build_etf_data.py")
OUT = os.path.join(ART, "etf_data.json")
DONE = os.path.join(ART, "etf_data.done")
CACHE = "/workspace/cache/last_good/etf_data.json"
TZ = ZoneInfo("America/Chicago")
SCAN_URL = "https://scanner.tradingview.com/america/scan"
COLS = [
    "name", "description", "close", "EMA20", "EMA60", "ATRP",
    "market_cap_basic", "sector", "industry", "volume",
]
REQ = ["close", "EMA20", "EMA60", "ATRP"]
SOURCE = "tradingview:america/scan (etf_universe)"


def atomic(path: str, text: str) -> None:
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=".etf_", suffix=".tmp")
    with os.fdopen(fd, "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def fail(payload: dict, code: int = 1) -> None:
    print(json.dumps(payload))
    sys.exit(code)


def main() -> None:
    univ = json.load(open(UNIV))
    industries = univ["industries"]
    symbols = univ["symbols"]
    expected = list(industries.keys())
    tickers = [symbols[t] for t in expected]
    if len(tickers) != 75:
        fail({"ok": False, "error": f"universe size {len(tickers)}, expected 75"})

    body = {
        "symbols": {"tickers": tickers},
        "columns": COLS,
        "range": [0, 200],
        "options": {"lang": "en"},
    }
    req = urllib.request.Request(
        SCAN_URL,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json", "User-Agent": "Mozilla/5.0"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = json.load(r)
    except urllib.error.HTTPError as e:
        fail({"ok": False, "stage": "fetch", "error": f"HTTP {e.code}: {e.read()[:200]!r}"})
    except Exception as e:
        fail({"ok": False, "stage": "fetch", "error": str(e)})

    now = datetime.now(TZ)
    stamp = now.strftime("%Y%m%dT%H%M%S") + now.strftime("%z")
    os.makedirs(RAW, exist_ok=True)
    raw_path = os.path.join(RAW, f"etf_scan_{stamp}.json")
    atomic(raw_path, json.dumps(raw) + "\n")

    data = raw.get("data") or []
    by_full, by_name = {}, {}
    for it in data:
        full = it.get("s") or ""
        row = dict(zip(COLS, it.get("d") or []))
        obj = {k: row.get(k) for k in COLS}
        if full:
            by_full[full] = obj
        if obj.get("name"):
            by_name[obj["name"]] = (full, obj)

    missing_symbols = []
    missing_fields = {k: 0 for k in REQ}
    missing_names = {k: [] for k in REQ}
    resolved = {}
    for t in expected:
        full = symbols[t]
        pair = (full, by_full[full]) if full in by_full else by_name.get(t)
        if not pair:
            missing_symbols.append(t)
            for k in REQ:
                missing_fields[k] += 1
                missing_names[k].append(t)
            continue
        key, row = pair
        resolved[key] = row
        for k in REQ:
            if not isinstance(row.get(k), (int, float)):
                missing_fields[k] += 1
                missing_names[k].append(t)

    if missing_symbols or any(missing_fields.values()) or len(resolved) != 75:
        fail({
            "ok": False,
            "stage": "validate",
            "returned": len(data),
            "resolved": len(resolved),
            "missing_symbols": missing_symbols,
            "missing_field_counts": missing_fields,
            "missing_field_names": {k: v for k, v in missing_names.items() if v},
            "raw_path": raw_path,
        }, 2)

    for label in ("a", "b", "c"):
        p = os.path.join(RAW, f"etf_batch_{label}.txt")
        if os.path.exists(p):
            shutil.copy2(p, f"{p}.pre_{stamp}")
    items = [(symbols[t] if symbols[t] in resolved else next(k for k, r in resolved.items() if r.get("name") == t),
              resolved[symbols[t]] if symbols[t] in resolved else next(r for k, r in resolved.items() if r.get("name") == t))
             for t in expected]
    for i, label in enumerate(("a", "b", "c")):
        chunk = items[i * 25:(i + 1) * 25]
        payload = {"count": len(chunk), "data": {k: v for k, v in chunk}, "missing": [], "missing_count": 0, "success": True}
        atomic(os.path.join(RAW, f"etf_batch_{label}.txt"), json.dumps(payload, separators=(",", ":")))

    bak = None
    if os.path.exists(OUT):
        bak = os.path.join(RAW, f"etf_data.json.pre_{stamp}")
        shutil.copy2(OUT, bak)

    proc = subprocess.run([sys.executable, BUILDER], capture_output=True, text=True)
    if proc.returncode != 0:
        fail({"ok": False, "stage": "build", "returncode": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}, 3)

    out = json.load(open(OUT))
    rows = out.get("tickers") or []
    post_missing = {k: 0 for k in REQ}
    post_names = {k: [] for k in REQ}
    for r in rows:
        for k in REQ:
            if not isinstance(r.get(k), (int, float)):
                post_missing[k] += 1
                post_names[k].append(r.get("name"))
    absent = [t for t in expected if t not in {r.get("name") for r in rows}]
    if any(post_missing.values()) or absent or len(rows) != 75 or out.get("source") != SOURCE:
        if bak and os.path.exists(bak):
            shutil.copy2(bak, OUT)
            prev = json.load(open(bak))
            if prev.get("timestamp"):
                atomic(DONE, prev["timestamp"] + "\n")
        fail({
            "ok": False,
            "stage": "postvalidate",
            "count": len(rows),
            "absent": absent,
            "source": out.get("source"),
            "missing_field_counts": post_missing,
            "missing_field_names": {k: v for k, v in post_names.items() if v},
        }, 4)

    os.makedirs(os.path.dirname(CACHE), exist_ok=True)
    shutil.copy2(OUT, CACHE)
    print(json.dumps({
        "ok": True,
        "source": out.get("source"),
        "count": out.get("count"),
        "timestamp": out.get("timestamp"),
        "quadrant_counts": out.get("quadrant_counts"),
        "missing": out.get("missing"),
        "missing_field_counts": post_missing,
        "raw_path": raw_path,
    }))


if __name__ == "__main__":
    main()
