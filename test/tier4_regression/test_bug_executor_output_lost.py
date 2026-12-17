"""print() output of a local processor's background executor never reached executor.log.

Fixed in:   unreleased
Changelog:  "Fixed background executor output missing from executor.log"
Symptom:    Running ISCE2_S1 / ISCE3_Burst / GMTSAR_S1 from Jupyter, or any
            host that replaces sys.stdout, left executor.log holding only the
            output of subprocesses: every progress line InSARHub itself printed
            was missing -- including ISCE3's "[executor] container run failed:
            image ... missing or misnamed" reason. Even from a plain terminal
            the last lines printed before the executor exited could be lost.
Root cause: The forked child redirected fds 1/2 with os.dup2 but left
            sys.stdout/sys.stderr pointing at whatever they were before, so
            Python-level writes went to the replaced stream, not the log. And
            the child ends with os._exit(), which skips flushing Python's
            buffers. processor/_runtime.run_detached now re-points
            sys.stdout/sys.stderr (and logging handlers holding the old
            streams) at fds 1/2, line-buffered, and flushes before exiting.
"""

from __future__ import annotations

import contextlib
import io
import os
import time

import pytest

BUG = {
    "id": "executor-output-lost",
    "fixed_in": "unreleased",
    "area": "processor/background-executor",
}

pytestmark = pytest.mark.skipif(os.name != "posix", reason="needs os.fork")


def _reap(pid: int) -> None:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if os.waitpid(pid, os.WNOHANG)[0]:
            return
        time.sleep(0.05)
    raise AssertionError("executor did not finish")


def test_print_reaches_log_with_replaced_stdout(tmp_path):
    from insarhub.processor._runtime import run_detached

    log, pid_file = tmp_path / "executor.log", tmp_path / "executor.pid"
    with contextlib.redirect_stdout(io.StringIO()):
        pid = run_detached(lambda: print("progress line"),
                           log_file=log, pid_file=pid_file)
    _reap(pid)
    assert "progress line" in log.read_text()


def test_failure_after_output_keeps_both(tmp_path):
    """The traceback must not overwrite, or be overwritten by, earlier output."""
    from insarhub.processor._runtime import run_detached

    def work():
        print("before failure")
        raise RuntimeError("boom")

    log, pid_file = tmp_path / "executor.log", tmp_path / "executor.pid"
    _reap(run_detached(work, log_file=log, pid_file=pid_file))
    text = log.read_text()
    assert "before failure" in text
    assert "[executor] local run failed: boom" in text
    assert "Traceback" in text
