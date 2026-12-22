"use strict";

// Text from the server only ever reaches the page through textContent.

const CUT_AT = 180; // keeps the FAQ's "Exact band figures are confidential", and the third person's source on screen
const STUB_HEADER = /^Relevant passages from documents you can access:\s*/;
const SVG_NS = "http://www.w3.org/2000/svg";
const POLL_MS = 500;
const SCROLL_PEOPLE = 6; // more columns than this would squeeze the document titles away
const SCROLL_DOCUMENTS = 14; // a longer cabinet scrolls in its own frame, under the names
const LISTED = 8; // names in one list or sentence of a check; the cabinet beside it has them all

const state = {
  companies: [],
  provider: null,
  model: null,
  listRead: 0, // only the newest list request may land
  visit: null,
  drawn: "", // what the cabinet's rows and columns were built from
  cells: new Map(), // "person document" -> {button, empty}
};

// Everything that belongs to the company on screen. A switch makes a new one, so a late reply for the old one is
// recognised by `v !== state.visit` and dropped.
function newVisit(item) {
  return {
    slug: item.slug,
    item,
    view: "open", // "open", "check" or "gone"
    abort: new AbortController(),
    tokens: new Map(),
    names: new Map(), // person id -> the name shown
    busy: false,
    board: null,
    places: { people: [], documents: [] }, // the order last shown on the open cabinet
    question: "",
    round: 0,
    controller: null,
    answers: new Map(), // person id -> {status, data, problem, before, expanded}
    selected: null, // {person, document}
    lost: new Set(), // "person document" keys that just left their hooks
    resetIncomplete: false, // a reset failed part way: it must stay possible to run it again
    check: null,
    checkRead: 0,
    message: "", // one sentence about the last load or delete
    mustLoad: false, // a reset was refused: loading must be offered even when the check lists no change
    confirming: false,
  };
}

const current = (v) => v === state.visit;
const running = (item) => item.state === "loading" || Boolean(item.progress);
const isBusy = (v) => v.busy || running(v.item);

/* Text */

// Undoes core.answer.sanitize exactly once; "&amp;" goes last so "&amp;lt;" stays "&lt;".
function decode(text) {
  return text.replaceAll("&lt;", "<").replaceAll("&gt;", ">").replaceAll("&amp;", "&");
}

function tableLines(text) {
  const rule = /\|(?:\s*(?::-+:?|-+:|-{3,})\s*\|)+/.exec(text);
  if (!rule) return text;
  const columns = rule[0].split("|").length - 2;
  const before = text.slice(0, rule.index).trimEnd().split("|");
  if (before.length < columns + 2) return text;
  const line = (cells) => cells.map((cell) => cell.trim()).filter(Boolean).join(", ");
  const lines = [before.slice(0, -columns - 1).join("|").trim(), line(before.slice(-columns - 1, -1))];
  const row = new RegExp(`^\\s*\\|((?:[^|]*\\|){${columns}})`);
  let rest = text.slice(rule.index + rule[0].length);
  for (let match = row.exec(rest); match; match = row.exec(rest)) {
    lines.push(line(match[1].split("|")));
    rest = rest.slice(match[0].length);
  }
  // A row cut off by the length limit has fewer cells; otherwise this is the prose after the table.
  lines.push(rest.trimStart().startsWith("|") ? line(rest.split("|")) : tableLines(rest.trim()));
  return lines.filter(Boolean).join("\n");
}

// Makes a raw stub passage readable. Display only: the untouched reply stays in the disclosure.
function tidy(text, citations = []) {
  if (!STUB_HEADER.test(text)) return text;
  const parts = text.replace(STUB_HEADER, "").split(/\[(S\d+)\]\s*/);
  const passages = [];
  for (let i = 1; i < parts.length; i += 2) {
    const title = citations.find((c) => c.handle === parts[i])?.title ?? "";
    let body = parts[i + 1].trim();
    const unmarked = body.replace(/^#{1,6}\s+/, "");
    if (title && unmarked.toLowerCase().startsWith(`${title.toLowerCase()} `)) body = unmarked.slice(title.length);
    body = tableLines(body.trim()).replace(/(^|\s)#{1,6}\s+/g, "\n");
    passages.push(body.split("\n").map((l) => l.trim()).filter(Boolean).join("\n"));
  }
  return passages.join("\n\n");
}

function shorten(text) {
  if (text.length <= CUT_AT) return text;
  const head = text.slice(0, CUT_AT);
  const at = Math.max(head.lastIndexOf(" "), head.lastIndexOf("\n"));
  const words = head.slice(0, at > 0 ? at : CUT_AT).trimEnd();
  // One word of a new line says nothing: end on the line before.
  return `${words.replace(/\n\S{0,12}$/, "")} …`;
}

function readable(id) {
  const words = id.split("@")[0].split(/[._-]+/).filter(Boolean);
  return words.map((w) => w.charAt(0).toUpperCase() + w.slice(1)).join(" ") || id;
}

// Two people who would look the same both keep their full id.
function learnNames(v, ids) {
  const all = [...new Set([...v.names.keys(), ...ids])];
  const count = new Map();
  for (const id of all) count.set(readable(id), (count.get(readable(id)) ?? 0) + 1);
  v.names = new Map(all.map((id) => [id, count.get(readable(id)) > 1 ? id : readable(id)]));
}

const nameOf = (id) => state.visit.names.get(id) ?? readable(id);

const NUMBERS = ["no", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve"];
const inWords = (n) => NUMBERS[n] ?? String(n);
const counted = (n, one, many) => `${n} ${n === 1 ? one : many}`;

function someOf(items) {
  // One more name is shorter than "and 1 more".
  if (items.length <= LISTED + 1) return listOf(items);
  return `${items.slice(0, LISTED).join(", ")} and ${items.length - LISTED} more`;
}

function listOf(items) {
  if (items.length < 2) return items.join("");
  return `${items.slice(0, -1).join(", ")} and ${items.at(-1)}`;
}

/* DOM */

const byId = (id) => document.getElementById(id);

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key === "text") node.textContent = value;
    else if (key === "class") node.className = value;
    else if (key === "click") node.addEventListener("click", value);
    else node.setAttribute(key, value);
  }
  node.append(...children.filter(Boolean));
  return node;
}

