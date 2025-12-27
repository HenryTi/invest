from __future__ import annotations

from pathlib import Path
import logging
from threading import Thread
from time import sleep
from time import perf_counter

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi import BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text
from sqlalchemy import select

from .config import get_settings
from .db import session_scope
from .models import DailyBarRaw, Instrument
from .providers import AkshareProvider
from .schema import (
    IngestionCoverageItemOut,
    IngestionCoverageSummaryOut,
    IngestionRunOut,
    IngestionSettingsIn,
    IngestionSettingsOut,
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
    allow_methods=["*"] ,
    allow_headers=["*"] ,
)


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
        get_setting,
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
                enabled = _truthy(get_setting(session, key="enabled"), default=False)
                if not enabled:
                    last_fired_key = None
                    sleep(2.0)
                    continue

                schedule_time = (get_setting(session, key="schedule_time") or "18:30").strip()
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

                target_set = get_setting(session, key="target_set") or "hs300_zz500"
                mode = (get_setting(session, key="mode") or "resume").strip().lower()
                do_daily = _truthy(get_setting(session, key="do_daily"), default=True)
                do_fundamentals = _truthy(get_setting(session, key="do_fundamentals"), default=True)
                do_dividends = _truthy(get_setting(session, key="do_dividends"), default=True)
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
    t = Thread(target=_scheduler_loop, daemon=True)
    t.start()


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


@app.get("/api/sma", response_model=SMAResponse)
def api_sma(ts_code: str, window: int = 20, refresh: bool = False):
    if window <= 0 or window > 500:
        raise HTTPException(status_code=400, detail="window must be between 1 and 500")

    provider = AkshareProvider()
    with session_scope() as session:
        result = get_sma(session=session, provider=provider, ts_code=ts_code, window=window, refresh=refresh)

    return {
        "ts_code": result.ts_code,
        "window": result.window,
        "rows": result.rows,
        "sma": result.sma,
    }


@app.get("/api/valuation/snapshot", response_model=ValuationSnapshotOut)
def api_valuation_snapshot(ts_code: str, trade_date: str | None = None):
    """Return a minimal valuation snapshot computed from internal tables.

    - `ts_code`: TuShare-style code like `600519.SH`.
    - `trade_date`: optional ISO date (YYYY-MM-DD). If omitted, uses the latest date in `daily_bars_raw`.

    Notes:
    - This endpoint does not fetch/refresh data. It only reads what you have ingested.
    """
    from datetime import date as date_type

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

        return {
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


@app.get("/api/admin/ingestion/settings", response_model=IngestionSettingsOut)
def api_admin_ingestion_settings():
    from .ingestion_manager import get_setting, _truthy
    from .services import ensure_schema

    with session_scope() as session:
        ensure_schema(session)
        return {
            "target_set": get_setting(session, key="target_set") or "hs300_zz500",
            "schedule_time": get_setting(session, key="schedule_time") or "18:30",
            "enabled": _truthy(get_setting(session, key="enabled"), default=False),
            "do_daily": _truthy(get_setting(session, key="do_daily"), default=True),
            "do_fundamentals": _truthy(get_setting(session, key="do_fundamentals"), default=True),
            "do_dividends": _truthy(get_setting(session, key="do_dividends"), default=True),
            "mode": (get_setting(session, key="mode") or "resume"),
        }


@app.put("/api/admin/ingestion/settings", response_model=IngestionSettingsOut)
def api_admin_set_ingestion_settings(body: IngestionSettingsIn):
    from .ingestion_manager import get_setting, set_setting, _truthy
    from .services import ensure_schema

    with session_scope() as session:
        ensure_schema(session)

        if body.target_set is not None:
            set_setting(session, key="target_set", value=str(body.target_set))
        if body.schedule_time is not None:
            set_setting(session, key="schedule_time", value=str(body.schedule_time))
        if body.enabled is not None:
            set_setting(session, key="enabled", value="true" if body.enabled else "false")
        if body.do_daily is not None:
            set_setting(session, key="do_daily", value="true" if body.do_daily else "false")
        if body.do_fundamentals is not None:
            set_setting(session, key="do_fundamentals", value="true" if body.do_fundamentals else "false")
        if body.do_dividends is not None:
            set_setting(session, key="do_dividends", value="true" if body.do_dividends else "false")
        if body.mode is not None:
            set_setting(session, key="mode", value=str(body.mode))

        return {
            "target_set": get_setting(session, key="target_set") or "hs300_zz500",
            "schedule_time": get_setting(session, key="schedule_time") or "18:30",
            "enabled": _truthy(get_setting(session, key="enabled"), default=False),
            "do_daily": _truthy(get_setting(session, key="do_daily"), default=True),
            "do_fundamentals": _truthy(get_setting(session, key="do_fundamentals"), default=True),
            "do_dividends": _truthy(get_setting(session, key="do_dividends"), default=True),
            "mode": (get_setting(session, key="mode") or "resume"),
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
    from .ingestion_manager import compute_coverage, get_setting, get_ts_codes_for_target_set
    from .services import ensure_schema

    with session_scope() as session:
        ensure_schema(session)
        target_set = get_setting(session, key="target_set") or "hs300_zz500"
        ts_codes = get_ts_codes_for_target_set(target_set)
        items = compute_coverage(session, ts_codes=ts_codes)
        return [
            {
                "ts_code": it.ts_code,
                "board": it.board,
                "instrument_id": it.instrument_id,
                "latest_daily": it.latest_daily,
                "latest_fundamentals": it.latest_fundamentals,
                "latest_dividends": it.latest_dividends,
            }
            for it in items
        ]


@app.get("/api/admin/ingestion/coverage/summary", response_model=list[IngestionCoverageSummaryOut])
def api_admin_ingestion_coverage_summary():
    from .ingestion_manager import compute_coverage_summary, get_setting, get_ts_codes_for_target_set
    from .services import ensure_schema

    with session_scope() as session:
        ensure_schema(session)
        target_set = get_setting(session, key="target_set") or "hs300_zz500"
        ts_codes = get_ts_codes_for_target_set(target_set)
        rows = compute_coverage_summary(session, ts_codes=ts_codes)
        return [
            {
                "board": r.board,
                "total": r.total,
                "has_daily": r.has_daily,
                "has_fundamentals": r.has_fundamentals,
                "has_dividends": r.has_dividends,
            }
            for r in rows
        ]
