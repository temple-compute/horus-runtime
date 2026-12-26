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
Where the registry keys that this runtime does not ship come from, so an
unknown one can say how to get it.
"""

PLUGIN_PACKAGES: dict[tuple[str, str], str] = {
    ("horus.executor", "apptainer"): "horus-singularity",
    ("horus.executor", "conda_python_environment"): "horus-environments",
    ("horus.executor", "docker"): "horus-docker",
    ("horus.executor", "singularity"): "horus-singularity",
    ("horus.executor", "uv_python_environment"): "horus-environments",
    ("horus.executor", "virtualenv_python_environment"): "horus-environments",
    ("horus.target", "agent"): "horus-agent",
    ("horus.target", "slurm"): "horus-slurm",
}
"""
PyPI package that registers each ``(entry point group, key)``. Its packages
are the ones the ``all`` extra installs.
"""

PLATFORM_KEYS: frozenset[tuple[str, str]] = frozenset(
    {("horus.target", "ssh"), ("horus.target", "terraform")}
)
"""``(entry point group, key)`` pairs only Temple Compute OS provides."""
