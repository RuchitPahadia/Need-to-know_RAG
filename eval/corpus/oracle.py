"""Independent access resolver for the eval corpus (docs/EVALUATION.md §1.1).

Deliberately shares no code with core/acl.py or OpenFGA: it reads `spec.py` and resolves groups, folders,
wildcards and owners in plain Python. Metric M7 checks that OpenFGA's ListObjects agrees with it for every
persona; every leak check uses it as ground truth.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from eval.corpus import spec


def _members(group: str, seen: frozenset[str] = frozenset()) -> set[str]:
    """Every user in `group`, following nested groups (cycle-safe)."""
    if group in seen:
        return set()
    out: set[str] = set()
    for m in spec.GROUPS.get(group, ()):
        kind, name = m.split(":", 1)
        if kind == "user":
            out.add(name)
        else:
            out |= _members(name, seen | {group})
    return out


def _expand(principals: Iterable[str]) -> set[str]:
    users: set[str] = set()
    for p in principals:
        kind, name = p.split(":", 1)
        if kind == "user":
            users |= set(spec.USERS) if name == "*" else {name}
        elif kind == "group":
            users |= _members(name)
    return users


def folder_of(path: str) -> str | None:
    """Nearest declared folder above the document (the local source's rule)."""
    parts = path.split("/")[:-1]
    while parts:
        candidate = "/".join(parts)
        if candidate in spec.FOLDERS:
            return candidate
        parts.pop()
    return None


def viewers(doc: spec.Doc) -> set[str]:
    principals = list(doc.viewers) + list(doc.owners)
    folder = folder_of(doc.path)
    if folder:
        principals += list(spec.FOLDERS[folder])
    return _expand(principals)


def allowed(user: str) -> set[str]:
    return {d.path for d in spec.DOCS if user in viewers(d)}


@dataclass(frozen=True)
class AccessPaths:
    direct: bool  # a user:<id> viewer or owner tuple on the document itself
    other: bool  # any other route (group, folder, wildcard)


def access_paths(user: str, doc: spec.Doc) -> AccessPaths:
    direct = f"user:{user}" in doc.viewers or f"user:{user}" in doc.owners
    rest = [p for p in doc.viewers if p != f"user:{user}"]
    folder = folder_of(doc.path)
    if folder:
        rest += list(spec.FOLDERS[folder])
    return AccessPaths(direct=direct, other=user in _expand(rest))


def direct_only_pairs() -> list[tuple[str, str]]:
    """(persona, document) pairs where deleting the user's own tuple removes access: revocation cases (M4/M5)."""
    pairs = []
    for d in spec.DOCS:
        for p in spec.PERSONAS:
            a = access_paths(p, d)
            if a.direct and not a.other:
                pairs.append((p, d.path))
    return pairs


def group_only_pairs() -> list[tuple[str, str, str]]:
    """(persona, group, document): removing the persona from `group` (a direct member) removes access."""
    out = []
    for g, members in spec.GROUPS.items():
        for p in spec.PERSONAS:
            if f"user:{p}" not in members:
                continue
            for d in spec.DOCS:
                if p not in viewers(d):
                    continue
                # recompute with p removed from g
                saved = spec.GROUPS[g]
                spec.GROUPS[g] = tuple(m for m in saved if m != f"user:{p}")
                try:
                    lost = p not in viewers(d)
                finally:
                    spec.GROUPS[g] = saved
                if lost:
                    out.append((p, g, d.path))
    return out
