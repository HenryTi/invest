from __future__ import annotations

import argparse
from pathlib import Path

from dotenv import load_dotenv


_BACKEND_DIR = Path(__file__).resolve().parents[1]
load_dotenv(dotenv_path=_BACKEND_DIR / ".env", override=False)


def _repo_root() -> Path:
    # backend/app -> backend -> repo_root
    return Path(__file__).resolve().parents[2]


def _to_cn_identifiers(code6: str) -> tuple[str, str, str] | None:
    """Return (exchange, symbol, ts_code) for a 6-digit CN code."""
    code6 = (code6 or "").strip()
    if len(code6) != 6 or not code6.isdigit():
        return None

    if code6.startswith(("6", "9")):
        return ("SSE", code6, f"{code6}.SH")
    if code6.startswith(("0", "3")):
        return ("SZSE", code6, f"{code6}.SZ")
    if code6.startswith(("8", "4")):
        return ("BSE", code6, f"{code6}.BJ")
    return None


def sync_cn_instruments(*, include_bj: bool = False, max_items: int = 0, prefer_file: bool = False) -> int:
    """Sync CN instruments list (basic reference data) into instruments table.

    This populates the DB so Data Explorer can show many markets/boards/stocks.
    """

    def _records_from_ts_codes(ts_codes: list[str]) -> list[dict]:
        out: list[dict] = []
        for ts in ts_codes:
            ts = (ts or "").strip()
            if not ts:
                continue
            parts = ts.split(".")
            if len(parts) != 2:
                continue
            symbol, suf = parts[0].strip(), parts[1].strip().upper()
            if len(symbol) != 6 or not symbol.isdigit():
                continue
            if suf == "SH":
                exchange = "SSE"
            elif suf == "SZ":
                exchange = "SZSE"
            elif suf == "BJ":
                exchange = "BSE"
            else:
                continue
            if exchange == "BSE" and not include_bj:
                continue
            out.append(
                {
                    "market": "CN",
                    "exchange": exchange,
                    "symbol": symbol,
                    "ts_code": f"{symbol}.{suf}",
                    "name": None,
                    "currency": "CNY",
                    "exchange_tz": "Asia/Shanghai",
                }
            )
            if max_items and len(out) >= int(max_items):
                break
        return out

    def _records_from_akshare() -> list[dict]:
        import time
        import akshare as ak

        last_err: Exception | None = None
        for attempt in range(1, 4):
            try:
                df = ak.stock_info_a_code_name()
                if df is None or df.empty:
                    return []

                code_col = "code" if "code" in df.columns else "证券代码" if "证券代码" in df.columns else None
                name_col = "name" if "name" in df.columns else "证券简称" if "证券简称" in df.columns else None
                if code_col is None:
                    raise RuntimeError(f"unexpected AkShare columns for instruments list: {list(df.columns)}")

                out: list[dict] = []
                for rec in df.to_dict(orient="records"):
                    code6 = str(rec.get(code_col, "")).strip()
                    ident = _to_cn_identifiers(code6)
                    if ident is None:
                        continue
                    exchange, symbol, ts_code = ident
                    if exchange == "BSE" and not include_bj:
                        continue

                    name = None
                    if name_col is not None:
                        raw_name = rec.get(name_col)
                        if raw_name is not None:
                            s = str(raw_name).strip()
                            if s:
                                name = s

                    out.append(
                        {
                            "market": "CN",
                            "exchange": exchange,
                            "symbol": symbol,
                            "ts_code": ts_code,
                            "name": name,
                            "currency": "CNY",
                            "exchange_tz": "Asia/Shanghai",
                        }
                    )

                    if max_items and len(out) >= int(max_items):
                        break

                return out
            except Exception as e:
                last_err = e
                # light backoff
                time.sleep(0.8 * attempt)

        raise last_err or RuntimeError("AkShare instruments fetch failed")

    records: list[dict]
    if not prefer_file:
        try:
            records = _records_from_akshare()
        except Exception:
            records = []
    else:
        records = []

    if not records:
        # Network to upstream data sources can be flaky; fall back to local repo file.
        path = _repo_root() / "scripts" / "ts_codes_cn.txt"
        if not path.exists():
            raise RuntimeError("no instruments loaded from AkShare and scripts/ts_codes_cn.txt not found")
        ts_codes: list[str] = []
        for line in path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            ts_codes.append(s)
        records = _records_from_ts_codes(ts_codes)

    from .db import session_scope
    from .models import Instrument
    from .services import ensure_schema

    if not records:
        return 0

    with session_scope() as session:
        ensure_schema(session)
        engine = session.get_bind()
        dialect = getattr(engine.dialect, "name", None)

        if dialect == "postgresql":
            from sqlalchemy.dialects.postgresql import insert as pg_insert
            from sqlalchemy import select, func

            pre = session.execute(
                select(func.count()).select_from(Instrument).where(Instrument.market == "CN")
            ).scalar_one()

            stmt = pg_insert(Instrument).values(records)
            stmt = stmt.on_conflict_do_update(
                index_elements=["market", "exchange", "symbol"],
                set_={
                    "ts_code": stmt.excluded.ts_code,
                    "name": stmt.excluded.name,
                    "currency": stmt.excluded.currency,
                    "exchange_tz": stmt.excluded.exchange_tz,
                },
            )
            result = session.execute(stmt)
            session.commit()

            post = session.execute(
                select(func.count()).select_from(Instrument).where(Instrument.market == "CN")
            ).scalar_one()

            # rowcount can be -1 for INSERT..ON CONFLICT in some drivers.
            if result.rowcount is not None and result.rowcount >= 0:
                return int(result.rowcount)
            return int(post) - int(pre)

        # Generic fallback: upsert row-by-row
        changed = 0
        for r in records:
            row = (
                session.query(Instrument)
                .filter(
                    Instrument.market == r["market"],
                    Instrument.exchange == r["exchange"],
                    Instrument.symbol == r["symbol"],
                )
                .one_or_none()
            )
            if row is None:
                row = Instrument(**r)
                session.add(row)
                changed += 1
            else:
                row.ts_code = r["ts_code"]
                row.name = r["name"]
                row.currency = r["currency"]
                row.exchange_tz = r["exchange_tz"]
                changed += 1

        session.commit()
        return changed


def main() -> None:
    parser = argparse.ArgumentParser(description="Sync CN instruments list into DB")
    parser.add_argument("--include-bj", action="store_true", help="Include Beijing exchange (BJ) codes")
    parser.add_argument("--max-items", type=int, default=0, help="Limit items for testing (0 = no limit)")
    parser.add_argument(
        "--prefer-file",
        action="store_true",
        help="Prefer local scripts/ts_codes_cn.txt instead of AkShare network fetch",
    )
    args = parser.parse_args()

    n = sync_cn_instruments(
        include_bj=bool(args.include_bj),
        max_items=int(args.max_items),
        prefer_file=bool(args.prefer_file),
    )
    print(f"synced_cn_instruments={n}")


if __name__ == "__main__":
    main()
