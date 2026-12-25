"use strict";

// Shared helpers, tabs, the Scanner and Game tabs, and the bottom panel.
// cheats.js holds the Cheats tab and the test panel, editor.js the Scripts tab.

const $ = (id) => document.getElementById(id);
const all = (selector, root = document) => [...root.querySelectorAll(selector)];
const scan = $("scan"), token = location.hash.slice(1);

let game = null, active = [], busy = false, lost = false;
let seen = 0, activitySeen = 0, shownPid = null;

function make(tag, text, className) {
  const element = document.createElement(tag);
  if (text !== undefined) element.textContent = text;
  if (className) element.className = className;
  return element;
}

function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
  svg.setAttribute("class", "icon");
  svg.setAttribute("aria-hidden", "true");
  use.setAttribute("href", "#i-" + name);
  svg.append(use);
  return svg;
}

function button(text, action) {
  const element = make("button", text, "link");
  element.type = "button";
  element.addEventListener("click", action);
  return element;
}

function row(cells, ...actions) {
  const tr = make("tr");
  for (const cell of cells) tr.append(cell instanceof Node ? cell : make("td", cell));
  const last = make("td");
  last.append(...actions);
  tr.append(last);
  return tr;
}

/** A value that copies itself when it is selected. */
function copyable(text) {
  const element = make("button", text, "copy code");
  element.type = "button";
  element.title = "Copy";
  element.append(icon("copy"));
  element.addEventListener("click", async () => {
    try { await navigator.clipboard.writeText(text); } catch { return; }
    element.classList.add("copied");
    element.title = "Copied";
    setTimeout(() => { element.classList.remove("copied"); element.title = "Copy"; }, 1200);
  });
  return element;
}

function remember(key, value) {
  localStorage.setItem(key, JSON.stringify(value));
}

function recall(key) {
  try { return JSON.parse(localStorage.getItem(key)); } catch { return null; }
}

// --- Talking to the tool ---------------------------------------------------

async function api(name, body = {}) {
  let response;
  try {
    response = await fetch("/api/" + name, {
      method: "POST", headers: { "X-Token": token }, body: JSON.stringify(body) });
  } catch {
    return { ok: false, code: "DISCONNECTED", message: "The tool is not running. Start it again." };
  }
  if (response.status === 403)
    return { ok: false, code: "DISCONNECTED", message: "Open the address that the tool printed." };
  return response.json();
}

// Activity keeps the full text; a Lua stack trace only hides the message here.
const problem = (result) =>
  (result.code ? result.code + "\n" : "") + result.message.replace(/\nstack traceback:[^]*$/, "");

/** Ask before something that cannot be undone. */
function ask(title, text, yes) {
  const box = $("ask");
  $("ask-title").textContent = title;
  $("ask-text").textContent = text;
  $("ask-yes").textContent = yes;
  box.returnValue = "";
  box.showModal();
  return new Promise((done) => box.addEventListener("close", () => done(box.returnValue === "yes"), { once: true }));
}

/** Run one request at a time, with every button off until it finishes. */
async function run(work) {
  if (busy) return;
  busy = true;
  const focused = document.activeElement;
  const buttons = all("button:not([role=tab]):not(#fold):not(#goto-open):not(:disabled)")
    .filter((b) => !b.closest("#scripts, dialog"));
  for (const b of buttons) b.disabled = true;
  try {
    await work();
    await refresh();
  } finally {
    busy = false;
    for (const b of buttons) b.disabled = false;
    if (document.activeElement === document.body) focused?.focus();
  }
}

// --- Tabs and panels -------------------------------------------------------

function openTab(tab) {
  const list = tab.closest("[role=tablist]");
  for (const other of all("[role=tab]", list)) {
    const chosen = other === tab;
    other.setAttribute("aria-selected", chosen);
    other.tabIndex = chosen ? 0 : -1;
    $(other.dataset.panel).hidden = !chosen;
  }
  const name = tab.dataset.panel;
  remember("tab-" + list.dataset.tabs, name);
  if (list.dataset.tabs === "work") {
    $("run").hidden = name !== "cheat" && name !== "scripts";
    showRun();
  }
  if (name === "process" && game && shownPid !== game.pid) run(showProcess);
  if (name === "log") $("log").scrollTop = $("log").scrollHeight;
}

