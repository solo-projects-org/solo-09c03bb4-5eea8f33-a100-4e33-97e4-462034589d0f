"""端到端自测：临时 SQLite + FastAPI TestClient。

运行：python -I -m pytest tests/ -v
"""
from __future__ import annotations

import os
from fractions import Fraction

import pytest
from fastapi.testclient import TestClient


@pytest.fixture()
def client(tmp_path, monkeypatch):
    db = tmp_path / "test.db"
    monkeypatch.setenv("APP_DB_PATH", str(db))
    # 延迟导入，确保 startup 读到临时库路径
    from app.main import app

    with TestClient(app) as c:
        yield c


def _import_records(client, year, records):
    return client.post(
        "/imports/records", json={"year": year, "records": records}
    )


def _report_map(client, year, version_id=None):
    url = (
        f"/versions/{version_id}/reports/year/{year}"
        if version_id
        else f"/reports/year/{year}"
    )
    data = client.get(url).json()
    return {item["inst_std"]: item["share"] for item in data["institutions"]}, data


def test_full_flow_and_exact_shares(client):
    # 题录：P1 两个作者；P2 两个作者，B 的两个原名归并后去重为一个机构
    r = _import_records(
        client,
        2024,
        [
            {"paper_id": "P1", "author_id": "A", "inst_raw": "清华大学生命学院"},
            {"paper_id": "P1", "author_id": "B", "inst_raw": "北京大学医学部"},
            {"paper_id": "P2", "author_id": "A", "inst_raw": "清华大学生命学院"},
            {"paper_id": "P2", "author_id": "B", "inst_raw": "北京大学医学部"},
            {"paper_id": "P2", "author_id": "B", "inst_raw": "北大医院"},
        ],
    )
    assert r.status_code == 200
    assert r.json()["inserted"] == 5

    r = client.post(
        "/imports/aliases",
        json={
            "aliases": [
                {"inst_raw": "清华大学生命学院", "inst_std": "清华大学"},
                {"inst_raw": "北京大学医学部", "inst_std": "北京大学"},
                {"inst_raw": "北大医院", "inst_std": "北京大学"},
            ]
        },
    )
    assert r.status_code == 200 and r.json()["upserted"] == 3

    r = client.post("/admin/recompute")
    assert r.status_code == 200
    v1 = r.json()["new_version_id"]

    shares, report = _report_map(client, 2024)
    assert shares == {"清华大学": "1", "北京大学": "1"}
    assert report["total_papers"] == 2.0
    assert report["version_id"] == v1

    # 单篇核对：P2 上 B 去重后只有北京大学，A 得 1/2、B 得 1/2
    p2 = client.get("/papers/P2").json()
    p2_map = {e["inst_std"]: e["share"] for e in p2["entries"]}
    assert p2_map == {"北京大学": "1/2", "清华大学": "1/2"}

    # 全量守恒：每篇份额合计为 1
    for pid in ("P1", "P2"):
        entries = client.get(f"/papers/{pid}").json()["entries"]
        total = sum(
            (Fraction(e["numerator"], e["denominator"]) for e in entries),
            Fraction(0),
        )
        assert total == 1


def test_dedup_within_author(client):
    """同一作者多个原名归并到同一标准名，只计一次。"""
    _import_records(
        client,
        2024,
        [
            {"paper_id": "P9", "author_id": "A", "inst_raw": "X1"},
            {"paper_id": "P9", "author_id": "A", "inst_raw": "X2"},
        ],
    )
    client.post(
        "/imports/aliases",
        json={"aliases": [
            {"inst_raw": "X1", "inst_std": "X"},
            {"inst_raw": "X2", "inst_std": "X"},
        ]},
    )
    client.post("/admin/recompute")
    entries = client.get("/papers/P9").json()["entries"]
    assert len(entries) == 1
    assert entries[0]["inst_std"] == "X"
    assert entries[0]["share"] == "1"


def test_no_alias_uses_raw_name(client):
    _import_records(
        client,
        2024,
        [{"paper_id": "P7", "author_id": "A", "inst_raw": "某未登记机构"}],
    )
    client.post("/admin/recompute")
    shares, _ = _report_map(client, 2024)
    assert shares == {"某未登记机构": "1"}


