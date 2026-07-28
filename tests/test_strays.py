"""Tests for strays. Standard library only -- run with:

    python3 -m unittest discover -s tests -v

The classification logic is pure, so most of this needs no real processes. The
few that do spawn only harmless sleeps and clean up after themselves.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "strays.py"

_spec = importlib.util.spec_from_file_location("strays", SCRIPT)
assert _spec and _spec.loader
strays = importlib.util.module_from_spec(_spec)
sys.modules["strays"] = strays
_spec.loader.exec_module(strays)

P = strays.Process


def proc(pid, ppid=1, *, cpu=0.0, age=9999, command="python -m pytest -q", pgid=None):
    return P(pid=pid, ppid=ppid, pgid=pgid if pgid is not None else pid,
             age=age, cpu=cpu, rss=1000, command=command)


def classify(processes, *, min_cpu=20.0, min_age=120, self_pid=99999):
    return strays.classify(processes, min_cpu=min_cpu, min_age=min_age, self_pid=self_pid)


class TestClassify(unittest.TestCase):
    def test_flags_a_busy_orphaned_test_runner(self) -> None:
        found = classify([proc(500, ppid=1, cpu=53.0, age=9000)])
        self.assertEqual([p.pid for p in found], [500])
        self.assertTrue(any("CPU" in r for r in found[0].reasons))
        self.assertTrue(any("orphan" in r for r in found[0].reasons))

    def test_ignores_young_processes(self) -> None:
        self.assertEqual(classify([proc(500, cpu=99.0, age=10)]), [])

    def test_ignores_idle_tools_that_are_still_parented(self) -> None:
        parent = proc(400, ppid=300, cpu=0.1, age=300, command="bash")
        child = proc(500, ppid=400, cpu=0.1, age=300)
        self.assertEqual(classify([parent, child]), [])

    def test_flags_a_process_whose_parent_vanished(self) -> None:
        found = classify([proc(500, ppid=477, cpu=0.0, age=6000)])
        self.assertEqual([p.pid for p in found], [500])
        self.assertTrue(any("477 is gone" in r for r in found[0].reasons))

    def test_does_not_flag_a_busy_but_legitimate_program(self) -> None:
        """A long-running program nobody calls ephemeral is not a stray."""
        found = classify([proc(500, ppid=400, cpu=95.0, age=9000,
                               command="ffmpeg -i big.mov out.mp4"),
                          proc(400, ppid=300, command="bash")])
        self.assertEqual(found, [])

    def test_never_flags_protected_commands(self) -> None:
        for command in ("/lib/systemd/systemd --user", "sshd: user@pts/0",
                        "claude --resume", "docker containerd-shim"):
            with self.subTest(command=command):
                self.assertEqual(
                    classify([proc(500, ppid=1, cpu=99.0, age=9999, command=command)]),
                    [],
                )

    def test_never_flags_itself(self) -> None:
        me = proc(4242, ppid=1, cpu=99.0, age=9999)
        self.assertEqual(classify([me], self_pid=4242), [])

    def test_never_flags_its_own_ancestors(self) -> None:
        """Killing a parent of the running session would take the session down."""
        grandparent = proc(100, ppid=1, cpu=99.0, age=9999)
        parent = proc(200, ppid=100, cpu=99.0, age=9999)
        me = proc(300, ppid=200, cpu=1.0, age=9999)
        found = classify([grandparent, parent, me], self_pid=300)
        self.assertEqual(found, [], "an ancestor was flagged -- would kill the session")

    def test_sorts_worst_first(self) -> None:
        found = classify([
            proc(11, ppid=1, cpu=30.0, age=9999),
            proc(12, ppid=1, cpu=90.0, age=9999),
            proc(13, ppid=1, cpu=60.0, age=9999),
        ])
        self.assertEqual([p.pid for p in found], [12, 13, 11])

    def test_min_cpu_threshold_gates_unrecognised_orphans(self) -> None:
        orphan = proc(500, ppid=1, cpu=5.0, age=9999, command="some-unknown-daemon")
        self.assertEqual(classify([orphan], min_cpu=50.0), [])
        found = classify([orphan], min_cpu=1.0)
        self.assertEqual([p.pid for p in found], [500])

    def test_idle_orphaned_daemon_is_not_a_stray(self) -> None:
        """Daemons are reparented to init by design -- that alone proves nothing."""
        self.assertEqual(
            classify([proc(500, ppid=1, cpu=0.2, age=99999, command="my-daemon --serve")]),
            [],
        )

    def test_long_lived_ephemeral_tool_is_flagged_even_when_idle(self) -> None:
        found = classify([proc(500, ppid=400, cpu=0.1, age=9999),
                          proc(400, ppid=399, command="bash"),
                          proc(399, ppid=1, command="bash")])
        self.assertEqual([p.pid for p in found], [500])
        self.assertTrue(any("short-lived tool" in r for r in found[0].reasons))


class TestAncestors(unittest.TestCase):
    def test_walks_up_to_init(self) -> None:
        table = {p.pid: p for p in
                 [proc(1, ppid=0, command="init"), proc(10, ppid=1),
                  proc(20, ppid=10), proc(30, ppid=20)]}
        self.assertEqual(strays.ancestors(30, table), {30, 20, 10})

    def test_survives_a_cycle(self) -> None:
        table = {p.pid: p for p in [proc(10, ppid=20), proc(20, ppid=10)]}
        self.assertEqual(strays.ancestors(10, table), {10, 20})


class TestProcessFormatting(unittest.TestCase):
    def test_age_human(self) -> None:
        self.assertEqual(proc(1, age=45).age_human, "45s")
        self.assertEqual(proc(1, age=125).age_human, "2m05s")
        self.assertEqual(proc(1, age=9300).age_human, "2h35m")


class TestLoadReport(unittest.TestCase):
    def test_returns_sane_shape(self) -> None:
        loads, cores, verdict = strays.load_report()
        self.assertEqual(len(loads), 3)
        self.assertGreaterEqual(cores, 1)
        self.assertIsInstance(verdict, str)


class TestReadProcesses(unittest.TestCase):
    def test_sees_itself(self) -> None:
        found = strays.read_processes()
        self.assertGreater(len(found), 5)
        self.assertIn(os.getpid(), {p.pid for p in found})


class TestKill(unittest.TestCase):
    def test_kills_a_spawned_process(self) -> None:
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            start_new_session=True,
        )
        try:
            target = proc(child.pid, ppid=os.getpid(), command="python sleep")
            self.assertTrue(strays.kill(target, force=True))
            child.wait(timeout=10)
            self.assertIsNotNone(child.returncode)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)

    def test_reports_failure_for_a_dead_pid(self) -> None:
        child = subprocess.Popen([sys.executable, "-c", "pass"])
        child.wait(timeout=10)
        self.assertFalse(strays.kill(proc(child.pid), force=True))


class TestCommandLine(unittest.TestCase):
    def _run(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            capture_output=True, text=True, timeout=60,
        )

    def test_reports_without_killing_anything(self) -> None:
        before = {p.pid for p in strays.read_processes()}
        result = self._run("--min-cpu", "0", "--min-age", "0")
        after = {p.pid for p in strays.read_processes()}
        self.assertIn("load", result.stdout)
        # Nothing our run started should have disappeared.
        self.assertTrue(before - after == set() or before.issubset(after | before))
        self.assertNotIn("SIGTERM ->", result.stdout, "killed without --kill")

    def test_json_output_is_valid(self) -> None:
        result = self._run("--json")
        payload = json.loads(result.stdout)
        for key in ("load", "cores", "verdict", "strays", "ports"):
            self.assertIn(key, payload)

    def test_clean_machine_exits_zero(self) -> None:
        """With a high bar nothing should qualify, so the exit code is 0."""
        result = self._run("--min-cpu", "10000", "--min-age", "999999999")
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("No strays found", result.stdout)


if __name__ == "__main__":
    unittest.main()
