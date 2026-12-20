"""Turn source-declared ACLs into OpenFGA tuples, apply admin overrides, and diff against current state.

Pure functions: the ordering rules (revocations first, grants last) live in `core.ingest`.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from dataclasses import dataclass
from uuid import UUID

from core.types import AclSpec, Principals, RelTuple, document_object

ADMIN_OBJECT = "system:global"


def document_tuples(doc_id: UUID, acl: AclSpec) -> set[RelTuple]:
    obj = document_object(doc_id)
    tuples = {RelTuple(v, "viewer", obj) for v in acl.viewers}
    tuples |= {RelTuple(o, "owner", obj) for o in acl.owners}
    if acl.folder:
        tuples.add(RelTuple(acl.folder, "parent", obj))
    return tuples


def principal_tuples(p: Principals) -> set[RelTuple]:
    """Tuples for groups, folders, active users and admins (everything except documents)."""
    tuples: set[RelTuple] = set()
    for group, members in p.groups.items():
        tuples |= {RelTuple(m, "member", f"group:{group}") for m in members}
    for folder in p.folders.values():
        tuples |= {RelTuple(v, "viewer", folder.object) for v in folder.viewers}
        tuples |= {RelTuple(o, "owner", folder.object) for o in folder.owners}
        if folder.parent:
            tuples.add(RelTuple(folder.parent, "parent", folder.object))
    tuples |= {RelTuple(f"user:{u}", "active", ADMIN_OBJECT) for u in p.users}
    tuples |= {RelTuple(f"user:{a}", "admin", ADMIN_OBJECT) for a in p.admins}
    return tuples


def apply_overrides(desired: set[RelTuple], overrides: set[RelTuple]) -> set[RelTuple]:
    """Drop tuples an admin revoked; the source may still grant them until someone fixes it there."""
    return desired - overrides


def stale_overrides(raw_desired: set[RelTuple], overrides: set[RelTuple], objects: set[str]) -> set[RelTuple]:
    """Overrides on these objects that the source no longer grants: they have done their job."""
    return {o for o in overrides if o.object in objects and o not in raw_desired}


def acl_hash(tuples: Iterable[RelTuple]) -> str:
    h = hashlib.sha256()
    for t in sorted(tuples):
        h.update(f"{t.user}|{t.relation}|{t.object}\n".encode())
    return h.hexdigest()


@dataclass(frozen=True)
class TupleDiff:
    to_delete: frozenset[RelTuple]
    to_write: frozenset[RelTuple]

    @property
    def empty(self) -> bool:
        return not self.to_delete and not self.to_write


def diff(current: set[RelTuple], desired: set[RelTuple]) -> TupleDiff:
    return TupleDiff(to_delete=frozenset(current - desired), to_write=frozenset(desired - current))
