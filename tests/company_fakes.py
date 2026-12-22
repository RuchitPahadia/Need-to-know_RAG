"""An in-memory `CompanyBackend`, for testing what hosts companies without Postgres or OpenFGA."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from core.authz import InMemoryAuthz
from core.company_stack import CompanyBackend, OpenCompany, company_settings
from core.config import Settings
from core.embedding import Embedder, HashEmbedder
from core.llm import LLM, StubLLM
from core.services import assemble
from core.store import MemoryStore


@dataclass
class Stored:
    store: MemoryStore
    authz: InMemoryAuthz
    store_id: str


class MemoryCompanyBackend(CompanyBackend):
    """Data stays across close and open until `delete`, as the databases and stores do.

    `data[slug]` is there to inspect or break (`data[slug].authz.fail = True`); `fail_delete` makes delete raise.
    """

    def __init__(self, settings: Settings, *, embedder: Embedder | None = None, llm: LLM | None = None) -> None:
        self.settings = settings
        self.embedder = embedder or HashEmbedder()
        self.llm = llm or StubLLM()
        self.data: dict[str, Stored] = {}
        self.open_slugs: list[str] = []
        self.fail_delete = False
        self._stores = 0

    def _store_id(self) -> str:
        self._stores += 1
        return f"store-{self._stores}"

    def forget_authz(self, slug: str) -> None:
        """What a restart of an in-memory OpenFGA does: a new, empty store. The database stays."""
        self.data[slug].authz = InMemoryAuthz()
        self.data[slug].store_id = self._store_id()

    async def stored_slugs(self) -> set[str]:
        return set(self.data)

    async def open(self, slug: str, root: Path) -> OpenCompany:
        kept = self.data.get(slug) or Stored(MemoryStore(), InMemoryAuthz(), self._store_id())
        settings = company_settings(self.settings, slug, root, store_id=kept.store_id, model_id="model")
        self.data[slug] = kept
        self.open_slugs.append(slug)

        async def close() -> None:
            self.open_slugs.remove(slug)

        return OpenCompany(assemble(settings, kept.store, kept.authz, self.embedder, self.llm), close)

    async def delete(self, slug: str) -> None:
        if self.fail_delete:
            raise RuntimeError("delete failed")
        self.data.pop(slug, None)
