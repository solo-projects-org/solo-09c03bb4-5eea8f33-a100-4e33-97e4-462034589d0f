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

核算依据（basis）
-----------------
每次全量/增量核算都会把“当时是怎么分的”逐作者快照落库：
- 每个机构原名当时归到了哪个标准机构（paper_basis_raws）；
- 归并去重后作者对每个机构的精确份额（paper_basis_shares）。
依据与份额同版本、同事务写入，之后不再随题录/别名变化而改变。
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from fractions import Fraction
import sqlite3
from typing import Iterable


@dataclass
class PaperComputation:
    """单篇论文一次核算的完整结果与依据明细。"""

    paper_id: str
    authors: list[str]                                  # 去重后有序作者号
    author_insts: dict[str, list[str]]                  # 作者 -> 去重后标准机构
    author_raws: list[tuple[str, str, str]]             # (作者, 机构原名, 当时归到的标准名)
    shares: dict[tuple[str, str], Fraction]             # (作者, 标准机构) -> 精确份额
    totals: dict[str, Fraction] = field(default_factory=dict)  # 论文按机构汇总份额


def load_alias_map(conn: sqlite3.Connection) -> dict[str, str]:
    return {
        row["inst_raw"]: row["inst_std"]
        for row in conn.execute("SELECT inst_raw, inst_std FROM aliases")
    }


def _canonical(raw: str, alias_map: dict[str, str]) -> str:
    return alias_map.get(raw, raw)


def compute_paper(
    paper_id: str,
    triples: Iterable[tuple[str, str]],
    alias_map: dict[str, str],
) -> PaperComputation:
    """计算单篇论文份额，并保留逐作者的核算依据明细。"""
    author_raws: dict[str, set[str]] = defaultdict(set)
    author_insts: dict[str, set[str]] = defaultdict(set)
    raw_canonical: dict[str, str] = {}
    for author_id, inst_raw in triples:
        std = _canonical(inst_raw, alias_map)
        author_raws[author_id].add(inst_raw)
        author_insts[author_id].add(std)
        raw_canonical[inst_raw] = std

    if not author_insts:
        return PaperComputation(paper_id, [], {}, [], {}, {})

    authors = sorted(author_insts)
    per_author = Fraction(1, len(authors))  # 每位作者所得
    totals: dict[str, Fraction] = defaultdict(Fraction)
    shares: dict[tuple[str, str], Fraction] = {}
    dedup_insts: dict[str, list[str]] = {}
    raw_rows: list[tuple[str, str, str]] = []

    for author_id in authors:
        insts = sorted(author_insts[author_id])
        dedup_insts[author_id] = insts
        per_inst = per_author / len(insts)
        for inst in insts:
            shares[(author_id, inst)] = per_inst
            totals[inst] += per_inst
        for raw in sorted(author_raws[author_id]):
            raw_rows.append((author_id, raw, raw_canonical[raw]))

    return PaperComputation(
        paper_id=paper_id,
        authors=authors,
        author_insts=dedup_insts,
        author_raws=raw_rows,
        shares=shares,
        totals=dict(totals),
    )


def calculate_paper(
    paper_id: str,
    triples: Iterable[tuple[str, str]],
    alias_map: dict[str, str],
) -> dict[str, Fraction]:
    """计算单篇论文各归并机构的份额（保留旧接口，内部走 compute_paper）。

    triples: (author_id, inst_raw) 可重复（题录允许同一作者机构出现多行，
             由主键去重；同一机构原名重复也不影响结果）。
    """
    return compute_paper(paper_id, triples, alias_map).totals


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
    computations: dict[str, PaperComputation],
    paper_years: dict[str, int],
) -> int:
    """写入一个不可变版本（份额 + 核算依据）并返回 version_id。

    份额表与两张依据表在同一事务内写入；任一写入失败由调用方整体回滚，
    别名更正与年报发布都不会生效。调用方负责事务。
    """
    cur = conn.execute(
        "INSERT INTO versions(kind, year, created_at, paper_count, note) "
        "VALUES (?, NULL, datetime('now'), ?, ?)",
        (kind, len(computations), note),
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
            for paper_id, comp in computations.items()
            for inst, frac in sorted(comp.totals.items())
        ],
    )
    write_paper_basis(conn, version_id, computations)
    return version_id


def write_paper_basis(
    conn: sqlite3.Connection,
    version_id: int,
    computations: dict[str, PaperComputation],
) -> None:
    """把一批论文本次核算的依据写入指定版本（调用方负责事务）。"""
    raw_rows: list[tuple] = []
    share_rows: list[tuple] = []
    for paper_id, comp in computations.items():
        for author_id, raw, std in comp.author_raws:
            raw_rows.append(
                (
                    version_id,
                    paper_id,
                    author_id,
                    raw,
                    std,
                    len(comp.author_insts[author_id]),
                )
            )
        for (author_id, std), frac in comp.shares.items():
            share_rows.append(
                (
                    version_id,
                    paper_id,
                    author_id,
                    std,
                    frac.numerator,
                    frac.denominator,
                )
            )
    conn.executemany(
        "INSERT INTO paper_basis_raws(version_id, paper_id, author_id, inst_raw, "
        "inst_std, author_inst_count) VALUES (?, ?, ?, ?, ?, ?)",
        raw_rows,
    )
    conn.executemany(
        "INSERT INTO paper_basis_shares(version_id, paper_id, author_id, inst_std, "
        "numerator, denominator) VALUES (?, ?, ?, ?, ?, ?)",
        share_rows,
    )


def carry_paper_basis(
    conn: sqlite3.Connection,
    old_version_id: int,
    new_version_id: int,
    paper_ids: Iterable[str],
) -> int:
    """增量版本沿用上一版的依据（未重算论文），原样复制到新版本。

    只按论文号点查复制，不重读现行题录与别名，也不扫描整版。
    返回复制的依据份额条目数（供响应与测试核对）。调用方负责事务。
    """
    ids = list(paper_ids)
    if not ids:
        return 0
    placeholders = ",".join("?" * len(ids))
    conn.execute(
        f"INSERT INTO paper_basis_raws(version_id, paper_id, author_id, inst_raw, "
        f"inst_std, author_inst_count) "
        f"SELECT ?, paper_id, author_id, inst_raw, inst_std, author_inst_count "
        f"FROM paper_basis_raws WHERE version_id=? AND paper_id IN ({placeholders})",
        [new_version_id, old_version_id, *ids],
    )
    cur = conn.execute(
        f"INSERT INTO paper_basis_shares(version_id, paper_id, author_id, inst_std, "
        f"numerator, denominator) "
        f"SELECT ?, paper_id, author_id, inst_std, numerator, denominator "
        f"FROM paper_basis_shares WHERE version_id=? AND paper_id IN ({placeholders})",
        [new_version_id, old_version_id, *ids],
    )
    return int(cur.rowcount)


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
    computations = {
        paper_id: compute_paper(paper_id, triples, alias_map)
        for paper_id, triples in papers.items()
    }
    old = conn.execute(
        "SELECT value FROM meta WHERE key='current_version'"
    ).fetchone()
    old_id = int(old["value"]) if old else None
    new_id = create_version(conn, "full", note, computations, paper_years)
    publish_version(conn, new_id)
    entry_count = sum(len(c.totals) for c in computations.values())
    return new_id, entry_count
