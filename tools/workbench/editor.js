"use strict";

// The Scripts tab: files from the script folder, edited in place, and the
// script pickers in the Cheats tab.

const codeBox = $("code"), dialog = $("script-dialog"), dialogForm = $("script-form");
let scripts = [];          // [{name, version}] on disk
let open = [];             // [{name, text, saved, version, view}] in tabs
let shown = null;          // the open file on screen
let failing = null;        // {name, line} the engine complained about

const isDirty = (file) => file.text !== file.saved;
const nameList = (ending) => scripts.map((s) => s.name).filter((n) => n.endsWith(ending));

// --- Colours ---------------------------------------------------------------

const ASM = new RegExp([
  /(?<comment>\/\/.*|;.*)/, /(?<string>"[^"\n]*"|'[^'\n]*')/,
  /(?<section>\[(?:ENABLE|DISABLE)\]|\{\$[^}\n]*\})/,
  /(?<keyword>\b(?:aobscan(?:module|region)?|alloc|dealloc|label|define|registersymbol|unregistersymbol|assert|readmem|align|d[bwdq])\b)/,
  /(?<label>^[ \t]*[\w@.]+:)/,
  /(?<register>\b(?:[er]?(?:ax|bx|cx|dx|si|di|bp|sp)|[abcd][lh]|(?:si|di|bp|sp)l|r(?:8|9|1[0-5])[bwd]?|[xy]mm\d+)\b)/,
  /(?<number>\$[0-9a-f]+\b|#\d+\b|\b0x[0-9a-f]+\b|\b\d[0-9a-f]*\b|\b[0-9a-f]{2}\b|\?\?)/,
  /(?<name>(?<=^[ \t]*)[a-z]\w*)/,
].map((r) => r.source).join("|"), "gim");

