"use strict";

// The Cheats tab, and the panel that tests the chosen cheat in the game.

const form = $("form");

const BLANK = {
  name: "New cheat", kind: "patch", find: "signature", module: "", interval: "100",
  valueType: "int32",
};
const KINDS = {
  patch: { does: "Replaces code", note: "Swaps instructions in the game's code, and puts the originals back when turned off." },
  value: { does: "Sets a number", note: "Writes a number once, such as ammo or money. The game can change it afterwards." },
  freeze: { does: "Holds a number", note: "Writes the same number again and again, so the game cannot change it." },
  asm: { does: "Runs a script", note: "Runs your own assembly script, for hooks and anything the other kinds cannot do." },
};

let cheats = recall("cheats");
if (!Array.isArray(cheats) || !cheats.length) cheats = [{ ...BLANK, ...recall("draft"), key: Date.now() }];
let current = cheats.find((c) => c.key === recall("current")) ?? cheats[0];

const outcomes = new Map();   // cheat key to the last thing that happened to it
let sent = null;              // {key, name, state} of the cheat this page turned on

// --- What runs in the game -------------------------------------------------

/** Everything that decides how a cheat behaves, including its linked scripts. */
const stateOf = (cheat) => JSON.stringify([cheat, linksOf(cheat).map((name) => {
  const file = open.find((f) => f.name === name);
  return file && isDirty(file) ? file.text : scripts.find((s) => s.name === name)?.version;
})]);

// A cheat renamed after it was sent still runs under its old name.
const isOn = (cheat) => active.includes((cheat.name || "").trim())
  || (sent?.key === cheat.key && active.includes(sent.name));
const isOld = (cheat) => isOn(cheat) && sent?.key === cheat.key && sent.state !== stateOf(cheat);

// --- The list --------------------------------------------------------------

function listCheats() {
  $("cheats").replaceChildren(...cheats.map((cheat) => {
    const item = make("button");
    item.type = "button";
    item.setAttribute("aria-current", cheat === current);
    item.append(icon(cheat.kind), make("span", cheat.name || "Unnamed", "name"));
    if (isOn(cheat)) item.append(make("span", "On", "on"));
    item.append(make("span", KINDS[cheat.kind].does, "note"));
    item.addEventListener("click", () => { select(cheat); showPanel("cheat"); });
    const li = make("li");
    li.append(item);
    return li;
  }));
  showRun();
}

// Hide what does not apply to the chosen kind and address type.
function layout() {
  const fits = (list, value) => !list || list.split(" ").includes(value);
  for (const el of all("[data-kind], [data-find]"))
    el.hidden = !fits(el.dataset.kind, current.kind) || !fits(el.dataset.find, current.find);
  $("kind-note").textContent = KINDS[current.kind].note;
  $("offset-label").textContent = current.find === "signature" ? "Offset from the match" : "Offset";
  showChain();
  showBytes();
}

function select(cheat) {
  current = cheat;
  form.reset();
  for (const input of form.elements) {
    if (!input.name || input.name.endsWith("File")) continue;
    const value = cheat[input.name] ?? BLANK[input.name] ?? "";
    if (input.type === "checkbox") input.checked = Boolean(value);
    else if (input.type === "radio") input.checked = input.value === value;
    else input.value = value;
  }
  showLinks();
  store();
}

function store() {
  for (const input of form.elements) {
    if (!input.name || (input.type === "radio" && !input.checked)) continue;
    current[input.name] = input.type === "checkbox" ? input.checked : input.value;
  }
  remember("cheats", cheats);
  remember("current", current.key);
  layout();
  listCheats();
}

function freeName(wanted) {
  const names = cheats.map((c) => c.name);
  let name = wanted;
  for (let n = 2; names.includes(name); n++) name = `${wanted} ${n}`;
  return name;
}

// Store launchers share the game's AppID and often start before it.
const LAUNCHER = /^(upc|UbisoftConnect|UbisoftGameLauncher(64)?|UplayWebCore|EADesktop|EALauncher|EABackgroundService|Origin|EpicGamesLauncher)\.exe$/i;

/** The game's own program, or nothing while only its launcher runs. */
const gameModule = () => game && !LAUNCHER.test(game.executable) ? game.executable : "";

/** Point cheats made while the launcher was attached at the game itself. */
function followGame() {
  const module = gameModule(), input = form.elements.module;
  if (!module) return;
  const old = cheats.filter((c) => LAUNCHER.test((c.module ?? "").trim())
    && !(c === current && document.activeElement === input));
  for (const cheat of old) cheat.module = module;
  if (old.includes(current) || !input.value && document.activeElement !== input) {
    input.value = module;
    changed();
  } else if (old.length) remember("cheats", cheats);
}

