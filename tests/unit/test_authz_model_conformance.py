"""InMemoryAuthz must agree with authz/model.fga on the model's own test file.

The same YAML runs against real OpenFGA via `fga model test` (CI job authz-model), so if the fake drifts
from the model, this test fails rather than the invariant suite silently passing on wrong semantics.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from core.authz import InMemoryAuthz
from core.types import RelTuple

SPEC = yaml.safe_load((Path(__file__).resolve().parents[2] / "authz" / "model.fga.yaml").read_text("utf-8"))


async def _authz() -> InMemoryAuthz:
    authz = InMemoryAuthz()
    await authz.write(writes=[RelTuple(t["user"], t["relation"], t["object"]) for t in SPEC["tuples"]])
    return authz


def _cases(kind: str) -> list[Any]:
    out = []
    for test in SPEC["tests"]:
        for i, case in enumerate(test.get(kind, [])):
            out.append(pytest.param(case, id=f"{test['name']}#{i}"))
    return out


@pytest.mark.parametrize("case", _cases("check"))
async def test_check_matches_model(case: dict[str, Any]) -> None:
    authz = await _authz()
    for relation, expected in case["assertions"].items():
        got = await authz.check(case["user"], relation, case["object"])
        assert got is expected, f"{case['user']} {relation} {case['object']}"


@pytest.mark.parametrize("case", _cases("list_objects"))
async def test_list_objects_matches_model(case: dict[str, Any]) -> None:
    authz = await _authz()
    for relation, expected in case["assertions"].items():
        assert case["type"] == "document", "fake only lists documents"
        assert relation == "viewer", "fake only lists viewable documents"
        objects = [t.object for t in authz.tuples if t.object.startswith("document:")]
        got = {o for o in set(objects) if await authz.check(case["user"], relation, o)}
        assert got == set(expected)
