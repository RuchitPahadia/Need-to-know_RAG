# 0011. Google Drive connector authenticates per-user via OAuth

- Status: Accepted
- Date: 2026-12-20

## Context
The Google Drive connector (`GoogleDriveSource`, ADR-0008, designed and stubbed) needs an authentication
model. ROADMAP week 3 flags the choice (PRD Q1); REUSE §2.2 notes the tension it creates (see also ARCHITECTURE §8).
Two shapes are on the table:
- **Per-user OAuth** (`drive.readonly`): each user authorizes the app, which then reads Drive **as that user**.
- **Workspace service account with domain-wide delegation:** one indexing identity reads the whole domain.

The connector is **not** being built in this sprint. This ADR records the direction only, so week-3 work starts
from a settled decision.

## Decision
- The Drive connector will authenticate **per-user via OAuth** with the `drive.readonly` scope (content plus the
  `permissions` resource), reusing the OAuth connect/callback and token handling to be ported from Drive_Orchestrator
  (REUSE §2.1–2.2). The `access_type=offline` + `prompt=consent` + CSRF-`state` pattern from REUSE §2.2 is kept.
- We will **not** use a Workspace domain-wide-delegated service account in this phase.
- Per-document access control still comes from Drive's own `permissions` resource, mapped to `AclSpec` → OpenFGA
  tuples as designed in `core/sources/google_drive.py`: each file's *effective* permissions via `permissionDetails`
  (`inherited` / `inheritedFrom`), not a walk over folder `parents`, which over-grants under limited-access folders
  (AUDIT sources-parsing#11); `domain` maps only for the company domain and `anyone` is ignored unless the org
  allows public sharing.
  The authentication choice does not change where ACLs come from.

## Alternatives considered
- *Workspace service account with domain-wide delegation:* gives a single company-wide index read by one indexing
  identity, which is the end goal (REUSE §2.2, ARCHITECTURE §8). But it requires Workspace admin configuration, grants
  broad standing access, and is not available for non-Workspace (consumer) Drive. Deferred, not rejected: it is the
  likely production shape for a Workspace tenant and can sit behind the same `DocumentSource` interface.

## Consequences
- **Tension to watch (REUSE §2.2, ARCHITECTURE §8):** per-user OAuth means the index is read with each user's own
  access, which pulls toward *one index per authorizing user* rather than the single company index with per-document
  permission lists that the system is designed around. Week-3 design must reconcile this — e.g. a dedicated indexing
  user whose OAuth grant covers the shared corpus — before the connector is built. Per-document ACLs are unaffected:
  they always come from Drive's `permissions` resource, independent of who authenticated.
- Easier: no Workspace admin dependency; works against an ordinary test Drive folder (ROADMAP week 3 milestone).
- Harder: token lifecycle per user (refresh, revocation) and the single-index reconciliation above.