function add(fields = {}, name = BLANK.name) {
  const cheat = { ...BLANK, module: gameModule(), ...fields, name: freeName(name), key: Date.now() };
  cheats.push(cheat);
  select(cheat);
  showPanel("cheat");
  form.elements.name.focus();
  form.elements.name.select();
}

// --- Previews in the form --------------------------------------------------

const hexPairs = (text) => {
  const parts = text.trim().split(/\s+/).filter(Boolean);
  return (parts.length === 1 ? parts[0].match(/..?/g) : parts).map((b) => b.toUpperCase());
};

function showChain() {
  const steps = (current.offsets ?? "").split(/[\s,]+/).filter(Boolean);
  $("chain").textContent = steps.length
    ? [`${current.module || "Module"} + ${current.offset || "0x0"}`, ...steps.map((s) => `+ ${s}`)].join("  →  ") : "";
}

/** Line up the old and new bytes, because a patch must keep the same length. */
function showBytes() {
  const from = hexPairs(current.expected ?? ""), to = hexPairs(current.enabled ?? "");
  const valid = (b) => /^[0-9A-F]{2}$/.test(b), bad = [...from, ...to].find((b) => !valid(b));
  const bytes = (n) => `${n} ${n === 1 ? "byte" : "bytes"}`;
  $("bytes").hidden = !from.length && !to.length;
  $("cells").replaceChildren(...Array.from({ length: Math.max(from.length, to.length) }, (_, i) => {
    const cell = make("span", undefined, "cell");
    const old = make("span", from[i] ?? "–", from[i] && valid(from[i]) ? "" : "wrong");
    const now = make("span", to[i] ?? "–", !to[i] || !valid(to[i]) || !from[i] ? "wrong" : to[i] === from[i] ? "same" : "new");
    cell.append(old, now);
    return cell;
  }));
  const wrong = bad !== undefined || (to.length > 0 && from.length !== to.length);
  $("bytes-note").className = wrong ? "bad" : "hint";
  $("bytes-note").textContent =
    bad !== undefined ? `"${bad}" is not a byte. Write hex pairs, such as 90.` :
    !to.length ? `${bytes(from.length)} to replace.` :
    wrong ? `Both must be the same length. The original is ${bytes(from.length)} and the new one ${bytes(to.length)}.` :
    `${bytes(from.length)}, same length.`;
  $("nop").hidden = !from.length || from.length === to.length && to.every((b) => b === "90");
}

$("nop").addEventListener("click", () => {
  form.elements.enabled.value = hexPairs(form.elements.expected.value).map(() => "90").join(" ");
  form.elements.enabled.focus();
  changed();
});

// --- The test panel --------------------------------------------------------

function showRun() {
  const on = isOn(current), state = $("run-state");
  $("run-name").textContent = current.name || "Unnamed";
  const text = isOld(current) ? "On, without your last edits" : on ? "On in the game" : "Off";
  // Left alone while nothing changed, so screen readers stay quiet.
  if (state.textContent !== text) state.textContent = text;
  state.className = on ? "on" : "";
  state.hidden = current.kind === "value" && !on;
  $("turn-off").hidden = !on;

  // Beside the editor, say so when the open script belongs to another cheat.
  const other = $("run-other"), name = shown?.name;
  other.hidden = $("scripts").hidden || !name || linksOf(current).includes(name);
  if (!other.hidden) {
    const users = cheats.filter((c) => linksOf(c).includes(name));
    other.replaceChildren(`This cheat does not use ${name.split("/").at(-1)}.`,
      ...users.slice(0, 3).map((c) => button(`Test ${c.name || "Unnamed"}`, () => select(c))));
  }
  showOutcome();
}

/** Text with an address or number that can be copied, or a problem and its script line. */
function showOutcome() {
  const box = $("outcome"), result = outcomes.get(current.key);
  if (box.shown === result && box.stale === result?.stale) return;
  Object.assign(box, { shown: result, stale: result?.stale });
  box.hidden = !result;
  if (!result) return;
  const { kind, title, facts = [], text, place, stale } = result, head = make("p", undefined, "outcome-title");
  if (kind !== "wait") head.append(icon(kind === "good" ? "check" : kind === "bad" ? "alert" : "back"));
  head.append(make("span", title));
  box.className = `outcome ${kind}${stale ? " stale" : ""}`;
  box.replaceChildren(head);
  if (stale) box.append(make("p", "From before your last edit.", "hint"));
  if (facts.length) {
    const list = make("dl");
    for (const [key, value] of facts) {
      const dd = make("dd");
      dd.append(copyable(String(value)));
      list.append(make("dt", key), dd);
    }
    box.append(list);
  }
  if (text) box.append(make("pre", text, "code"));
  if (place) {
    const link = button(`Open ${place.name}, line ${place.line}`, () => openFile(place.name, place.line));
    link.prepend(icon("edit"));
    box.append(link);
  }
}

