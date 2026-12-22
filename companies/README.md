# Your own companies

Each folder here is one company in `nkrag demo`, listed in the page's company menu. `marlow-street-theatre/` is an
invented example you can copy.

## Start the demo

With Postgres and OpenFGA running (the project README says how), from the project folder:

```
uv run nkrag demo
```

It prints the address of the page. Choose a company in the menu. On Windows, `.\scripts\demo.ps1` starts Postgres, OpenFGA
and the demo in one step and opens the page.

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

Paths are relative to `docs/`. YAML aliases (`&name`, `*name`) are not accepted, and the file can be at most 256 KB.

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

## After you edit a file

- A company that is not open: the page reads the folder again when you come back to its window, or reload the page.
- An open company: press **Check for changes**, read them, then **Load these changes**. Until then it serves what was
  loaded before.
- A file that cannot be read (a damaged PDF, text that is not UTF-8, a file over the size limit) is named in the warnings
  and is not loaded. If it was loaded before, loading removes what was stored.

## Where your files go

Opening a company copies the text of its documents into a database of its own on your Postgres server. To remove it,
open the company, press **Check for changes** and then **Delete stored data** at the end of that view, or run
`uv run nkrag company delete corner-bakery --yes`. Your folder stays.

Folders you add here are not committed to git. But if this project is inside OneDrive (or Dropbox, or similar), that
service uploads them anyway. To keep a company off it, put it elsewhere and set `COMPANIES_DIR` in `.env` to the folder
that holds your companies:

```
COMPANIES_DIR=C:/companies
```

The demo then lists the folders there, and the bundled sample, but no longer the ones here.
