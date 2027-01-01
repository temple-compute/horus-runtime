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
"""Task middleware that writes a per-task log file as a side-artifact."""

import contextlib
import io
import sys
import threading
from collections.abc import Awaitable, Callable
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from types import FrameType
from typing import Any, ParamSpec, TextIO, TypeVar

from loguru import logger

from horus_builtin.artifact.file import FileArtifact
from horus_runtime.context import current_task_id, running_task
from horus_runtime.logging import horus_logger
from horus_runtime.middleware.task import TaskMiddleware, TaskMiddlewareContext

P = ParamSpec("P")
R = TypeVar("R")

#: Whether this thread is logging a write to stdout or stderr. One for both:
#: a failure of what went to one is reported on the other.
_forwarding = threading.local()

#: Suppress Thread.start inheritance while ThreadPoolExecutor.submit
#: spawns neutral worker threads.
_suppress_thread_inherit = threading.local()


def _set_method(target: object, attr: str, value: object) -> None:
    setattr(target, attr, value)


def _bind_thread_to_task(thread: threading.Thread, task_id: str) -> None:
    """Run *thread*'s body and excepthook under *task_id*."""
    orig_run = thread.run

    def _run_with_task() -> None:
        with running_task(task_id):
            orig_run()

    _set_method(thread, "run", _run_with_task)

    bootstrap_attr = "_bootstrap_inner"
    orig_bootstrap: Callable[[], None] | None = getattr(
        thread, bootstrap_attr, None
    )
    if orig_bootstrap is not None:

        def _bootstrap_with_task() -> None:
            with running_task(task_id):
                orig_bootstrap()

        _set_method(thread, bootstrap_attr, _bootstrap_with_task)


def _written_by_loguru() -> bool:
    """
    Whether the current write comes from a loguru sink or its error report.

    Read from the call stack, so it holds in the thread of a sink with
    ``enqueue=True`` too. ``loguru._logger`` alone does not count: it is also
    on the stack of whatever a ``@logger.catch`` function prints.
    """
    frame: FrameType | None = sys._getframe(1)  # noqa: SLF001
    while frame is not None:
        name = frame.f_globals.get("__name__", "")
        if name.startswith("loguru.") and name != "loguru._logger":
            return True
        frame = frame.f_back
    return False


class _LoguruStream(io.TextIOBase):
    """Forward in-process ``print()``/stdout to loguru, one line at a time.

    ``print()`` writes to ``sys.stdout``, which loguru never sees, so task
    output was missing from the per-task log file. Routing it through loguru
    sends it to the per-task log file *and* keeps it visible on the terminal
    (loguru's own stdout sink), live, instead of swallowing it.

    A write made by loguru, or while it handles one of ours, goes to
    *original*: a sink on this stream, or the report of a failed sink on
    ``sys.stderr``, would otherwise log for ever.
    """

    def __init__(self, original: TextIO, earlier: set[str | None]) -> None:
        self.original = original
        # Tasks running when this took the place of *original*, which may be
        # their own ``redirect_stdout``: what they write still goes there.
        self.earlier = earlier
        # Partial lines, by task: concurrent tasks and their threads share it.
        self._partial: dict[str | None, str] = {}
        self._partial_lock = threading.Lock()

    def write(self, s: str) -> int:
        task_id = current_task_id()
        if (
            # Kept after the capture ended, by a logging handler for one.
            (task_id is None and not _output_capture.active)
            or task_id in self.earlier
            or getattr(_forwarding, "active", False)
            or _written_by_loguru()
        ):
            return self.original.write(s)
        with self._partial_lock:
            *lines, partial = (self._partial.pop(task_id, "") + s).split("\n")
            if partial:
                self._partial[task_id] = partial
        if partial:
            _output_capture.flush_at_exit(self)
        for line in lines:
            self._log(line)
        return len(s)

    def flush(self) -> None:
        with self._partial_lock:
            partial = self._partial.pop(current_task_id(), "")
        if partial:
            self._log(partial)

    def _log(self, line: str) -> None:
        if not line:
            return
        _forwarding.active = True
        try:
            # Tools write progress and chatter to stderr too: not a warning.
            logger.log("INFO", line)
        finally:
            _forwarding.active = False