function tell(cheat, kind, title, more = {}) {
  outcomes.set(cheat.key, { kind, title, at: performance.now(), ...more });
  if (cheat === current) showOutcome();
}

/** Drop "Turned on" from cheats that a status read, begun at that time, found off. */
function clearTurnedOn(asked) {
  for (const cheat of cheats) {
    const last = outcomes.get(cheat.key);
    if (last?.title === DONE.on && last.at < asked && !isOn(cheat)) outcomes.delete(cheat.key);
  }
  showOutcome();
}

/** Mark the last result as out of date after an edit. */
function changed() {
  const last = outcomes.get(current.key);
  if (last) last.stale = true;
  store();
}

const DONE = { on: "Turned on", set: "Written", check: "Address found" };
const FAILED = { on: "Not turned on", set: "Not written", check: "Address not found" };
const UNSAVED = "An open script could not be saved. See the Scripts tab.";

const test = (action) => run(async () => {
  const cheat = current;
  tell(cheat, "wait", "Sending…");
  markError(null);
  if (!await saveOpenScripts()) return tell(cheat, "bad", "Not sent", { text: UNSAVED });
  const state = stateOf(cheat), body = { draft: cheat, action, value: cheat.value };
  let result = await api("test", body);
  if (result.code === "CHEAT_STUCK" && await ask("The previous cheat could not be turned off",
      `${result.message}\n\nIf you send the new one anyway, the old change stays until the game restarts.`, "Send anyway"))
    result = await api("test", { ...body, force: true });
  // The engine holds one version at a time, so this replaced whatever was on.
  sent = result.ok && action === "on" ? { key: cheat.key, name: cheat.name.trim(), state }
    : result.ok && sent?.key === cheat.key && sent.state === state ? sent : null;
  if (!result.ok) {
    const place = errorPlace(result.message, cheat);
    markError(place);
    return tell(cheat, "bad", FAILED[action], { text: problem(result), place });
  }
  const { address, value } = result.data;
  tell(cheat, "good", DONE[action], {
    facts: address ? [["Address", address], [action === "on" ? "Value before" : "Value now", value]] : [] });
  if (action === "on") {
    $("run").classList.remove("struck");
    void $("run").offsetWidth;   // Restarts the animation.
    $("run").classList.add("struck");
  }
});

form.addEventListener("input", changed);
form.addEventListener("submit", (e) => e.preventDefault());
document.addEventListener("keydown", (e) => {
  if (e.key !== "Enter" || !(e.ctrlKey || e.metaKey) || $("run").hidden) return;
  if (e.target.closest(".dock, dialog")) return;
  e.preventDefault();
  test(current.kind === "value" ? "set" : "on");
});
for (const b of all("[data-action]")) b.addEventListener("click", () => test(b.dataset.action));
$("new").addEventListener("click", () => add());
$("duplicate").addEventListener("click", () => add(structuredClone(current), current.name || BLANK.name));
$("delete").addEventListener("click", async () => {
  const cheat = current;
  if (!await ask(`Delete ${cheat.name || "this cheat"}?`,
    "It is removed from this browser. Trainer files that you saved stay.", "Delete")) return;
  const at = cheats.indexOf(cheat);
  cheats.splice(at, 1);
  outcomes.delete(cheat.key);
  if (!cheats.length) cheats.push({ ...BLANK, key: Date.now() });
  select(cheats[Math.min(at, cheats.length - 1)]);
});
$("save").addEventListener("click", () => run(async () => {
  const cheat = current;
  if (!await saveOpenScripts()) return tell(cheat, "bad", "Not saved", { text: UNSAVED });
  const body = { draft: cheat };
  let result = await api("save", body);
  if (result.code === "WOULD_OVERWRITE") {
    if (!await ask("Replace what is in the trainer?", result.message, "Replace")) return tell(cheat, "note", "Not saved");
    result = await api("save", { ...body, overwrite: true });
  }
  if (!result.ok) return tell(cheat, "bad", "Not saved", { text: problem(result) });
  const fixed = cheat.find === "absolute" && cheat.kind !== "asm";
  tell(cheat, "good", "Saved to the trainer", {
    text: result.data.folder + (fixed ? "\n\nThe fixed address stops working when the game restarts." : "") });
}));
$("turn-off").addEventListener("click", () => run(async () => {
  const cheat = current, result = await api("off");
  tell(cheat, result.ok ? "good" : "bad", result.ok ? "Turned off" : "Not turned off", result.ok ? {} : { text: problem(result) });
}));
