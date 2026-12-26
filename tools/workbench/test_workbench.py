"""Tests for DeckForge Workbench.

    python -m unittest discover tools/workbench

The live tests need Linux, gcc and a built engine. They run the real engine
against a small stand-in for a game, without SSH.
"""

import asyncio
import contextlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import client  # noqa: E402
import payload  # noqa: E402
import scripts  # noqa: E402
from server import serve  # noqa: E402
from session import EngineFailure, Link, LinkError, Session, local_command, readable, ssh_command  # noqa: E402

REPO = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.join(REPO, "relay"))
import engine as relay_engine  # noqa: E402
import notices  # noqa: E402

ENGINE = os.environ.get("DECKFORGE_ENGINE_PATH") or os.path.join(
    REPO, "forge", "target", "debug", "deckforge-engine"
)
LIVE = sys.platform == "linux" and shutil.which("gcc") and os.path.isfile(ENGINE)

PATCH = {
    "name": "Infinite Ammo!", "kind": "patch", "find": "signature", "module": "Game.exe",
    "pattern": "89 43 20", "expected": "894320", "enabled": "90 90 90",
}


POINTER = {
    "module": "fakegame.exe", "pattern": "83 43 1C 00 8B 43 1C 0F 1F 44 00 5D",
    "original": "83 43 1C 00 8B 43 1C", "register": "rbx", "symbol": "playerPtr", "field": "0x1C",
}


class PayloadTests(unittest.TestCase):
    def build(self, **changes):
        cid, files = payload.build(dict(PATCH, **changes), 42, "Game.exe")
        return cid, json.loads(files["trainer.json"]), files

    def test_patch(self):
        cid, trainer, _ = self.build()
        self.assertEqual(cid, "infinite_ammo")
        self.assertEqual(trainer["game"]["steamAppId"], 42)
        self.assertEqual(trainer["cheats"][0]["action"]["expected"], "89 43 20")

    def test_script_files_match_their_references(self):
        _, trainer, files = self.build(
            kind="value", find="script", valueType="int32", lua="return 1",
            bootstrap="[ENABLE]", setup="x = 1")
        cheat = trainer["cheats"][0]
        self.assertIn(cheat["action"]["resolver"]["file"], files)
        self.assertIn(trainer["scripts"]["setup"][0], files)
        self.assertIn(trainer["scripts"]["bootstrap"][0]["file"], files)
        self.assertEqual(cheat["requires"], [trainer["scripts"]["bootstrap"][0]["id"]])

    def test_pointer_offsets(self):
        _, trainer, _ = self.build(
            kind="value", find="pointer", valueType="int32", offset="0x10", offsets="0x20, 0x8")
        self.assertEqual(trainer["cheats"][0]["action"]["resolver"]["offsets"], ["0x20", "0x8"])

    def test_bad_input_is_explained(self):
        for changes in (
            {"name": ""}, {"name": "!!!"}, {"kind": "x"}, {"find": "x"}, {"module": ""},
            {"expected": "8"}, {"enabled": "zz"}, {"offset": "1AB0"}, {"offset": "-4"},
            {"kind": "freeze", "valueType": "int32", "value": "abc"},
            {"kind": "freeze", "valueType": "int32", "value": "nan"},
        ):
            with self.subTest(changes), self.assertRaises(payload.DraftError):
                self.build(**changes)

    def test_save_keeps_other_cheats_and_asks_before_replacing(self):
        with tempfile.TemporaryDirectory() as root:
            def save(overwrite=False, **changes):
                return payload.save(self.build(**changes)[2], 42, root, overwrite)

            package = save(bootstrap="[ENABLE]")
            save(name="Second")
            with self.assertRaises(payload.WouldOverwrite):
                save(enabled="91 91 91")
            save(enabled="91 91 91", overwrite=True)
            with open(os.path.join(package, "trainer.json"), encoding="utf-8") as f:
                trainer = json.load(f)
            self.assertEqual([c["id"] for c in trainer["cheats"]], ["infinite_ammo", "second"])
            self.assertEqual(trainer["cheats"][0]["action"]["enabled"], "91 91 91")
            self.assertEqual(len(trainer["scripts"]["bootstrap"]), 1)

    def test_save_does_not_replace_an_unrelated_script(self):
        with tempfile.TemporaryDirectory() as root:
            script = os.path.join(root, "42", "scripts", "infinite_ammo.asm")
            os.makedirs(os.path.dirname(script))
            with open(script, "w") as f:
                f.write("mine")
            _, _, files = self.build(kind="asm", asm="[ENABLE]")
            with self.assertRaises(payload.WouldOverwrite):
                payload.save(files, 42, root)
            with open(script) as f:
                self.assertEqual(f.read(), "mine")

    def test_readable(self):
        self.assertEqual(
            readable({"address": 255, "bytes": [1, 255], "count": 2, "addresses": [16]}),
            {"address": "0xff", "bytes": "01 FF", "count": 2, "addresses": ["0x10"]})

    def test_host_cannot_be_an_ssh_option(self):
        with self.assertRaises(LinkError):
            ssh_command("-oProxyCommand=x")


class LibraryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = folder.name
        self.library = scripts.Library(os.path.join(folder.name, "lib"))

    def test_names_stay_inside_the_folder(self):
        for name in ("../a.asm", "/a.asm", "a/../../b.asm", "C:/a.asm", "a\\b.asm", "nul.asm",
                     "a.txt", ".asm", "", None, "a//b.asm", ".git/a.lua"):
            with self.subTest(name), self.assertRaises(payload.DraftError):
                self.library.write(name, "x")

    def test_write_detects_changes_made_elsewhere(self):
        first = self.library.write("common/a.asm", "one")
        with self.assertRaises(payload.DraftError):
            self.library.write("common/a.asm", "new file")
        self.library.write("common/a.asm", "longer", first["version"])
        with self.assertRaises(payload.WouldOverwrite):
            self.library.write("common/a.asm", "mine", first["version"])
        self.assertEqual(self.library.read("common/a.asm")["text"], "longer")
        self.library.write("common/a.asm", "mine", first["version"], force=True)
        self.assertEqual([s["name"] for s in self.library.list()], ["common/a.asm"])

    def test_rename_and_delete(self):
        self.library.write("a.asm", "a")
        self.library.write("b.asm", "b")
        for to in ("b.asm", "a.lua"):
            with self.assertRaises(payload.DraftError):
                self.library.rename("a.asm", to)
        self.library.rename("a.asm", "sub/c.asm")
        self.library.delete("b.asm")
        self.assertEqual([s["name"] for s in self.library.list()], ["sub/c.asm"])

    def test_linked_scripts_are_shared_between_cheats(self):
        for name, text in (("hooks/player.asm", "{$include ../lib/tools.asm}\n[ENABLE]"), ("lib/tools.asm", "// t"),
                           ("hooks/world.asm", "[ENABLE]"), ("find.lua", "return 1"), ("util.lua", "x = 1")):
            self.library.write(name, text)
        draft = {"kind": "value", "find": "script", "valueType": "int32", "luaFile": "find.lua",
                 "requires": ["hooks/player.asm", "hooks/world.asm"], "setupFiles": ["util.lua"]}
        for name in ("Health", "Ammo"):
            _, files = payload.build(self.library.resolve(dict(draft, name=name)), 42, "Game.exe")
            package = payload.save(files, 42, self.root)
        with open(os.path.join(package, "trainer.json"), encoding="utf-8") as f:
            trainer = json.load(f)
        self.assertEqual(trainer["scripts"], {"setup": ["scripts/util.lua"], "bootstrap": [
            {"id": "hooks_player", "file": "scripts/hooks/player.asm"},
            {"id": "hooks_world", "file": "scripts/hooks/world.asm"}]})
        self.assertEqual([c["requires"] for c in trainer["cheats"]], [["hooks_player", "hooks_world"]] * 2)
        self.assertTrue(os.path.exists(os.path.join(package, "scripts", "lib", "tools.asm")))

    def test_a_missing_or_wrong_script_is_explained(self):
        for changes in ({"asmFile": "gone.asm"}, {"asmFile": "a.lua"}, {"requires": ["gone.asm"]}, {}):
            self.library.write("a.lua", "x", force=True)
            with self.subTest(changes), self.assertRaises(payload.DraftError):
                payload.build(self.library.resolve(dict({"name": "A", "kind": "asm"}, **changes)), 42, "G")


