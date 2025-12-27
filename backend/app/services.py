from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from datetime import timedelta

import pandas as pd
from sqlalchemy import desc, select

from .models import CashDividend, DailyBar, DailyBarRaw, FundamentalsQuarterly, Instrument
from .providers import DailyBarsRequest, MarketDataProvider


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

    engine = session.get_bind()
    Base.metadata.create_all(bind=engine)
    _SCHEMA_ENSURED = True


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

    existing = session.execute(
        select(Instrument).where(
            Instrument.market == market,
            Instrument.exchange == exchange,
            Instrument.symbol == symbol,
        )
    ).scalar_one_or_none()
    if existing:
        if existing.ts_code is None:
            existing.ts_code = ts_code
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
    val = session.execute(
        select(CashDividend.cash_dividend_per_share)
        .where(
            CashDividend.instrument_id == instrument_id,
            CashDividend.ex_date > start,
            CashDividend.ex_date <= as_of_date,
        )
    ).scalars().all()

    if not val:
        return None
    return float(sum(float(x) for x in val if x is not None))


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
    close = get_close_price(session, instrument_id=instrument_id, trade_date=trade_date)
    ttm_net_income = compute_ttm_net_income(session, instrument_id=instrument_id, as_of_date=trade_date)
    market_cap = compute_market_cap(session, instrument_id=instrument_id, trade_date=trade_date)
    pe_ttm = None
    if market_cap is not None and ttm_net_income is not None and ttm_net_income > 0:
        pe_ttm = float(market_cap / ttm_net_income)

    dividend_ttm_per_share = compute_dividend_ttm_per_share(
        session, instrument_id=instrument_id, as_of_date=trade_date
    )
    dividend_yield_ttm = compute_dividend_yield_ttm(
        session, instrument_id=instrument_id, trade_date=trade_date
    )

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

    existing_dates = set(
        session.execute(
            select(DailyBar.trade_date).where(DailyBar.ts_code == ts_code)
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
    rows = session.execute(
        select(DailyBar)
        .where(DailyBar.ts_code == ts_code)
        .order_by(DailyBar.trade_date.asc())
        .limit(limit)
    ).scalars().all()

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
) -> SMAResult:
    ensure_schema(session)

    if refresh:
        df = provider.fetch_daily_bars(DailyBarsRequest(ts_code=ts_code))
        upsert_daily_bars(session, ts_code=ts_code, df=df)

    df_db = load_daily_bars(session, ts_code=ts_code)
    if df_db.empty:
        df = provider.fetch_daily_bars(DailyBarsRequest(ts_code=ts_code))
        upsert_daily_bars(session, ts_code=ts_code, df=df)
        df_db = load_daily_bars(session, ts_code=ts_code)

    sma = compute_sma(df_db, window)
    rows = df_db.tail(200).to_dict(orient="records")
    sma_tail = sma[-len(rows) :] if rows else []

    return SMAResult(ts_code=ts_code, window=window, rows=rows, sma=sma_tail)
