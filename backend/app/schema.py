from __future__ import annotations

from datetime import date
from pydantic import BaseModel


class DailyBarOut(BaseModel):
    ts_code: str
    trade_date: date
    open: float
    high: float
    low: float
    close: float
    volume: float | None = None
    amount: float | None = None


class SMAResponse(BaseModel):
    ts_code: str
    window: int
    rows: list[DailyBarOut]
    sma: list[float | None]


class ValuationSnapshotOut(BaseModel):
    ts_code: str
    instrument_id: int
    trade_date: date

    close: float | None = None
    ttm_net_income: float | None = None
    market_cap: float | None = None
    pe_ttm: float | None = None

    dividend_ttm_per_share: float | None = None
    dividend_yield_ttm: float | None = None


class IngestionSettingsOut(BaseModel):
    target_set: str
    schedule_time: str
    enabled: bool
    do_daily: bool
    do_fundamentals: bool
    do_dividends: bool
    mode: str


class IngestionSettingsIn(BaseModel):
    target_set: str | None = None
    schedule_time: str | None = None
    enabled: bool | None = None
    do_daily: bool | None = None
    do_fundamentals: bool | None = None
    do_dividends: bool | None = None
    mode: str | None = None


class IngestionRunOut(BaseModel):
    id: int
    created_at: str
    target_set: str
    mode: str
    total: int
    succeeded: int
    failed: int
    inserted_daily_bars: int
    inserted_fundamentals: int
    inserted_dividends: int
    done: bool
    error: str | None = None


class IngestionCoverageItemOut(BaseModel):
    ts_code: str
    board: str
    instrument_id: int | None = None
    latest_daily: str | None = None
    latest_fundamentals: str | None = None
    latest_dividends: str | None = None


class IngestionCoverageSummaryOut(BaseModel):
    board: str
    total: int
    has_daily: int
    has_fundamentals: int
    has_dividends: int


class AdminBootstrapOut(BaseModel):
    settings: IngestionSettingsOut
    runs: list[IngestionRunOut]
    coverage_summary: list[IngestionCoverageSummaryOut]


class MarketOut(BaseModel):
    market: str


class BoardOut(BaseModel):
    board: str
    count: int


class StockOut(BaseModel):
    instrument_id: int
    market: str
    exchange: str
    symbol: str
    ts_code: str | None = None
    name: str | None = None


class DailyBarRawOut(BaseModel):
    trade_date: date
    open: float
    high: float
    low: float
    close: float
    volume: float | None = None
    turnover: float | None = None


class StockHistoryOut(BaseModel):
    instrument_id: int
    rows: list[DailyBarRawOut]


class DataExplorerBootstrapOut(BaseModel):
    markets: list[MarketOut]
    boards: list[BoardOut]
