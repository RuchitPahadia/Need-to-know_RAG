"""Wiring: build every service from Settings, or from explicit fakes in tests."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from uuid import UUID

from classifier.heuristic import HeuristicInjectionScorer
from classifier.learned import LearnedInjectionScorer, MaxScorer, Scorer
from classifier.onnx_scorer import OnnxSeqClsScorer
from core.answer import AnswerService
from core.authz import AuthzClient, OpenFGAAuthz
from core.config import Settings
from core.embedding import Embedder, build_embedder
from core.ingest import IngestService
from core.llm import LLM, StubLLM, build_llm
from core.retrieval import Retriever
from core.revocation import NotFound, RevocationService
from core.store import Store
from core.types import DocumentRecord, document_object

DEFAULT_LLM_MAX_SOURCES = 4  # k=10 x ~350 tokens overflows a 4k context window (plan D5)


@dataclass
class Services:
    settings: Settings
    store: Store
    authz: AuthzClient
    embedder: Embedder
    llm: LLM
    retriever: Retriever
    answers: AnswerService
    ingest: IngestService
    revocation: RevocationService

    async def viewable_document(self, user_id: str, doc_id: UUID) -> DocumentRecord:
        """A document the user may view, or NotFound: identical for missing and forbidden (THREAT_MODEL T6)."""
        allowed = await self.authz.batch_check(user_id, "viewer", [document_object(doc_id)])
        doc = await self.store.get_document_by_id(doc_id)
        if not allowed.get(document_object(doc_id)) or doc is None or doc.status != "active":
            raise NotFound("document")
        return doc


def build_scorer(settings: Settings) -> HeuristicInjectionScorer | MaxScorer:
    """Regex heuristic, max-combined with the learned model (INJECTION_MODEL_PATH) and the ONNX model
    (INJECTION_ONNX_PATH) when set, in that order. Fails at startup if a configured model is missing or invalid:
    a configured-but-absent detector must not silently degrade."""
    heuristic = HeuristicInjectionScorer()
    extra: list[Scorer] = []
    if settings.injection_model_path is not None:
        extra.append(LearnedInjectionScorer(settings.injection_model_path))
    if settings.injection_onnx_path is not None:
        extra.append(OnnxSeqClsScorer(settings.injection_onnx_path))
    return MaxScorer(heuristic, *extra) if extra else heuristic


def answer_limits(settings: Settings, llm: LLM) -> tuple[int | None, bool]:
    """(max_sources, require_citations) for this llm object (plan D5). Derived from the object, not from
    `settings.llm_provider`: the deterministic stub is never trimmed and never rejected for lacking citations,
    so the eval's main pass and every default test keep their numbers whatever LLM_* says."""
    if getattr(llm, "name", None) == StubLLM.name:
        return None, False
    return settings.llm_max_sources or DEFAULT_LLM_MAX_SOURCES, settings.llm_require_citations


def assemble(settings: Settings, store: Store, authz: AuthzClient, embedder: Embedder, llm: LLM) -> Services:
    max_sources, require_citations = answer_limits(settings, llm)
    retriever = Retriever(
        store,
        authz,
        embedder,
        strategy=settings.retrieval_strategy,
        postfilter_multiplier=settings.postfilter_initial_multiplier,
        postfilter_max_candidates=settings.postfilter_max_candidates,
    )
    return Services(
        settings=settings,
        store=store,
        authz=authz,
        embedder=embedder,
        llm=llm,
        retriever=retriever,
        answers=AnswerService(
            retriever,
            llm,
            store,
            quarantine=settings.injection_quarantine,
            max_sources=max_sources,
            require_citations=require_citations,
        ),
        ingest=IngestService(
            store,
            authz,
            embedder,
            build_scorer(settings),
            chunk_target_tokens=settings.chunk_target_tokens,
            chunk_overlap_tokens=settings.chunk_overlap_tokens,
            job_lease_s=settings.job_lease_s,
        ),
        revocation=RevocationService(store, authz),
    )


@asynccontextmanager
async def open_services(
    settings: Settings,
    *,
    need_llm: bool = True,
    embedder: Embedder | None = None,
    llm: LLM | None = None,
    pool_max_size: int | None = None,
) -> AsyncIterator[Services]:
    """Real backends: Postgres + OpenFGA. Requires OPENFGA_STORE_ID / OPENFGA_AUTHORIZATION_MODEL_ID.
    `need_llm=False` (CLI, worker): never construct the LLM client, so no API key is needed or read.
    An `embedder` or `llm` passed in is shared by the caller: it is used as it is and not closed here."""
    from core.store_pg import PgStore

    if not settings.openfga_store_id or not settings.openfga_authorization_model_id:
        raise RuntimeError("OPENFGA_STORE_ID and OPENFGA_AUTHORIZATION_MODEL_ID must be set (run `nkrag init-authz`)")
    store = await PgStore.open(
        settings.database_url,
        ef_search_min=settings.hnsw_ef_search_min,
        exact_scan_max_chunks=settings.exact_scan_max_chunks,
        statement_timeout_ms=settings.db_statement_timeout_ms,
        pool_timeout_s=settings.db_pool_timeout_s,
        **({} if pool_max_size is None else {"max_size": pool_max_size}),
    )
    authz = OpenFGAAuthz(
        settings.openfga_api_url,
        settings.openfga_store_id,
        settings.openfga_authorization_model_id,
        timeout_s=settings.openfga_timeout_s,
        list_max_results=settings.openfga_list_objects_max_results,
    )
    built: LLM | None = None
    try:
        if llm is None:
            llm = built = build_llm(settings) if need_llm else StubLLM()
        yield assemble(settings, store, authz, embedder or build_embedder(settings), llm)
    finally:
        try:
            # The provider owns an HTTP client (openai_compat); close it so the event loop shuts down cleanly.
            aclose = getattr(built, "aclose", None)
            if aclose is not None:
                await aclose()
        finally:
            await authz.close()
            await store.close()
