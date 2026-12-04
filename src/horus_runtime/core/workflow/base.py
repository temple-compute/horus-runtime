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
Base Workflow. The workflow orchestrates an ordered set of tasks, using
artifact existence and integrity to determine which tasks need to run.

Each task declares its output artifacts. A task is skipped if all of its
outputs already exist, because the workflow treats output artifact presence
as proof of prior successful completion. Any task with no declared outputs
always runs unconditionally.

Task ordering and dependency resolution are delegated to the concrete
workflow implementation. For example, :class:`HorusWorkflow` resolves
dependencies from the workflow's explicit edges and executes tasks in
topological (DAG) order, which may differ from the order they are defined.
"""

import asyncio
import os
import re
from abc import abstractmethod
from asyncio import CancelledError
from collections.abc import Awaitable, Callable, Collection, Iterable
from contextlib import nullcontext
from itertools import combinations
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import (
    TYPE_CHECKING,
    Any,
    ClassVar,
    Literal,
    NamedTuple,
    Self,
    final,
)
from uuid import UUID, uuid4

import yaml
from pydantic import (
    Field,
    PrivateAttr,
    ValidationInfo,
    field_validator,
    model_validator,
)

from horus_builtin.workflow.branch import BranchRouter, branch_task
from horus_builtin.workflow.dag import (
    CyclicDependencyError,
    build_dependencies,
    topological_sort,
    would_create_cycle,
)
from horus_builtin.workflow.loop import (
    LoopController,
    loop_task,
    lower_loop_entry,
)
from horus_builtin.workflow.subworkflow.lowering import lower_subworkflow_entry
from horus_runtime.context import HorusContext, current_task_id
from horus_runtime.core.artifact.base import BaseArtifact
from horus_runtime.core.artifact.store import (
    CACHE_MODES,
    MAX_CONCURRENT_DIGESTS,
    ArtifactStore,
    CacheMode,
    digest_mode,
)
from horus_runtime.core.lease import LeaseManager
from horus_runtime.core.placement import PlacementManager, ResourceCapacity
from horus_runtime.core.target.base import BaseTarget
from horus_runtime.core.task.base import BaseTask
from horus_runtime.core.task.exceptions import (
    SelfCancelledError,
    TargetLostError,
)
from horus_runtime.core.transfer.events import TransferEvent, transfer_scope
from horus_runtime.core.transfer.exceptions import (
    OrchestratorTargetNotSetError,
)
from horus_runtime.core.transfer.strategy import BaseTransferStrategy
from horus_runtime.core.workflow.edge import WorkflowEdge
from horus_runtime.core.workflow.exceptions import (
    ArtifactIdsAreNotUniqueError,
    ArtifactLostError,
    CacheModeError,
    DuplicateEdgeTargetError,
    OneWorkflowAtATimeError,
    OverlappingOutputPathsError,
    SharedInputOutputIdError,
    SharedTargetError,
    TaskIdsAreNotUniqueError,
    UnknownEdgeEndpointError,
)
from horus_runtime.core.workflow.status import WorkflowStatus
from horus_runtime.core.workflow.targets import resolve_target_refs
from horus_runtime.i18n import tr as _
from horus_runtime.logging import horus_logger
from horus_runtime.middleware.workflow import (
    WorkflowMiddleware,
    WorkflowMiddlewareContext,
)
from horus_runtime.registry.auto_registry import AutoRegistry
from horus_runtime.secrets import iter_secret_fields, redact

if TYPE_CHECKING:
    from horus_builtin.workflow.subworkflow.expander import SubworkflowExpander


MAX_CONCURRENT_INPUT_TRANSFERS = 4
"""
How many of one task's inputs :meth:`BaseWorkflow.transfer_artifacts` pulls
at once: enough to overlap per-transfer latency (a round trip, a remote
pack) without flooding the source or the link.
"""

STAGED_INPUTS = ".horus_in"
"""
Folder under a consumer target's working directory that inputs copied from
another machine land in, so they never share a path with a task's working
directory (``<wd>/<task id>/...``).
"""


class EdgeSource(NamedTuple):
    """
    Where a consumer input is sourced from, resolved from the workflow edges.

    ``target`` is the producer task's target, or ``None`` for a root source
    (which comes from the orchestrator). ``artifact`` is the producing
    artifact (a task output or a root artifact); it carries the id the data is
    stored under, which differs from the consumer input id. ``task_id`` is
    the producer task's id, or ``None`` for a root source. ``report`` is
    ``False`` for internal hand-offs that are not workflow edges (e.g. a map
    task feeding its clones), whose transfers emit no
    :class:`TransferEvent`. ``digest`` is the output's content digest, as
    :meth:`ArtifactStore.digest` would compute it, when it is known without
    reading the bytes (e.g. a cached output kept in storage);
    :meth:`BaseWorkflow.source_digests` uses it as is when it was taken in
    the consumer's cache mode (its prefix says which, see
    :func:`digest_mode`), and reads the source otherwise. ``into`` is
    the folder a copy from another machine lands in, instead of
    :data:`STAGED_INPUTS` under the consumer target's working directory: a
    copy lands at ``<folder>/<name>``, so two inputs that share a name need
    two folders.
    """

    target: BaseTarget | None
    artifact: BaseArtifact | None
    task_id: str | None = None
    report: bool = True
    digest: str | None = None
    into: str | None = None


class BaseWorkflow(AutoRegistry, entry_point="workflow"):
    """
    Orchestrates an ordered collection of tasks.
    """

    registry_key: ClassVar[str] = "kind"

    kind: str
    """
    The 'kind' field is used to identify the specific type of workflow.
    """

    kind_name: ClassVar[str] = "BaseWorkflow"
    """
    Human-readable name for this workflow type, used in the UI.
    """

    kind_description: ClassVar[str] = _("Horus base workflow")
    """
    Description of this workflow type, used in the UI.
    """

    id: UUID = Field(default_factory=uuid4)
    """
    Unique identifier for this workflow instance.
    """

    name: str = Field(min_length=1, pattern=r"^[^\x00-\x1f\x7f]+$")
    """
    Human-readable name for this workflow.

    Only used for display and log messages, never as a path, so the pattern
    only excludes control characters. Real names carry punctuation --
    "MD Setup - Protein-Ligand Complex (3HTB + JZ4)", "p38a / Imatinib" --
    and an alphanumeric-only rule rejected most of the Pantheon library.

    Anything deriving a filename from this must sanitise it itself; a name is
    free text and may contain path separators.
    """

    workflow_slug: str | None = None
    """
    Filesystem-safe, caller-assigned identifier for this workflow, distinct
    from :attr:`name`. Populated from the stored workflow's slug when a
    snapshot is validated into a ``BaseWorkflow`` instance; ``None`` when a
    workflow is built without one (e.g. from a bare YAML document).
    """

    run_scope: str | None = None
    """
    Opaque, caller-set relative path fragment nested under a non-co-located
    target's own working directory when anchoring tasks (see
    :meth:`_anchor_task`). This class does not interpret its contents -- a
    caller such as the orchestrator composes it (e.g. ``f"{workflow_slug}/
    {run_id}"``) and assigns it before :meth:`run`. Transient: never part of
    a persisted snapshot's meaning, only ever read fresh at anchor time.
    """

    targets: dict[str, BaseTarget] = Field(default_factory=dict)
    """
    Named targets shared by tasks. A task whose ``target`` is
    ``{ref: <name>}`` runs on the one instance declared here (or in an
    enclosing workflow's ``targets:``, for a subworkflow body), so tasks with
    the same ref share one machine.
    """

    tasks: list[BaseTask] = Field(
        default_factory=list,
    )
    """
    List of task instances.
    """

    artifacts: list[BaseArtifact] = Field(
        default_factory=list,
    )
    """
    Standalone root artifacts (no producer task). Tasks can reference these
    by connecting their input artifact IDs to a root artifact's ID.
    """

    edges: list[WorkflowEdge] = Field(
        default_factory=list,
    )
    """
    Explicit connections between producer outputs and consumer inputs. These
    are the sole source of truth for the DAG and the artifact transfer sources.
    A workflow with no edges has independent tasks (no dependencies).
    """

    orchestrator_target: BaseTarget | None = None
    """
    The target that represents the orchestrator (the machine running the
    workflow itself). Used as the transfer source for root input artifacts:
    those not produced by any upstream task. Must be set when the workflow
    dispatches tasks to remote targets that cannot directly access local
    artifacts.
    """

    status: WorkflowStatus = WorkflowStatus.IDLE
    """
    Current execution state of the workflow. Updated automatically by
    ``run()``; do not set manually.
    """

    max_concurrency: int | None = Field(default=None, ge=0)
    """
    Upper bound on the number of tasks the scheduler dispatches at once.
    ``None`` (the default) applies a conservative built-in cap (see
    ``horus_builtin.workflow.scheduler.DEFAULT_MAX_CONCURRENCY``) rather than
    dispatching every ready task at once; ``0`` means no limit. Set this
    explicitly to raise or lower that cap (e.g. a shared machine with
    limited CPUs, or a DAG known to be safe running fully in parallel).
    """

    capacity: dict[str, ResourceCapacity] | None = None
    """
    Optional, opt-in compute capacity declared per ``location_id`` (see
    :attr:`~horus_runtime.core.target.base.BaseTarget.location_id`). When
    set, the scheduler gates dispatch of any ready task that declares
    ``resources`` so concurrent tasks sharing a location never request more
    of a dimension than is available there (e.g. at most 2 GPU-requesting
    tasks running at once on a location capped at ``gpus=2``).

    ``None`` (the default) or an empty map means no capacity is declared
    anywhere: every task dispatches exactly as it did before this field
    existed, governed only by ``max_concurrency``. A location absent from
    the map, or a task with ``resources=None``, is likewise never gated.
    """

    failure_policy: Literal["fail_fast", "continue"] = "fail_fast"
    """
    How the scheduler reacts to a task failure.

    - ``"fail_fast"`` (the default): the first task to fail cancels every
      other task still in flight and the run stops immediately, matching the
      runtime's historical behavior.
    - ``"continue"``: a failed task does not abort the run. Its descendants
      are never dispatched (they end ``SKIPPED`` with
      ``SkipReason.UPSTREAM_FAILED``), but every other branch of the DAG
      keeps running to completion, and a map's clones run independently of
      each other. Once
      nothing more can run, the workflow still ends ``FAILED`` if any task
      failed, naming every failed task.

    Either way a task failure always results in a ``FAILED`` workflow; the
    policy only controls how much of the DAG gets to run first.
    """

    cache: CacheMode = "deep"
    """
    How tasks fingerprint their inputs to decide whether they are complete,
    unless a task sets its own ``cache``.

    - ``"deep"`` (the default): hash every byte of every input.
    - ``"fast"``: hash each file's path, size and whole-second mtime, and the
      content of files under 1 MiB, so big inputs are never read. A same-size
      rewrite within the same second is missed (a false hit); a ``touch`` or
      a copy that drops mtimes re-runs the task (a false miss).

    Switching a task's mode re-runs it once.
    """

    @field_validator("cache", mode="before")
    @classmethod
    def _check_cache(cls, value: object) -> object:
        """Reject an unknown mode with a translated message."""
        if value is not None and value not in CACHE_MODES:
            raise CacheModeError(value)
        return value

    _base_directory: Path | None = PrivateAttr(default=None)
    """
    Directory relative paths are anchored to (the run directory and, through
    it, artifact paths and logs). Set to the workflow YAML's folder by
    :meth:`from_yaml`; ``None`` for programmatically-built workflows, which
    fall back to the process CWD. Runtime-only state, not serialized.
    """

    _source_path: Path | None = PrivateAttr(default=None)
    """
    The workflow file this instance was loaded from, set by
    :meth:`from_yaml`. ``None`` for a programmatically-built workflow or
    one validated from a snapshot, neither of which has a file. Runtime-only
    state, not serialized. Read it through :attr:`source_path`.
    """

    _implicit_task_deps: dict[str, set[str]] = PrivateAttr(
        default_factory=dict
    )
    """
    Runtime-only ordering dependencies not expressed by any edge:
    ``new_task_id -> {creator_task_id}``. Populated when
    :meth:`add_task`/:meth:`expand` is called from inside a running task and
    the new task has no incoming task edge of its own — it is gated behind its
    creator so a task generated mid-run (e.g. by a ``plan`` step expanding the
    DAG) runs after the step that created it, without the caller having to
    invent a placeholder edge. Merged into the scheduler's dependency map
    (see :func:`horus_builtin.workflow.scheduler.run_schedule`) alongside the
    edge-derived deps. Never serialized.
    """

    _revision: int = PrivateAttr(default=0)
    """
    Monotonically increasing counter for the workflow's DAG structure
    (tasks/edges/artifacts). Bumped by :meth:`add_task`, :meth:`add_edge`,
    :meth:`add_artifact` and :meth:`expand` whenever the graph mutates
    mid-run (e.g. a dynamic fan-out/map/loop expansion), so the scheduler's
    cached source map (see :meth:`cached_source_map`) picks up the change
    without any changes to the scheduler itself.
    """

    _relocations: dict[tuple[str, str], EdgeSource] = PrivateAttr(
        default_factory=dict
    )
    """
    ``(producer task id, output id) -> new source`` for outputs moved off
    their producer's machine before it was released (see
    :meth:`relocate_output`). Consulted by :meth:`_build_source_map`.
    """

    _digests: dict[
        tuple[str, int, str, CacheMode], "asyncio.Future[str | None]"
    ] = PrivateAttr(default_factory=dict)
    """
    This run's input digests by (location id, machine generation, path on
    target, mode); see :meth:`digest`.
    """

    _ran: set[str] = PrivateAttr(default_factory=set)
    """Ids of the tasks that executed in this run; see :meth:`producer_ran`."""

    _ran_sources: tuple[int, dict[tuple[str, str], EdgeSource]] | None = (
        PrivateAttr(default=None)
    )
    """The source map :meth:`producer_ran` reads, rebuilt on a revision."""

    _leases: LeaseManager | None = PrivateAttr(default=None)
    """Backing store for :attr:`leases`."""

    _placement: PlacementManager | None = PrivateAttr(default=None)
    """
    Lazily-constructed, shared :class:`~horus_runtime.core.placement.
    PlacementManager` for this workflow instance. Backing store for
    :attr:`placement`.
    """

    @property
    def placement(self) -> PlacementManager:
        """
        The single :class:`~horus_runtime.core.placement.PlacementManager`
        for this workflow run, built from :attr:`capacity` on first access.

        Shared by the scheduler and every composite task that dispatches its
        own sub-tasks (e.g. a ``horus_map`` task awaiting its clones), so
        capacity accounting for a given ``location_id`` stays global across
        the whole run rather than being reset per dispatcher.
        """
        if self._placement is None:
            self._placement = PlacementManager(self.capacity)
        return self._placement

    @property
    def leases(self) -> LeaseManager:
        """
        The single :class:`~horus_runtime.core.lease.LeaseManager` for this
        workflow run, which releases shared machines once nothing needs them.
        """
        if self._leases is None:
            self._leases = LeaseManager(self)
        return self._leases

    def relocate_output(
        self, task_id: str, output_id: str, source: EdgeSource
    ) -> None:
        """
        Record that output *output_id* of *task_id* now lives at *source*
        (e.g. evacuated before its machine was released), so consumers that
        have not pulled it yet read it from there.
        """
        self._relocations[(task_id, output_id)] = source
        self._revision += 1

    def clear_relocations(self) -> None:
        """Forget every :meth:`relocate_output` (at the end of a run)."""
        if self._relocations:
            self._relocations.clear()
            self._revision += 1

    def cache_mode(self, task: BaseTask) -> CacheMode:
        """*task*'s cache mode: its own, else this workflow's."""
        return task.cache or self.cache

    @staticmethod
    def _digest_key(
        target: BaseTarget, artifact: BaseArtifact, mode: CacheMode
    ) -> tuple[str, int, str, CacheMode]:
        """The :attr:`_digests` key of *artifact* on *target* in *mode*."""
        path = PurePosixPath(target.path_on_target(artifact))
        return (target.location_id, target.generation, str(path), mode)

    async def digest(
        self, target: BaseTarget, artifact: BaseArtifact, mode: CacheMode
    ) -> str | None:
        """
        ``ArtifactStore(target).digest(artifact, mode)``, taken once per run:
        concurrent callers share one, and a ``None`` or an error is never
        kept. Outside a run nothing is cached.
        """
        if self.status is not WorkflowStatus.RUNNING:
            return await ArtifactStore(target).digest(artifact, mode)
        key = self._digest_key(target, artifact, mode)
        while (pending := self._digests.get(key)) is not None:
            try:
                return await asyncio.shield(pending)
            except CancelledError:
                # The digest we waited on failed: take our own unless we
                # were the one cancelled.
                task = asyncio.current_task()
                if task is None or task.cancelling():
                    raise
        pending = asyncio.get_running_loop().create_future()
        self._digests[key] = pending
        value = None
        try:
            value = await ArtifactStore(target).digest(artifact, mode)
            pending.set_result(value)
            return value
        finally:
            # No-op once done; after an error it wakes waiters to retry.
            pending.cancel()
            if value is None and self._digests.get(key) is pending:
                del self._digests[key]

    def seed_digest(
        self,
        target: BaseTarget,
        artifact: BaseArtifact,
        mode: CacheMode,
        digest: str,
    ) -> None:
        """
        Record *digest* as this run's digest of *artifact* on *target* in
        *mode*, without reading it. A no-op outside a run.
        """
        if self.status is not WorkflowStatus.RUNNING:
            return
        future: asyncio.Future[str | None]
        future = asyncio.get_running_loop().create_future()
        future.set_result(digest)
        self._digests[self._digest_key(target, artifact, mode)] = future

    def forget_digests(self, target: BaseTarget, paths: Iterable[str]) -> None:
        """
        Drop the digests at, under or above *paths* at *target*'s location,
        in every machine generation and mode: something is about to write
        there.
        """
        drop = [PurePosixPath(p) for p in paths]
        if not drop:
            return
        location = target.location_id
        # At or above a dropped path, else under one.
        above = {str(a) for p in drop for a in (p, *p.parents)}
        under = tuple(str(p).rstrip("/") + "/" for p in drop)
        # shortcut: a linear scan per dispatch (~1-2 ms at 10k entries),
        # index by location and sorted path if maps pass 10k slots.
        stale = [
            key
            for key in self._digests
            if key[0] == location
            and (key[2] in above or key[2].startswith(under))
        ]
        for key in stale:
            del self._digests[key]

    def mark_ran(self, task: BaseTask) -> None:
        """Record that *task* executes in this run. A no-op outside a run."""
        if self.status is WorkflowStatus.RUNNING:
            self._ran.add(task.id)

    def producer_ran(self, task: BaseTask) -> bool:
        """
        Whether *task* is in ``fast`` mode and reads an input whose producer
        executed in this run. A rewrite of the same size in the same second
        keeps the fast digest, so such an input counts as changed. Always
        ``False`` in ``deep``, which reads the content.
        """
        if not self._ran or self.cache_mode(task) != "fast":
            return False
        producers = task._input_producers  # noqa: SLF001
        if producers is None:
            self._ran_sources = self.cached_source_map(self._ran_sources)
            sources = self._ran_sources[1]
            producers = {}
            for artifact in task.fingerprinted_inputs:
                source = sources.get((task.id, artifact.id))
                producers[artifact.id] = (
                    source.task_id if source is not None else None
                )
        return any(
            producers.get(artifact.id) in self._ran
            for artifact in task.fingerprinted_inputs
        )

    # Defined before the lowering hooks below so it runs after them (pydantic
    # runs "before" validators in reverse definition order): every entry is
    # then in its native `kind:` form.
    @model_validator(mode="before")
    @classmethod
    def _resolve_target_refs(
        cls, data: object, info: ValidationInfo
    ) -> object:
        """
        Build ``targets:`` into named instances and replace every task's
        ``{ref: <name>}`` with the instance it names (see
        :func:`horus_runtime.core.workflow.targets.resolve_target_refs`).
        ``info.context["target_scope"]`` may carry enclosing targets.
        """
        if not isinstance(data, dict):
            return data
        scope = (info.context or {}).get("target_scope")
        return resolve_target_refs(data, scope)

    @model_validator(mode="after")
    def _check_shared_targets(self) -> Self:
        """
        Let each named target reject its own configuration and the tasks
        that reference it (e.g. a GPU task on a machine without GPUs).
        """
        errors = [
            error
            for target in self.targets.values()
            for error in target.validate_named()
        ]
        # getattr: covers refs to an enclosing workflow's targets too, and
        # tolerates spec'd mocks standing in for targets.
        errors += [
            error
            for task in self.tasks
            if getattr(task.target, "_ref", None) is not None
            for error in task.target.validate_member(task)
        ]
        if errors:
            raise SharedTargetError(errors)
        return self

    @model_validator(mode="before")
    @classmethod
    def _lower_subworkflow_tasks(cls, data: object) -> object:
        """
        Lower any task carrying a ``sub:`` block into a ``subworkflow``
        task, before normal per-task ``kind``-discriminated parsing runs.

        See :func:`horus_builtin.workflow.subworkflow.
        lower_subworkflow_entry`. Unlike the ``map:``/``loop:`` lowerings
        this one also rewrites ``data["edges"]``: every parent edge
        touching a lowered subworkflow is forced to ``transfer=False``,
        because the expander re-emits the data-carrying edge onto the real
        inlined producer/consumer at run time and two ``transfer=True``
        edges on one input are rejected. This hook is the only place
        holding both the task list and the edge list.

        A no-op for workflows with no ``sub:`` tasks, including
        already-lowered, round-tripped ones (``to_yaml`` dumps a
        :class:`SubworkflowExpander` in its native ``kind: subworkflow``
        form, not back into ``sub:`` block syntax) and direct Python
        construction with real task objects.
        """
        if not isinstance(data, dict):
            return data
        tasks = data.get("tasks")
        if not isinstance(tasks, list):
            return data
        lowered_ids = {
            t["id"]
            for t in tasks
            if isinstance(t, dict) and "sub" in t and "id" in t
        }
        if not lowered_ids:
            return data

        new_tasks: list[object] = [
            lower_subworkflow_entry(entry)
            if isinstance(entry, dict) and "sub" in entry
            else entry
            for entry in tasks
        ]

        def _force_ordering(edge: object) -> object:
            if isinstance(edge, dict) and (
                edge.get("source") in lowered_ids
                or edge.get("target") in lowered_ids
            ):
                return {**edge, "transfer": False}
            return edge

        new_edges: list[object] = [
            _force_ordering(edge) for edge in data.get("edges") or []
        ]

        return {**data, "tasks": new_tasks, "edges": new_edges}

    def subworkflow(
        self,
        *,
        id: str,
        body: "BaseWorkflow | dict[str, Any]",
        port_overrides: dict[str, str] | None = None,
        max_depth: int | None = None,
        name: str | None = None,
        target: BaseTarget | None = None,
    ) -> "SubworkflowExpander":
        """
        Append a subworkflow (inlined child workflow) task to this workflow.

        Thin delegate to
        :func:`horus_builtin.workflow.subworkflow.expander.subworkflow_task`;
        see its docstring for the full parameter reference. Equivalent to
        authoring a ``sub:`` block in YAML.
        """
        # Local import: `.expander` needs the real `BaseWorkflow` (its
        # `body` field needs the actual class, not a forward ref), so this
        # module cannot import it at the top without a cycle. Everything
        # else in the `subworkflow` package (errors/ports/lowering) needs
        # no such import and is imported at the top, safely.
        from horus_builtin.workflow.subworkflow.expander import (  # noqa: PLC0415
            subworkflow_task,
        )

        return subworkflow_task(
            self,
            id=id,
            body=body,
            port_overrides=port_overrides,
            max_depth=max_depth,
            name=name,
            target=target,
        )

    @model_validator(mode="before")
    @classmethod
    def _lower_loop_tasks(cls, data: object) -> object:
        """
        Lower any task carrying a ``loop:`` block into a ``loop_controller``
        task, before normal per-task ``kind``-discriminated parsing runs.

        See :func:`horus_builtin.workflow.loop.lower_loop_entry`. A no-op
        for workflows with no ``loop:`` tasks, including already-lowered,
        round-tripped ones (``to_yaml`` dumps a ``LoopController`` in its
        native ``kind: loop_controller`` form, not back into ``loop:``
        block syntax) and direct Python construction with real task
        objects.
        """
        if not isinstance(data, dict):
            return data
        tasks = data.get("tasks")
        if not isinstance(tasks, list):
            return data
        if not any(isinstance(t, dict) and "loop" in t for t in tasks):
            return data

        new_tasks: list[object] = [
            lower_loop_entry(entry)
            if isinstance(entry, dict) and "loop" in entry
            else entry
            for entry in tasks
        ]

        return {**data, "tasks": new_tasks}

    def loop(
        self,
        *,
        id: str,
        body: BaseTask,
        until: str,
        max_iterations: int,
        index_input: str | None = None,
        name: str | None = None,
        target: BaseTarget | None = None,
    ) -> LoopController:
        """
        Append a declarative conditional-repeat loop task to this workflow.

        Thin delegate to :func:`horus_builtin.workflow.loop.loop_task`; see
        its docstring for the full parameter reference. Equivalent to
        authoring a ``loop:`` block in YAML (see
        :func:`horus_builtin.workflow.loop.lower_loop_entry`).
        """
        return loop_task(
            self,
            id=id,
            body=body,
            until=until,
            max_iterations=max_iterations,
            index_input=index_input,
            name=name,
            target=target,
        )

    def branch(
        self,
        *,
        id: str,
        func: Callable[..., str | list[str]],
        routes: list[str],
        name: str | None = None,
        target: BaseTarget | None = None,
    ) -> BranchRouter:
        """
        Append a switch-style branch (a router task plus one gated edge per
        route) to this workflow.

        Thin delegate to :func:`horus_builtin.workflow.branch.branch_task`;
        see its docstring for the full parameter reference. There is no
        equivalent YAML block, because a branch lowers to conditioned edges,
        which YAML can already author directly (see the module docstring of
        :mod:`horus_builtin.workflow.branch`).
        """
        return branch_task(
            self,
            id=id,
            func=func,
            routes=routes,
            name=name,
            target=target,
        )

    @staticmethod
    def _assert_unique_task_ids(tasks: list[BaseTask]) -> None:
        """
        Raise :exc:`TaskIdsAreNotUniqueError` if any two tasks in *tasks*
        share an id. Shared by the construction-time validator
        (:meth:`check_unique_task_ids`) and the incremental mutators
        (:meth:`add_task`, :meth:`expand`) so both paths enforce the same
        rule.
        """
        seen_ids: set[str] = set()
        for task in tasks:
            if task.id in seen_ids:
                raise TaskIdsAreNotUniqueError(task.id)
            seen_ids.add(task.id)

    @staticmethod
    def _assert_unique_artifact_ids(artifacts: list[BaseArtifact]) -> None:
        """
        Raise :exc:`ArtifactIdsAreNotUniqueError` if any two artifacts in
        *artifacts* share an id. Shared by the construction-time validator
        (:meth:`check_unique_artifact_ids`) and the incremental mutators
        (:meth:`add_artifact`, :meth:`add_task`, :meth:`expand`) so both
        paths enforce the same rule.
        """
        seen_ids: set[str] = set()
        for artifact in artifacts:
            if artifact.id in seen_ids:
                raise ArtifactIdsAreNotUniqueError(artifact.id)
            seen_ids.add(artifact.id)

    @classmethod
    def _assert_task_artifact_ids(cls, task: BaseTask) -> None:
        """
        Raise unless *task*'s output ids and input ids are each unique and
        no id is both an input and an output. Command substitution keys both
        sides by id, so a shared id would silently resolve to the output.
        A task that substitutes no ids (a subworkflow) may share them.
        Shared by :meth:`check_unique_artifact_ids` and the incremental
        mutators (:meth:`add_task`, :meth:`expand`).
        """
        cls._assert_unique_artifact_ids(task.outputs)
        cls._assert_unique_artifact_ids(task.inputs)
        if not task.substitutes_ids:
            return
        shared = {a.id for a in task.inputs} & {a.id for a in task.outputs}
        if shared:
            raise SharedInputOutputIdError(task.id, sorted(shared))

    @model_validator(mode="after")
    def check_unique_task_ids(self) -> Self:
        """
        Validates that all tasks have unique ids. This is required for correct
        dependency resolution and execution.
        """
        self._assert_unique_task_ids(self.tasks)
        return self

    @model_validator(mode="after")
    def check_unique_artifact_ids(self) -> Self:
        """
        Validates artifact id uniqueness where edge resolution requires it:
        output ids and input ids must each be unique *within each task* and
        never shared between a task's inputs and outputs, and root artifact
        ids unique among roots. Output ids may repeat across tasks, edges
        resolve on ``(task id, output id)`` and task ids are unique, so the
        same reusable task can be placed more than once, as long as each
        placement writes its own output paths.
        """
        # Root artifacts must have unique ids across the workflow.
        self._assert_unique_artifact_ids(self.artifacts)

        # Within each task: unique outputs, unique inputs, none shared.
        for task in self.tasks:
            self._assert_task_artifact_ids(task)

        return self

    @staticmethod
    def _expanded_from(task: BaseTask, owner: BaseTask) -> bool:
        """
        Whether *owner* is an expander and *task* one of the tasks it
        derived: a map clone (``m[0]``), loop iteration (``l#1``), loop
        checker (``l~1``) or subworkflow child (``s/x``).
        """
        mark = task.id[len(owner.id) : len(owner.id) + 1]
        return task.id.startswith(owner.id) and mark in owner.derived_id_marks

    @model_validator(mode="after")
    def check_output_paths_disjoint(self) -> Self:
        """
        Validates that no two tasks write the same output path, or one
        inside the other's. A folder's digest covers every file under it, so
        another task writing into it changes the digest between runs and
        breaks incremental skipping.

        Allowed: outputs of one task, an expanded task inside its owner's
        folder (a map slot), and an in-place task whose output path is one
        of its own input paths.
        """
        self._assert_output_paths_disjoint(self.tasks)
        return self

    @classmethod
    def _assert_output_paths_disjoint(cls, tasks: list[BaseTask]) -> None:
        """
        Raise :exc:`OverlappingOutputPathsError` if two of *tasks* write the
        same or nested output paths. Shared by
        :meth:`check_output_paths_disjoint` and :meth:`expand`.
        """

        def key(artifact: BaseArtifact) -> Path:
            return Path(
                os.path.normpath(artifact.declared_path or artifact.path)
            )

        owners: dict[Path, list[BaseTask]] = {}
        for task in tasks:
            for output in task.outputs:
                owners.setdefault(key(output), []).append(task)

        def related(a: BaseTask, b: BaseTask) -> bool:
            return (
                a.id == b.id
                or cls._expanded_from(a, b)
                or cls._expanded_from(b, a)
            )

        def in_place(task: BaseTask, path: Path) -> bool:
            return any(key(i) == path for i in task.inputs)

        for path, writers in owners.items():
            for a, b in combinations(writers, 2):
                shared_ok = (
                    related(a, b) or in_place(a, path) or in_place(b, path)
                )
                if not shared_ok:
                    raise OverlappingOutputPathsError(
                        a.id, str(path), b.id, str(path)
                    )
            for parent in path.parents:
                for outer in owners.get(parent, ()):
                    for inner in writers:
                        if not related(outer, inner):
                            raise OverlappingOutputPathsError(
                                outer.id, str(parent), inner.id, str(path)
                            )

    @staticmethod
    def _assert_edge_target_resolves(
        edge: WorkflowEdge,
        task_inputs: dict[str, set[str]],
    ) -> None:
        """
        Raise :exc:`UnknownEdgeEndpointError` unless *edge* targets a real
        task and one of its declared input ids. Shared by
        :meth:`check_edges_resolve`, :meth:`add_edge`, and :meth:`expand`.

        An edge naming no artifacts only has to target a real task: it exists
        to order tasks that may declare no inputs at all.
        """
        if edge.target not in task_inputs:
            raise UnknownEdgeEndpointError("target task", edge.target)
        if edge.target_input is None:
            return
        if edge.target_input not in task_inputs[edge.target]:
            raise UnknownEdgeEndpointError("target input", edge.target_input)

    @staticmethod
    def _assert_edge_source_resolves(
        edge: WorkflowEdge,
        task_outputs: dict[str, set[str]],
        root_ids: set[str],
    ) -> None:
        """
        Raise :exc:`UnknownEdgeEndpointError` unless *edge* sources a real
        task output, or a root artifact via the ``artifact-<rootId>``
        convention. Shared by :meth:`check_edges_resolve`, :meth:`add_edge`,
        and :meth:`expand`.

        An edge naming no artifacts only has to source a real task: it exists
        to order tasks that may declare no outputs at all. A root artifact is
        not a task and so has nothing to order against, which leaves it
        rejected by the final branch.
        """
        if edge.source in task_outputs:
            if (
                edge.source_output is not None
                and edge.source_output not in task_outputs[edge.source]
            ):
                raise UnknownEdgeEndpointError(
                    "source output", edge.source_output
                )
        elif edge.source.startswith("artifact-"):
            if (
                edge.source_output is None
                or edge.source_output not in root_ids
            ):
                raise UnknownEdgeEndpointError(
                    "root artifact", str(edge.source_output)
                )
        else:
            raise UnknownEdgeEndpointError("source task", edge.source)

    @model_validator(mode="after")
    def check_edges_resolve(self) -> Self:
        """
        Validate that every edge references real endpoints.

        Edges are the sole source of truth for the DAG and for transfer
        sources, so an unresolved endpoint (typo, stale reference) would
        silently drop a dependency or misroute a transfer. Each edge must:

        - target an existing task and one of its declared input ids;
        - source either an existing task's declared output id, or a root
          artifact id via the ``artifact-<rootId>`` convention;
        - be the only ``transfer=True`` edge feeding its
          ``(target, target_input)``. Ordering-only (``transfer=False``)
          edges are exempt: any number of them may feed the same input,
          alongside at most one ``transfer=True`` edge, since they never
          contribute a transfer source (see :meth:`_build_source_map`).
        """
        task_inputs = {t.id: {a.id for a in t.inputs} for t in self.tasks}
        task_outputs = {t.id: {a.id for a in t.outputs} for t in self.tasks}
        root_ids = {a.id for a in self.artifacts}

        seen_targets: set[tuple[str, str]] = set()
        for edge in self.edges:
            self._assert_edge_target_resolves(edge, task_inputs)

            # At most one transfer edge may feed a given consumer input.
            # Ordering-only edges (transfer=False) are exempt.
            # (`target_input is not None` is implied by `transfer`, and is
            # spelled out to narrow the type.)
            if edge.transfer and edge.target_input is not None:
                key = (edge.target, edge.target_input)
                if key in seen_targets:
                    raise DuplicateEdgeTargetError(
                        edge.target, edge.target_input
                    )
                seen_targets.add(key)

            self._assert_edge_source_resolves(edge, task_outputs, root_ids)

        return self

    # -- Runtime DAG mutation -------------------------------------------
    #
    # The validators above run once, at construction. The methods below let
    # code — typically a task's own body, reached via ``BaseTask.workflow``
    # — grow the live DAG mid-run: add a task, wire an edge, register a root
    # artifact, or commit a whole batch of these atomically. Each performs
    # the same checks the constructor's validators would, but incrementally
    # (against the current graph, not by re-validating the whole model), and
    # bumps ``_revision`` so the scheduler's cached source map (see
    # :meth:`cached_source_map`) picks up the change. The scheduler itself
    # already recomputes dependencies/scope from ``self.tasks``/``self.edges``
    # every loop iteration, so a mutation applied while a task is running
    # takes effect on the next iteration with no further plumbing.

    @property
    def implicit_task_dependencies(self) -> dict[str, set[str]]:
        """
        A copy of the runtime-only ``new_task_id -> {creator_task_id}``
        ordering dependencies (see :attr:`_implicit_task_deps`). The scheduler
        folds these into its edge-derived dependency map every loop iteration.
        """
        return {
            task_id: set(creators)
            for task_id, creators in self._implicit_task_deps.items()
        }

    def _gate_new_tasks_behind_creator(self, new_task_ids: set[str]) -> None:
        """
        Record an implicit ordering dependency from each brand-new task with
        no incoming task edge onto the task that created it (the task running
        in the current context, if any).

        This is what makes a task added mid-run reachable: the scheduler's
        scope is the trigger's descendants plus their ancestors, so a task
        with no path back to the trigger would never run. Gating it behind its
        creator — which is itself in scope — makes it a descendant and orders
        it strictly after the creator completes.

        A no-op outside a running task (static, construction-time building is
        unchanged) and for any new task that already has an incoming task edge
        (e.g. map/loop clones wired to their source), which is already ordered
        by that edge and must not be forced behind the expander instead.
        """
        creator = current_task_id()
        if creator is None:
            return
        # Task ids that are already the target of a task -> task edge: those
        # are ordered by an explicit edge and need no implicit gating.
        task_ids = {task.id for task in self.tasks}
        wired_targets = {
            edge.target for edge in self.edges if edge.source in task_ids
        }
        for task_id in new_task_ids:
            if task_id == creator or task_id in wired_targets:
                continue
            self._implicit_task_deps.setdefault(task_id, set()).add(creator)

    def add_artifact(self, artifact: BaseArtifact) -> None:
        """
        Add a standalone root artifact to the live workflow.

        Incremental version of the root-artifact-id check in
        :meth:`check_unique_artifact_ids`: *artifact*'s id must not collide
        with an existing root artifact id. On success, appends the artifact
        and bumps :attr:`_revision`.

        Raises:
            ArtifactIdsAreNotUniqueError: If ``artifact.id`` collides with an
                existing root artifact id.
        """
        self._assert_unique_artifact_ids([*self.artifacts, artifact])
        self.artifacts.append(artifact)
        self._revision += 1

    def add_task(self, task: BaseTask) -> None:
        """
        Add a task to the live workflow.

        Incremental version of :meth:`check_unique_task_ids` and
        :meth:`check_unique_artifact_ids`: *task*'s id must not collide with
        an existing task id, and its own inputs/outputs must each be unique
        among themselves. The task is then anchored exactly like a
        construction-time task (see :meth:`_anchor_task`: absolute artifact
        paths, local runtime paths, inherited working directory), appended,
        and :attr:`_revision` is bumped.

        Safe to call from inside a running task, e.g.::

            def my_step(task: BaseTask) -> None:
                assert task.workflow is not None
                task.workflow.add_task(new_task)

        The scheduler recomputes scope and dependencies from
        ``self.tasks``/``self.edges`` every loop iteration, so the new task
        is picked up automatically once an edge (see :meth:`add_edge`) makes
        it reachable from the running trigger.

        Raises:
            TaskIdsAreNotUniqueError: If ``task.id`` collides with an
                existing task id.
            ArtifactIdsAreNotUniqueError: If two of the task's own inputs, or
                two of its own outputs, share an id.
            SharedInputOutputIdError: If an id is both one of the task's
                inputs and one of its outputs.
        """
        self._assert_unique_task_ids([*self.tasks, task])
        self._assert_task_artifact_ids(task)

        self.tasks.append(task)
        self._anchor_task(task)
        self._gate_new_tasks_behind_creator({task.id})
        self._revision += 1

    def add_edge(self, edge: WorkflowEdge) -> None:
        """
        Add one edge to the live workflow's DAG.

        Incremental version of :meth:`check_edges_resolve` for a single
        edge: both endpoints must resolve against the current
        tasks/artifacts, no other edge may already feed the same
        ``(target, target_input)``, and the edge must not close a cycle
        (:func:`~horus_builtin.workflow.dag.would_create_cycle`). On
        success, appends the edge and bumps :attr:`_revision`.

        Raises:
            UnknownEdgeEndpointError: If the target task/input, or the
                source task/output/root-artifact, does not exist.
            DuplicateEdgeTargetError: If another edge already feeds
                ``(edge.target, edge.target_input)``.
            CyclicDependencyError: If appending the edge would create a
                cycle.
        """
        task_inputs = {t.id: {a.id for a in t.inputs} for t in self.tasks}
        task_outputs = {t.id: {a.id for a in t.outputs} for t in self.tasks}
        root_ids = {a.id for a in self.artifacts}

        self._assert_edge_target_resolves(edge, task_inputs)

        # At most one transfer edge may feed a given consumer input, exactly
        # as in check_edges_resolve and expand: ordering-only edges never
        # contribute a transfer source, so any number of them may pile onto
        # the same input. (`target_input is not None` is implied by
        # `transfer`, and is spelled out to narrow the type.)
        if edge.transfer and edge.target_input is not None:
            if any(
                e.transfer
                and e.target == edge.target
                and e.target_input == edge.target_input
                for e in self.edges
            ):
                raise DuplicateEdgeTargetError(edge.target, edge.target_input)

        self._assert_edge_source_resolves(edge, task_outputs, root_ids)

        if would_create_cycle(self.edges, edge, self.tasks):
            raise CyclicDependencyError(
                _(
                    "Adding edge from '%(source)s.%(source_output)s' to "
                    "'%(target)s.%(target_input)s' would create a cycle."
                )
                % {
                    "source": edge.source,
                    "source_output": edge.source_output,
                    "target": edge.target,
                    "target_input": edge.target_input,
                }
            )

        self.edges.append(edge)
        self._revision += 1

    def expand(
        self,
        *,
        tasks: list[BaseTask] | None = None,
        edges: list[WorkflowEdge] | None = None,
        artifacts: list[BaseArtifact] | None = None,
        owner: str | None = None,
    ) -> None:
        """
        Atomically add a batch of tasks, root artifacts, and edges to the
        live workflow.

        Unlike calling :meth:`add_task`/:meth:`add_edge`/:meth:`add_artifact`
        one at a time, the whole batch is validated against the *combined*
        (current + new) graph before anything is committed, so edges within
        the batch may reference tasks/artifacts also being added in the same
        batch (e.g. a fan-out expander adding N mapped tasks plus the edges
        wiring them to an existing join task). If any check fails, nothing
        is appended — the workflow is left exactly as it was.

        A batch **supersedes** what it re-derives: a new task whose id already
        exists replaces it, together with every edge touching that id, and a
        new root artifact replaces an existing one of the same id. This is
        what makes an expander re-runnable. Every expander re-derives its
        whole expansion on each trigger (``is_complete`` is hardcoded
        ``False``), and a run resumed from a snapshot that already carries a
        previous run's expansion — which is exactly what tc-os freezes when
        re-running from an earlier run — would otherwise collide with itself.
        The freshly derived task has to win regardless: its paths are pinned
        under *this* run's root, while the snapshot's copy names the previous
        run's directory. Duplicates *within* one batch are still an error.

        Superseding by id alone never removes a clone the batch no longer
        emits, so a map that shrinks from three items to one would keep
        ``map[1]`` and ``map[2]``. Passing *owner* makes the batch replace the
        owner's whole previous expansion: every existing ``owner[<slot>]``
        clone the owner emitted, i.e. one it has an ordering-only edge to
        (and anything nested under one, ``owner[<slot>]/...``), is dropped
        with its edges, whether or not the batch re-emits it.

        Validates, in order: task id uniqueness (kept + new), per-task
        input/output id uniqueness for each new task, root artifact id
        uniqueness (kept + new), disjoint output paths (kept + new), every
        new edge resolving against the
        combined tasks/artifacts with no duplicate ``(target, target_input)``
        (kept or within the batch), and no cycle anywhere in the resulting
        graph.

        On success, every new task is anchored exactly like
        :meth:`add_task` anchors a single task, everything is appended, and
        :attr:`_revision` is bumped once for the whole batch.

        Raises:
            TaskIdsAreNotUniqueError: If two tasks in the batch share an id.
            ArtifactIdsAreNotUniqueError: If a new task's own inputs/outputs
                collide, or two new root artifacts share an id.
            SharedInputOutputIdError: If a new task uses one id as both an
                input and an output.
            OverlappingOutputPathsError: If two tasks of the combined graph
                write the same or nested output paths.
            UnknownEdgeEndpointError: If a new edge's target or source does
                not resolve against the combined graph.
            DuplicateEdgeTargetError: If a new edge duplicates the
                ``(target, target_input)`` of an existing or another new
                edge.
            CyclicDependencyError: If the resulting graph contains a cycle.
        """
        new_tasks = tasks or []
        new_edges = edges or []
        new_artifacts = artifacts or []

        # What this batch re-derives, and so replaces (see the docstring).
        # Edges are dropped by *endpoint* rather than by equality: an expander
        # re-emits every edge touching the tasks it owns, so any stale edge on
        # a superseded id is one this batch is about to re-state.
        superseded_tasks = {task.id for task in new_tasks}
        if owner is not None:
            # The owner's clones are the targets of its ordering-only edges,
            # which a dump keeps; a user task merely named `owner[x]` is not.
            clones = {
                e.target
                for e in self.edges
                if e.source == owner and e.target_input is None
            }
            clone_id = re.compile(
                rf"({re.escape(owner)}\[[^\[\]/]+\])(?:/.*)?"
            )
            superseded_tasks |= {
                t.id
                for t in self.tasks
                if (match := clone_id.fullmatch(t.id)) and match[1] in clones
            }
        superseded_artifacts = {artifact.id for artifact in new_artifacts}
        kept_tasks = [t for t in self.tasks if t.id not in superseded_tasks]
        kept_edges = [
            e
            for e in self.edges
            if e.source not in superseded_tasks
            and e.target not in superseded_tasks
        ]
        kept_artifacts = [
            a for a in self.artifacts if a.id not in superseded_artifacts
        ]

        combined_tasks = [*kept_tasks, *new_tasks]
        combined_artifacts = [*kept_artifacts, *new_artifacts]

        self._assert_unique_task_ids(combined_tasks)
        for task in new_tasks:
            self._assert_task_artifact_ids(task)
        self._assert_unique_artifact_ids(combined_artifacts)
        self._assert_output_paths_disjoint(combined_tasks)

        task_inputs = {t.id: {a.id for a in t.inputs} for t in combined_tasks}
        task_outputs = {
            t.id: {a.id for a in t.outputs} for t in combined_tasks
        }
        root_ids = {a.id for a in combined_artifacts}

        # Only transfer=True edges participate in the "at most one edge per
        # (target, target_input)" rule; ordering-only edges are exempt (see
        # check_edges_resolve), which is what lets a fan-in expander wire
        # many clone -> gather edges onto the same gather input in one
        # batch.
        seen_targets = {
            (e.target, e.target_input) for e in kept_edges if e.transfer
        }
        for edge in new_edges:
            self._assert_edge_target_resolves(edge, task_inputs)

            # (`target_input is not None` is implied by `transfer`, and is
            # spelled out to narrow the type.)
            if edge.transfer and edge.target_input is not None:
                key = (edge.target, edge.target_input)
                if key in seen_targets:
                    raise DuplicateEdgeTargetError(
                        edge.target, edge.target_input
                    )
                seen_targets.add(key)

            self._assert_edge_source_resolves(edge, task_outputs, root_ids)

        # A single edge-by-edge would_create_cycle check would miss a cycle
        # formed only by two-or-more new edges together, so validate the
        # whole resulting graph at once: topological_sort raises
        # CyclicDependencyError itself if any cycle exists anywhere in it.
        combined_edges = [*kept_edges, *new_edges]
        dependencies = build_dependencies(combined_tasks, combined_edges)
        topological_sort(set(dependencies.keys()), dependencies)

        # Slice assignment, not rebinding: the model's list objects are handed
        # out elsewhere (the scheduler reads `workflow.tasks` every loop), and
        # replacing the field would leave those holding the old list.
        self.tasks[:] = combined_tasks
        self.artifacts[:] = combined_artifacts
        self.edges[:] = combined_edges
        # Once per batch, not per task: a map fan-out adds thousands.
        produced = self._produced_declared_paths()
        for task in new_tasks:
            self._anchor_task(task, produced)
        # Runs after edges are appended so a new task wired by one of the
        # batch's own edges (e.g. a map/loop clone, or a fan-in join fed by
        # its producers) is recognised as already-ordered and left ungated.
        self._gate_new_tasks_behind_creator({task.id for task in new_tasks})
        self._revision += 1

    @classmethod
    def from_yaml(cls, path: str | Path) -> Self:
        """
        Load a workflow from a YAML file.

        Args:
            path: Path to the YAML file.

        Returns:
            A fully constructed :class:`BaseWorkflow` instance.
        """
        with Path(path).open("r", encoding="utf-8") as fh:
            workflow = cls.model_validate(yaml.safe_load(fh))
        # Anchor the run (working dirs, outputs, logs) to the workflow file's
        # own directory, so a run is self-contained regardless of the launch
        # directory.
        workflow._base_directory = Path(path).resolve().parent  # noqa: SLF001
        workflow._source_path = Path(path).resolve()  # noqa: SLF001
        return workflow

    def to_yaml(self, path: str | Path) -> None:
        """
        Save the workflow to a YAML file.

        Dumps in ``mode="json"``: PyYAML's ``safe_dump`` cannot represent
        arbitrary Python objects (e.g. the ``pathlib.Path`` every artifact
        carries), so fields are coerced to YAML-safe primitives (paths and
        similar become plain strings) exactly as ``from_yaml`` expects them
        back on load.

        ``Secret``-marked fields (see :mod:`horus_runtime.secrets`) are
        redacted to ``${secret:<ref>}`` before writing.

        Args:
            path: Path to the YAML file.

        Returns:
            None
        """
        dumped = self.model_dump(mode="json")
        secret_fields = list(iter_secret_fields(self))
        if secret_fields:
            dumped = redact(dumped, secret_fields)
        with Path(path).open("w", encoding="utf-8") as fh:
            yaml.safe_dump(dumped, fh)

    def _build_source_map(self) -> dict[tuple[str, str], EdgeSource]:
        """
        Resolve, for the whole workflow, where each consumer input is sourced.

        Returns a map keyed by (target task id, input id) to an
        :class:`EdgeSource`. Edges are validated at construction
        (see :meth:`check_edges_resolve`), so every entry resolves to a real
        producer output or root artifact.

        Only ``transfer=True`` edges contribute an entry: ordering-only
        (``transfer=False``) edges affect DAG ordering (see
        :func:`horus_builtin.workflow.dag.build_dependencies`) but never
        supply a transfer source.
        """
        targets_by_task = {t.id: t.target for t in self.tasks}
        outputs_by_task = {
            (t.id, o.id): o for t in self.tasks for o in t.outputs
        }
        roots_by_id = {a.id: a for a in self.artifacts}

        source_map: dict[tuple[str, str], EdgeSource] = {}
        for edge in self.edges:
            # (The id checks are implied by `transfer`, and are spelled out to
            # narrow the types for the key and lookups below.)
            if (
                not edge.transfer
                or edge.target_input is None
                or edge.source_output is None
            ):
                continue
            key = (edge.target, edge.target_input)
            producer_target = targets_by_task.get(edge.source)
            relocated = self._relocations.get(
                (edge.source, edge.source_output)
            )
            if relocated is not None:
                source_map[key] = relocated
            elif producer_target is not None:
                # Task source: producer's target + its output artifact.
                source_map[key] = EdgeSource(
                    producer_target,
                    outputs_by_task.get((edge.source, edge.source_output)),
                    edge.source,
                )
            else:
                # Root source ("artifact-<id>"): sourced from orchestrator.
                source_map[key] = EdgeSource(
                    None, roots_by_id.get(edge.source_output)
                )
        return source_map

    def cached_source_map(
        self,
        cached: tuple[int, dict[tuple[str, str], EdgeSource]] | None,
    ) -> tuple[int, dict[tuple[str, str], EdgeSource]]:
        """
        Return ``(self._revision, source_map)``, rebuilding the source map
        only when ``_revision`` has advanced past *cached*.

        Intended for callers (namely the scheduler) that need the source map
        across several iterations of a run: pass back the tuple you got last
        time and only a genuinely stale cache triggers a rebuild via
        :meth:`_build_source_map`. Passing ``None`` always rebuilds.
        """
        if cached is not None and cached[0] == self._revision:
            return cached
        return self._revision, self._build_source_map()

    async def transfer_artifacts(
        self,
        task: BaseTask,
        source_map: dict[tuple[str, str], EdgeSource] | None = None,
    ) -> None:
        """
        Transfer the input artifacts of the given task to the target where the
        task will run, using the appropriate transfer strategies.

        Called by the workflow before dispatching a task to ensure all inputs
        are available on the task's target.

        The source target for each input artifact is resolved as follows:

        1. If a workflow edge feeds the input from another task's output, that
           producer task's target is used as the source.
        2. Otherwise (no edge, or the edge's source is a root artifact) the
           input is treated as a root input (user-provided) and
           ``self.orchestrator_target`` is used as the source. If
           ``orchestrator_target`` is ``None`` a
           :exc:`OrchestratorTargetNotSetError` is raised.

        Inputs are transferred concurrently, at most
        :data:`MAX_CONCURRENT_INPUT_TRANSFERS` at a time, unless two of them
        land on the same or nested paths: then one at a time, in order. The
        first failure cancels the others and is raised as is (not as an
        exception group), a :exc:`TargetLostError` first, so callers still
        retry a lost node.

        Args:
            task: The task whose input artifacts should be transferred.
            source_map: Precomputed edge source map (see
                :meth:`_build_source_map`). Built on demand when omitted;
                ``_run`` builds it once and passes it for every task.

        Raises:
            OrchestratorTargetNotSetError: When a root artifact cannot be
                accessed by the destination and no orchestrator_target is set.
            SelfCancelledError: When a transfer cancelled itself.
        """
        sources = (
            self._build_source_map() if source_map is None else source_map
        )
        # A pinned input is already materialized in place by an expander
        # (map/loop): not a transfer edge and not a root input either. A
        # streamed input arrives per item while the task runs.
        streamed = task.streamed_inputs
        inputs = [
            a for a in task.inputs if not a.pinned and a.id not in streamed
        ]
        if self._destinations_overlap(task, inputs, sources):
            # A folder transfer replaces its whole directory: a nested
            # input transferred alongside it would race its delete.
            for artifact in inputs:
                try:
                    await self._transfer_input(task, artifact, sources)
                except CancelledError:
                    current = asyncio.current_task()
                    if current is None or current.cancelling():
                        raise
                    raise SelfCancelledError(
                        _("An input transfer of %(task_name)s was cancelled.")
                        % {"task_name": task.name}
                    ) from None
            return
        slots = asyncio.Semaphore(MAX_CONCURRENT_INPUT_TRANSFERS)

        async def transfer(artifact: BaseArtifact) -> None:
            async with slots:
                await self._transfer_input(task, artifact, sources)

        try:
            async with asyncio.TaskGroup() as group:
                transfers = [
                    group.create_task(transfer(artifact))
                    for artifact in inputs
                ]
        except ExceptionGroup as failures:
            # A lost node first, so it is retried; else the first to fail,
            # which cancelled the rest.
            raise next(  # noqa: B904
                (
                    exc
                    for exc in failures.exceptions
                    if isinstance(exc, TargetLostError)
                ),
                failures.exceptions[0],
            )
        # A group ignores a child that cancelled itself; the caller must not,
        # and it is no cancel request: a real one raised from the group.
        if any(t.cancelled() for t in transfers):
            raise SelfCancelledError(
                _("An input transfer of %(task_name)s was cancelled.")
                % {"task_name": task.name}
            )

    def _destinations_overlap(
        self,
        task: BaseTask,
        inputs: list[BaseArtifact],
        source_map: dict[tuple[str, str], EdgeSource],
    ) -> bool:
        """
        Whether two of *inputs* are written to the same or nested paths on
        *task*'s target. A transfer writes the producing artifact's path,
        so both it and the input's own are counted.
        """
        written: list[list[PurePosixPath]] = []
        for artifact in inputs:
            source = self._relocated(source_map.get((task.id, artifact.id)))
            artifacts = [artifact]
            if source is not None and source.artifact is not None:
                artifacts.append(source.artifact)
            written.append(
                [
                    PurePosixPath(task.target.path_on_target(a))
                    for a in artifacts
                ]
            )
        return any(
            a == b or a.is_relative_to(b) or b.is_relative_to(a)
            for mine, theirs in combinations(written, 2)
            for a in mine
            for b in theirs
        )

    async def _transfer_input(
        self,
        task: BaseTask,
        artifact: BaseArtifact,
        source_map: dict[tuple[str, str], EdgeSource],
    ) -> None:
        """
        Transfer one input *artifact* of *task* (see
        :meth:`transfer_artifacts`), resolving its source when its turn
        comes, so a relocation recorded meanwhile is followed.
        """
        edge = source_map.get((task.id, artifact.id))
        source = self._relocated(edge)
        source_target, src_artifact = self._resolve_source(
            task, artifact, source
        )
        if source is not None and source.task_id is not None:
            recovered = await self._recover_if_lost(source, source_target)
            if recovered is not source:
                source = recovered
                source_target, src_artifact = self._resolve_source(
                    task, artifact, source
                )

        # Transfer a copy of the *producing* artifact: it carries the id
        # the data is stored under (so the lookup hits) and source path.
        # The consumer input keeps its own id (the template key); we only
        # point its path at the materialized result.
        transfer_art = (src_artifact or artifact).model_copy()

        if src_artifact is not None:
            self._adopt_value(artifact, src_artifact)

        # Look up the registered strategy for this (source, dest) pair,
        # falling back to the source's own fallback (the target-agnostic
        # GenericTransfer by default) when none is registered.
        strategy_cls = BaseTransferStrategy.get_from_registry(
            source_target, task.target
        )
        strategy = (
            strategy_cls()
            if strategy_cls is not None
            else source_target.fallback_transfer()
        )

        horus_logger.log.debug(
            _(
                "Transferring artifact '%(id)s' from '%(src)s'"
                " to '%(dst)s' via %(strategy)s."
            )
            % {
                "id": transfer_art.id,
                "src": source_target.kind,
                "dst": task.target.kind,
                "strategy": type(strategy).__name__,
            }
        )

        # Perform the transfer, then point the consumer input at the
        # materialized location so its body templating resolves correctly.
        # The scope reports it as a TransferEvent keyed by the edge it
        # serves (consumer input + producer), so a UI can animate it;
        # internal hand-offs (``report=False``) stay silent.
        scope = (
            transfer_scope(
                TransferEvent(
                    phase="started",
                    task_id=task.id,
                    input_id=artifact.id,
                    source_task_id=(
                        source.task_id if source is not None else None
                    ),
                    source_artifact_id=transfer_art.id,
                    strategy=type(strategy).__name__,
                    same_location=(
                        source_target.location_id == task.target.location_id
                    ),
                    is_value=hasattr(artifact, "value"),
                )
            )
            if source is None or source.report
            else nullcontext()
        )
        destination = task.target
        into = edge.into if edge is not None else None
        # Judged on the edge, not on where a relocation or recovery reads
        # from: a same-machine input brought back must land where it was.
        origin = edge.target if edge is not None else None
        if origin is None:
            origin = source_target
        if into is None and origin.location_id != task.target.location_id:
            # Not `<wd>/<name>`: that is also `<wd>/<task id>/...`, the
            # working dir of a task named like the input (a map would then
            # list its own run dir as an item).
            into = f"{task.target.resolved_working_directory}/{STAGED_INPUTS}"
        if into is not None:
            destination = task.target.idle_copy()
            destination.working_directory = into
        with scope:
            await strategy.transfer(transfer_art, source_target, destination)
        artifact.path = transfer_art.path
        if source is not None and source.task_id is not None:
            await self._load_value(task, artifact)
        if source_target.location_id != task.target.location_id:
            # A real copy rewrote the destination (an unpack can swap a
            # folder in place).
            self.forget_digests(
                task.target, [task.target.path_on_target(artifact)]
            )

    def _relocated(self, source: EdgeSource | None) -> EdgeSource | None:
        """
        *source*, or where its output was relocated to since the caller's
        source map was built (a task dispatched before the relocation).
        """
        if source is None or source.task_id is None or source.artifact is None:
            return source
        relocated: EdgeSource = self._relocations.get(
            (source.task_id, source.artifact.id), source
        )
        return relocated

    async def _recover_if_lost(
        self, source: EdgeSource, source_target: BaseTarget
    ) -> EdgeSource:
        """
        *source*, unless its producer ran on a machine generation that no
        longer exists and it was not evacuated: then where the evacuator
        recovers the output from, recorded as a relocation.

        Raises:
            ArtifactLostError: When the recorded production generation is
                not the machine's live one and the evacuator recovers
                nothing.
        """
        if source.artifact is None or not self._source_lost(
            source, source_target
        ):
            return source
        recovered = await self.leases.recover(source)
        if recovered is not None:
            return recovered
        raise ArtifactLostError(
            source.artifact.id,
            str(source.task_id),
            source_target._ref or source_target.lease_key,  # noqa: SLF001
            self.leases.produced_generation(
                str(source.task_id), source.artifact.id
            ),
        )

    def _source_lost(
        self, source: EdgeSource, source_target: BaseTarget
    ) -> bool:
        """
        Whether *source*'s output went away with a released machine and was
        not kept: :meth:`_recover_if_lost` must then recover it.
        """
        return (
            source_target.releasable
            and not source_target.keeps_data_on_release
            and source.artifact is not None
            and self.leases.output_lost(
                str(source.task_id), source.artifact.id, source_target
            )
        )

    def _resolve_source(
        self,
        task: BaseTask,
        artifact: BaseArtifact,
        source: EdgeSource | None,
    ) -> tuple[BaseTarget, BaseArtifact | None]:
        """
        Where *task*'s input *artifact* is read from: the source target and
        the producing artifact (``None`` when the input has no edge and is
        read as itself).

        An input with no producer (no edge, or a root artifact) is a root
        input and comes from ``self.orchestrator_target``.

        Raises:
            OrchestratorTargetNotSetError: For a root input when no
                orchestrator_target is set.
        """
        source_target = source.target if source is not None else None
        if source_target is None:
            # Root input: must come from the orchestrator.
            if self.orchestrator_target is None:
                raise OrchestratorTargetNotSetError(artifact.id, task.target)
            source_target = self.orchestrator_target

        src_artifact = source.artifact if source is not None else None

        # A root artifact with an authored value has no producer: write its
        # bytes the first time a consumer needs them, so there is something
        # to move or digest (see BaseArtifact.materialize).
        if (
            src_artifact is not None
            and source is not None
            and (source.target is None)
        ):
            src_artifact.materialize()

        return source_target, src_artifact

    @staticmethod
    async def _load_value(task: BaseTask, artifact: BaseArtifact) -> None:
        """
        Set value input *artifact* of *task* to what its producer wrote. Any
        other input is left alone.

        A produced value is only in the file, so without this ``$id`` renders
        the consumer's default (``false``/``0``/``""``). The staged copy is
        parsed by the artifact's own ``read``.
        """
        if not hasattr(artifact, "value"):
            return
        data = await task.target.get_file(task.target.path_on_target(artifact))
        with TemporaryDirectory() as tmp:
            staged = Path(tmp) / "value"
            staged.write_bytes(data)
            artifact.value = artifact.model_copy(
                update={"path": staged}
            ).read()

    @staticmethod
    def _adopt_value(
        artifact: BaseArtifact, src_artifact: BaseArtifact
    ) -> None:
        """
        Copy a value source's authored value onto the consumer *artifact*.

        Mirrors the path hand-off of a transfer: substitution renders ``$id``
        from the consumer's artifact, so without this it would see the
        default value (0/False/"") instead of the root's.
        """
        if not (hasattr(src_artifact, "value") and hasattr(artifact, "value")):
            return
        artifact.value = src_artifact.value
        # Whatever qualifies the value travels with it (a boolean's on/off
        # mapping): an input declared without it would hold e.g. ``"gpu"`` as
        # a plain boolean, which fails validation the next time the run's
        # workflow is dumped and reloaded.
        if type(artifact) is type(src_artifact):
            for name in (
                type(artifact).model_fields.keys()
                - BaseArtifact.model_fields.keys()
            ):
                setattr(artifact, name, getattr(src_artifact, name))

    async def source_digests(
        self,
        task: BaseTask,
        source_map: dict[tuple[str, str], EdgeSource] | None = None,
        *,
        only: Collection[str] | None = None,
    ) -> dict[str, str | None]:
        """
        Digest every fingerprinted input of *task* where
        :meth:`transfer_artifacts` would read it from, without transferring
        anything. With *only*, digest just the inputs with those ids.

        A digest does not depend on the path (a file's is its content's
        sha256, a directory's lists relative paths), so it equals the digest
        of the staged copy. A pinned input is digested in place on the task's
        target. A source that carries its digest (:attr:`EdgeSource.digest`)
        in the task's cache mode is not read. ``None`` marks an input that
        could not be digested. Digests go through :meth:`digest`, so a run
        reads each input once, :data:`MAX_CONCURRENT_DIGESTS` at a time.
        """
        if source_map is None:
            source_map = self._build_source_map()

        mode = self.cache_mode(task)
        horus_logger.log.debug(
            _(
                "Task %(task_name)s fingerprints its inputs in %(mode)s"
                " cache mode."
            )
            % {"task_name": task.name, "mode": mode}
        )
        slots = asyncio.Semaphore(MAX_CONCURRENT_DIGESTS)

        async def one(artifact: BaseArtifact) -> str | None:
            if artifact.pinned:
                async with slots:
                    return await self.digest(task.target, artifact, mode)
            source = self._relocated(source_map.get((task.id, artifact.id)))
            if source is not None and source.digest is not None:
                if digest_mode(source.digest) == mode:
                    return source.digest
            source_target, src_artifact = self._resolve_source(
                task, artifact, source
            )
            if (
                source is not None
                and source.task_id is not None
                and self._source_lost(source, source_target)
            ):
                # Never touch a lost machine: a miss, so the transfer
                # recovers the output and the run digests the staged copy.
                return None
            try:
                async with slots:
                    return await self.digest(
                        source_target, src_artifact or artifact, mode
                    )
            except NotImplementedError:
                # A storage-only source (e.g. an evacuated output) has no
                # shell to hash with: a miss, so the task just runs.
                return None

        inputs = [
            artifact
            for artifact in task.fingerprinted_inputs
            if only is None or artifact.id in only
        ]
        values = await asyncio.gather(*(one(a) for a in inputs))
        return {a.id: v for a, v in zip(inputs, values, strict=True)}

    def adopt_values(
        self,
        task: BaseTask,
        source_map: dict[tuple[str, str], EdgeSource] | None = None,
    ) -> None:
        """
        Give *task*'s value inputs their source's value without transferring
        them, for a task skipped before transfer: its inputs then still show
        the values the run used.
        """
        if source_map is None:
            source_map = self._build_source_map()

        for artifact in task.inputs:
            source = source_map.get((task.id, artifact.id))
            if artifact.pinned or source is None or source.artifact is None:
                continue
            self._adopt_value(artifact, source.artifact)

    @property
    def _effective_base(self) -> Path:
        return self._base_directory or Path.cwd()

    @property
    def source_path(self) -> Path | None:
        """
        The workflow file this instance was loaded from, or ``None`` when
        it was not loaded from one.

        Anything wanting to copy, digest or link back to the source needs
        the path rather than only its folder, and deriving it from
        :attr:`_base_directory` is only correct when the file happens to
        be named ``workflow.yaml``.
        """
        return self._source_path

    @property
    def run_directory(self) -> Path:
        """
        The single root directory for this run's generated files: per-task
        working directories, declared output artifacts, and logs all live
        under it, so a run is self-contained.

        Resolved as ``base_directory / orchestrator working_directory`` (the
        base directory alone when no orchestrator working directory is set).
        The base directory is the workflow YAML's folder when loaded via
        :meth:`from_yaml`, otherwise the process CWD. An absolute orchestrator
        working directory is used as-is.
        """
        base = self._effective_base
        wd = (
            self.orchestrator_target.working_directory
            if self.orchestrator_target is not None
            else None
        )
        root = Path(wd) if wd else Path(".")
        return (base / root).resolve()

    def _produced_declared_paths(self) -> set[Path]:
        """
        Declared paths produced by some task's output, used to decide whether
        a declared artifact path anchors under the run root (produced) or the
        base directory (external, never produced by this workflow).
        """
        return {
            artifact.declared_path
            for task in self.tasks
            for artifact in task.outputs
            if artifact.declared_path is not None
        }

    @staticmethod
    def _anchor_artifact(
        artifact: BaseArtifact,
        *,
        base: Path,
        run_root: Path,
        produced: set[Path],
    ) -> None:
        """
        Make *artifact*'s declared path absolute, rooted at *run_root* when
        it is produced by some task, or *base* otherwise. A path declared
        absolute is left untouched. Only relative declared paths are
        rewritten, so calling this more than once for the same artifact is
        safe.
        """
        declared = artifact.declared_path
        if declared is None or declared.is_absolute():
            return
        root = run_root if declared in produced else base
        artifact.path = (root / declared).resolve()

    def _anchor_task(
        self, task: BaseTask, produced: set[Path] | None = None
    ) -> None:
        """
        Anchor one task's declared artifact paths, local runtime paths, and
        working directory to this workflow's run layout.

        This is the single code path both construction-time tasks (via
        :meth:`_resolve_run_paths` and
        :meth:`_propagate_orchestrator_working_directory`, each called once
        from :meth:`run`) and runtime-added tasks (via :meth:`add_task` /
        :meth:`expand`) go through, so a task added mid-run is anchored
        identically to one declared up front:

        - Declared input/output artifact paths become absolute, rooted under
          :attr:`run_directory` for paths some task produces, or the base
          directory for external paths (see :meth:`_anchor_artifact`).
        - ``task.runtime.anchor_local_paths(base)`` and the executor's
          equivalent resolve any relative local files those own (e.g. a
          script path, or a conda ``environment_file``).
        - A co-located task target (same ``location_id`` as the orchestrator
          target) that has not set its own ``working_directory`` inherits the
          orchestrator target's working directory, mirroring what
          :meth:`_propagate_orchestrator_working_directory` used to do
          inline.
        - A non-co-located task target (e.g. a remote SSH-style target) keeps
          its own author-declared ``working_directory`` untouched, but the
          task records :attr:`run_scope` on itself (``task._run_scope``) so
          :attr:`BaseTask.working_dir` nests under it. The target's field is
          deliberately never mutated here: it is part of the persisted
          snapshot, and a rerun starts from an earlier run's snapshot, so
          appending onto it in place would compound across reruns. Recording
          the scope on the task instead means it is always recomputed fresh
          from this run's :attr:`run_scope`, never from stale serialized
          state.

        Every step here only rewrites still-relative/unset state, so calling
        this more than once for the same task is safe. *produced* is
        :meth:`_produced_declared_paths`, passed by a caller anchoring many
        tasks so it is built once.
        """
        base = self._effective_base
        run_root = self.run_directory
        if produced is None:
            produced = self._produced_declared_paths()

        for artifact in (*task.inputs, *task.outputs):
            self._anchor_artifact(
                artifact, base=base, run_root=run_root, produced=produced
            )
        task.runtime.anchor_local_paths(base)
        task.executor.anchor_local_paths(base)

        if self.orchestrator_target is not None:
            orchestrator_wd = self.orchestrator_target.working_directory
            if orchestrator_wd is not None:
                target = task.target
                if (
                    target.working_directory is None
                    and target.location_id
                    == self.orchestrator_target.location_id
                ):
                    target.working_directory = orchestrator_wd
                elif (
                    target.location_id != self.orchestrator_target.location_id
                ):
                    task._run_scope = self.run_scope  # noqa: SLF001

    @final
    def _resolve_run_paths(self) -> Path:
        """
        Anchor this run's relative paths to the single :attr:`run_directory`.

        - Point the orchestrator target at the absolute run directory, so
          per-task working dirs nest under it.
        - Anchor every task (see :meth:`_anchor_task`): declared artifact
          paths, local runtime paths, and co-located working-directory
          inheritance.
        - Anchor standalone root artifacts the same way as task artifacts.

        Only relative declared paths are rewritten, so calling this twice is
        safe. Returns the resolved run root so callers can use it directly.
        """
        base = self._effective_base
        run_root = self.run_directory

        if self.orchestrator_target is not None:
            self.orchestrator_target.working_directory = run_root.as_posix()

        produced = self._produced_declared_paths()
        for task in self.tasks:
            self._anchor_task(task, produced)

        for artifact in self.artifacts:
            self._anchor_artifact(
                artifact, base=base, run_root=run_root, produced=produced
            )

        return run_root

    @final
    def _propagate_orchestrator_working_directory(self) -> None:
        """
        Give every co-located task target the orchestrator target's working
        directory as its base, so local tasks run inside the orchestrator's
        folder (each still nested under its own ``working_dir / task.id``).

        A target is co-located with the orchestrator when it shares its
        ``location_id`` (same filesystem). A task target that already has a
        ``working_directory`` set (not ``None``) is left untouched. Delegates
        to :meth:`_anchor_task` per task (see its docstring); when called
        after :meth:`_resolve_run_paths` (as :meth:`run` does) this is a
        no-op, since every task was already anchored.
        """
        if self.orchestrator_target is None:
            return
        if self.orchestrator_target.working_directory is None:
            return
        produced = self._produced_declared_paths()
        for task in self.tasks:
            self._anchor_task(task, produced)

    async def run(self, trigger_id: str) -> None:
        """
        Execute the workflow, managing status transitions automatically.

        Subclasses must implement ``_run()`` instead of overriding this method.
        Status is driven entirely here:

        - ``RUNNING``   — set immediately on entry
        - ``COMPLETED`` — set on clean exit
        - ``CANCELED``  — set when ``CancelledError`` is raised
        - ``FAILED``    — set on any other exception (re-raised after)
        """
        # Set the context workflow to self for the duration of the run
        # so that tasks can access it.
        ctx = HorusContext.get_context()

        # Only a single workflow run is allowed (for now)
        if ctx.workflow is not None:
            raise OneWorkflowAtATimeError(ctx.workflow)

        ctx.workflow = self

        # Anchor working dirs, artifact paths, and logs to a single
        # self-contained run directory before anything reads them, including
        # the RUNNING log below (so it lands in the file sink too).
        run_root = self._resolve_run_paths()
        horus_logger.set_log_directory(run_root / "logs")

        self.status = WorkflowStatus.RUNNING
        horus_logger.log.debug(
            _("Workflow %(workflow_name)s status → RUNNING")
            % {"workflow_name": self.name}
        )

        # Co-located task targets inherit the orchestrator's working
        # directory so all such tasks run under that common folder.
        self._propagate_orchestrator_working_directory()

        try:
            # Wrap the function to pass the trigger.
            def call_run() -> Awaitable[None]:
                return self._run(trigger_id)

            await WorkflowMiddleware.call_with_middleware(
                WorkflowMiddlewareContext(workflow=self),
                call_run,
            )
        except CancelledError:
            self.status = WorkflowStatus.CANCELED
            horus_logger.log.debug(
                _("Workflow %(workflow_name)s status → CANCELED")
                % {"workflow_name": self.name}
            )
            raise
        except Exception:
            self.status = WorkflowStatus.FAILED
            horus_logger.log.debug(
                _("Workflow %(workflow_name)s status → FAILED")
                % {"workflow_name": self.name}
            )
            raise
        else:
            self.status = WorkflowStatus.COMPLETED
            horus_logger.log.debug(
                _("Workflow %(workflow_name)s status → COMPLETED")
                % {"workflow_name": self.name}
            )
        finally:
            # Clear the context workflow on exit
            ctx.workflow = None
            self._digests.clear()
            self._ran.clear()

    @abstractmethod
    async def _run(self, trigger_id: str) -> None:
        """
        Workflow-specific execution logic. Implement this in subclasses.
        Do not set ``self.status`` here; ``run()`` manages it.
        """

    @final
    async def reset(self) -> None:
        """
        Reset the workflow by deleting all output artifacts of all tasks in the
        workflow. This allows the workflow to be re-run from scratch.
        """
        self.status = WorkflowStatus.IDLE
        horus_logger.log.debug(
            _("Resetting workflow %(workflow_name)s.")
            % {"workflow_name": self.name}
        )
        await self._reset()

    @abstractmethod
    async def _reset(self) -> None:
        """
        Subclass-specific reset logic. Override this in subclasses when
        additional state must be cleared on reset. Do not set ``self.status``
        here; ``reset()`` manages it.
        """
