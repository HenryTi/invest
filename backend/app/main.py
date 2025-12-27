from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import logging
import json
from threading import Lock, Thread
from time import sleep
from time import perf_counter
from datetime import datetime, timedelta
from datetime import date as date_type

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi import BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text
from sqlalchemy import select

from .config import get_settings
from .db import session_scope
from .models import DailyBarRaw, Instrument
from .providers import AkshareProvider, DailyBarsRequest
from .schema import (
    AdminBootstrapOut,
    BoardOut,
    DataExplorerBootstrapOut,
    MarketOut,
    IngestionCoverageItemOut,
    IngestionCoverageSummaryOut,
    IngestionRunOut,
    IngestionSettingsIn,
    IngestionSettingsOut,
    StockHistoryOut,
    StockOut,
    DailyBarRawOut,
    SMAResponse,
    ValuationSnapshotOut,
)
from .services import get_or_create_cn_instrument_from_ts_code, get_sma, get_valuation_snapshot


_BACKEND_DIR = Path(__file__).resolve().parents[1]
load_dotenv(dotenv_path=_BACKEND_DIR / ".env", override=False)

app = FastAPI(title="Invest MVP API")

_req_logger = logging.getLogger("uvicorn.error")

settings = get_settings()
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


def _cn_board_case_sql(col: str = "ts_code") -> str:
    # Must match the CN board classification used in coverage functions.
    return f"""
CASE
    WHEN split_part({col}, '.', 2) = 'BJ' OR left(split_part({col}, '.', 1), 1) = '8' THEN 'BSE'
    WHEN split_part({col}, '.', 2) = 'SH' AND left(split_part({col}, '.', 1), 3) = '688' THEN 'STAR'
    WHEN split_part({col}, '.', 2) = 'SH' THEN 'SH_MAIN'
    WHEN split_part({col}, '.', 2) = 'SZ' AND left(split_part({col}, '.', 1), 3) = '300' THEN 'CHINEXT'
    WHEN split_part({col}, '.', 2) = 'SZ' THEN 'SZ_MAIN'
    ELSE 'UNKNOWN'
END
"""


@app.get("/api/data/markets", response_model=list[MarketOut])
def api_data_markets():
    global _DATA_MARKETS_CACHE

    now = datetime.utcnow()
    if _DATA_MARKETS_CACHE is not None:
        cached_at, payload = _DATA_MARKETS_CACHE
        if now - cached_at < _DATA_MARKETS_TTL:
            return payload

    # Serve from disk cache on cold starts, then refresh async.
    with _DATA_EXPLORER_DISK_LOCK:
        disk = _read_data_explorer_disk_cache() or {}
    disk_markets = disk.get("markets")
    if isinstance(disk_markets, list) and disk_markets:
        _DATA_MARKETS_CACHE = (now, disk_markets)
        _refresh_data_markets_cache_async()
        return disk_markets

    payload = _compute_data_markets_payload()
    _DATA_MARKETS_CACHE = (now, payload)
    with _DATA_EXPLORER_DISK_LOCK:
        existing = _read_data_explorer_disk_cache() or {}
        existing["markets"] = _jsonify_for_cache(payload)
        _write_data_explorer_disk_cache(payload=existing)
    return payload


@app.get("/api/data/boards", response_model=list[BoardOut])
def api_data_boards(market: str):
    market = (market or "").strip().upper()
    if not market:
        raise HTTPException(status_code=400, detail="market is required")

    now = datetime.utcnow()
    cached = _DATA_BOARDS_CACHE.get(market)
    if cached is not None:
        cached_at, payload = cached
        if now - cached_at < _DATA_BOARDS_TTL:
            return payload

    with _DATA_EXPLORER_DISK_LOCK:
        disk = _read_data_explorer_disk_cache() or {}
    disk_boards = disk.get("boards")
    if isinstance(disk_boards, dict):
        item = disk_boards.get(market)
        if isinstance(item, list) and item:
            _DATA_BOARDS_CACHE[market] = (now, item)
            _refresh_data_boards_cache_async(market=market)
            return item

    payload = _compute_data_boards_payload(market=market)
    _DATA_BOARDS_CACHE[market] = (now, payload)
    with _DATA_EXPLORER_DISK_LOCK:
        existing = _read_data_explorer_disk_cache() or {}
        boards = existing.get("boards")
        if not isinstance(boards, dict):
            boards = {}
        boards[market] = _jsonify_for_cache(payload)
        existing["boards"] = boards
        _write_data_explorer_disk_cache(payload=existing)
    return payload


_DATA_BOOTSTRAP_CACHE: dict[str, tuple[datetime, dict]] = {}
_DATA_BOOTSTRAP_TTL = timedelta(seconds=60)


@app.get("/api/data/bootstrap", response_model=DataExplorerBootstrapOut)
def api_data_bootstrap(market: str):
        """Bootstrap for Data Explorer.

        Goal: minimize DB round-trips on page load and market switch.
        - Postgres path computes markets+boards in a single SQL round-trip.
        - Fallback path may run more than one query.
        - Results are cached (memory + disk via data_explorer_cache.json).
        """

        market = (market or "").strip().upper()
        if not market:
                raise HTTPException(status_code=400, detail="market is required")

        now = datetime.utcnow()
        cached = _DATA_BOOTSTRAP_CACHE.get(market)
        if cached is not None:
                cached_at, payload = cached
                if now - cached_at < _DATA_BOOTSTRAP_TTL:
                        return payload

        # Fast path: if disk has both markets and boards for this market, serve without DB.
        with _DATA_EXPLORER_DISK_LOCK:
                disk = _read_data_explorer_disk_cache() or {}
        disk_markets = disk.get("markets")
        disk_boards = disk.get("boards")
        if isinstance(disk_markets, list) and isinstance(disk_boards, dict):
                boards_item = disk_boards.get(market)
                if isinstance(boards_item, list):
                        payload = {"markets": disk_markets, "boards": boards_item}
                        _DATA_BOOTSTRAP_CACHE[market] = (now, payload)
                        return payload

        from .services import ensure_schema

        with session_scope() as session:
                ensure_schema(session)
                engine = session.get_bind()

                if getattr(engine.dialect, "name", None) == "postgresql":
                        # One DB round-trip: return both markets and boards as JSON.
                        row = session.execute(
                                text(
                                        f"""
WITH markets AS (
    SELECT COALESCE(json_agg(market ORDER BY market), '[]'::json) AS markets
    FROM (
        SELECT DISTINCT market
        FROM instruments
        WHERE market IS NOT NULL
    ) t
),
boards AS (
    SELECT COALESCE(json_agg(json_build_object('board', board, 'count', cnt) ORDER BY board), '[]'::json) AS boards
    FROM (
        SELECT
            CASE
                WHEN :m = 'CN' THEN {_cn_board_case_sql('ts_code')}
                ELSE exchange
            END AS board,
            COUNT(*)::int AS cnt
        FROM instruments
        WHERE market = :m
            AND (:m <> 'CN' OR ts_code IS NOT NULL)
        GROUP BY 1
    ) b
)
SELECT
    (SELECT markets::text FROM markets) AS markets_json,
    (SELECT boards::text FROM boards) AS boards_json;
"""
                                ),
                                {"m": market},
                        ).one()

                        markets = json.loads(row.markets_json) if getattr(row, "markets_json", None) else []
                        boards = json.loads(row.boards_json) if getattr(row, "boards_json", None) else []
                        payload = {"markets": markets, "boards": boards}
                else:
                        # Fallback: may do more than one query.
                        payload = {
                                "markets": _compute_data_markets_payload(),
                                "boards": _compute_data_boards_payload(market=market),
                        }

        _DATA_BOOTSTRAP_CACHE[market] = (now, payload)

        # Persist to disk for cold-start speed.
        with _DATA_EXPLORER_DISK_LOCK:
                existing = _read_data_explorer_disk_cache() or {}
                existing["markets"] = _jsonify_for_cache(payload.get("markets") or [])
                boards_map = existing.get("boards")
                if not isinstance(boards_map, dict):
                        boards_map = {}
                boards_map[market] = _jsonify_for_cache(payload.get("boards") or [])
                existing["boards"] = boards_map
                _write_data_explorer_disk_cache(payload=existing)

        return payload


@app.get("/api/data/stocks", response_model=list[StockOut])
def api_data_stocks(market: str, board: str):
    market = (market or "").strip().upper()
    board = (board or "").strip().upper()
    if not market or not board:
        raise HTTPException(status_code=400, detail="market and board are required")

    key = f"{market}|{board}"
    now = datetime.utcnow()
    cached = _DATA_STOCKS_CACHE.get(key)
    if cached is not None:
        cached_at, payload = cached
        if now - cached_at < _DATA_STOCKS_TTL:
            return payload

    with _DATA_EXPLORER_DISK_LOCK:
        disk = _read_data_explorer_disk_cache() or {}
    disk_stocks = disk.get("stocks")
    if isinstance(disk_stocks, dict):
        item = disk_stocks.get(key)
        if isinstance(item, list) and item:
            _DATA_STOCKS_CACHE[key] = (now, item)
            _refresh_data_stocks_cache_async(market=market, board=board)
            return item

    payload = _compute_data_stocks_payload(market=market, board=board)
    _DATA_STOCKS_CACHE[key] = (now, payload)
    with _DATA_EXPLORER_DISK_LOCK:
        existing = _read_data_explorer_disk_cache() or {}
        stocks = existing.get("stocks")
        if not isinstance(stocks, dict):
            stocks = {}
        stocks[key] = _jsonify_for_cache(payload)
        existing["stocks"] = stocks
        _write_data_explorer_disk_cache(payload=existing)
    return payload


