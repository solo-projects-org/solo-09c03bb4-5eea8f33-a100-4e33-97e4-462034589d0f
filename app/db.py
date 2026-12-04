"""SQLite 连接与建表。

表结构说明
----------
records            按年导入的题录（论文号 / 作者号 / 机构原名，一行一个三元组）
aliases            机构原名 -> 归并机构（标准名）对照，原名唯一
versions           份额表的不可变版本（每次核算生成一个新版本）
share_entries      某版本下“论文-机构”的精确份额（分子/分母，分数已约分）
paper_basis_raws   某版本某论文的核算依据：逐作者列出机构原名及当时归到的机构
paper_basis_shares 某版本某论文的核算依据：逐作者 -> 归并去重机构的精确份额
meta               单行键值表，current_version 指向当前生效版本

依据表与 share_entries 同版本、同事务写入，一旦生成即冻结：
后续题录再导入、别名再更正都只影响新版本，历史依据不变。
"""
from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from fastapi import Request
from fastapi import HTTPException
import sqlite3

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS records (
    paper_id  TEXT NOT NULL,
    year      INTEGER NOT NULL,
    author_id TEXT NOT NULL,
    inst_raw  TEXT NOT NULL,
    PRIMARY KEY (paper_id, author_id, inst_raw)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS aliases (
    inst_raw TEXT PRIMARY KEY,
    inst_std TEXT NOT NULL
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS versions (
    version_id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL CHECK (kind IN ('full', 'incremental')),
    year       INTEGER,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    paper_count INTEGER NOT NULL,
    note       TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS share_entries (
    version_id INTEGER NOT NULL REFERENCES versions(version_id),
    paper_id   TEXT NOT NULL,
    inst_std   TEXT NOT NULL,
    year       INTEGER,
    numerator  INTEGER NOT NULL,
    denominator INTEGER NOT NULL,
    PRIMARY KEY (version_id, paper_id, inst_std)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_share_version_year_inst
    ON share_entries(version_id, year, inst_std);
CREATE INDEX IF NOT EXISTS idx_share_version_paper
    ON share_entries(version_id, paper_id);

-- 核算依据（1/2）：版本 × 论文 × 作者 × 机构原名 -> 当时归到的标准机构。
-- 归并结果在核算当时快照落库，查询不重读现行题录与别名。
CREATE TABLE IF NOT EXISTS paper_basis_raws (
    version_id    INTEGER NOT NULL REFERENCES versions(version_id),
    paper_id      TEXT NOT NULL,
    author_id     TEXT NOT NULL,
    inst_raw      TEXT NOT NULL,
    inst_std      TEXT NOT NULL,
    author_inst_count INTEGER NOT NULL,
    PRIMARY KEY (version_id, paper_id, author_id, inst_raw)
) WITHOUT ROWID;

-- 核算依据（2/2）：版本 × 论文 × 作者 × 去重后机构的精确份额，
-- 即 1 / (作者数 × 该作者去重机构数)，按机构加总应与 share_entries 一致。
CREATE TABLE IF NOT EXISTS paper_basis_shares (
    version_id    INTEGER NOT NULL REFERENCES versions(version_id),
    paper_id      TEXT NOT NULL,
    author_id     TEXT NOT NULL,
    inst_std      TEXT NOT NULL,
    numerator     INTEGER NOT NULL,
    denominator   INTEGER NOT NULL,
    PRIMARY KEY (version_id, paper_id, author_id, inst_std)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
) WITHOUT ROWID;
"""


def db_path() -> Path:
    return Path(os.environ.get("APP_DB_PATH", "/data/accounting.db"))


def connect(database: str | Path | None = None) -> sqlite3.Connection:
    path = str(database if database is not None else db_path())
    parent = Path(path).parent
    parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db(database: str | Path | None = None) -> None:
    conn = connect(database)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise


def get_conn(request: Request) -> Iterator[sqlite3.Connection]:
    """FastAPI 依赖：每请求一个连接。"""
    conn = connect(request.app.state.db_path)
    try:
        yield conn
    finally:
        conn.close()


def current_version_id(conn: sqlite3.Connection) -> int | None:
    row = conn.execute(
        "SELECT value FROM meta WHERE key='current_version'"
    ).fetchone()
    return int(row["value"]) if row else None


def require_current_version(conn: sqlite3.Connection) -> int:
    vid = current_version_id(conn)
    if vid is None:
        raise HTTPException(
            status_code=409,
            detail="尚未生成任何份额版本，请先调用 /admin/recompute 全量核算",
        )
    return vid