class _OutputCapture:
    """
    Send ``sys.stdout`` and ``sys.stderr`` to loguru while any task runs.

    They belong to the process, so concurrent tasks share the streams: put in
    place when a task starts and finds others there (it is the first one, or
    another is redirecting its own output), removed by the last to end. A
    redirect per task would leave a finished task's stream in place whenever
    tasks end in another order than the reverse of their start.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running: list[str | None] = []
        self._streams: list[_LoguruStream] = []
        self._orig_thread_start: Callable[[threading.Thread], None] | None = (
            None
        )
        self._wrapped_thread_start: (
            Callable[[threading.Thread], None] | None
        ) = None
        self._orig_pool_submit: Callable[..., Future[Any]] | None = None
        self._wrapped_pool_submit: Callable[..., Future[Any]] | None = None

    @property
    def active(self) -> bool:
        """Whether any task is running."""
        return bool(self._running)

    def flush_at_exit(self, stream: _LoguruStream) -> None:
        """Log what *stream* holds of a task when that task ends."""
        if stream not in self._streams:
            self._streams.append(stream)

    def _install_thread_hooks(self) -> None:
        orig_start = threading.Thread.start
        orig_submit = ThreadPoolExecutor.submit

        def _thread_start(thread: threading.Thread) -> None:
            if not getattr(_suppress_thread_inherit, "active", False):
                task_id = current_task_id()
                if task_id is not None:
                    _bind_thread_to_task(thread, task_id)
            orig_start(thread)

        def _pool_submit(
            executor: ThreadPoolExecutor,
            fn: Callable[P, R],
            /,
            *args: P.args,
            **kwargs: P.kwargs,
        ) -> Future[R]:
            task_id = current_task_id()
            if task_id is not None:

                def _run_in_task(*a: P.args, **kw: P.kwargs) -> R:
                    with running_task(task_id):
                        return fn(*a, **kw)

                target_fn: Callable[P, R] = _run_in_task
            else:
                target_fn = fn
            prev = getattr(_suppress_thread_inherit, "active", False)
            _suppress_thread_inherit.active = True
            try:
                return orig_submit(executor, target_fn, *args, **kwargs)
            finally:
                _suppress_thread_inherit.active = prev

        self._orig_thread_start = orig_start
        self._wrapped_thread_start = _thread_start
        self._orig_pool_submit = orig_submit
        self._wrapped_pool_submit = _pool_submit
        _set_method(threading.Thread, "start", _thread_start)
        _set_method(ThreadPoolExecutor, "submit", _pool_submit)

    def _restore_thread_hooks(self) -> None:
        if (
            self._orig_thread_start is not None
            and threading.Thread.start is self._wrapped_thread_start
        ):
            _set_method(threading.Thread, "start", self._orig_thread_start)
        if (
            self._orig_pool_submit is not None
            and ThreadPoolExecutor.submit is self._wrapped_pool_submit
        ):
            _set_method(ThreadPoolExecutor, "submit", self._orig_pool_submit)
        self._orig_thread_start = None
        self._wrapped_thread_start = None
        self._orig_pool_submit = None
        self._wrapped_pool_submit = None

    def __enter__(self) -> None:
        with self._lock:
            if not self._running:
                self._install_thread_hooks()
            for name in ("stdout", "stderr"):
                current = getattr(sys, name)
                if not isinstance(current, _LoguruStream):
                    current = _LoguruStream(current, set(self._running))
                    setattr(sys, name, current)
                self.flush_at_exit(current)
            self._running.append(current_task_id())

    def __exit__(self, *_exc: object) -> None:
        with self._lock:
            task_id = current_task_id()
            self._running.remove(task_id)
            try:
                for stream in self._streams:
                    stream.earlier.discard(task_id)
                    stream.flush()
            finally:
                if not self._running:
                    self._streams = []
                    self._restore_thread_hooks()
                    # Whoever replaced them since keeps theirs.
                    for name in ("stdout", "stderr"):
                        while isinstance(
                            current := getattr(sys, name), _LoguruStream
                        ):
                            setattr(sys, name, current.original)


_output_capture = _OutputCapture()


class TaskLogFileMiddleware(TaskMiddleware):
    """
    Capture the task's loguru output (plus its stdout/stderr) to its own
    ``<horus_logger.log_directory>/<task.id>.log`` file and register that
    file as a side artifact on the task before it runs (visible to all
    middleware during execution, on success *and* failure).

    Each run of the task starts with an "attempt N" header. The first
    attempt of a workflow run truncates the file; later ones append, so a
    task retried within one run keeps the output of every attempt.
    """

    async def wrap(
        self,
        ctx: TaskMiddlewareContext,
        call_next: Callable[[], Awaitable[R]],
    ) -> R:
        """
        Capture the task's logs to its own file for the duration of the run.
        """
        # Task can be executed remotely, therefore one cannot
        # assume that the task's log file is on the same machine as the
        # executor. For this, we use the orchestrator's logging directory.
        logs_dir = horus_logger.log_directory

        # Create a tmp directory for the task's log file,
        # which will be uploaded as a side artifact.
        # Keyed by id: names are not unique within a workflow.
        safe_name = ctx.task.id.replace("/", "_").replace("\\", "_")

        log_path = logs_dir / f"{safe_name}.log"
        ctx.task._log_attempts += 1  # noqa: SLF001
        _write_attempt_header(log_path, ctx.task._log_attempts)  # noqa: SLF001

        # Add the file to the sink (this creates the file on disk). loguru
        # sinks are global, so only accept records emitted while this task is
        # the current one (``BaseTask.run`` sets it around the middleware
        # chain); otherwise concurrent tasks would write into each other's log.
        # Records bound ``operator_only`` (e.g. a provisioning plugin's raw
        # cloud output) are left out: this file is handed to the task's users.
        task_id = ctx.task.id
        handler_id = logger.add(
            sink=log_path,
            format=horus_logger.format,
            level=horus_logger.level,
            enqueue=False,
            # Tracebacks without frame variable values (see HorusLogger).
            diagnose=False,
            filter=lambda record: (
                current_task_id() == task_id
                and not record["extra"].get("operator_only")
            ),
        )

        # Register the log file as a side artifact up front, while we still own
        # the ordering. Side-product upload runs in another task middleware's
        # ``finally`` whose position in the chain (inner vs outer) is not
        # guaranteed; if it is inner, its ``finally`` fires before ours, so
        # appending here — before the task runs — is the only way to ensure the
        # log is in ``side_artifacts`` when the upload reads it. The file is
        # populated during ``call_next`` (loguru ``enqueue=False`` writes
        # synchronously), so it is non-empty by the time any upload runs.
        log_id = f"{ctx.task.id}_logs"
        if all(a.id != log_id for a in ctx.task.side_artifacts):
            ctx.task.side_artifacts.append(
                FileArtifact(id=log_id, path=log_path)
            )

        # A failure is logged by ``BaseTask.run`` while the task is still
        # current, so it lands in this file before any middleware's cleanup.
        try:
            # The task's print()/stdout and stderr land in its log and stay
            # live on the terminal.
            with _output_capture:
                return await call_next()
        finally:
            # Closing a file that cannot be written raises on loguru < 0.8;
            # the task did not fail for it, and loguru reports the lost writes.
            with contextlib.suppress(OSError):
                logger.remove(handler_id)


def _write_attempt_header(log_path: Path, attempt: int) -> None:
    """Write the "attempt N" line, starting a fresh file on attempt 1."""
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("w" if attempt == 1 else "a", encoding="utf-8") as f:
        f.write(f"--- attempt {attempt} ---\n")
