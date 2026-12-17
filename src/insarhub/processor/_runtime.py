# -*- coding: utf-8 -*-
"""
Running a local processor's work outside the calling process, and stopping it.

ISCE2_S1, ISCE3_Burst and GMTSAR_S1 all detach the same way: fork, start a new
session, point the child's output at ``executor.log``, record the child's PID
in ``executor.pid`` and let the parent return. A container run is the same
thing wrapped around ``docker run``/apptainer. ``cancel()`` undoes it by
signalling that PID's process group.

This used to be six hand-copied blocks across the three processors, and every
fix had to be made six times -- the ``sys.stdout.fileno()`` crash under pytest
and Jupyter was fixed at every site separately, while the "mark stages FAILED
when the container never starts" fix only ever reached ISCE3.
"""

from __future__ import annotations

import dataclasses
import logging
import os
import signal
import subprocess
import sys
import traceback
from pathlib import Path
from typing import Callable

from colorama import Fore, Style

CONTAINER_CHILD_ENV = "INSARHUB_CONTAINER_CHILD"

# Config fields never forwarded into a container: `container` itself would
# make the container-side run re-invoke a container again, and the other two
# are host paths resolved fresh inside.
_CONTAINER_SKIP_FIELDS = ("container", "workdir", "saved_job_path")


def in_container_child() -> bool:
    """True when this process is the container side of a container run.

    A container run is backgrounded on the HOST (the fork wrapped around
    ``docker run``), so the container side must run in the foreground: if it
    forked again, its main process would exit at once and the container
    runtime would tear the container down along with the barely-started child.
    """
    return bool(os.environ.get(CONTAINER_CHILD_ENV))


# ── detached execution ───────────────────────────────────────────────────────

def _redirect_output(log_file: Path) -> None:
    """Send everything the child prints -- at fd level AND Python level -- to log_file.

    ``os.dup2`` targets the raw descriptors 1 and 2, never
    ``sys.stdout.fileno()``: that raises io.UnsupportedOperation whenever
    sys.stdout has been replaced (pytest capture, Jupyter/Colab,
    contextlib.redirect_stdout), which killed the child before any work ran.

    dup2 alone only covers subprocesses and C extensions. When sys.stdout had
    been replaced, Python-level print() kept writing to the replacement and
    never reached the log, so sys.stdout/sys.stderr -- and any logging handler
    still holding the old streams -- are re-pointed at the new descriptors too.
    Line buffering means a later os._exit() cannot strand buffered output.
    """
    with open(log_file, "w") as lf:
        os.dup2(lf.fileno(), 1)
        os.dup2(lf.fileno(), 2)
    old = {id(sys.stdout): None, id(sys.stderr): None,
           id(sys.__stdout__): None, id(sys.__stderr__): None}
    new_out = open(1, "w", buffering=1, encoding="utf-8", errors="replace", closefd=False)
    new_err = open(2, "w", buffering=1, encoding="utf-8", errors="replace", closefd=False)
    sys.stdout, sys.stderr = new_out, new_err
    for lg in [logging.getLogger()] + [
            l for l in logging.Logger.manager.loggerDict.values()
            if isinstance(l, logging.Logger)]:
        for h in lg.handlers:
            if isinstance(h, logging.StreamHandler) and id(getattr(h, "stream", None)) in old:
                h.setStream(new_err)


def _log_failure(log_file: Path, label: str, exc: BaseException, redirected: bool) -> None:
    """Record *exc* in the log.

    Once output is redirected, write through sys.stderr: fds 1 and 2 share one
    file offset, whereas a second handle opened on the log has its own, and
    anything the child printed afterwards would overwrite the traceback.
    """
    msg = f"\n[executor] {label} run failed: {exc}\n"
    try:
        if redirected:
            sys.stderr.write(msg)
            traceback.print_exception(type(exc), exc, exc.__traceback__, file=sys.stderr)
            sys.stderr.flush()
        else:
            with open(log_file, "a") as lf:
                lf.write(msg)
                traceback.print_exception(type(exc), exc, exc.__traceback__, file=lf)
    except Exception:
        pass


def _flush_std() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            pass


def run_detached(
    work: Callable[[], None],
    *,
    log_file: Path,
    pid_file: Path,
    label: str = "local",
    on_error: Callable[[], None] | None = None,
) -> int | None:
    """Run *work* in a detached child process; return its PID.

    The parent records the PID in *pid_file* and returns immediately. In the
    child, output goes to *log_file* (truncated) before any work starts, and an
    exception is written there with its traceback -- os._exit() never flushes
    Python's stderr, so anything not logged here would be lost. *on_error*
    runs after such an exception, e.g. to mark stages FAILED.

    Without ``os.fork`` (Windows) *work* runs here, blocking, and exceptions
    propagate to the caller; returns None.
    """
    if os.name != "posix":
        work()
        return None

    pid = os.fork()
    if pid == 0:  # child -- detach, redirect, run
        redirected = False
        try:
            os.setsid()
            _redirect_output(log_file)
            redirected = True
            work()
        except BaseException as exc:
            _flush_std()
            _log_failure(log_file, label, exc, redirected)
            if on_error is not None:
                try:
                    on_error()
                except Exception:
                    pass
        finally:
            _flush_std()
            os._exit(0)

    pid_file.write_text(str(pid))
    kind = "Container" if label == "container" else "Local"
    print(f"{Fore.GREEN}{kind} executor running in background (PID {pid}).{Style.RESET_ALL}")
    print(f"  log : {log_file}")
    print("  Use 'refresh' to check status, 'cancel' to stop.")
    return pid


