# 0008. `DocumentSource` interface; LocalFolderSource now, GoogleDriveSource designed and stubbed

- Status: Accepted
- Date: 2026-12-20

## Context
Content and permissions come from external systems with different APIs but the same shape: documents with
versions, content, and an ACL over users, groups and folders. Drive is the target (reusing Drive_Orchestrator's OAuth),
but a local source is needed to build and test everything offline.

## Decision
- `DocumentSource` protocol: `list_documents()`, `fetch(ref)`, `principals()`, `changes_since(cursor)`
  (ARCHITECTURE §8). Sources emit a normalised `AclSpec` (viewers, owners, parent folder) that the ingest
  pipeline turns into OpenFGA tuples; no source writes tuples itself.
- **LocalFolderSource:** a folder of `.md/.txt/.pdf` plus `acl.yaml` declaring users, groups (nestable), admins,
  folder viewers and per-document viewers. Validation rejects unknown principals (fail closed).
- **GoogleDriveSource:** class with the full interface, raising `NotImplementedError`, plus a design note covering
  the permission mapping and the Changes API. Implemented in week 3.

## Alternatives considered
- *Connector framework (e.g. LlamaHub readers):* they fetch content but drop or flatten permissions, which is the part we care about.

## Consequences
- Adding a source touches one module and its tests.
- The local ACL format doubles as the eval corpus format, so the eval exercises the real ingest path.