function drawing(...parts) {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("viewBox", "0 0 40 44");
  svg.setAttribute("aria-hidden", "true");
  for (const [symbol, className] of parts) {
    const use = document.createElementNS(SVG_NS, "use");
    use.setAttribute("href", `#${symbol}`);
    use.setAttribute("width", "40");
    use.setAttribute("height", "44");
    if (className) use.setAttribute("class", className);
    svg.append(use);
  }
  return svg;
}

function announce(message) {
  byId("live").textContent = message;
}

function showNotice(message) {
  byId("notice").textContent = message;
  byId("notice").hidden = !message;
  if (message) announce(message);
}

/* Requests */

class Failed extends Error {
  constructor(status, detail) {
    super(detail);
    this.status = status;
    this.detail = detail;
  }
}

async function send(path, options) {
  const response = await fetch(path, options);
  const body = await response.json().catch(() => null);
  if (!response.ok) throw new Failed(response.status, body?.detail ?? "");
  return body;
}

// A request to the API of the visited company, as that person.
async function call(v, person, path, { body, method = body ? "POST" : "GET", signal = v.abort.signal } = {}) {
  const base = `/c/${v.slug}`;
  for (let attempt = 0; ; attempt += 1) {
    if (!v.tokens.has(person)) {
      const minted = await send(`${base}/dev/token`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ user_id: person }),
        signal,
      });
      v.tokens.set(person, minted.access_token);
    }
    const headers = { Authorization: `Bearer ${v.tokens.get(person)}` };
    if (body) headers["Content-Type"] = "application/json";
    try {
      return await send(base + path, { method, headers, body: body && JSON.stringify(body), signal });
    } catch (error) {
      if (error.status !== 401 || attempt > 0) throw error;
      v.tokens.delete(person);
    }
  }
}

function explain(error) {
  if (error instanceof TypeError) return "The demo server has stopped. Start nkrag demo again, then reload this page.";
  if (error.status === 503 && error.detail === "LLM unavailable") {
    return "The model is not running. Start the model server, then ask again.";
  }
  if (error.status === 503) {
    const cause = "The permission check is unavailable, so nobody gets an answer.";
    return `${cause} Check that the stack is running, then try again.`;
  }
  // For these the server writes a sentence meant for the page.
  if ([409, 422, 500].includes(error.status) && typeof error.detail === "string" && error.detail) {
    return /[.!?]$/.test(error.detail) ? error.detail : `${error.detail}.`;
  }
  if (error.status === 409) return "A sync is already running. Wait for it to finish, then try again.";
  return `The request failed with status ${error.status ?? "unknown"}. Try again.`;
}

/* Board */

const cellId = (person, documentId) => `${person} ${documentId}`;
const titleOf = (documentId) =>
  state.visit.board.documents.find((d) => d.id === documentId)?.title ?? "a document";
const entry = (board, person, documentId) =>
  board.access.find((a) => a.user_id === person && a.document_id === documentId);
const keysOf = (board, person) => board.access.filter((a) => a.user_id === person).map((a) => a.document_id);

async function readBoard(v) {
  const board = await call(v, v.item.admin, "/board");
  if (!current(v)) return;
  v.board = keepPlaces(v, board);
  v.places = { people: board.people.map((p) => p.id), documents: board.documents.map((d) => d.id) };
  learnNames(v, board.people.map((p) => p.id));
}

function providerLine({ provider, model }) {
  if (provider === "stub") return "Answers are quoted passages. No AI model is running.";
  // The demo refuses a compatible endpoint that is not on this computer (api/demo.py).
  if (provider === "openai_compat") return `Answers are written on this computer by ${model}.`;
  return `Answers are written by ${model}, a remote service.`;
}

function emptyCabinet(sentence) {
  state.drawn = "";
  state.cells.clear();
  const head = byId("people-row");
  head.replaceChildren(head.firstElementChild);
  byId("keys").classList.remove("many", "turn-names");
  byId("scroller").classList.remove("bounded");
  byId("scroller").removeAttribute("tabindex");
  byId("keys-body").replaceChildren(el("tr", {}, el("td", { class: "loading", text: sentence })));
}

// `clickable` is the open company's cabinet. A check shows the same keys, drawn but not pressable.
function buildCabinet({ people, documents }, clickable) {
  const names = people.map((p) => nameOf(p.id));
  const layout = JSON.stringify([clickable, people.map((p) => p.id), names, documents.map((d) => [d.id, d.title])]);
  if (layout === state.drawn) return;
  emptyCabinet("");
  state.drawn = layout;
  const many = people.length > SCROLL_PEOPLE;
  byId("keys").classList.toggle("many", many);
  byId("keys").classList.toggle("turn-names", names.some((name) => name.length > 6));
  if (many || documents.length > SCROLL_DOCUMENTS) {
    byId("scroller").classList.add("bounded");
    byId("scroller").setAttribute("tabindex", "0");
  }
  const head = byId("people-row");
  people.forEach((person, i) => {
    const label = el("span", { text: names[i], title: person.id });
    head.append(el("th", { scope: "col", class: "person" }, label));
  });
  const rows = documents.map((doc) => {
    const row = el("tr", {}, el("th", { scope: "row" }, el("span", { class: "title", text: doc.title })));
    for (const person of people) {
      const button =
        clickable &&
        el(
          "button",
          {
            type: "button",
            class: "slot",
            "aria-label": `Why can ${nameOf(person.id)} open ${doc.title}?`,
            "aria-controls": "panel",
            "aria-expanded": "false",
            click: () => choose(person.id, doc.id),
          },
          drawing(["hook"], ["key", "key"]),
        );
      const held =
        !clickable &&
        el(
          "span",
          { class: "slot" },
          drawing(["hook"], ["key", "key"]),
          el("span", { class: "hidden-text", text: "Has a key" }),
        );
      const empty = el(
        "span",
        { class: "slot" },
        drawing(["hook"], ["key", "ghost"]),
        el("span", { class: "hidden-text", text: "No key" }),
      );
      state.cells.set(cellId(person.id, doc.id), { button: button || held, empty });
      row.append(el("td", {}, button || held, empty));
    }
    return row;
  });
  if (rows.length) byId("keys-body").replaceChildren(...rows);
  else emptyCabinet("No keys to show yet.");
}

