# Spawning without leaking

Every leaked process traces back to one of four mistakes: no timeout, killing
the wrong thing, not reaping, or not cleaning up on the way out. This covers all
four per language.

## Contents

- [Why killing the child is not enough](#why-killing-the-child-is-not-enough)
- [Python](#python)
- [Node.js](#nodejs)
- [Go](#go)
- [Rust](#rust)
- [Bash](#bash)
- [Long-running servers](#long-running-servers)
- [Interrupts](#interrupts)
- [Containers and CI](#containers-and-ci)
- [Checklist](#checklist)

## Why killing the child is not enough

`shell=True` (and its equivalents) does not run the command. It runs a shell,
and the shell runs the command:

```
your process
└── /bin/sh -c "pytest -q"
    └── python -m pytest -q      <-- the process actually doing the work
        └── (workers, browsers, servers it spawned in turn)
```

A timeout that kills the direct child kills only `/bin/sh`. Everything below it
is reparented to init and keeps running. Nothing reports this; the parent
believes it cleaned up.

It matters most exactly when timeouts fire. A test runner that timed out is
usually stuck in a loop, so the orphan does not idle — it spins at 100% CPU
until the machine is rebooted.

The fix is a **process group**. Put the shell and all its descendants into a new
group, then signal the group.

```
kill(pid)         # one process
killpg(pgid)      # the process and everything it started
```

## Python

```python
import os
import signal
import subprocess


def run(command: str, timeout: float) -> int:
    process = subprocess.Popen(
        command,
        shell=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,   # <-- new process group
    )
    try:
        return process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        _terminate(process)
        raise
    finally:
        if process.poll() is None:      # also covers exceptions and Ctrl-C
            _terminate(process)


def _terminate(process: subprocess.Popen) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(os.getpgid(process.pid), sig)
        except (ProcessLookupError, PermissionError):
            return
        try:
            process.wait(timeout=5)     # reap, or it becomes a zombie
            return
        except subprocess.TimeoutExpired:
            continue
```

Notes:

- `subprocess.run(..., timeout=...)` kills only the direct child. Convenient and
  wrong for anything that might hang.
- `start_new_session=True` is POSIX. On Windows use
  `creationflags=subprocess.CREATE_NEW_PROCESS_GROUP` and
  `taskkill /T /F /PID`.
- `asyncio.create_subprocess_exec` takes the same `start_new_session`.

## Node.js

```js
const { spawn } = require("node:child_process");

function run(command, timeoutMs) {
  const child = spawn(command, { shell: true, detached: true });   // own group
  const timer = setTimeout(() => {
    try { process.kill(-child.pid, "SIGKILL"); } catch {}          // note the minus
  }, timeoutMs);
  return new Promise((resolve, reject) => {
    child.on("exit", (code) => { clearTimeout(timer); resolve(code); });
    child.on("error", (err) => { clearTimeout(timer); reject(err); });
  });
}
```

The negative PID is the whole point: `process.kill(-pid)` signals the group,
`process.kill(pid)` signals one process. `detached: true` is what makes the
group exist.

`child.kill()` also signals only the one process — it does not do what its name
suggests for a shell command.

## Go

```go
cmd := exec.Command("sh", "-c", command)
cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
_ = cmd.Start()

done := make(chan error, 1)
go func() { done <- cmd.Wait() }()

select {
case err := <-done:
    _ = err
case <-time.After(timeout):
    _ = syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL)  // negative == group
    <-done                                               // reap
}
```

`exec.CommandContext` cancels by killing only the direct process. Set `Setpgid`
and kill the group yourself.

## Rust

```rust
use std::process::{Command, Stdio};
use std::os::unix::process::CommandExt;

let mut child = unsafe {
    Command::new("sh").arg("-c").arg(command)
        .stdout(Stdio::null())
        .pre_exec(|| { libc::setsid(); Ok(()) })   // new session and group
        .spawn()?
};
// on timeout:
unsafe { libc::killpg(child.id() as i32, libc::SIGKILL) };
let _ = child.wait();
```

`child.kill()` alone signals one process. Note that `Child` does not kill on
drop — a dropped handle leaks silently.

## Bash

```bash
# GNU coreutils timeout, killing the whole group
timeout --kill-after=5 --signal=TERM --foreground 30 ./run-tests.sh

# Manual: run the job in its own group and trap the exit
set -m                     # enable job control -> each job gets a group
./long-thing &
job_pid=$!
trap 'kill -- -$job_pid 2>/dev/null' EXIT INT TERM
wait "$job_pid"
```

`kill -- -PID` (leading minus) signals the group. Plain `kill PID` does not.

Without `trap`, a Ctrl-C at the wrong moment leaves the background job running
with no parent.

## Long-running servers

Servers are the other half of the problem: nothing kills them because nothing
knows they exist.

```bash
# start
./dev-server & echo $! > .server.pid

# stop
[ -f .server.pid ] && kill -- -"$(cat .server.pid)" 2>/dev/null; rm -f .server.pid

# is something already on the port?
ss -ltnp | grep ':3000'      # or: lsof -ti:3000
```

Rules:

- Record the PID at start, in a known file.
- Stop explicitly. Never rely on the parent exiting to clean up.
- Check the port before starting. "Address already in use" usually means a
  previous instance was leaked, not that a colleague is using it.
- In an agent session, stop servers when finished with them, not at the end —
  the end may never come.

## Interrupts

Ctrl-C is the most common way a long run ends and the least tested path.

```python
import signal

def install_cleanup(get_children):
    def handler(signum, frame):
        for child in get_children():
            _terminate(child)
        raise KeyboardInterrupt
    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)
```

A `try/finally` around each spawn covers most of it. A handler covers the rest,
including `SIGTERM` from a supervisor or a CI cancel.

`SIGKILL` cannot be trapped — nothing can clean up after it, which is why the
PID file matters.

## Containers and CI

- A process that is PID 1 in a container **does not reap children**. Orphans
  accumulate as zombies. Use `--init`, `tini`, or handle `SIGCHLD`.
- CI runners often kill the job's process group on cancel, which hides leaks
  locally-invisible until someone runs the same script on a workstation.
- `docker exec` processes are not children of the container's PID 1; killing the
  entrypoint leaves them running.

## Checklist

Before merging code that spawns anything:

- [ ] Every spawn has a timeout.
- [ ] The timeout path kills the process **group**, not the process.
- [ ] Killed processes are `wait()`ed on, so nothing lingers as a zombie.
- [ ] Cleanup runs on exceptions and on `SIGINT` / `SIGTERM`, not only success.
- [ ] Uses a list argv rather than `shell=True` where possible.
- [ ] Any server records its PID and has an explicit stop.
- [ ] There is a test proving no process survives a forced timeout.

That last one is the only entry that will catch a regression. Spawn something
that hangs, force the timeout, then assert with `pgrep -f <marker>` that nothing
is left.
