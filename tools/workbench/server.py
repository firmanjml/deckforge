"""Write and test cheats from a PC against a game running on the Deck.

    python tools/workbench deck@steamdeck
"""

import argparse
import collections
import json
import os
import secrets
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import client
import payload
from scripts import Library
from session import EngineFailure, Link, LinkError, Session, local_command, readable, ssh_command

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
DEFAULT_ENGINE = "~/homebrew/plugins/DeckForge/bin/deckforge-engine"
DEFAULT_PORT = 48650
MAX_BODY = 4 * 1024 * 1024


PAGES = {
    "/": ("index.html", "text/html"),
    "/app.css": ("app.css", "text/css"),
    "/app.js": ("app.js", "text/javascript"),
    "/cheats.js": ("cheats.js", "text/javascript"),
    "/editor.js": ("editor.js", "text/javascript"),
}
MAX_DETAIL = 6000


class Activity:
    """What was sent to the game, by the page and by agents, for both to see."""

    def __init__(self):
        self.entries = collections.deque(maxlen=200)
        self.count = 0
        self.lock = threading.Lock()

    def add(self, title, source, started, result):
        detail = json.dumps(result["data"], indent=2) if result["ok"] else result["message"]
        with self.lock:
            self.count += 1
            self.entries.append({
                "time": int(started * 1000), "ms": int((time.time() - started) * 1000),
                "source": source, "title": title, "ok": result["ok"],
                "code": result.get("code", ""), "detail": detail[:MAX_DETAIL],
            })


def newer(entries, count, seen):
    entries = list(entries)
    return entries[-(count - seen):] if count > seen else []


def describe(name, body):
    """The activity title for a request, or None for background reads."""
    draft = body.get("draft") or {}
    cheat = body.get("cheat") or draft.get("name") or "cheat"
    if name == "test":
        return {
            "on": f"Turn on {cheat}", "set": f"Write {body.get('value')} to {cheat}",
            "check": f"Check {cheat}", "trigger": f"Press {cheat}",
        }.get(body.get("action"))
    if name == "scan":
        return "First scan" if body.get("mode") == "new" else "Next scan"
    if name == "raw":
        try:
            return f"Command {json.loads(body['text'])['command']}"
        except (KeyError, TypeError, ValueError):
            return "Command"
    if name == "attach":
        return None if body.get("quiet") else "Find game"
    return {"off": "Turn all off", "save": f"Save {cheat}",
            "pointers": f"Find pointers to {body.get('address')}"}.get(name)


