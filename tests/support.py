"""Local fixtures; commands and launcher outputs never contact external systems."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from factory.config import Config

ROOT = Path(__file__).resolve().parents[1]


def find_bash():
    """Return a bash executable that can see native paths (preferring Git Bash over WSL on Windows)."""
    if sys.platform != "win32":
        return shutil.which("bash") or "/bin/bash"
    candidates = [
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git/usr/bin/bash.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Git/bin/bash.exe",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Git/usr/bin/bash.exe",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    found = shutil.which("bash")
    if found and Path(found).resolve().parent.name.lower() != "system32":
        return found
    raise FileNotFoundError("Git Bash not found on Windows")


def bin_command(binary, *args):
    script = str(ROOT / "bin" / binary)
    if sys.platform == "win32":
        return [find_bash(), script, *args]
    return [script, *args]
# A to-do decision surface must never write the real ~/.sdlc/todo.md from a test.
os.environ["SDLC_TODO"] = str(Path(tempfile.gettempdir()) / "factory-tests-no-real-todo" / "todo.md")
# The board feed is published only when configured; a developer's exported path must not receive test snapshots.
os.environ.pop("SDLC_TODO_FEED", None)
# The judge never calls a real model from a test; tests/test_judge.py clears this per test.
os.environ["FACTORY_JUDGE_MODE"] = "off"


def event(identity="1", **changes):
    return {"key": "PROJ-123", "id": identity, "author": "reporter", "text": "Please investigate",
            "mentions_me": True, "assigned_to_me": True, "answered_by_me_after": False, **changes}


class Fixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="factory fixture ")
        def _cleanup():
            deadline = time.monotonic() + 2.0
            while True:
                try:
                    temporary.cleanup()
                    return
                except PermissionError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)
        self.addCleanup(_cleanup)
        self.root = Path(temporary.name).resolve()
        self.state = self.root / "state"
        self.state.mkdir()
        self.stub = self.root / "stub.py"
        self.stub.write_text('''import json, pathlib, sys
root = pathlib.Path(__file__).parent
kind = sys.argv[1]
with (root / "calls.jsonl").open("a", encoding="utf-8") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
settings = json.loads((root / "responses.json").read_text(encoding="utf-8"))
value = settings.get(kind, {})
print(value.get("stdout", ""))
print(value.get("stderr", ""), file=sys.stderr, end="")
sys.exit(value.get("code", 0))
''', encoding="utf-8")
        self.responses = {"scan": {"stdout": json.dumps({"events": [], "errors": []})},
                          "launch": {"stdout": "run-123"}}
        self.save_responses()
        role = {"provider": "provider-one", "model": "model-small", "thinking": "low", "mode": "read-only"}
        self.data = {"project_root": str(self.root), "state_dir": "state", "duplicate_window_seconds": 1500,
                     "lock_stale_seconds": 10800, "key_pattern": r"[A-Z]+-\d+",
                     "intake": {"scan_cmd": [sys.executable, str(self.stub), "scan"]},
                     "launcher": {"command": [sys.executable, str(self.stub), "launch", "--provider", "{provider}",
                                                "--model", "{model}", "--thinking", "{thinking}", "--mode", "{mode}", "--cwd", "{cwd}"]},
                     "roles": {"waker": role.copy(), "orchestrator": {**role, "model": "model-large", "thinking": "high"},
                               "workers": {"builder": role.copy(), "reviewer": {**role, "model": "model-review"}}},
                     "triage": {"mode": "shadow", "confidence_threshold": 0.9}}
        self.config = self.root / "factory.toml"
        self.cfg = Config(self.data, self.config)

    def save_responses(self):
        (self.root / "responses.json").write_text(json.dumps(self.responses), encoding="utf-8")

    def scan(self, events=None, errors=None, **response):
        self.responses["scan"] = {"stdout": json.dumps({"events": events or [], "errors": errors or []}), **response}
        self.save_responses()

    def write(self, name, value):
        path = self.state / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")
        return path

    def read(self, name):
        return json.loads((self.state / name).read_text(encoding="utf-8"))

    def calls(self):
        path = self.root / "calls.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def save_config(self):
        lines = []
        def table(value, prefix=""):
            scalars = {k: v for k, v in value.items() if not isinstance(v, dict)}
            if prefix:
                lines.append("[" + prefix + "]")
            for key, item in scalars.items():
                lines.append(key + " = " + json.dumps(item))
            for key, item in value.items():
                if isinstance(item, dict):
                    table(item, prefix + "." + key if prefix else key)
        table(self.data)
        self.config.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def cli(self, binary, *args):
        self.save_config()
        return subprocess.run(bin_command(binary, "--config", str(self.config), *args),
                              capture_output=True, text=True, encoding="utf-8", timeout=20, cwd=self.root,
                              env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"})
