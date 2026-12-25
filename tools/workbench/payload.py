"""Turns the form in the browser into a DeckForge trainer package."""

import json
import os
import re


class DraftError(Exception):
    """The form is incomplete or invalid. The message is shown to the user."""


class WouldOverwrite(Exception):
    """Saving would replace existing work, so the user has to confirm."""


KINDS = ("patch", "value", "freeze", "asm")


def parse_number(text):
    text = str(text).strip()
    try:
        return int(text, 0)
    except ValueError:
        pass
    try:
        number = float(text)
    except ValueError:
        raise DraftError(f"'{text}' is not a number.") from None
    if number != number or number in (float("inf"), float("-inf")):
        raise DraftError(f"'{text}' is not a usable number.")
    return number


def cheat_id(draft):
    slug = re.sub(r"[^a-z0-9]+", "_", _text(draft, "name", "a name").lower()).strip("_")
    if not slug:
        raise DraftError("The name needs at least one letter from a-z or a digit.")
    return slug


def _text(draft, key, label):
    value = str(draft.get(key) or "").strip()
    if not value:
        raise DraftError(f"Fill in {label}.")
    return value


def _offset(text, label):
    text = text.strip()
    if not re.fullmatch(r"0[xX][0-9a-fA-F]+|[0-9]+", text):
        raise DraftError(f"{label} '{text}' is not valid. Write hex with 0x, such as 0x1A20.")
    return text


def _bytes(draft, key, label):
    tokens = _text(draft, key, label).split()
    if len(tokens) == 1:  # Pasted without spaces.
        tokens = re.findall(r"..?", tokens[0])
    if not all(re.fullmatch(r"[0-9a-fA-F]{2}", t) for t in tokens):
        raise DraftError(f"{label[0].upper()}{label[1:]} must be hex pairs, such as 90 90.")
    return " ".join(tokens).upper()


def _resolver(draft, cid, files):
    find = draft.get("find")
    if find == "absolute":
        return {"type": find, "address": _offset(_text(draft, "address", "the address"), "Address")}
    if find == "script":
        path = _main_script(draft, "lua", "the Lua script", cid, files)
        return {"type": find, "language": "lua", "file": path}

    resolver = {"type": find, "module": _text(draft, "module", "the module")}
    if find == "signature":
        resolver["pattern"] = _text(draft, "pattern", "the signature")
        resolver["offset"] = _offset(str(draft.get("offset") or "0"), "Offset")
    elif find in ("module_offset", "pointer"):
        resolver["offset"] = _offset(_text(draft, "offset", "the offset"), "Offset")
        if find == "pointer":
            steps = re.split(r"[\s,]+", _text(draft, "offsets", "the pointer offsets"))
            resolver["offsets"] = [_offset(s, "Pointer offset") for s in steps if s]
    else:
        raise DraftError("Choose how to find the address.")
    return resolver


def _script(text):
    # Keep leading blank lines, so error line numbers match the editor.
    return str(text).replace("\r\n", "\n").rstrip() + "\n"


def _main_script(draft, key, label, cid, files):
    """The package path of a cheat's own script: a linked file, or text in the draft."""
    name = draft.get(key + "File")
    if name:
        if not name.endswith("." + key):
            raise DraftError(f"{name} cannot be used here. Choose a .{key} script.")
        _text(draft["linked"], name, f"{name}, which is empty")
        return f"scripts/{name}"
    path = f"scripts/{cid}.{key}"
    if not str(draft.get(key) or "").strip():
        raise DraftError(f"Choose {label}.")
    files[path] = _script(draft[key])
    return path


def _linked_list(draft, key, ending):
    names = draft.get(key) or []
    if not isinstance(names, list) or not all(isinstance(n, str) and n.endswith(ending) for n in names):
        raise DraftError(f'"{key}" must be a list of {ending} scripts.')
    return list(dict.fromkeys(names))


REGISTERS = ("rax", "rbx", "rcx", "rdx", "rsi", "rdi", "rbp",
             "r8", "r9", "r10", "r11", "r12", "r13", "r14", "r15")
JUMP_BYTES = 5