const showPanel = (name) => openTab(document.querySelector(`[data-panel=${name}]`));

/** Open the tab from last time, unless the saved name is not a tab any more. */
function restoreTab(list, fallback) {
  const names = all(`[data-tabs=${list}] [role=tab]`).map((t) => t.dataset.panel), last = recall("tab-" + list);
  showPanel(names.includes(last) ? last : fallback);
}

function fold(folded) {
  document.querySelector(".dock").classList.toggle("folded", folded);
  $("fold").title = folded ? "Show panel" : "Hide panel";
  $("fold").setAttribute("aria-expanded", !folded);
}

for (const list of all("[role=tablist]")) {
  const tabs = all("[role=tab]", list);
  for (const tab of tabs) {
    tab.id = "tab-" + tab.dataset.panel;
    tab.setAttribute("aria-controls", tab.dataset.panel);
    $(tab.dataset.panel).setAttribute("aria-labelledby", tab.id);
    tab.addEventListener("click", () => {
      if (list.dataset.tabs === "dock") fold(false);
      openTab(tab);
    });
  }
  list.addEventListener("keydown", (e) => {
    const at = tabs.indexOf(document.activeElement);
    const to = { ArrowRight: at + 1, ArrowLeft: at - 1, Home: 0, End: tabs.length - 1 }[e.key];
    if (to === undefined) return;
    e.preventDefault();
    const next = tabs[(to + tabs.length) % tabs.length];
    next.focus();
    next.click();
  });
}
$("fold").addEventListener("click", () => fold($("fold").getAttribute("aria-expanded") === "true"));

function dockHeight(height) {
  const pixels = Math.round(Math.max(120, Math.min(innerHeight * 0.7, height)));
  document.querySelector(".dock").style.setProperty("--height", pixels + "px");
  return pixels;
}

const dockNow = () => document.querySelector(".dock-panel:not([hidden])").offsetHeight;
if (recall("dock-height")) dockHeight(recall("dock-height"));
$("grip").addEventListener("pointerdown", (e) => {
  const from = e.clientY, height = dockNow();
  const move = (m) => remember("dock-height", dockHeight(height + from - m.clientY));
  e.preventDefault();
  $("grip").setPointerCapture(e.pointerId);
  $("grip").addEventListener("pointermove", move);
  $("grip").addEventListener("lostpointercapture", () => $("grip").removeEventListener("pointermove", move), { once: true });
});
$("grip").addEventListener("keydown", (e) => {
  const step = { ArrowUp: 32, ArrowDown: -32 }[e.key];
  if (!step) return;
  e.preventDefault();
  remember("dock-height", dockHeight(dockNow() + step));
});

// --- Go to -----------------------------------------------------------------

const places = $("goto");

function listPlaces() {
  const wanted = $("goto-text").value.trim().toLowerCase();
  const found = [
    ...cheats.map((c) => [c.name || "Unnamed", KINDS[c.kind].does, c.kind, () => { select(c); showPanel("cheat"); }]),
    ...scripts.map((s) => [s.name, "Script", "asm", () => openFile(s.name)]),
    ...all("[data-tabs=work] [role=tab]").map((t) => [t.textContent, "Tab", "back", () => { openTab(t); t.focus(); }]),
  ].filter(([name]) => name.toLowerCase().includes(wanted));
  $("goto-list").replaceChildren(...found.map(([name, note, sign, go], i) => {
    const li = make("li");
    li.id = "goto-" + i;
    li.setAttribute("role", "option");
    li.append(icon(sign), make("span", name), make("span", note, "note"));
    li.addEventListener("click", () => { places.close(); go(); });
    li.addEventListener("pointermove", () => markPlace(li));
    return li;
  }));
  $("goto-none").hidden = found.length > 0;
  markPlace($("goto-list").firstElementChild);
}

function markPlace(li) {
  for (const other of $("goto-list").children) other.setAttribute("aria-selected", other === li);
  if (li) $("goto-text").setAttribute("aria-activedescendant", li.id);
  else $("goto-text").removeAttribute("aria-activedescendant");
}

function openPlaces() {
  if (document.querySelector("dialog[open]")) return;
  $("goto-text").value = "";
  listPlaces();
  places.showModal();
}

