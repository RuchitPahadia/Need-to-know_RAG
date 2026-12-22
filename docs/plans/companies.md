# Any company in the demo: one folder each, checked before it opens

`nkrag demo` can hold several companies. A company is a folder. The page has a company menu, shows who would get access to
what before anything is loaded, and can delete what it stored. Core retrieval, revocation and the API routes do not change.

Out of scope here: spreadsheet templates, zip upload, choosing people to compare, generated companies, real connectors.

## 1. A company is a folder

```
companies/<folder>/
  acl.yaml        people, admins, groups, folders, documents (unchanged format: core/sources/local.py)
  docs/**         .md, .txt, .pdf
  company.yaml    optional: name, and questions to offer
```

```yaml
name: Marlow Street Theatre
questions:
  - { label: Next season, question: "Which play opens the next season?" }
```

- The bundled sample stays in `sample_data/` and is always listed first, with the slug `brackenfold`. Other companies are the
  direct sub-folders of `COMPANIES_DIR` (new setting, default `companies`, relative to the project root). Names that start
  with `.` or `_`, plain files, and links or junctions are skipped.
- The slug is the folder name in lower case with every run of other characters turned into `-`, at most 40 characters:
  `[a-z0-9]+(-[a-z0-9]+)*`. Two folders with the same slug, or an empty slug, are listed with a problem and cannot be opened.
  The bundled sample always keeps `brackenfold`, so a dropped-in folder of that name cannot stop the demo from starting.
- `acl.yaml` must be a real file (not a link) of at most 256 KB without YAML aliases, which can make a few KB cost
  gigabytes. A linked `company.yaml` is ignored.
- `company.yaml` is display text only. It never affects access. A bad or oversized file (over 64 KB), a name over 80 characters, a
  label over 40, a question over `MAX_QUESTION_CHARS`, or more than 8 questions gives a warning and is ignored. Without a name the page uses the
  folder name.
- `.gitignore`: `companies/*`, except `companies/README.md` and the bundled second company. A dropped-in company is never committed.

## 2. Isolation

Each company has its own Postgres database and its own OpenFGA store, and the server picks both from the URL path. No
company id is added to tables, tuples or queries, so there is no filter to forget.

| Thing | Value |
|---|---|
| Namespace | new setting `COMPANIES_NAMESPACE`, default `nkrag`, `[a-z][a-z0-9]{0,14}` (an OpenFGA store name has at most 64 characters); both names below are made from it |
| Database | `<namespace>_co_<slug, "-" as "_">` on the server of `DATABASE_URL` (only the database name in the URL is replaced) |
| OpenFGA store | named `<namespace>-company-<slug>`; found by exact name, otherwise created; `authz/model.json` is uploaded on every open |
| Source root | the company's own folder, in `settings.local_source_root` too |
| Token audience | `nkrag-demo:<slug>:<store id>`, so a token works for one company, and stops working when its data is deleted |
| Requests | `/c/<slug>/...` is the normal `create_app(services=..., settings=...)` of that company, plus `/board` and `/reset` |

- The demo no longer opens the application's own database or store, so it cannot show or change anything loaded by
  `nkrag seed` or `sync`. `check_sample_only` and its tests go away. `nkrag demo` no longer needs `OPENFGA_STORE_ID`.
- The embedder and the LLM client are shared by all companies (memory, and one model slot). They keep no company text.
- The two OpenFGA ids in the environment belong to the application. `demo_settings()` sets both to `None`, and a company's settings get only
  the ids of its own store. Otherwise `init_authz_store` would reuse the application's store for every company.
- A database or store is only created, dropped or deleted by a name built from the namespace and a valid slug. Integration tests use the
  namespace `nkragtest` and browser tests `nkrage2e`, so neither can touch a user's companies.
- `POST /c/<slug>/admin/sync` answers 404. It would load the folder without a check. `nkrag serve` keeps the route.
- Migrations run as a subprocess (`python -m alembic upgrade head` with `DATABASE_URL` of the company and `APP_ENV=dev`) through
  `asyncio.to_thread(subprocess.run, ...)`. In-process they would read the cached settings and could migrate the application's database, and
  asyncio subprocesses do not work on the selector loop that psycopg needs on Windows.
