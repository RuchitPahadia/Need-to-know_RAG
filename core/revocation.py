"""Admin revocation (ARCHITECTURE §7, US-4/US-5).

A revoke deletes the granting tuples in OpenFGA (effective on the next query, since no permission
cache exists), records an `acl_overrides` row so the next sync cannot re-grant it, writes an
`acl_events` audit row, and reports whether the user still has access by another path.
Only revocation is exposed; grants come from the source system (THREAT_MODEL T14).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from core.acl import ADMIN_OBJECT
from core.authz import AuthzClient
from core.logging import get_logger
from core.store import AclEvent, Store
from core.types import RelTuple, document_object, user_subject, valid_id

log = get_logger(__name__)

AccessPath = Literal["none", "company-wide", "folder", "group"]


class NotAdmin(Exception):
    pass


class NotFound(Exception):
    pass


@dataclass(frozen=True)
class RevokeResult:
    revoked: bool  # a granting tuple existed and was deleted
    still_has_access: bool
    access_path: AccessPath
    note: str


SOURCE_NOTE = (
    "Also remove the grant in the source system (acl.yaml / sharing settings); until then sync will not re-grant it."
)


class RevocationService:
    def __init__(self, store: Store, authz: AuthzClient) -> None:
        self.store = store
        self.authz = authz

    async def require_admin(self, actor: str) -> None:
        if not await self.authz.check(user_subject(actor), "admin", ADMIN_OBJECT):
            raise NotAdmin(actor)

    async def revoke_document(
        self, actor: str, user_id: str, document_id: UUID, *, check_admin: bool = True
    ) -> RevokeResult:
        if check_admin:
            await self.require_admin(actor)
        if not valid_id(user_id) or await self.store.get_document_by_id(document_id) is None:
            raise NotFound("document or user")
        obj = document_object(document_id)
        subject = user_subject(user_id)
        granting = {
            t for t in await self.authz.read_tuples(obj) if t.user == subject and t.relation in ("viewer", "owner")
        }
        await self.authz.write(deletes=sorted(granting))
        for rel in ("viewer", "owner"):
            await self.store.add_override(RelTuple(subject, rel, obj), actor)
        return await self._finish(actor, "revoke_user_document", subject, obj, revoked=bool(granting))

    async def remove_group_member(
        self, actor: str, user_id: str, group: str, *, check_admin: bool = True
    ) -> RevokeResult:
        if check_admin:
            await self.require_admin(actor)
        if not valid_id(user_id) or not valid_id(group):
            raise NotFound("group or user")
        t = RelTuple(user_subject(user_id), "member", f"group:{group}")
        existed = t in await self.authz.read_tuples(f"group:{group}")
        await self.authz.write(deletes=[t])
        await self.store.add_override(t, actor)
        return await self._finish(actor, "remove_group_member", t.user, t.object, revoked=existed)

    async def _finish(self, actor: str, action: str, subject: str, obj: str, *, revoked: bool) -> RevokeResult:
        relation = "member" if obj.startswith("group:") else "viewer"
        still = await self.authz.check(subject, relation, obj)
        path: AccessPath = await self._access_path(subject, obj) if still else "none"
        await self.store.insert_acl_event(AclEvent(actor, action, subject, obj, still))
        log.info("acl_revoked", actor=actor, action=action, subject=subject, object=obj, still_has_access=still)
        return RevokeResult(revoked=revoked, still_has_access=still, access_path=path, note=SOURCE_NOTE)

    async def _access_path(self, subject: str, obj: str) -> AccessPath:
        tuples = await self.authz.read_tuples(obj)
        if any(t.user == "user:*" for t in tuples):
            return "company-wide"
        for t in tuples:
            if t.relation == "parent" and await self.authz.check(subject, "viewer", t.user):
                return "folder"
        return "group"