def pointer_hook(fields):
    """Write a hook that captures an object's address, and Lua that uses it."""
    module = _text(fields, "module", "the module")
    if re.search(r"[(),]", module):
        raise DraftError(f"The module name '{module}' cannot be used in a hook script.")
    pattern = _text(fields, "pattern", "the code signature").upper()
    if not re.fullmatch(r"([0-9A-F]{2}|\?\?)(\s+([0-9A-F]{2}|\?\?))*", pattern):
        raise DraftError("The code signature must be hex pairs, with ?? for any byte.")
    original = _bytes(fields, "original", "the original bytes")
    size = len(original.split())
    if size < JUMP_BYTES:
        raise DraftError(
            f"The hook needs at least {JUMP_BYTES} original bytes. Add the next whole instruction.")
    if original.startswith(("E8", "E9", "EB", "0F 8")) or original[0] == "7":
        raise DraftError("The original bytes start with a jump or call, which cannot be moved. "
                         "Hook a nearby instruction instead.")
    signature, start = pattern.split(), original.split()
    if any(s not in ("??", b) for s, b in zip(signature, start)):
        raise DraftError("The code signature must start at the original bytes, but they differ.")
    register = fields.get("register")
    if register not in REGISTERS:
        raise DraftError("Choose the register that holds the object.")
    symbol = _text(fields, "symbol", "the pointer name")
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", symbol):
        raise DraftError("The pointer name can only have letters, digits and _.")
    offset = _offset(str(fields.get("field") or "0x0"), "Position in the object")

    code = f"{symbol}Hook"
    lines = [
        "[ENABLE]",
        f"aobscanmodule({code},{module},{' '.join(signature)})",
        f"assert({code},{original})",
        f"alloc({symbol}Mem,$1000,{code})",
        f"alloc({symbol},8,{code})",
        f"label({symbol}Return)",
        f"registersymbol({code})",
        f"registersymbol({symbol})",
        "",
        f"{symbol}Mem:",
        f"  mov [{symbol}],{register}",
        "  // The game's own instructions",
        f"  db {original}",
        f"  jmp {symbol}Return",
        "",
        f"{code}:",
        f"  jmp {symbol}Mem",
        *["  nop"] * (size - JUMP_BYTES),
        f"{symbol}Return:",
        "",
        "[DISABLE]",
        f"{code}:",
        f"  db {original}",
        "",
        f"unregistersymbol({symbol})",
        f"unregistersymbol({code})",
        f"dealloc({symbol})",
        f"dealloc({symbol}Mem)",
    ]
    lua = [
        f'local holder = trainer.symbol("{symbol}")',
        "if holder == nil then",
        '  error("The hook is not running")',
        "end",
        "",
        "local object = trainer.read_pointer(holder)",
        "if object == 0 then",
        '  error("Nothing captured yet. Do something in the game that runs this code, then try again.")',
        "end",
        "",
        f"return object + {offset}",
    ]
    return {"bootstrap": "\n".join(lines) + "\n", "lua": "\n".join(lua) + "\n"}