- An in-memory OpenFGA forgets everything on restart. Opening a company always runs the normal sync, which writes every grant
  back except the revoked ones, because revocations are kept in Postgres.

## 3. Check before opening

`check(folder)` reads the folder and answers without any database: who would be able to open what. It builds the tuples with
`core.acl` and asks `InMemoryAuthz`, the double that is tested against the real model. No parallel access logic is written.

Problems block opening. Warnings do not.

- **Problems:** `acl.yaml` missing or malformed, `docs/` missing, no people, no documents, no admin, more than 25 people or 250
  documents (the page cannot show more yet), a slug clash.
- **Warnings:** everything the loader already reports; files of an unsupported type (counted by extension; the loader skips them
  silently today, so the loader gets this warning); files over `MAX_DOCUMENT_BYTES`; problems in `company.yaml`.
- **Lists to look at:** documents everyone can open (`user:*`, directly or through a folder) and documents nobody can open. A document with
  no rule is one nobody can open.
- **Changes:** when the company is open, the difference between what the live check says now and what it would say after loading the
  folder with the current revocations kept: people and documents added or removed, and each person's gained and lost documents.
  Revocations name documents by id, so a document that is already stored keeps its stored id in the check; a person whose key was taken
  away must not show up as gaining it. A closed company that has stored data gets the sentence "Keys you took away earlier stay away."
- **Fingerprint:** a hash of everything the check used: principals, and each document's path, title, access and the SHA-256 of its bytes (the check
  reads the files anyway; modified times are not used, because OneDrive changes them). Opening needs the fingerprint of the check that was
  shown. The checked source used by the sync holds what was checked: `snapshot()` compares people, rules and paths, and `fetch()` compares
  the hash of that one file. It does not hash every file on each read, because ingestion takes a snapshot per document. Any difference raises
  `FolderChanged`, a `SourceUnavailable`. `reset` uses the same source, so "Put all keys back" never loads an unchecked edit.

## 4. Backend contract

Modules: `core/access_view.py` (people, documents, access and `via` from any `AuthzClient` plus document records; used by the board and by
the check), `core/companies.py` (listing, `company.yaml`, fingerprint, checked source, check), `core/authz_setup.py`
(`init_authz_store`, moved from `cli.main`, which keeps importing it; find and delete a store), `core/company_stack.py` (create,
migrate and drop a database; store; `Services`), `api/companies.py` (`CompanyHost` and its routes), `api/demo.py` (settings, page, app).
`core.services.open_services` gains optional `embedder`, `llm` and `pool_max_size`; what is passed in is not closed. A company uses 6
connections: a sync holds a source lock and a document lock while it queries.

| Route | Returns |
|---|---|
| `GET /`, `/demo`, `/demo/style.css`, `/demo/app.js` | as before |
| `GET /companies` | `{provider, model, companies: [Item]}`; the folder is listed again on every call |
| `GET /companies/{slug}/check` | `Check` |
| `POST /companies/{slug}/load` `{"fingerprint": "..."}` | 202 and the `Item`; loading runs in a background task |
| `DELETE /companies/{slug}/data` | 200 and the `Item`, now closed |
| `/c/{slug}/query`, `/documents/{id}`, `/admin/...`, `/dev/token` | the normal API of that company |
| `GET /c/{slug}/board`, `POST /c/{slug}/reset` | as `/demo/board` and `/demo/reset` before (admins only); those two paths are gone |

```json
Item:  {"slug": "marlow-street-theatre", "name": "Marlow Street Theatre", "state": "closed",
        "folder": true, "stored": false, "admin": null, "progress": null, "error": null,
        "unread": [], "questions": [{"label": "Next season", "question": "..."}]}
Check: {"slug": "...", "name": "...", "fingerprint": "...", "can_load": true, "problems": [], "warnings": [],
        "people": [{"id": "ada", "admin": false, "groups": ["creative"]}],
        "documents": [{"id": "<uuid>", "title": "...", "path": "..."}],
        "access": [{"user_id": "ada", "document_id": "<uuid>", "via": ["group"]}],
        "everyone": ["<uuid>"], "nobody": ["<uuid>"],
        "changes": null}
changes: {"people_added": [], "people_removed": [], "documents_added": ["title"], "documents_removed": ["title"],
          "documents_edited": ["title"], "gained": [{"user_id": "ada", "title": "..."}], "lost": [],
          "admins_added": [], "admins_removed": [], "not_loaded": false}
```