function renderCabinet() {
  const v = state.visit;
  const clickable = v.view === "open";
  const shown = clickable ? v.board : v.check;
  if (!shown) return;
  buildCabinet(shown, clickable);
  const held = new Set(shown.access.map((a) => cellId(a.user_id, a.document_id)));
  const used = new Set();
  for (const [person, answer] of clickable ? v.answers : []) {
    if (answer.status !== "done") continue;
    for (const citation of answer.data.citations) used.add(cellId(person, citation.document_id));
  }
  const selected = v.selected && cellId(v.selected.person, v.selected.document);
  for (const [id, { button, empty }] of state.cells) {
    button.hidden = !held.has(id);
    empty.hidden = held.has(id);
    if (!clickable) continue;
    button.disabled = isBusy(v);
    button.classList.toggle("turned", used.has(id));
    if (used.has(id)) button.setAttribute("aria-describedby", "used");
    else button.removeAttribute("aria-describedby");
    button.setAttribute("aria-expanded", String(id === selected));
    empty.classList.toggle("leaving", v.lost.has(id));
  }
}

/* Why this key */

function choose(person, documentId) {
  state.visit.selected = { person, document: documentId };
  byId("report").hidden = true;
  renderCabinet();
  renderPanel();
  byId("panel").focus({ preventScroll: true });
  byId("panel").scrollIntoView({ block: "nearest" });
}

function renderPanel() {
  const v = state.visit;
  const panel = byId("panel");
  const access = v.selected && v.board && entry(v.board, v.selected.person, v.selected.document);
  if (!access) {
    panel.replaceChildren(el("p", { text: "Choose a key to see why that person has it." }));
    return;
  }
  const person = access.user_id;
  const name = nameOf(person);
  const groups = v.board.people.find((p) => p.id === person)?.groups ?? [];
  const byGroup = access.via.includes("group");
  const byFolder = access.via.includes("folder");
  const actions = [];
  const parts = [el("h3", { text: `Why ${name} can open ${titleOf(access.document_id)}` })];
  const act = (label, path, body) =>
    el("button", { type: "button", text: label, click: () => takeAway(person, access.document_id, path, body) });

  if (access.via.includes("everyone")) {
    parts.push(
      el("p", {
        text: "Everyone in the company can open this document, so there is no single key to take away here.",
      }),
    );
  }
  if (access.via.includes("direct")) {
    parts.push(el("p", { text: `${name} is named on this document.` }));
    actions.push(
      act("Take this key away", "/admin/acl/revoke", { user_id: person, document_id: access.document_id }),
    );
  }
  if (byGroup) parts.push(el("p", { text: `A group that ${name} belongs to is on this document.` }));
  if (byFolder) parts.push(el("p", { text: `This document is in a folder that ${name} can view.` }));
  if ((byGroup || byFolder) && groups.length) {
    parts.push(el("p", { class: "small", text: "Leaving a group can take other keys with it." }));
    for (const group of groups) {
      actions.push(act(`Remove ${name} from ${group}`, "/admin/groups/remove-member", { user_id: person, group }));
    }
  }
  if (actions.length) {
    for (const button of actions) button.disabled = isBusy(v);
    parts.push(el("div", { class: "actions" }, ...actions));
  }
  panel.replaceChildren(...parts);
}

function report(...sentences) {
  const box = byId("report");
  box.replaceChildren(...sentences.filter(Boolean).map((text) => el("p", { text })));
  box.hidden = false;
}

const ROUTES = {
  everyone: "the company-wide grant",
  direct: "a grant by name",
  group: "a group",
  folder: "a folder",
};

/* Actions */

// Enables what can be used now. Called after every change of view or of busy.
function controls() {
  const v = state.visit;
  const busy = isBusy(v);
  byId("company").disabled = busy;
  byId("check").disabled = busy;
  byId("ask").disabled = busy || !v.board;
  for (const button of document.querySelectorAll(".presets button, .actions button, .check-body button")) {
    button.disabled = busy || (!v.board && v.view === "open");
  }
  byId("reset").disabled = busy || !v.board || (v.board.revoked === 0 && !v.resetIncomplete);
  renderCabinet();
}

function setBusy(v, busy) {
  v.busy = busy;
  controls();
}

function stopRound(v) {
  v.round += 1;
  v.controller?.abort();
}

const citedTitles = (answer) => [...new Set(answer?.data?.citations.map((c) => c.title) ?? [])];

