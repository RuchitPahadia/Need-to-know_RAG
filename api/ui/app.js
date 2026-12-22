"use strict";

// Text from the server only ever reaches the page through textContent.

const ADMIN = "sam";
const CUT_AT = 180; // keeps the FAQ's "Exact band figures are confidential", and the third person's source on screen
const STUB_HEADER = /^Relevant passages from documents you can access:\s*/;
const SVG_NS = "http://www.w3.org/2000/svg";

const state = {
  board: null,
  tokens: new Map(),
  question: "",
  round: 0,
  controller: null,
  answers: new Map(), // person id -> {status, data, problem, before, expanded}
  busy: false,
  resetIncomplete: false, // a reset failed part way: it must stay possible to run it again
  selected: null, // {person, document}
  lost: new Set(), // "person document" keys that just left their hooks
  layout: "",
  cells: new Map(), // "person document" -> {button, empty}
};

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

const nameOf = (id) => id.charAt(0).toUpperCase() + id.slice(1);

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

async function call(person, path, { body, method = body ? "POST" : "GET", signal } = {}) {
  for (let attempt = 0; ; attempt += 1) {
    if (!state.tokens.has(person)) {
      const minted = await send("/dev/token", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ user_id: person }),
        signal,
      });
      state.tokens.set(person, minted.access_token);
    }
    const headers = { Authorization: `Bearer ${state.tokens.get(person)}` };
    if (body) headers["Content-Type"] = "application/json";
    try {
      return await send(path, { method, headers, body: body && JSON.stringify(body), signal });
    } catch (error) {
      if (error.status !== 401 || attempt > 0) throw error;
      state.tokens.delete(person);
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
  if (error.status === 409) return "A sync is already running. Wait for it to finish, then try again.";
  return `The request failed with status ${error.status ?? "unknown"}. Try again.`;
}

/* Board */

const cellId = (person, documentId) => `${person} ${documentId}`;
const titleOf = (documentId) => state.board.documents.find((d) => d.id === documentId)?.title ?? "a document";
const entry = (board, person, documentId) =>
  board.access.find((a) => a.user_id === person && a.document_id === documentId);
const keysOf = (board, person) => board.access.filter((a) => a.user_id === person).map((a) => a.document_id);

async function readBoard() {
  const board = await call(ADMIN, "/demo/board");
  // Rows keep the order first shown: a row must not move away while its key leaves the hook.
  const shown = state.board?.documents.map((d) => d.id) ?? [];
  const place = (d) => (shown.includes(d.id) ? shown.indexOf(d.id) : shown.length);
  board.documents.sort((a, b) => place(a) - place(b));
  state.board = board;
}

function providerLine({ provider, model }) {
  if (provider === "stub") return "Answers are quoted passages. No AI model is running.";
  // The demo refuses a compatible endpoint that is not on this computer (api/demo.py).
  if (provider === "openai_compat") return `Answers are written on this computer by ${model}.`;
  return `Answers are written by ${model}, a remote service.`;
}