class PointerHookTests(unittest.TestCase):
    def test_bad_input_is_explained(self):
        for changes in (
            {"module": ""}, {"module": "a,b"}, {"pattern": "83 4"}, {"original": "83 43 1C 00"},
            {"original": "E8 00 00 00 00"}, {"original": "74 05 8B 43 1C"}, {"register": "rsp"},
            {"original": "90 43 1C 00 8B 43 1C"}, {"symbol": "a b"}, {"field": "1C"},
        ):
            with self.subTest(changes), self.assertRaises(payload.DraftError):
                payload.pointer_hook(dict(POINTER, **changes))

    def test_line_numbers_match_the_editor(self):
        _, files = payload.build(
            {"name": "A", "kind": "asm", "asm": "\r\n\r\n[ENABLE]\r\n"}, 42, "Game.exe")
        self.assertEqual(files["scripts/a.asm"], "\n\n[ENABLE]\n")


class ServerTests(unittest.TestCase):
    def test_requires_the_token_and_a_local_host_name(self):
        server = serve(None, "secret", 0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % server.server_address[1]
        for path in ("/", "/app.css", "/app.js", "/cheats.js", "/editor.js"):
            with urllib.request.urlopen(base + path, timeout=5) as page:
                self.assertEqual(page.status, 200)
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(base + "/session.py", timeout=5)
        caught.exception.close()
        url = base + "/api/status"
        for headers in ({}, {"X-Token": "wrong"}, {"X-Token": "secret", "Host": "evil.example"}):
            with self.subTest(headers), self.assertRaises(urllib.error.HTTPError) as caught:
                urllib.request.urlopen(urllib.request.Request(url, b"{}", headers), timeout=5)
            self.assertEqual(caught.exception.code, 403)
            caught.exception.close()


class AgentCommandTests(unittest.TestCase):
    def test_reports_when_the_tool_is_not_running(self):
        with tempfile.TemporaryDirectory() as home, use_home(home):
            code, result = call("status")
        self.assertEqual((code, result["code"]), (1, "USAGE"))
        self.assertIn("not running", result["message"])

    def test_script_fields_can_name_files(self):
        with tempfile.TemporaryDirectory() as folder:
            for name, text in (("a.asm", "[ENABLE]"), ("c.json", '{"asm": "@a.asm", "name": "@x"}')):
                with open(os.path.join(folder, name), "w") as f:
                    f.write(text)
            draft = client.read_draft(os.path.join(folder, "c.json"))
        self.assertEqual(draft, {"asm": "[ENABLE]", "name": "@x"})

    def test_an_older_tool_does_not_remove_a_newer_session(self):
        with tempfile.TemporaryDirectory() as home, use_home(home):
            client.publish("http://127.0.0.1:1", "new")
            client.withdraw("old")
            self.assertTrue(os.path.exists(client.session_file()))
            client.withdraw("new")
            self.assertFalse(os.path.exists(client.session_file()))


@unittest.skipUnless(sys.platform == "linux", "needs abstract sockets")
class NoticeTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_plugin_receives_and_shortens_messages(self):
        got = asyncio.Queue()
        transport = await notices.listen(got.put_nowait)
        self.addCleanup(transport.close)
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            for text in ("Ammo\n on", " ", "x" * 500):
                s.sendto(text.encode(), notices.ADDRESS)
        self.assertEqual(await asyncio.wait_for(got.get(), 5), "Ammo on")
        self.assertEqual(len(await asyncio.wait_for(got.get(), 5)), notices.MAX_LENGTH)


# An engine that sends a response of any size, and takes a while to clean up.
RELAY_ENGINE = """#!/usr/bin/env python3
import json, sys, time
for line in sys.stdin:
    request = json.loads(line)
    data = "x" * request.get("size", 0)
    print(json.dumps({"id": request["id"], "ok": True, "data": data}), flush=True)
    if request["command"] == "shutdown":
        break
time.sleep(0.5)
open(sys.argv[0] + ".cleaned", "w").close()
"""


@unittest.skipIf(os.name == "nt", "needs an executable script")
class RelayEngineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder)
        self.path = os.path.join(folder, "engine")
        with open(self.path, "w") as f:
            f.write(RELAY_ENGINE)
        os.chmod(self.path, 0o755)
        self.patch(unittest.mock.patch.dict(os.environ, DECKFORGE_ENGINE_PATH=self.path))
        self.engine = relay_engine.Engine(logger=lambda text: None)
        self.addAsyncCleanup(self.engine.stop)

    def patch(self, patcher):
        patcher.start()
        self.addCleanup(patcher.stop)

    def set(self, name, value):
        self.patch(unittest.mock.patch.object(relay_engine, name, value))

    async def test_stop_lets_the_engine_restore_the_game(self):
        await self.engine.request("ping")
        await self.engine.stop()
        self.assertTrue(os.path.exists(self.path + ".cleaned"))

    async def test_stop_does_not_wait_forever(self):
        self.set("STOP_TIMEOUT", 0.1)
        await self.engine.request("ping")
        proc = self.engine._proc
        await self.engine.stop()
        self.assertNotEqual(await asyncio.wait_for(proc.wait(), 5), 0)
        self.assertFalse(os.path.exists(self.path + ".cleaned"))

    async def test_a_large_response_arrives(self):
        self.set("DEFAULT_TIMEOUT", 5)
        reply = await self.engine.request("big", size=1_000_000)
        self.assertEqual(len(reply.get("data", "")), 1_000_000)

    async def test_requests_still_work_after_a_response_that_is_too_large(self):
        self.set("DEFAULT_TIMEOUT", 1)
        self.set("MAX_LINE", 1000)
        self.assertFalse((await self.engine.request("big", size=1_000_000))["ok"])
        self.assertTrue((await self.engine.request("ping"))["ok"])


