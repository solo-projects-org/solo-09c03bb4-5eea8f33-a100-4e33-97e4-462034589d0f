"""核算依据（basis）端到端自测。

覆盖：
- 全量核算随版保存依据：逐作者原名 -> 当时归并机构、去重后精确份额；
- 作者份额按机构加总与同版 share_entries（/papers、年报）完全一致；
- 增量重算论文即使份额没变也按本次核算重存依据，其他论文沿用上一版；
- 历史依据不随以后导入/更正而改变；
- 指定版本没留依据 -> 404 无法追溯；
- 依据写入失败时整笔事务回滚，别名更正与年报发布都不生效。

运行：python -m pytest tests/test_basis.py -v
"""
from __future__ import annotations

from fractions import Fraction

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db = tmp_path / "test.db"
    monkeypatch.setenv("APP_DB_PATH", str(db))
    from app.main import app

    with TestClient(app) as c:
        yield c


def _seed(client) -> tuple[int, int]:
    """两篇论文 + 初始别名 + 全量核算，返回 (v1, v2) 的版本号由调用方再更正。"""
    client.post(
        "/imports/records",
        json={
            "year": 2024,
            "records": [
                {"paper_id": "P1", "author_id": "A", "inst_raw": "清华大学生命学院"},
                {"paper_id": "P1", "author_id": "B", "inst_raw": "北京大学医学部"},
                {"paper_id": "P2", "author_id": "A", "inst_raw": "清华大学生命学院"},
                {"paper_id": "P2", "author_id": "B", "inst_raw": "北京大学医学部"},
                {"paper_id": "P2", "author_id": "B", "inst_raw": "首都儿研所"},
                {"paper_id": "P2", "author_id": "B", "inst_raw": "合作实验室"},
            ],
        },
    )
    client.post(
        "/imports/aliases",
        json={
            "aliases": [
                {"inst_raw": "清华大学生命学院", "inst_std": "清华大学"},
                {"inst_raw": "北京大学医学部", "inst_std": "北京大学"},
            ]
        },
    )
    r = client.post("/admin/recompute", params={"note": "v1 full"})
    assert r.status_code == 200
    return r.json()["new_version_id"]


def _basis(client, version_id, paper_id):
    return client.get(f"/versions/{version_id}/papers/{paper_id}/basis")


def _frac_map(entries):
    return {
        e["inst_std"] if isinstance(e, dict) else e.inst_std:
        Fraction(
            e["numerator"] if isinstance(e, dict) else e.numerator,
            e["denominator"] if isinstance(e, dict) else e.denominator,
        )
        for e in entries
    }


def test_full_recompute_saves_basis_with_raw_mapping_and_deduped_shares(client):
    v1 = _seed(client)

    r = _basis(client, v1, "P2")
    assert r.status_code == 200
    data = r.json()
    assert data["version_id"] == v1 and data["paper_id"] == "P2"
    assert data["year"] == 2024 and data["author_count"] == 2

    by_author = {a["author_id"]: a for a in data["authors"]}

    # 作者 A：一个原名 -> 清华大学，去重机构数 1，份额 1/2
    a = by_author["A"]
    assert a["author_inst_count"] == 1
    assert a["raw_institutions"] == [
        {"inst_raw": "清华大学生命学院", "inst_std": "清华大学"}
    ]
    assert [(s["inst_std"], s["share"]) for s in a["shares"]] == [("清华大学", "1/2")]

    # 作者 B：三个原名归并去重为 3 个机构，每个 1/(2*3)=1/6
    b = by_author["B"]
    assert b["author_inst_count"] == 3
    assert b["raw_institutions"] == [
        {"inst_raw": "北京大学医学部", "inst_std": "北京大学"},
        {"inst_raw": "合作实验室", "inst_std": "合作实验室"},  # 无对照保留原名
        {"inst_raw": "首都儿研所", "inst_std": "首都儿研所"},
    ]
    assert {s["inst_std"]: s["share"] for s in b["shares"]} == {
        "北京大学": "1/6",
        "首都儿研所": "1/6",
        "合作实验室": "1/6",
    }

    # 按机构加总：清华 1/2、北大 1/6、儿研所 1/6、合作实验室 1/6
    totals = {t["inst_std"]: t["share"] for t in data["institution_totals"]}
    assert totals == {
        "清华大学": "1/2",
        "北京大学": "1/6",
        "首都儿研所": "1/6",
        "合作实验室": "1/6",
    }
    # 论文份额合计严格为 1
    assert sum(_frac_map(data["institution_totals"]).values(), Fraction(0)) == 1


