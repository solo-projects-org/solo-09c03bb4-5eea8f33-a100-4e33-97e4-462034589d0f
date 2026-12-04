"""份额核算核心逻辑（全部用 Fraction 精确分数，不引入浮点误差）。

规则
----
1. 每篇论文总量记为 1。
2. 在该论文的不同作者之间均分：每位作者得 1 / 作者数。
3. 每位作者所得再均分给其“归并去重后”的机构集合：
   - 机构原名按 aliases 对照归并到标准名；
   - 同一作者列出的多个原名若归并到同一标准名，只计一次（去重）；
   - 无对照时标准名就用原名。
   因此作者 A 对机构 I 贡献 1 / (作者数 * A 的去重机构数)。
4. 论文内按机构汇总，得到该论文各机构的精确份额（分数已约分）。
"""
from __future__ import annotations

from collections import defaultdict
from fractions import Fraction
import sqlite3
from typing import Iterable


def load_alias_map(conn: sqlite3.Connection) -> dict[str, str]:
    return {
        row["inst_raw"]: row["inst_std"]
        for row in conn.execute("SELECT inst_raw, inst_std FROM aliases")
    }


def _canonical(raw: str, alias_map: dict[str, str]) -> str:
    return alias_map.get(raw, raw)


def calculate_paper(
    paper_id: str,
    triples: Iterable[tuple[str, str]],
    alias_map: dict[str, str],
) -> dict[str, Fraction]:
    """计算单篇论文各归并机构的份额。

    triples: (author_id, inst_raw) 可重复（题录允许同一作者机构出现多行，
             由主键去重；同一机构原名重复也不影响结果）。
    """
    # author_id -> 去重后的标准机构集合
    author_insts: dict[str, set[str]] = defaultdict(set)
    for author_id, inst_raw in triples:
        author_insts[author_id].add(_canonical(inst_raw, alias_map))

    if not author_insts:
        return {}

    authors = list(author_insts.keys())
    per_author = Fraction(1, len(authors))  # 每位作者所得
    totals: dict[str, Fraction] = defaultdict(Fraction)
    for author_id in authors:
        insts = author_insts[author_id]
        per_inst = per_author / len(insts)
        for inst in insts:
            totals[inst] += per_inst
    return dict(totals)


def load_paper_triples(
    conn: sqlite3.Connection, paper_ids: Iterable[str] | None = None
) -> dict[str, list[tuple[str, str]]]:
    """读取题录，组织成 paper_id -> [(author_id, inst_raw), ...]。"""
    if paper_ids is None:
        rows = conn.execute(
            "SELECT paper_id, author_id, inst_raw FROM records "
            "ORDER BY paper_id, author_id, inst_raw"
        )
    else:
        ids = list(paper_ids)
        if not ids:
            return {}
        placeholders = ",".join("?" * len(ids))
        rows = conn.execute(
            f"SELECT paper_id, author_id, inst_raw FROM records "
            f"WHERE paper_id IN ({placeholders})",
            ids,
        )
    papers: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for row in rows:
        papers[row["paper_id"]].append((row["author_id"], row["inst_raw"]))
    return dict(papers)


def load_paper_years(conn: sqlite3.Connection) -> dict[str, int]:
    """题录中论文号 -> 年份（一篇只按一个年份导入）。"""
    return {
        row["paper_id"]: row["year"]
        for row in conn.execute(
            "SELECT paper_id, MIN(year) AS year FROM records GROUP BY paper_id"
        )
    }


def create_version(
    conn: sqlite3.Connection,
    kind: str,
    note: str,
    entries: dict[str, dict[str, Fraction]],
    paper_years: dict[str, int],
) -> int:
    """写入一个不可变版本并返回 version_id。调用方负责事务。"""
    cur = conn.execute(
        "INSERT INTO versions(kind, year, created_at, paper_count, note) "
        "VALUES (?, NULL, datetime('now'), ?, ?)",
        (kind, len(entries), note),
    )
    version_id = int(cur.lastrowid)
    conn.executemany(
        "INSERT INTO share_entries(version_id, paper_id, inst_std, year, "
        "numerator, denominator) VALUES (?, ?, ?, ?, ?, ?)",
        [
            (
                version_id,
                paper_id,
                inst,
                paper_years.get(paper_id),
                frac.numerator,
                frac.denominator,
            )
            for paper_id, inst_map in entries.items()
            for inst, frac in sorted(inst_map.items())
        ],
    )
    return version_id


def publish_version(conn: sqlite3.Connection, version_id: int) -> None:
    """把 current_version 指向新版本（与版本写入在同一事务内）。"""
    conn.execute(
        "INSERT INTO meta(key, value) VALUES('current_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (str(version_id),),
    )


def full_recompute(
    conn: sqlite3.Connection, note: str = "full recompute"
) -> tuple[int, int]:
    """全量重算并整表换新。返回 (新版本号, 份额条目数)。调用方负责事务。"""
    alias_map = load_alias_map(conn)
    papers = load_paper_triples(conn)
    paper_years = load_paper_years(conn)
    entries = {
        paper_id: calculate_paper(paper_id, triples, alias_map)
        for paper_id, triples in papers.items()
    }
    old = conn.execute(
        "SELECT value FROM meta WHERE key='current_version'"
    ).fetchone()
    old_id = int(old["value"]) if old else None
    new_id = create_version(conn, "full", note, entries, paper_years)
    publish_version(conn, new_id)
    entry_count = sum(len(m) for m in entries.values())
    return new_id, entry_count