// Runs one change, re-reads the board whatever happened, then asks again where it matters.
async function change(request, describe, person) {
  const v = state.visit;
  if (isBusy(v)) return;
  stopRound(v);
  v.lost.clear();
  showNotice("");
  setBusy(v, true);
  const unfinished = [...v.answers].filter(([, a]) => a.status !== "done").map(([id]) => id);
  const old = v.board;
  let failure = null;
  report("Working");
  announce("Working");
  byId("report").focus({ preventScroll: true });
  try {
    await request();
  } catch (error) {
    failure = error;
  }
  if (!current(v)) return;
  try {
    await readBoard(v);
  } catch (error) {
    if (!current(v)) return;
    // Without a fresh board nothing shown can be trusted as current, so every control but the menu stays disabled.
    v.answers.clear();
    v.selected = null;
    v.board = null;
    renderAnswers();
    renderPanel();
    emptyCabinet("The cabinet could not be read.");
    setBusy(v, false);
    // Reloading does not help while the server is down, and its sentence already says what to do.
    const stopped = error instanceof TypeError;
    const why = explain(stopped ? error : (failure ?? error));
    report("The cabinet could not be read again.", stopped ? why : "Reload this page.");
    showNotice(why);
    return;
  }
  if (!current(v)) return;
  const changed = [];
  for (const { id } of v.board.people) {
    const had = keysOf(old, id);
    const has = keysOf(v.board, id);
    const lost = had.filter((doc) => !has.includes(doc));
    const gained = has.filter((doc) => !had.includes(doc));
    for (const doc of lost) v.lost.add(cellId(id, doc));
    if (lost.length || gained.length) changed.push({ id, lost, gained });
  }
  const again = new Set([...changed.map((c) => c.id), ...unfinished]);
  const sentences = describe(changed, again, failure);
  for (const [id, answer] of v.answers) {
    // "Before" and "Now" belong to the last action only.
    if (again.has(id) || !answer.before) continue;
    delete answer.before;
    renderAnswer(id);
  }
  for (const id of again) {
    const had = v.answers.get(id);
    // An interrupted round has no new answer yet, so the earlier one still stands.
    const before = had?.status === "done" ? citedTitles(had) : had?.before;
    v.answers.set(id, { status: "waiting", before });
  }
  setBusy(v, false);
  renderPanel();
  // The other rows keep whatever the presenter opened.
  for (const id of again) renderAnswer(id);
  const said = (failure ? [explain(failure), ...sentences] : sentences).filter(Boolean);
  report(...said);
  byId("report").scrollIntoView({ block: "nearest" });
  announce(said.join(" "));
  const ids = v.board.people.map((p) => p.id).filter((id) => again.has(id));
  // One announcement for the whole action: a per-answer one would replace the lost keys at once.
  if (!(await ask(ids, { quiet: true }))) return;
  announce([...said, ...ids.map((id) => outcome(id, v.answers.get(id)))].join(" "));
  if (person) showAnswer(person);
}

const answerRow = (id) => document.querySelector(`#answers [data-person="${CSS.escape(id)}"]`);

// Beside the cabinet the row is scrolled into view. Stacked, that would hide the report, so it offers a button.
function showAnswer(id) {
  const row = answerRow(id);
  if (!row) return;
  if (window.matchMedia("(min-width: 1080px)").matches) {
    row.scrollIntoView({ block: "nearest" });
    return;
  }
  const show = () => {
    row.focus({ preventScroll: true });
    row.scrollIntoView({ block: "start" });
  };
  const button = el("button", { type: "button", text: `Show ${nameOf(id)}'s answer`, click: show });
  byId("report").append(el("div", { class: "actions" }, button));
  byId("report").scrollIntoView({ block: "nearest" });
}

function takeAway(person, documentId, path, body) {
  const v = state.visit;
  const name = nameOf(person);
  const old = v.board;
  change(
    () => call(v, v.item.admin, path, { body }),
    (changed, again) => {
      again.add(person);
      const lost = changed.find((c) => c.id === person)?.lost ?? [];
      const count = lost.length === 1 ? "1 key" : `${lost.length} keys`;
      // The clicked document, then any other one that lost a route and stayed: both boards say which.
      const narrowed = keysOf(v.board, person).filter((doc) => {
        const now = entry(v.board, person, doc).via;
        return entry(old, person, doc)?.via.some((route) => !now.includes(route));
      });
      const stayed = [...new Set([documentId, ...narrowed])].filter((doc) => entry(v.board, person, doc));
      return [
        lost.length ? `${name} lost ${count}: ${listOf(lost.map(titleOf))}.` : `${name} lost no keys.`,
        ...stayed.map((doc) => {
          const routes = entry(v.board, person, doc).via.map((route) => ROUTES[route]);
          return `${name} can still open ${titleOf(doc)} through ${listOf(routes)}.`;
        }),
      ];
    },
    person,
  );
}

function reset() {
  const v = state.visit;
  v.selected = null;
  change(
    async () => {
      const before = v.resetIncomplete;
      v.resetIncomplete = true;
      try {
        await call(v, v.item.admin, "/reset", { method: "POST" });
      } catch (error) {
        // A refusal changed nothing.
        if (error.status === 409 || error.status === 422) v.resetIncomplete = before;
        if (error.status === 409) v.mustLoad = true;
        throw error;
      }
      v.resetIncomplete = false;
    },
    (changed, _again, failure) => {
      if (failure?.status === 409) {
        return ["No keys were put back."];
      }
      const regained = changed.filter((c) => c.gained.length).map((c) => nameOf(c.id));
      if (v.resetIncomplete || v.board.revoked) {
        return ["Not all keys are back. Choose Put all keys back to try again."];
      }
      return ["All keys are back.", regained.length ? `Keys returned to ${listOf(regained)}.` : ""];
    },
  );
}

/* Answers */

function outcome(id, answer) {
  if (answer.status !== "done") return `${nameOf(id)}: ${answer.problem}`;
  const titles = citedTitles(answer);
  return `${nameOf(id)} has an answer.${titles.length ? ` Based on ${listOf(titles)}.` : ""}`;
}

// Resolves to false when a newer round or company replaced this one or the server could not answer.
async function ask(ids, { quiet = false } = {}) {
  const v = state.visit;
  stopRound(v);
  const round = v.round;
  const controller = new AbortController();
  v.controller = controller;
  const stale = () => !current(v) || round !== v.round;
  const question = v.question;
  const k = state.provider === "stub" ? 1 : 4;
  for (const [position, id] of ids.entries()) {
    const before = v.answers.get(id)?.before;
    v.answers.set(id, { status: "asking", before });
    renderAnswer(id);
    let result;
    try {
      const data = await call(v, id, "/query", { body: { question, k }, signal: controller.signal });
      result = { status: "done", data, before };
    } catch (error) {
      if (stale()) return false;
      const problem = explain(error);
      // The server, the model or the permission check is down: the rest would fail the same way.
      if (error instanceof TypeError || error.status === 503) {
        for (const rest of ids.slice(position)) {
          v.answers.set(rest, { status: "failed", problem: "No answer." });
          renderAnswer(rest);
        }
        renderCabinet();
        showNotice(problem);
        return false;
      }
      result = { status: "failed", problem, before };
    }
    if (stale()) return false;
    v.answers.set(id, result);
    renderAnswer(id);
    renderCabinet();
    if (!quiet) announce(outcome(id, result));
  }
  return true;
}