def test_batch_correct_incremental_and_other_inst_share_changes(client):
    """核心场景：更正别名后，毫不相干的“别家机构”份额也跟着变。"""
    _import_records(
        client,
        2024,
        [
            {"paper_id": "P1", "author_id": "A", "inst_raw": "清华大学生命学院"},
            {"paper_id": "P1", "author_id": "B", "inst_raw": "北京大学医学部"},
            {"paper_id": "P2", "author_id": "A", "inst_raw": "清华大学生命学院"},
            {"paper_id": "P2", "author_id": "B", "inst_raw": "北京大学医学部"},
            {"paper_id": "P2", "author_id": "B", "inst_raw": "首都儿研所"},
            {"paper_id": "P2", "author_id": "B", "inst_raw": "合作实验室"},
        ],
    )
    client.post(
        "/imports/aliases",
        json={"aliases": [
            {"inst_raw": "清华大学生命学院", "inst_std": "清华大学"},
            {"inst_raw": "北京大学医学部", "inst_std": "北京大学"},
        ]},
    )
    client.post("/admin/recompute")

    before, _ = _report_map(client, 2024)
    # P1：清华 1/2、北大 1/2；
    # P2：A 清华 1/2；B 的 1/2 均分给三个去重机构，各 1/6
    assert before == {
        "清华大学": "1",
        "北京大学": "2/3",
        "首都儿研所": "1/6",
        "合作实验室": "1/6",
    }

    # 批量更正：首都儿研所 -> 北京大学，只影响用过该别名的 P2
    r = client.post(
        "/aliases/batch-correct",
        json={
            "aliases": [{"inst_raw": "首都儿研所", "inst_std": "北京大学"}],
            "note": "demo correction",
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["affected_papers"] == ["P2"]
    assert body["recalculated_paper_count"] == 1
    v2 = body["new_version_id"]
    assert v2 != body["old_version_id"]

    after, report = _report_map(client, 2024)
    # P2 的 B 去重后只剩 {北大, 合作实验室} 两个机构，各 1/4：
    # 北大 2/3->3/4、合作实验室 1/6->1/4（不相干机构也变了）、儿研所消失
    assert after == {"清华大学": "1", "北京大学": "3/4", "合作实验室": "1/4"}
    assert report["version_id"] == v2 and report["kind"] == "incremental"

    # 旧版本在重算后仍可查（整表换新而非覆盖）
    old, old_report = _report_map(client, 2024, version_id=body["old_version_id"])
    assert old == {
        "清华大学": "1",
        "北京大学": "2/3",
        "首都儿研所": "1/6",
        "合作实验室": "1/6",
    }
    assert old_report["kind"] == "full"

    # P1 未受影响，其条目是从旧版本原样复制的
    p1 = client.get("/papers/P1").json()
    assert {e["share"] for e in p1["entries"]} == {"1/2"}

    versions = client.get("/versions").json()
    assert [v["is_current"] for v in versions] == [False, True]


def test_batch_conflict_rejects_whole_batch(client):
    client.post(
        "/imports/aliases",
        json={"aliases": [{"inst_raw": "北大医院", "inst_std": "旧机构"}]},
    )
    r = client.post(
        "/aliases/batch-correct",
        json={
            "aliases": [
                {"inst_raw": "北大医院", "inst_std": "北京大学"},
                {"inst_raw": "北大医院", "inst_std": "清华大学"},
            ]
        },
    )
    assert r.status_code == 400
    # 库内别名未被改动
    # （通过一次全量重算后的报告间接验证：原名无其他对照时应保持原名/旧对照）
    _import_records(
        client,
        2024,
        [{"paper_id": "P", "author_id": "A", "inst_raw": "北大医院"}],
    )
    client.post("/admin/recompute")
    shares, _ = _report_map(client, 2024)
    assert shares == {"旧机构": "1"}

    # 没有产生任何新版本
    versions = client.get("/versions").json()
    assert len(versions) == 1


def test_batch_no_change_is_idempotent(client):
    _import_records(
        client,
        2024,
        [{"paper_id": "P", "author_id": "A", "inst_raw": "X1"}],
    )
    client.post(
        "/imports/aliases",
        json={"aliases": [{"inst_raw": "X1", "inst_std": "X"}]},
    )
    client.post("/admin/recompute")
    r = client.post(
        "/aliases/batch-correct",
        json={"aliases": [{"inst_raw": "X1", "inst_std": "X"}]},
    )
    assert r.status_code == 200
    assert r.json()["status"] == "no_changes"
    assert client.get("/versions").json().__len__() == 1


def test_report_without_recompute_returns_409(client):
    _import_records(
        client,
        2024,
        [{"paper_id": "P", "author_id": "A", "inst_raw": "X"}],
    )
    assert client.get("/reports/year/2024").status_code == 409
    assert client.post("/aliases/batch-correct", json={
        "aliases": [{"inst_raw": "X", "inst_std": "Y"}]
    }).status_code == 409


def test_duplicate_triplet_skipped(client):
    r = _import_records(
        client,
        2024,
        [
            {"paper_id": "P", "author_id": "A", "inst_raw": "X"},
            {"paper_id": "P", "author_id": "A", "inst_raw": "X"},
        ],
    )
    assert r.json()["inserted"] == 1
    assert r.json()["skipped_duplicates"] == 1


def test_multi_year_report_isolation(client):
    _import_records(
        client,
        2023,
        [{"paper_id": "P23", "author_id": "A", "inst_raw": "X1"}],
    )
    _import_records(
        client,
        2024,
        [{"paper_id": "P24", "author_id": "A", "inst_raw": "X1"}],
    )
    client.post(
        "/imports/aliases",
        json={"aliases": [{"inst_raw": "X1", "inst_std": "X"}]},
    )
    client.post("/admin/recompute")
    s23, r23 = _report_map(client, 2023)
    s24, r24 = _report_map(client, 2024)
    assert s23 == {"X": "1"} and r23["total_papers"] == 1.0
    assert s24 == {"X": "1"} and r24["total_papers"] == 1.0


def test_three_author_split_is_exact(client):
    """3 作者均分产生无限循环小数，验证精确分数而非浮点近似。"""
    _import_records(
        client,
        2024,
        [
            {"paper_id": "P", "author_id": "A", "inst_raw": "IA"},
            {"paper_id": "P", "author_id": "B", "inst_raw": "IB"},
            {"paper_id": "P", "author_id": "C", "inst_raw": "IC"},
        ],
    )
    client.post("/admin/recompute")
    entries = client.get("/papers/P").json()["entries"]
    for e in entries:
        assert e["share"] == "1/3"
        assert e["numerator"] == 1 and e["denominator"] == 3
