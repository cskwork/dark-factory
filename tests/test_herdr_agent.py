import io
import json
import os
import stat
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from factory import herdr_agent


class HerdrAgentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.home = self.root / "agents"
        self.home.mkdir()
        self.orig_home = herdr_agent.HOME
        herdr_agent.HOME = self.home

    def tearDown(self):
        herdr_agent.HOME = self.orig_home
        self.tmp.cleanup()

    def _seed(self, identity, status="closed", labels=None, archived=False, pending=None, usage=None):
        path = self.home / identity
        path.mkdir()
        herdr_agent.atomic_json(path / "spec.json", {
            "id": identity,
            "provider": "claude",
            "model": "claude-opus-5-5",
            "thinking": "high",
            "mode": "default",
            "cwd": str(self.root),
            "title": "Test worker",
            "env": {},
            "labels": labels or {"factory": "demo", "role": "worker"},
            "schema": None,
            "createdAt": "2026-12-14T00:00:00+00:00",
        })
        state = {"status": status, "at": time.time()}
        if pending is not None:
            state["pendingTasks"] = pending
        if usage is not None:
            state["usage"] = usage
        herdr_agent.atomic_json(path / "state.json", state)
        if archived:
            (path / "archived").write_text("2026-12-14T01:00:00+00:00\n", encoding="utf-8")
        return path

    def test_find_hc_prefers_env_override(self):
        with patch.dict(os.environ, {"HERDR_HC": "/custom/bin/hc"}, clear=False):
            self.assertEqual(herdr_agent.find_hc(), "/custom/bin/hc")

    def test_atomic_json_and_single_winner_claim(self):
        target = self.root / "state.json"
        herdr_agent.atomic_json(target, {"status": "idle", "ok": True})
        self.assertEqual(herdr_agent.read_json(target), {"status": "idle", "ok": True})
        self.assertEqual(list(self.root.glob(".state.json.*")), [])
        run_dir = self.root / "race"
        run_dir.mkdir()
        self.assertTrue(herdr_agent.claim(run_dir, "runner"))
        self.assertFalse(herdr_agent.claim(run_dir, "cancelled"))

    def test_rows_inspect_and_pending_tasks_working(self):
        id1 = "11111111-1111-4111-8111-111111111111"
        id2 = "22222222-2222-4222-8222-222222222222"
        p1 = self._seed(id1, status="closed", labels={"factory": "demo", "key": "T-1"},
                        usage={"inputTokens": 100, "outputTokens": 20, "cachedTokens": 50, "costUsd": 0.12})
        self._seed(id2, status="closed", labels={"factory": "demo", "key": "T-2"}, archived=True)
        visible = herdr_agent.rows([("factory", "demo")], archived=False)
        self.assertEqual([r["id"] for r in visible], [id1])
        all_rows = herdr_agent.rows([("factory", "demo")], archived=True)
        self.assertEqual({r["id"] for r in all_rows}, {id1, id2})
        info = herdr_agent.inspect(p1)
        self.assertEqual(info["Id"], id1)
        self.assertEqual(info["Status"], "closed")
        self.assertFalse(info["Archived"])
        self.assertEqual(info["LastUsage"]["CostUsd"], 0.12)
        self.assertEqual(info["LastUsage"]["InputTokens"], 100)
        # Idle with pendingTasks keeps working() True while process is alive
        p3 = self._seed("33333333-3333-4333-8333-333333333333", status="idle", pending=1)
        with patch.object(herdr_agent, "alive", return_value=True):
            self.assertTrue(herdr_agent.working(p3))
        herdr_agent.atomic_json(p3 / "state.json", {"status": "idle", "at": time.time(), "pendingTasks": 0})
        with patch.object(herdr_agent, "alive", return_value=True):
            self.assertFalse(herdr_agent.working(p3))

    def test_run_no_wait_and_archive_via_fake_hc(self):
        fake_hc = self.root / "fake-hc.py"
        fake_hc.write_text(
            "#!/usr/bin/env python3\n"
            "import json, pathlib, sys, time\n"
            "argv = sys.argv[1:]\n"
            "sep = argv.index('--')\n"
            "inner = argv[sep+1:]\n"
            "home = pathlib.Path(inner[inner.index('--home')+1])\n"
            "ident = inner[-1]\n"
            "(home / ident / 'state.json').write_text(json.dumps({'status': 'closed', 'at': time.time()}))\n"
            "print(json.dumps({'terminal': 't99'}))\n",
            encoding="utf-8",
        )
        fake_hc.chmod(stat.S_IRWXU)
        if os.name == "nt":  # Windows cannot execute a .py file directly.
            script, fake_hc = fake_hc, self.root / "fake-hc.cmd"
            fake_hc.write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="utf-8")
        out = io.StringIO()
        with patch.dict(os.environ, {"HERDR_HC": str(fake_hc)}, clear=False), redirect_stdout(out):
            rc = herdr_agent.main([
                "run", "--no-wait",
                "--provider", "claude",
                "--model", "claude-opus-5-5",
                "--cwd", str(self.root),
                "--label", "factory=test",
                "hello",
            ])
        self.assertEqual(rc, 0)
        ident = out.getvalue().strip()
        self.assertTrue(herdr_agent.IDENTITY.fullmatch(ident))
        arch_out = io.StringIO()
        with redirect_stdout(arch_out):
            rc2 = herdr_agent.main(["agent", "archive", ident, "--json"])
        self.assertEqual(rc2, 0)
        self.assertTrue((self.home / ident / "archived").exists())


if __name__ == "__main__":
    unittest.main()