function askEveryone(question) {
  const v = state.visit;
  if (!v || isBusy(v) || !v.board || !question.trim()) return;
  v.question = question;
  v.answers = new Map(v.board.people.map((p) => [p.id, { status: "waiting" }]));
  v.lost.clear();
  byId("asked").textContent = `Asked: ${question}`;
  byId("report").hidden = true;
  showNotice("");
  renderAnswers();
  renderCabinet();
  ask(v.board.people.map((p) => p.id));
}

function answerParts(id, answer) {
  const name = nameOf(id);
  const parts = [];
  const earlier = answer.before?.length ? answer.before : null;
  if (earlier) parts.push(el("p", { class: "basis" }, "Before, based on ", el("q", { text: listOf(earlier) })));
  if (answer.status === "waiting") parts.push(el("p", { class: "small", text: "Waiting" }));
  if (answer.status === "asking") parts.push(el("p", { text: `Asking ${name}` }));
  if (answer.status === "failed") parts.push(el("p", { class: "problem", text: answer.problem }));
  if (answer.status !== "done") return parts;

  const { data } = answer;
  const stub = state.provider === "stub";
  const titles = citedTitles(answer);
  const full = stub ? tidy(decode(data.answer), data.citations) : decode(data.answer);
  // The source comes first: it is what differs between people, and it has to show without scrolling.
  if (titles.length) {
    const label = earlier ? "Now, based on " : "Based on ";
    const intro = stub && el("span", { class: "intro", text: `Closest passage ${name} can open` });
    parts.push(el("p", { class: "basis" }, label, el("q", { text: listOf(titles) }), intro && " ", intro));
  } else if (earlier) {
    parts.push(el("p", { class: "basis", text: "Now, based on no document" }));
  }
  // Planted orders can fill the first lines and push the real sentence past the cut, so such a passage is shown whole.
  const cut = full.length > CUT_AT && !data.citations.some((c) => c.injection_flag);
  const preview = () => (cut && !answer.expanded ? shorten(full) : full);
  const text = el("p", { class: "quoted", text: preview() });
  parts.push(text);
  const controls = [];
  if (cut) {
    const more = el("button", {
      type: "button",
      class: "more",
      text: answer.expanded ? "Show less" : "Show all",
      "aria-expanded": String(Boolean(answer.expanded)),
      click: () => {
        answer.expanded = !answer.expanded;
        text.textContent = preview();
        more.textContent = answer.expanded ? "Show less" : "Show all";
        more.setAttribute("aria-expanded", String(answer.expanded));
      },
    });
    controls.push(more);
  }
  const flagged = new Set(data.citations.filter((c) => c.injection_flag).map((c) => c.title));
  for (const title of flagged) {
    const which = titles.length > 1 ? ` (${title})` : "";
    const warning = "This document contains text that tries to give the assistant orders.";
    parts.push(el("p", { class: "flag", text: `${warning}${which}` }));
  }
  controls.push(
    el(
      "details",
      {},
      el("summary", { text: "What the API returned" }),
      el("pre", { tabindex: "0", text: JSON.stringify(data, null, 2) }),
    ),
  );
  parts.push(el("div", { class: "controls" }, ...controls));
  return parts;
}

function groupLine({ groups, admin }) {
  return [...groups, ...(admin ? ["admin"] : [])].join(", ") || "No groups";
}

function renderAnswer(id) {
  const row = answerRow(id);
  if (!row) return;
  const { board, answers } = state.visit;
  const open = row.querySelector("details")?.open;
  row.querySelector(".groups").textContent = groupLine(board.people.find((p) => p.id === id));
  row.querySelector(".said").replaceChildren(...answerParts(id, answers.get(id)));
  const details = row.querySelector("details");
  if (details && open) details.open = true;
}

function renderAnswers() {
  const { board, answers } = state.visit;
  const rows = (board?.people ?? [])
    .filter((person) => answers.has(person.id))
    .map((person) =>
      el(
        "li",
        { class: "person-row", "data-person": person.id, tabindex: "-1" },
        el(
          "div",
          { class: "who" },
          el("h3", { text: nameOf(person.id) }),
          el("p", { class: "small groups", text: groupLine(person) }),
        ),
        el("div", { class: "said" }, ...answerParts(person.id, answers.get(person.id))),
      ),
    );
  byId("answers").replaceChildren(...rows);
}

/* Views */

const NOTES = {
  open:
    "Only you see this cabinet. The people in it are never told which documents they can't open. " +
    "A turned key marks a document used in that person's answer.",
  check: "Only you see this cabinet. It shows the keys as they would hang.",
  changes: "Only you see this cabinet. It shows the keys as they would hang after loading the folder.",
};

// A check of an open company is about changes.
// Only a company that is being served has an admin, also while the list calls it "loading".
const isReload = (v) => Boolean(v.item.admin) || Boolean(v.check?.changes);

function headline(people) {
  const n = people?.length;
  const keys = !n ? "a set of keys each" : n === 1 ? "one set of keys" : `${inWords(n)} sets of keys`;
  byId("headline").textContent = `One question, ${keys}`;
  const all = n === 2 ? "both" : `all ${inWords(n)}`;
  byId("question-label").textContent = n > 1 ? `Question for ${all} people` : "Question for everyone";
}

function paint() {
  const v = state.visit;
  const open = v.view === "open";
  byId("ask-form").hidden = !open;
  byId("under").hidden = !open;
  byId("check").hidden = !open;
  byId("open-tools").hidden = !open;
  byId("answers-column").hidden = !open;
  byId("check-column").hidden = open;
  byId("cabinet-column").hidden = v.view === "gone";
  byId("cabinet-note").textContent = open ? NOTES.open : isReload(v) ? NOTES.changes : NOTES.check;
  headline((open ? v.board : v.check)?.people);
  controls();
}

function presets() {
  const v = state.visit;
  const offered = v.item.questions.length
    ? v.item.questions
    : v.board.documents.slice(0, 5).map((d) => ({ label: d.title, question: `What does "${d.title}" say?` }));
  const buttons = offered.map(({ label, question }) =>
    el("button", {
      type: "button",
      text: label,
      "data-question": question,
      click: () => {
        byId("question").value = question;
        askEveryone(question);
      },
    }),
  );
  byId("presets").replaceChildren(...buttons.map((button) => el("li", {}, button)));
  return offered[0]?.question ?? "";
}

