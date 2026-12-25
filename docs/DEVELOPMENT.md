# DeckForge Development Guide

## Prerequisites

- Rust toolchain (`cargo`, `rustc`) — Forge builds for the host; on the Steam
  Deck this is `x86_64-unknown-linux-gnu`.
- Node.js + npm — for the Cockpit frontend.
- Python 3 — for the Relay (the Decky runtime provides `decky`).

## Repository layout

```
deckforge/
├── cockpit/        React/TS Decky frontend
├── relay/          Python Decky backend (engine lifecycle + JSON IPC)
├── forge/          Rust trainer/memory engine
├── tools/workbench/ write and test cheats on the Deck from a PC
├── fixtures/       optional local trainers (git-ignored, not in a fresh clone)
├── docs/           architecture + this guide
├── plugin.json     Decky plugin manifest
├── package.json    frontend build (rollup / @decky/rollup)
├── rollup.config.js
├── tsconfig.json
└── main.py         Decky entry shim → relay.main.Plugin
```

## Build Forge

```bash
# debug (used by the local IPC test and dev runs)
cargo build --manifest-path forge/Cargo.toml

# release (what gets packaged to bin/deckforge-engine)
cargo build --release --manifest-path forge/Cargo.toml
```

The packaged binary target is `bin/deckforge-engine`. Relay resolves it from
`DECKFORGE_ENGINE_PATH`, then `bin/`, then `forge/target/{release,debug}/`.

## Build Cockpit

```bash
npm install
npm run build        # → dist/index.js (the Decky frontend bundle)
npm run watch        # rebuild on change during development
```

## Run Forge tests

```bash
cargo test --manifest-path forge/Cargo.toml
```

Tests that read process memory use their own test process, so they run without
extra privileges on Linux. Tests that need ptrace are ignored by default.

## DeckForge Workbench

`tools/workbench` lets you write a cheat in a browser on your PC and run it in the
game on the Deck, without writing `trainer.json` or copying files. The PC needs
Python 3.8+ and `ssh`. The Deck needs DeckForge installed and SSH turned on
(`sudo systemctl enable --now sshd`).

```bash
python tools/workbench deck@<your-deck-ip>
```

1. Start the game on the Deck, then run the command. Your browser opens.
2. On the **Cheats** tab, fill in the cheat. The panel on the right tests it: select
   **Send and turn on**, or **Send and write**, or press Ctrl+Enter. Edit it and send
   again as often as you like. Each new version replaces the last.
3. Select **Save to trainer** in the same panel when it works. The cheat is added to
   `fixtures/trainers/<appid>/` (change this with `--save-dir`).
4. Press Ctrl+C in the terminal to turn cheats off and quit.

The top bar has the four tabs, the attached game, how many cheats are on with
**Turn all off**, and **Find game**. Ctrl+K jumps to any cheat, script or tab.

- **Cheats** lists your cheats and edits the chosen one: what it does, how to find
  the address, and links to script files (its own script, the bootstrap scripts it
  requires in order, and Lua helpers). Cheats that require the same bootstrap script
  share it, and files named in `{$include}` are sent too. For a code patch, the old
  and new bytes are shown side by side, because both must be the same length.
- **Scripts** is an editor for the `.asm` and `.lua` files in `fixtures/workbench/`
  (change this with `--scripts-dir`). You can edit the same files in VS Code. A new
  **Pointer hook** script captures an object's address, from the signature and
  original bytes of code that uses the object.
- The test panel stays beside both tabs, so you can send a cheat while you edit its
  script. Open scripts are saved first. It shows the address and value found, which
  you can copy, or the error with a link to the failing script line. It also says
  when the cheat that is on does not have your last edits yet.
- **Scanner** finds a number in memory and turns a result into a cheat. It lists
  each scan with its count, and shows the value before and after each narrowing.
- **Game** shows the process and its modules.
- The bottom panel starts closed and shows the latest action. **Activity** lists
  everything sent to the game, by you or by an AI agent, and **Engine log** shows
  what the engine printed.
- **Commands** sends any request from "Finding addresses with Forge commands".
  Addresses can be hex strings there, such as `"address": "0x7F0012345678"`.

Cheats are kept in your browser until you save them. The browser keeps them per
address, so a copy started with another `--port` begins with an empty list.

- It starts its own engine over SSH, separate from the Decky plugin's. Turn off
  the game's cheats in Decky first, because both would change the same memory.
- The Deck shows a notification when Workbench turns a cheat on, writes a number,
  turns cheats off, or fails to. This needs the DeckForge plugin running,
  v0.1.2 or later. Scans, checks and **Commands** do not notify.
- If the connection drops, the Deck turns the cheats off within about 30 seconds.
  Numbers already written stay as they are.
- `--engine` selects another engine binary on the Deck. `--local` tests a game on
  this Linux machine, without SSH.

Run its tests with `python -m unittest discover tools/workbench`. On Linux with gcc
and a debug build of Forge, they also run cheats against a small test process.

### Commands for AI agents and scripts