def use_home(folder):
    return unittest.mock.patch.object(
        client, "session_file", lambda: os.path.join(folder, "session.json"))


def call(*args):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = client.main(list(args))
    return code, json.loads(out.getvalue())


GAME = r"""
#include <stdio.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <sys/prctl.h>
#include <unistd.h>
volatile int health = 100;
volatile int ammo = 1000;
__attribute__((noinline)) void shoot(void) {
  __asm__ volatile(".byte 0x0F,0x1F,0x44,0x00,0x5A\n  lock decl %0\n .byte 0x0F,0x1F,0x44,0x00,0x5B" : "+m"(ammo));
}
__attribute__((noinline)) void hurt(char *object) {
  /* add dword [rbx+1C],0 and mov eax,[rbx+1C], as a hookable access. */
  __asm__ volatile(".byte 0x0F,0x1F,0x44,0x00,0x5C, 0x83,0x43,0x1C,0x00, 0x8B,0x43,0x1C, 0x0F,0x1F,0x44,0x00,0x5D"
                   : : "b"(object) : "eax", "memory");
}
int main(int argc, char **argv) {
  char *object = calloc(1, 64);
  *(int *)(object + 0x1C) = 31337;
  prctl(PR_SET_PTRACER, PR_SET_PTRACER_ANY, 0, 0, 0);
  /* Game detection ignores processes with few memory regions. */
  for (int i = 0; i < (argc > 1 ? 400 : 80); i++) mmap(0, 4096, i % 2 ? PROT_READ : PROT_NONE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
  printf("%p\n", (void *)&health);
  fflush(stdout);
  for (;;) { usleep(1000); shoot(); hurt(object); }
}
"""
# The marker before "lock decl [rip+x]" (7 bytes), which is the code to change.
SHOOT = "0F 1F 44 00 5A F0 FF 0D ?? ?? ?? ?? 0F 1F 44 00 5B"
HOOK = """[ENABLE]
aobscanmodule(shoot,fakegame.exe,F0 FF 0D ?? ?? ?? ?? 0F 1F 44 00 5B)
alloc(newmem,$100,shoot)
label(back)
registersymbol(shoot)
newmem:
  jmp back
shoot:
  jmp newmem
  nop
  nop
back:
[DISABLE]
%s
"""