$("goto-open").addEventListener("click", openPlaces);
$("goto-text").addEventListener("input", listPlaces);
$("goto-text").addEventListener("keydown", (e) => {
  const at = $("goto-list").querySelector("[aria-selected=true]");
  if (e.key === "Enter") { e.preventDefault(); at?.click(); }
  const next = { ArrowDown: at?.nextElementSibling, ArrowUp: at?.previousElementSibling }[e.key];
  if (e.key.startsWith("Arrow") && !/Left|Right/.test(e.key)) e.preventDefault();
  if (next) { markPlace(next); next.scrollIntoView({ block: "nearest" }); }
});
places.addEventListener("click", (e) => { if (e.target === places) places.close(); });
document.addEventListener("keydown", (e) => {
  if (e.key.toLowerCase() === "k" && (e.ctrlKey || e.metaKey) && !e.shiftKey) { e.preventDefault(); openPlaces(); }
});

// --- Scanner ---------------------------------------------------------------

const MODES = {
  exact: "Matched", increased: "Went up", decreased: "Went down", changed: "Changed", unchanged: "Stayed the same",
};
let scanning = false;     // there are results to narrow
let before = new Map();   // the value each address showed last time

function clearScan(text) {
  scanning = false;
  before = new Map();
  $("steps").replaceChildren();
  $("narrow").hidden = $("found").hidden = $("reread").hidden = $("steps").hidden = $("again").hidden = $("chains").hidden = true;
  $("first").hidden = $("matches").hidden = false;
  $("scan-status").className = "";
  $("scan-status").textContent = text;
}

function showScan(result) {
  const status = $("scan-status");
  status.className = result.ok ? "" : "bad";
  if (!result.ok) { status.textContent = problem(result); return; }
  const { count, rows } = result.data, type = scan.elements.valueType.value, last = before;
  scanning = count > 0;
  $("narrow").hidden = $("again").hidden = !scanning;
  $("first").hidden = scanning;
  $("found").hidden = $("reread").hidden = !rows.length;
  status.textContent =
    count === 0 ? "Nothing matched. Check the number and its type, then start a new scan." :
    count > rows.length ? `${count.toLocaleString()} found, showing ${rows.length}. Narrow it down before picking one.` :
    `${count} found.`;
  before = new Map(rows.map((r) => [r.address, r.value]));
  $("rows").replaceChildren(...rows.map((r) => {
    const place = r.module ? `${r.module} + ${r.module_offset}` : "Moves between runs";
    const use = () => add(r.module
      ? { kind: "value", valueType: type, value: r.value, find: "module_offset", module: r.module, offset: r.module_offset }
      : { kind: "value", valueType: type, value: r.value, find: "absolute", address: r.address });
    const actions = [button("Make cheat", use)];
    if (!r.module) actions.unshift(button("Find pointers", () => findPointers(r.address)));
    const old = last.get(r.address), address = make("td"), now = make("td", r.value ?? "Unreadable");
    address.append(copyable(r.address));
    if (old !== undefined && old !== r.value) now.className = "moved";
    return row([address, make("td", old ?? "", "soft"), now, make("td", place, r.module ? "" : "soft")], ...actions);
  }));
}

const search = (mode) => run(async () => {
  $("chains").hidden = true;
  $("matches").hidden = false;
  $("scan-status").className = "";
  $("scan-status").textContent = "Scanning…";
  const { value, valueType, tolerance } = Object.fromEntries(new FormData(scan));
  const result = await api("scan", {
    mode, value, valueType, tolerance: valueType.startsWith("float") ? tolerance : "" });
  if (result.ok) {
    if (mode === "new") { $("steps").replaceChildren(); before = new Map(); }
    const step = make("li"), given = value.trim();
    step.append(
      make("span", mode === "new" ? `First scan${given && `, ${given}`}` : MODES[mode] + (mode === "exact" ? ` ${given}` : "")),
      make("span", result.data.count.toLocaleString(), "code"));
    $("steps").append(step);
    $("steps").hidden = false;
  }
  showScan(result);
});

