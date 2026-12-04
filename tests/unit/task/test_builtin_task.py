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
Unit tests for HorusTask builtin task.
"""

import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import BaseModel, ValidationError

from horus_builtin.artifact.file import FileArtifact
from horus_builtin.executor.shell import ShellExecutor
from horus_builtin.runtime.command import CommandRuntime
from horus_builtin.runtime.python_script import PythonScriptRuntime
from horus_builtin.target.local import LocalTarget
from horus_builtin.task.horus_task import HorusTask
from horus_builtin.workflow.horus_workflow import HorusWorkflow
from horus_runtime.core.artifact.exceptions import ArtifactDoesNotExistError
from horus_runtime.core.artifact.store import ArtifactStore
from horus_runtime.core.task.base import TASK_DIRS, BaseTask
from horus_runtime.core.task.exceptions import TaskExecutionError
from horus_runtime.core.task.status import TaskStatus
from tests.conftest import MakeMockSubprocessType, MakeTaskType


@pytest.mark.unit
class TestInitRegistry:
    """
    Test that the builtin horus tasks are properly registered.
    """

    def test_init_registry_scans_builtin_tasks(self) -> None:
        """
        Test that init_registry properly scans the horus.tasks module.
        """
        assert "horus_task" in BaseTask.registry
        assert BaseTask.registry["horus_task"] is not None


@pytest.mark.unit
class TestTaskRegistry:
    """
    Test cases for task registry functionality.
    """

    def test_task_union_can_validate_horus_task(self) -> None:
        """
        Test TaskUnion can validate HorusTask data.
        """
        data = {
            "id": "test_task_id",
            "name": "test_task",
            "kind": "horus_task",
            "executor": {"kind": "shell"},
            "runtime": {"kind": "command", "command": "echo 'Hello World'"},
        }

        class TestModel(BaseModel):
            task: BaseTask

        result = TestModel.model_validate({"task": data})

        assert isinstance(result.task, HorusTask)
        assert result.task.kind == "horus_task"

    def test_task_registry_invalid_kind_handling(self) -> None:
        """
        Test that the task registry properly handles invalid kinds.
        """
        data = {
            "id": "test_task_id",
            "kind": "invalid_task_kind",
            "executor": {"kind": "shell"},
            "runtime": {"kind": "command", "command": "echo 'Hello World'"},
        }

        class TestModel(BaseModel):
            task: BaseTask

        with pytest.raises(ValidationError):
            TestModel.model_validate({"task": data})


@pytest.mark.unit
class TestHorusTask:
    """
    Test cases for HorusTask functionality.
    """

    def test_horus_task_inherits_from_base(self) -> None:
        """
        Test that HorusTask properly inherits from BaseTask.
        """
        assert issubclass(HorusTask, BaseTask)

    def test_horus_task_kind_is_horus_task(self) -> None:
        """
        Test that HorusTask has the correct kind field.
        """
        task = HorusTask(
            id="test_task_id",
            name="test_task",
            executor=ShellExecutor(),
            runtime=CommandRuntime(command="echo 'Hello World'"),
        )

        assert task.kind == "horus_task"

    def test_horus_task_run_method_exists(self) -> None:
        """
        Test that HorusTask implements the run method.
        """
        task = HorusTask(
            id="test_task_id",
            name="test_task",
            executor=ShellExecutor(),
            runtime=CommandRuntime(command="echo 'Hello World'"),
        )

        # Should not raise NotImplementedError
        assert callable(task.run)

    def test_horus_task_creation_with_minimal_fields(self) -> None:
        """
        Test that HorusTask can be created with minimal required fields.
        """
        task = HorusTask(
            id="test_task_id",
            name="test_task",
            executor=ShellExecutor(),
            runtime=CommandRuntime(command="echo 'Hello World'"),
        )

        assert task.kind == "horus_task"
        assert not task.inputs
        assert not task.outputs

    def test_horus_task_creation_with_all_fields(self) -> None:
        """
        Test that HorusTask can be created with all fields specified.
        """
        input_artifact = FileArtifact(id="input1", path=Path("input.txt"))
        output_artifact = FileArtifact(id="output1", path=Path("output.txt"))

        task = HorusTask(
            id="test_task_id",
            name="test_task",
            executor=ShellExecutor(),
            runtime=CommandRuntime(command="echo 'Hello World'"),
            inputs=[input_artifact],
            outputs=[output_artifact],
        )

        assert task.kind == "horus_task"
        assert "input1" in {a.id for a in task.inputs}
        assert "output1" in {a.id for a in task.outputs}


@pytest.mark.unit
class TestHorusTaskExecution:
    """
    Test cases for HorusTask execution functionality.
    """

    async def test_horus_task_run_checks_input_artifacts_exist(self) -> None:
        """
        Test that HorusTask.run() checks if input artifacts exist.
        """
        # Use a path that definitely doesn't exist
        input_artifact = FileArtifact(
            id="input1", path=Path("/definitely/nonexistent/path/file.txt")
        )

        task = HorusTask(
            id="test_task_id",
            name="test_task",
            executor=ShellExecutor(),
            runtime=CommandRuntime(command="echo 'Hello World'"),
            inputs=[input_artifact],
        )

        with pytest.raises(ArtifactDoesNotExistError):
            await task.run()

    async def test_horus_task_run_executes_via_executor(
        self, make_mock_subprocess: MakeMockSubprocessType
    ) -> None:
        """
        Test that HorusTask.run() executes the task via the executor.
        """
        task = HorusTask(
            id="test_task_id",
            name="test_task",
            executor=ShellExecutor(),
            runtime=CommandRuntime(command="echo 'Hello World'"),
            inputs=[],  # No inputs to avoid file existence issues
        )

        with patch(
            "asyncio.create_subprocess_shell",
            return_value=make_mock_subprocess(returncode=0),
        ) as mock_run:
            # Should not raise an exception
            await task.run()

            # Verify that asyncio.create_subprocess_shell was called
            mock_run.assert_called_once()

    async def test_horus_task_run_raises_error_on_execution_failure(
        self,
        make_mock_subprocess: MakeMockSubprocessType,
    ) -> None:
        """
        Test that HorusTask.run() raises TaskExecutionError when executor
        returns non-zero.
        """
        task = HorusTask(
            id="test_task_id",
            name="test_task",
            executor=ShellExecutor(),
            runtime=CommandRuntime(command="echo 'Hello World'"),
        )

        # Mock asyncio.create_subprocess_shell to return failure
        with patch(
            "asyncio.create_subprocess_shell",
            return_value=make_mock_subprocess(returncode=1),
        ):
            with pytest.raises(TaskExecutionError):
                await task.run()

    async def test_horus_task_run_with_no_inputs(
        self, make_mock_subprocess: MakeMockSubprocessType
    ) -> None:
        """
        Test that HorusTask.run() works correctly with no inputs.
        """
        task = HorusTask(
            id="test_task_id",
            name="test_task",
            executor=ShellExecutor(),
            runtime=CommandRuntime(command="echo 'Hello World'"),
            inputs=[],  # No inputs
        )

        # Mock asyncio.create_subprocess_shell to return success
        with patch(
            "asyncio.create_subprocess_shell",
            return_value=make_mock_subprocess(returncode=0),
        ) as mock_run:
            # Should not raise an exception
            await task.run()

            # Verify that asyncio.create_subprocess_shell was called
            mock_run.assert_called_once()

    async def test_each_invocation_uses_a_unique_working_directory(
        self,
        tmp_path: Path,
        make_mock_subprocess: MakeMockSubprocessType,
    ) -> None:
        """Re-running a task must never reuse a prior job's cwd."""
        task = HorusTask(
            id="test_task_id",
            name="test_task",
            executor=ShellExecutor(),
            runtime=CommandRuntime(command="echo 'Hello World'"),
            target=LocalTarget(working_directory=tmp_path.as_posix()),
        )

        with patch(
            "asyncio.create_subprocess_shell",
            side_effect=[
                make_mock_subprocess(returncode=0),
                make_mock_subprocess(returncode=0),
            ],
        ) as mock_run:
            await task.run()
            first_dir = Path(task.working_dir)
            await task.run()
            second_dir = Path(task.working_dir)

        assert first_dir != second_dir
        assert (
            first_dir.parent
            == second_dir.parent
            == tmp_path / TASK_DIRS / task.id
        )
        assert first_dir.is_dir()
        assert second_dir.is_dir()
        assert mock_run.call_args_list[0].kwargs["cwd"] == first_dir
        assert mock_run.call_args_list[1].kwargs["cwd"] == second_dir

    async def test_horus_task_run_with_multiple_inputs_one_missing(
        self,
    ) -> None:
        """
        Test that HorusTask.run() stops on first missing artifact.
        """
        # Use paths that definitely don't exist
        input_artifact1 = FileArtifact(
            id="input1", path=Path("/definitely/nonexistent/path/file1.txt")
        )
        input_artifact2 = FileArtifact(
            id="input2", path=Path("/definitely/nonexistent/path/file2.txt")
        )

        task = HorusTask(
            id="test_task_id",
            name="test_task",
            executor=ShellExecutor(),
            runtime=CommandRuntime(command="echo 'Hello World'"),
            inputs=[input_artifact1, input_artifact2],
        )

        # Should raise error when processing the inputs
        with pytest.raises(ArtifactDoesNotExistError):
            await task.run()

    async def test_horus_task_increases_runs_count(
        self, make_shell_task: MakeTaskType
    ) -> None:
        """
        Test that HorusTask.run() increases the runs count.
        """
        task = make_shell_task(cmd="echo 'Hello World'")

        initial_runs = task.runs

        # Mock subprocess.run to return success
        with patch("subprocess.run") as mock_run:
            mock_run.return_value.returncode = 0

            await task.run()

            assert task.runs == initial_runs + 1

    async def test_horus_task_resets_runs_on_reset(
        self, make_shell_task: MakeTaskType
    ) -> None:
        """
        Test that HorusTask.reset() resets the runs count.
        """
        task = make_shell_task(cmd="echo 'Hello World'")

        with patch("subprocess.run") as mock_run:
            mock_run.return_value.returncode = 0

            # Simulate running the task a few times
            await task.run()

        assert task.runs == 1

        # Reset the task
        await task.reset()

        assert task.runs == 0


