from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterable

from sqlalchemy import func, select

from .db import session_scope
from .ingest_cn import _baostock_session, ingest_cn
from .models import (
    CashDividend,
    DailyBarRaw,
    FundamentalsQuarterly,
    IngestionRun,
    IngestionRunItem,
    IngestionSetting,
    Instrument,
    TargetSetMember,
)


DEFAULT_SETTINGS: dict[str, str] = {
    # which universe to ingest
    "target_set": "hs300_zz500",
    # HH:MM in local server time
    "schedule_time": "18:30",
    # enabled/disabled
    "enabled": "false",
    # which datasets
    "do_daily": "true",
    "do_fundamentals": "true",
    "do_dividends": "true",
    # resume/force
    "mode": "resume",
}


_ALL_CN_CACHE: tuple[datetime, list[str]] | None = None
_ALL_CN_CACHE_TTL = timedelta(hours=24)

_COVERAGE_CACHE: dict[str, tuple[datetime, list["CoverageItem"]]] = {}
_COVERAGE_SUMMARY_CACHE: dict[str, tuple[datetime, list["CoverageSummaryRow"]]] = {}
_COVERAGE_CACHE_TTL = timedelta(seconds=15)

_TARGET_SET_SYNC_CACHE: dict[str, datetime] = {}
_TARGET_SET_SYNC_TTL = timedelta(minutes=30)


def _truthy(s: str | None, default: bool = False) -> bool:
    if s is None:
        return default
    return s.strip().lower() in {"1", "true", "yes", "y", "on"}


def get_setting(session, *, key: str, default: str | None = None) -> str | None:
    row = session.execute(select(IngestionSetting).where(IngestionSetting.key == key)).scalar_one_or_none()
    if row is None:
        return DEFAULT_SETTINGS.get(key, default)
    return row.value


def get_settings(session, *, keys: Iterable[str]) -> dict[str, str | None]:
    key_list = [k for k in (keys or []) if k]
    if not key_list:
        return {}

    rows = session.execute(
        select(IngestionSetting.key, IngestionSetting.value).where(IngestionSetting.key.in_(key_list))
    ).all()
    found: dict[str, str] = {str(k): str(v) for (k, v) in rows if k is not None}

    out: dict[str, str | None] = {}
    for k in key_list:
        if k in found:
            out[k] = found[k]
        else:
            out[k] = DEFAULT_SETTINGS.get(k)
    return out


def set_setting(session, *, key: str, value: str) -> None:
    row = session.execute(select(IngestionSetting).where(IngestionSetting.key == key)).scalar_one_or_none()
    if row is None:
        row = IngestionSetting(key=key, value=value)
    else:
        row.value = value
    session.add(row)
    session.commit()


def set_settings(session, *, values: dict[str, str]) -> None:
    if not values:
        return

    keys = [k for k in values.keys() if k]
    existing_rows = session.execute(select(IngestionSetting).where(IngestionSetting.key.in_(keys))).scalars().all()
    existing: dict[str, IngestionSetting] = {r.key: r for r in existing_rows if r is not None}

    for k, v in values.items():
        if not k:
            continue
        row = existing.get(k)
        if row is None:
            row = IngestionSetting(key=k, value=str(v))
        else:
            row.value = str(v)
        session.add(row)

    session.commit()


def _repo_root() -> Path:
    # backend/app -> backend -> repo_root
    return Path(__file__).resolve().parents[2]


def load_hs300_zz500_ts_codes() -> list[str]:
    path = _repo_root() / "scripts" / "ts_codes_cn.txt"
    if not path.exists():
        raise RuntimeError("scripts/ts_codes_cn.txt not found; run scripts/update_cn_constituents.py")

    codes: list[str] = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            codes.append(s)

    # dedupe preserving order
    seen: set[str] = set()
    out: list[str] = []
    for c in codes:
        if c not in seen:
            seen.add(c)
            out.append(c)
    return out


