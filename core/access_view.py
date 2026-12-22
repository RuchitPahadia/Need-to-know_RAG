"""Who can open what: the people, documents, access and `via` of any `AuthzClient` plus document records.

The demo board and the check before a company is opened both show this, so they cannot disagree.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Sequence
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

from core.acl import ADMIN_OBJECT
from core.authz import AuthzClient
from core.types import DocumentRecord, RelTuple, document_object, user_subject

Via = Literal["everyone", "direct", "group", "folder"]


class Person(BaseModel):
    id: str
    admin: bool
    groups: list[str]


class BoardDocument(BaseModel):
    id: UUID
    title: str
    path: str


class Access(BaseModel):
    user_id: str
    document_id: UUID
    via: list[Via]


class AccessView(BaseModel):
    people: list[Person]
    documents: list[BoardDocument]
    access: list[Access]


def _via(user: str, tuples: set[RelTuple], folders: dict[str, bool], member_of: dict[str, bool]) -> list[Via]:
    """Every path that holds now. It only explains: the batch check on the document decides access."""
    grants = [t.user for t in tuples if t.relation == "viewer"]
    paths: list[Via] = []
    if "user:*" in grants:
        paths.append("everyone")
    if any(t.user == user_subject(user) and t.relation in ("viewer", "owner") for t in tuples):
        paths.append("direct")
    if any(g.endswith("#member") and member_of.get(g.removesuffix("#member"), False) for g in grants):
        paths.append("group")
    if any(t.relation == "parent" and folders.get(t.user, False) for t in tuples):
        paths.append("folder")
    return paths


async def build_access_view(
    authz: AuthzClient, records: Iterable[DocumentRecord], manifest_users: Sequence[str]
) -> AccessView:
    """Active people (manifest order, admins last) and active documents (most readers first)."""
    system, group_tuples, doc_tuples = await asyncio.gather(
        authz.read_tuples("system:"),
        authz.read_tuples("group:"),
        authz.read_tuples("document:"),
    )
    active = {t.user for t in system if t.object == ADMIN_OBJECT and t.relation == "active"}
    admins = {t.user for t in system if t.object == ADMIN_OBJECT and t.relation == "admin"} & active
    manifest = {user_subject(u): i for i, u in enumerate(manifest_users)}
    subjects = sorted(active, key=lambda s: (s in admins, manifest.get(s, len(manifest)), s))
    ids = [s.partition(":")[2] for s in subjects]

    docs = [d for d in records if d.status == "active"]
    objects = [document_object(d.id) for d in docs]
    by_object: dict[str, set[RelTuple]] = {o: set() for o in objects}
    for t in doc_tuples:
        if t.object in by_object:
            by_object[t.object].add(t)
    tuples = [t for ts in by_object.values() for t in ts]
    folders = sorted({t.user for t in tuples if t.relation == "parent"})
    granted_groups = sorted({t.user.removesuffix("#member") for t in tuples if t.user.endswith("#member")})

    async def person(user: str) -> tuple[dict[str, bool], dict[str, bool]]:
        viewable, member_of = await asyncio.gather(
            authz.batch_check(user, "viewer", [*objects, *folders]),
            authz.batch_check(user, "member", granted_groups),
        )
        return viewable, member_of

    checks = await asyncio.gather(*(person(u) for u in ids))

    access: dict[str, list[Access]] = {o: [] for o in objects}
    for user, (viewable, member_of) in zip(ids, checks, strict=True):
        for doc, obj in zip(docs, objects, strict=True):
            if viewable.get(obj, False):
                access[obj].append(
                    Access(user_id=user, document_id=doc.id, via=_via(user, by_object[obj], viewable, member_of))
                )
    docs = sorted(docs, key=lambda d: (-len(access[document_object(d.id)]), d.title, d.source_doc_id))

    return AccessView(
        people=[
            Person(
                id=user,
                admin=subject in admins,
                groups=sorted(
                    t.object.partition(":")[2] for t in group_tuples if t.user == subject and t.relation == "member"
                ),
            )
            for user, subject in zip(ids, subjects, strict=True)
        ],
        documents=[BoardDocument(id=d.id, title=d.title, path=d.source_doc_id) for d in docs],
        access=[a for d in docs for a in access[document_object(d.id)]],
    )
