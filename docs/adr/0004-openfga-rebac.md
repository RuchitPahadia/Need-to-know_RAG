# 0004. OpenFGA (relationship-based access control) for document authorization

- Status: Accepted
- Date: 2026-12-20

## Context
Access in real document systems is per object and relational: direct shares, groups, nested groups, folder
inheritance, "anyone in the company". Role-based access control (as in Enterprise_Auth) cannot express
"Farah plus the HR group can read this one spreadsheet". We also need "list everything user X can view"
fast, for pre-filtered retrieval (ADR-0005), and immediate revocation.

## Decision
- **OpenFGA** (CNCF, Zanzibar-style) in Docker, backed by Postgres; model in `authz/model.fga` (types `user`, `group`,
  `folder`, `document`, `system`), additive only (no exclusions).
- Tests for the model in `authz/model.fga.yaml`, run with `fga model test` in CI.
- The API pins `OPENFGA_AUTHORIZATION_MODEL_ID`; model changes are explicit deploys.
- All reads on the query path use `consistency = HIGHER_CONSISTENCY` (bypasses OpenFGA caches) so revocations apply
  to the next query. No permission caching in our code.
- Users and groups exist only as OpenFGA subjects (no duplicate tables in Postgres).

## Alternatives considered
- *ACL columns / arrays on chunks + Postgres RLS:* fast filtering, but every share change rewrites chunk rows, group
  nesting and folder inheritance are hand-rolled, and the ACL is copied into the vector index, the coupling we want to avoid.
- *Oso / Cerbos (policy-as-code):* great for attribute policies; weaker at "list all objects user can see" over relationship graphs.
- *SpiceDB:* equally capable Zanzibar implementation; OpenFGA chosen for its simpler model DSL, built-in model tests
  and Python SDK. Either would fit the `AuthzClient` interface.

## Consequences
- A second service to run (one container plus one migration job).
- ListObjects cost grows with the number of viewable documents. The default cap of 1,000 is raised to 5,000,
  with a fallback beyond (ARCHITECTURE §6.4).
- The model is portable to Auth0 FGA (managed) without code changes.
