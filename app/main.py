"""FastAPI 入口：题录/别名导入、批量更正、年报查询。"""
from __future__ import annotations

import os
from decimal import Decimal, localcontext
from fractions import Fraction
from pathlib import Path

from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException
import sqlite3

from . import accounting
from .db import current_version_id, get_conn, init_db, require_current_version
from .models import (
    AliasIn,
    BatchCorrectRequest,
    BatchCorrectResponse,
    ImportAliasesRequest,
    ImportAliasesResponse,
    ImportRecordsRequest,
    ImportRecordsResponse,
    InstitutionShare,
    PaperShare,
    PaperSharesResponse,
    RecomputeResponse,
    ReportResponse,
    VersionOut,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    default_path = Path(__file__).resolve().parent.parent / ".data" / "accounting.db"
    app.state.db_path = os.environ.get("APP_DB_PATH", str(default_path))
    init_db(app.state.db_path)
    yield


app = FastAPI(
    title="机构论文份额核算 API",
    version="1.0.0",
    lifespan=lifespan,
    description=(
        "每篇论文计 1 份：作者间均分，作者所得再均分给归并去重后的机构；"
        "份额以分数精确存储。批量别名更正采用事务 + 版本化整表换新，"
        "重算期间旧版本仍可查，成功后原子切换。"
    ),
)


def _frac_to_decimal(frac: Fraction) -> str:
    """仅供展示的近似小数（精确值以分子/分母为准），保留 18 位。"""
    with localcontext() as ctx:
        ctx.prec = 40
        value = Decimal(frac.numerator) / Decimal(frac.denominator)
    return str(value.quantize(Decimal("0.000000000000000001")))


def _frac_str(frac: Fraction) -> str:
    return str(frac.numerator) if frac.denominator == 1 else f"{frac.numerator}/{frac.denominator}"


# ---------------------------------------------------------------- 导入

@app.post("/imports/records", response_model=ImportRecordsResponse, tags=["导入"])
def import_records(
    body: ImportRecordsRequest,
    conn: sqlite3.Connection = Depends(get_conn),
) -> ImportRecordsResponse:
    """按年导入题录。重复三元组（论文号, 作者号, 机构原名）跳过。"""
    inserted = 0
    for rec in body.records:
        cur = conn.execute(
            "INSERT OR IGNORE INTO records(paper_id, year, author_id, inst_raw) "
            "VALUES (?, ?, ?, ?)",
            (rec.paper_id, body.year, rec.author_id, rec.inst_raw),
        )
        inserted += cur.rowcount
    conn.commit()
    return ImportRecordsResponse(
        year=body.year,
        received=len(body.records),
        inserted=inserted,
        skipped_duplicates=len(body.records) - inserted,
    )


@app.post("/imports/aliases", response_model=ImportAliasesResponse, tags=["导入"])
def import_aliases(
    body: ImportAliasesRequest,
    conn: sqlite3.Connection = Depends(get_conn),
) -> ImportAliasesResponse:
    """导入/覆盖别名对照（原名唯一，重复原名以最后一次为准）。"""
    latest: dict[str, str] = {}
    for item in body.aliases:
        latest[item.inst_raw] = item.inst_std
    conn.executemany(
        "INSERT INTO aliases(inst_raw, inst_std) VALUES(?, ?) "
        "ON CONFLICT(inst_raw) DO UPDATE SET inst_std=excluded.inst_std",
        list(latest.items()),
    )
    conn.commit()
    return ImportAliasesResponse(received=len(body.aliases), upserted=len(latest))


# ---------------------------------------------------------------- 核算 / 更正

@app.post("/admin/recompute", response_model=RecomputeResponse, tags=["核算"])
def recompute(
    note: str = "full recompute",
    conn: sqlite3.Connection = Depends(get_conn),
) -> RecomputeResponse:
    """全量重算：重读全部题录与别名，生成新版本并整表换新。"""
    old_id = current_version_id(conn)
    try:
        new_id, entry_count = accounting.full_recompute(conn, note=note)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return RecomputeResponse(
        status="ok",
        old_version_id=old_id,
        new_version_id=new_id,
        paper_count=conn.execute(
            "SELECT paper_count FROM versions WHERE version_id=?", (new_id,)
        ).fetchone()["paper_count"],
        share_entry_count=entry_count,
    )


@app.post("/aliases/batch-correct", response_model=BatchCorrectResponse, tags=["核算"])
def batch_correct_aliases(
    body: BatchCorrectRequest,
    conn: sqlite3.Connection = Depends(get_conn),
) -> BatchCorrectResponse:
    """成批更正别名并增量重算。

    - 批内同一原名指向不同标准名 -> 400 整批退回，库内无任何改动；
    - 只回查“用过变动别名”的论文，仅重算这些论文上的所有机构；
    - 新版本 = 旧版本未受影响条目 + 受影响论文的新条目，事务提交后整表换新；
    - 提交前查询仍读到旧版本（重算时仍能查旧数）。
    """
    # 1) 批内冲突检查（先于任何写操作）
    seen: dict[str, str] = {}
    for item in body.aliases:
        if item.inst_raw in seen and seen[item.inst_raw] != item.inst_std:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"批次内别名 '{item.inst_raw}' 同时指向 "
                    f"'{seen[item.inst_raw]}' 和 '{item.inst_std}'，整批退回"
                ),
            )
        seen.setdefault(item.inst_raw, item.inst_std)

    old_vid = require_current_version(conn)

    try:
        # 2) 找出真正发生变动的别名（与库内现行对照不同者）
        db_rows = conn.execute("SELECT inst_raw, inst_std FROM aliases").fetchall()
        current = {r["inst_raw"]: r["inst_std"] for r in db_rows}
        changed = [
            AliasIn(inst_raw=raw, inst_std=std)
            for raw, std in seen.items()
            if current.get(raw) != std
        ]

        if not changed:
            conn.rollback()
            return BatchCorrectResponse(
                status="no_changes",
                old_version_id=old_vid,
                new_version_id=old_vid,
                changed_aliases=[],
                affected_papers=[],
                recalculated_paper_count=0,
                share_entries_rewritten=0,
            )

        changed_raws = [c.inst_raw for c in changed]
        placeholders = ",".join("?" * len(changed_raws))

        # 3) 只回查用过变动别名的论文
        affected = [
            r["paper_id"]
            for r in conn.execute(
                f"SELECT DISTINCT paper_id FROM records "
                f"WHERE inst_raw IN ({placeholders}) ORDER BY paper_id",
                changed_raws,
            )
        ]
        if not affected:
            # 别名有变化但没有任何题录用过：仅更新对照表，不产出版本
            conn.executemany(
                "INSERT INTO aliases(inst_raw, inst_std) VALUES(?, ?) "
                "ON CONFLICT(inst_raw) DO UPDATE SET inst_std=excluded.inst_std",
                [(c.inst_raw, c.inst_std) for c in changed],
            )
            conn.commit()
            return BatchCorrectResponse(
                status="aliases_updated_no_paper_affected",
                old_version_id=old_vid,
                new_version_id=old_vid,
                changed_aliases=changed,
                affected_papers=[],
                recalculated_paper_count=0,
                share_entries_rewritten=0,
            )

        # 4) 取旧版本中受影响论文的年份（新版本条目沿用，避免查年报重读题录）
        year_rows = conn.execute(
            f"SELECT DISTINCT paper_id, year FROM share_entries "
            f"WHERE version_id=? AND paper_id IN ({placeholders})",
            [old_vid, *affected],
        ).fetchall()
        paper_year = {r["paper_id"]: r["year"] for r in year_rows}

        # 5) 应用别名更正（此刻尚未 commit，外部读者仍看旧版本/旧别名）
        conn.executemany(
            "INSERT INTO aliases(inst_raw, inst_std) VALUES(?, ?) "
            "ON CONFLICT(inst_raw) DO UPDATE SET inst_std=excluded.inst_std",
            [(c.inst_raw, c.inst_std) for c in changed],
        )

        # 6) 只重算受影响论文上的所有机构
        alias_map = accounting.load_alias_map(conn)
        triples = accounting.load_paper_triples(conn, affected)
        new_entries: dict[str, dict[str, Fraction]] = {}
        for paper_id in affected:
            new_entries[paper_id] = accounting.calculate_paper(
                paper_id, triples.get(paper_id, []), alias_map
            )

        # 7) 组装新版本：未受影响旧条目原样复制 + 受影响论文新条目
        cur = conn.execute(
            "INSERT INTO versions(kind, year, created_at, paper_count, note) "
            "VALUES ('incremental', NULL, datetime('now'), ?, ?)",
            (
                conn.execute(
                    "SELECT paper_count FROM versions WHERE version_id=?",
                    (old_vid,),
                ).fetchone()["paper_count"],
                body.note or f"batch correct: {', '.join(changed_raws)}",
            ),
        )
        new_vid = int(cur.lastrowid)

        conn.execute(
            f"INSERT INTO share_entries(version_id, paper_id, inst_std, year, "
            f"numerator, denominator) "
            f"SELECT ?, paper_id, inst_std, year, numerator, denominator "
            f"FROM share_entries WHERE version_id=? "
            f"AND paper_id NOT IN ({placeholders})",
            [new_vid, old_vid, *affected],
        )
        conn.executemany(
            "INSERT INTO share_entries(version_id, paper_id, inst_std, year, "
            "numerator, denominator) VALUES (?, ?, ?, ?, ?, ?)",
            [
                (
                    new_vid,
                    paper_id,
                    inst,
                    paper_year.get(paper_id),
                    frac.numerator,
                    frac.denominator,
                )
                for paper_id, inst_map in new_entries.items()
                for inst, frac in sorted(inst_map.items())
            ],
        )
        rewritten = sum(len(m) for m in new_entries.values())

        # 8) 原子切换：同一事务内更新 current_version
        accounting.publish_version(conn, new_vid)
        conn.commit()
    except Exception:
        conn.rollback()
        raise

    return BatchCorrectResponse(
        status="ok",
        old_version_id=old_vid,
        new_version_id=new_vid,
        changed_aliases=changed,
        affected_papers=affected,
        recalculated_paper_count=len(affected),
        share_entries_rewritten=rewritten,
    )