const findPointers = (address) => run(async () => {
  const type = scan.elements.valueType.value;
  $("chains").hidden = false;
  $("matches").hidden = $("chains-table").hidden = true;
  $("chains-title").textContent = `Pointers to ${address}`;
  $("chains-title").focus();
  $("chains-note").className = "hint";
  $("chains-note").textContent = "Searching…";
  const result = await api("pointers", { address });
  if (!result.ok) {
    $("chains-note").className = "bad";
    $("chains-note").textContent = problem(result);
    return;
  }
  const { chains, total_found } = result.data;
  $("chains-note").textContent = chains.length
    ? `${total_found.toLocaleString()} found, showing ${chains.length}. Restart the game and check a chain again before you trust it.`
    : "No pointer chain leads here. Try a Lua script or an assembly hook.";
  $("chains-table").hidden = !chains.length;
  $("chain-rows").replaceChildren(...chains.map((c) => row(
    [c.module, c.offset, c.offsets.join(", ")],
    button("Make cheat", () => add({
      kind: "value", valueType: type, find: "pointer",
      module: c.module, offset: c.offset, offsets: c.offsets.join(", ") })))));
});

// Enter must not throw away a scan that is being narrowed.
scan.addEventListener("submit", (e) => { e.preventDefault(); search(scanning ? "exact" : "new"); });
$("again").addEventListener("click", () => {
  clearScan("Enter the number that the game shows now, and start a scan.");
  scan.elements.value.focus();
  scan.elements.value.select();
});
$("chains-back").addEventListener("click", () => { $("chains").hidden = true; $("matches").hidden = false; });
scan.elements.valueType.addEventListener("change", () => {
  $("tolerance").hidden = !scan.elements.valueType.value.startsWith("float");
  // The engine keeps the first scan's type, so a new type needs a new scan.
  if (scanning) clearScan("The type changed, so start a new scan.");
});
for (const b of all("[data-mode]")) b.addEventListener("click", () => search(b.dataset.mode));
$("reread").addEventListener("click", () => run(async () =>
  showScan(await api("results", { valueType: scan.elements.valueType.value }))));

// --- Game ------------------------------------------------------------------

let modules = [];

function duration(seconds) {
  const h = Math.floor(seconds / 3600), m = Math.floor(seconds / 60) % 60;
  return h ? `${h} h ${m} min` : m ? `${m} min` : `${seconds} s`;
}

function listModules() {
  const wanted = $("filter").value.trim().toLowerCase();
  const found = modules.filter((m) => m.path.toLowerCase().includes(wanted));
  $("module-count").textContent = found.length === modules.length ? `${modules.length}` : `${found.length} of ${modules.length}`;
  $("module-rows").replaceChildren(...found.map((m) => row([m.name, m.address, make("td", m.path, "path")],
    button("Make cheat", () => add({ kind: "value", find: "module_offset", module: m.name })))));
}

function showNoProcess(text) {
  $("no-process").hidden = !text;
  $("has-process").hidden = $("process-side").hidden = Boolean(text);
  $("no-process").textContent = text;
}

async function showProcess() {
  if (!game) return;
  const { pid, appId, name, executable } = game;
  const result = await api("process");
  showNoProcess(result.ok ? "" : problem(result));
  if (!result.ok) return;
  shownPid = pid;
  const data = result.data;
  $("facts").replaceChildren(...[
    ["Game", name], ["Steam AppID", appId], ["Process", `${executable}, PID ${pid}`],
    ["Running for", duration(data.runningSeconds)],
    ["Memory", `${data.memoryMb.toLocaleString()} MB, ${data.threads} ${data.threads === 1 ? "thread" : "threads"}`],
    ["Command line", data.command],
  ].flatMap(([key, value]) => [make("dt", key), make("dd", value)]));
  // The game's own files first, because cheats almost always target those.
  const rank = (m) => m.name === executable ? 0 : /\.exe$/i.test(m.name) ? 1 : 2;
  modules = data.modules.sort((a, b) => rank(a) - rank(b));
  $("modules").replaceChildren(...[...new Set(modules.map((m) => m.name))].map((n) => {
    const option = make("option");
    option.value = n;
    return option;
  }));
  listModules();
}

$("filter").addEventListener("input", listModules);
$("refresh-process").addEventListener("click", () => run(showProcess));
$("attach").addEventListener("click", () => run(async () => {
  const result = await api("attach");
  shownPid = null;
  if (!result.ok) { showPanel("activity"); fold(false); }
}));