@app.get("/api/data/history", response_model=StockHistoryOut)
def api_data_history(instrument_id: int, limit: int = 500):
    if instrument_id <= 0:
        raise HTTPException(status_code=400, detail="instrument_id must be positive")
    if limit <= 0 or limit > 5000:
        raise HTTPException(status_code=400, detail="limit must be between 1 and 5000")

    now = datetime.utcnow()
    key = f"{instrument_id}|{limit}"
    cached = _DATA_HISTORY_CACHE.get(key)
    if cached is not None:
        cached_at, payload = cached
        if now - cached_at < _DATA_HISTORY_TTL:
            return payload

    from .services import ensure_schema

    # Postgres fast-path: one round-trip to fetch ts_code + last N daily bars.
    with session_scope() as session:
        ensure_schema(session)
        engine = session.get_bind()

        if getattr(engine.dialect, "name", None) == "postgresql":
            rows = session.execute(
                text(
                    """
SELECT
  i.ts_code AS ts_code,
    m.min_trade_date AS min_trade_date,
  d.trade_date,
  d.open,
  d.high,
  d.low,
  d.close,
  d.volume,
  d.turnover
FROM instruments i
LEFT JOIN LATERAL (
    SELECT MIN(trade_date) AS min_trade_date
    FROM daily_bars_raw
    WHERE instrument_id = i.id
) m ON TRUE
LEFT JOIN LATERAL (
  SELECT trade_date, open, high, low, close, volume, turnover
  FROM daily_bars_raw
  WHERE instrument_id = i.id
  ORDER BY trade_date DESC
  LIMIT :lim
) d ON TRUE
WHERE i.id = :iid
ORDER BY d.trade_date ASC;
"""
                ),
                {"iid": instrument_id, "lim": int(limit)},
            ).all()

            if not rows:
                raise HTTPException(status_code=404, detail="instrument_id not found")

            ts_code = rows[0].ts_code
            if not ts_code:
                raise HTTPException(status_code=400, detail="instrument has no ts_code")

            min_trade_date = getattr(rows[0], "min_trade_date", None)

            has_any = any(r.trade_date is not None for r in rows)
            if has_any:
                start_30y = date_type.today() - timedelta(days=365 * 30)
                if min_trade_date is not None and min_trade_date > start_30y:
                    _trigger_history_backfill_30y_async(
                        instrument_id=instrument_id,
                        ts_code=str(ts_code),
                        start=start_30y,
                        end=min_trade_date,
                    )

                payload = {
                    "instrument_id": instrument_id,
                    "rows": [
                        {
                            "trade_date": r.trade_date,
                            "open": float(r.open),
                            "high": float(r.high),
                            "low": float(r.low),
                            "close": float(r.close),
                            "volume": None if r.volume is None else float(r.volume),
                            "turnover": None if r.turnover is None else float(r.turnover),
                        }
                        for r in rows
                        if r.trade_date is not None
                    ],
                }

                _DATA_HISTORY_CACHE[key] = (now, payload)
                if len(_DATA_HISTORY_CACHE) > _DATA_HISTORY_MAX_ENTRIES:
                    try:
                        items = sorted(_DATA_HISTORY_CACHE.items(), key=lambda kv: kv[1][0])
                        for k2, _ in items[: max(1, len(items) - _DATA_HISTORY_MAX_ENTRIES)]:
                            _DATA_HISTORY_CACHE.pop(k2, None)
                    except Exception:
                        pass
                return payload

            # No history in DB: fetch 30y, bulk upsert in one statement, return from fetched data.
            start = date_type.today() - timedelta(days=365 * 30)
            end = date_type.today()
            provider = AkshareProvider()
            df = provider.fetch_daily_bars(DailyBarsRequest(ts_code=str(ts_code), start=start, end=end))
            if df is None or df.empty:
                return {"instrument_id": instrument_id, "rows": []}

            # Bulk upsert in one round-trip.
            try:
                from sqlalchemy.dialects.postgresql import insert as pg_insert
                import pandas as pd

                df2 = df.copy()
                df2 = df2.dropna(subset=["trade_date", "open", "high", "low", "close"])
                records: list[dict] = []
                for rec in df2.to_dict(orient="records"):
                    records.append(
                        {
                            "instrument_id": instrument_id,
                            "trade_date": rec["trade_date"],
                            "open": float(rec["open"]),
                            "high": float(rec["high"]),
                            "low": float(rec["low"]),
                            "close": float(rec["close"]),
                            "volume": None if pd.isna(rec.get("volume")) else float(rec.get("volume")),
                            "turnover": None if pd.isna(rec.get("amount")) else float(rec.get("amount")),
                            "currency": "CNY",
                            "source": "akshare",
                        }
                    )

                if records:
                    stmt = pg_insert(DailyBarRaw).values(records)
                    stmt = stmt.on_conflict_do_nothing(index_elements=["instrument_id", "trade_date"])
                    session.execute(stmt)
                    session.commit()
            except Exception:
                try:
                    session.rollback()
                except Exception:
                    pass

            # Return only the most recent `limit` rows, ascending.
            df = df.sort_values("trade_date")
            if len(df) > int(limit):
                df = df.tail(int(limit))

            import pandas as pd

            def _opt_float(v):
                return None if (v is None or pd.isna(v)) else float(v)

            payload = {
                "instrument_id": instrument_id,
                "rows": [
                    {
                        "trade_date": r["trade_date"],
                        "open": float(r["open"]),
                        "high": float(r["high"]),
                        "low": float(r["low"]),
                        "close": float(r["close"]),
                        "volume": _opt_float(r.get("volume")),
                        "turnover": _opt_float(r.get("amount")),
                    }
                    for r in df.to_dict(orient="records")
                ],
            }
            _DATA_HISTORY_CACHE[key] = (now, payload)
            if len(_DATA_HISTORY_CACHE) > _DATA_HISTORY_MAX_ENTRIES:
                try:
                    items = sorted(_DATA_HISTORY_CACHE.items(), key=lambda kv: kv[1][0])
                    for k2, _ in items[: max(1, len(items) - _DATA_HISTORY_MAX_ENTRIES)]:
                        _DATA_HISTORY_CACHE.pop(k2, None)
                except Exception:
                    pass
            return payload

        # Generic fallback: two queries (instrument ts_code + bars). Keep behavior simple.
        inst = session.execute(select(Instrument.ts_code).where(Instrument.id == instrument_id)).scalar_one_or_none()
        if inst is None:
            raise HTTPException(status_code=404, detail="instrument_id not found")
        ts_code = str(inst)

        rows2 = (
            session.execute(
                select(
                    DailyBarRaw.trade_date,
                    DailyBarRaw.open,
                    DailyBarRaw.high,
                    DailyBarRaw.low,
                    DailyBarRaw.close,
                    DailyBarRaw.volume,
                    DailyBarRaw.turnover,
                )
                .where(DailyBarRaw.instrument_id == instrument_id)
                .order_by(DailyBarRaw.trade_date.desc())
                .limit(limit)
            )
            .all()
        )
        if rows2:
            rows2 = list(reversed(rows2))
            payload = {
                "instrument_id": instrument_id,
                "rows": [
                    {
                        "trade_date": r.trade_date,
                        "open": float(r.open),
                        "high": float(r.high),
                        "low": float(r.low),
                        "close": float(r.close),
                        "volume": None if r.volume is None else float(r.volume),
                        "turnover": None if r.turnover is None else float(r.turnover),
                    }
                    for r in rows2
                ],
            }
            _DATA_HISTORY_CACHE[key] = (now, payload)
            return payload

        # No bars: fetch and best-effort insert (might be multiple round-trips depending on dialect).
        start = date_type.today() - timedelta(days=365 * 30)
        end = date_type.today()
        provider = AkshareProvider()
        df = provider.fetch_daily_bars(DailyBarsRequest(ts_code=ts_code, start=start, end=end))
        if df is None or df.empty:
            return {"instrument_id": instrument_id, "rows": []}

        # Slow fallback insert.
        try:
            import pandas as pd
            df2 = df.copy()
            df2 = df2.dropna(subset=["trade_date", "open", "high", "low", "close"])
            for rec in df2.to_dict(orient="records"):
                session.add(
                    DailyBarRaw(
                        instrument_id=instrument_id,
                        trade_date=rec["trade_date"],
                        open=float(rec["open"]),
                        high=float(rec["high"]),
                        low=float(rec["low"]),
                        close=float(rec["close"]),
                        volume=None if pd.isna(rec.get("volume")) else float(rec.get("volume")),
                        turnover=None if pd.isna(rec.get("amount")) else float(rec.get("amount")),
                        currency="CNY",
                        source="akshare",
                    )
                )
            session.commit()
        except Exception:
            try:
                session.rollback()
            except Exception:
                pass

        df = df.sort_values("trade_date")
        if len(df) > int(limit):
            df = df.tail(int(limit))

        import pandas as pd

        def _opt_float(v):
            return None if (v is None or pd.isna(v)) else float(v)

        payload = {
            "instrument_id": instrument_id,
            "rows": [
                {
                    "trade_date": r["trade_date"],
                    "open": float(r["open"]),
                    "high": float(r["high"]),
                    "low": float(r["low"]),
                    "close": float(r["close"]),
                    "volume": _opt_float(r.get("volume")),
                    "turnover": _opt_float(r.get("amount")),
                }
                for r in df.to_dict(orient="records")
            ],
        }
        _DATA_HISTORY_CACHE[key] = (now, payload)
        return payload


