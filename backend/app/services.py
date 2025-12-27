from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from datetime import timedelta
from threading import Lock

import pandas as pd
from sqlalchemy import desc, func, select, text

from .models import CashDividend, DailyBar, DailyBarRaw, FundamentalsQuarterly, Instrument
from .providers import DailyBarsRequest, MarketDataProvider


_SMA_DEFAULT_LOOKBACK_DAYS = 365 * 6
_SMA_RECENT_ROWS = 200


_SCHEMA_LOCK = Lock()
_PG_COVERAGE_FUNCS_AVAILABLE: bool | None = None


@dataclass(frozen=True)
class SMAResult:
    ts_code: str
    window: int
    rows: list[dict]
    sma: list[float | None]


@dataclass(frozen=True)
class ValuationSnapshot:
    instrument_id: int
    trade_date: date
    close: float | None
    ttm_net_income: float | None
    market_cap: float | None
    pe_ttm: float | None
    dividend_ttm_per_share: float | None
    dividend_yield_ttm: float | None


def ensure_schema(session) -> None:
    from .models import Base

    # Creating/checking all tables on every request can be expensive (many catalog queries).
    # For MVP, ensure schema once per process.
    global _SCHEMA_ENSURED
    try:
        if _SCHEMA_ENSURED:
            return
    except NameError:
        _SCHEMA_ENSURED = False

    global _PG_COVERAGE_FUNCS_AVAILABLE

    # Avoid concurrent create_all storms on cold start.
    with _SCHEMA_LOCK:
        try:
            if _SCHEMA_ENSURED:
                return
        except NameError:
            pass

        engine = session.get_bind()
        Base.metadata.create_all(bind=engine)

        # Optional DB-side helpers (Postgres): stored SQL function for fast admin aggregations.
        if getattr(engine.dialect, "name", None) == "postgresql":
            try:
                _ensure_postgres_functions(session)
                _PG_COVERAGE_FUNCS_AVAILABLE = True
            except Exception:
                # Do not fail API startup if user lacks permissions to CREATE FUNCTION.
                try:
                    session.rollback()
                except Exception:
                    pass
                _PG_COVERAGE_FUNCS_AVAILABLE = False

        _SCHEMA_ENSURED = True


def postgres_coverage_funcs_available(session) -> bool:
    """Best-effort check/cached flag for whether DB-side coverage functions are usable."""

    global _PG_COVERAGE_FUNCS_AVAILABLE
    if _PG_COVERAGE_FUNCS_AVAILABLE is not None:
        return bool(_PG_COVERAGE_FUNCS_AVAILABLE)

    engine = session.get_bind()
    if getattr(engine.dialect, "name", None) != "postgresql":
        _PG_COVERAGE_FUNCS_AVAILABLE = False
        return False

    # If ensure_schema hasn't run yet, we don't know; default to False and let ensure_schema set it.
    _PG_COVERAGE_FUNCS_AVAILABLE = False
    return False


