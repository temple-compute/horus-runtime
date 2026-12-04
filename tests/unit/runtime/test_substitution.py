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
Unit tests for the shared ``substitute`` helper in
``horus_builtin.runtime.substitution``.
"""

import shlex
from pathlib import Path

import pytest

from horus_builtin.artifact.boolean import BooleanArtifact
from horus_builtin.artifact.json import JSONArtifact
from horus_builtin.artifact.list import ListArtifact
from horus_builtin.artifact.number import NumberArtifact
from horus_builtin.artifact.string import StringArtifact
from horus_builtin.executor.python_exec import PythonExecExecutor
from horus_builtin.executor.shell import ShellExecutor
from horus_builtin.runtime.command import CommandRuntime
from horus_builtin.runtime.python_string import PythonCodeStringRuntime
from horus_builtin.runtime.substitution import Binding, bindings, substitute
from horus_builtin.target.local import LocalTarget
from horus_builtin.task.horus_task import HorusTask


def _shell_task(
    tmp_path: Path, command: str, output: JSONArtifact
) -> HorusTask:
    return HorusTask(
        id="run",
        name="my_task",
        runtime=CommandRuntime(command=command),
        executor=ShellExecutor(),
        target=LocalTarget(working_directory=tmp_path.as_posix()),
        outputs=[output],
    )


def _python_task(tmp_path: Path, code: str, output: JSONArtifact) -> HorusTask:
    return HorusTask(
        id="run",
        name="my_task",
        runtime=PythonCodeStringRuntime(code=code),
        executor=PythonExecExecutor(),
        target=LocalTarget(working_directory=tmp_path.as_posix()),
        outputs=[output],
    )


def test_substitute_task_name(tmp_path: Path) -> None:
    """${task.name} resolves to the task's name field."""
    result = JSONArtifact(id="result", path=tmp_path / "result.json")
    task = _shell_task(tmp_path, "unused", result)

    assert substitute("${task.name}", task) == "my_task"


def test_substitute_unknown_env_var_preserved(tmp_path: Path) -> None:
    """Shell $VAR that doesn't match an artifact id is left untouched."""
    result = JSONArtifact(id="result", path=tmp_path / "result.json")
    task = _shell_task(tmp_path, "unused", result)

    assert substitute("echo $HOME", task) == "echo $HOME"


def test_substitute_double_dollar_escapes(tmp_path: Path) -> None:
    """$$ emits a literal $."""
    result = JSONArtifact(id="result", path=tmp_path / "result.json")
    task = _shell_task(tmp_path, "unused", result)

    assert substitute("echo $$", task) == "echo $"


def test_substitute_curly_braces_preserved(tmp_path: Path) -> None:
    """Plain {} (e.g. shell brace expansion) passes through unchanged."""
    result = JSONArtifact(id="result", path=tmp_path / "result.json")
    task = _shell_task(tmp_path, "unused", result)

    assert substitute("echo {a,b}", task) == "echo {a,b}"


def test_substitute_reserved_id_raises(tmp_path: Path) -> None:
    """An artifact with id='task' raises ValueError."""
    reserved = JSONArtifact(id="task", path=tmp_path / "task.json")
    task = HorusTask(
        id="run",
        name="my_task",
        runtime=CommandRuntime(command="x"),
        executor=ShellExecutor(),
        target=LocalTarget(working_directory=tmp_path.as_posix()),
        outputs=[reserved],
    )

    with pytest.raises(ValueError, match="reserved"):
        substitute("$task", task)


def test_artifact_id_matching_task_field_is_allowed(tmp_path: Path) -> None:
    """
    An artifact id may match a task field name (e.g. 'description'): artifacts
    live at the top level ($id), not under the task.* namespace, so there is
    no collision.
    """
    described = JSONArtifact(id="description", path=tmp_path / "d.json")
    task = _shell_task(tmp_path, "unused", described)

    rendered = substitute("$description ${task.name}", task)

    assert str(described.path) in rendered
    assert "my_task" in rendered


@pytest.mark.usefixtures("horus_context")
async def test_command_runtime_result_path_end_to_end(tmp_path: Path) -> None:
    """${result.path} in a CommandRuntime resolves end-to-end."""
    result = JSONArtifact(id="result", path=tmp_path / "result.json")
    task = _shell_task(tmp_path, "cat ${result.path}", result)

    formatted = await task.runtime.setup_runtime(task)

    assert formatted == f"cat {result.path}"


@pytest.mark.usefixtures("horus_context")
async def test_command_runtime_quotes_path_with_spaces(
    tmp_path: Path,
) -> None:
    """
    A workflow/artifact path with a space is shell-quoted as one word, not
    split into two positional args by the shell that runs the command.
    """
    work = tmp_path / "my project"
    work.mkdir()
    result = JSONArtifact(id="result", path=work / "result.json")
    task = _shell_task(tmp_path, "cat $result", result)

    formatted = await task.runtime.setup_runtime(task)

    assert formatted == f"cat {shlex.quote(str(result.path))}"
    assert len(shlex.split(formatted)) == 2