@pytest.mark.unit
class TestHorusTaskInputFingerprint:
    """
    Completion is decided by output existence *and* the recorded input
    fingerprint, so an edited input or command invalidates the cached run.
    """

    @staticmethod
    def _make_copy_task(tmp_path: Path, cmd: str = "") -> HorusTask:
        """
        Build a task that copies ``in.txt`` to ``out.txt`` under *tmp_path*.
        """
        src = tmp_path / "in.txt"
        dest = tmp_path / "out.txt"
        return HorusTask(
            id="copy_task",
            name="copy_task",
            inputs=[FileArtifact(id="src", path=src)],
            outputs=[FileArtifact(id="dest", path=dest)],
            runtime=CommandRuntime(command=cmd or f"cat {src} > {dest}"),
            executor=ShellExecutor(),
            target=LocalTarget(working_directory=tmp_path.as_posix()),
        )

    async def test_skips_second_run_with_unchanged_inputs(
        self, tmp_path: Path
    ) -> None:
        """
        Nothing changed, so the second run is a cache hit.
        """
        (tmp_path / "in.txt").write_text("one")
        task = self._make_copy_task(tmp_path)

        await task.run()
        await task.run()

        assert task.runs == 1
        assert task.status == TaskStatus.SKIPPED

    async def test_fails_when_an_output_is_not_written(
        self, tmp_path: Path
    ) -> None:
        """
        A command that exits 0 without writing a declared output fails the
        task itself, and records no manifest, so the next run retries.
        """
        (tmp_path / "in.txt").write_text("one")
        task = self._make_copy_task(tmp_path, cmd="true")

        with pytest.raises(ArtifactDoesNotExistError, match="dest"):
            await task.run()

        assert task.status == TaskStatus.FAILED
        assert not (tmp_path / ".horus" / "copy_task.json").exists()

    async def test_reruns_after_input_content_changes(
        self, tmp_path: Path
    ) -> None:
        """
        The output still exists, but it was produced from other bytes.
        """
        (tmp_path / "in.txt").write_text("one")
        task = self._make_copy_task(tmp_path)

        await task.run()
        (tmp_path / "in.txt").write_text("two")
        await task.run()

        assert task.runs == 2
        assert (tmp_path / "out.txt").read_text() == "two"

    async def test_reruns_after_command_changes(self, tmp_path: Path) -> None:
        """
        Same inputs, different command, so the cached output is not the one
        this task would produce.
        """
        (tmp_path / "in.txt").write_text("one")
        task = self._make_copy_task(tmp_path)

        await task.run()
        task.runtime = CommandRuntime(
            command=f"echo changed > {tmp_path / 'out.txt'}"
        )
        await task.run()

        assert task.runs == 2
        assert (tmp_path / "out.txt").read_text() == "changed\n"

    async def test_does_not_skip_without_a_manifest(
        self, tmp_path: Path
    ) -> None:
        """
        Outputs from before manifests existed prove nothing about the inputs,
        so the task runs once more and self-heals.
        """
        (tmp_path / "in.txt").write_text("one")
        (tmp_path / "out.txt").write_text("stale")
        task = self._make_copy_task(tmp_path)

        assert await task.is_complete() is False

        await task.run()

        assert task.runs == 1
        assert await task.is_complete() is True

    async def test_is_complete_reuses_staged_digests(
        self, tmp_path: Path
    ) -> None:
        """
        With the scheduler's source digests staged, the check after
        dispatch does not read the inputs again.
        """
        (tmp_path / "in.txt").write_text("one")
        task = self._make_copy_task(tmp_path)
        await task.run()
        digest = await ArtifactStore(task.target).digest(task.inputs[0])
        assert digest is not None
        task._staged_digests = {"src": digest}

        with patch.object(
            ArtifactStore, "digest", side_effect=AssertionError("read")
        ):
            assert await task.is_complete() is True

    async def test_manifest_matches_without_reading_the_target(
        self, tmp_path: Path
    ) -> None:
        """
        The manifest a run wrote matches from its bytes and the source
        digests alone, even once the outputs and manifest are gone.
        """
        (tmp_path / "in.txt").write_text("one")
        task = self._make_copy_task(tmp_path)
        await task.run()
        manifest_path = tmp_path / ".horus" / "copy_task.json"
        manifest = manifest_path.read_bytes()
        digest = await ArtifactStore(task.target).digest(task.inputs[0])
        manifest_path.unlink()
        (tmp_path / "out.txt").unlink()

        async def digests() -> dict[str, str | None]:
            return {"src": digest}

        assert await task.manifest_matches(manifest, digests) is True

    @pytest.mark.parametrize(
        ("manifest", "digest"),
        [
            (None, "other"),
            (None, None),
            (b"not json", "keep"),
        ],
        ids=["changed-input", "undigestable-input", "broken-manifest"],
    )
    async def test_manifest_does_not_match(
        self, tmp_path: Path, manifest: bytes | None, digest: str | None
    ) -> None:
        """A changed or undigestable input, or bad bytes, never match."""
        (tmp_path / "in.txt").write_text("one")
        task = self._make_copy_task(tmp_path)
        await task.run()
        if manifest is None:
            manifest = (tmp_path / ".horus" / "copy_task.json").read_bytes()
        if digest == "keep":
            digest = await ArtifactStore(task.target).digest(task.inputs[0])

        async def digests() -> dict[str, str | None]:
            return {"src": digest}

        assert await task.manifest_matches(manifest, digests) is False

    async def test_task_without_outputs_never_matches(
        self, tmp_path: Path
    ) -> None:
        """Like ``is_complete``: no outputs, nothing to skip."""
        task = self._make_copy_task(tmp_path)
        task.outputs = []

        async def digests() -> dict[str, str | None]:
            return {}

        assert await task.manifest_matches(b"{}", digests) is False


