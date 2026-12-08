"""Cross-platform and Windows compatibility regression tests (#1)."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch as mock_patch

from factory import state
from support import Fixture, ROOT, find_bash


class WindowsCompatTests(Fixture):
    def test_all_bin_wrappers_work_through_bash_with_inherited_pythonpath(self):
        bash = find_bash()
        wrappers = sorted(p for p in (ROOT / "bin").iterdir() if p.is_file())
        self.assertGreaterEqual(len(wrappers), 4)
        env = {
            **os.environ,
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": str(self.root / "existing-pythonpath"),
        }
        for wrapper in wrappers:
            with self.subTest(wrapper=wrapper.name):
                result = subprocess.run(
                    [bash, str(wrapper), "--help"],
                    cwd=self.root,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=20,
                    env=env,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_non_ascii_state_and_subprocess_round_trip_with_pythonutf8_zero(self):
        script = """
import json, pathlib, subprocess, sys
from factory import state

state_dir = pathlib.Path(sys.argv[1])
samples = ["한글 메모", "café ☕ 😀"]
for idx, note in enumerate(samples):
    key = f"PROJ-{idx + 1}"
    state.patch(state_dir, "queue.json", [key], {"stage": "queued", "note": note})
    loaded = state.read_object(state_dir / "queue.json")
    assert loaded[key]["note"] == note, (loaded[key]["note"], note)

child = subprocess.run(
    [sys.executable, "-c", "import sys; sys.stdout.buffer.write('한글 café ☕ 😀'.encode('utf-8'))"],
    capture_output=True,
    text=True,
    encoding="utf-8",
    check=True,
)
assert child.stdout == "한글 café ☕ 😀", repr(child.stdout)
print("ok")
"""
        env = {**os.environ, "PYTHONUTF8": "0", "PYTHONPATH": str(ROOT)}
        result = subprocess.run(
            [sys.executable, "-c", script, str(self.state)],
            cwd=self.root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
            env=env,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.strip(), "ok")

    def test_write_text_and_read_object_retry_transient_permission_error(self):
        target = self.state / "queue.json"
        real_replace = os.replace
        replace_attempts = {"n": 0}

        def flaky_replace(src, dst):
            replace_attempts["n"] += 1
            if replace_attempts["n"] < 3:
                raise PermissionError(13, "Access is denied")
            return real_replace(src, dst)

        with mock_patch("factory.state.os.replace", side_effect=flaky_replace):
            state.write_json(target, {"PROJ-1": {"note": "한글"}})
        self.assertEqual(replace_attempts["n"], 3)

        real_read_text = Path.read_text
        read_attempts = {"n": 0}

        def flaky_read(path_self, *args, **kwargs):
            if path_self == target:
                read_attempts["n"] += 1
                if read_attempts["n"] < 3:
                    raise PermissionError(13, "Access is denied")
            return real_read_text(path_self, *args, **kwargs)

        with mock_patch.object(Path, "read_text", flaky_read):
            loaded = state.read_object(target)
        self.assertEqual(read_attempts["n"], 3)
        self.assertEqual(loaded, {"PROJ-1": {"note": "한글"}})

        with self.assertRaises(PermissionError):
            state._retry_permission(lambda: (_ for _ in ()).throw(PermissionError(13, "locked")),
                                    timeout=0.02, initial_delay=0.005, max_delay=0.01)

    def test_concurrent_patch_while_readers_open_state_file(self):
        state.patch(self.state, "queue.json", ["PROJ-1"], {"stage": "queued", "n": 0})
        reader_code = """
import pathlib, sys, time
from factory.state import read_object
target = pathlib.Path(sys.argv[1])
end = time.monotonic() + 1.5
reads = 0
while time.monotonic() < end:
    obj = read_object(target)
    assert "PROJ-1" in obj
    reads += 1
print(reads)
"""
        writer_code = """
import pathlib, sys, time
from factory.state import patch
state_dir = pathlib.Path(sys.argv[1])
end = time.monotonic() + 1.5
writes = 0
while time.monotonic() < end:
    patch(state_dir, "queue.json", ["PROJ-1"], {"n": writes})
    writes += 1
print(writes)
"""
        env = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
        readers = [
            subprocess.Popen(
                [sys.executable, "-c", reader_code, str(self.state / "queue.json")],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", env=env,
            )
            for _ in range(2)
        ]
        writer = subprocess.Popen(
            [sys.executable, "-c", writer_code, str(self.state)],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", env=env,
        )
        for proc in [*readers, writer]:
            out, err = proc.communicate(timeout=20)
            self.assertEqual(proc.returncode, 0, f"stdout={out}\nstderr={err}")
            self.assertGreater(int(out.strip()), 0)

    def test_patch_refuses_non_bare_filenames_in_api_and_cli(self):
        self.save_config()
        bad_names = [
            ".factory/queue.json",
            "sub/queue.json",
            r"sub\queue.json",
            "../queue.json",
            ".",
            "..",
            "",
        ]
        for bad in bad_names:
            with self.subTest(api=bad):
                with self.assertRaisesRegex(ValueError, "bare file name"):
                    state.patch(self.state, bad, ["PROJ-1"], {"stage": "queued"})
        env = {**os.environ, "PYTHONPATH": str(ROOT), "PYTHONDONTWRITEBYTECODE": "1"}
        result = subprocess.run(
            [sys.executable, "-m", "factory.state", "--config", str(self.config),
             "patch", ".factory/queue.json", "--path", '["PROJ-1"]', "--json", '{"stage":"queued"}'],
            cwd=self.root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
            env=env,
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertFalse((self.state / ".factory").exists())
        self.assertEqual(list(self.state.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
