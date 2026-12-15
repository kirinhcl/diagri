"""The symbolic links a path goes through, so a sandbox can recreate the ones its mounts lack."""

import errno
import os
from pathlib import Path

# the kernel's own limit for one path lookup before it gives up with ELOOP
MAX_LINK_HOPS = 40


def link_hops(path: Path) -> list[tuple[Path, str]]:
    """Each symbolic link met while resolving ``path``, in the order met: where the link is
    (its real directory and its name) and what it says, relative or absolute as written."""
    hops: list[tuple[Path, str]] = []
    done = Path("/")
    rest = list(Path(os.path.abspath(path)).parts[1:])
    while rest:
        part = rest.pop(0)
        if part in ("", "."):
            continue
        if part == "..":
            done = done.parent
            continue
        here = done / part
        if not here.is_symlink():
            done = here
            continue
        if len(hops) == MAX_LINK_HOPS:
            raise OSError(errno.ELOOP, "too many levels of symbolic links", str(path))
        target = os.readlink(here)
        hops.append((here, target))
        parts = Path(target).parts
        if Path(target).is_absolute():
            done, parts = Path("/"), parts[1:]
        rest = [*parts, *rest]
    return hops