def build(draft, app_id, game_name):
    """Return (cheat id, {package path: text}) for a one-cheat package."""
    cid = cheat_id(draft)
    kind = draft.get("kind")
    draft = dict(draft, linked=draft.get("linked") or {})
    files = {f"scripts/{name}": _script(text) for name, text in draft["linked"].items()}

    if kind == "asm":
        path = _main_script(draft, "asm", "the assembly script", cid, files)
        action = {"type": "auto_assembler", "file": path}
    elif kind == "patch":
        action = {
            "type": "patch",
            "resolver": _resolver(draft, cid, files),
            "expected": _bytes(draft, "expected", "the original bytes"),
            "enabled": _bytes(draft, "enabled", "the new bytes"),
        }
    elif kind in ("value", "freeze"):
        action = {
            "type": kind,
            "valueType": _text(draft, "valueType", "the number type"),
            "resolver": _resolver(draft, cid, files),
        }
        if kind == "freeze":
            action["value"] = parse_number(_text(draft, "value", "the value"))
            action["intervalMs"] = parse_number(draft.get("interval") or 100)
            if draft.get("restore"):
                action["restoreOnDisable"] = True
    else:
        raise DraftError("Choose what the cheat does.")

    cheat = {
        "id": cid,
        "name": draft["name"].strip(),
        "control": "number" if kind == "value" else "toggle",
        "action": action,
    }
    scripts = {}
    # Linked scripts keep their own names, so cheats that share one share its hook.
    setup = [f"scripts/{name}" for name in _linked_list(draft, "setupFiles", ".lua")]
    hooks = {}
    for name in _linked_list(draft, "requires", ".asm"):
        component = re.sub(r"[^a-z0-9]+", "_", name[:-len(".asm")].lower()).strip("_") or "hook"
        if component in hooks:
            raise DraftError(f"{name} and another required script have names that are too similar.")
        hooks[component] = f"scripts/{name}"
    if (draft.get("setup") or "").strip():
        path = f"scripts/common/{cid}_setup.lua"
        files[path] = _script(draft["setup"])
        setup.append(path)
    if (draft.get("bootstrap") or "").strip():
        path = f"scripts/common/{cid}_hook.asm"
        files[path] = _script(draft["bootstrap"])
        hooks[f"{cid}_hook"] = path
    if setup:
        scripts["setup"] = setup
    if hooks:
        scripts["bootstrap"] = [{"id": i, "file": path} for i, path in hooks.items()]
        cheat["requires"] = list(hooks)

    trainer = {
        "formatVersion": 1,
        "game": {
            "steamAppId": app_id,
            "name": game_name,
            "process": str(draft.get("process") or draft.get("module") or game_name).strip(),
        },
        "trainer": {"id": f"{app_id}-workbench", "name": f"{game_name} Trainer", "version": "0.1.0"},
    }
    if scripts:
        trainer["scripts"] = scripts
    trainer["cheats"] = [cheat]
    files["trainer.json"] = _dump(trainer)
    return cid, files


def _dump(trainer):
    return json.dumps(trainer, indent=2, ensure_ascii=False) + "\n"


def _bootstrap_id(entry):
    if isinstance(entry, dict):
        return entry["id"]
    return os.path.splitext(os.path.basename(entry))[0]


def _merge(old, new):
    """Add the new package's cheat to an existing trainer definition."""
    cheat = new["cheats"][0]
    cheats = old.setdefault("cheats", [])
    for i, existing in enumerate(cheats):
        if existing["id"] == cheat["id"]:
            cheats[i] = cheat
            break
    else:
        cheats.append(cheat)

    added = new.get("scripts", {})
    scripts = old.get("scripts", {})
    for path in added.get("setup", []):
        if path not in scripts.setdefault("setup", []):
            scripts["setup"].append(path)
    for entry in added.get("bootstrap", []):
        entries = scripts.setdefault("bootstrap", [])
        same = [e for e in entries if _bootstrap_id(e) == entry["id"]]
        if same and (same[0] if isinstance(same[0], str) else same[0]["file"]) != entry["file"]:
            raise DraftError(f"The trainer already has a different bootstrap script called "
                             f"'{entry['id']}'. Rename yours.")
        if not same:
            entries.append(entry)
    if scripts:
        old["scripts"] = scripts
    return old


def save(files, app_id, root, overwrite=False):
    """Write the cheat into <root>/<app id>/, keeping the cheats already there."""
    package = os.path.join(root, str(app_id))
    manifest = os.path.join(package, "trainer.json")
    new = json.loads(files["trainer.json"])
    cid = new["cheats"][0]["id"]
    clashes = []
    trainer = new
    if os.path.exists(manifest):
        try:
            with open(manifest, encoding="utf-8-sig") as f:
                old = json.load(f)
            if any(c["id"] == cid for c in old.get("cheats", [])):
                clashes.append(f"cheat '{cid}' in trainer.json")
            trainer = _merge(old, new)
        except (ValueError, KeyError, TypeError, AttributeError) as e:
            raise DraftError(f"{manifest} is not a valid trainer: {e}") from None

    scripts = {name: text for name, text in files.items() if name != "trainer.json"}
    for name, text in scripts.items():
        path = os.path.join(package, *name.split("/"))
        if os.path.exists(path):
            with open(path, encoding="utf-8", errors="replace") as f:
                if f.read() != text:
                    clashes.append(name)
    if clashes and not overwrite:
        raise WouldOverwrite("This replaces " + ", ".join(clashes) + ".")

    # trainer.json last, so it never names a script that is not there yet.
    for name, text in [*scripts.items(), ("trainer.json", _dump(trainer))]:
        path = os.path.join(package, *name.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(path + ".tmp", path)
    return package
