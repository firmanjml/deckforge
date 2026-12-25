"""Commands for AI agents and scripts: control the running DeckForge Workbench.

    python tools/workbench call status
    python tools/workbench call on cheat.json

Prints one JSON object. The exit code is 0 only when "ok" is true.
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

TIMEOUT = 400
LOG_LINES = 40
SCRIPT_FIELDS = ("asm", "lua", "bootstrap", "setup")


class UsageError(Exception):
    pass


def session_file():
    """Where a running tool leaves its address and token for this user."""
    return os.path.join(os.path.expanduser("~"), ".deckforge-workbench.json")


def publish(url, token):
    path = session_file()
    if os.path.exists(path):
        os.remove(path)  # So the new file gets the permissions below.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"url": url, "token": token}, f)


def withdraw(token):
    """Remove the session file, unless a newer copy of the tool replaced it."""
    try:
        with open(session_file()) as f:
            if json.load(f).get("token") != token:
                return
        os.remove(session_file())
    except (OSError, ValueError):
        pass


def send(name, body):
    not_running = UsageError(
        "DeckForge Workbench is not running. Start it with: python tools/workbench deck@<deck-ip>")
    try:
        with open(session_file()) as f:
            session = json.load(f)
    except (OSError, ValueError):
        raise not_running from None
    request = urllib.request.Request(
        f"{session['url']}/api/{name}", json.dumps(body).encode(),
        {"X-Token": session["token"], "X-Client": "agent"})
    # No proxy: the address is always this computer.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=TIMEOUT) as response:
            return json.load(response)
    except (urllib.error.URLError, OSError):
        raise not_running from None


def read_text(path):
    try:
        with open(path, encoding="utf-8-sig") as f:
            return f.read()
    except (OSError, UnicodeDecodeError) as e:
        raise UsageError(f"Cannot read {path}: {e}") from None


def read_draft(path):
    try:
        draft = json.loads(sys.stdin.read() if path == "-" else read_text(path))
    except ValueError as e:
        raise UsageError(f"{path} is not valid JSON: {e}") from None
    if not isinstance(draft, dict):
        raise UsageError(f"{path} must hold one JSON object.")
    base = "." if path == "-" else os.path.dirname(path)
    for field in SCRIPT_FIELDS:
        value = draft.get(field)
        if isinstance(value, str) and value.startswith("@"):
            draft[field] = read_text(os.path.join(base, value[1:]))
    return draft


def read_package(folder):
    files = {}
    for root, _, names in os.walk(folder):
        for name in names:
            if name == "trainer.json" and root == folder or name.endswith((".asm", ".lua")):
                path = os.path.join(root, name)
                files[os.path.relpath(path, folder).replace(os.sep, "/")] = read_text(path)
    if "trainer.json" not in files:
        raise UsageError(f"{folder} has no trainer.json.")
    return files


def body_for(args):
    if args.command == "raw":
        return {"text": sys.stdin.read() if args.request == "-" else args.request}
    if args.command == "status":
        return {"seen": 0}
    if args.command in ("attach", "off"):
        return {}
    if args.command == "save":
        return {"draft": read_draft(args.cheat_file), "overwrite": args.overwrite}
    body = {"action": args.command, "value": getattr(args, "value", None), "force": args.force}
    if os.path.isdir(args.cheat_file):
        if not args.cheat:
            raise UsageError("Name the cheat in this package with --cheat <id>.")
        return dict(body, files=read_package(os.path.normpath(args.cheat_file)), cheat=args.cheat)
    return dict(body, draft=read_draft(args.cheat_file))


def main(argv):
    parser = argparse.ArgumentParser(
        prog="workbench call", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="attached game, active cheats and engine log")
    commands.add_parser("attach", help="find the running game")
    commands.add_parser("off", help="turn every cheat off")
    raw = commands.add_parser("raw", help="send one engine request, such as a memory scan")
    raw.add_argument("request", help="JSON, or - to read it from stdin")
    for name, text in (
        ("on", "send a cheat and turn it on"),
        ("set", "send a number cheat and write a value"),
        ("check", "show the address and number a cheat finds, without changing it"),
        ("trigger", "press an action cheat of a trainer package"),
    ):
        command = commands.add_parser(name, help=text)
        command.add_argument("cheat_file", help="cheat JSON file, - for stdin, or a trainer package folder")
        if name == "set":
            command.add_argument("value")
        command.add_argument("--cheat", help="cheat id, when testing a package folder")
        command.add_argument("--force", action="store_true",
                             help="continue although the previous cheat could not be turned off")
    save = commands.add_parser("save", help="add a cheat to its trainer package")
    save.add_argument("cheat_file", help="cheat JSON file, or - for stdin")
    save.add_argument("--overwrite", action="store_true", help="replace an existing cheat or script")
    args = parser.parse_args(argv)

    try:
        name = args.command if args.command in ("status", "attach", "off", "raw", "save") else "test"
        result = send(name, body_for(args))
    except UsageError as e:
        result = {"ok": False, "code": "USAGE", "message": str(e)}
    if args.command == "status" and result["ok"]:
        for key in ("seen", "activity", "activitySeen", "scripts"):
            result["data"].pop(key)
        result["data"]["log"] = result["data"]["log"][-LOG_LINES:]
    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1
