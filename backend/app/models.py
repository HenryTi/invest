from __future__ import annotations

from sqlalchemy import Boolean, Date, DateTime, Float, ForeignKey, Index, Integer, String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class DailyBar(Base):
    __tablename__ = "daily_bars"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    ts_code: Mapped[str] = mapped_column(String(16), nullable=False)
    trade_date: Mapped[object] = mapped_column(Date, nullable=False)

    open: Mapped[float] = mapped_column(Float, nullable=False)
    high: Mapped[float] = mapped_column(Float, nullable=False)
    low: Mapped[float] = mapped_column(Float, nullable=False)
    close: Mapped[float] = mapped_column(Float, nullable=False)

    volume: Mapped[float] = mapped_column(Float, nullable=True)
    amount: Mapped[float] = mapped_column(Float, nullable=True)


Index("ix_daily_bars_code_date", DailyBar.ts_code, DailyBar.trade_date, unique=True)


class Instrument(Base):
    __tablename__ = "instruments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    # Canonical identifiers
    market: Mapped[str] = mapped_column(String(8), nullable=False)  # CN / US / HK
    exchange: Mapped[str] = mapped_column(String(16), nullable=False)  # SSE / SZSE / HKEX / NASDAQ ...
    symbol: Mapped[str] = mapped_column(String(32), nullable=False)  # 600519 / 0700 / AAPL

    # Optional convenience identifiers
    ts_code: Mapped[str | None] = mapped_column(String(16), nullable=True)  # 600519.SH
    name: Mapped[str | None] = mapped_column(String(128), nullable=True)

    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CNY")
    exchange_tz: Mapped[str | None] = mapped_column(String(64), nullable=True)  # e.g. Asia/Shanghai


Index("ix_instruments_market_exchange_symbol", Instrument.market, Instrument.exchange, Instrument.symbol, unique=True)
Index("ix_instruments_ts_code", Instrument.ts_code, unique=False)


class DailyBarRaw(Base):
    __tablename__ = "daily_bars_raw"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    instrument_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("instruments.id", ondelete="CASCADE"), nullable=False
    )
    trade_date: Mapped[object] = mapped_column(Date, nullable=False)

    open: Mapped[float] = mapped_column(Float, nullable=False)
    high: Mapped[float] = mapped_column(Float, nullable=False)
    low: Mapped[float] = mapped_column(Float, nullable=False)
    close: Mapped[float] = mapped_column(Float, nullable=False)

    volume: Mapped[float | None] = mapped_column(Float, nullable=True)
    turnover: Mapped[float | None] = mapped_column(Float, nullable=True)

    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CNY")
    source: Mapped[str | None] = mapped_column(String(32), nullable=True)


Index("ix_daily_bars_raw_instrument_date", DailyBarRaw.instrument_id, DailyBarRaw.trade_date, unique=True)
Index("ix_daily_bars_raw_date", DailyBarRaw.trade_date, unique=False)


class IntradayBar1H(Base):
    __tablename__ = "intraday_bars_1h"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    instrument_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("instruments.id", ondelete="CASCADE"), nullable=False
    )

    # Stored in the exchange's local timezone (timestamp without tz). The timezone itself is on instruments.exchange_tz.
    bar_start_local: Mapped[object] = mapped_column(DateTime(timezone=False), nullable=False)

    open: Mapped[float] = mapped_column(Float, nullable=False)
    high: Mapped[float] = mapped_column(Float, nullable=False)
    low: Mapped[float] = mapped_column(Float, nullable=False)
    close: Mapped[float] = mapped_column(Float, nullable=False)

    volume: Mapped[float | None] = mapped_column(Float, nullable=True)
    turnover: Mapped[float | None] = mapped_column(Float, nullable=True)

    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CNY")
    source: Mapped[str | None] = mapped_column(String(32), nullable=True)


Index(
    "ix_intraday_bars_1h_instrument_start",
    IntradayBar1H.instrument_id,
    IntradayBar1H.bar_start_local,
    unique=True,
)


class FundamentalsQuarterly(Base):
    __tablename__ = "fundamentals_quarterly"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    instrument_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("instruments.id", ondelete="CASCADE"), nullable=False
    )

    period_end: Mapped[object] = mapped_column(Date, nullable=False)  # report period end date
    filing_date: Mapped[object | None] = mapped_column(Date, nullable=True)  # disclosed/published date

    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CNY")
    source: Mapped[str | None] = mapped_column(String(32), nullable=True)

    # Income statement fields (quarterly)
    revenue: Mapped[float | None] = mapped_column(Float, nullable=True)
    cogs: Mapped[float | None] = mapped_column(Float, nullable=True)  # cost of goods sold /营业成本
    gross_profit: Mapped[float | None] = mapped_column(Float, nullable=True)
    net_income: Mapped[float | None] = mapped_column(Float, nullable=True)  # prefer attributable to parent if possible

    # Capitalization helper
    shares_outstanding: Mapped[float | None] = mapped_column(Float, nullable=True)  # total shares


Index(
    "ix_fundamentals_quarterly_instrument_period",
    FundamentalsQuarterly.instrument_id,
    FundamentalsQuarterly.period_end,
    unique=True,
)
Index("ix_fundamentals_quarterly_period", FundamentalsQuarterly.period_end, unique=False)


class CashDividend(Base):
    __tablename__ = "cash_dividends"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    instrument_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("instruments.id", ondelete="CASCADE"), nullable=False
    )

    declared_date: Mapped[object | None] = mapped_column(Date, nullable=True)
    ex_date: Mapped[object] = mapped_column(Date, nullable=False)
    pay_date: Mapped[object | None] = mapped_column(Date, nullable=True)

    cash_dividend_per_share: Mapped[float] = mapped_column(Float, nullable=False)
    currency: Mapped[str] = mapped_column(String(8), nullable=False, default="CNY")
    source: Mapped[str | None] = mapped_column(String(32), nullable=True)


Index("ix_cash_dividends_instrument_ex_date", CashDividend.instrument_id, CashDividend.ex_date, unique=False)


class IngestionSetting(Base):
    __tablename__ = "ingestion_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(String(512), nullable=False)


class IngestionRun(Base):
    __tablename__ = "ingestion_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[object] = mapped_column(DateTime(timezone=False), nullable=False)

    target_set: Mapped[str] = mapped_column(String(32), nullable=False)  # e.g. hs300_zz500 / all_cn
    mode: Mapped[str] = mapped_column(String(16), nullable=False)  # resume / force

    total: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    succeeded: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    inserted_daily_bars: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    inserted_fundamentals: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    inserted_dividends: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    done: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    error: Mapped[str | None] = mapped_column(String(1024), nullable=True)


Index("ix_ingestion_runs_created_at", IngestionRun.created_at)
Index("ix_ingestion_runs_target_set", IngestionRun.target_set)


class IngestionRunItem(Base):
    __tablename__ = "ingestion_run_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("ingestion_runs.id", ondelete="CASCADE"), nullable=False
    )

    ts_code: Mapped[str] = mapped_column(String(16), nullable=False)
    instrument_id: Mapped[int | None] = mapped_column(Integer, nullable=True)

    ok: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    error: Mapped[str | None] = mapped_column(String(1024), nullable=True)

    inserted_daily_bars: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    inserted_fundamentals: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    inserted_dividends: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


Index("ix_ingestion_run_items_run", IngestionRunItem.run_id)
Index("ix_ingestion_run_items_ts_code", IngestionRunItem.ts_code)
