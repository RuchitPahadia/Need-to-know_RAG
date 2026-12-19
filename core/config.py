"""Application settings, loaded from the environment (and `.env` / `.env.local` in development).

Secrets have no defaults: a missing signing key is a startup error, never a silent fallback
(THREAT_MODEL T10, REUSE §2.7).
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

EMBEDDING_DIM = 384  # must match migrations/versions/0001 (vector(384))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=(".env", ".env.local"), env_file_encoding="utf-8", extra="ignore")

    app_env: Literal["dev", "test", "prod"] = "dev"
    log_level: str = "INFO"

    # --- Postgres (application database) ---
    database_url: str = "postgresql://nkrag:nkrag@localhost:5432/nkrag"

    # --- Redis / ingestion ---
    redis_url: str = "redis://localhost:6379/0"
    ingest_mode: Literal["queue", "inline"] = "queue"

    # --- OpenFGA ---
    openfga_api_url: str = "http://localhost:8080"
    openfga_store_id: str | None = None
    openfga_authorization_model_id: str | None = None
    openfga_timeout_s: float = 3.0
    # Must equal the server's OPENFGA_LIST_OBJECTS_MAX_RESULTS: a result of this size means "possibly truncated".
    openfga_list_objects_max_results: int = 5000

    # --- Auth (ADR-0010) ---
    auth_dev_signing_key: SecretStr | None = None
    auth_issuer: str = "nkrag-dev"
    auth_audience: str = "nkrag-api"
    auth_token_ttl_s: int = 3600

    # --- Retrieval ---
    retrieval_strategy: Literal["prefilter", "postfilter"] = "prefilter"
    max_k: int = 20
    hnsw_ef_search_min: int = 100
    exact_scan_max_chunks: int = 20_000  # allowed set this small → exact scan, recall 1.0
    postfilter_initial_multiplier: int = 4
    postfilter_max_candidates: int = 2_000

    # --- Embeddings (ADR-0006) ---
    embedder: Literal["fastembed", "sentence-transformers", "hash"] = "fastembed"
    embedding_model: str = "BAAI/bge-small-en-v1.5"
    embedding_cache_dir: str = ".cache/models"

    # --- Chunking ---
    chunk_target_tokens: int = 350
    chunk_overlap_tokens: int = 50

    # --- LLM (ADR-0007) ---
    llm_provider: Literal["stub", "claude"] = "stub"
    anthropic_api_key: SecretStr | None = None
    anthropic_model: str = "claude-opus-5-5"

    # --- Sources ---
    local_source_root: str = "sample_data"

    # --- Limits (THREAT_MODEL T16) ---
    max_question_chars: int = 2_000
    max_request_body_bytes: int = Field(default=16_384, ge=1_024)

    @model_validator(mode="after")
    def _check_secrets(self) -> Settings:
        if self.app_env == "prod" and self.auth_dev_signing_key is not None:
            raise ValueError("AUTH_DEV_SIGNING_KEY must not be set when APP_ENV=prod")
        if self.auth_dev_signing_key is not None and len(self.auth_dev_signing_key.get_secret_value()) < 32:
            raise ValueError("AUTH_DEV_SIGNING_KEY must be at least 32 characters")
        return self

    @property
    def claude_enabled(self) -> bool:
        return self.llm_provider == "claude" and self.anthropic_api_key is not None


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