@pytest.mark.usefixtures("horus_context")
async def test_python_code_string_result_path_end_to_end(
    tmp_path: Path,
) -> None:
    """${result.path} in PythonCodeStringRuntime resolves end-to-end."""
    result = JSONArtifact(id="result", path=tmp_path / "result.json")
    task = _python_task(tmp_path, "open('${result.path}')", result)

    code = await task.runtime.setup_runtime(task)

    assert code == f"open('{result.path}')"


def _value_task(
    tmp_path: Path, inputs: list[object], command: str
) -> HorusTask:
    """A task whose command consumes only the given value artifacts."""
    result = JSONArtifact(id="result", path=tmp_path / "result.json")
    return HorusTask(
        id="run",
        name="my_task",
        runtime=CommandRuntime(command=command),
        executor=ShellExecutor(),
        target=LocalTarget(working_directory=tmp_path.as_posix()),
        inputs=inputs,  # type: ignore[arg-type]
        outputs=[result],
    )


def test_value_artifact_renders_its_value(tmp_path: Path) -> None:
    """$id for a value artifact renders the authored value, not a path."""
    n = NumberArtifact(id="n", path=tmp_path / "n.json", value=42)
    task = _value_task(tmp_path, [n], "--samples $n")

    assert substitute("--samples $n", task) == "--samples 42"


def test_boolean_renders_lowercase(tmp_path: Path) -> None:
    """A boolean value renders true/false, matching its on-disk form."""
    b = BooleanArtifact(id="flag", path=tmp_path / "flag.json", value=True)
    task = _value_task(tmp_path, [b], "--use-msa $flag")

    assert substitute("--use-msa $flag", task) == "--use-msa true"


@pytest.mark.parametrize(
    ("state", "expected"), [(True, "run.py --flag -v"), (False, "run.py  -v")]
)
def test_empty_value_renders_no_argument(
    tmp_path: Path, state: bool, expected: str
) -> None:
    """A value that renders empty is no word at all, not an empty ''."""
    b = BooleanArtifact(
        id="flag",
        path=tmp_path / "flag.json",
        value=state,
        on={"value": "--flag"},  # type: ignore[arg-type]
        off={"value": ""},  # type: ignore[arg-type]
    )
    task = _value_task(tmp_path, [b], "run.py $flag -v")

    rendered = substitute("run.py $flag -v", task, quote=True)

    assert rendered == expected
    assert shlex.split(rendered) == expected.split()
    assert bindings("run.py $flag -v", task)["flag"] == {
        "value": "--flag" if state else []
    }


def test_string_value_is_quoted_with_spaces(tmp_path: Path) -> None:
    """A string value is shell-quoted as one word when quote=True."""
    s = StringArtifact(id="s", path=tmp_path / "s.txt", value="hello world")
    task = _value_task(tmp_path, [s], "echo $s")

    assert substitute("echo $s", task, quote=True) == (
        f"echo {shlex.quote('hello world')}"
    )


def test_value_is_accessible_as_attribute(tmp_path: Path) -> None:
    """${id.value} and ${id.path} still forward to the artifact itself."""
    n = NumberArtifact(id="n", path=tmp_path / "n.json", value=42)
    task = _value_task(tmp_path, [n], "echo ${n.value} ${n.path}")

    rendered = substitute("echo ${n.value} ${n.path}", task)

    assert rendered == f"echo 42 {n.path}"


def test_file_artifact_still_renders_path(tmp_path: Path) -> None:
    """Non-value artifacts keep rendering their on-target path."""
    f = JSONArtifact(id="result", path=tmp_path / "result.json")
    task = _shell_task(tmp_path, "cat $result", f)

    assert substitute("cat $result", task) == f"cat {f.path}"


def test_bindings_render_like_substitute(tmp_path: Path) -> None:
    """Quoting the bindings and filling them in gives the quoted render."""
    template = (
        "run $n --flag ${flag} --s $s --tags $tags > ${result} "
        "${task.name} ${n.value} $HOME $$x"
    )
    task = _value_task(
        tmp_path,
        [
            NumberArtifact(id="n", path=tmp_path / "n.json", value=1.5),
            BooleanArtifact(id="flag", path=tmp_path / "f.json", value=False),
            StringArtifact(id="s", path=tmp_path / "s.txt", value="a b;c"),
            ListArtifact(
                id="tags", path=tmp_path / "t.json", value=["x y", 2]
            ),
        ],
        template,
    )

    found = bindings(template, task)

    assert found == {
        "n": {"value": "1.5"},
        "flag": {"value": "false"},
        "s": {"value": "a b;c"},
        "tags": {"value": ["x y", "2"]},
        "result": {"path": task.target.path_on_target(task.outputs[0])},
    }

    def quoted(binding: Binding) -> str:
        value = binding.get("path", binding.get("value"))
        if isinstance(value, list):
            return " ".join(shlex.quote(v) for v in value)
        return shlex.quote(str(value))

    rendered = template
    for name, binding in found.items():
        for form in (f"${{{name}}}", f"${name}"):
            rendered = rendered.replace(form, quoted(binding))
    rendered = rendered.replace(
        "${task.name}", shlex.quote(task.name)
    ).replace("${n.value}", "1.5")
    assert rendered.replace("$$", "$") == substitute(
        template, task, quote=True
    )
