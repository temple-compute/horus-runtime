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
"""
The Horus target indicates where a task should be dispatched and executed.
"""

import asyncio
import functools
import shlex
import socket
from abc import abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, ClassVar, Self, final
from uuid import uuid4

from pydantic import PrivateAttr, field_validator, model_validator

from horus_runtime.context import current_task_env
from horus_runtime.core.resources import ResourceScope
from horus_runtime.core.target.channel import (
    ChannelProcess,
    JobHandle,
    PollingChannelProcess,
    RemoteDirEntry,
    new_job_dir,
)
from horus_runtime.core.target.exceptions import WorkingDirectoryNotSetError
from horus_runtime.core.task.exceptions import TaskExecutionError
from horus_runtime.core.task.status import TaskStatus
from horus_runtime.i18n import tr as _
from horus_runtime.logging import horus_logger
from horus_runtime.middleware.target import (
    TargetMiddleware,
    TargetMiddlewareContext,
)
from horus_runtime.middleware.target_command import (
    TargetCommandMiddleware,
    TargetCommandMiddlewareContext,
)
from horus_runtime.registry.auto_registry import AutoRegistry

_MIB = 1024 * 1024

STDERR_TAIL = 2000
"""Max characters of a failed command's stderr kept in the error message."""

if TYPE_CHECKING:
    from horus_runtime.core.artifact.base import BaseArtifact
    from horus_runtime.core.artifact.store import CacheMode
    from horus_runtime.core.placement import ResourceCapacity
    from horus_runtime.core.task.base import BaseTask
    from horus_runtime.core.transfer.strategy import BaseTransferStrategy


@functools.cache
def orchestrator_location_id() -> str:
    """
    :attr:`BaseTarget.location_id` of the machine running the orchestrator.

    Deliberately built with the same ``local://{hostname}`` shape that
    ``LocalTarget`` reports, so the two compare equal without either side
    knowing about the other.
    """
    return f"local://{socket.gethostname()}"


