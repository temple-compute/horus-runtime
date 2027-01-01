#
# horus-runtime
# Copyright (C) 2026 Temple Compute
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
#
"""Tests for TaskLogFileMiddleware."""

import asyncio
import contextlib
import io
import logging
import sys
import threading
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TextIO, cast

import pytest
from loguru import logger
from rich.console import Console

from horus_builtin.event.tui_subscriber import WorkflowTUISubscriber
from horus_builtin.executor.shell import ShellExecutor
from horus_builtin.middleware.task_log_file import (
    TaskLogFileMiddleware,
    _written_by_loguru,
)
from horus_builtin.runtime.command import CommandRuntime
from horus_builtin.target.local import LocalTarget
from horus_runtime.context import running_task
from horus_runtime.core.target.base import BaseTarget
from horus_runtime.core.task.base import BaseTask
from horus_runtime.logging import horus_logger
from horus_runtime.middleware.task import TaskMiddlewareContext


class _ConcreteTask(BaseTask):
    kind: str = "test_log_task"
    target: BaseTarget = LocalTarget()

    async def _run(self) -> None:
        pass

    async def is_complete(self) -> bool:
        return False

    async def _reset(self) -> None:
        pass


def _make_task(task_id: str = "t1", name: str = "my_task") -> _ConcreteTask:
    return _ConcreteTask(
        id=task_id,
        name=name,
        runtime=CommandRuntime(command="echo hi"),
        executor=ShellExecutor(),
        target=LocalTarget(),
    )


@pytest.mark.unit
async def test_log_artifact_registered_before_task_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    The log side-artifact must be present in ``task.side_artifacts`` *while*
    the wrapped callable runs, not only after. A side-product upload middleware
    can sit inside this one in the chain and read ``side_artifacts`` in its own
    ``finally`` — which fires before ours — so registering after the fact would
    drop the log from the upload.
    """
    monkeypatch.setattr(horus_logger, "log_directory", tmp_path)
    task = _make_task()
    ctx = TaskMiddlewareContext(task=task)

    seen_during_run: list[str] = []

    async def call_next() -> str:
        seen_during_run.extend(a.id for a in task.side_artifacts)
        return "ok"

    result = await TaskLogFileMiddleware().wrap(ctx, call_next)

    assert result == "ok"
    assert f"{task.id}_logs" in seen_during_run


@pytest.mark.unit
async def test_concurrent_tasks_log_only_their_own_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Loguru sinks are global: each task's log file must only collect the lines
    logged while that task is the current one, not its concurrent siblings'.
    """
    monkeypatch.setattr(horus_logger, "log_directory", tmp_path)

    async def run(task: _ConcreteTask) -> None:
        async def call_next() -> None:
            for i in range(3):
                logger.info(f"line from {task.name} {i}")
                await asyncio.sleep(0)

        # Mirror BaseTask.run, which sets the current task around the chain.
        with running_task(task.id):
            await TaskLogFileMiddleware().wrap(
                TaskMiddlewareContext(task=task), call_next
            )

    await asyncio.gather(
        run(_make_task("a", "task_a")), run(_make_task("b", "task_b"))
    )
    logger.info("workflow-level line")

    log_a = (tmp_path / "a.log").read_text()
    log_b = (tmp_path / "b.log").read_text()
    assert log_a.count("line from task_a") == 3
    assert log_b.count("line from task_b") == 3
    assert "task_b" not in log_a
    assert "task_a" not in log_b


