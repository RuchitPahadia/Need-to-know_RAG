"""Authorization client (ADR-0004). Every failure raises `AuthzUnavailable`, so callers fail closed.

Query-path reads use HIGHER_CONSISTENCY, which bypasses OpenFGA's caches, so a revocation applies to
the very next query (THREAT_MODEL T2). Nothing here caches permissions.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Protocol, cast
from uuid import UUID

from core.types import RelTuple, ViewableDocuments, user_subject

HIGHER_CONSISTENCY = {"consistency": "HIGHER_CONSISTENCY"}
_WRITE_BATCH = 100  # OpenFGA's per-request tuple limit


class AuthzUnavailable(Exception):
    """The authorization service failed or timed out. Never fall back to unfiltered behaviour."""


class AuthzClient(Protocol):
    async def list_viewable_documents(self, user_id: str) -> ViewableDocuments: ...

    async def batch_check(self, user_id: str, relation: str, objects: Sequence[str]) -> dict[str, bool]: ...

    async def check(self, subject: str, relation: str, obj: str) -> bool: ...

    async def read_tuples(self, obj: str) -> set[RelTuple]:
        """All tuples whose object is `obj`; `obj` may be a bare type like 'group:'."""
        ...

    async def write(self, *, writes: Sequence[RelTuple] = (), deletes: Sequence[RelTuple] = ()) -> None: ...

    async def ping(self) -> None: ...


def _parse_document_ids(objects: Sequence[str]) -> frozenset[UUID]:
    ids: set[UUID] = set()
    for obj in objects:
        _, _, raw = obj.partition(":")
        try:
            ids.add(UUID(raw))
        except ValueError:
            continue  # not one of ours (e.g. test fixtures with readable ids)
    return frozenset(ids)


class OpenFGAAuthz:
    def __init__(
        self,
        api_url: str,
        store_id: str,
        model_id: str,
        *,
        timeout_s: float = 3.0,
        list_max_results: int = 5000,
    ) -> None:
        from openfga_sdk.client import ClientConfiguration, OpenFgaClient

        self._list_max = list_max_results
        self._client = OpenFgaClient(
            ClientConfiguration(
                api_url=api_url,
                store_id=store_id,
                authorization_model_id=model_id,
                timeout_millisec=int(timeout_s * 1000),
            )
        )

    async def close(self) -> None:
        await cast(Any, self._client).close()

    async def list_viewable_documents(self, user_id: str) -> ViewableDocuments:
        from openfga_sdk.client.models import ClientListObjectsRequest

        try:
            resp: Any = await self._client.list_objects(
                ClientListObjectsRequest(user=user_subject(user_id), relation="viewer", type="document"),
                options=dict(HIGHER_CONSISTENCY),
            )
        except Exception as exc:
            raise AuthzUnavailable("list_objects failed") from exc
        objects = list(resp.objects or [])
        return ViewableDocuments(ids=_parse_document_ids(objects), truncated=len(objects) >= self._list_max)

    async def batch_check(self, user_id: str, relation: str, objects: Sequence[str]) -> dict[str, bool]:
        from openfga_sdk.client.models import ClientBatchCheckItem, ClientBatchCheckRequest

        if not objects:
            return {}
        unique = list(dict.fromkeys(objects))
        items = [
            ClientBatchCheckItem(user=user_subject(user_id), relation=relation, object=o, correlation_id=str(i))
            for i, o in enumerate(unique)
        ]
        try:
            resp: Any = await self._client.batch_check(
                ClientBatchCheckRequest(checks=items), options=dict(HIGHER_CONSISTENCY)
            )
        except Exception as exc:
            raise AuthzUnavailable("batch_check failed") from exc
        result = dict.fromkeys(unique, False)  # anything missing or errored stays False (fail closed)
        for single in resp.result:
            if single.error is None and single.allowed:
                result[unique[int(single.correlation_id)]] = True
        return result

    async def check(self, subject: str, relation: str, obj: str) -> bool:
        from openfga_sdk.client.models import ClientCheckRequest

        try:
            resp: Any = await self._client.check(
                ClientCheckRequest(user=subject, relation=relation, object=obj),
                options=dict(HIGHER_CONSISTENCY),
            )
        except Exception as exc:
            raise AuthzUnavailable("check failed") from exc
        return bool(resp.allowed)

    async def read_tuples(self, obj: str) -> set[RelTuple]:
        from openfga_sdk.models.read_request_tuple_key import ReadRequestTupleKey

        out: set[RelTuple] = set()
        token: str | None = None
        try:
            while True:
                opts: dict[str, Any] = {"page_size": 100, **HIGHER_CONSISTENCY}
                if token:
                    opts["continuation_token"] = token
                # OpenFGA rejects a type-only object ("group:") without a user, so a by-type read is a
                # full read filtered here. O(all tuples): fine for the skeleton, see docs/STATUS.md.
                type_only = obj.endswith(":")
                key: Any = None if type_only else cast(Any, ReadRequestTupleKey)(object=obj)
                resp: Any = await self._client.read(key, options=opts)
                for t in resp.tuples or []:
                    if type_only and not t.key.object.startswith(obj):
                        continue
                    out.add(RelTuple(t.key.user, t.key.relation, t.key.object))
                token = resp.continuation_token or None
                if not token:
                    return out
        except Exception as exc:
            raise AuthzUnavailable("read failed") from exc

    async def write(self, *, writes: Sequence[RelTuple] = (), deletes: Sequence[RelTuple] = ()) -> None:
        from openfga_sdk.client.models import ClientTuple, ClientWriteRequest
        from openfga_sdk.client.models.write_conflict_opts import (
            ClientWriteRequestOnDuplicateWrites,
            ClientWriteRequestOnMissingDeletes,
            ConflictOptions,
        )

        conflict = ConflictOptions(
            on_duplicate_writes=ClientWriteRequestOnDuplicateWrites.IGNORE,
            on_missing_deletes=ClientWriteRequestOnMissingDeletes.IGNORE,
        )

        def as_client(ts: Sequence[RelTuple]) -> list[ClientTuple]:
            return [ClientTuple(user=t.user, relation=t.relation, object=t.object) for t in ts]

        try:
            # Deletes go first and in their own requests: a failure part-way leaves us more restrictive.
            dl = sorted(deletes)
            for i in range(0, len(dl), _WRITE_BATCH):
                await self._client.write(
                    ClientWriteRequest(deletes=as_client(dl[i : i + _WRITE_BATCH])),
                    options=cast(Any, {"conflict": conflict}),
                )
            wr = sorted(writes)
            for i in range(0, len(wr), _WRITE_BATCH):
                await self._client.write(
                    ClientWriteRequest(writes=as_client(wr[i : i + _WRITE_BATCH])),
                    options=cast(Any, {"conflict": conflict}),
                )
        except Exception as exc:
            raise AuthzUnavailable("write failed") from exc

    async def ping(self) -> None:
        try:
            await self._client.read_authorization_model()
        except Exception as exc:
            raise AuthzUnavailable("openfga unreachable") from exc


class InMemoryAuthz:
    """Test double implementing the same semantics as authz/model.fga (checked against it in tests)."""

    def __init__(self) -> None:
        self.tuples: set[RelTuple] = set()
        self.fail = False
        self.list_max_results = 5000

    def _guard(self) -> None:
        if self.fail:
            raise AuthzUnavailable("simulated outage")

    def _member(self, subject: str, group_obj: str, seen: frozenset[str]) -> bool:
        if group_obj in seen:
            return False
        for t in self.tuples:
            if t.object == group_obj and t.relation == "member" and self._matches(t.user, subject, seen | {group_obj}):
                return True
        return False

    def _matches(self, tuple_user: str, subject: str, seen: frozenset[str] = frozenset()) -> bool:
        if tuple_user == subject:
            return True
        if tuple_user == "user:*":
            return subject.startswith("user:")
        if tuple_user.endswith("#member"):
            return self._member(subject, tuple_user.removesuffix("#member"), seen)
        return False

    def _viewer(self, subject: str, obj: str, seen: frozenset[str]) -> bool:
        if obj in seen:
            return False
        for t in self.tuples:
            if t.object != obj:
                continue
            if t.relation == "viewer" and self._matches(t.user, subject):
                return True
            if t.relation == "owner" and t.user == subject:
                return True
            if t.relation == "parent" and self._viewer(subject, t.user, seen | {obj}):
                return True
        return False

    def _check(self, subject: str, relation: str, obj: str) -> bool:
        if relation == "viewer":
            return self._viewer(subject, obj, frozenset())
        if relation == "member":
            return self._member(subject, obj, frozenset())
        return any(t.object == obj and t.relation == relation and t.user == subject for t in self.tuples)

    async def list_viewable_documents(self, user_id: str) -> ViewableDocuments:
        self._guard()
        docs = sorted({t.object for t in self.tuples if t.object.startswith("document:")})
        allowed = [d for d in docs if self._check(user_subject(user_id), "viewer", d)]
        return ViewableDocuments(
            ids=_parse_document_ids(allowed[: self.list_max_results]),
            truncated=len(allowed) >= self.list_max_results,
        )

    async def batch_check(self, user_id: str, relation: str, objects: Sequence[str]) -> dict[str, bool]:
        self._guard()
        return {o: self._check(user_subject(user_id), relation, o) for o in objects}

    async def check(self, subject: str, relation: str, obj: str) -> bool:
        self._guard()
        return self._check(subject, relation, obj)

    async def read_tuples(self, obj: str) -> set[RelTuple]:
        self._guard()
        if obj.endswith(":"):
            return {t for t in self.tuples if t.object.startswith(obj)}
        return {t for t in self.tuples if t.object == obj}

    async def write(self, *, writes: Sequence[RelTuple] = (), deletes: Sequence[RelTuple] = ()) -> None:
        self._guard()
        self.tuples -= set(deletes)
        self.tuples |= set(writes)

    async def ping(self) -> None:
        self._guard()