function renderUnread() {
  const { unread } = state.visit.item;
  const box = byId("unread");
  box.hidden = !unread.length;
  if (box.hidden) return box.replaceChildren();
  box.replaceChildren(
    el("p", { text: "These documents could not be read, so they are not loaded." }),
    el("ul", {}, ...unread.map(({ path, reason }) => el("li", { text: `${path}: ${reason}` }))),
  );
}

async function showOpen() {
  const v = state.visit;
  v.view = "open";
  v.confirming = false;
  renderUnread();
  renderAnswers();
  renderPanel();
  if (v.board) {
    paint();
    // A check opened before the first round leaves nothing asked.
    if (!v.answers.size) askEveryone(byId("question").value);
    return;
  }
  emptyCabinet("Reading the cabinet");
  byId("presets").replaceChildren();
  paint();
  try {
    await readBoard(v);
  } catch (error) {
    if (!current(v) || v.view !== "open") return;
    emptyCabinet("The cabinet could not be read.");
    showNotice(explain(error));
    return;
  }
  if (!current(v)) return;
  const first = presets();
  byId("question").value = v.question || first;
  if (v.view !== "open") return;
  paint();
  askEveryone(byId("question").value);
  if (v.item.error) showNotice(v.item.error);
}

/* The check */

function section(title, sentences, className = "") {
  if (!sentences.length) return null;
  const list = (texts) => el("ul", {}, ...texts.map((text) => el("li", { text })));
  const cut = sentences.length > LISTED + 1 ? LISTED : sentences.length;
  const rest = sentences.slice(cut);
  const more = rest.length && el("details", {}, el("summary", { text: `Show ${rest.length} more` }), list(rest));
  return el("div", { class: `part ${className}` }, el("h3", { text: title }), list(sentences.slice(0, cut)), more);
}

function changeLines(changes) {
  const lines = [];
  if (changes.people_added.length) lines.push(`New people: ${listOf(changes.people_added.map(nameOf))}.`);
  if (changes.people_removed.length) lines.push(`People removed: ${listOf(changes.people_removed.map(nameOf))}.`);
  for (const [list, verb] of [[changes.gained, "gains"], [changes.lost, "loses"]]) {
    const byPerson = new Map();
    for (const { user_id: id, title } of list) byPerson.set(id, [...(byPerson.get(id) ?? []), title]);
    for (const [id, titles] of byPerson) lines.push(`${nameOf(id)} ${verb} ${someOf(titles)}.`);
  }
  for (const [list, what] of [
    [changes.admins_added, "New admins"],
    [changes.admins_removed, "No longer admins"],
  ]) {
    if (list.length) lines.push(`${what}: ${listOf(list.map(nameOf))}.`);
  }
  for (const [list, what] of [
    [changes.documents_added, "New documents"],
    [changes.documents_removed, "Documents removed"],
    [changes.documents_edited, "Documents edited"],
  ]) {
    if (list.length) lines.push(`${what}: ${someOf(list)}.`);
  }
  return lines;
}

function progressText({ progress }) {
  if (!progress) return "Loading";
  // Storage is set up before the first document is read, which on a first open is most of the wait.
  if (!progress.done) return `Getting ready to load ${counted(progress.total, "document", "documents")}`;
  return `${progress.done} of ${progress.total} documents`;
}

function deletion() {
  const v = state.visit;
  if (!v.item.stored && v.item.state !== "open") return null;
  if (running(v.item)) return null;
  const button = (text, click, className = "") => el("button", { type: "button", class: className, text, click });
  if (!v.confirming) {
    const ask = () => {
      v.confirming = true;
      renderCheck();
      byId("confirm").focus();
    };
    return el("div", { class: "part" }, button("Delete stored data", ask, "delete"));
  }
  const keep = () => {
    v.confirming = false;
    renderCheck();
    document.querySelector("#check-body .delete").focus();
  };
  const sentence = "This deletes the database and the permissions the demo made. The company folder stays.";
  return el(
    "div",
    { class: "part confirm", id: "confirm", tabindex: "-1", role: "group", "aria-label": sentence },
    el("p", { text: sentence }),
    el("div", { class: "actions" }, button("Delete it", deleteData, "danger"), button("Keep it", keep)),
  );
}

function checkParts(v) {
  const { check, item } = v;
  const reload = isReload(v);
  const parts = [];
  const message = v.message || item.error;
  const actions = [];
  if (!check) parts.push(el("p", { class: "part", text: message ? "" : "Reading the folder" }));
  else {
    const titles = (ids) => ids.map((id) => check.documents.find((d) => d.id === id)?.title ?? "a document");
    const lines = check.changes ? changeLines(check.changes) : [];
    if (check.changes) {
      // A group or a folder rule can change without moving anyone, and still has to be loaded.
      const nothing = check.changes.not_loaded
        ? "Nobody gains or loses a document, but the folder is not what was last loaded."
        : "Nothing changes for any person or document.";
      parts.push(section("What changes", lines) ?? el("p", { class: "part", text: nothing }));
    }
    if (check.fingerprint) {
      const people = counted(check.people.length, "person", "people");
      const documents = counted(check.documents.length, "document", "documents");
      const count = el("p", { class: "part", text: `${people} and ${documents}.` });
      // For a closed company the count comes first; for changes, what changes does.
      if (check.changes) parts.push(count);
      else parts.unshift(count);
    }
    parts.push(
      section("What must be fixed", check.problems, "problem"),
      section("Warnings", check.warnings),
      section("Everyone can open", titles(check.everyone)),
      section("Nobody can open", titles(check.nobody)),
    );
    // Without it, a document whose only key was taken looks like a mistake in acl.yaml.
    if (reload && check.revoked) parts.push(el("p", { class: "part", text: "Keys you took away earlier stay away." }));
    // The check of a closed company does not read its database, so it cannot tell which keys those are.
    const kept = "If you took keys away earlier, they stay away, even where this cabinet shows them.";
    if (!reload && item.stored) parts.push(el("p", { class: "part", text: kept }));
    const label = reload ? "Load these changes" : "Open this company";
    if (running(item)) {
      actions.push(el("button", { type: "button", class: "primary", text: label, disabled: "" }));
      actions.push(el("span", { id: "progress", text: progressText(item) }));
    } else if (check.can_load && (!check.changes || check.changes.not_loaded || lines.length || v.mustLoad || item.error)) {
      actions.push(el("button", { type: "button", class: "primary", text: label, click: load }));
    }
  }
  // At the top, where the view starts again after a failed load: the rest can be long.
  // A problem with the folder name is also the item's error: said once.
  if (message && !check?.problems.includes(message)) parts.unshift(el("p", { class: "part flag", text: message }));
  if (reload && !running(item)) actions.push(el("button", { type: "button", text: "Back", click: back }));
  if (actions.length) parts.push(el("div", { class: "part actions" }, ...actions));
  parts.push(deletion());
  return parts.filter((part) => part && part.textContent);
}

