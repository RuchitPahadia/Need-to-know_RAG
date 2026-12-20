"""Request dependencies: services and the authenticated caller (ADR-0010)."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from core.acl import ADMIN_OBJECT
from core.services import Services
from core.tokens import InvalidToken, verify
from core.types import user_subject

_bearer = HTTPBearer(auto_error=False)


def get_services(request: Request) -> Services:
    services: Services = request.app.state.services
    return services


ServicesDep = Annotated[Services, Depends(get_services)]


async def current_user(
    services: ServicesDep,
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> str:
    """The only source of identity: a verified bearer token. Body fields and headers like X-User-Id are ignored.
    The user must also be active in the source (system:global#active), so offboarding takes effect at the
    next sync even for company-wide documents and still-valid tokens (audit identity-lifecycle#0)."""
    unauthorized = HTTPException(
        status.HTTP_401_UNAUTHORIZED, "Not authenticated", headers={"WWW-Authenticate": "Bearer"}
    )
    if creds is None or creds.scheme.lower() != "bearer":
        raise unauthorized
    try:
        user = verify(creds.credentials, services.settings)
    except InvalidToken:
        raise unauthorized from None
    if not await services.authz.check(user_subject(user), "active", ADMIN_OBJECT):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Account is not active")
    return user


UserDep = Annotated[str, Depends(current_user)]
