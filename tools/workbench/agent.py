"""Runs on the Deck. The PC sends this file over SSH; nothing is installed.

Owns a private deckforge-engine and a temporary trainer directory, and takes one
JSON message per line on stdin. When the PC goes away for any reason, it turns
every cheat off again before exiting: the engine does not restore patches itself
when it shuts down or reloads.

ENGINE_PATH is defined by the line that starts this file (see session.py).
"""

import json
import os
import queue
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time

# The PC pings every few seconds. Silence means it slept or lost the network.
IDLE_LIMIT = 30

# Where the Decky plugin listens. Keep in sync with relay/notices.py.
NOTICES = "\0deckforge-workbench-notices"

_out_lock = threading.Lock()


def emit(message):
    try:
        with _out_lock:
            sys.stdout.write(json.dumps(message) + "\n")
            sys.stdout.flush()
    except (OSError, ValueError):
        pass  # The PC is gone; cleanup still has to finish.


def notify(text):
    """Show a notification on the Deck, if the Decky plugin is running."""
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.setblocking(False)
            s.sendto(text.encode("utf-8", "replace")[:4096], NOTICES)
    except OSError:
        pass  # A notification must never get in the way of a cheat.


def leave_session():
    """Move this process into its own systemd scope. Needs no sudo.

    SteamOS ends every process of an SSH session when its connection closes,
    which would stop the engine while it is still turning cheats off.
    """
    unit = "deckforge-workbench-%d.scope" % os.getpid()
    env = dict(os.environ)
    env.setdefault("XDG_RUNTIME_DIR", "/run/user/%d" % os.getuid())
    try:
        subprocess.run(
            ["busctl", "--user", "call", "org.freedesktop.systemd1", "/org/freedesktop/systemd1",
             "org.freedesktop.systemd1.Manager", "StartTransientUnit", "ssa(sv)a(sa(sv))",
             unit, "fail",
             "2", "PIDs", "au", "1", str(os.getpid()), "CollectMode", "s", "inactive-or-failed",
             "0"],
            check=True, timeout=5, env=env,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        # The move finishes after the call returns. An engine started before
        # that would stay behind in the session.
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with open("/proc/self/cgroup") as f:
                if unit in f.read():
                    return
            time.sleep(0.01)
    except (OSError, subprocess.SubprocessError):
        pass  # No systemd user manager. Everything else still works.


def failure(code, message):
    return {"ok": False, "error": {"code": code, "message": message}}


class Engine:
    def __init__(self, path, trainers):
        self.path = path
        self.trainers = trainers
        self.proc = None
        self.counter = 0

    def start(self):
        self.proc = subprocess.Popen(
            [self.path],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=dict(os.environ, DECKFORGE_TRAINER_DIR=self.trainers),
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )
        threading.Thread(target=self.forward_log, args=(self.proc,), daemon=True).start()

    def forward_log(self, proc):
        for line in proc.stderr:
            emit({"log": line.rstrip()})

    def request(self, command, **params):
        try:
            if self.proc is None or self.proc.poll() is not None:
                self.start()
            self.counter += 1
            rid = str(self.counter)
            self.proc.stdin.write(json.dumps(dict(params, id=rid, command=command)) + "\n")
            self.proc.stdin.flush()
            for line in self.proc.stdout:
                reply = json.loads(line)
                if reply.get("id") == rid:
                    return reply
        except (OSError, ValueError) as e:
            return failure("ENGINE_NOT_RUNNING", "The engine failed: %s" % e)
        return failure(
            "ENGINE_NOT_RUNNING",
            "The engine stopped during '%s'. Restart the game if a cheat was on." % command,
        )


def is_module(path, executable):
    """Files a cheat could name as its module: programs and libraries."""
    if not path.startswith("/") or path.startswith(("/dev/", "/memfd:", "/SYSV")):
        return False
    name = path.rsplit("/", 1)[-1].lower()
    return executable or name.endswith((".exe", ".dll", ".so")) or ".so." in name


def describe_process(pid):
    proc = "/proc/%d/" % pid
    with open(proc + "cmdline", "rb") as f:
        command = f.read().replace(b"\0", b" ").decode("utf-8", "replace").strip()
    with open(proc + "status") as f:
        status = dict(line.rstrip("\n").split(":", 1) for line in f if ":" in line)
    with open(proc + "stat") as f:
        started = int(f.read().rsplit(")", 1)[1].split()[19]) / os.sysconf("SC_CLK_TCK")
    with open("/proc/uptime") as f:
        uptime = float(f.read().split()[0])

    modules = {}
    with open(proc + "maps", encoding="utf-8", errors="replace") as f:
        for line in f:
            fields = line.rstrip("\n").split(None, 5)
            if len(fields) == 6 and is_module(fields[5], "x" in fields[1]):
                base = int(fields[0].split("-")[0], 16)
                modules[fields[5]] = min(base, modules.get(fields[5], base))
    return {
        "command": command,
        "memoryMb": int(status.get("VmRSS", "0 kB").split()[0]) // 1024,
        "threads": int(status.get("Threads", "0")),
        "runningSeconds": int(uptime - started),
        "modules": [
            {"name": path.rsplit("/", 1)[-1], "path": path, "address": base}
            for path, base in sorted(modules.items(), key=lambda item: item[1])
        ],
    }


class Agent:
    def __init__(self, engine_path):
        self.trainers = tempfile.mkdtemp(prefix="deckforge-workbench-")
        self.engine = Engine(engine_path, self.trainers)

    def attached_app(self):
        game = (self.engine.request("get_status").get("data") or {}).get("game")
        return game["appId"] if game else None

    def turn_all_off(self):
        """Disable every active cheat. Returns a message for each that failed."""
        trainer = self.engine.request("get_trainer").get("data") or {}
        failed = []
        for cheat in trainer.get("cheats", []):
            if cheat["enabled"]:
                reply = self.engine.request("disable_cheat", cheatId=cheat["id"])
                if not reply["ok"]:
                    failed.append("%s: %s" % (cheat["name"], reply["error"]["message"]))
        return failed

    def unload(self, force=False):
        failed = self.turn_all_off()
        if failed and not force:
            return failed
        # With no trainer.json, a reload tears down the old trainer's shared
        # hooks. Their scripts must still be on disk for that.
        for app in os.listdir(self.trainers):
            manifest = os.path.join(self.trainers, app, "trainer.json")
            if os.path.exists(manifest):
                os.remove(manifest)
        if self.attached_app() is not None:
            self.engine.request("reload_trainer")
        for app in os.listdir(self.trainers):
            shutil.rmtree(os.path.join(self.trainers, app), ignore_errors=True)
        return failed

    def attach(self):
        found = self.engine.request("detect_game")
        if not found["ok"]:
            return found
        if not found["data"]:
            return failure("PROCESS_NOT_FOUND", "No running Steam game was found.")
        app = found["data"]["appId"]
        status = self.engine.request("get_status").get("data") or {}
        attached = status.get("game")
        # Compare processes, not AppIDs: a launcher shares its game's AppID.
        if attached and attached["pid"] == found["data"]["pid"]:
            return self.engine.request("get_active_game")
        if attached:
            stuck = self.unload()
            if stuck:
                return failure("CHEAT_STUCK", "\n".join(stuck))
        return self.engine.request("attach_game", appId=app)

    def push(self, app, files, force):
        stuck = self.unload(force)
        if stuck and not force:
            return failure("CHEAT_STUCK", "\n".join(stuck))
        package = os.path.join(self.trainers, str(app))
        for name, content in files.items():
            path = os.path.join(package, *name.split("/"))
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w", encoding="utf-8", newline="\n") as f:
                f.write(content)
        if self.attached_app() == app:
            return self.engine.request("reload_trainer")
        return self.engine.request("attach_game", appId=app)

    def handle(self, message):
        op = message["op"]
        if op == "attach":
            return self.attach()
        if op == "push":
            return self.push(message["appId"], message["files"], message["force"])
        if op == "batch":
            # One trip over the network for many small reads.
            return {"ok": True, "data": [self.engine.request(**r) for r in message["requests"]]}
        if op == "process":
            game = (self.engine.request("get_status").get("data") or {}).get("game")
            if not game:
                return failure("GAME_NOT_RUNNING", "No game is attached.")
            return {"ok": True, "data": describe_process(game["pid"])}
        return self.engine.request(**message["request"])

    def close(self):
        failed = []
        if self.engine.proc is not None and self.engine.proc.poll() is None:
            trainer = self.engine.request("get_trainer").get("data") or {}
            was_on = any(cheat["enabled"] for cheat in trainer.get("cheats", []))
            failed = self.unload(force=True)
            self.engine.request("shutdown")
            if failed:
                notify("Could not turn off every cheat. Restart the game.")
            elif was_on:
                notify("Cheats turned off")
        shutil.rmtree(self.trainers, ignore_errors=True)
        emit({"bye": failed})


def read_stdin(inbox):
    try:
        for line in sys.stdin:
            inbox.put(line)
    finally:
        inbox.put(None)


def main(engine_path):
    engine_path = os.path.expanduser(engine_path)
    if not os.access(engine_path, os.X_OK):
        emit({"hello": False, "error": "No DeckForge engine at %s" % engine_path})
        return

    def stop(*_):
        raise SystemExit

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    leave_session()

    agent = Agent(engine_path)
    inbox = queue.Queue()
    threading.Thread(target=read_stdin, args=(inbox,), daemon=True).start()
    try:
        emit({"hello": True})
        while True:
            try:
                line = inbox.get(timeout=IDLE_LIMIT)
            except queue.Empty:
                break
            if line is None:
                break
            message = json.loads(line)
            if message["op"] == "ping":
                continue
            if message["op"] == "notify":
                notify(message["text"])
                continue
            try:
                reply = agent.handle(message)
            except Exception as e:  # Report it; the session must survive.
                reply = failure("AGENT_ERROR", "%s: %s" % (type(e).__name__, e))
            emit({"id": message["id"], "reply": reply})
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)  # Let the cleanup finish.
        agent.close()


main(ENGINE_PATH)  # noqa: F821
