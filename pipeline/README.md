# Market Breadth / RSI dashboard — pipeline code

Source code for the RSI dashboard published at
https://niransh84.github.io/Market-Breadth-Dashboard/ (root `index.html` of this repo).

The live page stays at the repo root. This folder holds only the code and
configuration that produce it. Daily data files, caches, backups and personal
trade files are not committed (see `.gitignore`).

> These scripts run on the shared Grok Bot box and use absolute paths under
> `/workspace/artifacts`. The layout below mirrors that layout so a checkout
> copied to `/workspace/artifacts/` works without edits.

## Run order (weekday 3:45 PM CST, scheduled by PM Bot)

| # | Step | Who | Command / action |
|---|------|-----|------------------|
| 1 | QQQ pull | QQQ Bot | `yahoo_test/venv/bin/python scripts/yahoo_qqq_pull.py --tickers raw/tv_qqq_tickers.json --out qqq_data.json` |
| 2 | Liquid pull | Liquid Bot | `.../python scripts/yahoo_liquid_pull.py --tickers raw/tv_liquid_tickers.json --out liquid_data.json` |
| 3 | Crypto pull | Crypto Bot | TradingView1 screener (config: `scripts/crypto_tv1_scan_path.json`), then `python3 scripts/crypto_process_tv1.py <screener_result_file>` → `crypto_data.json` |
| 4 | ETF pull | ETF Bot | `.../python scripts/yahoo_etf_pull.py --out etf_data.json` |
| 5 | Combine (RSI build) | Combine Bot | `python3 rsi/refresh_user_rsi.py --master rsi/templates/rsi_dashboard_user_20261117.html --out rsi/rsi_dashboard_live.html`, then `node qc/check_console.mjs` |
| 6 | PM QC | PM Bot | Read-only checks of each JSON (row counts, timestamps, required fields) and of the built HTML (size, SHA-256, feature markers) |
| 7 | Pages publish | Pages Bot | Cloud agent checks out `main`, replaces root `index.html` only, commits "Publish RSI dashboard <date> 3:45 PM CST run", pushes to `origin main` |
| 8 | Live SHA check | PM Bot | `curl -sSL "https://niransh84.github.io/Market-Breadth-Dashboard/?cb=$(date +%s)" \| sha256sum` must equal the build's SHA-256 |

If a data bot fails, it is skipped and its last good data is used. No retries
without Nerav's approval.

## Liquid Leaders criteria (standing since Nov 24, 2026)

- Price × Avg Volume 60D > $100M (`DOLLAR_VOL_MIN = 100_000_000`)
- Avg Volume 60D > 1M (`VOL_MIN = 1_000_000`, `scripts/yahoo_common.py`)
- ATR(14) % > 2.5 (`ATRP_MIN = 2.5`)

The TradingView Liquid name list is pulled in three avg-volume-60d windows:
[5M, ∞), [2M, 5M), [1M, 2M).

Note: the Liquid Leaders caption inside the dashboard template still reads
"Avg vol 60D > 4.99M". That caption is out of date; the filter applied to the
data is 1M. Fixing the caption is a dashboard change and needs Nerav's approval.

## What each file does

### scripts/ — data pulls
- `yahoo_common.py` — shared Yahoo client (crumb/cookie handling, retries),
  indicator math (EMA20/EMA60, ATR%), atomic writes, `.done` sidecars, industry
  mapping, Liquid thresholds.
- `yahoo_qqq_pull.py` — Nasdaq-100 list from TradingView (fallback: tickers in
  the current `qqq_data.json`); always adds ARM, ASML, PDD; Yahoo prices.
- `yahoo_liquid_pull.py` — Liquid universe = TradingView list ∪ Yahoo
  pre-filter ∪ last good, then the three Liquid post-filters above.
- `yahoo_etf_pull.py` — fixed 75-ETF universe from `etf_universe.json`; writes
  `expected` and `missing`.
- `crypto_process_tv1.py` — turns a saved TradingView1 crypto screener result
  into `crypto_data.json` (stablecoin exclusions, EMA50/EMA200 quadrants, RSI
  columns).
- `industry_map_yahoo.json` — Yahoo industry → dashboard industry vocabulary.
- `etf_universe.json` — the 75 ETFs and their short industry labels.
- `crypto_industry_map.json` — crypto category → industry.
- `crypto_tv1_scan_path.json` — the TradingView1 crypto screener call spec.

### rsi/ — dashboard build
- `refresh_user_rsi.py` — data-only refresh: reads the master template and
  replaces only the `const TS = {...}` timestamp line and the JSON between
  `/*DATASETS_START*/` and `/*DATASETS_END*/`; aborts if anything else changes.
- `templates/rsi_dashboard_user_20261117.html` — the master template (HTML/CSS/
  JS of the live RSI dashboard). It still carries the Nov 16, 2026 data blocks,
  which each refresh overwrites.

### qc/ — checks
- `check_console.mjs` — loads each tab in headless Chrome over CDP and reports
  console errors (Combine Bot runs this after each build).
- `shoot_live.sh` — screenshots each tab.

### docs/
- `YAHOO_RUNBOOK.md` — detailed pull runbook (TradingView list calls, fallbacks,
  validation). Its section 3 still lists the old `combine_market_breadth.py` and
  `build_focus_tab.py` steps; those are retired (see legacy/).

### legacy/ — superseded, kept for history, not used in the nightly run
- `scripts/combine_market_breadth.py`, `focus/build_focus_tab.py` — original
  Market Breadth dashboard build (retired Nov 18, 2026).
- `scripts/build_qqq_data.py`, `build_liquid_data.py`, `build_liquid_tv1.py`,
  `build_etf_data.py`, `fetch_etf_screener.py`, `fetch_liquid_screener.sh` —
  older TradingView-based pulls replaced by the Yahoo pulls.
- `rsi/build_rsi_dashboard.py` — earlier RSI builder ("review only").

## Dependencies
- Python 3.13, `pandas`, `yfinance` (pull venv: `/workspace/artifacts/yahoo_test/venv`)
- Node.js (for `qc/check_console.mjs`), headless Google Chrome

## Publishing note
Pages Bot's publish checks out `main`, replaces only root `index.html`, commits
and pushes (no force push). Other files in the repo, including this folder, are
left untouched. Files under `pipeline/` are also served by GitHub Pages as
static files (for example `/pipeline/README.md`).