const LUA = new RegExp([
  /(?<comment>--\[\[[^]*?(?:\]\]|$(?![^]))|--.*)/, /(?<string>"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|\[\[[^]*?\]\])/,
  /(?<keyword>\b(?:and|break|do|else|elseif|end|false|for|function|goto|if|in|local|nil|not|or|repeat|return|then|true|until|while)\b)/,
  /(?<number>\b0x[0-9a-fA-F]+\b|\b\d+(?:\.\d+)?\b)/, /(?<name>\btrainer\.\w+|\b\w+(?=\s*\())/,
].map((r) => r.source).join("|"), "gm");

function paint() {
  const text = codeBox.value, parts = [];
  let at = 0;
  for (const match of text.matchAll(shown.name.endsWith(".lua") ? LUA : ASM)) {
    if (match.index > at) parts.push(text.slice(at, match.index));
    parts.push(make("span", match[0], "t-" + Object.keys(match.groups).find((k) => match.groups[k] !== undefined)));
    at = match.index + match[0].length;
  }
  parts.push(text.slice(at) + "\n");
  $("paint").replaceChildren(...parts);

  const count = text.split("\n").length, lines = $("lines");
  if (lines.childElementCount !== count)
    lines.replaceChildren(...Array.from({ length: count }, (_, i) => make("span", i + 1)));
  follow();
}

function follow() {
  $("paint").style.transform = `translate(${-codeBox.scrollLeft}px, ${-codeBox.scrollTop}px)`;
  $("lines").style.transform = `translateY(${-codeBox.scrollTop}px)`;
  placeBands();
}

/** Tint the line with the cursor, and the line of the last error. */
function placeBands() {
  const height = parseFloat(getComputedStyle(codeBox).lineHeight);
  const place = (band, line) => { band.style.transform = `translateY(${(line - 1) * height - codeBox.scrollTop}px)`; };
  place($("line-here"), here);
  $("line-bad").hidden = failing?.name !== shown?.name || !failing;
  if (failing) place($("line-bad"), failing.line);
  for (const old of all(".bad", $("lines"))) old.classList.remove("bad");
  if (!$("line-bad").hidden) $("lines").children[failing.line - 1]?.classList.add("bad");
}

function markError(place) {
  failing = place;
  if (shown) placeBands();
}

let here = 1;

function showCursor() {
  if (!shown) return;
  const before = codeBox.value.slice(0, codeBox.selectionStart).split("\n");
  $("cursor").textContent = `Ln ${before.length}, Col ${before.at(-1).length + 1}`;
  for (const old of all(".here", $("lines"))) old.classList.remove("here");
  $("lines").children[before.length - 1]?.classList.add("here");
  here = before.length;
  placeBands();
}

// --- Open files ------------------------------------------------------------

function draw() {
  $("open-files").replaceChildren(...open.map((file) => {
    const tab = make("div", undefined, "file-tab");
    tab.classList.toggle("shown", file === shown);
    const choose = make("button", file.name.split("/").at(-1));
    choose.type = "button";
    choose.title = file.name;
    choose.setAttribute("aria-current", file === shown);
    choose.addEventListener("click", () => display(file));
    const close = make("button");
    close.type = "button";
    close.className = isDirty(file) ? "close dirty" : "close";
    close.setAttribute("aria-label", `Close ${file.name}` + (isDirty(file) ? ", not saved" : ""));
    close.append(icon("close"));
    close.addEventListener("click", () => closeFile(file));
    tab.append(choose, close);
    return tab;
  }));
  let folder = "";
  $("files").replaceChildren(...scripts.flatMap(({ name }) => {
    const file = open.find((f) => f.name === name), item = make("button"), slash = name.lastIndexOf("/") + 1;
    item.type = "button";
    item.title = name;
    item.setAttribute("aria-current", Boolean(file) && file === shown);
    item.append(icon("asm"), make("span", name.slice(slash), "name code"));
    if (file && isDirty(file)) item.append(make("span", "Not saved", "unsaved"));
    item.addEventListener("click", () => openFile(name));
    const li = make("li");
    li.append(item);
    if (name.slice(0, slash) === folder) return [li];
    folder = name.slice(0, slash);
    return folder ? [make("li", folder, "folder"), li] : [li];
  }));
  $("no-files").hidden = scripts.length > 0;
  $("editor").hidden = !shown;
  $("no-open").hidden = Boolean(shown);
  $("save-script").disabled = !shown || !isDirty(shown);
  if (shown) {
    const users = cheats.filter((c) => linksOf(c).includes(shown.name)).map((c) => c.name);
    $("used-by").textContent = users.length ? `Used by ${users.join(", ")}` : "Not used by a cheat";
  }
  showRun();
}

function display(file) {
  if (shown) shown.view = [codeBox.selectionStart, codeBox.scrollTop, codeBox.scrollLeft];
  shown = file;
  tellEditor("");
  if (file) {
    codeBox.value = file.text;
    codeBox.setAttribute("aria-label", file.name);
    const [cursor, top, left] = file.view ?? [0, 0, 0];
    draw();
    codeBox.setSelectionRange(cursor, cursor);
    codeBox.scrollTop = top;
    codeBox.scrollLeft = left;
    paint();
    showCursor();
    codeBox.focus({ preventScroll: true });
  } else draw();
  remember("open", open.map((f) => f.name));
  remember("shown", file?.name ?? null);
}

function tellEditor(text, ok = false) {
  $("editor-status").className = ok ? "good" : "bad";
  $("editor-status").textContent = text;
}

/** Open a script in the Scripts tab, at a line if one is given. */
async function openFile(name, line) {
  showPanel("scripts");
  let file = open.find((f) => f.name === name);
  if (!file) {
    const result = await api("script-read", { name });
    if (!result.ok) return tellEditor(result.message);
    const { text, version } = result.data;
    file = { name, text: text.replace(/\r\n?/g, "\n"), version };
    file.saved = file.text;
    open.push(file);
  }
  display(file);
  if (!line) return;
  const lines = file.text.split("\n"), start = lines.slice(0, line - 1).join("\n").length + (line > 1 ? 1 : 0);
  codeBox.setSelectionRange(start, start + (lines[line - 1] ?? "").length);
  codeBox.scrollTop = (line - 5) * parseFloat(getComputedStyle(codeBox).lineHeight);
  follow();
  showCursor();
}

async function saveFile(file) {
  const text = file.text, body = { name: file.name, text, version: file.version };
  let result = await api("script-write", body);
  if (result.code === "WOULD_OVERWRITE" && await ask(`Replace ${file.name}?`,
      `${result.message} Your version would replace it.`, "Replace"))
    result = await api("script-write", { ...body, force: true });
  if (result.ok) {
    file.saved = text;
    file.version = result.data.version;
    const listed = scripts.find((s) => s.name === file.name);
    if (listed) listed.version = file.version;
    else scripts.push({ name: file.name, version: file.version });
  }
  draw();
  tellEditor(result.ok ? "Saved" : result.message, result.ok);
  return result.ok;
}

/** Save what a cheat links to before it is sent. False if something was not saved. */
async function saveOpenScripts() {
  for (const file of open.filter(isDirty)) if (!await saveFile(file)) return false;
  return true;
}

async function closeFile(file) {
  if (isDirty(file) && !await ask(`Close ${file.name}?`, "Your changes are not saved and will be lost.", "Close without saving")) return;
  const at = open.indexOf(file);
  open.splice(at, 1);
  if (file === shown) {
    shown = null;
    display(open[Math.min(at, open.length - 1)] ?? null);
  } else display(shown);
}

/** Take the folder's current state, which other editors and agents can change. */
async function syncScripts(list) {
  const same = JSON.stringify(list) === JSON.stringify(scripts);
  scripts = list;
  let changed = !same;
  for (const file of open) {
    const listed = list.find((s) => s.name === file.name);
    if (!listed || listed.version === file.version || isDirty(file) || file.loading) continue;
    file.loading = true;
    const result = await api("script-read", { name: file.name });
    file.loading = false;
    if (!result.ok || isDirty(file)) continue;
    file.text = file.saved = result.data.text.replace(/\r\n?/g, "\n");
    file.version = result.data.version;
    changed = true;
    if (file === shown) {
      const cursor = codeBox.selectionStart;
      codeBox.value = file.text;
      codeBox.setSelectionRange(cursor, cursor);
      paint();
      tellEditor("Reloaded, because the file changed on disk", true);
    }
  }
  if (changed) { draw(); showLinks(); }
}

// --- Typing ----------------------------------------------------------------

/** Replace a range the way typing does, so Undo still works. */
function type(text, from = codeBox.selectionStart, to = codeBox.selectionEnd) {
  codeBox.setSelectionRange(from, to);
  if (text) document.execCommand("insertText", false, text);
  else if (from !== to) document.execCommand("delete");
}

/** Change every selected line and keep them selected. */
function eachLine(change) {
  const { value, selectionStart, selectionEnd } = codeBox;
  const from = value.lastIndexOf("\n", selectionStart - 1) + 1;
  const last = selectionEnd > selectionStart && value[selectionEnd - 1] === "\n" ? selectionEnd - 1 : selectionEnd;
  const end = value.indexOf("\n", last), to = end < 0 ? value.length : end;
  const text = change(value.slice(from, to).split("\n")).join("\n");
  if (text === value.slice(from, to)) return;
  type(text, from, to);
  if (selectionStart !== selectionEnd) codeBox.setSelectionRange(from, from + text.length);
}

function toggleComment(lines) {
  const mark = shown.name.endsWith(".lua") ? "--" : "//", used = lines.filter((l) => l.trim());
  if (used.length && used.every((l) => l.trimStart().startsWith(mark)))
    return lines.map((l) => l.replace(new RegExp(`^(\\s*)${mark} ?`), "$1"));
  return lines.map((l) => l.trim() ? l.replace(/^\s*/, `$&${mark} `) : l);
}

let leaving = false;
codeBox.addEventListener("keydown", (e) => {
  const ctrl = e.ctrlKey || e.metaKey;
  if (e.key === "Escape") { leaving = true; return; }
  if (e.key === "Tab" && !ctrl && !leaving) {
    e.preventDefault();
    if (e.shiftKey) eachLine((lines) => lines.map((l) => l.replace(/^( {1,2}|\t)/, "")));
    else if (codeBox.selectionStart !== codeBox.selectionEnd) eachLine((lines) => lines.map((l) => l && "  " + l));
    else type("  ");
  } else if (e.key === "Enter" && !ctrl && !e.isComposing) {
    e.preventDefault();
    const line = codeBox.value.slice(0, codeBox.selectionStart).split("\n").at(-1);
    type("\n" + /^\s*/.exec(line)[0]);
  } else if (e.key === "/" && ctrl) {
    e.preventDefault();
    eachLine(toggleComment);
  }
  if (e.key !== "Shift") leaving = false;
});
codeBox.addEventListener("input", () => {
  const wasDirty = isDirty(shown);
  shown.text = codeBox.value;
  if (failing?.name === shown.name) failing = null;
  paint();
  showCursor();
  tellEditor("");
  if (wasDirty !== isDirty(shown)) draw();
  else listCheats();
});
codeBox.addEventListener("scroll", follow);
document.addEventListener("selectionchange", () => { if (document.activeElement === codeBox) showCursor(); });
document.addEventListener("keydown", (e) => {
  if (e.key.toLowerCase() === "s" && (e.ctrlKey || e.metaKey) && !e.shiftKey && !$("scripts").hidden) {
    e.preventDefault();
    if (shown && !document.querySelector("dialog[open]")) saveFile(shown);
  }
});
addEventListener("beforeunload", (e) => { if (open.some(isDirty)) e.preventDefault(); });
$("save-script").addEventListener("click", () => saveFile(shown));

// --- New, rename and delete ------------------------------------------------

const TEMPLATES = {
  asm: ".asm", code: ".asm", pointer: ".asm", lua: ".lua",
};
const TEXT = {
  asm: "[ENABLE]\n\n\n[DISABLE]\n\n",
  code: `[ENABLE]
aobscanmodule(hook,Game.exe,29 83 A0 00 00 00 48 8B)
assert(hook,29 83 A0 00 00 00)
alloc(newmem,$1000,hook)
label(return)
registersymbol(hook)

newmem:
  // Your code here. Repeat the original instructions if the game still needs them.
  jmp return

hook:
  jmp newmem
  nop
return:

[DISABLE]
hook:
  db 29 83 A0 00 00 00

unregistersymbol(hook)
dealloc(newmem)
`,
  lua: "-- Return the address of the number.\nlocal game = trainer.find_module(trainer.module())\nreturn game.base + 0x0\n",
};

let asking = null;   // {renaming, linked}

function dialogFields() {
  const template = dialogForm.elements.template.value;
  $("pointer-fields").hidden = Boolean(asking.renaming) || template !== "pointer";
}

/** Ask for a new script. linked receives the names of the files that were made. */
function newScript(kinds, linked) {
  asking = { linked };
  dialogForm.reset();
  $("script-title").textContent = "New script";
  $("script-submit").textContent = "Create";
  $("template-field").hidden = false;
  const template = dialogForm.elements.template;
  for (const option of template.options) option.hidden = option.disabled = !kinds.includes(option.value);
  template.value = kinds[0];
  dialogForm.elements.module.value = current.module || gameModule();
  suggestName();
  openDialog();
}

function suggestName() {
  const ending = TEMPLATES[dialogForm.elements.template.value];
  const base = (current.name || "script").toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "") || "script";
  let name = base + ending;
  for (let n = 2; scripts.some((s) => s.name === name); n++) name = `${base}_${n}${ending}`;
  dialogForm.elements.name.value = name;
}

function openDialog() {
  dialogFields();
  $("script-error").textContent = "";
  dialog.showModal();
  const input = dialogForm.elements.name;
  input.focus();
  input.setSelectionRange(input.value.lastIndexOf("/") + 1, input.value.lastIndexOf("."));
}

async function createScripts(fields) {
  const ending = TEMPLATES[fields.template];
  const name = /\.(asm|lua)$/.test(fields.name) ? fields.name : fields.name + ending;
  if (!name.endsWith(ending)) return { ok: false, message: `This kind of script must end in ${ending}.` };
  const made = [[name, TEXT[fields.template]]];
  if (fields.template === "pointer") {
    const hook = await api("hook", fields);
    if (!hook.ok) return hook;
    made[0][1] = hook.data.bootstrap;
    made.push([name.replace(/\.asm$/, "_address.lua"), hook.data.lua]);
    const taken = made.find(([n]) => scripts.some((s) => s.name === n));
    if (taken) return { ok: false, message: `${taken[0]} already exists. Choose another name.` };
  }
  for (const [n, text] of made) {
    const result = await api("script-write", { name: n, text });
    if (!result.ok) return result;
    scripts.push({ name: n, version: result.data.version });
  }
  return { ok: true, data: made.map(([n]) => n) };
}

async function renameScript(from, to) {
  const file = open.find((f) => f.name === from);
  const result = await api("script-rename", { name: from, to });
  if (!result.ok) return result;
  scripts = scripts.filter((s) => s.name !== from).concat({ name: to, version: result.data.version });
  if (file) Object.assign(file, { name: to, version: result.data.version });
  if (failing?.name === from) failing.name = to;
  relink(from, to);
  return { ok: true, data: [to] };
}

dialogForm.elements.template.addEventListener("change", () => { suggestName(); dialogFields(); });
dialogForm.addEventListener("submit", async (e) => {
  e.preventDefault();
  const fields = Object.fromEntries(new FormData(dialogForm)), { renaming, linked } = asking;
  fields.name = fields.name.trim().replaceAll("\\", "/");
  $("script-submit").disabled = true;
  const result = renaming
    ? fields.name === renaming ? { ok: true, data: [renaming] } : await renameScript(renaming, fields.name)
    : await createScripts(fields);
  $("script-submit").disabled = false;
  if (!result.ok) { $("script-error").textContent = result.message; return; }
  dialog.close();
  linked?.(result.data);
  showLinks();
  await openFile(result.data[0]);
});
$("script-cancel").addEventListener("click", () => dialog.close());
$("new-script").addEventListener("click", () => newScript(["asm", "code", "pointer", "lua"]));
$("rename-script").addEventListener("click", () => {
  asking = { renaming: shown.name };
  $("script-title").textContent = "Rename script";
  $("script-submit").textContent = "Rename";
  $("template-field").hidden = true;
  dialogForm.elements.name.value = shown.name;
  openDialog();
});
$("delete-script").addEventListener("click", async () => {
  const { name } = shown, users = cheats.filter((c) => linksOf(c).includes(name)).map((c) => c.name);
  if (!await ask(`Delete ${name}?`, "The file is deleted from your PC. This cannot be undone." +
    (users.length ? `\n\nIt is used by ${users.join(", ")}.` : ""), "Delete")) return;
  const result = await api("script-delete", { name });
  if (!result.ok) return tellEditor(result.message);
  scripts = scripts.filter((s) => s.name !== name);
  open = open.filter((f) => f.name !== name);
  if (failing?.name === name) failing = null;
  shown = null;
  display(open.at(-1) ?? null);
  showLinks();
});

// --- Links from cheats -----------------------------------------------------

const linksOf = (cheat) =>
  [cheat.asmFile, cheat.luaFile, ...(cheat.requires ?? []), ...(cheat.setupFiles ?? [])].filter(Boolean);

function relink(from, to) {
  const swap = (name) => name === from ? to : name;
  for (const cheat of cheats) {
    for (const key of ["asmFile", "luaFile"]) if (cheat[key]) cheat[key] = swap(cheat[key]);
    for (const key of ["requires", "setupFiles"]) if (cheat[key]) cheat[key] = cheat[key].map(swap);
  }
  remember("cheats", cheats);
}

function options(select, names, prompt, value = "") {
  const missing = value && !names.includes(value);
  select.replaceChildren(new Option(prompt, ""),
    ...names.map((n) => new Option(n, n)), ...(missing ? [new Option(`${value} (missing)`, value)] : []));
  select.value = value;
}

/** Draw the script pickers of the current cheat. */
function showLinks() {
  for (const picker of all("[data-link]")) {
    const key = picker.dataset.link, value = current[key] ?? "";
    options(form.elements[key], nameList(picker.dataset.ending), "Choose a script", value);
    picker.querySelector(".edit").disabled = !value;
  }
  for (const picker of all("[data-links]")) {
    const key = picker.dataset.links, names = current[key] ?? [];
    const move = (from, to) => {
      const next = [...names];
      next.splice(to, 0, ...next.splice(from, 1));
      setLinks(key, next);
      const item = picker.querySelector("ol").children[to];
      item.querySelector(to < from ? ".earlier:enabled, .later" : ".later:enabled, .earlier").focus();
    };
    const tool = (label, sign, action, className = "") => {
      const b = make("button", undefined, "quiet " + className);
      b.type = "button";
      b.title = label;
      b.setAttribute("aria-label", label);
      b.append(icon(sign));
      b.addEventListener("click", action);
      return b;
    };
    picker.querySelector("ol").replaceChildren(...names.map((name, i) => {
      const li = make("li"), missing = !scripts.some((s) => s.name === name);
      li.append(make("span", missing ? `${name} (missing)` : name, missing ? "code bad" : "code"));
      if (names.length > 1) {
        const earlier = tool(`Move ${name} up`, "up", () => move(i, i - 1), "earlier");
        const later = tool(`Move ${name} down`, "down", () => move(i, i + 1), "later");
        earlier.disabled = i === 0;
        later.disabled = i === names.length - 1;
        li.append(earlier, later);
      }
      li.append(tool(`Edit ${name}`, "edit", () => openFile(name)),
        tool(`Remove ${name}`, "close", () => setLinks(key, names.filter((n) => n !== name))));
      return li;
    }));
    const left = nameList(picker.dataset.ending).filter((n) => !names.includes(n));
    options(picker.querySelector("select"), left, left.length ? "Add a script" : "No other scripts");
  }
}

function setLinks(key, names) {
  current[key] = names;
  changed();
  showLinks();
}

for (const picker of all("[data-link]")) {
  const key = picker.dataset.link;
  form.elements[key].addEventListener("change", (e) => {
    current[key] = e.target.value;
    showLinks();
  });
  picker.querySelector(".edit").addEventListener("click", () => openFile(current[key]));
  picker.querySelector(".new").addEventListener("click", () => newScript(
    key === "asmFile" ? ["code", "asm"] : ["lua", "pointer"], (made) => {
      current[key] = made.at(-1);
      // A pointer hook comes with the Lua that reads it, so link both.
      if (made.length > 1) current.requires = [...(current.requires ?? []), made[0]];
      showLinks();
      store();
    }));
}
for (const picker of all("[data-links]")) {
  const key = picker.dataset.links;
  picker.querySelector("select").addEventListener("change", (e) => {
    e.stopPropagation();
    if (e.target.value) setLinks(key, [...(current[key] ?? []), e.target.value]);
  });
  picker.querySelector(".new").addEventListener("click", () => newScript(
    key === "requires" ? ["code", "asm", "pointer"] : ["lua"], (made) => {
      if (made.length > 1 && (current.kind === "value" || current.kind === "freeze") && !current.luaFile)
        Object.assign(current, { find: "script", luaFile: made[1] });
      current[key] = [...(current[key] ?? []), made[0]];
      showLinks();
      select(current);
    }));
}

/** The script and line an engine error points at, if it is one of ours. */
function errorPlace(message, cheat) {
  const asm = /^script: scripts\/(\S+)\n(?:.*\n)*?line: (\d+)$/m.exec(message);
  const lua = /\[string "resolver"\]:(\d+):/.exec(message);
  const [name, line] = asm ? [asm[1], asm[2]] : lua && cheat.find === "script" ? [cheat.luaFile, lua[1]] : [];
  return scripts.some((s) => s.name === name) ? { name, line: Number(line) } : null;
}

/** Cheats from before the Scripts tab held their scripts as text. Make files of them. */
async function moveOldScripts() {
  const empty = "[ENABLE]\n\n[DISABLE]";
  for (const cheat of cheats) {
    for (const [key, target, ending] of [["asm", "asmFile", ".asm"], ["lua", "luaFile", "_address.lua"],
      ["bootstrap", "requires", "_hook.asm"], ["setup", "setupFiles", "_helpers.lua"]]) {
      const text = cheat[key]?.trim();
      if (text && text !== empty) {
        const base = (cheat.name || "script").toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "") || "script";
        let name = base + ending;
        for (let n = 2; scripts.some((s) => s.name === name); n++) name = `${base}_${n}${ending}`;
        const result = await api("script-write", { name, text: cheat[key] });
        if (!result.ok) continue;
        scripts.push({ name, version: result.data.version });
        cheat[target] = target.endsWith("File") ? name : [...(cheat[target] ?? []), name];
      }
      delete cheat[key];
    }
  }
  remember("cheats", cheats);
  showLinks();
}

async function restoreFiles() {
  const wanted = recall("shown");
  for (const name of recall("open") ?? []) {
    if (!scripts.some((s) => s.name === name)) continue;
    const result = await api("script-read", { name });
    if (!result.ok) continue;
    const text = result.data.text.replace(/\r\n?/g, "\n");
    open.push({ name, text, saved: text, version: result.data.version });
  }
  const focused = document.activeElement;
  display(open.find((f) => f.name === wanted) ?? open[0] ?? null);
  if (focused !== codeBox) codeBox.blur();
}