@pytest.mark.unit
class TestLocalFilesInFingerprint:
    """
    A runtime holds its script as a path, so the config dump changes when
    the path changes but not when the file does. Without the file's digest
    a task keeps skipping after its code was edited.
    """

    @staticmethod
    def _script_task(tmp_path: Path, body: str) -> HorusTask:
        """
        A task whose runtime runs a real script file on disk.
        """
        script = tmp_path / "prep.py"
        script.write_text(body)
        return HorusTask(
            id="prep",
            name="Prepare",
            runtime=PythonScriptRuntime(script=script),
            executor=ShellExecutor(),
            target=LocalTarget(working_directory=str(tmp_path)),
        )

    async def test_editing_a_script_changes_the_fingerprint(
        self, tmp_path: Path
    ) -> None:
        """
        The bug this exists to fix: the task used to skip with stale code.
        """
        task = self._script_task(tmp_path, "print('one')\n")
        before = (await task._fingerprint()).config_hash

        (tmp_path / "prep.py").write_text("print('two')\n")
        after = (await task._fingerprint()).config_hash

        assert before != after

    async def test_an_untouched_script_keeps_its_fingerprint(
        self, tmp_path: Path
    ) -> None:
        """
        Hashing the file must not make the fingerprint unstable, or every
        run would re-run everything.
        """
        task = self._script_task(tmp_path, "print('one')\n")
        assert (await task._fingerprint()).config_hash == (
            await task._fingerprint()
        ).config_hash

    async def test_a_task_without_local_files_is_unaffected(
        self, tmp_path: Path, make_shell_task: MakeTaskType
    ) -> None:
        """
        The code entry is only added when a task has local files, so
        existing caches for command-only tasks stay valid.
        """
        del tmp_path
        task = make_shell_task(cmd="echo hello")
        fingerprint = await task._fingerprint()
        payload = json.dumps(
            {
                "runtime": task.runtime.model_dump(mode="json"),
                "executor": task.executor.model_dump(mode="json"),
            },
            sort_keys=True,
        )
        assert (
            fingerprint.config_hash
            == hashlib.sha256(payload.encode()).hexdigest()
        )

    async def test_a_missing_script_is_skipped_rather_than_raising(
        self, tmp_path: Path
    ) -> None:
        """
        It drops out of the set, which changes the hash, which re-runs the
        task. A missing script deserves exactly that.
        """
        task = self._script_task(tmp_path, "print('one')\n")
        with_script = (await task._fingerprint()).config_hash

        (tmp_path / "prep.py").unlink()
        without = (await task._fingerprint()).config_hash

        assert with_script != without


