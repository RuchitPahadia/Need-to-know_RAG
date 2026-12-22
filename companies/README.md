# Your own companies

Each folder here is one company in `nkrag demo`, listed in the page's company menu. `marlow-street-theatre/` is an
invented example you can copy.

## What to put where

```
companies/
  corner-bakery/          the folder name becomes the company's address in the page
    acl.yaml              who the people are and who may open what
    docs/                 the documents: .md, .txt or .pdf, in any sub-folders
    company.yaml          optional: a name and questions to offer
```

Other file types in `docs/` are not loaded. Folders whose name starts with `.` or `_`, and links, are ignored.

## A complete acl.yaml

```yaml
users: [maya, tom, lee]                 # everyone who exists
admins: [maya]                          # may manage keys; being admin opens no documents
groups:
  staff: ["group:bakers", "user:maya"]  # a group can hold other groups
  bakers: ["user:tom"]
folders:
  recipes: { viewers: ["group:bakers"] }           # covers everything in docs/recipes/
documents:
  opening-hours.md: { viewers: ["user:*"] }        # everyone
  rota.md: { viewers: ["group:staff"] }            # one group
  recipes/sourdough.md: { viewers: ["user:maya"] } # one more person, on top of the folder
  lease.pdf: { owners: ["user:lee"], title: "Shop lease" }
```

Paths are relative to `docs/`.

| Rule | What it means |
|---|---|
| `users` | The people of the company. A name that is not listed here gets nothing. |
| `admins` | Users who can take keys away and put them back. |
| `groups` | A named list of `user:...` and `group:...` members. |
| `folders` | Access to every document below that folder. Folders inside it add to this; they cannot take away. |
| `viewers` | Who may open: `user:name`, `group:name`, or `user:*` for everyone. |
| `owners` | Users (not groups) who may open it because it is theirs. |
| `title` | The name the page shows for a document, instead of its first heading or file name. |

**No rule means nobody.** A document that is not listed under `documents` and is not in a listed folder cannot be opened
by anyone, the admin included. The check lists these, so you can see what you forgot.

## company.yaml

```yaml
name: Corner Bakery
questions:
  - { label: Opening hours, question: "When does the shop open?" }
```

It is display text only and never changes who can open what. At most 8 questions.

## Check it before you open it

```
uv run nkrag company check corner-bakery
```

This needs no database. It prints the problems that stop the company from opening, warnings, and who could open what. In
`nkrag demo`, choosing a company that is not open yet shows the same check, and nothing is loaded until you say so.

## Where your files go

Folders you add here are not committed to git. But if this project is inside OneDrive (or Dropbox, or similar), that
service uploads them anyway. To keep a company off it, put it elsewhere and set `COMPANIES_DIR` in `.env` to the folder
that holds your companies:

```
COMPANIES_DIR=C:/companies
```

The demo then lists the folders there, and the bundled sample, but no longer the ones here.