// --- Activity, log and commands --------------------------------------------

function addActivity(entries) {
  if (!entries.length) return;
  $("no-activity").hidden = true;
  for (const entry of entries) {
    const details = make("details"), summary = make("summary");
    summary.append(
      icon("chevron"),
      make("span", new Date(entry.time).toLocaleTimeString([], { hour12: false }), "when"),
      make("span", entry.source === "agent" ? "Agent" : "You", "who"));
    const title = make("span", entry.title);
    title.append(entry.ok ? make("span", ` done in ${entry.ms} ms`, "good")
      : make("span", ` failed: ${entry.code || entry.detail.split("\n")[0]}`, "bad"));
    summary.append(title);
    details.append(summary, make("pre", entry.detail));
    const li = make("li");
    li.append(details);
    $("entries").prepend(li);
  }
  const last = entries.at(-1);
  $("latest").className = last.ok ? "latest" : "latest bad";
  $("latest").textContent = `${last.source === "agent" ? "Agent" : "You"}: ${last.title}${last.ok ? "" : ", failed"}`;
  while ($("entries").children.length > 200) $("entries").lastChild.remove();
}

$("command").addEventListener("submit", (e) => {
  e.preventDefault();
  run(async () => {
    $("reply").className = "code";
    $("reply").textContent = "Sending…";
    const result = await api("raw", { text: $("raw").value });
    $("reply").className = "code " + (result.ok ? "" : "bad");
    $("reply").textContent = result.ok ? JSON.stringify(result.data, null, 2) : problem(result);
  });
});
$("examples").addEventListener("change", (e) => { if (e.target.value) $("raw").value = e.target.value; });

$("raw").addEventListener("keydown", (e) => {
  if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); $("command").requestSubmit(); }
});

// --- Status ----------------------------------------------------------------

let refreshing = Promise.resolve();

/** One at a time: two overlapping reads would list the same activity twice. */
function refresh() {
  return refreshing = refreshing.then(readStatus, readStatus);
}

let gameShown = null;

function showGame() {
  // Left alone while nothing changed, so screen readers stay quiet.
  if (gameShown === (gameShown = JSON.stringify(game))) return;
  $("game").replaceChildren(...game
    ? [make("strong", game.name), make("span", `AppID ${game.appId}, PID ${game.pid}`)]
    : [make("span", "No game attached. Start one on the Deck.")]);
}

async function readStatus() {
  const asked = performance.now();
  const result = await api("status", { seen, activitySeen });
  lost = result.code === "DISCONNECTED";
  $("game").classList.toggle("lost", !result.ok);
  if (!result.ok) {
    $("game").textContent = result.message;
    gameShown = null;
    return;
  }
  const { data } = result;
  ({ seen, activitySeen } = data);
  $("folder").textContent = data.scriptsFolder;
  await syncScripts(data.scripts);
  // Scan results belong to the process that just went away.
  if (game && game.pid !== data.game?.pid) clearScan("The game changed, so start a new scan.");
  game = data.game;
  showGame();
  if (active.join("\n") !== data.on.join("\n")) {
    active = data.on;
    listCheats();
  }
  clearTurnedOn(asked);
  followGame();
  if (!game) {
    shownPid = null;
    showNoProcess("Start a game on the Deck, then select Find game.");
  } else if (shownPid !== game.pid && !$("process").hidden) await showProcess();
  addActivity(data.activity);
  if (data.log.length) {
    const box = $("log"), atEnd = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
    $("log-text").textContent = ($("log-text").textContent + data.log.join("\n") + "\n").slice(-60000);
    if (atEnd) box.scrollTop = box.scrollHeight;
  }
}

// The other files load after this one, so start once they are ready.
document.addEventListener("DOMContentLoaded", async () => {
  select(current);
  restoreTab("work", "cheat");
  restoreTab("dock", "activity");
  fold(true);
  await api("attach", { quiet: true });
  await refresh();
  if (!lost) {
    await moveOldScripts();
    await restoreFiles();
  }
  while (!lost) {
    if (!busy) await refresh();
    await new Promise((done) => setTimeout(done, 2000));
  }
});
