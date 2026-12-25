---
name: workbench-trainer
description: Build and test a DeckForge trainer against the running game through DeckForge Workbench, by sending cheats and engine requests with `python tools/workbench call`. Use for requests like "make a trainer with the workbench", "find infinite ammo in the game I have open", "send this cheat to the Deck", or "test this trainer live". Prefer it over make-trainer when Workbench is running or the user mentions it. Without a running game use make-trainer, and to convert a .CT file use port-ce-table.
---

# Make a trainer with DeckForge Workbench

Workbench runs on the user's PC and holds a connection to the engine on the Deck.
You send it payloads with `call`, and each one runs in the live game. Work one
cheat at a time: find, check, turn on, ask the user, turn off, save.

Read first:

- `.claude/skills/make-trainer/SKILL.md`: its hard rules and script rules apply
  here in full, including offline single-player only, the anti-cheat check before
  touching a game, and never inventing an address or bytes.
- `docs/DEVELOPMENT.md`, "Commands for AI agents and scripts": the cheat file fields.
- `llm.txt`: before you write any `.asm` or `.lua`.

## 1. Connect

```bash
python tools/workbench call status
```

- **`code` is `USAGE` and it is not running:** ask the user to run
  `python tools/workbench deck@<deck-ip>` in their own terminal, because SSH may ask
  for a password. Do not start it yourself or handle the password.
- **`game` is null:** ask the user to start the game, then run `call attach`.
- **`game` is set:** check that it is the game the user means. Note `appId`,
  `executable` and `scriptsFolder`.
- **`on` is not empty:** the user has cheats on. Sending a different cheat turns
  them off, so ask first.

Before the first write, ask the user to back up their save and turn off this game's
cheats in Decky. Decky uses a separate engine that would change the same memory.

## 2. Send payloads

Run these from the repo root. Every call prints one JSON object with `ok`, and
either `data` or `code` and `message`.

| Call | What it does to the game |
|---|---|
| `call status`, `call attach` | Changes no game memory |
| `call check <cheat>` | Reads the address and number of a `value` or `freeze` cheat |
| `call on <cheat>` | Turns on a `patch`, `freeze` or `asm` cheat |
| `call set <cheat> <number>` | Writes a number with a `value` cheat |
| `call trigger <folder> --cheat <id>` | Presses an `action` cheat of a package |
| `call off` | Turns every cheat off |
| `call raw '<json>'` | Sends one engine request |
| `call save <cheat>` | Writes the cheat into the trainer package on the PC |

`<cheat>` is a JSON file, `-` for stdin, or a package folder with `--cheat <id>`.
Keep cheat files in your scratchpad, not in the repo.

In PowerShell, use stdin for JSON, because quotes in arguments get lost:

```powershell
'{"command":"scan_count"}' | python tools/workbench call raw -
```

What to expect:

- **A different cheat replaces the loaded one**, and turns it off. This also applies
  to `check`, and to any edit of the file or its scripts.
- **`check` does not work on `patch` and `asm`.** It fails with "no readable value".
  Use the signature probe in step 4.
- **`check` is not always read-only.** With `requires` or `bootstrap` it installs
  the shared hook, and Lua runs as written.
- **`off` does not undo numbers** written by `set`, or by a `freeze` without
  `restore`. Note the old number first. Shared hooks can also stay until another
  cheat is sent or Workbench closes.
- **The user sees the same session.** A new scan replaces theirs, so if `scan_count`
  is not 0 before your first scan, ask.
- **Do not send** `enable_cheat`, `disable_cheat` or `set_value` through `raw`. Use
  `on`, `off` and `set`, which keep Workbench in step.

## 3. Find the address

Skip this if a document already gives a signature, offset or chain.

```json
{"command":"scan_value","value":100,"width":4}
{"command":"scan_filter","value":93}
{"command":"scan_filter","mode":"decreased"}
{"command":"scan_results","limit":20}
{"command":"read_bytes","address":"0x7F0012345678","size":64}
{"command":"pointer_scan","address":"0x7F0012345678"}
{"command":"scan_string","pattern":"PlayerHealth","max_results":20}
```

1. Ask the user for the number on screen, then send `scan_value`. For floats add
   `"float":true` and a `tolerance` such as `0.5`. Leave out `value` if it is hidden.
2. Ask the user to change it in the game and wait for their reply. Then send
   `scan_filter`. Repeat until a few addresses remain.
3. Confirm the right one with an `absolute` cheat file: `check` it, `set` a slightly
   different number, ask the user what they see, then `set` the old number back.
   ```json
   {"name": "Probe", "kind": "value", "valueType": "int32", "find": "absolute", "address": "0x7F0012345678"}
   ```
4. Make it permanent. An absolute address dies with the game process, so never save
   one. Prefer, in order: a unique signature, a module offset, a pointer chain. A
   chain from `pointer_scan` maps to `find: "pointer"`, with its `offsets` array
   joined as `"0x20, 0x18"`.

`read_value` and `write_value` only handle integers properly. For a `float32`, use a
cheat file with `valueType`.

