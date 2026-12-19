from datetime import date, datetime
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator, AwareDatetime
import hashlib
import json
import math

CLINICAL_FIELDS = ("rounds_record", "progress_record", "abnormal_labs_summary", "monitoring_data", "orders_execution")
ALL_TEXT_FIELDS = ("daily_overview",) + CLINICAL_FIELDS


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


class ArchiveRow(BaseModel):
    input_kind: Literal["archive", "summary", "summary_day"] = "archive"
    id: str
    patient_id: str
    archive_date: date
    encounter_id: str = ""
    fields: dict[str, str]
    metadata: dict = Field(default_factory=dict)
    source: str = "archive"
    content_hash: str = ""
    @property
    def record_key(self): return digest([self.source, self.id])[:24]
    @property
    def case_key(self): return digest([self.source, self.patient_id, self.encounter_id])[:24]
    @property
    def patient_key(self): return digest(self.patient_id)[:24]


class Evidence(BaseModel):
    source_record_key: str = ""
    source_content_hash: str = ""
    source_start: int | None = None
    source_end: int | None = None
    record_key: str
    field: str
    quote: str
    start: int
    end: int
    content_hash: str


class Fact(BaseModel):
    id: str
    record_key: str
    archive_date: date
    concept: str
    raw_concept: str
    kind: Literal["diagnosis", "symptom", "organ_state", "treatment", "lab", "observation"]
    system: str = "其他"
    site: str = ""
    raw_site: str = ""
    laterality: Literal["left", "right", "bilateral", "midline", "unknown", "na"] = "unknown"
    polarity: Literal["present", "absent", "suspected", "unknown"] = "present"
    role: Literal["current", "historical", "planned", "template"] = "current"
    state: Literal["onset", "stable", "persistent", "worsening", "improving", "critical", "resolved", "started", "stopped", "unknown"] = "unknown"
    severity: str = ""
    value: float | None = None
    unit: str = ""
    measure_type: Literal["single", "range", "endpoint", "none"] = "none"
    event_time: datetime | None = None
    time_precision: Literal["minute", "day", "unknown"] = "day"
    time_text: str = ""
    time_basis: Literal["source_quote", "segment_anchor", "unknown"] = "unknown"
    critical: bool = False
    copied: bool = False
    evidence: Evidence

    @field_validator('value')
    @classmethod
    def finite_value(cls,value):
        if value is not None and not math.isfinite(value):raise ValueError('临床数值必须为有限数')
        return value

    @property
    def key(self): return (self.concept, self.site, self.laterality, self.kind)
    def text(self):
        lateral = {"left":"左侧", "right":"右侧", "bilateral":"双侧", "midline":"正中", "unknown":"侧别未注明", "na":""}[self.laterality]
        return f"{self.concept}；{self.site} {lateral}；{self.polarity}；{self.state}；{self.severity}；{self.evidence.quote}"


class ExtractedRecord(BaseModel):
    record_key: str
    configuration: str
    facts: list[Fact]
    warnings: list[str] = Field(default_factory=list)
    status: Literal["ready", "partial", "failed"] = "ready"
    provider_models: list[str] = Field(default_factory=list)
    validation_version: str = ""


class SearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    case_id: str
    cutoff: date
    focus: list[str] = Field(default_factory=list, max_length=12)
    top_k: int = Field(default=5, ge=1, le=20)
    strategy: Literal["full", "vector", "relations", "trajectory", "lexical"] = "full"


class QueryDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")
    document_id: str = Field(min_length=1, max_length=120)
    document_time: AwareDatetime
    available_at: AwareDatetime | None
    availability_basis: Literal['verified_availability','document_timestamp','synthetic','summary_snapshot','unknown'] = 'document_timestamp'
    snapshot_at: AwareDatetime | None = None
    source_id: str | None = Field(default=None,min_length=1,max_length=150)
    source_version: str | None = Field(default=None,min_length=1,max_length=150)
    source_segments: list[str] = Field(default_factory=list,max_length=1000)
    document_time_basis: Literal['event_date','document_timestamp','context_anchor'] = 'document_timestamp'
    text: str = Field(min_length=1, max_length=12000)