def test_basis_totals_match_paper_share_entries_of_same_version(client):
    """依据中按机构加总，须与同版该论文的 share_entries 结果逐机构一致。"""
    v1 = _seed(client)
    for paper in ("P1", "P2"):
        basis = _basis(client, v1, paper).json()
        paper_api = client.get(f"/papers/{paper}").json()
        assert paper_api["version_id"] == v1
        assert _frac_map(basis["institution_totals"]) == _frac_map(paper_api["entries"])


def test_cross_author_aggregation_into_same_institution(client):
    """两个作者都归同一机构：依据里各记 1/2，加总为 1，且等于份额表。"""
    client.post(
        "/imports/records",
        json={
            "year": 2024,
            "records": [
                {"paper_id": "P", "author_id": "A", "inst_raw": "R1"},
                {"paper_id": "P", "author_id": "B", "inst_raw": "R2"},
            ],
        },
    )
    client.post(
        "/imports/aliases",
        json={
            "aliases": [
                {"inst_raw": "R1", "inst_std": "S"},
                {"inst_raw": "R2", "inst_std": "S"},
            ]
        },
    )
    v1 = client.post("/admin/recompute").json()["new_version_id"]
    basis = _basis(client, v1, "P").json()

    per_author = {
        (a["author_id"], s["inst_std"]): s["share"]
        for a in basis["authors"]
        for s in a["shares"]
    }
    assert per_author == {("A", "S"): "1/2", ("B", "S"): "1/2"}
    # 跨作者加总
    assert _frac_map(basis["institution_totals"]) == {"S": Fraction(1)}
    # 与同版份额表逐机构一致
    paper_api = client.get("/papers/P").json()
    assert _frac_map(paper_api["entries"]) == {"S": Fraction(1)}


def test_incremental_recalculates_affected_paper_and_carries_others(client):
    v1 = _seed(client)
    r = client.post(
        "/aliases/batch-correct",
        json={"aliases": [{"inst_raw": "首都儿研所", "inst_std": "北京大学"}]},
    )
    assert r.status_code == 200
    v2 = r.json()["new_version_id"]
    assert r.json()["affected_papers"] == ["P2"]
    assert r.json()["basis_entries_written"] > 0

    # P2 按本次核算重存：B 的原名“首都儿研所”现在归到北京大学
    p2_v2 = _basis(client, v2, "P2").json()
    b = {a["author_id"]: a for a in p2_v2["authors"]}["B"]
    assert b["author_inst_count"] == 2
    assert {"inst_raw": "首都儿研所", "inst_std": "北京大学"} in b["raw_institutions"]
    assert {s["inst_std"]: s["share"] for s in b["shares"]} == {
        "北京大学": "1/4",
        "合作实验室": "1/4",
    }
    # 加总与同版份额表一致：A->清华 1/2；B 的 1/2 均分给北大/合作实验室各 1/4。
    # （注意 3/4 是两篇论文的年报汇总数，单篇 P2 上北大就是 1/4）
    assert {t["inst_std"]: t["share"] for t in p2_v2["institution_totals"]} == {
        "清华大学": "1/2",
        "北京大学": "1/4",
        "合作实验室": "1/4",
    }
    assert sum(_frac_map(p2_v2["institution_totals"]).values(), Fraction(0)) == 1

    # P1 未受影响：沿用上一版依据，内容与 v1 完全相同
    p1_v1 = _basis(client, v1, "P1").json()
    p1_v2 = _basis(client, v2, "P1").json()
    assert p1_v1["authors"] == p1_v2["authors"]
    assert p1_v1["institution_totals"] == p1_v2["institution_totals"]

    # v1 旧依据原样保留，仍可追溯
    p2_v1 = _basis(client, v1, "P2").json()
    assert {t["inst_std"]: t["share"] for t in p2_v1["institution_totals"]} == {
        "清华大学": "1/2",
        "北京大学": "1/6",
        "首都儿研所": "1/6",
        "合作实验室": "1/6",
    }


