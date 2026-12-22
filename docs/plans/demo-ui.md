# Demo page: one question, a set of keys each

A small local page that makes the permission model visible (ROADMAP week 6, "Minimal web UI"). It runs on top of the real
app: real tokens, real `/query`, real revocation, real OpenFGA checks. Plain HTML, CSS and JS. No npm, no build step, no
external files.

The demo now holds several companies. [companies.md](companies.md) replaces what this file says about the sample-only
limit, the routes and the CLI; the page behaviour, rendering rules and design below still apply to each open company.

## 1. Boundaries

- `nkrag demo` is the only way to get the page. `nkrag serve` and `api.main:create_app()` never mount it.
- It binds `127.0.0.1` only (there is a `--port` option and no `--host` option) and rejects other `Host` headers
  (`TrustedHostMiddleware`, `127.0.0.1` and `localhost`), so a web page elsewhere cannot reach it by DNS rebinding.
- Each company has its own database and OpenFGA store; the application's are never opened ([companies.md](companies.md)
  section 2).
- `/query`, `/documents`, `/admin/*` and `/dev/token` are used unchanged, under `/c/{slug}/`; `/c/{slug}/admin/sync`
  answers 404.
- Two views, never mixed. **Answers** show only what `/query` returned for that person: never a hint that something was
  withheld. **The key cabinet** is the presenter's view, labelled as such.

## 2. Backend contract

`api/demo.py`: `create_demo_app(settings, backend, llm) -> FastAPI` serves the page and mounts each company's `create_app(...)`, behind the
host check. `demo_settings()` builds the settings: `APP_ENV=dev`, `INGEST_MODE=inline`, the sample source root, and a random
signing key for this process when none is set. It refuses when `APP_ENV=prod` was set explicitly.

| Route | Auth | Returns |
|---|---|---|
| `GET /` | none | 307 to `/demo` |
| `GET /demo` | none | `index.html` |
| `GET /demo/style.css`, `GET /demo/app.js` | none | the asset |
| `GET /c/{slug}/board` | bearer token of an admin | the board, below |
| `POST /c/{slug}/reset` | bearer token of an admin | clears revocations, syncs the company's folder, returns the board |

Each file is served by its own route with an explicit media type (`text/html`, `text/css`, `text/javascript`, all utf-8). Do
not use `StaticFiles`: on Windows it can take a wrong type from the registry, and the guard's `nosniff` would block the script.

The page and assets carry: `Content-Security-Policy: default-src 'none'; script-src 'self'; style-src 'self'; connect-src
'self'; img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'` and `Referrer-Policy: no-referrer`.

Not an admin: 403 through `services.revocation.require_admin(user, "demo_board" | "demo_reset")`. Sync already running: 409. A reset
in which the sync could not restore every document: 500, so a partial result never reads as success.

```json
{
  "provider": "stub",
  "model": null,
  "revoked": 0,
  "people": [{"id": "iris", "admin": false, "groups": ["interns"]}],
  "documents": [{"id": "<uuid>", "title": "Employee Handbook", "path": "handbook.md"}],
  "access": [{"user_id": "iris", "document_id": "<uuid>", "via": ["everyone"]}]
}
```

- `people`: every `active` user in OpenFGA; `groups` are direct memberships read from OpenFGA. Order: non-admins first, then
  admins, each in manifest order if cheap, otherwise by id.
- `documents`: active documents of the `local` source, ordered from most to least widely readable, then by title.
- `access`: one entry per (person, document) that the live `batch_check` allows, and only those. `via` lists every path that
  holds now: `everyone` (`user:*`), `direct` (a viewer or owner tuple for this user), `group` (a group tuple on the document that
  the user is a member of), `folder` (a parent folder the user can view). The batch check decides access; `via` only explains it.
- `revoked`: number of active overrides.
- `reset` clears overrides through the store, then runs the normal sync. It never writes grants itself. It is audited.

CLI: `nkrag demo [--port 8000] [--open]`. It prints the URL and which provider answers. An unreachable
stack end in one clear line, not a traceback. `scripts/demo.ps1` starts the Windows dev stack, runs the demo and opens the
browser; stopping it stops the stack only if the script started it.

## 3. Page behaviour

1. On opening a company: token for its admin (`POST /c/{slug}/dev/token`), then the board, then tokens for the others when needed.
   Tokens live in a JS variable only. On a 401, mint once more and retry once.
2. The question box is filled with the company's first question and asked once automatically.
3. **Ask everyone** sends the question for each person **one at a time** with that person's token (a local model has one slot).
   `k` is 1 with the stub provider and 4 otherwise. A new question cancels the running round (`AbortController` plus a round
   number); a late reply is dropped, never shown under another person or question.
4. When a person's answer arrives, the keys of its cited documents turn in that person's column.
5. Choosing a key opens a panel under the cabinet that says why the person has it, with the real actions:
   - `direct`: **Take this key away** calls `POST /admin/acl/revoke`.
   - `group` or `folder`: **Remove {name} from {group}** calls `POST /admin/groups/remove-member`, one button per direct group.
   - `everyone`: no action, with one sentence saying why.
6. After an action: reload the board, say which keys that person lost (from the difference between the two boards, not from a
   guess) and ask the current question again for that person only. The row shows what the answer was based on before and now,
   for the last action only. If the person can still open the document, or another one that lost a route, say so and say
   through what. From 1080 px the person's row is scrolled into view; below that the report has a button that goes there.
