from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from datetime import timedelta
from time import sleep
from typing import Iterable

import pandas as pd
from sqlalchemy import func, select

from .db import session_scope
from .models import CashDividend, DailyBarRaw, FundamentalsQuarterly
from .providers import AkshareProvider, DailyBarsRequest
from .services import ensure_schema, get_or_create_cn_instrument_from_ts_code


@dataclass(frozen=True)
class IngestResult:
    instrument_id: int
    inserted_daily_bars: int
    inserted_fundamentals: int
    inserted_dividends: int


@dataclass(frozen=True)
class BatchIngestResult:
    total: int
    succeeded: int
    failed: int
    inserted_daily_bars: int
    inserted_fundamentals: int
    inserted_dividends: int


def _ts_code_to_plain_symbol(ts_code: str) -> str:
    parts = ts_code.split(".")
    return parts[0] if parts else ts_code


def _ts_code_to_baostock_code(ts_code: str) -> str:
    parts = ts_code.split(".")
    if len(parts) != 2:
        raise ValueError("ts_code must look like 600519.SH or 000001.SZ")
    symbol, suffix = parts[0], parts[1].upper()
    if suffix == "SH":
        return f"sh.{symbol}"
    if suffix == "SZ":
        return f"sz.{symbol}"
    raise ValueError(f"unsupported CN ts_code suffix: {suffix}")


def upsert_daily_bars_raw(session, *, instrument_id: int, df: pd.DataFrame, source: str) -> int:
    if df.empty:
        return 0

    df = df.copy()
    df = df.dropna(subset=["trade_date", "open", "high", "low", "close"])
    if df.empty:
        return 0

    engine = session.get_bind()
    if getattr(engine.dialect, "name", None) == "postgresql":
        try:
            from sqlalchemy.dialects.postgresql import insert as pg_insert

            records: list[dict] = []
            for rec in df.to_dict(orient="records"):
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
                        "source": source,
                    }
                )

            stmt = pg_insert(DailyBarRaw).values(records)
            stmt = stmt.on_conflict_do_nothing(index_elements=["instrument_id", "trade_date"])
            result = session.execute(stmt)
            session.commit()
            return int(result.rowcount) if (result.rowcount is not None and result.rowcount >= 0) else 0
        except Exception:
            try:
                session.rollback()
            except Exception:
                pass

    # Fallback: only check existing dates in the incoming range.
    min_date = df["trade_date"].min()
    max_date = df["trade_date"].max()
    existing_dates = set(
        session.execute(
            select(DailyBarRaw.trade_date).where(
                DailyBarRaw.instrument_id == instrument_id,
                DailyBarRaw.trade_date >= min_date,
                DailyBarRaw.trade_date <= max_date,
            )
        )
        .scalars()
        .all()
    )

    inserted = 0
    for _, row in df.iterrows():
        trade_date: date = row["trade_date"]
        if trade_date in existing_dates:
            continue

        session.add(
            DailyBarRaw(
                instrument_id=instrument_id,
                trade_date=trade_date,
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=None if pd.isna(row.get("volume")) else float(row.get("volume")),
                turnover=None if pd.isna(row.get("amount")) else float(row.get("amount")),
                currency="CNY",
                source=source,
            )
        )
        inserted += 1

    session.commit()
    return inserted


def _iter_quarters(start_year: int, end_year: int) -> Iterable[tuple[int, int]]:
    for y in range(start_year, end_year + 1):
        for q in (1, 2, 3, 4):
            yield y, q