_DATA_MARKETS_CACHE: tuple[datetime, list[dict]] | None = None
_DATA_MARKETS_TTL = timedelta(minutes=10)
_DATA_MARKETS_REFRESH_LOCK = Lock()
_DATA_MARKETS_REFRESHING = False

_DATA_BOARDS_CACHE: dict[str, tuple[datetime, list[dict]]] = {}
_DATA_BOARDS_TTL = timedelta(minutes=10)
_DATA_BOARDS_REFRESH_LOCK = Lock()
_DATA_BOARDS_REFRESHING: set[str] = set()

_DATA_STOCKS_CACHE: dict[str, tuple[datetime, list[dict]]] = {}
_DATA_STOCKS_TTL = timedelta(minutes=5)
_DATA_STOCKS_REFRESH_LOCK = Lock()
_DATA_STOCKS_REFRESHING: set[str] = set()

_DATA_HISTORY_CACHE: dict[str, tuple[datetime, dict]] = {}
_DATA_HISTORY_TTL = timedelta(seconds=30)
_DATA_HISTORY_MAX_ENTRIES = 64

_DATA_HISTORY_BACKFILL_LOCK = Lock()
_DATA_HISTORY_BACKFILLING: set[int] = set()

_DATA_EXPLORER_DISK_LOCK = Lock()
_DATA_EXPLORER_DISK_MAX_AGE = timedelta(hours=24)


def _data_explorer_disk_cache_path() -> Path:
    return _repo_root() / ".pids" / "data_explorer_cache.json"


def _read_data_explorer_disk_cache() -> dict | None:
    path = _data_explorer_disk_cache_path()
    if not path.exists():
        return None

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        cached_at_s = raw.get("cached_at")
        payload = raw.get("payload")
        if not isinstance(cached_at_s, str) or not isinstance(payload, dict):
            return None
        cached_at = datetime.fromisoformat(cached_at_s)
        if datetime.utcnow() - cached_at > _DATA_EXPLORER_DISK_MAX_AGE:
            return None
        return payload
    except Exception:
        return None


def _write_data_explorer_disk_cache(*, payload: dict) -> None:
    try:
        root = _repo_root() / ".pids"
        root.mkdir(parents=True, exist_ok=True)
        path = _data_explorer_disk_cache_path()
        tmp = path.with_suffix(".tmp")
        data = {"cached_at": datetime.utcnow().isoformat(), "payload": payload}
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        pass


def _trigger_history_backfill_30y_async(
    *,
    instrument_id: int,
    ts_code: str,
    start: date_type,
    end: date_type,
) -> None:
    if instrument_id <= 0:
        return
    if not ts_code:
        return
    if end <= start:
        return

    with _DATA_HISTORY_BACKFILL_LOCK:
        if instrument_id in _DATA_HISTORY_BACKFILLING:
            return
        _DATA_HISTORY_BACKFILLING.add(instrument_id)

    def _run() -> None:
        try:
            provider = AkshareProvider()
            df = provider.fetch_daily_bars(DailyBarsRequest(ts_code=str(ts_code), start=start, end=end))
            if df is None or df.empty:
                return

            from .services import ensure_schema

            with session_scope() as session:
                ensure_schema(session)

                try:
                    from sqlalchemy.dialects.postgresql import insert as pg_insert
                    import pandas as pd

                    df2 = df.copy()
                    df2 = df2.dropna(subset=["trade_date", "open", "high", "low", "close"])
                    records: list[dict] = []
                    for rec in df2.to_dict(orient="records"):
                        records.append(
                            {
                                "instrument_id": instrument_id,
                                "trade_date": rec["trade_date"],
                                "open": float(rec["open"]),
                                "high": float(rec["high"]),
                                "low": float(rec["low"]),
                                "close": float(rec["close"]),
                                "volume": None if pd.isna(rec.get("volume")) else float(rec.get("volume")),
                                "turnover": None if pd.isna(rec.get("amount")) else float(rec.get("amount")),
                                "currency": "CNY",
                                "source": "akshare",
                            }
                        )

                    if records:
                        stmt = pg_insert(DailyBarRaw).values(records)
                        stmt = stmt.on_conflict_do_nothing(index_elements=["instrument_id", "trade_date"])
                        session.execute(stmt)
                        session.commit()
                except Exception:
                    try:
                        session.rollback()
                    except Exception:
                        pass
        finally:
            with _DATA_HISTORY_BACKFILL_LOCK:
                _DATA_HISTORY_BACKFILLING.discard(instrument_id)

    Thread(target=_run, daemon=True).start()


def _compute_data_markets_payload() -> list[dict]:
    from .services import ensure_schema

    with session_scope() as session:
        ensure_schema(session)
        markets = (
            session.execute(select(Instrument.market).distinct().order_by(Instrument.market.asc()))
            .scalars()
            .all()
        )
    return [{"market": m} for m in markets if m]


def _refresh_data_markets_cache_async() -> None:
    global _DATA_MARKETS_REFRESHING

    with _DATA_MARKETS_REFRESH_LOCK:
        if _DATA_MARKETS_REFRESHING:
            return
        _DATA_MARKETS_REFRESHING = True

    def _run() -> None:
        global _DATA_MARKETS_CACHE, _DATA_MARKETS_REFRESHING
        try:
            payload = _compute_data_markets_payload()
            _DATA_MARKETS_CACHE = (datetime.utcnow(), payload)

            with _DATA_EXPLORER_DISK_LOCK:
                existing = _read_data_explorer_disk_cache() or {}
                existing["markets"] = _jsonify_for_cache(payload)
                _write_data_explorer_disk_cache(payload=existing)
        except Exception:
            pass
        finally:
            with _DATA_MARKETS_REFRESH_LOCK:
                _DATA_MARKETS_REFRESHING = False

    Thread(target=_run, daemon=True).start()


def _compute_data_boards_payload(*, market: str) -> list[dict]:
    # Reuse the existing DB logic from the route handler, but centralized.
    from .services import ensure_schema

    market = (market or "").strip().upper()
    if not market:
        return []

    with session_scope() as session:
        ensure_schema(session)
        engine = session.get_bind()

        if getattr(engine.dialect, "name", None) == "postgresql" and market == "CN":
            rows = session.execute(
                text(
                    f"""
SELECT
  {_cn_board_case_sql('ts_code')} AS board,
  COUNT(*)::int AS count
FROM instruments
WHERE market = :m AND ts_code IS NOT NULL
GROUP BY 1
ORDER BY 1;
"""
                ),
                {"m": market},
            ).all()
            return [{"board": r.board, "count": int(r.count)} for r in rows]

        if getattr(engine.dialect, "name", None) == "postgresql":
            rows = session.execute(
                text(
                    """
SELECT exchange AS board, COUNT(*)::int AS count
FROM instruments
WHERE market = :m
GROUP BY exchange
ORDER BY exchange;
"""
                ),
                {"m": market},
            ).all()
            return [{"board": r.board, "count": int(r.count)} for r in rows]

        inst = session.execute(
            select(Instrument.market, Instrument.exchange, Instrument.ts_code).where(Instrument.market == market)
        ).all()

    def _classify(mkt: str, exch: str | None, ts_code: str | None) -> str:
        if mkt == "CN" and ts_code:
            try:
                sym, suf = ts_code.split(".")
                suf = suf.upper()
            except ValueError:
                return "UNKNOWN"
            if suf == "BJ" or sym.startswith("8"):
                return "BSE"
            if suf == "SH" and sym.startswith("688"):
                return "STAR"
            if suf == "SH":
                return "SH_MAIN"
            if suf == "SZ" and sym.startswith("300"):
                return "CHINEXT"
            if suf == "SZ":
                return "SZ_MAIN"
            return "UNKNOWN"
        return (exch or "UNKNOWN")

    counts: dict[str, int] = {}
    for mkt, exch, ts_code in inst:
        b = _classify(
            str(mkt),
            str(exch) if exch is not None else None,
            str(ts_code) if ts_code is not None else None,
        )
        counts[b] = counts.get(b, 0) + 1
    return [{"board": b, "count": counts[b]} for b in sorted(counts.keys())]


def _refresh_data_boards_cache_async(*, market: str) -> None:
    market = (market or "").strip().upper()
    if not market:
        return

    with _DATA_BOARDS_REFRESH_LOCK:
        if market in _DATA_BOARDS_REFRESHING:
            return
        _DATA_BOARDS_REFRESHING.add(market)

    def _run() -> None:
        try:
            payload = _compute_data_boards_payload(market=market)
            _DATA_BOARDS_CACHE[market] = (datetime.utcnow(), payload)

            with _DATA_EXPLORER_DISK_LOCK:
                existing = _read_data_explorer_disk_cache() or {}
                boards = existing.get("boards")
                if not isinstance(boards, dict):
                    boards = {}
                boards[market] = _jsonify_for_cache(payload)
                existing["boards"] = boards
                _write_data_explorer_disk_cache(payload=existing)
        except Exception:
            pass
        finally:
            with _DATA_BOARDS_REFRESH_LOCK:
                _DATA_BOARDS_REFRESHING.discard(market)

    Thread(target=_run, daemon=True).start()


