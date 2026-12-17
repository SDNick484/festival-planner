"""The commit the running code was installed from, read from the release's COMMIT file.

ha-deploy writes a COMMIT file at the top of each release: the 40 character SHA, a newline,
`owner/name`, and a newline. The app runs from a link that moves at the next deploy, so the
release root is resolved once, from the package's real path, when this module loads. The file
itself is read on every call and never cached.
"""

from __future__ import annotations

import re
from pathlib import Path

COMMIT_FILE = "COMMIT"
# The deployer reads at most 4 KB of the response, so one bounded read covers any valid first line.
_READ_LIMIT = 4096
_SHA = re.compile(rb"[0-9a-f]{40}")


def package_root(package_file: Path | str) -> Path:
    """Return the directory that holds the package, with symlinks resolved.

    Given `.../festival_planner/__init__.py` (possibly reached through a link), this returns the
    directory that contains `festival_planner/`.
    """
    return Path(package_file).resolve().parent.parent


PACKAGE_ROOT = package_root(__file__)


def read_commit(root: Path | None = None) -> str | None:
    """Return the first line of `COMMIT` under `root` if it is 40 lowercase hex digits, else None.

    Never raises: a missing, unreadable, empty or malformed file gives None.
    """
    if root is None:
        root = PACKAGE_ROOT
    try:
        with (root / COMMIT_FILE).open("rb") as fh:
            data = fh.read(_READ_LIMIT)
    except (OSError, ValueError):
        return None
    first_line = data.split(b"\n", 1)[0]
    if not _SHA.fullmatch(first_line):
        return None
    return first_line.decode("ascii")