def fetch_all_cn_ts_codes() -> list[str]:
    """Fetch A-share codes via AkShare.

    Notes:
    - This is intended for internal use; availability/columns can change with AkShare.
    - For now, this returns SH/SZ only; BJ is excluded.
    """
    global _ALL_CN_CACHE

    now = datetime.utcnow()
    if _ALL_CN_CACHE is not None:
        cached_at, cached = _ALL_CN_CACHE
        if now - cached_at < _ALL_CN_CACHE_TTL:
            return list(cached)

    import akshare as ak

    df = ak.stock_info_a_code_name()
    if df is None or df.empty:
        return []

    code_col = "code" if "code" in df.columns else "证券代码" if "证券代码" in df.columns else None
    if code_col is None:
        return []

    out: list[str] = []
    for raw in df[code_col].astype(str).tolist():
        code = raw.strip()
        if len(code) != 6:
            continue
        if code.startswith(("6", "9")):
            out.append(f"{code}.SH")
        elif code.startswith(("0", "3")):
            out.append(f"{code}.SZ")
        else:
            # exclude BJ and other markets in MVP
            continue

    # dedupe
    seen: set[str] = set()
    deduped: list[str] = []
    for c in out:
        if c not in seen:
            seen.add(c)
            deduped.append(c)
    _ALL_CN_CACHE = (now, deduped)
    return list(deduped)


def ts_code_to_board(ts_code: str) -> str:
    parts = ts_code.split(".")
    code = parts[0] if parts else ts_code
    suffix = parts[1].upper() if len(parts) == 2 else ""

    if suffix == "BJ" or code.startswith("8"):
        return "BSE"
    if suffix == "SH":
        if code.startswith("688"):
            return "STAR"
        return "SH_MAIN"
    if suffix == "SZ":
        if code.startswith("300"):
            return "CHINEXT"
        return "SZ_MAIN"
    return "UNKNOWN"


def get_ts_codes_for_target_set(target_set: str) -> list[str]:
    target_set = (target_set or "").strip().lower()
    if target_set in {"hs300_zz500", "csi300_csi500", "csi300+500"}:
        return load_hs300_zz500_ts_codes()
    if target_set in {"all_cn", "all_a", "all_ashare"}:
        return fetch_all_cn_ts_codes()
    raise ValueError(f"unsupported target_set: {target_set}")


def ensure_target_set_members(session, *, target_set: str, ts_codes: Iterable[str]) -> int:
    """Upsert target-set membership into DB.

    This enables DB-side aggregation (e.g. stored SQL functions) without sending huge IN-lists
    over an SSH tunnel.
    """

    target_set = (target_set or "").strip()
    if not target_set:
        return 0

    now = datetime.utcnow()
    cached_at = _TARGET_SET_SYNC_CACHE.get(target_set)
    if cached_at is not None and now - cached_at < _TARGET_SET_SYNC_TTL:
        return 0

    codes = [c.strip() for c in (ts_codes or []) if c and c.strip()]
    if not codes:
        return 0

    # Fast-path: if the DB already has members for this target_set and the count matches,
    # don't re-upsert thousands of rows on every process restart.
    try:
        existing_count = session.execute(
            select(func.count()).select_from(TargetSetMember).where(TargetSetMember.target_set == target_set)
        ).scalar_one()
        if existing_count is not None and int(existing_count) == len(codes):
            _TARGET_SET_SYNC_CACHE[target_set] = now
            return 0
    except Exception:
        # If count fails, continue with normal sync.
        try:
            session.rollback()
        except Exception:
            pass

    engine = session.get_bind()
    dialect = getattr(engine.dialect, "name", None)

    if dialect == "postgresql":
        try:
            from sqlalchemy.dialects.postgresql import insert as pg_insert

            rows = [{"target_set": target_set, "ts_code": c} for c in codes]
            stmt = pg_insert(TargetSetMember).values(rows)
            stmt = stmt.on_conflict_do_nothing(index_elements=["target_set", "ts_code"])
            res = session.execute(stmt)
            session.commit()
            _TARGET_SET_SYNC_CACHE[target_set] = now
            return int(res.rowcount) if (res.rowcount is not None and res.rowcount >= 0) else 0
        except Exception:
            session.rollback()

    # Generic fallback: insert missing rows by checking existing set.
    existing = set(
        session.execute(
            select(TargetSetMember.ts_code).where(TargetSetMember.target_set == target_set)
        ).scalars().all()
    )
    inserted = 0
    for c in codes:
        if c in existing:
            continue
        session.add(TargetSetMember(target_set=target_set, ts_code=c))
        inserted += 1
    session.commit()
    _TARGET_SET_SYNC_CACHE[target_set] = now
    return inserted