def _ensure_postgres_functions(session) -> None:
        # This function is idempotent. Keep SQL minimal and compatible.
        session.execute(
                text(
                        """
CREATE OR REPLACE FUNCTION coverage_summary(p_target_set text)
RETURNS TABLE (
    board text,
    total integer,
    has_daily integer,
    has_fundamentals integer,
    has_dividends integer
)
LANGUAGE sql
AS $$
WITH members AS (
    SELECT ts_code
    FROM target_set_members
    WHERE target_set = p_target_set
),
inst AS (
    SELECT m.ts_code, i.id AS instrument_id
    FROM members m
    LEFT JOIN instruments i ON i.ts_code = m.ts_code
),
inst_ids AS (
    SELECT instrument_id
    FROM inst
    WHERE instrument_id IS NOT NULL
),
daily AS (
    SELECT DISTINCT ON (instrument_id)
        instrument_id,
        trade_date AS latest_daily
    FROM daily_bars_raw
    WHERE instrument_id IN (SELECT instrument_id FROM inst_ids)
    ORDER BY instrument_id, trade_date DESC
),
fund AS (
    SELECT DISTINCT ON (instrument_id)
        instrument_id,
        period_end AS latest_fundamentals
    FROM fundamentals_quarterly
    WHERE instrument_id IN (SELECT instrument_id FROM inst_ids)
    ORDER BY instrument_id, period_end DESC
),
divs AS (
    SELECT DISTINCT ON (instrument_id)
        instrument_id,
        ex_date AS latest_dividends
    FROM cash_dividends
    WHERE instrument_id IN (SELECT instrument_id FROM inst_ids)
    ORDER BY instrument_id, ex_date DESC
),
joined AS (
    SELECT
        inst.ts_code,
        inst.instrument_id,
        daily.latest_daily,
        fund.latest_fundamentals,
        divs.latest_dividends
    FROM inst
    LEFT JOIN daily ON daily.instrument_id = inst.instrument_id
    LEFT JOIN fund  ON fund.instrument_id  = inst.instrument_id
    LEFT JOIN divs  ON divs.instrument_id  = inst.instrument_id
)
SELECT
    CASE
        WHEN split_part(ts_code, '.', 2) = 'BJ' OR left(split_part(ts_code, '.', 1), 1) = '8' THEN 'BSE'
        WHEN split_part(ts_code, '.', 2) = 'SH' AND left(split_part(ts_code, '.', 1), 3) = '688' THEN 'STAR'
        WHEN split_part(ts_code, '.', 2) = 'SH' THEN 'SH_MAIN'
        WHEN split_part(ts_code, '.', 2) = 'SZ' AND left(split_part(ts_code, '.', 1), 3) = '300' THEN 'CHINEXT'
        WHEN split_part(ts_code, '.', 2) = 'SZ' THEN 'SZ_MAIN'
        ELSE 'UNKNOWN'
    END AS board,
    COUNT(*)::int AS total,
    SUM(CASE WHEN latest_daily IS NULL THEN 0 ELSE 1 END)::int AS has_daily,
    SUM(CASE WHEN latest_fundamentals IS NULL THEN 0 ELSE 1 END)::int AS has_fundamentals,
    SUM(CASE WHEN latest_dividends IS NULL THEN 0 ELSE 1 END)::int AS has_dividends
FROM joined
GROUP BY 1
ORDER BY 1;
$$;

CREATE OR REPLACE FUNCTION coverage_items(p_target_set text)
RETURNS TABLE (
    ts_code text,
    board text,
    instrument_id integer,
    latest_daily date,
    latest_fundamentals date,
    latest_dividends date
)
LANGUAGE sql
AS $$
WITH members AS (
    SELECT ts_code
    FROM target_set_members
    WHERE target_set = p_target_set
),
inst AS (
    SELECT m.ts_code, i.id AS instrument_id
    FROM members m
    LEFT JOIN instruments i ON i.ts_code = m.ts_code
),
inst_ids AS (
    SELECT instrument_id
    FROM inst
    WHERE instrument_id IS NOT NULL
),
daily AS (
    SELECT DISTINCT ON (instrument_id)
        instrument_id,
        trade_date AS latest_daily
    FROM daily_bars_raw
    WHERE instrument_id IN (SELECT instrument_id FROM inst_ids)
    ORDER BY instrument_id, trade_date DESC
),
fund AS (
    SELECT DISTINCT ON (instrument_id)
        instrument_id,
        period_end AS latest_fundamentals
    FROM fundamentals_quarterly
    WHERE instrument_id IN (SELECT instrument_id FROM inst_ids)
    ORDER BY instrument_id, period_end DESC
),
divs AS (
    SELECT DISTINCT ON (instrument_id)
        instrument_id,
        ex_date AS latest_dividends
    FROM cash_dividends
    WHERE instrument_id IN (SELECT instrument_id FROM inst_ids)
    ORDER BY instrument_id, ex_date DESC
)
SELECT
    inst.ts_code,
    CASE
        WHEN split_part(inst.ts_code, '.', 2) = 'BJ' OR left(split_part(inst.ts_code, '.', 1), 1) = '8' THEN 'BSE'
        WHEN split_part(inst.ts_code, '.', 2) = 'SH' AND left(split_part(inst.ts_code, '.', 1), 3) = '688' THEN 'STAR'
        WHEN split_part(inst.ts_code, '.', 2) = 'SH' THEN 'SH_MAIN'
        WHEN split_part(inst.ts_code, '.', 2) = 'SZ' AND left(split_part(inst.ts_code, '.', 1), 3) = '300' THEN 'CHINEXT'
        WHEN split_part(inst.ts_code, '.', 2) = 'SZ' THEN 'SZ_MAIN'
        ELSE 'UNKNOWN'
    END AS board,
    inst.instrument_id,
    daily.latest_daily,
    fund.latest_fundamentals,
    divs.latest_dividends
FROM inst
LEFT JOIN daily ON daily.instrument_id = inst.instrument_id
LEFT JOIN fund  ON fund.instrument_id  = inst.instrument_id
LEFT JOIN divs  ON divs.instrument_id  = inst.instrument_id
ORDER BY inst.ts_code;
$$;

CREATE OR REPLACE FUNCTION valuation_snapshot_components(
    p_instrument_id integer,
    p_trade_date date
)
RETURNS TABLE (
    close numeric,
    shares numeric,
    ttm_net_income numeric,
    dividend_ttm_per_share numeric
)
LANGUAGE sql
STABLE
AS $$
WITH q AS (
    SELECT net_income
    FROM fundamentals_quarterly
    WHERE instrument_id = p_instrument_id AND period_end <= p_trade_date
    ORDER BY period_end DESC
    LIMIT 4
),
ni AS (
    SELECT
        COUNT(*)::int AS n,
        COALESCE(BOOL_OR(net_income IS NULL), FALSE) AS has_null,
        SUM(net_income) AS sum_net_income
    FROM q
),
shares AS (
    SELECT shares_outstanding
    FROM fundamentals_quarterly
    WHERE instrument_id = p_instrument_id
      AND period_end <= p_trade_date
      AND shares_outstanding IS NOT NULL
    ORDER BY period_end DESC
    LIMIT 1
),
price AS (
    SELECT close
    FROM daily_bars_raw
    WHERE instrument_id = p_instrument_id AND trade_date = p_trade_date
    LIMIT 1
),
divs AS (
    SELECT SUM(cash_dividend_per_share) AS div_sum
    FROM cash_dividends
    WHERE instrument_id = p_instrument_id
      AND ex_date > (p_trade_date - INTERVAL '365 days')
      AND ex_date <= p_trade_date
)
SELECT
    (SELECT close FROM price) AS close,
    (SELECT shares_outstanding FROM shares) AS shares,
    CASE
        WHEN (SELECT n FROM ni) >= 4 AND NOT (SELECT has_null FROM ni) THEN (SELECT sum_net_income FROM ni)
        ELSE NULL
    END AS ttm_net_income,
    (SELECT div_sum FROM divs) AS dividend_ttm_per_share;
$$;
"""
                )
        )

        # Ensure constraints exist for fast ON CONFLICT bulk writes.
        # Must not fail startup if duplicates exist or permissions are missing.
        try:
            session.execute(
                text(
                    """
CREATE UNIQUE INDEX IF NOT EXISTS ux_cash_dividends_instrument_ex_date
    ON cash_dividends (instrument_id, ex_date);
                    """
                )
            )
        except Exception:
            try:
                session.rollback()
            except Exception:
                pass

        session.commit()


