#!/usr/bin/env python3
"""strays: find processes that outlived the thing that started them.

Long agent and development sessions leak processes. A test run times out and its
runner keeps going. A dev server is started and never stopped. A watcher is
respawned every reload. Each one is invisible on its own; a handful together
saturate the CPU, and then *everything* starts failing -- builds, tests,
unrelated commands -- with symptoms that look like bugs and are not.

Reports by default. Kills nothing unless `--kill` is passed explicitly.

Usage:
    strays.py                      # report only
    strays.py --kill               # kill what was reported, after showing it
    strays.py --min-cpu 10 --min-age 120
    strays.py --json               # machine-readable
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field, asdict
from pathlib import Path

# Tooling that is normally short-lived. Seeing one of these old and busy is the
# signal; a long-running editor or browser is not a stray.
EPHEMERAL = re.compile(
    r"\b("
    r"pytest|unittest|jest|vitest|mocha|karma|playwright|cypress|"
    r"tsc|webpack|rollup|esbuild|vite|parcel|"
    r"uvicorn|gunicorn|flask|rails|puma|"
    r"next|nuxt|ng\b|expo|metro|"
    r"nodemon|watchman|entr|"
    r"cargo|rustc|go build|go test|gradle|maven|mvn|"
    r"mutate\.py|ddmin\.py|property_strength\.py"
    r")\b",
    re.IGNORECASE,
)

# Never touch these, whatever they look like.
PROTECTED = re.compile(
    r"\b(systemd|init|sshd|dbus|udev|cron|agetty|login|"
    r"claude|code-server|vscode-server|tmux|screen|docker|containerd)\b",
    re.IGNORECASE,
)


@dataclass
class Process:
    pid: int
    ppid: int
    pgid: int
    age: int      # seconds
    cpu: float    # percent
    rss: int      # kilobytes
    command: str
    reasons: list[str] = field(default_factory=list)

    @property
    def age_human(self) -> str:
        h, rem = divmod(self.age, 3600)
        m, s = divmod(rem, 60)
        return f"{h}h{m:02d}m" if h else (f"{m}m{s:02d}s" if m else f"{s}s")


def read_processes() -> list[Process]:
    """Snapshot the process table via ps."""
    result = subprocess.run(
        ["ps", "-eo", "pid=,ppid=,pgid=,etimes=,pcpu=,rss=,args="],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise SystemExit(f"strays: ps failed: {result.stderr.strip()}")

    found: list[Process] = []
    for line in result.stdout.splitlines():
        parts = line.split(None, 6)
        if len(parts) < 7:
            continue
        try:
            found.append(
                Process(
                    pid=int(parts[0]), ppid=int(parts[1]), pgid=int(parts[2]),
                    age=int(parts[3]), cpu=float(parts[4]), rss=int(parts[5]),
                    command=parts[6],
                )
            )
        except ValueError:
            continue
    return found


def ancestors(pid: int, by_pid: dict[int, Process]) -> set[int]:
    """Every process between `pid` and init. Used to avoid self-harm."""
    seen: set[int] = set()
    current = pid
    while current > 1 and current in by_pid and current not in seen:
        seen.add(current)
        current = by_pid[current].ppid
    return seen


def classify(
    processes: Sequence[Process], *, min_cpu: float, min_age: int, self_pid: int
) -> list[Process]:
    """Flag processes that look abandoned. Pure: easy to test."""
    by_pid = {p.pid: p for p in processes}
    live = set(by_pid)
    protect = ancestors(self_pid, by_pid) | {self_pid, 1}

    suspects: list[Process] = []
    for proc in processes:
        if proc.pid in protect or PROTECTED.search(proc.command):
            continue
        if proc.age < min_age:
            continue

        ephemeral = bool(EPHEMERAL.search(proc.command))
        orphaned = proc.ppid == 1 or (proc.ppid not in live and proc.ppid != 0)

        # Being orphaned is not itself suspicious -- daemons are reparented to
        # init by design, and flagging all of them buries the real signal. Only
        # two shapes qualify: a tool that should have finished by now, or an
        # unrecognised process that is both orphaned and burning CPU.
        if not (ephemeral or (orphaned and proc.cpu >= min_cpu)):
            continue

        reasons: list[str] = []
        if proc.cpu >= min_cpu:
            reasons.append(f"{proc.cpu:.0f}% CPU for {proc.age_human}")
        if orphaned:
            reasons.append(
                "orphaned (parent exited)" if proc.ppid == 1
                else f"parent {proc.ppid} is gone"
            )
        if ephemeral and proc.age >= min_age * 4:
            reasons.append(f"short-lived tool alive for {proc.age_human}")

        if reasons:
            proc.reasons = reasons
            suspects.append(proc)

    suspects.sort(key=lambda p: (-p.cpu, -p.age))
    return suspects


def load_report() -> tuple[list[float], int, str]:
    """Load averages, core count, and a verdict."""
    try:
        loads = list(os.getloadavg())
    except OSError:
        loads = [0.0, 0.0, 0.0]
    cores = os.cpu_count() or 1
    ratio = loads[0] / cores
    if ratio < 0.7:
        verdict = "healthy"
    elif ratio < 1.5:
        verdict = "busy"
    elif ratio < 4:
        verdict = "SATURATED -- unrelated commands will start timing out"
    else:
        verdict = "OVERLOADED -- almost everything will fail or hang"
    return loads, cores, verdict


def listening_ports() -> list[str]:
    """Dev servers still holding ports, if ss is available."""
    if not shutil.which("ss"):
        return []
    result = subprocess.run(
        ["ss", "-ltnp"], capture_output=True, text=True
    )
    lines = []
    for line in result.stdout.splitlines()[1:]:
        if "users:" in line and re.search(r":(3\d{3}|4\d{3}|5\d{3}|8\d{3})\b", line):
            lines.append(" ".join(line.split()[3:]))
    return lines


def kill(proc: Process, *, force: bool = False) -> bool:
    """Terminate a process group, politely first."""
    sig = signal.SIGKILL if force else signal.SIGTERM
    try:
        os.killpg(os.getpgid(proc.pid), sig)
        return True
    except (ProcessLookupError, PermissionError):
        try:
            os.kill(proc.pid, sig)
            return True
        except (ProcessLookupError, PermissionError):
            return False


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="strays.py",
        description="Find processes that outlived whatever started them.",
    )
    parser.add_argument("--min-cpu", type=float, default=20.0,
                        help="percent CPU to count as busy (default: 20)")
    parser.add_argument("--min-age", type=int, default=120,
                        help="seconds before a process can be a stray (default: 120)")
    parser.add_argument("--kill", action="store_true",
                        help="terminate what was found (SIGTERM, then SIGKILL)")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)

    processes = read_processes()
    suspects = classify(
        processes, min_cpu=args.min_cpu, min_age=args.min_age, self_pid=os.getpid()
    )
    loads, cores, verdict = load_report()

    if args.json:
        print(json.dumps({
            "load": loads, "cores": cores, "verdict": verdict,
            "strays": [asdict(p) for p in suspects],
            "ports": listening_ports(),
        }, indent=2))
        return 1 if suspects else 0

    print(f"  load {loads[0]:.2f} / {cores} cores -- {verdict}")
    print(f"  1m {loads[0]:.2f}   5m {loads[1]:.2f}   15m {loads[2]:.2f}")

    if not suspects:
        print("\n  No strays found.")
        ports = listening_ports()
        if ports:
            print("\n  Still listening (not necessarily wrong):")
            for entry in ports[:8]:
                print(f"    {entry}")
        return 0

    reclaim = sum(p.cpu for p in suspects)
    print(f"\n  {len(suspects)} stray process(es), {reclaim:.0f}% CPU between them:\n")
    for proc in suspects:
        command = proc.command if len(proc.command) <= 74 else proc.command[:71] + "..."
        print(f"    pid {proc.pid:<8} {proc.cpu:>5.1f}% {proc.age_human:>8}  {command}")
        print(f"    {'':<12} why: {'; '.join(proc.reasons)}")

    if not args.kill:
        print("\n  Reporting only. Re-run with --kill to terminate these.")
        print("  Check the list first -- a long-running build is not a stray.")
        return 1

    print("\n  Terminating...")
    killed = 0
    for proc in suspects:
        if kill(proc):
            killed += 1
            print(f"    SIGTERM -> {proc.pid}")
    if killed:
        import time
        time.sleep(2)
        still = {p.pid for p in read_processes()}
        for proc in suspects:
            if proc.pid in still and kill(proc, force=True):
                print(f"    SIGKILL -> {proc.pid}")

    loads, cores, verdict = load_report()
    print(f"\n  Killed {killed}. Load is slow to fall -- recheck in a minute.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