@dataclass(frozen=True)
class CoverageItem:
    ts_code: str
    board: str
    instrument_id: int | None
    latest_daily: str | None
    latest_fundamentals: str | None
    latest_dividends: str | None


@dataclass(frozen=True)
class CoverageSummaryRow:
    board: str
    total: int
    has_daily: int
    has_fundamentals: int
    has_dividends: int


def compute_coverage(session, *, ts_codes: Iterable[str]) -> list[CoverageItem]:
    ts_list = list(ts_codes)
    if not ts_list:
        return []

    inst_rows = session.execute(
        select(Instrument.id, Instrument.ts_code).where(Instrument.ts_code.in_(ts_list))
    ).all()
    ts_to_id: dict[str, int] = {ts: int(iid) for (iid, ts) in inst_rows if ts is not None}
    ids = list(ts_to_id.values())

    daily_max: dict[int, str] = {}
    fund_max: dict[int, str] = {}
    div_max: dict[int, str] = {}

    if ids:
        for iid, d in session.execute(
            select(DailyBarRaw.instrument_id, func.max(DailyBarRaw.trade_date))
            .where(DailyBarRaw.instrument_id.in_(ids))
            .group_by(DailyBarRaw.instrument_id)
        ):
            daily_max[int(iid)] = d.isoformat() if d is not None else None

        for iid, d in session.execute(
            select(FundamentalsQuarterly.instrument_id, func.max(FundamentalsQuarterly.period_end))
            .where(FundamentalsQuarterly.instrument_id.in_(ids))
            .group_by(FundamentalsQuarterly.instrument_id)
        ):
            fund_max[int(iid)] = d.isoformat() if d is not None else None

        for iid, d in session.execute(
            select(CashDividend.instrument_id, func.max(CashDividend.ex_date))
            .where(CashDividend.instrument_id.in_(ids))
            .group_by(CashDividend.instrument_id)
        ):
            div_max[int(iid)] = d.isoformat() if d is not None else None

    out: list[CoverageItem] = []
    for ts in ts_list:
        iid = ts_to_id.get(ts)
        out.append(
            CoverageItem(
                ts_code=ts,
                board=ts_code_to_board(ts),
                instrument_id=iid,
                latest_daily=daily_max.get(iid) if iid is not None else None,
                latest_fundamentals=fund_max.get(iid) if iid is not None else None,
                latest_dividends=div_max.get(iid) if iid is not None else None,
            )
        )
    return out


def compute_coverage_cached(session, *, cache_key: str, ts_codes: Iterable[str]) -> list[CoverageItem]:
    now = datetime.utcnow()
    ck = (cache_key or "").strip().lower() or "default"

    cached = _COVERAGE_CACHE.get(ck)
    if cached is not None:
        cached_at, items = cached
        if now - cached_at < _COVERAGE_CACHE_TTL:
            return list(items)

    items = compute_coverage(session, ts_codes=ts_codes)
    _COVERAGE_CACHE[ck] = (now, list(items))
    return list(items)


def compute_coverage_summary(session, *, ts_codes: Iterable[str]) -> list[CoverageSummaryRow]:
    items = compute_coverage(session, ts_codes=ts_codes)
    agg: dict[str, CoverageSummaryRow] = {}

    for it in items:
        key = it.board or "UNKNOWN"
        cur = agg.get(key)
        if cur is None:
            cur = CoverageSummaryRow(board=key, total=0, has_daily=0, has_fundamentals=0, has_dividends=0)

        total = cur.total + 1
        has_daily = cur.has_daily + (1 if it.latest_daily else 0)
        has_fundamentals = cur.has_fundamentals + (1 if it.latest_fundamentals else 0)
        has_dividends = cur.has_dividends + (1 if it.latest_dividends else 0)
        agg[key] = CoverageSummaryRow(
            board=key,
            total=total,
            has_daily=has_daily,
            has_fundamentals=has_fundamentals,
            has_dividends=has_dividends,
        )

    return sorted(agg.values(), key=lambda r: r.board)


