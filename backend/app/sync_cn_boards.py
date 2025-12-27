from __future__ import annotations

import argparse
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv


_BACKEND_DIR = Path(__file__).resolve().parents[1]
load_dotenv(dotenv_path=_BACKEND_DIR / ".env", override=False)


def _pick_col(df, candidates: list[str]) -> str | None:
    for c in candidates:
        if c in df.columns:
            return c
    return None


def sync_cn_boards(*, board_type: str = "industry", source: str = "akshare_em") -> int:
    """Sync CN boards list into DB.

    Notes:
    - This persists the *board dimension* only (name/code/type).
    - "board_type" here refers to industry/concept/area boards from Eastmoney via AkShare.
    """

    board_type = (board_type or "").strip().lower() or "industry"
    if board_type not in {"industry", "concept", "area"}:
        raise ValueError("board_type must be one of: industry, concept, area")

    import akshare as ak

    if board_type == "industry":
        df = ak.stock_board_industry_name_em()
    elif board_type == "concept":
        df = ak.stock_board_concept_name_em()
    else:
        # AkShare does not consistently expose an 'area' board list API across versions.
        # Keep this as best-effort by reusing concept list unless you want a strict failure.
        df = ak.stock_board_concept_name_em()

    if df is None or df.empty:
        return 0

    name_col = _pick_col(df, ["板块名称", "名称", "板块", "行业名称", "概念名称"])
    code_col = _pick_col(df, ["板块代码", "代码", "板块编号", "行业代码", "概念代码"])

    if name_col is None:
        raise RuntimeError(f"unexpected AkShare columns for board list: {list(df.columns)}")

    from .db import session_scope
    from .models import CnBoard
    from .services import ensure_schema

    now = datetime.utcnow()
    records: list[dict] = []

    for rec in df.to_dict(orient="records"):
        raw_name = rec.get(name_col)
        if raw_name is None:
            continue
        name = str(raw_name).strip()
        if not name:
            continue

        code = None
        if code_col is not None:
            raw_code = rec.get(code_col)
            if raw_code is not None:
                s = str(raw_code).strip()
                if s:
                    code = s

        records.append(
            {
                "market": "CN",
                "board_type": board_type,
                "name": name,
                "code": code,
                "source": source,
                "updated_at": now,
                "active": True,
            }
        )

    if not records:
        return 0

    with session_scope() as session:
        ensure_schema(session)
        engine = session.get_bind()
        dialect = getattr(engine.dialect, "name", None)

        if dialect == "postgresql":
            from sqlalchemy.dialects.postgresql import insert as pg_insert

            stmt = pg_insert(CnBoard).values(records)
            stmt = stmt.on_conflict_do_update(
                constraint="ux_cn_boards_market_type_name",
                set_={
                    "code": stmt.excluded.code,
                    "source": stmt.excluded.source,
                    "updated_at": stmt.excluded.updated_at,
                    "active": stmt.excluded.active,
                },
            )
            result = session.execute(stmt)
            session.commit()
            return int(result.rowcount) if (result.rowcount is not None and result.rowcount >= 0) else 0

        # Generic fallback: upsert row-by-row
        inserted_or_updated = 0
        for r in records:
            row = (
                session.query(CnBoard)
                .filter(
                    CnBoard.market == r["market"],
                    CnBoard.board_type == r["board_type"],
                    CnBoard.name == r["name"],
                )
                .one_or_none()
            )
            if row is None:
                row = CnBoard(**r)
                session.add(row)
            else:
                row.code = r["code"]
                row.source = r["source"]
                row.updated_at = r["updated_at"]
                row.active = True
            inserted_or_updated += 1

        session.commit()
        return inserted_or_updated


def main() -> None:
    parser = argparse.ArgumentParser(description="Sync CN boards (AkShare/Eastmoney) into DB")
    parser.add_argument("--board-type", default="industry", help="industry|concept|area")
    args = parser.parse_args()

    n = sync_cn_boards(board_type=str(args.board_type))
    print(f"synced_cn_boards={n}")


if __name__ == "__main__":
    main()