**Check module names.** Engines before v0.1.2, and unreleased test
builds numbered up to v0.1.5, can name the wrong module in
`scan_classify` and `pointer_scan`, often `ntdll.so`, and then `is_static` is wrong
too. The version is in the `log` of `call status`. Treat a
module that is not the game's `.exe` or its own `.dll`, or an offset larger than the
module, as unproven. For an address in the `.exe`, get the real base with a Lua probe
(step 4) that returns `trainer.find_module("ExampleGame.exe").base`, and subtract it.

To find the code that uses a value, follow "Find the code that touches a value" in
make-trainer. Workbench has no command for it.

## 4. Probe before you change anything

**Signature probe.** Proves that a signature matches exactly once, and shows where:

```json
{
  "name": "Probe",
  "kind": "value",
  "valueType": "uint8",
  "find": "signature",
  "module": "ExampleGame.exe",
  "pattern": "29 83 A0 00 00 00 48 8B ?? ??",
  "offset": "0"
}
```

`check` it. `SIGNATURE_NOT_FOUND` or `SIGNATURE_AMBIGUOUS` means fix the pattern.
Otherwise send `read_bytes` for the returned address, and use those bytes as
`expected`. Read them while no cheat has changed that code.

**Lua probe.** Runs any lookup from the `trainer` API. `trainer.log` output appears in
the `log` of `call status`. It must return a readable address:

```json
{
  "name": "Probe",
  "kind": "value",
  "valueType": "uint8",
  "find": "script",
  "lua": "local hits = trainer.scan_string('PlayerHealth')\ntrainer.log('hits', #hits)\nreturn trainer.find_module(trainer.module()).base"
}
```

Do not call `trainer.write_*` in a probe.

## 5. Build and try the cheat

Use the simplest `kind` that works: `patch`, `value` or `freeze` before `asm`.

```json
{
  "name": "Infinite Ammo",
  "kind": "patch",
  "find": "signature",
  "module": "ExampleGame.exe",
  "pattern": "29 83 A0 00 00 00 48 8B ?? ??",
  "offset": "0",
  "expected": "29 83 A0 00 00 00",
  "enabled": "90 90 90 90 90 90"
}
```

For scripts, write the `.asm` or `.lua` file in `scriptsFolder`, where the user can
see it in the Scripts tab, and name it in `asmFile`, `luaFile`, `requires` or
`setupFiles`. Names use letters, digits, `-`, `_` and `.`. Do not overwrite a script
you did not write without asking.

**Pointer hook.** When several cheats need one object, capture its address once. This
prints a bootstrap `.asm` and a matching Lua resolver, for 64-bit games only:

```bash
python - <<'EOF'
import sys
sys.path.insert(0, "tools/workbench")
import payload
hook = payload.pointer_hook({
    "module": "ExampleGame.exe",
    "pattern": "8B 83 68 01 00 00 85 C0 ?? ??",
    "original": "8B 83 68 01 00 00",
    "register": "rbx", "symbol": "playerPtr", "field": "0x168"})
print(hook["bootstrap"], hook["lua"], sep="\n-----\n")
EOF
```

`original` must be whole instructions of at least 5 bytes in total, with no jump,
call or `[rip+...]` operand. Save the two parts as files, then link them with
`requires` and `luaFile`. Until the game runs the hooked code, `check` reports that
nothing is captured: ask the user to do the action, then check again.

Then, for each cheat:

1. Send it with `on` or `set`. Fix errors with "Error-driven repair" in `llm.txt`.
   For `EXPECTED_BYTES_MISMATCH`, find out why. Never edit `expected` just to pass.
2. Ask the user what happens in the game, and wait. **`ok` only proves that the
   engine applied it.**
3. Run `off`, and ask whether the game is back to normal. Turn it on and off again.
4. On `CHEAT_STUCK` a cheat could not be turned off. Tell the user, and suggest
   restarting the game. Use `--force` only if they agree.

If the game crashes, stop and say which payload was last. Do not resend it unchanged.

## 6. Save and finish the package

Save only cheats the user confirmed:

```bash
python tools/workbench call save cheat.json
```

The reply gives the `folder`. On `WOULD_OVERWRITE`, show the user what it replaces and
ask before you add `--overwrite`.

`save` writes the minimum, so edit `trainer.json` afterwards:

- `game.name` is the executable. Set the real game name.
- `game.process` must be the game's `.exe`, even if the first cheat used a `.dll`.
- Set `trainer.name`, `trainer.version`, and `trainer.author` for any source you used.
- Add `min` and `max` to number cheats.
- Remove any probe, and any cheat with an `absolute` resolver.

Then test the finished package, because cheats can conflict:

```bash
npx ajv-cli@5 validate --spec=draft2020 --strict=false -s trainer.schema.json -d <folder>/trainer.json
python tools/workbench call on <folder> --cheat <id>
```

Cheats in a package stay on together while its files are unchanged. Turn them all on,
ask the user to play for a moment, then run `off`. Finally, ask the user to restart
the game, run `call attach`, and test every cheat again. This is what proves that the
resolvers are permanent.

## 7. Clean up and report

Run `call off`, restore any number you changed, and confirm that `on` is empty in
`call status`. Delete probe scripts you created. Leave Workbench running.

Finish with the report from make-trainer, step 9. For each cheat, say which of these
the user confirmed: works, turns off cleanly, works with the others, works after a
restart. List anything unconfirmed as untested.