class BaseTarget(AutoRegistry, entry_point="target"):
    """
    Base class for task targets. A target describes *where* a task runs
    (local, remote agent, provisioned cloud machine, etc.).
    """

    registry_key: ClassVar[str] = "kind"
    kind: str

    kind_name: ClassVar[str]
    """
    Human-friendly name of this kind of target.
    """

    kind_description: ClassVar[str]
    """
    Human-friendly description of this kind of target.
    """

    working_directory: str | None = None
    """
    Base directory on the target host where per-task working directories are
    created. Left ``None`` until resolved: the workflow fills it in for targets
    co-located with the orchestrator (see
    :meth:`BaseWorkflow._propagate_orchestrator_working_directory`); every
    other target decides for itself what an unset value means via
    :attr:`resolved_working_directory`.
    """

    @model_validator(mode="before")
    @classmethod
    def _reject_ref(cls, data: object) -> object:
        """
        A full target may not also carry ``ref``: it is either a
        ``{ref: <name>}`` or a target, never both.
        """
        if isinstance(data, dict) and "ref" in data:
            raise ValueError(_("A target with 'kind' cannot also have 'ref'."))
        return data

    @field_validator("working_directory")
    @classmethod
    def _strip_trailing_slash(cls, value: str | None) -> str | None:
        """
        Drop trailing ``/`` (``/scratch/x/`` -> ``/scratch/x``; ``/`` stays).

        Paths are built by joining onto this value, so a trailing slash would
        yield ``//`` paths that no longer compare equal to their normalized
        form (e.g. a single-file unpackage turning into ``mv x//f x/f``).
        """
        if value and len(value) > 1:
            return value.rstrip("/") or "/"
        return value

    _task: "BaseTask | None" = PrivateAttr(default=None)
    _task_future: "asyncio.Task[None] | None" = PrivateAttr(default=None)

    _ref: str | None = PrivateAttr(default=None)
    """
    Name under the workflow's ``targets:`` map, set by the workflow when this
    is a named (shared) target; ``None`` for an inline target.
    """

    _uid: str = PrivateAttr(default_factory=lambda: uuid4().hex[:12])
    """
    Minted once per declared target. ``idle_copy`` and map clones share it
    (``model_copy`` is shallow over private attributes).
    """

    @property
    def lease_key(self) -> str:
        """Identity of the declared target, stable across copies."""
        return self._uid

    def __deepcopy__(self, memo: dict[int, Any] | None = None) -> Self:
        """
        A deep copy is a separate machine, so it gets its own ``_uid``.

        A shallow :meth:`idle_copy` is another slot on the same machine.
        """
        copy = super().__deepcopy__(memo)
        copy._uid = uuid4().hex[:12]  # noqa: SLF001
        return copy

    # Lease hooks, driven by the workflow's lease manager
    # (:mod:`horus_runtime.core.lease`). The defaults make a target not
    # releasable: it is never held, drained or released early.

    releasable: ClassVar[bool] = False
    """Whether the lease manager may release this target's machine early."""

    keeps_data_on_release: ClassVar[bool] = False
    """
    Whether outputs stay readable after :meth:`release` (e.g. a cluster's
    shared filesystem), so a release needs no drain and loses nothing.
    """

    @property
    def hold_timeout_s(self) -> float | None:
        """
        Seconds the machine may sit idle while members are still pending
        before it is drained and released. ``None`` for non-releasable.
        """
        return None

    @property
    def member_cap(self) -> int | None:
        """
        Cap on members running at once on this machine (``None``: none).
        Not named ``max_parallel``: a subclass field of that name would be
        shadowed by this property.
        """
        return None

    @property
    def is_live(self) -> bool:
        """Whether the machine exists right now."""
        return False

    @property
    def generation(self) -> int:
        """Incremented once per successful provision of the machine."""
        return 0

    def node_capacity(self) -> "ResourceCapacity | None":
        """The machine's compute capacity, when known before provisioning."""
        return None

    def validate_member(self, task: "BaseTask") -> list[str]:
        """Errors for *task* running on this named target (none by default)."""
        del task
        return []

    def validate_named(self) -> list[str]:
        """Errors for this target being declared under ``targets:``."""
        return []

    def on_ready(self, callback: Callable[[], Awaitable[None]]) -> None:
        """
        Run *callback* once per generation, right after the machine is ready
        and before any member dispatches. A no-op for non-releasable targets.
        """
        del callback

    def fan_out(self, count: int, limit: int) -> bool:
        """
        Offer a map's *count* clones as one batch, at most *limit* running at
        once (``0``: no limit). ``True`` when this target takes it (a Slurm
        job array, say): it queues them together and enforces *limit*
        itself, so the map hands every clone over at once. Clones are copied
        after this call. ``False`` (the default) keeps the map's own cap.
        """
        del count, limit
        return False

    async def release(self, reason: str) -> None:
        """
        Destroy the machine. Idempotent, safe to call concurrently with
        provisioning, raises when the destroy fails. *reason* is one of
        ``done | drained | idle_cap | run_end | abort``.
        """
        del reason

    async def keepalive(self) -> None:
        """
        Called periodically by the lease manager while the machine is live
        (busy or holding), so idle watchdogs and lifetime caps do not fire
        while the run still needs it. Must not raise.
        """

    def emit_node_phase(self, phase: str, **fields: Any) -> None:
        """Publish a lease phase (``holding``, ``busy``, ``draining``, ...)."""
        del phase, fields

    def fallback_transfer(self) -> "BaseTransferStrategy":
        """
        Strategy for moving artifacts from this target when none is
        registered for the ``(source, destination)`` pair.
        """
        # Local import: the generic strategy module imports this one.
        from horus_runtime.core.transfer.generic import (  # noqa: PLC0415
            GenericTransfer,
        )

        return GenericTransfer()

    @property
    def resolved_working_directory(self) -> str:
        """
        The base working directory as a concrete path, resolved at use time.

        ``working_directory`` may be ``None``. The base contract requires it to
        have been set (explicitly or by orchestrator propagation) and raises
        otherwise; targets that can derive a sensible default when it is unset
        (e.g. the local machine's current directory) override this property.

        Raises:
            WorkingDirectoryNotSetError: When ``working_directory`` is ``None``
                and the target does not derive one.
        """
        if self.working_directory is None:
            raise WorkingDirectoryNotSetError(self.kind)
        return self.working_directory

    @property
    @abstractmethod
    def location_id(self) -> str:
        """
        Stable identifier for the physical location this target runs on.
        Two targets with the same ``location_id`` share a filesystem, so no
        artifact transfer is needed between them.

        Implementations should return a URI-like string that is:
        - deterministic across process restarts on the same host/node
        - unique across distinct machines or agent instances

        Examples:
            ``local://hostname``
            ``ssh://user@gpu-box``
            ``horus-agent://agent-42``
        """

    def is_colocated_with(self, other: "BaseTarget") -> bool:
        """
        True when *other* runs in the same place as this target.

        Same place means same :attr:`location_id`, which by that property's
        contract means a shared filesystem and a shared process namespace.
        Callers were already comparing ``location_id`` strings by hand to
        decide whether a transfer is a no-op; this names the comparison so the
        rule lives in one place.
        """
        return self.location_id == other.location_id

    @property
    def is_orchestrator_local(self) -> bool:
        """
        True when this target runs on the machine hosting the orchestrator.

        Derived from :attr:`location_id`, not the target's type, so a new
        local-ish target needs no ``isinstance`` chain updated.
        """
        return self.location_id == orchestrator_location_id()

    async def resource_scope(
        self, task: "BaseTask", process: ChannelProcess | None = None
    ) -> ResourceScope | None:
        """
        Where work dispatched through this target runs, or ``None`` to defer
        to the executor. Override when the target reshapes the execution, as
        a scheduler does by turning a command into a queued job.
        """
        del task, process
        return None

    @property
    def task_or_raise(self) -> "BaseTask":
        """
        Return the task currently running on this target, or raise an error if
        no task is running.
        """
        if self._task is None:
            raise TaskExecutionError(
                _("No task is currently running on this target.")
            )
        return self._task

    def idle_copy(self) -> "Self":
        """
        A copy of this target that is not running anything.

        ``model_copy`` shallow-copies pydantic private attributes, so a plain
        copy would start out pointing at this target's in-flight task and
        future and look busy before it has run anything. Clearing them gives
        the caller a genuinely idle extra slot on the same location -- a valid
        one, since a copy shares this target's class and fields and so shares
        its ``location_id`` (same filesystem, no artifact transfer needed).
        """
        copy = self.model_copy()
        copy._task = None  # noqa: SLF001
        copy._task_future = None  # noqa: SLF001
        return copy

    def bind(self, task: "BaseTask") -> None:
        """Associate *task* with this target ahead of dispatch, so resource-
        aware targets can read ``task.resources`` while provisioning.

        Raises:
            TaskExecutionError: If a task is already running on this target.
        """
        if self._task_future is not None and not self._task_future.done():
            raise TaskExecutionError(
                _("Task '%(task_name)s' is already running on this target.")
                % {"task_name": self._task.name if self._task else "unknown"}
            )
        self._task = task

    @final
    async def dispatch(self, task: "BaseTask") -> None:
        """
        Start executing the given task on this target.
        """
        # Set the task to "PENDING" status before dispatching
        task.status = TaskStatus.PENDING
        await TargetMiddleware.call_with_middleware(
            TargetMiddlewareContext(
                target=self,
                task=task,
            ),
            lambda: self._dispatch(task),
        )

    async def _dispatch(self, task: "BaseTask") -> None:
        """
        Schedule *task* as an ``asyncio.Task`` in the current event loop.

        The task starts executing immediately; call :meth:`wait` to block
        until it finishes.  Override this in subclasses that need a different
        dispatch mechanism (e.g. submitting a remote job).

        Raises:
            TaskExecutionError: If the task is already running on this target.
        """
        self.bind(task)

        # Here _task is always set, so we can cast it
        self._task_future = asyncio.create_task(self.task_or_raise.run())
        horus_logger.log.debug(
            _("Dispatched task '%(task_name)s' to %(kind)s target")
            % {"task_name": task.name, "kind": self.kind}
        )

    async def wait(self) -> None:
        """
        Wait for the task to complete.

        Raises:
            TaskExecutionError: If the task has not been dispatched yet.
        """
        if self._task_future is None:
            raise TaskExecutionError(_("Task has not been dispatched yet."))

        horus_logger.log.debug(
            _(
                "Waiting for task '%(task_name)s' to complete"
                " on %(kind)s target"
            )
            % {
                "task_name": self._task.name if self._task else "unknown",
                "kind": self.kind,
            }
        )
        await self._task_future

    async def cancel(self) -> None:
        """
        Cancel the running task by injecting ``CancelledError`` at its next
        ``await`` point, then wait for it to finish any cleanup.

        Before cancelling the asyncio task, this calls
        :meth:`~horus_runtime.core.executor.base.BaseExecutor.cancel_execution`
        on the task's executor so that executors can terminate any external
        process and avoid leaving orphaned resources.
        """
        if self._task_future is None or self._task_future.done():
            return
        horus_logger.log.debug(
            _("Cancelling task '%(task_name)s' on %(kind)s target")
            % {
                "task_name": self._task.name if self._task else "unknown",
                "kind": self.kind,
            }
        )
        # Stop any container the executor started before we inject
        # CancelledError, so the remote process is terminated even if it
        # never reaches an await point where cancellation would propagate.
        if self._task is not None:
            await self._task.executor.cancel_execution()
        self._task_future.cancel()
        try:
            await self._task_future
        except asyncio.CancelledError:
            pass

    async def get_status(self) -> TaskStatus:
        """
        Get the current status of the task.

        Raises:
            TaskExecutionError: If no task has been dispatched yet.
        """
        if self._task_future is None:
            raise TaskExecutionError(_("Task has not been dispatched yet."))
        return self.task_or_raise.status

    @abstractmethod
    def access_cost(self, artifact: "BaseArtifact") -> float | None:
        """
        Return the estimated cost of reading ``artifact`` from this target,
        or ``None`` if this target cannot access it at all.

        A relative, dimensionless value used to compare sources:

        - ``0.0``   — zero-cost local read (same filesystem, in-memory, …)
        - ``> 0.0`` — accessible but non-free (network, agent API, …)
        - ``None``  — not accessible; transfer required before dispatch

        Must be synchronous and cheap (no I/O).
        """

    async def recover(self) -> bool:
        """
        Attempt to reconnect to a previously dispatched task after
        orchestrator restart. Returns True if recovery succeeded.
        By default, recovery is not supported and this method returns False.
        """
        return False

    def path_on_target(self, artifact: "BaseArtifact") -> str:
        """
        Absolute path where *artifact* lives on **this target's** filesystem.

        The default assumes the artifact is reachable at its own path (same
        filesystem as the orchestrator); targets that copy artifacts elsewhere
        (e.g. SSH) override this to point at the on-host copy.
        """
        return str(artifact.path)

    poll_interval: ClassVar[float] = 1.0
    """
    Seconds between status polls for detached jobs.
    """

    detach_by_default: ClassVar[bool] = True
    """
    Whether :meth:`run_command` detaches when the caller doesn't specify.
    """

    async def run_command(
        self,
        cmd: str,
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        detach: bool | None = None,
        task: "BaseTask | None" = None,
    ) -> ChannelProcess:
        """
        Run *cmd* on the target and return a :class:`.ChannelProcess` handle.

        The command is routed through the ``TargetCommandMiddleware`` chain
        first, so middleware may rewrite it (e.g. wrap it in an instrumentation
        tool) before it is dispatched.

        Executors pass *task* when *cmd* is that task's main command, so a
        target can launch it from the task's definition instead of the
        rendered string.
        """
        # The running task's secrets go under the caller's own variables.
        task_secrets = current_task_env()
        if task_secrets:
            env = {**task_secrets, **(env or {})}
        ctx = TargetCommandMiddlewareContext(
            target=self,
            command=cmd,
            cwd=cwd,
            env=env,
            detach=detach,
            task=task,
        )
        return await TargetCommandMiddleware.call_with_middleware(
            ctx,
            lambda: self._run_command(ctx),
        )

    async def _run_command(
        self, ctx: TargetCommandMiddlewareContext
    ) -> ChannelProcess:
        """
        Dispatch the (possibly rewritten) command from *ctx* to the target.
        """
        detach = ctx.detach
        if detach is None:
            detach = self.detach_by_default
        if not detach:
            return await self.run_command_sync(
                ctx.command, cwd=ctx.cwd, env=ctx.env
            )
        job_dir = new_job_dir(ctx.cwd or self.resolved_working_directory)
        handle = await self.launch(
            ctx.command, cwd=ctx.cwd, env=ctx.env, job_dir=job_dir
        )
        return PollingChannelProcess(self, handle)

    @abstractmethod
    async def run_command_sync(
        self,
        cmd: str,
        *,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
    ) -> ChannelProcess:
        """Run *cmd* synchronously over a live channel (``detach=False``)."""

    @abstractmethod
    async def launch(
        self,
        cmd: str,
        *,
        cwd: str | None,
        env: dict[str, str] | None,
        job_dir: str,
    ) -> JobHandle:
        """Start *cmd* detached from the launching channel; return a handle."""

    @abstractmethod
    async def poll(self, handle: JobHandle) -> int | None:
        """Non-blocking status: ``None`` while running, exit code once done."""

    @abstractmethod
    async def read_output(self, handle: JobHandle) -> tuple[bytes, bytes]:
        """Return the job's captured ``(stdout, stderr)`` so far."""

    @abstractmethod
    async def send_signal(self, handle: JobHandle, sig: int) -> None:
        """Best-effort signal delivery to a detached job (no live channel)."""

    @abstractmethod
    async def put_file(
        self,
        content: bytes | Path,
        remote_path: str,
    ) -> None:
        """
        Write *content* to *remote_path* on the target.

        Args:
            content: Either raw :class:`bytes` or a local
                :class:`~pathlib.Path` whose contents are read and sent.
            remote_path: Destination path on the *target* host.
        """

    @abstractmethod
    async def get_file(self, remote_path: str) -> bytes:
        """
        Read *remote_path* from the target and return its contents as bytes.

        Args:
            remote_path: Path on the *target* host to read.

        Returns:
            The file contents as :class:`bytes`.  Callers decode as needed.
        """

    async def get_file_to(self, remote_path: str, local_path: Path) -> None:
        """
        Copy *remote_path* from the target into the local file *local_path*.

        The default reads the whole file through :meth:`get_file`; targets
        that can stream to disk should override it so large files never sit
        in memory.

        Args:
            remote_path: Path on the *target* host to read.
            local_path: Local file to write.
        """
        local_path.write_bytes(await self.get_file(remote_path))

    async def read_range(
        self, remote_path: str, offset: int, length: int
    ) -> AsyncIterator[bytes]:
        """
        Yield exactly *length* bytes of *remote_path* starting at *offset*.

        The default runs ``dd`` over a shell channel and holds the whole range
        in memory; targets that can seek natively should override it and
        yield bounded chunks.

        Args:
            remote_path: Path on the *target* host to read.
            offset: Start offset in bytes; must be a whole number of MiB.
            length: Number of bytes to read.

        Raises:
            ValueError: If *offset* is not MiB-aligned or *length* is negative.
            TaskExecutionError: If the file ends before *length* bytes.
        """
        if offset < 0 or offset % _MIB or length < 0:
            raise ValueError(
                _("offset must be a non-negative multiple of 1 MiB")
            )
        if length == 0:
            return
        # head -c, not dd count=: dd counts a short read as a whole block.
        cmd = (
            f"dd if={shlex.quote(remote_path)} bs={_MIB} "
            f"skip={offset // _MIB} 2>/dev/null | head -c {length}"
        )
        proc = await self.run_command_sync(cmd)
        out, _stderr = await proc.communicate()
        rc = await proc.wait()
        if rc != 0 or len(out) != length:
            raise TaskExecutionError(
                _("Failed to read '%(path)s' on target (exit code %(rc)s)")
                % {"path": remote_path, "rc": rc}
            )
        yield out

    @abstractmethod
    async def mkdir(self, path: str) -> None:
        """
        Create *path* (and all missing parents) on the target.

        Semantics are equivalent to ``mkdir -p``; no error is raised if the
        directory already exists.

        Args:
            path: Directory path to create on the *target* host.
        """

    @abstractmethod
    async def list_dir(self, path: str) -> list[RemoteDirEntry]:
        """
        List the immediate children of *path* on the target host
        (non-recursive).

        Implementations must use a native, non-shell mechanism (``pathlib``
        locally, SFTP/agent API remotely) and skip symlinks.

        Args:
            path: Directory path on the *target* host to list.

        Returns:
            One :class:`.RemoteDirEntry` per top-level child, or an empty list
            if *path* does not exist or is not a directory.
        """

    async def path_exists(self, path: str) -> bool:
        """
        Whether *path* exists on the target host (file or directory).

        The default probes over a shell channel; targets that can answer
        natively (local filesystem, SFTP, agent API) should override this.
        """
        out = await self.run_command_sync(f"test -e {shlex.quote(path)}")
        return await out.wait() == 0

    async def remove(self, path: str) -> None:
        """
        Remove *path* (file or directory, recursively) on the target host.

        Idempotent: removing a missing path is not an error. The default runs
        over a shell channel; targets that can answer natively should override.
        """
        out = await self.run_command_sync(f"rm -rf {shlex.quote(path)}")
        await out.wait()

    async def path_digest(
        self, path: str, mode: "CacheMode" = "deep"
    ) -> str | None:
        """
        Digest of *path* in cache *mode*, or ``None`` when it cannot be taken
        (see :meth:`.ArtifactStore.digest`). The default hashes over a shell
        channel; targets that can hash natively should override it.

        The file hooks (:meth:`path_digest`, :meth:`pack_folder`,
        :meth:`unpack_folder`, :meth:`move_file`, :meth:`file_size`) raise
        :class:`.OperationRefusedError` when the target refuses the operation.
        """
        # Imported here: the store module imports this one.
        from horus_runtime.core.artifact.store import (  # noqa: PLC0415
            shell_digest,
        )

        return await shell_digest(self, path, mode)

    async def pack_folder(self, src: str, pkg: str) -> None:
        """
        Archive the contents of the folder *src* into the gzipped tarball
        *pkg*. The default runs ``tar`` over a shell channel.
        """
        # Imported here: the folder module imports this one.
        from horus_builtin.artifact.folder import (  # noqa: PLC0415
            tar_pack_command,
        )

        await self._run_checked(tar_pack_command(src, pkg), src)

    async def unpack_folder(self, pkg: str, dest: str) -> None:
        """
        Extract the gzipped tarball *pkg* into the folder *dest*, replacing
        it. The default runs ``tar`` over a shell channel.

        A native override must refuse absolute members, ``..``, links that
        point outside *dest* and device files, and keep the marker and rename
        swap of :func:`~horus_builtin.artifact.folder.tar_unpack_command`, so
        readers of an unchanged *dest* are never disturbed.
        """
        # Imported here: the folder module imports this one.
        from horus_builtin.artifact.folder import (  # noqa: PLC0415
            tar_unpack_command,
        )

        await self._run_checked(tar_unpack_command(pkg, dest), dest)

    async def move_file(self, src: str, dst: str) -> None:
        """
        Move the file *src* to *dst*, replacing it and creating missing
        parents. The default runs ``mv`` over a shell channel.
        """
        parent = shlex.quote(str(PurePosixPath(dst).parent))
        await self._run_checked(
            f"mkdir -p -- {parent} && "
            f"mv -f -- {shlex.quote(src)} {shlex.quote(dst)}",
            dst,
        )

    async def file_size(self, path: str) -> int:
        """
        Size of the file *path* in bytes. The default runs ``wc -c`` over a
        shell channel.
        """
        out = await self._run_checked(f"wc -c < {shlex.quote(path)}", path)
        return int(out)

    async def _run_checked(self, cmd: str, path: str) -> bytes:
        """
        Run *cmd* over a shell channel and return its stdout; raise
        :class:`RuntimeError` with the tail of its stderr when it fails.
        """
        proc = await self.run_command_sync(cmd)
        out, stderr = await proc.communicate()
        rc = await proc.wait()
        if rc != 0:
            msg = _(
                "Command on '%(path)s' failed on target (exit code %(rc)s)"
            ) % {"path": path, "rc": rc}
            tail = stderr.decode(errors="replace").strip()[-STDERR_TAIL:]
            raise RuntimeError(f"{msg}: {tail}" if tail else msg)
        return out