def upsert_cn_fundamentals_quarterly_baostock(
    session,
    *,
    instrument_id: int,
    ts_code: str,
    start_year: int = 2000,
    end_year: int | None = None,
    source: str = "baostock",
    bs=None,
) -> int:
    """Fetch and upsert quarterly fundamentals.

    Stores: revenue, net_income, gross_profit (estimated), cogs (estimated), shares_outstanding.

    Notes:
    - BaoStock reports a number of fields as strings. Some fields may be empty.
    - Gross profit is estimated via `grossProfitMargin` if present: gross_profit = revenue * gp_margin / 100.
    """

    end_year = end_year or date.today().year
    bs_code = _ts_code_to_baostock_code(ts_code)

    owns_login = bs is None
    if bs is None:
        import baostock as bs  # type: ignore[no-redef]

    if owns_login:
        lg = bs.login()
        if lg.error_code != "0":
            raise RuntimeError(f"baostock login failed: {lg.error_msg}")

    try:
        inserted = 0
        records: list[dict] = []
        for year, quarter in _iter_quarters(start_year, end_year):
            # Revenue / statDate / pubDate
            rs_op = bs.query_operation_data(code=bs_code, year=year, quarter=quarter)
            if rs_op.error_code != "0":
                continue

            # Profit (net profit + gross profit margin)
            rs_pf = bs.query_profit_data(code=bs_code, year=year, quarter=quarter)
            if rs_pf.error_code != "0":
                continue

            op_rows = []
            while rs_op.next():
                op_rows.append(rs_op.get_row_data())
            pf_rows = []
            while rs_pf.next():
                pf_rows.append(rs_pf.get_row_data())

            if not op_rows or not pf_rows:
                continue

            # BaoStock returns headers via fields
            op_df = pd.DataFrame(op_rows, columns=rs_op.fields)
            pf_df = pd.DataFrame(pf_rows, columns=rs_pf.fields)

            # Expect single row per query
            op = op_df.iloc[0]
            pf = pf_df.iloc[0]

            stat_date_str = str(op.get("statDate", "")).strip()
            if not stat_date_str:
                continue

            period_end = date.fromisoformat(stat_date_str)

            filing_date = None
            pub_date_str = str(op.get("pubDate", "")).strip()
            if pub_date_str:
                try:
                    filing_date = date.fromisoformat(pub_date_str)
                except ValueError:
                    filing_date = None

            def _to_float(v: object) -> float | None:
                s = str(v).strip()
                if not s:
                    return None
                try:
                    return float(s)
                except ValueError:
                    return None

            revenue = _to_float(op.get("operationRevenue"))
            net_income = _to_float(pf.get("netProfit"))
            gp_margin = _to_float(pf.get("grossProfitMargin"))

            gross_profit = None
            cogs = None
            if revenue is not None and gp_margin is not None:
                gross_profit = revenue * gp_margin / 100.0
                cogs = revenue - gross_profit

            shares_outstanding = None
            # BaoStock exposes share counts directly on profit_data in this version.
            shares_outstanding = _to_float(pf.get("totalShare"))

            records.append(
                {
                    "instrument_id": instrument_id,
                    "period_end": period_end,
                    "filing_date": filing_date,
                    "currency": "CNY",
                    "source": source,
                    "revenue": revenue,
                    "cogs": cogs,
                    "gross_profit": gross_profit,
                    "net_income": net_income,
                    "shares_outstanding": shares_outstanding,
                }
            )

        if not records:
            return 0

        engine = session.get_bind()
        if getattr(engine.dialect, "name", None) == "postgresql":
            try:
                from sqlalchemy.dialects.postgresql import insert as pg_insert

                stmt = pg_insert(FundamentalsQuarterly).values(records)
                stmt = stmt.on_conflict_do_nothing(index_elements=["instrument_id", "period_end"])
                result = session.execute(stmt)
                session.commit()
                inserted = int(result.rowcount) if (result.rowcount is not None and result.rowcount >= 0) else 0
                return inserted
            except Exception:
                session.rollback()

        # Fallback: ORM inserts
        for rec in records:
            session.add(FundamentalsQuarterly(**rec))
            inserted += 1
        session.commit()
        return inserted
    finally:
        if owns_login:
            bs.logout()


@contextmanager
def _baostock_session(enabled: bool):
    if not enabled:
        yield None
        return

    import baostock as bs

    lg = bs.login()
    if lg.error_code != "0":
        raise RuntimeError(f"baostock login failed: {lg.error_msg}")
    try:
        yield bs
    finally:
        bs.logout()


