"""The script folder: plain .asm and .lua files that several cheats can link to."""

import os
import re

from payload import DraftError, WouldOverwrite

MAX_SIZE = 1024 * 1024
MAX_FILES = 1000
# Names Windows treats as devices, whatever their extension.
DEVICES = {"con", "prn", "aux", "nul", *(f"{d}{n}" for d in ("com", "lpt") for n in range(10))}
INCLUDE = re.compile(r"^\s*\{\$include\s+(.+?)\s*\}", re.IGNORECASE | re.MULTILINE)


def check_name(name):
    parts = name.split("/") if isinstance(name, str) else []
    fine = parts and all(
        re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*", p) and p.split(".")[0].lower() not in DEVICES
        for p in parts)
    if not fine or not name.endswith((".asm", ".lua")):
        raise DraftError(
            f"'{name}' is not a usable script name. Use letters, digits, - and _, ending in .asm or .lua.")
    return name


class Library:
    def __init__(self, root):
        self.root = os.path.abspath(root)

    def _path(self, name):
        path = os.path.join(self.root, *check_name(name).split("/"))
        if os.path.commonpath([os.path.realpath(self.root), os.path.realpath(path)]) != os.path.realpath(self.root):
            raise DraftError(f"'{name}' is a link to a file outside the script folder.")
        return path

    def _version(self, path):
        info = os.stat(path)
        return f"{info.st_mtime_ns}-{info.st_size}"

    def list(self):
        found = []
        for folder, folders, names in os.walk(self.root):
            folders[:] = [f for f in folders if not f.startswith(".")]
            for file in names:
                path = os.path.join(folder, file)
                name = os.path.relpath(path, self.root).replace(os.sep, "/")
                try:
                    check_name(name)
                    found.append({"name": name, "version": self._version(path)})
                except (DraftError, OSError):
                    continue
        return sorted(found, key=lambda s: ("/" in s["name"], s["name"].lower()))[:MAX_FILES]

    def read(self, name):
        path = self._path(name)
        try:
            if os.path.getsize(path) > MAX_SIZE:
                raise DraftError(f"{name} is too large to be a script.")
            version = self._version(path)
            with open(path, encoding="utf-8-sig") as f:
                return {"name": name, "text": f.read(), "version": version}
        except FileNotFoundError:
            raise DraftError(f"The script {name} does not exist. Choose another one.") from None
        except UnicodeDecodeError:
            raise DraftError(f"{name} is not a UTF-8 text file.") from None

    def write(self, name, text, version=None, force=False):
        """Save a script. version is what the editor opened, or None for a new file."""
        path = self._path(name)
        if not isinstance(text, str) or len(text) > MAX_SIZE:
            raise DraftError("The script is too large.")
        if os.path.exists(path) and not force:
            if version is None:
                raise DraftError(f"{name} already exists. Choose another name.")
            if version != self._version(path):
                raise WouldOverwrite(f"{name} was changed outside the Workbench since you opened it.")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(path + ".tmp", path)
        return {"name": name, "version": self._version(path)}

    def rename(self, name, to):
        source, target = self._path(name), self._path(to)
        if os.path.splitext(name)[1] != os.path.splitext(to)[1]:
            raise DraftError("Keep the same ending, .asm or .lua.")
        if os.path.exists(target) and not os.path.samefile(source, target):
            raise DraftError(f"{to} already exists. Choose another name.")
        if not os.path.exists(source):
            raise DraftError(f"The script {name} does not exist.")
        os.makedirs(os.path.dirname(target), exist_ok=True)
        os.replace(source, target)
        return {"name": to, "version": self._version(target)}

    def delete(self, name):
        path = self._path(name)
        if os.path.exists(path):
            os.remove(path)
        return {"deleted": name}

    def resolve(self, draft):
        """Return the draft with the text of every script it links to in "linked"."""
        names = [draft.get("asmFile") if draft.get("kind") == "asm" else None,
                 draft.get("luaFile") if draft.get("kind") != "asm" and draft.get("find") == "script" else None,
                 *(draft.get("requires") or []), *(draft.get("setupFiles") or [])]
        linked = {}
        waiting = [n for n in names if n]
        while waiting:
            name = waiting.pop()
            if name in linked:
                continue
            linked[name] = self.read(name)["text"]
            if name.endswith(".asm"):
                folder = name.rpartition("/")[0]
                for included in INCLUDE.findall(linked[name]):
                    path = os.path.normpath(os.path.join(folder, included)).replace(os.sep, "/")
                    waiting.append(path)
        return dict(draft, linked=linked)