def make_handler(session, token):
    activity = Activity()

    def call(name, body):
        if name == "status":
            status = session.status()
            seen = int(body.get("seen", 0))
            status["seen"] = session.link.log_count
            status["log"] = newer(session.link.log, status["seen"], seen)
            seen = int(body.get("activitySeen", 0))
            with activity.lock:
                status["activitySeen"] = activity.count
                status["activity"] = newer(activity.entries, activity.count, seen)
            status["scripts"] = session.library.list()
            status["scriptsFolder"] = session.library.root
            return status
        if name == "attach":
            return session.attach()
        if name == "test":
            how = (body["action"], body.get("value"), bool(body.get("force")))
            if "files" in body:
                return session.test_package(body["files"], body["cheat"], *how)
            return session.test(body["draft"], *how)
        if name == "off":
            return session.off()
        if name == "raw":
            return session.raw(body["text"])
        if name == "process":
            return session.process()
        if name == "script-read":
            return session.library.read(body["name"])
        if name == "script-write":
            return session.library.write(
                body["name"], body["text"], body.get("version"), bool(body.get("force")))
        if name == "script-rename":
            return session.library.rename(body["name"], body["to"])
        if name == "script-delete":
            return session.library.delete(body["name"])
        if name == "hook":
            return payload.pointer_hook(body)
        if name == "scan":
            return session.scan(
                body["valueType"], body["mode"], body.get("value"), body.get("tolerance"))
        if name == "results":
            return session.scan_results(body["valueType"])
        if name == "pointers":
            return session.pointers(body["address"])
        if name == "save":
            return session.save(body["draft"], bool(body.get("overwrite")))
        raise payload.DraftError(f"Unknown request '{name}'.")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, status, content, kind="application/json"):
            self.send_response(status)
            self.send_header("Content-Type", f"{kind}; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(content)

        def local(self):
            # Refuse other host names, so a website cannot reach this server
            # by pointing its own domain at 127.0.0.1.
            port = self.server.server_address[1]
            return self.headers.get("Host") in (f"127.0.0.1:{port}", f"localhost:{port}")

        def do_GET(self):
            if not self.local() or self.path not in PAGES:
                return self.reply(404, b"Not found", "text/plain")
            name, kind = PAGES[self.path]
            with open(os.path.join(HERE, name), "rb") as f:
                self.reply(200, f.read(), kind)

        def do_POST(self):
            given = self.headers.get("X-Token", "").encode()
            if not self.local() or not secrets.compare_digest(given, token.encode()):
                return self.reply(403, b"{}")
            name, body, started = self.path.rsplit("/", 1)[-1], {}, time.time()
            try:
                length = int(self.headers.get("Content-Length", 0))
                if length > MAX_BODY:
                    return self.reply(413, b"{}")
                body = json.loads(self.rfile.read(length))
                result = {"ok": True, "data": readable(call(name, body))}
            except EngineFailure as e:
                result = {"ok": False, "code": e.code, "message": str(e)}
            except payload.WouldOverwrite as e:
                result = {"ok": False, "code": "WOULD_OVERWRITE", "message": str(e)}
            except LinkError as e:
                result = {"ok": False, "code": "DISCONNECTED", "message": str(e)}
            except (payload.DraftError, OSError) as e:
                result = {"ok": False, "code": "", "message": str(e)}
            except (KeyError, TypeError, ValueError) as e:
                result = {"ok": False, "code": "", "message": f"Bad request: {e!r}"}
            title = describe(name, body) if isinstance(body, dict) else None
            if title:
                source = "agent" if self.headers.get("X-Client") == "agent" else "page"
                activity.add(title, source, started, result)
            self.reply(200, json.dumps(result).encode())

    return Handler


def serve(session, token, port):
    handler = make_handler(session, token)
    try:
        return ThreadingHTTPServer(("127.0.0.1", port), handler)
    except OSError:
        return ThreadingHTTPServer(("127.0.0.1", 0), handler)


def main():
    parser = argparse.ArgumentParser(
        prog="workbench", description=__doc__.split("\n\n")[0],
        epilog="AI agents and scripts can control a running copy: workbench call --help")
    parser.add_argument("host", nargs="?", help="the Deck, as you would type it after ssh")
    parser.add_argument("--local", action="store_true", help="the game runs on this Linux machine")
    parser.add_argument("--engine", default=DEFAULT_ENGINE, help="engine path on the Deck")
    parser.add_argument("--save-dir", default=os.path.join(REPO, "fixtures", "trainers"),
                        help="where 'Save to trainer' writes (default: fixtures/trainers)")
    parser.add_argument("--scripts-dir", default=os.path.join(REPO, "fixtures", "workbench"),
                        help="folder for the Scripts tab (default: fixtures/workbench)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--no-browser", action="store_true", help="only print the address")
    args = parser.parse_args()
    if bool(args.host) == args.local:
        parser.error("give either a host, such as deck@steamdeck, or --local")

    link = token = None
    try:
        if args.host:
            print(f"Connecting to {args.host}...", flush=True)
        link = Link(local_command() if args.local else ssh_command(args.host), args.engine)
        token = secrets.token_urlsafe(24)
        session = Session(link, os.path.abspath(args.save_dir), Library(args.scripts_dir))
        server = serve(session, token, args.port)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        client.publish(base, token)
        url = f"{base}/#{token}"
        print(f"Connected. Open {url}\nPress Ctrl+C to turn cheats off and quit.", flush=True)
        if not args.no_browser:
            webbrowser.open(url)
        server.serve_forever()
    except LinkError as e:
        raise SystemExit(f"Error: {e}") from None
    except KeyboardInterrupt:
        pass
    finally:
        if token:
            client.withdraw(token)
        if link:
            print("Turning cheats off...", flush=True)
            leftovers = link.close()
            if leftovers is None:
                print("The Deck did not confirm. Restart the game if a cheat still works.")
            elif leftovers:
                print("Could not turn off, so restart the game:\n  " + "\n  ".join(leftovers))
            else:
                print("Done.")