def has_user_systemd():
    if sys.platform != "linux" or not shutil.which("systemd-run"):
        return False
    return subprocess.run(["systemd-run", "--user", "--scope", "--quiet", "true"],
                          stdin=subprocess.DEVNULL, capture_output=True).returncode == 0


# An engine with one cheat on, which takes a while to clean up.
SLOW_ENGINE = """#!/usr/bin/env python3
import json, os, sys, time
trainers = os.environ["DECKFORGE_TRAINER_DIR"]
def log(text):
    with open(os.environ["SLOW_ENGINE_LOG"], "a") as f:
        f.write(text + "\\n")
log(trainers)
for line in sys.stdin:
    request = json.loads(line)
    command = request["command"]
    data = None
    if command == "get_status":
        data = {"game": {"appId": 42}}
    elif command == "get_trainer":
        data = {"cheats": [{"id": "ammo", "name": "Ammo", "enabled": True}]}
    elif command in ("disable_cheat", "reload_trainer"):
        time.sleep(0.5)
        log(command)
    print(json.dumps({"id": request["id"], "ok": True, "data": data}), flush=True)
    if command == "shutdown":
        break
"""


@unittest.skipUnless(has_user_systemd(), "needs a systemd user manager")
class SessionEndTests(unittest.TestCase):
    def test_cleanup_finishes_when_the_ssh_session_is_ended(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder)
        engine, log = os.path.join(folder, "engine"), os.path.join(folder, "log")
        with open(engine, "w") as f:
            f.write(SLOW_ENGINE)
        os.chmod(engine, 0o755)
        # SteamOS gives each SSH session a scope, and stops it on disconnect.
        session = "deckforge-test-%d.scope" % os.getpid()
        with unittest.mock.patch.dict(os.environ, SLOW_ENGINE_LOG=log):
            link = Link(["systemd-run", "--user", "--scope", "--quiet", "--unit", session,
                         *local_command()], engine)
        self.addCleanup(link._proc.stdout.close)
        self.addCleanup(link.close)
        link.request("engine", request={"command": "get_status"})

        link._proc.stdin.close()
        subprocess.run(["systemctl", "--user", "stop", session], capture_output=True)
        link._proc.wait(timeout=10)
        with open(log) as f:
            trainers, *finished = f.read().splitlines()
        self.assertEqual(finished, ["disable_cheat", "reload_trainer"])
        self.assertFalse(os.path.exists(trainers))