While the tool is running, `call` controls it from another terminal. The page and
the agent share one connection, so you can watch what the agent turns on.

```bash
python tools/workbench call status                       # game, active cheats, engine log
python tools/workbench call check cheat.json             # find the address, change nothing
python tools/workbench call on cheat.json                # patch, freeze and asm cheats
python tools/workbench call set cheat.json 999           # value cheats
python tools/workbench call off                          # turn everything off
python tools/workbench call save cheat.json              # add it to the trainer package
python tools/workbench call raw '{"command":"scan_value","value":100,"width":4}'
python tools/workbench call on <trainer-dir>/<appid> --cheat infinite_ammo
```

Each prints one JSON object and exits with 0 only if `ok` is true. On failure,
`code` and `message` explain why. In place of a file or the `raw` JSON, `-` reads
stdin, which avoids quoting problems in PowerShell. With a package folder, cheats
stay on together, and `trigger` presses an `action` cheat.

`status` shows the scripts folder as `scriptsFolder`. Files you write there appear in
the page's Scripts tab.

A cheat file holds the same fields as the page:

```json
{
  "name": "Infinite Ammo",
  "kind": "patch",
  "find": "signature",
  "module": "ExampleGame.exe",
  "pattern": "89 43 20 48 8B ?? ??",
  "offset": "0",
  "expected": "89 43 20",
  "enabled": "90 90 90"
}
```

| Field | Use |
|---|---|
| `kind` | `patch`, `value`, `freeze` or `asm` |
| `find` | `signature`, `module_offset`, `pointer`, `script` or `absolute`. Not used by `asm`. |
| `module`, `pattern`, `offset`, `offsets`, `address` | Whatever `find` needs. `offsets` looks like `"0x20, 0x18"`. |
| `expected`, `enabled` | Original and new bytes of a `patch` |
| `valueType` | Such as `int32` or `float32`, for `value` and `freeze` |
| `value`, `interval`, `restore` | For `freeze`: number, milliseconds, and `true` to put the old number back |
| `asmFile`, `luaFile` | The cheat's own script, from the scripts folder |
| `requires`, `setupFiles` | Lists of bootstrap scripts (`.asm`) and Lua helpers from the scripts folder |
| `asm`, `lua` | In place of `asmFile` or `luaFile`: script text, or `"@file.asm"` to read a file next to the cheat file |
| `bootstrap`, `setup` | One bootstrap script and Lua helpers as text or `@file`, used only by this cheat |

## Finding addresses with Forge commands

Value and pointer scans are developer tools, so Relay does not expose them and
Decky never shows them. Run `deckforge-engine` on the Deck or Linux machine with
the game running, then send one JSON request per line on stdin. Addresses are
decimal numbers.

```json
{"id":"1","command":"attach_game","appId":123456}
{"id":"2","command":"scan_value","value":100,"width":4}
{"id":"3","command":"scan_filter","value":93}
{"id":"4","command":"scan_results","limit":20}
{"id":"5","command":"scan_classify","address":101405967127568}
{"id":"6","command":"pointer_scan","address":101405967127568}
```

- **Start a scan:** `scan_value` takes `width` (1, 2, 4 or 8) and `float`. Leave
  out `value` when the starting value is unknown. For floats, `tolerance` also
  matches a rounded display, such as `"value":73,"tolerance":0.5` for 73.25, but
  only checks aligned values.
- **Narrow it down:** `scan_filter` takes `mode`, which is `exact` (the default,
  and needs `value`), `increased`, `decreased`, `changed` or `unchanged`.
  Integers compare as signed.
- **Make it permanent:** a scan result is only valid until the game restarts or
  moves the value. `scan_classify` reports whether it is already inside a module.
  Otherwise, each chain from `pointer_scan` can be pasted as a `pointer` resolver
  in `trainer.json`. Chains are checked against live memory but can still depend
  on heap layout, so relaunch the game and test before publishing.

## Running on a Steam Deck

1. Build Forge for the Deck (release): `cargo build --release`.
2. Build Cockpit: `npm run build`.
3. Copy `dist/`, `main.py`, `relay/`, `bin/deckforge-engine`, and `plugin.json`
   into a Decky plugin directory.
4. Under Decky, trainers are stored in `$DECKY_PLUGIN_RUNTIME_DIR/trainers`
   automatically. Set `DECKFORGE_TRAINER_DIR` to use a different directory, such
   as a local `fixtures/trainers`.

## Publishing a release

Users install from the zip attached to the latest GitHub release. See
"Publish a release" in the [readme](../readme.md) for the steps.

## What requires a Steam Deck

These cannot be verified off-device and are **not** claimed as verified here:

- Actual `/proc` process discovery for a running Proton game.
- `process_vm_readv` / `process_vm_writev` against a real game process.
- End-to-end enable/disable of a patch against live game memory.
- Decky Loader loading the plugin and rendering the frontend.

The pure-logic layers (protocol, maps parsing, AOB, trainer validation, memory
typed access signatures) are unit-tested on any host.