def get_or_create_cn_instrument_from_ts_code(
    session,
    *,
    ts_code: str,
    name: str | None = None,
) -> Instrument:
    """Create or fetch an A-share instrument.

    ts_code follows TuShare style: 000001.SZ / 600519.SH.
    """
    parts = ts_code.split(".")
    if len(parts) != 2:
        raise ValueError("ts_code must look like 600519.SH or 000001.SZ")

    symbol, suffix = parts[0], parts[1].upper()
    exchange = "SSE" if suffix == "SH" else "SZSE" if suffix == "SZ" else suffix
    market = "CN"

    engine = session.get_bind()
    if getattr(engine.dialect, "name", None) == "postgresql":
        try:
            from sqlalchemy.dialects.postgresql import insert as pg_insert

            stmt = pg_insert(Instrument).values(
                {
                    "market": market,
                    "exchange": exchange,
                    "symbol": symbol,
                    "ts_code": ts_code,
                    "name": name,
                    "currency": "CNY",
                    "exchange_tz": "Asia/Shanghai",
                }
            )

            # One round-trip: upsert + return the ORM row.
            stmt = stmt.on_conflict_do_update(
                index_elements=["market", "exchange", "symbol"],
                set_={
                    "ts_code": stmt.excluded.ts_code,
                    # Do not overwrite a non-null name with null.
                    "name": func.coalesce(stmt.excluded.name, Instrument.name),
                    "currency": stmt.excluded.currency,
                    "exchange_tz": stmt.excluded.exchange_tz,
                },
            ).returning(Instrument)

            inst = session.execute(stmt).scalar_one()
            session.commit()
            return inst
        except Exception:
            try:
                session.rollback()
            except Exception:
                pass

    # Generic fallback (may take 2 round-trips): SELECT then INSERT.
    existing = session.execute(
        select(Instrument).where(
            Instrument.market == market,
            Instrument.exchange == exchange,
            Instrument.symbol == symbol,
        )
    ).scalar_one_or_none()
    if existing:
        if existing.ts_code is None and ts_code:
            existing.ts_code = ts_code
        if existing.name is None and name:
            existing.name = name
        session.add(existing)
        session.commit()
        return existing

    inst = Instrument(
        market=market,
        exchange=exchange,
        symbol=symbol,
        ts_code=ts_code,
        name=name,
        currency="CNY",
        exchange_tz="Asia/Shanghai",
    )
    session.add(inst)
    session.commit()
    return inst


