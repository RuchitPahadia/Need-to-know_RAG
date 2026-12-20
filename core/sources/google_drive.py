"""Google Drive source: designed, not implemented (week 3, docs/ROADMAP.md).

Design (docs/ARCHITECTURE.md §8, docs/REUSE.md §2.1-2.3):
- Auth: either per-user OAuth (ported from Drive_Orchestrator: offline access, `state` CSRF cookie,
  AES-256-GCM encrypted tokens with key id + AAD, 5-minute proactive refresh) or a Workspace service
  account with domain-wide delegation. Decided: per-user OAuth (ADR-0011). Scope: `drive.readonly`, not `drive.file`.
- list_documents: `files.list(q="trashed = false", fields="nextPageToken, files(id, name, mimeType,
  md5Checksum, modifiedTime, parents)")`; Google Docs exported as text/plain.
- ACL mapping from `permissions.list(fileId, fields="permissions(type, role, emailAddress, domain)")`:
    type=user   → 'user:<email>'           (role reader/commenter/writer → viewer, owner → owner)
    type=group  → 'group:<email>#member'   (membership via Admin SDK Directory API → principals())
    type=domain → 'user:*' when it is the company domain; other domains are ignored (fail closed)
    type=anyone → 'user:*' only for files the org allows to be shared publicly; otherwise ignored
    inherited permissions: read each file's *effective* permissions (`permissionDetails` with
    `inherited`/`inheritedFrom`), not just `parents`. Drive "limited access" folders break inheritance,
    so mapping inheritance purely through `parents` would over-grant (audit finding sources-parsing#11).
    A shared drive's members map to a folder object for the drive root.
- changes_since: `changes.getStartPageToken` once, then `changes.list(pageToken)` every 60 s; a change
  event re-ingests the file, so permission removals in Drive follow the revoke-first ordering.
"""

from __future__ import annotations

from collections.abc import Sequence

from core.sources.base import SourceEntry, SourceSnapshot
from core.types import SourceDocument, SourceDocumentRef

_MSG = "GoogleDriveSource is designed but not implemented yet (week 3, see docs/ROADMAP.md)"


class GoogleDriveSource:
    name = "gdrive"

    def __init__(self, folder_id: str) -> None:
        self.folder_id = folder_id

    def snapshot(self) -> SourceSnapshot:
        raise NotImplementedError(_MSG)

    def fetch(self, entry: SourceEntry) -> SourceDocument:
        raise NotImplementedError(_MSG)

    def changes_since(self, cursor: str | None) -> tuple[Sequence[SourceDocumentRef], str]:
        raise NotImplementedError(_MSG)
