"""Application settings, loaded from the environment (and `.env` / `.env.local` in development).

Safe defaults: APP_ENV defaults to "prod", so forgetting to set it never exposes dev-only routes
(audit api-auth#0). Secrets have no defaults. Env files are found relative to the project root, not the
working directory, so starting from elsewhere does not silently drop settings (audit config#0).
Validation errors never echo input values, which could be secrets (audit config#4).
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

import httpx
from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

EMBEDDING_DIM = 384  # must match migrations/versions/0001 (vector(384))
PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENV_FILES = (PROJECT_ROOT / ".env", PROJECT_ROOT / ".env.local")

# Hosts that never leave this machine. Exact membership only (D8): no substring, prefix or suffix matching.
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
# Hosts a chunk must never be sent to, even with LLM_ALLOW_REMOTE (a free tier that trains on submitted data).
BLOCKED_LLM_DOMAINS = ("googleapis.com",)


def check_llm_endpoint(
    base_url: str, *, model: str, api_key_set: bool = False, allow_remote: bool = False
) -> Literal["loopback", "remote"]:
    """Egress rule for the local LLM (D8): authorised chunks must not leave the box by accident.

    Returns the endpoint class. Raises ValueError with a generic message: the URL can carry credentials, so it is
    never echoed. Parsed once with httpx.URL on the raw string; the same pinned URL is what the client then uses.
    """
    if not isinstance(base_url, str) or not base_url:
        raise ValueError("LLM_BASE_URL must be an http(s) URL")
    if not base_url.isascii() or any(c <= " " or c == "\x7f" or c == "\\" for c in base_url):
        raise ValueError("LLM_BASE_URL contains whitespace, control or backslash characters")
    if "#" in base_url or "?" in base_url:
        raise ValueError("LLM_BASE_URL must not contain a query or fragment")
    try:
        url = httpx.URL(base_url)
        raw_host = url.host  # decodes IDNA lazily: a bad label raises here, and its message echoes the hostname
    except (httpx.InvalidURL, ValueError):
        raise ValueError("LLM_BASE_URL is not a valid URL") from None
    if url.scheme not in ("http", "https"):
        raise ValueError("LLM_BASE_URL must use http or https")
    if url.userinfo:
        raise ValueError("LLM_BASE_URL must not embed credentials")
    host = raw_host.lower().rstrip(".")
    if not host:
        raise ValueError("LLM_BASE_URL has no host")
    if any(host == d or host.endswith("." + d) for d in BLOCKED_LLM_DOMAINS):
        raise ValueError("LLM_BASE_URL points at a host that is never allowed as an LLM endpoint")
    loopback = host in LOOPBACK_HOSTS
    if not loopback and not allow_remote:
        raise ValueError("LLM_BASE_URL must be a loopback address unless LLM_ALLOW_REMOTE=true")
    if api_key_set and not loopback and not allow_remote:  # defensive: a key must never ride to a non-loopback host
        raise ValueError("LLM_API_KEY needs a loopback endpoint or LLM_ALLOW_REMOTE=true")
    if "cloud" in model.lower() and not allow_remote:
        raise ValueError("LLM_MODEL looks like a cloud-relayed model; set LLM_ALLOW_REMOTE=true to accept that")
    return "loopback" if loopback else "remote"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ENV_FILES, env_file_encoding="utf-8", extra="ignore", hide_input_in_errors=True
    )

    app_env: Literal["dev", "test", "prod"] = "prod"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    # --- Postgres (application database) ---
    database_url: str = "postgresql://nkrag:nkrag@localhost:5432/nkrag"

    # --- Redis / ingestion ---
    redis_url: str = "redis://localhost:6379/0"
    ingest_mode: Literal["queue", "inline"] = "queue"

    # --- OpenFGA ---
    openfga_api_url: str = "http://localhost:8080"
    openfga_store_id: str | None = None
    openfga_authorization_model_id: str | None = None
    openfga_timeout_s: float = Field(default=3.0, ge=0.05, le=60)
    # Must equal the server's OPENFGA_LIST_OBJECTS_MAX_RESULTS: a result of this size means "possibly truncated".
    openfga_list_objects_max_results: int = Field(default=5000, ge=1)

    # --- Auth (ADR-0010) ---
    auth_dev_signing_key: SecretStr | None = None
    auth_issuer: str = "nkrag-dev"
    auth_audience: str = "nkrag-api"
    auth_token_ttl_s: int = Field(default=3600, ge=60)
    auth_token_max_lifetime_s: int = Field(default=86_400, ge=60)  # tokens claiming a longer life are rejected

    # --- Retrieval ---
    retrieval_strategy: Literal["prefilter", "postfilter"] = "prefilter"
    hnsw_ef_search_min: int = Field(default=100, ge=10, le=1000)
    exact_scan_max_chunks: int = Field(default=20_000, ge=0)  # allowed set this small → exact scan, recall 1.0
    postfilter_initial_multiplier: int = Field(default=4, ge=2)  # < 2 would never terminate
    postfilter_max_candidates: int = Field(default=2_000, ge=20)

    # --- Embeddings (ADR-0006) ---
    embedder: Literal["fastembed", "sentence-transformers", "hash"] = "fastembed"
    embedding_model: str = "BAAI/bge-small-en-v1.5"
    embedding_cache_dir: str = ".cache/models"

    # --- Chunking ---
    chunk_target_tokens: int = Field(default=350, ge=16, le=2_000)
    chunk_overlap_tokens: int = Field(default=50, ge=0)

    # --- Ingestion ---
    job_lease_s: int = Field(default=900, ge=60)  # a queued/running job older than this is presumed lost
    max_document_bytes: int = Field(default=20 * 1024 * 1024, ge=1024)

    # --- Postgres pool ---
    db_statement_timeout_ms: int = Field(default=10_000, ge=100)
    db_pool_timeout_s: float = Field(default=5.0, gt=0)

    # --- LLM (ADR-0007) ---
    llm_provider: Literal["stub", "openai_compat", "claude"] = "stub"
    # openai_compat: a local OpenAI-compatible server (Ollama, llama-server). Chunks only go where this points, and
    # check_llm_endpoint() refuses anything but loopback unless LLM_ALLOW_REMOTE=true.
    llm_base_url: str = "http://127.0.0.1:11434/v1"
    llm_model: str = "qwen3:4b-instruct-2507-q4_K_M"
    llm_api_key: SecretStr | None = None
    llm_timeout_s: float = Field(default=60.0, ge=1, le=600)
    llm_max_tokens: int = Field(default=400, ge=16, le=4096)
    llm_temperature: float = Field(default=0.0, ge=0, le=1)
    llm_seed: int = 0
    llm_json_mode: Literal["json_schema", "json_object", "none"] = "json_schema"
    llm_send_reasoning_effort: bool = True
    # None = effective 4 for a non-stub provider, unlimited for the stub (decided in core.services.assemble).
    llm_max_sources: int | None = Field(default=None, ge=1, le=20)
    llm_chunk_char_limit: int = Field(default=1800, ge=100, le=20_000)
    llm_context_tokens: int = Field(default=4096, ge=256)
    llm_require_citations: bool = False
    llm_mark_flagged: bool = True
    llm_max_concurrency: int = Field(default=1, ge=1, le=16)
    llm_queue_timeout_s: float = Field(default=10.0, gt=0, le=600)
    llm_allow_remote: bool = False
    anthropic_api_key: SecretStr | None = None
    anthropic_model: str = "claude-opus-5-5"

    # --- Prompt injection (classifier/RESULTS.md, FUTURE #9) ---
    # A model trained by `python -m classifier.train`; None = regex heuristic only. Operator-controlled path (pickle).
    injection_model_path: Path | None = None
    # Directory with one *.onnx, tokenizer.json and onnx_scorer.json (classifier/onnx_scorer.py); None = not used.
    injection_onnx_path: Path | None = None
    # True: chunks scoring >= 0.5 at ingest are quarantined, i.e. never passed to the LLM or cited.
    injection_quarantine: bool = False

    # --- Sources ---
    local_source_root: str = "sample_data"
    # Demo companies, one folder each, relative to the project root. The namespace starts the name of every company
    # database and OpenFGA store; 15 characters at most, so a store name stays within OpenFGA's limit of 64.
    companies_dir: str = "companies"
    companies_namespace: str = Field(default="nkrag", pattern=r"^[a-z][a-z0-9]{0,14}$")

    # --- Limits (THREAT_MODEL T16). Question length (2,000) and k (1-20) are fixed in api/schemas.py. ---
    max_request_body_bytes: int = Field(default=16_384, ge=1_024)

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_level(cls, v: object) -> object:
        return v.upper() if isinstance(v, str) else v

    @model_validator(mode="after")
    def _check(self) -> Settings:
        if self.chunk_overlap_tokens >= self.chunk_target_tokens:
            raise ValueError("CHUNK_OVERLAP_TOKENS must be smaller than CHUNK_TARGET_TOKENS")
        if self.app_env == "prod" and self.auth_dev_signing_key is not None:
            raise ValueError("AUTH_DEV_SIGNING_KEY must not be set when APP_ENV=prod")
        if self.auth_dev_signing_key is not None and len(self.auth_dev_signing_key.get_secret_value()) < 32:
            raise ValueError("AUTH_DEV_SIGNING_KEY must be at least 32 characters")
        check_llm_endpoint(
            self.llm_base_url,
            model=self.llm_model,
            api_key_set=self.llm_api_key is not None,
            allow_remote=self.llm_allow_remote,
        )
        return self

    @property
    def claude_enabled(self) -> bool:
        return self.llm_provider == "claude" and self.anthropic_api_key is not None


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