def compute_ttm_from_quarterly(values: list[float | None]) -> float | None:
    if len(values) < 4:
        return None
    if any(v is None for v in values[:4]):
        return None
    return float(sum(values[:4]))


def get_close_price(session, *, instrument_id: int, trade_date: date) -> float | None:
    row = session.execute(
        select(DailyBarRaw.close).where(
            DailyBarRaw.instrument_id == instrument_id,
            DailyBarRaw.trade_date == trade_date,
        )
    ).scalar_one_or_none()
    return None if row is None else float(row)


def compute_ttm_net_income(session, *, instrument_id: int, as_of_date: date) -> float | None:
    rows = session.execute(
        select(FundamentalsQuarterly.net_income)
        .where(
            FundamentalsQuarterly.instrument_id == instrument_id,
            FundamentalsQuarterly.period_end <= as_of_date,
        )
        .order_by(desc(FundamentalsQuarterly.period_end))
        .limit(4)
    ).scalars().all()
    return compute_ttm_from_quarterly([None if r is None else float(r) for r in rows])


def compute_ttm_revenue(session, *, instrument_id: int, as_of_date: date) -> float | None:
    rows = session.execute(
        select(FundamentalsQuarterly.revenue)
        .where(
            FundamentalsQuarterly.instrument_id == instrument_id,
            FundamentalsQuarterly.period_end <= as_of_date,
        )
        .order_by(desc(FundamentalsQuarterly.period_end))
        .limit(4)
    ).scalars().all()
    return compute_ttm_from_quarterly([None if r is None else float(r) for r in rows])


def compute_dividend_ttm_per_share(session, *, instrument_id: int, as_of_date: date) -> float | None:
    start = as_of_date - timedelta(days=365)
    s = session.execute(
        select(func.sum(CashDividend.cash_dividend_per_share)).where(
            CashDividend.instrument_id == instrument_id,
            CashDividend.ex_date > start,
            CashDividend.ex_date <= as_of_date,
        )
    ).scalar_one_or_none()

    return None if s is None else float(s)


def get_latest_shares_outstanding(session, *, instrument_id: int, as_of_date: date) -> float | None:
    shares = session.execute(
        select(FundamentalsQuarterly.shares_outstanding)
        .where(
            FundamentalsQuarterly.instrument_id == instrument_id,
            FundamentalsQuarterly.period_end <= as_of_date,
            FundamentalsQuarterly.shares_outstanding.is_not(None),
        )
        .order_by(desc(FundamentalsQuarterly.period_end))
        .limit(1)
    ).scalar_one_or_none()
    return None if shares is None else float(shares)


def compute_market_cap(
    session,
    *,
    instrument_id: int,
    trade_date: date,
) -> float | None:
    close = get_close_price(session, instrument_id=instrument_id, trade_date=trade_date)
    if close is None:
        return None
    shares = get_latest_shares_outstanding(session, instrument_id=instrument_id, as_of_date=trade_date)
    if shares is None:
        return None
    return float(close * shares)


def compute_pe_ttm(
    session,
    *,
    instrument_id: int,
    trade_date: date,
) -> float | None:
    market_cap = compute_market_cap(session, instrument_id=instrument_id, trade_date=trade_date)
    ttm_net_income = compute_ttm_net_income(session, instrument_id=instrument_id, as_of_date=trade_date)
    if market_cap is None or ttm_net_income is None:
        return None
    if ttm_net_income <= 0:
        return None
    return float(market_cap / ttm_net_income)


def compute_dividend_yield_ttm(
    session,
    *,
    instrument_id: int,
    trade_date: date,
) -> float | None:
    close = get_close_price(session, instrument_id=instrument_id, trade_date=trade_date)
    if close is None or close <= 0:
        return None
    div = compute_dividend_ttm_per_share(session, instrument_id=instrument_id, as_of_date=trade_date)
    if div is None:
        return None
    return float(div / close)