# ── container runs ───────────────────────────────────────────────────────────

def persist_container_config(proc) -> None:
    """Write the processor's config into the workdir for the container side to load.

    The container re-runs the same ``insarhub processor`` CLI against the
    bind-mounted workdir, so this file is how its settings cross over.
    """
    from insarhub.utils.config_io import write_insarhub_config

    cfg = {f.name: getattr(proc.config, f.name)
           for f in dataclasses.fields(proc.config)
           if f.name not in _CONTAINER_SKIP_FIELDS}
    write_insarhub_config(proc.workdir, {
        "processor": {"type": type(proc).name, "config": cfg}})


def container_cli(proc, action: str, host_pid: int | None = None) -> str:
    """The ``insarhub processor ... <action>`` command run inside the container.

    INSARHUB_HOST_PID, when given, is the host-side process that is blocked on
    the container: a PID the host can actually check, unlike any PID inside
    the container's namespace.
    """
    env = f"{CONTAINER_CHILD_ENV}=1"
    if host_pid is not None:
        env += f" INSARHUB_HOST_PID={host_pid}"
    return f"{env} insarhub processor -N {type(proc).name} -w {proc.workdir} {action}"


def run_in_container(
    proc,
    action: str,
    *,
    pass_host_pid: bool = True,
    on_exit: Callable[[int, str], None] | None = None,
    on_error: Callable[[], None] | None = None,
) -> int | None:
    """Re-run ``insarhub processor ... <action>`` inside ``proc.config.container``,
    detached like a local run (see run_detached).

    *on_exit(returncode, wrapped_cmd)* sees how the container command ended --
    a non-zero code there means the container-side insarhub may never have
    started, so it never wrote any status of its own.
    """
    persist_container_config(proc)

    def work() -> None:
        from insarhub.utils.container import wrap_container_cmd

        host_pid = os.getpid() if pass_host_pid and os.name == "posix" else None
        wrapped = wrap_container_cmd(proc.config.container,
                                     container_cli(proc, action, host_pid), proc.workdir)
        rc = subprocess.run(wrapped, shell=True).returncode
        if on_exit is not None:
            on_exit(rc, wrapped)

    return run_detached(work, log_file=proc._paths.executor_log,
                        pid_file=proc._paths.executor_pid,
                        label="container", on_error=on_error)


def describe_container_exit(returncode: int, image: str) -> str:
    """Human reason for a failed ``docker run``/apptainer exit code."""
    # 127 is "command not found" (no runtime on PATH), NOT a bad image -- a
    # missing image is docker's 125.
    if returncode == 127:
        return "docker (or apptainer) not found on PATH -- is the container runtime installed?"
    if returncode == 125:
        return f"image '{image}' missing or misnamed -- check the name/tag"
    return f"exit {returncode}"


# ── stopping ─────────────────────────────────────────────────────────────────

def signal_executor(pid_file: Path) -> tuple[str, int | None]:
    """SIGTERM the process group recorded in *pid_file*.

    Returns ``(outcome, pid)`` where outcome is one of:

    * ``"none"``      -- no pid file; nothing is running locally.
    * ``"stale"``     -- the file holds no PID; it is removed.
    * ``"signalled"`` -- SIGTERM sent; the file is removed.
    * ``"finished"``  -- the process is already gone (or the PID was reused by
      a process we may not signal); the file is removed.

    The whole group is signalled because the executor called setsid(): its
    subprocesses (topsStack scripts, GMTSAR csh, docker run) share the group.
    """
    if not pid_file.exists():
        return "none", None
    try:
        pid = int(pid_file.read_text().strip())
    except ValueError:
        pid_file.unlink(missing_ok=True)
        return "stale", None
    try:
        os.killpg(os.getpgid(pid), signal.SIGTERM)
        outcome = "signalled"
    except (ProcessLookupError, PermissionError):
        outcome = "finished"
    pid_file.unlink(missing_ok=True)
    return outcome, pid


def scancel(ids) -> subprocess.CompletedProcess:
    """``scancel`` the given job ids (output captured; check returncode/stderr)."""
    return subprocess.run(["scancel", *ids], capture_output=True, text=True)