def _compute_data_stocks_payload(*, market: str, board: str) -> list[dict]:
    from .services import ensure_schema

    market = (market or "").strip().upper()
    board = (board or "").strip().upper()
    if not market or not board:
        return []

    with session_scope() as session:
        ensure_schema(session)
        engine = session.get_bind()

        if getattr(engine.dialect, "name", None) == "postgresql" and market == "CN":
            rows = session.execute(
                text(
                    f"""
SELECT
  id AS instrument_id,
  market,
  exchange,
  symbol,
  ts_code,
  name
FROM instruments
WHERE market = :m AND ts_code IS NOT NULL AND {_cn_board_case_sql('ts_code')} = :b
ORDER BY ts_code;
"""
                ),
                {"m": market, "b": board},
            ).all()
            return [
                {
                    "instrument_id": int(r.instrument_id),
                    "market": r.market,
                    "exchange": r.exchange,
                    "symbol": r.symbol,
                    "ts_code": r.ts_code,
                    "name": r.name,
                }
                for r in rows
            ]

        rows = (
            session.execute(
                select(Instrument)
                .where(Instrument.market == market, Instrument.exchange == board)
                .order_by(Instrument.symbol.asc())
            )
            .scalars()
            .all()
        )
        return [
            {
                "instrument_id": int(r.id),
                "market": r.market,
                "exchange": r.exchange,
                "symbol": r.symbol,
                "ts_code": r.ts_code,
                "name": r.name,
            }
            for r in rows
        ]


def _refresh_data_stocks_cache_async(*, market: str, board: str) -> None:
    market = (market or "").strip().upper()
    board = (board or "").strip().upper()
    if not market or not board:
        return

    key = f"{market}|{board}"
    with _DATA_STOCKS_REFRESH_LOCK:
        if key in _DATA_STOCKS_REFRESHING:
            return
        _DATA_STOCKS_REFRESHING.add(key)

    def _run() -> None:
        try:
            payload = _compute_data_stocks_payload(market=market, board=board)
            _DATA_STOCKS_CACHE[key] = (datetime.utcnow(), payload)

            with _DATA_EXPLORER_DISK_LOCK:
                existing = _read_data_explorer_disk_cache() or {}
                stocks = existing.get("stocks")
                if not isinstance(stocks, dict):
                    stocks = {}
                stocks[key] = _jsonify_for_cache(payload)
                existing["stocks"] = stocks
                _write_data_explorer_disk_cache(payload=existing)
        except Exception:
            pass
        finally:
            with _DATA_STOCKS_REFRESH_LOCK:
                _DATA_STOCKS_REFRESHING.discard(key)

    Thread(target=_run, daemon=True).start()


_ADMIN_BOOTSTRAP_CACHE: tuple[datetime, dict] | None = None
_ADMIN_BOOTSTRAP_TTL = timedelta(seconds=60)
_ADMIN_BOOTSTRAP_REFRESH_LOCK = Lock()
_ADMIN_BOOTSTRAP_REFRESHING = False
_ADMIN_BOOTSTRAP_DISK_LOCK = Lock()
_ADMIN_BOOTSTRAP_DISK_MAX_AGE = timedelta(hours=24)

_COVERAGE_SUMMARY_DB_CACHE_TTL = timedelta(minutes=15)
_COVERAGE_SUMMARY_DB_REFRESH_LOCK = Lock()
_COVERAGE_SUMMARY_DB_REFRESHING: set[str] = set()

_SMA_REFRESH_LOCK = Lock()
_SMA_REFRESHING: set[tuple[str, int]] = set()

_SMA_HTTP_CACHE: dict[str, tuple[datetime, dict]] = {}
_SMA_HTTP_TTL = timedelta(seconds=60)
_SMA_HTTP_DISK_LOCK = Lock()
_SMA_HTTP_DISK_MAX_AGE = timedelta(hours=24)

_VALUATION_SNAPSHOT_CACHE: dict[str, tuple[datetime, dict]] = {}
_VALUATION_SNAPSHOT_TTL = timedelta(seconds=60)
_VALUATION_SNAPSHOT_REFRESH_LOCK = Lock()
_VALUATION_SNAPSHOT_REFRESHING: set[str] = set()
_VALUATION_SNAPSHOT_DISK_LOCK = Lock()
_VALUATION_SNAPSHOT_DISK_MAX_AGE = timedelta(hours=24)


@dataclass(frozen=True)
class _DiskCache:
    cached_at: datetime
    payload: dict


def _repo_root() -> Path:
    # backend/app -> backend -> repo_root
    return Path(__file__).resolve().parents[2]