class RequirementCondition(BaseModel):
    """One condition the experience service must be able to trace in the comparison.

    Optional and defaulted so the previous request shape (focus_terms only) stays valid.
    """
    model_config = ConfigDict(extra="forbid")
    topic: str = Field(min_length=1, max_length=200)
    goals: list[str] = Field(default_factory=list, max_length=6)
    required_topics: list[str] = Field(default_factory=list, max_length=12)
    priority: Literal['primary', 'support'] = 'support'


class ExperienceRecallRequest(BaseModel):
    """Known query documents only; never load this patient's cumulative summary."""
    model_config = ConfigDict(extra="forbid")
    query_patient_id: str = Field(min_length=1, max_length=120)
    anchor_time: AwareDatetime
    analysis_scope: Literal['historical_document_time','retrospective_summary'] = 'historical_document_time'
    documents: list[QueryDocument] = Field(min_length=1, max_length=30)
    excluded_patient_ids: list[str] = Field(default_factory=list, max_length=100)
    focus_terms: list[str] = Field(default_factory=list, max_length=12)
    top_k: int = Field(default=20, ge=1, le=20)
    # The originating question and plan conditions.  They direct which known facts are
    # looked up; they never become patient facts, and a missing condition stays UNKNOWN.
    original_question: str = Field(default='', max_length=3000)
    comparison_purpose: str = Field(default='', max_length=1000)
    comparison_requirements: list[RequirementCondition] = Field(default_factory=list, max_length=24)

    @model_validator(mode='after')
    def known_documents(self):
        if sum(len(d.text) for d in self.documents)>20000:
            raise ValueError('临时查询文本超过 20000 字符')
        if len({d.document_id for d in self.documents})!=len(self.documents):
            raise ValueError('查询文书 ID 重复')
        if any(d.document_time>self.anchor_time or
               (d.available_at is not None and d.available_at>self.anchor_time) for d in self.documents):
            raise ValueError('临时查询包含截止时点之后的文书')
        for document in self.documents:
            if any(not identifier or len(identifier)>150 for identifier in document.source_segments):
                raise ValueError('来源片段编号不合法')
            uncertain=document.availability_basis in ('summary_snapshot','unknown')
            if uncertain and self.analysis_scope!='retrospective_summary':
                raise ValueError('未知首次可获知时间的资料仅可用于回顾性分析')
            if uncertain and document.available_at is not None:
                raise ValueError('未知首次可获知时间不得填入 available_at')
            if not uncertain and document.available_at is None:
                raise ValueError('文书缺少可获知时间')
            if document.availability_basis=='summary_snapshot':
                if not (document.snapshot_at and document.source_id and document.source_version):
                    raise ValueError('摘要段落缺少来源、版本或真实快照时间')
            elif document.snapshot_at is not None:
                raise ValueError('非摘要资料不得冒用摘要快照时间')
        if any(not p or len(p)>120 for p in self.excluded_patient_ids):
            raise ValueError('排除患者 ID 不合法')
        if any(not term.strip() or len(term)>200 for term in self.focus_terms):
            raise ValueError('问题重点必须为 1..200 字符')
        return self


class FeedbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    result_id: str
    candidate_id: str = ""
    verdict: Literal["acceptable", "unacceptable", "uncertain", "none_acceptable"]
    reason: str = Field(default="", max_length=2000)


class SyncRequest(BaseModel):
    patient_limit: int = Field(default=100, ge=1, le=6000)
    patient_offset: int = Field(default=0, ge=0, le=6000)
    row_limit: int = Field(default=10000, ge=1, le=100000)


class BuildRequest(BaseModel):
    case_ids: list[str] = Field(default_factory=list, max_length=1000)
    stop_at: AwareDatetime | None = None
    reuse_partial: bool = False
    vectors_only: bool = False
    # Opt-in index scope for rebuilding the affected fact kinds.  Empty keeps the
    # previous scope (clinical problems plus critical events) unchanged.
    include_kinds: list[Literal['treatment', 'lab', 'observation']] = Field(default_factory=list, max_length=3)

    @model_validator(mode='after')
    def bounded_vector_rebuild(self):
        if self.vectors_only and not self.case_ids:
            raise ValueError('仅补建向量时必须指定病例')
        return self
