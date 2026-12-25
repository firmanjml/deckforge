"""The PC side: the connection to agent.py on the Deck, and the test actions."""

import base64
import collections
import json
import os
import queue
import shutil
import struct
import subprocess
import sys
import threading

import payload
from scripts import Library

PING_SECONDS = 5
REQUEST_SECONDS = 180

# The agent reads its own source from the first line of stdin, which keeps the
# remote command short and free of quoting problems.
REMOTE_PYTHON = "python3 -u -c 'exec(input())'"

# These would change engine state behind the agent's back.
MANAGED_COMMANDS = ("shutdown", "attach_game", "reload_trainer", "repo_install", "repo_uninstall")


SCAN_ROWS = 100
SCAN_TYPES = {"int8": "b", "int16": "h", "int32": "i", "int64": "q", "float32": "f", "float64": "d"}


class LinkError(Exception):
    pass


def ssh_command(host):
    if host.startswith("-"):
        raise LinkError(f"'{host}' is not a host name.")
    ssh = shutil.which("ssh")
    if not ssh:
        raise LinkError("ssh was not found. Install the OpenSSH client.")
    alive = ["-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=3"]
    return [ssh, "-T", *alive, "--", host, REMOTE_PYTHON]


def local_command():
    return ["python3", "-u", "-c", "exec(input())"]


class Link:
    """One running agent, and request/response matching over its pipes."""

    def __init__(self, command, engine_path):
        self.log = collections.deque(maxlen=500)
        self.log_count = 0
        self.closed = False
        self.leftovers = None
        self._pending = {}
        self._counter = 0
        self._lock = threading.Lock()
        self._hello = queue.Queue()

        # Ctrl+C must reach only this process, so the agent can report cleanup.
        options = {}
        if os.name == "nt":
            options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
        elif command[0] == "python3":
            options["start_new_session"] = True
        self._proc = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8", **options
        )
        try:
            self._send_agent(engine_path)
            self._reader = threading.Thread(target=self._read, daemon=True)
            self._reader.start()
            hello = self._hello.get()  # No timeout: ssh may be asking for a password.
            if not hello.get("hello"):
                raise LinkError(hello.get("error") or "Could not connect. See the ssh message above.")
        except BaseException:
            self._proc.terminate()
            raise
        threading.Thread(target=self._ping, daemon=True).start()

    def _send_agent(self, engine_path):
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "agent.py"), "rb") as f:
            source = base64.b64encode(f.read()).decode()
        self._write(
            f"import base64; ENGINE_PATH = {ascii(engine_path)}; "
            f"exec(compile(base64.b64decode('{source}'), 'agent.py', 'exec'))"
        )

    def _write(self, line):
        try:
            with self._lock:
                self._proc.stdin.write(line + "\n")
                self._proc.stdin.flush()
        except (OSError, ValueError):
            raise LinkError("The connection to the Deck was lost.") from None

    def _read(self):
        for line in self._proc.stdout:
            try:
                message = json.loads(line)
            except ValueError:
                continue  # Output from the login shell's startup files.
            if not isinstance(message, dict):
                continue
            if "hello" in message:
                self._hello.put(message)
            elif "log" in message:
                self.log.append(message["log"])
                self.log_count += 1
            elif "bye" in message:
                self.leftovers = message["bye"]
            elif "id" in message:
                waiting = self._pending.pop(message["id"], None)
                if waiting:
                    waiting.put(message["reply"])
        self.closed = True
        self._hello.put({"hello": False})
        for waiting in list(self._pending.values()):
            waiting.put(None)

    def _ping(self):
        stop = threading.Event()
        while not self.closed and not stop.wait(PING_SECONDS):
            try:
                self._write('{"op": "ping"}')
            except LinkError:
                return

    def request(self, op, **fields):
        waiting = queue.Queue()
        with self._lock:
            self._counter += 1
            rid = self._counter
        self._pending[rid] = waiting
        if self.closed:
            raise LinkError("The connection to the Deck was lost. Restart this tool.")
        self._write(json.dumps(dict(fields, op=op, id=rid)))
        try:
            reply = waiting.get(timeout=REQUEST_SECONDS)
        except queue.Empty:
            self._pending.pop(rid, None)
            raise LinkError("The Deck did not answer in time.") from None
        if reply is None:
            raise LinkError("The connection to the Deck was lost. Restart this tool.")
        return reply

    def notify(self, text):
        """Show a notification on the Deck. Does not wait or fail."""
        try:
            self._write(json.dumps({"op": "notify", "text": text}))
        except LinkError:
            pass  # The next request reports the lost connection.

    def close(self):
        """Returns cheats that could not be turned off, or None if unknown."""
        try:
            self._proc.stdin.close()
        except OSError:
            pass
        try:
            self._proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            self._proc.terminate()
        self._reader.join(timeout=5)
        return self.leftovers