def get_valuation_snapshot(session, *, instrument_id: int, trade_date: date) -> ValuationSnapshot:
    # Over an SSH tunnel, multiple small queries add up quickly.
    # Prefer a single Postgres stored-function call to fetch all components.
    engine = session.get_bind()
    if getattr(engine.dialect, "name", None) == "postgresql":
        row = session.execute(
            text(
                """
SELECT
    close,
    shares,
    ttm_net_income,
    dividend_ttm_per_share
FROM valuation_snapshot_components(:iid, :d);
                """
            ),
            {"iid": instrument_id, "d": trade_date},
        ).one()

        close = None if row.close is None else float(row.close)
        shares = None if row.shares is None else float(row.shares)

        ttm_net_income = None if row.ttm_net_income is None else float(row.ttm_net_income)
        dividend_ttm_per_share = None if row.dividend_ttm_per_share is None else float(row.dividend_ttm_per_share)

        market_cap = None
        if close is not None and shares is not None:
            market_cap = float(close * shares)

        pe_ttm = None
        if market_cap is not None and ttm_net_income is not None and ttm_net_income > 0:
            pe_ttm = float(market_cap / ttm_net_income)

        dividend_yield_ttm = None
        if close is not None and close > 0 and dividend_ttm_per_share is not None:
            dividend_yield_ttm = float(dividend_ttm_per_share / close)

        return ValuationSnapshot(
            instrument_id=instrument_id,
            trade_date=trade_date,
            close=close,
            ttm_net_income=ttm_net_income,
            market_cap=market_cap,
            pe_ttm=pe_ttm,
            dividend_ttm_per_share=dividend_ttm_per_share,
            dividend_yield_ttm=dividend_yield_ttm,
        )

    # Generic fallback: keep existing multi-query logic.
    close = get_close_price(session, instrument_id=instrument_id, trade_date=trade_date)
    ttm_net_income = compute_ttm_net_income(session, instrument_id=instrument_id, as_of_date=trade_date)
    market_cap = compute_market_cap(session, instrument_id=instrument_id, trade_date=trade_date)
    pe_ttm = None
    if market_cap is not None and ttm_net_income is not None and ttm_net_income > 0:
        pe_ttm = float(market_cap / ttm_net_income)

    dividend_ttm_per_share = compute_dividend_ttm_per_share(session, instrument_id=instrument_id, as_of_date=trade_date)
    dividend_yield_ttm = compute_dividend_yield_ttm(session, instrument_id=instrument_id, trade_date=trade_date)

    return ValuationSnapshot(
        instrument_id=instrument_id,
        trade_date=trade_date,
        close=close,
        ttm_net_income=ttm_net_income,
        market_cap=market_cap,
        pe_ttm=pe_ttm,
        dividend_ttm_per_share=dividend_ttm_per_share,
        dividend_yield_ttm=dividend_yield_ttm,
    )


def upsert_daily_bars(session, ts_code: str, df: pd.DataFrame) -> int:
    if df.empty:
        return 0

    # Normalize and keep only required columns.
    cols = [c for c in ["trade_date", "open", "high", "low", "close", "volume", "amount"] if c in df.columns]
    df = df[cols].copy()
    if "trade_date" not in df.columns:
        return 0

    # Drop obviously invalid rows early.
    df = df.dropna(subset=["trade_date", "open", "high", "low", "close"])
    if df.empty:
        return 0

    # Postgres fast-path: bulk insert + ON CONFLICT DO NOTHING using the unique index.
    engine = session.get_bind()
    if getattr(engine.dialect, "name", None) == "postgresql":
        try:
            from sqlalchemy.dialects.postgresql import insert as pg_insert

            records: list[dict] = []
            for rec in df.to_dict(orient="records"):
                records.append(
                    {
                        "ts_code": ts_code,
                        "trade_date": rec["trade_date"],
                        "open": float(rec["open"]),
                        "high": float(rec["high"]),
                        "low": float(rec["low"]),
                        "close": float(rec["close"]),
                        "volume": None if pd.isna(rec.get("volume")) else float(rec.get("volume")),
                        "amount": None if pd.isna(rec.get("amount")) else float(rec.get("amount")),
                    }
                )

            stmt = pg_insert(DailyBar).values(records)
            stmt = stmt.on_conflict_do_nothing(index_elements=["ts_code", "trade_date"])
            result = session.execute(stmt)
            session.commit()

            # rowcount can be -1 depending on driver; treat that as unknown -> return 0.
            return int(result.rowcount) if (result.rowcount is not None and result.rowcount >= 0) else 0
        except Exception:
            # Fall back to generic approach below.
            session.rollback()

    # Generic fallback: only check existing dates inside this incoming range.
    min_date = df["trade_date"].min()
    max_date = df["trade_date"].max()
    existing_dates = set(
        session.execute(
            select(DailyBar.trade_date).where(
                DailyBar.ts_code == ts_code,
                DailyBar.trade_date >= min_date,
                DailyBar.trade_date <= max_date,
            )
        ).scalars().all()
    )

    inserted = 0
    for _, row in df.iterrows():
        trade_date: date = row["trade_date"]
        if trade_date in existing_dates:
            continue

        session.add(
            DailyBar(
                ts_code=ts_code,
                trade_date=trade_date,
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=None if pd.isna(row.get("volume")) else float(row.get("volume")),
                amount=None if pd.isna(row.get("amount")) else float(row.get("amount")),
            )
        )
        inserted += 1

    session.commit()
    return inserted


