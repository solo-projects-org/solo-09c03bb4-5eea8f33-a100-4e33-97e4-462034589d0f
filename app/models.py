"""请求 / 响应模型。"""
from __future__ import annotations

from pydantic import BaseModel, Field


class RecordIn(BaseModel):
    paper_id: str = Field(..., min_length=1)
    author_id: str = Field(..., min_length=1)
    inst_raw: str = Field(..., min_length=1)


class ImportRecordsRequest(BaseModel):
    year: int = Field(..., ge=1900, le=2999)
    records: list[RecordIn] = Field(..., min_length=1)


class ImportRecordsResponse(BaseModel):
    year: int
    received: int
    inserted: int
    skipped_duplicates: int


class AliasIn(BaseModel):
    inst_raw: str = Field(..., min_length=1)
    inst_std: str = Field(..., min_length=1)


class ImportAliasesRequest(BaseModel):
    aliases: list[AliasIn] = Field(..., min_length=1)


class ImportAliasesResponse(BaseModel):
    received: int
    upserted: int


class BatchCorrectRequest(BaseModel):
    """成批更正别名。

    同一 inst_raw 在本批内指向不同 inst_std 时整批退回（400），
    任何别名都不会落库。
    """

    aliases: list[AliasIn] = Field(..., min_length=1)
    note: str = ""


class BatchCorrectResponse(BaseModel):
    status: str
    old_version_id: int
    new_version_id: int
    changed_aliases: list[AliasIn]
    affected_papers: list[str]
    recalculated_paper_count: int
    share_entries_rewritten: int


class RecomputeResponse(BaseModel):
    status: str
    old_version_id: int | None
    new_version_id: int
    paper_count: int
    share_entry_count: int


class InstitutionShare(BaseModel):
    inst_std: str
    numerator: int
    denominator: int
    share: str
    decimal: str


class ReportResponse(BaseModel):
    year: int | None
    version_id: int
    kind: str
    created_at: str
    total_papers: float
    institutions: list[InstitutionShare]


class PaperShare(BaseModel):
    paper_id: str
    inst_std: str
    numerator: int
    denominator: int
    share: str
    decimal: str


class PaperSharesResponse(BaseModel):
    version_id: int
    year: int | None
    paper_id: str
    entries: list[PaperShare]


class VersionOut(BaseModel):
    version_id: int
    kind: str
    year: int | None
    created_at: str
    paper_count: int
    note: str
    is_current: bool