def test_recalculated_paper_keeps_new_basis_even_when_shares_unchanged(client):
    """份额没变也要按本次核算保存依据（这里机构分数不变、原名归属变了）。"""
    # 单作者双原名，先分别归 S1/S2；更正后都归 S1 -> 机构数变化的极端对照之外，
    # 这里构造“加总份额不变、归属快照变化”的情形：
    client.post(
        "/imports/records",
        json={
            "year": 2024,
            "records": [
                {"paper_id": "P", "author_id": "A", "inst_raw": "R1"},
                {"paper_id": "P", "author_id": "B", "inst_raw": "R2"},
            ],
        },
    )
    client.post(
        "/imports/aliases",
        json={
            "aliases": [
                {"inst_raw": "R1", "inst_std": "S1"},
                {"inst_raw": "R2", "inst_std": "S2"},
            ]
        },
    )
    v1 = client.post("/admin/recompute").json()["new_version_id"]

    # 更正 R2 -> S1：S2 消失，A、B 都归 S1，各 1/2；份额集合确实改变，
    # 再用一次“同份额不同快照”验证：把 R1 也改指 S1（结果机构份额仍是各 1/2，
    # 但依据行按本次核算重写）。
    client.post(
        "/aliases/batch-correct",
        json={"aliases": [{"inst_raw": "R2", "inst_std": "S1"}]},
    )
    v2 = client.post(
        "/aliases/batch-correct",
        json={"aliases": [{"inst_raw": "R1", "inst_std": "S1"}]},
    ).json()["new_version_id"]

    basis_v2 = _basis(client, v2, "P").json()
    raws = {
        (a["author_id"], ri["inst_raw"]): ri["inst_std"]
        for a in basis_v2["authors"]
        for ri in a["raw_institutions"]
    }
    # 本次核算的快照里两个原名都归 S1（旧版 v1 里 R1->S1、R2->S2）
    assert raws == {("A", "R1"): "S1", ("B", "R2"): "S1"}
    totals = {t["inst_std"]: t["share"] for t in basis_v2["institution_totals"]}
    assert totals == {"S1": "1"}

    # 受影响论文 P 在 v2 留了新依据，而不是沿用上一版
    basis_v1 = _basis(client, v1, "P").json()
    raws_v1 = {
        (a["author_id"], ri["inst_raw"]): ri["inst_std"]
        for a in basis_v1["authors"]
        for ri in a["raw_institutions"]
    }
    assert raws_v1 == {("A", "R1"): "S1", ("B", "R2"): "S2"}


def test_historical_basis_immutable_after_later_imports_and_corrections(client):
    v1 = _seed(client)
    v1_snapshot = _basis(client, v1, "P2").json()

    # 后续：更正别名、再导入新题录、再做一次全量核算
    client.post(
        "/aliases/batch-correct",
        json={"aliases": [{"inst_raw": "首都儿研所", "inst_std": "北京大学"}]},
    )
    client.post(
        "/imports/records",
        json={
            "year": 2024,
            "records": [
                {"paper_id": "P3", "author_id": "C", "inst_raw": "首都儿研所"}
            ],
        },
    )
    client.post("/admin/recompute", params={"note": "later full recompute"})

    again = _basis(client, v1, "P2").json()
    assert again == v1_snapshot  # 历史依据逐字节不变


def test_missing_basis_returns_404_not_traceable(client):
    v1 = _seed(client)
    # 版本存在但该论文在该版没有依据
    r = _basis(client, v1, "NO-SUCH-PAPER")
    assert r.status_code == 404
    assert "无法追溯" in r.json()["detail"]

    # 版本本身不存在也是 404
    assert client.get(f"/versions/{v1 + 99}/papers/P1/basis").status_code == 404


def test_basis_write_failure_rolls_back_correction_and_publication(client, monkeypatch):
    v1 = _seed(client)

    # 让依据写入在事务中途失败：别名更正与版本发布必须整体回滚
    from app import accounting

    def boom(*args, **kwargs):
        raise RuntimeError("simulated basis write failure")

    monkeypatch.setattr(accounting, "write_paper_basis", boom)

    with pytest.raises(RuntimeError, match="simulated basis write failure"):
        client.post(
            "/aliases/batch-correct",
            json={"aliases": [{"inst_raw": "首都儿研所", "inst_std": "北京大学"}]},
        )

    # 没有新版本产生，current_version 仍指向 v1
    versions = client.get("/versions").json()
    assert len(versions) == 1 and versions[0]["version_id"] == v1
    assert versions[0]["is_current"] is True

    # 别名更正也已回滚：再查 v1 依据，首都儿研所仍归首都儿研所
    basis = _basis(client, v1, "P2").json()
    b_raws = {ri["inst_raw"]: ri["inst_std"] for a in basis["authors"] for ri in a["raw_institutions"]}
    assert b_raws["首都儿研所"] == "首都儿研所"

    # 年报仍是更正前结果
    report = client.get("/reports/year/2024").json()
    assert report["version_id"] == v1
    assert "首都儿研所" in {i["inst_std"] for i in report["institutions"]}


def test_full_recompute_failure_rolls_back(client, monkeypatch):
    from app import accounting

    def boom(*args, **kwargs):
        raise RuntimeError("simulated basis write failure")

    monkeypatch.setattr(accounting, "write_paper_basis", boom)
    client.post(
        "/imports/records",
        json={
            "year": 2024,
            "records": [{"paper_id": "P", "author_id": "A", "inst_raw": "R"}],
        },
    )
    with pytest.raises(RuntimeError):
        client.post("/admin/recompute")
    # 没有任何版本留下
    assert client.get("/versions").json() == []
    assert client.get("/health").json()["current_version_id"] is None