def load_daily_bars(session, ts_code: str, limit: int = 4000) -> pd.DataFrame:
    # We almost always want the most recent bars for analytics endpoints.
    # Query latest N rows and then reverse in Python to keep ascending order.
    limit = max(1, int(limit))
    rows = session.execute(
        select(DailyBar)
        .where(DailyBar.ts_code == ts_code)
        .order_by(DailyBar.trade_date.desc())
        .limit(limit)
    ).scalars().all()
    rows = list(reversed(rows))

    if not rows:
        return pd.DataFrame(columns=["trade_date", "open", "high", "low", "close", "volume", "amount"])

    return pd.DataFrame(
        [
            {
                "ts_code": ts_code,
                "trade_date": r.trade_date,
                "open": r.open,
                "high": r.high,
                "low": r.low,
                "close": r.close,
                "volume": r.volume,
                "amount": r.amount,
            }
            for r in rows
        ]
    )


def compute_sma(df: pd.DataFrame, window: int) -> list[float | None]:
    if df.empty:
        return []
    s = df["close"].rolling(window=window, min_periods=window).mean()
    return [None if pd.isna(x) else float(x) for x in s.to_list()]


def get_sma(
    *,
    session,
    provider: MarketDataProvider,
    ts_code: str,
    window: int,
    refresh: bool = False,
    no_fetch: bool = False,
) -> SMAResult:
    ensure_schema(session)

    # Fetching full history from AkShare (default start=19900101) is very slow.
    # For the SMA endpoint, we only need a recent window to compute the last 200 points.
    today = date.today()

    latest_db_date = session.execute(
        select(DailyBar.trade_date)
        .where(DailyBar.ts_code == ts_code)
        .order_by(DailyBar.trade_date.desc())
        .limit(1)
    ).scalar_one_or_none()

    # When called from an HTTP request that wants to stay fast (stale-while-revalidate),
    # we may explicitly disable fetching even if the DB is empty.
    should_fetch = (not no_fetch) and (refresh or (latest_db_date is None))
    if should_fetch:
        if latest_db_date is None:
            start = today - timedelta(days=_SMA_DEFAULT_LOOKBACK_DAYS)
        else:
            # Small overlap to handle corrections/late data.
            start = latest_db_date - timedelta(days=10)

        df = provider.fetch_daily_bars(DailyBarsRequest(ts_code=ts_code, start=start, end=today))
        upsert_daily_bars(session, ts_code=ts_code, df=df)

    # Only fetch what we need to compute SMA for the last _SMA_RECENT_ROWS points.
    # Over an SSH tunnel, pulling 1000 rows per request adds noticeable latency.
    needed = max(300, window + _SMA_RECENT_ROWS + 5)
    df_db = load_daily_bars(session, ts_code=ts_code, limit=needed)
    if df_db.empty and (not no_fetch):
        # One last attempt with a wider window, useful for brand new symbols.
        start = today - timedelta(days=_SMA_DEFAULT_LOOKBACK_DAYS)
        df = provider.fetch_daily_bars(DailyBarsRequest(ts_code=ts_code, start=start, end=today))
        upsert_daily_bars(session, ts_code=ts_code, df=df)
        df_db = load_daily_bars(session, ts_code=ts_code, limit=needed)

    sma = compute_sma(df_db, window)
    rows = df_db.tail(_SMA_RECENT_ROWS).to_dict(orient="records")
    sma_tail = sma[-len(rows) :] if rows else []

    return SMAResult(ts_code=ts_code, window=window, rows=rows, sma=sma_tail)
