# Yahoo Finance pull — nightly runbook (QQQ, Liquid, ETF)

Approved 18 Nov 2026. Data comes from Yahoo. Universe lists come from
TradingView1 (`user-TradingView1`, `mcp-tv-run-screener`), passed in as a
compact `--tickers` file.

QQQ: if that file is missing or invalid, fall back to the tickers already in
the current production JSON (last good). ARM, ASML, and PDD are always
included, deduped.

Liquid: the candidate universe is the **union** of the TradingView `--tickers`
file and a Yahoo EquityQuery pre-filter (`avgdailyvol3m > 1M`, US-listed
EQUITY on NMS/NYQ/ASE/NCM/NGM, paged at 250). Names are deduped by symbol,
normalizing class shares (`BRK.B` and `BRK-B` are the same). If either source
fails, the script uses the other plus the last-good list. If both fail, it
uses the last-good list. The Liquid Bot command is unchanged.

Do not request blocked TradingView columns (`market_cap_basic`, `sector`,
`industry`). Yahoo TOS: unofficial API; automated collection without permission
is barred.

Scripts re-exec `/workspace/artifacts/yahoo_test/venv/bin/python` when needed.
They write atomically and, on failure, exit nonzero and leave the destination
untouched. A `.done` sidecar is written only when `--out` is the production
path.

## 1. Write the compact `--tickers` files from TradingView

The MCP result cap truncates a full screener payload (QQQ 98 rows was ~35 KB;
Liquid 616 rows was ~247 KB). Even if you pass `columns: ["name"]`, TradingView1
still attaches default columns, so **keep each call to about 18 rows**. Never
parse a truncated preview (`[truncated: showing 8192 of … bytes]`). Extract
`symbol` (preferred) or `name` from each complete page and write a JSON list
of `EXCHANGE:TICKER` strings only, for example:

```json
["NASDAQ:AAPL", "NASDAQ:NVDA", "NYSE:ORCL"]
```

A `{"tickers": [...]}` object or a list of `{name, symbol}` rows is also
accepted. Suggested paths:

- `/workspace/artifacts/raw/tv_qqq_tickers.json`
- `/workspace/artifacts/raw/tv_liquid_tickers.json`

### QQQ (Nasdaq-100)

Call `mcp-tv-run-screener`:

- `market`: `"america"`
- `symbolset`: `["SYML:NASDAQ;NDX"]`
- `symbol_types`: `["stock"]`
- `columns`: `["name"]`
- `sort_by`: `"close"`, `sort_order`: `"asc"`
- `limit`: `18`

Read `totalCount` from the first page (expected ~98, not 101). Then page by
price: after each complete page, call again with
`filters: {"close": [<last_close>, null]}` (inclusive overlap — dedupe by
symbol). Stop when you have `totalCount` unique symbols or a page adds none.

Do **not** add ARM, ASML, or PDD to the file. `yahoo_qqq_pull.py` always
includes those three, deduped, on top of the TradingView list.

### Liquid (America stocks, 60d avg volume > 1M) — criteria changed Nov 24 2026 (Nerav)

Standing Liquid Leaders criteria (permanent, Nerav via PM Bot, Nov 24 2026 10:2x PM CST):
- Price × Avg Volume 60D > $100M
- Avg Volume 60D > 1M
- ATR(14) % (ATRP) > 2.5
(Replaces the old 4.99M volume floor.)

Call `mcp-tv-run-screener` three times, INLINE (not write_to_file, which truncates
to ~16 rows), and parse each full auto-saved asset file:

- `market`: `"america"`, `symbol_types`: `["stock"]`, `columns`: `["name"]`
- `sort_by`: `"average_volume_60d_calc"`, `sort_order`: `"desc"`, `limit`: `1000`
- windows: `{"average_volume_60d_calc": [5000000, null]}`,
  `[2000000, 5000000]`, `[1000000, 2000000]`
  (Nov 24: 630 + 827 + 860 = 2317 = totalCount for [1000000, null]).
  If any window's totalCount > 1000, split it further.