function renderCheck() {
  const v = state.visit;
  const { name, slug, folder } = v.item;
  let title = `Before you ${isReload(v) ? "load the changes to" : "open"} ${name}`;
  let parts;
  if (v.view === "gone") {
    title = folder ? `${name} cannot be opened` : `The folder of ${name} is gone`;
    const why = folder ? v.item.error : "What is stored for this company can only be deleted.";
    parts = [el("p", { class: "part", text: why })];
    if (v.message) parts.push(el("p", { class: "part flag", text: v.message }));
    parts.push(deletion());
    parts = parts.filter(Boolean);
  } else {
    parts = checkParts(v);
  }
  byId("check-heading").textContent = title;
  byId("check-body").replaceChildren(...parts);
  byId("cabinet-note").textContent = isReload(v) ? NOTES.changes : NOTES.check;
}

function summary(v) {
  const { check } = v;
  if (!check) return v.message;
  const must = check.problems.length ? `${counted(check.problems.length, "thing", "things")} to fix.` : "";
  const message = v.message || v.item.error;
  const said = check.problems.includes(message) ? "" : message;
  return [byId("check-heading").textContent + ".", must, said].filter(Boolean).join(" ");
}

// What was on the open cabinet keeps its row and column: a row must not move away while its key leaves the hook, and
// before and after a load can be compared. `shown` is a board or a check.
function keepPlaces(v, shown) {
  for (const [list, ids] of Object.entries(v.places)) {
    const place = (x) => (ids.includes(x.id) ? ids.indexOf(x.id) : ids.length);
    shown[list].sort((a, b) => place(a) - place(b));
  }
  return shown;
}

// Resolves once the newest check of this visit is on screen; an older reply is dropped.
async function readCheck() {
  const v = state.visit;
  const read = ++v.checkRead;
  let check = null;
  let failure = null;
  try {
    check = keepPlaces(v, await send(`/companies/${v.slug}/check`, { signal: v.abort.signal }));
  } catch (error) {
    failure = error;
  }
  if (!current(v) || read !== v.checkRead) return;
  if (failure) {
    v.message = explain(failure);
    emptyCabinet("The folder could not be checked.");
  } else {
    v.check = check;
    learnNames(v, [...check.people.map((p) => p.id), ...(check.changes?.people_removed ?? [])]);
  }
  renderCheck();
  headline(v.check?.people);
  renderCabinet();
  announce(summary(v));
}

function showCheck() {
  const v = state.visit;
  v.view = "check";
  v.check = null;
  v.confirming = false;
  emptyCabinet("Reading the folder");
  paint();
  renderCheck();
  return readCheck();
}

function back() {
  const v = state.visit;
  v.checkRead += 1;
  v.check = null;
  v.message = "";
  emptyCabinet("Reading the cabinet");
  showOpen();
  byId("check").focus();
}

/* Loading and deleting */

const find = (slug) => state.companies.find((c) => c.slug === slug);

function renderCompanies() {
  const select = byId("company");
  const options = state.companies.map((c) => [c.slug, c.folder ? c.name : `${c.name} (folder gone)`]);
  const key = JSON.stringify(options);
  if (select.dataset.options !== key) {
    select.dataset.options = key;
    select.replaceChildren(...options.map(([value, text]) => el("option", { value, text })));
  }
  // Two folders can give one slug: leave the chosen one of them selected.
  if (state.visit && select.options[select.selectedIndex]?.value !== state.visit.slug) select.value = state.visit.slug;
}

// Resolves to false when a newer request, or a load or delete, has made this reply old.
async function readList() {
  const read = ++state.listRead;
  const list = await send("/companies");
  if (read !== state.listRead) return false;
  state.companies = list.companies;
  state.provider = list.provider;
  state.model = list.model;
  renderCompanies();
  byId("provider").textContent = providerLine(list);
  byId("provider-note").hidden = list.provider !== "stub";
  return true;
}

function replaceItem(item) {
  state.listRead += 1;
  state.companies = state.companies.map((c) => (c.slug === item.slug ? item : c));
}

async function load() {
  const v = state.visit;
  if (isBusy(v)) return;
  v.message = "";
  v.confirming = false;
  setBusy(v, true);
  byId("check-heading").focus();
  announce("Loading");
  let item;
  try {
    item = await send(`/companies/${v.slug}/load`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ fingerprint: v.check.fingerprint }),
      signal: v.abort.signal,
    });
  } catch (error) {
    if (!current(v)) return;
    v.busy = false;
    v.message = explain(error);
    // Either the folder changed or a load is already running: look again, and keep the sentence in sight.
    if (await readList().catch(() => false)) v.item = find(v.slug) ?? v.item;
    if (!current(v)) return;
    await readCheck();
    if (current(v)) follow();
    return;
  }
  if (!current(v)) return;
  replaceItem(item);
  v.item = item;
  v.busy = false;
  renderCheck();
  controls();
  follow({ started: true });
}