# ---------------------------------------------------------------- 查询

def _load_version(conn: sqlite3.Connection, version_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM versions WHERE version_id=?", (version_id,)
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"版本 {version_id} 不存在")
    return row


def _report(conn: sqlite3.Connection, version_id: int, year: int) -> ReportResponse:
    version = _load_version(conn, version_id)

    totals: dict[str, Fraction] = {}
    rows = conn.execute(
        "SELECT inst_std, numerator, denominator FROM share_entries "
        "WHERE version_id=? AND year=?",
        (version_id, year),
    ).fetchall()
    for r in rows:
        frac = Fraction(r["numerator"], r["denominator"])
        totals[r["inst_std"]] = totals.get(r["inst_std"], Fraction(0)) + frac

    total_papers = conn.execute(
        "SELECT COUNT(DISTINCT paper_id) AS c FROM share_entries "
        "WHERE version_id=? AND year=?",
        (version_id, year),
    ).fetchone()["c"]

    institutions = [
        InstitutionShare(
            inst_std=inst,
            numerator=frac.numerator,
            denominator=frac.denominator,
            share=_frac_str(frac),
            decimal=_frac_to_decimal(frac),
        )
        for inst, frac in sorted(totals.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    return ReportResponse(
        year=year,
        version_id=version_id,
        kind=version["kind"],
        created_at=version["created_at"],
        total_papers=float(total_papers),
        institutions=institutions,
    )


@app.get("/reports/year/{year}", response_model=ReportResponse, tags=["查询"])
def report_current(
    year: int, conn: sqlite3.Connection = Depends(get_conn)
) -> ReportResponse:
    """查当前生效版本的年报（只读份额表，不重读题录）。"""
    vid = require_current_version(conn)
    return _report(conn, vid, year)


@app.get(
    "/versions/{version_id}/reports/year/{year}",
    response_model=ReportResponse,
    tags=["查询"],
)
def report_version(
    version_id: int, year: int, conn: sqlite3.Connection = Depends(get_conn)
) -> ReportResponse:
    """查任意历史版本的年报（重算期间旧版本依旧可查）。"""
    return _report(conn, version_id, year)


@app.get("/papers/{paper_id}", response_model=PaperSharesResponse, tags=["查询"])
def paper_shares(
    paper_id: str, conn: sqlite3.Connection = Depends(get_conn)
) -> PaperSharesResponse:
    """查当前版本下单篇论文各机构的精确份额（用于核对）。"""
    vid = require_current_version(conn)
    rows = conn.execute(
        "SELECT * FROM share_entries WHERE version_id=? AND paper_id=? "
        "ORDER BY inst_std",
        (vid, paper_id),
    ).fetchall()
    if not rows:
        raise HTTPException(status_code=404, detail=f"论文 {paper_id} 在当前版本中无份额")
    return PaperSharesResponse(
        version_id=vid,
        year=rows[0]["year"],
        paper_id=paper_id,
        entries=[
            PaperShare(
                paper_id=paper_id,
                inst_std=r["inst_std"],
                numerator=r["numerator"],
                denominator=r["denominator"],
                share=_frac_str(Fraction(r["numerator"], r["denominator"])),
                decimal=_frac_to_decimal(Fraction(r["numerator"], r["denominator"])),
            )
            for r in rows
        ],
    )


@app.get("/versions", response_model=list[VersionOut], tags=["查询"])
def list_versions(conn: sqlite3.Connection = Depends(get_conn)) -> list[VersionOut]:
    cur_vid = current_version_id(conn)
    rows = conn.execute("SELECT * FROM versions ORDER BY version_id").fetchall()
    return [
        VersionOut(
            version_id=r["version_id"],
            kind=r["kind"],
            year=r["year"],
            created_at=r["created_at"],
            paper_count=r["paper_count"],
            note=r["note"],
            is_current=(r["version_id"] == cur_vid),
        )
        for r in rows
    ]


@app.get("/health", tags=["运维"])
def health(conn: sqlite3.Connection = Depends(get_conn)) -> dict:
    vid = current_version_id(conn)
    return {"status": "ok", "current_version_id": vid}
