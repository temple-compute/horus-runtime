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
Unit tests for the ``horus run`` CLI command.
"""

import textwrap
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from horus_runtime.cli import main
from horus_runtime.core.executor.base import BaseExecutor
from horus_runtime.core.target.base import BaseTarget
from horus_runtime.registry import auto_registry
from horus_runtime.registry.auto_registry import AutoRegistry


def _write_workflow(
    tmp_path: Path, *, command: str = "true", with_task: bool = True
) -> Path:
    """Write a minimal one-task workflow YAML and return its path."""
    if with_task:
        body = textwrap.dedent(f"""\
            name: cli_test_wf
            kind: horus_workflow
            tasks:
              - id: t1
                name: Task One
                kind: horus_task
                runtime:
                  kind: command
                  command: "{command}"
                executor:
                  kind: shell
            """)
    else:
        body = "name: empty_wf\nkind: horus_workflow\ntasks: []\n"
    wf = tmp_path / "workflow.yaml"
    wf.write_text(body)
    return wf


@pytest.mark.unit
class TestRunCommand:
    """Tests for ``horus run``."""

    def test_run_no_tui_succeeds(self, tmp_path: Path) -> None:
        """A valid workflow runs to completion and exits 0."""
        wf = _write_workflow(tmp_path)
        result = CliRunner().invoke(main, ["run", str(wf), "--no-tui"])
        assert result.exit_code == 0, result.output

    def test_run_with_tui_succeeds(self, tmp_path: Path) -> None:
        """The default (TUI) path also runs to completion."""
        wf = _write_workflow(tmp_path)
        result = CliRunner().invoke(main, ["run", str(wf)])
        assert result.exit_code == 0, result.output

    def test_run_explicit_trigger(self, tmp_path: Path) -> None:
        """An explicit --trigger is honored."""
        wf = _write_workflow(tmp_path)
        result = CliRunner().invoke(
            main, ["run", str(wf), "--trigger", "t1", "--no-tui"]
        )
        assert result.exit_code == 0, result.output

    def test_run_empty_workflow_errors(self, tmp_path: Path) -> None:
        """A workflow with no tasks exits non-zero with a clear message."""
        wf = _write_workflow(tmp_path, with_task=False)
        result = CliRunner().invoke(main, ["run", str(wf), "--no-tui"])
        assert result.exit_code != 0
        assert "no tasks" in result.output.lower()

    def test_run_failing_task_errors(self, tmp_path: Path) -> None:
        """A failing task surfaces as a non-zero CLI exit."""
        wf = _write_workflow(tmp_path, command="false")
        result = CliRunner().invoke(main, ["run", str(wf), "--no-tui"])
        assert result.exit_code != 0

    def test_run_missing_file_errors(self, tmp_path: Path) -> None:
        """A non-existent workflow path is rejected by click."""
        result = CliRunner().invoke(
            main, ["run", str(tmp_path / "nope.yaml"), "--no-tui"]
        )
        assert result.exit_code != 0


def _write_skippable_workflow(tmp_path: Path) -> tuple[Path, Path]:
    """
    Write a one-task workflow whose task appends a line to a marker file and
    produces an output artifact, so a second run is skipped unless forced.

    Returns the workflow path and the marker path.
    """
    marker = tmp_path / "marker.txt"
    output = tmp_path / "output.txt"
    body = textwrap.dedent(f"""\
        name: cli_skip_wf
        kind: horus_workflow
        tasks:
          - id: t1
            name: Task One
            kind: horus_task
            runtime:
              kind: command
              command: "echo run >> {marker} && touch {output}"
            executor:
              kind: shell
            outputs:
              - id: out
                kind: file
                path: {output}
        """)
    wf = tmp_path / "workflow.yaml"
    wf.write_text(body)
    return wf, marker


def _run_count(marker: Path) -> int:
    """Number of times the skippable task actually executed."""
    if not marker.exists():
        return 0
    return len(marker.read_text().splitlines())


@pytest.mark.unit
class TestNoSkipOptions:
    """Tests for ``horus run --no-skip`` and ``--no-skip-all``."""

    def test_completed_task_is_skipped_by_default(
        self, tmp_path: Path
    ) -> None:
        """Without force flags, a second run skips the completed task."""
        wf, marker = _write_skippable_workflow(tmp_path)
        runner = CliRunner()
        for _ in range(2):
            result = runner.invoke(main, ["run", str(wf), "--no-tui"])
            assert result.exit_code == 0, result.output
        assert _run_count(marker) == 1

    def test_no_skip_all_reruns_completed_tasks(self, tmp_path: Path) -> None:
        """--no-skip-all forces a completed task to run again."""
        wf, marker = _write_skippable_workflow(tmp_path)
        runner = CliRunner()
        result = runner.invoke(main, ["run", str(wf), "--no-tui"])
        assert result.exit_code == 0, result.output
        result = runner.invoke(
            main, ["run", str(wf), "--no-tui", "--no-skip-all"]
        )
        assert result.exit_code == 0, result.output
        assert _run_count(marker) == 2

    def test_no_skip_single_task(self, tmp_path: Path) -> None:
        """--no-skip TASK_ID forces the named completed task to run again."""
        wf, marker = _write_skippable_workflow(tmp_path)
        runner = CliRunner()
        result = runner.invoke(main, ["run", str(wf), "--no-tui"])
        assert result.exit_code == 0, result.output
        result = runner.invoke(
            main, ["run", str(wf), "--no-tui", "--no-skip", "t1"]
        )
        assert result.exit_code == 0, result.output
        assert _run_count(marker) == 2

    def test_no_skip_unknown_id_errors(self, tmp_path: Path) -> None:
        """An unknown --no-skip task id fails fast, naming the bad id."""
        wf, marker = _write_skippable_workflow(tmp_path)
        result = CliRunner().invoke(
            main, ["run", str(wf), "--no-tui", "--no-skip", "nope"]
        )
        assert result.exit_code != 0
        assert "nope" in result.output
        assert "t1" in result.output  # valid ids are listed
        assert _run_count(marker) == 0  # nothing ran

    def test_no_skip_requires_value(self, tmp_path: Path) -> None:
        """Bare --no-skip (no task id) is a usage error, not force-all."""
        wf, marker = _write_skippable_workflow(tmp_path)
        result = CliRunner().invoke(
            main, ["run", str(wf), "--no-tui", "--no-skip"]
        )
        assert result.exit_code == 2
        assert _run_count(marker) == 0

    def test_no_skip_all_takes_no_value(self, tmp_path: Path) -> None:
        """--no-skip-all is a flag: the workflow positional still parses."""
        wf, marker = _write_skippable_workflow(tmp_path)
        result = CliRunner().invoke(
            main, ["run", "--no-skip-all", str(wf), "--no-tui"]
        )
        assert result.exit_code == 0, result.output
        assert _run_count(marker) == 1


@pytest.mark.unit
class TestMissingPlugin:
    """A kind no loaded plugin registers exits with a readable error."""

    @staticmethod
    def _run(
        tmp_path: Path, content: str, command: str = "run"
    ) -> tuple[str, str]:
        wf = tmp_path / "workflow.yaml"
        wf.write_text(textwrap.dedent(content))
        result = CliRunner().invoke(main, [command, str(wf)])
        assert result.exit_code == 1
        return str(wf), result.output[result.output.index("Error: ") :]

    def test_platform_kind(self, tmp_path: Path) -> None:
        """A named platform target points at Temple Compute OS and `local`."""
        with patch.dict(BaseTarget.registry):
            BaseTarget.registry.pop("terraform", None)
            available = ", ".join(sorted(BaseTarget.registry))
            wf, output = self._run(
                tmp_path,
                """\
                name: wf
                kind: horus_workflow
                targets:
                  node: {kind: terraform, instance_type: g6.xlarge}
                tasks: []
                """,
            )
        assert output == (
            f"Error: {wf}, targets.node: kind 'terraform' needs Temple "
            f"Compute OS. Available here: {available}\n"
            "To run on this machine, set it to `{kind: local}`.\n"
        )

    def test_plugin_kind_and_other_errors(self, tmp_path: Path) -> None:
        """A repeated kind is listed once, next to unrelated errors."""
        with patch.dict(BaseExecutor.registry):
            BaseExecutor.registry.pop("docker", None)
            available = ", ".join(sorted(BaseExecutor.registry))
            wf, output = self._run(
                tmp_path,
                """\
                name: wf
                kind: horus_workflow
                tasks:
                  - &task
                    id: a
                    name: a
                    kind: horus_task
                    executor: {kind: docker, image: alpine}
                    runtime: {kind: command, command: "true"}
                  - {<<: *task, id: b}
                  - {<<: *task, id: c, name: [], executor: {kind: shell}}
                """,
            )
        assert output == (
            f"Error: {wf}, tasks.0.executor (+1): kind 'docker' needs the "
            f"horus-docker plugin. Available here: {available}\n"
            "Run `pip install horus-docker`, or "
            "`pip install 'horus-runtime[all]'` for every plugin.\n"
            f"{wf}, tasks.2.name: Input should be a valid string\n"
        )

    @pytest.mark.parametrize("command", ["run", "package", "sanitize"])
    def test_plugin_that_failed_to_load(
        self, tmp_path: Path, command: str
    ) -> None:
        """Every command gives the cause, not advice to install it again."""
        plugin = MagicMock(value="horus_docker.executor.docker")
        plugin.dist.name = "horus_docker"
        plugin.load.side_effect = ImportError("boom")
        with (
            patch.dict(BaseExecutor.registry),
            patch.object(auto_registry, "_failed_plugins", {}),
        ):
            BaseExecutor.registry.pop("docker", None)
            with patch.object(
                auto_registry, "entry_points", return_value=[plugin]
            ):
                AutoRegistry.init_registry([BaseExecutor])
            available = ", ".join(sorted(BaseExecutor.registry))
            wf, output = self._run(
                tmp_path,
                """\
                name: wf
                kind: horus_workflow
                tasks:
                  - id: a
                    name: a
                    kind: horus_task
                    executor: {kind: docker, image: alpine}
                    runtime: {kind: command, command: "true"}
                """,
                command,
            )
        assert output == (
            f"Error: {wf}, tasks.0.executor: kind 'docker' needs the "
            "horus-docker plugin, which is installed but failed to load: "
            f"boom\nAvailable here: {available}\n"
        )

    def test_unrecognised_kind_names_no_provider(self, tmp_path: Path) -> None:
        """A typo, or a known kind in the wrong field, promises nothing."""
        available = ", ".join(sorted(BaseTarget.registry))
        for kind in ("locla", "docker"):
            wf, output = self._run(
                tmp_path,
                f"""\
                name: wf
                kind: horus_workflow
                targets:
                  node: {{kind: {kind}}}
                tasks: []
                """,
            )
            assert output == (
                f"Error: {wf}, targets.node: unknown kind '{kind}'. "
                f"Available here: {available}\n"
            )
