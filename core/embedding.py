"""Embedders (ADR-0006). All return L2-normalised float32 vectors of length `dim`."""

from __future__ import annotations

import hashlib
import itertools
import re
from collections.abc import Sequence
from typing import Any, Protocol

import numpy as np
import numpy.typing as npt

from core.config import EMBEDDING_DIM, Settings

Vector = npt.NDArray[np.float32]

# bge-*-v1.5 retrieval instruction: added to queries only, never to passages.
BGE_QUERY_PREFIX = "Represent this sentence for searching relevant passages: "


class Embedder(Protocol):
    model_name: str
    dim: int

    def embed_documents(self, texts: Sequence[str]) -> list[Vector]: ...

    def embed_query(self, text: str) -> Vector: ...


def _normalise(v: npt.NDArray[Any], dim: int) -> Vector:
    arr = np.asarray(v, dtype=np.float32).reshape(-1)
    if arr.shape[0] != dim:
        raise ValueError(f"expected a {dim}-d embedding, got {arr.shape[0]}")
    if not np.all(np.isfinite(arr)):
        raise ValueError("embedding contains non-finite values")
    norm = float(np.linalg.norm(arr))
    if norm <= 1e-12:
        raise ValueError("embedding has no usable magnitude")
    out: Vector = (arr / np.float32(norm)).astype(np.float32)
    return out


class FastEmbedEmbedder:
    """bge-small-en-v1.5 via ONNX Runtime. The model loads lazily on first use (~130 MB download, cached)."""

    def __init__(self, model_name: str, cache_dir: str | None = None) -> None:
        self.model_name = model_name
        self.dim = EMBEDDING_DIM
        self._cache_dir = cache_dir
        self._model: Any = None

    def _load(self) -> Any:
        if self._model is None:
            from fastembed import TextEmbedding

            self._model = TextEmbedding(model_name=self.model_name, cache_dir=self._cache_dir)
        return self._model

    def embed_documents(self, texts: Sequence[str]) -> list[Vector]:
        if not texts:
            return []
        return [_normalise(v, self.dim) for v in self._load().embed(list(texts), batch_size=32)]

    def embed_query(self, text: str) -> Vector:
        (v,) = list(self._load().embed([BGE_QUERY_PREFIX + text]))
        return _normalise(v, self.dim)


class SentenceTransformerEmbedder:
    """Optional comparison runtime (`uv sync --extra torch`)."""

    def __init__(self, model_name: str) -> None:
        from sentence_transformers import SentenceTransformer

        self.model_name = model_name
        self.dim = EMBEDDING_DIM
        self._model = SentenceTransformer(model_name)

    def embed_documents(self, texts: Sequence[str]) -> list[Vector]:
        out = self._model.encode(list(texts), normalize_embeddings=True)
        return [_normalise(v, self.dim) for v in out]

    def embed_query(self, text: str) -> Vector:
        return _normalise(self._model.encode(BGE_QUERY_PREFIX + text, normalize_embeddings=True), self.dim)


_TOKEN_RE = re.compile(r"[a-z0-9]+")


class HashEmbedder:
    """Deterministic feature-hashing embedder for tests: lexical similarity, no model download.

    Unigrams and bigrams are hashed into `dim` buckets with a sign bit. Not semantic, but texts that
    share words score higher, which is enough for retrieval and permission tests to be meaningful.
    """

    def __init__(self, dim: int = EMBEDDING_DIM) -> None:
        self.model_name = "hash-embedder-v1"
        self.dim = dim

    def _vec(self, text: str) -> Vector:
        tokens = _TOKEN_RE.findall(text.lower())
        feats = tokens + [f"{a}_{b}" for a, b in itertools.pairwise(tokens)]
        v = np.zeros(self.dim, dtype=np.float32)
        for f in feats:
            h = int.from_bytes(hashlib.blake2b(f.encode(), digest_size=8).digest(), "little")
            v[h % self.dim] += 1.0 if (h >> 63) & 1 else -1.0
        if not np.any(v):
            v[0] = 1.0  # empty/stopword-only text: a fixed, valid direction
        return _normalise(v, self.dim)

    def embed_documents(self, texts: Sequence[str]) -> list[Vector]:
        return [self._vec(t) for t in texts]

    def embed_query(self, text: str) -> Vector:
        return self._vec(text)


def build_embedder(settings: Settings) -> Embedder:
    if settings.embedder == "hash":
        return HashEmbedder()
    if settings.embedder == "sentence-transformers":
        return SentenceTransformerEmbedder(settings.embedding_model)
    return FastEmbedEmbedder(settings.embedding_model, cache_dir=settings.embedding_cache_dir)
