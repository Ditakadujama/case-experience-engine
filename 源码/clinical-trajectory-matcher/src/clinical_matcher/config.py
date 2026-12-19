from dataclasses import dataclass
from pathlib import Path
import hashlib
import json
import os
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[2]
PIPELINE_VERSION = "facts-trajectory-1.2"
PROMPT_VERSION = "evidence-1.3"
VALIDATION_VERSION = "evidence-validation-1.3"
SEARCH_VERSION = "problem-trajectory-2.0"


@dataclass(frozen=True)
class Settings:
    root: Path = ROOT
    # Only a test-namespace seed retained for older callers. Runtime state is MySQL.
    database: Path = ROOT / "data/mysql-state"
    llm_base: str = ""
    llm_key: str = ""
    llm_model: str = "DeepSeek-V4-Flash"
    thinking: bool = False
    json_mode: bool = False
    max_output_tokens: int = 12000
    recall_index_model: str = ""
    model_revision: str = "initial"
    provider_audit_dir: Path | None = None
    provider_audit_run_id: str = ""
    embedding_base: str = ""
    embedding_key: str = ""
    embedding_model: str = "qwen3-embedding-4b"
    query_instruction: bool = True
    reranker_base: str = ""
    reranker_key: str = ""
    reranker_model: str = "bge-reranker-v2-m3"
    reranker_endpoint: str = "/rerank"
    reranker_scale: str = "raw"
    timeout: float = 180
    concurrency: int = 3
    llm_min_interval: float = 6.5
    chunk_chars: int = 7000
    recall_per_channel: int = 30
    verify_candidates: int = 8
    rerank_candidates: int = 24
    rerank_query_documents: int = 3
    rerank_case_documents: int = 4
    source_db_host: str = ""
    source_db_port: int = 3306
    source_db_name: str = ""
    source_db_user: str = ""
    source_db_password: str = ""
    source_table: str = "icu_disease_summary"
    encounter_column: str = ""
    state_db_host: str = "127.0.0.1"
    state_db_port: int = 3306
    state_db_name: str = "clinical_trajectory_matcher"
    state_db_user: str = ""
    state_db_password: str = ""
    qdrant_url: str = ""
    qdrant_path: Path = Path.home() / "Library/Application Support/clinical-trajectory-matcher/qdrant/embedded"
    qdrant_collection: str = "clinical_facts"
    host: str = "127.0.0.1"
    port: int = 8765

    @classmethod
    def load(cls, root: Path = ROOT):
        values = {**dotenv_values(root / ".env"), **os.environ}
        def get(key, default=""): return values.get(key, default) or default
        # An explicitly empty QDRANT_URL selects embedded local Qdrant instead of
        # silently falling back to the standalone-service default.
        qdrant_url = values.get("QDRANT_URL")
        if qdrant_url is None: qdrant_url = ""
        return cls(
            root=root, database=Path(get("MATCHER_DATABASE", str(root / "data/mysql-state"))),
            llm_base=get("LLM_API_BASE"), llm_key=get("LLM_API_KEY"), llm_model=get("LLM_MODEL", "DeepSeek-V4-Flash"),
            thinking=get("LLM_ENABLE_THINKING", "0") == "1", json_mode=get("LLM_JSON_MODE", "0") == "1",
            max_output_tokens=int(get("LLM_MAX_TOKENS","12000")),
            recall_index_model=get("RECALL_INDEX_MODEL",""),
            model_revision=get("MODEL_REVISION","initial"),
            provider_audit_dir=Path(get("PROVIDER_AUDIT_DIR")) if get("PROVIDER_AUDIT_DIR") else None,
            provider_audit_run_id=get("PROVIDER_AUDIT_RUN_ID"),
            embedding_base=get("EMBEDDING_API_BASE"), embedding_key=get("EMBEDDING_API_KEY"),
            embedding_model=get("EMBEDDING_MODEL", "qwen3-embedding-4b"),
            query_instruction=get("EMBEDDING_QUERY_INSTRUCTION", "1") == "1",
            reranker_base=get("RERANKER_API_BASE"), reranker_key=get("RERANKER_API_KEY"),
            reranker_model=get("RERANKER_MODEL", "bge-reranker-v2-m3"),
            reranker_endpoint=get("RERANKER_ENDPOINT", "/rerank"), reranker_scale=get("RERANKER_SCORE_SCALE", "raw"),
            timeout=float(get("API_TIMEOUT", "180")), concurrency=max(1, int(get("API_CONCURRENCY", "3"))),
            llm_min_interval=max(0,float(get("LLM_MIN_INTERVAL","6.5"))),
            chunk_chars=max(1000, int(get("EXTRACTION_CHUNK_CHARS", "7000"))),
            recall_per_channel=max(1, int(get("RECALL_PER_CHANNEL", "30"))),
            verify_candidates=max(1, int(get("VERIFY_CANDIDATES", "8"))),
            rerank_candidates=max(1,int(get("RERANK_CANDIDATES","24"))),
            rerank_query_documents=max(1,int(get("RERANK_QUERY_DOCUMENTS","3"))),
            rerank_case_documents=max(1,int(get("RERANK_CASE_DOCUMENTS","4"))),
            source_db_host=get("SOURCE_DB_HOST", get("DB_HOST", "")), source_db_port=int(get("SOURCE_DB_PORT", get("DB_PORT", "3306"))),
            source_db_name=get("SOURCE_DB_NAME", get("DB_NAME")), source_db_user=get("SOURCE_DB_USER", get("DB_USER")), source_db_password=get("SOURCE_DB_PASSWORD", get("DB_PASSWORD")),
            source_table=get("SOURCE_TABLE", "icu_disease_summary"), encounter_column=get("SOURCE_ENCOUNTER_COLUMN"),
            state_db_host=get("STATE_DB_HOST", "127.0.0.1"), state_db_port=int(get("STATE_DB_PORT", "3306")),
            state_db_name=get("STATE_DB_NAME", "clinical_trajectory_matcher"), state_db_user=get("STATE_DB_USER"), state_db_password=get("STATE_DB_PASSWORD"),
            qdrant_url=qdrant_url.strip(), qdrant_collection=get("QDRANT_COLLECTION", "clinical_facts"),
            qdrant_path=Path(get("QDRANT_PATH", str(Path.home() / "Library/Application Support/clinical-trajectory-matcher/qdrant/embedded"))),
            host=get("APP_HOST", "127.0.0.1"), port=int(get("APP_PORT", "8765")),
        )

    def recall_index(self):
        from dataclasses import replace
        return replace(self, llm_model=self.recall_index_model) if self.recall_index_model else self

    def fingerprint(self):
        # Endpoint identities matter, credentials do not. Never serialize secrets to an audit record.
        data = {"pipeline": PIPELINE_VERSION, "prompt": PROMPT_VERSION,
                "llm": [self.llm_base, self.llm_model, self.thinking, self.json_mode, self.max_output_tokens],
                "embedding": [self.embedding_base, self.embedding_model, self.query_instruction],
                "reranker": [self.reranker_base,self.reranker_model,self.reranker_endpoint,self.reranker_scale],
                "model_revision": self.model_revision,
                "chunk_chars": self.chunk_chars}
        return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()

    def active_sources(self):
        """Return the only real-patient dataset allowed in normal operation.

        Empty source settings are used by isolated tests and leave their fixtures
        unrestricted. A configured MySQL table never shares an active workset with
        a prior CSV import, even if stable source IDs happen to overlap.
        """
        if not self.source_db_name or not self.source_table:
            return None
        return [f"mysql:{self.source_db_name}.{self.source_table}:summary"]

    def public(self):
        return {"llm": {"model": self.llm_model, "configured": bool(self.llm_base)},
                "embedding": {"model": self.embedding_model, "configured": bool(self.embedding_base)},
                "reranker": {"model": self.reranker_model, "configured": bool(self.reranker_base), "score_scale": self.reranker_scale},
                "mysql_configured": bool(self.source_db_name and self.source_db_user), "source_table": self.source_table,
                "state_mysql_configured": bool(self.state_db_name and self.state_db_user),
                "provider_audit_enabled":self.provider_audit_dir is not None,
                "qdrant_configured": bool(self.qdrant_url or self.qdrant_path),
                "qdrant_mode": "server" if self.qdrant_url else "embedded",
                "pipeline_version": PIPELINE_VERSION, "validation_version":VALIDATION_VERSION,
                "search_version":SEARCH_VERSION,"index_configuration":self.fingerprint(), "recall_index_configuration":self.recall_index().fingerprint(),
                "search_limits":{"rerank_candidates":self.rerank_candidates,"rerank_query_documents":self.rerank_query_documents,
                                 "rerank_case_documents":self.rerank_case_documents},
                "configuration":hashlib.sha256(json.dumps([self.fingerprint(),VALIDATION_VERSION,SEARCH_VERSION,
                    self.recall_per_channel,self.verify_candidates,self.rerank_candidates,self.rerank_query_documents,self.rerank_case_documents]).encode()).hexdigest()}
