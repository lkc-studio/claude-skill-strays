# strays

Find the processes that outlived whatever started them — and stop creating them.

Part of the **evidence** plugin by LKC.

## Install

Either the whole **evidence** plugin, which is all four skills:

```
/plugin marketplace add lkc-studio/claude-plugins
/plugin install evidence@lkc-plugins
```

Or this skill on its own:

```bash
git clone https://github.com/lkc-studio/claude-skill-strays.git ~/.claude/skills/strays
```

Then start a new session and ask something like *"everything is timing out — what is going on?"*


## The rule this exists for

> **When several unrelated things start failing at once, the cause is almost
> never several unrelated bugs. It is one shared resource.**

CPU, memory, disk, file descriptors, ports, a lock. Check the shared resource
before debugging any individual failure.

This matters more during agent sessions than human ones, because the instinctive
response to a timeout is to retry — which spawns another process and makes the
real problem worse.

## What it looks like when it happens

```
  load 69.90 / 4 cores -- OVERLOADED -- almost everything will fail or hang
  1m 69.90   5m 61.27   15m 50.06

  6 stray process(es), 316% CPU between them:

    pid 111503    51.8%   2h35m  python -m pytest -q -x
                 why: 52% CPU for 2h35m; orphaned (parent exited)
    pid 111676    52.1%   2h35m  python -m pytest -q -x
                 why: 52% CPU for 2h35m; orphaned (parent exited)
    ...

  Reporting only. Re-run with --kill to terminate these.
  Check the list first -- a long-running build is not a stray.
```

Six test runners on a four-core machine, each spinning on an infinite loop for
two and a half hours. Every unrelated command in that session had been timing
out and none of the failures made sense on their own.

That is a real capture, from the bug that prompted this skill: a mutation-testing
tool used `subprocess.run(shell=True, timeout=…)`, and on timeout Python killed
`/bin/sh` while the `pytest` underneath kept running.

## Usage

```bash
strays.py                          # report; kills nothing
strays.py --kill                   # terminate what it found, after showing it
strays.py --min-cpu 5 --min-age 60 # widen the net
strays.py --json                   # machine-readable
```

Exits non-zero when strays are found, so it works as a pre-flight check.

### What counts as a stray

Being orphaned is *not* by itself suspicious — daemons are reparented to init by
design, and flagging them all buries the signal. Two shapes qualify:

- a **short-lived tool** (`pytest`, `jest`, `vite`, `tsc`, `uvicorn`, `cargo`, …)
  that is still alive long after it should have finished, or
- an **unrecognised process** that is both orphaned and burning CPU.

### Safety

- Reports by default. Nothing dies without `--kill`.
- Never signals itself, **its own ancestors** (that would end the session), or
  `systemd` / `sshd` / `docker` / `tmux` / `claude`.
- `SIGTERM` first, `SIGKILL` only to what ignored it, always to the whole group.
- A long compile is not a stray. The judgement is not automatable, which is why
  the list is printed before anything happens.

## Preventing them

Cleanup is not the fix. `references/spawning.md` covers leak-proof spawning in
Python, Node, Go, Rust and bash. The short version:

```python
# Leaks: kills /bin/sh, orphans the real process, which keeps running.
subprocess.run(cmd, shell=True, timeout=30)

# Correct: own process group, kill the group.
proc = subprocess.Popen(cmd, shell=True, start_new_session=True)
try:
    proc.wait(timeout=30)
except subprocess.TimeoutExpired:
    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    proc.wait(timeout=10)
```

Six rules, in full in `SKILL.md`: every spawn gets a timeout; every timeout kills
the *group*; reap what you killed; clean up on interrupt too; prefer list argv
over `shell=True`; servers record a PID and get an explicit stop.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

22 tests, standard library only. The classification logic is pure, so most need
no real processes; the few that do spawn only harmless sleeps and clean up after
themselves. The safety tests — never flag self, never flag an ancestor, never
flag a protected command — are the ones that matter most.
