from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import date

import pandas as pd


@dataclass(frozen=True)
class DailyBarsRequest:
    ts_code: str
    start: date | None = None
    end: date | None = None


class MarketDataProvider(ABC):
    @abstractmethod
    def fetch_daily_bars(self, request: DailyBarsRequest) -> pd.DataFrame:
        """Return DataFrame with columns: trade_date, open, high, low, close, volume, amount."""


class AkshareProvider(MarketDataProvider):
    def fetch_daily_bars(self, request: DailyBarsRequest) -> pd.DataFrame:
        import akshare as ak

        symbol = _ts_code_to_akshare_symbol(request.ts_code)
        start_date = request.start.strftime("%Y%m%d") if request.start else "19900101"
        end_date = request.end.strftime("%Y%m%d") if request.end else "20500101"
        df = ak.stock_zh_a_hist(
            symbol=symbol,
            period="daily",
            start_date=start_date,
            end_date=end_date,
            adjust="",
        )

        if df.empty:
            return df

        rename_map = {
            "日期": "trade_date",
            "开盘": "open",
            "最高": "high",
            "最低": "low",
            "收盘": "close",
            "成交量": "volume",
            "成交额": "amount",
        }
        df = df.rename(columns={k: v for k, v in rename_map.items() if k in df.columns})

        df["trade_date"] = pd.to_datetime(df["trade_date"]).dt.date

        for col in ["open", "high", "low", "close", "volume", "amount"]:
            if col in df.columns:
                df[col] = pd.to_numeric(df[col], errors="coerce")

        df = df[[c for c in ["trade_date", "open", "high", "low", "close", "volume", "amount"] if c in df.columns]]
        df = df.sort_values("trade_date").reset_index(drop=True)
        return df


def _ts_code_to_akshare_symbol(ts_code: str) -> str:
    # TuShare style: 000001.SZ / 600519.SH
    parts = ts_code.split(".")
    if len(parts) != 2:
        # fallback: accept 6-digit code
        return ts_code

    code = parts[0]
    # AkShare `stock_zh_a_hist` expects plain 6-digit code (e.g. 600519 / 000001)
    return code
