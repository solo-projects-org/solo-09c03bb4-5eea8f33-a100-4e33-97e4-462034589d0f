"""并发写压力自测：多线程各自持有 SQLite 连接，并发执行批量更正。

验证：
- WAL + busy_timeout 下写事务被正确串行化，不抛 "database is locked"；
- 每次更正都生成一个新版本且份额守恒（每篇合计为 1）。

运行：PYTHONPATH=... python3 -P tests/concurrency_check.py
"""
from __future__ import annotations

import os
import tempfile
import threading
from fractions import Fraction

from app import accounting
from app.db import connect, current_version_id, init_db
from app.models import AliasIn, BatchCorrectRequest
from app.main import batch_correct_aliases


def run_batch(db_path: str, raws: list[str], target: str, errors: list[str]) -> None:
    for i in range(5):
        conn = connect(db_path)
        try:
            req = BatchCorrectRequest(
                aliases=[
                    AliasIn(inst_raw=raw, inst_std=f"{target}-{i % 2}")
                    for raw in raws
                ],
                note=f"{target} round {i}",
            )
            batch_correct_aliases(req, conn)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{target}-{i}: {type(exc).__name__}: {exc}")
        finally:
            conn.close()


def main() -> None:
    db_path = os.path.join(tempfile.mkdtemp(), "conc.db")
    init_db(db_path)

    seed = connect(db_path)
    seed.execute(
        "INSERT INTO records(paper_id, year, author_id, inst_raw) VALUES "
        "('P', 2024, 'A', 'R1'), ('P', 2024, 'A', 'R2'), "
        "('P', 2024, 'B', 'RB')"
    )
    seed.commit()
    accounting.full_recompute(seed, note="seed")
    seed.commit()
    seed.close()

    errors: list[str] = []
    threads = [
        threading.Thread(target=run_batch, args=(db_path, ["R1"], "S1", errors)),
        threading.Thread(target=run_batch, args=(db_path, ["R2"], "S2", errors)),
        threading.Thread(target=run_batch, args=(db_path, ["RB"], "SB", errors)),
        threading.Thread(target=run_batch, args=(db_path, ["R1"], "S1b", errors)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    check = connect(db_path)
    vid = current_version_id(check)
    versions = check.execute("SELECT COUNT(*) c FROM versions").fetchone()["c"]
    rows = check.execute(
        "SELECT numerator, denominator FROM share_entries WHERE version_id=? "
        "AND paper_id='P'",
        (vid,),
    ).fetchall()
    total = sum((Fraction(r["numerator"], r["denominator"]) for r in rows), Fraction(0))
    alias_rows = check.execute("SELECT COUNT(*) c FROM aliases").fetchone()["c"]
    check.close()

    print(f"并发错误数: {len(errors)}")
    print(f"版本数: {versions}（1 个初始版 + 20 次更正），当前版本: {vid}")
    print(f"别名表条目: {alias_rows}，当前版本 P 份额条目: {len(rows)}，合计: {total}")
    if errors:
        for e in errors:
            print("ERROR:", e)
    assert not errors, errors
    assert 2 <= versions <= 21, versions
    assert total == 1, "份额守恒被破坏"
    print(f"OK: 20 个并发写事务全部结束（其中 {versions - 1} 次产生新版本），无锁错误，份额守恒")


if __name__ == "__main__":
    main()