// Polls until the visited company is no longer loading, then shows what came of it.
async function follow({ started = false } = {}) {
  const v = state.visit;
  // A short load can be over before the first poll, so one started here always reports its end.
  if (!started && !running(v.item)) {
    controls();
    return;
  }
  while (running(v.item)) {
    await new Promise((resolve) => setTimeout(resolve, POLL_MS));
    if (!current(v)) return;
    try {
      const fresh = await readList();
      if (!current(v)) return;
      if (fresh) v.item = find(v.slug) ?? { ...v.item, state: "closed", progress: null };
    } catch (error) {
      if (!current(v)) return;
      showNotice(explain(error));
      // A stopped server will not answer the next poll either.
      if (error instanceof TypeError) return;
    }
    const line = byId("progress");
    if (line) line.textContent = progressText(v.item);
  }
  const held = [document.body, byId("check-heading")].includes(document.activeElement);
  stopRound(v);
  v.board = null;
  v.answers = new Map();
  v.selected = null;
  v.lost.clear();
  byId("asked").textContent = "";
  if (v.item.state === "open" && !v.item.error) {
    v.mustLoad = false;
    v.resetIncomplete = false;
    v.check = null;
    byId("report").hidden = true;
    const unread = v.item.unread.length;
    const left = unread ? ` ${counted(unread, "document", "documents")} could not be read.` : "";
    announce(`${v.item.name} is open.${left}`);
    showOpen();
    if (held) byId("answers-heading").focus();
    return;
  }
  v.message = v.item.error ?? "";
  controls();
  await readCheck();
}

async function deleteData() {
  const v = state.visit;
  if (isBusy(v)) return;
  stopRound(v);
  setBusy(v, true);
  byId("check-heading").focus();
  announce("Deleting");
  let message = "";
  try {
    await send(`/companies/${v.slug}/data`, { method: "DELETE", signal: v.abort.signal });
  } catch (error) {
    message = explain(error);
  }
  if (!current(v)) return;
  state.listRead += 1;
  try {
    await readList();
  } catch (error) {
    message = explain(error);
  }
  if (!current(v)) return;
  // A company whose folder is gone leaves the list with its data.
  const shown = show(find(v.slug) ?? state.companies[0], message);
  const next = state.visit;
  byId(next.view === "open" ? "answers-heading" : "check-heading").focus();
  await shown;
  if (current(next)) announce(message || "The stored data is deleted.");
}

/* Switching */

function show(item, message = "") {
  const old = state.visit;
  old?.abort.abort();
  old?.controller?.abort();
  const v = newVisit(item);
  v.message = message;
  state.visit = v;
  history.replaceState(null, "", item.slug ? `#${item.slug}` : location.pathname);
  byId("company").selectedIndex = state.companies.indexOf(item);
  byId("question").value = "";
  byId("asked").textContent = "";
  byId("report").hidden = true;
  byId("report").replaceChildren();
  byId("answers").replaceChildren();
  showNotice("");
  announce(`Showing ${item.name}.`);
  // A second folder of one slug would be checked, and loaded, as the first one.
  if (!item.folder || !item.slug || find(item.slug) !== item) {
    v.view = "gone";
    emptyCabinet("");
    paint();
    renderCheck();
    announce(`${byId("check-heading").textContent}.`);
    return Promise.resolve();
  }
  if (item.state === "open" && !running(item)) return showOpen();
  return showCheck().then(() => {
    if (current(v)) follow();
  });
}

function fromHash() {
  const slug = location.hash.slice(1);
  return (slug && find(slug)) || state.companies[0];
}

// The folders may have changed while the window was away.
async function lookAgain() {
  const v = state.visit;
  if (!v || isBusy(v)) return;
  try {
    if (!(await readList())) return;
  } catch {
    return; // The next action says what is wrong.
  }
  if (!current(v) || isBusy(v)) return;
  const item = find(v.slug);
  if (!item) return show(state.companies[0]);
  if (v.view === "gone") {
    const same = (c) => c.slug === v.slug && ["name", "folder", "error"].every((key) => c[key] === v.item[key]);
    // The folder is back, or was renamed.
    if (!state.companies.some(same)) show(item);
    return;
  }
  // Without a folder it can only be deleted. A closed one is not served, so the open page would only get "not open".
  if (!item.folder || (v.item.state === "open" && item.state === "closed")) return show(item);
  if (v.view !== "check" || !v.check) return;
  const read = ++v.checkRead;
  const check = await send(`/companies/${v.slug}/check`, { signal: v.abort.signal }).catch(() => null);
  if (!current(v) || read !== v.checkRead || !check || isBusy(v)) return;
  keepPlaces(v, check);
  // Drawn again only when something differs, so an open question about deleting stays.
  if (JSON.stringify(check) === JSON.stringify(v.check)) return;
  v.item = item;
  v.check = check;
  v.message = "";
  learnNames(v, check.people.map((p) => p.id));
  const inside = byId("check-body").contains(document.activeElement);
  renderCheck();
  headline(check.people);
  renderCabinet();
  if (inside) byId("check-heading").focus({ preventScroll: true });
  announce(`The folder changed. ${summary(v)}`);
}

/* Start */

async function start() {
  const input = byId("question");
  byId("ask-form").addEventListener("submit", (event) => {
    event.preventDefault();
    askEveryone(input.value);
  });
  input.addEventListener("keydown", (event) => {
    // The box is a textarea so a long question wraps; Enter still asks.
    if (event.key !== "Enter" || event.shiftKey || event.isComposing) return;
    event.preventDefault();
    byId("ask-form").requestSubmit();
  });
  byId("reset").addEventListener("click", reset);
  byId("company").addEventListener("change", (event) => show(state.companies[event.target.selectedIndex]));
  byId("check").addEventListener("click", () => {
    state.visit.message = "";
    showNotice("");
    showCheck();
    byId("check-heading").focus();
  });
  window.addEventListener("hashchange", () => {
    const v = state.visit;
    if (!v) return;
    if (isBusy(v)) history.replaceState(null, "", `#${v.slug}`);
    else if (location.hash.slice(1) !== v.slug) show(fromHash());
  });
  window.addEventListener("focus", lookAgain);
  try {
    await readList();
  } catch (error) {
    emptyCabinet("The cabinet could not be read.");
    showNotice(explain(error));
    return;
  }
  show(fromHash());
}

if (typeof document !== "undefined") start();