7. **Put all keys back** calls `/c/{slug}/reset` and asks the current question again for everyone whose keys changed. It is disabled
   when `revoked` is 0, unless a reset failed: then it stays enabled and the page does not say the keys are back.

Questions offered as buttons come from `company.yaml` ([companies.md](companies.md) section 5). The sample offers salary
bands, vacation days, the workforce reduction plan, project Kestrel and the office closing time (its source has planted
instructions). The question box wraps long questions; Enter asks.

### Rendering rules

- Only `textContent` and DOM methods. No `innerHTML`, `insertAdjacentHTML`, `outerHTML`, `document.write` or inline handlers or
  styles. No links made from text.
- `answer` and `snippet` arrive HTML-escaped by `core.answer.sanitize`. Decode exactly `&lt;`, `&gt;`, then `&amp;` last, and pass
  the result to `textContent`. `title` is not escaped and is not decoded.
- Stub answers are raw passages. `tidy()` drops the "Relevant passages..." line, `[S1]` marks, heading marks and table
  rules, and puts table rows on their own lines. It changes the display only: each answer has a "What the API returned" disclosure
  with the untouched JSON.
- Each answer names its source above the passage. Long answers are cut at about 180 characters with a "Show all" button, so
  that the third person's source and salary row show without scrolling at 1440x900 and 1100x800. A passage with
  `injection_flag` is not cut: planted orders can push the real sentence past the cut.
- `injection_flag` on a citation shows "This document contains text that tries to give the assistant orders."

## 4. Design

**Idea.** A key cabinet, as in a facilities office: documents are rows, people are columns, and a key hangs where the live check
says yes. Where it says no there is an empty hook. When an answer uses a document, that key turns. This is the one bold element;
everything else stays quiet.

- **Colour:** wall `#EDF1F2`, cabinet enamel `#BCCAC6`, cabinet edge `#7F938E`, ink `#14252D`, brass `#C08A24` with outline
  `#6B4708`, action petrol `#0C5566`, warning red `#A3231B`, paper `#FFFFFF`. Colour never carries meaning alone.
- **Type:** the interface uses DIN lettering, like engraved key tags: `Bahnschrift, "DIN Alternate", "D-DIN", "Segoe UI",
  system-ui, sans-serif`. Text that comes from documents uses a serif, so it reads as quoted: `"Sitka Text", Charter, Cambria,
  Georgia, serif`. Sizes 14, 16, 19, 23, 34 px; body 16. No font files.
- **Layout, from 1080 px:** question across the top. Below it the cabinet on the left (about 560 px, stays in view while the answers
  scroll) and the answers on the right, one row per person: name and group in a narrow column, answer beside it, lines under 70
  characters. Under 1080 px everything stacks, and people's names in the cabinet may turn sideways; the page itself never
  scrolls sideways at 360 px.
- **Left aligned** throughout.
- **Motion:** only the key turn (about 350 ms) and the key leaving its hook when taken. None with `prefers-reduced-motion`.
- **Avoid:** cards with soft shadows, gradients, all-caps labels, text joined by middle dots, arrows on buttons, a coloured word
  in the headline, emoji.

```
One question, five sets of keys
Each answer comes only from documents that person can open, checked live.
[ What are the salary bands for a Senior Engineer?            ] [Ask everyone]
 vacation days   salary bands   workforce plan   project Kestrel   closing time

 Key cabinet                                   Iris      Every role has a salary band reviewed once a year ...
             Iris  Eli  Farah  Hana  Sam       interns   Based on: Compensation FAQ
 Handbook     k     k     k     k     k
 Comp. FAQ    k     k     k     k     k        Farah     L4, Senior Engineer, 72,000 - 89,500 ...
 Salary       .     .     k     k     .        finance   Based on: Salary Bands 2027 (Confidential)
 Layoff plan  .     .     .     k     .
 [why this key / take it away]                 Sam       Every role has a salary band reviewed once a year ...
 [Put all keys back]                           all-staff, admin
```

**Copy** (sentence case, plain verbs, names instead of pronouns):

- Cabinet note: "Only you see this cabinet. The people in it are never told which documents they can't open."
- Provider line, stub: "Answers are quoted passages. No AI model is running." followed by "The closest passage may
  not answer the question." Local model: "Answers are written on this computer by {model}." Remote: "Answers are written by {model}, a remote service."
- Stub answers are introduced with "Closest passage {name} can open". Model answers have no introduction.
- Waiting: "Asking {name}". Errors say what happened and what to do: the model is not running, the permission check is
  unavailable so nobody gets an answer, the demo server has stopped.

**Accessibility:** a real `<table>` with row and column headers; each key is a `<button>` named "Why can Farah open Salary Bands
2027?"; an empty hook has the hidden text "No key"; visible focus; results announced through one polite live region; targets at least
40 px; text contrast at least 4.5:1; everything works from the keyboard.

## 5. Acceptance

- `create_app()` in dev has no `/demo` route. `/c/{slug}/board` and `/c/{slug}/reset` give 401 without a token and 403 for a non-admin.
- A foreign `Host` header gets 400, on `/dev/token` too.
- The board equals the access that `batch_check` reports, before and after a revoke. Revoke, reset, and the board is
  the original one again. The same holds for removing someone from a group.
- Content types and headers as in section 2; the script really runs in Chrome with no console or CSP message.
- A static test fails if an asset contains `innerHTML`, `insertAdjacentHTML`, `outerHTML`, `document.write`, `eval(`, an inline
  `style=` or `on*=` attribute, `<script>` without `src`, or an `http(s)://` URL (the SVG namespace excepted).
- The four gates pass.
