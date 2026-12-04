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
Tests for the calendar version computed by ``make release DRY_RUN=1``.
"""

import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path

MAKEFILE = Path(__file__).parents[2] / "Makefile"

# Isolate from the developer's git config (signing, hooks, default branch).
GIT_ENV = {
    **os.environ,
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
}


def _run(cwd: Path, *args: str) -> str:
    return subprocess.run(
        args, cwd=cwd, env=GIT_ENV, check=True, capture_output=True, text=True
    ).stdout.strip()


def _next_tag(clone: Path) -> str:
    make = ("make", "-s", "-f", str(MAKEFILE), "release", "DRY_RUN=1")
    return _run(clone, *make)


def test_release_dry_run_counts_up_per_day(tmp_path: Path) -> None:
    """
    The first tag of the UTC day is the bare date, then .1, .2, ... above
    the day's highest counter, including tags that only exist on origin.
    """
    origin, clone, other = tmp_path / "o.git", tmp_path / "c", tmp_path / "x"
    _run(tmp_path, "git", "init", "-q", "--bare", str(origin))
    _run(tmp_path, "git", "clone", "-q", str(origin), str(clone))
    _run(clone, "git", "commit", "-q", "--allow-empty", "-m", "init")
    _run(clone, "git", "push", "-q", "origin", "HEAD")
    _run(tmp_path, "git", "clone", "-q", str(origin), str(other))

    def push_tags(*tags: str) -> None:
        for tag in tags:
            _run(other, "git", "tag", tag)
        _run(other, "git", "push", "-q", "origin", "--tags")

    now = datetime.now(UTC)
    today = f"v{now.year}.{now.month}.{now.day}"
    push_tags("v2020.1.1", "v2020.1.1.9")
    assert _next_tag(clone) == today

    push_tags(today)
    assert _next_tag(clone) == f"{today}.1"

    push_tags(*(f"{today}.{n}" for n in range(1, 11)))
    assert _next_tag(clone) == f"{today}.11"