- `state` is `closed`, `loading` or `open`. `progress` is `{"done": 3, "total": 9}` while loading. `admin` is set when open: the first
  active admin in manifest order, whose token the page uses for the board. `error` is the last failed load in one safe sentence. `unread` lists documents that
  could not be read (`{"path", "reason"}`); the rest of the company still opens, and `reset` does not count them as a failure.
- `documents_edited` covers a new title as well as new content. `not_loaded` is true when the fingerprint differs from
  what was last loaded in full (a group or folder rule can change without moving anyone), and the page then offers to load.
- A document the check cannot parse is left out of `documents`, `access` and the lists, and named in a warning. Loading
  first removes anything stored under its path, so it is never served as what it said before.
- At the next list, check or load after its folder is gone or its slug means another folder, an open company stops being
  served and is listed as closed. New contents at the same path are an ordinary edit: served as loaded until loaded again.
- **What counts as loaded:** `unread` is only for a document that cannot be parsed (`UnsupportedDocument`, `DocumentTooLarge`). The sync report hides every other
  exception in `failed`, a `FolderChanged` too, so any other failure, and any `in_flight` document, makes the load or reset fail. A first load that fails
  leaves the company closed. After a hard kill a document can stay marked as loading until its lease ends, so companies use the shortest lease
  (60 s) and the message says to try again in a minute.
- `progress` counts different paths, because a new document is fetched twice, and only those the check could parse. When the demo stops, a running load is cancelled and awaited.
- `stored` without `folder` is a company whose folder is gone: it can only be deleted.
- Errors: a companies folder that exists but cannot be listed 500, and no company is retired for it; unknown slug 404; not open under `/c/` 404; load with problems 422; load while loading, or with another fingerprint, 409; delete
  while loading 409. `detail` is one sentence the page can show.
- Loading an open company applies the folder's changes and it stays open meanwhile; the sync keeps it at most as open as the source. The sync gives group members
  their grants before it reads any file, so every stored document whose content or title is not the checked one is removed
  first: until it has loaded again, and after a failed load, nobody can open it. If that fails, it
  stays open and `reset` asks for a new check.
- Delete: stop serving the company, close its pool, delete the OpenFGA store, then drop the database. The folder is never touched.
  If a step fails, the answer is 500, the company stays closed and delete can be run again.
- One lock per company, so load and delete never overlap.
- At start the demo opens `brackenfold` before it prints the URL.
- `TrustedHostMiddleware` and the request guard wrap the outer app, so they cover `/c/...` too. The strict CSP is unchanged.

CLI, for a look without the page: `nkrag company list`, `nkrag company check <slug or folder>` (exit 1 when there are problems),
`nkrag company delete <slug> --yes`. Like `demo`, they build their own settings and are exempt in the CLI callback.

## 5. The page

The look stays: same type, colours, cabinet, answer rows. New parts:

1. **Company menu:** a labelled `<select>` on the headline's line, at the right from 1080 px, so the first screen keeps its height. The
   address hash holds the slug, so a reload stays on the company. The list is read again when the window gets focus, so a folder that was just dropped
   in appears.
2. **Open company:** the page as it is today, for that company: headline and label use the number of people ("One question, six sets of keys"),
   questions come from `company.yaml`, or, without any, from up to five document titles (`What does "{title}" say?`). The first question is asked on opening. A quiet button
   **Check for changes** sits beside the menu.
3. **Closed company:** the check. The cabinet shows the keys as they would hang, drawn but not clickable. Beside it, in place of the answers,
   "Before you open {name}": the number of people and documents, then only the parts that have something to say: what must be fixed, warnings, what everyone can open,
   what nobody can open. **Open this company** loads it, with "3 of 9 documents" while it runs.
4. **Changes:** the same view for an open company, with "What changes" first: who gains and loses which document. **Load these changes** and
   **Back**. Nothing to change is said in one sentence.