@pytest.mark.unit
async def test_operator_only_lines_stay_out_of_the_task_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    The task log is uploaded for the task's users; records bound
    ``operator_only`` (raw cloud provisioning output) must not land in it.
    """
    monkeypatch.setattr(horus_logger, "log_directory", tmp_path)
    task = _make_task()

    async def call_next() -> None:
        logger.info("visible line")
        logger.bind(operator_only=True).info("arn:aws:iam::123456789012:x")

    with running_task(task.id):
        await TaskLogFileMiddleware().wrap(
            TaskMiddlewareContext(task=task), call_next
        )

    log = (tmp_path / f"{task.id}.log").read_text()
    assert "visible line" in log
    assert "123456789012" not in log


@pytest.mark.unit
async def test_task_log_keeps_tracebacks_without_variable_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A logged traceback is kept, but not the values of its frame variables:
    they can be large or hold secrets.
    """
    monkeypatch.setattr(horus_logger, "log_directory", tmp_path)
    task = _make_task()

    async def call_next() -> None:
        token = "s3cr3t-token"
        try:
            raise ValueError("boom" if token else "")
        except ValueError:
            logger.opt(exception=True).error("task failed")

    with running_task(task.id):
        await TaskLogFileMiddleware().wrap(
            TaskMiddlewareContext(task=task), call_next
        )

    log = (tmp_path / f"{task.id}.log").read_text()
    assert "ValueError: boom" in log
    assert "s3cr3t-token" not in log


@pytest.mark.unit
async def test_log_is_keyed_by_id_and_keeps_every_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Two tasks sharing a name get separate files, and a task run twice in one
    run appends a second "attempt" section instead of overwriting the first,
    registering its log once.
    """
    monkeypatch.setattr(horus_logger, "log_directory", tmp_path)

    async def run(task: _ConcreteTask, line: str) -> None:
        async def call_next() -> None:
            logger.info(line)

        with running_task(task.id):
            await TaskLogFileMiddleware().wrap(
                TaskMiddlewareContext(task=task), call_next
            )

    task_a = _make_task("a", "same")
    await run(task_a, "first try")
    await run(task_a, "second try")
    await run(_make_task("b", "same"), "other task")
    assert [a.id for a in task_a.side_artifacts] == ["a_logs"]

    log_a = (tmp_path / "a.log").read_text().splitlines()
    assert log_a[0] == "--- attempt 1 ---"
    assert "--- attempt 2 ---" in log_a
    joined = "\n".join(log_a)
    assert joined.index("first try") < joined.index("--- attempt 2 ---")
    assert joined.index("--- attempt 2 ---") < joined.index("second try")
    assert "other task" not in joined
    assert "other task" in (tmp_path / "b.log").read_text()

    # A new run (a fresh task object) reusing the directory starts over.
    await run(_make_task("a", "same"), "next run")
    log_a = (tmp_path / "a.log").read_text().splitlines()
    assert log_a[0] == "--- attempt 1 ---"
    assert "--- attempt 2 ---" not in log_a
    assert "first try" not in "\n".join(log_a)


@pytest.mark.unit
async def test_in_process_stderr_is_logged_at_info(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In-process stderr is tool output, not a warning."""
    monkeypatch.setattr(horus_logger, "log_directory", tmp_path)
    task = _make_task()

    async def call_next() -> None:
        sys.stderr.write("progress-on-stderr\n")

    with running_task(task.id):
        await TaskLogFileMiddleware().wrap(
            TaskMiddlewareContext(task=task), call_next
        )

    line = next(
        ln
        for ln in (tmp_path / f"{task.id}.log").read_text().splitlines()
        if "progress-on-stderr" in ln
    )
    assert "INFO" in line
    assert "WARNING" not in line


@pytest.mark.unit
@pytest.mark.parametrize("first_to_end", ["a", "b"])
async def test_concurrent_tasks_restore_stdout_in_any_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first_to_end: str
) -> None:
    """
    ``sys.stdout`` is the process's: with overlapping tasks it must come back
    whichever ends first, or everything printed later goes through loguru, and
    a terminal sink added then feeds itself for ever.
    """
    monkeypatch.setattr(horus_logger, "log_directory", tmp_path)
    before = sys.stdout, sys.stderr
    both_running = asyncio.Barrier(2)
    first_done = asyncio.Event()

    async def run(task_id: str) -> None:
        async def call_next() -> None:
            await both_running.wait()
            # Half lines, so shared buffers would mix the two tasks.
            sys.stdout.write(f"{task_id}-start ")
            await asyncio.sleep(0)
            sys.stdout.write(f"{task_id}-end\n")
            if task_id != first_to_end:
                await first_done.wait()
                sys.stdout.write(f"{task_id}-last")

        with running_task(task_id):
            await TaskLogFileMiddleware().wrap(
                TaskMiddlewareContext(task=_make_task(task_id)), call_next
            )
        first_done.set()

    await asyncio.gather(run("a"), run("b"))

    assert (sys.stdout, sys.stderr) == before
    last_to_end = "b" if first_to_end == "a" else "a"
    for task_id in ("a", "b"):
        log = (tmp_path / f"{task_id}.log").read_text()
        assert f"{task_id}-start {task_id}-end" in log
        assert (f"{task_id}-last" in log) == (task_id == last_to_end)
        assert f"{'b' if task_id == 'a' else 'a'}-start" not in log