def upsert_cn_cash_dividends_akshare(
    session,
    *,
    instrument_id: int,
    ts_code: str,
    source: str = "akshare",
) -> int:
    """Fetch and upsert CN cash dividends.

    Uses AkShare `stock_history_dividend_detail(symbol=...)`.

    Convention:
    - AkShare column `派息` is commonly expressed per 10 shares in CN datasets.
      We store `cash_dividend_per_share = 派息 / 10`.
    """

    import akshare as ak

    symbol = _ts_code_to_plain_symbol(ts_code)
    df = ak.stock_history_dividend_detail(symbol=symbol)
    if df is None or df.empty:
        return 0

    # Normalize columns
    df = df.copy()
    df["公告日期"] = pd.to_datetime(df["公告日期"], errors="coerce").dt.date
    df["除权除息日"] = pd.to_datetime(df["除权除息日"], errors="coerce").dt.date
    df["派息"] = pd.to_numeric(df["派息"], errors="coerce")

    records: list[dict] = []
    for _, row in df.iterrows():
        ex_date = row.get("除权除息日")
        cash10 = row.get("派息")
        progress = str(row.get("进度", "")).strip()

        if ex_date is None or pd.isna(ex_date):
            continue
        if cash10 is None or pd.isna(cash10) or float(cash10) <= 0:
            continue
        if progress and progress not in {"实施", "实施方案"}:
            # prefer implemented events
            continue

        cash_per_share = float(cash10) / 10.0
        declared_date = row.get("公告日期")

        records.append(
            {
                "instrument_id": instrument_id,
                "declared_date": declared_date if declared_date is not None and not pd.isna(declared_date) else None,
                "ex_date": ex_date,
                "pay_date": None,
                "cash_dividend_per_share": cash_per_share,
                "currency": "CNY",
                "source": source,
            }
        )

    if not records:
        return 0

    engine = session.get_bind()
    if getattr(engine.dialect, "name", None) == "postgresql":
        try:
            from sqlalchemy.dialects.postgresql import insert as pg_insert

            stmt = pg_insert(CashDividend).values(records)
            stmt = stmt.on_conflict_do_nothing(index_elements=["instrument_id", "ex_date"])
            result = session.execute(stmt)
            session.commit()
            return int(result.rowcount) if (result.rowcount is not None and result.rowcount >= 0) else 0
        except Exception:
            try:
                session.rollback()
            except Exception:
                pass

    # Fallback: one targeted read for existing keys, then insert only missing.
    ex_dates = sorted({r["ex_date"] for r in records if r.get("ex_date") is not None})
    existing = set(
        session.execute(
            select(CashDividend.ex_date).where(
                CashDividend.instrument_id == instrument_id,
                CashDividend.ex_date.in_(ex_dates),
            )
        )
        .scalars()
        .all()
    )

    inserted = 0
    for rec in records:
        if rec["ex_date"] in existing:
            continue
        session.add(CashDividend(**rec))
        inserted += 1

    session.commit()
    return inserted


def ingest_cn(
    *,
    ts_code: str,
    do_daily: bool,
    do_fundamentals: bool,
    do_dividends: bool,
    start_date: date | None,
    end_date: date | None,
    fundamentals_start_year: int,
    resume: bool = False,
    fundamentals_resume_years_back: int = 2,
    fundamentals_years_back: int = 0,
    dividends_fresh_days: int = 400,
    skip_if_complete: bool = False,
    daily_fresh_days: int = 7,
    fundamentals_recent_days: int = 800,
    fundamentals_min_quarters: int = 4,
    force: bool = False,
    bs=None,
) -> IngestResult:
    provider = AkshareProvider()

    with session_scope() as session:
        ensure_schema(session)

        inst = get_or_create_cn_instrument_from_ts_code(session, ts_code=ts_code)

        # Fast path for large batch reruns.
        # Only enabled in resume mode and when caller didn't request a specific historical range.
        if resume and skip_if_complete and not force and start_date is None and end_date is None:
            today = date.today()

            daily_ok = True
            if do_daily:
                latest_daily = session.execute(
                    select(func.max(DailyBarRaw.trade_date)).where(DailyBarRaw.instrument_id == inst.id)
                ).scalar_one_or_none()
                daily_ok = (
                    latest_daily is not None
                    and latest_daily >= today - timedelta(days=int(daily_fresh_days))
                )

            fundamentals_ok = True
            if do_fundamentals:
                recent_cutoff = today - timedelta(days=int(fundamentals_recent_days))
                q_count = session.execute(
                    select(func.count())
                    .select_from(FundamentalsQuarterly)
                    .where(
                        FundamentalsQuarterly.instrument_id == inst.id,
                        FundamentalsQuarterly.period_end >= recent_cutoff,
                        FundamentalsQuarterly.net_income.is_not(None),
                    )
                ).scalar_one()
                fundamentals_ok = int(q_count) >= int(fundamentals_min_quarters)

            dividends_ok = True
            if do_dividends:
                latest_ex = session.execute(
                    select(func.max(CashDividend.ex_date)).where(CashDividend.instrument_id == inst.id)
                ).scalar_one_or_none()
                dividends_ok = (
                    latest_ex is not None
                    and latest_ex >= today - timedelta(days=int(dividends_fresh_days))
                )

            if daily_ok and fundamentals_ok and dividends_ok:
                return IngestResult(
                    instrument_id=inst.id,
                    inserted_daily_bars=0,
                    inserted_fundamentals=0,
                    inserted_dividends=0,
                )

        inserted_daily = 0
        if do_daily:
            effective_start = start_date
            effective_end = end_date
            if resume and not force and effective_start is None:
                latest = session.execute(
                    select(func.max(DailyBarRaw.trade_date)).where(DailyBarRaw.instrument_id == inst.id)
                ).scalar_one_or_none()
                if latest is not None:
                    effective_start = latest + timedelta(days=1)

            df = provider.fetch_daily_bars(
                DailyBarsRequest(ts_code=ts_code, start=effective_start, end=effective_end)
            )
            inserted_daily = upsert_daily_bars_raw(session, instrument_id=inst.id, df=df, source="akshare")

        inserted_fund = 0
        if do_fundamentals:
            effective_start_year = fundamentals_start_year
            if fundamentals_years_back and fundamentals_years_back > 0:
                effective_start_year = max(
                    effective_start_year,
                    int(date.today().year) - int(fundamentals_years_back),
                )
            if resume and not force:
                latest_period = session.execute(
                    select(func.max(FundamentalsQuarterly.period_end)).where(
                        FundamentalsQuarterly.instrument_id == inst.id
                    )
                ).scalar_one_or_none()
                if latest_period is not None:
                    effective_start_year = max(
                        effective_start_year,
                        int(latest_period.year) - int(max(0, fundamentals_resume_years_back)),
                    )

            inserted_fund = upsert_cn_fundamentals_quarterly_baostock(
                session,
                instrument_id=inst.id,
                ts_code=ts_code,
                start_year=effective_start_year,
                bs=bs,
            )

        inserted_div = 0
        if do_dividends:
            skip_dividends = False
            if resume and not force:
                latest_ex = session.execute(
                    select(func.max(CashDividend.ex_date)).where(CashDividend.instrument_id == inst.id)
                ).scalar_one_or_none()
                if latest_ex is not None:
                    if latest_ex >= date.today() - timedelta(days=int(dividends_fresh_days)):
                        skip_dividends = True

            if not skip_dividends:
                inserted_div = upsert_cn_cash_dividends_akshare(
                    session,
                    instrument_id=inst.id,
                    ts_code=ts_code,
                )

        return IngestResult(
            instrument_id=inst.id,
            inserted_daily_bars=inserted_daily,
            inserted_fundamentals=inserted_fund,
            inserted_dividends=inserted_div,
        )