class EngineFailure(Exception):
    def __init__(self, error):
        self.code = error["code"]
        super().__init__(error["message"])


def _data(reply):
    if not reply["ok"]:
        raise EngineFailure(reply["error"])
    return reply.get("data")


class Session:
    """What the page can do. One call at a time, because the engine is serial."""

    def __init__(self, link, save_dir, library=None):
        self.link = link
        self.save_dir = save_dir
        self.library = library or Library(os.path.join(save_dir, "scripts"))
        self.lock = threading.Lock()
        self.loaded = None  # (app id, files) now in the engine
        self.game = None

    def engine(self, command, **params):
        return _data(self.link.request("engine", request=dict(params, command=command)))

    def status(self):
        with self.lock:
            return self._status()

    def _status(self):
        self.game = self.engine("get_status")["game"]
        if not self.game:
            self.loaded = None
            return {"game": None, "on": []}
        trainer = self.engine("get_trainer") or {"cheats": []}
        return {"game": self.game, "on": [c["name"] for c in trainer["cheats"] if c["enabled"]]}

    def attach(self):
        with self.lock:
            self._attach()
            return self._status()

    def _attach(self):
        # The agent unloads the trainer if a different game is running now.
        before = self.game
        self.game = _data(self.link.request("attach"))
        if before is None or before["pid"] != self.game["pid"]:
            self.loaded = None

    def test(self, draft, action, value=None, force=False):
        """Send the cheat if it changed, then run one action on it."""
        draft = self.library.resolve(draft)
        return self._test(
            lambda app: payload.build(draft, app, self.game["executable"]), action, value, force)

    def test_package(self, files, cheat, action, value=None, force=False):
        """The same for one cheat of a finished trainer package."""
        def check(app):
            trainer = json.loads(files["trainer.json"])
            if trainer["game"]["steamAppId"] != app:
                raise payload.DraftError(
                    f"This trainer is for AppID {trainer['game']['steamAppId']}, but {app} is running.")
            if cheat not in [c["id"] for c in trainer["cheats"]]:
                raise payload.DraftError(f"The trainer has no cheat with the id '{cheat}'.")
            return cheat, files
        return self._test(check, action, value, force)

    def _test(self, build, action, value, force):
        with self.lock:
            if not self._status()["game"]:
                self._attach()
            app = self.game["appId"]
            cid, files = build(app)
            number = payload.parse_number(value) if action == "set" else None
            cheats = json.loads(files["trainer.json"])["cheats"]
            cheat = next(c for c in cheats if c["id"] == cid)
            try:
                result = self._run(app, files, cheat, action, number, force)
            except EngineFailure as e:
                if action != "check":
                    self.link.notify(f"{cheat['name']} failed: {e}")
                raise
            done = {"on": "on", "set": f"set to {number}", "trigger": "applied"}
            if action in done:
                self.link.notify(f"{cheat['name']} {done[action]}")
            return result

    def _run(self, app, files, cheat, action, number, force):
        cid = cheat["id"]
        # Unchanged cheats stay loaded: a reload would discard the pointers
        # that a shared hook has already captured.
        if self.loaded != (app, files):
            self.loaded = None
            _data(self.link.request("push", appId=app, files=files, force=force))
            self.loaded = (app, files)

        if action == "on":
            found = None
            if cheat["action"]["type"] == "freeze":
                # The engine starts a freeze without checking its address.
                found = self.engine("resolve_cheat", cheatId=cid)
            self.engine("enable_cheat", cheatId=cid)
            return found or {"enabled": True}
        if action == "set":
            self.engine("set_value", cheatId=cid, value=number)
            return self.engine("resolve_cheat", cheatId=cid)
        if action == "check":
            return self.engine("resolve_cheat", cheatId=cid)
        if action == "trigger":
            return self.engine("trigger_cheat", cheatId=cid)
        raise payload.DraftError(f"Unknown action '{action}'.")

    def off(self):
        with self.lock:
            trainer = self.engine("get_trainer") or {"cheats": []}
            on = [cheat for cheat in trainer["cheats"] if cheat["enabled"]]
            for cheat in on:
                try:
                    self.engine("disable_cheat", cheatId=cheat["id"])
                except EngineFailure as e:
                    self.link.notify(f"{cheat['name']} could not be turned off: {e}")
                    raise
            if on:
                self.link.notify("Cheats turned off")
            return {"enabled": False}

    def raw(self, text):
        try:
            request = json.loads(text)
        except ValueError as e:
            raise payload.DraftError(f"Not valid JSON: {e}") from None
        if not isinstance(request, dict) or not isinstance(request.get("command"), str):
            raise payload.DraftError('The command must look like {"command": "get_status"}.')
        request.pop("id", None)
        if request["command"] in MANAGED_COMMANDS:
            raise payload.DraftError(f"This tool runs '{request['command']}' itself.")
        if isinstance(request.get("address"), str):
            request["address"] = payload.parse_number(request["address"])
        with self.lock:
            return self.engine(**request)

    def process(self):
        with self.lock:
            return _data(self.link.request("process"))

    def scan(self, value_type, mode, value=None, tolerance=None):
        """Start a scan (mode "new") or narrow the current one."""
        layout = _scan_layout(value_type)
        request = {}
        if str(value or "").strip():
            request["value"] = payload.parse_number(value)
        elif mode == "exact":
            raise payload.DraftError("Fill in the number to look for.")
        if str(tolerance or "").strip():
            request["tolerance"] = payload.parse_number(tolerance)
        with self.lock:
            if mode == "new":
                width = struct.calcsize(layout)
                self.engine("scan_value", width=width, float=value_type.startswith("float"), **request)
            else:
                self.engine("scan_filter", mode=mode, **(request if mode == "exact" else {}))
            return self._scan_results(value_type)

    def scan_results(self, value_type):
        with self.lock:
            return self._scan_results(value_type)

    def _scan_results(self, value_type):
        layout = _scan_layout(value_type)
        found = self.engine("scan_results", limit=SCAN_ROWS)
        addresses, size = found["addresses"], struct.calcsize(layout)
        replies = _data(self.link.request("batch", requests=[
            request for a in addresses for request in (
                {"command": "read_bytes", "address": a, "size": size},
                {"command": "scan_classify", "address": a})]))
        rows = []
        for i, address in enumerate(addresses):
            read, place = replies[2 * i], replies[2 * i + 1]
            row = {"address": address, "value": None, "module": None}
            if read["ok"]:
                number = struct.unpack("<" + layout, bytes(read["data"]["bytes"]))[0]
                # Text, because the page cannot hold every 64-bit number.
                row["value"] = f"{number:.7g}" if layout == "f" else str(number)
            if place["ok"] and place["data"]["is_static"]:
                row.update(module=place["data"]["module"], module_offset=place["data"]["module_offset"])
            rows.append(row)
        return {"count": found["count"], "rows": rows}

    def pointers(self, address):
        with self.lock:
            return self.engine("pointer_scan", address=payload.parse_number(address))

    def save(self, draft, overwrite=False):
        with self.lock:
            if not self.game:
                raise payload.DraftError("Start the game first, so the cheat gets its AppID.")
            app = self.game["appId"]
            _, files = payload.build(self.library.resolve(draft), app, self.game["executable"])
            return {"folder": payload.save(files, app, self.save_dir, overwrite)}


def _scan_layout(value_type):
    if value_type not in SCAN_TYPES:
        raise payload.DraftError(f"Cannot scan for the number type '{value_type}'.")
    return SCAN_TYPES[value_type]


def readable(value, key=""):
    """Show addresses and bytes the way trainer files write them."""
    if isinstance(value, dict):
        return {k: readable(v, k) for k, v in value.items()}
    if isinstance(value, list):
        if key == "bytes":
            return " ".join(f"{b:02X}" for b in value)
        return [readable(v, key) for v in value]
    if key in ("address", "addresses", "module_offset") and type(value) is int:
        return hex(value)
    return value


if sys.version_info < (3, 8):
    sys.exit("This tool needs Python 3.8 or newer.")
