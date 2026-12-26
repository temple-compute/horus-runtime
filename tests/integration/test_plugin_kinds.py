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
Keeps ``registry/providers.py`` true: the messages for an unknown kind send
people to the packages named there.
"""

from importlib.metadata import (
    distributions,
    packages_distributions,
    requires,
)

import pytest

from horus_runtime.registry.auto_registry import AutoRegistry
from horus_runtime.registry.providers import PLUGIN_PACKAGES

PACKAGES = set(PLUGIN_PACKAGES.values())
INSTALLED = PACKAGES & {
    dist.name.lower().replace("_", "-") for dist in distributions()
}


def test_all_extra_installs_the_listed_packages() -> None:
    """``horus-runtime[all]`` and the table name the same packages."""
    extra = {
        requirement.split(";")[0].strip()
        for requirement in requires("horus-runtime") or []
        if "extra == 'all'" in requirement.replace('"', "'")
    }
    assert extra == PACKAGES


@pytest.mark.skipif(
    not INSTALLED, reason="needs `uv sync --group dev --extra all`"
)
def test_table_matches_the_kinds_plugins_register() -> None:
    """Every ``kind`` the published plugins register is listed, and back."""
    owners = packages_distributions()
    registered = {}
    for root, group in AutoRegistry._registry_roots.items():
        if getattr(root, "registry_key", None) != "kind":
            continue
        for key, cls in root.registry.items():
            for owner in owners.get(cls.__module__.split(".")[0], []):
                package = owner.lower().replace("_", "-")
                if package != "horus-runtime":
                    registered[group, key] = package
    assert registered == PLUGIN_PACKAGES