@unittest.skipUnless(LIVE, "needs Linux, gcc and a built engine")
class LiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        cls.addClassCleanup(shutil.rmtree, cls.dir)
        cls.binary = os.path.join(cls.dir, "fakegame.exe")
        subprocess.run(["gcc", "-O1", "-x", "c", "-", "-o", cls.binary],
                       input=GAME, text=True, check=True)

    def setUp(self):
        self.start_game()
        self.link = Link(local_command(), ENGINE)
        self.addCleanup(self.link.close)
        self.session = Session(self.link, self.dir)
        self.session.attach()

    def start_game(self, *args):
        self.game = subprocess.Popen(
            [self.binary, *args], stdout=subprocess.PIPE, text=True,
            env=dict(os.environ, SteamAppId="42"))
        self.addCleanup(self.game.stdout.close)
        self.addCleanup(self.game.wait)
        self.addCleanup(self.game.kill)
        self.health = int(self.game.stdout.readline(), 16)

    def read(self, address):
        with open("/proc/%d/mem" % self.game.pid, "rb") as f:
            f.seek(address)
            return int.from_bytes(f.read(4), "little", signed=True)

    def firing(self):
        """Ammo is the variable next to health, in either order."""
        def sample():
            return self.read(self.health - 4), self.read(self.health + 4)
        first = sample()
        time.sleep(0.15)
        return first != sample()

    def number(self, **changes):
        return dict({"name": "Health", "kind": "value", "find": "absolute",
                     "address": hex(self.health), "valueType": "int32"}, **changes)

    def asm(self, disable):
        return {"name": "Ammo", "kind": "asm", "asm": HOOK % disable}

    def patch(self):
        # The operand differs per build, so read the real bytes.
        found = self.session.raw(json.dumps({"command": "scan_string", "pattern": "\x0f\x1fD\0Z"}))
        for address in found["addresses"]:
            data = self.session.raw(json.dumps(
                {"command": "read_bytes", "address": hex(address), "size": 12}))["bytes"]
            if data[5:8] == [0xF0, 0xFF, 0x0D]:
                expected = " ".join("%02X" % b for b in data[5:])
                return {"name": "Ammo", "kind": "patch", "find": "signature", "offset": "5",
                        "module": "fakegame.exe", "pattern": SHOOT,
                        "expected": expected, "enabled": "90 " * 7}
        self.fail("the shoot function was not found")

    def test_write_a_number(self):
        result = self.session.test(self.number(), "set", "777")
        self.assertEqual(result["value"], 777)
        self.assertEqual(self.read(self.health), 777)

    def test_patch_on_off_and_changed(self):
        draft = self.patch()
        self.assertTrue(self.firing())
        self.session.test(draft, "on")
        self.assertFalse(self.firing())
        self.assertEqual(self.session.status()["on"], ["Ammo"])
        # Sending another cheat turns this one off first.
        self.session.test(self.number(), "check")
        self.assertTrue(self.firing())
        self.session.test(draft, "on")
        self.session.off()
        self.assertTrue(self.firing())

    def test_the_deck_is_notified(self):
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as plugin:
            plugin.bind(notices.ADDRESS)
            plugin.settimeout(5)

            def notice():
                return plugin.recv(4096).decode()

            self.session.test(self.number(), "check")  # Not announced.
            self.session.test(self.number(), "set", "777")
            self.assertEqual(notice(), "Health set to 777")
            with self.assertRaises(EngineFailure):
                self.session.test(self.number(kind="freeze", value="5", address="0x10"), "on")
            self.assertTrue(notice().startswith("Health failed: "))
            draft = self.patch()
            self.session.test(draft, "on")
            self.assertEqual(notice(), "Ammo on")
            self.session.off()
            self.assertEqual(notice(), "Cheats turned off")
            self.session.off()  # Nothing was on, so not announced.
            self.session.test(draft, "on")
            self.assertEqual(notice(), "Ammo on")
            self.link.close()
            self.assertEqual(notice(), "Cheats turned off")

    def test_closing_the_link_restores_the_game(self):
        self.session.test(self.patch(), "on")
        self.assertFalse(self.firing())
        self.assertEqual(self.link.close(), [])
        self.assertTrue(self.firing())

    def test_losing_the_link_restores_the_game(self):
        draft = self.patch()
        relay_code = (
            "import os, subprocess, threading\n"
            "p = subprocess.Popen(['python3', '-u', '-c', 'exec(input())'],"
            " stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True)\n"
            "def pump(a, b):\n"
            "    while True:\n"
            "        data = os.read(a, 65536)\n"
            "        if not data: os._exit(0)\n"
            "        os.write(b, data)\n"
            "threading.Thread(target=pump, args=(0, p.stdin.fileno()), daemon=True).start()\n"
            "pump(p.stdout.fileno(), 1)\n"
        )
        link = Link([sys.executable, "-c", relay_code], ENGINE)
        self.addCleanup(link.close)
        session = Session(link, self.dir)
        session.test(draft, "on")
        self.assertFalse(self.firing())
        # Both pipes break without a goodbye, as when the network drops.
        link._proc.kill()
        deadline = time.time() + 10
        while not self.firing() and time.time() < deadline:
            pass
        self.assertTrue(self.firing())

    def test_freeze(self):
        found = self.session.test(self.number(kind="freeze", value="5", interval="20"), "on")
        self.assertEqual(found["value"], 100)
        time.sleep(0.3)
        self.assertEqual(self.read(self.health), 5)

    def test_freeze_with_a_bad_address_is_reported(self):
        with self.assertRaises(EngineFailure):
            self.session.test(self.number(kind="freeze", value="5", address="0x10"), "on")
        self.assertEqual(self.session.status()["on"], [])

    def test_lua(self):
        draft = self.number(find="script", lua="return base()", setup="function base() return %d end" % self.health)
        self.assertEqual(self.session.test(draft, "check")["address"], self.health)

    def test_a_broken_cheat_can_be_fixed_and_resent(self):
        with self.assertRaises(EngineFailure) as caught:
            self.session.test(self.number(find="script", lua="return ("), "check")
        self.assertEqual(caught.exception.code, "SCRIPT_ERROR")
        self.assertEqual(self.session.test(self.number(), "check")["value"], 100)

    def test_game_restart(self):
        self.session.test(self.number(), "check")
        self.game.kill()
        self.game.wait()
        self.assertIsNone(self.session.status()["game"])
        self.start_game()
        self.assertEqual(self.session.test(self.number(), "check")["value"], 100)

    def test_find_game_moves_from_a_launcher_to_the_game(self):
        self.session.test(self.number(), "set", "1")
        self.start_game("larger")
        self.assertEqual(self.session.attach()["game"]["pid"], self.game.pid)
        self.assertEqual(self.session.test(self.number(), "check")["value"], 100)

    def test_assembly_hook(self):
        original = self.patch()["expected"]
        self.session.test(self.asm("shoot:\n  db " + original + "\nunregistersymbol(shoot)\ndealloc(newmem)"), "on")
        self.assertFalse(self.firing())
        self.session.off()
        self.assertTrue(self.firing())

    def test_a_cheat_that_cannot_turn_off_needs_force(self):
        self.session.test(self.asm("nonsense(1)"), "on")
        with self.assertRaises(EngineFailure) as caught:
            self.session.test(self.number(), "check")
        self.assertEqual(caught.exception.code, "CHEAT_STUCK")
        self.assertEqual(self.session.test(self.number(), "check", force=True)["value"], 100)

    def test_agent_commands(self):
        server = serve(self.session, "secret", 0)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        home = tempfile.mkdtemp(dir=self.dir)
        with use_home(home):
            client.publish("http://127.0.0.1:%d" % server.server_address[1], "secret")
            self.assertEqual(os.stat(client.session_file()).st_mode & 0o777, 0o600)
            cheat = os.path.join(home, "cheat.json")
            with open(cheat, "w") as f:
                json.dump(self.number(), f)
            self.assertEqual(call("set", cheat, "55")[1]["data"]["value"], 55)
            self.assertEqual(call("raw", '{"command": "scan_value", "value": 55, "width": 4}')[0], 0)

            # A finished package, with two of its cheats on together.
            package = os.path.join(home, "42")
            os.makedirs(package)
            _, files = payload.build(self.patch(), 42, "fakegame.exe")
            trainer = json.loads(files["trainer.json"])
            _, files = payload.build(self.number(kind="freeze", value="5"), 42, "fakegame.exe")
            trainer["cheats"] += json.loads(files["trainer.json"])["cheats"]
            action = {"type": "value", "valueType": "int32", "value": 9,
                      "resolver": {"type": "absolute", "address": hex(self.health)}}
            trainer["cheats"].append({"id": "nine", "name": "N", "control": "action", "action": action})
            with open(os.path.join(package, "trainer.json"), "w") as f:
                json.dump(trainer, f)
            self.assertEqual(call("on", package, "--cheat", "ammo")[0], 0)
            self.assertEqual(call("on", package, "--cheat", "health")[0], 0)
            self.assertEqual(call("status")[1]["data"]["on"], ["Ammo", "Health"])
            self.assertFalse(self.firing())
            self.assertEqual(call("off")[0], 0)
            self.assertTrue(self.firing())
            call("trigger", package, "--cheat", "nine")
            self.assertEqual(self.read(self.health), 9)
            self.assertEqual(call("on", package, "--cheat", "missing")[0], 1)
            self.assertEqual(call("on", package)[1]["code"], "USAGE")
            sent = client.send("status", {})["data"]["activity"]
            self.assertEqual((sent[0]["title"], sent[0]["source"], sent[0]["ok"]),
                             ("Write 55 to Health", "agent", True))
            self.assertEqual((sent[-1]["title"], sent[-1]["ok"]), ("Turn on missing", False))

    def test_scan_narrow_and_classify(self):
        self.session.test(self.number(), "set", "48151")
        self.session.scan("int32", "new", "48151")
        self.session.test(self.number(), "set", "62342")
        found = self.session.scan("int32", "increased")
        row = next(r for r in found["rows"] if r["address"] == self.health)
        self.assertEqual((row["value"], row["module"]), ("62342", "fakegame.exe"))
        self.session.test(self.number(
            find="module_offset", module=row["module"], offset=hex(row["module_offset"])), "set", "7")
        self.assertEqual(self.read(self.health), 7)
        self.assertEqual(
            next(r for r in self.session.scan_results("int32")["rows"] if r["address"] == self.health)["value"], "7")
        with self.assertRaises(payload.DraftError):
            self.session.scan("int32", "exact")

    def test_generated_pointer_hook(self):
        draft = self.number(find="script", **payload.pointer_hook(POINTER))
        for _ in range(100):  # Until the game runs the hooked code.
            try:
                found = self.session.test(draft, "check")
                break
            except EngineFailure as e:
                self.assertIn("Nothing captured yet", str(e))
        self.assertEqual(found["value"], 31337)
        self.assertEqual(self.session.test(draft, "set", "5")["value"], 5)
        hooked = self.session.raw('{"command": "scan_string", "pattern": "\\u000f\\u001fD\\u0000\\\\"}')["addresses"]
        self.session.test(self.number(), "check")  # Replaces the cheat, so the hook goes away.
        code = [self.session.raw(json.dumps(
            {"command": "read_bytes", "address": a + 5, "size": 7}))["bytes"] for a in hooked]
        self.assertIn(list(bytes.fromhex(POINTER["original"])), code)
        self.assertIsNone(self.game.poll())

    def test_linked_scripts(self):
        scripts_made = payload.pointer_hook(POINTER)
        library = self.session.library
        library.write("player.asm", scripts_made["bootstrap"], force=True)
        library.write("health.lua", scripts_made["lua"], force=True)
        draft = self.number(find="script", luaFile="health.lua", requires=["player.asm"])
        for _ in range(100):
            try:
                found = self.session.test(draft, "check")
                break
            except EngineFailure as e:
                self.assertIn("Nothing captured yet", str(e))
        self.assertEqual(found["value"], 31337)

    def test_process_details(self):
        details = self.session.process()
        self.assertIn("fakegame.exe", [m["name"] for m in details["modules"]])
        self.assertIn("fakegame.exe", details["command"])
        self.assertGreaterEqual(details["runningSeconds"], 0)

    def test_managed_commands_are_refused(self):
        with self.assertRaises(payload.DraftError):
            self.session.raw('{"command": "shutdown"}')

    def test_missing_engine(self):
        with self.assertRaisesRegex(LinkError, "No DeckForge engine"):
            Link(local_command(), "/nonexistent")


if __name__ == "__main__":
    unittest.main()