def _parse_date(s: str | None) -> date | None:
    if not s:
        return None
    return date.fromisoformat(s)


def _parse_ts_codes_from_file(path: str) -> list[str]:
    codes: list[str] = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            # allow either "600519.SH" or "600519.SH, 000001.SZ"
            parts = [p.strip() for p in s.split(",") if p.strip()]
            codes.extend(parts)
    # dedupe preserving order
    seen: set[str] = set()
    out: list[str] = []
    for c in codes:
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out


def _parse_ts_codes_arg(ts_codes: str) -> list[str]:
    parts = [p.strip() for p in ts_codes.split(",") if p.strip()]
    seen: set[str] = set()
    out: list[str] = []
    for c in parts:
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="Ingest CN A-share data into Postgres")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--ts-code", help="TuShare-style code, e.g. 600519.SH")
    group.add_argument("--ts-codes", help="Comma-separated list, e.g. 600519.SH,000001.SZ")
    group.add_argument("--ts-codes-file", help="Text file with one ts_code per line (comments with #)")

    parser.add_argument("--daily", action="store_true", help="Ingest daily bars into daily_bars_raw")
    parser.add_argument("--fundamentals", action="store_true", help="Ingest quarterly fundamentals via BaoStock")
    parser.add_argument("--dividends", action="store_true", help="Ingest cash dividends via AkShare")
    parser.add_argument("--start-date", default=None, help="YYYY-MM-DD (optional)")
    parser.add_argument("--end-date", default=None, help="YYYY-MM-DD (optional)")
    parser.add_argument("--fundamentals-start-year", type=int, default=2000)

    parser.add_argument("--sleep-seconds", type=float, default=0.0, help="Sleep between symbols")
    parser.add_argument("--max-items", type=int, default=0, help="Limit number of symbols (0 = no limit)")
    parser.add_argument(
        "--continue-on-error",
        action="store_true",
        help="Continue ingestion even if one symbol fails",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="Incremental mode: daily bars start from latest date; fundamentals re-pull recent years",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Ignore resume checks and fetch everything within requested ranges",
    )
    parser.add_argument(
        "--fundamentals-resume-years-back",
        type=int,
        default=2,
        help="When --resume, also re-pull this many years before the latest stored period",
    )
    parser.add_argument(
        "--fundamentals-years-back",
        type=int,
        default=0,
        help="Only ingest fundamentals from the last N years (0 = no limit)",
    )
    parser.add_argument(
        "--dividends-fresh-days",
        type=int,
        default=400,
        help="When --resume, skip dividend pull if latest ex-date is within this many days",
    )
    parser.add_argument(
        "--skip-if-complete",
        action="store_true",
        help="When --resume, skip symbols that already look up-to-date (fast reruns)",
    )
    parser.add_argument(
        "--daily-fresh-days",
        type=int,
        default=7,
        help="When --skip-if-complete, consider daily bars fresh if latest trade_date is within N days",
    )
    parser.add_argument(
        "--fundamentals-recent-days",
        type=int,
        default=800,
        help="When --skip-if-complete, look for recent quarterly fundamentals within N days",
    )
    parser.add_argument(
        "--fundamentals-min-quarters",
        type=int,
        default=4,
        help="When --skip-if-complete, require at least this many recent quarters",
    )

    args = parser.parse_args()

    if not (args.daily or args.fundamentals or args.dividends):
        # reasonable default for research
        args.daily = True
        args.fundamentals = True
        args.dividends = True

    codes: list[str]
    if args.ts_code:
        codes = [str(args.ts_code).strip()]
    elif args.ts_codes:
        codes = _parse_ts_codes_arg(str(args.ts_codes))
    else:
        codes = _parse_ts_codes_from_file(str(args.ts_codes_file))

    if args.max_items and args.max_items > 0:
        codes = codes[: int(args.max_items)]

    total_inserted_daily = 0
    total_inserted_fund = 0
    total_inserted_div = 0
    succeeded = 0
    failed = 0

    # Optimize: when ingesting many symbols with fundamentals enabled, reuse one BaoStock login.
    reuse_baostock = bool(args.fundamentals) and len(codes) > 1
    with _baostock_session(enabled=reuse_baostock) as bs:
        for i, code in enumerate(codes, start=1):
            try:
                res = ingest_cn(
                    ts_code=code,
                    do_daily=bool(args.daily),
                    do_fundamentals=bool(args.fundamentals),
                    do_dividends=bool(args.dividends),
                    start_date=_parse_date(args.start_date),
                    end_date=_parse_date(args.end_date),
                    fundamentals_start_year=int(args.fundamentals_start_year),
                    resume=bool(args.resume),
                    fundamentals_resume_years_back=int(args.fundamentals_resume_years_back),
                    fundamentals_years_back=int(args.fundamentals_years_back),
                    dividends_fresh_days=int(args.dividends_fresh_days),
                    skip_if_complete=bool(args.skip_if_complete),
                    daily_fresh_days=int(args.daily_fresh_days),
                    fundamentals_recent_days=int(args.fundamentals_recent_days),
                    fundamentals_min_quarters=int(args.fundamentals_min_quarters),
                    force=bool(args.force),
                    bs=bs,
                )
                succeeded += 1
                total_inserted_daily += res.inserted_daily_bars
                total_inserted_fund += res.inserted_fundamentals
                total_inserted_div += res.inserted_dividends

                print(
                    f"[{i}/{len(codes)}] {code}: instrument_id={res.instrument_id} "
                    f"daily+{res.inserted_daily_bars} fund+{res.inserted_fundamentals} div+{res.inserted_dividends}"
                )
            except Exception as e:
                failed += 1
                print(f"[{i}/{len(codes)}] {code}: ERROR: {e}")
                if not args.continue_on_error:
                    raise

            if args.sleep_seconds and i < len(codes):
                sleep(float(args.sleep_seconds))

    batch = BatchIngestResult(
        total=len(codes),
        succeeded=succeeded,
        failed=failed,
        inserted_daily_bars=total_inserted_daily,
        inserted_fundamentals=total_inserted_fund,
        inserted_dividends=total_inserted_div,
    )
    print(
        "\n".join(
            [
                "---",
                f"total={batch.total}",
                f"succeeded={batch.succeeded}",
                f"failed={batch.failed}",
                f"inserted_daily_bars={batch.inserted_daily_bars}",
                f"inserted_fundamentals={batch.inserted_fundamentals}",
                f"inserted_dividends={batch.inserted_dividends}",
            ]
        )
    )


if __name__ == "__main__":
    main()
