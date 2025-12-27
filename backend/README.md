# Invest MVP Backend

## What it does
- FastAPI backend
- Connects to your remote PostgreSQL (`xq.jjol.cn`) via `DATABASE_URL`
- Uses a free provider (AkShare) to fetch China A-share daily bars
- Stores bars into Postgres and exposes a simple SMA endpoint

## Setup
1) Create env file:
- Copy `.env.example` to `.env`
- Fill `DATABASE_URL`

### SSH tunnel option
SSH tunnel is the recommended default.

One-click dev (Git Bash) from repo root:
- `bash scripts/dev.sh`

If you want to run only a tunnel (Git Bash):
- `bash scripts/ssh_tunnel.sh xq.jjol.cn root 5433 5432`

If `5433` is already used on your machine, pick another local port (e.g. `5434`).

2) Install deps:
- From repo root:
  - `C:/invest/.venv/Scripts/python.exe -m pip install -e backend`

3) Run:
- `C:/invest/.venv/Scripts/python.exe -m uvicorn app.main:app --reload --port 8000`

## Endpoints
- `GET /health`
- `GET /health/db`
- `GET /api/sma?ts_code=600519.SH&window=20&refresh=true`
- `GET /api/valuation/snapshot?ts_code=600519.SH` (reads internal tables; no refresh)

## Internal data platform (Postgres tables)

The MVP started with a single table (`daily_bars`) keyed by `ts_code` for the SMA demo.

To support long-horizon valuation research across markets (CN/US/HK), the backend also defines
a minimal set of *core tables* keyed by an internal integer `instrument_id` (autoincrement).

### Tables

1) `instruments`
- Canonical master data. Unique by `(market, exchange, symbol)`.
- Examples:
  - CN: market=`CN`, exchange=`SSE`/`SZSE`, symbol=`600519`/`000001`, optional `ts_code` like `600519.SH`.
  - US: market=`US`, exchange=`NASDAQ`/`NYSE`, symbol=`AAPL`.
  - HK: market=`HK`, exchange=`HKEX`, symbol=`0700`.

2) `daily_bars_raw`
- Raw daily OHLCV stored per `(instrument_id, trade_date)`.
- This is the long-term storage for daily price history.

3) `intraday_bars_1h`
- 1-hour OHLCV stored per `(instrument_id, bar_start_local)`.
- Timestamps are stored in the exchange local timezone (timezone name should be saved on `instruments.exchange_tz`).
- Intended for short retention (e.g. 30/90 days). Dropping old partitions is recommended if you add partitioning.

4) `fundamentals_quarterly`
- Quarterly fundamental fields per `(instrument_id, period_end)`:
  - `revenue`, `cogs`, `gross_profit`, `net_income`, optional `shares_outstanding`.
- Used to compute TTM metrics.

5) `cash_dividends`
- Cash dividend events keyed by `instrument_id` and `ex_date`.
- Stores `cash_dividend_per_share` (per-share cash amount) and optional dates (`declared_date`, `pay_date`).

### Valuation formulas (internal conventions)

TTM (trailing 12 months) metrics are computed from quarterly rows:

- `TTM(net_income) = sum(last_4_quarters(net_income))`
- `TTM(revenue) = sum(last_4_quarters(revenue))`

Dividend yield uses a rolling 12 months window based on ex-date:

- `DividendTTMPerShare(t) = sum(cash_dividend_per_share where ex_date in (t-365d, t])`
- `DividendYieldTTM(t) = DividendTTMPerShare(t) / Close(t)`

PE uses market cap divided by TTM net income:

- `MarketCap(t) = Close(t) * SharesOutstanding(as_of=t)`
- `PE_TTM(t) = MarketCap(t) / TTM(net_income)`
  - If `TTM(net_income) <= 0`, `PE_TTM` should be treated as NULL / not comparable.

### Recommended ingestion order (CN-first)

1) Create `instruments` (CN from `ts_code` is supported by helper `get_or_create_cn_instrument_from_ts_code`).
2) Load `daily_bars_raw` (AkShare is fine for CN daily bars for research).
3) Load `fundamentals_quarterly` (BaoStock is a good free source for CN quarterly fundamentals).
4) Load `cash_dividends` (BaoStock/AkShare depending on availability).
5) (Optional) Load `intraday_bars_1h` with short retention.

Once (2)-(4) are populated, you can compute:
- `PE_TTM` via `market_cap / ttm_net_income`
- `DividendYieldTTM`

## CN ingestion CLI (daily + fundamentals + dividends)

This repo includes a small ingestion script for CN A-shares that writes into:
- `instruments`
- `daily_bars_raw` (AkShare)
- `fundamentals_quarterly` (BaoStock)
- `cash_dividends` (AkShare)

Run from repo root:
- `C:/invest/.venv/Scripts/python.exe -m app.ingest_cn --ts-code 600519.SH`

Batch examples:
- `C:/invest/.venv/Scripts/python.exe -m app.ingest_cn --ts-codes 600519.SH,000001.SZ --continue-on-error --sleep-seconds 0.2`
- `C:/invest/.venv/Scripts/python.exe -m app.ingest_cn --ts-codes-file scripts/ts_codes_cn.txt --continue-on-error --sleep-seconds 0.2 --max-items 200`

Incremental reruns (recommended for large batches):
- `C:/invest/.venv/Scripts/python.exe -m app.ingest_cn --ts-codes-file scripts/ts_codes_cn.txt --resume --continue-on-error --sleep-seconds 0.2`
- Use `--force` to ignore resume checks.

Fast incremental reruns (skip already-fresh symbols):
- `C:/invest/.venv/Scripts/python.exe -m app.ingest_cn --ts-codes-file scripts/ts_codes_cn.txt --resume --skip-if-complete --continue-on-error --sleep-seconds 0.2`

Speed tips:
- First pass: restrict fundamentals to recent years (much faster):
  - `C:/invest/.venv/Scripts/python.exe -m app.ingest_cn --ts-codes-file scripts/ts_codes_cn.txt --fundamentals --fundamentals-years-back 6 --continue-on-error --sleep-seconds 0.2`

Generate CSI300/CSI500 lists (free, via AkShare):
- `C:/invest/.venv/Scripts/python.exe scripts/update_cn_constituents.py --out scripts/ts_codes_cn.txt`

Optional flags:
- `--daily` only ingest daily bars
- `--fundamentals` only ingest quarterly fundamentals
- `--dividends` only ingest cash dividends
- `--start-date 2010-01-01 --end-date 2025-12-31`
- `--fundamentals-start-year 2005`