def compute_coverage_summary_cached(
    session,
    *,
    cache_key: str,
    ts_codes: Iterable[str],
) -> list[CoverageSummaryRow]:
    now = datetime.utcnow()
    ck = (cache_key or "").strip().lower() or "default"

    cached = _COVERAGE_SUMMARY_CACHE.get(ck)
    if cached is not None:
        cached_at, rows = cached
        if now - cached_at < _COVERAGE_CACHE_TTL:
            return list(rows)

    rows = compute_coverage_summary(session, ts_codes=ts_codes)
    _COVERAGE_SUMMARY_CACHE[ck] = (now, list(rows))
    return list(rows)


def create_ingestion_run(
    session,
    *,
    target_set: str,
    mode: str,
    total: int,
) -> IngestionRun:
    run = IngestionRun(
        created_at=datetime.utcnow(),
        target_set=target_set,
        mode=mode,
        total=int(total),
        succeeded=0,
        failed=0,
        inserted_daily_bars=0,
        inserted_fundamentals=0,
        inserted_dividends=0,
        done=False,
        error=None,
    )
    session.add(run)
    session.commit()
    return run


def mark_run_done(session, *, run_id: int, error: str | None = None) -> None:
    run = session.execute(select(IngestionRun).where(IngestionRun.id == run_id)).scalar_one()
    run.done = True
    run.error = error
    session.add(run)
    session.commit()


def has_running_job(session) -> bool:
    existing = session.execute(
        select(IngestionRun.id).where(IngestionRun.done.is_(False)).order_by(IngestionRun.created_at.desc()).limit(1)
    ).scalar_one_or_none()
    return existing is not None


def run_ingestion_job(
    *,
    run_id: int,
    ts_codes: list[str],
    do_daily: bool,
    do_fundamentals: bool,
    do_dividends: bool,
    mode: str,
) -> None:
    """Execute ingestion and update run tables.

    Intended to be called from a background task.
    """
    resume = mode.strip().lower() != "force"
    force = mode.strip().lower() == "force"

    try:
        with _baostock_session(enabled=bool(do_fundamentals)) as bs:
            for ts in ts_codes:
                try:
                    res = ingest_cn(
                        ts_code=ts,
                        do_daily=do_daily,
                        do_fundamentals=do_fundamentals,
                        do_dividends=do_dividends,
                        start_date=None,
                        end_date=None,
                        fundamentals_start_year=2000,
                        resume=resume,
                        force=force,
                        skip_if_complete=True,
                        bs=bs,
                    )
                    with session_scope() as session:
                        item = IngestionRunItem(
                            run_id=run_id,
                            ts_code=ts,
                            instrument_id=res.instrument_id,
                            ok=True,
                            error=None,
                            inserted_daily_bars=res.inserted_daily_bars,
                            inserted_fundamentals=res.inserted_fundamentals,
                            inserted_dividends=res.inserted_dividends,
                        )
                        session.add(item)

                        run = session.execute(
                            select(IngestionRun).where(IngestionRun.id == run_id)
                        ).scalar_one()
                        run.succeeded += 1
                        run.inserted_daily_bars += res.inserted_daily_bars
                        run.inserted_fundamentals += res.inserted_fundamentals
                        run.inserted_dividends += res.inserted_dividends
                        session.add(run)
                        session.commit()
                except Exception as e:
                    with session_scope() as session:
                        item = IngestionRunItem(
                            run_id=run_id,
                            ts_code=ts,
                            instrument_id=None,
                            ok=False,
                            error=str(e),
                            inserted_daily_bars=0,
                            inserted_fundamentals=0,
                            inserted_dividends=0,
                        )
                        session.add(item)
                        run = session.execute(
                            select(IngestionRun).where(IngestionRun.id == run_id)
                        ).scalar_one()
                        run.failed += 1
                        session.add(run)
                        session.commit()

        with session_scope() as session:
            mark_run_done(session, run_id=run_id, error=None)
    except Exception as e:
        with session_scope() as session:
            mark_run_done(session, run_id=run_id, error=str(e))