@pytest.mark.unit
class TestLocalFilesHooks:
    """
    What each base class reports as its own local files.
    """

    def test_a_runtime_owns_nothing_by_default(self) -> None:
        """
        A runtime carrying its command inline reads no local file.
        """
        assert CommandRuntime(command="echo hi").local_files() == []

    def test_an_executor_owns_nothing_by_default(self) -> None:
        """
        The hook exists for executors that point at an environment file.
        """
        assert ShellExecutor().local_files() == []

    def test_a_script_runtime_owns_its_script(self, tmp_path: Path) -> None:
        """
        The case the fingerprint change depends on.
        """
        script = tmp_path / "prep.py"
        script.write_text("print('one')\n")
        assert PythonScriptRuntime(script=script).local_files() == [script]

    def test_a_templated_script_owns_nothing(self) -> None:
        """
        A templated script names an input artifact, whose digest is
        already in the fingerprint through the task's inputs.
        """
        runtime = PythonScriptRuntime(script=Path("${my_script}"))
        assert runtime.local_files() == []


@pytest.mark.unit
class TestCacheField:
    """The ``cache`` field on tasks and workflows."""

    def test_unknown_mode_is_rejected_on_task_and_workflow(self) -> None:
        """Both name the valid modes in the error."""
        with pytest.raises(ValidationError, match="deep, fast"):
            HorusTask(
                id="t",
                name="t",
                runtime=CommandRuntime(command="true"),
                executor=ShellExecutor(),
                cache="quick",  # type: ignore[arg-type]
            )
        with pytest.raises(ValidationError, match="deep, fast"):
            HorusWorkflow(name="wf", cache="quick")  # type: ignore[arg-type]

    async def test_cache_is_not_in_the_config_hash(
        self, make_shell_task: MakeTaskType
    ) -> None:
        """The digest prefix carries the mode, not the config hash."""
        task = make_shell_task(cmd="echo hello")
        before = (await task._fingerprint()).config_hash
        task.cache = "fast"
        assert (await task._fingerprint()).config_hash == before