5. **Delete stored data**, at the end of the check view, asks once more in place ("Delete it" and "Keep it"; no browser dialog) and says: "This deletes the database and the
   permissions the demo made. The company folder stays."

Switching stops the running round and clears tokens, answers, the board, the selection and the lost keys. The menu is disabled while an action runs.
A late reply for the previous company is dropped. Names shorten to a readable form (`maria.lopez@x.com` is "Maria Lopez"); if two people would look the same, both keep the full
id. More than about eight people make the cabinet scroll sideways inside its frame; the page itself never does. All rendering rules of
[demo-ui.md](demo-ui.md) section 3 apply, to file names, titles, warnings and company names too.

## 6. A second company

`companies/marlow-street-theatre/`, hand-written and different in shape: 6 people, 9 or 10 short documents with an invented fact or two each, nested groups, a
folder inside a folder that adds a group, an owner, one document for everyone, and one draft with no rule that nobody can open. Its admin is `nora`. It also has a
`sam`, who is not an admin, because the same id in two companies is what isolation has to survive. Restricted documents carry canary strings, as in the sample.
Folder names must not be ones `.gitignore` ignores at any depth (`reports`, `models`, `build`, `dist`).

`companies/README.md` is how a person adds a company: the layout, a small complete `acl.yaml` to copy, what each rule means in one line, and what "no rule"
means. It says plainly that this folder is not committed, but that a checkout inside OneDrive is uploaded by OneDrive, and shows `COMPANIES_DIR` for a folder
elsewhere.

## 7. Acceptance

1. With both companies open, for every person, both ways: a token of one company gets 401 in the other; no answer, citation, board, check or error of one contains a
   canary, title or id of the other. `sam` is an admin in one and gets 403 on the other's board.
2. The check's access equals a hand-written oracle for both companies, and equals the live board after opening.
3. An edit after the check makes `load` answer 409 and change nothing; an edit after opening makes `reset` answer 409 and change nothing. An edit in the middle of a
   load makes the load fail, not open half of it. `/c/<slug>/admin/sync` is 404, and no company can ever be loaded from another one's folder.
4. A document without a rule is listed under "nobody" and nobody can open it. A malformed manifest cannot be opened, and one that breaks after opening changes nothing.
5. Revoke, close the process, open again with a new OpenFGA store: the revocation still holds, every other grant is back.
6. Delete removes the database and the store, leaves the folder, leaves the other company working, and old tokens get 401 after opening again.
7. Integration test for 1, 5 and 6 on the real Postgres and OpenFGA, with its own namespace, and with `OPENFGA_STORE_ID` of another store exported: that
   store is unchanged afterwards.
8. In Chrome: open the theatre from the menu, ask, take a key, put it back, edit the manifest, see the change, load it, delete the data, go back to the
   sample. No console or CSP message, no sideways page scroll at 360 px, and the sample's first screen at 1440x900 still shows Farah's salary row.
9. The four gates pass.

## 8. Where the build differs

As of 2026-12-23. Found by reading the code; [STATUS.md](../STATUS.md) lists these with the other known limits.

- **Section 4, a gone folder.** Only the list stops serving an open company whose folder is gone. A check or load of it
  answers 404 first, and a load that is refused (409 or 422) stops nothing. A check does stop serving a company whose slug
  now means another folder; a load does so only once it is accepted.
- **Section 1, a bad folder.** A company folder that may not be read is not turned into a warning: the list, check, load,
  delete and reset answer 500 for every company until access is restored.
- **Section 5, returning to the window.** The list is read again, but the "folder is gone" view is not redrawn when the
  folder comes back, and a closed check stays on screen when its folder goes. Reloading the page or choosing another company
  and back shows the current state.
- **Section 5, a closed company with taken keys.** The cabinet of the check still draws them, although they stay away once it
  opens. Only the sentence "Keys you took away earlier stay away." says so.
- **Section 5, after a failed load of an open company.** "Keys you took away earlier stay away." is not shown.
- **Section 5, comparing before and after.** The check of an open company keeps the cabinet's order of rows and columns; the
  cabinet drawn after a successful load may not.