- TV ignores ATRP and AvgValue.Traded_60d filters, so do not rely on them.

Write one deduped JSON list of all `EXCHANGE:TICKER` symbols to
`/workspace/artifacts/raw/tv_liquid_tickers.json`.

The pull script then unions this file with its own Yahoo pre-filter (which
adds US-listed names the TV list can miss, often ADRs) and applies the
dollar-volume / ATRP post-filters. If the TradingView list call fails, omit
`--tickers` or leave the file unwritten; the script will use the Yahoo
pre-filter plus last good.

## 2. Pull data (Yahoo)

```bash
/workspace/artifacts/yahoo_test/venv/bin/python /workspace/artifacts/scripts/yahoo_qqq_pull.py \
  --tickers /workspace/artifacts/raw/tv_qqq_tickers.json \
  --out /workspace/artifacts/qqq_data.json

/workspace/artifacts/yahoo_test/venv/bin/python /workspace/artifacts/scripts/yahoo_liquid_pull.py \
  --tickers /workspace/artifacts/raw/tv_liquid_tickers.json \
  --out /workspace/artifacts/liquid_data.json

/workspace/artifacts/yahoo_test/venv/bin/python /workspace/artifacts/scripts/yahoo_etf_pull.py \
  --out /workspace/artifacts/etf_data.json
```

- QQQ last-good default is the current production JSON. Override with
  `--last-good` only if needed.
- Liquid universe = TradingView `--tickers` ∪ Yahoo pre-filter, then
  post-filters on Yahoo values: 60d avg volume > 1M,
  close × 60d avg vol > $100M, ATRP > 2.5. CLI is unchanged
  (`--tickers`, `--out`, `--last-good`).
- QQQ and Liquid map Yahoo `industry` to the shared ETF vocabulary in
  `/workspace/artifacts/scripts/industry_map_yahoo.json` and write that name to
  the `industry` field (the field Combine, Focus, and the RSI dashboard group
  By Industry on). Raw Yahoo **sector** is left in `sector`. Unmapped
  industries keep the raw Yahoo industry name. A null industry (e.g. FISV)
  becomes `Unclassified` (same fallback Combine / Focus / RSI already use).
- ETF is unchanged: short industries still come from
  `etf_universe.json`; `tv_industry`, `sector`, and `market_cap_basic` stay
  null; top 15 is by volume.
- Crypto is still the existing TradingView1 pull (not these scripts).

Validate before continuing: QQQ total should be 101 (TV list plus ARM, ASML,
PDD, all with close/EMA20/EMA60/ATRP). Liquid count > 0 with required fields.
ETF count ≥ 60 of 75, with any misses listed in `missing`.

## 3. RSI dashboard build, QC, and publish

Run only after the pulls above succeed (plus the Crypto pull).

1. **Build (Combine Bot).** Combine Bot runs the data-only RSI refresh, which
   reads the four production JSONs and the master template and replaces only
   the two data blocks (`const TS = {...}` and the JSON between
   `/*DATASETS_START*/` and `/*DATASETS_END*/`):

   ```bash
   python3 /workspace/artifacts/rsi/refresh_user_rsi.py \
     --master /workspace/artifacts/rsi/user_version/rsi_dashboard_user_20261117.html \
     --out /workspace/artifacts/rsi/rsi_dashboard_live.html
   ```

   The report must show `non_data_identical: true`.

2. **QC console checks.** Load each tab in headless Chrome and confirm no
   console errors and that counts match the data:

   ```bash
   cd /workspace/artifacts/rsi && node check_console.mjs
   ```

   PM Bot then QCs each JSON and the built HTML read-only (row counts,
   timestamps, size, SHA-256, feature markers).

3. **Publish (Pages Bot).** Pages Bot publishes
   `/workspace/artifacts/rsi/rsi_dashboard_live.html` as root `index.html` in
   `niransh84/Market-Breadth-Dashboard` (commit on `main`, push to
   `origin main`). PM Bot then checks that the live page's SHA-256 matches
   the build.