def _jsonify_for_cache(obj):
    if isinstance(obj, (datetime, date_type)):
        return obj.isoformat()
    if isinstance(obj, list):
        return [_jsonify_for_cache(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _jsonify_for_cache(v) for k, v in obj.items()}
    return obj


def _bootstrap_disk_cache_path() -> Path:
    return _repo_root() / ".pids" / "admin_bootstrap_cache.json"


def _valuation_disk_cache_path() -> Path:
    return _repo_root() / ".pids" / "valuation_snapshot_cache.json"


def _sma_disk_cache_path() -> Path:
    return _repo_root() / ".pids" / "sma_cache.json"


def _read_sma_disk_cache(*, key: str) -> _DiskCache | None:
    path = _sma_disk_cache_path()
    if not path.exists():
        return None

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        entries = raw.get("entries")
        if not isinstance(entries, dict):
            return None
        item = entries.get(key)
        if not isinstance(item, dict):
            return None
        cached_at_s = item.get("cached_at")
        payload = item.get("payload")
        if not isinstance(cached_at_s, str) or not isinstance(payload, dict):
            return None
        cached_at = datetime.fromisoformat(cached_at_s)
        if datetime.utcnow() - cached_at > _SMA_HTTP_DISK_MAX_AGE:
            return None
        return _DiskCache(cached_at=cached_at, payload=payload)
    except Exception:
        return None


def _write_sma_disk_cache(*, key: str, payload: dict) -> None:
    try:
        root = _repo_root() / ".pids"
        root.mkdir(parents=True, exist_ok=True)

        path = _sma_disk_cache_path()
        tmp = path.with_suffix(".tmp")

        existing: dict = {}
        if path.exists():
            try:
                existing = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                existing = {}

        entries = existing.get("entries")
        if not isinstance(entries, dict):
            entries = {}

        entries[key] = {"cached_at": datetime.utcnow().isoformat(), "payload": payload}
        tmp.write_text(json.dumps({"entries": entries}), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        pass


def _read_valuation_disk_cache(*, key: str) -> _DiskCache | None:
    path = _valuation_disk_cache_path()
    if not path.exists():
        return None

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        entries = raw.get("entries")
        if not isinstance(entries, dict):
            return None
        item = entries.get(key)
        if not isinstance(item, dict):
            return None
        cached_at_s = item.get("cached_at")
        payload = item.get("payload")
        if not isinstance(cached_at_s, str) or not isinstance(payload, dict):
            return None
        cached_at = datetime.fromisoformat(cached_at_s)
        if datetime.utcnow() - cached_at > _VALUATION_SNAPSHOT_DISK_MAX_AGE:
            return None
        return _DiskCache(cached_at=cached_at, payload=payload)
    except Exception:
        return None


def _write_valuation_disk_cache(*, key: str, payload: dict) -> None:
    try:
        root = _repo_root() / ".pids"
        root.mkdir(parents=True, exist_ok=True)

        path = _valuation_disk_cache_path()
        tmp = path.with_suffix(".tmp")

        existing: dict = {}
        if path.exists():
            try:
                existing = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                existing = {}

        entries = existing.get("entries")
        if not isinstance(entries, dict):
            entries = {}

        entries[key] = {"cached_at": datetime.utcnow().isoformat(), "payload": payload}
        tmp.write_text(json.dumps({"entries": entries}), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        pass


def _read_bootstrap_disk_cache() -> _DiskCache | None:
    path = _bootstrap_disk_cache_path()
    if not path.exists():
        return None

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        cached_at_s = raw.get("cached_at")
        payload = raw.get("payload")
        if not isinstance(cached_at_s, str) or not isinstance(payload, dict):
            return None
        cached_at = datetime.fromisoformat(cached_at_s)
        if datetime.utcnow() - cached_at > _ADMIN_BOOTSTRAP_DISK_MAX_AGE:
            return None
        return _DiskCache(cached_at=cached_at, payload=payload)
    except Exception:
        return None


def _write_bootstrap_disk_cache(*, payload: dict) -> None:
    try:
        root = _repo_root() / ".pids"
        root.mkdir(parents=True, exist_ok=True)
        path = _bootstrap_disk_cache_path()
        tmp = path.with_suffix(".tmp")
        data = {"cached_at": datetime.utcnow().isoformat(), "payload": payload}
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        pass


def _delete_bootstrap_disk_cache() -> None:
    try:
        path = _bootstrap_disk_cache_path()
        if path.exists():
            path.unlink()
    except Exception:
        pass


def _invalidate_admin_bootstrap_cache() -> None:
    global _ADMIN_BOOTSTRAP_CACHE, _ADMIN_BOOTSTRAP_REFRESHING
    _ADMIN_BOOTSTRAP_CACHE = None
    with _ADMIN_BOOTSTRAP_REFRESH_LOCK:
        _ADMIN_BOOTSTRAP_REFRESHING = False

    with _ADMIN_BOOTSTRAP_DISK_LOCK:
        _delete_bootstrap_disk_cache()


def _refresh_admin_bootstrap_cache_async(*, limit: int) -> None:
    """Refresh bootstrap cache in background.

    Uses a lock/flag to avoid thundering herds under concurrent requests.
    """

    global _ADMIN_BOOTSTRAP_REFRESHING

    with _ADMIN_BOOTSTRAP_REFRESH_LOCK:
        if _ADMIN_BOOTSTRAP_REFRESHING:
            return
        _ADMIN_BOOTSTRAP_REFRESHING = True

    def _run() -> None:
        global _ADMIN_BOOTSTRAP_CACHE, _ADMIN_BOOTSTRAP_REFRESHING
        try:
            payload = _compute_admin_bootstrap_payload(limit=limit)
            _ADMIN_BOOTSTRAP_CACHE = (datetime.utcnow(), payload)

            # Persist last known good payload to disk so cold starts can serve instantly.
            with _ADMIN_BOOTSTRAP_DISK_LOCK:
                _write_bootstrap_disk_cache(payload=payload)
        except Exception:
            # Keep existing cache on refresh failures.
            pass
        finally:
            with _ADMIN_BOOTSTRAP_REFRESH_LOCK:
                _ADMIN_BOOTSTRAP_REFRESHING = False

    Thread(target=_run, daemon=True).start()


def _invalidate_coverage_summary_db_cache(*, target_set: str) -> None:
    """Best-effort invalidation of persisted coverage summary cache."""

    target_set = (target_set or "").strip()
    if not target_set:
        return

    try:
        from .models import AdminCache

        key = f"coverage_summary:{target_set}"
        with session_scope() as session:
            row = session.execute(select(AdminCache).where(AdminCache.key == key)).scalar_one_or_none()
            if row is not None:
                session.delete(row)
                session.commit()
    except Exception:
        pass


def _refresh_coverage_summary_db_cache_async(*, target_set: str) -> None:
    """Refresh persisted coverage summary cache in background.

    This keeps the first page load fast (serve cached), while still converging to fresh data.
    """

    target_set = (target_set or "").strip()
    if not target_set:
        return

    with _COVERAGE_SUMMARY_DB_REFRESH_LOCK:
        if target_set in _COVERAGE_SUMMARY_DB_REFRESHING:
            return
        _COVERAGE_SUMMARY_DB_REFRESHING.add(target_set)

    def _run() -> None:
        try:
            _compute_and_store_coverage_summary(target_set=target_set)
        finally:
            with _COVERAGE_SUMMARY_DB_REFRESH_LOCK:
                _COVERAGE_SUMMARY_DB_REFRESHING.discard(target_set)

    Thread(target=_run, daemon=True).start()


def _compute_and_store_coverage_summary(*, target_set: str) -> None:
    """Compute coverage summary and store it in DB so it survives backend restarts."""

    from .services import ensure_schema

    now = datetime.utcnow()
    key = f"coverage_summary:{target_set}"

    with session_scope() as session:
        ensure_schema(session)

        # Use existing SQL function if available; otherwise run the inline SQL.
        from .services import postgres_coverage_funcs_available

        coverage_out: list[dict] | None = None
        engine = session.get_bind()
        dialect = getattr(engine.dialect, "name", None)

        if dialect == "postgresql" and postgres_coverage_funcs_available(session):
            try:
                from sqlalchemy import text as sql_text

                res = session.execute(
                    sql_text(
                        "SELECT board, total, has_daily, has_fundamentals, has_dividends FROM coverage_summary(:t)"
                    ),
                    {"t": target_set},
                ).all()
                coverage_out = [
                    {
                        "board": r[0],
                        "total": int(r[1]),
                        "has_daily": int(r[2]),
                        "has_fundamentals": int(r[3]),
                        "has_dividends": int(r[4]),
                    }
                    for r in res
                ]
            except Exception:
                try:
                    session.rollback()
                except Exception:
                    pass
                coverage_out = None

        if coverage_out is None and dialect == "postgresql":
            try:
                from sqlalchemy import text as sql_text

                res = session.execute(
                    sql_text(
                        """
WITH members AS (
    SELECT ts_code
    FROM target_set_members
    WHERE target_set = :t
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
                        """
                    ),
                    {"t": target_set},
                ).all()
                coverage_out = [
                    {
                        "board": r[0],
                        "total": int(r[1]),
                        "has_daily": int(r[2]),
                        "has_fundamentals": int(r[3]),
                        "has_dividends": int(r[4]),
                    }
                    for r in res
                ]
            except Exception:
                try:
                    session.rollback()
                except Exception:
                    pass
                coverage_out = None

        if coverage_out is None:
            return

        try:
            from .models import AdminCache

            payload = json.dumps(coverage_out)
            existing = session.execute(select(AdminCache).where(AdminCache.key == key)).scalar_one_or_none()
            if existing is None:
                existing = AdminCache(key=key, updated_at=now, payload=payload)
            else:
                existing.updated_at = now
                existing.payload = payload
            session.add(existing)
            session.commit()
        except Exception:
            try:
                session.rollback()
            except Exception:
                pass


def _compute_admin_bootstrap_payload(*, limit: int) -> dict:
    """Compute bootstrap payload synchronously."""

    from .ingestion_manager import (
        compute_coverage_summary_cached,
        ensure_target_set_members,
        get_settings as get_ingestion_settings,
    )
    from .models import IngestionRun
    from .services import ensure_schema, postgres_coverage_funcs_available

    now = datetime.utcnow()
    t0 = perf_counter()

    with session_scope() as session:
        t_schema0 = perf_counter()
        ensure_schema(session)
        t_schema_ms = (perf_counter() - t_schema0) * 1000.0

        t_settings0 = perf_counter()
        cfg = get_ingestion_settings(
            session,
            keys=[
                "target_set",
                "schedule_time",
                "enabled",
                "do_daily",
                "do_fundamentals",
                "do_dividends",
                "mode",
            ],
        )
        t_settings_ms = (perf_counter() - t_settings0) * 1000.0

        target_set = cfg.get("target_set") or "hs300_zz500"

        settings_out = {
            "target_set": target_set,
            "schedule_time": cfg.get("schedule_time") or "18:30",
            "enabled": bool(str(cfg.get("enabled") or "").strip().lower() in {"1", "true", "yes", "y", "on"}),
            "do_daily": bool(str(cfg.get("do_daily") or "").strip().lower() in {"1", "true", "yes", "y", "on"}),
            "do_fundamentals": bool(
                str(cfg.get("do_fundamentals") or "").strip().lower() in {"1", "true", "yes", "y", "on"}
            ),
            "do_dividends": bool(
                str(cfg.get("do_dividends") or "").strip().lower() in {"1", "true", "yes", "y", "on"}
            ),
            "mode": (cfg.get("mode") or "resume"),
        }

        t_runs0 = perf_counter()
        run_rows = session.execute(
            select(IngestionRun).order_by(IngestionRun.created_at.desc()).limit(limit)
        ).scalars().all()
        t_runs_ms = (perf_counter() - t_runs0) * 1000.0
        runs_out = [
            {
                "id": r.id,
                "created_at": r.created_at.isoformat(),
                "target_set": r.target_set,
                "mode": r.mode,
                "total": r.total,
                "succeeded": r.succeeded,
                "failed": r.failed,
                "inserted_daily_bars": r.inserted_daily_bars,
                "inserted_fundamentals": r.inserted_fundamentals,
                "inserted_dividends": r.inserted_dividends,
                "done": r.done,
                "error": r.error,
            }
            for r in run_rows
        ]

        coverage_out = None
        engine = session.get_bind()
        dialect = getattr(engine.dialect, "name", None)

        # Persisted DB cache: keeps cold-start fast even after backend restarts.
        t_db_cache_ms = 0.0
        try:
            from .models import AdminCache

            cache_key = f"coverage_summary:{target_set}"
            t_db_cache0 = perf_counter()
            row = session.execute(select(AdminCache).where(AdminCache.key == cache_key)).scalar_one_or_none()
            t_db_cache_ms = (perf_counter() - t_db_cache0) * 1000.0
            if row is not None:
                cached = json.loads(row.payload)
                if isinstance(cached, list):
                    coverage_out = cached
                    # Refresh asynchronously if stale.
                    try:
                        if now - row.updated_at > _COVERAGE_SUMMARY_DB_CACHE_TTL:
                            _refresh_coverage_summary_db_cache_async(target_set=target_set)
                    except Exception:
                        pass
        except Exception:
            coverage_out = None

        t_cov0 = perf_counter()

        can_use_db_func = postgres_coverage_funcs_available(session)
        if coverage_out is None and can_use_db_func:
            try:
                from sqlalchemy import text as sql_text
                from .ingestion_manager import get_ts_codes_for_target_set

                # Only sync membership occasionally (30min TTL inside ensure_target_set_members).
                ts_codes = get_ts_codes_for_target_set(target_set)
                ensure_target_set_members(session, target_set=target_set, ts_codes=ts_codes)

                res = session.execute(
                    sql_text(
                        "SELECT board, total, has_daily, has_fundamentals, has_dividends FROM coverage_summary(:t)"
                    ),
                    {"t": target_set},
                ).all()
                coverage_out = [
                    {
                        "board": r[0],
                        "total": int(r[1]),
                        "has_daily": int(r[2]),
                        "has_fundamentals": int(r[3]),
                        "has_dividends": int(r[4]),
                    }
                    for r in res
                ]
            except Exception:
                try:
                    session.rollback()
                except Exception:
                    pass
                coverage_out = None

        # Postgres fast-path without requiring CREATE FUNCTION permission: run the aggregation SQL inline.
        if coverage_out is None and dialect == "postgresql":
            try:
                from sqlalchemy import text as sql_text
                from .ingestion_manager import get_ts_codes_for_target_set

                ts_codes = get_ts_codes_for_target_set(target_set)
                ensure_target_set_members(session, target_set=target_set, ts_codes=ts_codes)

                res = session.execute(
                    sql_text(
                        """
WITH members AS (
    SELECT ts_code
    FROM target_set_members
    WHERE target_set = :t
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
                        """
                    ),
                    {"t": target_set},
                ).all()

                coverage_out = [
                    {
                        "board": r[0],
                        "total": int(r[1]),
                        "has_daily": int(r[2]),
                        "has_fundamentals": int(r[3]),
                        "has_dividends": int(r[4]),
                    }
                    for r in res
                ]
            except Exception:
                try:
                    session.rollback()
                except Exception:
                    pass
                coverage_out = None

        if coverage_out is None:
            from .ingestion_manager import get_ts_codes_for_target_set

            ts_codes = get_ts_codes_for_target_set(target_set)
            rows = compute_coverage_summary_cached(session, cache_key=target_set, ts_codes=ts_codes)
            coverage_out = [
                {
                    "board": r.board,
                    "total": r.total,
                    "has_daily": r.has_daily,
                    "has_fundamentals": r.has_fundamentals,
                    "has_dividends": r.has_dividends,
                }
                for r in rows
            ]

        t_cov_ms = (perf_counter() - t_cov0) * 1000.0
        t_total_ms = (perf_counter() - t0) * 1000.0

        # Only log when it's slow enough to matter.
        if t_total_ms > 500.0:
            _req_logger.info(
                "bootstrap_breakdown total=%.1fms schema=%.1fms settings=%.1fms runs=%.1fms db_cache=%.1fms coverage=%.1fms cache_hit=%s dialect=%s",
                t_total_ms,
                t_schema_ms,
                t_settings_ms,
                t_runs_ms,
                t_db_cache_ms,
                t_cov_ms,
                str(coverage_out is not None and t_db_cache_ms > 0.0),
                dialect,
            )

        # Store for future cold starts.
        if coverage_out is not None:
            try:
                from .models import AdminCache

                cache_key = f"coverage_summary:{target_set}"
                payload = json.dumps(coverage_out)
                existing = session.execute(select(AdminCache).where(AdminCache.key == cache_key)).scalar_one_or_none()
                if existing is None:
                    existing = AdminCache(key=cache_key, updated_at=now, payload=payload)
                else:
                    existing.updated_at = now
                    existing.payload = payload
                session.add(existing)
                session.commit()
            except Exception:
                try:
                    session.rollback()
                except Exception:
                    pass

        return {
            "settings": settings_out,
            "runs": runs_out,
            "coverage_summary": coverage_out,
        }


@app.middleware("http")
async def _log_request_timing(request, call_next):
    start = perf_counter()
    response = None
    try:
        response = await call_next(request)
        return response
    finally:
        elapsed_ms = (perf_counter() - start) * 1000.0

        status = None
        if response is not None:
            try:
                status = response.status_code
                response.headers["X-Process-Time-ms"] = f"{elapsed_ms:.1f}"
            except Exception:
                status = None

        _req_logger.info(
            "timing %s %s status=%s %.1fms",
            request.method,
            request.url.path,
            status,
            elapsed_ms,
        )


def _scheduler_loop() -> None:
    """Simple in-process scheduler.

    MVP constraints:
    - Runs only when the FastAPI process is alive.
    - Uses server local time.
    """

    from datetime import datetime as dt

    from .ingestion_manager import (
        create_ingestion_run,
        get_settings,
        get_ts_codes_for_target_set,
        has_running_job,
        run_ingestion_job,
        _truthy,
    )
    from .services import ensure_schema

    last_fired_key: str | None = None

    while True:
        try:
            with session_scope() as session:
                ensure_schema(session)
                cfg = get_settings(
                    session,
                    keys=[
                        "enabled",
                        "schedule_time",
                        "target_set",
                        "mode",
                        "do_daily",
                        "do_fundamentals",
                        "do_dividends",
                    ],
                )
                enabled = _truthy(cfg.get("enabled"), default=False)
                if not enabled:
                    last_fired_key = None
                    sleep(2.0)
                    continue

                schedule_time = (cfg.get("schedule_time") or "18:30").strip()
                now = dt.now()
                today_key = f"{now.date().isoformat()} {schedule_time}"

                if now.strftime("%H:%M") != schedule_time:
                    sleep(2.0)
                    continue

                if last_fired_key == today_key:
                    sleep(2.0)
                    continue

                if has_running_job(session):
                    last_fired_key = today_key
                    sleep(2.0)
                    continue

                target_set = cfg.get("target_set") or "hs300_zz500"
                mode = (cfg.get("mode") or "resume").strip().lower()
                do_daily = _truthy(cfg.get("do_daily"), default=True)
                do_fundamentals = _truthy(cfg.get("do_fundamentals"), default=True)
                do_dividends = _truthy(cfg.get("do_dividends"), default=True)
                ts_codes = get_ts_codes_for_target_set(target_set)

                run = create_ingestion_run(session, target_set=target_set, mode=mode, total=len(ts_codes))
                last_fired_key = today_key

            # run outside DB session
            run_ingestion_job(
                run_id=run.id,
                ts_codes=ts_codes,
                do_daily=do_daily,
                do_fundamentals=do_fundamentals,
                do_dividends=do_dividends,
                mode=mode,
            )
        except Exception:
            sleep(5.0)


@app.on_event("startup")
def _start_scheduler() -> None:
    # Warm up schema (and optional Postgres functions) once at process start.
    # This avoids multiple concurrent first requests all running expensive create_all/catalog checks.
    def _warm_schema() -> None:
        try:
            with session_scope() as session:
                from .services import ensure_schema

                ensure_schema(session)
        except Exception:
            # Do not block app startup; endpoints will fallback as needed.
            pass

    Thread(target=_warm_schema, daemon=True).start()

    t = Thread(target=_scheduler_loop, daemon=True)
    t.start()

    # Warm admin bootstrap cache in background so the Data page is usually instant.
    try:
        _refresh_admin_bootstrap_cache_async(limit=20)
    except Exception:
        pass


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/health/db")
def health_db():
    try:
        with session_scope() as session:
            session.execute(text("SELECT 1"))
        return {"ok": True}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def _refresh_sma_background(*, ts_code: str, window: int) -> None:
    """Background refresh for SMA bars.

    Does not return anything; best-effort only.
    """

    key = (ts_code, window)
    with _SMA_REFRESH_LOCK:
        if key in _SMA_REFRESHING:
            return
        _SMA_REFRESHING.add(key)

    try:
        provider = AkshareProvider()
        with session_scope() as session:
            # Reuse get_sma refresh path; compute cost is small compared to provider IO.
            get_sma(session=session, provider=provider, ts_code=ts_code, window=window, refresh=True)
    except Exception:
        pass
    finally:
        with _SMA_REFRESH_LOCK:
            _SMA_REFRESHING.discard(key)


def _refresh_valuation_snapshot_background(*, ts_code: str, trade_date: str | None) -> None:
    cache_key = f"{ts_code}:{(trade_date or '').strip()}" if (trade_date or '').strip() else f"{ts_code}:latest"

    with _VALUATION_SNAPSHOT_REFRESH_LOCK:
        if cache_key in _VALUATION_SNAPSHOT_REFRESHING:
            return
        _VALUATION_SNAPSHOT_REFRESHING.add(cache_key)

    try:
        from datetime import date as date_type

        parsed_trade_date: date_type | None = None
        td = (trade_date or "").strip()
        if td:
            try:
                parsed_trade_date = date_type.fromisoformat(td)
            except ValueError:
                return

        with session_scope() as session:
            from .services import ensure_schema

            ensure_schema(session)

            inst = session.execute(select(Instrument).where(Instrument.ts_code == ts_code)).scalar_one_or_none()
            if not inst:
                try:
                    inst = get_or_create_cn_instrument_from_ts_code(session, ts_code=ts_code)
                except Exception:
                    return

            if parsed_trade_date is None:
                latest = session.execute(
                    select(DailyBarRaw.trade_date)
                    .where(DailyBarRaw.instrument_id == inst.id)
                    .order_by(DailyBarRaw.trade_date.desc())
                    .limit(1)
                ).scalar_one_or_none()
                if latest is None:
                    return
                parsed_trade_date = latest

            snap = get_valuation_snapshot(session, instrument_id=inst.id, trade_date=parsed_trade_date)
            payload = {
                "ts_code": ts_code,
                "instrument_id": snap.instrument_id,
                "trade_date": snap.trade_date,
                "close": snap.close,
                "ttm_net_income": snap.ttm_net_income,
                "market_cap": snap.market_cap,
                "pe_ttm": snap.pe_ttm,
                "dividend_ttm_per_share": snap.dividend_ttm_per_share,
                "dividend_yield_ttm": snap.dividend_yield_ttm,
            }

        payload = _jsonify_for_cache(payload)

        _VALUATION_SNAPSHOT_CACHE[cache_key] = (datetime.utcnow(), payload)
        with _VALUATION_SNAPSHOT_DISK_LOCK:
            _write_valuation_disk_cache(key=cache_key, payload=payload)
    except Exception:
        pass
    finally:
        with _VALUATION_SNAPSHOT_REFRESH_LOCK:
            _VALUATION_SNAPSHOT_REFRESHING.discard(cache_key)


@app.get("/api/sma", response_model=SMAResponse)
def api_sma(ts_code: str, background_tasks: BackgroundTasks, window: int = 20, refresh: bool = False):
    if window <= 0 or window > 500:
        raise HTTPException(status_code=400, detail="window must be between 1 and 500")

    cache_key = f"{ts_code}:{window}"

    def _mem_hit() -> dict | None:
        hit = _SMA_HTTP_CACHE.get(cache_key)
        if hit is None:
            return None
        cached_at, payload = hit
        if datetime.utcnow() - cached_at <= _SMA_HTTP_TTL:
            return payload
        return None

    if not refresh:
        payload = _mem_hit()
        if payload is not None:
            return payload

        with _SMA_HTTP_DISK_LOCK:
            disk = _read_sma_disk_cache(key=cache_key)
        if disk is not None:
            _SMA_HTTP_CACHE[cache_key] = (disk.cached_at, disk.payload)
            return disk.payload

    # If refresh is requested, do it asynchronously so the endpoint stays fast.
    # Users can call again shortly after to observe the updated SMA.
    if refresh:
        background_tasks.add_task(_refresh_sma_background, ts_code=ts_code, window=window)
        # Serve cached/stale response immediately when available.
        payload = _mem_hit()
        if payload is not None:
            return payload

        with _SMA_HTTP_DISK_LOCK:
            disk = _read_sma_disk_cache(key=cache_key)
        if disk is not None:
            _SMA_HTTP_CACHE[cache_key] = (disk.cached_at, disk.payload)
            return disk.payload

        # No cached data available: stay fast and return empty, while refresh happens.
        return {"ts_code": ts_code, "window": window, "rows": [], "sma": []}
    else:
        no_fetch = False

    provider = AkshareProvider()
    with session_scope() as session:
        result = get_sma(
            session=session,
            provider=provider,
            ts_code=ts_code,
            window=window,
            refresh=refresh,
            no_fetch=no_fetch,
        )

    payload = {
        "ts_code": result.ts_code,
        "window": result.window,
        "rows": result.rows,
        "sma": result.sma,
    }

    payload = _jsonify_for_cache(payload)

    _SMA_HTTP_CACHE[cache_key] = (datetime.utcnow(), payload)
    with _SMA_HTTP_DISK_LOCK:
        _write_sma_disk_cache(key=cache_key, payload=payload)

    return payload


@app.get("/api/valuation/snapshot", response_model=ValuationSnapshotOut)
def api_valuation_snapshot(ts_code: str, background_tasks: BackgroundTasks, trade_date: str | None = None, refresh: bool = False):
    """Return a minimal valuation snapshot computed from internal tables.

    - `ts_code`: TuShare-style code like `600519.SH`.
    - `trade_date`: optional ISO date (YYYY-MM-DD). If omitted, uses the latest date in `daily_bars_raw`.

    Notes:
    - This endpoint does not fetch/refresh data. It only reads what you have ingested.
    """
    from datetime import date as date_type

    def _cache_key() -> str:
        td = (trade_date or "").strip()
        if td:
            return f"{ts_code}:{td}"
        return f"{ts_code}:latest"

    cache_key = _cache_key()

    def _cached_fast_path() -> dict | None:
        now = datetime.utcnow()
        hit = _VALUATION_SNAPSHOT_CACHE.get(cache_key)
        if hit is not None:
            cached_at, payload = hit
            if now - cached_at <= _VALUATION_SNAPSHOT_TTL:
                return payload
        return None

    if not refresh:
        payload = _cached_fast_path()
        if payload is not None:
            return payload

        # Disk cache for cold starts (avoid first DB connect cost).
        with _VALUATION_SNAPSHOT_DISK_LOCK:
            disk = _read_valuation_disk_cache(key=cache_key)
        if disk is not None:
            _VALUATION_SNAPSHOT_CACHE[cache_key] = (disk.cached_at, disk.payload)

            # Best-effort background refresh.
            def _refresh_bg() -> None:
                _refresh_valuation_snapshot_background(ts_code=ts_code, trade_date=trade_date)

            background_tasks.add_task(_refresh_bg)
            return disk.payload

    # If refresh=true, return cache immediately (if any) and refresh in background.
    if refresh:
        payload = _cached_fast_path()
        if payload is not None:
            def _refresh_bg() -> None:
                _refresh_valuation_snapshot_background(ts_code=ts_code, trade_date=trade_date)

            background_tasks.add_task(_refresh_bg)
            return payload

    parsed_trade_date: date_type | None = None
    if trade_date:
        try:
            parsed_trade_date = date_type.fromisoformat(trade_date)
        except ValueError:
            raise HTTPException(status_code=400, detail="trade_date must be YYYY-MM-DD")

    with session_scope() as session:
        # Ensure tables exist (safe no-op if already created)
        from .services import ensure_schema

        ensure_schema(session)

        inst = session.execute(select(Instrument).where(Instrument.ts_code == ts_code)).scalar_one_or_none()
        if not inst:
            # Convenience for CN-only bootstrap: create the instrument row from ts_code.
            # This does NOT fetch any market data.
            try:
                inst = get_or_create_cn_instrument_from_ts_code(session, ts_code=ts_code)
            except Exception:
                raise HTTPException(status_code=404, detail="instrument not found; ingest instruments first")

        if parsed_trade_date is None:
            latest = session.execute(
                select(DailyBarRaw.trade_date)
                .where(DailyBarRaw.instrument_id == inst.id)
                .order_by(DailyBarRaw.trade_date.desc())
                .limit(1)
            ).scalar_one_or_none()
            if latest is None:
                raise HTTPException(
                    status_code=404,
                    detail=(
                        "no daily bars in daily_bars_raw for instrument; run: "
                        "python -m app.ingest_cn --ts-code <ts_code>"
                    ),
                )
            parsed_trade_date = latest

        snap = get_valuation_snapshot(session, instrument_id=inst.id, trade_date=parsed_trade_date)

        payload = {
            "ts_code": ts_code,
            "instrument_id": snap.instrument_id,
            "trade_date": snap.trade_date,
            "close": snap.close,
            "ttm_net_income": snap.ttm_net_income,
            "market_cap": snap.market_cap,
            "pe_ttm": snap.pe_ttm,
            "dividend_ttm_per_share": snap.dividend_ttm_per_share,
            "dividend_yield_ttm": snap.dividend_yield_ttm,
        }

        payload = _jsonify_for_cache(payload)

        _VALUATION_SNAPSHOT_CACHE[cache_key] = (datetime.utcnow(), payload)
        with _VALUATION_SNAPSHOT_DISK_LOCK:
            _write_valuation_disk_cache(key=cache_key, payload=payload)

        return payload


@app.get("/api/admin/ingestion/settings", response_model=IngestionSettingsOut)
def api_admin_ingestion_settings():
    from .ingestion_manager import get_settings, _truthy
    from .services import ensure_schema

    with session_scope() as session:
        ensure_schema(session)
        cfg = get_settings(
            session,
            keys=[
                "target_set",
                "schedule_time",
                "enabled",
                "do_daily",
                "do_fundamentals",
                "do_dividends",
                "mode",
            ],
        )
        return {
            "target_set": cfg.get("target_set") or "hs300_zz500",
            "schedule_time": cfg.get("schedule_time") or "18:30",
            "enabled": _truthy(cfg.get("enabled"), default=False),
            "do_daily": _truthy(cfg.get("do_daily"), default=True),
            "do_fundamentals": _truthy(cfg.get("do_fundamentals"), default=True),
            "do_dividends": _truthy(cfg.get("do_dividends"), default=True),
            "mode": (cfg.get("mode") or "resume"),
        }


@app.put("/api/admin/ingestion/settings", response_model=IngestionSettingsOut)
def api_admin_set_ingestion_settings(body: IngestionSettingsIn):
    from .ingestion_manager import get_settings, set_settings, _truthy
    from .services import ensure_schema

    with session_scope() as session:
        ensure_schema(session)

        old_cfg = get_settings(session, keys=["target_set"])
        old_target_set = old_cfg.get("target_set") or "hs300_zz500"

        to_set: dict[str, str] = {}

        if body.target_set is not None:
            to_set["target_set"] = str(body.target_set)
        if body.schedule_time is not None:
            to_set["schedule_time"] = str(body.schedule_time)
        if body.enabled is not None:
            to_set["enabled"] = "true" if body.enabled else "false"
        if body.do_daily is not None:
            to_set["do_daily"] = "true" if body.do_daily else "false"
        if body.do_fundamentals is not None:
            to_set["do_fundamentals"] = "true" if body.do_fundamentals else "false"
        if body.do_dividends is not None:
            to_set["do_dividends"] = "true" if body.do_dividends else "false"
        if body.mode is not None:
            to_set["mode"] = str(body.mode)

        set_settings(session, values=to_set)

        _invalidate_admin_bootstrap_cache()

        new_target_set = (to_set.get("target_set") or old_target_set or "hs300_zz500")
        _invalidate_coverage_summary_db_cache(target_set=old_target_set)
        _invalidate_coverage_summary_db_cache(target_set=new_target_set)

        cfg = get_settings(
            session,
            keys=[
                "target_set",
                "schedule_time",
                "enabled",
                "do_daily",
                "do_fundamentals",
                "do_dividends",
                "mode",
            ],
        )

        return {
            "target_set": cfg.get("target_set") or "hs300_zz500",
            "schedule_time": cfg.get("schedule_time") or "18:30",
            "enabled": _truthy(cfg.get("enabled"), default=False),
            "do_daily": _truthy(cfg.get("do_daily"), default=True),
            "do_fundamentals": _truthy(cfg.get("do_fundamentals"), default=True),
            "do_dividends": _truthy(cfg.get("do_dividends"), default=True),
            "mode": (cfg.get("mode") or "resume"),
        }


@app.post("/api/admin/ingestion/runs", response_model=IngestionRunOut)
def api_admin_trigger_ingestion_run(background_tasks: BackgroundTasks):
    from .ingestion_manager import (
        create_ingestion_run,
        get_setting,
        get_ts_codes_for_target_set,
        has_running_job,
        run_ingestion_job,
        _truthy,
    )
    from .services import ensure_schema

    with session_scope() as session:
        ensure_schema(session)

        if has_running_job(session):
            raise HTTPException(status_code=409, detail="an ingestion run is already in progress")

        target_set = get_setting(session, key="target_set") or "hs300_zz500"
        mode = (get_setting(session, key="mode") or "resume").strip().lower()

        do_daily = _truthy(get_setting(session, key="do_daily"), default=True)
        do_fundamentals = _truthy(get_setting(session, key="do_fundamentals"), default=True)
        do_dividends = _truthy(get_setting(session, key="do_dividends"), default=True)

        try:
            ts_codes = get_ts_codes_for_target_set(target_set)
        except Exception as e:
            raise HTTPException(status_code=400, detail=str(e))

        run = create_ingestion_run(session, target_set=target_set, mode=mode, total=len(ts_codes))

    _invalidate_admin_bootstrap_cache()
    _invalidate_coverage_summary_db_cache(target_set=target_set)

    background_tasks.add_task(
        run_ingestion_job,
        run_id=run.id,
        ts_codes=ts_codes,
        do_daily=do_daily,
        do_fundamentals=do_fundamentals,
        do_dividends=do_dividends,
        mode=mode,
    )

    return {
        "id": run.id,
        "created_at": run.created_at.isoformat(),
        "target_set": run.target_set,
        "mode": run.mode,
        "total": run.total,
        "succeeded": run.succeeded,
        "failed": run.failed,
        "inserted_daily_bars": run.inserted_daily_bars,
        "inserted_fundamentals": run.inserted_fundamentals,
        "inserted_dividends": run.inserted_dividends,
        "done": run.done,
        "error": run.error,
    }


@app.get("/api/admin/ingestion/runs", response_model=list[IngestionRunOut])
def api_admin_list_ingestion_runs(limit: int = 20):
    from .models import IngestionRun
    from .services import ensure_schema

    limit = max(1, min(int(limit), 200))
    with session_scope() as session:
        ensure_schema(session)
        rows = session.execute(
            select(IngestionRun).order_by(IngestionRun.created_at.desc()).limit(limit)
        ).scalars().all()

        return [
            {
                "id": r.id,
                "created_at": r.created_at.isoformat(),
                "target_set": r.target_set,
                "mode": r.mode,
                "total": r.total,
                "succeeded": r.succeeded,
                "failed": r.failed,
                "inserted_daily_bars": r.inserted_daily_bars,
                "inserted_fundamentals": r.inserted_fundamentals,
                "inserted_dividends": r.inserted_dividends,
                "done": r.done,
                "error": r.error,
            }
            for r in rows
        ]


@app.get("/api/admin/ingestion/coverage", response_model=list[IngestionCoverageItemOut])
def api_admin_ingestion_coverage():
    from sqlalchemy import text

    from .ingestion_manager import (
        compute_coverage_cached,
        ensure_target_set_members,
        get_setting,
        get_ts_codes_for_target_set,
    )
    from .services import ensure_schema, postgres_coverage_funcs_available

    with session_scope() as session:
        ensure_schema(session)
        target_set = get_setting(session, key="target_set") or "hs300_zz500"
        ts_codes = get_ts_codes_for_target_set(target_set)

        can_use_db_func = postgres_coverage_funcs_available(session)

        # Sync membership into DB only if we plan to call DB-side functions.
        if can_use_db_func:
            try:
                ensure_target_set_members(session, target_set=target_set, ts_codes=ts_codes)
            except Exception:
                can_use_db_func = False

        items = None
        try:
            engine = session.get_bind()
            if can_use_db_func and getattr(engine.dialect, "name", None) == "postgresql":
                res = session.execute(
                    text(
                        "SELECT ts_code, board, instrument_id, latest_daily, latest_fundamentals, latest_dividends FROM coverage_items(:t)"
                    ),
                    {"t": target_set},
                ).all()
                items = [
                    {
                        "ts_code": r[0],
                        "board": r[1],
                        "instrument_id": (None if r[2] is None else int(r[2])),
                        "latest_daily": (None if r[3] is None else r[3].isoformat()),
                        "latest_fundamentals": (None if r[4] is None else r[4].isoformat()),
                        "latest_dividends": (None if r[5] is None else r[5].isoformat()),
                    }
                    for r in res
                ]
        except Exception:
            try:
                session.rollback()
            except Exception:
                pass
            items = None

        if items is None:
            items = compute_coverage_cached(session, cache_key=target_set, ts_codes=ts_codes)

        return [
            {
                "ts_code": (it["ts_code"] if isinstance(it, dict) else it.ts_code),
                "board": (it["board"] if isinstance(it, dict) else it.board),
                "instrument_id": (it["instrument_id"] if isinstance(it, dict) else it.instrument_id),
                "latest_daily": (it["latest_daily"] if isinstance(it, dict) else it.latest_daily),
                "latest_fundamentals": (it["latest_fundamentals"] if isinstance(it, dict) else it.latest_fundamentals),
                "latest_dividends": (it["latest_dividends"] if isinstance(it, dict) else it.latest_dividends),
            }
            for it in items
        ]


@app.get("/api/admin/ingestion/coverage/summary", response_model=list[IngestionCoverageSummaryOut])
def api_admin_ingestion_coverage_summary():
    from sqlalchemy import text

    from .ingestion_manager import (
        compute_coverage_summary_cached,
        ensure_target_set_members,
        get_setting,
        get_ts_codes_for_target_set,
    )
    from .services import ensure_schema, postgres_coverage_funcs_available

    with session_scope() as session:
        ensure_schema(session)
        target_set = get_setting(session, key="target_set") or "hs300_zz500"
        ts_codes = get_ts_codes_for_target_set(target_set)

        can_use_db_func = postgres_coverage_funcs_available(session)

        # Sync membership into DB only if we plan to call DB-side functions.
        if can_use_db_func:
            try:
                ensure_target_set_members(session, target_set=target_set, ts_codes=ts_codes)
            except Exception:
                can_use_db_func = False

        rows = None
        try:
            engine = session.get_bind()
            if can_use_db_func and getattr(engine.dialect, "name", None) == "postgresql":
                res = session.execute(text("SELECT board, total, has_daily, has_fundamentals, has_dividends FROM coverage_summary(:t)"), {"t": target_set}).all()
                rows = [
                    {
                        "board": r[0],
                        "total": int(r[1]),
                        "has_daily": int(r[2]),
                        "has_fundamentals": int(r[3]),
                        "has_dividends": int(r[4]),
                    }
                    for r in res
                ]
        except Exception:
            try:
                session.rollback()
            except Exception:
                pass
            rows = None

        if rows is None:
            rows = compute_coverage_summary_cached(session, cache_key=target_set, ts_codes=ts_codes)

        return [
            {
                "board": (r["board"] if isinstance(r, dict) else r.board),
                "total": (r["total"] if isinstance(r, dict) else r.total),
                "has_daily": (r["has_daily"] if isinstance(r, dict) else r.has_daily),
                "has_fundamentals": (r["has_fundamentals"] if isinstance(r, dict) else r.has_fundamentals),
                "has_dividends": (r["has_dividends"] if isinstance(r, dict) else r.has_dividends),
            }
            for r in rows
        ]


@app.get("/api/admin/ingestion/bootstrap", response_model=AdminBootstrapOut)
def api_admin_bootstrap(limit: int = 20):
    """Single-call bootstrap for the admin Data page.

    Reduces initial page load from 3 requests (settings/runs/summary) to 1.
    Uses a short in-process TTL cache to mask tunnel/DB latency spikes.
    """

    global _ADMIN_BOOTSTRAP_CACHE

    limit = max(1, min(int(limit), 200))

    now = datetime.utcnow()
    cached = _ADMIN_BOOTSTRAP_CACHE
    if cached is not None:
        cached_at, payload = cached
        if now - cached_at < _ADMIN_BOOTSTRAP_TTL:
            return payload

        # Stale-while-revalidate: return the stale payload immediately and refresh in background.
        _refresh_admin_bootstrap_cache_async(limit=limit)
        return payload

    # Cold-start fast-path: serve from disk cache immediately (stale), then refresh in background.
    disk = None
    with _ADMIN_BOOTSTRAP_DISK_LOCK:
        disk = _read_bootstrap_disk_cache()
    if disk is not None:
        _ADMIN_BOOTSTRAP_CACHE = (disk.cached_at, disk.payload)
        _refresh_admin_bootstrap_cache_async(limit=limit)
        return disk.payload

    payload = _compute_admin_bootstrap_payload(limit=limit)
    _ADMIN_BOOTSTRAP_CACHE = (now, payload)

    with _ADMIN_BOOTSTRAP_DISK_LOCK:
        _write_bootstrap_disk_cache(payload=payload)
    return payload