@pytest.mark.unit
async def test_a_failing_sink_does_not_log_for_ever(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    Loguru reports a sink's failure on ``sys.stderr``: inside a task that is
    our stream, which must not turn the report into another record.
    """
    monkeypatch.setattr(horus_logger, "log_directory", tmp_path)
    task = _make_task()

    def broken(_message: object) -> None:
        raise OSError("disk full")

    async def call_next() -> None:
        handler_id = logger.add(broken, catch=True)
        try:
            sys.stdout.write("one line\n")
        finally:
            logger.remove(handler_id)

    with running_task(task.id):
        await TaskLogFileMiddleware().wrap(
            TaskMiddlewareContext(task=task), call_next
        )

    assert capsys.readouterr().err.count("--- Logging error") == 1
    log = (tmp_path / f"{task.id}.log").read_text()
    assert log.count("one line") == 1
    assert "Logging error" not in log


@pytest.mark.unit
async def test_an_enqueued_sink_on_stdout_does_not_log_for_ever(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A sink with ``enqueue=True`` writes from its own thread: what it writes to
    the captured stdout must not become another record.
    """
    monkeypatch.setattr(horus_logger, "log_directory", tmp_path)
    task = _make_task()
    calls = 0

    def sink(message: str) -> None:
        nonlocal calls
        calls += 1
        if calls <= 50:  # Fail on a loop, do not hang on it.
            sys.stdout.write(message)

    async def call_next() -> None:
        handler_id = logger.add(sink, enqueue=True)
        try:
            sys.stdout.write("one line\n")
            await asyncio.sleep(0.3)
        finally:
            logger.remove(handler_id)

    with running_task(task.id):
        await TaskLogFileMiddleware().wrap(
            TaskMiddlewareContext(task=task), call_next
        )

    assert calls == 1


@pytest.mark.unit
@pytest.mark.filterwarnings(
    "ignore::pytest.PytestUnhandledThreadExceptionWarning"
)
async def test_output_of_a_tasks_own_threads_is_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A plain thread has no current task, so its output is in no task's log: it
    must reach the run's log, the traceback of a thread that fails included.
    """
    monkeypatch.setattr(horus_logger, "log_directory", tmp_path)
    monkeypatch.setattr(threading, "excepthook", threading.__excepthook__)
    task = _make_task()
    records: list[str] = []

    def fail() -> None:
        sys.stdout.write("from the thread\n")
        raise ValueError("thread failed")

    async def call_next() -> None:
        handler_id = logger.add(records.append, format="{message}")
        thread = threading.Thread(target=fail)
        thread.start()
        thread.join()
        logger.remove(handler_id)

    with running_task(task.id):
        await TaskLogFileMiddleware().wrap(
            TaskMiddlewareContext(task=task), call_next
        )

    assert "from the thread\n" in records
    assert "ValueError: thread failed\n" in records


@pytest.mark.unit
@pytest.mark.parametrize("enqueue", [False, True])
def test_loguru_is_recognised_as_the_writer(enqueue: bool) -> None:
    """
    Relies on the names of loguru's modules. If this fails after an upgrade,
    fix ``_written_by_loguru``: without it, a log file that cannot be written
    hangs the run.
    """
    seen: list[bool] = []

    class Report:
        """Stands for ``sys.stderr``, where loguru reports a failed sink."""

        def write(self, _text: str) -> None:
            seen.append(_written_by_loguru())

    def sink(_message: object) -> None:
        seen.append(_written_by_loguru())
        raise OSError("disk full")

    handler_id = logger.add(sink, enqueue=enqueue, catch=True)
    with contextlib.redirect_stderr(cast(TextIO, Report())):
        logger.info("one line")
        logger.remove(handler_id)

    assert len(seen) > 1
    assert all(seen)
    assert not _written_by_loguru()


@pytest.mark.unit
async def test_output_under_logger_catch_is_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``@logger.catch`` puts loguru on the stack of the user's own prints."""
    monkeypatch.setattr(horus_logger, "log_directory", tmp_path)
    task = _make_task()

    @logger.catch
    def body() -> None:
        sys.stdout.write("under catch\n")

    async def call_next() -> None:
        body()

    with running_task(task.id):
        await TaskLogFileMiddleware().wrap(
            TaskMiddlewareContext(task=task), call_next
        )

    assert "under catch" in (tmp_path / f"{task.id}.log").read_text()


@pytest.mark.unit
async def test_a_failing_sink_is_reported_once_per_record(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The lines of the report must not fail in the same sink one by one."""
    monkeypatch.setattr(horus_logger, "log_directory", tmp_path)
    task = _make_task()

    def broken(_message: object) -> None:
        raise OSError("disk full")

    async def call_next() -> None:
        handler_id = logger.add(broken, catch=True)
        logger.info("a direct record")
        logger.remove(handler_id)

    with running_task(task.id):
        await TaskLogFileMiddleware().wrap(
            TaskMiddlewareContext(task=task), call_next
        )

    assert capsys.readouterr().err.count("--- Logging error") == 1


@pytest.mark.unit
async def test_stdout_is_restored_when_the_last_flush_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    An unfinished line is logged as the task ends: a sink that raises then
    must not leave the capture in place for the rest of the process.
    """
    monkeypatch.setattr(horus_logger, "log_directory", tmp_path)
    before = sys.stdout, sys.stderr
    task = _make_task()

    def broken(_message: object) -> None:
        raise OSError("disk full")

    async def call_next() -> None:
        sys.stdout.write("no newline")

    handler_id = logger.add(broken, catch=False)
    try:
        with running_task(task.id), pytest.raises(OSError, match="disk full"):
            await TaskLogFileMiddleware().wrap(
                TaskMiddlewareContext(task=task), call_next
            )
    finally:
        logger.remove(handler_id)

    assert (sys.stdout, sys.stderr) == before


@pytest.mark.unit
async def test_a_patcher_that_prints_does_not_log_for_ever(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    A patcher runs before any sink, where ``_written_by_loguru`` does not see
    it: only ``_forwarding`` stops what it prints from being logged again.
    """
    monkeypatch.setattr(horus_logger, "log_directory", tmp_path)
    task = _make_task()

    def chatty(_record: object) -> None:
        sys.stdout.write("from the patcher\n")

    monkeypatch.setattr(
        "horus_builtin.middleware.task_log_file.logger",
        logger.patch(chatty),
    )

    async def call_next() -> None:
        sys.stdout.write("one line\n")

    with running_task(task.id):
        await TaskLogFileMiddleware().wrap(
            TaskMiddlewareContext(task=task), call_next
        )

    assert capsys.readouterr().out.count("from the patcher") == 1
    log = (tmp_path / f"{task.id}.log").read_text()
    assert log.count("one line") == 1


async def test_a_logging_handler_from_an_earlier_task_still_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A handler keeps the stream it was made with, after that task ended."""
    monkeypatch.setattr(horus_logger, "log_directory", tmp_path)
    before = sys.stdout, sys.stderr
    log = logging.getLogger("test_task_log")
    monkeypatch.setattr(log, "propagate", False)

    async def first() -> None:
        log.addHandler(logging.StreamHandler())
        log.warning("from the first")

    async def second() -> None:
        log.warning("from the second")
        # No newline at the end: logged when the task ends.
        cast(logging.StreamHandler[TextIO], log.handlers[0]).stream.write(
            "unfinished"
        )

    try:
        for task_id, body in (("a", first), ("b", second)):
            with running_task(task_id):
                await TaskLogFileMiddleware().wrap(
                    TaskMiddlewareContext(task=_make_task(task_id)), body
                )
    finally:
        log.handlers.clear()

    assert "from the first" in (tmp_path / "a.log").read_text()
    assert "from the second" in (tmp_path / "b.log").read_text()
    assert "unfinished" in (tmp_path / "b.log").read_text()
    assert (sys.stdout, sys.stderr) == before


@pytest.mark.unit
async def test_a_dashboard_pause_shows_the_prompt_and_keeps_the_logs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    While a prompt is up the terminal is the prompt's; the task that asked,
    and one that starts meanwhile, log all they write from then on.
    """
    monkeypatch.setattr(horus_logger, "log_directory", tmp_path)
    terminal = io.StringIO()
    monkeypatch.setattr(sys, "stdout", terminal)
    b_started, answered = asyncio.Event(), asyncio.Event()
    tui = WorkflowTUISubscriber()
    # As in a terminal, where Rich's own redirection would be on.
    tui._console = Console(file=io.StringIO(), force_terminal=True)

    async def asks() -> None:
        sys.stdout.write("a-before\n")
        tui._pause()
        sys.stdout.write("question")
        second = asyncio.create_task(run("b", other))
        await b_started.wait()
        tui._resume()
        answered.set()
        sys.stdout.write("a-after\n")
        await second

    async def other() -> None:
        b_started.set()
        await answered.wait()
        sys.stdout.write("b-after\n")

    async def run(task_id: str, body: Callable[[], Awaitable[None]]) -> None:
        with running_task(task_id):
            await TaskLogFileMiddleware().wrap(
                TaskMiddlewareContext(task=_make_task(task_id)), body
            )

    with tui.live():
        await run("a", asks)

    assert "question" in terminal.getvalue()
    log = (tmp_path / "a.log").read_text()
    assert "a-before" in log
    assert "a-after" in log
    assert "question" not in log
    assert "b-after" in (tmp_path / "b.log").read_text()
    assert sys.stdout is terminal


@pytest.mark.unit
async def test_a_task_that_redirects_stdout_keeps_what_it_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A task that starts meanwhile is captured, and takes none of it."""
    monkeypatch.setattr(horus_logger, "log_directory", tmp_path)
    before = sys.stdout, sys.stderr
    own = io.StringIO()
    redirected, b_done = asyncio.Event(), asyncio.Event()

    async def a() -> None:
        with contextlib.redirect_stdout(own):
            sys.stdout.write("a1\n")
            redirected.set()
            await b_done.wait()
            sys.stdout.write("a2\n")
        sys.stdout.write("a3\n")

    async def b() -> None:
        sys.stdout.write("b1\n")

    async def run(task_id: str, body: Callable[[], Awaitable[None]]) -> None:
        with running_task(task_id):
            await TaskLogFileMiddleware().wrap(
                TaskMiddlewareContext(task=_make_task(task_id)), body
            )

    first = asyncio.create_task(run("a", a))
    await redirected.wait()
    await run("b", b)
    b_done.set()
    await first

    assert own.getvalue() == "a1\na2\n"
    assert "a3" in (tmp_path / "a.log").read_text()
    assert "b1" in (tmp_path / "b.log").read_text()
    assert (sys.stdout, sys.stderr) == before


@pytest.mark.unit
async def test_a_redirect_that_ends_during_a_dashboard_pause_stays_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pause found its stream in place, and must not put it back."""
    monkeypatch.setattr(horus_logger, "log_directory", tmp_path)
    terminal, own = io.StringIO(), io.StringIO()
    monkeypatch.setattr(sys, "stdout", terminal)
    tui = WorkflowTUISubscriber()
    tui._console = Console(file=io.StringIO(), force_terminal=True)

    async def asks() -> None:
        with contextlib.redirect_stdout(own):
            sys.stdout.write("own\n")
            tui._pause()
            sys.stdout.write("question")
        tui._resume()
        sys.stdout.write("after\n")

    with tui.live(), running_task("a"):
        await TaskLogFileMiddleware().wrap(
            TaskMiddlewareContext(task=_make_task("a")), asks
        )

    assert own.getvalue() == "own\n"
    assert "question" in terminal.getvalue()
    assert "after" in (tmp_path / "a.log").read_text()
    assert sys.stdout is terminal


@pytest.mark.unit
async def test_the_dashboard_gives_the_terminal_back_when_it_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Also if the only task ended during a prompt asked outside of it."""
    monkeypatch.setattr(horus_logger, "log_directory", tmp_path)
    terminal = io.StringIO()
    monkeypatch.setattr(sys, "stdout", terminal)
    tui = WorkflowTUISubscriber()
    tui._console = Console(file=io.StringIO(), force_terminal=True)
    started, asked = asyncio.Event(), asyncio.Event()

    async def body() -> None:
        started.set()
        await asked.wait()

    async def run() -> None:
        with running_task("a"):
            await TaskLogFileMiddleware().wrap(
                TaskMiddlewareContext(task=_make_task("a")), body
            )

    with tui.live():
        task = asyncio.create_task(run())
        await started.wait()
        tui._pause()
        asked.set()
        await task
        tui._resume()

    assert sys.stdout is terminal


@pytest.mark.unit
async def test_a_log_that_cannot_be_closed_does_not_fail_the_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full disk makes loguru < 0.8 raise when it closes the file."""
    monkeypatch.setattr(horus_logger, "log_directory", tmp_path)
    remove = logger.remove

    def full(handler_id: int) -> None:
        remove(handler_id)
        raise OSError(27, "File too large")

    monkeypatch.setattr(logger, "remove", full)

    async def body() -> str:
        return "done"

    with running_task("a"):
        result = await TaskLogFileMiddleware().wrap(
            TaskMiddlewareContext(task=_make_task("a")), body
        )

    assert result == "done"


@pytest.mark.unit
@pytest.mark.filterwarnings(
    "ignore::pytest.PytestUnhandledThreadExceptionWarning"
)
async def test_thread_output_reaches_task_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Output and tracebacks from threads started by a task reach its log."""
    monkeypatch.setattr(horus_logger, "log_directory", tmp_path)
    monkeypatch.setattr(threading, "excepthook", threading.__excepthook__)
    task = _make_task("threaded")

    def grandchild() -> None:
        sys.stdout.write("from grandchild thread\n")

    def worker() -> None:
        sys.stdout.write("from child thread\n")
        child = threading.Thread(target=grandchild)
        child.start()
        child.join()
        raise ValueError("child thread failed")

    async def call_next() -> None:
        thread = threading.Thread(target=worker)
        thread.start()
        thread.join()

    with running_task(task.id):
        await TaskLogFileMiddleware().wrap(
            TaskMiddlewareContext(task=task), call_next
        )

    log_text = (tmp_path / f"{task.id}.log").read_text()
    assert "from child thread" in log_text
    assert "from grandchild thread" in log_text
    assert "ValueError: child thread failed" in log_text


@pytest.mark.unit
async def test_thread_pool_output_isolated_per_task_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Shared ThreadPoolExecutor output reaches only the submitting task."""
    monkeypatch.setattr(horus_logger, "log_directory", tmp_path)
    task_a = _make_task("pool_a")
    task_b = _make_task("pool_b")
    ready = asyncio.Event()
    proceed = asyncio.Event()

    with ThreadPoolExecutor(max_workers=2) as pool:

        async def run_a() -> None:
            async def call_next() -> None:
                ready.set()
                await proceed.wait()
                fut = pool.submit(sys.stdout.write, "pool line A\n")
                fut.result()

            with running_task(task_a.id):
                await TaskLogFileMiddleware().wrap(
                    TaskMiddlewareContext(task=task_a), call_next
                )

        async def run_b() -> None:
            await ready.wait()

            async def call_next() -> None:
                proceed.set()
                fut = pool.submit(sys.stdout.write, "pool line B\n")
                fut.result()

            with running_task(task_b.id):
                await TaskLogFileMiddleware().wrap(
                    TaskMiddlewareContext(task=task_b), call_next
                )

        await asyncio.gather(run_a(), run_b())

    log_a = (tmp_path / f"{task_a.id}.log").read_text()
    log_b = (tmp_path / f"{task_b.id}.log").read_text()
    assert "pool line A" in log_a
    assert "pool line B" not in log_a
    assert "pool line B" in log_b
    assert "pool line A" not in log_b