function buildCabinet() {
  const { people, documents } = state.board;
  const layout = JSON.stringify([people.map((p) => p.id), documents.map((d) => [d.id, d.title])]);
  if (layout === state.layout) return;
  state.layout = layout;
  state.cells.clear();
  const head = byId("people-row");
  head.replaceChildren(head.firstElementChild);
  for (const person of people) head.append(el("th", { scope: "col", class: "person", text: nameOf(person.id) }));
  const rows = documents.map((doc) => {
    const row = el("tr", {}, el("th", { scope: "row", text: doc.title }));
    for (const person of people) {
      const button = el(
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
      const empty = el(
        "span",
        { class: "slot" },
        drawing(["hook"], ["key", "ghost"]),
        el("span", { class: "hidden-text", text: "No key" }),
      );
      state.cells.set(cellId(person.id, doc.id), { button, empty });
      row.append(el("td", {}, button, empty));
    }
    return row;
  });
  byId("keys-body").replaceChildren(...rows);
}

function renderCabinet() {
  if (!state.board) return;
  buildCabinet();
  const held = new Set(state.board.access.map((a) => cellId(a.user_id, a.document_id)));
  const used = new Set();
  for (const [person, answer] of state.answers) {
    if (answer.status !== "done") continue;
    for (const citation of answer.data.citations) used.add(cellId(person, citation.document_id));
  }
  const selected = state.selected && cellId(state.selected.person, state.selected.document);
  for (const [id, { button, empty }] of state.cells) {
    button.hidden = !held.has(id);
    empty.hidden = held.has(id);
    button.disabled = state.busy;
    button.classList.toggle("turned", used.has(id));
    if (used.has(id)) button.setAttribute("aria-describedby", "used");
    else button.removeAttribute("aria-describedby");
    button.setAttribute("aria-expanded", String(id === selected));
    empty.classList.toggle("leaving", state.lost.has(id));
  }
}

/* Why this key */

function choose(person, documentId) {
  state.selected = { person, document: documentId };
  byId("report").hidden = true;
  renderCabinet();
  renderPanel();
  byId("panel").focus({ preventScroll: true });
  byId("panel").scrollIntoView({ block: "nearest" });
}

function renderPanel() {
  const panel = byId("panel");
  const access = state.selected && entry(state.board, state.selected.person, state.selected.document);
  if (!access) {
    panel.replaceChildren(el("p", { text: "Choose a key to see why that person has it." }));
    return;
  }
  const person = access.user_id;
  const name = nameOf(person);
  const groups = state.board.people.find((p) => p.id === person)?.groups ?? [];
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
    for (const button of actions) button.disabled = state.busy;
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

function setBusy(busy) {
  state.busy = busy;
  byId("ask").disabled = busy || !state.board;
  for (const button of document.querySelectorAll(".presets button, .actions button")) {
    button.disabled = busy || !state.board;
  }
  byId("reset").disabled = busy || !state.board || (state.board.revoked === 0 && !state.resetIncomplete);
  renderCabinet();
}

function stopRound() {
  state.round += 1;
  state.controller?.abort();
}

const citedTitles = (answer) => [...new Set(answer?.data?.citations.map((c) => c.title) ?? [])];

// Runs one change, re-reads the board whatever happened, then asks again where it matters.
async function change(request, describe, person) {
  if (state.busy) return;
  stopRound();
  state.lost.clear();
  showNotice("");
  setBusy(true);
  const unfinished = [...state.answers].filter(([, a]) => a.status !== "done").map(([id]) => id);
  const old = state.board;
  let failure = null;
  report("Working");
  announce("Working");
  byId("report").focus({ preventScroll: true });
  try {
    await request();
  } catch (error) {
    failure = error;
  }
  try {
    await readBoard();
  } catch (error) {
    // Without a fresh board nothing shown can be trusted as current, so every control stays disabled.
    state.answers.clear();
    state.selected = null;
    renderAnswers();
    renderCabinet();
    renderPanel();
    // Reloading does not help while the server is down, and its sentence already says what to do.
    const stopped = error instanceof TypeError;
    const why = explain(stopped ? error : (failure ?? error));
    report("The cabinet could not be read again.", stopped ? why : "Reload this page.");
    showNotice(why);
    return;
  }
  const changed = [];
  for (const { id } of state.board.people) {
    const had = keysOf(old, id);
    const has = keysOf(state.board, id);
    const lost = had.filter((doc) => !has.includes(doc));
    const gained = has.filter((doc) => !had.includes(doc));
    for (const doc of lost) state.lost.add(cellId(id, doc));
    if (lost.length || gained.length) changed.push({ id, lost, gained });
  }
  const again = new Set([...changed.map((c) => c.id), ...unfinished]);
  const sentences = describe(changed, again);
  for (const [id, answer] of state.answers) {
    // "Before" and "Now" belong to the last action only.
    if (again.has(id) || !answer.before) continue;
    delete answer.before;
    renderAnswer(id);
  }
  for (const id of again) {
    const had = state.answers.get(id);
    // An interrupted round has no new answer yet, so the earlier one still stands.
    const before = had?.status === "done" ? citedTitles(had) : had?.before;
    state.answers.set(id, { status: "waiting", before });
  }
  setBusy(false);
  renderPanel();
  // The other rows keep whatever the presenter opened.
  for (const id of again) renderAnswer(id);
  const said = (failure ? [explain(failure), ...sentences] : sentences).filter(Boolean);
  report(...said);
  byId("report").scrollIntoView({ block: "nearest" });
  announce(said.join(" "));
  const ids = state.board.people.map((p) => p.id).filter((id) => again.has(id));
  // One announcement for the whole action: a per-answer one would replace the lost keys at once.
  if (!(await ask(ids, { quiet: true }))) return;
  announce([...said, ...ids.map((id) => outcome(id, state.answers.get(id)))].join(" "));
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
  const name = nameOf(person);
  const old = state.board;
  change(
    () => call(ADMIN, path, { body }),
    (changed, again) => {
      again.add(person);
      const lost = changed.find((c) => c.id === person)?.lost ?? [];
      const count = lost.length === 1 ? "1 key" : `${lost.length} keys`;
      // The clicked document, then any other one that lost a route and stayed: both boards say which.
      const narrowed = keysOf(state.board, person).filter((doc) => {
        const now = entry(state.board, person, doc).via;
        return entry(old, person, doc)?.via.some((route) => !now.includes(route));
      });
      const stayed = [...new Set([documentId, ...narrowed])].filter((doc) => entry(state.board, person, doc));
      return [
        lost.length ? `${name} lost ${count}: ${listOf(lost.map(titleOf))}.` : `${name} lost no keys.`,
        ...stayed.map((doc) => {
          const routes = entry(state.board, person, doc).via.map((v) => ROUTES[v]);
          return `${name} can still open ${titleOf(doc)} through ${listOf(routes)}.`;
        }),
      ];
    },
    person,
  );
}

function reset() {
  state.selected = null;
  change(
    async () => {
      state.resetIncomplete = true;
      await call(ADMIN, "/demo/reset", { method: "POST" });
      state.resetIncomplete = false;
    },
    (changed) => {
      const regained = changed.filter((c) => c.gained.length).map((c) => nameOf(c.id));
      if (state.resetIncomplete || state.board.revoked) {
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

// Resolves to false when a newer round replaced this one or the server could not answer.
async function ask(ids, { quiet = false } = {}) {
  stopRound();
  const round = state.round;
  const controller = new AbortController();
  state.controller = controller;
  const question = state.question;
  const k = state.board.provider === "stub" ? 1 : 4;
  for (const [position, id] of ids.entries()) {
    const before = state.answers.get(id)?.before;
    state.answers.set(id, { status: "asking", before });
    renderAnswer(id);
    let result;
    try {
      const data = await call(id, "/query", { body: { question, k }, signal: controller.signal });
      result = { status: "done", data, before };
    } catch (error) {
      if (round !== state.round) return false;
      const problem = explain(error);
      // The server, the model or the permission check is down: the rest would fail the same way.
      if (error instanceof TypeError || error.status === 503) {
        for (const rest of ids.slice(position)) {
          state.answers.set(rest, { status: "failed", problem: "No answer." });
          renderAnswer(rest);
        }
        renderCabinet();
        showNotice(problem);
        return false;
      }
      result = { status: "failed", problem, before };
    }
    if (round !== state.round) return false;
    state.answers.set(id, result);
    renderAnswer(id);
    renderCabinet();
    if (!quiet) announce(outcome(id, result));
  }
  return true;
}

function askEveryone(question) {
  if (state.busy || !state.board || !question.trim()) return;
  state.question = question;
  state.answers = new Map(state.board.people.map((p) => [p.id, { status: "waiting" }]));
  state.lost.clear();
  byId("asked").textContent = `Asked: ${question}`;
  byId("report").hidden = true;
  showNotice("");
  renderAnswers();
  renderCabinet();
  ask(state.board.people.map((p) => p.id));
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
  const stub = state.board.provider === "stub";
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
  const open = row.querySelector("details")?.open;
  row.querySelector(".groups").textContent = groupLine(state.board.people.find((p) => p.id === id));
  row.querySelector(".said").replaceChildren(...answerParts(id, state.answers.get(id)));
  const details = row.querySelector("details");
  if (details && open) details.open = true;
}

function renderAnswers() {
  const rows = state.board.people
    .filter((person) => state.answers.has(person.id))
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
        el("div", { class: "said" }, ...answerParts(person.id, state.answers.get(person.id))),
      ),
    );
  byId("answers").replaceChildren(...rows);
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
  for (const button of document.querySelectorAll(".presets button")) {
    button.addEventListener("click", () => {
      input.value = button.dataset.question;
      askEveryone(input.value);
    });
  }
  byId("reset").addEventListener("click", reset);
  setBusy(true);
  try {
    await readBoard();
  } catch (error) {
    const cell = el("td", { class: "loading", text: "The cabinet could not be read." });
    byId("keys-body").replaceChildren(el("tr", {}, cell));
    showNotice(explain(error));
    return;
  }
  byId("provider").textContent = providerLine(state.board);
  byId("provider-note").hidden = state.board.provider !== "stub";
  setBusy(false);
  askEveryone(input.value);
}

if (typeof document !== "undefined") start();
