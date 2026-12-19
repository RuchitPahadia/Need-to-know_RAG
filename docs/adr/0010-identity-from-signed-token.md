# 0010. Caller identity from a verified bearer token, never from the request body

- Status: Accepted (approved at the Phase 1 checkpoint; refines the brief's "POST /query with a user identity")
- Date: 2026-12-20

## Context
The brief describes `/query` as taking "a user identity, a question and k". If identity is a body field, any caller
can claim to be the HR lead, and every permission check downstream is theatre (THREAT_MODEL T10).
Enterprise_Auth shows the right shape: a signed JWT whose `sub` is the user.

## Decision
- `POST /query` takes `{question, k}`; identity comes from `Authorization: Bearer <JWT>`, verified with a pinned
  algorithm and checked `exp`, `iat`, `iss`, `aud`. Request models use `extra="forbid"`, so a `user_id` field is a 422.
- **Dev/eval:** HS256 tokens signed with `AUTH_DEV_SIGNING_KEY`, minted by `nkrag token --user iris` or
  `POST /dev/token`. Both exist only when `APP_ENV=dev`.
- **Production path:** RS256/ES256 tokens from the company's OIDC IdP, verified against its JWKS (configuration only, week 6).
- `sub` maps to the OpenFGA subject `user:<sub>`.

## Alternatives considered
- *Body field (literal reading of the brief):* simplest for demos, but an impersonation hole by design.
- *Header `X-User-Id` set by a trusted gateway:* acceptable behind a gateway, but unsafe if the API is ever reachable directly.

## Consequences
- The eval and tests mint tokens per persona (one helper), and the red-team suite includes identity-spoofing cases.
- Slightly more setup for manual testing (`nkrag token` prints a ready-to-paste `curl`).
