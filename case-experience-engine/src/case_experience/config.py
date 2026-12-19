from pathlib import Path
from typing import Literal
from dotenv import dotenv_values
from pydantic import BaseModel, Field, model_validator
import os

PROMPT_VERSION = '1.8.7'


class Settings(BaseModel):
    mode: Literal['live', 'demo'] = 'live'
    host: str = '127.0.0.1'
    port: int = 8776
    data_dir: Path = Path('data')
    runs_dir: Path = Path('runs')
    source_kind: Literal['original', 'icu_summary'] = 'original'
    source_db_host: str = ''
    source_db_port: int = 3306
    source_db_name: str = ''
    source_db_user: str = ''
    source_db_password: str = ''
    source_table: str = 'icu_disease_summary'
    matcher_url: str = 'http://127.0.0.1:8765'
    transport: Literal['http', 'ssh'] = 'http'
    ssh_host: str = ''
    ssh_port: int = 2222
    ssh_user: str = ''
    ssh_password: str = ''
    ssh_gateway_command: str = '/data/Miniconda3/envs/medical/bin/python -u /data/case-experience-gateway/gateway.py'
    raw_api_url: str = ''
    raw_api_token: str = ''
    context_api_url: str = ''
    context_api_token: str = ''
    fixed_knowledge_url: str = ''
    fixed_knowledge_timeout_seconds: float = Field(30,gt=0,le=120)
    llm_base: str = ''
    llm_key: str = ''
    planner_model: str = 'Qwen3.6-35B-A3B'
    reasoner_model: str = 'Qwen3.8-27B'
    model_revision: str = 'initial'
    rerank_base: str = ''
    rerank_key: str = ''
    rerank_model: str = 'Qwen3-Reranker-8B'
    rerank_path: str = '/rerank'
    timeout_ms: int = Field(15000, ge=1)
    max_timeout_ms: int = Field(120000, ge=1)
    recall_timeout_ms: int = Field(300000, ge=1)
    answer_timeout_ms: int = Field(120000, ge=1)
    http_timeout_seconds: float = Field(20, gt=0)
    concurrency: int = Field(3, ge=1, le=20)
    max_input_chars: int = Field(60000, ge=1000)
    max_bundle_chars: int = Field(18000, ge=1000)
    max_output_tokens: int = Field(7000, ge=100)
    reasoner_output_tokens: int = Field(6000, ge=100)
    evidence_output_tokens: int = Field(6000, ge=100)
    rerank_min_score: float | None = None
    evidence_batch_size: int = Field(1,ge=1,le=4)
    evidence_grace_seconds: float = Field(15,ge=0)
    llm_json_mode: bool = False
    llm_min_interval: float = Field(6.5, ge=0)

    @model_validator(mode='after')
    def isolation(self):
        if self.host not in ('localhost', '127.0.0.1', '::1'):
            raise ValueError('服务仅支持本机监听')
        if self.transport=='ssh' and not all((self.ssh_host,self.ssh_user,self.ssh_password)):
            raise ValueError('SSH 传输必须配置主机、用户与口令')
        return self

    @classmethod
    def load(cls):
        values = {**dotenv_values('.env'), **os.environ}
        return cls(**{name: values['CE_' + name.upper()] for name in cls.model_fields
                      if values.get('CE_' + name.upper()) not in (None, '')})

    def public(self):
        summary=self.mode=='live' and self.source_kind=='icu_summary'
        return {'mode': self.mode, 'planner_model': self.planner_model,
                'source_kind':self.source_kind if self.mode=='live' else 'synthetic',
                'source_name':self.source_db_name+'.'+self.source_table if summary else ('synthetic' if self.mode=='demo' else 'original_progress_documents'),
                'analysis_scope':'retrospective_summary' if summary else 'historical_document_time',
                'transport':self.transport,
                'retrieval_backend':'matcher' if self.mode=='live' else 'demo_index',
                'reasoner_model': self.reasoner_model, 'rerank_model': self.rerank_model,
                'model_revision': self.model_revision, 'prompt_version': PROMPT_VERSION,
                'timeout_ms': self.timeout_ms, 'max_timeout_ms': self.max_timeout_ms,
                'recall_timeout_ms':self.recall_timeout_ms,'answer_timeout_ms':self.answer_timeout_ms,
                'max_input_chars':self.max_input_chars,'max_bundle_chars':self.max_bundle_chars,
                'max_output_tokens':self.max_output_tokens,'reasoner_output_tokens':self.reasoner_output_tokens,
                'evidence_output_tokens':self.evidence_output_tokens,
                'concurrency': self.concurrency, 'rerank_min_score':self.rerank_min_score, 'evidence_batch_size':self.evidence_batch_size, 'raw_api_configured': (bool(self.source_db_host and self.source_db_user) if summary else bool(self.raw_api_url) or self.transport=='ssh'),
                'llm_configured': bool(self.llm_base), 'rerank_configured': bool(self.rerank_base)}
