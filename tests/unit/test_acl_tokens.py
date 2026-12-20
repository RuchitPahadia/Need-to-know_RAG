from __future__ import annotations

import time
from uuid import UUID

import jwt
import pytest

from core.acl import acl_hash, apply_overrides, diff, document_tuples, stale_overrides
from core.config import Settings
from core.tokens import InvalidToken, mint, verify
from core.types import AclSpec, RelTuple
from tests.conftest import TEST_KEY, make_settings

DOC = UUID(int=7)


def test_document_tuples() -> None:
    acl = AclSpec(viewers=frozenset({"group:hr#member"}), owners=frozenset({"user:hana"}), folder="folder:local.hr")
    assert document_tuples(DOC, acl) == {
        RelTuple("group:hr#member", "viewer", f"document:{DOC}"),
        RelTuple("user:hana", "owner", f"document:{DOC}"),
        RelTuple("folder:local.hr", "parent", f"document:{DOC}"),
    }


def test_diff_and_hash_are_order_independent() -> None:
    a = RelTuple("user:a", "viewer", "document:x")
    b = RelTuple("user:b", "viewer", "document:x")
    d = diff({a}, {b})
    assert d.to_delete == {a}
    assert d.to_write == {b}
    assert acl_hash([a, b]) == acl_hash([b, a])
    assert acl_hash([a]) != acl_hash([b])


def test_overrides_remove_grants_and_clear_when_source_agrees() -> None:
    a = RelTuple("user:a", "viewer", "document:x")
    b = RelTuple("user:b", "viewer", "document:x")
    assert apply_overrides({a, b}, {a}) == {b}
    assert stale_overrides({a, b}, {a}, {"document:x"}) == set()  # source still grants: keep the override
    assert stale_overrides({b}, {a}, {"document:x"}) == {a}  # source fixed: override is stale


def test_token_round_trip(settings: Settings) -> None:
    assert verify(mint("eli", settings), settings) == "eli"


@pytest.mark.parametrize(
    "tamper",
    [
        lambda t: t[:-2] + ("AA" if not t.endswith("AA") else "BB"),  # bad signature
        lambda t: jwt.encode({"sub": "eli"}, key=None, algorithm="none"),  # alg: none
        lambda t: jwt.encode(
            {"sub": "hana", "iss": "nkrag-dev", "aud": "nkrag", "exp": int(time.time()) + 60, "iat": int(time.time())},
            "wrong-key-0123456789-abcdefghijklmnopqrstuv",
            algorithm="HS256",
        ),
    ],
)
def test_forged_tokens_are_rejected(settings: Settings, tamper: object) -> None:
    token = tamper(mint("eli", settings))  # type: ignore[operator]
    with pytest.raises(InvalidToken):
        verify(token, settings)


def test_expired_token_is_rejected(settings: Settings) -> None:
    token = mint("eli", settings, ttl_s=60, now=time.time() - 3600)
    with pytest.raises(InvalidToken):
        verify(token, settings)


@pytest.mark.parametrize("env", ["prod", "test"])
def test_tokens_can_only_be_minted_in_dev(env: str) -> None:
    with pytest.raises(RuntimeError, match="APP_ENV=dev"):
        mint("eli", make_settings(app_env=env, auth_dev_signing_key=None if env == "prod" else TEST_KEY))


def test_app_env_defaults_to_prod() -> None:
    """Forgetting APP_ENV must not mount /dev/token (audit api-auth#0)."""
    assert Settings.model_fields["app_env"].default == "prod"


def _signed(settings: Settings, **claims: object) -> str:
    now = int(time.time())
    base: dict[str, object] = {"sub": "eli", "iss": "nkrag-dev", "aud": "nkrag-api", "iat": now, "exp": now + 60}
    base.update(claims)
    return jwt.encode({k: v for k, v in base.items() if v is not None}, TEST_KEY, algorithm="HS256")


@pytest.mark.parametrize(
    "claims",
    [
        {"aud": "other-api"},  # wrong audience
        {"iss": "someone-else"},  # wrong issuer
        {"exp": None},  # no expiry
        {"sub": None},  # no subject
        {"sub": "eli#member"},  # subject that is not a user id
        {"exp": int(time.time()) + 10 * 86_400},  # lifetime longer than the 24 h cap
        {"iat": int(time.time()) + 3600, "exp": int(time.time()) + 7200},  # issued in the future
    ],
)
def test_tokens_with_bad_claims_are_rejected(settings: Settings, claims: dict[str, object]) -> None:
    with pytest.raises(InvalidToken):
        verify(_signed(settings, **claims), settings)


def test_a_well_formed_signed_token_is_accepted(settings: Settings) -> None:
    assert verify(_signed(settings), settings) == "eli"


def test_invalid_user_ids_are_refused(settings: Settings) -> None:
    with pytest.raises(ValueError, match="user id"):
        mint("eli#member", settings)
